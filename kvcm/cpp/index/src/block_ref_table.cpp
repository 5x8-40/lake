#include "kvcm_index/block_ref_table.h"

#include <algorithm>
#include <limits>
#include <mutex>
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

BlockRefTable::BlockRefTable() : BlockRefTable(Config{}) {}

BlockRefTable::BlockRefTable(Config cfg) : cfg_(cfg) {
  if (cfg_.num_shards == 0 || cfg_.num_shards > kMaxBlockRefShards ||
      !is_power_of_two(cfg_.num_shards)) {
    throw std::invalid_argument(
        "BlockRefTable num_shards must be a power of 2 in [1, 4096]");
  }
  shard_mask_ = cfg_.num_shards - 1;
  shards_ = std::vector<Shard>(cfg_.num_shards);
}

uint32_t BlockRefTable::intern_model_spec(std::string_view model_spec) {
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

std::optional<uint32_t> BlockRefTable::find_model_id(
    std::string_view model_spec) const {
  std::shared_lock<std::shared_mutex> rlock(model_intern_mu_);
  auto it = model_to_id_.find(model_spec);
  if (it == model_to_id_.end()) return std::nullopt;
  return it->second;
}

void BlockRefTable::apply_diff(std::string_view add_model_spec,
                               const std::vector<Digest32>& added,
                               std::string_view remove_model_spec,
                               const std::vector<Digest32>& removed) {
  if (added.empty() && removed.empty()) return;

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
  if (ops.empty()) return;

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
          } else {
            --it->second;
          }
        }
      }
    }
    pos = end;
  }
}

void BlockRefTable::release_refs(std::string_view model_spec,
                                 const std::vector<Digest32>& hashes) {
  static const std::vector<Digest32> kEmpty;
  apply_diff({}, kEmpty, model_spec, hashes);
}

std::vector<uint32_t> BlockRefTable::get_ref_counts(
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

uint32_t BlockRefTable::get_ref_count(std::string_view model_spec,
                                      const Digest32& digest) const {
  const auto mid_opt = find_model_id(model_spec);
  if (!mid_opt.has_value()) return 0U;
  const uint32_t mid = *mid_opt;
  const Shard& shard = shards_[shard_for(mid, digest)];
  std::shared_lock<std::shared_mutex> rlock(shard.mu);
  const auto it = shard.map.find(ModelDigestKey{digest, mid, 0U});
  return (it == shard.map.end()) ? 0U : it->second;
}

BlockRefStats BlockRefTable::stats() const {
  BlockRefStats st;
  for (const auto& shard : shards_) {
    std::shared_lock<std::shared_mutex> rlock(shard.mu);
    st.referenced_blocks += shard.map.size();
  }
  return st;
}

}  // namespace kvcm::index
