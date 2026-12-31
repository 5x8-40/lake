#include "kvcm_index/telemetry_table.h"

namespace kvcm::index {

InstanceTelemetryTable::InstanceTelemetryTable() : InstanceTelemetryTable(Config{}) {}

InstanceTelemetryTable::InstanceTelemetryTable(Config cfg) : cfg_(cfg) {
  snapshot_.store(std::make_shared<Snapshot>(), std::memory_order_release);
}

size_t InstanceTelemetryTable::batch_update(
    const std::vector<InstanceTelemetryRecord>& records, uint64_t now_ms) {
  if (records.empty()) return 0;
  if (now_ms == 0) now_ms = monotonic_now_ms();

  std::lock_guard<std::mutex> lock(write_mu_);
  auto cur = snapshot_.load(std::memory_order_acquire);
  auto next = std::make_shared<Snapshot>(*cur);

  size_t applied = 0;
  for (const auto& rec : records) {
    if (rec.inst_id == kEmptyInstId) continue;
    InstanceTelemetryRecord copy = rec;
    if (copy.updated_at_ms == 0) copy.updated_at_ms = now_ms;
    next->by_inst_id[copy.inst_id] = std::move(copy);
    ++applied;
  }
  if (applied > 0) {
    snapshot_.store(std::move(next), std::memory_order_release);
  }
  return applied;
}

InstanceTelemetryView InstanceTelemetryTable::lookup(const Snapshot& snap,
                                                     uint32_t inst_id,
                                                     uint64_t now_ms) const noexcept {
  InstanceTelemetryView view;
  if (inst_id == kEmptyInstId) return view;
  const auto it = snap.by_inst_id.find(inst_id);
  if (it == snap.by_inst_id.end()) return view;

  const auto& r = it->second;
  view.found = true;
  view.waiting_prefill_tokens = r.waiting_prefill_tokens;
  view.running_prefill_tokens = r.running_prefill_tokens;
  view.running_requests = r.running_requests;
  view.waiting_requests = r.waiting_requests;
  view.estimated_queue_ms = r.estimated_queue_ms;
  view.hbm_kv_usage_ratio = r.hbm_kv_usage_ratio;
  view.num_gpu_blocks = r.num_gpu_blocks;
  view.dram_pool_usage_ratio = r.dram_pool_usage_ratio;
  view.nic_egress_util = r.nic_egress_util;
  view.inflight_pull_bytes = r.inflight_pull_bytes;
  view.updated_at_ms = r.updated_at_ms;
  view.stale = (cfg_.stale_ttl_ms > 0 && now_ms > r.updated_at_ms &&
                (now_ms - r.updated_at_ms) > cfg_.stale_ttl_ms);
  return view;
}

size_t InstanceTelemetryTable::prune_dead(
    const InstanceDirectory::Snapshot& dir_snap) {
  auto cur = snapshot_.load(std::memory_order_acquire);
  if (cur->by_inst_id.empty()) return 0;

  bool any_dead = false;
  for (const auto& [id, rec] : cur->by_inst_id) {
    (void)rec;
    if (!dir_snap.is_live(id)) {
      any_dead = true;
      break;
    }
  }
  if (!any_dead) return 0;

  std::lock_guard<std::mutex> lock(write_mu_);
  cur = snapshot_.load(std::memory_order_acquire);
  auto next = std::make_shared<Snapshot>(*cur);
  size_t removed = 0;
  for (auto it = next->by_inst_id.begin(); it != next->by_inst_id.end();) {
    if (!dir_snap.is_live(it->first)) {
      it = next->by_inst_id.erase(it);
      ++removed;
    } else {
      ++it;
    }
  }
  if (removed > 0) {
    snapshot_.store(std::move(next), std::memory_order_release);
  }
  return removed;
}

}  // namespace kvcm::index
