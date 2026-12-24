#pragma once

#include <atomic>
#include <condition_variable>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <mutex>
#include <string>
#include <string_view>
#include <thread>
#include <vector>

#include "kvcm_index/chunk_table.h"
#include "kvcm_index/instance_directory.h"
#include "kvcm_index/layout_registry.h"
#include "kvcm_index/types.h"

namespace kvcm::index {

struct QueryByHashRequest {
  std::string decision_id;
  std::string layout_id;
  std::vector<CandidateInput> candidates;
  bool include_ranges = true;
  std::vector<Digest32> seq_hashes;
  uint32_t block_size_override = 0;
  std::string hash_seed_override;
};

struct QueryByTokensRequest {
  std::string decision_id;
  std::string layout_id;
  std::vector<CandidateInput> candidates;
  bool include_ranges = true;
  std::vector<int64_t> token_ids;
  uint32_t block_size_override = 0;
  std::string hash_seed_override;
};

// Unified management-plane index engine orchestrating the three lock-free/sharded tables:
//   Table 1: InstanceDirectory (COW snapshot, monotonic u32, tombstone, high-water persistence)
//   Table 2: LayoutRegistry    (layout_id -> ChunkTable isolation)
//   Table 3: ChunkTable        (256-shard flat hash table, inline[4]+overflow, Clock + CAS GC)
class IndexEngine {
 public:
  struct Config {
    InstanceDirectory::Config directory;
    LayoutRegistry::Defaults layout_defaults;
    bool enable_background_gc = true;
    uint32_t gc_interval_ms = 50;
    size_t gc_batch_size = 64;
  };

  IndexEngine();
  explicit IndexEngine(Config cfg);
  ~IndexEngine();

  IndexEngine(const IndexEngine&) = delete;
  IndexEngine& operator=(const IndexEngine&) = delete;

  // Table 1: Instance lifecycle
  InstanceDirectory::RegisterResult register_instance(std::string_view instance_name,
                                                      std::string_view incarnation);
  InstanceDirectory::UnregisterResult unregister_instance(std::string_view instance_name,
                                                          std::string_view incarnation = {});

  // Table 2: Layout registration
  std::shared_ptr<ChunkTable> register_layout(const LayoutConfig& cfg);

  // Query APIs (de-sharded block-level prefix lengths and ranges)
  QueryResult query_by_hash(const QueryByHashRequest& req,
                            std::shared_ptr<const InstanceDirectory::Snapshot> shared_snap = nullptr,
                            uint32_t now_sec = 0) const;

  QueryResult query_by_tokens(const QueryByTokensRequest& req,
                              std::shared_ptr<const InstanceDirectory::Snapshot> shared_snap = nullptr,
                              uint32_t now_sec = 0) const;

  // Write / Update APIs (batch-first, shard-grouped)
  ChunkTable::BatchReadyResult batch_mark_ready(std::string_view layout_id,
                                                std::string_view instance_name,
                                                std::string_view incarnation,
                                                uint32_t inst_id,
                                                const std::vector<Digest32>& digests,
                                                uint8_t media = kMediaNone,
                                                uint32_t ttl_sec = 0,
                                                uint32_t* out_resolved_inst_id = nullptr,
                                                uint32_t now_sec = 0);

  ChunkTable::BatchPoolStatusResult batch_apply_pool_status(
      std::string_view layout_id,
      const std::vector<PoolStatusItem>& items,
      uint32_t now_sec = 0);

  // Delete / Invalidate APIs (batch-first, shard-grouped)
  ChunkTable::BatchInvalidateResult batch_invalidate_instance(
      std::string_view layout_id,
      std::string_view instance_name,
      std::string_view incarnation,
      uint32_t inst_id,
      const std::vector<Digest32>& digests);

  ChunkTable::BatchRemoveResult batch_remove_pool(std::string_view layout_id,
                                                  const std::vector<Digest32>& digests,
                                                  uint32_t ttl_sec = 0,
                                                  uint32_t now_sec = 0);

  // Deterministic GC step (also driven periodically by background thread when enabled).
  ChunkTable::GcStepResult run_gc_step(size_t batch_size = 64, uint32_t now_sec = 0);

  EngineStats stats() const;

  InstanceDirectory& directory() noexcept { return directory_; }
  const InstanceDirectory& directory() const noexcept { return directory_; }
  LayoutRegistry& layouts() noexcept { return layouts_; }
  const LayoutRegistry& layouts() const noexcept { return layouts_; }

 private:
  void gc_loop();

  Config cfg_;
  InstanceDirectory directory_;
  LayoutRegistry layouts_;

  std::atomic<bool> stop_gc_{false};
  std::mutex gc_mu_;
  std::condition_variable gc_cv_;
  std::thread gc_thread_;
  std::atomic<size_t> next_gc_layout_{0};
};

}  // namespace kvcm::index
