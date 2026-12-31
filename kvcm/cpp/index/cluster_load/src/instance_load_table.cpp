#include "kvcm_cluster/instance_load_table.h"

#include <chrono>
#include <stdexcept>

namespace kvcm::cluster {

namespace {

InstanceLoadView build_view(uint32_t inst_id, const CompactLoadSlot& s,
                            uint64_t stale_ttl_ms, uint64_t now_ms) noexcept {
  InstanceLoadView view;
  view.found = true;
  view.inst_id = inst_id;
  view.waiting_requests = s.waiting_requests;
  view.running_requests = s.running_requests;
  view.waiting_prefill_tokens = s.waiting_prefill_tokens;
  view.running_prefill_tokens = s.running_prefill_tokens;
  view.estimated_queue_ms = s.estimated_queue_ms;
  view.hbm_kv_usage_ratio = s.hbm_kv_usage_ratio;
  view.num_gpu_blocks = s.num_gpu_blocks;
  view.dram_pool_usage_ratio = s.dram_pool_usage_ratio;
  view.rdma_tx_bw_gbps = s.rdma_tx_bw_gbps;
  view.rdma_rx_bw_gbps = s.rdma_rx_bw_gbps;
  view.nic_egress_util = s.nic_egress_util;
  view.inflight_pull_bytes = s.inflight_pull_bytes;
  view.last_report_ts_ms = s.last_report_ts_ms;
  view.stale = (stale_ttl_ms > 0 && now_ms > s.last_report_ts_ms &&
                (now_ms - s.last_report_ts_ms) > stale_ttl_ms);
  return view;
}

}  // namespace

uint64_t monotonic_now_ms() noexcept {
  static const auto kStart = std::chrono::steady_clock::now();
  const auto elapsed = std::chrono::duration_cast<std::chrono::milliseconds>(
      std::chrono::steady_clock::now() - kStart);
  return static_cast<uint64_t>(elapsed.count()) + 1ULL;
}

InstanceLoadTable::InstanceLoadTable() : InstanceLoadTable(Config{}) {}

InstanceLoadTable::InstanceLoadTable(Config cfg) : cfg_(cfg) {
  snapshot_.store(std::make_shared<Snapshot>(), std::memory_order_release);
}

InstanceLoadTable::RegisterResult InstanceLoadTable::register_instance(
    std::string_view instance_name, std::string_view incarnation) {
  if (instance_name.empty()) {
    throw std::invalid_argument("instance_name must not be empty");
  }
  if (incarnation.empty()) {
    throw std::invalid_argument("incarnation must not be empty");
  }

  std::lock_guard<std::mutex> lock(write_mu_);
  auto cur = snapshot_.load(std::memory_order_acquire);

  const auto existing = cur->by_name.find(instance_name);
  if (existing != cur->by_name.end() && existing->second.incarnation == incarnation) {
    return RegisterResult{existing->second.inst_id, kEmptyInstId, true, cur->epoch};
  }

  auto next = std::make_shared<Snapshot>(*cur);
  uint32_t replaced_id = kEmptyInstId;
  const auto it = next->by_name.find(instance_name);
  if (it != next->by_name.end()) {
    replaced_id = it->second.inst_id;
    next->live_ids.erase(replaced_id);
  }

  const uint32_t new_id = next->next_inst_id++;
  next->by_name[std::string(instance_name)] = DirEntry{new_id, std::string(incarnation)};
  next->live_ids.insert(new_id);
  ++next->epoch;
  const uint64_t out_epoch = next->epoch;
  snapshot_.store(std::move(next), std::memory_order_release);
  return RegisterResult{new_id, replaced_id, false, out_epoch};
}

InstanceLoadTable::UnregisterResult InstanceLoadTable::unregister_instance(
    std::string_view instance_name, std::string_view incarnation) {
  if (instance_name.empty()) return {};

  std::lock_guard<std::mutex> lock(write_mu_);
  auto cur = snapshot_.load(std::memory_order_acquire);
  const auto it = cur->by_name.find(instance_name);
  if (it == cur->by_name.end()) {
    return UnregisterResult{false, kEmptyInstId, cur->epoch};
  }
  if (!incarnation.empty() && it->second.incarnation != incarnation) {
    return UnregisterResult{false, kEmptyInstId, cur->epoch};
  }

  auto next = std::make_shared<Snapshot>(*cur);
  const auto nit = next->by_name.find(instance_name);
  const uint32_t removed_id = nit->second.inst_id;
  next->by_name.erase(nit);
  next->live_ids.erase(removed_id);
  ++next->epoch;
  const uint64_t out_epoch = next->epoch;
  snapshot_.store(std::move(next), std::memory_order_release);
  return UnregisterResult{true, removed_id, out_epoch};
}

InstanceLoadTable::ReportResult InstanceLoadTable::batch_report(
    const std::vector<InstanceLoadRecord>& records, uint64_t now_ms) {
  ReportResult out;
  if (records.empty()) return out;
  const uint64_t effective_ms = (now_ms > 0) ? now_ms : monotonic_now_ms();

  std::lock_guard<std::mutex> lock(write_mu_);
  auto cur = snapshot_.load(std::memory_order_acquire);
  auto next = std::make_shared<Snapshot>(*cur);

  for (const auto& rec : records) {
    uint32_t resolved = rec.inst_id;
    if (!rec.instance_name.empty()) {
      const uint32_t by_name_id =
          next->resolve_live_id(rec.instance_name, rec.incarnation);
      if (by_name_id == kEmptyInstId ||
          (resolved != kEmptyInstId && resolved != by_name_id)) {
        ++out.skipped_unknown;
        continue;
      }
      resolved = by_name_id;
    } else if (!next->is_live(resolved)) {
      ++out.skipped_unknown;
      continue;
    }

    CompactLoadSlot slot;
    slot.waiting_requests = rec.waiting_requests;
    slot.running_requests = rec.running_requests;
    slot.waiting_prefill_tokens = rec.waiting_prefill_tokens;
    slot.running_prefill_tokens = rec.running_prefill_tokens;
    slot.estimated_queue_ms = rec.estimated_queue_ms;
    slot.hbm_kv_usage_ratio = rec.hbm_kv_usage_ratio;
    slot.num_gpu_blocks = rec.num_gpu_blocks;
    slot.dram_pool_usage_ratio = rec.dram_pool_usage_ratio;
    slot.rdma_tx_bw_gbps = rec.rdma_tx_bw_gbps;
    slot.rdma_rx_bw_gbps = rec.rdma_rx_bw_gbps;
    slot.nic_egress_util = rec.nic_egress_util;
    slot.inflight_pull_bytes = rec.inflight_pull_bytes;
    slot.last_report_ts_ms =
        (rec.last_report_ts_ms > 0) ? rec.last_report_ts_ms : effective_ms;
    next->slots[resolved] = slot;
    ++out.applied;
  }

  if (out.applied > 0) {
    snapshot_.store(std::move(next), std::memory_order_release);
  }
  return out;
}

InstanceLoadView InstanceLoadTable::lookup(const Snapshot& snap, uint32_t inst_id,
                                           uint64_t now_ms) const noexcept {
  if (!snap.is_live(inst_id)) return {};
  const auto it = snap.slots.find(inst_id);
  if (it == snap.slots.end()) return {};
  const uint64_t effective_ms = (now_ms > 0) ? now_ms : monotonic_now_ms();
  return build_view(inst_id, it->second, cfg_.stale_ttl_ms, effective_ms);
}

InstanceLoadView InstanceLoadTable::lookup_by_name(const Snapshot& snap,
                                                   std::string_view instance_name,
                                                   std::string_view incarnation,
                                                   uint64_t now_ms) const noexcept {
  const uint32_t inst_id = snap.resolve_live_id(instance_name, incarnation);
  if (inst_id == kEmptyInstId) return {};
  return lookup(snap, inst_id, now_ms);
}

std::vector<InstanceLoadView> InstanceLoadTable::batch_lookup_by_name(
    const std::vector<std::string>& instance_names, uint64_t now_ms) const {
  auto snap = snapshot();
  const uint64_t effective_ms = (now_ms > 0) ? now_ms : monotonic_now_ms();
  std::vector<InstanceLoadView> out;
  out.reserve(instance_names.size());
  for (const auto& name : instance_names) {
    out.push_back(lookup_by_name(*snap, name, {}, effective_ms));
  }
  return out;
}

size_t InstanceLoadTable::prune_dead() {
  auto cur = snapshot_.load(std::memory_order_acquire);
  if (cur->slots.empty()) return 0;

  bool any_dead = false;
  for (const auto& [id, slot] : cur->slots) {
    (void)slot;
    if (!cur->is_live(id)) {
      any_dead = true;
      break;
    }
  }
  if (!any_dead) return 0;

  std::lock_guard<std::mutex> lock(write_mu_);
  cur = snapshot_.load(std::memory_order_acquire);
  auto next = std::make_shared<Snapshot>(*cur);
  size_t removed = 0;
  for (auto it = next->slots.begin(); it != next->slots.end();) {
    if (!next->is_live(it->first)) {
      it = next->slots.erase(it);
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

}  // namespace kvcm::cluster
