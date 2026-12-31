#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdlib>
#include <cstring>
#include <iomanip>
#include <iostream>
#include <limits>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#include "httplib.h"
#include "kvcm_index/hasher.h"
#include "kvcm_index/http_server.h"
#include "kvcm_index/index_engine.h"
#include "kvcm_index/zmq_subscriber.h"
#include "nlohmann/json.hpp"

using namespace kvcm::index;
using json = nlohmann::json;

namespace {

struct BenchConfig {
  size_t num_chunks = 1000000;
  size_t num_hbm_chunks = 100000;
  size_t num_shards = 256;
  size_t num_sessions = 100000;
  size_t session_shards = 64;
  size_t num_instances = 8;
  size_t blocks_per_req = 32;  // 32 * 128 = 4096 tokens
  uint32_t block_size = 128;
  size_t http_threads = 16;
  int duration_sec = 3;
  std::vector<int> concurrencies = {1, 4, 8, 16};
  std::string mode = "all";  // all | rss | engine | http | churn | session | zmq
};

std::string prefixed_id(const char* prefix, uint64_t n) {
  std::string out(prefix);
  out += std::to_string(n);
  return out;
}

std::vector<int> parse_csv_ints(const std::string& s) {
  std::vector<int> out;
  std::stringstream ss(s);
  std::string item;
  while (std::getline(ss, item, ',')) {
    if (!item.empty()) out.push_back(std::stoi(item));
  }
  return out;
}

double percentile_ms(std::vector<double>& samples_us, double p) {
  if (samples_us.empty()) return 0.0;
  std::sort(samples_us.begin(), samples_us.end());
  const size_t idx = std::min(
      samples_us.size() - 1,
      static_cast<size_t>(std::floor(p * static_cast<double>(samples_us.size()))));
  return samples_us[idx] / 1000.0;
}

Digest32 synth_digest(uint64_t idx) noexcept {
  auto sm64 = [](uint64_t x) noexcept {
    x += 0x9E3779B97F4A7C15ULL;
    x = (x ^ (x >> 30)) * 0xBF58476D1CE4E5B9ULL;
    x = (x ^ (x >> 27)) * 0x94D049BB133111EBULL;
    return x ^ (x >> 31);
  };
  Digest32 d;
  uint64_t words[4] = {sm64(idx * 4 + 1), sm64(idx * 4 + 2),
                       sm64(idx * 4 + 3), sm64(idx * 4 + 4)};
  std::memcpy(d.bytes.data(), words, 32);
  return d;
}

struct LatencyReport {
  double qps = 0.0;
  double p50_ms = 0.0;
  double p95_ms = 0.0;
  double p99_ms = 0.0;
  uint64_t total_reqs = 0;
  uint64_t errors = 0;
};

LatencyReport run_http_workload(int port, const std::string& path,
                                const std::string& payload,
                                int concurrency, int duration_sec) {
  std::atomic<bool> stop{false};
  std::atomic<uint64_t> ok_count{0};
  std::atomic<uint64_t> err_count{0};
  std::vector<std::vector<double>> thread_samples(static_cast<size_t>(concurrency));

  const auto start = std::chrono::steady_clock::now();
  std::vector<std::thread> workers;
  workers.reserve(static_cast<size_t>(concurrency));

  for (int c = 0; c < concurrency; ++c) {
    workers.emplace_back([&, c]() {
      httplib::Client cli("127.0.0.1", port);
      cli.set_tcp_nodelay(true);
      cli.set_keep_alive(true);
      cli.set_connection_timeout(5);
      cli.set_read_timeout(10);
      auto& local = thread_samples[static_cast<size_t>(c)];
      local.reserve(32768);

      while (!stop.load(std::memory_order_relaxed)) {
        const auto t0 = std::chrono::steady_clock::now();
        auto res = cli.Post(path, payload, "application/json");
        const auto t1 = std::chrono::steady_clock::now();
        if (res && res->status == 200) {
          ok_count.fetch_add(1, std::memory_order_relaxed);
          local.push_back(std::chrono::duration<double, std::micro>(t1 - t0).count());
        } else {
          err_count.fetch_add(1, std::memory_order_relaxed);
        }
      }
    });
  }

  std::this_thread::sleep_for(std::chrono::seconds(duration_sec));
  stop.store(true, std::memory_order_release);
  for (auto& w : workers) w.join();
  const double elapsed_s =
      std::chrono::duration<double>(std::chrono::steady_clock::now() - start).count();

  std::vector<double> all;
  size_t total_samples = 0;
  for (const auto& s : thread_samples) total_samples += s.size();
  all.reserve(total_samples);
  for (const auto& s : thread_samples) all.insert(all.end(), s.begin(), s.end());

  LatencyReport rep;
  rep.total_reqs = ok_count.load();
  rep.errors = err_count.load();
  rep.qps = static_cast<double>(rep.total_reqs) / std::max(elapsed_s, 1e-6);
  rep.p50_ms = percentile_ms(all, 0.50);
  rep.p95_ms = percentile_ms(all, 0.95);
  rep.p99_ms = percentile_ms(all, 0.99);
  return rep;
}

void run_zmq_decode_ingest_benchmark(const BenchConfig& cfg) {
  std::cout << "\n=== [6] ZMQ KV Event Decode + HbmTable Ingest Benchmark ===\n";
  IndexEngine::Config eng_cfg;
  eng_cfg.enable_background_gc = false;
  eng_cfg.model_defaults.num_shards = cfg.num_shards;
  IndexEngine eng(eng_cfg);
  eng.register_model_spec(ModelSpecConfig{"zmq-bench", "qwen3", "bf16", cfg.block_size,
                                          "vllm-none-hash", cfg.num_shards, 0, 0});
  eng.register_instance("gpu-0", "inc-1");

  // Build realistic 16-block msgpack EventBatch (32B SHA-256 binary hashes, vLLM tagged-array).
  constexpr size_t kBlocksPerBatch = 16;
  json hash_arr = json::array();
  for (size_t i = 0; i < kBlocksPerBatch; ++i) {
    const Digest32 d = synth_digest(7700000 + i);
    hash_arr.push_back(json::binary_t(std::vector<uint8_t>(d.bytes.begin(), d.bytes.end())));
  }
  json batch_msg = json::array({
      1700000000.0,
      json::array({
          json::array({"BlockStored", hash_arr, nullptr, json::array(),
                       static_cast<int>(cfg.block_size), nullptr, "GPU"}),
      }),
      0,
      "pub-bench",
  });
  const std::vector<uint8_t> payload = json::to_msgpack(batch_msg);

  DualKeyMap dk(65536);
  HbmEventSink sink;
  sink.on_stored = [&](const std::string& ms, const std::string& inst,
                       const std::vector<Digest32>& ds) {
    HbmEventsInput ev;
    ev.model_spec = ms;
    ev.instance_name = inst;
    ev.stored = ds;
    eng.apply_hbm_events(ev);
  };

  constexpr size_t kIters = 20000;
  const auto t0 = std::chrono::steady_clock::now();
  uint64_t total_blocks = 0;
  for (size_t i = 0; i < kIters; ++i) {
    const auto dec = decode_kv_event_batch(payload.data(), payload.size());
    const auto ap = apply_decoded_batch(dec, "zmq-bench", "gpu-0", cfg.block_size, dk, sink);
    total_blocks += ap.blocks_stored;
  }
  const double sec =
      std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count();
  std::cout << std::fixed << std::setprecision(1)
            << "  1-thread msgpack decode + HbmTable apply (" << kBlocksPerBatch
            << " blocks/batch, payload=" << payload.size() << " B):\n"
            << "  batches/s=" << (static_cast<double>(kIters) / sec)
            << " | blocks/s=" << (static_cast<double>(total_blocks) / sec)
            << " | avg=" << std::setprecision(2) << (sec * 1e6 / static_cast<double>(kIters))
            << " us/batch\n";
}

void run_churn_aba_stress(size_t num_shards) {
  std::cout << "\n=== [4] Dynamic Scaling + Restart ABA + Concurrent Churn Stress ===\n";
  IndexEngine::Config cfg;
  cfg.enable_background_gc = true;
  cfg.gc_interval_ms = 10;
  cfg.gc_batch_size = 64;
  cfg.model_defaults.num_shards = num_shards;
  IndexEngine eng(cfg);

  constexpr int kInitialInst = 16;
  for (int i = 0; i < kInitialInst; ++i) {
    eng.register_instance(prefixed_id("worker-", static_cast<uint64_t>(i)), "inc-0");
  }

  constexpr size_t kHotKeys = 4096;
  std::vector<Digest32> keys(kHotKeys);
  for (size_t i = 0; i < kHotKeys; ++i) keys[i] = synth_digest(9000000 + i);

  for (int i = 0; i < 8; ++i) {
    eng.batch_mark_ready("churn", prefixed_id("worker-", static_cast<uint64_t>(i)), "inc-0", 0,
                         keys);
  }
  const auto st_before = eng.stats();
  std::cout << "  Pre-churn overflow_chunks=" << st_before.overflow_chunks
            << " inline_chunks=" << st_before.inline_chunks << "\n";

  std::atomic<bool> stop{false};
  std::atomic<uint64_t> queries{0};
  std::atomic<uint64_t> aba_violations{0};
  std::atomic<uint64_t> stale_writes_rejected{0};

  std::vector<std::thread> threads;
  for (int r = 0; r < 4; ++r) {
    threads.emplace_back([&, r]() {
      QueryByHashRequest req;
      req.model_spec = "churn";
      req.include_fetch_segments = (r % 2 == 0);
      req.seq_hashes.assign(keys.begin(), keys.begin() + 32);
      for (int i = 0; i < 8; ++i) {
        req.candidates.push_back({prefixed_id("worker-", static_cast<uint64_t>(i)), ""});
      }
      while (!stop.load(std::memory_order_relaxed)) {
        auto qr = eng.query_by_hash(req);
        for (const auto& c : qr.candidates) {
          if (c.local_dram_prefix_tokens > c.fillable_prefix_tokens) {
            aba_violations.fetch_add(1, std::memory_order_relaxed);
          }
        }
        queries.fetch_add(1, std::memory_order_relaxed);
      }
    });
  }

  threads.emplace_back([&]() {
    std::vector<uint32_t> dead_ids;
    for (int i = 0; i < 6; ++i) {
      auto reg = eng.register_instance(prefixed_id("worker-", static_cast<uint64_t>(i)), "inc-1");
      if (reg.replaced_inst_id != 0) dead_ids.push_back(reg.replaced_inst_id);
    }
    while (!stop.load(std::memory_order_relaxed)) {
      for (uint32_t dead_id : dead_ids) {
        auto res = eng.batch_mark_ready("churn", "", "", dead_id,
                                        {keys[0], keys[1], keys[2], keys[3]});
        stale_writes_rejected.fetch_add(res.skipped_dead, std::memory_order_relaxed);
        if (res.applied > 0) aba_violations.fetch_add(res.applied, std::memory_order_relaxed);
      }
      std::this_thread::sleep_for(std::chrono::milliseconds(1));
    }
  });

  std::this_thread::sleep_for(std::chrono::seconds(2));
  stop.store(true, std::memory_order_release);
  for (auto& th : threads) th.join();

  for (size_t s = 0; s < num_shards * 4; ++s) eng.run_gc_step(256);
  const auto st_after = eng.stats();
  std::cout << "  Queries=" << queries.load()
            << " stale_writes_rejected=" << stale_writes_rejected.load()
            << " aba_violations=" << aba_violations.load() << "\n"
            << "  Post-GC inline_chunks=" << st_after.inline_chunks
            << " overflow_chunks=" << st_after.overflow_chunks
            << " gc_pruned_inst_refs=" << st_after.gc_pruned_inst_refs
            << " gc_shrunk_overflows=" << st_after.gc_shrunk_overflows << "\n";
  if (aba_violations.load() != 0) std::exit(1);
}

void run_session_benchmark(const BenchConfig& cfg) {
  std::cout << "\n=== [5] SessionTable + BlockRefTable Memory, Concurrent R/W & Joint Query ===\n";
  uint64_t rss_before = 0, vm_before = 0;
  read_process_memory_bytes(rss_before, vm_before);

  IndexEngine::Config eng_cfg;
  eng_cfg.enable_background_gc = false;
  eng_cfg.model_defaults.num_shards = cfg.num_shards;
  eng_cfg.model_defaults.block_size = cfg.block_size;
  eng_cfg.sessions.num_shards = cfg.session_shards;
  eng_cfg.sessions.max_sessions = std::max<size_t>(cfg.num_sessions * 2, 1024);
  eng_cfg.sessions.default_ttl_sec = 3600;
  eng_cfg.block_refs.num_shards = cfg.session_shards;
  eng_cfg.hotness.size_bytes = 65536;  // isolate session RSS from 8MiB sketch
  IndexEngine eng(eng_cfg);

  eng.register_model_spec(ModelSpecConfig{"bench-s", "deepseek", "bf16", cfg.block_size,
                                          "vllm-none-hash", cfg.num_shards, 0, 0});
  std::vector<CandidateInput> cands;
  for (size_t i = 0; i < cfg.num_instances; ++i) {
    const std::string name = prefixed_id("inst-", i);
    eng.register_instance(name, "inc-1");
    cands.push_back({name, "inc-1"});
  }
  std::vector<Digest32> query_digests;
  query_digests.reserve(cfg.blocks_per_req);
  for (size_t i = 0; i < cfg.blocks_per_req; ++i) query_digests.push_back(synth_digest(i + 100));
  for (size_t i = 0; i < std::min<size_t>(cfg.num_instances, 4); ++i) {
    eng.batch_mark_ready("bench-s", prefixed_id("inst-", i), "inc-1", 0, query_digests);
  }

  const Digest32 shared0 = query_digests[0];
  const Digest32 shared1 = query_digests[1];
  const auto t_fill0 = std::chrono::steady_clock::now();
  for (size_t i = 0; i < cfg.num_sessions; ++i) {
    SessionTable::UpsertInput in;
    in.session_id = prefixed_id("sess-", i);
    in.model_spec = "bench-s";
    in.last_instance_name = prefixed_id("inst-", i % cfg.num_instances);
    in.state = SessionState::kActive;
    in.eta_ms = 50;
    in.reuse_prob = 0.8f;
    in.prefix_hashes = {shared0, shared1, synth_digest(5000000 + i * 2),
                        synth_digest(5000000 + i * 2 + 1)};
    eng.upsert_session(std::move(in));
  }
  const double fill_sec =
      std::chrono::duration<double>(std::chrono::steady_clock::now() - t_fill0).count();
  uint64_t rss_after = 0, vm_after = 0;
  read_process_memory_bytes(rss_after, vm_after);
  const auto st = eng.stats();
  const double delta_mib =
      static_cast<double>(rss_after > rss_before ? rss_after - rss_before : 0) / (1024.0 * 1024.0);
  const double bytes_per_sess =
      (st.active_sessions > 0 && rss_after > rss_before)
          ? static_cast<double>(rss_after - rss_before) / static_cast<double>(st.active_sessions)
          : 0.0;

  std::cout << std::fixed << std::setprecision(2)
            << "  active_sessions=" << st.active_sessions
            << " referenced_blocks=" << st.referenced_blocks
            << " (shards=" << cfg.session_shards << ", fill=" << fill_sec << "s)"
            << " | RSS delta=" << delta_mib << " MiB"
            << " | net bytes/session=" << bytes_per_sess << " B/session\n"
            << std::left << std::setw(28) << "Workload"
            << std::right << std::setw(6) << "Conc"
            << std::setw(12) << "QPS"
            << std::setw(10) << "P50(ms)"
            << std::setw(10) << "P95(ms)"
            << std::setw(10) << "P99(ms)" << "\n";

  auto run_engine_case = [&](const std::string& label, auto&& fn) {
    for (int conc : cfg.concurrencies) {
      std::atomic<bool> stop{false};
      std::atomic<uint64_t> ops{0};
      std::vector<std::vector<double>> samples(static_cast<size_t>(conc));
      const auto t_start = std::chrono::steady_clock::now();
      std::vector<std::thread> ths;
      for (int c = 0; c < conc; ++c) {
        ths.emplace_back([&, c]() {
          auto& loc = samples[static_cast<size_t>(c)];
          loc.reserve(65536);
          uint64_t iter = 0;
          while (!stop.load(std::memory_order_relaxed)) {
            const auto t0 = std::chrono::steady_clock::now();
            fn(c, iter);
            const auto t1 = std::chrono::steady_clock::now();
            ops.fetch_add(1, std::memory_order_relaxed);
            loc.push_back(std::chrono::duration<double, std::micro>(t1 - t0).count());
            ++iter;
          }
        });
      }
      std::this_thread::sleep_for(std::chrono::seconds(std::max(1, cfg.duration_sec)));
      stop.store(true, std::memory_order_release);
      for (auto& th : ths) th.join();
      const double sec =
          std::chrono::duration<double>(std::chrono::steady_clock::now() - t_start).count();
      std::vector<double> all;
      for (const auto& s : samples) all.insert(all.end(), s.begin(), s.end());
      std::cout << std::left << std::setw(28) << label
                << std::right << std::setw(6) << conc
                << std::setw(12) << std::setprecision(1) << (static_cast<double>(ops.load()) / sec)
                << std::setw(10) << std::setprecision(3) << percentile_ms(all, 0.50)
                << std::setw(10) << percentile_ms(all, 0.95)
                << std::setw(10) << percentile_ms(all, 0.99) << "\n";
    }
  };

  run_engine_case("session_get (O(1))", [&](int c, uint64_t iter) {
    const size_t idx = (static_cast<size_t>(c) * 1009U + iter) % cfg.num_sessions;
    auto r = eng.get_session(prefixed_id("sess-", idx));
    (void)r.last_instance_live;
  });
  run_engine_case("session_upsert (compact)", [&](int c, uint64_t iter) {
    const size_t idx = (static_cast<size_t>(c) * 1009U + iter) % cfg.num_sessions;
    SessionTable::UpsertInput in;
    in.session_id = prefixed_id("sess-", idx);
    in.model_spec = "bench-s";
    in.last_instance_name = "inst-0";
    in.state = SessionState::kActive;
    in.eta_ms = 50;
    in.reuse_prob = 0.8f;
    in.prefix_hashes = {shared0, shared1, synth_digest(5000000 + idx * 2),
                        synth_digest(8000000 + (idx * 2 + (iter & 1U)))};
    auto r = eng.upsert_session(std::move(in));
    (void)r.prefix_len;
  });
  run_engine_case("block_ref_counts (32)", [&](int, uint64_t) {
    auto r = eng.get_block_ref_counts("bench-s", query_digests);
    (void)r.size();
  });
  run_engine_case("query_by_hash+session", [&](int c, uint64_t iter) {
    const size_t idx = (static_cast<size_t>(c) * 1009U + iter) % cfg.num_sessions;
    QueryByHashRequest qh;
    qh.decision_id = "d";
    qh.model_spec = "bench-s";
    qh.candidates = cands;
    qh.include_fetch_segments = false;
    qh.seq_hashes = query_digests;
    qh.session_id = prefixed_id("sess-", idx);
    auto r = eng.query_by_hash(qh);
    (void)r.pool_prefix_tokens;
  });
}

void print_usage(const char* prog) {
  std::cout << "Usage: " << prog << " [options]\n"
            << "  --chunks <n>           Number of prefilled ChunkTable rows (default: 1000000)\n"
            << "  --hbm-chunks <n>       Number of prefilled HbmTable rows (default: 100000)\n"
            << "  --shards <pow2>        Shards per table (default: 256)\n"
            << "  --sessions <n>         Number of prefilled sessions (default: 100000)\n"
            << "  --session-shards <p2>  Shards for SessionTable (default: 64)\n"
            << "  --instances <n>        Number of candidate instances (default: 8)\n"
            << "  --blocks-per-req <n>   Blocks per query request (default: 32)\n"
            << "  --http-threads <n>     HTTP server threads (default: 16)\n"
            << "  --duration-sec <n>     Seconds per concurrency test (default: 3)\n"
            << "  --concurrencies <csv>  Concurrency list (default: 1,4,8,16)\n"
            << "  --mode <m>             all | rss | engine | http | churn | session | zmq (default: all)\n";
}

}  // namespace

int main(int argc, char** argv) {
  BenchConfig cfg;
  auto parse_u64 = [](const std::string& flag, const std::string& val, uint64_t min_v,
                      uint64_t max_v) -> uint64_t {
    if (val.empty()) throw std::invalid_argument("empty value for " + flag);
    for (char c : val) {
      if (c < '0' || c > '9') {
        throw std::invalid_argument("invalid integer for " + flag + ": " + val);
      }
    }
    size_t pos = 0;
    const unsigned long long parsed = std::stoull(val, &pos, 10);
    if (pos != val.size() || parsed < min_v || parsed > max_v) {
      throw std::invalid_argument("value out of range for " + flag + ": " + val);
    }
    return static_cast<uint64_t>(parsed);
  };
  try {
    for (int i = 1; i < argc; ++i) {
      const std::string arg = argv[i];
      auto need_val = [&](const std::string& flag) -> std::string {
        if (i + 1 >= argc) throw std::invalid_argument("missing value for " + flag);
        return argv[++i];
      };
      if (arg == "-h" || arg == "--help") {
        print_usage(argv[0]);
        return 0;
      } else if (arg == "--chunks") {
        cfg.num_chunks = static_cast<size_t>(
            parse_u64(arg, need_val(arg), 1, std::numeric_limits<size_t>::max()));
      } else if (arg == "--hbm-chunks") {
        cfg.num_hbm_chunks = static_cast<size_t>(
            parse_u64(arg, need_val(arg), 0, std::numeric_limits<size_t>::max()));
      } else if (arg == "--shards") {
        cfg.num_shards = static_cast<size_t>(parse_u64(arg, need_val(arg), 1, kMaxShards));
        if ((cfg.num_shards & (cfg.num_shards - 1)) != 0) {
          throw std::invalid_argument("--shards must be a power of 2");
        }
      } else if (arg == "--sessions") {
        cfg.num_sessions = static_cast<size_t>(
            parse_u64(arg, need_val(arg), 1, std::numeric_limits<size_t>::max()));
      } else if (arg == "--session-shards") {
        cfg.session_shards =
            static_cast<size_t>(parse_u64(arg, need_val(arg), 1, kMaxSessionShards));
        if ((cfg.session_shards & (cfg.session_shards - 1)) != 0) {
          throw std::invalid_argument("--session-shards must be a power of 2");
        }
      } else if (arg == "--instances") {
        cfg.num_instances = static_cast<size_t>(parse_u64(arg, need_val(arg), 1, 1000000));
      } else if (arg == "--blocks-per-req") {
        cfg.blocks_per_req = static_cast<size_t>(parse_u64(arg, need_val(arg), 1, 1000000));
      } else if (arg == "--http-threads") {
        cfg.http_threads = static_cast<size_t>(parse_u64(arg, need_val(arg), 1, 4096));
      } else if (arg == "--duration-sec") {
        cfg.duration_sec = static_cast<int>(parse_u64(arg, need_val(arg), 1, 86400));
      } else if (arg == "--concurrencies") {
        cfg.concurrencies = parse_csv_ints(need_val(arg));
        if (cfg.concurrencies.empty()) throw std::invalid_argument("--concurrencies empty");
      } else if (arg == "--mode") {
        cfg.mode = need_val(arg);
      } else {
        throw std::invalid_argument("unknown arg: " + arg);
      }
    }
  } catch (const std::exception& e) {
    std::cerr << "Error: " << e.what() << "\n";
    print_usage(argv[0]);
    return 2;
  }

  std::cout << "=== KVCM C++ Shared-Pool Index Benchmark (3-Tier + Telemetry + Hotness + ZMQ) ===\n"
            << "chunks=" << cfg.num_chunks
            << " hbm_chunks=" << cfg.num_hbm_chunks
            << " shards=" << cfg.num_shards
            << " instances=" << cfg.num_instances
            << " blocks/req=" << cfg.blocks_per_req
            << " sizeof(ChunkRow)=" << sizeof(ChunkRow) << "B"
            << " sizeof(HbmRow)=" << sizeof(HbmRow) << "B"
            << " zmq=" << (ZmqKvEventSubscriber::compiled_with_zmq() ? "on" : "off") << "\n";

  if (cfg.mode == "churn") {
    run_churn_aba_stress(cfg.num_shards);
    return 0;
  }
  if (cfg.mode == "session") {
    run_session_benchmark(cfg);
    return 0;
  }
  if (cfg.mode == "zmq") {
    run_zmq_decode_ingest_benchmark(cfg);
    return 0;
  }

  uint64_t rss_start = 0, vm_start = 0;
  read_process_memory_bytes(rss_start, vm_start);

  IndexEngine::Config eng_cfg;
  eng_cfg.enable_background_gc = false;
  eng_cfg.model_defaults.num_shards = cfg.num_shards;
  eng_cfg.model_defaults.block_size = cfg.block_size;
  IndexEngine eng(eng_cfg);

  uint64_t rss_after_init = 0, vm_after_init = 0;
  read_process_memory_bytes(rss_after_init, vm_after_init);

  eng.register_model_spec(ModelSpecConfig{"bench", "deepseek", "bf16", cfg.block_size,
                                          "vllm-none-hash", cfg.num_shards, 0, 0});
  std::vector<TelemetryUpdateItem> tel_items;
  for (size_t i = 0; i < cfg.num_instances; ++i) {
    const std::string name = prefixed_id("inst-", i);
    eng.register_instance(name, "inc-1");
    TelemetryUpdateItem ti;
    ti.instance_name = name;
    ti.incarnation = "inc-1";
    ti.waiting_prefill_tokens = static_cast<uint32_t>(i * 1024);
    ti.estimated_queue_ms = static_cast<uint32_t>(i * 8);
    ti.hbm_kv_usage_ratio = 0.45f;
    ti.nic_egress_util = 0.30f;
    tel_items.push_back(std::move(ti));
  }
  eng.update_telemetry(tel_items);

  std::vector<int64_t> query_tokens(cfg.blocks_per_req * cfg.block_size);
  for (size_t i = 0; i < query_tokens.size(); ++i) {
    query_tokens[i] = static_cast<int64_t>(i % 65536);
  }
  const auto query_digests =
      VllmChainHasher::hash_chain(query_tokens, cfg.block_size, "vllm-none-hash");

  const auto fill_t0 = std::chrono::steady_clock::now();
  constexpr size_t kBatch = 8192;
  std::vector<Digest32> batch;
  batch.reserve(kBatch);
  for (size_t base = 0; base < cfg.num_chunks; base += kBatch) {
    const size_t end = std::min(base + kBatch, cfg.num_chunks);
    batch.clear();
    for (size_t i = base; i < end; ++i) batch.push_back(synth_digest(i));
    const size_t i0 = (base / kBatch) % cfg.num_instances;
    const size_t i1 = (i0 + 1) % cfg.num_instances;
    eng.batch_mark_ready("bench", prefixed_id("inst-", i0), "inc-1", 0, batch);
    eng.batch_mark_ready("bench", prefixed_id("inst-", i1), "inc-1", 0, batch);
  }
  for (size_t i = 0; i < std::min<size_t>(cfg.num_instances, 4); ++i) {
    eng.batch_mark_ready("bench", prefixed_id("inst-", i), "inc-1", 0, query_digests);
  }
  const double fill_sec =
      std::chrono::duration<double>(std::chrono::steady_clock::now() - fill_t0).count();

  uint64_t rss_after_chunk = 0, vm_after_chunk = 0;
  read_process_memory_bytes(rss_after_chunk, vm_after_chunk);

  // Fill HbmTable rows and measure exact HbmTable RSS delta.
  const auto hbm_t0 = std::chrono::steady_clock::now();
  for (size_t base = 0; base < cfg.num_hbm_chunks; base += kBatch) {
    const size_t end = std::min(base + kBatch, cfg.num_hbm_chunks);
    batch.clear();
    for (size_t i = base; i < end; ++i) batch.push_back(synth_digest(i));
    HbmEventsInput ev;
    ev.model_spec = "bench";
    ev.instance_name = prefixed_id("inst-", (base / kBatch) % cfg.num_instances);
    ev.incarnation = "inc-1";
    ev.stored = batch;
    eng.apply_hbm_events(ev);
  }
  {
    HbmEventsInput ev;
    ev.model_spec = "bench";
    ev.instance_name = "inst-0";
    ev.incarnation = "inc-1";
    ev.stored = query_digests;
    eng.apply_hbm_events(ev);
  }
  const double hbm_fill_sec =
      std::chrono::duration<double>(std::chrono::steady_clock::now() - hbm_t0).count();

  uint64_t rss_after_hbm = 0, vm_after_hbm = 0;
  read_process_memory_bytes(rss_after_hbm, vm_after_hbm);
  const auto st = eng.stats();
  const double sketch_mib = static_cast<double>(st.hotness_sketch_bytes) / (1024.0 * 1024.0);
  const double chunk_delta_mib =
      static_cast<double>(rss_after_chunk > rss_after_init ? rss_after_chunk - rss_after_init : 0) /
      (1024.0 * 1024.0);
  const double hbm_delta_mib =
      static_cast<double>(rss_after_hbm > rss_after_chunk ? rss_after_hbm - rss_after_chunk : 0) /
      (1024.0 * 1024.0);
  const double bytes_per_chunk =
      (st.total_chunks > 0 && rss_after_chunk > rss_after_init)
          ? static_cast<double>(rss_after_chunk - rss_after_init) /
                static_cast<double>(st.total_chunks)
          : 0.0;
  const double bytes_per_hbm =
      (st.hbm_total_chunks > 0 && rss_after_hbm > rss_after_chunk)
          ? static_cast<double>(rss_after_hbm - rss_after_chunk) /
                static_cast<double>(st.hbm_total_chunks)
          : 0.0;

  std::cout << std::fixed << std::setprecision(2);
  std::cout << "\n=== [1] Memory Cost Bill (RSS Breakdown) ===\n"
            << "  HotnessSketch fixed=" << sketch_mib << " MiB"
            << " | Telemetry instances=" << st.telemetry_instances << "\n"
            << "  ChunkTable: rows=" << st.total_chunks << " (fill=" << fill_sec << "s)"
            << " | RSS delta=" << chunk_delta_mib << " MiB"
            << " | net=" << bytes_per_chunk << " B/row\n"
            << "  HbmTable:   rows=" << st.hbm_total_chunks << " (fill=" << hbm_fill_sec << "s)"
            << " | RSS delta=" << hbm_delta_mib << " MiB"
            << " | net=" << bytes_per_hbm << " B/row\n"
            << "  Process total RSS=" << (static_cast<double>(rss_after_hbm) / (1024.0 * 1024.0))
            << " MiB\n";

  if (cfg.mode == "rss") return 0;

  std::vector<CandidateInput> cands;
  json cands_json = json::array();
  for (size_t i = 0; i < cfg.num_instances; ++i) {
    const std::string name = prefixed_id("inst-", i);
    cands.push_back({name, "inc-1"});
    cands_json.push_back({{"instance_name", name}, {"incarnation", "inc-1"}});
  }

  if (cfg.mode == "all" || cfg.mode == "engine") {
    std::cout << "\n=== [2] In-Process C++ Engine 3-Tier Query & Write Throughput ===\n"
              << std::left << std::setw(30) << "Workload"
              << std::right << std::setw(6) << "Conc"
              << std::setw(12) << "QPS"
              << std::setw(10) << "P50(ms)"
              << std::setw(10) << "P95(ms)"
              << std::setw(10) << "P99(ms)" << "\n";

    auto bench_direct = [&](const std::string& label, bool by_tokens, bool segs,
                            bool tel_and_hot) {
      for (int conc : cfg.concurrencies) {
        std::atomic<bool> stop{false};
        std::atomic<uint64_t> ops{0};
        std::vector<std::vector<double>> samples(static_cast<size_t>(conc));
        const auto t_start = std::chrono::steady_clock::now();
        std::vector<std::thread> ths;
        for (int c = 0; c < conc; ++c) {
          ths.emplace_back([&, c]() {
            QueryByHashRequest qh;
            qh.decision_id = "d";
            qh.model_spec = "bench";
            qh.candidates = cands;
            qh.include_fetch_segments = segs;
            qh.include_telemetry = tel_and_hot;
            qh.include_hotness = tel_and_hot;
            qh.record_hotness = tel_and_hot;
            qh.seq_hashes = query_digests;

            QueryByTokensRequest qt;
            qt.decision_id = "d";
            qt.model_spec = "bench";
            qt.candidates = cands;
            qt.include_fetch_segments = segs;
            qt.include_telemetry = tel_and_hot;
            qt.include_hotness = tel_and_hot;
            qt.record_hotness = tel_and_hot;
            qt.token_ids = query_tokens;

            auto& loc = samples[static_cast<size_t>(c)];
            loc.reserve(65536);
            while (!stop.load(std::memory_order_relaxed)) {
              const auto t0 = std::chrono::steady_clock::now();
              if (by_tokens) {
                auto r = eng.query_by_tokens(qt);
                (void)r.pool_prefix_tokens;
              } else {
                auto r = eng.query_by_hash(qh);
                (void)r.pool_prefix_tokens;
              }
              const auto t1 = std::chrono::steady_clock::now();
              ops.fetch_add(1, std::memory_order_relaxed);
              loc.push_back(std::chrono::duration<double, std::micro>(t1 - t0).count());
            }
          });
        }
        std::this_thread::sleep_for(std::chrono::seconds(std::max(1, cfg.duration_sec)));
        stop.store(true, std::memory_order_release);
        for (auto& th : ths) th.join();
        const double sec =
            std::chrono::duration<double>(std::chrono::steady_clock::now() - t_start).count();
        std::vector<double> all;
        for (const auto& s : samples) all.insert(all.end(), s.begin(), s.end());
        std::cout << std::left << std::setw(30) << label
                  << std::right << std::setw(6) << conc
                  << std::setw(12) << std::setprecision(1) << (static_cast<double>(ops.load()) / sec)
                  << std::setw(10) << std::setprecision(3) << percentile_ms(all, 0.50)
                  << std::setw(10) << percentile_ms(all, 0.95)
                  << std::setw(10) << percentile_ms(all, 0.99) << "\n";
      }
    };

    bench_direct("query_by_hash (3tier+tel+hot)", false, false, true);
    bench_direct("query_by_hash (3tier+segs)", false, true, true);
    bench_direct("query_tokens (3tier+tel+hot)", true, false, true);
  }

  if (cfg.mode == "all" || cfg.mode == "http") {
    HttpServerConfig hcfg;
    hcfg.host = "127.0.0.1";
    hcfg.port = 0;
    hcfg.threads = cfg.http_threads;
    IndexHttpServer srv(eng, hcfg);
    const int port = srv.bind();
    if (port < 0) return 1;
    std::thread srv_thread([&]() { srv.listen_after_bind(); });

    json hashes_json = json::array();
    for (const auto& d : query_digests) hashes_json.push_back(d.to_hex());

    const std::string p_hash_full = json{
        {"decision_id", "b1"},
        {"model_spec", "bench"},
        {"candidates", cands_json},
        {"include_fetch_segments", false},
        {"include_telemetry", true},
        {"include_hotness", true},
        {"seq_hashes", hashes_json},
    }.dump();
    const std::string p_hash_segs = json{
        {"decision_id", "b2"},
        {"model_spec", "bench"},
        {"candidates", cands_json},
        {"include_fetch_segments", true},
        {"include_telemetry", true},
        {"include_hotness", true},
        {"seq_hashes", hashes_json},
    }.dump();
    const std::string p_hbm_ev = json{
        {"model_spec", "bench"},
        {"instance_name", "inst-0"},
        {"incarnation", "inc-1"},
        {"stored", hashes_json},
    }.dump();

    std::cout << "\n=== [3] HTTP/1.1 Keep-Alive 3-Tier Benchmark (threads=" << cfg.http_threads
              << ") ===\n"
              << std::left << std::setw(30) << "Endpoint"
              << std::right << std::setw(6) << "Conc"
              << std::setw(12) << "QPS"
              << std::setw(10) << "P50(ms)"
              << std::setw(10) << "P95(ms)"
              << std::setw(10) << "P99(ms)"
              << std::setw(8) << "Errs" << "\n";

    struct HttpCase {
      const char* name;
      const char* path;
      const std::string* payload;
    };
    const HttpCase cases[] = {
        {"/query_by_hash (3tier+tel)", "/query_by_hash", &p_hash_full},
        {"/query_by_hash (3tier+segs)", "/query_by_hash", &p_hash_segs},
        {"/hbm/events (32 stored)", "/hbm/events", &p_hbm_ev},
    };
    for (const auto& hc : cases) {
      for (int conc : cfg.concurrencies) {
        const auto rep = run_http_workload(port, hc.path, *hc.payload, conc, cfg.duration_sec);
        std::cout << std::left << std::setw(30) << hc.name
                  << std::right << std::setw(6) << conc
                  << std::setw(12) << std::setprecision(1) << rep.qps
                  << std::setw(10) << std::setprecision(3) << rep.p50_ms
                  << std::setw(10) << rep.p95_ms
                  << std::setw(10) << rep.p99_ms
                  << std::setw(8) << rep.errors << "\n";
      }
    }

    srv.stop();
    srv_thread.join();
  }

  if (cfg.mode == "all") {
    run_churn_aba_stress(cfg.num_shards);
    run_session_benchmark(cfg);
    run_zmq_decode_ingest_benchmark(cfg);
  }
  return 0;
}
