#include "kvcm_index/instance_directory.h"

#include <fcntl.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <cstdio>
#include <cstring>
#include <filesystem>
#include <limits>
#include <stdexcept>

namespace kvcm::index {

namespace {

uint64_t allocate_dir_id() noexcept {
  static std::atomic<uint64_t> next_id{1};
  return next_id.fetch_add(1, std::memory_order_relaxed);
}

bool parse_strict_u64(const std::string& val, uint64_t& out) noexcept {
  if (val.empty()) return false;
  for (char c : val) {
    if (c < '0' || c > '9') return false;
  }
  try {
    size_t pos = 0;
    const unsigned long long parsed = std::stoull(val, &pos, 10);
    if (pos != val.size()) return false;
    out = static_cast<uint64_t>(parsed);
    return true;
  } catch (...) {
    return false;
  }
}

void prune_expired_tombstones_in(InstanceDirectory::Snapshot& snap,
                                 uint32_t now_sec) noexcept {
  for (auto it = snap.tombstones.begin(); it != snap.tombstones.end();) {
    if (it->second.expire_sec != 0 && now_sec >= it->second.expire_sec) {
      it = snap.tombstones.erase(it);
    } else {
      ++it;
    }
  }
}

bool has_active_tombstone(const InstanceDirectory::Snapshot& snap,
                          std::string_view instance_name,
                          std::string_view incarnation,
                          uint32_t now_sec) noexcept {
  if (incarnation.empty()) return false;
  for (const auto& [id, entry] : snap.tombstones) {
    (void)id;
    if (entry.expire_sec != 0 && now_sec >= entry.expire_sec) continue;
    if (entry.instance_name == instance_name && entry.incarnation == incarnation) {
      return true;
    }
  }
  return false;
}

void fsync_parent_dir(const std::string& file_path) {
  std::filesystem::path parent = std::filesystem::path(file_path).parent_path();
  const std::string dir_str = parent.empty() ? std::string(".") : parent.string();
  const int dir_fd = ::open(dir_str.c_str(), O_RDONLY | O_DIRECTORY);
  if (dir_fd < 0) {
    throw std::runtime_error("failed to open parent directory for fsync: " + dir_str +
                             " (" + std::strerror(errno) + ")");
  }
  const int rc = ::fsync(dir_fd);
  const int saved_errno = errno;
  ::close(dir_fd);
  if (rc != 0) {
    throw std::runtime_error("failed to fsync parent directory: " + dir_str +
                             " (" + std::strerror(saved_errno) + ")");
  }
}

}  // namespace

InstanceDirectory::InstanceDirectory() : InstanceDirectory(Config{}) {}

InstanceDirectory::InstanceDirectory(Config cfg)
    : cfg_(std::move(cfg)), dir_id_(allocate_dir_id()) {
  auto initial = std::make_shared<Snapshot>();
  initial->directory_epoch = 1;
  initial->next_inst_id = 1;
  publish_snapshot_locked(std::move(initial));
  if (!cfg_.high_water_path.empty()) load_high_water();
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

void InstanceDirectory::load_high_water() {
  FILE* fp = std::fopen(cfg_.high_water_path.c_str(), "rb");
  if (!fp) {
    if (errno == ENOENT) return;
    throw std::runtime_error("failed to open high-water file: " + cfg_.high_water_path +
                             " (" + std::strerror(errno) + ")");
  }

  std::string content;
  char buf[256];
  while (true) {
    const size_t n = std::fread(buf, 1, sizeof(buf), fp);
    if (n > 0) content.append(buf, n);
    if (n < sizeof(buf)) {
      if (std::ferror(fp)) {
        const int saved_errno = errno;
        std::fclose(fp);
        throw std::runtime_error("failed to read high-water file: " + cfg_.high_water_path +
                                 " (" + std::strerror(saved_errno) + ")");
      }
      break;
    }
  }
  std::fclose(fp);

  bool saw_next_id = false;
  uint32_t persisted_next = 1;
  uint64_t persisted_epoch = 0;

  size_t pos = 0;
  while (pos < content.size()) {
    size_t nl = content.find('\n', pos);
    if (nl == std::string::npos) nl = content.size();
    std::string line = content.substr(pos, nl - pos);
    if (!line.empty() && line.back() == '\r') line.pop_back();
    pos = (nl < content.size()) ? (nl + 1) : content.size();
    if (line.empty()) continue;

    const size_t eq = line.find('=');
    if (eq == std::string::npos) {
      throw std::runtime_error("corrupt high-water file line: " + line);
    }
    const std::string key = line.substr(0, eq);
    const std::string val = line.substr(eq + 1);
    uint64_t parsed = 0;
    if (key == "next_inst_id") {
      if (!parse_strict_u64(val, parsed) || parsed < 1 ||
          parsed > std::numeric_limits<uint32_t>::max()) {
        throw std::runtime_error("invalid next_inst_id in high-water file: " + val);
      }
      persisted_next = static_cast<uint32_t>(parsed);
      saw_next_id = true;
    } else if (key == "manager_epoch") {
      if (!parse_strict_u64(val, parsed)) {
        throw std::runtime_error("invalid manager_epoch in high-water file: " + val);
      }
      persisted_epoch = parsed;
    } else {
      throw std::runtime_error("unknown key in high-water file: " + key);
    }
  }

  if (!saw_next_id) {
    throw std::runtime_error("high-water file missing next_inst_id: " + cfg_.high_water_path);
  }

  manager_epoch_ = persisted_epoch + 1;
  auto cur = snapshot_.load(std::memory_order_acquire);
  auto next = std::make_shared<Snapshot>(*cur);
  next->next_inst_id = std::max<uint32_t>(next->next_inst_id, persisted_next);
  publish_snapshot_locked(std::move(next));
}

void InstanceDirectory::persist_high_water_locked(uint32_t next_id) {
  if (cfg_.high_water_path.empty()) return;
  const std::string tmp_path = cfg_.high_water_path + ".tmp";
  FILE* fp = std::fopen(tmp_path.c_str(), "wb");
  if (!fp) {
    throw std::runtime_error("failed to open high-water temp file: " + tmp_path +
                             " (" + std::strerror(errno) + ")");
  }
  const int written =
      std::fprintf(fp, "next_inst_id=%u\nmanager_epoch=%llu\n",
                   next_id, static_cast<unsigned long long>(manager_epoch_));
  if (written < 0 || std::fflush(fp) != 0 || ::fsync(::fileno(fp)) != 0) {
    const int saved_errno = errno;
    std::fclose(fp);
    std::remove(tmp_path.c_str());
    throw std::runtime_error("failed to flush high-water temp file: " + tmp_path +
                             " (" + std::strerror(saved_errno) + ")");
  }
  if (std::fclose(fp) != 0) {
    const int saved_errno = errno;
    std::remove(tmp_path.c_str());
    throw std::runtime_error("failed to close high-water temp file: " + tmp_path +
                             " (" + std::strerror(saved_errno) + ")");
  }
  if (::rename(tmp_path.c_str(), cfg_.high_water_path.c_str()) != 0) {
    const int saved_errno = errno;
    std::remove(tmp_path.c_str());
    throw std::runtime_error("failed to rename high-water file: " + cfg_.high_water_path +
                             " (" + std::strerror(saved_errno) + ")");
  }
  fsync_parent_dir(cfg_.high_water_path);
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
    snap.live_bits.assign((static_cast<size_t>(span) + 64U) / 64U, 0ULL);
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
  auto cur = snapshot_.load(std::memory_order_acquire);
  const auto existing = cur->by_name.find(instance_name);
  if (existing != cur->by_name.end() && existing->second.incarnation == incarnation) {
    return RegisterResult{existing->second.inst_id, kEmptyInstId,
                          cur->directory_epoch, true};
  }

  const uint32_t now_sec = monotonic_now_sec();
  if (has_active_tombstone(*cur, instance_name, incarnation, now_sec)) {
    throw std::invalid_argument("stale tombstoned incarnation for instance: " +
                                std::string(instance_name));
  }

  auto next = std::make_shared<Snapshot>(*cur);
  prune_expired_tombstones_in(*next, now_sec);

  uint32_t replaced_id = kEmptyInstId;
  if (existing != cur->by_name.end()) {
    replaced_id = existing->second.inst_id;
    next->live_set.erase(replaced_id);
    if (cfg_.tombstone_ttl_sec > 0) {
      const uint32_t expire = saturating_add_u32(now_sec, cfg_.tombstone_ttl_sec);
      next->tombstones[replaced_id] = TombstoneEntry{
          replaced_id, existing->second.instance_name, existing->second.incarnation, expire};
    }
  }

  if (next->next_inst_id == std::numeric_limits<uint32_t>::max()) {
    throw std::overflow_error("uint32_t inst_id space exhausted");
  }
  const uint32_t new_id = next->next_inst_id++;
  persist_high_water_locked(next->next_inst_id);

  const std::string key(instance_name);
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
  auto cur = snapshot_.load(std::memory_order_acquire);
  const auto existing = cur->by_name.find(instance_name);
  if (existing == cur->by_name.end()) {
    return UnregisterResult{false, kEmptyInstId, cur->directory_epoch};
  }
  if (!incarnation.empty() && existing->second.incarnation != incarnation) {
    return UnregisterResult{false, kEmptyInstId, cur->directory_epoch};
  }

  auto next = std::make_shared<Snapshot>(*cur);
  const uint32_t now_sec = monotonic_now_sec();
  const uint32_t old_id = existing->second.inst_id;
  const std::string old_name = existing->second.instance_name;
  const std::string old_inc = existing->second.incarnation;

  next->by_name.erase(old_name);
  next->live_set.erase(old_id);
  if (cfg_.tombstone_ttl_sec > 0) {
    const uint32_t expire = saturating_add_u32(now_sec, cfg_.tombstone_ttl_sec);
    next->tombstones[old_id] = TombstoneEntry{old_id, old_name, old_inc, expire};
  }
  prune_expired_tombstones_in(*next, now_sec);

  next->directory_epoch = cur->directory_epoch + 1;
  rebuild_live_index(*next);

  const uint64_t new_dir_epoch = next->directory_epoch;
  publish_snapshot_locked(std::move(next));
  return UnregisterResult{true, old_id, new_dir_epoch};
}

size_t InstanceDirectory::prune_expired_tombstones(uint32_t now_sec) {
  if (now_sec == 0) now_sec = monotonic_now_sec();
  const auto& tls = borrow_tls_snapshot();
  if (tls.tombstones.empty()) return 0;

  bool any_expired = false;
  for (const auto& [id, entry] : tls.tombstones) {
    (void)id;
    if (entry.expire_sec != 0 && now_sec >= entry.expire_sec) {
      any_expired = true;
      break;
    }
  }
  if (!any_expired) return 0;

  std::lock_guard<std::mutex> lock(write_mu_);
  auto cur = snapshot_.load(std::memory_order_acquire);
  const size_t before = cur->tombstones.size();
  if (before == 0) return 0;
  auto next = std::make_shared<Snapshot>(*cur);
  prune_expired_tombstones_in(*next, now_sec);
  const size_t removed = before - next->tombstones.size();
  if (removed == 0) return 0;
  next->directory_epoch = cur->directory_epoch + 1;
  publish_snapshot_locked(std::move(next));
  return removed;
}

}  // namespace kvcm::index
