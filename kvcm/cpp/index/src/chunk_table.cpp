#include "kvcm_index/chunk_table.h"

#include <algorithm>
#include <cstring>
#include <limits>
#include <mutex>
#include <stdexcept>

namespace kvcm::index {

namespace {

bool is_power_of_two(size_t n) noexcept {
  return n != 0 && (n & (n - 1)) == 0;
}

void shrink_overflow_to_inline(ChunkRow& row, int& delta_overflow) noexcept {
  uint32_t tmp[kInlineInstSlots] = {0, 0, 0, 0};
  const uint16_t count = row.len;
  for (uint16_t i = 0; i < count; ++i) {
    tmp[i] = row.slots_.overflow.ptr[i];
  }
  delete[] row.slots_.overflow.ptr;
  row.flags &= static_cast<uint8_t>(~kRowFlagOverflow);
  std::memcpy(row.slots_.inline_ids, tmp, sizeof(tmp));
  row.len = count;
  delta_overflow = -1;
}

}  // namespace

bool ChunkRow::contains_inst(uint32_t inst_id) const noexcept {
  if (inst_id == kEmptyInstId || len == 0) {
    return false;
  }
  if (!is_overflow()) {
    for (uint16_t i = 0; i < len; ++i) {
      if (slots_.inline_ids[i] == inst_id) {
        return true;
      }
    }
    return false;
  }
  const uint32_t* begin = slots_.overflow.ptr;
  const uint32_t* end = begin + len;
  return std::binary_search(begin, end, inst_id);
}

bool ChunkRow::has_dead_inst(const InstanceDirectory::Snapshot& snap) const noexcept {
  if (len == 0) {
    return false;
  }
  const uint32_t* data = is_overflow() ? slots_.overflow.ptr : slots_.inline_ids;
  for (uint16_t i = 0; i < len; ++i) {
    if (!snap.is_live(data[i])) {
      return true;
    }
  }
  return false;
}

bool ChunkRow::has_any_live_inst(const InstanceDirectory::Snapshot& snap) const noexcept {
  if (len == 0) {
    return false;
  }
  const uint32_t* data = is_overflow() ? slots_.overflow.ptr : slots_.inline_ids;
  for (uint16_t i = 0; i < len; ++i) {
    if (snap.is_live(data[i])) {
      return true;
    }
  }
  return false;
}

void ChunkRow::clear_instances() noexcept {
  if (is_overflow()) {
    delete[] slots_.overflow.ptr;
    flags &= static_cast<uint8_t>(~kRowFlagOverflow);
  }
  std::memset(slots_.inline_ids, 0, sizeof(slots_.inline_ids));
  len = 0;
}

void ChunkRow::add_instance(uint32_t inst_id, const InstanceDirectory::Snapshot& snap,
                            int& delta_overflow) {
  delta_overflow = 0;
  if (inst_id == kEmptyInstId) {
    return;
  }

  if (!is_overflow()) {
    // Compact dead IDs out in-place and check for duplicate in a single 4-slot scan.
    uint16_t write_idx = 0;
    bool found = false;
    for (uint16_t i = 0; i < len; ++i) {
      const uint32_t cur = slots_.inline_ids[i];
      if (cur == inst_id) {
        found = true;
      }
      if (cur != kEmptyInstId && snap.is_live(cur)) {
        slots_.inline_ids[write_idx++] = cur;
      }
    }
    for (uint16_t i = write_idx; i < kInlineInstSlots; ++i) {
      slots_.inline_ids[i] = kEmptyInstId;
    }
    len = write_idx;
    if (found) {
      return;
    }
    if (len < kInlineInstSlots) {
      slots_.inline_ids[len++] = inst_id;
      return;
    }
    // All 4 existing slots are live -> promote to sorted heap overflow array.
    constexpr uint32_t kInitialOverflowCap = 8;
    auto* buf = new uint32_t[kInitialOverflowCap];
    for (size_t i = 0; i < kInlineInstSlots; ++i) {
      buf[i] = slots_.inline_ids[i];
    }
    buf[kInlineInstSlots] = inst_id;
    std::sort(buf, buf + kInlineInstSlots + 1);
    slots_.overflow.ptr = buf;
    slots_.overflow.cap = kInitialOverflowCap;
    slots_.overflow.pad = 0;
    len = static_cast<uint16_t>(kInlineInstSlots + 1);
    flags |= kRowFlagOverflow;
    delta_overflow = 1;
    return;
  }

  // Overflow mode: compact dead IDs (preserving sorted order) while checking membership.
  uint32_t* ptr = slots_.overflow.ptr;
  uint16_t write_idx = 0;
  bool found = false;
  for (uint16_t i = 0; i < len; ++i) {
    const uint32_t cur = ptr[i];
    if (cur == inst_id) {
      found = true;
    }
    if (snap.is_live(cur)) {
      ptr[write_idx++] = cur;
    }
  }
  len = write_idx;

  if (found) {
    if (len <= kInlineInstSlots) {
      shrink_overflow_to_inline(*this, delta_overflow);
    }
    return;
  }

  // If adding inst_id still fits inline after pruning dead IDs, shrink directly.
  if (static_cast<size_t>(len) + 1 <= kInlineInstSlots) {
    uint32_t tmp[kInlineInstSlots] = {0, 0, 0, 0};
    for (uint16_t i = 0; i < len; ++i) {
      tmp[i] = ptr[i];
    }
    tmp[len] = inst_id;
    const uint16_t new_len = static_cast<uint16_t>(len + 1);
    delete[] ptr;
    flags &= static_cast<uint8_t>(~kRowFlagOverflow);
    std::memcpy(slots_.inline_ids, tmp, sizeof(tmp));
    len = new_len;
    delta_overflow = -1;
    return;
  }

  if (len == std::numeric_limits<uint16_t>::max()) {
    return;
  }

  if (len >= slots_.overflow.cap) {
    const uint32_t new_cap =
        std::min<uint32_t>(static_cast<uint32_t>(std::numeric_limits<uint16_t>::max()),
                           slots_.overflow.cap * 2U);
    auto* new_ptr = new uint32_t[new_cap];
    std::memcpy(new_ptr, ptr, static_cast<size_t>(len) * sizeof(uint32_t));
    delete[] ptr;
    slots_.overflow.ptr = new_ptr;
    slots_.overflow.cap = new_cap;
    ptr = new_ptr;
  }

  uint32_t* pos = std::lower_bound(ptr, ptr + len, inst_id);
  const size_t idx = static_cast<size_t>(pos - ptr);
  if (idx < len) {
    std::memmove(ptr + idx + 1, ptr + idx, (len - idx) * sizeof(uint32_t));
  }
  ptr[idx] = inst_id;
  ++len;
}

bool ChunkRow::remove_instance(uint32_t inst_id, int& delta_overflow) noexcept {
  delta_overflow = 0;
  if (inst_id == kEmptyInstId || len == 0) {
    return false;
  }

  if (!is_overflow()) {
    for (uint16_t i = 0; i < len; ++i) {
      if (slots_.inline_ids[i] == inst_id) {
        slots_.inline_ids[i] = slots_.inline_ids[len - 1];
        slots_.inline_ids[len - 1] = kEmptyInstId;
        --len;
        return true;
      }
    }
    return false;
  }

  uint32_t* ptr = slots_.overflow.ptr;
  uint32_t* pos = std::lower_bound(ptr, ptr + len, inst_id);
  if (pos == ptr + len || *pos != inst_id) {
    return false;
  }
  const size_t idx = static_cast<size_t>(pos - ptr);
  if (idx + 1 < len) {
    std::memmove(ptr + idx, ptr + idx + 1, (len - idx - 1) * sizeof(uint32_t));
  }
  --len;
  if (len <= kInlineInstSlots) {
    shrink_overflow_to_inline(*this, delta_overflow);
  }
  return true;
}

size_t ChunkRow::prune_dead(const InstanceDirectory::Snapshot& snap,
                            int& delta_overflow) noexcept {
  delta_overflow = 0;
  if (len == 0) {
    return 0;
  }

  if (!is_overflow()) {
    uint16_t write_idx = 0;
    for (uint16_t i = 0; i < len; ++i) {
      const uint32_t cur = slots_.inline_ids[i];
      if (cur != kEmptyInstId && snap.is_live(cur)) {
        slots_.inline_ids[write_idx++] = cur;
      }
    }
    const size_t removed = static_cast<size_t>(len - write_idx);
    for (uint16_t i = write_idx; i < kInlineInstSlots; ++i) {
      slots_.inline_ids[i] = kEmptyInstId;
    }
    len = write_idx;
    return removed;
  }

  uint32_t* ptr = slots_.overflow.ptr;
  uint16_t write_idx = 0;
  for (uint16_t i = 0; i < len; ++i) {
    if (snap.is_live(ptr[i])) {
      ptr[write_idx++] = ptr[i];
    }
  }
  const size_t removed = static_cast<size_t>(len - write_idx);
  len = write_idx;
  if (len <= kInlineInstSlots) {
    shrink_overflow_to_inline(*this, delta_overflow);
  }
  return removed;
}

ChunkTable::ChunkTable(LayoutConfig config)
    : config_(std::move(config)),
      shards_(config_.num_shards == 0 ? 256 : config_.num_shards) {
  if (!is_power_of_two(shards_.size())) {
    throw std::invalid_argument("ChunkTable num_shards must be a power of 2");
  }
  shard_mask_ = shards_.size() - 1;
  if (config_.max_chunks > 0) {
    max_per_shard_ = (config_.max_chunks + shards_.size() - 1) / shards_.size();
  }
}

ChunkTable::ProbeBlockResult ChunkTable::probe_block(
    const Digest32& digest,
    const InstanceDirectory::Snapshot& snap,
    uint32_t now_sec,
    const uint32_t* cand_ids,
    size_t num_cands,
    uint8_t* cand_local_out) const {
  ProbeBlockResult res;
  for (size_t i = 0; i < num_cands; ++i) {
    cand_local_out[i] = 0;
  }

  const Shard& shard = shards_[shard_for(digest)];
  std::shared_lock<std::shared_mutex> lock(shard.mu);
  const auto it = shard.map.find(digest);
  if (it == shard.map.end()) {
    return res;
  }

  const ChunkRow& row = it->second;
  if (row.is_expired(now_sec)) {
    return res;
  }

  row.referenced.mark();
  res.pool_state = row.get_pool_state();
  res.media = row.media;
  res.revision = row.revision;

  if (row.len > 0 && res.pool_state == PoolState::kPresent) {
    for (size_t i = 0; i < num_cands; ++i) {
      const uint32_t cid = cand_ids[i];
      if (cid != kEmptyInstId && snap.is_live(cid) && row.contains_inst(cid)) {
        cand_local_out[i] = 1;
      }
    }
  }
  return res;
}

size_t ChunkTable::evict_clock_locked(Shard& shard,
                                      uint32_t now_sec,
                                      const InstanceDirectory::Snapshot& snap,
                                      size_t needed) {
  size_t evicted = 0;
  if (shard.map.empty() || needed == 0) {
    return 0;
  }

  const size_t max_steps = std::max<size_t>(64, shard.map.size() * 2);
  size_t steps = 0;

  while (evicted < needed && !shard.map.empty() && steps < max_steps) {
    if (shard.clock_hand >= shard.map.size()) {
      shard.clock_hand = 0;
    }
    const auto& values = shard.map.values();
    const auto& entry = values[shard.clock_hand];
    const ChunkRow& row = entry.second;

    const bool dead_or_expired =
        row.is_expired(now_sec) ||
        (row.get_pool_state() != PoolState::kPresent &&
         row.media == kMediaNone &&
         !row.has_any_live_inst(snap));

    if (dead_or_expired || row.referenced.load() == 0) {
      const Digest32 key_to_erase = entry.first;
      if (row.is_overflow() && shard.overflow_rows > 0) {
        --shard.overflow_rows;
      }
      shard.map.erase(key_to_erase);
      ++evicted;
      ++shard.clock_evictions;
      // Do not advance clock_hand because unordered_dense swap-pops the last
      // element into this slot.
    } else {
      const_cast<ChunkRow&>(row).referenced.clear();
      ++shard.clock_hand;
    }
    ++steps;
  }

  // Fallback hard eviction if all slots were referenced within max_steps.
  while (evicted < needed && !shard.map.empty()) {
    if (shard.clock_hand >= shard.map.size()) {
      shard.clock_hand = 0;
    }
    const auto& entry = shard.map.values()[shard.clock_hand];
    const Digest32 key_to_erase = entry.first;
    if (entry.second.is_overflow() && shard.overflow_rows > 0) {
      --shard.overflow_rows;
    }
    shard.map.erase(key_to_erase);
    ++evicted;
    ++shard.clock_evictions;
  }
  return evicted;
}

ChunkTable::BatchReadyResult ChunkTable::batch_mark_ready(
    const InstanceDirectory& dir,
    uint32_t inst_id,
    const std::vector<Digest32>& digests,
    uint8_t media,
    uint32_t ttl_sec,
    uint32_t now_sec) {
  BatchReadyResult res;
  if (digests.empty()) {
    return res;
  }
  if (inst_id == kEmptyInstId) {
    res.skipped_dead = digests.size();
    return res;
  }

  // Fast pre-check outside shard locks, reusing one thread-local snapshot across
  // the batch and only refreshing inside a shard write lock if dir.epoch() moved.
  uint64_t snap_epoch = 0;
  const InstanceDirectory::Snapshot* live_snap = &dir.thread_local_snapshot(&snap_epoch);
  if (!live_snap->is_live(inst_id)) {
    res.skipped_dead = digests.size();
    return res;
  }

  // Group indices by shard_id so each shard unique_lock is acquired once in
  // deterministic ascending shard order.
  std::vector<std::pair<size_t, size_t>> order;
  order.reserve(digests.size());
  for (size_t i = 0; i < digests.size(); ++i) {
    order.emplace_back(shard_for(digests[i]), i);
  }
  std::sort(order.begin(), order.end(),
            [](const auto& a, const auto& b) { return a.first < b.first; });

  size_t pos = 0;
  while (pos < order.size()) {
    const size_t sid = order[pos].first;
    size_t end = pos + 1;
    while (end < order.size() && order[end].first == sid) {
      ++end;
    }

    Shard& shard = shards_[sid];
    std::unique_lock<std::shared_mutex> lock(shard.mu);

    // Mandatory secondary liveness check inside Table 3 shard write lock:
    // steady-state cost is a single read-only acquire-load of dir.epoch().
    if (dir.epoch() != snap_epoch) {
      live_snap = &dir.thread_local_snapshot(&snap_epoch);
    }
    if (!live_snap->is_live(inst_id)) {
      res.skipped_dead += (end - pos);
      pos = end;
      continue;
    }

    for (size_t k = pos; k < end; ++k) {
      const Digest32& digest = digests[order[k].second];
      auto it = shard.map.find(digest);
      if (it == shard.map.end()) {
        if (max_per_shard_ > 0 && shard.map.size() >= max_per_shard_) {
          evict_clock_locked(shard, now_sec, *live_snap, 1);
        }
        auto [inserted_it, ok] = shard.map.try_emplace(digest);
        it = inserted_it;
      }

      ChunkRow& row = it->second;
      if (row.is_expired(now_sec)) {
        if (row.is_overflow() && shard.overflow_rows > 0) {
          --shard.overflow_rows;
        }
        row.clear_instances();
        row.set_pool_state(PoolState::kUnknown);
        row.media = kMediaNone;
      }

      int delta_overflow = 0;
      row.add_instance(inst_id, *live_snap, delta_overflow);
      if (delta_overflow > 0) {
        shard.overflow_rows += static_cast<uint64_t>(delta_overflow);
      } else if (delta_overflow < 0 && shard.overflow_rows > 0) {
        shard.overflow_rows -= static_cast<uint64_t>(-delta_overflow);
      }

      row.set_pool_state(PoolState::kPresent);
      row.media = static_cast<uint8_t>(row.media | media);
      row.deadline_sec = (ttl_sec > 0) ? (now_sec + ttl_sec) : 0;
      ++row.revision;
      row.referenced.mark();
      ++res.applied;
    }

    pos = end;
  }

  return res;
}

ChunkTable::BatchPoolStatusResult ChunkTable::batch_apply_pool_status(
    const InstanceDirectory& dir,
    const std::vector<PoolStatusItem>& items,
    uint32_t now_sec) {
  BatchPoolStatusResult res;
  if (items.empty()) {
    return res;
  }

  std::vector<std::pair<size_t, size_t>> order;
  order.reserve(items.size());
  for (size_t i = 0; i < items.size(); ++i) {
    order.emplace_back(shard_for(items[i].digest), i);
  }
  std::sort(order.begin(), order.end(),
            [](const auto& a, const auto& b) { return a.first < b.first; });

  // Reuse a single thread-local snapshot across the batch for eviction hints.
  const auto& live_snap = dir.thread_local_snapshot();

  size_t pos = 0;
  while (pos < order.size()) {
    const size_t sid = order[pos].first;
    size_t end = pos + 1;
    while (end < order.size() && order[end].first == sid) {
      ++end;
    }

    Shard& shard = shards_[sid];
    std::unique_lock<std::shared_mutex> lock(shard.mu);

    for (size_t k = pos; k < end; ++k) {
      const PoolStatusItem& item = items[order[k].second];
      auto it = shard.map.find(item.digest);
      if (item.expected_revision.has_value()) {
        if (it == shard.map.end() || it->second.revision != *item.expected_revision) {
          ++res.stale;
          continue;
        }
      } else if (it == shard.map.end()) {
        if (max_per_shard_ > 0 && shard.map.size() >= max_per_shard_) {
          evict_clock_locked(shard, now_sec, live_snap, 1);
        }
        auto [inserted_it, ok] = shard.map.try_emplace(item.digest);
        it = inserted_it;
      }

      ChunkRow& row = it->second;
      row.set_pool_state(item.pool_state);
      row.media = item.media;
      if (item.pool_state == PoolState::kAbsent) {
        if (row.is_overflow() && shard.overflow_rows > 0) {
          --shard.overflow_rows;
        }
        row.clear_instances();
      }
      if (item.ttl_sec.has_value()) {
        row.deadline_sec = (*item.ttl_sec > 0) ? (now_sec + *item.ttl_sec) : 0;
      }
      ++row.revision;
      row.referenced.mark();
      ++res.applied;
    }

    pos = end;
  }

  return res;
}

ChunkTable::BatchInvalidateResult ChunkTable::batch_invalidate_instance(
    uint32_t inst_id,
    const std::vector<Digest32>& digests) {
  BatchInvalidateResult res;
  if (digests.empty() || inst_id == kEmptyInstId) {
    res.not_found = digests.size();
    return res;
  }

  std::vector<std::pair<size_t, size_t>> order;
  order.reserve(digests.size());
  for (size_t i = 0; i < digests.size(); ++i) {
    order.emplace_back(shard_for(digests[i]), i);
  }
  std::sort(order.begin(), order.end(),
            [](const auto& a, const auto& b) { return a.first < b.first; });

  size_t pos = 0;
  while (pos < order.size()) {
    const size_t sid = order[pos].first;
    size_t end = pos + 1;
    while (end < order.size() && order[end].first == sid) {
      ++end;
    }

    Shard& shard = shards_[sid];
    std::unique_lock<std::shared_mutex> lock(shard.mu);

    for (size_t k = pos; k < end; ++k) {
      const Digest32& digest = digests[order[k].second];
      auto it = shard.map.find(digest);
      if (it == shard.map.end()) {
        ++res.not_found;
        continue;
      }
      ChunkRow& row = it->second;
      int delta_overflow = 0;
      if (row.remove_instance(inst_id, delta_overflow)) {
        if (delta_overflow < 0 && shard.overflow_rows > 0) {
          shard.overflow_rows -= static_cast<uint64_t>(-delta_overflow);
        }
        // Intentionally preserve pool_state: read-miss on one instance does not
        // invalidate other replicas in the shared pool.
        ++row.revision;
        ++res.updated;
      } else {
        ++res.not_found;
      }
    }

    pos = end;
  }

  return res;
}

ChunkTable::BatchRemoveResult ChunkTable::batch_remove_pool(
    const std::vector<Digest32>& digests,
    uint32_t ttl_sec,
    uint32_t now_sec) {
  BatchRemoveResult res;
  if (digests.empty()) {
    return res;
  }

  std::vector<std::pair<size_t, size_t>> order;
  order.reserve(digests.size());
  for (size_t i = 0; i < digests.size(); ++i) {
    order.emplace_back(shard_for(digests[i]), i);
  }
  std::sort(order.begin(), order.end(),
            [](const auto& a, const auto& b) { return a.first < b.first; });

  size_t pos = 0;
  while (pos < order.size()) {
    const size_t sid = order[pos].first;
    size_t end = pos + 1;
    while (end < order.size() && order[end].first == sid) {
      ++end;
    }

    Shard& shard = shards_[sid];
    std::unique_lock<std::shared_mutex> lock(shard.mu);

    for (size_t k = pos; k < end; ++k) {
      const Digest32& digest = digests[order[k].second];
      auto it = shard.map.find(digest);
      if (it == shard.map.end()) {
        ++res.not_found;
        continue;
      }
      ChunkRow& row = it->second;
      if (row.is_overflow() && shard.overflow_rows > 0) {
        --shard.overflow_rows;
      }
      row.clear_instances();
      row.set_pool_state(PoolState::kAbsent);
      row.media = kMediaNone;
      row.deadline_sec = (ttl_sec > 0) ? (now_sec + ttl_sec) : 0;
      ++row.revision;
      ++res.removed;
    }

    pos = end;
  }

  return res;
}

ChunkTable::GcStepResult ChunkTable::gc_sweep_one_shard(
    const InstanceDirectory& dir,
    size_t batch_size,
    uint32_t now_sec) {
  GcStepResult res;
  if (batch_size == 0) {
    return res;
  }

  const size_t sid = next_gc_shard_.fetch_add(1, std::memory_order_relaxed) & shard_mask_;
  Shard& shard = shards_[sid];

  struct DirtyCandidate {
    Digest32 digest;
    uint32_t expected_revision;
  };
  std::vector<DirtyCandidate> dirty;

  // Phase 1: Inspect under shared_lock so clean shards take zero write-lock contention.
  {
    std::shared_lock<std::shared_mutex> lock(shard.mu);
    const size_t total = shard.map.size();
    if (total == 0) {
      gc_sweeps_.fetch_add(1, std::memory_order_relaxed);
      return res;
    }
    const auto& snap = dir.thread_local_snapshot();
    const auto& values = shard.map.values();
    size_t cursor = shard.gc_cursor.load(std::memory_order_relaxed) % total;
    const size_t to_scan = std::min(batch_size, total);
    dirty.reserve(std::min<size_t>(to_scan, 32));

    for (size_t i = 0; i < to_scan; ++i) {
      const auto& entry = values[cursor];
      const ChunkRow& row = entry.second;
      const bool expired = row.is_expired(now_sec);
      const bool dead_refs = row.has_dead_inst(snap);
      const bool dead_row = (row.len == 0 &&
                             row.get_pool_state() != PoolState::kPresent &&
                             row.media == kMediaNone);
      if (expired || dead_refs || dead_row) {
        dirty.push_back(DirtyCandidate{entry.first, row.revision});
      }
      cursor = (cursor + 1 == total) ? 0 : (cursor + 1);
      ++res.scanned;
    }
    shard.gc_cursor.store(cursor, std::memory_order_relaxed);
  }

  // Phase 2: Acquire unique_lock ONLY when dirty rows exist (zero write contention on clean shards).
  if (!dirty.empty()) {
    std::unique_lock<std::shared_mutex> lock(shard.mu);
    const auto& latest_snap = dir.thread_local_snapshot();
    for (const auto& cand : dirty) {
      auto it = shard.map.find(cand.digest);
      if (it == shard.map.end() || it->second.revision != cand.expected_revision) {
        // Concurrent write updated this row; abort cleanup for this key (CAS guard).
        continue;
      }
      ChunkRow& row = it->second;
      if (row.is_expired(now_sec)) {
        if (row.is_overflow() && shard.overflow_rows > 0) {
          --shard.overflow_rows;
        }
        shard.map.erase(it);
        ++res.evicted_rows;
        continue;
      }

      int delta_overflow = 0;
      const size_t pruned = row.prune_dead(latest_snap, delta_overflow);
      res.pruned_inst_refs += pruned;
      if (delta_overflow < 0) {
        if (shard.overflow_rows > 0) {
          --shard.overflow_rows;
        }
        ++res.shrunk_overflows;
      }

      if (row.len == 0 &&
          row.get_pool_state() != PoolState::kPresent &&
          row.media == kMediaNone) {
        shard.map.erase(it);
        ++res.evicted_rows;
      } else if (pruned > 0) {
        ++row.revision;
      }
    }
  }

  gc_sweeps_.fetch_add(1, std::memory_order_relaxed);
  gc_pruned_inst_refs_.fetch_add(res.pruned_inst_refs, std::memory_order_relaxed);
  gc_shrunk_overflows_.fetch_add(res.shrunk_overflows, std::memory_order_relaxed);
  gc_evicted_rows_.fetch_add(res.evicted_rows, std::memory_order_relaxed);
  return res;
}

std::optional<uint32_t> ChunkTable::get_revision(const Digest32& digest) const {
  const Shard& shard = shards_[shard_for(digest)];
  std::shared_lock<std::shared_mutex> lock(shard.mu);
  const auto it = shard.map.find(digest);
  if (it == shard.map.end()) {
    return std::nullopt;
  }
  return it->second.revision;
}

TableStats ChunkTable::stats() const {
  TableStats s;
  s.layout_id = config_.layout_id;
  for (const auto& shard : shards_) {
    std::shared_lock<std::shared_mutex> lock(shard.mu);
    const uint64_t n = shard.map.size();
    s.total_chunks += n;
    s.overflow_chunks += shard.overflow_rows;
    s.inline_chunks += (n >= shard.overflow_rows) ? (n - shard.overflow_rows) : 0;
    s.clock_evictions += shard.clock_evictions;
  }
  s.gc_sweeps = gc_sweeps_.load(std::memory_order_relaxed);
  s.gc_pruned_inst_refs = gc_pruned_inst_refs_.load(std::memory_order_relaxed);
  s.gc_shrunk_overflows = gc_shrunk_overflows_.load(std::memory_order_relaxed);
  s.gc_evicted_rows = gc_evicted_rows_.load(std::memory_order_relaxed);
  return s;
}

}  // namespace kvcm::index
