#pragma once

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <mutex>
#include <string>
#include <string_view>
#include <vector>

#include "ankerl/unordered_dense.h"

namespace kvcm::cluster {

constexpr uint32_t kEmptyInstId = 0;
constexpr uint64_t kDefaultLoadStaleMs = 5000;

struct StringViewHash {
  using is_transparent = void;
  using is_avalanching = void;

  uint64_t operator()(std::string_view sv) const noexcept {
    return ankerl::unordered_dense::hash<std::string_view>{}(sv);
  }
};

// Monotonic milliseconds since process start (starts at 1 so 0 means "unset").
uint64_t monotonic_now_ms() noexcept;

struct InstanceLoadRecord {
  uint32_t inst_id = kEmptyInstId;
  std::string instance_name;
  std::string incarnation;
  uint32_t waiting_requests = 0;
  uint32_t running_requests = 0;
  uint32_t waiting_prefill_tokens = 0;
  uint32_t running_prefill_tokens = 0;
  uint32_t estimated_queue_ms = 0;
  float hbm_kv_usage_ratio = 0.0f;
  uint32_t num_gpu_blocks = 0;
  float dram_pool_usage_ratio = 0.0f;
  float rdma_tx_bw_gbps = 0.0f;
  float rdma_rx_bw_gbps = 0.0f;
  float nic_egress_util = 0.0f;
  uint64_t inflight_pull_bytes = 0;
  uint64_t last_report_ts_ms = 0;
};

struct InstanceLoadView {
  bool found = false;
  bool stale = false;
  uint32_t inst_id = kEmptyInstId;
  uint32_t waiting_requests = 0;
  uint32_t running_requests = 0;
  uint32_t waiting_prefill_tokens = 0;
  uint32_t running_prefill_tokens = 0;
  uint32_t estimated_queue_ms = 0;
  float hbm_kv_usage_ratio = 0.0f;
  uint32_t num_gpu_blocks = 0;
  float dram_pool_usage_ratio = 0.0f;
  float rdma_tx_bw_gbps = 0.0f;
  float rdma_rx_bw_gbps = 0.0f;
  float nic_egress_util = 0.0f;
  uint64_t inflight_pull_bytes = 0;
  uint64_t last_report_ts_ms = 0;
};

// Compact per-instance fixed slot stored inside the COW snapshot (< 64 B/instance,
// keeping 1,000 instances strictly under 64 KiB).
struct CompactLoadSlot {
  uint32_t waiting_requests = 0;
  uint32_t running_requests = 0;
  uint32_t waiting_prefill_tokens = 0;
  uint32_t running_prefill_tokens = 0;
  uint32_t estimated_queue_ms = 0;
  float hbm_kv_usage_ratio = 0.0f;
  uint32_t num_gpu_blocks = 0;
  float dram_pool_usage_ratio = 0.0f;
  float rdma_tx_bw_gbps = 0.0f;
  float rdma_rx_bw_gbps = 0.0f;
  float nic_egress_util = 0.0f;
  uint64_t inflight_pull_bytes = 0;
  uint64_t last_report_ts_ms = 0;
};

static_assert(sizeof(CompactLoadSlot) <= 64,
              "CompactLoadSlot must remain <= 64 B so 1,000 instances fit in < 64 KiB");

// Standalone cluster-management instance load table (completely decoupled from
// kv-token index Conductor). Holds an internal instance identity directory
// (instance_name + incarnation -> monotonic inst_id) and a lock-free Copy-On-Write
// load snapshot indexed by inst_id with automatic 5s staleness degradation.
class InstanceLoadTable {
 public:
  struct Config {
    uint64_t stale_ttl_ms = kDefaultLoadStaleMs;
  };

  struct DirEntry {
    uint32_t inst_id = kEmptyInstId;
    std::string incarnation;
  };

  struct Snapshot {
    uint64_t epoch = 0;
    uint32_t next_inst_id = 1;
    ankerl::unordered_dense::map<std::string, DirEntry, StringViewHash, std::equal_to<>>
        by_name;
    ankerl::unordered_dense::set<uint32_t> live_ids;
    ankerl::unordered_dense::map<uint32_t, CompactLoadSlot> slots;

    uint32_t resolve_live_id(std::string_view instance_name,
                             std::string_view incarnation = {}) const noexcept {
      const auto it = by_name.find(instance_name);
      if (it == by_name.end()) return kEmptyInstId;
      if (!incarnation.empty() && it->second.incarnation != incarnation) {
        return kEmptyInstId;
      }
      return it->second.inst_id;
    }

    bool is_live(uint32_t inst_id) const noexcept {
      return inst_id != kEmptyInstId && live_ids.contains(inst_id);
    }
  };

  struct RegisterResult {
    uint32_t inst_id = kEmptyInstId;
    uint32_t replaced_inst_id = kEmptyInstId;
    bool reused_existing = false;
    uint64_t epoch = 0;
  };

  struct UnregisterResult {
    bool unregistered = false;
    uint32_t inst_id = kEmptyInstId;
    uint64_t epoch = 0;
  };

  struct ReportResult {
    size_t applied = 0;
    size_t skipped_unknown = 0;
  };

  InstanceLoadTable();
  explicit InstanceLoadTable(Config cfg);

  InstanceLoadTable(const InstanceLoadTable&) = delete;
  InstanceLoadTable& operator=(const InstanceLoadTable&) = delete;

  // Lock-free reader snapshot acquisition.
  std::shared_ptr<const Snapshot> snapshot() const noexcept {
    return snapshot_.load(std::memory_order_acquire);
  }

  // Instance identity directory lifecycle (aligned to cluster scale-out/restart).
  RegisterResult register_instance(std::string_view instance_name,
                                   std::string_view incarnation);
  UnregisterResult unregister_instance(std::string_view instance_name,
                                       std::string_view incarnation = {});

  // Heartbeat load ingestion: overwrites slot for resolved live inst_id and refreshes timestamp.
  ReportResult batch_report(const std::vector<InstanceLoadRecord>& records,
                            uint64_t now_ms = 0);

  // Hot-path lock-free single & batch lookup on a caller-held snapshot.
  InstanceLoadView lookup(const Snapshot& snap, uint32_t inst_id,
                          uint64_t now_ms = 0) const noexcept;
  InstanceLoadView lookup_by_name(const Snapshot& snap, std::string_view instance_name,
                                  std::string_view incarnation = {},
                                  uint64_t now_ms = 0) const noexcept;
  std::vector<InstanceLoadView> batch_lookup_by_name(
      const std::vector<std::string>& instance_names, uint64_t now_ms = 0) const;

  // Periodic cleanup: remove load slots whose inst_id is no longer live.
  size_t prune_dead();

  size_t live_instances() const noexcept { return snapshot()->live_ids.size(); }
  size_t load_slots() const noexcept { return snapshot()->slots.size(); }
  size_t approx_slot_payload_bytes() const noexcept {
    return snapshot()->slots.size() * sizeof(CompactLoadSlot);
  }

 private:
  Config cfg_;
  mutable std::mutex write_mu_;
  std::atomic<std::shared_ptr<const Snapshot>> snapshot_;
};

}  // namespace kvcm::cluster
