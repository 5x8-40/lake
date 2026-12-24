#pragma once

#include <atomic>
#include <cstdint>
#include <memory>
#include <mutex>
#include <string>
#include <string_view>
#include <vector>

#include "ankerl/unordered_dense.h"
#include "kvcm_index/types.h"

namespace kvcm::index {

struct InstanceRecord {
  uint32_t inst_id = kEmptyInstId;
  std::string instance_name;
  std::string incarnation;
};

struct TombstoneEntry {
  uint32_t inst_id = kEmptyInstId;
  uint32_t expire_sec = 0;
};

// Table 1: InstanceDirectory
// - Copy-On-Write immutable Snapshot swapped atomically for lock-free hot-path reads.
// - Monotonic never-reused uint32_t inst_id (0 = empty sentinel).
// - Short-term tombstone blocks lagging READY events after unregister/restart.
// - In-place restart (same instance_name, new incarnation) allocates a fresh inst_id
//   and tombstones the old ID, providing natural ABA immunity.
// - Optional atomic file persistence of next_inst_id high-water mark prevents reverse
//   ABA across index service restarts.
class InstanceDirectory {
 public:
  struct Config {
    std::string high_water_path;       // empty = no persistence
    uint32_t tombstone_ttl_sec = 300;  // 5 minutes default
  };

  struct Snapshot {
    uint64_t directory_epoch = 0;
    uint32_t next_inst_id = 1;
    uint32_t min_live_id = 0;
    uint32_t max_live_id = 0;
    bool use_bitset = false;
    std::vector<uint64_t> live_bits;
    ankerl::unordered_dense::set<uint32_t> live_set;
    ankerl::unordered_dense::map<std::string, InstanceRecord> by_name;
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

    bool is_tombstoned(uint32_t inst_id, uint32_t now_sec) const noexcept {
      auto it = tombstones.find(inst_id);
      if (it == tombstones.end()) {
        return false;
      }
      return it->second.expire_sec == 0 || now_sec < it->second.expire_sec;
    }

    CandidateStatus resolve_candidate(std::string_view instance_name,
                                      std::string_view incarnation,
                                      uint32_t& out_inst_id) const noexcept {
      out_inst_id = kEmptyInstId;
      auto it = by_name.find(std::string(instance_name));
      if (it == by_name.end()) {
        return CandidateStatus::kNotFound;
      }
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

  // Monotonic publish epoch incremented on every snapshot publish.
  // Reading this on the hot path is a single acquire-load on a shared read-only
  // cache line (no cross-NUMA spinlock or atomic RMW).
  uint64_t epoch() const noexcept {
    return epoch_.load(std::memory_order_acquire);
  }

  // Unique monotonic ID of this InstanceDirectory instance (never reused across
  // destruction/address reuse, isolating thread-local snapshot caches).
  uint64_t dir_id() const noexcept { return dir_id_; }

  // Zero-spinlock, zero-refcount-RMW hot-path snapshot access backed by a
  // thread-local cache keyed by (dir_id_, epoch_).
  // Lifetime: the returned reference remains valid until the calling thread next
  // invokes thread_local_snapshot() / snapshot() on any InstanceDirectory.
  const Snapshot& thread_local_snapshot(uint64_t* out_epoch = nullptr) const noexcept {
    return *thread_local_snapshot_ptr(out_epoch);
  }

  // Lock-free snapshot acquisition returning an owning shared_ptr (e.g. when a
  // caller needs to hold one immutable snapshot across a multi-query batch).
  std::shared_ptr<const Snapshot> snapshot() const noexcept {
    return thread_local_snapshot_ptr(nullptr);
  }

  RegisterResult register_instance(std::string_view instance_name,
                                   std::string_view incarnation);

  UnregisterResult unregister_instance(std::string_view instance_name,
                                       std::string_view incarnation = {});

  // Prune expired tombstones (optional periodic maintenance).
  size_t prune_expired_tombstones();

  uint64_t manager_epoch() const noexcept { return manager_epoch_; }

 private:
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
  std::shared_ptr<const Snapshot> snapshot_;
};

}  // namespace kvcm::index
