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

// 32-byte row aligned to 8 bytes so std::pair<Digest32, ChunkRow> occupies
// exactly one 64-byte cache line.
// - Inline mode (overflow == nullptr): up to 4 uint32_t inst_ids in inline_ids.
// - Overflow mode (overflow != nullptr): RAII-owned sorted vector<uint32_t>;
//   shrinks back to inline and releases heap storage whenever live count <= 4.
struct alignas(8) ChunkRow {
  std::array<uint32_t, kInlineInstSlots> inline_ids{};  // 16 B
  std::unique_ptr<std::vector<uint32_t>> overflow;      //  8 B
  uint32_t deadline_sec = 0;                            //  4 B: monotonic sec TTL (0 = none)
  uint8_t revision = 0;                                 //  1 B: internal GC guard
  uint8_t state_len = 0;  // low 4b: inline_len (0..4), high 4b: PoolState
  uint8_t media = 0;                                    //  1 B: MediaMask bitmask
  ClockRef referenced{1};                               //  1 B: mutable atomic Clock bit

  ChunkRow() noexcept = default;
  ~ChunkRow() noexcept = default;
  ChunkRow(const ChunkRow&) = delete;
  ChunkRow& operator=(const ChunkRow&) = delete;
  ChunkRow(ChunkRow&&) noexcept = default;
  ChunkRow& operator=(ChunkRow&&) noexcept = default;

  bool is_overflow() const noexcept { return overflow != nullptr; }
  bool is_expired(uint32_t now_sec) const noexcept {
    return deadline_sec != 0 && now_sec >= deadline_sec;
  }

  uint8_t inline_len() const noexcept { return static_cast<uint8_t>(state_len & 0x0FU); }
  void set_inline_len(uint8_t n) noexcept {
    state_len = static_cast<uint8_t>((state_len & 0xF0U) | (n & 0x0FU));
  }
  size_t instance_count() const noexcept {
    return overflow ? overflow->size() : static_cast<size_t>(inline_len());
  }

  PoolState get_pool_state() const noexcept {
    return static_cast<PoolState>((state_len >> 4) & 0x0FU);
  }
  void set_pool_state(PoolState s) noexcept {
    state_len = static_cast<uint8_t>((state_len & 0x0FU) |
                                     ((static_cast<uint8_t>(s) & 0x0FU) << 4));
  }

  bool contains_inst(uint32_t inst_id) const noexcept;
  bool has_dead_inst(const InstanceDirectory::Snapshot& snap) const noexcept;
  bool has_any_live_inst(const InstanceDirectory::Snapshot& snap) const noexcept;

  void clear_instances() noexcept;
  void add_instance(uint32_t inst_id, const InstanceDirectory::Snapshot& snap,
                    int& delta_overflow);
  bool remove_instance(uint32_t inst_id, int& delta_overflow) noexcept;
  size_t prune_dead(const InstanceDirectory::Snapshot& snap, int& delta_overflow) noexcept;

 private:
  bool compact_live(const InstanceDirectory::Snapshot& snap, uint32_t check_id,
                    size_t& removed) noexcept;
  void shrink_to_inline(int& delta_overflow) noexcept;
};

static_assert(sizeof(ChunkRow) == 32, "ChunkRow must be exactly 32 bytes");
static_assert(sizeof(std::pair<Digest32, ChunkRow>) == 64,
              "Digest32 + ChunkRow must occupy exactly one 64-byte cache line");

class ChunkTable {
 public:
  struct BatchReadyResult {
    size_t applied = 0;
    size_t skipped_dead = 0;
  };
  struct BatchPoolStatusResult {
    size_t applied = 0;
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
    uint32_t live_dram_replicas = 0;
  };
  struct GcStepResult {
    size_t scanned = 0;
    size_t pruned_inst_refs = 0;
    size_t shrunk_overflows = 0;
    size_t evicted_rows = 0;
  };

  explicit ChunkTable(ModelSpecConfig config);
  ~ChunkTable() = default;
  ChunkTable(const ChunkTable&) = delete;
  ChunkTable& operator=(const ChunkTable&) = delete;

  const ModelSpecConfig& config() const noexcept { return config_; }
  size_t num_shards() const noexcept { return shards_.size(); }
  size_t shard_for(const Digest32& digest) const noexcept {
    return static_cast<size_t>(digest.shard_u64()) & shard_mask_;
  }

  ProbeBlockResult probe_block(const Digest32& digest,
                               const InstanceDirectory::Snapshot& snap,
                               uint32_t now_sec,
                               const uint32_t* cand_ids,
                               size_t num_cands,
                               uint8_t* cand_local_out) const;

  BatchReadyResult batch_mark_ready(const InstanceDirectory& dir,
                                    uint32_t inst_id,
                                    const std::vector<Digest32>& digests,
                                    uint8_t media,
                                    uint32_t ttl_sec,
                                    uint32_t now_sec);

  BatchPoolStatusResult batch_apply_pool_status(const InstanceDirectory& dir,
                                                const std::vector<PoolStatusItem>& items,
                                                uint32_t now_sec);

  BatchInvalidateResult batch_invalidate_instance(uint32_t inst_id,
                                                  const std::vector<Digest32>& digests);

  BatchRemoveResult batch_remove_pool(const std::vector<Digest32>& digests,
                                      uint32_t ttl_sec,
                                      uint32_t now_sec,
                                      uint8_t clear_media = kMediaNone);

  GcStepResult gc_sweep_one_shard(const InstanceDirectory& dir,
                                  size_t batch_size,
                                  uint32_t now_sec);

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

  ChunkRow& find_or_insert_locked(Shard& shard, const Digest32& digest,
                                  uint32_t now_sec,
                                  const InstanceDirectory::Snapshot& snap);
  static void clear_row_instances_locked(Shard& shard, ChunkRow& row) noexcept;
  size_t evict_clock_locked(Shard& shard, uint32_t now_sec,
                            const InstanceDirectory::Snapshot& snap, size_t needed);

  ModelSpecConfig config_;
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
