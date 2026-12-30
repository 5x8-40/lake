#include "kvcm_index/index_engine.h"

#include <algorithm>
#include <array>
#include <chrono>
#include <stdexcept>

#include "kvcm_index/hasher.h"

namespace kvcm::index {

namespace {

constexpr size_t kStackCandCap = 64;

void append_range(std::vector<BlockRange>& ranges, uint32_t block_idx,
                  BlockRangeState state, uint8_t media) {
  if (!ranges.empty()) {
    auto& last = ranges.back();
    if (last.end == block_idx && last.state == state && last.media == media) {
      last.end = block_idx + 1;
      return;
    }
  }
  ranges.push_back(BlockRange{block_idx, block_idx + 1, state, media});
}

class QueryEvaluator {
 public:
  QueryEvaluator(const std::string& decision_id, const std::string& model_spec,
                 uint32_t block_size, bool include_ranges,
                 const std::vector<CandidateInput>& candidates,
                 const InstanceDirectory::Snapshot& snap,
                 const ChunkTable* table, uint32_t now_sec)
      : block_size_(block_size),
        include_ranges_(include_ranges),
        snap_(snap),
        table_(table),
        now_sec_(now_sec) {
    result_.decision_id = decision_id;
    result_.model_spec = model_spec;
    result_.directory_epoch = snap.directory_epoch;
    result_.block_size = block_size;

    const size_t n = candidates.size();
    result_.candidates.resize(n);
    cand_ids_.resize(n, kEmptyInstId);
    states_.resize(n);
    if (n > kStackCandCap) heap_hits_.resize(n, 0);

    for (size_t i = 0; i < n; ++i) {
      auto& out = result_.candidates[i];
      out.instance_name = candidates[i].instance_name;
      out.incarnation = candidates[i].incarnation;
      uint32_t inst_id = kEmptyInstId;
      out.status = snap.resolve_candidate(candidates[i].instance_name,
                                          candidates[i].incarnation, inst_id);
      if (out.status == CandidateStatus::kOk) {
        cand_ids_[i] = inst_id;
        states_[i].ok = states_[i].active_local = states_[i].active_fillable = true;
      }
    }
  }

  bool process_block(uint32_t block_idx, const Digest32& digest) {
    const size_t n = cand_ids_.size();
    std::array<uint8_t, kStackCandCap> stack_hits{};
    uint8_t* hits = (n <= kStackCandCap) ? stack_hits.data() : heap_hits_.data();

    ChunkTable::ProbeBlockResult probe;
    if (table_ != nullptr) {
      probe = table_->probe_block(digest, snap_, now_sec_, cand_ids_.data(), n, hits);
    } else {
      for (size_t i = 0; i < n; ++i) hits[i] = 0;
    }

    if (active_pool_) {
      if (probe.pool_state == PoolState::kPresent) {
        ++pool_blocks_;
      } else {
        active_pool_ = false;
      }
    }

    for (size_t i = 0; i < n; ++i) {
      auto& st = states_[i];
      if (!st.ok) {
        if (include_ranges_) {
          append_range(result_.candidates[i].ranges, block_idx,
                       BlockRangeState::kUnknown, kMediaNone);
        }
        continue;
      }
      if (hits[i]) {
        if (st.active_local) ++st.local_blocks;
        if (st.active_fillable) ++st.fillable_blocks;
        continue;
      }
      BlockRangeState state = BlockRangeState::kUnknown;
      uint8_t media = kMediaNone;
      if (probe.pool_state == PoolState::kPresent) {
        state = BlockRangeState::kRemote;
        media = probe.media;
        st.active_local = false;
        if (st.active_fillable) ++st.fillable_blocks;
      } else {
        if (probe.pool_state == PoolState::kAbsent) {
          media = probe.media;
          state = (media != kMediaNone) ? BlockRangeState::kMediaOnly
                                        : BlockRangeState::kMissing;
        }
        st.active_local = false;
        st.active_fillable = false;
      }
      if (include_ranges_) {
        append_range(result_.candidates[i].ranges, block_idx, state, media);
      }
    }
    return include_ranges_ || active_pool_;
  }

  QueryResult finish() {
    result_.pool_prefix_tokens = pool_blocks_ * block_size_;
    for (size_t i = 0; i < result_.candidates.size(); ++i) {
      result_.candidates[i].local_prefix_tokens = states_[i].local_blocks * block_size_;
      result_.candidates[i].fillable_prefix_tokens = states_[i].fillable_blocks * block_size_;
    }
    return std::move(result_);
  }

 private:
  struct CandState {
    bool ok = false;
    bool active_local = false;
    bool active_fillable = false;
    uint64_t local_blocks = 0;
    uint64_t fillable_blocks = 0;
  };

  uint32_t block_size_;
  bool include_ranges_;
  const InstanceDirectory::Snapshot& snap_;
  const ChunkTable* table_;
  uint32_t now_sec_;

  QueryResult result_;
  std::vector<uint32_t> cand_ids_;
  std::vector<CandState> states_;
  std::vector<uint8_t> heap_hits_;
  bool active_pool_ = true;
  uint64_t pool_blocks_ = 0;
};

uint32_t resolve_write_inst_id(const InstanceDirectory::Snapshot& snap,
                               std::string_view instance_name,
                               std::string_view incarnation,
                               uint32_t explicit_inst_id) noexcept {
  if (explicit_inst_id != kEmptyInstId) {
    if (!instance_name.empty()) {
      uint32_t resolved = kEmptyInstId;
      if (snap.resolve_candidate(instance_name, incarnation, resolved) !=
              CandidateStatus::kOk ||
          resolved != explicit_inst_id) {
        return kEmptyInstId;
      }
    }
    return snap.is_live(explicit_inst_id) ? explicit_inst_id : kEmptyInstId;
  }
  if (instance_name.empty()) return kEmptyInstId;
  uint32_t resolved = kEmptyInstId;
  return (snap.resolve_candidate(instance_name, incarnation, resolved) ==
          CandidateStatus::kOk)
             ? resolved
             : kEmptyInstId;
}

}  // namespace

IndexEngine::IndexEngine() : IndexEngine(Config{}) {}

IndexEngine::IndexEngine(Config cfg)
    : cfg_(std::move(cfg)),
      directory_(cfg_.directory),
      branch_refs_(cfg_.branch_refs),
      sessions_(cfg_.sessions, &branch_refs_) {
  if (cfg_.enable_background_gc && cfg_.gc_interval_ms > 0) {
    gc_thread_ = std::thread([this]() { gc_loop(); });
  }
}

IndexEngine::~IndexEngine() {
  {
    std::lock_guard<std::mutex> lock(gc_mu_);
    stop_gc_.store(true, std::memory_order_release);
  }
  gc_cv_.notify_all();
  if (gc_thread_.joinable()) gc_thread_.join();
}

void IndexEngine::gc_loop() {
  std::unique_lock<std::mutex> lock(gc_mu_);
  while (!stop_gc_.load(std::memory_order_acquire)) {
    gc_cv_.wait_for(lock, std::chrono::milliseconds(cfg_.gc_interval_ms),
                    [this]() { return stop_gc_.load(std::memory_order_acquire); });
    if (stop_gc_.load(std::memory_order_acquire)) break;
    lock.unlock();
    run_gc_step(cfg_.gc_batch_size, monotonic_now_sec());
    lock.lock();
  }
}

InstanceDirectory::RegisterResult IndexEngine::register_instance(
    std::string_view instance_name, std::string_view incarnation) {
  return directory_.register_instance(instance_name, incarnation);
}

InstanceDirectory::UnregisterResult IndexEngine::unregister_instance(
    std::string_view instance_name, std::string_view incarnation) {
  return directory_.unregister_instance(instance_name, incarnation);
}

std::shared_ptr<ChunkTable> IndexEngine::register_model_spec(const ModelSpecConfig& cfg) {
  if (cfg.model_spec.empty()) throw std::invalid_argument("model_spec must not be empty");
  if (cfg.model_spec.size() > kMaxModelSpecLen) {
    throw std::invalid_argument("model_spec exceeds max length (256)");
  }
  if (cfg.kv_dtype.size() > kMaxKvDtypeLen) {
    throw std::invalid_argument("kv_dtype exceeds max length (64)");
  }
  if (cfg.block_size == 0) throw std::invalid_argument("block_size must be > 0");
  ModelSpecConfig normalized = cfg;
  if (normalized.num_shards == 0) normalized.num_shards = cfg_.model_defaults.num_shards;
  if (normalized.hash_seed.empty()) normalized.hash_seed = cfg_.model_defaults.hash_seed;
  if (normalized.kv_dtype.empty()) normalized.kv_dtype = cfg_.model_defaults.kv_dtype;

  std::unique_lock<std::shared_mutex> lock(models_mu_);
  auto it = models_.find(normalized.model_spec);
  if (it != models_.end()) {
    const auto& existing = it->second->config();
    if (existing.block_size != normalized.block_size ||
        existing.hash_seed != normalized.hash_seed ||
        existing.kv_dtype != normalized.kv_dtype) {
      throw std::invalid_argument("model_spec already registered with conflicting config: " +
                                  normalized.model_spec);
    }
    return it->second;
  }
  auto table = std::make_shared<ChunkTable>(std::move(normalized));
  models_.emplace(cfg.model_spec, table);
  return table;
}

std::shared_ptr<ChunkTable> IndexEngine::find_model_spec(std::string_view model_spec) const {
  std::shared_lock<std::shared_mutex> lock(models_mu_);
  auto it = models_.find(model_spec);
  return (it == models_.end()) ? nullptr : it->second;
}

std::shared_ptr<ChunkTable> IndexEngine::get_or_create_model_spec(std::string_view model_spec) {
  if (model_spec.empty()) throw std::invalid_argument("model_spec must not be empty");
  if (model_spec.size() > kMaxModelSpecLen) {
    throw std::invalid_argument("model_spec exceeds max length (256)");
  }
  if (auto existing = find_model_spec(model_spec)) return existing;
  if (!cfg_.model_defaults.auto_create) return nullptr;

  std::unique_lock<std::shared_mutex> lock(models_mu_);
  auto it = models_.find(model_spec);
  if (it != models_.end()) return it->second;
  const std::string key(model_spec);
  ModelSpecConfig cfg{key,
                      {},
                      cfg_.model_defaults.kv_dtype,
                      cfg_.model_defaults.block_size,
                      cfg_.model_defaults.hash_seed,
                      cfg_.model_defaults.num_shards,
                      cfg_.model_defaults.max_chunks};
  auto table = std::make_shared<ChunkTable>(std::move(cfg));
  models_.emplace(key, table);
  return table;
}

std::vector<std::shared_ptr<ChunkTable>> IndexEngine::list_tables() const {
  std::shared_lock<std::shared_mutex> lock(models_mu_);
  std::vector<std::shared_ptr<ChunkTable>> out;
  out.reserve(models_.size());
  for (const auto& kv : models_) out.push_back(kv.second);
  return out;
}

QueryResult IndexEngine::query_by_hash(const QueryByHashRequest& req,
                                       uint32_t now_sec) const {
  const auto& snap = directory_.borrow_tls_snapshot();
  auto table = find_model_spec(req.model_spec);
  const uint32_t effective_now = now_sec ? now_sec : monotonic_now_sec();
  const uint32_t block_size =
      table ? table->config().block_size
            : (req.block_size_override ? req.block_size_override
                                       : cfg_.model_defaults.block_size);
  QueryEvaluator eval(req.decision_id, req.model_spec, block_size, req.include_ranges,
                      req.candidates, snap, table.get(), effective_now);
  for (uint32_t i = 0; i < static_cast<uint32_t>(req.seq_hashes.size()); ++i) {
    if (!eval.process_block(i, req.seq_hashes[i])) break;
  }
  auto res = eval.finish();
  if (!req.session_id.empty()) {
    res.session = sessions_.get_view(req.session_id, req.branch_id, snap, effective_now);
  }
  return res;
}

QueryResult IndexEngine::query_by_tokens(const QueryByTokensRequest& req,
                                         uint32_t now_sec) const {
  const auto& snap = directory_.borrow_tls_snapshot();
  auto table = find_model_spec(req.model_spec);
  const uint32_t effective_now = now_sec ? now_sec : monotonic_now_sec();
  const uint32_t block_size =
      table ? table->config().block_size
            : (req.block_size_override ? req.block_size_override
                                       : cfg_.model_defaults.block_size);
  if (block_size == 0) throw std::invalid_argument("block_size must be > 0");
  const std::string& hash_seed =
      table ? table->config().hash_seed
            : (!req.hash_seed_override.empty() ? req.hash_seed_override
                                               : cfg_.model_defaults.hash_seed);

  QueryEvaluator eval(req.decision_id, req.model_spec, block_size, req.include_ranges,
                      req.candidates, snap, table.get(), effective_now);
  auto finalize = [&]() {
    auto res = eval.finish();
    if (!req.session_id.empty()) {
      res.session = sessions_.get_view(req.session_id, req.branch_id, snap, effective_now);
    }
    return res;
  };

  const size_t num_full_blocks = req.token_ids.size() / block_size;
  if (num_full_blocks == 0) return finalize();

  VllmChainHasher hasher(hash_seed);
  if (!req.include_ranges) {
    size_t batch_size = 8;
    std::vector<Digest32> batch_digests;
    batch_digests.reserve(64);
    for (size_t block_idx = 0; block_idx < num_full_blocks;) {
      const size_t take = std::min(batch_size, num_full_blocks - block_idx);
      batch_digests.clear();
      hasher.next_blocks(req.token_ids.data() + block_idx * block_size,
                         block_size, take, batch_digests);
      for (size_t j = 0; j < take; ++j) {
        if (!eval.process_block(static_cast<uint32_t>(block_idx + j), batch_digests[j])) {
          return finalize();
        }
      }
      block_idx += take;
      batch_size = std::min<size_t>(batch_size * 2, 512);
    }
  } else {
    for (size_t block_idx = 0; block_idx < num_full_blocks; ++block_idx) {
      eval.process_block(static_cast<uint32_t>(block_idx),
                         hasher.next_block(req.token_ids.data() + block_idx * block_size,
                                           block_size));
    }
  }
  return finalize();
}

ChunkTable::BatchReadyResult IndexEngine::batch_mark_ready(
    std::string_view model_spec, std::string_view instance_name,
    std::string_view incarnation, uint32_t inst_id,
    const std::vector<Digest32>& digests, uint8_t media, uint32_t ttl_sec,
    uint32_t* out_resolved_inst_id, uint32_t now_sec) {
  const uint32_t resolved = resolve_write_inst_id(
      directory_.borrow_tls_snapshot(), instance_name, incarnation, inst_id);
  if (out_resolved_inst_id) *out_resolved_inst_id = resolved;
  if (resolved == kEmptyInstId) return {0, digests.size()};

  auto table = get_or_create_model_spec(model_spec);
  if (!table) throw std::invalid_argument("unknown model_spec: " + std::string(model_spec));
  return table->batch_mark_ready(directory_, resolved, digests, media, ttl_sec,
                                 (now_sec > 0) ? now_sec : monotonic_now_sec());
}

ChunkTable::BatchPoolStatusResult IndexEngine::batch_apply_pool_status(
    std::string_view model_spec, const std::vector<PoolStatusItem>& items,
    uint32_t now_sec) {
  auto table = get_or_create_model_spec(model_spec);
  if (!table) throw std::invalid_argument("unknown model_spec: " + std::string(model_spec));
  return table->batch_apply_pool_status(directory_, items,
                                        (now_sec > 0) ? now_sec : monotonic_now_sec());
}

ChunkTable::BatchInvalidateResult IndexEngine::batch_invalidate_instance(
    std::string_view model_spec, std::string_view instance_name,
    std::string_view incarnation, uint32_t inst_id,
    const std::vector<Digest32>& digests) {
  auto table = find_model_spec(model_spec);
  if (!table) return {0, digests.size()};
  const auto& snap = directory_.borrow_tls_snapshot();
  uint32_t resolved = inst_id;
  if (!instance_name.empty()) {
    uint32_t by_name_id = kEmptyInstId;
    if (snap.resolve_candidate(instance_name, incarnation, by_name_id) !=
        CandidateStatus::kOk) {
      return {0, digests.size()};
    }
    if (resolved != kEmptyInstId && resolved != by_name_id) {
      return {0, digests.size()};
    }
    resolved = by_name_id;
  }
  if (resolved == kEmptyInstId) return {0, digests.size()};
  return table->batch_invalidate_instance(resolved, digests);
}

ChunkTable::BatchRemoveResult IndexEngine::batch_remove_pool(
    std::string_view model_spec, const std::vector<Digest32>& digests,
    uint32_t ttl_sec, uint32_t now_sec) {
  auto table = find_model_spec(model_spec);
  if (!table) return {0, digests.size()};
  return table->batch_remove_pool(digests, ttl_sec,
                                  (now_sec > 0) ? now_sec : monotonic_now_sec());
}

IndexEngine::SessionUpsertResult IndexEngine::upsert_session(
    SessionTable::UpsertInput input, uint32_t now_sec) {
  const auto& snap = directory_.borrow_tls_snapshot();
  if (!input.last_instance_name.empty()) {
    const auto it = snap.by_name.find(input.last_instance_name);
    if (input.last_inst_id == kEmptyInstId) {
      if (it != snap.by_name.end()) {
        input.last_inst_id = it->second.inst_id;
      }
    } else if (it == snap.by_name.end() || it->second.inst_id != input.last_inst_id) {
      throw std::invalid_argument(
          "last_instance_name and last_inst_id mismatch in InstanceDirectory");
    }
  }
  const uint32_t effective_now = (now_sec > 0) ? now_sec : monotonic_now_sec();
  auto r = sessions_.upsert(std::move(input), effective_now);
  const bool live =
      (r.last_inst_id != kEmptyInstId) && snap.is_live(r.last_inst_id);
  return SessionUpsertResult{r.stored,
                             r.created,
                             r.expired_immediately,
                             std::move(r.branch_id),
                             std::move(r.parent_branch_id),
                             r.last_inst_id,
                             live,
                             r.expires_at_sec,
                             r.updated_at_sec,
                             r.prefix_len,
                             std::move(r.zero_ref_hashes),
                             std::move(r.zero_ref_model_spec),
                             snap.directory_epoch};
}

IndexEngine::SessionGetResult IndexEngine::get_session(std::string_view session_id,
                                                       std::string_view branch_id,
                                                       uint32_t now_sec) const {
  const auto& snap = directory_.borrow_tls_snapshot();
  const uint32_t effective_now = (now_sec > 0) ? now_sec : monotonic_now_sec();
  auto rec = sessions_.get(session_id, branch_id, effective_now);
  const bool live = rec.has_value() && rec->last_inst_id != kEmptyInstId &&
                    snap.is_live(rec->last_inst_id);
  return SessionGetResult{std::move(rec), live, snap.directory_epoch};
}

SessionTable::EraseResult IndexEngine::delete_session(std::string_view session_id,
                                                      std::string_view branch_id,
                                                      uint32_t now_sec) {
  const uint32_t effective_now = (now_sec > 0) ? now_sec : monotonic_now_sec();
  return sessions_.erase(session_id, branch_id, effective_now);
}

BranchRefTable::DrainResult IndexEngine::drain_zero_ref(
    size_t max_items, std::string_view model_spec_filter) {
  return branch_refs_.drain_zero_ref(max_items, model_spec_filter);
}

std::vector<uint32_t> IndexEngine::get_block_ref_counts(
    std::string_view model_spec, const std::vector<Digest32>& digests) const {
  return branch_refs_.get_ref_counts(model_spec, digests);
}

ChunkTable::GcStepResult IndexEngine::run_gc_step(size_t batch_size, uint32_t now_sec) {
  const uint32_t effective_now = (now_sec > 0) ? now_sec : monotonic_now_sec();
  sessions_.gc_sweep_one_shard(batch_size, effective_now);
  directory_.prune_expired_tombstones(effective_now);

  auto tables = list_tables();
  if (tables.empty()) return {};
  const size_t idx = next_gc_model_.fetch_add(1, std::memory_order_relaxed) % tables.size();
  return tables[idx]->gc_sweep_one_shard(directory_, batch_size, effective_now);
}

EngineStats IndexEngine::stats() const {
  EngineStats out;
  {
    const auto& snap = directory_.borrow_tls_snapshot();
    out.live_instances = snap.live_set.size();
    out.tombstones = snap.tombstones.size();
    out.next_inst_id = snap.next_inst_id;
    out.directory_epoch = snap.directory_epoch;
  }

  auto tables = list_tables();
  out.model_count = tables.size();
  out.per_model.reserve(tables.size());
  for (const auto& t : tables) {
    auto ts = t->stats();
    out.total_chunks += ts.total_chunks;
    out.inline_chunks += ts.inline_chunks;
    out.overflow_chunks += ts.overflow_chunks;
    out.clock_evictions += ts.clock_evictions;
    out.gc_sweeps += ts.gc_sweeps;
    out.gc_pruned_inst_refs += ts.gc_pruned_inst_refs;
    out.gc_shrunk_overflows += ts.gc_shrunk_overflows;
    out.gc_evicted_rows += ts.gc_evicted_rows;
    out.per_model.push_back(std::move(ts));
  }
  const auto ss = sessions_.stats();
  out.active_sessions = ss.active_sessions;
  out.session_evictions = ss.clock_evictions;
  out.session_gc_sweeps = ss.gc_sweeps;
  out.session_gc_evicted = ss.gc_evicted_sessions;

  const auto br = branch_refs_.stats();
  out.referenced_blocks = br.referenced_blocks;
  out.zero_ref_queue_size = br.zero_ref_queue_size;
  out.zero_ref_enqueued_total = br.zero_ref_enqueued_total;
  out.zero_ref_drained_total = br.zero_ref_drained_total;
  out.zero_ref_dropped_total = br.zero_ref_dropped_total;

  read_process_memory_bytes(out.rss_bytes, out.vm_size_bytes);
  return out;
}

}  // namespace kvcm::index
