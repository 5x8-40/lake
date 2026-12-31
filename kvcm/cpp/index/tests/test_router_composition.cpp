#include <iostream>
#include <limits>
#include <string>
#include <vector>

#include "kvcm_cluster/instance_load_table.h"
#include "kvcm_index/hasher.h"
#include "kvcm_index/index_engine.h"

namespace {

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

// Proves the decoupled 2-step Router scheduling path:
// Step 1: Query kv-token index Conductor (kvcm::index::IndexEngine) for 3-tier prefix hits,
//         fetch_segments, session affinity, and prefix_hotness.
// Step 2: Query cluster-management InstanceLoadTable (kvcm::cluster::InstanceLoadTable)
//         for queueing, HBM utilization, RDMA congestion, and 5s stale degradation.
void test_router_two_step_conductor_and_load_table() {
  kvcm::index::IndexEngine::Config icfg;
  icfg.enable_background_gc = false;
  kvcm::index::IndexEngine conductor(icfg);

  kvcm::cluster::InstanceLoadTable::Config lcfg;
  lcfg.stale_ttl_ms = 5000;
  kvcm::cluster::InstanceLoadTable load_table(lcfg);

  // Register 3 candidates in both independent modules.
  const std::vector<std::string> names = {"inst-a", "inst-b", "inst-c"};
  for (const auto& name : names) {
    conductor.register_instance(name, "inc-1");
    load_table.register_instance(name, "inc-1");
  }
  conductor.register_model_spec(
      kvcm::index::ModelSpecConfig{"qwen3-128", "qwen3", "bf16", 128, "vllm-none-hash", 16, 0, 0});

  std::vector<int64_t> tokens(512);
  for (size_t i = 0; i < tokens.size(); ++i) tokens[i] = static_cast<int64_t>(i);
  const auto chain = kvcm::index::VllmChainHasher::hash_chain(tokens, 128, "vllm-none-hash");

  // Block placement:
  // - inst-a: full 4 blocks in HBM, BUT heavily queued + congested RDMA
  // - inst-b: 3 blocks in HBM + block 3 in local DRAM, light queue + low NIC util
  // - inst-c: 4 blocks in HBM, BUT heartbeat stale (> 5s)
  {
    kvcm::index::HbmEventsInput ev;
    ev.model_spec = "qwen3-128";
    ev.instance_name = "inst-a";
    ev.incarnation = "inc-1";
    ev.stored = chain;
    conductor.apply_hbm_events(ev, 100);
  }
  {
    kvcm::index::HbmEventsInput ev;
    ev.model_spec = "qwen3-128";
    ev.instance_name = "inst-b";
    ev.incarnation = "inc-1";
    ev.stored = {chain[0], chain[1], chain[2]};
    conductor.apply_hbm_events(ev, 100);
    conductor.batch_mark_ready("qwen3-128", "inst-b", "inc-1", 0, {chain[3]},
                               kvcm::index::kMediaNone, 0, nullptr, 100);
  }
  {
    kvcm::index::HbmEventsInput ev;
    ev.model_spec = "qwen3-128";
    ev.instance_name = "inst-c";
    ev.incarnation = "inc-1";
    ev.stored = chain;
    conductor.apply_hbm_events(ev, 100);
  }

  // Upsert active session lease on inst-b.
  {
    kvcm::index::SessionTable::UpsertInput sin;
    sin.session_id = "sess-router-1";
    sin.model_spec = "qwen3-128";
    sin.last_instance_name = "inst-b";
    sin.state = kvcm::index::SessionState::kActive;
    sin.eta_ms = 200;
    sin.reuse_prob = 0.85f;
    sin.prefix_hashes = chain;
    conductor.upsert_session(std::move(sin), 100);
  }

  // Report cluster loads to independent InstanceLoadTable.
  kvcm::cluster::InstanceLoadRecord la;
  la.instance_name = "inst-a";
  la.incarnation = "inc-1";
  la.waiting_prefill_tokens = 32768;
  la.estimated_queue_ms = 420;
  la.hbm_kv_usage_ratio = 0.94f;
  la.nic_egress_util = 0.95f;
  la.last_report_ts_ms = 10000;

  kvcm::cluster::InstanceLoadRecord lb;
  lb.instance_name = "inst-b";
  lb.incarnation = "inc-1";
  lb.waiting_prefill_tokens = 128;
  lb.estimated_queue_ms = 4;
  lb.hbm_kv_usage_ratio = 0.35f;
  lb.nic_egress_util = 0.15f;
  lb.last_report_ts_ms = 10000;

  kvcm::cluster::InstanceLoadRecord lc;
  lc.instance_name = "inst-c";
  lc.incarnation = "inc-1";
  lc.waiting_prefill_tokens = 0;
  lc.estimated_queue_ms = 1;
  lc.last_report_ts_ms = 1000;  // stale at now_ms=10100 (> 5000ms)

  EXPECT_EQ(load_table.batch_report({la, lb, lc}, 10000).applied, 3U);

  // Router Step 1: Query Conductor for block positions + fetch_segments + session + hotness.
  kvcm::index::QueryByTokensRequest q;
  q.decision_id = "route-dec-1";
  q.model_spec = "qwen3-128";
  q.session_id = "sess-router-1";
  q.token_ids = tokens;
  q.include_fetch_segments = true;
  q.include_hotness = true;
  for (const auto& name : names) q.candidates.push_back({name, "inc-1"});
  const auto qr = conductor.query_by_tokens(q, 101);

  EXPECT_EQ(qr.candidates.size(), 3U);
  EXPECT_EQ(qr.candidates[0].hbm_prefix_tokens, 512U);
  EXPECT_EQ(qr.candidates[1].hbm_prefix_tokens, 384U);
  EXPECT_EQ(qr.candidates[1].fillable_prefix_tokens, 512U);
  EXPECT_EQ(qr.candidates[1].fetch_segments.size(), 1U);
  EXPECT_TRUE(qr.candidates[1].fetch_segments[0].source ==
              kvcm::index::FetchSegmentSource::kLocalDram);
  EXPECT_TRUE(qr.session.has_value() && qr.session->found && qr.session->last_instance_live);
  EXPECT_EQ(qr.session->eta_ms, 200U);
  EXPECT_TRUE(qr.prefix_hotness.has_value());

  // Router Step 2: Query decoupled InstanceLoadTable for candidate loads.
  const auto loads = load_table.batch_lookup_by_name(names, 10100);
  EXPECT_EQ(loads.size(), 3U);
  EXPECT_TRUE(!loads[0].stale && loads[0].estimated_queue_ms == 420U);
  EXPECT_TRUE(!loads[1].stale && loads[1].estimated_queue_ms == 4U);
  EXPECT_TRUE(loads[2].stale);  // inst-c degraded by 5s stale threshold

  // Combined predicted-TTFT routing score (lower is better):
  //   score = queue_ms + missing_hbm_blocks * 5ms (local_dram H2D) + stale_penalty (1000ms)
  double best_score = std::numeric_limits<double>::max();
  std::string best_inst;
  for (size_t i = 0; i < names.size(); ++i) {
    const uint64_t miss_tokens = 512U - qr.candidates[i].hbm_prefix_tokens;
    const double h2d_ms = static_cast<double>(miss_tokens / 128U) * 5.0;
    const double queue_ms = static_cast<double>(loads[i].estimated_queue_ms);
    const double stale_penalty = loads[i].stale ? 1000.0 : 0.0;
    const double score = queue_ms + h2d_ms + stale_penalty;
    if (score < best_score) {
      best_score = score;
      best_inst = names[i];
    }
  }
  EXPECT_EQ(best_inst, std::string("inst-b"));
}

}  // namespace

int main() {
  std::cout << "[RUN ] router_two_step_conductor_and_load_table\n";
  test_router_two_step_conductor_and_load_table();
  if (g_failures == 0) {
    std::cout << "[PASS] router_two_step_conductor_and_load_table\n";
    std::cout << "ALL 1 ROUTER COMPOSITION TESTS PASSED\n";
    return 0;
  }
  std::cerr << g_failures << " assertion(s) failed\n";
  return 1;
}
