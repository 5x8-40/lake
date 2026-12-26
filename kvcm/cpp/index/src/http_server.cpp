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

template <typename Fn>
void post_json(httplib::Server& srv, const char* path, Fn&& handler) {
  srv.Post(path, [fn = std::forward<Fn>(handler)](const httplib::Request& req,
                                                  httplib::Response& res) {
    try {
      send_json(res, 200, fn(json::parse(req.body)));
    } catch (const std::exception& e) {
      send_json(res, 400, json{{"error", e.what()}});
    }
  });
}

std::string get_optional_string(const json& obj, const char* key, const char* alias = nullptr) {
  for (const char* k : {key, alias}) {
    if (!k || !obj.contains(k)) continue;
    const auto& v = obj[k];
    if (v.is_string()) return v.get<std::string>();
    if (!v.is_null()) throw std::invalid_argument(std::string(k) + " must be a string");
  }
  return {};
}

std::string get_instance_name(const json& obj) {
  return get_optional_string(obj, "instance_name", "instance_id");
}

std::string get_incarnation(const json& obj) {
  return get_optional_string(obj, "incarnation", "generation");
}

std::string require_layout_id(const json& body) {
  if (!body.contains("layout_id") || !body["layout_id"].is_string() ||
      body["layout_id"].get_ref<const std::string&>().empty()) {
    throw std::invalid_argument("layout_id is required");
  }
  return body["layout_id"].get<std::string>();
}

std::vector<CandidateInput> parse_candidates(const json& j) {
  std::vector<CandidateInput> out;
  if (!j.contains("candidates")) return out;
  if (!j["candidates"].is_array()) throw std::invalid_argument("candidates must be an array");
  out.reserve(j["candidates"].size());
  for (const auto& c : j["candidates"]) {
    if (!c.is_object()) throw std::invalid_argument("each candidate must be an object");
    CandidateInput ci{get_instance_name(c), get_incarnation(c)};
    if (ci.instance_name.empty()) {
      throw std::invalid_argument("candidate requires instance_name (or instance_id)");
    }
    out.push_back(std::move(ci));
  }
  return out;
}

template <typename ReqT>
void parse_query_common(const json& body, ReqT& q) {
  q.layout_id = require_layout_id(body);
  if (body.contains("decision_id") && body["decision_id"].is_string()) {
    q.decision_id = body["decision_id"].get<std::string>();
  }
  q.include_ranges = body.value("include_ranges", true);
  q.candidates = parse_candidates(body);
  q.block_size_override = body.value("block_size", 0U);
  q.hash_seed_override = body.value("hash_seed", std::string());
}

std::vector<Digest32> parse_digests(const json& arr, const char* field_name) {
  if (!arr.is_array()) throw std::invalid_argument(std::string(field_name) + " must be an array");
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
      ranges.push_back({{"start", r.start}, {"end", r.end},
                        {"state", to_string(r.state)}, {"media", r.media}});
    }
    cands.push_back({{"instance_name", c.instance_name}, {"incarnation", c.incarnation},
                     {"status", to_string(c.status)},
                     {"local_prefix_tokens", c.local_prefix_tokens},
                     {"fillable_prefix_tokens", c.fillable_prefix_tokens},
                     {"ranges", std::move(ranges)}});
  }
  return {{"decision_id", qr.decision_id}, {"layout_id", qr.layout_id},
          {"directory_epoch", qr.directory_epoch}, {"block_size", qr.block_size},
          {"pool_prefix_tokens", qr.pool_prefix_tokens}, {"candidates", std::move(cands)}};
}

}  // namespace

struct IndexHttpServer::Impl {
  httplib::Server server;
};

IndexHttpServer::IndexHttpServer(IndexEngine& engine, HttpServerConfig cfg)
    : engine_(engine), cfg_(std::move(cfg)), impl_(std::make_unique<Impl>()) {
  const size_t n_threads = std::max<size_t>(1, cfg_.threads);
  impl_->server.new_task_queue = [n_threads]() { return new httplib::ThreadPool(n_threads); };
  impl_->server.set_tcp_nodelay(true);
  impl_->server.set_keep_alive_max_count(cfg_.keep_alive_max_count);
  impl_->server.set_keep_alive_timeout(cfg_.keep_alive_timeout_sec);
  register_routes();
}

IndexHttpServer::~IndexHttpServer() { stop(); }

void IndexHttpServer::register_routes() {
  auto& srv = impl_->server;

  srv.Get("/healthz", [](const httplib::Request&, httplib::Response& res) {
    send_json(res, 200, {{"status", "ok"}});
  });

  srv.Get("/stats", [this](const httplib::Request&, httplib::Response& res) {
    const auto st = engine_.stats();
    json per_layout = json::array();
    for (const auto& lt : st.per_layout) {
      per_layout.push_back({{"layout_id", lt.layout_id}, {"total_chunks", lt.total_chunks},
                            {"inline_chunks", lt.inline_chunks},
                            {"overflow_chunks", lt.overflow_chunks},
                            {"clock_evictions", lt.clock_evictions}, {"gc_sweeps", lt.gc_sweeps},
                            {"gc_pruned_inst_refs", lt.gc_pruned_inst_refs},
                            {"gc_shrunk_overflows", lt.gc_shrunk_overflows},
                            {"gc_evicted_rows", lt.gc_evicted_rows}});
    }
    send_json(res, 200, {{"total_chunks", st.total_chunks}, {"inline_chunks", st.inline_chunks},
                         {"overflow_chunks", st.overflow_chunks},
                         {"live_instances", st.live_instances}, {"tombstones", st.tombstones},
                         {"next_inst_id", st.next_inst_id},
                         {"directory_epoch", st.directory_epoch},
                         {"layout_count", st.layout_count},
                         {"clock_evictions", st.clock_evictions}, {"gc_sweeps", st.gc_sweeps},
                         {"gc_pruned_inst_refs", st.gc_pruned_inst_refs},
                         {"gc_shrunk_overflows", st.gc_shrunk_overflows},
                         {"gc_evicted_rows", st.gc_evicted_rows}, {"rss_bytes", st.rss_bytes},
                         {"vm_size_bytes", st.vm_size_bytes},
                         {"per_layout", std::move(per_layout)}});
  });

  post_json(srv, "/instances/register", [this](const json& body) {
    const std::string name = get_instance_name(body);
    const std::string inc = get_incarnation(body);
    if (name.empty()) throw std::invalid_argument("instance_name is required");
    const auto r = engine_.register_instance(name, inc);
    return json{{"instance_name", name}, {"incarnation", inc}, {"inst_id", r.inst_id},
                {"replaced_inst_id", r.replaced_inst_id}, {"directory_epoch", r.directory_epoch},
                {"reused_existing", r.reused_existing}};
  });

  post_json(srv, "/instances/unregister", [this](const json& body) {
    const std::string name = get_instance_name(body);
    if (name.empty()) throw std::invalid_argument("instance_name is required");
    const auto r = engine_.unregister_instance(name, get_incarnation(body));
    return json{{"unregistered", r.unregistered}, {"inst_id", r.inst_id},
                {"directory_epoch", r.directory_epoch}};
  });

  post_json(srv, "/layouts/register", [this](const json& body) {
    LayoutConfig cfg{require_layout_id(body), body.value("model_id", std::string()),
                     body.value("block_size", 128U),
                     body.value("hash_seed", std::string("vllm-none-hash")),
                     body.value("num_shards", size_t{256}), body.value("max_chunks", size_t{0})};
    const auto& c = engine_.register_layout(cfg)->config();
    return json{{"layout_id", c.layout_id}, {"model_id", c.model_id},
                {"block_size", c.block_size}, {"hash_seed", c.hash_seed},
                {"num_shards", c.num_shards}, {"max_chunks", c.max_chunks}};
  });

  post_json(srv, "/query", [this](const json& body) {
    if (!body.contains("token_ids") || !body["token_ids"].is_array()) {
      throw std::invalid_argument("token_ids array is required");
    }
    QueryByTokensRequest q;
    parse_query_common(body, q);
    q.token_ids.reserve(body["token_ids"].size());
    for (const auto& t : body["token_ids"]) {
      if (!t.is_number_integer()) throw std::invalid_argument("token_ids must contain integers");
      q.token_ids.push_back(t.get<int64_t>());
    }
    return serialize_query_result(engine_.query_by_tokens(q));
  });

  post_json(srv, "/query_by_hash", [this](const json& body) {
    if (!body.contains("seq_hashes")) throw std::invalid_argument("seq_hashes is required");
    QueryByHashRequest q;
    parse_query_common(body, q);
    q.seq_hashes = parse_digests(body["seq_hashes"], "seq_hashes");
    return serialize_query_result(engine_.query_by_hash(q));
  });

  post_json(srv, "/batch_mark_ready", [this](const json& body) {
    uint32_t resolved_id = kEmptyInstId;
    const auto r = engine_.batch_mark_ready(
        require_layout_id(body), get_instance_name(body), get_incarnation(body),
        body.value("inst_id", kEmptyInstId), parse_digests(body.at("digests"), "digests"),
        static_cast<uint8_t>(body.value("media", 0U)), body.value("ttl_sec", 0U), &resolved_id);
    return json{{"applied", r.applied}, {"skipped_dead", r.skipped_dead},
                {"inst_id", resolved_id},
                {"directory_epoch", engine_.directory().thread_local_snapshot().directory_epoch}};
  });

  post_json(srv, "/batch_apply_pool_status", [this](const json& body) {
    const auto& items_json = body.at("items");
    if (!items_json.is_array()) throw std::invalid_argument("items must be an array");
    std::vector<PoolStatusItem> items;
    items.reserve(items_json.size());
    for (const auto& it : items_json) {
      auto d = Digest32::from_hex(it.at("digest").get_ref<const std::string&>());
      if (!d.has_value()) throw std::invalid_argument("invalid digest in items");
      PoolStatusItem psi{*d, parse_pool_state(it.at("pool_state")),
                         static_cast<uint8_t>(it.value("media", 0U)), std::nullopt};
      if (it.contains("ttl_sec") && !it["ttl_sec"].is_null()) {
        psi.ttl_sec = it["ttl_sec"].get<uint32_t>();
      }
      items.push_back(psi);
    }
    const auto r = engine_.batch_apply_pool_status(require_layout_id(body), items);
    return json{{"applied", r.applied}};
  });

  post_json(srv, "/batch_invalidate_instance", [this](const json& body) {
    const auto r = engine_.batch_invalidate_instance(
        require_layout_id(body), get_instance_name(body), get_incarnation(body),
        body.value("inst_id", kEmptyInstId), parse_digests(body.at("digests"), "digests"));
    return json{{"updated", r.updated}, {"not_found", r.not_found}};
  });

  post_json(srv, "/batch_remove_pool", [this](const json& body) {
    const auto r = engine_.batch_remove_pool(
        require_layout_id(body), parse_digests(body.at("digests"), "digests"),
        body.value("ttl_sec", 0U));
    return json{{"removed", r.removed}, {"not_found", r.not_found}};
  });
}

int IndexHttpServer::bind() {
  bound_port_ = (cfg_.port == 0)
                    ? impl_->server.bind_to_any_port(cfg_.host)
                    : (impl_->server.bind_to_port(cfg_.host, cfg_.port) ? cfg_.port : -1);
  return bound_port_;
}

bool IndexHttpServer::listen_after_bind() { return impl_->server.listen_after_bind(); }
bool IndexHttpServer::listen() { return (bind() >= 0) && listen_after_bind(); }
void IndexHttpServer::stop() {
  if (impl_) impl_->server.stop();
}

}  // namespace kvcm::index
