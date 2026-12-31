#include "kvcm_index/hbm_table.h"

#include <algorithm>
#include <mutex>
#include <stdexcept>
#include <utility>

namespace kvcm::index {

namespace {

bool is_power_of_two(size_t n) noexcept { return n != 0 && (n & (n - 1)) == 0; }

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

}  // namespace

void HbmRow::shrink_to_inline(int& delta_overflow) noexcept {
  inline_slots.fill(kEmptyInstId);
  const size_t n = overflow->size();
  for (size_t i = 0; i < n; ++i) inline_slots[i] = (*overflow)[i];
  set_inline_len(static_cast<uint8_t>(n));
  overflow.reset();
  delta_overflow = -1;
}

bool HbmRow::contains_slot(uint32_t slot_id) const noexcept {
  if (slot_id == kEmptyInstId) return false;
  if (!overflow) {
    const uint8_t n = inline_len();
    for (uint8_t i = 0; i < n; ++i) {
      if (inline_slots[i] == slot_id) return true;
    }
    return false;
  }
  return std::binary_search(overflow->begin(), overflow->end(), slot_id);
}

bool HbmRow::has_dead_slot(const InstanceDirectory::Snapshot& snap) const noexcept {
  const uint32_t* p = overflow ? overflow->data() : inline_slots.data();
  const size_t n = slot_count();
  for (size_t i = 0; i < n; ++i) {
    if (!snap.is_hbm_live(p[i])) return true;
  }
  return false;
}

bool HbmRow::has_any_live_slot(const InstanceDirectory::Snapshot& snap) const noexcept {
  const uint32_t* p = overflow ? overflow->data() : inline_slots.data();
  const size_t n = slot_count();
  for (size_t i = 0; i < n; ++i) {
    if (snap.is_hbm_live(p[i])) return true;
  }
  return false;
}

bool HbmRow::compact_live(const InstanceDirectory::Snapshot& snap,
                          uint32_t check_id, size_t& removed) noexcept {
  bool found = false;
  if (!overflow) {
    const uint8_t n = inline_len();
    uint8_t w = 0;
    for (uint8_t i = 0; i < n; ++i) {
      const uint32_t cur = inline_slots[i];
      if (cur == check_id) found = true;
      if (cur != kEmptyInstId && snap.is_hbm_live(cur)) inline_slots[w++] = cur;
    }
    for (size_t i = w; i < kInlineInstSlots; ++i) inline_slots[i] = kEmptyInstId;
    set_inline_len(w);
    removed = static_cast<size_t>(n - w);
    return found;
  }
  auto& vec = *overflow;
  const size_t before = vec.size();
  size_t w = 0;
  for (uint32_t cur : vec) {
    if (cur == check_id) found = true;
    if (snap.is_hbm_live(cur)) vec[w++] = cur;
  }
  vec.resize(w);
  removed = before - w;
  return found;
}

void HbmRow::add_slot(uint32_t slot_id, const InstanceDirectory::Snapshot& snap,
                      int& delta_overflow) {
  delta_overflow = 0;
  if (slot_id == kEmptyInstId || !snap.is_hbm_live(slot_id)) return;

  size_t ignored = 0;
  const bool found = compact_live(snap, slot_id, ignored);
  if (!overflow) {
    if (found) return;
    const uint8_t n = inline_len();
    if (n < kInlineInstSlots) {
      inline_slots[n] = slot_id;
      set_inline_len(static_cast<uint8_t>(n + 1));
      return;
    }
    auto vec = std::make_unique<std::vector<uint32_t>>();
    vec->reserve(8);
    vec->insert(vec->end(), inline_slots.begin(), inline_slots.end());
    vec->push_back(slot_id);
    std::sort(vec->begin(), vec->end());
    inline_slots.fill(kEmptyInstId);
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
    vec.push_back(slot_id);
    shrink_to_inline(delta_overflow);
    return;
  }
  vec.insert(std::lower_bound(vec.begin(), vec.end(), slot_id), slot_id);
}

bool HbmRow::remove_slot(uint32_t slot_id, int& delta_overflow) noexcept {
  delta_overflow = 0;
  if (slot_id == kEmptyInstId) return false;
  if (!overflow) {
    const uint8_t n = inline_len();
    for (uint8_t i = 0; i < n; ++i) {
      if (inline_slots[i] == slot_id) {
        inline_slots[i] = inline_slots[n - 1];
        inline_slots[n - 1] = kEmptyInstId;
        set_inline_len(static_cast<uint8_t>(n - 1));
        return true;
      }
    }
    return false;
  }
  auto& vec = *overflow;
  auto it = std::lower_bound(vec.begin(), vec.end(), slot_id);
  if (it == vec.end() || *it != slot_id) return false;
  vec.erase(it);
  if (vec.size() <= kInlineInstSlots) shrink_to_inline(delta_overflow);
  return true;
}

size_t HbmRow::prune_dead(const InstanceDirectory::Snapshot& snap,
                          int& delta_overflow) noexcept {
  delta_overflow = 0;
  size_t removed = 0;
  compact_live(snap, kEmptyInstId, removed);
  if (overflow && overflow->size() <= kInlineInstSlots) shrink_to_inline(delta_overflow);
  return removed;
}

void HbmRow::set_speculative(uint32_t slot_id, uint32_t ttl_sec,
                             uint32_t now_sec) noexcept {
  const uint32_t clamped = std::clamp<uint32_t>(ttl_sec, 1U, kMaxSpeculativeTtlSec);
  spec_slot_id = slot_id;
  spec_deadline_mod = static_cast<uint16_t>(now_sec + clamped);
}

void HbmRow::clear_speculative_if_match(uint32_t slot_id) noexcept {
  if (spec_slot_id == slot_id) clear_speculative();
}

HbmTable::HbmTable(ModelSpecConfig config) : config_(std::move(config)) {
  const size_t n_shards = (config_.num_shards == 0) ? 256 : config_.num_shards;
  if (!is_power_of_two(n_shards) || n_shards > kMaxShards) {
    throw std::invalid_argument(
        "HbmTable num_shards must be a power of 2 in [1, 65536]");
  }
  shards_ = std::vector<Shard>(n_shards);
  shard_mask_ = shards_.size() - 1;
  if (config_.max_hbm_chunks > 0) {
    max_per_shard_ = 1 + (config_.max_hbm_chunks - 1) / shards_.size();
  }
}

HbmRow& HbmTable::find_or_insert_locked(Shard& shard, const Digest32& digest,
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

void HbmTable::probe_block(const Digest32& digest,
                           const InstanceDirectory::Snapshot& snap,
                           uint32_t now_sec,
                           const uint32_t* cand_hbm_slots,
                           size_t num_cands,
                           uint8_t* confirmed_out,
                           uint8_t* speculative_out) const {
  for (size_t i = 0; i < num_cands; ++i) {
    confirmed_out[i] = 0;
    speculative_out[i] = 0;
  }

  const Shard& shard = shards_[shard_for(digest)];
  std::shared_lock<std::shared_mutex> lock(shard.mu);
  const auto it = shard.map.find(digest);
  if (it == shard.map.end()) return;

  const HbmRow& row = it->second;
  row.referenced.mark();

  const bool has_slots = row.slot_count() > 0;
  const bool spec_live = row.is_spec_live(snap, now_sec);
  if (!has_slots && !spec_live) return;

  for (size_t i = 0; i < num_cands; ++i) {
    const uint32_t sid = cand_hbm_slots[i];
    if (sid == kEmptyInstId || !snap.is_hbm_live(sid)) continue;
    if (has_slots && row.contains_slot(sid)) {
      confirmed_out[i] = 1;
      speculative_out[i] = 1;
    } else if (spec_live && row.spec_slot_id == sid) {
      speculative_out[i] = 1;
    }
  }
}

size_t HbmTable::evict_clock_locked(Shard& shard, uint32_t now_sec,
                                    const InstanceDirectory::Snapshot& snap,
                                    size_t needed) {
  if (shard.map.empty() || needed == 0) return 0;
  size_t evicted = 0;
  auto erase_at_hand = [&]() {
    const auto& entry = shard.map.values()[shard.clock_hand];
    const Digest32 key = entry.first;
    if (entry.second.is_overflow() && shard.overflow_rows > 0) --shard.overflow_rows;
    if (entry.second.spec_slot_id != kEmptyInstId && shard.speculative_rows > 0) {
      --shard.speculative_rows;
    }
    shard.map.erase(key);
    ++evicted;
    ++shard.clock_evictions;
  };

  const size_t max_steps = std::max<size_t>(64, shard.map.size() * 2);
  for (size_t steps = 0; evicted < needed && !shard.map.empty() && steps < max_steps; ++steps) {
    if (shard.clock_hand >= shard.map.size()) shard.clock_hand = 0;
    const HbmRow& row = shard.map.values()[shard.clock_hand].second;
    const bool dead = !row.has_any_live_slot(snap) && !row.is_spec_live(snap, now_sec);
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

HbmTable::BatchWriteResult HbmTable::batch_stored(const InstanceDirectory& dir,
                                                  uint32_t hbm_slot_id,
                                                  const std::vector<Digest32>& digests,
                                                  uint32_t now_sec) {
  BatchWriteResult res;
  if (digests.empty()) return res;
  uint64_t snap_epoch = 0;
  const auto* live_snap = &dir.borrow_tls_snapshot(&snap_epoch);
  if (hbm_slot_id == kEmptyInstId || !live_snap->is_hbm_live(hbm_slot_id)) {
    res.skipped_dead = digests.size();
    return res;
  }

  for_each_shard_group(
      digests.size(), [&](size_t i) { return shard_for(digests[i]); },
      [&](size_t sid, const auto& order, size_t pos, size_t end) {
        Shard& shard = shards_[sid];
        std::unique_lock<std::shared_mutex> lock(shard.mu);
        if (dir.epoch() != snap_epoch) live_snap = &dir.borrow_tls_snapshot(&snap_epoch);
        if (!live_snap->is_hbm_live(hbm_slot_id)) {
          res.skipped_dead += (end - pos);
          return;
        }
        for (size_t k = pos; k < end; ++k) {
          HbmRow& row =
              find_or_insert_locked(shard, digests[order[k].second], now_sec, *live_snap);
          int delta_overflow = 0;
          row.add_slot(hbm_slot_id, *live_snap, delta_overflow);
          adjust_overflow_count(shard.overflow_rows, delta_overflow);
          if (row.spec_slot_id == hbm_slot_id) {
            row.clear_speculative();
            if (shard.speculative_rows > 0) --shard.speculative_rows;
          }
          row.bump_revision();
          row.referenced.mark();
          ++res.applied;
        }
      });
  return res;
}

HbmTable::BatchRemoveResult HbmTable::batch_removed(uint32_t hbm_slot_id,
                                                    const std::vector<Digest32>& digests,
                                                    uint32_t now_sec) {
  BatchRemoveResult res;
  if (digests.empty() || hbm_slot_id == kEmptyInstId) {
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
          if (it == shard.map.end()) {
            ++res.not_found;
            continue;
          }
          HbmRow& row = it->second;
          int delta_overflow = 0;
          const bool erased_confirmed = row.remove_slot(hbm_slot_id, delta_overflow);
          const bool cleared_spec = (row.spec_slot_id == hbm_slot_id);
          if (cleared_spec) {
            row.clear_speculative();
            if (shard.speculative_rows > 0) --shard.speculative_rows;
          }
          if (erased_confirmed || cleared_spec) {
            adjust_overflow_count(shard.overflow_rows, delta_overflow);
            row.bump_revision();
            ++res.removed;
            const bool spec_still_active =
                row.spec_slot_id != kEmptyInstId &&
                static_cast<uint16_t>(row.spec_deadline_mod -
                                      static_cast<uint16_t>(now_sec)) >= 1U &&
                static_cast<uint16_t>(row.spec_deadline_mod -
                                      static_cast<uint16_t>(now_sec)) <= kMaxSpeculativeTtlSec;
            if (row.slot_count() == 0 && !spec_still_active) {
              if (row.spec_slot_id != kEmptyInstId && shard.speculative_rows > 0) {
                --shard.speculative_rows;
              }
              shard.map.erase(it);
            }
          } else {
            ++res.not_found;
          }
        }
      });
  return res;
}

HbmTable::BatchWriteResult HbmTable::batch_speculative(const InstanceDirectory& dir,
                                                       uint32_t hbm_slot_id,
                                                       const std::vector<Digest32>& digests,
                                                       uint32_t ttl_sec,
                                                       bool cancel,
                                                       uint32_t now_sec) {
  BatchWriteResult res;
  if (digests.empty()) return res;
  uint64_t snap_epoch = 0;
  const auto* live_snap = &dir.borrow_tls_snapshot(&snap_epoch);
  if (hbm_slot_id == kEmptyInstId || (!cancel && !live_snap->is_hbm_live(hbm_slot_id))) {
    res.skipped_dead = digests.size();
    return res;
  }

  for_each_shard_group(
      digests.size(), [&](size_t i) { return shard_for(digests[i]); },
      [&](size_t sid, const auto& order, size_t pos, size_t end) {
        Shard& shard = shards_[sid];
        std::unique_lock<std::shared_mutex> lock(shard.mu);
        if (dir.epoch() != snap_epoch) live_snap = &dir.borrow_tls_snapshot(&snap_epoch);
        if (!cancel && !live_snap->is_hbm_live(hbm_slot_id)) {
          res.skipped_dead += (end - pos);
          return;
        }
        for (size_t k = pos; k < end; ++k) {
          if (cancel) {
            auto it = shard.map.find(digests[order[k].second]);
            if (it != shard.map.end() && it->second.spec_slot_id == hbm_slot_id) {
              it->second.clear_speculative();
              if (shard.speculative_rows > 0) --shard.speculative_rows;
              it->second.bump_revision();
              ++res.applied;
              if (it->second.slot_count() == 0) {
                shard.map.erase(it);
              }
            }
            continue;
          }
          HbmRow& row =
              find_or_insert_locked(shard, digests[order[k].second], now_sec, *live_snap);
          const bool had_spec = (row.spec_slot_id != kEmptyInstId);
          row.set_speculative(hbm_slot_id, ttl_sec, now_sec);
          if (!had_spec) ++shard.speculative_rows;
          row.bump_revision();
          row.referenced.mark();
          ++res.applied;
        }
      });
  return res;
}

HbmTable::GcStepResult HbmTable::gc_sweep_one_shard(const InstanceDirectory& dir,
                                                    size_t batch_size,
                                                    uint32_t now_sec) {
  GcStepResult res;
  if (batch_size == 0) return res;

  const size_t sid = next_gc_shard_.fetch_add(1, std::memory_order_relaxed) & shard_mask_;
  Shard& shard = shards_[sid];
  std::vector<std::pair<Digest32, uint8_t>> dirty;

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
      const bool spec_stale =
          row.spec_slot_id != kEmptyInstId && !row.is_spec_live(snap, now_sec);
      if (row.has_dead_slot(snap) || spec_stale ||
          (row.slot_count() == 0 && !row.is_spec_live(snap, now_sec))) {
        dirty.emplace_back(digest, row.revision());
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
      if (it == shard.map.end() || it->second.revision() != expected_rev) continue;
      HbmRow& row = it->second;
      int delta_overflow = 0;
      const size_t pruned = row.prune_dead(latest_snap, delta_overflow);
      res.pruned_slot_refs += pruned;
      if (delta_overflow < 0) {
        adjust_overflow_count(shard.overflow_rows, delta_overflow);
        ++res.shrunk_overflows;
      }
      bool spec_cleared = false;
      if (row.spec_slot_id != kEmptyInstId && !row.is_spec_live(latest_snap, now_sec)) {
        row.clear_speculative();
        if (shard.speculative_rows > 0) --shard.speculative_rows;
        spec_cleared = true;
      }
      if (row.slot_count() == 0 && row.spec_slot_id == kEmptyInstId) {
        if (row.is_overflow() && shard.overflow_rows > 0) --shard.overflow_rows;
        shard.map.erase(it);
        ++res.evicted_rows;
      } else if (pruned > 0 || spec_cleared) {
        row.bump_revision();
      }
    }
  }

  gc_sweeps_.fetch_add(1, std::memory_order_relaxed);
  gc_pruned_slot_refs_.fetch_add(res.pruned_slot_refs, std::memory_order_relaxed);
  gc_shrunk_overflows_.fetch_add(res.shrunk_overflows, std::memory_order_relaxed);
  gc_evicted_rows_.fetch_add(res.evicted_rows, std::memory_order_relaxed);
  return res;
}

HbmTableStats HbmTable::stats() const {
  HbmTableStats s;
  s.model_spec = config_.model_spec;
  for (const auto& shard : shards_) {
    std::shared_lock<std::shared_mutex> lock(shard.mu);
    const uint64_t n = shard.map.size();
    s.total_chunks += n;
    s.overflow_chunks += shard.overflow_rows;
    s.inline_chunks += (n >= shard.overflow_rows) ? (n - shard.overflow_rows) : 0;
    s.speculative_chunks += shard.speculative_rows;
    s.clock_evictions += shard.clock_evictions;
  }
  s.gc_sweeps = gc_sweeps_.load(std::memory_order_relaxed);
  s.gc_pruned_slot_refs = gc_pruned_slot_refs_.load(std::memory_order_relaxed);
  s.gc_shrunk_overflows = gc_shrunk_overflows_.load(std::memory_order_relaxed);
  s.gc_evicted_rows = gc_evicted_rows_.load(std::memory_order_relaxed);
  return s;
}

}  // namespace kvcm::index
