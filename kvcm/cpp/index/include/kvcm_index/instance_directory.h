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
class HbmTable;
class IndexEngine;

struct InstanceRecord {
  uint32_t inst_id = kEmptyInstId;      // monotonic ID for ChunkTable (shared DRAM pool)
  uint32_t hbm_slot_id = kEmptyInstId;  // monotonic ID for HbmTable (O(1) AllBlocksCleared)
  std::string instance_name;
  std::string incarnation;
};

// Short-term blacklist entry ONLY for an old incarnation explicitly superseded
// by a newer incarnation of the same instance_name. Explicit unregister does NOT
// blacklist the incarnation so transient network flaps (<300s) can reconnect immediately.
struct ReplacedInstanceEntry {
  uint32_t inst_id = kEmptyInstId;
  std::string instance_name;
  std::string incarnation;
  uint32_t expire_sec = 0;
};

// Pure in-memory Copy-On-Write instance directory with:
// - monotonic never-reused uint32_t inst_ids (DRAM shared pool) and hbm_slot_ids (HBM),
// - per-boot random service_boot_id so callers detect index restarts and re-register,
// - short-term replaced-incarnation blacklist preventing stale-process resurrection,
// - lock-free thread-local snapshot cache on hot read paths.
class InstanceDirectory {
 public:
  struct Config {
    uint32_t replaced_blacklist_ttl_sec = 300;  // 0 = disabled, default 5 minutes
  };

  struct LiveBitset {
    uint32_t min_id = 0;
    uint32_t max_id = 0;
    bool use_bitset = false;
    std::vector<uint64_t> bits;
    ankerl::unordered_dense::set<uint32_t> set;

    bool is_live(uint32_t id) const noexcept {
      if (id == kEmptyInstId || id < min_id || id > max_id) return false;
      if (use_bitset) {
        const uint32_t off = id - min_id;
        return ((bits[off >> 6] >> (off & 63U)) & 1ULL) != 0ULL;
      }
      return set.contains(id);
    }
  };

  struct Snapshot {
    uint64_t directory_epoch = 0;
    uint32_t next_inst_id = 1;
    uint32_t next_hbm_slot_id = 1;
    LiveBitset live_dram;
    LiveBitset live_hbm;
    ankerl::unordered_dense::map<std::string, InstanceRecord, StringViewHash, std::equal_to<>>
        by_name;
    ankerl::unordered_dense::map<uint32_t, ReplacedInstanceEntry> replaced_blacklist;

    bool is_live(uint32_t inst_id) const noexcept { return live_dram.is_live(inst_id); }
    bool is_hbm_live(uint32_t hbm_slot_id) const noexcept {
      return live_hbm.is_live(hbm_slot_id);
    }

    CandidateStatus resolve_candidate(std::string_view instance_name,
                                      std::string_view incarnation,
                                      uint32_t& out_inst_id,
                                      uint32_t* out_hbm_slot_id = nullptr) const noexcept {
      out_inst_id = kEmptyInstId;
      if (out_hbm_slot_id) *out_hbm_slot_id = kEmptyInstId;
      const auto it = by_name.find(instance_name);
      if (it == by_name.end()) return CandidateStatus::kNotFound;
      if (!incarnation.empty() && it->second.incarnation != incarnation) {
        return CandidateStatus::kIncarnationMismatch;
      }
      out_inst_id = it->second.inst_id;
      if (out_hbm_slot_id) *out_hbm_slot_id = it->second.hbm_slot_id;
      return CandidateStatus::kOk;
    }
  };

  struct RegisterResult {
    uint32_t inst_id = kEmptyInstId;
    uint32_t hbm_slot_id = kEmptyInstId;
    uint32_t replaced_inst_id = kEmptyInstId;
    uint64_t directory_epoch = 0;
    bool reused_existing = false;
  };

  struct UnregisterResult {
    bool unregistered = false;
    uint32_t inst_id = kEmptyInstId;
    uint32_t hbm_slot_id = kEmptyInstId;
    uint64_t directory_epoch = 0;
  };

  struct AdvanceHbmResult {
    bool advanced = false;
    uint32_t old_hbm_slot_id = kEmptyInstId;
    uint32_t new_hbm_slot_id = kEmptyInstId;
    uint64_t directory_epoch = 0;
  };

  InstanceDirectory();
  explicit InstanceDirectory(Config cfg);

  uint64_t epoch() const noexcept { return epoch_.load(std::memory_order_acquire); }
  uint64_t dir_id() const noexcept { return dir_id_; }
  const std::string& service_boot_id() const noexcept { return service_boot_id_; }
  uint64_t directory_epoch() const noexcept { return borrow_tls_snapshot().directory_epoch; }

  template <typename Fn>
  decltype(auto) with_snapshot(Fn&& fn, uint64_t* out_epoch = nullptr) const {
    return fn(borrow_tls_snapshot(out_epoch));
  }

  std::shared_ptr<const Snapshot> snapshot(uint64_t* out_epoch = nullptr) const noexcept {
    return thread_local_snapshot_ptr(out_epoch);
  }

  RegisterResult register_instance(std::string_view instance_name,
                                   std::string_view incarnation);
  UnregisterResult unregister_instance(std::string_view instance_name,
                                       std::string_view incarnation = {});

  // O(1) HBM invalidation for AllBlocksCleared / snapshot rebuild / publisher_id rotation.
  // Swaps only hbm_slot_id while keeping DRAM inst_id completely intact.
  AdvanceHbmResult advance_hbm_epoch(std::string_view instance_name,
                                     std::string_view incarnation = {});

  size_t prune_expired_blacklist(uint32_t now_sec = 0);

 private:
  friend class ChunkTable;
  friend class HbmTable;
  friend class IndexEngine;

  const Snapshot& borrow_tls_snapshot(uint64_t* out_epoch = nullptr) const noexcept {
    return *thread_local_snapshot_ptr(out_epoch);
  }
  const std::shared_ptr<const Snapshot>& thread_local_snapshot_ptr(
      uint64_t* out_epoch) const noexcept;
  void publish_snapshot_locked(std::shared_ptr<const Snapshot> next) noexcept;
  static void rebuild_live_bitset(LiveBitset& lb);

  Config cfg_;
  const uint64_t dir_id_;
  const std::string service_boot_id_;
  alignas(64) std::atomic<uint64_t> epoch_{0};
  mutable std::mutex write_mu_;
  std::atomic<std::shared_ptr<const Snapshot>> snapshot_;
};

}  // namespace kvcm::index
