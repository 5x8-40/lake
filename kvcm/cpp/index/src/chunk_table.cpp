#include "kvcm_index/chunk_table.h"

#include <algorithm>
#include <mutex>
#include <stdexcept>
#include <utility>

namespace kvcm::index {

namespace {

bool is_power_of_two(size_t n) noexcept {
  return n != 0 && (n & (n - 1)) == 0;
}

template <typename ShardFn, typename GroupFn>
void for_each_shard_group(size_t count, ShardFn&& shard_of, GroupFn&& fn) {
  std::vector<std::pair<size_t, size_t>> order;
  order.reserve(count);
  for (size_t i = 0; i < count; ++i) order.emplace_back(shard_of(i), i);
  std::sort(order.begin(), order.end(),
            [](const auto& a, const auto& b) { return a.first < b.first; });
  for (size_t pos = 0; pos < order.size();) {
    const size_t sid = order[pos].first;
    size_t end = pos + 1;
    while (end < order.size() && order[end].first == sid) ++end;
    fn(sid, order, pos, end);
    pos = end;
  }
}

void adjust_overflow_count(uint64_t& counter, int delta) noexcept {
  if (delta > 0) {
    counter += static_cast<uint64_t>(delta);
  } else if (delta < 0 && counter > 0) {
    counter -= std::min(counter, static_cast<uint64_t>(-delta));
  }
}

bool has_unexpired_negative_cache(const ChunkRow& row, uint32_t now_sec) noexcept {
  return row.get_pool_state() == PoolState::kAbsent &&
         row.deadline_sec != 0 && !row.is_expired(now_sec);
}

bool is_reclaimable_row(const ChunkRow& row, uint32_t now_sec) noexcept {
  if (has_unexpired_negative_cache(row, now_sec)) return false;
  return row.instance_count() == 0 &&
         row.get_pool_state() != PoolState::kPresent &&
         row.media == kMediaNone;
}

}  // namespace

void ChunkRow::shrink_to_inline(int& delta_overflow) noexcept {
  inline_ids.fill(kEmptyInstId);
  const size_t n = overflow->size();
  for (size_t i = 0; i < n; ++i) inline_ids[i] = (*overflow)[i];
  set_inline_len(static_cast<uint8_t>(n));
  overflow.reset();
  delta_overflow = -1;
}

bool ChunkRow::contains_inst(uint32_t inst_id) const noexcept {
  if (inst_id == kEmptyInstId) return false;
  if (!overflow) {
    const uint8_t n = inline_len();
    for (uint8_t i = 0; i < n; ++i) {
      if (inline_ids[i] == inst_id) return true;
    }
    return false;
  }
  return std::binary_search(overflow->begin(), overflow->end(), inst_id);
}

bool ChunkRow::has_dead_inst(const InstanceDirectory::Snapshot& snap) const noexcept {
  const uint32_t* p = overflow ? overflow->data() : inline_ids.data();
  const size_t n = instance_count();
  for (size_t i = 0; i < n; ++i) {
    if (!snap.is_live(p[i])) return true;
  }
  return false;
}

bool ChunkRow::has_any_live_inst(const InstanceDirectory::Snapshot& snap) const noexcept {
  const uint32_t* p = overflow ? overflow->data() : inline_ids.data();
  const size_t n = instance_count();
  for (size_t i = 0; i < n; ++i) {
    if (snap.is_live(p[i])) return true;
  }
  return false;
}

void ChunkRow::clear_instances() noexcept {
  overflow.reset();
  inline_ids.fill(kEmptyInstId);
  set_inline_len(0);
}

bool ChunkRow::compact_live(const InstanceDirectory::Snapshot& snap,
                            uint32_t check_id, size_t& removed) noexcept {
  bool found = false;
  if (!overflow) {
    const uint8_t n = inline_len();
    uint8_t w = 0;
    for (uint8_t i = 0; i < n; ++i) {
      const uint32_t cur = inline_ids[i];
      if (cur == check_id) found = true;
      if (cur != kEmptyInstId && snap.is_live(cur)) inline_ids[w++] = cur;
    }
    for (size_t i = w; i < kInlineInstSlots; ++i) inline_ids[i] = kEmptyInstId;
    set_inline_len(w);
    removed = static_cast<size_t>(n - w);
    return found;
  }
  auto& vec = *overflow;
  const size_t before = vec.size();
  size_t w = 0;
  for (uint32_t cur : vec) {
    if (cur == check_id) found = true;
    if (snap.is_live(cur)) vec[w++] = cur;
  }
  vec.resize(w);
  removed = before - w;
  return found;
}

void ChunkRow::add_instance(uint32_t inst_id, const InstanceDirectory::Snapshot& snap,
                            int& delta_overflow) {
  delta_overflow = 0;
  if (inst_id == kEmptyInstId || !snap.is_live(inst_id)) return;

  size_t ignored = 0;
  const bool found = compact_live(snap, inst_id, ignored);
  if (!overflow) {
    if (found) return;
    const uint8_t n = inline_len();
    if (n < kInlineInstSlots) {
      inline_ids[n] = inst_id;
      set_inline_len(static_cast<uint8_t>(n + 1));
      return;
    }
    auto vec = std::make_unique<std::vector<uint32_t>>();
    vec->reserve(8);
    vec->insert(vec->end(), inline_ids.begin(), inline_ids.end());
    vec->push_back(inst_id);
    std::sort(vec->begin(), vec->end());
    inline_ids.fill(kEmptyInstId);
    set_inline_len(0);
    overflow = std::move(vec);
    delta_overflow = 1;
    return;
  }

  auto& vec = *overflow;
  if (found) {
    if (vec.size() <= kInlineInstSlots) shrink_to_inline(delta_overflow);
    return;
  }
  if (vec.size() + 1 <= kInlineInstSlots) {
    vec.push_back(inst_id);
    shrink_to_inline(delta_overflow);
    return;
  }
  vec.insert(std::lower_bound(vec.begin(), vec.end(), inst_id), inst_id);
}

bool ChunkRow::remove_instance(uint32_t inst_id, int& delta_overflow) noexcept {
  delta_overflow = 0;
  if (inst_id == kEmptyInstId) return false;
  if (!overflow) {
    const uint8_t n = inline_len();
    for (uint8_t i = 0; i < n; ++i) {
      if (inline_ids[i] == inst_id) {
        inline_ids[i] = inline_ids[n - 1];
        inline_ids[n - 1] = kEmptyInstId;
        set_inline_len(static_cast<uint8_t>(n - 1));
        return true;
      }
    }
    return false;
  }
  auto& vec = *overflow;
  auto it = std::lower_bound(vec.begin(), vec.end(), inst_id);
  if (it == vec.end() || *it != inst_id) return false;
  vec.erase(it);
  if (vec.size() <= kInlineInstSlots) shrink_to_inline(delta_overflow);
  return true;
}

size_t ChunkRow::prune_dead(const InstanceDirectory::Snapshot& snap,
                            int& delta_overflow) noexcept {
  delta_overflow = 0;
  size_t removed = 0;
  compact_live(snap, kEmptyInstId, removed);
  if (overflow && overflow->size() <= kInlineInstSlots) shrink_to_inline(delta_overflow);
  return removed;
}

ChunkTable::ChunkTable(ModelSpecConfig config) : config_(std::move(config)) {
  const size_t n_shards = (config_.num_shards == 0) ? 256 : config_.num_shards;
  if (!is_power_of_two(n_shards) || n_shards > kMaxShards) {
    throw std::invalid_argument(
        "ChunkTable num_shards must be a power of 2 in [1, 65536]");
  }
  shards_ = std::vector<Shard>(n_shards);
  shard_mask_ = shards_.size() - 1;
  if (config_.max_chunks > 0) {
    max_per_shard_ = 1 + (config_.max_chunks - 1) / shards_.size();
  }
}

ChunkRow& ChunkTable::find_or_insert_locked(Shard& shard, const Digest32& digest,
                                            uint32_t now_sec,
                                            const InstanceDirectory::Snapshot& snap) {
  auto it = shard.map.find(digest);
  if (it == shard.map.end()) {
    if (max_per_shard_ > 0 && shard.map.size() >= max_per_shard_) {
      evict_clock_locked(shard, now_sec, snap, 1);
    }
    it = shard.map.try_emplace(digest).first;
  }
  return it->second;
}

void ChunkTable::clear_row_instances_locked(Shard& shard, ChunkRow& row) noexcept {
  if (row.is_overflow() && shard.overflow_rows > 0) --shard.overflow_rows;
  row.clear_instances();
}

ChunkTable::ProbeBlockResult ChunkTable::probe_block(
    const Digest32& digest, const InstanceDirectory::Snapshot& snap,
    uint32_t now_sec, const uint32_t* cand_ids, size_t num_cands,
    uint8_t* cand_local_out) const {
  ProbeBlockResult res;
  for (size_t i = 0; i < num_cands; ++i) cand_local_out[i] = 0;

  const Shard& shard = shards_[shard_for(digest)];
  std::shared_lock<std::shared_mutex> lock(shard.mu);
  const auto it = shard.map.find(digest);
  if (it == shard.map.end()) return res;

  const ChunkRow& row = it->second;
  if (row.is_expired(now_sec)) {
    // DRAM pool state expired; keep surviving shared L2 media bits visible.
    if (row.media != kMediaNone) {
      row.referenced.mark();
      res.media = row.media;
    }
    return res;
  }

  row.referenced.mark();
  res.pool_state = row.get_pool_state();
  res.media = row.media;

  if (row.instance_count() > 0 && res.pool_state == PoolState::kPresent) {
    const uint32_t* p = row.overflow ? row.overflow->data() : row.inline_ids.data();
    const size_t cnt = row.instance_count();
    uint32_t live_cnt = 0;
    for (size_t k = 0; k < cnt; ++k) {
      if (snap.is_live(p[k])) ++live_cnt;
    }
    res.live_dram_replicas = live_cnt;
    for (size_t i = 0; i < num_cands; ++i) {
      const uint32_t cid = cand_ids[i];
      if (cid != kEmptyInstId && snap.is_live(cid) && row.contains_inst(cid)) {
        cand_local_out[i] = 1;
      }
    }
  }
  return res;
}

size_t ChunkTable::evict_clock_locked(Shard& shard, uint32_t now_sec,
                                      const InstanceDirectory::Snapshot& snap,
                                      size_t needed) {
  if (shard.map.empty() || needed == 0) return 0;
  size_t evicted = 0;
  auto erase_at_hand = [&]() {
    const auto& entry = shard.map.values()[shard.clock_hand];
    const Digest32 key = entry.first;
    if (entry.second.is_overflow() && shard.overflow_rows > 0) --shard.overflow_rows;
    shard.map.erase(key);
    ++evicted;
    ++shard.clock_evictions;
  };

  const size_t max_steps = std::max<size_t>(64, shard.map.size() * 2);
  for (size_t steps = 0; evicted < needed && !shard.map.empty() && steps < max_steps; ++steps) {
    if (shard.clock_hand >= shard.map.size()) shard.clock_hand = 0;
    const ChunkRow& row = shard.map.values()[shard.clock_hand].second;
    const bool dead = (row.is_expired(now_sec) && row.media == kMediaNone) ||
                      (!has_unexpired_negative_cache(row, now_sec) &&
                       row.get_pool_state() != PoolState::kPresent &&
                       row.media == kMediaNone && !row.has_any_live_inst(snap));
    if (dead || row.referenced.load() == 0) {
      erase_at_hand();
    } else {
      row.referenced.clear();
      ++shard.clock_hand;
    }
  }
  while (evicted < needed && !shard.map.empty()) {
    if (shard.clock_hand >= shard.map.size()) shard.clock_hand = 0;
    erase_at_hand();
  }
  return evicted;
}

ChunkTable::BatchReadyResult ChunkTable::batch_mark_ready(
    const InstanceDirectory& dir, uint32_t inst_id,
    const std::vector<Digest32>& digests, uint8_t media,
    uint32_t ttl_sec, uint32_t now_sec) {
  BatchReadyResult res;
  if (digests.empty()) return res;
  uint64_t snap_epoch = 0;
  const auto* live_snap = &dir.borrow_tls_snapshot(&snap_epoch);
  if (inst_id == kEmptyInstId || !live_snap->is_live(inst_id)) {
    res.skipped_dead = digests.size();
    return res;
  }

  for_each_shard_group(
      digests.size(), [&](size_t i) { return shard_for(digests[i]); },
      [&](size_t sid, const auto& order, size_t pos, size_t end) {
        Shard& shard = shards_[sid];
        std::unique_lock<std::shared_mutex> lock(shard.mu);
        if (dir.epoch() != snap_epoch) live_snap = &dir.borrow_tls_snapshot(&snap_epoch);
        if (!live_snap->is_live(inst_id)) {
          res.skipped_dead += (end - pos);
          return;
        }
        for (size_t k = pos; k < end; ++k) {
          ChunkRow& row =
              find_or_insert_locked(shard, digests[order[k].second], now_sec, *live_snap);
          if (row.is_expired(now_sec)) {
            clear_row_instances_locked(shard, row);
            row.set_pool_state(PoolState::kUnknown);
            row.deadline_sec = 0;
          }
          int delta_overflow = 0;
          row.add_instance(inst_id, *live_snap, delta_overflow);
          adjust_overflow_count(shard.overflow_rows, delta_overflow);
          row.set_pool_state(PoolState::kPresent);
          row.media = static_cast<uint8_t>(row.media | media);
          row.deadline_sec = (ttl_sec > 0) ? saturating_add_u32(now_sec, ttl_sec) : 0;
          ++row.revision;
          row.referenced.mark();
          ++res.applied;
        }
      });
  return res;
}

ChunkTable::BatchPoolStatusResult ChunkTable::batch_apply_pool_status(
    const InstanceDirectory& dir, const std::vector<PoolStatusItem>& items,
    uint32_t now_sec) {
  BatchPoolStatusResult res;
  if (items.empty()) return res;
  const auto& live_snap = dir.borrow_tls_snapshot();

  for_each_shard_group(
      items.size(), [&](size_t i) { return shard_for(items[i].digest); },
      [&](size_t sid, const auto& order, size_t pos, size_t end) {
        Shard& shard = shards_[sid];
        std::unique_lock<std::shared_mutex> lock(shard.mu);
        for (size_t k = pos; k < end; ++k) {
          const PoolStatusItem& item = items[order[k].second];
          ChunkRow& row = find_or_insert_locked(shard, item.digest, now_sec, live_snap);
          if (row.is_expired(now_sec)) {
            clear_row_instances_locked(shard, row);
            row.set_pool_state(PoolState::kUnknown);
            row.media = kMediaNone;
            row.deadline_sec = 0;
          }
          row.set_pool_state(item.pool_state);
          row.media = item.media;
          if (item.pool_state != PoolState::kPresent) clear_row_instances_locked(shard, row);
          if (item.ttl_sec.has_value()) {
            row.deadline_sec =
                (*item.ttl_sec > 0) ? saturating_add_u32(now_sec, *item.ttl_sec) : 0;
          }
          ++row.revision;
          row.referenced.mark();
          ++res.applied;
        }
      });
  return res;
}

ChunkTable::BatchInvalidateResult ChunkTable::batch_invalidate_instance(
    uint32_t inst_id, const std::vector<Digest32>& digests) {
  BatchInvalidateResult res;
  if (digests.empty() || inst_id == kEmptyInstId) {
    res.not_found = digests.size();
    return res;
  }
  for_each_shard_group(
      digests.size(), [&](size_t i) { return shard_for(digests[i]); },
      [&](size_t sid, const auto& order, size_t pos, size_t end) {
        Shard& shard = shards_[sid];
        std::unique_lock<std::shared_mutex> lock(shard.mu);
        for (size_t k = pos; k < end; ++k) {
          auto it = shard.map.find(digests[order[k].second]);
          int delta_overflow = 0;
          if (it != shard.map.end() && it->second.remove_instance(inst_id, delta_overflow)) {
            adjust_overflow_count(shard.overflow_rows, delta_overflow);
            ++it->second.revision;
            ++res.updated;
          } else {
            ++res.not_found;
          }
        }
      });
  return res;
}

ChunkTable::BatchRemoveResult ChunkTable::batch_remove_pool(
    const std::vector<Digest32>& digests, uint32_t ttl_sec, uint32_t now_sec,
    uint8_t clear_media) {
  BatchRemoveResult res;
  if (digests.empty()) return res;
  for_each_shard_group(
      digests.size(), [&](size_t i) { return shard_for(digests[i]); },
      [&](size_t sid, const auto& order, size_t pos, size_t end) {
        Shard& shard = shards_[sid];
        std::unique_lock<std::shared_mutex> lock(shard.mu);
        for (size_t k = pos; k < end; ++k) {
          auto it = shard.map.find(digests[order[k].second]);
          if (it == shard.map.end()) {
            ++res.not_found;
            continue;
          }
          ChunkRow& row = it->second;
          clear_row_instances_locked(shard, row);
          row.set_pool_state(PoolState::kAbsent);
          row.media = static_cast<uint8_t>(row.media & static_cast<uint8_t>(~clear_media));
          row.deadline_sec = (ttl_sec > 0) ? saturating_add_u32(now_sec, ttl_sec) : 0;
          ++row.revision;
          row.referenced.mark();
          ++res.removed;
        }
      });
  return res;
}

ChunkTable::GcStepResult ChunkTable::gc_sweep_one_shard(
    const InstanceDirectory& dir, size_t batch_size, uint32_t now_sec) {
  GcStepResult res;
  if (batch_size == 0) return res;

  const size_t sid = next_gc_shard_.fetch_add(1, std::memory_order_relaxed) & shard_mask_;
  Shard& shard = shards_[sid];
  std::vector<std::pair<Digest32, uint8_t>> dirty;

  // Read-lock scan: clean shards take zero write-lock contention.
  {
    std::shared_lock<std::shared_mutex> lock(shard.mu);
    const size_t total = shard.map.size();
    if (total == 0) {
      gc_sweeps_.fetch_add(1, std::memory_order_relaxed);
      return res;
    }
    const auto& snap = dir.borrow_tls_snapshot();
    const auto& values = shard.map.values();
    size_t cursor = shard.gc_cursor.load(std::memory_order_relaxed) % total;
    const size_t to_scan = std::min(batch_size, total);
    dirty.reserve(std::min<size_t>(to_scan, 32));

    for (size_t i = 0; i < to_scan; ++i) {
      const auto& [digest, row] = values[cursor];
      if (row.is_expired(now_sec) || row.has_dead_inst(snap) ||
          is_reclaimable_row(row, now_sec)) {
        dirty.emplace_back(digest, row.revision);
      }
      cursor = (cursor + 1 == total) ? 0 : (cursor + 1);
      ++res.scanned;
    }
    shard.gc_cursor.store(cursor, std::memory_order_relaxed);
  }

  if (!dirty.empty()) {
    std::unique_lock<std::shared_mutex> lock(shard.mu);
    const auto& latest_snap = dir.borrow_tls_snapshot();
    for (const auto& [digest, expected_rev] : dirty) {
      auto it = shard.map.find(digest);
      if (it == shard.map.end() || it->second.revision != expected_rev) continue;
      ChunkRow& row = it->second;
      if (row.is_expired(now_sec)) {
        if (row.media == kMediaNone) {
          if (row.is_overflow() && shard.overflow_rows > 0) --shard.overflow_rows;
          shard.map.erase(it);
          ++res.evicted_rows;
        } else {
          // DRAM negative-cache/entry TTL expired while L2 media bits are still alive:
          // clear DRAM state and reset deadline_sec without erasing L2 media.
          clear_row_instances_locked(shard, row);
          row.set_pool_state(PoolState::kUnknown);
          row.deadline_sec = 0;
          ++row.revision;
        }
        continue;
      }
      int delta_overflow = 0;
      const size_t pruned = row.prune_dead(latest_snap, delta_overflow);
      res.pruned_inst_refs += pruned;
      if (delta_overflow < 0) {
        adjust_overflow_count(shard.overflow_rows, delta_overflow);
        ++res.shrunk_overflows;
      }
      if (is_reclaimable_row(row, now_sec)) {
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

TableStats ChunkTable::stats() const {
  TableStats s;
  s.model_spec = config_.model_spec;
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
