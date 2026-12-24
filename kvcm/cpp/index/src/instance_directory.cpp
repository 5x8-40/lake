#include "kvcm_index/instance_directory.h"

#include <algorithm>
#include <cstdio>
#include <fstream>
#include <limits>
#include <stdexcept>
#include <unistd.h>

namespace kvcm::index {

namespace {

uint64_t allocate_dir_id() noexcept {
  static std::atomic<uint64_t> next_id{1};
  return next_id.fetch_add(1, std::memory_order_relaxed);
}

}  // namespace

InstanceDirectory::InstanceDirectory() : InstanceDirectory(Config{}) {}

InstanceDirectory::InstanceDirectory(Config cfg)
    : cfg_(std::move(cfg)), dir_id_(allocate_dir_id()) {
  auto initial = std::make_shared<Snapshot>();
  initial->directory_epoch = 1;
  initial->next_inst_id = 1;
  publish_snapshot_locked(std::move(initial));
  if (!cfg_.high_water_path.empty()) {
    load_high_water();
  }
}

void InstanceDirectory::publish_snapshot_locked(
    std::shared_ptr<const Snapshot> next) noexcept {
  // Store snapshot_ first with release, then bump epoch_ with release.
  // Readers acquire-load epoch_ before loading snapshot_, guaranteeing a reader
  // that observes the new epoch never sees an older snapshot.
  std::atomic_store_explicit(&snapshot_, std::move(next), std::memory_order_release);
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
    cache.snap = std::atomic_load_explicit(&snapshot_, std::memory_order_acquire);
    cache.dir_id = dir_id_;
    cache.epoch = cur_epoch;
  }
  if (out_epoch) {
    *out_epoch = cur_epoch;
  }
  return cache.snap;
}

void InstanceDirectory::load_high_water() {
  std::ifstream in(cfg_.high_water_path);
  if (!in.is_open()) {
    return;
  }
  uint32_t persisted_next = 1;
  uint64_t persisted_epoch = 0;
  std::string line;
  while (std::getline(in, line)) {
    const auto eq = line.find('=');
    if (eq == std::string::npos) continue;
    const auto key = line.substr(0, eq);
    const auto val = line.substr(eq + 1);
    try {
      if (key == "next_inst_id") {
        const unsigned long parsed = std::stoul(val);
        if (parsed >= 1 && parsed <= std::numeric_limits<uint32_t>::max()) {
          persisted_next = static_cast<uint32_t>(parsed);
        }
      } else if (key == "manager_epoch") {
        persisted_epoch = std::stoull(val);
      }
    } catch (...) {
      // Ignore malformed lines; fall back to safe defaults.
    }
  }
  manager_epoch_ = persisted_epoch + 1;
  auto cur = std::atomic_load_explicit(&snapshot_, std::memory_order_acquire);
  auto next = std::make_shared<Snapshot>(*cur);
  next->next_inst_id = std::max<uint32_t>(next->next_inst_id, persisted_next);
  publish_snapshot_locked(std::move(next));
}

void InstanceDirectory::persist_high_water_locked(uint32_t next_id) {
  if (cfg_.high_water_path.empty()) {
    return;
  }
  const std::string tmp_path = cfg_.high_water_path + ".tmp";
  FILE* fp = std::fopen(tmp_path.c_str(), "wb");
  if (!fp) {
    throw std::runtime_error("failed to open high-water temp file: " + tmp_path);
  }
  const int written =
      std::fprintf(fp, "next_inst_id=%u\nmanager_epoch=%llu\n",
                   next_id, static_cast<unsigned long long>(manager_epoch_));
  if (written < 0 || std::fflush(fp) != 0 || ::fsync(::fileno(fp)) != 0) {
    std::fclose(fp);
    std::remove(tmp_path.c_str());
    throw std::runtime_error("failed to flush high-water temp file: " + tmp_path);
  }
  std::fclose(fp);
  if (::rename(tmp_path.c_str(), cfg_.high_water_path.c_str()) != 0) {
    std::remove(tmp_path.c_str());
    throw std::runtime_error("failed to rename high-water file: " + cfg_.high_water_path);
  }
}

void InstanceDirectory::rebuild_live_index(Snapshot& snap) {
  snap.live_bits.clear();
  snap.use_bitset = false;
  if (snap.live_set.empty()) {
    snap.min_live_id = 0;
    snap.max_live_id = 0;
    return;
  }
  uint32_t mn = std::numeric_limits<uint32_t>::max();
  uint32_t mx = 0;
  for (uint32_t id : snap.live_set) {
    if (id < mn) mn = id;
    if (id > mx) mx = id;
  }
  snap.min_live_id = mn;
  snap.max_live_id = mx;

  constexpr uint32_t kMaxBitsetSpan = 1048576;  // <= 128 KiB
  const uint32_t span = mx - mn;
  if (span <= kMaxBitsetSpan) {
    const size_t words = (static_cast<size_t>(span) + 64U) / 64U;
    snap.live_bits.assign(words, 0ULL);
    for (uint32_t id : snap.live_set) {
      const uint32_t off = id - mn;
      snap.live_bits[off >> 6] |= (1ULL << (off & 63U));
    }
    snap.use_bitset = true;
  }
}

InstanceDirectory::RegisterResult InstanceDirectory::register_instance(
    std::string_view instance_name, std::string_view incarnation) {
  if (instance_name.empty()) {
    throw std::invalid_argument("instance_name must not be empty");
  }
  std::lock_guard<std::mutex> lock(write_mu_);
  auto cur = std::atomic_load_explicit(&snapshot_, std::memory_order_acquire);
  const std::string key(instance_name);
  const auto existing = cur->by_name.find(key);
  if (existing != cur->by_name.end() && existing->second.incarnation == incarnation) {
    return RegisterResult{existing->second.inst_id, kEmptyInstId,
                          cur->directory_epoch, true};
  }

  auto next = std::make_shared<Snapshot>(*cur);
  const uint32_t now_sec = monotonic_now_sec();

  // Opportunistically prune expired tombstones while copying.
  for (auto it = next->tombstones.begin(); it != next->tombstones.end();) {
    if (it->second.expire_sec != 0 && now_sec >= it->second.expire_sec) {
      it = next->tombstones.erase(it);
    } else {
      ++it;
    }
  }

  uint32_t replaced_id = kEmptyInstId;
  if (existing != cur->by_name.end()) {
    // In-place restart with new incarnation: retire old inst_id into tombstone.
    replaced_id = existing->second.inst_id;
    next->live_set.erase(replaced_id);
    const uint32_t expire =
        (cfg_.tombstone_ttl_sec > 0) ? (now_sec + cfg_.tombstone_ttl_sec) : 0;
    next->tombstones[replaced_id] = TombstoneEntry{replaced_id, expire};
  }

  if (next->next_inst_id == std::numeric_limits<uint32_t>::max()) {
    throw std::overflow_error("uint32_t inst_id space exhausted");
  }
  const uint32_t new_id = next->next_inst_id++;
  persist_high_water_locked(next->next_inst_id);

  next->by_name[key] = InstanceRecord{new_id, key, std::string(incarnation)};
  next->live_set.insert(new_id);
  next->directory_epoch = cur->directory_epoch + 1;
  rebuild_live_index(*next);

  const uint64_t new_dir_epoch = next->directory_epoch;
  publish_snapshot_locked(std::move(next));
  return RegisterResult{new_id, replaced_id, new_dir_epoch, false};
}

InstanceDirectory::UnregisterResult InstanceDirectory::unregister_instance(
    std::string_view instance_name, std::string_view incarnation) {
  std::lock_guard<std::mutex> lock(write_mu_);
  auto cur = std::atomic_load_explicit(&snapshot_, std::memory_order_acquire);
  const std::string key(instance_name);
  const auto existing = cur->by_name.find(key);
  if (existing == cur->by_name.end()) {
    return UnregisterResult{false, kEmptyInstId, cur->directory_epoch};
  }
  // Ignore stale unregister from an older incarnation after in-place restart.
  if (!incarnation.empty() && existing->second.incarnation != incarnation) {
    return UnregisterResult{false, kEmptyInstId, cur->directory_epoch};
  }

  auto next = std::make_shared<Snapshot>(*cur);
  const uint32_t now_sec = monotonic_now_sec();
  const uint32_t old_id = existing->second.inst_id;

  next->by_name.erase(key);
  next->live_set.erase(old_id);
  const uint32_t expire =
      (cfg_.tombstone_ttl_sec > 0) ? (now_sec + cfg_.tombstone_ttl_sec) : 0;
  next->tombstones[old_id] = TombstoneEntry{old_id, expire};

  for (auto it = next->tombstones.begin(); it != next->tombstones.end();) {
    if (it->second.expire_sec != 0 && now_sec >= it->second.expire_sec) {
      it = next->tombstones.erase(it);
    } else {
      ++it;
    }
  }

  next->directory_epoch = cur->directory_epoch + 1;
  rebuild_live_index(*next);

  const uint64_t new_dir_epoch = next->directory_epoch;
  publish_snapshot_locked(std::move(next));
  return UnregisterResult{true, old_id, new_dir_epoch};
}

size_t InstanceDirectory::prune_expired_tombstones() {
  std::lock_guard<std::mutex> lock(write_mu_);
  auto cur = std::atomic_load_explicit(&snapshot_, std::memory_order_acquire);
  const uint32_t now_sec = monotonic_now_sec();
  size_t expired = 0;
  for (const auto& kv : cur->tombstones) {
    if (kv.second.expire_sec != 0 && now_sec >= kv.second.expire_sec) {
      ++expired;
    }
  }
  if (expired == 0) {
    return 0;
  }
  auto next = std::make_shared<Snapshot>(*cur);
  for (auto it = next->tombstones.begin(); it != next->tombstones.end();) {
    if (it->second.expire_sec != 0 && now_sec >= it->second.expire_sec) {
      it = next->tombstones.erase(it);
    } else {
      ++it;
    }
  }
  publish_snapshot_locked(std::move(next));
  return expired;
}

}  // namespace kvcm::index
