#pragma once

#include <atomic>
#include <condition_variable>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <mutex>
#include <optional>
#include <shared_mutex>
#include <string>
#include <string_view>
#include <thread>
#include <vector>

#include "ankerl/unordered_dense.h"
#include "kvcm_index/block_ref_table.h"
#include "kvcm_index/chunk_table.h"
#include "kvcm_index/hbm_table.h"
#include "kvcm_index/hotness_sketch.h"
#include "kvcm_index/instance_directory.h"
#include "kvcm_index/session_table.h"
#include "kvcm_index/telemetry_table.h"
#include "kvcm_index/types.h"
#include "kvcm_index/zmq_subscriber.h"

namespace kvcm::index {

struct QueryByHashRequest {
  std::string decision_id;
  std::string model_spec;
  std::vector<CandidateInput> candidates;
  bool include_fetch_segments = true;
  bool include_telemetry = true;
  bool include_hotness = false;
  bool record_hotness = true;
  std::vector<Digest32> seq_hashes;
  uint32_t block_size_override = 0;
  std::string hash_seed_override;
  std::string session_id;
};

struct QueryByTokensRequest {
  std::string decision_id;
  std::string model_spec;
  std::vector<CandidateInput> candidates;
  bool include_fetch_segments = true;
  bool include_telemetry = true;
  bool include_hotness = false;
  bool record_hotness = true;
  std::vector<int64_t> token_ids;
  uint32_t block_size_override = 0;
  std::string hash_seed_override;
  std::string session_id;
};

struct HbmEventsInput {
  std::string model_spec;
  std::string instance_name;
  std::string incarnation;
  std::vector<Digest32> stored;
  std::vector<Digest32> removed;
  bool all_cleared = false;
};

struct HbmEventsResult {
  uint32_t hbm_slot_id = kEmptyInstId;
  size_t stored_applied = 0;
  size_t removed_applied = 0;
  size_t skipped_dead = 0;
  bool epoch_advanced = false;
  uint64_t directory_epoch = 0;
};

struct TelemetryUpdateItem {
  std::string instance_name;
  std::string incarnation;
  uint32_t inst_id = kEmptyInstId;
  uint32_t waiting_prefill_tokens = 0;
  uint32_t running_prefill_tokens = 0;
  uint32_t running_requests = 0;
  uint32_t waiting_requests = 0;
  uint32_t estimated_queue_ms = 0;
  float hbm_kv_usage_ratio = 0.0f;
  uint32_t num_gpu_blocks = 0;
  float dram_pool_usage_ratio = 0.0f;
  float nic_egress_util = 0.0f;
  uint64_t inflight_pull_bytes = 0;
  uint64_t updated_at_ms = 0;
};

struct TelemetryUpdateResult {
  size_t applied = 0;
  size_t skipped_unknown = 0;
};

// Unified KVCM management-plane index engine holding:
// - InstanceDirectory (separate DRAM inst_id & HBM hbm_slot_id monotonic lifecycles)
// - per-model_spec ChunkTable (L1 DRAM + L2 3FS/NoF/local_disk) and HbmTable (L0 HBM + speculative)
// - SessionTable (single-key session_id) + BlockRefTable (factual active-session block ref counts)
// - InstanceTelemetryTable (lock-free COW per-instance queue/HBM/NIC metrics)
// - HotnessSketch (fixed-memory TinyLFU frequency sketch for hot-prefix replication gating)
// - ZmqKvEventSubscriber (native libzmq SUB ingestion for vLLM/SGLang KV Events)
class IndexEngine {
 public:
  struct ModelDefaults {
    uint32_t block_size = 128;
    std::string hash_seed = "vllm-none-hash";
    std::string kv_dtype;
    size_t num_shards = 256;
    size_t max_chunks = 0;
    size_t max_hbm_chunks = 0;
    bool auto_create = true;
  };

  struct Config {
    InstanceDirectory::Config directory;
    ModelDefaults model_defaults;
    SessionTable::Config sessions;
    BlockRefTable::Config block_refs;
    InstanceTelemetryTable::Config telemetry;
    HotnessSketch::Config hotness;
    bool enable_background_gc = true;
    uint32_t gc_interval_ms = 50;
    size_t gc_batch_size = 64;
  };

  struct ModelTables {
    std::shared_ptr<ChunkTable> pool;
    std::shared_ptr<HbmTable> hbm;
    uint64_t model_hash = 0;
  };

  struct SessionUpsertResult {
    bool stored = false;
    bool created = false;
    bool expired_immediately = false;
    uint32_t last_inst_id = kEmptyInstId;
    bool last_instance_live = false;
    uint32_t expires_at_sec = 0;
    uint32_t updated_at_sec = 0;
    size_t prefix_len = 0;
    uint64_t directory_epoch = 0;
  };

  struct SessionGetResult {
    std::optional<SessionRecord> record;
    bool last_instance_live = false;
    uint64_t directory_epoch = 0;
  };

  IndexEngine();
  explicit IndexEngine(Config cfg);
  ~IndexEngine();

  IndexEngine(const IndexEngine&) = delete;
  IndexEngine& operator=(const IndexEngine&) = delete;

  InstanceDirectory::RegisterResult register_instance(std::string_view instance_name,
                                                      std::string_view incarnation);
  InstanceDirectory::UnregisterResult unregister_instance(std::string_view instance_name,
                                                          std::string_view incarnation = {});

  std::shared_ptr<ChunkTable> register_model_spec(const ModelSpecConfig& cfg);
  std::shared_ptr<ChunkTable> find_model_spec(std::string_view model_spec) const;
  std::shared_ptr<HbmTable> find_hbm_table(std::string_view model_spec) const;

  QueryResult query_by_hash(const QueryByHashRequest& req, uint32_t now_sec = 0) const;
  QueryResult query_by_tokens(const QueryByTokensRequest& req, uint32_t now_sec = 0) const;

  // L1/L2 Mooncake Pool channel (never touches HbmTable).
  ChunkTable::BatchReadyResult batch_mark_ready(std::string_view model_spec,
                                                std::string_view instance_name,
                                                std::string_view incarnation,
                                                uint32_t inst_id,
                                                const std::vector<Digest32>& digests,
                                                uint8_t media = kMediaNone,
                                                uint32_t ttl_sec = 0,
                                                uint32_t* out_resolved_inst_id = nullptr,
                                                uint32_t now_sec = 0);

  ChunkTable::BatchPoolStatusResult batch_apply_pool_status(
      std::string_view model_spec,
      const std::vector<PoolStatusItem>& items,
      uint32_t now_sec = 0);

  ChunkTable::BatchInvalidateResult batch_invalidate_instance(
      std::string_view model_spec,
      std::string_view instance_name,
      std::string_view incarnation,
      uint32_t inst_id,
      const std::vector<Digest32>& digests);

  ChunkTable::BatchRemoveResult batch_remove_pool(std::string_view model_spec,
                                                  const std::vector<Digest32>& digests,
                                                  uint32_t ttl_sec = 0,
                                                  uint32_t now_sec = 0,
                                                  uint8_t clear_media = kMediaNone);

  // L0 HBM APC channel (never touches ChunkTable).
  HbmEventsResult apply_hbm_events(const HbmEventsInput& input, uint32_t now_sec = 0);
  HbmEventsResult apply_hbm_snapshot(std::string_view model_spec,
                                     std::string_view instance_name,
                                     std::string_view incarnation,
                                     const std::vector<Digest32>& digests,
                                     uint32_t now_sec = 0);
  HbmTable::BatchWriteResult apply_hbm_speculative(std::string_view model_spec,
                                                   std::string_view instance_name,
                                                   std::string_view incarnation,
                                                   const std::vector<Digest32>& digests,
                                                   uint32_t ttl_sec = kDefaultSpeculativeTtlSec,
                                                   bool cancel = false,
                                                   uint32_t now_sec = 0);

  // Per-instance dynamic telemetry updates.
  TelemetryUpdateResult update_telemetry(const std::vector<TelemetryUpdateItem>& items,
                                         uint64_t now_ms = 0);

  // Native ZMQ KV Event subscription control.
  bool add_zmq_subscription(ZmqSubscriptionSpec spec);
  bool remove_zmq_subscription(const std::string& endpoint);
  std::vector<ZmqSubscriptionStatus> list_zmq_subscriptions() const;

  // Session lifecycle & factual block reference counts.
  SessionUpsertResult upsert_session(SessionTable::UpsertInput input,
                                     uint32_t now_sec = 0);
  SessionGetResult get_session(std::string_view session_id,
                               uint32_t now_sec = 0) const;
  SessionTable::EraseResult delete_session(std::string_view session_id,
                                           uint32_t now_sec = 0);
  std::vector<uint32_t> get_block_ref_counts(std::string_view model_spec,
                                             const std::vector<Digest32>& digests) const;

  ChunkTable::GcStepResult run_gc_step(size_t batch_size = 64, uint32_t now_sec = 0);
  EngineStats stats() const;

  const Config& config() const noexcept { return cfg_; }
  const std::string& service_boot_id() const noexcept { return directory_.service_boot_id(); }
  InstanceDirectory& directory() noexcept { return directory_; }
  const InstanceDirectory& directory() const noexcept { return directory_; }
  SessionTable& sessions() noexcept { return sessions_; }
  const SessionTable& sessions() const noexcept { return sessions_; }
  BlockRefTable& block_refs() noexcept { return block_refs_; }
  const BlockRefTable& block_refs() const noexcept { return block_refs_; }
  InstanceTelemetryTable& telemetry() noexcept { return telemetry_; }
  const InstanceTelemetryTable& telemetry() const noexcept { return telemetry_; }
  HotnessSketch& hotness() noexcept { return hotness_; }
  const HotnessSketch& hotness() const noexcept { return hotness_; }

 private:
  ModelTables find_model_tables(std::string_view model_spec) const;
  ModelTables get_or_create_model_tables(std::string_view model_spec);
  std::vector<ModelTables> list_model_tables() const;
  void gc_loop();

  Config cfg_;
  InstanceDirectory directory_;
  BlockRefTable block_refs_;  // must outlive sessions_
  SessionTable sessions_;
  InstanceTelemetryTable telemetry_;
  HotnessSketch hotness_;
  mutable std::shared_mutex models_mu_;
  ankerl::unordered_dense::map<std::string, ModelTables, StringViewHash, std::equal_to<>>
      models_;

  std::unique_ptr<ZmqKvEventSubscriber> zmq_subscriber_;

  std::atomic<bool> stop_gc_{false};
  std::mutex gc_mu_;
  std::condition_variable gc_cv_;
  std::thread gc_thread_;
  std::atomic<size_t> next_gc_model_{0};
};

}  // namespace kvcm::index
