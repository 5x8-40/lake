#pragma once

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <optional>
#include <shared_mutex>
#include <string>
#include <utility>
#include <vector>

#include "ankerl/unordered_dense.h"
#include "kvcm_index/instance_directory.h"
#include "kvcm_index/types.h"

namespace kvcm::index {

// Compact 32-byte row value aligned to 8 bytes so that std::pair<Digest32, ChunkRow>
// occupies exactly 64 bytes (one CPU cache line on x86_64 and Kunpeng 920 aarch64).
//
// Instance residency storage (16 B union):
// - Inline mode (flags & kRowFlagOverflow == 0): up to 4 uint32_t inst_ids directly
//   in slots_.inline_ids with zero heap allocation.
// - Overflow mode (flags & kRowFlagOverflow != 0): RAII-owned sorted heap array
//   slots_.overflow.ptr[0..len-1]. Automatically shrinks back to inline and frees
//   heap memory whenever live count drops to <= 4.
struct alignas(8) ChunkRow {
  uint32_t revision = 0;      // 4 B: monotonic CAS/ordering revision
  uint32_t deadline_sec = 0;  // 4 B: monotonic sec TTL (0 = no expiry)
  uint16_t len = 0;           // 2 B: number of stored inst_ids
  uint8_t pool_state = 0;     // 1 B: PoolState (0=Unknown, 1=Absent, 2=Present)
  uint8_t media = 0;          // 1 B: MediaMask bitmask
  uint8_t flags = 0;          // 1 B: RowFlags (bit0 = Overflow)
  ClockRef referenced{1};     // 1 B: atomic<uint8_t> Clock access mark
  uint16_t reserved = 0;      // 2 B: reserved (future hybrid-attn / SWA checkpoint)

  union Slots {
    uint32_t inline_ids[kInlineInstSlots];
    struct Overflow {
      uint32_t* ptr;
      uint32_t cap;
      uint32_t pad;
    } overflow;

    Slots() noexcept : inline_ids{0, 0, 0, 0} {}
  } slots_;  // 16 B

  ChunkRow() noexcept = default;
  ~ChunkRow() noexcept { release_overflow(); }

  ChunkRow(const ChunkRow&) = delete;
  ChunkRow& operator=(const ChunkRow&) = delete;

  ChunkRow(ChunkRow&& other) noexcept
      : revision(other.revision),
        deadline_sec(other.deadline_sec),
        len(other.len),
        pool_state(other.pool_state),
        media(other.media),
        flags(other.flags),
        referenced(other.referenced),
        reserved(other.reserved) {
    if (other.is_overflow()) {
      slots_.overflow = other.slots_.overflow;
      other.slots_.overflow = {nullptr, 0, 0};
      other.flags &= static_cast<uint8_t>(~kRowFlagOverflow);
      other.len = 0;
    } else {
      std::memcpy(slots_.inline_ids, other.slots_.inline_ids, sizeof(slots_.inline_ids));
      other.len = 0;
    }
  }

  ChunkRow& operator=(ChunkRow&& other) noexcept {
    if (this == &other) {
      return *this;
    }
    release_overflow();
    revision = other.revision;
    deadline_sec = other.deadline_sec;
    len = other.len;
    pool_state = other.pool_state;
    media = other.media;
    flags = other.flags;
    referenced = other.referenced;
    reserved = other.reserved;
    if (other.is_overflow()) {
      slots_.overflow = other.slots_.overflow;
      other.slots_.overflow = {nullptr, 0, 0};
      other.flags &= static_cast<uint8_t>(~kRowFlagOverflow);
      other.len = 0;
    } else {
      std::memcpy(slots_.inline_ids, other.slots_.inline_ids, sizeof(slots_.inline_ids));
      other.len = 0;
    }
    return *this;
  }

  bool is_overflow() const noexcept {
    return (flags & kRowFlagOverflow) != 0;
  }

  bool is_expired(uint32_t now_sec) const noexcept {
    return deadline_sec != 0 && now_sec >= deadline_sec;
  }

  PoolState get_pool_state() const noexcept {
    return static_cast<PoolState>(pool_state);
  }

  void set_pool_state(PoolState s) noexcept {
    pool_state = static_cast<uint8_t>(s);
  }

  // Read-only membership test (safe under shard shared_lock).
  bool contains_inst(uint32_t inst_id) const noexcept;

  // Read-only check whether any stored inst_id is dead according to `snap`.
  bool has_dead_inst(const InstanceDirectory::Snapshot& snap) const noexcept;

  // Read-only check whether at least one stored inst_id is live according to `snap`.
  bool has_any_live_inst(const InstanceDirectory::Snapshot& snap) const noexcept;

  // Write operations (must hold shard unique_lock):
  // Clears all instance slots, freeing overflow heap if active.
  void clear_instances() noexcept;

  // Adds `inst_id` while opportunistically overwriting/compacting dead IDs.
  // Returns true if transitioned Inline -> Overflow, or -1 if Overflow -> Inline;
  // delta_overflow is +1, -1, or 0 for shard overflow counter maintenance.
  void add_instance(uint32_t inst_id, const InstanceDirectory::Snapshot& snap,
                    int& delta_overflow);

  // Removes `inst_id` (if present) and shrinks Overflow -> Inline when len <= 4.
  // Returns true if `inst_id` was removed.
  bool remove_instance(uint32_t inst_id, int& delta_overflow) noexcept;

  // Removes all inst_ids not live in `snap`, shrinking Overflow -> Inline when len <= 4.
  // Returns number of pruned dead inst_ids.
  size_t prune_dead(const InstanceDirectory::Snapshot& snap, int& delta_overflow) noexcept;

  void release_overflow() noexcept {
    if (is_overflow()) {
      delete[] slots_.overflow.ptr;
      slots_.overflow = {nullptr, 0, 0};
      flags &= static_cast<uint8_t>(~kRowFlagOverflow);
      len = 0;
    }
  }
};

static_assert(sizeof(ChunkRow) == 32, "ChunkRow must be exactly 32 bytes");
static_assert(sizeof(std::pair<Digest32, ChunkRow>) == 64,
              "Digest32 + ChunkRow must occupy exactly one 64-byte cache line");

// Table 3: Per-layout sharded flat hash table with Clock eviction and two-phase CAS GC.
class ChunkTable {
 public:
  struct BatchReadyResult {
    size_t applied = 0;
    size_t skipped_dead = 0;
  };

  struct BatchPoolStatusResult {
    size_t applied = 0;
    size_t stale = 0;
  };

  struct BatchInvalidateResult {
    size_t updated = 0;
    size_t not_found = 0;
  };

  struct BatchRemoveResult {
    size_t removed = 0;
    size_t not_found = 0;
  };

  struct ProbeBlockResult {
    PoolState pool_state = PoolState::kUnknown;
    uint8_t media = kMediaNone;
    uint32_t revision = 0;
  };

  struct GcStepResult {
    size_t scanned = 0;
    size_t pruned_inst_refs = 0;
    size_t shrunk_overflows = 0;
    size_t evicted_rows = 0;
  };

  explicit ChunkTable(LayoutConfig config);
  ~ChunkTable() = default;

  ChunkTable(const ChunkTable&) = delete;
  ChunkTable& operator=(const ChunkTable&) = delete;

  const LayoutConfig& config() const noexcept { return config_; }
  size_t num_shards() const noexcept { return shards_.size(); }

  size_t shard_for(const Digest32& digest) const noexcept {
    return static_cast<size_t>(digest.shard_u64()) & shard_mask_;
  }

  // Zero-allocation single-block probe under shard shared_lock.
  // For each i in [0, num_cands): sets cand_local_out[i] = 1 iff cand_ids[i] != 0,
  // is live in `snap`, and is present in the non-expired row.
  ProbeBlockResult probe_block(const Digest32& digest,
                               const InstanceDirectory::Snapshot& snap,
                               uint32_t now_sec,
                               const uint32_t* cand_ids,
                               size_t num_cands,
                               uint8_t* cand_local_out) const;

  // Batch mark logical chunks READY for a single instance.
  // Groups digests by shard_id; acquires each shard unique_lock once; performs
  // secondary is_live(inst_id) verification against the latest InstanceDirectory
  // snapshot INSIDE each shard write lock before modifying any ChunkRow.
  BatchReadyResult batch_mark_ready(const InstanceDirectory& dir,
                                    uint32_t inst_id,
                                    const std::vector<Digest32>& digests,
                                    uint8_t media,
                                    uint32_t ttl_sec,
                                    uint32_t now_sec);

  // Low-frequency Admin pool status reconciliation with optional expected_revision CAS.
  BatchPoolStatusResult batch_apply_pool_status(const InstanceDirectory& dir,
                                                const std::vector<PoolStatusItem>& items,
                                                uint32_t now_sec);

  // Read-miss / single-instance invalidation: removes only `inst_id`, leaves `pool_state`
  // untouched, triggers Overflow -> Inline shrink if live count <= 4.
  BatchInvalidateResult batch_invalidate_instance(uint32_t inst_id,
                                                  const std::vector<Digest32>& digests);

  // Mooncake global `removed`: sets pool_state = Absent, media = 0, clears all instance
  // slots (freeing overflow heap), increments revision.
  BatchRemoveResult batch_remove_pool(const std::vector<Digest32>& digests,
                                      uint32_t ttl_sec,
                                      uint32_t now_sec);

  // Two-phase CAS GC step on one shard (round-robin across shards):
  // Phase 1 (shared_lock): scans up to `batch_size` rows and collects dirty (digest, revision).
  // Phase 2 (unique_lock): re-verifies revision == expected_revision against latest snapshot
  // before pruning dead inst_ids, shrinking overflows, or erasing dead/expired rows.
  GcStepResult gc_sweep_one_shard(const InstanceDirectory& dir,
                                  size_t batch_size,
                                  uint32_t now_sec);

  // Read-only revision inspection helper (useful for Admin CAS & tests).
  std::optional<uint32_t> get_revision(const Digest32& digest) const;

  TableStats stats() const;

 private:
  struct alignas(64) Shard {
    mutable std::shared_mutex mu;
    ankerl::unordered_dense::map<Digest32, ChunkRow, Digest32Hash> map;
    size_t clock_hand = 0;
    std::atomic<size_t> gc_cursor{0};
    uint64_t overflow_rows = 0;
    uint64_t clock_evictions = 0;
  };

  size_t evict_clock_locked(Shard& shard,
                            uint32_t now_sec,
                            const InstanceDirectory::Snapshot& snap,
                            size_t needed);

  LayoutConfig config_;
  size_t shard_mask_ = 0;
  size_t max_per_shard_ = 0;
  std::vector<Shard> shards_;

  std::atomic<size_t> next_gc_shard_{0};
  std::atomic<uint64_t> gc_sweeps_{0};
  std::atomic<uint64_t> gc_pruned_inst_refs_{0};
  std::atomic<uint64_t> gc_shrunk_overflows_{0};
  std::atomic<uint64_t> gc_evicted_rows_{0};
};

}  // namespace kvcm::index
