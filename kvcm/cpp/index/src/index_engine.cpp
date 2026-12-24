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
  QueryEvaluator(const std::string& decision_id,
                 const std::string& layout_id,
                 uint32_t block_size,
                 bool include_ranges,
                 const std::vector<CandidateInput>& candidates,
                 const InstanceDirectory::Snapshot& snap,
                 const ChunkTable* table,
                 uint32_t now_sec)
      : block_size_(block_size),
        include_ranges_(include_ranges),
        snap_(snap),
        table_(table),
        now_sec_(now_sec) {
    result_.decision_id = decision_id;
    result_.layout_id = layout_id;
    result_.directory_epoch = snap.directory_epoch;
    result_.block_size = block_size;

    const size_t n = candidates.size();
    result_.candidates.resize(n);
    cand_ids_.resize(n, kEmptyInstId);
    cand_ok_.resize(n, false);
    active_local_.resize(n, false);
    active_fillable_.resize(n, false);
    local_blocks_.resize(n, 0);
    fillable_blocks_.resize(n, 0);
    if (n > kStackCandCap) {
      heap_hits_.resize(n, 0);
    }

    for (size_t i = 0; i < n; ++i) {
      auto& out = result_.candidates[i];
      out.instance_name = candidates[i].instance_name;
      out.incarnation = candidates[i].incarnation;
      uint32_t inst_id = kEmptyInstId;
      out.status = snap.resolve_candidate(candidates[i].instance_name,
                                          candidates[i].incarnation, inst_id);
      if (out.status == CandidateStatus::kOk) {
        cand_ids_[i] = inst_id;
        cand_ok_[i] = true;
        active_local_[i] = true;
        active_fillable_[i] = true;
      }
    }
  }

  // Returns true if caller should continue scanning subsequent blocks.
  bool process_block(uint32_t block_idx, const Digest32& digest) {
    const size_t n = cand_ids_.size();
    uint8_t* hits_ptr = nullptr;
    std::array<uint8_t, kStackCandCap> stack_hits{};
    if (n <= kStackCandCap) {
      hits_ptr = stack_hits.data();
    } else {
      hits_ptr = heap_hits_.data();
    }

    ChunkTable::ProbeBlockResult probe;
    if (table_ != nullptr) {
      probe = table_->probe_block(digest, snap_, now_sec_, cand_ids_.data(), n, hits_ptr);
    } else {
      for (size_t i = 0; i < n; ++i) {
        hits_ptr[i] = 0;
      }
    }

    if (active_pool_) {
      if (probe.pool_state == PoolState::kPresent) {
        ++pool_blocks_;
      } else {
        active_pool_ = false;
      }
    }

    for (size_t i = 0; i < n; ++i) {
      if (!cand_ok_[i]) {
        if (include_ranges_) {
          append_range(result_.candidates[i].ranges, block_idx,
                       BlockRangeState::kUnknown, kMediaNone);
        }
        continue;
      }

      if (hits_ptr[i]) {
        if (active_local_[i]) {
          ++local_blocks_[i];
        }
        if (active_fillable_[i]) {
          ++fillable_blocks_[i];
        }
        continue;
      }

      BlockRangeState state = BlockRangeState::kUnknown;
      uint8_t media = kMediaNone;
      if (probe.pool_state == PoolState::kPresent) {
        state = BlockRangeState::kRemote;
        media = probe.media;
        active_local_[i] = false;
        if (active_fillable_[i]) {
          ++fillable_blocks_[i];
        }
      } else if (probe.pool_state == PoolState::kAbsent) {
        media = probe.media;
        state = (media != kMediaNone) ? BlockRangeState::kMediaOnly
                                      : BlockRangeState::kMissing;
        active_local_[i] = false;
        active_fillable_[i] = false;
      } else {
        state = BlockRangeState::kUnknown;
        media = kMediaNone;
        active_local_[i] = false;
        active_fillable_[i] = false;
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
      result_.candidates[i].local_prefix_tokens = local_blocks_[i] * block_size_;
      result_.candidates[i].fillable_prefix_tokens = fillable_blocks_[i] * block_size_;
    }
    return std::move(result_);
  }

 private:
  uint32_t block_size_;
  bool include_ranges_;
  const InstanceDirectory::Snapshot& snap_;
  const ChunkTable* table_;
  uint32_t now_sec_;

  QueryResult result_;
  std::vector<uint32_t> cand_ids_;
  std::vector<bool> cand_ok_;
  std::vector<bool> active_local_;
  std::vector<bool> active_fillable_;
  std::vector<uint64_t> local_blocks_;
  std::vector<uint64_t> fillable_blocks_;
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
  if (instance_name.empty()) {
    return kEmptyInstId;
  }
  uint32_t resolved = kEmptyInstId;
  if (snap.resolve_candidate(instance_name, incarnation, resolved) !=
      CandidateStatus::kOk) {
    return kEmptyInstId;
  }
  return resolved;
}

}  // namespace

IndexEngine::IndexEngine() : IndexEngine(Config{}) {}

IndexEngine::IndexEngine(Config cfg)
    : cfg_(std::move(cfg)),
      directory_(cfg_.directory),
      layouts_(cfg_.layout_defaults) {
  if (cfg_.enable_background_gc && cfg_.gc_interval_ms > 0) {
    gc_thread_ = std::thread([this]() { gc_loop(); });
  }
}

IndexEngine::~IndexEngine() {
  stop_gc_.store(true, std::memory_order_release);
  gc_cv_.notify_all();
  if (gc_thread_.joinable()) {
    gc_thread_.join();
  }
}

void IndexEngine::gc_loop() {
  std::unique_lock<std::mutex> lock(gc_mu_);
  while (!stop_gc_.load(std::memory_order_acquire)) {
    gc_cv_.wait_for(lock, std::chrono::milliseconds(cfg_.gc_interval_ms),
                    [this]() { return stop_gc_.load(std::memory_order_acquire); });
    if (stop_gc_.load(std::memory_order_acquire)) {
      break;
    }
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

std::shared_ptr<ChunkTable> IndexEngine::register_layout(const LayoutConfig& cfg) {
  return layouts_.register_layout(cfg);
}

QueryResult IndexEngine::query_by_hash(
    const QueryByHashRequest& req,
    std::shared_ptr<const InstanceDirectory::Snapshot> shared_snap,
    uint32_t now_sec) const {
  const InstanceDirectory::Snapshot& snap =
      shared_snap ? *shared_snap : directory_.thread_local_snapshot();
  const uint32_t now = (now_sec > 0) ? now_sec : monotonic_now_sec();
  auto table = layouts_.find(req.layout_id);
  const uint32_t block_size =
      table ? table->config().block_size
            : (req.block_size_override > 0 ? req.block_size_override
                                           : cfg_.layout_defaults.block_size);

  QueryEvaluator eval(req.decision_id, req.layout_id, block_size,
                      req.include_ranges, req.candidates, snap, table.get(), now);

  for (uint32_t i = 0; i < static_cast<uint32_t>(req.seq_hashes.size()); ++i) {
    if (!eval.process_block(i, req.seq_hashes[i])) {
      break;
    }
  }
  return eval.finish();
}

QueryResult IndexEngine::query_by_tokens(
    const QueryByTokensRequest& req,
    std::shared_ptr<const InstanceDirectory::Snapshot> shared_snap,
    uint32_t now_sec) const {
  const InstanceDirectory::Snapshot& snap =
      shared_snap ? *shared_snap : directory_.thread_local_snapshot();
  const uint32_t now = (now_sec > 0) ? now_sec : monotonic_now_sec();
  auto table = layouts_.find(req.layout_id);
  const uint32_t block_size =
      table ? table->config().block_size
            : (req.block_size_override > 0 ? req.block_size_override
                                           : cfg_.layout_defaults.block_size);
  if (block_size == 0) {
    throw std::invalid_argument("block_size must be > 0");
  }
  const std::string& hash_seed =
      table ? table->config().hash_seed
            : (!req.hash_seed_override.empty() ? req.hash_seed_override
                                               : cfg_.layout_defaults.hash_seed);

  QueryEvaluator eval(req.decision_id, req.layout_id, block_size,
                      req.include_ranges, req.candidates, snap, table.get(), now);

  const size_t num_full_blocks = req.token_ids.size() / block_size;
  if (num_full_blocks == 0) {
    return eval.finish();
  }

  VllmChainHasher hasher(hash_seed);
  if (!req.include_ranges) {
    // On-demand growing batch hashing (8 -> 16 -> 32 -> ... -> 512) with early stop.
    size_t batch_size = 8;
    size_t block_idx = 0;
    std::vector<Digest32> batch_digests;
    batch_digests.reserve(64);
    while (block_idx < num_full_blocks) {
      const size_t take = std::min(batch_size, num_full_blocks - block_idx);
      batch_digests.clear();
      hasher.next_blocks(req.token_ids.data() + block_idx * block_size,
                         block_size, take, batch_digests);
      bool keep_going = true;
      for (size_t j = 0; j < take; ++j) {
        if (!eval.process_block(static_cast<uint32_t>(block_idx + j), batch_digests[j])) {
          keep_going = false;
          break;
        }
      }
      if (!keep_going) {
        break;
      }
      block_idx += take;
      batch_size = std::min<size_t>(batch_size * 2, 512);
    }
  } else {
    for (size_t block_idx = 0; block_idx < num_full_blocks; ++block_idx) {
      const Digest32 d =
          hasher.next_block(req.token_ids.data() + block_idx * block_size, block_size);
      eval.process_block(static_cast<uint32_t>(block_idx), d);
    }
  }
  return eval.finish();
}

ChunkTable::BatchReadyResult IndexEngine::batch_mark_ready(
    std::string_view layout_id,
    std::string_view instance_name,
    std::string_view incarnation,
    uint32_t inst_id,
    const std::vector<Digest32>& digests,
    uint8_t media,
    uint32_t ttl_sec,
    uint32_t* out_resolved_inst_id,
    uint32_t now_sec) {
  uint32_t resolved = kEmptyInstId;
  {
    const auto& snap = directory_.thread_local_snapshot();
    resolved = resolve_write_inst_id(snap, instance_name, incarnation, inst_id);
  }
  if (out_resolved_inst_id) {
    *out_resolved_inst_id = resolved;
  }
  if (resolved == kEmptyInstId) {
    return ChunkTable::BatchReadyResult{0, digests.size()};
  }
  auto table = layouts_.get_or_create(layout_id);
  if (!table) {
    throw std::invalid_argument("unknown layout_id: " + std::string(layout_id));
  }
  const uint32_t now = (now_sec > 0) ? now_sec : monotonic_now_sec();
  return table->batch_mark_ready(directory_, resolved, digests, media, ttl_sec, now);
}

ChunkTable::BatchPoolStatusResult IndexEngine::batch_apply_pool_status(
    std::string_view layout_id,
    const std::vector<PoolStatusItem>& items,
    uint32_t now_sec) {
  auto table = layouts_.get_or_create(layout_id);
  if (!table) {
    throw std::invalid_argument("unknown layout_id: " + std::string(layout_id));
  }
  const uint32_t now = (now_sec > 0) ? now_sec : monotonic_now_sec();
  return table->batch_apply_pool_status(directory_, items, now);
}

ChunkTable::BatchInvalidateResult IndexEngine::batch_invalidate_instance(
    std::string_view layout_id,
    std::string_view instance_name,
    std::string_view incarnation,
    uint32_t inst_id,
    const std::vector<Digest32>& digests) {
  auto table = layouts_.find(layout_id);
  if (!table) {
    return ChunkTable::BatchInvalidateResult{0, digests.size()};
  }
  uint32_t resolved = inst_id;
  if (resolved == kEmptyInstId && !instance_name.empty()) {
    directory_.thread_local_snapshot().resolve_candidate(instance_name, incarnation, resolved);
  }
  if (resolved == kEmptyInstId) {
    return ChunkTable::BatchInvalidateResult{0, digests.size()};
  }
  return table->batch_invalidate_instance(resolved, digests);
}

ChunkTable::BatchRemoveResult IndexEngine::batch_remove_pool(
    std::string_view layout_id,
    const std::vector<Digest32>& digests,
    uint32_t ttl_sec,
    uint32_t now_sec) {
  auto table = layouts_.find(layout_id);
  if (!table) {
    return ChunkTable::BatchRemoveResult{0, digests.size()};
  }
  const uint32_t now = (now_sec > 0) ? now_sec : monotonic_now_sec();
  return table->batch_remove_pool(digests, ttl_sec, now);
}

ChunkTable::GcStepResult IndexEngine::run_gc_step(size_t batch_size, uint32_t now_sec) {
  auto tables = layouts_.list_tables();
  if (tables.empty()) {
    return ChunkTable::GcStepResult{};
  }
  const size_t idx =
      next_gc_layout_.fetch_add(1, std::memory_order_relaxed) % tables.size();
  const uint32_t now = (now_sec > 0) ? now_sec : monotonic_now_sec();
  return tables[idx]->gc_sweep_one_shard(directory_, batch_size, now);
}

EngineStats IndexEngine::stats() const {
  EngineStats out;
  {
    const auto& snap = directory_.thread_local_snapshot();
    out.live_instances = snap.live_set.size();
    out.tombstones = snap.tombstones.size();
    out.next_inst_id = snap.next_inst_id;
    out.directory_epoch = snap.directory_epoch;
  }

  auto tables = layouts_.list_tables();
  out.layout_count = tables.size();
  out.per_layout.reserve(tables.size());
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
    out.per_layout.push_back(std::move(ts));
  }

  read_process_memory_bytes(out.rss_bytes, out.vm_size_bytes);
  return out;
}

}  // namespace kvcm::index
