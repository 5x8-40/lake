#pragma once

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <functional>
#include <optional>
#include <shared_mutex>
#include <string>
#include <string_view>
#include <vector>

#include "ankerl/unordered_dense.h"
#include "kvcm_index/branch_ref_table.h"
#include "kvcm_index/instance_directory.h"
#include "kvcm_index/types.h"

namespace kvcm::index {

// Sharded peer table inside the unified KVT management-plane index storing
// per-(session_id, branch_id) affinity, lifecycle state, fork lineage,
// context_version, retention hints, and deduplicated prefix block anchors.
// Synchronizes block-level reference-count deltas into the peer BranchRefTable
// without enlarging the 32-byte ChunkRow.
class SessionTable {
 public:
  struct Config {
    size_t num_shards = 64;
    size_t max_sessions = 100000;
    uint32_t default_ttl_sec = 3600;
  };

  struct UpsertInput {
    std::string session_id;
    std::string branch_id;         // empty -> kDefaultBranchId ("main")
    std::string parent_branch_id;  // optional fork parent branch
    std::string model_spec;
    std::string last_instance_name;
    uint32_t last_inst_id = kEmptyInstId;
    uint32_t context_version = 0;
    SessionState state = SessionState::kActive;
    uint32_t eta_ms = 0;
    float reuse_prob = 0.0f;
    std::optional<uint32_t> ttl_sec;  // nullopt -> default_ttl_sec; 0 -> expire immediately
    std::optional<Digest32> frontier_hash;
    std::vector<Digest32> prefix_hashes;
  };

  struct UpsertResult {
    bool stored = false;
    bool created = false;
    bool expired_immediately = false;
    std::string branch_id;
    std::string parent_branch_id;
    uint32_t last_inst_id = kEmptyInstId;
    uint32_t expires_at_sec = 0;
    uint32_t updated_at_sec = 0;
    size_t prefix_len = 0;
    std::vector<Digest32> zero_ref_hashes;
    std::string zero_ref_model_spec;
  };

  struct EraseResult {
    bool deleted = false;
    std::string branch_id;
    std::vector<Digest32> zero_ref_hashes;
  };

  struct GcStepResult {
    size_t shard_idx = 0;
    size_t scanned = 0;
    size_t evicted_sessions = 0;
    size_t zero_ref_blocks = 0;
  };

  SessionTable();
  explicit SessionTable(Config cfg, BranchRefTable* branch_refs = nullptr);

  SessionTable(const SessionTable&) = delete;
  SessionTable& operator=(const SessionTable&) = delete;

  const Config& config() const noexcept { return cfg_; }

  UpsertResult upsert(UpsertInput input, uint32_t now_sec = 0);

  std::optional<SessionRecord> get(std::string_view session_id,
                                   std::string_view branch_id = {},
                                   uint32_t now_sec = 0) const;

  SessionView get_view(std::string_view session_id,
                       std::string_view branch_id,
                       const InstanceDirectory::Snapshot& snap,
                       uint32_t now_sec = 0) const;

  EraseResult erase(std::string_view session_id,
                    std::string_view branch_id = {},
                    uint32_t now_sec = 0);

  GcStepResult gc_sweep_one_shard(size_t batch_size = 64, uint32_t now_sec = 0);

  SessionStats stats() const;

 private:
  struct SessionBranchKey {
    std::string session_id;
    std::string branch_id;

    bool operator==(const SessionBranchKey& o) const noexcept {
      return session_id == o.session_id && branch_id == o.branch_id;
    }
  };

  struct SessionBranchKeyRef {
    std::string_view session_id;
    std::string_view branch_id;
  };

  struct SessionBranchKeyHash {
    using is_transparent = void;
    using is_avalanching = void;

    static uint64_t hash_pair(std::string_view sid, std::string_view bid) noexcept {
      const uint64_t h1 = ankerl::unordered_dense::hash<std::string_view>{}(sid);
      const uint64_t h2 = ankerl::unordered_dense::hash<std::string_view>{}(bid);
      const uint64_t mixed = h1 ^ (h2 + 0x9e3779b97f4a7c15ULL + (h1 << 6) + (h1 >> 2));
      return ankerl::unordered_dense::hash<uint64_t>{}(mixed);
    }
    uint64_t operator()(const SessionBranchKey& k) const noexcept {
      return hash_pair(k.session_id, k.branch_id);
    }
    uint64_t operator()(const SessionBranchKeyRef& k) const noexcept {
      return hash_pair(k.session_id, k.branch_id);
    }
  };

  struct SessionBranchKeyEq {
    using is_transparent = void;
    bool operator()(const SessionBranchKey& a, const SessionBranchKey& b) const noexcept {
      return a.session_id == b.session_id && a.branch_id == b.branch_id;
    }
    bool operator()(const SessionBranchKey& a, const SessionBranchKeyRef& b) const noexcept {
      return a.session_id == b.session_id && a.branch_id == b.branch_id;
    }
    bool operator()(const SessionBranchKeyRef& a, const SessionBranchKey& b) const noexcept {
      return a.session_id == b.session_id && a.branch_id == b.branch_id;
    }
  };

  struct Entry {
    SessionRecord record;
    ClockRef referenced{1};
  };

  struct alignas(64) Shard {
    mutable std::shared_mutex mu;
    ankerl::unordered_dense::map<SessionBranchKey, Entry, SessionBranchKeyHash,
                                 SessionBranchKeyEq>
        map;
    size_t clock_hand = 0;
    std::atomic<size_t> gc_cursor{0};
    uint64_t clock_evictions = 0;
    std::atomic<uint64_t> gc_sweeps{0};
    uint64_t gc_evicted_sessions = 0;
  };

  static std::string_view normalize_branch_id(std::string_view branch_id) noexcept {
    return branch_id.empty() ? kDefaultBranchId : branch_id;
  }

  size_t shard_for(std::string_view session_id, std::string_view branch_id) const noexcept {
    const uint64_t h = SessionBranchKeyHash::hash_pair(session_id, branch_id);
    return static_cast<size_t>((h >> 16) & shard_mask_);
  }

  static bool is_expired(const SessionRecord& rec, uint32_t now_sec) noexcept {
    return rec.expires_at_sec != 0 && now_sec >= rec.expires_at_sec;
  }

  void evict_clock_locked(Shard& shard, uint32_t now_sec);

  Config cfg_;
  BranchRefTable* branch_refs_ = nullptr;
  size_t shard_mask_ = 0;
  size_t max_per_shard_ = 0;
  std::vector<Shard> shards_;
  std::atomic<size_t> next_gc_shard_{0};
};

}  // namespace kvcm::index
