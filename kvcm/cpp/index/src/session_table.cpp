#include "kvcm_index/session_table.h"

#include <algorithm>
#include <cmath>
#include <stdexcept>

namespace kvcm::index {

namespace {

bool is_power_of_two(size_t n) noexcept { return n != 0 && (n & (n - 1)) == 0; }

void validate_upsert_input(const SessionTable::UpsertInput& in) {
  if (in.session_id.empty()) {
    throw std::invalid_argument("session_id must not be empty");
  }
  if (in.session_id.size() > kMaxSessionIdLen) {
    throw std::invalid_argument("session_id exceeds max length (256)");
  }
  if (in.branch_id.size() > kMaxBranchIdLen) {
    throw std::invalid_argument("branch_id exceeds max length (128)");
  }
  if (in.layout_id.size() > kMaxLayoutIdLen) {
    throw std::invalid_argument("layout_id exceeds max length (256)");
  }
  if (in.last_instance_name.size() > kMaxInstanceNameLen) {
    throw std::invalid_argument("last_instance_name exceeds max length (256)");
  }
  if (static_cast<uint32_t>(in.state) > kMaxSessionState) {
    throw std::invalid_argument("session state out of range (0..6)");
  }
  if (!std::isfinite(in.reuse_prob) || in.reuse_prob < 0.0f || in.reuse_prob > 1.0f) {
    throw std::invalid_argument("reuse_prob must be within [0.0, 1.0]");
  }
  if (in.prefix_hashes.size() > kMaxSessionPrefixHashes) {
    throw std::invalid_argument("prefix_hashes exceeds max entries (4096)");
  }
}

}  // namespace

SessionTable::SessionTable() : SessionTable(Config{}) {}

SessionTable::SessionTable(Config cfg) : cfg_(cfg) {
  if (cfg_.num_shards == 0 || cfg_.num_shards > kMaxSessionShards ||
      !is_power_of_two(cfg_.num_shards)) {
    throw std::invalid_argument(
        "SessionTable num_shards must be a power of 2 in [1, 4096]");
  }
  if (cfg_.max_sessions == 0) {
    throw std::invalid_argument("SessionTable max_sessions must be >= 1");
  }
  if (cfg_.default_ttl_sec == 0) {
    throw std::invalid_argument("SessionTable default_ttl_sec must be >= 1");
  }
  shard_mask_ = cfg_.num_shards - 1;
  max_per_shard_ = 1U + (cfg_.max_sessions - 1U) / cfg_.num_shards;
  shards_ = std::vector<Shard>(cfg_.num_shards);
}

void SessionTable::evict_clock_locked(Shard& shard, uint32_t now_sec) {
  if (shard.map.empty()) return;

  const size_t n = shard.map.size();
  const size_t max_scan = std::min<size_t>(n * 2U + 1U, 256U);

  for (size_t step = 0; step < max_scan && !shard.map.empty(); ++step) {
    const auto& vals = shard.map.values();
    if (shard.clock_hand >= vals.size()) shard.clock_hand = 0;
    const auto& kv = vals[shard.clock_hand];

    if (is_expired(kv.second.record, now_sec) ||
        kv.second.record.state == SessionState::kClosed) {
      const std::string victim = kv.first;
      shard.map.erase(victim);
      ++shard.clock_evictions;
      return;
    }
    if (kv.second.referenced.load() == 0) {
      const std::string victim = kv.first;
      shard.map.erase(victim);
      ++shard.clock_evictions;
      return;
    }
    kv.second.referenced.clear();
    ++shard.clock_hand;
  }

  if (!shard.map.empty()) {
    const auto& vals = shard.map.values();
    const size_t idx = (shard.clock_hand < vals.size()) ? shard.clock_hand : 0;
    const std::string victim = vals[idx].first;
    shard.map.erase(victim);
    ++shard.clock_evictions;
  }
}

SessionTable::UpsertResult SessionTable::upsert(UpsertInput input,
                                                uint32_t now_sec) {
  validate_upsert_input(input);
  if (now_sec == 0) now_sec = monotonic_now_sec();

  const uint32_t effective_ttl = input.ttl_sec.value_or(cfg_.default_ttl_sec);
  auto& shard = shards_[shard_for(input.session_id)];
  std::unique_lock<std::shared_mutex> lock(shard.mu);

  // Explicit ttl_sec == 0 expires immediately and retains nothing (zero leak).
  if (effective_ttl == 0) {
    auto it = shard.map.find(input.session_id);
    if (it != shard.map.end()) shard.map.erase(it);
    return UpsertResult{false, false, true, input.last_inst_id, now_sec, now_sec};
  }

  const uint32_t expires_at = saturating_add_u32(now_sec, effective_ttl);
  auto it = shard.map.find(input.session_id);
  bool created = false;
  if (it == shard.map.end()) {
    if (shard.map.size() >= max_per_shard_) {
      evict_clock_locked(shard, now_sec);
    }
    auto [ins_it, ok] = shard.map.emplace(std::string(input.session_id), Entry{});
    (void)ok;
    it = ins_it;
    created = true;
  } else if (is_expired(it->second.record, now_sec)) {
    created = true;
  }

  auto& entry = it->second;
  auto& rec = entry.record;
  rec.session_id = std::move(input.session_id);
  rec.branch_id = std::move(input.branch_id);
  rec.layout_id = std::move(input.layout_id);
  rec.last_instance_name = std::move(input.last_instance_name);
  rec.last_inst_id = input.last_inst_id;
  rec.context_version = input.context_version;
  rec.state = input.state;
  rec.eta_ms = input.eta_ms;
  rec.reuse_prob = input.reuse_prob;
  rec.ttl_sec = effective_ttl;
  rec.expires_at_sec = expires_at;
  rec.updated_at_sec = now_sec;
  rec.prefix_hashes = std::move(input.prefix_hashes);
  if (input.frontier_hash.has_value()) {
    rec.frontier_hash = *input.frontier_hash;
    rec.has_frontier = true;
  } else if (!rec.prefix_hashes.empty()) {
    rec.frontier_hash = rec.prefix_hashes.back();
    rec.has_frontier = true;
  } else {
    rec.frontier_hash = Digest32{};
    rec.has_frontier = false;
  }
  entry.referenced.mark();

  return UpsertResult{true, created, false, rec.last_inst_id, expires_at, now_sec};
}

std::optional<SessionRecord> SessionTable::get(std::string_view session_id,
                                               uint32_t now_sec) const {
  if (session_id.empty() || session_id.size() > kMaxSessionIdLen) return std::nullopt;
  if (now_sec == 0) now_sec = monotonic_now_sec();

  const auto& shard = shards_[shard_for(session_id)];
  std::shared_lock<std::shared_mutex> lock(shard.mu);
  const auto it = shard.map.find(session_id);
  if (it == shard.map.end()) return std::nullopt;
  if (is_expired(it->second.record, now_sec)) return std::nullopt;
  it->second.referenced.mark();
  return it->second.record;
}

SessionView SessionTable::get_view(std::string_view session_id,
                                   const InstanceDirectory::Snapshot& snap,
                                   uint32_t now_sec) const {
  SessionView view;
  view.session_id.assign(session_id.data(), session_id.size());
  if (session_id.empty() || session_id.size() > kMaxSessionIdLen) return view;
  if (now_sec == 0) now_sec = monotonic_now_sec();

  const auto& shard = shards_[shard_for(session_id)];
  std::shared_lock<std::shared_mutex> lock(shard.mu);
  const auto it = shard.map.find(session_id);
  if (it == shard.map.end()) return view;
  const auto& rec = it->second.record;
  if (is_expired(rec, now_sec)) return view;
  it->second.referenced.mark();

  view.found = true;
  view.branch_id = rec.branch_id;
  view.layout_id = rec.layout_id;
  view.last_instance_name = rec.last_instance_name;
  view.last_inst_id = rec.last_inst_id;
  view.last_instance_live =
      (rec.last_inst_id != kEmptyInstId) && snap.is_live(rec.last_inst_id);
  view.context_version = rec.context_version;
  view.state = rec.state;
  view.eta_ms = rec.eta_ms;
  view.reuse_prob = rec.reuse_prob;
  view.ttl_sec = rec.ttl_sec;
  view.expires_at_sec = rec.expires_at_sec;
  view.updated_at_sec = rec.updated_at_sec;
  view.frontier_hash = rec.frontier_hash;
  view.has_frontier = rec.has_frontier;
  view.prefix_len = rec.prefix_hashes.size();
  return view;
}

bool SessionTable::erase(std::string_view session_id, uint32_t now_sec) {
  if (session_id.empty() || session_id.size() > kMaxSessionIdLen) return false;
  if (now_sec == 0) now_sec = monotonic_now_sec();

  auto& shard = shards_[shard_for(session_id)];
  std::unique_lock<std::shared_mutex> lock(shard.mu);
  auto it = shard.map.find(session_id);
  if (it == shard.map.end()) return false;
  const bool was_live = !is_expired(it->second.record, now_sec);
  shard.map.erase(it);
  return was_live;
}

SessionTable::GcStepResult SessionTable::gc_sweep_one_shard(size_t batch_size,
                                                            uint32_t now_sec) {
  GcStepResult res;
  if (shards_.empty() || batch_size == 0) return res;
  if (now_sec == 0) now_sec = monotonic_now_sec();

  const size_t sid = next_gc_shard_.fetch_add(1, std::memory_order_relaxed) & shard_mask_;
  res.shard_idx = sid;
  auto& shard = shards_[sid];

  // Phase 1: shared_lock scan with atomic cursor/sweeps; clean shards take zero unique_lock.
  std::vector<std::string> expired_keys;
  {
    std::shared_lock<std::shared_mutex> rlock(shard.mu);
    const auto& vals = shard.map.values();
    const size_t n = vals.size();
    if (n == 0) {
      shard.gc_cursor.store(0, std::memory_order_relaxed);
      shard.gc_sweeps.fetch_add(1, std::memory_order_relaxed);
      return res;
    }
    size_t cursor = shard.gc_cursor.load(std::memory_order_relaxed);
    if (cursor >= n) cursor = 0;
    const size_t limit = std::min(batch_size, n);
    for (size_t i = 0; i < limit; ++i) {
      const auto& kv = vals[cursor];
      ++res.scanned;
      if (is_expired(kv.second.record, now_sec)) {
        expired_keys.push_back(kv.first);
      }
      cursor = (cursor + 1U < n) ? (cursor + 1U) : 0;
    }
    shard.gc_cursor.store(cursor, std::memory_order_relaxed);
    shard.gc_sweeps.fetch_add(1, std::memory_order_relaxed);
  }

  if (expired_keys.empty()) {
    return res;
  }

  // Phase 2: unique_lock cleanup re-verifying expiry (a concurrent upsert may have refreshed TTL).
  std::unique_lock<std::shared_mutex> wlock(shard.mu);
  for (const auto& key : expired_keys) {
    auto it = shard.map.find(key);
    if (it != shard.map.end() && is_expired(it->second.record, now_sec)) {
      shard.map.erase(it);
      ++res.evicted_sessions;
      ++shard.gc_evicted_sessions;
    }
  }
  return res;
}

SessionStats SessionTable::stats() const {
  SessionStats out;
  for (const auto& shard : shards_) {
    std::shared_lock<std::shared_mutex> lock(shard.mu);
    out.active_sessions += shard.map.size();
    out.clock_evictions += shard.clock_evictions;
    out.gc_sweeps += shard.gc_sweeps.load(std::memory_order_relaxed);
    out.gc_evicted_sessions += shard.gc_evicted_sessions;
  }
  return out;
}

}  // namespace kvcm::index
