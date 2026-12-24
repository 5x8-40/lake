#include <atomic>
#include <csignal>
#include <cstdlib>
#include <iostream>
#include <string>

#include "kvcm_index/http_server.h"
#include "kvcm_index/index_engine.h"

namespace {

kvcm::index::IndexHttpServer* g_server = nullptr;

void handle_signal(int) {
  if (g_server) {
    g_server->stop();
  }
}

void print_usage(const char* prog) {
  std::cout
      << "Usage: " << prog << " [options]\n"
      << "  --host <addr>            Bind host (default: 0.0.0.0)\n"
      << "  --port <port>            Bind port (default: 8080)\n"
      << "  --threads <n>            HTTP worker threads (default: 16)\n"
      << "  --shards <pow2>          Default shards per ChunkTable (default: 256)\n"
      << "  --block-size <n>         Default block_size (default: 128)\n"
      << "  --hash-seed <str>        Default hash_seed (default: vllm-none-hash)\n"
      << "  --max-chunks <n>         Default max chunks per layout, 0=unbounded (default: 0)\n"
      << "  --high-water-path <path> High-water persistence file path for next_inst_id\n"
      << "  --tombstone-ttl <sec>    Tombstone TTL seconds (default: 300)\n"
      << "  --gc-interval-ms <ms>    Background GC tick interval ms, 0=disabled (default: 50)\n"
      << "  --gc-batch <n>           Background GC rows per tick (default: 64)\n"
      << "  -h, --help               Show this help\n";
}

}  // namespace

int main(int argc, char** argv) {
  kvcm::index::IndexEngine::Config eng_cfg;
  kvcm::index::HttpServerConfig http_cfg;

  for (int i = 1; i < argc; ++i) {
    const std::string arg = argv[i];
    auto need_val = [&](const std::string& flag) -> std::string {
      if (i + 1 >= argc) {
        std::cerr << "Missing value for " << flag << "\n";
        std::exit(2);
      }
      return argv[++i];
    };
    if (arg == "-h" || arg == "--help") {
      print_usage(argv[0]);
      return 0;
    } else if (arg == "--host") {
      http_cfg.host = need_val(arg);
    } else if (arg == "--port") {
      http_cfg.port = std::stoi(need_val(arg));
    } else if (arg == "--threads") {
      http_cfg.threads = static_cast<size_t>(std::stoull(need_val(arg)));
    } else if (arg == "--shards") {
      eng_cfg.layout_defaults.num_shards = static_cast<size_t>(std::stoull(need_val(arg)));
    } else if (arg == "--block-size") {
      eng_cfg.layout_defaults.block_size = static_cast<uint32_t>(std::stoul(need_val(arg)));
    } else if (arg == "--hash-seed") {
      eng_cfg.layout_defaults.hash_seed = need_val(arg);
    } else if (arg == "--max-chunks") {
      eng_cfg.layout_defaults.max_chunks = static_cast<size_t>(std::stoull(need_val(arg)));
    } else if (arg == "--high-water-path") {
      eng_cfg.directory.high_water_path = need_val(arg);
    } else if (arg == "--tombstone-ttl") {
      eng_cfg.directory.tombstone_ttl_sec = static_cast<uint32_t>(std::stoul(need_val(arg)));
    } else if (arg == "--gc-interval-ms") {
      eng_cfg.gc_interval_ms = static_cast<uint32_t>(std::stoul(need_val(arg)));
      eng_cfg.enable_background_gc = eng_cfg.gc_interval_ms > 0;
    } else if (arg == "--gc-batch") {
      eng_cfg.gc_batch_size = static_cast<size_t>(std::stoull(need_val(arg)));
    } else {
      std::cerr << "Unknown argument: " << arg << "\n";
      print_usage(argv[0]);
      return 2;
    }
  }

  kvcm::index::IndexEngine engine(eng_cfg);
  kvcm::index::IndexHttpServer server(engine, http_cfg);
  g_server = &server;
  std::signal(SIGINT, handle_signal);
  std::signal(SIGTERM, handle_signal);

  const int port = server.bind();
  if (port < 0) {
    std::cerr << "Failed to bind " << http_cfg.host << ":" << http_cfg.port << "\n";
    return 1;
  }
  std::cout << "kvcm_index_server listening on " << http_cfg.host << ":" << port
            << " (threads=" << http_cfg.threads
            << ", shards=" << eng_cfg.layout_defaults.num_shards << ")\n"
            << std::flush;
  server.listen_after_bind();
  g_server = nullptr;
  return 0;
}
