#pragma once

#include <atomic>
#include <condition_variable>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <mutex>
#include <shared_mutex>
#include <string>
#include <string_view>
#include <thread>
#include <vector>

#include "ankerl/unordered_dense.h"
#include "kvcm_index/branch_ref_table.h"
#include "kvcm_index/chunk_table.h"
#include "kvcm_index/instance_directory.h"
#include "kvcm_index/session_table.h"
#include "kvcm_index/types.h"

namespace kvcm::index {

struct QueryByHashRequest {
  std::string decision_id;
  std::string model_spec;
  std::vector<CandidateInput> candidates;
  bool include_ranges = true;
  std::vector<Digest32> seq_hashes;
  uint32_t block_size_override = 0;
  std::string hash_seed_override;
  std::string session_id;
  std::string branch_id;  // optional; empty -> kDefaultBranchId ("main") when session_id set
};

struct QueryByTokensRequest {
  std::string decision_id;
  std::string model_spec;
  std::vector<CandidateInput> candidates;
  bool include_ranges = true;
  std::vector<int64_t> token_ids;
  uint32_t block_size_override = 0;
  std::string hash_seed_override;
  std::string session_id;
  std::string branch_id;  // optional; empty -> kDefaultBranchId ("main") when session_id set
};

// Unified KVT management-plane index engine holding InstanceDirectory,
// per-model_spec ChunkTables, the peer SessionTable (keyed by (session_id, branch_id)),
// and the peer BranchRefTable (block-level active branch reference-count projection).
class IndexEngine {
 public:
  struct ModelDefaults {
    uint32_t block_size = 128;
    std::string hash_seed = "vllm-none-hash";
    std::string kv_dtype;
    size_t num_shards = 256;
    size_t max_chunks = 0;
    bool auto_create = true;
  };

  struct Config {
    InstanceDirectory::Config directory;
    ModelDefaults model_defaults;
    SessionTable::Config sessions;
    BranchRefTable::Config branch_refs;
    bool enable_background_gc = true;
    uint32_t gc_interval_ms = 50;
    size_t gc_batch_size = 64;
  };

  struct SessionUpsertResult {
    bool stored = false;
    bool created = false;
    bool expired_immediately = false;
    std::string branch_id;
    std::string parent_branch_id;
    uint32_t last_inst_id = kEmptyInstId;
    bool last_instance_live = false;
    uint32_t expires_at_sec = 0;
    uint32_t updated_at_sec = 0;
    size_t prefix_len = 0;
    std::vector<Digest32> zero_ref_hashes;
    std::string zero_ref_model_spec;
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

  QueryResult query_by_hash(const QueryByHashRequest& req, uint32_t now_sec = 0) const;
  QueryResult query_by_tokens(const QueryByTokensRequest& req, uint32_t now_sec = 0) const;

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
                                                  uint32_t now_sec = 0);

  SessionUpsertResult upsert_session(SessionTable::UpsertInput input,
                                     uint32_t now_sec = 0);
  SessionGetResult get_session(std::string_view session_id,
                               std::string_view branch_id = {},
                               uint32_t now_sec = 0) const;
  SessionTable::EraseResult delete_session(std::string_view session_id,
                                           std::string_view branch_id = {},
                                           uint32_t now_sec = 0);

  BranchRefTable::DrainResult drain_zero_ref(size_t max_items = 1024,
                                             std::string_view model_spec_filter = {});
  std::vector<uint32_t> get_block_ref_counts(std::string_view model_spec,
                                             const std::vector<Digest32>& digests) const;

  ChunkTable::GcStepResult run_gc_step(size_t batch_size = 64, uint32_t now_sec = 0);
  EngineStats stats() const;

  const Config& config() const noexcept { return cfg_; }
  InstanceDirectory& directory() noexcept { return directory_; }
  const InstanceDirectory& directory() const noexcept { return directory_; }
  SessionTable& sessions() noexcept { return sessions_; }
  const SessionTable& sessions() const noexcept { return sessions_; }
  BranchRefTable& branch_refs() noexcept { return branch_refs_; }
  const BranchRefTable& branch_refs() const noexcept { return branch_refs_; }

 private:
  std::shared_ptr<ChunkTable> get_or_create_model_spec(std::string_view model_spec);
  std::vector<std::shared_ptr<ChunkTable>> list_tables() const;
  void gc_loop();

  Config cfg_;
  InstanceDirectory directory_;
  BranchRefTable branch_refs_;  // must outlive sessions_
  SessionTable sessions_;
  mutable std::shared_mutex models_mu_;
  ankerl::unordered_dense::map<std::string, std::shared_ptr<ChunkTable>, StringViewHash,
                               std::equal_to<>>
      models_;

  std::atomic<bool> stop_gc_{false};
  std::mutex gc_mu_;
  std::condition_variable gc_cv_;
  std::thread gc_thread_;
  std::atomic<size_t> next_gc_model_{0};
};

}  // namespace kvcm::index
