#include <unistd.h>

#include <atomic>
#include <chrono>
#include <cstring>
#include <iostream>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#ifdef KVCM_HAS_ZMQ
#include <zmq.h>
#endif

#include "httplib.h"
#include "kvcm_index/chunk_table.h"
#include "kvcm_index/hasher.h"
#include "kvcm_index/hbm_table.h"
#include "kvcm_index/hotness_sketch.h"
#include "kvcm_index/http_server.h"
#include "kvcm_index/index_engine.h"
#include "kvcm_index/zmq_subscriber.h"
#include "nlohmann/json.hpp"

using namespace kvcm::index;
using json = nlohmann::json;

namespace {

int g_failures = 0;

std::ostream& operator<<(std::ostream& os, FetchSegmentSource s) {
  return os << to_string(s);
}
std::ostream& operator<<(std::ostream& os, CandidateStatus s) {
  return os << to_string(s);
}

#define EXPECT_TRUE(cond)                                                     \
  do {                                                                        \
    if (!(cond)) {                                                            \
      std::cerr << "[FAIL] " << __FILE__ << ":" << __LINE__                   \
                << " EXPECT_TRUE(" #cond ") failed\n";                        \
      ++g_failures;                                                           \
    }                                                                         \
  } while (0)

#define EXPECT_EQ(a, b)                                                       \
  do {                                                                        \
    const auto _a = (a);                                                      \
    const auto _b = (b);                                                      \
    if (!(_a == _b)) {                                                        \
      std::cerr << "[FAIL] " << __FILE__ << ":" << __LINE__                   \
                << " EXPECT_EQ(" #a ", " #b ") failed: got [" << _a           \
                << "] vs [" << _b << "]\n";                                   \
      ++g_failures;                                                           \
    }                                                                         \
  } while (0)

template <typename IntT>
std::string prefixed_id(const char* prefix, IntT n) {
  std::string out(prefix);
  out += std::to_string(n);
  return out;
}

Digest32 make_digest(uint64_t id) {
  std::vector<int64_t> toks(4);
  toks[0] = static_cast<int64_t>(id);
  toks[1] = static_cast<int64_t>(id * 31 + 7);
  toks[2] = static_cast<int64_t>(id ^ 0x5A5A5A5AULL);
  toks[3] = 42;
  return VllmChainHasher::hash_chain(toks, 4, "test-seed")[0];
}

void test_vllm_0300_dual_seed_parity() {
  std::vector<int64_t> tokens(256);
  for (int i = 0; i < 256; ++i) tokens[static_cast<size_t>(i)] = i;

  auto h_default = VllmChainHasher::hash_chain(tokens, 128, "vllm-none-hash");
  EXPECT_EQ(h_default.size(), 2U);
  EXPECT_EQ(h_default[0].to_hex(),
            std::string("dc7cd136530ed94867f8155cbea35a6fd7f4240f08c7ee68c48edabd824f7b02"));
  EXPECT_EQ(h_default[1].to_hex(),
            std::string("6a2573c87c9a827916abee858d76f6aee9f4bfc09ac6a3c781610cf114ad6770"));

  auto h_zero = VllmChainHasher::hash_chain(tokens, 128, "0");
  EXPECT_EQ(h_zero.size(), 2U);
  EXPECT_EQ(h_zero[0].to_hex(),
            std::string("de8d322384e7d7cf1e07eea83c78b6fe8df4c5e491e8914fe4529824dfc39301"));
  EXPECT_EQ(h_zero[1].to_hex(),
            std::string("e40edb5160060261090cb4f307285ca55c43cd92127b29bb6456e50d5142b678"));

  // Explicit parent_digest constructor produces identical chain continuation.
  VllmChainHasher cont(h_default[0]);
  EXPECT_EQ(cont.next_block(tokens.data() + 128, 128).to_hex(), h_default[1].to_hex());

  auto parsed = Digest32::from_hex(h_default[0].to_hex());
  EXPECT_TRUE(parsed.has_value());
  EXPECT_TRUE(*parsed == h_default[0]);
  EXPECT_TRUE(!Digest32::from_hex("short").has_value());
  EXPECT_TRUE(!Digest32::from_hex(std::string(64, 'z')).has_value());

  std::vector<int64_t> edge_toks = {
      0, 255, 256, 65535, 65536, -1, -129, 1000000000,
      2147483648LL, -2147483649LL, 1, 2
  };
  auto h_edge = VllmChainHasher::hash_chain(edge_toks, 12, "vllm-none-hash");
  EXPECT_EQ(h_edge.size(), 1U);
  EXPECT_EQ(h_edge[0].to_hex(),
            std::string("641395b2351c8cfd7bc66bccd93f7c74b1d2799a1ea7d81995a59884b21c6315"));

  EXPECT_EQ(VllmChainHasher::seed_digest(std::string(255, 'a')).to_hex(),
            std::string("79c1f081bafd3b74bad912b2c6afa69495c0ea7c240d27c40d2aaabcc21b94ca"));
  EXPECT_EQ(VllmChainHasher::seed_digest(std::string(256, 'a')).to_hex(),
            std::string("3d99ab23c6d580f380235a132b985ea40af29ca50b40cae672302be27975840a"));
  EXPECT_EQ(VllmChainHasher::seed_digest(std::string(65535, 'b')).to_hex(),
            std::string("25571f79563f1df699c6e625d5782bd210c2cd89e9d19d639b11d0575d07a3b1"));
  EXPECT_EQ(VllmChainHasher::seed_digest(std::string(65536, 'b')).to_hex(),
            std::string("c8651606aeddc1d55d114862f2331519bcd81ef4f2832e6d146880c0e2c36a55"));
  EXPECT_EQ(VllmChainHasher::seed_digest(std::string(70000, 'c')).to_hex(),
            std::string("9054ac1fa4b3d98dc028f822de9ba76a270521b57b42dc31a2e2f7d2c3af6c75"));

  std::vector<int64_t> big_toks(16000);
  for (size_t i = 0; i < big_toks.size(); ++i) big_toks[i] = 100000 + static_cast<int64_t>(i);
  auto h_big = VllmChainHasher::hash_chain(big_toks, 16000, "vllm-none-hash");
  EXPECT_EQ(h_big.size(), 1U);
  EXPECT_EQ(h_big[0].to_hex(),
            std::string("4c6b71e649920b98227c0baf5c08b18b71bd9580e0962e8bb3cd3c205dc840db"));

  VllmChainHasher movable_hasher("vllm-none-hash");
  Digest32 moved_b0;
  std::thread move_th([h = std::move(movable_hasher), &tokens, &moved_b0]() mutable {
    moved_b0 = h.next_block(tokens.data(), 128);
  });
  move_th.join();
  EXPECT_EQ(moved_b0.to_hex(), h_default[0].to_hex());
}

void test_row_size_and_inline_overflow_lifecycle() {
  EXPECT_EQ(sizeof(ChunkRow), 32U);
  EXPECT_EQ(sizeof(std::pair<Digest32, ChunkRow>), 64U);
  EXPECT_EQ(sizeof(HbmRow), 32U);
  EXPECT_EQ(sizeof(std::pair<Digest32, HbmRow>), 64U);

  IndexEngine::Config cfg;
  cfg.enable_background_gc = false;
  IndexEngine eng(cfg);

  std::vector<uint32_t> ids;
  for (int i = 0; i < 10; ++i) {
    auto r = eng.register_instance(prefixed_id("inst-", i), "inc-1");
    ids.push_back(r.inst_id);
  }

  const Digest32 d = make_digest(1001);
  for (int i = 0; i < 4; ++i) {
    eng.batch_mark_ready("lay-1", prefixed_id("inst-", i), "inc-1", 0, {d});
    auto st = eng.stats();
    EXPECT_EQ(st.total_chunks, 1U);
    EXPECT_EQ(st.inline_chunks, 1U);
    EXPECT_EQ(st.overflow_chunks, 0U);
  }
  for (int i = 4; i < 10; ++i) {
    eng.batch_mark_ready("lay-1", prefixed_id("inst-", i), "inc-1", 0, {d});
    auto st = eng.stats();
    EXPECT_EQ(st.total_chunks, 1U);
    EXPECT_EQ(st.inline_chunks, 0U);
    EXPECT_EQ(st.overflow_chunks, 1U);
  }

  QueryByHashRequest q;
  q.model_spec = "lay-1";
  q.seq_hashes = {d};
  for (int i = 0; i < 10; ++i) q.candidates.push_back({prefixed_id("inst-", i), "inc-1"});
  auto qr = eng.query_by_hash(q);
  EXPECT_EQ(qr.pool_prefix_tokens, 128U);
  for (int i = 0; i < 10; ++i) {
    EXPECT_EQ(qr.candidates[static_cast<size_t>(i)].local_dram_prefix_tokens, 128U);
    EXPECT_EQ(qr.candidates[static_cast<size_t>(i)].fetch_segments.size(), 1U);
    EXPECT_EQ(qr.candidates[static_cast<size_t>(i)].fetch_segments[0].source,
              FetchSegmentSource::kLocalDram);
  }

  for (int i = 0; i < 6; ++i) {
    eng.batch_invalidate_instance("lay-1", prefixed_id("inst-", i), "inc-1", 0, {d});
  }
  auto st_after = eng.stats();
  EXPECT_EQ(st_after.inline_chunks, 1U);
  EXPECT_EQ(st_after.overflow_chunks, 0U);

  auto qr2 = eng.query_by_hash(q);
  for (int i = 0; i < 6; ++i) {
    EXPECT_EQ(qr2.candidates[static_cast<size_t>(i)].local_dram_prefix_tokens, 0U);
    EXPECT_EQ(qr2.candidates[static_cast<size_t>(i)].fillable_prefix_tokens, 128U);
    EXPECT_EQ(qr2.candidates[static_cast<size_t>(i)].fetch_segments.size(), 1U);
    EXPECT_EQ(qr2.candidates[static_cast<size_t>(i)].fetch_segments[0].source,
              FetchSegmentSource::kRemoteDram);
  }
  for (int i = 6; i < 10; ++i) {
    EXPECT_EQ(qr2.candidates[static_cast<size_t>(i)].local_dram_prefix_tokens, 128U);
    EXPECT_EQ(qr2.candidates[static_cast<size_t>(i)].fetch_segments.size(), 1U);
    EXPECT_EQ(qr2.candidates[static_cast<size_t>(i)].fetch_segments[0].source,
              FetchSegmentSource::kLocalDram);
  }
}

void test_instance_directory_boot_id_flap_reconnect_and_blacklist() {
  // 1) Each boot generates a fresh random 32-hex service_boot_id (no local disk file needed).
  IndexEngine::Config cfg1;
  cfg1.enable_background_gc = false;
  IndexEngine eng1(cfg1);
  IndexEngine eng2(cfg1);
  EXPECT_EQ(eng1.service_boot_id().size(), 32U);
  EXPECT_EQ(eng2.service_boot_id().size(), 32U);
  EXPECT_TRUE(eng1.service_boot_id() != eng2.service_boot_id());

  // 2) Network flap (<300s): unregister(pod-a, inc-1) followed immediately by
  //    register(pod-a, inc-1) MUST SUCCEED with fresh inst_id & hbm_slot_id!
  auto r1 = eng1.register_instance("pod-a", "inc-1");
  EXPECT_EQ(r1.inst_id, 1U);
  EXPECT_EQ(r1.hbm_slot_id, 1U);
  EXPECT_TRUE(!r1.reused_existing);

  // Idempotent re-register returns identical IDs.
  auto r1_dup = eng1.register_instance("pod-a", "inc-1");
  EXPECT_EQ(r1_dup.inst_id, 1U);
  EXPECT_EQ(r1_dup.hbm_slot_id, 1U);
  EXPECT_TRUE(r1_dup.reused_existing);

  auto u1 = eng1.unregister_instance("pod-a", "inc-1");
  EXPECT_TRUE(u1.unregistered);
  EXPECT_EQ(eng1.stats().replaced_blacklist, 0U);  // NOT blacklisted on clean unregister!

  auto r_flap = eng1.register_instance("pod-a", "inc-1");
  EXPECT_EQ(r_flap.inst_id, 2U);
  EXPECT_EQ(r_flap.hbm_slot_id, 2U);
  EXPECT_TRUE(!r_flap.reused_existing);

  // 3) In-place restart / superseding incarnation: pod-a switches inc-1 -> inc-2.
  //    Old incarnation inc-1 IS added to replaced_blacklist and rejected if stale pod retries!
  const Digest32 d = make_digest(3003);
  eng1.batch_mark_ready("lay", "pod-a", "inc-1", 0, {d});

  auto r2 = eng1.register_instance("pod-a", "inc-2");
  EXPECT_EQ(r2.inst_id, 3U);
  EXPECT_EQ(r2.hbm_slot_id, 3U);
  EXPECT_EQ(r2.replaced_inst_id, 2U);
  EXPECT_EQ(eng1.stats().replaced_blacklist, 1U);

  // Stale unregister & stale re-register from superseded inc-1 are rejected!
  EXPECT_TRUE(!eng1.unregister_instance("pod-a", "inc-1").unregistered);
  bool stale_rejected = false;
  try {
    eng1.register_instance("pod-a", "inc-1");
  } catch (const std::invalid_argument&) {
    stale_rejected = true;
  }
  EXPECT_TRUE(stale_rejected);

  // Lagging writes using old inst_id or superseded incarnation are silently dropped!
  EXPECT_EQ(eng1.batch_mark_ready("lay", "", "", r_flap.inst_id, {make_digest(3004)}).applied, 0U);
  EXPECT_EQ(eng1.batch_mark_ready("lay", "pod-a", "inc-1", 0, {make_digest(3005)}).applied, 0U);

  // Query on new incarnation inc-2 sees zero local DRAM hit (ABA-immune), still fillable from pool.
  QueryByHashRequest q;
  q.model_spec = "lay";
  q.seq_hashes = {d};
  q.candidates = {{"pod-a", "inc-2"}, {"pod-a", "inc-1"}};
  auto qr = eng1.query_by_hash(q);
  EXPECT_EQ(qr.service_boot_id, eng1.service_boot_id());
  EXPECT_EQ(qr.pool_prefix_tokens, 128U);
  EXPECT_EQ(qr.candidates[0].status, CandidateStatus::kOk);
  EXPECT_EQ(qr.candidates[0].local_dram_prefix_tokens, 0U);
  EXPECT_EQ(qr.candidates[0].fillable_prefix_tokens, 128U);
  EXPECT_EQ(qr.candidates[1].status, CandidateStatus::kIncarnationMismatch);

  // Advance time past blacklist TTL (300s) -> GC prunes replaced_blacklist cleanly.
  eng1.run_gc_step(64, monotonic_now_sec() + 400U);
  EXPECT_EQ(eng1.stats().replaced_blacklist, 0U);
}

void test_hbm_table_dual_channel_isolation_and_speculative() {
  IndexEngine::Config cfg;
  cfg.enable_background_gc = false;
  cfg.model_defaults.num_shards = 16;
  IndexEngine eng(cfg);

  eng.register_model_spec(
      ModelSpecConfig{"qwen-3tier", "qwen3", "bf16", 128, "vllm-none-hash", 16, 0, 0});
  auto ra = eng.register_instance("gpu-a", "inc-1");
  auto rb = eng.register_instance("gpu-b", "inc-1");
  EXPECT_EQ(ra.hbm_slot_id, 1U);
  EXPECT_EQ(rb.hbm_slot_id, 2U);

  std::vector<Digest32> d(6);
  for (int i = 0; i < 6; ++i) d[static_cast<size_t>(i)] = make_digest(4100 + i);

  // Put d[0..1] in gpu-a HBM (L0), d[2] speculative on gpu-a (TTL=2s at t=1000).
  HbmEventsInput ev_a;
  ev_a.model_spec = "qwen-3tier";
  ev_a.instance_name = "gpu-a";
  ev_a.incarnation = "inc-1";
  ev_a.stored = {d[0], d[1]};
  auto hr = eng.apply_hbm_events(ev_a, 1000);
  EXPECT_EQ(hr.stored_applied, 2U);
  EXPECT_EQ(hr.hbm_slot_id, 1U);

  auto sp = eng.apply_hbm_speculative("qwen-3tier", "gpu-a", "inc-1", {d[2]}, 2, false, 1000);
  EXPECT_EQ(sp.applied, 1U);

  // Put d[0..2] in gpu-b local DRAM (L1), d[3] in 3FS only, d[4] in NoF only, d[5] missing.
  eng.batch_mark_ready("qwen-3tier", "gpu-b", "inc-1", 0, {d[0], d[1], d[2]}, kMediaNone, 0,
                       nullptr, 1000);
  eng.batch_apply_pool_status("qwen-3tier",
                              {
                                  PoolStatusItem{d[3], PoolState::kAbsent, kMediaDisk, std::nullopt},
                                  PoolStatusItem{d[4], PoolState::kAbsent, kMediaNof, std::nullopt},
                                  PoolStatusItem{d[5], PoolState::kAbsent, kMediaNone, std::nullopt},
                              },
                              1000);

  // Query at t=1001 (speculative d[2] on gpu-a is LIVE!):
  QueryByHashRequest q;
  q.model_spec = "qwen-3tier";
  q.seq_hashes = d;
  q.candidates = {{"gpu-a", "inc-1"}, {"gpu-b", "inc-1"}};
  auto qr = eng.query_by_hash(q, 1001);
  EXPECT_EQ(qr.pool_prefix_tokens, 384U);  // d[0..2] in DRAM pool
  // gpu-a: HBM confirmed=256, speculative=384, local_dram=0, fillable=640 (L0+L1+3FS+NoF!)
  EXPECT_EQ(qr.candidates[0].hbm_prefix_tokens, 256U);
  EXPECT_EQ(qr.candidates[0].speculative_hbm_prefix_tokens, 384U);
  EXPECT_EQ(qr.candidates[0].local_dram_prefix_tokens, 0U);
  EXPECT_EQ(qr.candidates[0].fillable_prefix_tokens, 640U);
  // fetch_segments for gpu-a: d[0..1] in HBM (omitted), d[2]=remote_dram, d[3]=3fs, d[4]=nof, d[5]=missing
  EXPECT_EQ(qr.candidates[0].fetch_segments.size(), 4U);
  EXPECT_EQ(qr.candidates[0].fetch_segments[0].source, FetchSegmentSource::kRemoteDram);
  EXPECT_EQ(qr.candidates[0].fetch_segments[0].start, 2U);
  EXPECT_EQ(qr.candidates[0].fetch_segments[1].source, FetchSegmentSource::k3fs);
  EXPECT_EQ(qr.candidates[0].fetch_segments[1].start, 3U);
  EXPECT_EQ(qr.candidates[0].fetch_segments[2].source, FetchSegmentSource::kNof);
  EXPECT_EQ(qr.candidates[0].fetch_segments[2].start, 4U);
  EXPECT_EQ(qr.candidates[0].fetch_segments[3].source, FetchSegmentSource::kMissing);
  EXPECT_EQ(qr.candidates[0].fetch_segments[3].start, 5U);

  // gpu-b: HBM=0, local_dram=384, fillable=640, fetch_segments starts with [0,3) local_dram
  EXPECT_EQ(qr.candidates[1].hbm_prefix_tokens, 0U);
  EXPECT_EQ(qr.candidates[1].local_dram_prefix_tokens, 384U);
  EXPECT_EQ(qr.candidates[1].fillable_prefix_tokens, 640U);
  EXPECT_EQ(qr.candidates[1].fetch_segments.size(), 4U);
  EXPECT_EQ(qr.candidates[1].fetch_segments[0].source, FetchSegmentSource::kLocalDram);
  EXPECT_EQ(qr.candidates[1].fetch_segments[0].start, 0U);
  EXPECT_EQ(qr.candidates[1].fetch_segments[0].end, 3U);

  // P0 #2 regression: gpu-c has d[0] in HBM, d[1] ONLY in local DRAM, d[2] in remote DRAM (gpu-b),
  // d[3] in 3FS, d[4] in NoF, d[5] missing -> block 1 MUST emit local_dram (never invisible!).
  eng.register_instance("gpu-c", "inc-1");
  HbmEventsInput ev_c;
  ev_c.model_spec = "qwen-3tier";
  ev_c.instance_name = "gpu-c";
  ev_c.incarnation = "inc-1";
  ev_c.stored = {d[0]};
  eng.apply_hbm_events(ev_c, 1001);
  eng.batch_mark_ready("qwen-3tier", "gpu-c", "inc-1", 0, {d[1]}, kMediaNone, 0, nullptr, 1001);
  {
    QueryByHashRequest qc;
    qc.model_spec = "qwen-3tier";
    qc.seq_hashes = d;
    qc.candidates = {{"gpu-c", "inc-1"}};
    auto qrc = eng.query_by_hash(qc, 1001);
    EXPECT_EQ(qrc.candidates[0].hbm_prefix_tokens, 128U);
    EXPECT_EQ(qrc.candidates[0].local_dram_prefix_tokens, 0U);
    EXPECT_EQ(qrc.candidates[0].fillable_prefix_tokens, 640U);
    EXPECT_EQ(qrc.candidates[0].fetch_segments.size(), 5U);
    EXPECT_EQ(qrc.candidates[0].fetch_segments[0].source, FetchSegmentSource::kLocalDram);
    EXPECT_EQ(qrc.candidates[0].fetch_segments[0].start, 1U);
    EXPECT_EQ(qrc.candidates[0].fetch_segments[0].end, 2U);
    EXPECT_EQ(qrc.candidates[0].fetch_segments[1].source, FetchSegmentSource::kRemoteDram);
    EXPECT_EQ(qrc.candidates[0].fetch_segments[1].start, 2U);
    EXPECT_EQ(qrc.candidates[0].fetch_segments[1].end, 3U);
    EXPECT_EQ(qrc.candidates[0].fetch_segments[2].source, FetchSegmentSource::k3fs);
    EXPECT_EQ(qrc.candidates[0].fetch_segments[2].start, 3U);
    EXPECT_EQ(qrc.candidates[0].fetch_segments[3].source, FetchSegmentSource::kNof);
    EXPECT_EQ(qrc.candidates[0].fetch_segments[3].start, 4U);
    EXPECT_EQ(qrc.candidates[0].fetch_segments[4].source, FetchSegmentSource::kMissing);
    EXPECT_EQ(qrc.candidates[0].fetch_segments[4].start, 5U);
  }

  // Query at t=1003 (speculative TTL=2s expired!): gpu-a speculative drops back to 256.
  auto qr_exp = eng.query_by_hash(q, 1003);
  EXPECT_EQ(qr_exp.candidates[0].hbm_prefix_tokens, 256U);
  EXPECT_EQ(qr_exp.candidates[0].speculative_hbm_prefix_tokens, 256U);

  // Speculative -> confirmed promotion via HBM stored event clears speculative bit cleanly.
  eng.apply_hbm_speculative("qwen-3tier", "gpu-a", "inc-1", {d[2]}, 2, false, 1003);
  EXPECT_EQ(eng.query_by_hash(q, 1003).candidates[0].speculative_hbm_prefix_tokens, 384U);
  EXPECT_TRUE(eng.find_hbm_table("qwen-3tier")->stats().speculative_chunks >= 1U);
  {
    HbmEventsInput ev_promote;
    ev_promote.model_spec = "qwen-3tier";
    ev_promote.instance_name = "gpu-a";
    ev_promote.incarnation = "inc-1";
    ev_promote.stored = {d[2]};
    eng.apply_hbm_events(ev_promote, 1003);
  }
  EXPECT_EQ(eng.query_by_hash(q, 1003).candidates[0].hbm_prefix_tokens, 384U);
  EXPECT_EQ(eng.find_hbm_table("qwen-3tier")->stats().speculative_chunks, 0U);
  // Remove d[2] back so subsequent dual-channel assertions see d[0..1] confirmed on gpu-a.
  {
    HbmEventsInput ev_rm;
    ev_rm.model_spec = "qwen-3tier";
    ev_rm.instance_name = "gpu-a";
    ev_rm.incarnation = "inc-1";
    ev_rm.removed = {d[2]};
    eng.apply_hbm_events(ev_rm, 1003);
  }

  // Strict Dual-Channel Isolation check #1:
  // Mooncake batch_remove_pool(d[0]) defaults to clear_media=kMediaNone, leaves HbmTable UNTOUCHED!
  eng.batch_remove_pool("qwen-3tier", {d[0]}, 0, 1003);
  auto qr_after_pool_rm = eng.query_by_hash(q, 1003);
  EXPECT_EQ(qr_after_pool_rm.candidates[0].hbm_prefix_tokens, 256U);       // HBM intact!
  EXPECT_EQ(qr_after_pool_rm.candidates[1].local_dram_prefix_tokens, 0U);  // DRAM removed!

  // P1 #5 regression: batch_remove_pool with default clear_media=0 & ttl_sec preserves surviving L2
  // media (3FS) even AFTER DRAM negative-cache TTL expires and GC sweeps!
  const Digest32 d_l2 = make_digest(4999);
  eng.batch_mark_ready("qwen-3tier", "gpu-a", "inc-1", 0, {d_l2}, kMediaDisk, 0, nullptr, 2000);
  eng.batch_remove_pool("qwen-3tier", {d_l2}, 10, 2001);  // default clear_media=0, ttl=10s
  {
    QueryByHashRequest ql2;
    ql2.model_spec = "qwen-3tier";
    ql2.seq_hashes = {d_l2};
    ql2.candidates = {{"gpu-a", "inc-1"}};
    auto r_before = eng.query_by_hash(ql2, 2005);
    EXPECT_EQ(r_before.pool_prefix_tokens, 0U);
    EXPECT_EQ(r_before.candidates[0].fillable_prefix_tokens, 128U);
    EXPECT_EQ(r_before.candidates[0].fetch_segments.size(), 1U);
    EXPECT_EQ(r_before.candidates[0].fetch_segments[0].source, FetchSegmentSource::k3fs);

    // Advance past ttl_sec=10 and sweep all 16 shards via GC -> 3FS bit MUST survive!
    for (int s = 0; s < 32; ++s) eng.run_gc_step(64, 2020);
    auto r_after = eng.query_by_hash(ql2, 2020);
    EXPECT_EQ(r_after.pool_prefix_tokens, 0U);
    EXPECT_EQ(r_after.candidates[0].fillable_prefix_tokens, 128U);
    EXPECT_EQ(r_after.candidates[0].fetch_segments.size(), 1U);
    EXPECT_EQ(r_after.candidates[0].fetch_segments[0].source, FetchSegmentSource::k3fs);

    // Now explicitly clear kMediaDisk -> GC evicts the row cleanly after TTL!
    eng.batch_remove_pool("qwen-3tier", {d_l2}, 5, 2021, kMediaDisk);
    for (int s = 0; s < 32; ++s) eng.run_gc_step(64, 2030);
    auto r_gone = eng.query_by_hash(ql2, 2030);
    EXPECT_EQ(r_gone.candidates[0].fillable_prefix_tokens, 0U);
    EXPECT_EQ(r_gone.candidates[0].fetch_segments[0].source, FetchSegmentSource::kUnknown);
  }

  // Strict Dual-Channel Isolation check #2:
  // HBM AllBlocksCleared on gpu-a advances hbm_slot_id in O(1) WITHOUT affecting gpu-a's DRAM inst_id!
  eng.batch_mark_ready("qwen-3tier", "gpu-a", "inc-1", 0, {d[0]}, kMediaNone, 0, nullptr, 2031);
  HbmEventsInput ev_clear;
  ev_clear.model_spec = "qwen-3tier";
  ev_clear.instance_name = "gpu-a";
  ev_clear.incarnation = "inc-1";
  ev_clear.all_cleared = true;
  auto cleared = eng.apply_hbm_events(ev_clear, 2032);
  EXPECT_TRUE(cleared.epoch_advanced);
  EXPECT_TRUE(cleared.hbm_slot_id > ra.hbm_slot_id);

  auto qr_after_clear = eng.query_by_hash(q, 2032);
  EXPECT_EQ(qr_after_clear.candidates[0].hbm_prefix_tokens, 0U);         // O(1) HBM wiped!
  EXPECT_EQ(qr_after_clear.candidates[0].local_dram_prefix_tokens, 128U); // DRAM untouched!

  // HBM snapshot rebuild replaces old HBM set atomically.
  auto snap_res = eng.apply_hbm_snapshot("qwen-3tier", "gpu-a", "inc-1", {d[0]}, 2033);
  EXPECT_TRUE(snap_res.epoch_advanced);
  EXPECT_EQ(snap_res.stored_applied, 1U);
  EXPECT_EQ(eng.query_by_hash(q, 2033).candidates[0].hbm_prefix_tokens, 128U);

  // P1 #7 + P2 #10 check: HBM overflow shrink aggregates into EngineStats::hbm_gc_shrunk_overflows
  // and HbmTable::stats() tracks speculative_chunks in O(1) per shard.
  const Digest32 d_ov = make_digest(4998);
  for (int k = 0; k < 5; ++k) {
    const std::string nm = "hbm-ov-" + std::to_string(k);
    eng.register_instance(nm, "inc-1");
    HbmEventsInput ev_ov;
    ev_ov.model_spec = "qwen-3tier";
    ev_ov.instance_name = nm;
    ev_ov.incarnation = "inc-1";
    ev_ov.stored = {d_ov};
    eng.apply_hbm_events(ev_ov, 2034);
  }
  EXPECT_EQ(eng.find_hbm_table("qwen-3tier")->stats().overflow_chunks, 1U);
  eng.unregister_instance("hbm-ov-0", "inc-1");
  eng.unregister_instance("hbm-ov-1", "inc-1");

  // GC sweeps dead HBM slots & shrinks overflow cleanly.
  for (int i = 0; i < 32; ++i) eng.run_gc_step(64, 2040);
  EXPECT_TRUE(eng.find_hbm_table("qwen-3tier")->stats().gc_pruned_slot_refs >= 1U);
  EXPECT_EQ(eng.find_hbm_table("qwen-3tier")->stats().overflow_chunks, 0U);
  EXPECT_TRUE(eng.stats().hbm_gc_shrunk_overflows >= 1U);
}

void test_hotness_sketch_and_replication_signal() {
  IndexEngine::Config cfg;
  cfg.enable_background_gc = false;
  cfg.hotness.size_bytes = 65536;
  cfg.hotness.halflife_sec = 300;
  IndexEngine eng(cfg);

  eng.register_instance("p0", "inc-1");
  eng.register_instance("p1", "inc-1");
  const Digest32 d0 = make_digest(5500);
  const Digest32 d1 = make_digest(5501);
  eng.batch_mark_ready("qwen", "p0", "inc-1", 0, {d0, d1});

  QueryByHashRequest q;
  q.model_spec = "qwen";
  q.seq_hashes = {d0, d1};
  q.candidates = {{"p0", "inc-1"}, {"p1", "inc-1"}};
  q.include_hotness = true;
  q.record_hotness = true;

  for (int i = 0; i < 6; ++i) (void)eng.query_by_hash(q, 100);
  auto qr = eng.query_by_hash(q, 100);

  // Prefix hotness reflects >=7 hits and hottest_block_pool_replicas == 1 (only on p0!).
  EXPECT_TRUE(qr.prefix_hotness.has_value());
  EXPECT_TRUE(qr.prefix_hotness->max_score >= 7U);
  EXPECT_EQ(qr.prefix_hotness->hottest_block_pool_replicas, 1U);

  // Saturating at 15 and 300s periodic half-life decay via GC halves scores cleanly.
  for (int i = 0; i < 20; ++i) (void)eng.query_by_hash(q, 100);
  q.record_hotness = false;
  auto qr_sat = eng.query_by_hash(q, 100);
  EXPECT_EQ(qr_sat.prefix_hotness->max_score, 15U);

  // Initialize GC decay baseline at t=100, then advance +300s to trigger automatic half-life decay.
  eng.run_gc_step(64, 100);
  eng.run_gc_step(64, 400);
  auto qr_dec = eng.query_by_hash(q, 400);
  EXPECT_EQ(qr_dec.prefix_hotness->max_score, 7U);
  EXPECT_EQ(eng.stats().hotness_decays, 1U);

  // Pure-HBM hit across all live candidates MUST NOT inflate HotnessSketch (pool-facing only!).
  const Digest32 d_hbm_only = make_digest(5599);
  eng.batch_mark_ready("qwen", "p0", "inc-1", 0, {d_hbm_only});
  HbmEventsInput ev_p0;
  ev_p0.model_spec = "qwen";
  ev_p0.instance_name = "p0";
  ev_p0.incarnation = "inc-1";
  ev_p0.stored = {d_hbm_only};
  eng.apply_hbm_events(ev_p0);
  HbmEventsInput ev_p1 = ev_p0;
  ev_p1.instance_name = "p1";
  eng.apply_hbm_events(ev_p1);
  QueryByHashRequest q_hbm;
  q_hbm.model_spec = "qwen";
  q_hbm.seq_hashes = {d_hbm_only};
  q_hbm.candidates = {{"p0", "inc-1"}, {"p1", "inc-1"}};
  q_hbm.include_hotness = true;
  q_hbm.record_hotness = true;
  for (int i = 0; i < 5; ++i) (void)eng.query_by_hash(q_hbm);
  EXPECT_EQ(eng.hotness().estimate(StringViewHash{}("qwen"), d_hbm_only), 0U);
}

void test_zmq_protocol_decoder_and_e2e_pub_sub() {
  // 1) Pure protocol decoder unit tests (msgpack tagged-array + tagged-map + GPU filter + Dual-Key).
  std::vector<int64_t> tokens(256);
  for (int i = 0; i < 256; ++i) tokens[static_cast<size_t>(i)] = i;
  const auto chain = VllmChainHasher::hash_chain(tokens, 128, "vllm-none-hash");
  const auto chain_custom = VllmChainHasher::hash_chain(tokens, 128, "custom-seed-42");

  // Tagged-array EventBatch with 32-byte bin hashes + ignored CPU event.
  json::binary_t bin0(std::vector<uint8_t>(chain[0].bytes.begin(), chain[0].bytes.end()));
  json::binary_t bin1(std::vector<uint8_t>(chain[1].bytes.begin(), chain[1].bytes.end()));
  json batch_arr = json::array({
      1700000000.5,
      json::array({
          json::array({"BlockStored", json::array({bin0, bin1}), nullptr, json::array(), 128, nullptr, "GPU"}),
          json::array({"BlockStored", json::array({bin0}), nullptr, json::array(), 128, nullptr, "CPU"}),
      }),
      0,
      "pub-v1",
  });
  const auto raw_arr = json::to_msgpack(batch_arr);
  const auto dec_arr = decode_kv_event_batch(raw_arr.data(), raw_arr.size());
  EXPECT_EQ(dec_arr.events.size(), 1U);
  EXPECT_EQ(dec_arr.ignored_non_gpu, 1U);
  EXPECT_EQ(dec_arr.publisher_id, std::string("pub-v1"));
  EXPECT_TRUE(dec_arr.events[0].block_hashes[0].is_digest32);
  EXPECT_TRUE(dec_arr.events[0].block_hashes[0].digest == chain[0]);

  // P0 #1 regression: Tagged-map EventBatch with 64-bit integer hashes + parent=null MUST seed
  // from VllmChainHasher::seed_digest(hash_seed) so digests match /query & ChunkTable byte-for-byte!
  json batch_int_store = {
      {"ts", 1700000001.0},
      {"publisher_id", "pub-int-1"},
      {"events", json::array({
          {
              {"type", "BlockStored"},
              {"block_hashes", json::array({111111, 222222})},
              {"parent_block_hash", nullptr},
              {"token_ids", tokens},
              {"block_size", 128},
              {"medium", "GPU"},
          },
      })},
  };
  const auto raw_int_store = json::to_msgpack(batch_int_store);
  const auto dec_int_store = decode_kv_event_batch(raw_int_store.data(), raw_int_store.size());

  DualKeyMap dk(1024);
  std::vector<Digest32> got_stored;
  std::vector<Digest32> got_removed;
  HbmEventSink sink;
  sink.on_stored = [&](const std::string&, const std::string&, const std::vector<Digest32>& ds) {
    got_stored.insert(got_stored.end(), ds.begin(), ds.end());
  };
  sink.on_removed = [&](const std::string&, const std::string&, const std::vector<Digest32>& ds) {
    got_removed.insert(got_removed.end(), ds.begin(), ds.end());
  };
  auto ap1 = apply_decoded_batch(dec_int_store, "qwen", "gpu-0", 128, dk, sink, "custom-seed-42");
  EXPECT_EQ(ap1.blocks_stored, 2U);
  EXPECT_EQ(got_stored.size(), 2U);
  EXPECT_TRUE(got_stored[0] == chain_custom[0]);
  EXPECT_TRUE(got_stored[1] == chain_custom[1]);

  json batch_int_rm = {
      {"ts", 1700000002.0},
      {"events", json::array({
          {{"type", "BlockRemoved"}, {"block_hashes", json::array({222222})}, {"medium", "GPU"}},
      })},
  };
  const auto raw_int_rm = json::to_msgpack(batch_int_rm);
  auto ap2 = apply_decoded_batch(
      decode_kv_event_batch(raw_int_rm.data(), raw_int_rm.size()),
      "qwen", "gpu-0", 128, dk, sink, "custom-seed-42");
  EXPECT_EQ(ap2.blocks_removed, 1U);
  EXPECT_EQ(got_removed.size(), 1U);
  EXPECT_TRUE(got_removed[0] == chain_custom[1]);

#ifdef KVCM_HAS_ZMQ
  // 2) Live end-to-end libzmq ZMQ_PUB -> IndexEngine ZmqKvEventSubscriber test!
  // Tests BOTH:
  //   (a) P0 #1: 64-bit integer hashes with non-default hash_seed directly hit /query_by_tokens!
  //   (b) P1 #6: publisher_id restart resets seq tracking BEFORE gap check (no false seq_gap!).
  IndexEngine::Config cfg;
  cfg.enable_background_gc = false;
  IndexEngine eng(cfg);
  eng.register_model_spec(
      ModelSpecConfig{"zmq-m", "qwen3", "bf16", 128, "custom-seed-42", 16, 0, 0});
  eng.register_instance("zmq-gpu-0", "inc-1");

  void* pub_ctx = zmq_ctx_new();
  void* pub = zmq_socket(pub_ctx, ZMQ_PUB);
  const int linger = 0;
  zmq_setsockopt(pub, ZMQ_LINGER, &linger, sizeof(linger));
  EXPECT_EQ(zmq_bind(pub, "tcp://127.0.0.1:0"), 0);
  char ep_buf[128] = {};
  size_t ep_len = sizeof(ep_buf);
  EXPECT_EQ(zmq_getsockopt(pub, ZMQ_LAST_ENDPOINT, ep_buf, &ep_len), 0);
  const std::string endpoint(ep_buf);

  ZmqSubscriptionSpec spec;
  spec.endpoint = endpoint;
  spec.model_spec = "zmq-m";
  spec.instance_name = "zmq-gpu-0";
  spec.topic_prefix = "kv@";
  EXPECT_TRUE(eng.add_zmq_subscription(spec));

  auto send_3frame = [&](const std::string& topic, uint64_t seq,
                         const std::vector<uint8_t>& payload) {
    uint8_t seq_be[8];
    for (int i = 0; i < 8; ++i) seq_be[i] = static_cast<uint8_t>((seq >> ((7 - i) * 8)) & 0xFFU);
    zmq_send(pub, topic.data(), topic.size(), ZMQ_SNDMORE);
    zmq_send(pub, seq_be, 8, ZMQ_SNDMORE);
    zmq_send(pub, payload.data(), payload.size(), 0);
  };

  // Publish 64-bit int BlockStored (pub-int-1, seq=1) -> verify /query_by_tokens hits 256 tokens!
  bool received_int_store = false;
  for (int attempt = 0; attempt < 40; ++attempt) {
    send_3frame("kv@zmq-gpu-0", 1, raw_int_store);
    std::this_thread::sleep_for(std::chrono::milliseconds(25));
    QueryByTokensRequest qt;
    qt.model_spec = "zmq-m";
    qt.token_ids = tokens;
    qt.candidates = {{"zmq-gpu-0", "inc-1"}};
    if (eng.query_by_tokens(qt).candidates[0].hbm_prefix_tokens == 256U) {
      received_int_store = true;
      break;
    }
  }
  EXPECT_TRUE(received_int_store);

  // Same publisher ("pub-int-1") jumps seq 1 -> 4: true gap of 2!
  send_3frame("kv@zmq-gpu-0", 4, raw_int_store);
  bool gap_observed = false;
  for (int wait = 0; wait < 40; ++wait) {
    std::this_thread::sleep_for(std::chrono::milliseconds(25));
    auto st = eng.list_zmq_subscriptions();
    if (!st.empty() && st[0].last_seq == 4U) {
      gap_observed = true;
      break;
    }
  }
  EXPECT_TRUE(gap_observed);
  auto subs_mid = eng.list_zmq_subscriptions();
  EXPECT_EQ(subs_mid[0].seq_gaps, 2U);
  EXPECT_EQ(subs_mid[0].publisher_restarts, 0U);

  // Publisher restarts ("pub-v2") with seq=100 (first block only):
  // MUST trigger publisher_restart + O(1) HBM clear, and MUST NOT inflate seq_gaps from 2!
  json::binary_t cbin0(
      std::vector<uint8_t>(chain_custom[0].bytes.begin(), chain_custom[0].bytes.end()));
  json batch_restart = json::array({
      1700000010.0,
      json::array({
          json::array({"BlockStored", json::array({cbin0}), nullptr, json::array(), 128, nullptr, "GPU"}),
      }),
      0,
      "pub-v2",
  });
  const auto raw_restart = json::to_msgpack(batch_restart);
  send_3frame("kv@zmq-gpu-0", 100, raw_restart);

  bool restart_applied = false;
  for (int wait = 0; wait < 40; ++wait) {
    std::this_thread::sleep_for(std::chrono::milliseconds(25));
    QueryByTokensRequest qt;
    qt.model_spec = "zmq-m";
    qt.token_ids = tokens;
    qt.candidates = {{"zmq-gpu-0", "inc-1"}};
    if (eng.query_by_tokens(qt).candidates[0].hbm_prefix_tokens == 128U) {
      restart_applied = true;
      break;
    }
  }
  EXPECT_TRUE(restart_applied);

  // Verify EngineStats and list_zmq_subscriptions both report exact restart & zero false gap!
  auto subs = eng.list_zmq_subscriptions();
  EXPECT_EQ(subs.size(), 1U);
  EXPECT_TRUE(subs[0].connected);
  EXPECT_EQ(subs[0].publisher_id, std::string("pub-v2"));
  EXPECT_EQ(subs[0].publisher_restarts, 1U);
  EXPECT_EQ(subs[0].seq_gaps, 2U);
  EXPECT_TRUE(subs[0].all_cleared >= 1U);

  const auto est = eng.stats();
  EXPECT_EQ(est.zmq_subscriptions, 1U);
  EXPECT_EQ(est.zmq_publisher_restarts, 1U);
  EXPECT_EQ(est.zmq_seq_gaps, 2U);

  EXPECT_TRUE(eng.remove_zmq_subscription(endpoint));
  zmq_close(pub);
  zmq_ctx_term(pub_ctx);
#endif
}

void test_http_api_3tier_and_sessions_end_to_end() {
  IndexEngine::Config cfg;
  cfg.enable_background_gc = false;
  IndexEngine eng(cfg);

  HttpServerConfig hcfg;
  hcfg.host = "127.0.0.1";
  hcfg.port = 0;
  hcfg.threads = 4;
  IndexHttpServer srv(eng, hcfg);
  const int port = srv.bind();
  EXPECT_TRUE(port > 0);
  std::thread srv_thread([&]() { srv.listen_after_bind(); });

  httplib::Client cli("127.0.0.1", port);
  cli.set_connection_timeout(5);
  cli.set_read_timeout(5);

  // /healthz exposes service_boot_id & zmq_enabled.
  auto health = cli.Get("/healthz");
  EXPECT_TRUE(health && health->status == 200);
  const auto hj = json::parse(health->body);
  EXPECT_EQ(hj["status"].get<std::string>(), std::string("ok"));
  EXPECT_EQ(hj["service_boot_id"].get<std::string>(), eng.service_boot_id());

  // Register 2 instances + model spec.
  EXPECT_EQ(cli.Post("/instances/register",
                     R"({"instance_name":"inst-a","incarnation":"inc-1"})",
                     "application/json")->status, 200);
  EXPECT_EQ(cli.Post("/instances/register",
                     R"({"instance_name":"inst-b","incarnation":"inc-1"})",
                     "application/json")->status, 200);
  EXPECT_EQ(cli.Post("/models/register",
                     R"({"model_spec":"qwen-128","block_size":128,"hash_seed":"vllm-none-hash"})",
                     "application/json")->status, 200);

  std::vector<int64_t> tokens(256);
  for (int i = 0; i < 256; ++i) tokens[static_cast<size_t>(i)] = i;
  const auto chain = VllmChainHasher::hash_chain(tokens, 128, "vllm-none-hash");

  // DRAM on inst-b ([0,1]), HBM on inst-a ([0]), speculative on inst-a ([1]).
  EXPECT_EQ(cli.Post("/batch_mark_ready",
                     json{{"model_spec", "qwen-128"},
                          {"instance_name", "inst-b"},
                          {"incarnation", "inc-1"},
                          {"digests", {chain[0].to_hex(), chain[1].to_hex()}}}
                         .dump(),
                     "application/json")->status, 200);
  EXPECT_EQ(cli.Post("/hbm/events",
                     json{{"model_spec", "qwen-128"},
                          {"instance_name", "inst-a"},
                          {"incarnation", "inc-1"},
                          {"stored", {chain[0].to_hex()}}}
                         .dump(),
                     "application/json")->status, 200);
  EXPECT_EQ(cli.Post("/hbm/speculative",
                     json{{"model_spec", "qwen-128"},
                          {"instance_name", "inst-a"},
                          {"incarnation", "inc-1"},
                          {"digests", {chain[1].to_hex()}},
                          {"ttl_sec", 3}}
                         .dump(),
                     "application/json")->status, 200);

  // Decoupled InstanceLoadTable boundary: /instances/telemetry MUST NOT exist in Conductor (404).
  auto r_tel_gone = cli.Post("/instances/telemetry", R"({"instance_name":"inst-a"})",
                             "application/json");
  EXPECT_TRUE(r_tel_gone && r_tel_gone->status == 404);

  // Upsert session + verify /blocks/ref_counts (and zero_ref fields are gone!).
  auto r_up = cli.Post("/sessions/upsert",
                       json{{"session_id", "s-1"},
                            {"model_spec", "qwen-128"},
                            {"last_instance_name", "inst-a"},
                            {"state", 1},
                            {"eta_ms", 100},
                            {"reuse_prob", 0.9},
                            {"prefix_hashes", {chain[0].to_hex(), chain[1].to_hex()}}}
                           .dump(),
                       "application/json");
  EXPECT_TRUE(r_up && r_up->status == 200);
  const auto upj = json::parse(r_up->body);
  EXPECT_TRUE(!upj.contains("zero_ref_hashes"));
  EXPECT_EQ(upj["prefix_len"].get<size_t>(), 2U);

  auto r_rc = cli.Post("/blocks/ref_counts",
                       json{{"model_spec", "qwen-128"},
                            {"digests", {chain[0].to_hex(), chain[1].to_hex()}}}
                           .dump(),
                       "application/json");
  EXPECT_TRUE(r_rc && r_rc->status == 200);
  EXPECT_EQ(json::parse(r_rc->body)["ref_counts"][0].get<uint32_t>(), 1U);

  // Joint /query with session + hotness + fetch_segments (no telemetry field in Conductor).
  auto r_q = cli.Post("/query",
                      json{{"decision_id", "dec-1"},
                           {"model_spec", "qwen-128"},
                           {"session_id", "s-1"},
                           {"include_fetch_segments", true},
                           {"include_hotness", true},
                           {"candidates",
                            {{{"instance_name", "inst-a"}, {"incarnation", "inc-1"}},
                             {{"instance_name", "inst-b"}, {"incarnation", "inc-1"}}}},
                           {"token_ids", tokens}}
                          .dump(),
                      "application/json");
  EXPECT_TRUE(r_q && r_q->status == 200);
  const auto qj = json::parse(r_q->body);
  EXPECT_EQ(qj["service_boot_id"].get<std::string>(), eng.service_boot_id());
  EXPECT_EQ(qj["pool_prefix_tokens"].get<uint64_t>(), 256U);
  EXPECT_EQ(qj["candidates"][0]["hbm_prefix_tokens"].get<uint64_t>(), 128U);
  EXPECT_EQ(qj["candidates"][0]["speculative_hbm_prefix_tokens"].get<uint64_t>(), 256U);
  EXPECT_EQ(qj["candidates"][0]["local_dram_prefix_tokens"].get<uint64_t>(), 0U);
  EXPECT_EQ(qj["candidates"][0]["fillable_prefix_tokens"].get<uint64_t>(), 256U);
  EXPECT_EQ(qj["candidates"][0]["fetch_segments"].size(), 1U);
  EXPECT_EQ(qj["candidates"][0]["fetch_segments"][0]["source"].get<std::string>(),
            std::string("remote_dram"));
  EXPECT_EQ(qj["candidates"][1]["fetch_segments"].size(), 1U);
  EXPECT_EQ(qj["candidates"][1]["fetch_segments"][0]["source"].get<std::string>(),
            std::string("local_dram"));
  EXPECT_TRUE(!qj["candidates"][0].contains("telemetry"));
  EXPECT_TRUE(qj.contains("session"));
  EXPECT_TRUE(qj["session"]["found"].get<bool>());
  EXPECT_TRUE(qj.contains("prefix_hotness"));
  EXPECT_TRUE(qj["prefix_hotness"]["max_score"].get<uint32_t>() >= 1U);
  EXPECT_EQ(qj["prefix_hotness"]["hottest_block_pool_replicas"].get<uint32_t>(), 1U);

  // /hbm/subscriptions GET returns valid JSON.
  auto r_subs = cli.Get("/hbm/subscriptions");
  EXPECT_TRUE(r_subs && r_subs->status == 200);

  // /stats has clean schema (no zero_ref_*, no telemetry_instances, has hbm_*, zmq_*, boot_id, hotness).
  auto r_st = cli.Get("/stats");
  EXPECT_TRUE(r_st && r_st->status == 200);
  const auto stj = json::parse(r_st->body);
  EXPECT_TRUE(!stj.contains("zero_ref_queue_size"));
  EXPECT_TRUE(!stj.contains("telemetry_instances"));
  EXPECT_EQ(stj["service_boot_id"].get<std::string>(), eng.service_boot_id());
  EXPECT_EQ(stj["hbm_total_chunks"].get<uint64_t>(), 2U);
  EXPECT_TRUE(stj.contains("hbm_gc_shrunk_overflows"));
  EXPECT_TRUE(stj.contains("zmq_subscriptions"));
  EXPECT_TRUE(stj.contains("zmq_msgs_received"));
  EXPECT_TRUE(stj.contains("zmq_blocks_stored"));
  EXPECT_TRUE(stj.contains("zmq_blocks_removed"));
  EXPECT_TRUE(stj.contains("zmq_all_cleared"));
  EXPECT_TRUE(stj.contains("zmq_seq_gaps"));
  EXPECT_TRUE(stj.contains("zmq_publisher_restarts"));
  EXPECT_TRUE(stj.contains("zmq_decode_errors"));

  // /batch_remove_pool without clear_media preserves surviving 3FS media bit over HTTP!
  EXPECT_EQ(cli.Post("/batch_mark_ready",
                     json{{"model_spec", "qwen-128"},
                          {"instance_name", "inst-b"},
                          {"incarnation", "inc-1"},
                          {"media", static_cast<uint32_t>(kMediaDisk)},
                          {"digests", {chain[0].to_hex()}}}
                         .dump(),
                     "application/json")->status, 200);
  EXPECT_EQ(cli.Post("/batch_remove_pool",
                     json{{"model_spec", "qwen-128"},
                          {"digests", {chain[0].to_hex()}}}
                         .dump(),
                     "application/json")->status, 200);
  auto r_q_after_rm = cli.Post("/query_by_hash",
                               json{{"model_spec", "qwen-128"},
                                    {"include_fetch_segments", true},
                                    {"candidates",
                                     {{{"instance_name", "inst-b"}, {"incarnation", "inc-1"}}}},
                                    {"seq_hashes", {chain[0].to_hex()}}}
                                   .dump(),
                               "application/json");
  EXPECT_TRUE(r_q_after_rm && r_q_after_rm->status == 200);
  const auto qrmj = json::parse(r_q_after_rm->body);
  EXPECT_EQ(qrmj["pool_prefix_tokens"].get<uint64_t>(), 0U);
  EXPECT_EQ(qrmj["candidates"][0]["fillable_prefix_tokens"].get<uint64_t>(), 128U);
  EXPECT_EQ(qrmj["candidates"][0]["fetch_segments"][0]["source"].get<std::string>(),
            std::string("3fs"));

  // /sessions/drain_zero_ref must no longer exist (404).
  auto r_gone = cli.Post("/sessions/drain_zero_ref", R"({})", "application/json");
  EXPECT_TRUE(r_gone && r_gone->status == 404);

  // /sessions/delete cleans up refs with no zero_ref_hashes field.
  auto r_del = cli.Post("/sessions/delete", R"({"session_id":"s-1"})", "application/json");
  EXPECT_TRUE(r_del && r_del->status == 200);
  EXPECT_TRUE(!json::parse(r_del->body).contains("zero_ref_hashes"));
  EXPECT_EQ(eng.stats().referenced_blocks, 0U);

  // Validation 400 checks.
  EXPECT_EQ(cli.Post("/hbm/events", R"({"model_spec":"qwen-128"})", "application/json")->status,
            400);
  EXPECT_EQ(cli.Post("/sessions/upsert",
                     R"({"session_id":"bad-s","reuse_prob":1.5})",
                     "application/json")->status,
            400);

  srv.stop();
  srv_thread.join();
}

void test_concurrent_stress_3tier_tsan() {
  IndexEngine::Config cfg;
  cfg.enable_background_gc = true;
  cfg.gc_interval_ms = 5;
  cfg.gc_batch_size = 64;
  cfg.model_defaults.num_shards = 32;
  cfg.model_defaults.max_chunks = 2048;
  cfg.model_defaults.max_hbm_chunks = 2048;
  cfg.sessions.num_shards = 16;
  cfg.block_refs.num_shards = 16;
  cfg.hotness.size_bytes = 65536;
  cfg.hotness.halflife_sec = 1;
  IndexEngine eng(cfg);

  constexpr int kNumInst = 10;
  for (int i = 0; i < kNumInst; ++i) {
    eng.register_instance(prefixed_id("node-", i), "inc-0");
  }

  std::vector<Digest32> keys(256);
  for (size_t i = 0; i < keys.size(); ++i) keys[i] = make_digest(10000 + i);

  std::atomic<bool> stop{false};
  std::atomic<uint64_t> reads_ok{0};
  std::atomic<uint64_t> invariant_violations{0};

  std::vector<std::thread> ths;
  // 4 reader threads querying all 3 tiers + session + hotness.
  for (int t = 0; t < 4; ++t) {
    ths.emplace_back([&, t]() {
      QueryByHashRequest req;
      req.model_spec = "stress";
      req.include_fetch_segments = (t % 2 == 0);
      req.include_hotness = true;
      req.seq_hashes.assign(keys.begin(), keys.begin() + 32);
      for (int i = 0; i < 8; ++i) req.candidates.push_back({prefixed_id("node-", i), ""});
      uint64_t iter = 0;
      while (!stop.load(std::memory_order_relaxed)) {
        req.session_id = prefixed_id("s-", (iter + static_cast<uint64_t>(t)) % 16);
        auto r = eng.query_by_hash(req);
        for (const auto& c : r.candidates) {
          if (c.hbm_prefix_tokens > c.speculative_hbm_prefix_tokens ||
              c.hbm_prefix_tokens > c.fillable_prefix_tokens ||
              c.local_dram_prefix_tokens > c.fillable_prefix_tokens) {
            invariant_violations.fetch_add(1, std::memory_order_relaxed);
          }
        }
        reads_ok.fetch_add(1, std::memory_order_relaxed);
        ++iter;
      }
    });
  }

  // 2 Mooncake DRAM/Pool writer threads.
  for (int w = 0; w < 2; ++w) {
    ths.emplace_back([&, w]() {
      uint64_t iter = 0;
      while (!stop.load(std::memory_order_relaxed)) {
        const size_t base = (iter * 8 + static_cast<size_t>(w) * 64) % (keys.size() - 8);
        std::vector<Digest32> batch(keys.begin() + static_cast<ptrdiff_t>(base),
                                    keys.begin() + static_cast<ptrdiff_t>(base + 8));
        const std::string name = prefixed_id("node-", (iter + static_cast<uint64_t>(w)) % kNumInst);
        eng.batch_mark_ready("stress", name, "", 0, batch);
        if (iter % 7 == 0) eng.batch_remove_pool("stress", batch, 0, 0, kMediaNone);
        ++iter;
      }
    });
  }

  // 2 HBM + Speculative + Session writer threads.
  for (int h = 0; h < 2; ++h) {
    ths.emplace_back([&, h]() {
      uint64_t iter = 0;
      while (!stop.load(std::memory_order_relaxed)) {
        const size_t base = (iter * 8 + static_cast<size_t>(h) * 32) % (keys.size() - 8);
        std::vector<Digest32> batch(keys.begin() + static_cast<ptrdiff_t>(base),
                                    keys.begin() + static_cast<ptrdiff_t>(base + 8));
        const std::string name = prefixed_id("node-", (iter + static_cast<uint64_t>(h)) % kNumInst);
        HbmEventsInput ev;
        ev.model_spec = "stress";
        ev.instance_name = name;
        ev.stored = batch;
        ev.all_cleared = (iter % 23 == 0);
        eng.apply_hbm_events(ev);
        if (iter % 3 == 0) {
          eng.apply_hbm_speculative("stress", name, "", batch, 2, false);
        }
        SessionTable::UpsertInput sin;
        sin.session_id = prefixed_id("s-", (iter + static_cast<uint64_t>(h)) % 16);
        sin.model_spec = "stress";
        sin.last_instance_name = name;
        sin.merge_prefix = (iter % 2 == 0);
        sin.prefix_hashes = batch;
        eng.upsert_session(std::move(sin));
        if (iter % 11 == 0) eng.delete_session(prefixed_id("s-", iter % 16));
        ++iter;
      }
    });
  }

  // 1 lifecycle churn thread (restarts + flap reconnect).
  ths.emplace_back([&]() {
    int gen = 1;
    while (!stop.load(std::memory_order_relaxed)) {
      const std::string victim = prefixed_id("node-", gen % kNumInst);
      eng.register_instance(victim, prefixed_id("inc-", gen));
      if (gen % 4 == 0) {
        const std::string flap = prefixed_id("node-", (gen + 1) % kNumInst);
        eng.unregister_instance(flap);
        eng.register_instance(flap, prefixed_id("flap-", gen));
      }
      ++gen;
      std::this_thread::sleep_for(std::chrono::milliseconds(3));
    }
  });

  std::this_thread::sleep_for(std::chrono::milliseconds(400));
  stop.store(true, std::memory_order_release);
  for (auto& th : ths) th.join();

  // Delete all sessions and assert zero ref leak!
  for (int s = 0; s < 16; ++s) (void)eng.delete_session(prefixed_id("s-", s));
  EXPECT_EQ(invariant_violations.load(), 0U);
  EXPECT_TRUE(reads_ok.load() > 100U);
  EXPECT_EQ(eng.stats().active_sessions, 0U);
  EXPECT_EQ(eng.stats().referenced_blocks, 0U);
}

void test_session_block_ref_invariants() {
  IndexEngine::Config cfg;
  cfg.enable_background_gc = false;
  cfg.sessions.num_shards = 4;
  cfg.sessions.max_sessions = 64;
  cfg.block_refs.num_shards = 8;
  IndexEngine eng(cfg);

  const Digest32 b0 = make_digest(9000);
  const Digest32 b1 = make_digest(9001);
  const Digest32 b2 = make_digest(9002);
  const Digest32 b3 = make_digest(9003);

  {
    SessionTable::UpsertInput in;
    in.session_id = "s1";
    in.model_spec = "qwen3";
    in.prefix_hashes = {b0, b1, b1, b2};
    auto r = eng.upsert_session(std::move(in), 100);
    EXPECT_EQ(r.prefix_len, 3U);
  }
  {
    SessionTable::UpsertInput in;
    in.session_id = "s2";
    in.model_spec = "qwen3";
    in.prefix_hashes = {b0, b1, b3};
    eng.upsert_session(std::move(in), 100);
  }
  auto rc = eng.get_block_ref_counts("qwen3", {b0, b1, b2, b3});
  EXPECT_EQ(rc[0], 2U);
  EXPECT_EQ(rc[1], 2U);
  EXPECT_EQ(rc[2], 1U);
  EXPECT_EQ(rc[3], 1U);

  // Compact s1 [b0, b1, b2] -> [b0]: b2 drops to 0, b1 stays 1 (protected by s2!).
  {
    SessionTable::UpsertInput in;
    in.session_id = "s1";
    in.model_spec = "qwen3";
    in.merge_prefix = false;
    in.prefix_hashes = {b0};
    eng.upsert_session(std::move(in), 105);
  }
  rc = eng.get_block_ref_counts("qwen3", {b0, b1, b2, b3});
  EXPECT_EQ(rc[0], 2U);
  EXPECT_EQ(rc[1], 1U);
  EXPECT_EQ(rc[2], 0U);
  EXPECT_EQ(rc[3], 1U);

  // Parallel fork fallback merge_prefix=true adds [b2] without dropping [b0].
  {
    SessionTable::UpsertInput in;
    in.session_id = "s1";
    in.model_spec = "qwen3";
    in.merge_prefix = true;
    in.prefix_hashes = {b2};
    auto r = eng.upsert_session(std::move(in), 106);
    EXPECT_EQ(r.prefix_len, 2U);
  }
  rc = eng.get_block_ref_counts("qwen3", {b0, b1, b2, b3});
  EXPECT_EQ(rc[0], 2U);
  EXPECT_EQ(rc[2], 1U);

  eng.delete_session("s1", 107);
  eng.delete_session("s2", 107);
  EXPECT_EQ(eng.stats().referenced_blocks, 0U);

  // Verify affinity liveness check + ETA/reuse_prob round-trip + TTL-expiry GC ref release!
  eng.register_instance("aff-0", "inc-1");
  {
    SessionTable::UpsertInput in;
    in.session_id = "s-ttl";
    in.model_spec = "qwen3";
    in.last_instance_name = "aff-0";
    in.state = SessionState::kPaused;
    in.eta_ms = 750;
    in.reuse_prob = 0.75f;
    in.ttl_sec = 10;
    in.prefix_hashes = {b0, b3};
    auto r = eng.upsert_session(std::move(in), 200);
    EXPECT_TRUE(r.stored && r.last_instance_live);
  }
  {
    auto sg = eng.get_session("s-ttl", 205);
    EXPECT_TRUE(sg.record.has_value() && sg.last_instance_live);
    EXPECT_EQ(sg.record->eta_ms, 750U);
    EXPECT_EQ(static_cast<uint32_t>(sg.record->state),
              static_cast<uint32_t>(SessionState::kPaused));
  }
  // Unregister aff-0 -> affinity liveness immediately flips false while session & refs survive.
  eng.unregister_instance("aff-0", "inc-1");
  EXPECT_TRUE(!eng.get_session("s-ttl", 206).last_instance_live);
  EXPECT_EQ(eng.get_block_ref_counts("qwen3", {b0, b3})[0], 1U);

  // Advance past TTL=10s and sweep all 4 session shards -> GC evicts s-ttl & releases refs to 0!
  for (int i = 0; i < 8; ++i) eng.run_gc_step(64, 215);
  EXPECT_EQ(eng.stats().active_sessions, 0U);
  EXPECT_EQ(eng.stats().referenced_blocks, 0U);
  EXPECT_EQ(eng.get_block_ref_counts("qwen3", {b0, b3})[0], 0U);
}

}  // namespace

int main() {
  struct Case {
    const char* name;
    void (*fn)();
  };
  const Case cases[] = {
      {"vllm_0300_dual_seed_parity", test_vllm_0300_dual_seed_parity},
      {"row_size_and_inline_overflow_lifecycle", test_row_size_and_inline_overflow_lifecycle},
      {"instance_directory_boot_id_flap_reconnect_and_blacklist",
       test_instance_directory_boot_id_flap_reconnect_and_blacklist},
      {"hbm_table_dual_channel_isolation_and_speculative",
       test_hbm_table_dual_channel_isolation_and_speculative},
      {"hotness_sketch_and_replication_signal", test_hotness_sketch_and_replication_signal},
      {"zmq_protocol_decoder_and_e2e_pub_sub", test_zmq_protocol_decoder_and_e2e_pub_sub},
      {"http_api_3tier_and_sessions_end_to_end", test_http_api_3tier_and_sessions_end_to_end},
      {"session_block_ref_invariants", test_session_block_ref_invariants},
      {"concurrent_stress_3tier_tsan", test_concurrent_stress_3tier_tsan},
  };

  for (const auto& c : cases) {
    const int before = g_failures;
    std::cout << "[RUN ] " << c.name << "\n";
    c.fn();
    if (g_failures == before) {
      std::cout << "[PASS] " << c.name << "\n";
    } else {
      std::cout << "[FAIL] " << c.name << "\n";
    }
  }

  if (g_failures == 0) {
    std::cout << "ALL " << (sizeof(cases) / sizeof(cases[0])) << " TESTS PASSED\n";
    return 0;
  }
  std::cerr << g_failures << " assertion(s) failed\n";
  return 1;
}
