#include <sys/stat.h>
#include <unistd.h>

#include <atomic>
#include <cstdio>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#include "httplib.h"
#include "kvcm_index/chunk_table.h"
#include "kvcm_index/hasher.h"
#include "kvcm_index/http_server.h"
#include "kvcm_index/index_engine.h"
#include "nlohmann/json.hpp"

using namespace kvcm::index;
using json = nlohmann::json;

namespace {

int g_failures = 0;

std::ostream& operator<<(std::ostream& os, BlockRangeState s) {
  return os << to_string(s);
}
std::ostream& operator<<(std::ostream& os, CandidateStatus s) {
  return os << to_string(s);
}
std::ostream& operator<<(std::ostream& os, SessionState s) {
  return os << static_cast<uint32_t>(s);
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
  for (int i = 0; i < 256; ++i) {
    tokens[static_cast<size_t>(i)] = i;
  }

  // Default seed "vllm-none-hash" (PYTHONHASHSEED unset in vLLM 0.30.0)
  auto h_default = VllmChainHasher::hash_chain(tokens, 128, "vllm-none-hash");
  EXPECT_EQ(h_default.size(), 2U);
  EXPECT_EQ(h_default[0].to_hex(),
            std::string("dc7cd136530ed94867f8155cbea35a6fd7f4240f08c7ee68c48edabd824f7b02"));
  EXPECT_EQ(h_default[1].to_hex(),
            std::string("6a2573c87c9a827916abee858d76f6aee9f4bfc09ac6a3c781610cf114ad6770"));

  // Explicit PYTHONHASHSEED="0"
  auto h_zero = VllmChainHasher::hash_chain(tokens, 128, "0");
  EXPECT_EQ(h_zero.size(), 2U);
  EXPECT_EQ(h_zero[0].to_hex(),
            std::string("de8d322384e7d7cf1e07eea83c78b6fe8df4c5e491e8914fe4529824dfc39301"));
  EXPECT_EQ(h_zero[1].to_hex(),
            std::string("e40edb5160060261090cb4f307285ca55c43cd92127b29bb6456e50d5142b678"));

  // Digest32 round-trip hex parsing & validation
  auto parsed = Digest32::from_hex(h_default[0].to_hex());
  EXPECT_TRUE(parsed.has_value());
  EXPECT_TRUE(*parsed == h_default[0]);
  EXPECT_TRUE(!Digest32::from_hex("short").has_value());
  EXPECT_TRUE(!Digest32::from_hex(std::string(64, 'z')).has_value());

  // Edge-case integer encodings (BININT1, BININT2, BININT, LONG1, negative) exact SHA-256 parity
  std::vector<int64_t> edge_toks = {
      0, 255, 256, 65535, 65536, -1, -129, 1000000000,
      2147483648LL, -2147483649LL, 1, 2
  };
  auto h_edge = VllmChainHasher::hash_chain(edge_toks, 12, "vllm-none-hash");
  EXPECT_EQ(h_edge.size(), 1U);
  EXPECT_EQ(h_edge[0].to_hex(),
            std::string("641395b2351c8cfd7bc66bccd93f7c74b1d2799a1ea7d81995a59884b21c6315"));

  // Long hash_seed parity across SHORT_BINUNICODE (<256), framed BINUNICODE (256..65535),
  // and unframed BINUNICODE (>=65536) against CPython pickle protocol 5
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

  // >64 KiB block payload exercising Pickle5Framer::maybe_flush_frame() exact parity
  std::vector<int64_t> big_toks(16000);
  for (size_t i = 0; i < big_toks.size(); ++i) big_toks[i] = 100000 + static_cast<int64_t>(i);
  auto h_big = VllmChainHasher::hash_chain(big_toks, 16000, "vllm-none-hash");
  EXPECT_EQ(h_big.size(), 1U);
  EXPECT_EQ(h_big[0].to_hex(),
            std::string("4c6b71e649920b98227c0baf5c08b18b71bd9580e0962e8bb3cd3c205dc840db"));

  std::vector<int64_t> big_toks_misaligned;
  big_toks_misaligned.reserve(16001);
  big_toks_misaligned.push_back(1);
  big_toks_misaligned.insert(big_toks_misaligned.end(), big_toks.begin(), big_toks.end());
  auto h_big2 = VllmChainHasher::hash_chain(big_toks_misaligned, 16001, "vllm-none-hash");
  EXPECT_EQ(h_big2.size(), 1U);
  EXPECT_EQ(h_big2[0].to_hex(),
            std::string("ab41eff989cdc658f5581d8df9c46bededad3d84574dcb69cf1d8ca9cb3c70a0"));

  // Cross-thread move safety of VllmChainHasher (uses current thread's TLS EVP_MD_CTX)
  VllmChainHasher movable_hasher("vllm-none-hash");
  Digest32 moved_b0;
  std::thread move_th([h = std::move(movable_hasher), &tokens, &moved_b0]() mutable {
    moved_b0 = h.next_block(tokens.data(), 128);
  });
  move_th.join();
  EXPECT_EQ(moved_b0.to_hex(), h_default[0].to_hex());

  // Small tuple sizes 1, 2, 3 produce valid hashes
  EXPECT_EQ(VllmChainHasher::hash_chain({42}, 1).size(), 1U);
  EXPECT_EQ(VllmChainHasher::hash_chain({1, 2}, 2).size(), 1U);
  EXPECT_EQ(VllmChainHasher::hash_chain({1, 2, 3}, 3).size(), 1U);
}

void test_row_size_and_inline_overflow_lifecycle() {
  EXPECT_EQ(sizeof(ChunkRow), 32U);
  EXPECT_EQ(sizeof(std::pair<Digest32, ChunkRow>), 64U);

  IndexEngine::Config cfg;
  cfg.enable_background_gc = false;
  IndexEngine eng(cfg);

  std::vector<uint32_t> ids;
  for (int i = 0; i < 10; ++i) {
    auto r = eng.register_instance(prefixed_id("inst-", i), "inc-1");
    ids.push_back(r.inst_id);
  }

  const Digest32 d = make_digest(1001);
  // 1..4 replicas remain strictly inline (zero overflow).
  for (int i = 0; i < 4; ++i) {
    eng.batch_mark_ready("lay-1", prefixed_id("inst-", i), "inc-1", 0, {d});
    auto st = eng.stats();
    EXPECT_EQ(st.total_chunks, 1U);
    EXPECT_EQ(st.inline_chunks, 1U);
    EXPECT_EQ(st.overflow_chunks, 0U);
  }

  // 5th..10th live replica promotes to overflow.
  for (int i = 4; i < 10; ++i) {
    eng.batch_mark_ready("lay-1", prefixed_id("inst-", i), "inc-1", 0, {d});
    auto st = eng.stats();
    EXPECT_EQ(st.total_chunks, 1U);
    EXPECT_EQ(st.inline_chunks, 0U);
    EXPECT_EQ(st.overflow_chunks, 1U);
  }

  // All 10 candidates should hit locally.
  QueryByHashRequest q;
  q.model_spec = "lay-1";
  q.seq_hashes = {d};
  for (int i = 0; i < 10; ++i) {
    q.candidates.push_back({prefixed_id("inst-", i), "inc-1"});
  }
  auto qr = eng.query_by_hash(q);
  EXPECT_EQ(qr.pool_prefix_tokens, 128U);
  for (int i = 0; i < 10; ++i) {
    EXPECT_EQ(qr.candidates[static_cast<size_t>(i)].local_prefix_tokens, 128U);
    EXPECT_TRUE(qr.candidates[static_cast<size_t>(i)].ranges.empty());
  }

  // Invalidate 6 instances -> drops from 10 to 4 -> auto-shrinks back to Inline!
  for (int i = 0; i < 6; ++i) {
    eng.batch_invalidate_instance("lay-1", prefixed_id("inst-", i), "inc-1", 0, {d});
  }
  auto st_after = eng.stats();
  EXPECT_EQ(st_after.total_chunks, 1U);
  EXPECT_EQ(st_after.inline_chunks, 1U);
  EXPECT_EQ(st_after.overflow_chunks, 0U);

  // Remaining 4 (inst-6..9) still hit locally; invalidated 0..5 see "remote" (pool_state preserved!).
  auto qr2 = eng.query_by_hash(q);
  EXPECT_EQ(qr2.pool_prefix_tokens, 128U);
  for (int i = 0; i < 6; ++i) {
    EXPECT_EQ(qr2.candidates[static_cast<size_t>(i)].local_prefix_tokens, 0U);
    EXPECT_EQ(qr2.candidates[static_cast<size_t>(i)].fillable_prefix_tokens, 128U);
    EXPECT_EQ(qr2.candidates[static_cast<size_t>(i)].ranges.size(), 1U);
    EXPECT_EQ(qr2.candidates[static_cast<size_t>(i)].ranges[0].state, BlockRangeState::kRemote);
  }
  for (int i = 6; i < 10; ++i) {
    EXPECT_EQ(qr2.candidates[static_cast<size_t>(i)].local_prefix_tokens, 128U);
    EXPECT_TRUE(qr2.candidates[static_cast<size_t>(i)].ranges.empty());
  }

  // Direct RAII ChunkRow move-construct, move-assign, and overflow->inline shrinkback.
  const auto snap_ptr = eng.directory().snapshot();
  const auto& snap = *snap_ptr;
  ChunkRow r_src;
  r_src.set_pool_state(PoolState::kPresent);
  r_src.media = kMediaDisk;
  int delta = 0;
  for (int i = 0; i < 7; ++i) {
    r_src.add_instance(ids[static_cast<size_t>(i)], snap, delta);
  }
  EXPECT_TRUE(r_src.is_overflow());
  EXPECT_EQ(r_src.instance_count(), 7U);

  ChunkRow r_moved(std::move(r_src));
  EXPECT_TRUE(r_moved.is_overflow());
  EXPECT_TRUE(!r_src.is_overflow());
  EXPECT_EQ(r_moved.instance_count(), 7U);
  EXPECT_TRUE(r_moved.get_pool_state() == PoolState::kPresent);
  EXPECT_EQ(r_moved.media, static_cast<uint8_t>(kMediaDisk));

  ChunkRow r_target;
  for (int i = 0; i < 6; ++i) {
    r_target.add_instance(ids[static_cast<size_t>(i)], snap, delta);
  }
  EXPECT_TRUE(r_target.is_overflow());
  r_target = std::move(r_moved);
  EXPECT_TRUE(r_target.is_overflow());
  EXPECT_TRUE(!r_moved.is_overflow());
  EXPECT_EQ(r_target.instance_count(), 7U);
  for (int i = 0; i < 3; ++i) {
    EXPECT_TRUE(r_target.remove_instance(ids[static_cast<size_t>(i)], delta));
  }
  EXPECT_EQ(delta, -1);
  EXPECT_TRUE(!r_target.is_overflow());
  EXPECT_EQ(r_target.instance_count(), 4U);
  for (int i = 3; i < 7; ++i) {
    EXPECT_TRUE(r_target.contains_inst(ids[static_cast<size_t>(i)]));
  }

  // Overflow add_instance shrinkback on both found=true and found=false branches.
  ChunkRow r_shrink_found;
  ChunkRow r_shrink_new;
  for (int i = 0; i < 6; ++i) {
    r_shrink_found.add_instance(ids[static_cast<size_t>(i)], snap, delta);
    r_shrink_new.add_instance(ids[static_cast<size_t>(i)], snap, delta);
  }
  EXPECT_TRUE(r_shrink_found.is_overflow());
  EXPECT_TRUE(r_shrink_new.is_overflow());
  // Unregister 3 of 6 -> 3 live left in overflow
  for (int i = 0; i < 3; ++i) eng.unregister_instance(prefixed_id("inst-", i), "inc-1");
  const auto snap2 = eng.directory().snapshot();
  // Branch 1: re-add already-present live inst-3 -> shrinks from 3 to inline
  r_shrink_found.add_instance(ids[3], *snap2, delta);
  EXPECT_EQ(delta, -1);
  EXPECT_TRUE(!r_shrink_found.is_overflow());
  EXPECT_EQ(r_shrink_found.instance_count(), 3U);
  // Branch 2: add new live inst-9 (3 + 1 == 4) -> shrinks to inline
  r_shrink_new.add_instance(ids[9], *snap2, delta);
  EXPECT_EQ(delta, -1);
  EXPECT_TRUE(!r_shrink_new.is_overflow());
  EXPECT_EQ(r_shrink_new.instance_count(), 4U);
  EXPECT_TRUE(r_shrink_new.contains_inst(ids[9]));
  // Dead inst_id passed to add_instance is ignored cleanly
  r_shrink_new.add_instance(ids[0], *snap2, delta);
  EXPECT_TRUE(!r_shrink_new.contains_inst(ids[0]));
}

void test_inline_dead_slot_overwrite() {
  IndexEngine::Config cfg;
  cfg.enable_background_gc = false;
  IndexEngine eng(cfg);

  for (int i = 0; i < 5; ++i) {
    eng.register_instance(prefixed_id("n-", i), "v1");
  }
  const Digest32 d = make_digest(2002);
  for (int i = 0; i < 4; ++i) {
    eng.batch_mark_ready("lay", prefixed_id("n-", i), "v1", 0, {d});
  }
  EXPECT_EQ(eng.stats().overflow_chunks, 0U);

  // Unregister n-1; then n-4 marks ready -> must overwrite dead slot and stay Inline!
  eng.unregister_instance("n-1", "v1");
  eng.batch_mark_ready("lay", "n-4", "v1", 0, {d});
  auto st = eng.stats();
  EXPECT_EQ(st.inline_chunks, 1U);
  EXPECT_EQ(st.overflow_chunks, 0U);
}

void test_instance_directory_cow_aba_and_persistence() {
  const std::filesystem::path tmp_dir =
      std::filesystem::temp_directory_path() /
      (prefixed_id("kvcm_test_hw_", ::getpid()));
  std::filesystem::create_directories(tmp_dir);
  const std::string hw_path = (tmp_dir / "hw_mark.txt").string();
  std::remove(hw_path.c_str());

  uint32_t last_id = 0;
  {
    IndexEngine::Config cfg;
    cfg.enable_background_gc = false;
    cfg.directory.high_water_path = hw_path;
    cfg.directory.tombstone_ttl_sec = 300;
    IndexEngine eng(cfg);

    auto r1 = eng.register_instance("pod-a", "inc-1");
    EXPECT_EQ(r1.inst_id, 1U);
    EXPECT_TRUE(!r1.reused_existing);

    // Idempotent re-register with same incarnation
    auto r1_dup = eng.register_instance("pod-a", "inc-1");
    EXPECT_EQ(r1_dup.inst_id, 1U);
    EXPECT_TRUE(r1_dup.reused_existing);

    const Digest32 d = make_digest(3003);
    eng.batch_mark_ready("lay", "pod-a", "inc-1", 0, {d});

    // In-place restart: same name, new incarnation -> new inst_id=2, old id=1 tombstoned!
    auto r2 = eng.register_instance("pod-a", "inc-2");
    EXPECT_EQ(r2.inst_id, 2U);
    EXPECT_EQ(r2.replaced_inst_id, 1U);
    last_id = r2.inst_id;

    // Stale unregister from inc-1 MUST NOT remove inc-2!
    auto u_stale = eng.unregister_instance("pod-a", "inc-1");
    EXPECT_TRUE(!u_stale.unregistered);
    EXPECT_EQ(eng.stats().live_instances, 1U);

    // Late stale re-register with tombstoned (pod-a, inc-1) MUST be rejected!
    bool stale_reg_rejected = false;
    try {
      eng.register_instance("pod-a", "inc-1");
    } catch (const std::invalid_argument&) {
      stale_reg_rejected = true;
    }
    EXPECT_TRUE(stale_reg_rejected);
    EXPECT_EQ(eng.directory().snapshot()->by_name.at("pod-a").incarnation, std::string("inc-2"));
    EXPECT_EQ(eng.stats().tombstones, 1U);

    // Lagging READY using old inst_id=1 or old incarnation MUST be rejected!
    auto mr_stale_id = eng.batch_mark_ready("lay", "", "", r1.inst_id, {make_digest(3004)});
    EXPECT_EQ(mr_stale_id.applied, 0U);
    EXPECT_EQ(mr_stale_id.skipped_dead, 1U);

    auto mr_stale_inc = eng.batch_mark_ready("lay", "pod-a", "inc-1", 0, {make_digest(3005)});
    EXPECT_EQ(mr_stale_inc.applied, 0U);
    EXPECT_EQ(mr_stale_inc.skipped_dead, 1U);

    // Query for pod-a (inc-2) MUST NOT see old inc-1's local hit (ABA immune!)
    QueryByHashRequest q;
    q.model_spec = "lay";
    q.seq_hashes = {d};
    q.candidates = {{"pod-a", "inc-2"}, {"pod-a", "inc-1"}};
    auto qr = eng.query_by_hash(q);
    EXPECT_EQ(qr.pool_prefix_tokens, 128U);
    EXPECT_EQ(qr.candidates[0].status, CandidateStatus::kOk);
    EXPECT_EQ(qr.candidates[0].local_prefix_tokens, 0U);       // NOT local on new incarnation!
    EXPECT_EQ(qr.candidates[0].fillable_prefix_tokens, 128U);  // still fillable from pool!
    EXPECT_EQ(qr.candidates[1].status, CandidateStatus::kIncarnationMismatch);
    EXPECT_EQ(qr.candidates[1].local_prefix_tokens, 0U);
  }

  // Restart service with same high_water_path -> next_inst_id must continue > last_id!
  {
    IndexEngine::Config cfg;
    cfg.enable_background_gc = false;
    cfg.directory.high_water_path = hw_path;
    IndexEngine eng2(cfg);
    auto r3 = eng2.register_instance("pod-a", "inc-3");
    EXPECT_TRUE(r3.inst_id > last_id);
    EXPECT_EQ(r3.inst_id, 3U);
  }

  // Corrupt or unreadable high-water file MUST throw rather than silently resetting to 1.
  const char* bad_contents[] = {
      "next_inst_id=corrupt\n",
      "next_inst_id=123abc\n",
      "manager_epoch=2\n",
      "garbage_line_without_eq\n",
  };
  for (const char* bad : bad_contents) {
    {
      std::ofstream out(hw_path, std::ios::binary | std::ios::trunc);
      out << bad;
    }
    bool threw = false;
    try {
      InstanceDirectory::Config dcfg;
      dcfg.high_water_path = hw_path;
      InstanceDirectory bad_dir(dcfg);
    } catch (const std::runtime_error&) {
      threw = true;
    }
    EXPECT_TRUE(threw);
  }

  // Permission-denied high-water file (when running non-root) must also throw.
  if (::geteuid() != 0) {
    {
      std::ofstream out(hw_path, std::ios::binary | std::ios::trunc);
      out << "next_inst_id=5\nmanager_epoch=1\n";
    }
    ::chmod(hw_path.c_str(), 0);
    bool threw = false;
    try {
      InstanceDirectory::Config dcfg;
      dcfg.high_water_path = hw_path;
      InstanceDirectory bad_dir(dcfg);
    } catch (const std::runtime_error&) {
      threw = true;
    }
    ::chmod(hw_path.c_str(), 0600);
    EXPECT_TRUE(threw);
  }

  // tombstone_ttl_sec == 0 disables tombstone retention (zero memory growth).
  {
    InstanceDirectory::Config dcfg;
    dcfg.tombstone_ttl_sec = 0;
    InstanceDirectory no_tomb_dir(dcfg);
    no_tomb_dir.register_instance("ephem", "v1");
    no_tomb_dir.register_instance("ephem", "v2");
    no_tomb_dir.unregister_instance("ephem", "v2");
    EXPECT_EQ(no_tomb_dir.snapshot()->tombstones.size(), 0U);
  }

  std::filesystem::remove_all(tmp_dir);
}

void test_model_spec_isolation_and_query_semantics() {
  IndexEngine::Config cfg;
  cfg.enable_background_gc = false;
  IndexEngine eng(cfg);

  eng.register_model_spec(
      ModelSpecConfig{"qwen3-b128", "qwen3", "bf16", 128, "vllm-none-hash", 16, 0});
  eng.register_model_spec(
      ModelSpecConfig{"llama3-b128", "llama3", "bf16", 128, "0", 16, 0});

  eng.register_instance("A", "g1");
  eng.register_instance("B", "g1");

  // 5 blocks:
  // b0: local on A & B (present)
  // b1: local on B only (present) -> remote for A
  // b2: local on A only (present) -> remote for B
  // b3: pool Absent, media = disk | nof -> media_only
  // b4: pool Absent, media = 0 -> missing
  // b5: never inserted -> unknown
  std::vector<Digest32> d(6);
  for (int i = 0; i < 6; ++i) d[static_cast<size_t>(i)] = make_digest(4000 + i);

  eng.batch_mark_ready("qwen3-b128", "A", "g1", 0, {d[0], d[2]});
  eng.batch_mark_ready("qwen3-b128", "B", "g1", 0, {d[0], d[1]});
  eng.batch_apply_pool_status("qwen3-b128", {
      PoolStatusItem{d[3], PoolState::kAbsent,
                     static_cast<uint8_t>(kMediaDisk | kMediaNof), std::nullopt},
      PoolStatusItem{d[4], PoolState::kAbsent, kMediaNone, std::nullopt},
  });

  // Full range query on qwen3-b128
  QueryByHashRequest q;
  q.decision_id = "dec-42";
  q.model_spec = "qwen3-b128";
  q.include_ranges = true;
  q.seq_hashes = d;
  q.candidates = {{"A", "g1"}, {"B", "g1"}, {"C-missing", "g1"}};

  auto qr = eng.query_by_hash(q);
  EXPECT_EQ(qr.pool_prefix_tokens, 384U);  // b0, b1, b2
  // Candidate A: b0 local, b1 remote, b2 local -> local=128, fillable=384
  EXPECT_EQ(qr.candidates[0].local_prefix_tokens, 128U);
  EXPECT_EQ(qr.candidates[0].fillable_prefix_tokens, 384U);
  EXPECT_EQ(qr.candidates[0].ranges.size(), 4U);
  EXPECT_EQ(qr.candidates[0].ranges[0].start, 1U);
  EXPECT_EQ(qr.candidates[0].ranges[0].end, 2U);
  EXPECT_EQ(qr.candidates[0].ranges[0].state, BlockRangeState::kRemote);
  EXPECT_EQ(qr.candidates[0].ranges[1].start, 3U);
  EXPECT_EQ(qr.candidates[0].ranges[1].end, 4U);
  EXPECT_EQ(qr.candidates[0].ranges[1].state, BlockRangeState::kMediaOnly);
  EXPECT_EQ(qr.candidates[0].ranges[1].media, static_cast<uint8_t>(kMediaDisk | kMediaNof));
  EXPECT_EQ(qr.candidates[0].ranges[2].start, 4U);
  EXPECT_EQ(qr.candidates[0].ranges[2].end, 5U);
  EXPECT_EQ(qr.candidates[0].ranges[2].state, BlockRangeState::kMissing);
  EXPECT_EQ(qr.candidates[0].ranges[3].start, 5U);
  EXPECT_EQ(qr.candidates[0].ranges[3].end, 6U);
  EXPECT_EQ(qr.candidates[0].ranges[3].state, BlockRangeState::kUnknown);

  // Candidate B: b0, b1 local -> local=256, fillable=384
  EXPECT_EQ(qr.candidates[1].local_prefix_tokens, 256U);
  EXPECT_EQ(qr.candidates[1].fillable_prefix_tokens, 384U);
  EXPECT_EQ(qr.candidates[1].ranges[0].start, 2U);
  EXPECT_EQ(qr.candidates[1].ranges[0].end, 3U);
  EXPECT_EQ(qr.candidates[1].ranges[0].state, BlockRangeState::kRemote);

  // Candidate C: not_found -> merged single unknown range [0, 6)
  EXPECT_EQ(qr.candidates[2].status, CandidateStatus::kNotFound);
  EXPECT_EQ(qr.candidates[2].ranges.size(), 1U);
  EXPECT_EQ(qr.candidates[2].ranges[0].start, 0U);
  EXPECT_EQ(qr.candidates[2].ranges[0].end, 6U);
  EXPECT_EQ(qr.candidates[2].ranges[0].state, BlockRangeState::kUnknown);

  // Length-only mode returns empty ranges and identical prefix lengths
  q.include_ranges = false;
  auto qr_len = eng.query_by_hash(q);
  EXPECT_EQ(qr_len.pool_prefix_tokens, 384U);
  EXPECT_EQ(qr_len.candidates[0].local_prefix_tokens, 128U);
  EXPECT_EQ(qr_len.candidates[0].fillable_prefix_tokens, 384U);
  EXPECT_TRUE(qr_len.candidates[0].ranges.empty());

  // Layout isolation: llama3-b128 has zero hits for the same digests
  q.model_spec = "llama3-b128";
  auto qr_iso = eng.query_by_hash(q);
  EXPECT_EQ(qr_iso.pool_prefix_tokens, 0U);
}

void test_pool_remove_and_pool_status() {
  IndexEngine::Config cfg;
  cfg.enable_background_gc = false;
  IndexEngine eng(cfg);

  for (int i = 0; i < 6; ++i) {
    eng.register_instance(prefixed_id("w-", i), "g1");
  }
  const Digest32 d = make_digest(5005);
  for (int i = 0; i < 6; ++i) {
    eng.batch_mark_ready("lay", prefixed_id("w-", i), "g1", 0, {d});
  }
  EXPECT_EQ(eng.stats().overflow_chunks, 1U);

  // Global pool remove clears pool_state=Absent and releases overflow storage.
  auto rm = eng.batch_remove_pool("lay", {d});
  EXPECT_EQ(rm.removed, 1U);
  EXPECT_EQ(eng.stats().overflow_chunks, 0U);

  // Admin pool status update marks secondary media availability.
  auto aps = eng.batch_apply_pool_status("lay", {
      PoolStatusItem{d, PoolState::kAbsent, kMediaDisk, std::nullopt}
  });
  EXPECT_EQ(aps.applied, 1U);

  QueryByHashRequest q;
  q.model_spec = "lay";
  q.seq_hashes = {d};
  q.candidates = {{"w-0", "g1"}};
  auto qr = eng.query_by_hash(q);
  EXPECT_EQ(qr.pool_prefix_tokens, 0U);
  EXPECT_EQ(qr.candidates[0].ranges.size(), 1U);
  EXPECT_EQ(qr.candidates[0].ranges[0].state, BlockRangeState::kMediaOnly);
  EXPECT_EQ(qr.candidates[0].ranges[0].media, static_cast<uint8_t>(kMediaDisk));
}

void test_ttl_clock_eviction_and_gc() {
  IndexEngine::Config cfg;
  cfg.enable_background_gc = false;
  IndexEngine eng(cfg);

  // 4 shards, max 16 chunks (4 per shard) to test per-shard Clock eviction.
  eng.register_model_spec(ModelSpecConfig{"cap-ms", "m", "", 128, "vllm-none-hash", 4, 16});
  for (int i = 0; i < 6; ++i) {
    eng.register_instance(prefixed_id("c-", i), "g1");
  }

  std::vector<Digest32> keys;
  for (int i = 0; i < 80; ++i) keys.push_back(make_digest(6000 + i));
  eng.batch_mark_ready("cap-ms", "c-0", "g1", 0, keys, kMediaNone, 0, nullptr, 100);
  auto st_cap = eng.stats();
  EXPECT_TRUE(st_cap.total_chunks <= 16U);
  EXPECT_TRUE(st_cap.clock_evictions >= 64U);

  // Test TTL + overflow shrinkback via background shard GC on a clean layout.
  eng.register_model_spec(ModelSpecConfig{"gc-ms", "m", "", 128, "vllm-none-hash", 4, 0});
  const Digest32 d_hot = make_digest(7001);
  const Digest32 d_exp = make_digest(7002);
  for (int i = 0; i < 6; ++i) {
    eng.batch_mark_ready("gc-ms", prefixed_id("c-", i), "g1", 0, {d_hot},
                         kMediaNone, 0, nullptr, 100);
  }
  eng.batch_mark_ready("gc-ms", "c-0", "g1", 0, {d_exp}, kMediaNone, 10, nullptr, 100);
  EXPECT_EQ(eng.find_model_spec("gc-ms")->stats().overflow_chunks, 1U);

  // Query at t=115: d_exp expired -> treated as unknown!
  QueryByHashRequest q_exp;
  q_exp.model_spec = "gc-ms";
  q_exp.seq_hashes = {d_exp};
  q_exp.candidates = {{"c-0", "g1"}};
  EXPECT_EQ(eng.query_by_hash(q_exp, 115).pool_prefix_tokens, 0U);

  // Unregister 4 of 6 instances -> d_hot has 2 live instances left (should shrink <=4 in GC).
  for (int i = 0; i < 4; ++i) {
    eng.unregister_instance(prefixed_id("c-", i), "g1");
  }

  // Sweep all shards of both layouts at t=115.
  for (int step = 0; step < 16; ++step) {
    eng.run_gc_step(64, 115);
  }
  auto gc_st = eng.find_model_spec("gc-ms")->stats();
  EXPECT_EQ(gc_st.total_chunks, 1U);       // d_exp evicted, d_hot kept
  EXPECT_EQ(gc_st.inline_chunks, 1U);      // d_hot shrunk back to inline!
  EXPECT_EQ(gc_st.overflow_chunks, 0U);
  EXPECT_TRUE(gc_st.gc_pruned_inst_refs >= 4U);
  EXPECT_EQ(gc_st.gc_shrunk_overflows, 1U);
  EXPECT_EQ(gc_st.gc_evicted_rows, 1U);
}

void test_http_api_end_to_end() {
  IndexEngine::Config eng_cfg;
  eng_cfg.enable_background_gc = false;
  IndexEngine eng(eng_cfg);

  HttpServerConfig http_cfg;
  http_cfg.host = "127.0.0.1";
  http_cfg.port = 0;  // ephemeral port
  http_cfg.threads = 4;
  IndexHttpServer srv(eng, http_cfg);
  const int port = srv.bind();
  EXPECT_TRUE(port > 0);

  std::thread srv_thread([&]() { srv.listen_after_bind(); });
  // Give server loop a brief moment to enter accept.
  httplib::Client cli("127.0.0.1", port);
  cli.set_connection_timeout(5);
  cli.set_read_timeout(5);

  auto health = cli.Get("/healthz");
  EXPECT_TRUE(health && health->status == 200);
  EXPECT_EQ(json::parse(health->body)["status"], "ok");

  // Register 2 instances
  auto reg_a = cli.Post("/instances/register",
                        R"({"instance_name":"inst-a","incarnation":"inc-1"})",
                        "application/json");
  EXPECT_TRUE(reg_a && reg_a->status == 200);
  const uint32_t id_a = json::parse(reg_a->body)["inst_id"].get<uint32_t>();
  EXPECT_EQ(id_a, 1U);

  auto reg_b = cli.Post("/instances/register",
                        R"({"instance_name":"inst-b","incarnation":"inc-1"})",
                        "application/json");
  EXPECT_TRUE(reg_b && reg_b->status == 200);

  // Register layout with default vllm-none-hash seed, block_size=128
  auto reg_l = cli.Post("/models/register",
                        R"({"model_spec":"qwen-128","block_size":128,"hash_seed":"vllm-none-hash"})",
                        "application/json");
  EXPECT_TRUE(reg_l && reg_l->status == 200);

  // Compute vLLM 0.30.0 digests for range(256) and mark block 0 ready on inst-a, block 0+1 on inst-b
  std::vector<int64_t> tokens(256);
  for (int i = 0; i < 256; ++i) tokens[static_cast<size_t>(i)] = i;
  const auto chain = VllmChainHasher::hash_chain(tokens, 128, "vllm-none-hash");

  json mark_a = {
      {"model_spec", "qwen-128"},
      {"instance_name", "inst-a"},
      {"incarnation", "inc-1"},
      {"digests", {chain[0].to_hex()}},
  };
  auto ra = cli.Post("/batch_mark_ready", mark_a.dump(), "application/json");
  EXPECT_TRUE(ra && ra->status == 200);
  EXPECT_EQ(json::parse(ra->body)["applied"].get<size_t>(), 1U);

  json mark_b = {
      {"model_spec", "qwen-128"},
      {"instance_name", "inst-b"},
      {"incarnation", "inc-1"},
      {"digests", {chain[0].to_hex(), chain[1].to_hex()}},
  };
  auto rb = cli.Post("/batch_mark_ready", mark_b.dump(), "application/json");
  EXPECT_TRUE(rb && rb->status == 200);
  EXPECT_EQ(json::parse(rb->body)["applied"].get<size_t>(), 2U);

  // POST /query (token_ids)
  json q_tok = {
      {"decision_id", "d1"},
      {"model_spec", "qwen-128"},
      {"candidates", {
          {{"instance_name", "inst-a"}, {"incarnation", "inc-1"}},
          {{"instance_name", "inst-b"}, {"incarnation", "inc-1"}},
      }},
      {"include_ranges", true},
      {"token_ids", tokens},
  };
  auto q_res = cli.Post("/query", q_tok.dump(), "application/json");
  EXPECT_TRUE(q_res && q_res->status == 200);
  const auto qj = json::parse(q_res->body);
  EXPECT_TRUE(!qj.contains("slice_count"));
  EXPECT_EQ(qj["pool_prefix_tokens"].get<uint64_t>(), 256U);
  EXPECT_EQ(qj["candidates"][0]["local_prefix_tokens"].get<uint64_t>(), 128U);
  EXPECT_EQ(qj["candidates"][0]["fillable_prefix_tokens"].get<uint64_t>(), 256U);
  EXPECT_EQ(qj["candidates"][0]["ranges"].size(), 1U);
  EXPECT_EQ(qj["candidates"][0]["ranges"][0]["state"].get<std::string>(), "remote");
  EXPECT_EQ(qj["candidates"][1]["local_prefix_tokens"].get<uint64_t>(), 256U);
  EXPECT_TRUE(qj["candidates"][1]["ranges"].empty());

  // POST /query_by_hash (length-only mode)
  json q_hash = {
      {"decision_id", "d2"},
      {"model_spec", "qwen-128"},
      {"candidates", {{{"instance_name", "inst-a"}, {"incarnation", "inc-1"}}}},
      {"include_ranges", false},
      {"seq_hashes", {chain[0].to_hex(), chain[1].to_hex()}},
  };
  auto qh_res = cli.Post("/query_by_hash", q_hash.dump(), "application/json");
  EXPECT_TRUE(qh_res && qh_res->status == 200);
  const auto qhj = json::parse(qh_res->body);
  EXPECT_EQ(qhj["pool_prefix_tokens"].get<uint64_t>(), 256U);
  EXPECT_TRUE(qhj["candidates"][0]["ranges"].empty());

  // POST /batch_invalidate_instance
  json inv = {
      {"model_spec", "qwen-128"},
      {"instance_name", "inst-b"},
      {"incarnation", "inc-1"},
      {"digests", {chain[1].to_hex()}},
  };
  auto inv_res = cli.Post("/batch_invalidate_instance", inv.dump(), "application/json");
  EXPECT_TRUE(inv_res && inv_res->status == 200);
  EXPECT_EQ(json::parse(inv_res->body)["updated"].get<size_t>(), 1U);

  // POST /batch_remove_pool
  json rm = {{"model_spec", "qwen-128"}, {"digests", {chain[0].to_hex()}}};
  auto rm_res = cli.Post("/batch_remove_pool", rm.dump(), "application/json");
  EXPECT_TRUE(rm_res && rm_res->status == 200);
  EXPECT_EQ(json::parse(rm_res->body)["removed"].get<size_t>(), 1U);

  // POST /batch_apply_pool_status
  json aps = {
      {"model_spec", "qwen-128"},
      {"items", {{
          {"digest", chain[0].to_hex()},
          {"pool_state", "absent"},
          {"media", static_cast<int>(kMediaLocalDisk)},
      }}},
  };
  auto aps_res = cli.Post("/batch_apply_pool_status", aps.dump(), "application/json");
  EXPECT_TRUE(aps_res && aps_res->status == 200);
  EXPECT_EQ(json::parse(aps_res->body)["applied"].get<size_t>(), 1U);

  // GET /stats
  auto st_res = cli.Get("/stats");
  EXPECT_TRUE(st_res && st_res->status == 200);
  const auto stj = json::parse(st_res->body);
  EXPECT_EQ(stj["total_chunks"].get<uint64_t>(), 2U);
  EXPECT_EQ(stj["live_instances"].get<uint64_t>(), 2U);
  EXPECT_TRUE(stj["rss_bytes"].get<uint64_t>() > 0U);

  // Unregister & bad request check
  auto unreg = cli.Post("/instances/unregister",
                        R"({"instance_name":"inst-a","incarnation":"inc-1"})",
                        "application/json");
  EXPECT_TRUE(unreg && unreg->status == 200);
  EXPECT_TRUE(json::parse(unreg->body)["unregistered"].get<bool>());

  auto bad = cli.Post("/query_by_hash", R"({"model_spec":"qwen-128","seq_hashes":["bad"]})",
                      "application/json");
  EXPECT_TRUE(bad && bad->status == 400);

  // Strict string type validation for `incarnation` (and `generation`) across all endpoints
  const char* bad_inc_values[] = {"1", "true", "[\"inc-1\"]", "{\"v\":1}"};
  for (const char* bad_val : bad_inc_values) {
    const std::string reg_bad =
        std::string(R"({"instance_name":"inst-bad","incarnation":)") + bad_val + "}";
    auto r1 = cli.Post("/instances/register", reg_bad, "application/json");
    EXPECT_TRUE(r1 && r1->status == 400);
    EXPECT_TRUE(json::parse(r1->body)["error"].get<std::string>().find("incarnation") !=
                std::string::npos);

    const std::string unreg_bad =
        std::string(R"({"instance_name":"inst-b","incarnation":)") + bad_val + "}";
    auto r2 = cli.Post("/instances/unregister", unreg_bad, "application/json");
    EXPECT_TRUE(r2 && r2->status == 400);

    const std::string ready_bad =
        std::string(R"({"model_spec":"qwen-128","instance_name":"inst-b","incarnation":)") +
        bad_val + R"(,"digests":[")" + chain[0].to_hex() + R"("]})";
    auto r3 = cli.Post("/batch_mark_ready", ready_bad, "application/json");
    EXPECT_TRUE(r3 && r3->status == 400);

    const std::string inv_bad =
        std::string(R"({"model_spec":"qwen-128","instance_name":"inst-b","incarnation":)") +
        bad_val + R"(,"digests":[")" + chain[0].to_hex() + R"("]})";
    auto r4 = cli.Post("/batch_invalidate_instance", inv_bad, "application/json");
    EXPECT_TRUE(r4 && r4->status == 400);

    const std::string qh_bad =
        std::string(R"({"model_spec":"qwen-128","candidates":[{"instance_name":"inst-b","incarnation":)") +
        bad_val + R"(}],"seq_hashes":[")" + chain[0].to_hex() + R"("]})";
    auto r5 = cli.Post("/query_by_hash", qh_bad, "application/json");
    EXPECT_TRUE(r5 && r5->status == 400);

    const std::string qt_bad =
        std::string(R"({"model_spec":"qwen-128","candidates":[{"instance_name":"inst-b","incarnation":)") +
        bad_val + R"(}],"token_ids":[0,1,2]})";
    auto r6 = cli.Post("/query", qt_bad, "application/json");
    EXPECT_TRUE(r6 && r6->status == 400);
  }

  // Non-string `generation` alias and empty/null `incarnation` on /instances/register return 400
  auto bad_gen = cli.Post("/instances/register",
                          R"({"instance_name":"inst-gen","generation":42})",
                          "application/json");
  EXPECT_TRUE(bad_gen && bad_gen->status == 400);

  auto null_inc = cli.Post("/instances/register",
                           R"({"instance_name":"inst-null","incarnation":null})",
                           "application/json");
  EXPECT_TRUE(null_inc && null_inc->status == 400);

  auto empty_inc = cli.Post("/instances/register",
                            R"({"instance_name":"inst-empty"})",
                            "application/json");
  EXPECT_TRUE(empty_inc && empty_inc->status == 400);

  // Strict unsigned/range validation rejects negative ttl_sec, out-of-range media,
  // negative max_chunks, oversized/non-pow2 num_shards, and malformed JSON with 400.
  auto neg_ttl = cli.Post(
      "/batch_mark_ready",
      R"({"model_spec":"qwen-128","instance_name":"inst-b","incarnation":"inc-1","digests":[")" +
          chain[0].to_hex() + R"("],"ttl_sec":-1})",
      "application/json");
  EXPECT_TRUE(neg_ttl && neg_ttl->status == 400);

  auto bad_media = cli.Post(
      "/batch_mark_ready",
      R"({"model_spec":"qwen-128","instance_name":"inst-b","incarnation":"inc-1","digests":[")" +
          chain[0].to_hex() + R"("],"media":256})",
      "application/json");
  EXPECT_TRUE(bad_media && bad_media->status == 400);

  auto neg_max_chunks = cli.Post(
      "/models/register",
      R"({"model_spec":"bad-mc","max_chunks":-1})",
      "application/json");
  EXPECT_TRUE(neg_max_chunks && neg_max_chunks->status == 400);

  auto huge_shards = cli.Post(
      "/models/register",
      R"({"model_spec":"bad-sh","num_shards":1073741824})",
      "application/json");
  EXPECT_TRUE(huge_shards && huge_shards->status == 400);

  auto non_pow2_shards = cli.Post(
      "/models/register",
      R"({"model_spec":"bad-sh3","num_shards":3})",
      "application/json");
  EXPECT_TRUE(non_pow2_shards && non_pow2_shards->status == 400);

  auto bad_json = cli.Post("/query_by_hash", "{not json", "application/json");
  EXPECT_TRUE(bad_json && bad_json->status == 400);

  // Server-side I/O failure during high-water persistence returns HTTP 500 (not 400).
  {
    IndexEngine::Config io_cfg;
    io_cfg.enable_background_gc = false;
    io_cfg.directory.high_water_path = "/nonexistent_kvcm_dir_12345/hw.txt";
    IndexEngine io_eng(io_cfg);
    HttpServerConfig io_http;
    io_http.host = "127.0.0.1";
    io_http.port = 0;
    io_http.threads = 2;
    IndexHttpServer io_srv(io_eng, io_http);
    const int io_port = io_srv.bind();
    EXPECT_TRUE(io_port > 0);
    std::thread io_th([&]() { io_srv.listen_after_bind(); });
    httplib::Client io_cli("127.0.0.1", io_port);
    auto r500 = io_cli.Post("/instances/register",
                            R"({"instance_name":"w0","incarnation":"inc-1"})",
                            "application/json");
    EXPECT_TRUE(r500 && r500->status == 500);
    io_srv.stop();
    io_th.join();
  }

  srv.stop();
  srv_thread.join();
}

void test_tls_snapshot_isolation_and_refresh() {
  // 1) Two simultaneously live directories alternating on the same thread never bleed state.
  InstanceDirectory dir1;
  InstanceDirectory dir2;
  EXPECT_TRUE(dir1.dir_id() != dir2.dir_id());

  auto r1 = dir1.register_instance("alpha", "inc-a");
  auto r2 = dir2.register_instance("beta", "inc-b");
  EXPECT_EQ(r1.inst_id, 1U);
  EXPECT_EQ(r2.inst_id, 1U);

  uint64_t ep1 = 0;
  uint64_t ep2 = 0;
  dir1.with_snapshot(
      [&](const InstanceDirectory::Snapshot& s1) {
        EXPECT_TRUE(s1.is_live(1U));
        EXPECT_TRUE(s1.by_name.contains("alpha"));
        EXPECT_TRUE(!s1.by_name.contains("beta"));
      },
      &ep1);
  dir2.with_snapshot(
      [&](const InstanceDirectory::Snapshot& s2) {
        EXPECT_TRUE(s2.is_live(1U));
        EXPECT_TRUE(s2.by_name.contains("beta"));
        EXPECT_TRUE(!s2.by_name.contains("alpha"));
      },
      &ep2);

  // 2) Mutations immediately bump epoch_ and refresh TLS snapshot cache.
  dir1.unregister_instance("alpha", "inc-a");
  EXPECT_TRUE(dir1.epoch() > ep1);
  dir1.with_snapshot([&](const InstanceDirectory::Snapshot& s1_after) {
    EXPECT_TRUE(!s1_after.is_live(1U));
    EXPECT_TRUE(!s1_after.by_name.contains("alpha"));
    EXPECT_EQ(s1_after.tombstones.size(), 1U);
  });

  // 3) Address-reuse ABA guard: destroying a directory and constructing a new one
  //    at the exact same memory address must never serve the old TLS cached snapshot.
  alignas(InstanceDirectory) unsigned char storage[sizeof(InstanceDirectory)];
  auto* dir_a = new (storage) InstanceDirectory();
  auto ra = dir_a->register_instance("ephemeral", "v1");
  EXPECT_EQ(ra.inst_id, 1U);
  EXPECT_TRUE(dir_a->with_snapshot([](const auto& s) { return s.is_live(1U); }));
  const uint64_t old_dir_id = dir_a->dir_id();
  dir_a->~InstanceDirectory();

  auto* dir_b = new (storage) InstanceDirectory();
  EXPECT_TRUE(dir_b->dir_id() != old_dir_id);
  dir_b->with_snapshot([&](const InstanceDirectory::Snapshot& sb) {
    EXPECT_TRUE(!sb.is_live(1U));
    EXPECT_TRUE(sb.by_name.empty());
  });
  dir_b->~InstanceDirectory();

  // 4) Multi-threaded concurrent registration/unregistration & thread exit (TSan + LSan).
  InstanceDirectory shared_dir;
  shared_dir.register_instance("node-0", "g0");
  std::atomic<bool> stop{false};
  std::atomic<uint64_t> reads{0};
  std::vector<std::thread> readers;
  for (int t = 0; t < 4; ++t) {
    readers.emplace_back([&]() {
      while (!stop.load(std::memory_order_relaxed)) {
        shared_dir.with_snapshot([&](const auto& s) { (void)s.is_live(1U); });
        reads.fetch_add(1, std::memory_order_relaxed);
      }
    });
  }
  for (int g = 1; g <= 50; ++g) {
    shared_dir.register_instance("node-0", prefixed_id("g", g));
    std::this_thread::sleep_for(std::chrono::milliseconds(1));
  }
  stop.store(true, std::memory_order_release);
  for (auto& th : readers) th.join();
  EXPECT_TRUE(reads.load() > 0U);
  EXPECT_EQ(shared_dir.snapshot()->by_name.at("node-0").incarnation, std::string("g50"));
}

void test_openssl_sha256_multithread_parity() {
  std::vector<int64_t> tokens(256);
  for (int i = 0; i < 256; ++i) {
    tokens[static_cast<size_t>(i)] = i;
  }
  const std::string kExpectedDefault0 =
      "dc7cd136530ed94867f8155cbea35a6fd7f4240f08c7ee68c48edabd824f7b02";
  const std::string kExpectedDefault1 =
      "6a2573c87c9a827916abee858d76f6aee9f4bfc09ac6a3c781610cf114ad6770";
  const std::string kExpectedZero0 =
      "de8d322384e7d7cf1e07eea83c78b6fe8df4c5e491e8914fe4529824dfc39301";
  const std::string kExpectedZero1 =
      "e40edb5160060261090cb4f307285ca55c43cd92127b29bb6456e50d5142b678";

  std::atomic<uint64_t> mismatches{0};
  std::vector<std::thread> workers;
  for (int t = 0; t < 8; ++t) {
    workers.emplace_back([&]() {
      for (int iter = 0; iter < 100; ++iter) {
        auto h1 = VllmChainHasher::hash_chain(tokens, 128, "vllm-none-hash");
        auto h2 = VllmChainHasher::hash_chain(tokens, 128, "0");
        if (h1.size() != 2 || h2.size() != 2 ||
            h1[0].to_hex() != kExpectedDefault0 ||
            h1[1].to_hex() != kExpectedDefault1 ||
            h2[0].to_hex() != kExpectedZero0 ||
            h2[1].to_hex() != kExpectedZero1) {
          mismatches.fetch_add(1, std::memory_order_relaxed);
        }
      }
    });
  }
  for (auto& th : workers) th.join();
  EXPECT_EQ(mismatches.load(), 0U);
}

void test_concurrent_stress_tsan() {
  IndexEngine::Config cfg;
  cfg.enable_background_gc = true;
  cfg.gc_interval_ms = 5;
  cfg.gc_batch_size = 64;
  cfg.model_defaults.num_shards = 32;
  cfg.model_defaults.max_chunks = 2048;
  IndexEngine eng(cfg);

  constexpr int kNumInst = 12;
  for (int i = 0; i < kNumInst; ++i) {
    eng.register_instance(prefixed_id("node-", i), "inc-0");
  }

  std::vector<Digest32> pool_keys(512);
  for (size_t i = 0; i < pool_keys.size(); ++i) {
    pool_keys[i] = make_digest(10000 + i);
  }

  std::atomic<bool> stop{false};
  std::atomic<uint64_t> reads_ok{0};
  std::atomic<uint64_t> invariant_violations{0};

  // 4 reader threads
  std::vector<std::thread> threads;
  for (int t = 0; t < 4; ++t) {
    threads.emplace_back([&, t]() {
      QueryByHashRequest req;
      req.model_spec = "stress";
      req.include_ranges = (t % 2 == 0);
      req.seq_hashes.assign(pool_keys.begin(), pool_keys.begin() + 32);
      for (int i = 0; i < 8; ++i) {
        req.candidates.push_back({prefixed_id("node-", i), ""});
      }
      while (!stop.load(std::memory_order_relaxed)) {
        auto r = eng.query_by_hash(req);
        for (const auto& c : r.candidates) {
          if (c.local_prefix_tokens > c.fillable_prefix_tokens ||
              c.fillable_prefix_tokens > r.pool_prefix_tokens) {
            invariant_violations.fetch_add(1, std::memory_order_relaxed);
          }
        }
        reads_ok.fetch_add(1, std::memory_order_relaxed);
      }
    });
  }

  // 2 writer threads (mark_ready, invalidate, remove_pool)
  for (int w = 0; w < 2; ++w) {
    threads.emplace_back([&, w]() {
      uint64_t iter = 0;
      while (!stop.load(std::memory_order_relaxed)) {
        const size_t base = (iter * 16 + static_cast<size_t>(w) * 128) % (pool_keys.size() - 16);
        std::vector<Digest32> batch(pool_keys.begin() + static_cast<ptrdiff_t>(base),
                                    pool_keys.begin() + static_cast<ptrdiff_t>(base + 16));
        const int idx = static_cast<int>((iter + static_cast<uint64_t>(w)) % kNumInst);
        eng.batch_mark_ready("stress", prefixed_id("node-", idx), "", 0, batch);
        if (iter % 5 == 0) {
          eng.batch_invalidate_instance("stress", prefixed_id("node-", idx), "", 0, batch);
        }
        if (iter % 11 == 0) {
          eng.batch_remove_pool("stress", batch);
        }
        ++iter;
      }
    });
  }

  // 1 lifecycle churn thread (unregister + in-place restart ABA)
  threads.emplace_back([&]() {
    int gen = 1;
    while (!stop.load(std::memory_order_relaxed)) {
      const int victim = gen % kNumInst;
      eng.register_instance(prefixed_id("node-", victim), prefixed_id("inc-", gen));
      if (gen % 3 == 0) {
        eng.unregister_instance(prefixed_id("node-", (victim + 1) % kNumInst));
        eng.register_instance(prefixed_id("node-", (victim + 1) % kNumInst),
                              prefixed_id("inc-", gen));
      }
      ++gen;
      std::this_thread::sleep_for(std::chrono::milliseconds(2));
    }
  });

  std::this_thread::sleep_for(std::chrono::milliseconds(400));
  stop.store(true, std::memory_order_release);
  for (auto& th : threads) {
    th.join();
  }
  EXPECT_EQ(invariant_violations.load(), 0U);
  EXPECT_TRUE(reads_ok.load() > 100U);
}

void test_p0_p1_regressions() {
  IndexEngine::Config cfg;
  cfg.enable_background_gc = false;
  IndexEngine eng(cfg);

  // P1-6: register_model_spec with empty hash_seed is idempotent; conflicting config throws.
  auto t1 = eng.register_model_spec(ModelSpecConfig{"norm-ms", "m", "bf16", 128, "", 4, 0});
  auto t2 = eng.register_model_spec(ModelSpecConfig{"norm-ms", "m", "bf16", 128, "", 4, 0});
  EXPECT_TRUE(t1.get() == t2.get());
  EXPECT_EQ(t1->config().hash_seed, std::string("vllm-none-hash"));
  bool conflict_threw = false;
  try {
    eng.register_model_spec(ModelSpecConfig{"norm-ms", "m", "bf16", 64, "", 4, 0});
  } catch (const std::invalid_argument&) {
    conflict_threw = true;
  }
  EXPECT_TRUE(conflict_threw);
  bool dtype_conflict_threw = false;
  try {
    eng.register_model_spec(ModelSpecConfig{"norm-ms", "m", "fp8", 128, "", 4, 0});
  } catch (const std::invalid_argument&) {
    dtype_conflict_threw = true;
  }
  EXPECT_TRUE(dtype_conflict_threw);

  for (int i = 0; i < 6; ++i) eng.register_instance(prefixed_id("w-", i), "g1");

  // P0-2: Unexpired negative-cache row (batch_remove_pool with ttl_sec > 0) must survive GC
  // and return `missing` before expiry, then get evicted to `unknown` after expiry.
  const Digest32 d_neg = make_digest(9001);
  eng.batch_mark_ready("norm-ms", "w-0", "g1", 0, {d_neg}, kMediaNone, 0, nullptr, 100);
  eng.batch_remove_pool("norm-ms", {d_neg}, 60, 100);  // deadline_sec = 160
  for (int step = 0; step < 8; ++step) eng.run_gc_step(64, 120);
  QueryByHashRequest q_neg;
  q_neg.model_spec = "norm-ms";
  q_neg.seq_hashes = {d_neg};
  q_neg.candidates = {{"w-0", "g1"}};
  auto qr_before_exp = eng.query_by_hash(q_neg, 120);
  EXPECT_EQ(qr_before_exp.candidates[0].ranges.size(), 1U);
  EXPECT_EQ(qr_before_exp.candidates[0].ranges[0].state, BlockRangeState::kMissing);

  for (int step = 0; step < 8; ++step) eng.run_gc_step(64, 165);
  auto qr_after_exp = eng.query_by_hash(q_neg, 165);
  EXPECT_EQ(qr_after_exp.candidates[0].ranges.size(), 1U);
  EXPECT_EQ(qr_after_exp.candidates[0].ranges[0].state, BlockRangeState::kUnknown);

  // P0-3: batch_apply_pool_status on an expired row resets deadline_sec and clears stale instances.
  const Digest32 d_exp1 = make_digest(9002);
  const Digest32 d_exp2 = make_digest(9003);
  eng.batch_mark_ready("norm-ms", "w-0", "g1", 0, {d_exp1, d_exp2}, kMediaNone, 10, nullptr, 100);
  // At t=120 both rows are expired (deadline=110) and not yet swept by GC.
  eng.batch_apply_pool_status(
      "norm-ms",
      {
          PoolStatusItem{d_exp1, PoolState::kAbsent, kMediaDisk, std::nullopt},
          PoolStatusItem{d_exp2, PoolState::kPresent, kMediaNone, 50U},
      },
      120);
  QueryByHashRequest q_p03;
  q_p03.model_spec = "norm-ms";
  q_p03.seq_hashes = {d_exp1, d_exp2};
  q_p03.candidates = {{"w-0", "g1"}};
  auto qr_p03 = eng.query_by_hash(q_p03, 120);
  EXPECT_EQ(qr_p03.candidates[0].ranges.size(), 2U);
  // d_exp1 must be media_only (not silently expired/unknown)
  EXPECT_EQ(qr_p03.candidates[0].ranges[0].state, BlockRangeState::kMediaOnly);
  EXPECT_EQ(qr_p03.candidates[0].ranges[0].media, static_cast<uint8_t>(kMediaDisk));
  // d_exp2 must be remote (stale w-0 local instance from expired row must NOT resurrect!)
  EXPECT_EQ(qr_p03.candidates[0].ranges[1].state, BlockRangeState::kRemote);

  // Clock eviction of overflow rows keeps overflow_chunks accounting exact.
  eng.register_model_spec(ModelSpecConfig{"ovf-cap", "m", "", 128, "vllm-none-hash", 1, 2});
  std::vector<Digest32> ovf_keys = {make_digest(9100), make_digest(9101),
                                    make_digest(9102), make_digest(9103)};
  for (const auto& k : ovf_keys) {
    for (int i = 0; i < 6; ++i) {
      eng.batch_mark_ready("ovf-cap", prefixed_id("w-", i), "g1", 0, {k}, kMediaNone, 0,
                           nullptr, 200);
    }
  }
  auto ovf_st = eng.find_model_spec("ovf-cap")->stats();
  EXPECT_EQ(ovf_st.total_chunks, 2U);
  EXPECT_EQ(ovf_st.overflow_chunks, 2U);
  EXPECT_EQ(ovf_st.inline_chunks, 0U);
  // Now insert 4 inline-only rows to evict the 2 overflow rows via Clock.
  for (int i = 0; i < 4; ++i) {
    eng.batch_mark_ready("ovf-cap", "w-0", "g1", 0, {make_digest(9200 + i)}, kMediaNone, 0,
                         nullptr, 200);
  }
  auto ovf_st2 = eng.find_model_spec("ovf-cap")->stats();
  EXPECT_EQ(ovf_st2.total_chunks, 2U);
  EXPECT_EQ(ovf_st2.overflow_chunks, 0U);
  EXPECT_EQ(ovf_st2.inline_chunks, 2U);

  // Wide inst_id span (> 1,048,576) falls back cleanly from bitset to live_set.
  const std::filesystem::path wide_dir_path =
      std::filesystem::temp_directory_path() /
      (prefixed_id("kvcm_test_wide_", ::getpid()));
  std::filesystem::create_directories(wide_dir_path);
  const std::string wide_hw = (wide_dir_path / "hw.txt").string();
  {
    std::ofstream out(wide_hw, std::ios::binary | std::ios::trunc);
    out << "next_inst_id=2000000\nmanager_epoch=1\n";
  }
  InstanceDirectory::Config dcfg;
  dcfg.high_water_path = wide_hw;
  InstanceDirectory wide_dir(dcfg);
  auto r_high = wide_dir.register_instance("high-node", "h1");
  EXPECT_EQ(r_high.inst_id, 2000000U);
  EXPECT_TRUE(wide_dir.snapshot()->is_live(2000000U));
  EXPECT_TRUE(!wide_dir.snapshot()->is_live(1U));
  InstanceDirectory::Snapshot sparse_snap;
  sparse_snap.min_live_id = 1;
  sparse_snap.max_live_id = 2000000;
  sparse_snap.use_bitset = false;
  sparse_snap.live_set = {1U, 2000000U};
  EXPECT_TRUE(sparse_snap.is_live(1U));
  EXPECT_TRUE(sparse_snap.is_live(2000000U));
  EXPECT_TRUE(!sparse_snap.is_live(100U));
  EXPECT_TRUE(!sparse_snap.is_live(0U));
  std::filesystem::remove_all(wide_dir_path);
}

void test_session_table_and_http_api() {
  // 1) Pure SessionTable unit checks: CRUD, ttl=0 no-leak, TTL expiry + GC, capacity cap.
  {
    IndexEngine::Config cfg;
    cfg.enable_background_gc = false;
    cfg.sessions.num_shards = 4;
    cfg.sessions.max_sessions = 16;  // 4 per shard
    cfg.sessions.default_ttl_sec = 60;
    IndexEngine eng(cfg);

    auto r_a = eng.register_instance("sess-inst-a", "inc-1");
    EXPECT_EQ(r_a.inst_id, 1U);

    const Digest32 d0 = make_digest(8001);
    const Digest32 d1 = make_digest(8002);

    // Upsert resolves last_inst_id and stores D8 active lifecycle signals.
    SessionTable::UpsertInput in;
    in.session_id = "s-1";
    in.model_spec = "qwen-128";
    in.last_instance_name = "sess-inst-a";
    in.state = SessionState::kActive;
    in.eta_ms = 120;
    in.reuse_prob = 0.85f;
    in.prefix_hashes = {d0, d1};
    auto ur = eng.upsert_session(std::move(in), 1000);
    EXPECT_TRUE(ur.stored);
    EXPECT_TRUE(ur.created);
    EXPECT_TRUE(!ur.expired_immediately);
    EXPECT_EQ(ur.last_inst_id, 1U);
    EXPECT_TRUE(ur.last_instance_live);
    EXPECT_EQ(ur.expires_at_sec, 1060U);

    auto gr = eng.get_session("s-1", 1010);
    EXPECT_TRUE(gr.record.has_value());
    EXPECT_TRUE(gr.last_instance_live);
    EXPECT_EQ(gr.record->state, SessionState::kActive);
    EXPECT_EQ(gr.record->eta_ms, 120U);
    EXPECT_TRUE(gr.record->reuse_prob > 0.84f && gr.record->reuse_prob < 0.86f);
    EXPECT_EQ(gr.record->prefix_hashes.size(), 2U);

    // In-place restart flips last_instance_live to false without ABA confusion.
    eng.register_instance("sess-inst-a", "inc-2");
    auto gr_after_restart = eng.get_session("s-1", 1015);
    EXPECT_TRUE(gr_after_restart.record.has_value());
    EXPECT_TRUE(!gr_after_restart.last_instance_live);

    // Explicit ttl_sec=0 expires immediately and removes existing session (zero leak).
    SessionTable::UpsertInput zero_ttl;
    zero_ttl.session_id = "s-1";
    zero_ttl.ttl_sec = 0U;
    auto ur0 = eng.upsert_session(std::move(zero_ttl), 1020);
    EXPECT_TRUE(!ur0.stored);
    EXPECT_TRUE(ur0.expired_immediately);
    EXPECT_EQ(ur0.zero_ref_hashes.size(), 2U);
    EXPECT_EQ(ur0.zero_ref_model_spec, std::string("qwen-128"));
    EXPECT_TRUE(!eng.get_session("s-1", 1020).record.has_value());
    EXPECT_EQ(eng.stats().active_sessions, 0U);
    EXPECT_EQ(eng.stats().referenced_blocks, 0U);

    // New key with ttl_sec=0 must not be retained either.
    SessionTable::UpsertInput zero_new;
    zero_new.session_id = "s-never";
    zero_new.ttl_sec = 0U;
    auto ur0_new = eng.upsert_session(std::move(zero_new), 1020);
    EXPECT_TRUE(!ur0_new.stored);
    EXPECT_TRUE(ur0_new.expired_immediately);
    EXPECT_EQ(eng.stats().active_sessions, 0U);

    // TTL expiry + GC sweeps SessionTable even when models_ is empty,
    // and prunes expired InstanceDirectory tombstones.
    eng.unregister_instance("sess-inst-a", "inc-2");
    EXPECT_TRUE(eng.stats().tombstones >= 1U);
    SessionTable::UpsertInput short_ttl;
    short_ttl.session_id = "s-short";
    short_ttl.ttl_sec = 10U;
    eng.upsert_session(std::move(short_ttl), 2000);
    EXPECT_TRUE(eng.get_session("s-short", 2009).record.has_value());
    EXPECT_TRUE(!eng.get_session("s-short", 2010).record.has_value());
    for (int step = 0; step < 8; ++step) eng.run_gc_step(64, 2015);
    const auto st_gc = eng.stats();
    EXPECT_EQ(st_gc.active_sessions, 0U);
    EXPECT_EQ(st_gc.session_gc_evicted, 1U);
    EXPECT_TRUE(st_gc.session_gc_sweeps >= 1U);
    // Advance past tombstone_ttl_sec (default 300s) and confirm GC prunes tombstones.
    const uint32_t future_sec = monotonic_now_sec() + 400U;
    eng.run_gc_step(64, future_sec);
    EXPECT_EQ(eng.stats().tombstones, 0U);

    // Capacity cap (max_sessions=16) enforces Clock eviction.
    for (int i = 0; i < 80; ++i) {
      SessionTable::UpsertInput cap_in;
      cap_in.session_id = prefixed_id("cap-", i);
      cap_in.state = (i % 3 == 0) ? SessionState::kClosed : SessionState::kPaused;
      cap_in.ttl_sec = 600U;
      eng.upsert_session(std::move(cap_in), 3000);
    }
    const auto st_cap = eng.stats();
    EXPECT_TRUE(st_cap.active_sessions <= 16U);
    EXPECT_TRUE(st_cap.session_evictions >= 64U);

    // Overwriting a logically expired (not-yet-GC'd) slot reports created=true.
    SessionTable::UpsertInput exp_slot;
    exp_slot.session_id = "reborn-slot";
    exp_slot.ttl_sec = 10U;
    auto ur_first = eng.upsert_session(std::move(exp_slot), 4000);
    EXPECT_TRUE(ur_first.created);
    SessionTable::UpsertInput exp_slot_upd;
    exp_slot_upd.session_id = "reborn-slot";
    exp_slot_upd.ttl_sec = 10U;
    auto ur_live_upd = eng.upsert_session(std::move(exp_slot_upd), 4005);
    EXPECT_TRUE(!ur_live_upd.created);
    SessionTable::UpsertInput exp_slot_reborn;
    exp_slot_reborn.session_id = "reborn-slot";
    exp_slot_reborn.ttl_sec = 30U;
    auto ur_reborn = eng.upsert_session(std::move(exp_slot_reborn), 4020);
    EXPECT_TRUE(ur_reborn.created);
  }

  // 1b) Single shard >64 entries under continuous concurrent reads must advance
  //     gc_cursor without unique_lock starvation and evict tail expired entries.
  {
    IndexEngine::Config cfg;
    cfg.enable_background_gc = false;
    cfg.sessions.num_shards = 1;
    cfg.sessions.max_sessions = 512;
    cfg.sessions.default_ttl_sec = 3600;
    IndexEngine eng(cfg);

    for (int i = 0; i < 100; ++i) {
      SessionTable::UpsertInput in;
      in.session_id = prefixed_id("hot-", i);
      in.ttl_sec = 3600U;
      eng.upsert_session(std::move(in), 5000);
    }
    for (int i = 0; i < 60; ++i) {
      SessionTable::UpsertInput in;
      in.session_id = prefixed_id("tail-exp-", i);
      in.ttl_sec = 5U;
      eng.upsert_session(std::move(in), 5000);
    }
    EXPECT_EQ(eng.stats().active_sessions, 160U);

    std::atomic<bool> stop_readers{false};
    std::atomic<int> ready_readers{0};
    std::atomic<uint64_t> concurrent_reads{0};
    std::vector<std::thread> readers;
    for (int t = 0; t < 4; ++t) {
      readers.emplace_back([&, t]() {
        ready_readers.fetch_add(1, std::memory_order_release);
        uint64_t iter = 0;
        do {
          (void)eng.get_session(prefixed_id("hot-", (iter + static_cast<uint64_t>(t)) % 100),
                                5010);
          concurrent_reads.fetch_add(1, std::memory_order_relaxed);
          ++iter;
        } while (!stop_readers.load(std::memory_order_relaxed));
      });
    }
    while (ready_readers.load(std::memory_order_acquire) < 4) {
      std::this_thread::yield();
    }

    for (int step = 0; step < 12; ++step) {
      eng.run_gc_step(64, 5010);
    }
    stop_readers.store(true, std::memory_order_release);
    for (auto& th : readers) th.join();

    const auto st_tail = eng.stats();
    EXPECT_TRUE(concurrent_reads.load() > 0U);
    EXPECT_EQ(st_tail.active_sessions, 100U);
    EXPECT_EQ(st_tail.session_gc_evicted, 60U);
    EXPECT_EQ(st_tail.session_gc_sweeps, 12U);
  }

  // 2) Concurrent R/W + joint query + background GC under TSan.
  {
    IndexEngine::Config cfg;
    cfg.enable_background_gc = true;
    cfg.gc_interval_ms = 5;
    cfg.gc_batch_size = 64;
    cfg.sessions.num_shards = 16;
    cfg.sessions.max_sessions = 512;
    cfg.sessions.default_ttl_sec = 120;
    IndexEngine eng(cfg);

    eng.register_instance("w-0", "g1");
    eng.register_model_spec(ModelSpecConfig{"ms-s", "m", "bf16", 128, "vllm-none-hash", 16, 0});
    const Digest32 d = make_digest(8100);
    eng.batch_mark_ready("ms-s", "w-0", "g1", 0, {d});

    std::atomic<bool> stop{false};
    std::atomic<uint64_t> reads{0};
    std::atomic<uint64_t> missing_views{0};
    std::vector<std::thread> ths;
    for (int t = 0; t < 4; ++t) {
      ths.emplace_back([&, t]() {
        QueryByHashRequest q;
        q.model_spec = "ms-s";
        q.seq_hashes = {d};
        q.candidates = {{"w-0", "g1"}};
        uint64_t iter = 0;
        while (!stop.load(std::memory_order_relaxed)) {
          q.session_id = prefixed_id("conc-s-", (iter + static_cast<uint64_t>(t)) % 64);
          auto r = eng.query_by_hash(q);
          if (!r.session.has_value()) {
            missing_views.fetch_add(1, std::memory_order_relaxed);
          }
          reads.fetch_add(1, std::memory_order_relaxed);
          ++iter;
        }
      });
    }
    for (int w = 0; w < 2; ++w) {
      ths.emplace_back([&, w]() {
        uint64_t iter = 0;
        while (!stop.load(std::memory_order_relaxed)) {
          const std::string sid =
              prefixed_id("conc-s-", (iter + static_cast<uint64_t>(w) * 17) % 96);
          SessionTable::UpsertInput in;
          in.session_id = sid;
          in.model_spec = "ms-s";
          in.last_instance_name = "w-0";
          in.state = static_cast<SessionState>(iter % (kMaxSessionState + 1));
          in.eta_ms = static_cast<uint32_t>(iter % 1000);
          in.reuse_prob = 0.5f;
          in.ttl_sec = (iter % 13 == 0) ? 0U : 30U;
          eng.upsert_session(std::move(in));
          if (iter % 7 == 0) eng.delete_session(sid);
          ++iter;
        }
      });
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(250));
    stop.store(true, std::memory_order_release);
    for (auto& th : ths) th.join();
    EXPECT_EQ(missing_views.load(), 0U);
    EXPECT_TRUE(reads.load() > 100U);
  }

  // 3) Full HTTP end-to-end: /sessions/{upsert,get,delete}, joint /query & /query_by_hash,
  //    backward compatibility without session_id, clean finalized schema, and strict 400 / 404.
  {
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

    auto r_inst = cli.Post("/instances/register",
                           R"({"instance_name":"gpu-0","incarnation":"inc-1"})",
                           "application/json");
    EXPECT_TRUE(r_inst && r_inst->status == 200);
    auto r_inst2 = cli.Post("/instances/register",
                            R"({"instance_name":"gpu-1","incarnation":"inc-1"})",
                            "application/json");
    EXPECT_TRUE(r_inst2 && r_inst2->status == 200);
    auto r_lay = cli.Post("/models/register",
                          R"({"model_spec":"qwen-s","block_size":128})",
                          "application/json");
    EXPECT_TRUE(r_lay && r_lay->status == 200);

    std::vector<int64_t> tokens(256);
    for (int i = 0; i < 256; ++i) tokens[static_cast<size_t>(i)] = i + 100;
    const auto chain = VllmChainHasher::hash_chain(tokens, 128, "vllm-none-hash");

    auto r_ready = cli.Post(
        "/batch_mark_ready",
        json{{"model_spec", "qwen-s"},
             {"instance_name", "gpu-0"},
             {"incarnation", "inc-1"},
             {"digests", {chain[0].to_hex(), chain[1].to_hex()}}}
            .dump(),
        "application/json");
    EXPECT_TRUE(r_ready && r_ready->status == 200);

    // /sessions/upsert
    json up_body = {
        {"session_id", "agent-sess-42"},
        {"model_spec", "qwen-s"},
        {"last_instance_name", "gpu-0"},
        {"state", 2},  // kPaused
        {"eta_ms", 250},
        {"reuse_prob", 0.9},
        {"ttl_sec", 600},
        {"prefix_hashes", {chain[0].to_hex(), chain[1].to_hex()}},
    };
    auto r_up = cli.Post("/sessions/upsert", up_body.dump(), "application/json");
    EXPECT_TRUE(r_up && r_up->status == 200);
    const auto up_j = json::parse(r_up->body);
    EXPECT_TRUE(up_j["stored"].get<bool>());
    EXPECT_TRUE(up_j["created"].get<bool>());
    EXPECT_EQ(up_j["last_inst_id"].get<uint32_t>(), 1U);
    EXPECT_TRUE(up_j["last_instance_live"].get<bool>());
    EXPECT_EQ(up_j.size(), 11U);

    // /sessions/get -> 200 (pure single-key session_id)
    auto r_get = cli.Post("/sessions/get", R"({"session_id":"agent-sess-42"})",
                          "application/json");
    EXPECT_TRUE(r_get && r_get->status == 200);
    const auto get_j = json::parse(r_get->body);
    EXPECT_EQ(get_j["state"].get<uint32_t>(), 2U);
    EXPECT_EQ(get_j["eta_ms"].get<uint32_t>(), 250U);
    EXPECT_EQ(get_j["prefix_len"].get<size_t>(), 2U);
    EXPECT_TRUE(get_j["last_instance_live"].get<bool>());
    EXPECT_EQ(get_j.size(), 14U);

    // /query WITHOUT session_id -> 100% backward compatible (no "session" key)
    json q_no_sess = {
        {"decision_id", "d-nosess"},
        {"model_spec", "qwen-s"},
        {"candidates", {{{"instance_name", "gpu-0"}, {"incarnation", "inc-1"}}}},
        {"token_ids", tokens},
    };
    auto r_q0 = cli.Post("/query", q_no_sess.dump(), "application/json");
    EXPECT_TRUE(r_q0 && r_q0->status == 200);
    const auto q0_j = json::parse(r_q0->body);
    EXPECT_TRUE(!q0_j.contains("session"));
    EXPECT_EQ(q0_j["pool_prefix_tokens"].get<uint64_t>(), 256U);

    // /query WITH session_id -> returns block hits + finalized session snapshot (incl. directory_epoch)
    json q_with_sess = q_no_sess;
    q_with_sess["session_id"] = "agent-sess-42";
    auto r_q1 = cli.Post("/query", q_with_sess.dump(), "application/json");
    EXPECT_TRUE(r_q1 && r_q1->status == 200);
    const auto q1_j = json::parse(r_q1->body);
    EXPECT_TRUE(q1_j.contains("session"));
    EXPECT_TRUE(q1_j["session"]["found"].get<bool>());
    EXPECT_EQ(q1_j["session"]["session_id"].get<std::string>(), std::string("agent-sess-42"));
    EXPECT_EQ(q1_j["session"]["model_spec"].get<std::string>(), std::string("qwen-s"));
    EXPECT_EQ(q1_j["session"]["last_instance_name"].get<std::string>(), std::string("gpu-0"));
    EXPECT_EQ(q1_j["session"]["last_inst_id"].get<uint32_t>(), 1U);
    EXPECT_TRUE(q1_j["session"]["last_instance_live"].get<bool>());
    EXPECT_EQ(q1_j["session"]["prefix_len"].get<size_t>(), 2U);
    EXPECT_EQ(q1_j["session"]["state"].get<uint32_t>(), 2U);
    EXPECT_EQ(q1_j["session"]["eta_ms"].get<uint32_t>(), 250U);
    EXPECT_TRUE(q1_j["session"].contains("reuse_prob"));
    EXPECT_TRUE(q1_j["session"].contains("updated_at_sec"));
    EXPECT_TRUE(q1_j["session"].contains("expires_at_sec"));
    EXPECT_TRUE(q1_j["session"].contains("ttl_sec"));
    EXPECT_EQ(q1_j["session"]["directory_epoch"].get<uint64_t>(),
              q1_j["directory_epoch"].get<uint64_t>());
    EXPECT_EQ(q1_j["session"].size(), 14U);

    // /query_by_hash WITH missing session_id -> found: false (still 200 with block hits)
    json qh_miss = {
        {"model_spec", "qwen-s"},
        {"session_id", "does-not-exist"},
        {"candidates", {{{"instance_name", "gpu-0"}, {"incarnation", "inc-1"}}}},
        {"seq_hashes", {chain[0].to_hex()}},
    };
    auto r_qh = cli.Post("/query_by_hash", qh_miss.dump(), "application/json");
    EXPECT_TRUE(r_qh && r_qh->status == 200);
    const auto qh_j = json::parse(r_qh->body);
    EXPECT_EQ(qh_j["pool_prefix_tokens"].get<uint64_t>(), 128U);
    EXPECT_TRUE(qh_j.contains("session"));
    EXPECT_TRUE(!qh_j["session"]["found"].get<bool>());
    EXPECT_TRUE(qh_j["session"].contains("directory_epoch"));
    EXPECT_EQ(qh_j["session"].size(), 3U);

    // /stats exposes session & block_ref metrics
    auto r_st = cli.Get("/stats");
    EXPECT_TRUE(r_st && r_st->status == 200);
    const auto st_j = json::parse(r_st->body);
    EXPECT_EQ(st_j["active_sessions"].get<uint64_t>(), 1U);
    EXPECT_EQ(st_j["referenced_blocks"].get<uint64_t>(), 2U);

    // /sessions/delete -> 200 with zero_ref_hashes + zero_ref_model_spec, then 404
    auto r_del = cli.Post("/sessions/delete", R"({"session_id":"agent-sess-42"})",
                          "application/json");
    EXPECT_TRUE(r_del && r_del->status == 200);
    const auto del_j = json::parse(r_del->body);
    EXPECT_TRUE(del_j["deleted"].get<bool>());
    EXPECT_EQ(del_j["zero_ref_hashes"].size(), 2U);
    EXPECT_EQ(del_j["zero_ref_model_spec"].get<std::string>(), std::string("qwen-s"));

    auto r_del2 = cli.Post("/sessions/delete", R"({"session_id":"agent-sess-42"})",
                           "application/json");
    EXPECT_TRUE(r_del2 && r_del2->status == 404);

    auto r_get404 = cli.Post("/sessions/get", R"({"session_id":"agent-sess-42"})",
                             "application/json");
    EXPECT_TRUE(r_get404 && r_get404->status == 404);

    // state=6 (kMigrating) accepted; state=7 rejected with 400.
    auto r_mig = cli.Post(
        "/sessions/upsert",
        R"({"session_id":"mig-sess","last_instance_name":"gpu-0","last_inst_id":1,"state":6,"eta_ms":90,"reuse_prob":0.25})",
        "application/json");
    EXPECT_TRUE(r_mig && r_mig->status == 200);
    auto r_mig_get = cli.Post("/sessions/get", R"({"session_id":"mig-sess"})", "application/json");
    EXPECT_TRUE(r_mig_get && r_mig_get->status == 200);
    const auto mig_j = json::parse(r_mig_get->body);
    EXPECT_EQ(mig_j["state"].get<uint32_t>(), 6U);
    EXPECT_EQ(mig_j["eta_ms"].get<uint32_t>(), 90U);

    // Mismatched (last_instance_name, last_inst_id) returns 400.
    auto b_mismatch1 = cli.Post(
        "/sessions/upsert",
        R"({"session_id":"bad-aff","last_instance_name":"gpu-0","last_inst_id":2})",
        "application/json");
    EXPECT_TRUE(b_mismatch1 && b_mismatch1->status == 400);
    auto b_mismatch2 = cli.Post(
        "/sessions/upsert",
        R"({"session_id":"bad-aff2","last_instance_name":"gpu-unknown","last_inst_id":1})",
        "application/json");
    EXPECT_TRUE(b_mismatch2 && b_mismatch2->status == 400);

    // Strict 400 validation cases (incl. eta_ms, reuse_prob, state, merge_prefix type)
    auto b1 = cli.Post("/sessions/upsert", R"({"session_id":""})", "application/json");
    EXPECT_TRUE(b1 && b1->status == 400);
    auto b2 = cli.Post("/sessions/upsert",
                       json{{"session_id", std::string(300, 'x')}}.dump(),
                       "application/json");
    EXPECT_TRUE(b2 && b2->status == 400);
    auto b3 = cli.Post("/sessions/upsert",
                       R"({"session_id":"ok","state":7})", "application/json");
    EXPECT_TRUE(b3 && b3->status == 400);
    auto b4 = cli.Post("/sessions/upsert",
                       R"({"session_id":"ok","state":"active"})", "application/json");
    EXPECT_TRUE(b4 && b4->status == 400);
    auto b5 = cli.Post("/sessions/upsert",
                       R"({"session_id":"ok","reuse_prob":1.5})", "application/json");
    EXPECT_TRUE(b5 && b5->status == 400);
    auto b5b = cli.Post("/sessions/upsert",
                        R"({"session_id":"ok","reuse_prob":-0.1})", "application/json");
    EXPECT_TRUE(b5b && b5b->status == 400);
    auto b5c = cli.Post("/sessions/upsert",
                        R"({"session_id":"ok","eta_ms":-5})", "application/json");
    EXPECT_TRUE(b5c && b5c->status == 400);
    auto b6 = cli.Post("/sessions/upsert",
                       R"({"session_id":"ok","ttl_sec":-1})", "application/json");
    EXPECT_TRUE(b6 && b6->status == 400);
    auto b7 = cli.Post("/sessions/upsert",
                       R"({"session_id":"ok","merge_prefix":"yes"})", "application/json");
    EXPECT_TRUE(b7 && b7->status == 400);
    auto b8 = cli.Post("/query_by_hash",
                       R"({"model_spec":"qwen-s","session_id":123,"seq_hashes":[]})",
                       "application/json");
    EXPECT_TRUE(b8 && b8->status == 400);

    srv.stop();
    srv_thread.join();
  }
}

void test_block_ref_table_compact_merge_ttl_eviction_and_drain() {
  const Digest32 b0 = make_digest(9000);
  const Digest32 b1 = make_digest(9001);
  const Digest32 b2 = make_digest(9002);
  const Digest32 b3 = make_digest(9003);
  const Digest32 b4 = make_digest(9004);
  const Digest32 b5 = make_digest(9005);

  // 1) Cross-session shared prefix protection, dedup, compact diff (`merge_prefix=false`),
  //    same-ID parallel fork fallback (`merge_prefix=true`), cross-model & >4096 400 guard,
  //    expired-slot merge, re-ref suppression, TTL GC release, and model_spec filter.
  {
    IndexEngine::Config cfg;
    cfg.enable_background_gc = false;
    cfg.sessions.num_shards = 4;
    cfg.sessions.max_sessions = 256;
    cfg.sessions.default_ttl_sec = 600;
    cfg.block_refs.num_shards = 8;
    cfg.block_refs.max_zero_ref_queue = 64;
    IndexEngine eng(cfg);

    // s1 with duplicate hashes [b0, b1, b1, b2, b2] -> deduped to [b0, b1, b2].
    {
      SessionTable::UpsertInput in;
      in.session_id = "s1";
      in.model_spec = "qwen3-v1";
      in.prefix_hashes = {b0, b1, b1, b2, b2};
      auto r = eng.upsert_session(std::move(in), 100);
      EXPECT_TRUE(r.stored);
      EXPECT_EQ(r.prefix_len, 3U);
      EXPECT_EQ(r.zero_ref_hashes.size(), 0U);
    }

    // s1-sub (separate session_id sharing [b0, b1] + unique [b3]).
    {
      SessionTable::UpsertInput in;
      in.session_id = "s1-sub";
      in.model_spec = "qwen3-v1";
      in.prefix_hashes = {b0, b1, b3};
      auto r = eng.upsert_session(std::move(in), 105);
      EXPECT_TRUE(r.stored);
      EXPECT_EQ(r.prefix_len, 3U);
    }

    // s2 sharing [b0] + unique [b4] with short TTL=15s.
    {
      SessionTable::UpsertInput in;
      in.session_id = "s2";
      in.model_spec = "qwen3-v1";
      in.ttl_sec = 15U;
      in.prefix_hashes = {b0, b4};
      eng.upsert_session(std::move(in), 105);
    }

    // Verify exact ref_counts: b0=3, b1=2, b2=1, b3=1, b4=1, b5=0.
    auto counts = eng.get_block_ref_counts("qwen3-v1", {b0, b1, b2, b3, b4, b5});
    EXPECT_EQ(counts.size(), 6U);
    EXPECT_EQ(counts[0], 3U);
    EXPECT_EQ(counts[1], 2U);
    EXPECT_EQ(counts[2], 1U);
    EXPECT_EQ(counts[3], 1U);
    EXPECT_EQ(counts[4], 1U);
    EXPECT_EQ(counts[5], 0U);
    EXPECT_EQ(eng.stats().referenced_blocks, 5U);

    // Compact s1 (`merge_prefix=false`): [b0, b1, b2] -> [b0, b5].
    // b0 stays 3 (never dips); b1 drops 2->1 (protected by s1-sub!); ONLY b2 drops 1->0!
    {
      SessionTable::UpsertInput in;
      in.session_id = "s1";
      in.model_spec = "qwen3-v1";
      in.merge_prefix = false;
      in.prefix_hashes = {b0, b5};
      auto r = eng.upsert_session(std::move(in), 110);
      EXPECT_TRUE(r.stored);
      EXPECT_TRUE(!r.created);
      EXPECT_EQ(r.zero_ref_hashes.size(), 1U);
      EXPECT_TRUE(r.zero_ref_hashes[0] == b2);
      EXPECT_EQ(r.zero_ref_model_spec, std::string("qwen3-v1"));
    }
    counts = eng.get_block_ref_counts("qwen3-v1", {b0, b1, b2, b3, b4, b5});
    EXPECT_EQ(counts[0], 3U);
    EXPECT_EQ(counts[1], 1U);
    EXPECT_EQ(counts[2], 0U);
    EXPECT_EQ(counts[5], 1U);

    // Drain zero_ref returns b2 hint.
    auto dr1 = eng.drain_zero_ref(16, "qwen3-v1");
    EXPECT_EQ(dr1.items.size(), 1U);
    EXPECT_TRUE(dr1.items[0].digest == b2);
    EXPECT_EQ(dr1.items[0].model_spec, std::string("qwen3-v1"));

    // Delete s1-sub -> b1 & b3 hit 0; re-reference b3 from s3 before draining!
    auto del_sub = eng.delete_session("s1-sub", 112);
    EXPECT_TRUE(del_sub.deleted);
    EXPECT_EQ(del_sub.zero_ref_hashes.size(), 2U);
    {
      SessionTable::UpsertInput in;
      in.session_id = "s3";
      in.model_spec = "qwen3-v1";
      in.prefix_hashes = {b3};
      eng.upsert_session(std::move(in), 113);
    }
    // Drain must emit b1 ONLY and suppress re-referenced b3!
    auto dr2 = eng.drain_zero_ref(16);
    EXPECT_EQ(dr2.items.size(), 1U);
    EXPECT_TRUE(dr2.items[0].digest == b1);

    // Same-ID parallel fork fallback (`merge_prefix = true`) on s1 (currently [b0, b5]):
    // Fork A adds [b0, b1, b1] -> union [b0, b5, b1], ONLY b1 gets +1, b5 stays protected!
    {
      SessionTable::UpsertInput in;
      in.session_id = "s1";
      in.model_spec = "qwen3-v1";
      in.merge_prefix = true;
      in.prefix_hashes = {b0, b1, b1};
      auto r_m = eng.upsert_session(std::move(in), 114);
      EXPECT_TRUE(r_m.stored);
      EXPECT_TRUE(!r_m.created);
      EXPECT_EQ(r_m.prefix_len, 3U);
      EXPECT_EQ(r_m.zero_ref_hashes.size(), 0U);
    }
    EXPECT_EQ(eng.get_block_ref_counts("qwen3-v1", {b0, b5, b1})[0], 2U);
    EXPECT_EQ(eng.get_block_ref_counts("qwen3-v1", {b0, b5, b1})[1], 1U);
    EXPECT_EQ(eng.get_block_ref_counts("qwen3-v1", {b0, b5, b1})[2], 1U);

    // Metadata heartbeat with merge_prefix=true and empty prefix_hashes preserves model_spec & blocks.
    {
      SessionTable::UpsertInput in;
      in.session_id = "s1";
      in.merge_prefix = true;
      in.state = SessionState::kPaused;
      in.eta_ms = 300;
      in.reuse_prob = 0.7f;
      auto r_hb = eng.upsert_session(std::move(in), 114);
      EXPECT_TRUE(r_hb.stored);
      EXPECT_EQ(r_hb.prefix_len, 3U);
      auto g_s1 = eng.get_session("s1", 114);
      EXPECT_TRUE(g_s1.record.has_value());
      EXPECT_EQ(g_s1.record->model_spec, std::string("qwen3-v1"));
      EXPECT_EQ(g_s1.record->state, SessionState::kPaused);
      EXPECT_EQ(g_s1.record->eta_ms, 300U);
    }

    // Cross-model merge on live non-empty session s1 MUST throw invalid_argument (400) and leave state intact.
    {
      SessionTable::UpsertInput bad_merge;
      bad_merge.session_id = "s1";
      bad_merge.model_spec = "llama3-v1";
      bad_merge.merge_prefix = true;
      bad_merge.prefix_hashes = {b4};
      bool threw = false;
      try {
        (void)eng.upsert_session(std::move(bad_merge), 114);
      } catch (const std::invalid_argument&) {
        threw = true;
      }
      EXPECT_TRUE(threw);
      EXPECT_EQ(eng.get_session("s1", 114).record->prefix_hashes.size(), 3U);
      EXPECT_EQ(eng.get_block_ref_counts("llama3-v1", {b4})[0], 0U);
    }

    // Cross-model_spec isolation & overwrite switch (`merge_prefix=false`).
    {
      SessionTable::UpsertInput in;
      in.session_id = "s-other";
      in.model_spec = "llama3-v1";
      in.prefix_hashes = {b0};
      eng.upsert_session(std::move(in), 114);
    }
    EXPECT_EQ(eng.get_block_ref_counts("llama3-v1", {b0})[0], 1U);
    EXPECT_EQ(eng.get_block_ref_counts("qwen3-v1", {b0})[0], 2U);

    // Overwrite s-other from llama3-v1 to qwen3-v1 -> releases llama3-v1's b0 (zero-ref!).
    {
      SessionTable::UpsertInput in;
      in.session_id = "s-other";
      in.model_spec = "qwen3-v1";
      in.prefix_hashes = {b5};
      auto r_sw = eng.upsert_session(std::move(in), 115);
      EXPECT_EQ(r_sw.zero_ref_hashes.size(), 1U);
      EXPECT_TRUE(r_sw.zero_ref_hashes[0] == b0);
      EXPECT_EQ(r_sw.zero_ref_model_spec, std::string("llama3-v1"));
    }
    EXPECT_EQ(eng.get_block_ref_counts("llama3-v1", {b0})[0], 0U);
    EXPECT_EQ(eng.get_block_ref_counts("qwen3-v1", {b5})[0], 2U);

    // Non-empty prefix_hashes with empty model_spec must throw std::invalid_argument.
    {
      SessionTable::UpsertInput bad_in;
      bad_in.session_id = "s-bad-ms";
      bad_in.prefix_hashes = {b0};
      bool threw = false;
      try {
        (void)eng.upsert_session(std::move(bad_in), 116);
      } catch (const std::invalid_argument&) {
        threw = true;
      }
      EXPECT_TRUE(threw);
    }

    // Merge onto a logically expired session (s2 expired at t=120, held qwen3-v1:[b0, b4])
    // even with a DIFFERENT model_spec must treat old as empty, release expired refs, and write cleanly!
    {
      SessionTable::UpsertInput in;
      in.session_id = "s2";
      in.model_spec = "mistral-v1";
      in.merge_prefix = true;
      in.prefix_hashes = {b2};
      auto r_reborn = eng.upsert_session(std::move(in), 130);
      EXPECT_TRUE(r_reborn.stored);
      EXPECT_TRUE(r_reborn.created);
      EXPECT_EQ(r_reborn.prefix_len, 1U);
      EXPECT_EQ(r_reborn.zero_ref_hashes.size(), 1U);
      EXPECT_TRUE(r_reborn.zero_ref_hashes[0] == b4);
      EXPECT_EQ(r_reborn.zero_ref_model_spec, std::string("qwen3-v1"));
    }
    EXPECT_EQ(eng.get_block_ref_counts("qwen3-v1", {b0, b4})[0], 1U);
    EXPECT_EQ(eng.get_block_ref_counts("qwen3-v1", {b0, b4})[1], 0U);
    EXPECT_EQ(eng.get_block_ref_counts("mistral-v1", {b2})[0], 1U);

    // Filtered drain on qwen3-v1 gets b4 while keeping llama3-v1's b0 in queue.
    auto dr_qwen = eng.drain_zero_ref(16, "qwen3-v1");
    EXPECT_EQ(dr_qwen.items.size(), 1U);
    EXPECT_TRUE(dr_qwen.items[0].digest == b4);
    EXPECT_EQ(dr_qwen.remaining, 1U);

    auto dr_llama = eng.drain_zero_ref(16, "llama3-v1");
    EXPECT_EQ(dr_llama.items.size(), 1U);
    EXPECT_TRUE(dr_llama.items[0].digest == b0);
    EXPECT_EQ(dr_llama.remaining, 0U);

    // Delete merged session s1 -> releases all unioned blocks ([b0, b5, b1]); b0 & b1 hit zero!
    auto del_s1 = eng.delete_session("s1", 131);
    EXPECT_TRUE(del_s1.deleted);
    EXPECT_EQ(del_s1.zero_ref_hashes.size(), 2U);
    EXPECT_EQ(del_s1.zero_ref_model_spec, std::string("qwen3-v1"));
    EXPECT_EQ(eng.get_block_ref_counts("qwen3-v1", {b0, b1, b5})[0], 0U);
    EXPECT_EQ(eng.get_block_ref_counts("qwen3-v1", {b0, b1, b5})[1], 0U);
    EXPECT_EQ(eng.get_block_ref_counts("qwen3-v1", {b0, b1, b5})[2], 1U);  // still held by s-other
  }

  // 1b) merge_prefix union exceeding 4096 blocks throws invalid_argument without mutating state.
  {
    IndexEngine::Config cfg;
    cfg.enable_background_gc = false;
    IndexEngine eng(cfg);

    std::vector<Digest32> initial(4090);
    for (size_t i = 0; i < initial.size(); ++i) initial[i] = make_digest(20000 + i);
    SessionTable::UpsertInput in1;
    in1.session_id = "big-s";
    in1.model_spec = "m-big";
    in1.prefix_hashes = initial;
    auto r1 = eng.upsert_session(std::move(in1), 100);
    EXPECT_EQ(r1.prefix_len, 4090U);

    // Merging 6 new blocks -> 4096 (exact boundary) succeeds!
    std::vector<Digest32> ok_extra(6);
    for (size_t i = 0; i < ok_extra.size(); ++i) ok_extra[i] = make_digest(30000 + i);
    SessionTable::UpsertInput in2;
    in2.session_id = "big-s";
    in2.model_spec = "m-big";
    in2.merge_prefix = true;
    in2.prefix_hashes = ok_extra;
    auto r2 = eng.upsert_session(std::move(in2), 101);
    EXPECT_EQ(r2.prefix_len, 4096U);

    // Merging 1 more distinct block -> 4097 > 4096 must throw & leave 4096 intact!
    SessionTable::UpsertInput in3;
    in3.session_id = "big-s";
    in3.model_spec = "m-big";
    in3.merge_prefix = true;
    in3.prefix_hashes = {make_digest(40000)};
    bool threw = false;
    try {
      (void)eng.upsert_session(std::move(in3), 102);
    } catch (const std::invalid_argument&) {
      threw = true;
    }
    EXPECT_TRUE(threw);
    EXPECT_EQ(eng.get_session("big-s", 102).record->prefix_hashes.size(), 4096U);
    EXPECT_EQ(eng.get_block_ref_counts("m-big", {make_digest(40000)})[0], 0U);
    EXPECT_EQ(eng.stats().referenced_blocks, 4096U);
  }

  // 1c) Expired (un-GC'd) session + merge_prefix=true + SAME model_spec must NOT merge stale blocks.
  {
    IndexEngine::Config cfg;
    cfg.enable_background_gc = false;
    IndexEngine eng(cfg);

    const Digest32 old_a = make_digest(41000);
    const Digest32 old_b = make_digest(41001);
    const Digest32 fresh_c = make_digest(41002);

    SessionTable::UpsertInput seed;
    seed.session_id = "s-exp-same";
    seed.model_spec = "same-m";
    seed.ttl_sec = 10;
    seed.prefix_hashes = {old_a, old_b};
    auto r_seed = eng.upsert_session(std::move(seed), 100);
    EXPECT_TRUE(r_seed.stored && r_seed.created);
    EXPECT_EQ(eng.get_block_ref_counts("same-m", {old_a, old_b, fresh_c})[0], 1U);
    EXPECT_EQ(eng.get_block_ref_counts("same-m", {old_a, old_b, fresh_c})[1], 1U);

    // At t=120, s-exp-same is logically expired (expires_at=110) and un-GC'd.
    // Upserting with merge_prefix=true and the SAME model_spec must treat old as empty,
    // release [old_a, old_b], and store only [fresh_c].
    SessionTable::UpsertInput reborn;
    reborn.session_id = "s-exp-same";
    reborn.model_spec = "same-m";
    reborn.merge_prefix = true;
    reborn.prefix_hashes = {fresh_c};
    auto r_reborn = eng.upsert_session(std::move(reborn), 120);
    EXPECT_TRUE(r_reborn.stored);
    EXPECT_TRUE(r_reborn.created);
    EXPECT_EQ(r_reborn.prefix_len, 1U);
    EXPECT_EQ(r_reborn.zero_ref_hashes.size(), 2U);
    EXPECT_EQ(r_reborn.zero_ref_model_spec, std::string("same-m"));

    const auto got = eng.get_session("s-exp-same", 120);
    EXPECT_TRUE(got.record.has_value());
    EXPECT_EQ(got.record->prefix_hashes.size(), 1U);
    EXPECT_TRUE(got.record->prefix_hashes[0] == fresh_c);
    const auto rc = eng.get_block_ref_counts("same-m", {old_a, old_b, fresh_c});
    EXPECT_EQ(rc[0], 0U);
    EXPECT_EQ(rc[1], 0U);
    EXPECT_EQ(rc[2], 1U);
    EXPECT_EQ(eng.stats().referenced_blocks, 1U);
  }

  // 2) Clock eviction releases victim refs + bounded zero-ref queue drops oldest without OOM.
  {
    IndexEngine::Config cfg;
    cfg.enable_background_gc = false;
    cfg.sessions.num_shards = 1;
    cfg.sessions.max_sessions = 2;
    cfg.sessions.default_ttl_sec = 600;
    cfg.block_refs.num_shards = 2;
    cfg.block_refs.max_zero_ref_queue = 4;
    IndexEngine eng(cfg);

    for (uint64_t i = 0; i < 12; ++i) {
      SessionTable::UpsertInput in;
      in.session_id = prefixed_id("ev-", i);
      in.model_spec = "cap-m";
      in.state = SessionState::kClosed;
      in.prefix_hashes = {make_digest(9500 + i)};
      eng.upsert_session(std::move(in), 200);
    }
    const auto st = eng.stats();
    EXPECT_EQ(st.active_sessions, 2U);
    EXPECT_EQ(st.referenced_blocks, 2U);
    EXPECT_EQ(st.zero_ref_queue_size, 4U);
    EXPECT_EQ(st.zero_ref_enqueued_total, 10U);
    EXPECT_EQ(st.zero_ref_dropped_total, 6U);

    auto dr = eng.drain_zero_ref(16);
    EXPECT_EQ(dr.items.size(), 4U);
    EXPECT_EQ(dr.remaining, 0U);
    EXPECT_EQ(dr.dropped_total, 6U);
  }
}

void test_block_ref_table_http_and_concurrent_tsan() {
  // 1) HTTP end-to-end for /models/register, single-key /sessions/upsert (compact + merge_prefix),
  //    /blocks/ref_counts, /sessions/drain_zero_ref, and joint /query_by_hash.
  {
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

    auto r_reg = cli.Post(
        "/models/register",
        R"({"model_spec":"qwen3-bf16","model_id":"qwen3","kv_dtype":"bf16","block_size":128})",
        "application/json");
    EXPECT_TRUE(r_reg && r_reg->status == 200);
    EXPECT_EQ(json::parse(r_reg->body)["kv_dtype"].get<std::string>(), std::string("bf16"));

    // Conflicting kv_dtype -> 400
    auto r_conf = cli.Post(
        "/models/register",
        R"({"model_spec":"qwen3-bf16","kv_dtype":"fp8","block_size":128})",
        "application/json");
    EXPECT_TRUE(r_conf && r_conf->status == 400);

    const Digest32 h0 = make_digest(9700);
    const Digest32 h1 = make_digest(9701);
    const Digest32 h2 = make_digest(9702);
    const Digest32 h3 = make_digest(9703);

    // Upsert s-http [h0, h1]
    auto r_m = cli.Post(
        "/sessions/upsert",
        json{{"session_id", "s-http"},
             {"model_spec", "qwen3-bf16"},
             {"prefix_hashes", {h0.to_hex(), h1.to_hex()}}}
            .dump(),
        "application/json");
    EXPECT_TRUE(r_m && r_m->status == 200);
    EXPECT_EQ(json::parse(r_m->body)["prefix_len"].get<size_t>(), 2U);

    // Parallel sub-session s-http-sub sharing [h0] + delta [h2]
    auto r_fa = cli.Post(
        "/sessions/upsert",
        json{{"session_id", "s-http-sub"},
             {"model_spec", "qwen3-bf16"},
             {"prefix_hashes", {h0.to_hex(), h2.to_hex()}}}
            .dump(),
        "application/json");
    EXPECT_TRUE(r_fa && r_fa->status == 200);

    // /blocks/ref_counts -> h0=2, h1=1, h2=1, h3=0
    auto r_rc = cli.Post(
        "/blocks/ref_counts",
        json{{"model_spec", "qwen3-bf16"},
             {"digests", {h0.to_hex(), h1.to_hex(), h2.to_hex(), h3.to_hex()}}}
            .dump(),
        "application/json");
    EXPECT_TRUE(r_rc && r_rc->status == 200);
    const auto rc_j = json::parse(r_rc->body)["ref_counts"];
    EXPECT_EQ(rc_j[0].get<uint32_t>(), 2U);
    EXPECT_EQ(rc_j[1].get<uint32_t>(), 1U);
    EXPECT_EQ(rc_j[2].get<uint32_t>(), 1U);
    EXPECT_EQ(rc_j[3].get<uint32_t>(), 0U);

    // Compact s-http [h0, h1] -> [h0, h3]: h1 hits zero, h0 stays 2!
    auto r_cmp = cli.Post(
        "/sessions/upsert",
        json{{"session_id", "s-http"},
             {"model_spec", "qwen3-bf16"},
             {"prefix_hashes", {h0.to_hex(), h3.to_hex()}}}
            .dump(),
        "application/json");
    EXPECT_TRUE(r_cmp && r_cmp->status == 200);
    const auto cmp_j = json::parse(r_cmp->body);
    EXPECT_EQ(cmp_j["zero_ref_hashes"].size(), 1U);
    EXPECT_EQ(cmp_j["zero_ref_hashes"][0].get<std::string>(), h1.to_hex());
    EXPECT_EQ(cmp_j["zero_ref_model_spec"].get<std::string>(), std::string("qwen3-bf16"));

    // /sessions/drain_zero_ref -> returns h1 hint with released_at_sec
    auto r_dr = cli.Post("/sessions/drain_zero_ref",
                         R"({"model_spec":"qwen3-bf16","max_items":16})",
                         "application/json");
    EXPECT_TRUE(r_dr && r_dr->status == 200);
    const auto dr_j = json::parse(r_dr->body);
    EXPECT_EQ(dr_j["items"].size(), 1U);
    EXPECT_EQ(dr_j["items"][0]["digest"].get<std::string>(), h1.to_hex());
    EXPECT_TRUE(dr_j["items"][0].contains("released_at_sec"));
    EXPECT_TRUE(dr_j["items"][0]["released_at_sec"].get<uint32_t>() > 0U);

    // Same-ID parallel fork fallback via HTTP merge_prefix=true on s-http ([h0, h3] + [h0, h1] -> 3 blocks)
    auto r_merge = cli.Post(
        "/sessions/upsert",
        json{{"session_id", "s-http"},
             {"model_spec", "qwen3-bf16"},
             {"merge_prefix", true},
             {"prefix_hashes", {h0.to_hex(), h1.to_hex()}}}
            .dump(),
        "application/json");
    EXPECT_TRUE(r_merge && r_merge->status == 200);
    const auto merge_j = json::parse(r_merge->body);
    EXPECT_EQ(merge_j["prefix_len"].get<size_t>(), 3U);
    EXPECT_EQ(merge_j["zero_ref_hashes"].size(), 0U);

    // Cross-model merge_prefix=true via HTTP -> 400!
    auto r_bad_merge = cli.Post(
        "/sessions/upsert",
        json{{"session_id", "s-http"},
             {"model_spec", "llama3-fp8"},
             {"merge_prefix", true},
             {"prefix_hashes", {h2.to_hex()}}}
            .dump(),
        "application/json");
    EXPECT_TRUE(r_bad_merge && r_bad_merge->status == 400);

    // Overwrite cross-model switch (`merge_prefix=false`) on s-http-sub reports old model_spec!
    auto r_xsw = cli.Post(
        "/sessions/upsert",
        json{{"session_id", "s-http-sub"},
             {"model_spec", "llama3-fp8"},
             {"prefix_hashes", {h3.to_hex()}}}
            .dump(),
        "application/json");
    EXPECT_TRUE(r_xsw && r_xsw->status == 200);
    const auto xsw_j = json::parse(r_xsw->body);
    EXPECT_EQ(xsw_j["zero_ref_hashes"].size(), 1U);
    EXPECT_EQ(xsw_j["zero_ref_hashes"][0].get<std::string>(), h2.to_hex());
    EXPECT_EQ(xsw_j["zero_ref_model_spec"].get<std::string>(), std::string("qwen3-bf16"));

    // When zero_ref_hashes is empty, zero_ref_model_spec is omitted.
    auto r_nozero = cli.Post(
        "/sessions/upsert",
        json{{"session_id", "s-http-2"},
             {"model_spec", "llama3-fp8"},
             {"prefix_hashes", {h3.to_hex()}}}
            .dump(),
        "application/json");
    EXPECT_TRUE(r_nozero && r_nozero->status == 200);
    const auto nozero_j = json::parse(r_nozero->body);
    EXPECT_EQ(nozero_j["zero_ref_hashes"].size(), 0U);
    EXPECT_TRUE(!nozero_j.contains("zero_ref_model_spec"));

    // Validation 400 checks on new endpoints
    auto b_empty_ms = cli.Post(
        "/sessions/upsert",
        json{{"session_id", "s-no-ms"}, {"prefix_hashes", {h0.to_hex()}}}.dump(),
        "application/json");
    EXPECT_TRUE(b_empty_ms && b_empty_ms->status == 400);
    auto b_rc = cli.Post("/blocks/ref_counts", R"({"model_spec":"qwen3-bf16"})",
                         "application/json");
    EXPECT_TRUE(b_rc && b_rc->status == 400);
    auto b_dr = cli.Post("/sessions/drain_zero_ref", R"({"max_items":0})", "application/json");
    EXPECT_TRUE(b_dr && b_dr->status == 400);

    // HTTP POST /sessions/upsert exceeding 4096 blocks (direct > 4096 and merge_prefix union > 4096)
    // must return HTTP 400 with zero reference leak.
    {
      const uint64_t refs_before = eng.stats().referenced_blocks;
      json over_hashes = json::array();
      for (size_t i = 0; i < 4097; ++i) {
        over_hashes.push_back(make_digest(50000 + i).to_hex());
      }
      auto r_over_direct = cli.Post(
          "/sessions/upsert",
          json{{"session_id", "s-http-over-direct"},
               {"model_spec", "qwen3-bf16"},
               {"prefix_hashes", over_hashes}}
              .dump(),
          "application/json");
      EXPECT_TRUE(r_over_direct && r_over_direct->status == 400);
      EXPECT_EQ(eng.stats().referenced_blocks, refs_before);

      json base_hashes = json::array();
      for (size_t i = 0; i < 4096; ++i) {
        base_hashes.push_back(make_digest(60000 + i).to_hex());
      }
      auto r_base = cli.Post(
          "/sessions/upsert",
          json{{"session_id", "s-http-over-merge"},
               {"model_spec", "qwen3-bf16"},
               {"prefix_hashes", base_hashes}}
              .dump(),
          "application/json");
      EXPECT_TRUE(r_base && r_base->status == 200);
      EXPECT_EQ(eng.stats().referenced_blocks, refs_before + 4096U);

      const Digest32 extra_block = make_digest(70000);
      auto r_over_merge = cli.Post(
          "/sessions/upsert",
          json{{"session_id", "s-http-over-merge"},
               {"model_spec", "qwen3-bf16"},
               {"merge_prefix", true},
               {"prefix_hashes", {extra_block.to_hex()}}}
              .dump(),
          "application/json");
      EXPECT_TRUE(r_over_merge && r_over_merge->status == 400);
      EXPECT_EQ(eng.stats().referenced_blocks, refs_before + 4096U);
      EXPECT_EQ(eng.get_block_ref_counts("qwen3-bf16", {extra_block})[0], 0U);
    }

    srv.stop();
    srv_thread.join();
  }

  // 1b) POST /models/register inherits custom non-default engine model_defaults
  //     and remains idempotent with auto_create.
  {
    IndexEngine::Config cfg;
    cfg.enable_background_gc = false;
    cfg.model_defaults.block_size = 64;
    cfg.model_defaults.hash_seed = "0";
    cfg.model_defaults.kv_dtype = "fp8";
    cfg.model_defaults.num_shards = 16;
    cfg.model_defaults.max_chunks = 50000;
    IndexEngine eng(cfg);
    eng.register_instance("w0", "inc-1");

    HttpServerConfig hcfg;
    hcfg.host = "127.0.0.1";
    hcfg.port = 0;
    hcfg.threads = 2;
    IndexHttpServer srv(eng, hcfg);
    const int port = srv.bind();
    EXPECT_TRUE(port > 0);
    std::thread srv_thread([&]() { srv.listen_after_bind(); });

    httplib::Client cli("127.0.0.1", port);
    cli.set_connection_timeout(5);
    cli.set_read_timeout(5);

    const Digest32 d0 = make_digest(9750);
    auto r_mr = cli.Post(
        "/batch_mark_ready",
        json{{"model_spec", "auto-custom"},
             {"instance_name", "w0"},
             {"digests", {d0.to_hex()}}}
            .dump(),
        "application/json");
    EXPECT_TRUE(r_mr && r_mr->status == 200);

    auto r_reg_auto = cli.Post("/models/register", R"({"model_spec":"auto-custom"})",
                               "application/json");
    EXPECT_TRUE(r_reg_auto && r_reg_auto->status == 200);
    const auto ja = json::parse(r_reg_auto->body);
    EXPECT_EQ(ja["block_size"].get<uint32_t>(), 64U);
    EXPECT_EQ(ja["hash_seed"].get<std::string>(), std::string("0"));
    EXPECT_EQ(ja["kv_dtype"].get<std::string>(), std::string("fp8"));
    EXPECT_EQ(ja["num_shards"].get<size_t>(), 16U);
    EXPECT_EQ(ja["max_chunks"].get<size_t>(), 50000U);

    auto r_reg_new = cli.Post("/models/register", R"({"model_spec":"fresh-custom"})",
                              "application/json");
    EXPECT_TRUE(r_reg_new && r_reg_new->status == 200);
    const auto jn = json::parse(r_reg_new->body);
    EXPECT_EQ(jn["block_size"].get<uint32_t>(), 64U);
    EXPECT_EQ(jn["hash_seed"].get<std::string>(), std::string("0"));
    EXPECT_EQ(jn["kv_dtype"].get<std::string>(), std::string("fp8"));
    EXPECT_EQ(jn["num_shards"].get<size_t>(), 16U);
    EXPECT_EQ(jn["max_chunks"].get<size_t>(), 50000U);

    srv.stop();
    srv_thread.join();
  }

  // 2) High-concurrency TSan stress: concurrent overwrite/merge_prefix/delete/GC/drain + zero leak.
  {
    IndexEngine::Config cfg;
    cfg.enable_background_gc = true;
    cfg.gc_interval_ms = 5;
    cfg.gc_batch_size = 64;
    cfg.sessions.num_shards = 16;
    cfg.sessions.max_sessions = 4096;
    cfg.sessions.default_ttl_sec = 600;
    cfg.block_refs.num_shards = 16;
    cfg.block_refs.max_zero_ref_queue = 2048;
    IndexEngine eng(cfg);

    constexpr size_t kPoolBlocks = 64;
    std::vector<Digest32> pool(kPoolBlocks);
    for (size_t i = 0; i < kPoolBlocks; ++i) pool[i] = make_digest(9800 + i);

    std::atomic<bool> stop{false};
    std::vector<std::thread> ths;

    // 4 writers hammering overlapping session_ids with both merge_prefix=false and merge_prefix=true
    for (int w = 0; w < 4; ++w) {
      ths.emplace_back([&, w]() {
        uint64_t iter = 0;
        while (!stop.load(std::memory_order_relaxed)) {
          const std::string sid = prefixed_id("ts-", (iter + static_cast<uint64_t>(w)) % 32);
          if (iter % 5 == 0) {
            (void)eng.delete_session(sid);
          } else {
            SessionTable::UpsertInput in;
            in.session_id = sid;
            in.model_spec = "tsan-m";
            in.merge_prefix = (iter % 3 == 0);
            in.ttl_sec = (iter % 11 == 0) ? 0U : 300U;
            const size_t base = static_cast<size_t>((iter + static_cast<uint64_t>(w) * 7) % 48);
            for (size_t k = 0; k < 8; ++k) {
              in.prefix_hashes.push_back(pool[(base + k) % kPoolBlocks]);
            }
            (void)eng.upsert_session(std::move(in));
          }
          ++iter;
        }
      });
    }

    // 2 readers querying ref counts and joint query
    for (int r = 0; r < 2; ++r) {
      ths.emplace_back([&, r]() {
        uint64_t iter = 0;
        while (!stop.load(std::memory_order_relaxed)) {
          (void)eng.get_block_ref_counts("tsan-m", {pool[iter % kPoolBlocks],
                                                    pool[(iter + 1) % kPoolBlocks]});
          QueryByHashRequest q;
          q.model_spec = "tsan-m";
          q.session_id = prefixed_id("ts-", (iter + static_cast<uint64_t>(r)) % 32);
          q.seq_hashes = {pool[0]};
          (void)eng.query_by_hash(q);
          ++iter;
        }
      });
    }

    // 1 drainer consuming bounded zero-ref hint queue concurrently
    ths.emplace_back([&]() {
      while (!stop.load(std::memory_order_relaxed)) {
        (void)eng.drain_zero_ref(64, "tsan-m");
      }
    });

    std::this_thread::sleep_for(std::chrono::milliseconds(300));
    stop.store(true, std::memory_order_release);
    for (auto& th : ths) th.join();

    // Cleanly delete every session_id and assert ZERO ref leak!
    for (int s = 0; s < 32; ++s) {
      (void)eng.delete_session(prefixed_id("ts-", s));
    }
    const auto st_end = eng.stats();
    EXPECT_EQ(st_end.active_sessions, 0U);
    EXPECT_EQ(st_end.referenced_blocks, 0U);
    const auto final_counts = eng.get_block_ref_counts("tsan-m", pool);
    for (uint32_t c : final_counts) {
      EXPECT_EQ(c, 0U);
    }
  }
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
      {"inline_dead_slot_overwrite", test_inline_dead_slot_overwrite},
      {"instance_directory_cow_aba_and_persistence", test_instance_directory_cow_aba_and_persistence},
      {"model_spec_isolation_and_query_semantics", test_model_spec_isolation_and_query_semantics},
      {"pool_remove_and_pool_status", test_pool_remove_and_pool_status},
      {"ttl_clock_eviction_and_gc", test_ttl_clock_eviction_and_gc},
      {"http_api_end_to_end", test_http_api_end_to_end},
      {"tls_snapshot_isolation_and_refresh", test_tls_snapshot_isolation_and_refresh},
      {"openssl_sha256_multithread_parity", test_openssl_sha256_multithread_parity},
      {"concurrent_stress_tsan", test_concurrent_stress_tsan},
      {"p0_p1_regressions", test_p0_p1_regressions},
      {"session_table_and_http_api", test_session_table_and_http_api},
      {"block_ref_table_compact_merge_ttl_eviction_and_drain",
       test_block_ref_table_compact_merge_ttl_eviction_and_drain},
      {"block_ref_table_http_and_concurrent_tsan",
       test_block_ref_table_http_and_concurrent_tsan},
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
