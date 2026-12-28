#pragma once

#include <atomic>
#include <cstdint>
#include <functional>
#include <memory>
#include <mutex>
#include <string>
#include <string_view>
#include <vector>

#include "ankerl/unordered_dense.h"
#include "kvcm_index/types.h"

namespace kvcm::index {

class ChunkTable;
class IndexEngine;

struct InstanceRecord {
  uint32_t inst_id = kEmptyInstId;
  std::string instance_name;
  std::string incarnation;
};

struct TombstoneEntry {
  uint32_t inst_id = kEmptyInstId;
  std::string instance_name;
  std::string incarnation;
  uint32_t expire_sec = 0;
};

// Copy-On-Write instance directory with monotonic never-reused uint32_t inst_ids,
// short-term tombstones for ABA and stale-registration isolation, optional
// high-water persistence, and an internal (dir_id_, epoch_) thread-local snapshot
// cache to avoid cross-NUMA lock contention.
class InstanceDirectory {
 public:
  struct Config {
    std::string high_water_path;       // empty = no persistence
    uint32_t tombstone_ttl_sec = 300;  // 0 = disabled, default 5 minutes
  };

  struct Snapshot {
    uint64_t directory_epoch = 0;
    uint32_t next_inst_id = 1;
    uint32_t min_live_id = 0;
    uint32_t max_live_id = 0;
    bool use_bitset = false;
    std::vector<uint64_t> live_bits;
    ankerl::unordered_dense::set<uint32_t> live_set;
    ankerl::unordered_dense::map<std::string, InstanceRecord, StringViewHash, std::equal_to<>>
        by_name;
    ankerl::unordered_dense::map<uint32_t, TombstoneEntry> tombstones;

    bool is_live(uint32_t inst_id) const noexcept {
      if (inst_id == kEmptyInstId || inst_id < min_live_id || inst_id > max_live_id) {
        return false;
      }
      if (use_bitset) {
        const uint32_t off = inst_id - min_live_id;
        return ((live_bits[off >> 6] >> (off & 63U)) & 1ULL) != 0ULL;
      }
      return live_set.contains(inst_id);
    }

    CandidateStatus resolve_candidate(std::string_view instance_name,
                                      std::string_view incarnation,
                                      uint32_t& out_inst_id) const noexcept {
      out_inst_id = kEmptyInstId;
      const auto it = by_name.find(instance_name);
      if (it == by_name.end()) return CandidateStatus::kNotFound;
      if (!incarnation.empty() && it->second.incarnation != incarnation) {
        return CandidateStatus::kIncarnationMismatch;
      }
      out_inst_id = it->second.inst_id;
      return CandidateStatus::kOk;
    }
  };

  struct RegisterResult {
    uint32_t inst_id = kEmptyInstId;
    uint32_t replaced_inst_id = kEmptyInstId;
    uint64_t directory_epoch = 0;
    bool reused_existing = false;
  };

  struct UnregisterResult {
    bool unregistered = false;
    uint32_t inst_id = kEmptyInstId;
    uint64_t directory_epoch = 0;
  };

  InstanceDirectory();
  explicit InstanceDirectory(Config cfg);

  uint64_t epoch() const noexcept { return epoch_.load(std::memory_order_acquire); }
  uint64_t dir_id() const noexcept { return dir_id_; }
  uint64_t directory_epoch() const noexcept { return borrow_tls_snapshot().directory_epoch; }

  // Safe scoped read via the thread-local snapshot cache (zero refcount traffic).
  // The callback must not invoke methods on any InstanceDirectory on the same thread.
  template <typename Fn>
  decltype(auto) with_snapshot(Fn&& fn, uint64_t* out_epoch = nullptr) const {
    return fn(borrow_tls_snapshot(out_epoch));
  }

  // Owning snapshot copy for callers that need to hold a Snapshot across calls.
  std::shared_ptr<const Snapshot> snapshot(uint64_t* out_epoch = nullptr) const noexcept {
    return thread_local_snapshot_ptr(out_epoch);
  }

  RegisterResult register_instance(std::string_view instance_name,
                                   std::string_view incarnation);
  UnregisterResult unregister_instance(std::string_view instance_name,
                                       std::string_view incarnation = {});
  size_t prune_expired_tombstones(uint32_t now_sec = 0);

 private:
  friend class ChunkTable;
  friend class IndexEngine;

  const Snapshot& borrow_tls_snapshot(uint64_t* out_epoch = nullptr) const noexcept {
    return *thread_local_snapshot_ptr(out_epoch);
  }
  const std::shared_ptr<const Snapshot>& thread_local_snapshot_ptr(
      uint64_t* out_epoch) const noexcept;
  void publish_snapshot_locked(std::shared_ptr<const Snapshot> next) noexcept;
  void load_high_water();
  void persist_high_water_locked(uint32_t next_id);
  static void rebuild_live_index(Snapshot& snap);

  Config cfg_;
  const uint64_t dir_id_;
  alignas(64) std::atomic<uint64_t> epoch_{0};
  mutable std::mutex write_mu_;
  uint64_t manager_epoch_ = 1;
  std::atomic<std::shared_ptr<const Snapshot>> snapshot_;
};

}  // namespace kvcm::index
