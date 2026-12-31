#include "kvcm_index/index_engine.h"

#include <algorithm>
#include <array>
#include <chrono>
#include <limits>
#include <stdexcept>

#include "kvcm_index/hasher.h"

namespace kvcm::index {

namespace {

constexpr size_t kStackCandCap = 64;

uint64_t hash_model_spec(std::string_view s) noexcept {
  return StringViewHash{}(s);
}

void append_fetch_segment(std::vector<FetchSegment>& segs, uint32_t block_idx,
                          FetchSegmentSource source, uint8_t media) {
  if (!segs.empty()) {
    auto& last = segs.back();
    if (last.end == block_idx && last.source == source && last.media == media) {
      last.end = block_idx + 1;
      return;
    }
  }
  segs.push_back(FetchSegment{block_idx, block_idx + 1, source, media});
}

FetchSegmentSource classify_secondary_media(uint8_t media) noexcept {
  const bool has_nof = (media & kMediaNof) != 0;
  const bool has_3fs = (media & kMediaDisk) != 0;
  const bool has_local_disk = (media & kMediaLocalDisk) != 0;
  const int count = (has_nof ? 1 : 0) + (has_3fs ? 1 : 0) + (has_local_disk ? 1 : 0);
  if (count > 1) return FetchSegmentSource::kSecondaryMedia;
  if (has_nof) return FetchSegmentSource::kNof;
  if (has_3fs) return FetchSegmentSource::k3fs;
  if (has_local_disk) return FetchSegmentSource::kLocalDisk;
  return FetchSegmentSource::kMissing;
}

class QueryEvaluator {
 public:
  QueryEvaluator(const std::string& service_boot_id, const std::string& decision_id,
                 const std::string& model_spec,
                 uint64_t model_hash, uint32_t block_size,
                 bool include_fetch_segments, bool include_telemetry,
                 bool include_hotness, bool record_hotness,
                 const std::vector<CandidateInput>& candidates,
                 const InstanceDirectory::Snapshot& snap,
                 const ChunkTable* pool_table, const HbmTable* hbm_table,
                 const InstanceTelemetryTable& telemetry_table,
                 const HotnessSketch& hotness_sketch,
                 uint32_t now_sec, uint64_t now_ms)
      : model_hash_(model_hash),
        block_size_(block_size),
        include_fetch_segments_(include_fetch_segments),
        include_hotness_(include_hotness),
        record_hotness_(record_hotness),
        snap_(snap),
        pool_table_(pool_table),
        hbm_table_(hbm_table),
        hotness_sketch_(hotness_sketch),
        now_sec_(now_sec) {
    result_.decision_id = decision_id;
    result_.model_spec = model_spec;
    result_.service_boot_id = service_boot_id;
    result_.directory_epoch = snap.directory_epoch;
    result_.block_size = block_size;

    const size_t n = candidates.size();
    result_.candidates.resize(n);
    cand_inst_ids_.resize(n, kEmptyInstId);
    cand_hbm_slots_.resize(n, kEmptyInstId);
    states_.resize(n);
    if (n > kStackCandCap) {
      heap_dram_hits_.resize(n, 0);
      heap_hbm_conf_.resize(n, 0);
      heap_hbm_spec_.resize(n, 0);
    }

    std::shared_ptr<const InstanceTelemetryTable::Snapshot> tel_snap;
    if (include_telemetry) tel_snap = telemetry_table.snapshot();

    for (size_t i = 0; i < n; ++i) {
      auto& out = result_.candidates[i];
      out.instance_name = candidates[i].instance_name;
      out.incarnation = candidates[i].incarnation;
      uint32_t inst_id = kEmptyInstId;
      uint32_t hbm_slot = kEmptyInstId;
      out.status = snap.resolve_candidate(candidates[i].instance_name,
                                          candidates[i].incarnation,
                                          inst_id, &hbm_slot);
      if (out.status == CandidateStatus::kOk) {
        cand_inst_ids_[i] = inst_id;
        cand_hbm_slots_[i] = hbm_slot;
        states_[i].ok = true;
        states_[i].active_hbm = true;
        states_[i].active_spec_hbm = true;
        states_[i].active_local_dram = true;
        states_[i].active_fillable = true;
        if (tel_snap != nullptr) {
          InstanceTelemetryView tv = telemetry_table.lookup(*tel_snap, inst_id, now_ms);
          if (tv.found) out.telemetry = tv;
        }
      }
    }
  }

  bool process_block(uint32_t block_idx, const Digest32& digest) {
    const size_t n = cand_inst_ids_.size();
    std::array<uint8_t, kStackCandCap> stack_dram{};
    std::array<uint8_t, kStackCandCap> stack_hbm_conf{};
    std::array<uint8_t, kStackCandCap> stack_hbm_spec{};
    uint8_t* dram_hits = (n <= kStackCandCap) ? stack_dram.data() : heap_dram_hits_.data();
    uint8_t* hbm_conf = (n <= kStackCandCap) ? stack_hbm_conf.data() : heap_hbm_conf_.data();
    uint8_t* hbm_spec = (n <= kStackCandCap) ? stack_hbm_spec.data() : heap_hbm_spec_.data();

    ChunkTable::ProbeBlockResult pool_probe;
    if (pool_table_ != nullptr) {
      pool_probe =
          pool_table_->probe_block(digest, snap_, now_sec_, cand_inst_ids_.data(), n, dram_hits);
    } else {
      for (size_t i = 0; i < n; ++i) dram_hits[i] = 0;
    }

    if (hbm_table_ != nullptr) {
      hbm_table_->probe_block(digest, snap_, now_sec_, cand_hbm_slots_.data(), n,
                              hbm_conf, hbm_spec);
    } else {
      for (size_t i = 0; i < n; ++i) {
        hbm_conf[i] = 0;
        hbm_spec[i] = 0;
      }
    }

    // Record hotness only for pool-facing reads (block is present in DRAM pool and not
    // already absorbed in confirmed HBM by every live candidate), matching pool-hotspot semantics.
    if (record_hotness_ || include_hotness_) {
      bool any_ok_cand = false;
      bool any_ok_hbm_miss = false;
      for (size_t i = 0; i < n; ++i) {
        if (!states_[i].ok) continue;
        any_ok_cand = true;
        if (hbm_conf[i] == 0) {
          any_ok_hbm_miss = true;
          break;
        }
      }
      const bool is_pool_facing_hit =
          (pool_probe.pool_state == PoolState::kPresent) && (!any_ok_cand || any_ok_hbm_miss);
      const uint8_t score = (record_hotness_ && is_pool_facing_hit)
                                ? hotness_sketch_.record_hit(model_hash_, digest)
                                : (include_hotness_
                                       ? hotness_sketch_.estimate(model_hash_, digest)
                                       : uint8_t{0});
      if (include_hotness_) {
        ++probed_blocks_;
        score_sum_ += score;
        if (!has_hot_sample_ || score > max_hit_score_) {
          has_hot_sample_ = true;
          max_hit_score_ = score;
          hottest_block_idx_ = block_idx;
          hottest_block_pool_replicas_ =
              (pool_probe.pool_state == PoolState::kPresent) ? pool_probe.live_dram_replicas : 0U;
        }
      }
    }

    if (active_pool_) {
      if (pool_probe.pool_state == PoolState::kPresent) {
        ++pool_blocks_;
      } else {
        active_pool_ = false;
      }
    }

    bool any_cand_active = false;
    for (size_t i = 0; i < n; ++i) {
      auto& st = states_[i];
      if (!st.ok) {
        if (include_fetch_segments_) {
          append_fetch_segment(result_.candidates[i].fetch_segments, block_idx,
                               FetchSegmentSource::kUnknown, kMediaNone);
        }
        continue;
      }

      if (hbm_conf[i]) {
        if (st.active_hbm) ++st.hbm_blocks;
      } else {
        st.active_hbm = false;
      }

      if (hbm_spec[i]) {
        if (st.active_spec_hbm) ++st.spec_hbm_blocks;
      } else {
        st.active_spec_hbm = false;
      }

      if (dram_hits[i]) {
        if (st.active_local_dram) ++st.local_dram_blocks;
      } else {
        st.active_local_dram = false;
      }

      const bool in_hbm = (hbm_conf[i] != 0);
      const bool in_local_dram = (dram_hits[i] != 0);
      const bool in_remote_dram = (pool_probe.pool_state == PoolState::kPresent);
      const bool in_secondary_media = (pool_probe.media != kMediaNone);

      if (in_hbm) {
        if (st.active_fillable) ++st.fillable_blocks;
      } else if (in_local_dram) {
        if (st.active_fillable) ++st.fillable_blocks;
        if (include_fetch_segments_) {
          append_fetch_segment(result_.candidates[i].fetch_segments, block_idx,
                               FetchSegmentSource::kLocalDram, pool_probe.media);
        }
      } else if (in_remote_dram) {
        if (st.active_fillable) ++st.fillable_blocks;
        if (include_fetch_segments_) {
          append_fetch_segment(result_.candidates[i].fetch_segments, block_idx,
                               FetchSegmentSource::kRemoteDram, pool_probe.media);
        }
      } else if (in_secondary_media) {
        if (st.active_fillable) ++st.fillable_blocks;
        if (include_fetch_segments_) {
          append_fetch_segment(result_.candidates[i].fetch_segments, block_idx,
                               classify_secondary_media(pool_probe.media),
                               pool_probe.media);
        }
      } else {
        st.active_fillable = false;
        if (include_fetch_segments_) {
          const FetchSegmentSource src =
              (pool_probe.pool_state == PoolState::kAbsent)
                  ? FetchSegmentSource::kMissing
                  : FetchSegmentSource::kUnknown;
          append_fetch_segment(result_.candidates[i].fetch_segments, block_idx, src,
                               kMediaNone);
        }
      }

      if (st.active_hbm || st.active_spec_hbm || st.active_local_dram || st.active_fillable) {
        any_cand_active = true;
      }
    }

    return include_fetch_segments_ || active_pool_ || any_cand_active;
  }

  QueryResult finish() {
    result_.pool_prefix_tokens = pool_blocks_ * block_size_;
    for (size_t i = 0; i < result_.candidates.size(); ++i) {
      auto& out = result_.candidates[i];
      out.hbm_prefix_tokens = states_[i].hbm_blocks * block_size_;
      out.speculative_hbm_prefix_tokens = states_[i].spec_hbm_blocks * block_size_;
      out.local_dram_prefix_tokens = states_[i].local_dram_blocks * block_size_;
      out.fillable_prefix_tokens = states_[i].fillable_blocks * block_size_;
    }
    if (include_hotness_) {
      PrefixHotnessView hv;
      hv.max_score = max_hit_score_;
      hv.avg_score = (probed_blocks_ > 0)
                         ? static_cast<float>(score_sum_) / static_cast<float>(probed_blocks_)
                         : 0.0f;
      hv.hottest_block_idx = hottest_block_idx_;
      hv.hottest_block_pool_replicas = hottest_block_pool_replicas_;
      result_.prefix_hotness = hv;
    }
    return std::move(result_);
  }

 private:
  struct CandState {
    bool ok = false;
    bool active_hbm = false;
    bool active_spec_hbm = false;
    bool active_local_dram = false;
    bool active_fillable = false;
    uint64_t hbm_blocks = 0;
    uint64_t spec_hbm_blocks = 0;
    uint64_t local_dram_blocks = 0;
    uint64_t fillable_blocks = 0;
  };

  uint64_t model_hash_;
  uint32_t block_size_;
  bool include_fetch_segments_;
  bool include_hotness_;
  bool record_hotness_;
  const InstanceDirectory::Snapshot& snap_;
  const ChunkTable* pool_table_;
  const HbmTable* hbm_table_;
  const HotnessSketch& hotness_sketch_;
  uint32_t now_sec_;

  QueryResult result_;
  std::vector<uint32_t> cand_inst_ids_;
  std::vector<uint32_t> cand_hbm_slots_;
  std::vector<CandState> states_;
  std::vector<uint8_t> heap_dram_hits_;
  std::vector<uint8_t> heap_hbm_conf_;
  std::vector<uint8_t> heap_hbm_spec_;
  bool active_pool_ = true;
  uint64_t pool_blocks_ = 0;
  uint8_t max_hit_score_ = 0;
  uint64_t score_sum_ = 0;
  uint32_t hottest_block_idx_ = 0;
  uint32_t hottest_block_pool_replicas_ = 0;
  bool has_hot_sample_ = false;
  uint32_t probed_blocks_ = 0;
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

uint32_t resolve_hbm_slot(const InstanceDirectory::Snapshot& snap,
                          std::string_view instance_name,
                          std::string_view incarnation) noexcept {
  if (instance_name.empty()) return kEmptyInstId;
  uint32_t inst_id = kEmptyInstId;
  uint32_t hbm_slot = kEmptyInstId;
  if (snap.resolve_candidate(instance_name, incarnation, inst_id, &hbm_slot) !=
      CandidateStatus::kOk) {
    return kEmptyInstId;
  }
  return snap.is_hbm_live(hbm_slot) ? hbm_slot : kEmptyInstId;
}

}  // namespace

IndexEngine::IndexEngine() : IndexEngine(Config{}) {}

IndexEngine::IndexEngine(Config cfg)
    : cfg_(std::move(cfg)),
      directory_(cfg_.directory),
      block_refs_(cfg_.block_refs),
      sessions_(cfg_.sessions, &block_refs_),
      telemetry_(cfg_.telemetry),
      hotness_(cfg_.hotness) {
  HbmEventSink sink;
  sink.on_stored = [this](const std::string& ms, const std::string& inst,
                          const std::vector<Digest32>& digests) {
    HbmEventsInput ev;
    ev.model_spec = ms;
    ev.instance_name = inst;
    ev.stored = digests;
    apply_hbm_events(ev);
  };
  sink.on_removed = [this](const std::string& ms, const std::string& inst,
                           const std::vector<Digest32>& digests) {
    HbmEventsInput ev;
    ev.model_spec = ms;
    ev.instance_name = inst;
    ev.removed = digests;
    apply_hbm_events(ev);
  };
  sink.on_all_cleared = [this](const std::string& ms, const std::string& inst) {
    HbmEventsInput ev;
    ev.model_spec = ms;
    ev.instance_name = inst;
    ev.all_cleared = true;
    apply_hbm_events(ev);
  };
  zmq_subscriber_ = std::make_unique<ZmqKvEventSubscriber>(std::move(sink));

  if (cfg_.enable_background_gc && cfg_.gc_interval_ms > 0) {
    gc_thread_ = std::thread([this]() { gc_loop(); });
  }
}

IndexEngine::~IndexEngine() {
  if (zmq_subscriber_) zmq_subscriber_->stop();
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
  if (normalized.max_hbm_chunks == 0) {
    normalized.max_hbm_chunks = cfg_.model_defaults.max_hbm_chunks;
  }

  std::unique_lock<std::shared_mutex> lock(models_mu_);
  auto it = models_.find(normalized.model_spec);
  if (it != models_.end()) {
    const auto& existing = it->second.pool->config();
    if (existing.block_size != normalized.block_size ||
        existing.hash_seed != normalized.hash_seed ||
        existing.kv_dtype != normalized.kv_dtype) {
      throw std::invalid_argument("model_spec already registered with conflicting config: " +
                                  normalized.model_spec);
    }
    return it->second.pool;
  }
  ModelTables mt;
  mt.pool = std::make_shared<ChunkTable>(normalized);
  mt.hbm = std::make_shared<HbmTable>(normalized);
  mt.model_hash = hash_model_spec(normalized.model_spec);
  models_.emplace(cfg.model_spec, mt);
  return mt.pool;
}

IndexEngine::ModelTables IndexEngine::find_model_tables(
    std::string_view model_spec) const {
  std::shared_lock<std::shared_mutex> lock(models_mu_);
  auto it = models_.find(model_spec);
  return (it == models_.end()) ? ModelTables{} : it->second;
}

std::shared_ptr<ChunkTable> IndexEngine::find_model_spec(std::string_view model_spec) const {
  return find_model_tables(model_spec).pool;
}

std::shared_ptr<HbmTable> IndexEngine::find_hbm_table(std::string_view model_spec) const {
  return find_model_tables(model_spec).hbm;
}

IndexEngine::ModelTables IndexEngine::get_or_create_model_tables(
    std::string_view model_spec) {
  if (model_spec.empty()) throw std::invalid_argument("model_spec must not be empty");
  if (model_spec.size() > kMaxModelSpecLen) {
    throw std::invalid_argument("model_spec exceeds max length (256)");
  }
  auto existing = find_model_tables(model_spec);
  if (existing.pool != nullptr) return existing;
  if (!cfg_.model_defaults.auto_create) return {};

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
                      cfg_.model_defaults.max_chunks,
                      cfg_.model_defaults.max_hbm_chunks};
  ModelTables mt;
  mt.pool = std::make_shared<ChunkTable>(cfg);
  mt.hbm = std::make_shared<HbmTable>(cfg);
  mt.model_hash = hash_model_spec(key);
  models_.emplace(key, mt);
  return mt;
}

std::vector<IndexEngine::ModelTables> IndexEngine::list_model_tables() const {
  std::shared_lock<std::shared_mutex> lock(models_mu_);
  std::vector<ModelTables> out;
  out.reserve(models_.size());
  for (const auto& kv : models_) out.push_back(kv.second);
  return out;
}

QueryResult IndexEngine::query_by_hash(const QueryByHashRequest& req,
                                       uint32_t now_sec) const {
  const auto& snap = directory_.borrow_tls_snapshot();
  auto mt = find_model_tables(req.model_spec);
  const uint32_t effective_now = now_sec ? now_sec : monotonic_now_sec();
  const uint64_t now_ms = monotonic_now_ms();
  const uint32_t block_size =
      mt.pool ? mt.pool->config().block_size
              : (req.block_size_override ? req.block_size_override
                                         : cfg_.model_defaults.block_size);
  const uint64_t mh = mt.pool ? mt.model_hash : hash_model_spec(req.model_spec);

  QueryEvaluator eval(directory_.service_boot_id(), req.decision_id, req.model_spec, mh, block_size,
                      req.include_fetch_segments, req.include_telemetry,
                      req.include_hotness, req.record_hotness, req.candidates, snap,
                      mt.pool.get(), mt.hbm.get(), telemetry_, hotness_,
                      effective_now, now_ms);
  for (uint32_t i = 0; i < static_cast<uint32_t>(req.seq_hashes.size()); ++i) {
    if (!eval.process_block(i, req.seq_hashes[i])) break;
  }
  auto res = eval.finish();
  if (!req.session_id.empty()) {
    res.session = sessions_.get_view(req.session_id, snap, effective_now);
  }
  return res;
}

QueryResult IndexEngine::query_by_tokens(const QueryByTokensRequest& req,
                                         uint32_t now_sec) const {
  const auto& snap = directory_.borrow_tls_snapshot();
  auto mt = find_model_tables(req.model_spec);
  const uint32_t effective_now = now_sec ? now_sec : monotonic_now_sec();
  const uint64_t now_ms = monotonic_now_ms();
  const uint32_t block_size =
      mt.pool ? mt.pool->config().block_size
              : (req.block_size_override ? req.block_size_override
                                         : cfg_.model_defaults.block_size);
  if (block_size == 0) throw std::invalid_argument("block_size must be > 0");
  const std::string& hash_seed =
      mt.pool ? mt.pool->config().hash_seed
              : (!req.hash_seed_override.empty() ? req.hash_seed_override
                                                 : cfg_.model_defaults.hash_seed);
  const uint64_t mh = mt.pool ? mt.model_hash : hash_model_spec(req.model_spec);

  QueryEvaluator eval(directory_.service_boot_id(), req.decision_id, req.model_spec, mh, block_size,
                      req.include_fetch_segments, req.include_telemetry,
                      req.include_hotness, req.record_hotness, req.candidates, snap,
                      mt.pool.get(), mt.hbm.get(), telemetry_, hotness_,
                      effective_now, now_ms);
  auto finalize = [&]() {
    auto res = eval.finish();
    if (!req.session_id.empty()) {
      res.session = sessions_.get_view(req.session_id, snap, effective_now);
    }
    return res;
  };

  const size_t num_full_blocks = req.token_ids.size() / block_size;
  if (num_full_blocks == 0) return finalize();

  VllmChainHasher hasher(hash_seed);
  if (!req.include_fetch_segments) {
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

  auto mt = get_or_create_model_tables(model_spec);
  if (!mt.pool) throw std::invalid_argument("unknown model_spec: " + std::string(model_spec));
  return mt.pool->batch_mark_ready(directory_, resolved, digests, media, ttl_sec,
                                   (now_sec > 0) ? now_sec : monotonic_now_sec());
}

ChunkTable::BatchPoolStatusResult IndexEngine::batch_apply_pool_status(
    std::string_view model_spec, const std::vector<PoolStatusItem>& items,
    uint32_t now_sec) {
  auto mt = get_or_create_model_tables(model_spec);
  if (!mt.pool) throw std::invalid_argument("unknown model_spec: " + std::string(model_spec));
  return mt.pool->batch_apply_pool_status(directory_, items,
                                          (now_sec > 0) ? now_sec : monotonic_now_sec());
}

ChunkTable::BatchInvalidateResult IndexEngine::batch_invalidate_instance(
    std::string_view model_spec, std::string_view instance_name,
    std::string_view incarnation, uint32_t inst_id,
    const std::vector<Digest32>& digests) {
  auto mt = find_model_tables(model_spec);
  if (!mt.pool) return {0, digests.size()};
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
  return mt.pool->batch_invalidate_instance(resolved, digests);
}

ChunkTable::BatchRemoveResult IndexEngine::batch_remove_pool(
    std::string_view model_spec, const std::vector<Digest32>& digests,
    uint32_t ttl_sec, uint32_t now_sec, uint8_t clear_media) {
  auto mt = find_model_tables(model_spec);
  if (!mt.pool) return {0, digests.size()};
  return mt.pool->batch_remove_pool(digests, ttl_sec,
                                    (now_sec > 0) ? now_sec : monotonic_now_sec(),
                                    clear_media);
}

HbmEventsResult IndexEngine::apply_hbm_events(const HbmEventsInput& input,
                                              uint32_t now_sec) {
  HbmEventsResult out;
  const uint32_t effective_now = (now_sec > 0) ? now_sec : monotonic_now_sec();

  if (input.all_cleared) {
    const auto adv = directory_.advance_hbm_epoch(input.instance_name, input.incarnation);
    out.hbm_slot_id = adv.new_hbm_slot_id;
    out.epoch_advanced = adv.advanced;
    out.directory_epoch = adv.directory_epoch;
    if (!adv.advanced) {
      out.skipped_dead = input.stored.size() + input.removed.size();
      return out;
    }
  } else {
    const auto& snap = directory_.borrow_tls_snapshot();
    out.hbm_slot_id = resolve_hbm_slot(snap, input.instance_name, input.incarnation);
    out.directory_epoch = snap.directory_epoch;
    if (out.hbm_slot_id == kEmptyInstId) {
      out.skipped_dead = input.stored.size() + input.removed.size();
      return out;
    }
  }

  if (input.stored.empty() && input.removed.empty()) return out;

  auto mt = get_or_create_model_tables(input.model_spec);
  if (!mt.hbm) {
    throw std::invalid_argument("unknown model_spec: " + input.model_spec);
  }
  if (!input.stored.empty()) {
    const auto r = mt.hbm->batch_stored(directory_, out.hbm_slot_id, input.stored,
                                        effective_now);
    out.stored_applied = r.applied;
    out.skipped_dead += r.skipped_dead;
  }
  if (!input.removed.empty()) {
    const auto r = mt.hbm->batch_removed(out.hbm_slot_id, input.removed, effective_now);
    out.removed_applied = r.removed;
  }
  out.directory_epoch = directory_.directory_epoch();
  return out;
}

HbmEventsResult IndexEngine::apply_hbm_snapshot(std::string_view model_spec,
                                                std::string_view instance_name,
                                                std::string_view incarnation,
                                                const std::vector<Digest32>& digests,
                                                uint32_t now_sec) {
  HbmEventsInput ev;
  ev.model_spec = std::string(model_spec);
  ev.instance_name = std::string(instance_name);
  ev.incarnation = std::string(incarnation);
  ev.all_cleared = true;
  ev.stored = digests;
  return apply_hbm_events(ev, now_sec);
}

HbmTable::BatchWriteResult IndexEngine::apply_hbm_speculative(
    std::string_view model_spec, std::string_view instance_name,
    std::string_view incarnation, const std::vector<Digest32>& digests,
    uint32_t ttl_sec, bool cancel, uint32_t now_sec) {
  const auto& snap = directory_.borrow_tls_snapshot();
  const uint32_t hbm_slot = resolve_hbm_slot(snap, instance_name, incarnation);
  if (hbm_slot == kEmptyInstId) return {0, digests.size()};

  auto mt = get_or_create_model_tables(model_spec);
  if (!mt.hbm) {
    throw std::invalid_argument("unknown model_spec: " + std::string(model_spec));
  }
  return mt.hbm->batch_speculative(directory_, hbm_slot, digests, ttl_sec, cancel,
                                   (now_sec > 0) ? now_sec : monotonic_now_sec());
}

TelemetryUpdateResult IndexEngine::update_telemetry(
    const std::vector<TelemetryUpdateItem>& items, uint64_t now_ms) {
  TelemetryUpdateResult out;
  if (items.empty()) return out;
  const uint64_t effective_ms = (now_ms > 0) ? now_ms : monotonic_now_ms();
  const auto& snap = directory_.borrow_tls_snapshot();

  std::vector<InstanceTelemetryRecord> records;
  records.reserve(items.size());
  for (const auto& item : items) {
    const uint32_t inst_id =
        resolve_write_inst_id(snap, item.instance_name, item.incarnation, item.inst_id);
    if (inst_id == kEmptyInstId) {
      ++out.skipped_unknown;
      continue;
    }
    InstanceTelemetryRecord rec;
    rec.inst_id = inst_id;
    rec.waiting_prefill_tokens = item.waiting_prefill_tokens;
    rec.running_prefill_tokens = item.running_prefill_tokens;
    rec.running_requests = item.running_requests;
    rec.waiting_requests = item.waiting_requests;
    rec.estimated_queue_ms = item.estimated_queue_ms;
    rec.hbm_kv_usage_ratio = item.hbm_kv_usage_ratio;
    rec.num_gpu_blocks = item.num_gpu_blocks;
    rec.dram_pool_usage_ratio = item.dram_pool_usage_ratio;
    rec.nic_egress_util = item.nic_egress_util;
    rec.inflight_pull_bytes = item.inflight_pull_bytes;
    rec.updated_at_ms = (item.updated_at_ms > 0) ? item.updated_at_ms : effective_ms;
    records.push_back(std::move(rec));
  }
  out.applied = telemetry_.batch_update(records, effective_ms);
  return out;
}

bool IndexEngine::add_zmq_subscription(ZmqSubscriptionSpec spec) {
  if (!zmq_subscriber_) return false;
  auto mt = find_model_tables(spec.model_spec);
  if (spec.default_block_size == 0) {
    spec.default_block_size =
        mt.pool ? mt.pool->config().block_size : cfg_.model_defaults.block_size;
  }
  if (spec.hash_seed.empty()) {
    spec.hash_seed =
        mt.pool ? mt.pool->config().hash_seed : cfg_.model_defaults.hash_seed;
  }
  return zmq_subscriber_->add_subscription(std::move(spec));
}

bool IndexEngine::remove_zmq_subscription(const std::string& endpoint) {
  if (!zmq_subscriber_) return false;
  return zmq_subscriber_->remove_subscription(endpoint);
}

std::vector<ZmqSubscriptionStatus> IndexEngine::list_zmq_subscriptions() const {
  if (!zmq_subscriber_) return {};
  return zmq_subscriber_->list_subscriptions();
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
                             r.last_inst_id,
                             live,
                             r.expires_at_sec,
                             r.updated_at_sec,
                             r.prefix_len,
                             snap.directory_epoch};
}

IndexEngine::SessionGetResult IndexEngine::get_session(std::string_view session_id,
                                                       uint32_t now_sec) const {
  const auto& snap = directory_.borrow_tls_snapshot();
  const uint32_t effective_now = (now_sec > 0) ? now_sec : monotonic_now_sec();
  auto rec = sessions_.get(session_id, effective_now);
  const bool live = rec.has_value() && rec->last_inst_id != kEmptyInstId &&
                    snap.is_live(rec->last_inst_id);
  return SessionGetResult{std::move(rec), live, snap.directory_epoch};
}

SessionTable::EraseResult IndexEngine::delete_session(std::string_view session_id,
                                                      uint32_t now_sec) {
  const uint32_t effective_now = (now_sec > 0) ? now_sec : monotonic_now_sec();
  return sessions_.erase(session_id, effective_now);
}

std::vector<uint32_t> IndexEngine::get_block_ref_counts(
    std::string_view model_spec, const std::vector<Digest32>& digests) const {
  return block_refs_.get_ref_counts(model_spec, digests);
}

ChunkTable::GcStepResult IndexEngine::run_gc_step(size_t batch_size, uint32_t now_sec) {
  const uint32_t effective_now = (now_sec > 0) ? now_sec : monotonic_now_sec();
  sessions_.gc_sweep_one_shard(batch_size, effective_now);
  directory_.prune_expired_blacklist(effective_now);
  telemetry_.prune_dead(directory_.borrow_tls_snapshot());
  hotness_.maybe_decay(effective_now);

  auto tables = list_model_tables();
  if (tables.empty()) return {};
  const size_t idx = next_gc_model_.fetch_add(1, std::memory_order_relaxed) % tables.size();
  tables[idx].hbm->gc_sweep_one_shard(directory_, batch_size, effective_now);
  return tables[idx].pool->gc_sweep_one_shard(directory_, batch_size, effective_now);
}

EngineStats IndexEngine::stats() const {
  EngineStats out;
  {
    const auto& snap = directory_.borrow_tls_snapshot();
    out.service_boot_id = directory_.service_boot_id();
    out.live_instances = snap.live_dram.set.size();
    out.replaced_blacklist = snap.replaced_blacklist.size();
    out.next_inst_id = snap.next_inst_id;
    out.next_hbm_slot_id = snap.next_hbm_slot_id;
    out.directory_epoch = snap.directory_epoch;
  }

  auto tables = list_model_tables();
  out.model_count = tables.size();
  out.per_model.reserve(tables.size());
  out.per_model_hbm.reserve(tables.size());
  for (const auto& mt : tables) {
    auto ts = mt.pool->stats();
    out.total_chunks += ts.total_chunks;
    out.inline_chunks += ts.inline_chunks;
    out.overflow_chunks += ts.overflow_chunks;
    out.clock_evictions += ts.clock_evictions;
    out.gc_sweeps += ts.gc_sweeps;
    out.gc_pruned_inst_refs += ts.gc_pruned_inst_refs;
    out.gc_shrunk_overflows += ts.gc_shrunk_overflows;
    out.gc_evicted_rows += ts.gc_evicted_rows;
    out.per_model.push_back(std::move(ts));

    auto hs = mt.hbm->stats();
    out.hbm_total_chunks += hs.total_chunks;
    out.hbm_inline_chunks += hs.inline_chunks;
    out.hbm_overflow_chunks += hs.overflow_chunks;
    out.hbm_speculative_chunks += hs.speculative_chunks;
    out.hbm_clock_evictions += hs.clock_evictions;
    out.hbm_gc_sweeps += hs.gc_sweeps;
    out.hbm_gc_pruned_slot_refs += hs.gc_pruned_slot_refs;
    out.hbm_gc_shrunk_overflows += hs.gc_shrunk_overflows;
    out.hbm_gc_evicted_rows += hs.gc_evicted_rows;
    out.per_model_hbm.push_back(std::move(hs));
  }

  const auto ss = sessions_.stats();
  out.active_sessions = ss.active_sessions;
  out.session_evictions = ss.clock_evictions;
  out.session_gc_sweeps = ss.gc_sweeps;
  out.session_gc_evicted = ss.gc_evicted_sessions;

  const auto br = block_refs_.stats();
  out.referenced_blocks = br.referenced_blocks;

  out.telemetry_instances = telemetry_.size();
  out.hotness_sketch_bytes = hotness_.size_bytes();
  out.hotness_decays = hotness_.decays();

  if (zmq_subscriber_) {
    const auto zsubs = zmq_subscriber_->list_subscriptions();
    out.zmq_subscriptions = zsubs.size();
    for (const auto& zs : zsubs) {
      out.zmq_msgs_received += zs.msgs_received;
      out.zmq_blocks_stored += zs.blocks_stored;
      out.zmq_blocks_removed += zs.blocks_removed;
      out.zmq_all_cleared += zs.all_cleared;
      out.zmq_seq_gaps += zs.seq_gaps;
      out.zmq_publisher_restarts += zs.publisher_restarts;
      out.zmq_decode_errors += zs.decode_errors;
    }
  }

  read_process_memory_bytes(out.rss_bytes, out.vm_size_bytes);
  return out;
}

}  // namespace kvcm::index
