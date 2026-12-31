#pragma once

#include <cstddef>
#include <cstdint>
#include <optional>
#include <shared_mutex>
#include <string>
#include <string_view>
#include <vector>

#include "ankerl/unordered_dense.h"
#include "kvcm_index/types.h"

namespace kvcm::index {

// Sharded factual block-level active-session reference-count table.
// Maps (model_spec, chunk_hash) -> active session ref_count (>= 1).
// Entries are erased immediately when ref_count reaches 0 so historical
// unreferenced blocks do not occupy memory in this table, while ChunkRow stays
// strictly 32 bytes. Policy/reclaim decisions belong to the upper control plane.
//
// Global lock hierarchy (strict DAG, deadlock-free):
//   1. SessionTable::Shard::mu (at most one shard)
//   2. BlockRefTable::model_intern_mu_ (leaf lookup/intern, released before shard locks)
//   3. BlockRefTable::Shard::mu (one shard at a time, ascending shard_id order)
class BlockRefTable {
 public:
  struct Config {
    size_t num_shards = 64;
  };

  BlockRefTable();
  explicit BlockRefTable(Config cfg);

  BlockRefTable(const BlockRefTable&) = delete;
  BlockRefTable& operator=(const BlockRefTable&) = delete;

  const Config& config() const noexcept { return cfg_; }

  // Increment ref_count for unique hashes in `added` (under `add_model_spec`)
  // and decrement ref_count for unique hashes in `removed` (under `remove_model_spec`).
  // Any block whose ref_count reaches 0 is immediately erased from the table.
  void apply_diff(std::string_view add_model_spec,
                  const std::vector<Digest32>& added,
                  std::string_view remove_model_spec,
                  const std::vector<Digest32>& removed);

  // Release all unique hashes held by a deleted / expired / evicted session.
  void release_refs(std::string_view model_spec,
                    const std::vector<Digest32>& hashes);

  // Query current active-session ref_count for a batch of block hashes (0 if absent).
  std::vector<uint32_t> get_ref_counts(std::string_view model_spec,
                                       const std::vector<Digest32>& digests) const;

  // Query single block ref_count (0 if absent).
  uint32_t get_ref_count(std::string_view model_spec, const Digest32& digest) const;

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

  Config cfg_;
  size_t shard_mask_ = 0;
  std::vector<Shard> shards_;

  mutable std::shared_mutex model_intern_mu_;
  ankerl::unordered_dense::map<std::string, uint32_t, StringViewHash, std::equal_to<>>
      model_to_id_;
  std::vector<std::string> id_to_model_;
};

}  // namespace kvcm::index
