#pragma once

#include <array>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <shared_mutex>
#include <vector>

#include "ankerl/unordered_dense.h"
#include "kvcm_index/instance_directory.h"
#include "kvcm_index/types.h"

namespace kvcm::index {

// 32-byte read-only HBM residency row aligned to 8 bytes so
// std::pair<Digest32, HbmRow> occupies exactly one 64-byte cache line.
// Stores monotonic hbm_slot_ids (from InstanceDirectory::Snapshot::live_hbm) so
// AllBlocksCleared / snapshot rebuild / publisher_id rotation invalidates an
// instance's entire HBM view in O(1) without touching ChunkTable (DRAM pool).
struct alignas(8) HbmRow {
  std::array<uint32_t, kInlineInstSlots> inline_slots{};  // 16 B: confirmed hbm_slot_ids
  std::unique_ptr<std::vector<uint32_t>> overflow;        //  8 B: sorted overflow (>4)
  uint32_t spec_slot_id = kEmptyInstId;                   //  4 B: short-TTL speculative slot
  uint16_t spec_deadline_mod = 0;  //  2 B: mod-65536 monotonic sec deadline (TTL 1..300s)
  uint8_t meta = 0;                //  1 B: low 4b inline_len (0..4), high 4b rev (0..15)
  ClockRef referenced{1};          //  1 B: mutable atomic Clock bit

  HbmRow() noexcept = default;
  ~HbmRow() noexcept = default;
  HbmRow(const HbmRow&) = delete;
  HbmRow& operator=(const HbmRow&) = delete;
  HbmRow(HbmRow&&) noexcept = default;
  HbmRow& operator=(HbmRow&&) noexcept = default;

  bool is_overflow() const noexcept { return overflow != nullptr; }
  uint8_t inline_len() const noexcept { return static_cast<uint8_t>(meta & 0x0FU); }
  void set_inline_len(uint8_t n) noexcept {
    meta = static_cast<uint8_t>((meta & 0xF0U) | (n & 0x0FU));
  }
  uint8_t revision() const noexcept { return static_cast<uint8_t>((meta >> 4) & 0x0FU); }
  void bump_revision() noexcept {
    const uint8_t next_rev = static_cast<uint8_t>((revision() + 1U) & 0x0FU);
    meta = static_cast<uint8_t>((meta & 0x0FU) | (next_rev << 4));
  }
  size_t slot_count() const noexcept {
    return overflow ? overflow->size() : static_cast<size_t>(inline_len());
  }

  bool is_spec_live(const InstanceDirectory::Snapshot& snap,
                    uint32_t now_sec) const noexcept {
    if (spec_slot_id == kEmptyInstId || !snap.is_hbm_live(spec_slot_id)) return false;
    const uint16_t rem =
        static_cast<uint16_t>(spec_deadline_mod - static_cast<uint16_t>(now_sec));
    return rem >= 1U && rem <= kMaxSpeculativeTtlSec;
  }

  bool contains_slot(uint32_t slot_id) const noexcept;
  bool has_dead_slot(const InstanceDirectory::Snapshot& snap) const noexcept;
  bool has_any_live_slot(const InstanceDirectory::Snapshot& snap) const noexcept;

  void add_slot(uint32_t slot_id, const InstanceDirectory::Snapshot& snap,
                int& delta_overflow);
  bool remove_slot(uint32_t slot_id, int& delta_overflow) noexcept;
  size_t prune_dead(const InstanceDirectory::Snapshot& snap, int& delta_overflow) noexcept;
  void set_speculative(uint32_t slot_id, uint32_t ttl_sec, uint32_t now_sec) noexcept;
  void clear_speculative_if_match(uint32_t slot_id) noexcept;
  void clear_speculative() noexcept {
    spec_slot_id = kEmptyInstId;
    spec_deadline_mod = 0;
  }

 private:
  bool compact_live(const InstanceDirectory::Snapshot& snap, uint32_t check_id,
                    size_t& removed) noexcept;
  void shrink_to_inline(int& delta_overflow) noexcept;
};

static_assert(sizeof(HbmRow) == 32, "HbmRow must be exactly 32 bytes");
static_assert(sizeof(std::pair<Digest32, HbmRow>) == 64,
              "Digest32 + HbmRow must occupy exactly one 64-byte cache line");

// Sharded read-only HBM residency table per model_spec, physically isolated from ChunkTable.
// Driven exclusively by engine KV Events (ZMQ or HTTP /hbm/events, /hbm/snapshot) and
// short-TTL Router speculative writes (/hbm/speculative).
class HbmTable {
 public:
  struct BatchWriteResult {
    size_t applied = 0;
    size_t skipped_dead = 0;
  };
  struct BatchRemoveResult {
    size_t removed = 0;
    size_t not_found = 0;
  };
  struct GcStepResult {
    size_t scanned = 0;
    size_t pruned_slot_refs = 0;
    size_t shrunk_overflows = 0;
    size_t evicted_rows = 0;
  };

  explicit HbmTable(ModelSpecConfig config);
  ~HbmTable() = default;
  HbmTable(const HbmTable&) = delete;
  HbmTable& operator=(const HbmTable&) = delete;

  const ModelSpecConfig& config() const noexcept { return config_; }
  size_t num_shards() const noexcept { return shards_.size(); }
  size_t shard_for(const Digest32& digest) const noexcept {
    return static_cast<size_t>(digest.shard_u64()) & shard_mask_;
  }

  // Probe confirmed and speculative HBM hits for a candidate list in one shared lock.
  void probe_block(const Digest32& digest,
                   const InstanceDirectory::Snapshot& snap,
                   uint32_t now_sec,
                   const uint32_t* cand_hbm_slots,
                   size_t num_cands,
                   uint8_t* confirmed_out,
                   uint8_t* speculative_out) const;

  BatchWriteResult batch_stored(const InstanceDirectory& dir,
                                uint32_t hbm_slot_id,
                                const std::vector<Digest32>& digests,
                                uint32_t now_sec);

  BatchRemoveResult batch_removed(uint32_t hbm_slot_id,
                                  const std::vector<Digest32>& digests,
                                  uint32_t now_sec);

  BatchWriteResult batch_speculative(const InstanceDirectory& dir,
                                     uint32_t hbm_slot_id,
                                     const std::vector<Digest32>& digests,
                                     uint32_t ttl_sec,
                                     bool cancel,
                                     uint32_t now_sec);

  GcStepResult gc_sweep_one_shard(const InstanceDirectory& dir,
                                  size_t batch_size,
                                  uint32_t now_sec);

  HbmTableStats stats() const;

 private:
  struct alignas(64) Shard {
    mutable std::shared_mutex mu;
    ankerl::unordered_dense::map<Digest32, HbmRow, Digest32Hash> map;
    size_t clock_hand = 0;
    std::atomic<size_t> gc_cursor{0};
    uint64_t overflow_rows = 0;
    uint64_t speculative_rows = 0;
    uint64_t clock_evictions = 0;
  };

  HbmRow& find_or_insert_locked(Shard& shard, const Digest32& digest,
                                uint32_t now_sec,
                                const InstanceDirectory::Snapshot& snap);
  size_t evict_clock_locked(Shard& shard, uint32_t now_sec,
                            const InstanceDirectory::Snapshot& snap, size_t needed);

  ModelSpecConfig config_;
  size_t shard_mask_ = 0;
  size_t max_per_shard_ = 0;
  std::vector<Shard> shards_;

  std::atomic<size_t> next_gc_shard_{0};
  std::atomic<uint64_t> gc_sweeps_{0};
  std::atomic<uint64_t> gc_pruned_slot_refs_{0};
  std::atomic<uint64_t> gc_shrunk_overflows_{0};
  std::atomic<uint64_t> gc_evicted_rows_{0};
};

}  // namespace kvcm::index
