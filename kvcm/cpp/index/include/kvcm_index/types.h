#pragma once

#include <array>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

namespace kvcm::index {

constexpr uint32_t kEmptyInstId = 0;
constexpr size_t kInlineInstSlots = 4;

enum class PoolState : uint8_t {
  kUnknown = 0,
  kAbsent = 1,
  kPresent = 2,
};

enum MediaMask : uint8_t {
  kMediaNone = 0,
  kMediaDisk = 1 << 0,       // disk / 3FS
  kMediaLocalDisk = 1 << 1,  // local_disk
  kMediaNof = 1 << 2,        // NoF
};

enum RowFlags : uint8_t {
  kRowFlagNone = 0,
  kRowFlagOverflow = 1 << 0,  // 0 = inline[4], 1 = heap sorted array
};

enum class BlockRangeState : uint8_t {
  kLocal = 0,      // omitted from response ranges
  kRemote = 1,     // "remote"
  kMediaOnly = 2,  // "media_only"
  kMissing = 3,    // "missing"
  kUnknown = 4,    // "unknown"
};

enum class CandidateStatus : uint8_t {
  kOk = 0,
  kNotFound = 1,
  kIncarnationMismatch = 2,
};

inline const char* to_string(BlockRangeState s) noexcept {
  switch (s) {
    case BlockRangeState::kRemote:
      return "remote";
    case BlockRangeState::kMediaOnly:
      return "media_only";
    case BlockRangeState::kMissing:
      return "missing";
    case BlockRangeState::kUnknown:
      return "unknown";
    case BlockRangeState::kLocal:
      return "local";
  }
  return "unknown";
}

inline const char* to_string(CandidateStatus s) noexcept {
  switch (s) {
    case CandidateStatus::kOk:
      return "ok";
    case CandidateStatus::kNotFound:
      return "not_found";
    case CandidateStatus::kIncarnationMismatch:
      return "incarnation_mismatch";
  }
  return "not_found";
}

inline const char* to_string(PoolState s) noexcept {
  switch (s) {
    case PoolState::kUnknown:
      return "unknown";
    case PoolState::kAbsent:
      return "absent";
    case PoolState::kPresent:
      return "present";
  }
  return "unknown";
}

struct alignas(8) Digest32 {
  std::array<uint8_t, 32> bytes{};

  bool operator==(const Digest32& other) const noexcept {
    return bytes == other.bytes;
  }
  bool operator!=(const Digest32& other) const noexcept {
    return bytes != other.bytes;
  }

  // First 8 bytes: used directly for intra-shard flat hash table indexing
  // (zero secondary hashing since SHA-256 is already cryptographic quality).
  uint64_t prefix_u64() const noexcept {
    uint64_t v = 0;
    std::memcpy(&v, bytes.data(), sizeof(v));
    return v;
  }

  // Second 8 bytes: statistically independent word for shard routing so shard
  // selection shares no bits with intra-shard bucket probing.
  uint64_t shard_u64() const noexcept {
    uint64_t v = 0;
    std::memcpy(&v, bytes.data() + 8, sizeof(v));
    return v;
  }

  std::string to_hex() const;
  static std::optional<Digest32> from_hex(std::string_view hex) noexcept;
};

static_assert(sizeof(Digest32) == 32, "Digest32 must be exactly 32 bytes");

struct Digest32Hash {
  using is_avalanching = void;

  uint64_t operator()(const Digest32& d) const noexcept {
    return d.prefix_u64();
  }
};

// 1-byte movable atomic flag for lock-free Clock reference marking under
// shard shared_lock (moves only occur under exclusive unique_lock).
struct ClockRef {
  std::atomic<uint8_t> value{1};

  ClockRef() noexcept = default;
  explicit ClockRef(uint8_t v) noexcept : value(v) {}
  ClockRef(const ClockRef& other) noexcept
      : value(other.value.load(std::memory_order_relaxed)) {}
  ClockRef& operator=(const ClockRef& other) noexcept {
    value.store(other.value.load(std::memory_order_relaxed), std::memory_order_relaxed);
    return *this;
  }
  ClockRef(ClockRef&& other) noexcept
      : value(other.value.load(std::memory_order_relaxed)) {}
  ClockRef& operator=(ClockRef&& other) noexcept {
    value.store(other.value.load(std::memory_order_relaxed), std::memory_order_relaxed);
    return *this;
  }

  uint8_t load() const noexcept {
    return value.load(std::memory_order_relaxed);
  }
  void mark() const noexcept {
    if (value.load(std::memory_order_relaxed) == 0) {
      const_cast<std::atomic<uint8_t>&>(value).store(1, std::memory_order_relaxed);
    }
  }
  void clear() noexcept {
    value.store(0, std::memory_order_relaxed);
  }
};

static_assert(sizeof(ClockRef) == 1, "ClockRef must be 1 byte");

struct LayoutConfig {
  std::string layout_id;
  std::string model_id;
  uint32_t block_size = 128;
  std::string hash_seed = "vllm-none-hash";
  size_t num_shards = 256;
  size_t max_chunks = 0;  // 0 = unbounded
};

struct CandidateInput {
  std::string instance_name;
  std::string incarnation;  // optional; if non-empty must match live incarnation
};

struct BlockRange {
  uint32_t start = 0;
  uint32_t end = 0;
  BlockRangeState state = BlockRangeState::kUnknown;
  uint8_t media = kMediaNone;
};

struct CandidateQueryResult {
  std::string instance_name;
  std::string incarnation;
  CandidateStatus status = CandidateStatus::kOk;
  uint64_t local_prefix_tokens = 0;
  uint64_t fillable_prefix_tokens = 0;
  std::vector<BlockRange> ranges;
};

struct QueryResult {
  std::string decision_id;
  std::string layout_id;
  uint64_t directory_epoch = 0;
  uint32_t block_size = 128;
  uint64_t pool_prefix_tokens = 0;
  std::vector<CandidateQueryResult> candidates;
};

struct PoolStatusItem {
  Digest32 digest;
  std::optional<uint32_t> expected_revision;
  PoolState pool_state = PoolState::kUnknown;
  uint8_t media = kMediaNone;
  std::optional<uint32_t> ttl_sec;
};

struct TableStats {
  std::string layout_id;
  uint64_t total_chunks = 0;
  uint64_t inline_chunks = 0;
  uint64_t overflow_chunks = 0;
  uint64_t clock_evictions = 0;
  uint64_t gc_sweeps = 0;
  uint64_t gc_pruned_inst_refs = 0;
  uint64_t gc_shrunk_overflows = 0;
  uint64_t gc_evicted_rows = 0;
};

struct EngineStats {
  uint64_t total_chunks = 0;
  uint64_t inline_chunks = 0;
  uint64_t overflow_chunks = 0;
  uint64_t live_instances = 0;
  uint64_t tombstones = 0;
  uint32_t next_inst_id = 1;
  uint64_t directory_epoch = 0;
  uint64_t layout_count = 0;
  uint64_t clock_evictions = 0;
  uint64_t gc_sweeps = 0;
  uint64_t gc_pruned_inst_refs = 0;
  uint64_t gc_shrunk_overflows = 0;
  uint64_t gc_evicted_rows = 0;
  uint64_t rss_bytes = 0;
  uint64_t vm_size_bytes = 0;
  std::vector<TableStats> per_layout;
};

// Monotonic seconds since process-level epoch (starts at 1 so 0 means "no expiry").
uint32_t monotonic_now_sec() noexcept;

// Current process RSS and virtual memory size in bytes (Linux /proc/self/statm).
void read_process_memory_bytes(uint64_t& rss_bytes, uint64_t& vm_size_bytes) noexcept;

}  // namespace kvcm::index
