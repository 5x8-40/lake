#include "kvcm_index/branch_ref_table.h"

#include <algorithm>
#include <stdexcept>
#include <utility>

namespace kvcm::index {

namespace {

bool is_power_of_two(size_t n) noexcept { return n != 0 && (n & (n - 1)) == 0; }

struct RefOp {
  size_t shard = 0;
  uint32_t model_id = 0;
  Digest32 digest{};
  int32_t delta = 0;  // +1 or -1
};

}  // namespace

BranchRefTable::BranchRefTable() : BranchRefTable(Config{}) {}

BranchRefTable::BranchRefTable(Config cfg) : cfg_(cfg) {
  if (cfg_.num_shards == 0 || cfg_.num_shards > kMaxBranchRefShards ||
      !is_power_of_two(cfg_.num_shards)) {
    throw std::invalid_argument(
        "BranchRefTable num_shards must be a power of 2 in [1, 4096]");
  }
  if (cfg_.max_zero_ref_queue == 0) {
    throw std::invalid_argument("BranchRefTable max_zero_ref_queue must be >= 1");
  }
  shard_mask_ = cfg_.num_shards - 1;
  shards_ = std::vector<Shard>(cfg_.num_shards);
}

uint32_t BranchRefTable::intern_model_spec(std::string_view model_spec) {
  {
    std::shared_lock<std::shared_mutex> rlock(model_intern_mu_);
    auto it = model_to_id_.find(model_spec);
    if (it != model_to_id_.end()) return it->second;
  }
  std::unique_lock<std::shared_mutex> wlock(model_intern_mu_);
  auto it = model_to_id_.find(model_spec);
  if (it != model_to_id_.end()) return it->second;
  const uint32_t id = static_cast<uint32_t>(id_to_model_.size() + 1U);
  std::string owned(model_spec);
  id_to_model_.push_back(owned);
  model_to_id_.emplace(std::move(owned), id);
  return id;
}

std::optional<uint32_t> BranchRefTable::find_model_id(
    std::string_view model_spec) const {
  std::shared_lock<std::shared_mutex> rlock(model_intern_mu_);
  auto it = model_to_id_.find(model_spec);
  if (it == model_to_id_.end()) return std::nullopt;
  return it->second;
}

void BranchRefTable::enqueue_zero_refs(std::string_view model_spec,
                                       const std::vector<Digest32>& zero_hashes,
                                       uint32_t now_sec) {
  if (zero_hashes.empty()) return;
  const uint32_t ts = (now_sec > 0) ? now_sec : monotonic_now_sec();
  std::lock_guard<std::mutex> qlock(queue_mu_);
  uint64_t dropped = 0;
  for (const auto& d : zero_hashes) {
    if (zero_ref_queue_.size() >= cfg_.max_zero_ref_queue) {
      zero_ref_queue_.pop_front();
      ++dropped;
    }
    zero_ref_queue_.push_back(ZeroRefEvent{std::string(model_spec), d, ts});
  }
  zero_ref_enqueued_.fetch_add(zero_hashes.size(), std::memory_order_relaxed);
  if (dropped > 0) {
    zero_ref_dropped_.fetch_add(dropped, std::memory_order_relaxed);
  }
}

std::vector<Digest32> BranchRefTable::apply_diff(
    std::string_view add_model_spec, const std::vector<Digest32>& added,
    std::string_view remove_model_spec, const std::vector<Digest32>& removed,
    uint32_t now_sec) {
  std::vector<Digest32> zero_hashes;
  if (added.empty() && removed.empty()) return zero_hashes;

  const uint32_t add_mid = added.empty() ? 0U : intern_model_spec(add_model_spec);
  std::optional<uint32_t> rem_mid_opt;
  if (!removed.empty()) {
    rem_mid_opt = (add_mid != 0U && add_model_spec == remove_model_spec)
                      ? std::optional<uint32_t>(add_mid)
                      : find_model_id(remove_model_spec);
  }
  const uint32_t rem_mid = rem_mid_opt.value_or(0U);

  std::vector<RefOp> ops;
  ops.reserve(added.size() + (rem_mid != 0U ? removed.size() : 0U));
  for (const auto& d : added) {
    ops.push_back(RefOp{shard_for(add_mid, d), add_mid, d, +1});
  }
  if (rem_mid != 0U) {
    for (const auto& d : removed) {
      ops.push_back(RefOp{shard_for(rem_mid, d), rem_mid, d, -1});
    }
  }
  if (ops.empty()) return zero_hashes;

  std::sort(ops.begin(), ops.end(), [](const RefOp& a, const RefOp& b) {
    if (a.shard != b.shard) return a.shard < b.shard;
    return a.delta > b.delta;  // apply +1 before -1 within the same shard
  });

  for (size_t pos = 0; pos < ops.size();) {
    const size_t sid = ops[pos].shard;
    size_t end = pos + 1;
    while (end < ops.size() && ops[end].shard == sid) ++end;

    Shard& shard = shards_[sid];
    std::unique_lock<std::shared_mutex> wlock(shard.mu);
    for (size_t k = pos; k < end; ++k) {
      const auto& op = ops[k];
      const ModelDigestKey key{op.digest, op.model_id, 0U};
      if (op.delta > 0) {
        auto [it, inserted] = shard.map.try_emplace(key, 1U);
        if (!inserted && it->second < std::numeric_limits<uint32_t>::max()) {
          ++it->second;
        }
      } else {
        auto it = shard.map.find(key);
        if (it != shard.map.end()) {
          if (it->second <= 1U) {
            shard.map.erase(it);
            zero_hashes.push_back(op.digest);
          } else {
            --it->second;
          }
        }
      }
    }
    pos = end;
  }

  enqueue_zero_refs(remove_model_spec, zero_hashes, now_sec);
  return zero_hashes;
}

std::vector<Digest32> BranchRefTable::release_refs(
    std::string_view model_spec, const std::vector<Digest32>& hashes,
    uint32_t now_sec) {
  static const std::vector<Digest32> kEmpty;
  return apply_diff({}, kEmpty, model_spec, hashes, now_sec);
}

std::vector<uint32_t> BranchRefTable::get_ref_counts(
    std::string_view model_spec, const std::vector<Digest32>& digests) const {
  std::vector<uint32_t> out(digests.size(), 0U);
  if (digests.empty()) return out;
  const auto mid_opt = find_model_id(model_spec);
  if (!mid_opt.has_value()) return out;
  const uint32_t mid = *mid_opt;

  std::vector<std::pair<size_t, size_t>> order;
  order.reserve(digests.size());
  for (size_t i = 0; i < digests.size(); ++i) {
    order.emplace_back(shard_for(mid, digests[i]), i);
  }
  std::sort(order.begin(), order.end(),
            [](const auto& a, const auto& b) { return a.first < b.first; });

  for (size_t pos = 0; pos < order.size();) {
    const size_t sid = order[pos].first;
    size_t end = pos + 1;
    while (end < order.size() && order[end].first == sid) ++end;

    const Shard& shard = shards_[sid];
    std::shared_lock<std::shared_mutex> rlock(shard.mu);
    for (size_t k = pos; k < end; ++k) {
      const size_t idx = order[k].second;
      const auto it = shard.map.find(ModelDigestKey{digests[idx], mid, 0U});
      out[idx] = (it == shard.map.end()) ? 0U : it->second;
    }
    pos = end;
  }
  return out;
}

uint32_t BranchRefTable::get_ref_count(std::string_view model_spec,
                                       const Digest32& digest) const {
  const auto mid_opt = find_model_id(model_spec);
  if (!mid_opt.has_value()) return 0U;
  const uint32_t mid = *mid_opt;
  const Shard& shard = shards_[shard_for(mid, digest)];
  std::shared_lock<std::shared_mutex> rlock(shard.mu);
  const auto it = shard.map.find(ModelDigestKey{digest, mid, 0U});
  return (it == shard.map.end()) ? 0U : it->second;
}

BranchRefTable::DrainResult BranchRefTable::drain_zero_ref(
    size_t max_items, std::string_view model_spec_filter) {
  DrainResult out;
  if (max_items == 0) {
    std::lock_guard<std::mutex> qlock(queue_mu_);
    out.remaining = zero_ref_queue_.size();
    out.dropped_total = zero_ref_dropped_.load(std::memory_order_relaxed);
    return out;
  }

  std::vector<ZeroRefEvent> popped;
  popped.reserve(std::min<size_t>(max_items, 256U));
  {
    std::lock_guard<std::mutex> qlock(queue_mu_);
    if (model_spec_filter.empty()) {
      while (!zero_ref_queue_.empty() && popped.size() < max_items) {
        popped.push_back(std::move(zero_ref_queue_.front()));
        zero_ref_queue_.pop_front();
      }
    } else {
      std::deque<ZeroRefEvent> kept;
      while (!zero_ref_queue_.empty()) {
        auto ev = std::move(zero_ref_queue_.front());
        zero_ref_queue_.pop_front();
        if (popped.size() < max_items && ev.model_spec == model_spec_filter) {
          popped.push_back(std::move(ev));
        } else {
          kept.push_back(std::move(ev));
        }
      }
      zero_ref_queue_.swap(kept);
    }
    out.remaining = zero_ref_queue_.size();
    out.dropped_total = zero_ref_dropped_.load(std::memory_order_relaxed);
  }

  // Re-verify ref_count == 0 (suppressing blocks re-referenced before drain)
  // and deduplicate within this drained batch.
  out.items.reserve(popped.size());
  ankerl::unordered_dense::set<ModelDigestKey, ModelDigestKeyHash> seen;
  seen.reserve(popped.size());
  for (auto& ev : popped) {
    const auto mid_opt = find_model_id(ev.model_spec);
    const uint32_t mid = mid_opt.value_or(0U);
    if (mid != 0U && get_ref_count(ev.model_spec, ev.digest) > 0U) {
      continue;
    }
    if (seen.emplace(ModelDigestKey{ev.digest, mid, 0U}).second) {
      out.items.push_back(std::move(ev));
    }
  }
  if (!out.items.empty()) {
    zero_ref_drained_.fetch_add(out.items.size(), std::memory_order_relaxed);
  }
  return out;
}

BranchRefStats BranchRefTable::stats() const {
  BranchRefStats st;
  for (const auto& shard : shards_) {
    std::shared_lock<std::shared_mutex> rlock(shard.mu);
    st.referenced_blocks += shard.map.size();
  }
  {
    std::lock_guard<std::mutex> qlock(queue_mu_);
    st.zero_ref_queue_size = zero_ref_queue_.size();
  }
  st.zero_ref_enqueued_total = zero_ref_enqueued_.load(std::memory_order_relaxed);
  st.zero_ref_drained_total = zero_ref_drained_.load(std::memory_order_relaxed);
  st.zero_ref_dropped_total = zero_ref_dropped_.load(std::memory_order_relaxed);
  return st;
}

}  // namespace kvcm::index
