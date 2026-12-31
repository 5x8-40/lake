#include <chrono>
#include <condition_variable>
#include <csignal>
#include <iostream>
#include <limits>
#include <mutex>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#include "kvcm_index/http_server.h"
#include "kvcm_index/index_engine.h"

namespace {

volatile std::sig_atomic_t g_stop_requested = 0;

void handle_signal(int) noexcept { g_stop_requested = 1; }

bool is_power_of_two(size_t n) noexcept { return n != 0 && (n & (n - 1)) == 0; }

uint64_t parse_u64_arg(const std::string& flag, const std::string& val, uint64_t min_v,
                       uint64_t max_v) {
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
}

// Parse --zmq-sub <endpoint>|<model_spec>|<instance_name>[|<topic_prefix>]
kvcm::index::ZmqSubscriptionSpec parse_zmq_sub_arg(const std::string& val) {
  std::vector<std::string> parts;
  size_t start = 0;
  while (start <= val.size()) {
    const size_t bar = val.find('|', start);
    if (bar == std::string::npos) {
      parts.push_back(val.substr(start));
      break;
    }
    parts.push_back(val.substr(start, bar - start));
    start = bar + 1;
  }
  if (parts.size() < 3 || parts.size() > 4 || parts[0].empty() || parts[1].empty() ||
      parts[2].empty()) {
    throw std::invalid_argument(
        "--zmq-sub format: <endpoint>|<model_spec>|<instance_name>[|<topic_prefix>]");
  }
  kvcm::index::ZmqSubscriptionSpec spec;
  spec.endpoint = parts[0];
  spec.model_spec = parts[1];
  spec.instance_name = parts[2];
  if (parts.size() == 4) spec.topic_prefix = parts[3];
  return spec;
}

void print_usage(const char* prog) {
  std::cout
      << "Usage: " << prog << " [options]\n"
      << "  --host <addr>                 Bind host (default: 0.0.0.0)\n"
      << "  --port <port>                 Bind port 0..65535 (default: 8080)\n"
      << "  --threads <n>                 HTTP worker threads >= 1 (default: 16)\n"
      << "  --shards <pow2>               Default shards per ChunkTable/HbmTable, pow2 in [1,65536] (default: 256)\n"
      << "  --block-size <n>              Default block_size >= 1 (default: 128)\n"
      << "  --hash-seed <str>             Default hash_seed (default: vllm-none-hash)\n"
      << "  --kv-dtype <str>              Default kv_dtype attribute (default: empty)\n"
      << "  --max-chunks <n>              Default max ChunkTable rows per model_spec, 0=unbounded (default: 0)\n"
      << "  --max-hbm-chunks <n>          Default max HbmTable rows per model_spec, 0=unbounded (default: 0)\n"
      << "  --session-shards <pow2>       SessionTable shards, pow2 in [1,4096] (default: 64)\n"
      << "  --max-sessions <n>            SessionTable max session_id entries >= 1 (default: 100000)\n"
      << "  --session-ttl <sec>           SessionTable default TTL seconds >= 1 (default: 3600)\n"
      << "  --ref-shards <pow2>           BlockRefTable shards, pow2 in [1,4096] (default: 64)\n"
      << "  --replaced-blacklist-ttl <s > Superseded incarnation blacklist TTL sec, 0=disabled (default: 300)\n"
      << "  --telemetry-stale-ms <ms>     Telemetry staleness threshold ms (default: 5000)\n"
      << "  --hotness-bytes <bytes>       Fixed HotnessSketch byte budget >= 64 (default: 8388608)\n"
      << "  --hotness-halflife <sec>      HotnessSketch half-life decay interval sec, 0=disabled (default: 300)\n"
      << "  --zmq-sub <ep|model|inst[|t]> Add static ZMQ KV Event subscription (repeatable)\n"
      << "  --gc-interval-ms <ms>         Background GC tick interval ms, 0=disabled (default: 50)\n"
      << "  --gc-batch <n>                Background GC rows per tick >= 1 (default: 64)\n"
      << "  -h, --help                    Show this help\n";
}

}  // namespace

int main(int argc, char** argv) {
  kvcm::index::IndexEngine::Config eng_cfg;
  kvcm::index::HttpServerConfig http_cfg;
  std::vector<kvcm::index::ZmqSubscriptionSpec> initial_zmq_subs;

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
      } else if (arg == "--host") {
        http_cfg.host = need_val(arg);
      } else if (arg == "--port") {
        http_cfg.port = static_cast<int>(parse_u64_arg(arg, need_val(arg), 0, 65535));
      } else if (arg == "--threads") {
        http_cfg.threads = static_cast<size_t>(parse_u64_arg(arg, need_val(arg), 1, 4096));
      } else if (arg == "--shards") {
        const size_t s = static_cast<size_t>(
            parse_u64_arg(arg, need_val(arg), 1, kvcm::index::kMaxShards));
        if (!is_power_of_two(s)) {
          throw std::invalid_argument("--shards must be a power of 2");
        }
        eng_cfg.model_defaults.num_shards = s;
      } else if (arg == "--block-size") {
        eng_cfg.model_defaults.block_size = static_cast<uint32_t>(
            parse_u64_arg(arg, need_val(arg), 1, std::numeric_limits<uint32_t>::max()));
      } else if (arg == "--hash-seed") {
        eng_cfg.model_defaults.hash_seed = need_val(arg);
      } else if (arg == "--kv-dtype") {
        const std::string dt = need_val(arg);
        if (dt.size() > kvcm::index::kMaxKvDtypeLen) {
          throw std::invalid_argument("--kv-dtype exceeds max length (64)");
        }
        eng_cfg.model_defaults.kv_dtype = dt;
      } else if (arg == "--max-chunks") {
        eng_cfg.model_defaults.max_chunks = static_cast<size_t>(
            parse_u64_arg(arg, need_val(arg), 0, std::numeric_limits<size_t>::max()));
      } else if (arg == "--max-hbm-chunks") {
        eng_cfg.model_defaults.max_hbm_chunks = static_cast<size_t>(
            parse_u64_arg(arg, need_val(arg), 0, std::numeric_limits<size_t>::max()));
      } else if (arg == "--session-shards") {
        const size_t s = static_cast<size_t>(
            parse_u64_arg(arg, need_val(arg), 1, kvcm::index::kMaxSessionShards));
        if (!is_power_of_two(s)) {
          throw std::invalid_argument("--session-shards must be a power of 2");
        }
        eng_cfg.sessions.num_shards = s;
      } else if (arg == "--max-sessions") {
        eng_cfg.sessions.max_sessions = static_cast<size_t>(
            parse_u64_arg(arg, need_val(arg), 1, std::numeric_limits<size_t>::max()));
      } else if (arg == "--session-ttl") {
        eng_cfg.sessions.default_ttl_sec = static_cast<uint32_t>(
            parse_u64_arg(arg, need_val(arg), 1, std::numeric_limits<uint32_t>::max()));
      } else if (arg == "--ref-shards") {
        const size_t s = static_cast<size_t>(
            parse_u64_arg(arg, need_val(arg), 1, kvcm::index::kMaxBlockRefShards));
        if (!is_power_of_two(s)) {
          throw std::invalid_argument("--ref-shards must be a power of 2");
        }
        eng_cfg.block_refs.num_shards = s;
      } else if (arg == "--replaced-blacklist-ttl" || arg == "--tombstone-ttl") {
        eng_cfg.directory.replaced_blacklist_ttl_sec = static_cast<uint32_t>(
            parse_u64_arg(arg, need_val(arg), 0, std::numeric_limits<uint32_t>::max()));
      } else if (arg == "--telemetry-stale-ms") {
        eng_cfg.telemetry.stale_ttl_ms = parse_u64_arg(
            arg, need_val(arg), 0, std::numeric_limits<uint64_t>::max());
      } else if (arg == "--hotness-bytes") {
        eng_cfg.hotness.size_bytes = static_cast<size_t>(
            parse_u64_arg(arg, need_val(arg), 64, std::numeric_limits<size_t>::max()));
      } else if (arg == "--hotness-halflife") {
        eng_cfg.hotness.halflife_sec = static_cast<uint32_t>(
            parse_u64_arg(arg, need_val(arg), 0, std::numeric_limits<uint32_t>::max()));
      } else if (arg == "--zmq-sub") {
        initial_zmq_subs.push_back(parse_zmq_sub_arg(need_val(arg)));
      } else if (arg == "--gc-interval-ms") {
        eng_cfg.gc_interval_ms = static_cast<uint32_t>(
            parse_u64_arg(arg, need_val(arg), 0, std::numeric_limits<uint32_t>::max()));
        eng_cfg.enable_background_gc = eng_cfg.gc_interval_ms > 0;
      } else if (arg == "--gc-batch") {
        eng_cfg.gc_batch_size = static_cast<size_t>(
            parse_u64_arg(arg, need_val(arg), 1, std::numeric_limits<size_t>::max()));
      } else {
        throw std::invalid_argument("unknown argument: " + arg);
      }
    }
  } catch (const std::exception& e) {
    std::cerr << "Error: " << e.what() << "\n";
    print_usage(argv[0]);
    return 2;
  }

  try {
    kvcm::index::IndexEngine engine(eng_cfg);
    for (auto& spec : initial_zmq_subs) {
      engine.add_zmq_subscription(std::move(spec));
    }
    kvcm::index::IndexHttpServer server(engine, http_cfg);

    struct sigaction sa{};
    sa.sa_handler = handle_signal;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGINT, &sa, nullptr);
    sigaction(SIGTERM, &sa, nullptr);

    const int port = server.bind();
    if (port < 0) {
      std::cerr << "Failed to bind " << http_cfg.host << ":" << http_cfg.port << "\n";
      return 1;
    }

    std::mutex watch_mu;
    std::condition_variable watch_cv;
    bool server_exited = false;
    std::thread signal_watcher([&]() {
      std::unique_lock<std::mutex> lock(watch_mu);
      while (!server_exited) {
        if (g_stop_requested != 0) {
          lock.unlock();
          server.stop();
          return;
        }
        watch_cv.wait_for(lock, std::chrono::milliseconds(20),
                          [&]() { return server_exited || g_stop_requested != 0; });
      }
    });

    std::cout << "kvcm_index_server listening on " << http_cfg.host << ":" << port
              << " (boot_id=" << engine.service_boot_id()
              << ", threads=" << http_cfg.threads
              << ", shards=" << eng_cfg.model_defaults.num_shards
              << ", zmq=" << (kvcm::index::ZmqKvEventSubscriber::compiled_with_zmq() ? "on" : "off")
              << ")\n"
              << std::flush;
    server.listen_after_bind();

    {
      std::lock_guard<std::mutex> lock(watch_mu);
      server_exited = true;
    }
    watch_cv.notify_all();
    signal_watcher.join();
    return 0;
  } catch (const std::exception& e) {
    std::cerr << "Fatal: " << e.what() << "\n";
    return 1;
  }
}
