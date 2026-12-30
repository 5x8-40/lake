#pragma once

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <mutex>
#include <shared_mutex>
#include <string>
#include <string_view>
#include <vector>

#include "ankerl/unordered_dense.h"
#include "kvcm_index/types.h"

namespace kvcm::index {

// Peer sharded block-level active-session reference-count projection table.
// Maps (model_spec, chunk_hash) -> active session ref_count (> 0).
// Entries are erased immediately when ref_count reaches 0 so unreferenced cold
// chunks consume zero memory, and ChunkRow remains strictly 32 bytes.
//
// Zero-ref events act as reclaimable hints (lifting active-session protection)
// so the control plane can combine them with public-prefix protection or pool
// eviction policy before deciding whether to actively delete blocks in Mooncake.
//
// Global lock hierarchy (strict DAG, deadlock-free):
//   1. SessionTable::Shard::mu (at most one shard)
//   2. BlockRefTable::model_intern_mu_ (leaf lookup/intern, released before shard locks)
//   3. BlockRefTable::Shard::mu (one shard at a time, ascending shard_id order)
//   4. BlockRefTable::queue_mu_ (leaf bounded zero-ref hint queue, never nests shard locks)
class BlockRefTable {
 public:
  struct Config {
    size_t num_shards = 64;
    size_t max_zero_ref_queue = kDefaultZeroRefQueueCap;
  };

  struct DrainResult {
    std::vector<ZeroRefEvent> items;
    size_t remaining = 0;
    uint64_t dropped_total = 0;
  };

  BlockRefTable();
  explicit BlockRefTable(Config cfg);

  BlockRefTable(const BlockRefTable&) = delete;
  BlockRefTable& operator=(const BlockRefTable&) = delete;

  const Config& config() const noexcept { return cfg_; }

  // Increment ref_count for all unique hashes in `added` (under `add_model_spec`)
  // and decrement ref_count for all unique hashes in `removed` (under `remove_model_spec`).
  // Any block whose ref_count reaches 0 is erased immediately, appended to the
  // bounded zero-ref hint queue, and returned in the vector.
  // Callers must pass deduplicated `added` / `removed` vectors (and when
  // `add_model_spec == remove_model_spec`, disjoint sets so unchanged blocks never dip to 0).
  std::vector<Digest32> apply_diff(std::string_view add_model_spec,
                                   const std::vector<Digest32>& added,
                                   std::string_view remove_model_spec,
                                   const std::vector<Digest32>& removed,
                                   uint32_t now_sec = 0);

  // Release all unique hashes held by a deleted / expired / evicted session.
  std::vector<Digest32> release_refs(std::string_view model_spec,
                                     const std::vector<Digest32>& hashes,
                                     uint32_t now_sec = 0);

  // Query current active-session ref_count for a batch of block hashes (0 if absent).
  std::vector<uint32_t> get_ref_counts(std::string_view model_spec,
                                       const std::vector<Digest32>& digests) const;

  // Query single block ref_count (0 if absent).
  uint32_t get_ref_count(std::string_view model_spec, const Digest32& digest) const;

  // Drain up to `max_items` zero-ref reclaimable hint events (optionally filtered by
  // `model_spec`). Re-verifies current ref_count == 0 before returning and deduplicates
  // within the batch.
  DrainResult drain_zero_ref(size_t max_items = 1024,
                             std::string_view model_spec_filter = {});

  BlockRefStats stats() const;

 private:
  struct alignas(8) ModelDigestKey {
    Digest32 digest{};
    uint32_t model_id = 0;
    uint32_t pad = 0;

    bool operator==(const ModelDigestKey& o) const noexcept {
      return model_id == o.model_id && digest == o.digest;
    }
  };

  struct ModelDigestKeyHash {
    using is_avalanching = void;
    uint64_t operator()(const ModelDigestKey& k) const noexcept {
      return k.digest.prefix_u64() ^
             (static_cast<uint64_t>(k.model_id) * 0x9e3779b97f4a7c15ULL);
    }
  };

  struct alignas(64) Shard {
    mutable std::shared_mutex mu;
    ankerl::unordered_dense::map<ModelDigestKey, uint32_t, ModelDigestKeyHash> map;
  };

  size_t shard_for(uint32_t model_id, const Digest32& digest) const noexcept {
    const uint64_t h =
        digest.shard_u64() ^ (static_cast<uint64_t>(model_id) * 0xbf58476d1ce4e5b9ULL);
    return static_cast<size_t>(h & shard_mask_);
  }

  uint32_t intern_model_spec(std::string_view model_spec);
  std::optional<uint32_t> find_model_id(std::string_view model_spec) const;
  void enqueue_zero_refs(std::string_view model_spec,
                         const std::vector<Digest32>& zero_hashes,
                         uint32_t now_sec);

  Config cfg_;
  size_t shard_mask_ = 0;
  std::vector<Shard> shards_;

  mutable std::shared_mutex model_intern_mu_;
  ankerl::unordered_dense::map<std::string, uint32_t, StringViewHash, std::equal_to<>>
      model_to_id_;
  std::vector<std::string> id_to_model_;

  mutable std::mutex queue_mu_;
  std::deque<ZeroRefEvent> zero_ref_queue_;
  std::atomic<uint64_t> zero_ref_enqueued_{0};
  std::atomic<uint64_t> zero_ref_drained_{0};
  std::atomic<uint64_t> zero_ref_dropped_{0};
};

}  // namespace kvcm::index
