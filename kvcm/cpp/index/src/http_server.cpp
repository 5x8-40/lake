#include "kvcm_index/http_server.h"

#include <stdexcept>
#include <string>
#include <vector>

#include "httplib.h"
#include "nlohmann/json.hpp"

namespace kvcm::index {

namespace {

using json = nlohmann::json;

void send_json(httplib::Response& res, int status, const json& body) {
  res.status = status;
  res.set_content(body.dump(), "application/json");
}

void send_error(httplib::Response& res, int status, const std::string& msg) {
  send_json(res, status, json{{"error", msg}});
}

std::string get_instance_name(const json& obj) {
  if (obj.contains("instance_name")) {
    const auto& v = obj["instance_name"];
    if (v.is_string()) {
      return v.get<std::string>();
    }
    if (!v.is_null()) {
      throw std::invalid_argument("instance_name must be a string");
    }
  }
  if (obj.contains("instance_id")) {
    const auto& v = obj["instance_id"];
    if (v.is_string()) {
      return v.get<std::string>();
    }
    if (!v.is_null()) {
      throw std::invalid_argument("instance_id must be a string");
    }
  }
  return {};
}

std::string get_incarnation(const json& obj) {
  if (obj.contains("incarnation")) {
    const auto& v = obj["incarnation"];
    if (v.is_string()) {
      return v.get<std::string>();
    }
    if (!v.is_null()) {
      throw std::invalid_argument("incarnation must be a string");
    }
  }
  if (obj.contains("generation")) {
    const auto& v = obj["generation"];
    if (v.is_string()) {
      return v.get<std::string>();
    }
    if (!v.is_null()) {
      throw std::invalid_argument("generation must be a string");
    }
  }
  return {};
}

std::vector<CandidateInput> parse_candidates(const json& j) {
  std::vector<CandidateInput> out;
  if (!j.contains("candidates")) {
    return out;
  }
  if (!j["candidates"].is_array()) {
    throw std::invalid_argument("candidates must be an array");
  }
  out.reserve(j["candidates"].size());
  for (const auto& c : j["candidates"]) {
    if (!c.is_object()) {
      throw std::invalid_argument("each candidate must be an object");
    }
    CandidateInput ci;
    ci.instance_name = get_instance_name(c);
    ci.incarnation = get_incarnation(c);
    if (ci.instance_name.empty()) {
      throw std::invalid_argument("candidate requires instance_name (or instance_id)");
    }
    out.push_back(std::move(ci));
  }
  return out;
}

std::vector<Digest32> parse_digests(const json& arr, const char* field_name) {
  if (!arr.is_array()) {
    throw std::invalid_argument(std::string(field_name) + " must be an array");
  }
  std::vector<Digest32> out;
  out.reserve(arr.size());
  for (const auto& item : arr) {
    if (!item.is_string()) {
      throw std::invalid_argument(std::string(field_name) + " entries must be 64-hex strings");
    }
    auto d = Digest32::from_hex(item.get_ref<const std::string&>());
    if (!d.has_value()) {
      throw std::invalid_argument("invalid 64-hex digest in " + std::string(field_name));
    }
    out.push_back(*d);
  }
  return out;
}

PoolState parse_pool_state(const json& v) {
  if (v.is_number_integer()) {
    const int n = v.get<int>();
    if (n == 0) return PoolState::kUnknown;
    if (n == 1) return PoolState::kAbsent;
    if (n == 2) return PoolState::kPresent;
    throw std::invalid_argument("pool_state integer must be 0, 1, or 2");
  }
  if (v.is_string()) {
    const auto& s = v.get_ref<const std::string&>();
    if (s == "unknown") return PoolState::kUnknown;
    if (s == "absent") return PoolState::kAbsent;
    if (s == "present") return PoolState::kPresent;
  }
  throw std::invalid_argument("invalid pool_state");
}

json serialize_query_result(const QueryResult& qr) {
  json cands = json::array();
  for (const auto& c : qr.candidates) {
    json ranges = json::array();
    for (const auto& r : c.ranges) {
      ranges.push_back(json{
          {"start", r.start},
          {"end", r.end},
          {"state", to_string(r.state)},
          {"media", r.media},
      });
    }
    cands.push_back(json{
        {"instance_name", c.instance_name},
        {"incarnation", c.incarnation},
        {"status", to_string(c.status)},
        {"local_prefix_tokens", c.local_prefix_tokens},
        {"fillable_prefix_tokens", c.fillable_prefix_tokens},
        {"ranges", std::move(ranges)},
    });
  }
  return json{
      {"decision_id", qr.decision_id},
      {"layout_id", qr.layout_id},
      {"directory_epoch", qr.directory_epoch},
      {"block_size", qr.block_size},
      {"pool_prefix_tokens", qr.pool_prefix_tokens},
      {"candidates", std::move(cands)},
  };
}

QueryResult execute_single_query_json(
    const IndexEngine& engine,
    const json& body,
    std::shared_ptr<const InstanceDirectory::Snapshot> snap,
    bool force_hash_mode,
    bool force_token_mode) {
  if (!body.contains("layout_id") || !body["layout_id"].is_string() ||
      body["layout_id"].get_ref<const std::string&>().empty()) {
    throw std::invalid_argument("layout_id is required");
  }
  const std::string layout_id = body["layout_id"].get<std::string>();
  const std::string decision_id =
      body.contains("decision_id") && body["decision_id"].is_string()
          ? body["decision_id"].get<std::string>()
          : std::string();
  const bool include_ranges = body.value("include_ranges", true);
  auto candidates = parse_candidates(body);
  const uint32_t block_size_override = body.value("block_size", 0U);
  const std::string hash_seed_override = body.value("hash_seed", std::string());

  const bool has_hashes = body.contains("seq_hashes");
  const bool has_tokens = body.contains("token_ids");

  if (force_hash_mode || (has_hashes && !force_token_mode)) {
    if (!has_hashes) {
      throw std::invalid_argument("seq_hashes is required");
    }
    QueryByHashRequest req;
    req.decision_id = decision_id;
    req.layout_id = layout_id;
    req.candidates = std::move(candidates);
    req.include_ranges = include_ranges;
    req.seq_hashes = parse_digests(body["seq_hashes"], "seq_hashes");
    req.block_size_override = block_size_override;
    req.hash_seed_override = hash_seed_override;
    return engine.query_by_hash(req, std::move(snap));
  }

  if (!has_tokens || !body["token_ids"].is_array()) {
    throw std::invalid_argument("token_ids array is required");
  }
  QueryByTokensRequest req;
  req.decision_id = decision_id;
  req.layout_id = layout_id;
  req.candidates = std::move(candidates);
  req.include_ranges = include_ranges;
  req.block_size_override = block_size_override;
  req.hash_seed_override = hash_seed_override;
  req.token_ids.reserve(body["token_ids"].size());
  for (const auto& t : body["token_ids"]) {
    if (!t.is_number_integer()) {
      throw std::invalid_argument("token_ids must contain integers");
    }
    req.token_ids.push_back(t.get<int64_t>());
  }
  return engine.query_by_tokens(req, std::move(snap));
}

}  // namespace

struct IndexHttpServer::Impl {
  httplib::Server server;
};

IndexHttpServer::IndexHttpServer(IndexEngine& engine, HttpServerConfig cfg)
    : engine_(engine), cfg_(std::move(cfg)), impl_(std::make_unique<Impl>()) {
  const size_t n_threads = std::max<size_t>(1, cfg_.threads);
  impl_->server.new_task_queue = [n_threads]() {
    return new httplib::ThreadPool(n_threads);
  };
  impl_->server.set_tcp_nodelay(true);
  impl_->server.set_keep_alive_max_count(cfg_.keep_alive_max_count);
  impl_->server.set_keep_alive_timeout(cfg_.keep_alive_timeout_sec);
  register_routes();
}

IndexHttpServer::~IndexHttpServer() {
  stop();
}

void IndexHttpServer::register_routes() {
  auto& srv = impl_->server;

  srv.Get("/healthz", [](const httplib::Request&, httplib::Response& res) {
    send_json(res, 200, json{{"status", "ok"}});
  });

  srv.Get("/stats", [this](const httplib::Request&, httplib::Response& res) {
    const auto st = engine_.stats();
    json per_layout = json::array();
    for (const auto& lt : st.per_layout) {
      per_layout.push_back(json{
          {"layout_id", lt.layout_id},
          {"total_chunks", lt.total_chunks},
          {"inline_chunks", lt.inline_chunks},
          {"overflow_chunks", lt.overflow_chunks},
          {"clock_evictions", lt.clock_evictions},
          {"gc_sweeps", lt.gc_sweeps},
          {"gc_pruned_inst_refs", lt.gc_pruned_inst_refs},
          {"gc_shrunk_overflows", lt.gc_shrunk_overflows},
          {"gc_evicted_rows", lt.gc_evicted_rows},
      });
    }
    send_json(res, 200, json{
        {"total_chunks", st.total_chunks},
        {"inline_chunks", st.inline_chunks},
        {"overflow_chunks", st.overflow_chunks},
        {"live_instances", st.live_instances},
        {"tombstones", st.tombstones},
        {"next_inst_id", st.next_inst_id},
        {"directory_epoch", st.directory_epoch},
        {"layout_count", st.layout_count},
        {"clock_evictions", st.clock_evictions},
        {"gc_sweeps", st.gc_sweeps},
        {"gc_pruned_inst_refs", st.gc_pruned_inst_refs},
        {"gc_shrunk_overflows", st.gc_shrunk_overflows},
        {"gc_evicted_rows", st.gc_evicted_rows},
        {"rss_bytes", st.rss_bytes},
        {"vm_size_bytes", st.vm_size_bytes},
        {"per_layout", std::move(per_layout)},
    });
  });

  srv.Post("/instances/register", [this](const httplib::Request& req, httplib::Response& res) {
    try {
      const auto body = json::parse(req.body);
      const std::string name = get_instance_name(body);
      const std::string inc = get_incarnation(body);
      if (name.empty()) {
        send_error(res, 400, "instance_name is required");
        return;
      }
      const auto r = engine_.register_instance(name, inc);
      send_json(res, 200, json{
          {"instance_name", name},
          {"incarnation", inc},
          {"inst_id", r.inst_id},
          {"replaced_inst_id", r.replaced_inst_id},
          {"directory_epoch", r.directory_epoch},
          {"reused_existing", r.reused_existing},
      });
    } catch (const std::exception& e) {
      send_error(res, 400, e.what());
    }
  });

  srv.Post("/instances/unregister", [this](const httplib::Request& req, httplib::Response& res) {
    try {
      const auto body = json::parse(req.body);
      const std::string name = get_instance_name(body);
      const std::string inc = get_incarnation(body);
      if (name.empty()) {
        send_error(res, 400, "instance_name is required");
        return;
      }
      const auto r = engine_.unregister_instance(name, inc);
      send_json(res, 200, json{
          {"unregistered", r.unregistered},
          {"inst_id", r.inst_id},
          {"directory_epoch", r.directory_epoch},
      });
    } catch (const std::exception& e) {
      send_error(res, 400, e.what());
    }
  });

  srv.Post("/layouts/register", [this](const httplib::Request& req, httplib::Response& res) {
    try {
      const auto body = json::parse(req.body);
      LayoutConfig cfg;
      cfg.layout_id = body.at("layout_id").get<std::string>();
      cfg.model_id = body.value("model_id", std::string());
      cfg.block_size = body.value("block_size", 128U);
      cfg.hash_seed = body.value("hash_seed", std::string("vllm-none-hash"));
      cfg.num_shards = body.value("num_shards", size_t{256});
      cfg.max_chunks = body.value("max_chunks", size_t{0});
      auto table = engine_.register_layout(cfg);
      const auto& c = table->config();
      send_json(res, 200, json{
          {"layout_id", c.layout_id},
          {"model_id", c.model_id},
          {"block_size", c.block_size},
          {"hash_seed", c.hash_seed},
          {"num_shards", c.num_shards},
          {"max_chunks", c.max_chunks},
      });
    } catch (const std::exception& e) {
      send_error(res, 400, e.what());
    }
  });

  srv.Post("/query", [this](const httplib::Request& req, httplib::Response& res) {
    try {
      const auto body = json::parse(req.body);
      const auto qr = execute_single_query_json(engine_, body, nullptr, false, true);
      send_json(res, 200, serialize_query_result(qr));
    } catch (const std::exception& e) {
      send_error(res, 400, e.what());
    }
  });

  srv.Post("/query_by_hash", [this](const httplib::Request& req, httplib::Response& res) {
    try {
      const auto body = json::parse(req.body);
      const auto qr = execute_single_query_json(engine_, body, nullptr, true, false);
      send_json(res, 200, serialize_query_result(qr));
    } catch (const std::exception& e) {
      send_error(res, 400, e.what());
    }
  });

  srv.Post("/batch_query", [this](const httplib::Request& req, httplib::Response& res) {
    try {
      const auto body = json::parse(req.body);
      if (!body.contains("queries") || !body["queries"].is_array()) {
        send_error(res, 400, "queries array is required");
        return;
      }
      // Share a single immutable InstanceDirectory snapshot across the entire batch.
      auto snap = engine_.directory().snapshot();
      json results = json::array();
      for (const auto& q : body["queries"]) {
        if (!q.is_object()) {
          throw std::invalid_argument("each item in queries must be an object");
        }
        const auto qr = execute_single_query_json(engine_, q, snap, false, false);
        results.push_back(serialize_query_result(qr));
      }
      send_json(res, 200, json{
          {"directory_epoch", snap->directory_epoch},
          {"results", std::move(results)},
      });
    } catch (const std::exception& e) {
      send_error(res, 400, e.what());
    }
  });

  srv.Post("/batch_mark_ready", [this](const httplib::Request& req, httplib::Response& res) {
    try {
      const auto body = json::parse(req.body);
      const std::string layout_id = body.at("layout_id").get<std::string>();
      const std::string instance_name = get_instance_name(body);
      const std::string incarnation = get_incarnation(body);
      const uint32_t inst_id = body.value("inst_id", kEmptyInstId);
      const uint8_t media = static_cast<uint8_t>(body.value("media", 0U));
      const uint32_t ttl_sec = body.value("ttl_sec", 0U);
      const auto digests = parse_digests(body.at("digests"), "digests");

      uint32_t resolved_id = kEmptyInstId;
      const auto r = engine_.batch_mark_ready(layout_id, instance_name, incarnation,
                                              inst_id, digests, media, ttl_sec,
                                              &resolved_id);
      const auto epoch = engine_.directory().thread_local_snapshot().directory_epoch;
      send_json(res, 200, json{
          {"applied", r.applied},
          {"skipped_dead", r.skipped_dead},
          {"inst_id", resolved_id},
          {"directory_epoch", epoch},
      });
    } catch (const std::exception& e) {
      send_error(res, 400, e.what());
    }
  });

  srv.Post("/batch_apply_pool_status",
           [this](const httplib::Request& req, httplib::Response& res) {
    try {
      const auto body = json::parse(req.body);
      const std::string layout_id = body.at("layout_id").get<std::string>();
      const auto& items_json = body.at("items");
      if (!items_json.is_array()) {
        throw std::invalid_argument("items must be an array");
      }
      std::vector<PoolStatusItem> items;
      items.reserve(items_json.size());
      for (const auto& it : items_json) {
        PoolStatusItem psi;
        auto d = Digest32::from_hex(it.at("digest").get_ref<const std::string&>());
        if (!d.has_value()) {
          throw std::invalid_argument("invalid digest in items");
        }
        psi.digest = *d;
        if (it.contains("expected_revision") && !it["expected_revision"].is_null()) {
          psi.expected_revision = it["expected_revision"].get<uint32_t>();
        }
        psi.pool_state = parse_pool_state(it.at("pool_state"));
        psi.media = static_cast<uint8_t>(it.value("media", 0U));
        if (it.contains("ttl_sec") && !it["ttl_sec"].is_null()) {
          psi.ttl_sec = it["ttl_sec"].get<uint32_t>();
        }
        items.push_back(psi);
      }
      const auto r = engine_.batch_apply_pool_status(layout_id, items);
      send_json(res, 200, json{
          {"applied", r.applied},
          {"stale", r.stale},
      });
    } catch (const std::exception& e) {
      send_error(res, 400, e.what());
    }
  });

  srv.Post("/batch_invalidate_instance",
           [this](const httplib::Request& req, httplib::Response& res) {
    try {
      const auto body = json::parse(req.body);
      const std::string layout_id = body.at("layout_id").get<std::string>();
      const std::string instance_name = get_instance_name(body);
      const std::string incarnation = get_incarnation(body);
      const uint32_t inst_id = body.value("inst_id", kEmptyInstId);
      const auto digests = parse_digests(body.at("digests"), "digests");

      const auto r = engine_.batch_invalidate_instance(layout_id, instance_name,
                                                       incarnation, inst_id, digests);
      send_json(res, 200, json{
          {"updated", r.updated},
          {"not_found", r.not_found},
      });
    } catch (const std::exception& e) {
      send_error(res, 400, e.what());
    }
  });

  srv.Post("/batch_remove_pool", [this](const httplib::Request& req, httplib::Response& res) {
    try {
      const auto body = json::parse(req.body);
      const std::string layout_id = body.at("layout_id").get<std::string>();
      const auto digests = parse_digests(body.at("digests"), "digests");
      const uint32_t ttl_sec = body.value("ttl_sec", 0U);

      const auto r = engine_.batch_remove_pool(layout_id, digests, ttl_sec);
      send_json(res, 200, json{
          {"removed", r.removed},
          {"not_found", r.not_found},
      });
    } catch (const std::exception& e) {
      send_error(res, 400, e.what());
    }
  });
}

int IndexHttpServer::bind() {
  if (cfg_.port == 0) {
    bound_port_ = impl_->server.bind_to_any_port(cfg_.host);
  } else {
    if (impl_->server.bind_to_port(cfg_.host, cfg_.port)) {
      bound_port_ = cfg_.port;
    } else {
      bound_port_ = -1;
    }
  }
  return bound_port_;
}

bool IndexHttpServer::listen_after_bind() {
  return impl_->server.listen_after_bind();
}

bool IndexHttpServer::listen() {
  if (bind() < 0) {
    return false;
  }
  return listen_after_bind();
}

void IndexHttpServer::stop() {
  if (impl_) {
    impl_->server.stop();
  }
}

}  // namespace kvcm::index
