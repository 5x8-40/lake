#pragma once

#include <cstddef>
#include <ctime>
#include <memory>
#include <string>

#include "kvcm_index/index_engine.h"

namespace kvcm::index {

struct HttpServerConfig {
  std::string host = "0.0.0.0";
  int port = 8080;
  size_t threads = 16;
  int keep_alive_max_count = 10000;
  time_t keep_alive_timeout_sec = 30;
  size_t max_payload_bytes = 16 * 1024 * 1024;  // 16 MiB body cap
  size_t max_queued_requests = 4096;
};

// Native multi-threaded C++ HTTP/1.1 JSON server exposing query, batch
// write/delete, instance lifecycle, model_spec registration, session/branch
// management, block ref-count / zero-ref drain, and stats endpoints.
class IndexHttpServer {
 public:
  IndexHttpServer(IndexEngine& engine, HttpServerConfig cfg);
  ~IndexHttpServer();

  IndexHttpServer(const IndexHttpServer&) = delete;
  IndexHttpServer& operator=(const IndexHttpServer&) = delete;

  // Bind to a specific port (0 = ephemeral OS port) and return the bound port (-1 on error).
  int bind();

  // Blocking serve loop after bind() (or call listen() to bind + serve).
  bool listen_after_bind();
  bool listen();

  void stop();
  int bound_port() const noexcept { return bound_port_; }

 private:
  void register_routes();

  struct Impl;
  IndexEngine& engine_;
  HttpServerConfig cfg_;
  int bound_port_ = -1;
  std::unique_ptr<Impl> impl_;
};

}  // namespace kvcm::index
