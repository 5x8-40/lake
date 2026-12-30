#include "kvcm_index/session_table.h"

#include <algorithm>
#include <cmath>
#include <stdexcept>
#include <utility>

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
  if (in.model_spec.size() > kMaxModelSpecLen) {
    throw std::invalid_argument("model_spec exceeds max length (256)");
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
  if (!in.prefix_hashes.empty() && in.model_spec.empty()) {
    throw std::invalid_argument("model_spec is required when prefix_hashes is non-empty");
  }
}

void dedup_digests_preserve_order(std::vector<Digest32>& hashes) {
  if (hashes.size() <= 1U) return;
  if (hashes.size() <= 16U) {
    size_t w = 0;
    for (size_t i = 0; i < hashes.size(); ++i) {
      bool dup = false;
      for (size_t j = 0; j < w; ++j) {
        if (hashes[j] == hashes[i]) {
          dup = true;
          break;
        }
      }
      if (!dup) hashes[w++] = hashes[i];
    }
    hashes.resize(w);
    return;
  }
  ankerl::unordered_dense::set<Digest32, Digest32Hash> seen;
  seen.reserve(hashes.size());
  size_t w = 0;
  for (size_t i = 0; i < hashes.size(); ++i) {
    if (seen.insert(hashes[i]).second) {
      hashes[w++] = hashes[i];
    }
  }
  hashes.resize(w);
}

// Compute disjoint (added, removed) between two deduplicated digest vectors.
// Preserves prefix order in both output vectors so unchanged blocks never dip to 0.
void compute_digest_diff(const std::vector<Digest32>& old_h,
                         const std::vector<Digest32>& new_h,
                         std::vector<Digest32>& added,
                         std::vector<Digest32>& removed) {
  if (old_h.empty()) {
    added = new_h;
    return;
  }
  if (new_h.empty()) {
    removed = old_h;
    return;
  }
  // Common multi-turn append fast path: new_h starts with old_h verbatim.
  if (old_h.size() <= new_h.size() &&
      std::equal(old_h.begin(), old_h.end(), new_h.begin())) {
    added.assign(new_h.begin() + static_cast<std::ptrdiff_t>(old_h.size()), new_h.end());
    return;
  }
  // Exact set diff for compaction / rewrite / truncation.
  ankerl::unordered_dense::set<Digest32, Digest32Hash> old_set(old_h.begin(), old_h.end());
  ankerl::unordered_dense::set<Digest32, Digest32Hash> new_set(new_h.begin(), new_h.end());
  for (const auto& d : new_h) {
    if (!old_set.contains(d)) added.push_back(d);
  }
  for (const auto& d : old_h) {
    if (!new_set.contains(d)) removed.push_back(d);
  }
}

// Compute order-preserving additions from `incoming` that are not already in `existing`.
std::vector<Digest32> compute_merge_additions(const std::vector<Digest32>& existing,
                                              const std::vector<Digest32>& incoming) {
  std::vector<Digest32> newly_added;
  if (incoming.empty()) return newly_added;
  if (existing.empty()) return incoming;

  if (existing.size() <= 16U) {
    for (const auto& d : incoming) {
      if (std::find(existing.begin(), existing.end(), d) == existing.end()) {
        newly_added.push_back(d);
      }
    }
    return newly_added;
  }
  ankerl::unordered_dense::set<Digest32, Digest32Hash> existing_set(existing.begin(),
                                                                    existing.end());
  for (const auto& d : incoming) {
    if (!existing_set.contains(d)) {
      newly_added.push_back(d);
    }
  }
  return newly_added;
}

}  // namespace

SessionTable::SessionTable() : SessionTable(Config{}, nullptr) {}

SessionTable::SessionTable(Config cfg, BlockRefTable* block_refs)
    : cfg_(cfg), block_refs_(block_refs) {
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

  auto erase_victim = [&](const std::string& victim_key) {
    auto it = shard.map.find(victim_key);
    if (it == shard.map.end()) return;
    std::string old_model = std::move(it->second.record.model_spec);
    std::vector<Digest32> old_hashes = std::move(it->second.record.prefix_hashes);
    shard.map.erase(it);
    ++shard.clock_evictions;
    if (block_refs_ != nullptr && !old_hashes.empty()) {
      block_refs_->release_refs(old_model, old_hashes, now_sec);
    }
  };

  const size_t n = shard.map.size();
  const size_t max_scan = std::min<size_t>(n * 2U + 1U, 256U);

  for (size_t step = 0; step < max_scan && !shard.map.empty(); ++step) {
    const auto& vals = shard.map.values();
    if (shard.clock_hand >= vals.size()) shard.clock_hand = 0;
    const auto& kv = vals[shard.clock_hand];

    if (is_expired(kv.second.record, now_sec) ||
        kv.second.record.state == SessionState::kClosed) {
      const std::string victim = kv.first;
      erase_victim(victim);
      return;
    }
    if (kv.second.referenced.load() == 0) {
      const std::string victim = kv.first;
      erase_victim(victim);
      return;
    }
    kv.second.referenced.clear();
    ++shard.clock_hand;
  }

  if (!shard.map.empty()) {
    const auto& vals = shard.map.values();
    const size_t idx = (shard.clock_hand < vals.size()) ? shard.clock_hand : 0;
    const std::string victim = vals[idx].first;
    erase_victim(victim);
  }
}

SessionTable::UpsertResult SessionTable::upsert(UpsertInput input, uint32_t now_sec) {
  validate_upsert_input(input);
  if (now_sec == 0) now_sec = monotonic_now_sec();

  dedup_digests_preserve_order(input.prefix_hashes);

  const uint32_t effective_ttl = input.ttl_sec.value_or(cfg_.default_ttl_sec);
  auto& shard = shards_[shard_for(input.session_id)];
  std::unique_lock<std::shared_mutex> lock(shard.mu);

  // Explicit ttl_sec == 0 expires immediately, releases held refs, and retains nothing.
  if (effective_ttl == 0) {
    std::vector<Digest32> zero_refs;
    std::string zero_ref_model;
    auto it = shard.map.find(input.session_id);
    if (it != shard.map.end()) {
      std::string old_model = std::move(it->second.record.model_spec);
      std::vector<Digest32> old_hashes = std::move(it->second.record.prefix_hashes);
      shard.map.erase(it);
      if (block_refs_ != nullptr && !old_hashes.empty()) {
        zero_refs = block_refs_->release_refs(old_model, old_hashes, now_sec);
        if (!zero_refs.empty()) zero_ref_model = std::move(old_model);
      }
    }
    return UpsertResult{false,
                        false,
                        true,
                        input.last_inst_id,
                        now_sec,
                        now_sec,
                        0U,
                        std::move(zero_refs),
                        std::move(zero_ref_model)};
  }

  const uint32_t expires_at = saturating_add_u32(now_sec, effective_ttl);
  auto it = shard.map.find(input.session_id);
  const bool has_live_old = (it != shard.map.end()) && !is_expired(it->second.record, now_sec);

  // Parallel-fork fallback mode (`merge_prefix = true`) on a live existing session:
  // union incoming prefix_hashes without decrementing any previously held block refs.
  if (input.merge_prefix && has_live_old) {
    auto& entry = it->second;
    auto& rec = entry.record;
    if (!rec.prefix_hashes.empty() && !input.model_spec.empty() &&
        rec.model_spec != input.model_spec) {
      throw std::invalid_argument(
          "merge_prefix cannot switch model_spec on an active session with non-empty prefix_hashes");
    }
    const std::string effective_model =
        (!rec.prefix_hashes.empty() && input.model_spec.empty()) ? rec.model_spec
                                                                 : input.model_spec;

    const std::vector<Digest32> newly_added =
        compute_merge_additions(rec.prefix_hashes, input.prefix_hashes);
    if (rec.prefix_hashes.size() + newly_added.size() > kMaxSessionPrefixHashes) {
      throw std::invalid_argument("merged prefix_hashes exceeds max entries (4096)");
    }

    if (!newly_added.empty()) {
      rec.prefix_hashes.reserve(rec.prefix_hashes.size() + newly_added.size());
    }

    if (block_refs_ != nullptr && !newly_added.empty()) {
      static const std::vector<Digest32> kEmpty;
      (void)block_refs_->apply_diff(effective_model, newly_added, {}, kEmpty, now_sec);
    }

    rec.model_spec = effective_model;
    rec.last_instance_name = std::move(input.last_instance_name);
    rec.last_inst_id = input.last_inst_id;
    rec.state = input.state;
    rec.eta_ms = input.eta_ms;
    rec.reuse_prob = input.reuse_prob;
    rec.ttl_sec = effective_ttl;
    rec.expires_at_sec = expires_at;
    rec.updated_at_sec = now_sec;
    if (!newly_added.empty()) {
      rec.prefix_hashes.insert(rec.prefix_hashes.end(), newly_added.begin(), newly_added.end());
    }
    entry.referenced.mark();

    return UpsertResult{true,
                        false,
                        false,
                        rec.last_inst_id,
                        expires_at,
                        now_sec,
                        rec.prefix_hashes.size(),
                        {},
                        {}};
  }

  bool created = false;
  std::string old_model;
  std::vector<Digest32> old_hashes;

  if (it == shard.map.end()) {
    if (shard.map.size() >= max_per_shard_) {
      evict_clock_locked(shard, now_sec);
    }
    auto [ins_it, ok] = shard.map.emplace(input.session_id, Entry{});
    (void)ok;
    it = ins_it;
    created = true;
  } else {
    if (is_expired(it->second.record, now_sec)) {
      created = true;
    }
    old_model = std::move(it->second.record.model_spec);
    old_hashes = std::move(it->second.record.prefix_hashes);
  }

  std::vector<Digest32> zero_refs;
  std::string zero_ref_model;
  if (block_refs_ != nullptr && (!old_hashes.empty() || !input.prefix_hashes.empty())) {
    if (old_model == input.model_spec) {
      std::vector<Digest32> added;
      std::vector<Digest32> removed;
      compute_digest_diff(old_hashes, input.prefix_hashes, added, removed);
      zero_refs = block_refs_->apply_diff(input.model_spec, added, old_model, removed, now_sec);
    } else {
      zero_refs = block_refs_->apply_diff(input.model_spec, input.prefix_hashes, old_model,
                                          old_hashes, now_sec);
    }
    if (!zero_refs.empty()) {
      zero_ref_model = std::move(old_model);
    }
  }

  auto& entry = it->second;
  auto& rec = entry.record;
  rec.session_id = std::move(input.session_id);
  rec.model_spec = std::move(input.model_spec);
  rec.last_instance_name = std::move(input.last_instance_name);
  rec.last_inst_id = input.last_inst_id;
  rec.state = input.state;
  rec.eta_ms = input.eta_ms;
  rec.reuse_prob = input.reuse_prob;
  rec.ttl_sec = effective_ttl;
  rec.expires_at_sec = expires_at;
  rec.updated_at_sec = now_sec;
  rec.prefix_hashes = std::move(input.prefix_hashes);
  entry.referenced.mark();

  return UpsertResult{true,
                      created,
                      false,
                      rec.last_inst_id,
                      expires_at,
                      now_sec,
                      rec.prefix_hashes.size(),
                      std::move(zero_refs),
                      std::move(zero_ref_model)};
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
  view.directory_epoch = snap.directory_epoch;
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
  view.model_spec = rec.model_spec;
  view.last_instance_name = rec.last_instance_name;
  view.last_inst_id = rec.last_inst_id;
  view.last_instance_live =
      (rec.last_inst_id != kEmptyInstId) && snap.is_live(rec.last_inst_id);
  view.state = rec.state;
  view.eta_ms = rec.eta_ms;
  view.reuse_prob = rec.reuse_prob;
  view.ttl_sec = rec.ttl_sec;
  view.expires_at_sec = rec.expires_at_sec;
  view.updated_at_sec = rec.updated_at_sec;
  view.prefix_len = rec.prefix_hashes.size();
  return view;
}

SessionTable::EraseResult SessionTable::erase(std::string_view session_id,
                                              uint32_t now_sec) {
  EraseResult out;
  if (session_id.empty() || session_id.size() > kMaxSessionIdLen) return out;
  if (now_sec == 0) now_sec = monotonic_now_sec();

  auto& shard = shards_[shard_for(session_id)];
  std::unique_lock<std::shared_mutex> lock(shard.mu);
  auto it = shard.map.find(session_id);
  if (it == shard.map.end()) return out;
  const bool was_live = !is_expired(it->second.record, now_sec);
  std::string old_model = std::move(it->second.record.model_spec);
  std::vector<Digest32> old_hashes = std::move(it->second.record.prefix_hashes);
  shard.map.erase(it);
  if (block_refs_ != nullptr && !old_hashes.empty()) {
    out.zero_ref_hashes = block_refs_->release_refs(old_model, old_hashes, now_sec);
    if (!out.zero_ref_hashes.empty()) {
      out.zero_ref_model_spec = std::move(old_model);
    }
  }
  out.deleted = was_live;
  return out;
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
      std::string old_model = std::move(it->second.record.model_spec);
      std::vector<Digest32> old_hashes = std::move(it->second.record.prefix_hashes);
      shard.map.erase(it);
      ++res.evicted_sessions;
      ++shard.gc_evicted_sessions;
      if (block_refs_ != nullptr && !old_hashes.empty()) {
        const auto zero = block_refs_->release_refs(old_model, old_hashes, now_sec);
        res.zero_ref_blocks += zero.size();
      }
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
