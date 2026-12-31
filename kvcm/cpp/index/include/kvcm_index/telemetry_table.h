#pragma once

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <memory>
#include <mutex>
#include <vector>

#include "ankerl/unordered_dense.h"
#include "kvcm_index/instance_directory.h"
#include "kvcm_index/types.h"

namespace kvcm::index {

// Lock-free Copy-On-Write per-instance dynamic telemetry view (<64 KiB for 1,000 instances).
// Tracks queueing load, HBM/DRAM utilization, and NIC egress congestion so L0/L1/L2
// schedulers can compute predicted-TTFT routing and hotspot replication gating in one /query.
class InstanceTelemetryTable {
 public:
  struct Config {
    uint64_t stale_ttl_ms = kDefaultTelemetryStaleMs;
  };

  struct Snapshot {
    ankerl::unordered_dense::map<uint32_t, InstanceTelemetryRecord> by_inst_id;
  };

  InstanceTelemetryTable();
  explicit InstanceTelemetryTable(Config cfg);

  InstanceTelemetryTable(const InstanceTelemetryTable&) = delete;
  InstanceTelemetryTable& operator=(const InstanceTelemetryTable&) = delete;

  std::shared_ptr<const Snapshot> snapshot() const noexcept {
    return snapshot_.load(std::memory_order_acquire);
  }

  // Batch upsert telemetry records keyed by resolved live inst_id.
  size_t batch_update(const std::vector<InstanceTelemetryRecord>& records,
                      uint64_t now_ms = 0);

  // Build view for a single inst_id from an already-loaded snapshot.
  InstanceTelemetryView lookup(const Snapshot& snap, uint32_t inst_id,
                               uint64_t now_ms) const noexcept;

  // Remove telemetry entries belonging to dead inst_ids.
  size_t prune_dead(const InstanceDirectory::Snapshot& dir_snap);

  size_t size() const noexcept { return snapshot()->by_inst_id.size(); }

 private:
  Config cfg_;
  mutable std::mutex write_mu_;
  std::atomic<std::shared_ptr<const Snapshot>> snapshot_;
};

}  // namespace kvcm::index
