#include "kvcm_index/http_server.h"

#include <cmath>
#include <limits>
#include <stdexcept>
#include <string>
#include <vector>

#include "httplib.h"
#include "nlohmann/json.hpp"

namespace kvcm::index {

namespace {

using json = nlohmann::json;

constexpr uint32_t kMaxMediaMask = kMediaDisk | kMediaLocalDisk | kMediaNof;
constexpr size_t kMaxDrainBatch = 65536;

struct NotFoundError : std::runtime_error {
  using std::runtime_error::runtime_error;
};

void send_json(httplib::Response& res, int status, const json& body) {
  res.status = status;
  res.set_content(body.dump(-1, ' ', false, json::error_handler_t::replace),
                  "application/json");
}

template <typename Fn>
void post_json(httplib::Server& srv, const char* path, Fn&& handler) {
  srv.Post(path, [fn = std::forward<Fn>(handler)](const httplib::Request& req,
                                                  httplib::Response& res) {
    try {
      const auto parsed = json::parse(req.body);
      if (!parsed.is_object()) {
        throw std::invalid_argument("request body must be a JSON object");
      }
      send_json(res, 200, fn(parsed));
    } catch (const json::exception& e) {
      send_json(res, 400, json{{"error", e.what()}});
    } catch (const std::invalid_argument& e) {
      send_json(res, 400, json{{"error", e.what()}});
    } catch (const NotFoundError& e) {
      send_json(res, 404, json{{"error", e.what()}});
    } catch (const std::exception& e) {
      send_json(res, 500, json{{"error", e.what()}});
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

bool get_optional_bool(const json& obj, const char* key, bool default_val) {
  if (!obj.contains(key) || obj[key].is_null()) return default_val;
  if (!obj[key].is_boolean()) {
    throw std::invalid_argument(std::string(key) + " must be a boolean");
  }
  return obj[key].get<bool>();
}

uint64_t parse_strict_unsigned(const json& v, const char* key, uint64_t min_val,
                               uint64_t max_val) {
  if (v.is_boolean() || !v.is_number_integer()) {
    throw std::invalid_argument(std::string(key) + " must be an integer");
  }
  uint64_t val = 0;
  if (v.is_number_unsigned()) {
    val = v.get<uint64_t>();
  } else {
    const int64_t s = v.get<int64_t>();
    if (s < 0) throw std::invalid_argument(std::string(key) + " must be non-negative");
    val = static_cast<uint64_t>(s);
  }
  if (val < min_val || val > max_val) {
    throw std::invalid_argument(std::string(key) + " out of allowed range");
  }
  return val;
}

uint32_t get_optional_u32(const json& obj, const char* key, uint32_t default_val,
                          uint32_t min_val = 0,
                          uint32_t max_val = std::numeric_limits<uint32_t>::max()) {
  if (!obj.contains(key) || obj[key].is_null()) return default_val;
  return static_cast<uint32_t>(parse_strict_unsigned(obj[key], key, min_val, max_val));
}

size_t get_optional_size(const json& obj, const char* key, size_t default_val,
                         size_t min_val = 0,
                         size_t max_val = std::numeric_limits<size_t>::max()) {
  if (!obj.contains(key) || obj[key].is_null()) return default_val;
  return static_cast<size_t>(parse_strict_unsigned(obj[key], key, min_val, max_val));
}

std::string get_instance_name(const json& obj) {
  return get_optional_string(obj, "instance_name", "instance_id");
}

std::string get_incarnation(const json& obj) {
  return get_optional_string(obj, "incarnation", "generation");
}

std::string require_model_spec(const json& body) {
  const std::string ms = get_optional_string(body, "model_spec");
  if (ms.empty()) throw std::invalid_argument("model_spec is required");
  if (ms.size() > kMaxModelSpecLen) {
    throw std::invalid_argument("model_spec exceeds max length (256)");
  }
  return ms;
}

std::string get_optional_branch_id(const json& body) {
  std::string bid = get_optional_string(body, "branch_id");
  if (bid.size() > kMaxBranchIdLen) {
    throw std::invalid_argument("branch_id exceeds max length (128)");
  }
  return bid;
}

std::vector<CandidateInput> parse_candidates(const json& j) {
  std::vector<CandidateInput> out;
  if (!j.contains("candidates") || j["candidates"].is_null()) return out;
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
  q.model_spec = require_model_spec(body);
  q.decision_id = get_optional_string(body, "decision_id");
  q.session_id = get_optional_string(body, "session_id");
  if (q.session_id.size() > kMaxSessionIdLen) {
    throw std::invalid_argument("session_id exceeds max length (256)");
  }
  q.branch_id = get_optional_branch_id(body);
  q.include_ranges = get_optional_bool(body, "include_ranges", true);
  q.candidates = parse_candidates(body);
  q.block_size_override = get_optional_u32(body, "block_size", 0U);
  q.hash_seed_override = get_optional_string(body, "hash_seed");
}

float get_optional_prob(const json& obj, const char* key, float default_val) {
  if (!obj.contains(key) || obj[key].is_null()) return default_val;
  const auto& v = obj[key];
  if (v.is_boolean() || !v.is_number()) {
    throw std::invalid_argument(std::string(key) + " must be a number");
  }
  const double d = v.get<double>();
  if (!std::isfinite(d) || d < 0.0 || d > 1.0) {
    throw std::invalid_argument(std::string(key) + " must be within [0.0, 1.0]");
  }
  return static_cast<float>(d);
}

std::string require_session_id(const json& body) {
  const std::string sid = get_optional_string(body, "session_id");
  if (sid.empty()) throw std::invalid_argument("session_id is required");
  if (sid.size() > kMaxSessionIdLen) {
    throw std::invalid_argument("session_id exceeds max length (256)");
  }
  return sid;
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

json serialize_digests(const std::vector<Digest32>& hashes) {
  json out = json::array();
  for (const auto& h : hashes) out.push_back(h.to_hex());
  return out;
}

PoolState parse_pool_state(const json& v) {
  if (!v.is_boolean() && v.is_number_integer()) {
    const int64_t n = v.get<int64_t>();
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

json serialize_session_view(const SessionView& sv) {
  if (!sv.found) {
    return json{{"session_id", sv.session_id},
                {"branch_id", sv.branch_id},
                {"found", false}};
  }
  return json{{"session_id", sv.session_id},
              {"branch_id", sv.branch_id},
              {"parent_branch_id", sv.parent_branch_id},
              {"found", true},
              {"model_spec", sv.model_spec},
              {"last_instance_name", sv.last_instance_name},
              {"last_inst_id", sv.last_inst_id},
              {"last_instance_live", sv.last_instance_live},
              {"context_version", sv.context_version},
              {"state", static_cast<uint32_t>(sv.state)},
              {"eta_ms", sv.eta_ms},
              {"reuse_prob", sv.reuse_prob},
              {"ttl_sec", sv.ttl_sec},
              {"expires_at_sec", sv.expires_at_sec},
              {"updated_at_sec", sv.updated_at_sec},
              {"frontier_hash", sv.has_frontier ? sv.frontier_hash.to_hex() : std::string{}},
              {"prefix_len", sv.prefix_len}};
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
  json out{{"decision_id", qr.decision_id}, {"model_spec", qr.model_spec},
           {"directory_epoch", qr.directory_epoch}, {"block_size", qr.block_size},
           {"pool_prefix_tokens", qr.pool_prefix_tokens}, {"candidates", std::move(cands)}};
  if (qr.session.has_value()) {
    out["session"] = serialize_session_view(*qr.session);
  }
  return out;
}

}  // namespace

struct IndexHttpServer::Impl {
  httplib::Server server;
};

IndexHttpServer::IndexHttpServer(IndexEngine& engine, HttpServerConfig cfg)
    : engine_(engine), cfg_(std::move(cfg)), impl_(std::make_unique<Impl>()) {
  const size_t n_threads = std::max<size_t>(1, cfg_.threads);
  const size_t max_queue = cfg_.max_queued_requests;
  impl_->server.new_task_queue = [n_threads, max_queue]() {
    return new httplib::ThreadPool(n_threads, max_queue);
  };
  impl_->server.set_tcp_nodelay(true);
  impl_->server.set_keep_alive_max_count(cfg_.keep_alive_max_count);
  impl_->server.set_keep_alive_timeout(cfg_.keep_alive_timeout_sec);
  if (cfg_.max_payload_bytes > 0) {
    impl_->server.set_payload_max_length(cfg_.max_payload_bytes);
  }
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
    json per_model = json::array();
    for (const auto& mt : st.per_model) {
      per_model.push_back({{"model_spec", mt.model_spec}, {"total_chunks", mt.total_chunks},
                           {"inline_chunks", mt.inline_chunks},
                           {"overflow_chunks", mt.overflow_chunks},
                           {"clock_evictions", mt.clock_evictions}, {"gc_sweeps", mt.gc_sweeps},
                           {"gc_pruned_inst_refs", mt.gc_pruned_inst_refs},
                           {"gc_shrunk_overflows", mt.gc_shrunk_overflows},
                           {"gc_evicted_rows", mt.gc_evicted_rows}});
    }
    send_json(res, 200,
              {{"total_chunks", st.total_chunks}, {"inline_chunks", st.inline_chunks},
               {"overflow_chunks", st.overflow_chunks}, {"live_instances", st.live_instances},
               {"tombstones", st.tombstones}, {"next_inst_id", st.next_inst_id},
               {"directory_epoch", st.directory_epoch}, {"model_count", st.model_count},
               {"active_sessions", st.active_sessions},
               {"session_evictions", st.session_evictions},
               {"session_gc_sweeps", st.session_gc_sweeps},
               {"session_gc_evicted", st.session_gc_evicted},
               {"referenced_blocks", st.referenced_blocks},
               {"zero_ref_queue_size", st.zero_ref_queue_size},
               {"zero_ref_enqueued_total", st.zero_ref_enqueued_total},
               {"zero_ref_drained_total", st.zero_ref_drained_total},
               {"zero_ref_dropped_total", st.zero_ref_dropped_total},
               {"clock_evictions", st.clock_evictions}, {"gc_sweeps", st.gc_sweeps},
               {"gc_pruned_inst_refs", st.gc_pruned_inst_refs},
               {"gc_shrunk_overflows", st.gc_shrunk_overflows},
               {"gc_evicted_rows", st.gc_evicted_rows}, {"rss_bytes", st.rss_bytes},
               {"vm_size_bytes", st.vm_size_bytes}, {"per_model", std::move(per_model)}});
  });

  post_json(srv, "/instances/register", [this](const json& body) {
    const std::string name = get_instance_name(body);
    const std::string inc = get_incarnation(body);
    if (name.empty()) throw std::invalid_argument("instance_name is required");
    if (inc.empty()) throw std::invalid_argument("incarnation is required");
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

  post_json(srv, "/models/register", [this](const json& body) {
    const auto& defaults = engine_.config().model_defaults;
    const std::string seed = get_optional_string(body, "hash_seed");
    const std::string kv_dtype = get_optional_string(body, "kv_dtype");
    ModelSpecConfig cfg{
        require_model_spec(body),
        get_optional_string(body, "model_id"),
        kv_dtype.empty() ? defaults.kv_dtype : kv_dtype,
        get_optional_u32(body, "block_size", defaults.block_size, 1U),
        seed.empty() ? defaults.hash_seed : seed,
        get_optional_size(body, "num_shards", defaults.num_shards, 1U, kMaxShards),
        get_optional_size(body, "max_chunks", defaults.max_chunks)};
    const auto& c = engine_.register_model_spec(cfg)->config();
    return json{{"model_spec", c.model_spec}, {"model_id", c.model_id},
                {"kv_dtype", c.kv_dtype},     {"block_size", c.block_size},
                {"hash_seed", c.hash_seed},   {"num_shards", c.num_shards},
                {"max_chunks", c.max_chunks}};
  });

  post_json(srv, "/query", [this](const json& body) {
    if (!body.contains("token_ids") || !body["token_ids"].is_array()) {
      throw std::invalid_argument("token_ids array is required");
    }
    QueryByTokensRequest q;
    parse_query_common(body, q);
    q.token_ids.reserve(body["token_ids"].size());
    for (const auto& t : body["token_ids"]) {
      if (t.is_boolean() || !t.is_number_integer()) {
        throw std::invalid_argument("token_ids must contain integers");
      }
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
        require_model_spec(body), get_instance_name(body), get_incarnation(body),
        get_optional_u32(body, "inst_id", kEmptyInstId),
        parse_digests(body.at("digests"), "digests"),
        static_cast<uint8_t>(get_optional_u32(body, "media", 0U, 0U, kMaxMediaMask)),
        get_optional_u32(body, "ttl_sec", 0U), &resolved_id);
    return json{{"applied", r.applied}, {"skipped_dead", r.skipped_dead},
                {"inst_id", resolved_id},
                {"directory_epoch", engine_.directory().directory_epoch()}};
  });

  post_json(srv, "/batch_apply_pool_status", [this](const json& body) {
    const auto& items_json = body.at("items");
    if (!items_json.is_array()) throw std::invalid_argument("items must be an array");
    std::vector<PoolStatusItem> items;
    items.reserve(items_json.size());
    for (const auto& it : items_json) {
      if (!it.is_object()) throw std::invalid_argument("each item must be an object");
      if (!it.contains("digest") || !it["digest"].is_string()) {
        throw std::invalid_argument("item digest must be a 64-hex string");
      }
      auto d = Digest32::from_hex(it["digest"].get_ref<const std::string&>());
      if (!d.has_value()) throw std::invalid_argument("invalid digest in items");
      PoolStatusItem psi{
          *d, parse_pool_state(it.at("pool_state")),
          static_cast<uint8_t>(get_optional_u32(it, "media", 0U, 0U, kMaxMediaMask)),
          std::nullopt};
      if (it.contains("ttl_sec") && !it["ttl_sec"].is_null()) {
        psi.ttl_sec = static_cast<uint32_t>(parse_strict_unsigned(
            it["ttl_sec"], "ttl_sec", 0U, std::numeric_limits<uint32_t>::max()));
      }
      items.push_back(psi);
    }
    const auto r = engine_.batch_apply_pool_status(require_model_spec(body), items);
    return json{{"applied", r.applied}};
  });

  // Target-state reserved endpoint for single-instance read-miss invalidation.
  post_json(srv, "/batch_invalidate_instance", [this](const json& body) {
    const auto r = engine_.batch_invalidate_instance(
        require_model_spec(body), get_instance_name(body), get_incarnation(body),
        get_optional_u32(body, "inst_id", kEmptyInstId),
        parse_digests(body.at("digests"), "digests"));
    return json{{"updated", r.updated}, {"not_found", r.not_found}};
  });

  post_json(srv, "/batch_remove_pool", [this](const json& body) {
    const auto r = engine_.batch_remove_pool(
        require_model_spec(body), parse_digests(body.at("digests"), "digests"),
        get_optional_u32(body, "ttl_sec", 0U));
    return json{{"removed", r.removed}, {"not_found", r.not_found}};
  });

  post_json(srv, "/sessions/upsert", [this](const json& body) {
    const std::string sid = require_session_id(body);
    std::string branch_id = get_optional_branch_id(body);
    std::string parent_branch_id = get_optional_string(body, "parent_branch_id");
    std::string model_spec = get_optional_string(body, "model_spec");
    std::string last_inst_name = get_optional_string(body, "last_instance_name");

    SessionTable::UpsertInput in;
    in.session_id = sid;
    in.branch_id = std::move(branch_id);
    in.parent_branch_id = std::move(parent_branch_id);
    in.model_spec = std::move(model_spec);
    in.last_instance_name = std::move(last_inst_name);
    in.last_inst_id = get_optional_u32(body, "last_inst_id", kEmptyInstId);
    in.context_version = get_optional_u32(body, "context_version", 0U);
    in.state = static_cast<SessionState>(get_optional_u32(
        body, "state", static_cast<uint32_t>(SessionState::kActive), 0U, kMaxSessionState));
    in.eta_ms = get_optional_u32(body, "eta_ms", 0U);
    in.reuse_prob = get_optional_prob(body, "reuse_prob", 0.0f);
    if (body.contains("ttl_sec") && !body["ttl_sec"].is_null()) {
      in.ttl_sec = static_cast<uint32_t>(parse_strict_unsigned(
          body["ttl_sec"], "ttl_sec", 0U, std::numeric_limits<uint32_t>::max()));
    }
    if (body.contains("frontier_hash") && !body["frontier_hash"].is_null()) {
      if (!body["frontier_hash"].is_string()) {
        throw std::invalid_argument("frontier_hash must be a 64-hex string");
      }
      const auto& fh_str = body["frontier_hash"].get_ref<const std::string&>();
      if (!fh_str.empty()) {
        auto d = Digest32::from_hex(fh_str);
        if (!d.has_value()) {
          throw std::invalid_argument("invalid 64-hex frontier_hash");
        }
        in.frontier_hash = *d;
      }
    }
    if (body.contains("prefix_hashes") && !body["prefix_hashes"].is_null()) {
      const auto& ph = body["prefix_hashes"];
      if (!ph.is_array()) {
        throw std::invalid_argument("prefix_hashes must be an array");
      }
      if (ph.size() > kMaxSessionPrefixHashes) {
        throw std::invalid_argument("prefix_hashes exceeds max entries (4096)");
      }
      in.prefix_hashes = parse_digests(ph, "prefix_hashes");
    }

    const auto r = engine_.upsert_session(std::move(in));
    json resp{{"session_id", sid},
              {"branch_id", r.branch_id},
              {"parent_branch_id", r.parent_branch_id},
              {"stored", r.stored},
              {"created", r.created},
              {"expired_immediately", r.expired_immediately},
              {"last_inst_id", r.last_inst_id},
              {"last_instance_live", r.last_instance_live},
              {"expires_at_sec", r.expires_at_sec},
              {"updated_at_sec", r.updated_at_sec},
              {"prefix_len", r.prefix_len},
              {"zero_ref_hashes", serialize_digests(r.zero_ref_hashes)},
              {"directory_epoch", r.directory_epoch}};
    if (!r.zero_ref_hashes.empty()) {
      resp["zero_ref_model_spec"] = r.zero_ref_model_spec;
    }
    return resp;
  });

  post_json(srv, "/sessions/get", [this](const json& body) {
    const std::string sid = require_session_id(body);
    const std::string bid = get_optional_branch_id(body);
    const auto res = engine_.get_session(sid, bid);
    if (!res.record.has_value()) {
      throw NotFoundError("session branch not found: " + sid);
    }
    const auto& rec = *res.record;
    return json{{"session_id", rec.session_id},
                {"branch_id", rec.branch_id},
                {"parent_branch_id", rec.parent_branch_id},
                {"model_spec", rec.model_spec},
                {"last_instance_name", rec.last_instance_name},
                {"last_inst_id", rec.last_inst_id},
                {"last_instance_live", res.last_instance_live},
                {"context_version", rec.context_version},
                {"state", static_cast<uint32_t>(rec.state)},
                {"eta_ms", rec.eta_ms},
                {"reuse_prob", rec.reuse_prob},
                {"ttl_sec", rec.ttl_sec},
                {"expires_at_sec", rec.expires_at_sec},
                {"updated_at_sec", rec.updated_at_sec},
                {"frontier_hash",
                 rec.has_frontier ? rec.frontier_hash.to_hex() : std::string{}},
                {"prefix_len", rec.prefix_hashes.size()},
                {"prefix_hashes", serialize_digests(rec.prefix_hashes)},
                {"directory_epoch", res.directory_epoch}};
  });

  post_json(srv, "/sessions/delete", [this](const json& body) {
    const std::string sid = require_session_id(body);
    const std::string bid = get_optional_branch_id(body);
    const auto r = engine_.delete_session(sid, bid);
    if (!r.deleted) {
      throw NotFoundError("session branch not found: " + sid);
    }
    return json{{"session_id", sid},
                {"branch_id", r.branch_id},
                {"deleted", true},
                {"zero_ref_hashes", serialize_digests(r.zero_ref_hashes)}};
  });

  post_json(srv, "/sessions/drain_zero_ref", [this](const json& body) {
    const std::string ms = get_optional_string(body, "model_spec");
    if (ms.size() > kMaxModelSpecLen) {
      throw std::invalid_argument("model_spec exceeds max length (256)");
    }
    const size_t max_items = get_optional_size(body, "max_items", size_t{1024}, 1U, kMaxDrainBatch);
    const auto r = engine_.drain_zero_ref(max_items, ms);
    json items = json::array();
    for (const auto& ev : r.items) {
      items.push_back({{"model_spec", ev.model_spec},
                       {"digest", ev.digest.to_hex()},
                       {"released_at_sec", ev.released_at_sec}});
    }
    return json{{"items", std::move(items)},
                {"remaining", r.remaining},
                {"dropped_total", r.dropped_total}};
  });

  post_json(srv, "/blocks/ref_counts", [this](const json& body) {
    const std::string ms = require_model_spec(body);
    const auto digests = parse_digests(body.at("digests"), "digests");
    const auto counts = engine_.get_block_ref_counts(ms, digests);
    return json{{"model_spec", ms}, {"ref_counts", counts}};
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
