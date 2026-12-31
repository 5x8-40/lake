#pragma once

#include <array>
#include <atomic>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <functional>
#include <limits>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

#include "ankerl/unordered_dense.h"

namespace kvcm::index {

constexpr uint32_t kEmptyInstId = 0;
constexpr size_t kInlineInstSlots = 4;
constexpr size_t kMaxShards = 65536;
constexpr size_t kMaxSessionShards = 4096;
constexpr size_t kMaxBlockRefShards = 4096;
constexpr size_t kMaxSessionIdLen = 256;
constexpr size_t kMaxModelSpecLen = 256;
constexpr size_t kMaxKvDtypeLen = 64;
constexpr size_t kMaxInstanceNameLen = 256;
constexpr size_t kMaxSessionPrefixHashes = 4096;
constexpr uint32_t kDefaultSpeculativeTtlSec = 2;
constexpr uint32_t kMaxSpeculativeTtlSec = 300;
constexpr uint64_t kDefaultTelemetryStaleMs = 5000;
constexpr size_t kDefaultHotnessSketchBytes = 8 * 1024 * 1024;  // 8 MiB fixed
constexpr uint32_t kDefaultHotnessHalflifeSec = 300;

struct StringViewHash {
  using is_transparent = void;
  using is_avalanching = void;

  uint64_t operator()(std::string_view sv) const noexcept {
    return ankerl::unordered_dense::hash<std::string_view>{}(sv);
  }
};

inline uint32_t saturating_add_u32(uint32_t base, uint32_t delta) noexcept {
  const uint64_t sum = static_cast<uint64_t>(base) + static_cast<uint64_t>(delta);
  return (sum > std::numeric_limits<uint32_t>::max())
             ? std::numeric_limits<uint32_t>::max()
             : static_cast<uint32_t>(sum);
}

enum class PoolState : uint8_t {
  kUnknown = 0,
  kAbsent = 1,
  kPresent = 2,
};

// Secondary storage media flags in ChunkRow::media.
// - kMediaDisk (3FS) and kMediaNof (NVMe-oF) are cluster-wide shared media.
// - kMediaLocalDisk is a Mooncake cross-node readable cold-tier hint (not used
//   for local SSD affinity; cleared on Mooncake pool removal / reconciliation).
enum MediaMask : uint8_t {
  kMediaNone = 0,
  kMediaDisk = 1 << 0,       // 3FS / shared filesystem
  kMediaLocalDisk = 1 << 1,  // Mooncake local_disk (cold cross-node readable hint)
  kMediaNof = 1 << 2,        // NVMe-oF shared storage
  kMediaAll = kMediaDisk | kMediaLocalDisk | kMediaNof,
};

// Session lifecycle state (aligned 1:1 with D8 §5.2 7-state L1 Session & KV loop).
enum class SessionState : uint8_t {
  kObserving = 0,
  kActive = 1,
  kPaused = 2,
  kRetained = 3,
  kReleasing = 4,
  kClosed = 5,
  kMigrating = 6,
};

constexpr uint32_t kMaxSessionState = static_cast<uint32_t>(SessionState::kMigrating);

enum class FetchSegmentSource : uint8_t {
  kLocalDram = 0,
  kRemoteDram = 1,
  k3fs = 2,
  kNof = 3,
  kLocalDisk = 4,
  kSecondaryMedia = 5,
  kMissing = 6,
  kUnknown = 7,
};

enum class CandidateStatus : uint8_t {
  kOk = 0,
  kNotFound = 1,
  kIncarnationMismatch = 2,
};

inline const char* to_string(FetchSegmentSource s) noexcept {
  switch (s) {
    case FetchSegmentSource::kLocalDram: return "local_dram";
    case FetchSegmentSource::kRemoteDram: return "remote_dram";
    case FetchSegmentSource::k3fs: return "3fs";
    case FetchSegmentSource::kNof: return "nof";
    case FetchSegmentSource::kLocalDisk: return "local_disk";
    case FetchSegmentSource::kSecondaryMedia: return "secondary_media";
    case FetchSegmentSource::kMissing: return "missing";
    case FetchSegmentSource::kUnknown: return "unknown";
  }
  return "unknown";
}

inline FetchSegmentSource media_to_fetch_source(uint8_t media) noexcept {
  if (media == kMediaNone) return FetchSegmentSource::kMissing;
  if (media == kMediaDisk) return FetchSegmentSource::k3fs;
  if (media == kMediaNof) return FetchSegmentSource::kNof;
  if (media == kMediaLocalDisk) return FetchSegmentSource::kLocalDisk;
  return FetchSegmentSource::kSecondaryMedia;
}

inline const char* to_string(CandidateStatus s) noexcept {
  switch (s) {
    case CandidateStatus::kOk: return "ok";
    case CandidateStatus::kNotFound: return "not_found";
    case CandidateStatus::kIncarnationMismatch: return "incarnation_mismatch";
  }
  return "not_found";
}

struct alignas(8) Digest32 {
  std::array<uint8_t, 32> bytes{};

  bool operator==(const Digest32& other) const noexcept { return bytes == other.bytes; }
  bool operator!=(const Digest32& other) const noexcept { return bytes != other.bytes; }

  // First 8 bytes: direct intra-shard hash (SHA-256 already has full avalanche).
  uint64_t prefix_u64() const noexcept {
    uint64_t v = 0;
    std::memcpy(&v, bytes.data(), sizeof(v));
    return v;
  }

  // Second 8 bytes: independent word for shard routing.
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
  uint64_t operator()(const Digest32& d) const noexcept { return d.prefix_u64(); }
};

// 1-byte movable atomic Clock reference bit (mutable for lock-free read mark()).
struct ClockRef {
  mutable std::atomic<uint8_t> value{1};

  ClockRef() noexcept = default;
  explicit ClockRef(uint8_t v) noexcept : value(v) {}
  ClockRef(const ClockRef& o) noexcept : value(o.value.load(std::memory_order_relaxed)) {}
  ClockRef& operator=(const ClockRef& o) noexcept {
    value.store(o.value.load(std::memory_order_relaxed), std::memory_order_relaxed);
    return *this;
  }
  ClockRef(ClockRef&& o) noexcept : value(o.value.load(std::memory_order_relaxed)) {}
  ClockRef& operator=(ClockRef&& o) noexcept {
    value.store(o.value.load(std::memory_order_relaxed), std::memory_order_relaxed);
    return *this;
  }

  uint8_t load() const noexcept { return value.load(std::memory_order_relaxed); }
  void mark() const noexcept {
    if (value.load(std::memory_order_relaxed) == 0) {
      value.store(1, std::memory_order_relaxed);
    }
  }
  void clear() const noexcept { value.store(0, std::memory_order_relaxed); }
};

static_assert(sizeof(ClockRef) == 1, "ClockRef must be 1 byte");

struct ModelSpecConfig {
  std::string model_spec;
  std::string model_id;
  std::string kv_dtype;
  uint32_t block_size = 128;
  std::string hash_seed = "vllm-none-hash";
  size_t num_shards = 256;
  size_t max_chunks = 0;      // 0 = unbounded (ChunkTable)
  size_t max_hbm_chunks = 0;  // 0 = unbounded (HbmTable)
};

struct CandidateInput {
  std::string instance_name;
  std::string incarnation;  // optional; if non-empty must match live incarnation
};

struct FetchSegment {
  uint32_t start = 0;
  uint32_t end = 0;
  FetchSegmentSource source = FetchSegmentSource::kUnknown;
  uint8_t media = kMediaNone;
};

struct InstanceTelemetryRecord {
  uint32_t inst_id = kEmptyInstId;
  std::string instance_name;
  uint32_t waiting_prefill_tokens = 0;
  uint32_t running_prefill_tokens = 0;
  uint32_t running_requests = 0;
  uint32_t waiting_requests = 0;
  uint32_t estimated_queue_ms = 0;
  float hbm_kv_usage_ratio = 0.0f;
  uint32_t num_gpu_blocks = 0;
  float dram_pool_usage_ratio = 0.0f;
  float nic_egress_util = 0.0f;
  uint64_t inflight_pull_bytes = 0;
  uint64_t updated_at_ms = 0;
};

struct InstanceTelemetryView {
  bool found = false;
  bool stale = false;
  uint32_t waiting_prefill_tokens = 0;
  uint32_t running_prefill_tokens = 0;
  uint32_t running_requests = 0;
  uint32_t waiting_requests = 0;
  uint32_t estimated_queue_ms = 0;
  float hbm_kv_usage_ratio = 0.0f;
  uint32_t num_gpu_blocks = 0;
  float dram_pool_usage_ratio = 0.0f;
  float nic_egress_util = 0.0f;
  uint64_t inflight_pull_bytes = 0;
  uint64_t updated_at_ms = 0;
};

struct PrefixHotnessView {
  uint8_t max_score = 0;   // 0..15 decayed frequency
  float avg_score = 0.0f;
  uint32_t hottest_block_idx = 0;
  uint32_t hottest_block_pool_replicas = 0;
};

struct CandidateQueryResult {
  std::string instance_name;
  std::string incarnation;
  CandidateStatus status = CandidateStatus::kOk;
  uint64_t hbm_prefix_tokens = 0;
  uint64_t speculative_hbm_prefix_tokens = 0;
  uint64_t local_dram_prefix_tokens = 0;
  uint64_t fillable_prefix_tokens = 0;
  std::vector<FetchSegment> fetch_segments;
  std::optional<InstanceTelemetryView> telemetry;
};

struct SessionRecord {
  std::string session_id;
  std::string model_spec;
  std::string last_instance_name;
  uint32_t last_inst_id = kEmptyInstId;
  SessionState state = SessionState::kActive;
  uint32_t eta_ms = 0;
  float reuse_prob = 0.0f;
  uint32_t ttl_sec = 0;
  uint32_t expires_at_sec = 0;
  uint32_t updated_at_sec = 0;
  std::vector<Digest32> prefix_hashes;
};

struct SessionView {
  bool found = false;
  std::string session_id;
  std::string model_spec;
  std::string last_instance_name;
  uint32_t last_inst_id = kEmptyInstId;
  bool last_instance_live = false;
  SessionState state = SessionState::kObserving;
  uint32_t eta_ms = 0;
  float reuse_prob = 0.0f;
  uint32_t ttl_sec = 0;
  uint32_t expires_at_sec = 0;
  uint32_t updated_at_sec = 0;
  size_t prefix_len = 0;
  uint64_t directory_epoch = 0;
};

struct BlockRefStats {
  uint64_t referenced_blocks = 0;
};

struct QueryResult {
  std::string service_boot_id;
  std::string decision_id;
  std::string model_spec;
  uint64_t directory_epoch = 0;
  uint32_t block_size = 128;
  uint64_t pool_prefix_tokens = 0;
  std::vector<CandidateQueryResult> candidates;
  std::optional<SessionView> session;
  std::optional<PrefixHotnessView> prefix_hotness;
};

struct SessionStats {
  uint64_t active_sessions = 0;
  uint64_t clock_evictions = 0;
  uint64_t gc_sweeps = 0;
  uint64_t gc_evicted_sessions = 0;
};

struct PoolStatusItem {
  Digest32 digest;
  PoolState pool_state = PoolState::kUnknown;
  uint8_t media = kMediaNone;
  std::optional<uint32_t> ttl_sec;
};

struct TableStats {
  std::string model_spec;
  uint64_t total_chunks = 0;
  uint64_t inline_chunks = 0;
  uint64_t overflow_chunks = 0;
  uint64_t clock_evictions = 0;
  uint64_t gc_sweeps = 0;
  uint64_t gc_pruned_inst_refs = 0;
  uint64_t gc_shrunk_overflows = 0;
  uint64_t gc_evicted_rows = 0;
};

struct HbmTableStats {
  std::string model_spec;
  uint64_t total_chunks = 0;
  uint64_t inline_chunks = 0;
  uint64_t overflow_chunks = 0;
  uint64_t speculative_chunks = 0;
  uint64_t clock_evictions = 0;
  uint64_t gc_sweeps = 0;
  uint64_t gc_pruned_slot_refs = 0;
  uint64_t gc_shrunk_overflows = 0;
  uint64_t gc_evicted_rows = 0;
};

struct EngineStats {
  std::string service_boot_id;
  uint64_t total_chunks = 0;
  uint64_t inline_chunks = 0;
  uint64_t overflow_chunks = 0;
  uint64_t hbm_total_chunks = 0;
  uint64_t hbm_inline_chunks = 0;
  uint64_t hbm_overflow_chunks = 0;
  uint64_t hbm_speculative_chunks = 0;
  uint64_t hbm_clock_evictions = 0;
  uint64_t hbm_gc_sweeps = 0;
  uint64_t hbm_gc_pruned_slot_refs = 0;
  uint64_t hbm_gc_shrunk_overflows = 0;
  uint64_t hbm_gc_evicted_rows = 0;
  uint64_t live_instances = 0;
  uint64_t replaced_blacklist = 0;
  uint32_t next_inst_id = 1;
  uint32_t next_hbm_slot_id = 1;
  uint64_t directory_epoch = 0;
  uint64_t model_count = 0;
  uint64_t clock_evictions = 0;
  uint64_t gc_sweeps = 0;
  uint64_t gc_pruned_inst_refs = 0;
  uint64_t gc_shrunk_overflows = 0;
  uint64_t gc_evicted_rows = 0;
  uint64_t active_sessions = 0;
  uint64_t session_evictions = 0;
  uint64_t session_gc_sweeps = 0;
  uint64_t session_gc_evicted = 0;
  uint64_t referenced_blocks = 0;
  uint64_t telemetry_instances = 0;
  uint64_t hotness_sketch_bytes = 0;
  uint64_t hotness_decays = 0;
  uint64_t zmq_subscriptions = 0;
  uint64_t zmq_msgs_received = 0;
  uint64_t zmq_blocks_stored = 0;
  uint64_t zmq_blocks_removed = 0;
  uint64_t zmq_all_cleared = 0;
  uint64_t zmq_seq_gaps = 0;
  uint64_t zmq_publisher_restarts = 0;
  uint64_t zmq_decode_errors = 0;
  uint64_t rss_bytes = 0;
  uint64_t vm_size_bytes = 0;
  std::vector<TableStats> per_model;
  std::vector<HbmTableStats> per_model_hbm;
};

// Monotonic seconds since process start (starts at 1 so 0 means "no expiry").
uint32_t monotonic_now_sec() noexcept;

// Monotonic milliseconds since process start (starts at 1 so 0 means "unset").
uint64_t monotonic_now_ms() noexcept;

// Random 32-hex startup identifier unique per index process boot.
std::string generate_service_boot_id();

// Current process RSS and virtual memory size in bytes (Linux /proc/self/statm).
void read_process_memory_bytes(uint64_t& rss_bytes, uint64_t& vm_size_bytes) noexcept;

}  // namespace kvcm::index
