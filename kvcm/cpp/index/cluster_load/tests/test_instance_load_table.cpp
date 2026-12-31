#include <atomic>
#include <chrono>
#include <iostream>
#include <string>
#include <thread>
#include <vector>

#include "kvcm_cluster/instance_load_table.h"

namespace {

using namespace kvcm::cluster;

int g_failures = 0;

#define EXPECT_TRUE(cond)                                                          \
  do {                                                                             \
    if (!(cond)) {                                                                 \
      std::cerr << "[FAIL] " << __FILE__ << ":" << __LINE__ << " " #cond "\n";     \
      ++g_failures;                                                                \
    }                                                                              \
  } while (0)

#define EXPECT_EQ(a, b)                                                            \
  do {                                                                             \
    const auto _a = (a);                                                           \
    const auto _b = (b);                                                           \
    if (!(_a == _b)) {                                                             \
      std::cerr << "[FAIL] " << __FILE__ << ":" << __LINE__ << " " #a " != " #b   \
                << " (" << _a << " vs " << _b << ")\n";                            \
      ++g_failures;                                                                \
    }                                                                              \
  } while (0)

void test_directory_and_slot_lifecycle() {
  InstanceLoadTable tbl;

  const auto r0 = tbl.register_instance("prefill-0", "inc-1");
  const auto r1 = tbl.register_instance("decode-0", "inc-1");
  EXPECT_TRUE(r0.inst_id > 0U);
  EXPECT_TRUE(r1.inst_id > r0.inst_id);
  EXPECT_EQ(tbl.live_instances(), 2U);

  // Idempotent re-register with same incarnation keeps inst_id.
  const auto r0_again = tbl.register_instance("prefill-0", "inc-1");
  EXPECT_TRUE(r0_again.reused_existing);
  EXPECT_EQ(r0_again.inst_id, r0.inst_id);

  InstanceLoadRecord rec0;
  rec0.instance_name = "prefill-0";
  rec0.incarnation = "inc-1";
  rec0.waiting_requests = 4;
  rec0.waiting_prefill_tokens = 8192;
  rec0.estimated_queue_ms = 65;
  rec0.hbm_kv_usage_ratio = 0.78f;
  rec0.rdma_tx_bw_gbps = 180.5f;
  rec0.nic_egress_util = 0.82f;
  rec0.last_report_ts_ms = 1000;

  InstanceLoadRecord rec_unknown;
  rec_unknown.instance_name = "ghost-node";
  rec_unknown.incarnation = "inc-1";

  const auto rep = tbl.batch_report({rec0, rec_unknown}, 1000);
  EXPECT_EQ(rep.applied, 1U);
  EXPECT_EQ(rep.skipped_unknown, 1U);

  auto snap = tbl.snapshot();
  const auto v0 = tbl.lookup(*snap, r0.inst_id, 1200);
  EXPECT_TRUE(v0.found);
  EXPECT_TRUE(!v0.stale);
  EXPECT_EQ(v0.waiting_requests, 4U);
  EXPECT_EQ(v0.waiting_prefill_tokens, 8192U);
  EXPECT_EQ(v0.estimated_queue_ms, 65U);

  // Restart with new incarnation immediately invalidates old load slot on read.
  const auto r0_new = tbl.register_instance("prefill-0", "inc-2");
  EXPECT_EQ(r0_new.replaced_inst_id, r0.inst_id);
  EXPECT_TRUE(r0_new.inst_id > r1.inst_id);

  auto snap2 = tbl.snapshot();
  EXPECT_TRUE(!tbl.lookup(*snap2, r0.inst_id, 1300).found);
  EXPECT_TRUE(!tbl.lookup_by_name(*snap2, "prefill-0", "inc-2", 1300).found);

  // Unregister decode-0 + prune_dead reclaims dead slots cleanly.
  EXPECT_TRUE(tbl.unregister_instance("decode-0", "inc-1").unregistered);
  EXPECT_EQ(tbl.prune_dead(), 1U);
  EXPECT_EQ(tbl.load_slots(), 0U);
}

void test_stale_degradation_and_heartbeat_recovery() {
  InstanceLoadTable::Config cfg;
  cfg.stale_ttl_ms = 5000;
  InstanceLoadTable tbl(cfg);

  tbl.register_instance("node-a", "inc-1");
  tbl.register_instance("node-b", "inc-1");

  InstanceLoadRecord a;
  a.instance_name = "node-a";
  a.incarnation = "inc-1";
  a.waiting_prefill_tokens = 12000;
  a.nic_egress_util = 0.90f;
  a.last_report_ts_ms = 1000;

  InstanceLoadRecord b;
  b.instance_name = "node-b";
  b.incarnation = "inc-1";
  b.waiting_prefill_tokens = 256;
  b.nic_egress_util = 0.12f;
  b.last_report_ts_ms = 5500;

  EXPECT_EQ(tbl.batch_report({a, b}, 5500).applied, 2U);

  // At t=6000ms: node-a age=5000ms (boundary: NOT stale); at t=6001ms: age=5001ms -> STALE!
  auto views_boundary = tbl.batch_lookup_by_name({"node-a", "node-b"}, 6000);
  EXPECT_TRUE(views_boundary[0].found && !views_boundary[0].stale);
  EXPECT_TRUE(views_boundary[1].found && !views_boundary[1].stale);

  auto views_stale = tbl.batch_lookup_by_name({"node-a", "node-b"}, 6001);
  EXPECT_TRUE(views_stale[0].found && views_stale[0].stale);
  EXPECT_TRUE(views_stale[1].found && !views_stale[1].stale);

  // Fresh heartbeat from node-a automatically clears stale flag.
  a.waiting_prefill_tokens = 512;
  a.last_report_ts_ms = 6100;
  EXPECT_EQ(tbl.batch_report({a}, 6100).applied, 1U);

  auto views_recovered = tbl.batch_lookup_by_name({"node-a"}, 6200);
  EXPECT_TRUE(views_recovered[0].found && !views_recovered[0].stale);
  EXPECT_EQ(views_recovered[0].waiting_prefill_tokens, 512U);
}

void test_memory_budget_under_64kib() {
  InstanceLoadTable tbl;
  std::vector<InstanceLoadRecord> batch;
  batch.reserve(1000);
  for (int i = 0; i < 1000; ++i) {
    const std::string name = "worker-" + std::to_string(i);
    tbl.register_instance(name, "inc-1");
    InstanceLoadRecord r;
    r.instance_name = name;
    r.incarnation = "inc-1";
    r.waiting_prefill_tokens = static_cast<uint32_t>(i * 128);
    r.last_report_ts_ms = 1000;
    batch.push_back(std::move(r));
  }
  EXPECT_EQ(tbl.batch_report(batch, 1000).applied, 1000U);
  EXPECT_EQ(tbl.load_slots(), 1000U);
  EXPECT_TRUE(tbl.approx_slot_payload_bytes() <= 65536U);
}

void test_concurrent_cow_tsan() {
  InstanceLoadTable tbl;
  for (int i = 0; i < 16; ++i) {
    tbl.register_instance("n-" + std::to_string(i), "inc-0");
  }

  std::atomic<bool> stop{false};
  std::atomic<uint64_t> reads{0};
  std::vector<std::thread> ths;

  // 4 lock-free reader threads
  for (int t = 0; t < 4; ++t) {
    ths.emplace_back([&]() {
      std::vector<std::string> names = {"n-0", "n-1", "n-2", "n-3", "n-4", "n-5", "n-6", "n-7"};
      while (!stop.load(std::memory_order_relaxed)) {
        auto v = tbl.batch_lookup_by_name(names);
        (void)v.size();
        reads.fetch_add(1, std::memory_order_relaxed);
      }
    });
  }

  // 2 heartbeat reporter threads
  for (int w = 0; w < 2; ++w) {
    ths.emplace_back([&, w]() {
      uint32_t iter = 0;
      while (!stop.load(std::memory_order_relaxed)) {
        InstanceLoadRecord r;
        r.instance_name = "n-" + std::to_string((iter + static_cast<uint32_t>(w)) % 16U);
        r.waiting_prefill_tokens = iter * 32U;
        r.nic_egress_util = 0.35f;
        tbl.batch_report({r});
        ++iter;
      }
    });
  }

  // 1 lifecycle churn + prune thread
  ths.emplace_back([&]() {
    int gen = 1;
    while (!stop.load(std::memory_order_relaxed)) {
      const std::string victim = "n-" + std::to_string(gen % 16);
      tbl.register_instance(victim, "inc-" + std::to_string(gen));
      if (gen % 4 == 0) tbl.prune_dead();
      ++gen;
      std::this_thread::sleep_for(std::chrono::milliseconds(2));
    }
  });

  std::this_thread::sleep_for(std::chrono::milliseconds(250));
  stop.store(true, std::memory_order_release);
  for (auto& th : ths) th.join();

  EXPECT_TRUE(reads.load() > 100U);
}

}  // namespace

int main() {
  struct Case {
    const char* name;
    void (*fn)();
  };
  const Case cases[] = {
      {"directory_and_slot_lifecycle", test_directory_and_slot_lifecycle},
      {"stale_degradation_and_heartbeat_recovery", test_stale_degradation_and_heartbeat_recovery},
      {"memory_budget_under_64kib", test_memory_budget_under_64kib},
      {"concurrent_cow_tsan", test_concurrent_cow_tsan},
  };
  for (const auto& c : cases) {
    const int before = g_failures;
    std::cout << "[RUN ] " << c.name << "\n";
    c.fn();
    std::cout << (g_failures == before ? "[PASS] " : "[FAIL] ") << c.name << "\n";
  }
  if (g_failures == 0) {
    std::cout << "ALL " << (sizeof(cases) / sizeof(cases[0])) << " INSTANCE LOAD TESTS PASSED\n";
    return 0;
  }
  std::cerr << g_failures << " assertion(s) failed\n";
  return 1;
}
