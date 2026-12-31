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

bool get_optional_bool(const json& obj, const char* key, bool default_val,
                       const char* alias = nullptr) {
  for (const char* k : {key, alias}) {
    if (!k || !obj.contains(k) || obj[k].is_null()) continue;
    if (!obj[k].is_boolean()) {
      throw std::invalid_argument(std::string(k) + " must be a boolean");
    }
    return obj[k].get<bool>();
  }
  return default_val;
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

uint64_t get_optional_u64(const json& obj, const char* key, uint64_t default_val) {
  if (!obj.contains(key) || obj[key].is_null()) return default_val;
  return parse_strict_unsigned(obj[key], key, 0ULL, std::numeric_limits<uint64_t>::max());
}

size_t get_optional_size(const json& obj, const char* key, size_t default_val,
                         size_t min_val = 0,
                         size_t max_val = std::numeric_limits<size_t>::max()) {
  if (!obj.contains(key) || obj[key].is_null()) return default_val;
  return static_cast<size_t>(parse_strict_unsigned(obj[key], key, min_val, max_val));
}

float get_optional_float(const json& obj, const char* key, float default_val,
                         double min_val, double max_val) {
  if (!obj.contains(key) || obj[key].is_null()) return default_val;
  const auto& v = obj[key];
  if (v.is_boolean() || !v.is_number()) {
    throw std::invalid_argument(std::string(key) + " must be a number");
  }
  const double d = v.get<double>();
  if (!std::isfinite(d) || d < min_val || d > max_val) {
    throw std::invalid_argument(std::string(key) + " out of allowed range");
  }
  return static_cast<float>(d);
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
  q.include_fetch_segments =
      get_optional_bool(body, "include_fetch_segments", true, "include_ranges");
  q.include_telemetry = get_optional_bool(body, "include_telemetry", true);
  q.include_hotness = get_optional_bool(body, "include_hotness", false);
  q.record_hotness = get_optional_bool(body, "record_hotness", true);
  q.candidates = parse_candidates(body);
  q.block_size_override = get_optional_u32(body, "block_size", 0U);
  q.hash_seed_override = get_optional_string(body, "hash_seed");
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
                {"found", false},
                {"directory_epoch", sv.directory_epoch}};
  }
  return json{{"session_id", sv.session_id},
              {"found", true},
              {"model_spec", sv.model_spec},
              {"last_instance_name", sv.last_instance_name},
              {"last_inst_id", sv.last_inst_id},
              {"last_instance_live", sv.last_instance_live},
              {"prefix_len", sv.prefix_len},
              {"state", static_cast<uint32_t>(sv.state)},
              {"eta_ms", sv.eta_ms},
              {"reuse_prob", sv.reuse_prob},
              {"updated_at_sec", sv.updated_at_sec},
              {"expires_at_sec", sv.expires_at_sec},
              {"ttl_sec", sv.ttl_sec},
              {"directory_epoch", sv.directory_epoch}};
}

json serialize_telemetry_view(const InstanceTelemetryView& tv) {
  return json{{"waiting_prefill_tokens", tv.waiting_prefill_tokens},
              {"running_prefill_tokens", tv.running_prefill_tokens},
              {"running_requests", tv.running_requests},
              {"waiting_requests", tv.waiting_requests},
              {"estimated_queue_ms", tv.estimated_queue_ms},
              {"hbm_kv_usage_ratio", tv.hbm_kv_usage_ratio},
              {"num_gpu_blocks", tv.num_gpu_blocks},
              {"dram_pool_usage_ratio", tv.dram_pool_usage_ratio},
              {"nic_egress_util", tv.nic_egress_util},
              {"inflight_pull_bytes", tv.inflight_pull_bytes},
              {"updated_at_ms", tv.updated_at_ms},
              {"stale", tv.stale}};
}

json serialize_query_result(const QueryResult& qr) {
  json cands = json::array();
  for (const auto& c : qr.candidates) {
    json segs = json::array();
    for (const auto& s : c.fetch_segments) {
      segs.push_back({{"start", s.start}, {"end", s.end},
                      {"source", to_string(s.source)}, {"media", s.media}});
    }
    json cand_obj{{"instance_name", c.instance_name},
                  {"incarnation", c.incarnation},
                  {"status", to_string(c.status)},
                  {"hbm_prefix_tokens", c.hbm_prefix_tokens},
                  {"speculative_hbm_prefix_tokens", c.speculative_hbm_prefix_tokens},
                  {"local_dram_prefix_tokens", c.local_dram_prefix_tokens},
                  {"fillable_prefix_tokens", c.fillable_prefix_tokens},
                  {"fetch_segments", std::move(segs)}};
    if (c.telemetry.has_value() && c.telemetry->found) {
      cand_obj["telemetry"] = serialize_telemetry_view(*c.telemetry);
    }
    cands.push_back(std::move(cand_obj));
  }
  json out{{"decision_id", qr.decision_id},
           {"model_spec", qr.model_spec},
           {"service_boot_id", qr.service_boot_id},
           {"directory_epoch", qr.directory_epoch},
           {"block_size", qr.block_size},
           {"pool_prefix_tokens", qr.pool_prefix_tokens},
           {"candidates", std::move(cands)}};
  if (qr.session.has_value()) {
    out["session"] = serialize_session_view(*qr.session);
  }
  if (qr.prefix_hotness.has_value()) {
    out["prefix_hotness"] = {{"max_score", qr.prefix_hotness->max_score},
                             {"avg_score", qr.prefix_hotness->avg_score},
                             {"hottest_block_idx", qr.prefix_hotness->hottest_block_idx},
                             {"hottest_block_pool_replicas",
                              qr.prefix_hotness->hottest_block_pool_replicas}};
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

  srv.Get("/healthz", [this](const httplib::Request&, httplib::Response& res) {
    send_json(res, 200,
              {{"status", "ok"},
               {"service_boot_id", engine_.service_boot_id()},
               {"zmq_enabled", ZmqKvEventSubscriber::compiled_with_zmq()}});
  });

  srv.Get("/stats", [this](const httplib::Request&, httplib::Response& res) {
    const auto st = engine_.stats();
    json per_model = json::array();
    for (const auto& mt : st.per_model) {
      per_model.push_back({{"model_spec", mt.model_spec},
                           {"total_chunks", mt.total_chunks},
                           {"inline_chunks", mt.inline_chunks},
                           {"overflow_chunks", mt.overflow_chunks},
                           {"clock_evictions", mt.clock_evictions},
                           {"gc_sweeps", mt.gc_sweeps},
                           {"gc_pruned_inst_refs", mt.gc_pruned_inst_refs},
                           {"gc_shrunk_overflows", mt.gc_shrunk_overflows},
                           {"gc_evicted_rows", mt.gc_evicted_rows}});
    }
    json per_model_hbm = json::array();
    for (const auto& hs : st.per_model_hbm) {
      per_model_hbm.push_back({{"model_spec", hs.model_spec},
                               {"total_chunks", hs.total_chunks},
                               {"inline_chunks", hs.inline_chunks},
                               {"overflow_chunks", hs.overflow_chunks},
                               {"speculative_chunks", hs.speculative_chunks},
                               {"clock_evictions", hs.clock_evictions},
                               {"gc_sweeps", hs.gc_sweeps},
                               {"gc_pruned_slot_refs", hs.gc_pruned_slot_refs},
                               {"gc_shrunk_overflows", hs.gc_shrunk_overflows},
                               {"gc_evicted_rows", hs.gc_evicted_rows}});
    }
    send_json(res, 200,
              {{"service_boot_id", st.service_boot_id},
               {"total_chunks", st.total_chunks},
               {"inline_chunks", st.inline_chunks},
               {"overflow_chunks", st.overflow_chunks},
               {"hbm_total_chunks", st.hbm_total_chunks},
               {"hbm_inline_chunks", st.hbm_inline_chunks},
               {"hbm_overflow_chunks", st.hbm_overflow_chunks},
               {"hbm_speculative_chunks", st.hbm_speculative_chunks},
               {"hbm_clock_evictions", st.hbm_clock_evictions},
               {"hbm_gc_sweeps", st.hbm_gc_sweeps},
               {"hbm_gc_pruned_slot_refs", st.hbm_gc_pruned_slot_refs},
               {"hbm_gc_shrunk_overflows", st.hbm_gc_shrunk_overflows},
               {"hbm_gc_evicted_rows", st.hbm_gc_evicted_rows},
               {"live_instances", st.live_instances},
               {"replaced_blacklist", st.replaced_blacklist},
               {"next_inst_id", st.next_inst_id},
               {"next_hbm_slot_id", st.next_hbm_slot_id},
               {"directory_epoch", st.directory_epoch},
               {"model_count", st.model_count},
               {"active_sessions", st.active_sessions},
               {"session_evictions", st.session_evictions},
               {"session_gc_sweeps", st.session_gc_sweeps},
               {"session_gc_evicted", st.session_gc_evicted},
               {"referenced_blocks", st.referenced_blocks},
               {"telemetry_instances", st.telemetry_instances},
               {"hotness_sketch_bytes", st.hotness_sketch_bytes},
               {"hotness_decays", st.hotness_decays},
               {"zmq_subscriptions", st.zmq_subscriptions},
               {"zmq_msgs_received", st.zmq_msgs_received},
               {"zmq_blocks_stored", st.zmq_blocks_stored},
               {"zmq_blocks_removed", st.zmq_blocks_removed},
               {"zmq_all_cleared", st.zmq_all_cleared},
               {"zmq_seq_gaps", st.zmq_seq_gaps},
               {"zmq_publisher_restarts", st.zmq_publisher_restarts},
               {"zmq_decode_errors", st.zmq_decode_errors},
               {"clock_evictions", st.clock_evictions},
               {"gc_sweeps", st.gc_sweeps},
               {"gc_pruned_inst_refs", st.gc_pruned_inst_refs},
               {"gc_shrunk_overflows", st.gc_shrunk_overflows},
               {"gc_evicted_rows", st.gc_evicted_rows},
               {"rss_bytes", st.rss_bytes},
               {"vm_size_bytes", st.vm_size_bytes},
               {"zmq_enabled", ZmqKvEventSubscriber::compiled_with_zmq()},
               {"per_model", std::move(per_model)},
               {"per_model_hbm", std::move(per_model_hbm)}});
  });

  post_json(srv, "/instances/register", [this](const json& body) {
    const std::string name = get_instance_name(body);
    const std::string inc = get_incarnation(body);
    if (name.empty()) throw std::invalid_argument("instance_name is required");
    if (inc.empty()) throw std::invalid_argument("incarnation is required");
    const auto r = engine_.register_instance(name, inc);
    return json{{"service_boot_id", engine_.service_boot_id()},
                {"instance_name", name},
                {"incarnation", inc},
                {"inst_id", r.inst_id},
                {"hbm_slot_id", r.hbm_slot_id},
                {"replaced_inst_id", r.replaced_inst_id},
                {"directory_epoch", r.directory_epoch},
                {"reused_existing", r.reused_existing}};
  });

  post_json(srv, "/instances/unregister", [this](const json& body) {
    const std::string name = get_instance_name(body);
    if (name.empty()) throw std::invalid_argument("instance_name is required");
    const auto r = engine_.unregister_instance(name, get_incarnation(body));
    return json{{"unregistered", r.unregistered},
                {"inst_id", r.inst_id},
                {"hbm_slot_id", r.hbm_slot_id},
                {"directory_epoch", r.directory_epoch}};
  });

  post_json(srv, "/instances/telemetry", [this](const json& body) {
    std::vector<TelemetryUpdateItem> items;
    auto parse_one = [](const json& obj) -> TelemetryUpdateItem {
      if (!obj.is_object()) throw std::invalid_argument("telemetry item must be an object");
      TelemetryUpdateItem it;
      it.instance_name = get_instance_name(obj);
      it.incarnation = get_incarnation(obj);
      it.inst_id = get_optional_u32(obj, "inst_id", kEmptyInstId);
      it.waiting_prefill_tokens = get_optional_u32(obj, "waiting_prefill_tokens", 0U);
      it.running_prefill_tokens = get_optional_u32(obj, "running_prefill_tokens", 0U);
      it.running_requests = get_optional_u32(obj, "running_requests", 0U);
      it.waiting_requests = get_optional_u32(obj, "waiting_requests", 0U);
      it.estimated_queue_ms = get_optional_u32(obj, "estimated_queue_ms", 0U);
      it.hbm_kv_usage_ratio = get_optional_float(obj, "hbm_kv_usage_ratio", 0.0f, 0.0, 1.0);
      it.num_gpu_blocks = get_optional_u32(obj, "num_gpu_blocks", 0U);
      it.dram_pool_usage_ratio = get_optional_float(obj, "dram_pool_usage_ratio", 0.0f, 0.0, 1.0);
      it.nic_egress_util = get_optional_float(obj, "nic_egress_util", 0.0f, 0.0, 1.0);
      it.inflight_pull_bytes = get_optional_u64(obj, "inflight_pull_bytes", 0ULL);
      it.updated_at_ms = get_optional_u64(obj, "updated_at_ms", 0ULL);
      return it;
    };
    if (body.contains("items")) {
      if (!body["items"].is_array()) throw std::invalid_argument("items must be an array");
      items.reserve(body["items"].size());
      for (const auto& elem : body["items"]) items.push_back(parse_one(elem));
    } else {
      items.push_back(parse_one(body));
    }
    const auto r = engine_.update_telemetry(items);
    return json{{"applied", r.applied}, {"skipped_unknown", r.skipped_unknown}};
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
        get_optional_size(body, "max_chunks", defaults.max_chunks),
        get_optional_size(body, "max_hbm_chunks", defaults.max_hbm_chunks)};
    const auto& c = engine_.register_model_spec(cfg)->config();
    return json{{"model_spec", c.model_spec},
                {"model_id", c.model_id},
                {"kv_dtype", c.kv_dtype},
                {"block_size", c.block_size},
                {"hash_seed", c.hash_seed},
                {"num_shards", c.num_shards},
                {"max_chunks", c.max_chunks},
                {"max_hbm_chunks", c.max_hbm_chunks}};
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
    return json{{"applied", r.applied},
                {"skipped_dead", r.skipped_dead},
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

  post_json(srv, "/batch_invalidate_instance", [this](const json& body) {
    const auto r = engine_.batch_invalidate_instance(
        require_model_spec(body), get_instance_name(body), get_incarnation(body),
        get_optional_u32(body, "inst_id", kEmptyInstId),
        parse_digests(body.at("digests"), "digests"));
    return json{{"updated", r.updated}, {"not_found", r.not_found}};
  });

  post_json(srv, "/batch_remove_pool", [this](const json& body) {
    const uint8_t clear_media = static_cast<uint8_t>(
        get_optional_u32(body, "clear_media", kMediaNone, 0U, kMaxMediaMask));
    const auto r = engine_.batch_remove_pool(
        require_model_spec(body), parse_digests(body.at("digests"), "digests"),
        get_optional_u32(body, "ttl_sec", 0U), 0U, clear_media);
    return json{{"removed", r.removed}, {"not_found", r.not_found}};
  });

  post_json(srv, "/hbm/events", [this](const json& body) {
    HbmEventsInput ev;
    ev.model_spec = require_model_spec(body);
    ev.instance_name = get_instance_name(body);
    ev.incarnation = get_incarnation(body);
    if (ev.instance_name.empty()) {
      throw std::invalid_argument("instance_name is required");
    }
    ev.all_cleared = get_optional_bool(body, "all_cleared", false);
    if (body.contains("stored") && !body["stored"].is_null()) {
      ev.stored = parse_digests(body["stored"], "stored");
    }
    if (body.contains("removed") && !body["removed"].is_null()) {
      ev.removed = parse_digests(body["removed"], "removed");
    }
    const auto r = engine_.apply_hbm_events(ev);
    return json{{"hbm_slot_id", r.hbm_slot_id},
                {"stored_applied", r.stored_applied},
                {"removed_applied", r.removed_applied},
                {"skipped_dead", r.skipped_dead},
                {"epoch_advanced", r.epoch_advanced},
                {"directory_epoch", r.directory_epoch}};
  });

  post_json(srv, "/hbm/snapshot", [this](const json& body) {
    const std::string name = get_instance_name(body);
    if (name.empty()) throw std::invalid_argument("instance_name is required");
    std::vector<Digest32> digests;
    if (body.contains("digests") && !body["digests"].is_null()) {
      digests = parse_digests(body["digests"], "digests");
    }
    const auto r = engine_.apply_hbm_snapshot(require_model_spec(body), name,
                                              get_incarnation(body), digests);
    return json{{"hbm_slot_id", r.hbm_slot_id},
                {"stored_applied", r.stored_applied},
                {"skipped_dead", r.skipped_dead},
                {"epoch_advanced", r.epoch_advanced},
                {"directory_epoch", r.directory_epoch}};
  });

  post_json(srv, "/hbm/speculative", [this](const json& body) {
    const std::string name = get_instance_name(body);
    if (name.empty()) throw std::invalid_argument("instance_name is required");
    const uint32_t ttl_sec = get_optional_u32(
        body, "ttl_sec", kDefaultSpeculativeTtlSec, 1U, kMaxSpeculativeTtlSec);
    const bool cancel = get_optional_bool(body, "cancel", false);
    const auto r = engine_.apply_hbm_speculative(
        require_model_spec(body), name, get_incarnation(body),
        parse_digests(body.at("digests"), "digests"), ttl_sec, cancel);
    return json{{"applied", r.applied}, {"skipped_dead", r.skipped_dead}};
  });

  post_json(srv, "/hbm/subscriptions/add", [this](const json& body) {
    ZmqSubscriptionSpec spec;
    spec.endpoint = get_optional_string(body, "endpoint");
    spec.model_spec = require_model_spec(body);
    spec.instance_name = get_instance_name(body);
    spec.topic_prefix = get_optional_string(body, "topic_prefix");
    spec.default_block_size = get_optional_u32(body, "block_size", 0U);
    spec.hash_seed = get_optional_string(body, "hash_seed");
    spec.dual_key_capacity =
        get_optional_size(body, "dual_key_capacity", size_t{262144}, 64U);
    if (spec.endpoint.empty()) throw std::invalid_argument("endpoint is required");
    if (spec.instance_name.empty()) throw std::invalid_argument("instance_name is required");
    const bool ok = engine_.add_zmq_subscription(std::move(spec));
    return json{{"subscribed", ok},
                {"zmq_enabled", ZmqKvEventSubscriber::compiled_with_zmq()}};
  });

  post_json(srv, "/hbm/subscriptions/remove", [this](const json& body) {
    const std::string ep = get_optional_string(body, "endpoint");
    if (ep.empty()) throw std::invalid_argument("endpoint is required");
    const bool ok = engine_.remove_zmq_subscription(ep);
    return json{{"removed", ok}};
  });

  srv.Get("/hbm/subscriptions", [this](const httplib::Request&, httplib::Response& res) {
    const auto list = engine_.list_zmq_subscriptions();
    json arr = json::array();
    for (const auto& s : list) {
      arr.push_back({{"endpoint", s.endpoint},
                     {"model_spec", s.model_spec},
                     {"instance_name", s.instance_name},
                     {"topic_prefix", s.topic_prefix},
                     {"connected", s.connected},
                     {"last_seq", s.last_seq},
                     {"has_seq", s.has_seq},
                     {"publisher_id", s.publisher_id},
                     {"msgs_received", s.msgs_received},
                     {"batches_applied", s.batches_applied},
                     {"blocks_stored", s.blocks_stored},
                     {"blocks_removed", s.blocks_removed},
                     {"all_cleared", s.all_cleared},
                     {"publisher_restarts", s.publisher_restarts},
                     {"seq_gaps", s.seq_gaps},
                     {"ignored_non_gpu", s.ignored_non_gpu},
                     {"unresolved_int_hashes", s.unresolved_int_hashes},
                     {"decode_errors", s.decode_errors},
                     {"dual_key_size", s.dual_key_size}});
    }
    send_json(res, 200,
              {{"zmq_enabled", ZmqKvEventSubscriber::compiled_with_zmq()},
               {"subscriptions", std::move(arr)}});
  });

  post_json(srv, "/sessions/upsert", [this](const json& body) {
    const std::string sid = require_session_id(body);
    std::string model_spec = get_optional_string(body, "model_spec");
    std::string last_inst_name = get_optional_string(body, "last_instance_name");

    SessionTable::UpsertInput in;
    in.session_id = sid;
    in.model_spec = std::move(model_spec);
    in.last_instance_name = std::move(last_inst_name);
    in.last_inst_id = get_optional_u32(body, "last_inst_id", kEmptyInstId);
    in.state = static_cast<SessionState>(get_optional_u32(
        body, "state", static_cast<uint32_t>(SessionState::kActive), 0U, kMaxSessionState));
    in.eta_ms = get_optional_u32(body, "eta_ms", 0U);
    in.reuse_prob = get_optional_float(body, "reuse_prob", 0.0f, 0.0, 1.0);
    in.merge_prefix = get_optional_bool(body, "merge_prefix", false);
    if (body.contains("ttl_sec") && !body["ttl_sec"].is_null()) {
      in.ttl_sec = static_cast<uint32_t>(parse_strict_unsigned(
          body["ttl_sec"], "ttl_sec", 0U, std::numeric_limits<uint32_t>::max()));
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
    return json{{"session_id", sid},
                {"stored", r.stored},
                {"created", r.created},
                {"expired_immediately", r.expired_immediately},
                {"last_inst_id", r.last_inst_id},
                {"last_instance_live", r.last_instance_live},
                {"expires_at_sec", r.expires_at_sec},
                {"updated_at_sec", r.updated_at_sec},
                {"prefix_len", r.prefix_len},
                {"directory_epoch", r.directory_epoch}};
  });

  post_json(srv, "/sessions/get", [this](const json& body) {
    const std::string sid = require_session_id(body);
    const auto res = engine_.get_session(sid);
    if (!res.record.has_value()) {
      throw NotFoundError("session not found: " + sid);
    }
    const auto& rec = *res.record;
    return json{{"session_id", rec.session_id},
                {"model_spec", rec.model_spec},
                {"last_instance_name", rec.last_instance_name},
                {"last_inst_id", rec.last_inst_id},
                {"last_instance_live", res.last_instance_live},
                {"state", static_cast<uint32_t>(rec.state)},
                {"eta_ms", rec.eta_ms},
                {"reuse_prob", rec.reuse_prob},
                {"ttl_sec", rec.ttl_sec},
                {"expires_at_sec", rec.expires_at_sec},
                {"updated_at_sec", rec.updated_at_sec},
                {"prefix_len", rec.prefix_hashes.size()},
                {"prefix_hashes", serialize_digests(rec.prefix_hashes)},
                {"directory_epoch", res.directory_epoch}};
  });

  post_json(srv, "/sessions/delete", [this](const json& body) {
    const std::string sid = require_session_id(body);
    const auto r = engine_.delete_session(sid);
    if (!r.deleted) {
      throw NotFoundError("session not found: " + sid);
    }
    return json{{"session_id", sid}, {"deleted", true}};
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
