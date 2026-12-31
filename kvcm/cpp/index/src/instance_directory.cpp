#include "kvcm_index/instance_directory.h"

#include <algorithm>
#include <limits>
#include <stdexcept>

namespace kvcm::index {

namespace {

uint64_t allocate_dir_id() noexcept {
  static std::atomic<uint64_t> next_id{1};
  return next_id.fetch_add(1, std::memory_order_relaxed);
}

void prune_expired_blacklist_in(InstanceDirectory::Snapshot& snap,
                                uint32_t now_sec) noexcept {
  for (auto it = snap.replaced_blacklist.begin(); it != snap.replaced_blacklist.end();) {
    if (it->second.expire_sec != 0 && now_sec >= it->second.expire_sec) {
      it = snap.replaced_blacklist.erase(it);
    } else {
      ++it;
    }
  }
}

bool has_active_replaced_blacklist(const InstanceDirectory::Snapshot& snap,
                                   std::string_view instance_name,
                                   std::string_view incarnation,
                                   uint32_t now_sec) noexcept {
  if (incarnation.empty()) return false;
  for (const auto& [id, entry] : snap.replaced_blacklist) {
    (void)id;
    if (entry.expire_sec != 0 && now_sec >= entry.expire_sec) continue;
    if (entry.instance_name == instance_name && entry.incarnation == incarnation) {
      return true;
    }
  }
  return false;
}

}  // namespace

InstanceDirectory::InstanceDirectory() : InstanceDirectory(Config{}) {}

InstanceDirectory::InstanceDirectory(Config cfg)
    : cfg_(std::move(cfg)),
      dir_id_(allocate_dir_id()),
      service_boot_id_(generate_service_boot_id()) {
  auto initial = std::make_shared<Snapshot>();
  initial->directory_epoch = 1;
  initial->next_inst_id = 1;
  initial->next_hbm_slot_id = 1;
  publish_snapshot_locked(std::move(initial));
}

void InstanceDirectory::publish_snapshot_locked(
    std::shared_ptr<const Snapshot> next) noexcept {
  snapshot_.store(std::move(next), std::memory_order_release);
  epoch_.fetch_add(1, std::memory_order_release);
}

const std::shared_ptr<const InstanceDirectory::Snapshot>&
InstanceDirectory::thread_local_snapshot_ptr(uint64_t* out_epoch) const noexcept {
  struct TlsCache {
    uint64_t dir_id = 0;
    uint64_t epoch = 0;
    std::shared_ptr<const Snapshot> snap;
  };
  thread_local TlsCache cache;

  const uint64_t cur_epoch = epoch_.load(std::memory_order_acquire);
  if (cache.dir_id != dir_id_ || cache.epoch != cur_epoch || !cache.snap) {
    cache.snap = snapshot_.load(std::memory_order_acquire);
    cache.dir_id = dir_id_;
    cache.epoch = cur_epoch;
  }
  if (out_epoch) *out_epoch = cur_epoch;
  return cache.snap;
}

void InstanceDirectory::rebuild_live_bitset(LiveBitset& lb) {
  lb.bits.clear();
  lb.use_bitset = false;
  if (lb.set.empty()) {
    lb.min_id = 0;
    lb.max_id = 0;
    return;
  }
  uint32_t mn = std::numeric_limits<uint32_t>::max();
  uint32_t mx = 0;
  for (uint32_t id : lb.set) {
    if (id < mn) mn = id;
    if (id > mx) mx = id;
  }
  lb.min_id = mn;
  lb.max_id = mx;

  constexpr uint32_t kMaxBitsetSpan = 1048576;  // <= 128 KiB
  const uint32_t span = mx - mn;
  if (span <= kMaxBitsetSpan) {
    lb.bits.assign((static_cast<size_t>(span) + 64U) / 64U, 0ULL);
    for (uint32_t id : lb.set) {
      const uint32_t off = id - mn;
      lb.bits[off >> 6] |= (1ULL << (off & 63U));
    }
    lb.use_bitset = true;
  }
}

InstanceDirectory::RegisterResult InstanceDirectory::register_instance(
    std::string_view instance_name, std::string_view incarnation) {
  if (instance_name.empty()) {
    throw std::invalid_argument("instance_name must not be empty");
  }
  std::lock_guard<std::mutex> lock(write_mu_);
  auto cur = snapshot_.load(std::memory_order_acquire);
  const auto existing = cur->by_name.find(instance_name);
  if (existing != cur->by_name.end() && existing->second.incarnation == incarnation) {
    return RegisterResult{existing->second.inst_id, existing->second.hbm_slot_id,
                          kEmptyInstId, cur->directory_epoch, true};
  }

  const uint32_t now_sec = monotonic_now_sec();
  if (has_active_replaced_blacklist(*cur, instance_name, incarnation, now_sec)) {
    throw std::invalid_argument("stale replaced incarnation for instance: " +
                                std::string(instance_name));
  }

  auto next = std::make_shared<Snapshot>(*cur);
  prune_expired_blacklist_in(*next, now_sec);

  uint32_t replaced_id = kEmptyInstId;
  if (existing != cur->by_name.end()) {
    replaced_id = existing->second.inst_id;
    next->live_dram.set.erase(replaced_id);
    next->live_hbm.set.erase(existing->second.hbm_slot_id);
    // Only blacklist an incarnation explicitly superseded by a newer incarnation.
    if (cfg_.replaced_blacklist_ttl_sec > 0 && !existing->second.incarnation.empty()) {
      const uint32_t expire = saturating_add_u32(now_sec, cfg_.replaced_blacklist_ttl_sec);
      next->replaced_blacklist[replaced_id] = ReplacedInstanceEntry{
          replaced_id, existing->second.instance_name, existing->second.incarnation, expire};
    }
  }

  if (next->next_inst_id == std::numeric_limits<uint32_t>::max() ||
      next->next_hbm_slot_id == std::numeric_limits<uint32_t>::max()) {
    throw std::overflow_error("uint32_t instance id space exhausted");
  }
  const uint32_t new_id = next->next_inst_id++;
  const uint32_t new_hbm_slot = next->next_hbm_slot_id++;

  const std::string key(instance_name);
  next->by_name[key] = InstanceRecord{new_id, new_hbm_slot, key, std::string(incarnation)};
  next->live_dram.set.insert(new_id);
  next->live_hbm.set.insert(new_hbm_slot);
  next->directory_epoch = cur->directory_epoch + 1;
  rebuild_live_bitset(next->live_dram);
  rebuild_live_bitset(next->live_hbm);

  const uint64_t new_dir_epoch = next->directory_epoch;
  publish_snapshot_locked(std::move(next));
  return RegisterResult{new_id, new_hbm_slot, replaced_id, new_dir_epoch, false};
}

InstanceDirectory::UnregisterResult InstanceDirectory::unregister_instance(
    std::string_view instance_name, std::string_view incarnation) {
  std::lock_guard<std::mutex> lock(write_mu_);
  auto cur = snapshot_.load(std::memory_order_acquire);
  const auto existing = cur->by_name.find(instance_name);
  if (existing == cur->by_name.end()) {
    return UnregisterResult{false, kEmptyInstId, kEmptyInstId, cur->directory_epoch};
  }
  if (!incarnation.empty() && existing->second.incarnation != incarnation) {
    return UnregisterResult{false, kEmptyInstId, kEmptyInstId, cur->directory_epoch};
  }

  auto next = std::make_shared<Snapshot>(*cur);
  const uint32_t now_sec = monotonic_now_sec();
  const uint32_t old_id = existing->second.inst_id;
  const uint32_t old_hbm = existing->second.hbm_slot_id;
  const std::string old_name = existing->second.instance_name;

  // Remove old IDs from live sets immediately (prevents stale reads/writes),
  // WITHOUT blacklisting `incarnation`: if the same process recovers from a
  // brief network flap within <300s, it can re-register immediately and get
  // fresh monotonic IDs while old IDs stay permanently dead.
  next->by_name.erase(old_name);
  next->live_dram.set.erase(old_id);
  next->live_hbm.set.erase(old_hbm);
  prune_expired_blacklist_in(*next, now_sec);

  next->directory_epoch = cur->directory_epoch + 1;
  rebuild_live_bitset(next->live_dram);
  rebuild_live_bitset(next->live_hbm);

  const uint64_t new_dir_epoch = next->directory_epoch;
  publish_snapshot_locked(std::move(next));
  return UnregisterResult{true, old_id, old_hbm, new_dir_epoch};
}

InstanceDirectory::AdvanceHbmResult InstanceDirectory::advance_hbm_epoch(
    std::string_view instance_name, std::string_view incarnation) {
  std::lock_guard<std::mutex> lock(write_mu_);
  auto cur = snapshot_.load(std::memory_order_acquire);
  const auto existing = cur->by_name.find(instance_name);
  if (existing == cur->by_name.end()) {
    return AdvanceHbmResult{false, kEmptyInstId, kEmptyInstId, cur->directory_epoch};
  }
  if (!incarnation.empty() && existing->second.incarnation != incarnation) {
    return AdvanceHbmResult{false, kEmptyInstId, kEmptyInstId, cur->directory_epoch};
  }

  auto next = std::make_shared<Snapshot>(*cur);
  if (next->next_hbm_slot_id == std::numeric_limits<uint32_t>::max()) {
    throw std::overflow_error("uint32_t hbm_slot_id space exhausted");
  }
  const uint32_t old_hbm = existing->second.hbm_slot_id;
  const uint32_t new_hbm = next->next_hbm_slot_id++;

  const std::string key(instance_name);
  next->by_name[key].hbm_slot_id = new_hbm;
  next->live_hbm.set.erase(old_hbm);
  next->live_hbm.set.insert(new_hbm);
  next->directory_epoch = cur->directory_epoch + 1;
  rebuild_live_bitset(next->live_hbm);

  const uint64_t new_dir_epoch = next->directory_epoch;
  publish_snapshot_locked(std::move(next));
  return AdvanceHbmResult{true, old_hbm, new_hbm, new_dir_epoch};
}

size_t InstanceDirectory::prune_expired_blacklist(uint32_t now_sec) {
  if (now_sec == 0) now_sec = monotonic_now_sec();
  const auto& tls = borrow_tls_snapshot();
  if (tls.replaced_blacklist.empty()) return 0;

  bool any_expired = false;
  for (const auto& [id, entry] : tls.replaced_blacklist) {
    (void)id;
    if (entry.expire_sec != 0 && now_sec >= entry.expire_sec) {
      any_expired = true;
      break;
    }
  }
  if (!any_expired) return 0;

  std::lock_guard<std::mutex> lock(write_mu_);
  auto cur = snapshot_.load(std::memory_order_acquire);
  const size_t before = cur->replaced_blacklist.size();
  if (before == 0) return 0;
  auto next = std::make_shared<Snapshot>(*cur);
  prune_expired_blacklist_in(*next, now_sec);
  const size_t removed = before - next->replaced_blacklist.size();
  if (removed == 0) return 0;
  next->directory_epoch = cur->directory_epoch + 1;
  publish_snapshot_locked(std::move(next));
  return removed;
}

}  // namespace kvcm::index
