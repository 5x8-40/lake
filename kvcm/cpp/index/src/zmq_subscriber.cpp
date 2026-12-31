#include "kvcm_index/zmq_subscriber.h"

#include <algorithm>
#include <cctype>
#include <cstring>
#include <stdexcept>
#include <utility>

#include <nlohmann/json.hpp>

#include "kvcm_index/hasher.h"

#ifdef KVCM_HAS_ZMQ
#include <zmq.h>
#endif

namespace kvcm::index {

namespace {

using json = nlohmann::json;

std::string to_lower_ascii(std::string s) {
  for (char& c : s) c = static_cast<char>(std::tolower(static_cast<unsigned char>(c)));
  return s;
}

bool is_gpu_medium(const std::string& medium, const std::string& ownership) {
  if (!ownership.empty()) {
    const std::string own = to_lower_ascii(ownership);
    if (own != "engine" && own != "gpu" && own != "hbm") return false;
  }
  if (medium.empty()) return true;
  const std::string m = to_lower_ascii(medium);
  return m == "gpu" || m == "hbm";
}

bool parse_hash_key(const json& j, DecodedHashKey& out) {
  if (j.is_binary()) {
    const auto& bin = j.get_binary();
    if (bin.size() == 32) {
      out.is_digest32 = true;
      std::memcpy(out.digest.bytes.data(), bin.data(), 32);
      return true;
    }
    if (bin.size() == 8) {
      uint64_t v = 0;
      std::memcpy(&v, bin.data(), 8);
      out.is_digest32 = false;
      out.engine_hash = v;
      return true;
    }
    return false;
  }
  if (j.is_number_integer()) {
    out.is_digest32 = false;
    out.engine_hash = static_cast<uint64_t>(j.get<int64_t>());
    return true;
  }
  if (j.is_number_unsigned()) {
    out.is_digest32 = false;
    out.engine_hash = j.get<uint64_t>();
    return true;
  }
  if (j.is_string()) {
    const std::string s = j.get<std::string>();
    if (s.size() == 64) {
      auto parsed = Digest32::from_hex(s);
      if (parsed.has_value()) {
        out.is_digest32 = true;
        out.digest = *parsed;
        return true;
      }
    }
    return false;
  }
  return false;
}

void parse_hash_list(const json& arr, std::vector<DecodedHashKey>& out) {
  if (!arr.is_array()) return;
  out.reserve(arr.size());
  for (const auto& item : arr) {
    DecodedHashKey k;
    if (parse_hash_key(item, k)) out.push_back(k);
  }
}

void parse_token_ids(const json& arr, std::vector<int64_t>& out) {
  if (!arr.is_array()) return;
  out.reserve(arr.size());
  for (const auto& item : arr) {
    if (item.is_number_integer()) {
      out.push_back(item.get<int64_t>());
    } else if (item.is_number_unsigned()) {
      out.push_back(static_cast<int64_t>(item.get<uint64_t>()));
    }
  }
}

std::string optional_string(const json& j) {
  if (j.is_string()) return j.get<std::string>();
  return {};
}

#ifdef KVCM_HAS_ZMQ
uint64_t read_be_u64(const uint8_t* p) noexcept {
  return (static_cast<uint64_t>(p[0]) << 56) | (static_cast<uint64_t>(p[1]) << 48) |
         (static_cast<uint64_t>(p[2]) << 40) | (static_cast<uint64_t>(p[3]) << 32) |
         (static_cast<uint64_t>(p[4]) << 24) | (static_cast<uint64_t>(p[5]) << 16) |
         (static_cast<uint64_t>(p[6]) << 8) | static_cast<uint64_t>(p[7]);
}
#endif

bool decode_single_event(const json& ev, DecodedKvEvent& out) {
  if (ev.is_object()) {
    const std::string type = ev.value("type", "");
    if (type == "BlockStored") {
      out.kind = KvEventKind::kBlockStored;
      if (ev.contains("block_hashes")) parse_hash_list(ev["block_hashes"], out.block_hashes);
      if (ev.contains("parent_block_hash") && !ev["parent_block_hash"].is_null()) {
        DecodedHashKey pk;
        if (parse_hash_key(ev["parent_block_hash"], pk)) out.parent_hash = pk;
      }
      if (ev.contains("token_ids")) parse_token_ids(ev["token_ids"], out.token_ids);
      if (ev.contains("block_size") && ev["block_size"].is_number_integer()) {
        const int64_t bs = ev["block_size"].get<int64_t>();
        if (bs > 0) out.block_size = static_cast<uint32_t>(bs);
      }
      if (ev.contains("medium")) out.medium = optional_string(ev["medium"]);
      if (ev.contains("ownership")) out.ownership = optional_string(ev["ownership"]);
      return true;
    }
    if (type == "BlockRemoved") {
      out.kind = KvEventKind::kBlockRemoved;
      if (ev.contains("block_hashes")) parse_hash_list(ev["block_hashes"], out.block_hashes);
      if (ev.contains("medium")) out.medium = optional_string(ev["medium"]);
      if (ev.contains("ownership")) out.ownership = optional_string(ev["ownership"]);
      return true;
    }
    if (type == "AllBlocksCleared") {
      out.kind = KvEventKind::kAllBlocksCleared;
      if (ev.contains("medium")) out.medium = optional_string(ev["medium"]);
      return true;
    }
    return false;
  }

  // msgspec array_like=True, tag=True format: ["BlockStored", block_hashes, parent, tokens, block_size, ...]
  if (ev.is_array() && !ev.empty() && ev[0].is_string()) {
    const std::string type = ev[0].get<std::string>();
    if (type == "BlockStored") {
      out.kind = KvEventKind::kBlockStored;
      if (ev.size() > 1) parse_hash_list(ev[1], out.block_hashes);
      if (ev.size() > 2 && !ev[2].is_null()) {
        DecodedHashKey pk;
        if (parse_hash_key(ev[2], pk)) out.parent_hash = pk;
      }
      if (ev.size() > 3) parse_token_ids(ev[3], out.token_ids);
      if (ev.size() > 4 && ev[4].is_number_integer()) {
        const int64_t bs = ev[4].get<int64_t>();
        if (bs > 0) out.block_size = static_cast<uint32_t>(bs);
      }
      // Position 5 is lora_id, position 6 is medium in vLLM / llm-d EventBatch.
      if (ev.size() > 6) out.medium = optional_string(ev[6]);
      return true;
    }
    if (type == "BlockRemoved") {
      out.kind = KvEventKind::kBlockRemoved;
      if (ev.size() > 1) parse_hash_list(ev[1], out.block_hashes);
      if (ev.size() > 2) out.medium = optional_string(ev[2]);
      return true;
    }
    if (type == "AllBlocksCleared") {
      out.kind = KvEventKind::kAllBlocksCleared;
      if (ev.size() > 1) out.medium = optional_string(ev[1]);
      return true;
    }
    return false;
  }

  return false;
}

}  // namespace

DecodedEventBatch decode_kv_event_batch(const uint8_t* data, size_t len) {
  if (data == nullptr || len == 0) {
    throw std::runtime_error("empty kv event batch payload");
  }
  const json root = json::from_msgpack(data, data + len);
  DecodedEventBatch batch;

  const json* events_ptr = nullptr;
  if (root.is_array()) {
    if (root.size() < 2) {
      throw std::runtime_error("EventBatch array must have at least 2 elements [ts, events]");
    }
    if (root[0].is_number()) batch.ts = root[0].get<double>();
    events_ptr = &root[1];
    if (root.size() > 2 && root[2].is_number_integer()) {
      batch.data_parallel_rank = root[2].get<int32_t>();
    }
    if (root.size() > 3 && !root[3].is_null()) {
      if (root[3].is_string()) {
        batch.publisher_id = root[3].get<std::string>();
      } else if (root[3].is_number_integer()) {
        batch.publisher_id = std::to_string(root[3].get<int64_t>());
      }
    }
  } else if (root.is_object()) {
    if (root.contains("ts") && root["ts"].is_number()) batch.ts = root["ts"].get<double>();
    if (root.contains("events")) events_ptr = &root["events"];
    if (root.contains("data_parallel_rank") && root["data_parallel_rank"].is_number_integer()) {
      batch.data_parallel_rank = root["data_parallel_rank"].get<int32_t>();
    }
    if (root.contains("publisher_id") && !root["publisher_id"].is_null()) {
      if (root["publisher_id"].is_string()) {
        batch.publisher_id = root["publisher_id"].get<std::string>();
      } else if (root["publisher_id"].is_number_integer()) {
        batch.publisher_id = std::to_string(root["publisher_id"].get<int64_t>());
      }
    }
  } else {
    throw std::runtime_error("EventBatch root must be msgpack array or map");
  }

  if (events_ptr == nullptr || !events_ptr->is_array()) {
    throw std::runtime_error("EventBatch.events must be an array");
  }

  batch.events.reserve(events_ptr->size());
  for (const auto& ev : *events_ptr) {
    DecodedKvEvent decoded;
    if (!decode_single_event(ev, decoded)) continue;
    if (!is_gpu_medium(decoded.medium, decoded.ownership)) {
      ++batch.ignored_non_gpu;
      continue;
    }
    batch.events.push_back(std::move(decoded));
  }
  return batch;
}

DualKeyMap::DualKeyMap(size_t max_entries)
    : max_entries_(std::max<size_t>(1, max_entries)) {}

void DualKeyMap::put(uint64_t engine_hash, const Digest32& digest) {
  auto it = index_.find(engine_hash);
  if (it != index_.end()) {
    it->second->second = digest;
    lru_.splice(lru_.begin(), lru_, it->second);
    return;
  }
  if (lru_.size() >= max_entries_) {
    const uint64_t evict_key = lru_.back().first;
    lru_.pop_back();
    index_.erase(evict_key);
  }
  lru_.emplace_front(engine_hash, digest);
  index_[engine_hash] = lru_.begin();
}

std::optional<Digest32> DualKeyMap::get(uint64_t engine_hash) {
  auto it = index_.find(engine_hash);
  if (it == index_.end()) return std::nullopt;
  lru_.splice(lru_.begin(), lru_, it->second);
  return it->second->second;
}

std::optional<Digest32> DualKeyMap::take(uint64_t engine_hash) {
  auto it = index_.find(engine_hash);
  if (it == index_.end()) return std::nullopt;
  const Digest32 d = it->second->second;
  lru_.erase(it->second);
  index_.erase(it);
  return d;
}

void DualKeyMap::clear() {
  lru_.clear();
  index_.clear();
}

ZmqApplyResult apply_decoded_batch(const DecodedEventBatch& batch,
                                   const std::string& model_spec,
                                   const std::string& instance_name,
                                   uint32_t default_block_size,
                                   DualKeyMap& dual_key,
                                   const HbmEventSink& sink,
                                   std::string_view hash_seed) {
  ZmqApplyResult res;
  res.ignored_non_gpu = batch.ignored_non_gpu;

  std::vector<Digest32> pending_stored;
  std::vector<Digest32> pending_removed;

  auto flush_stored = [&]() {
    if (!pending_stored.empty() && sink.on_stored) {
      sink.on_stored(model_spec, instance_name, pending_stored);
    }
    res.blocks_stored += pending_stored.size();
    pending_stored.clear();
  };
  auto flush_removed = [&]() {
    if (!pending_removed.empty() && sink.on_removed) {
      sink.on_removed(model_spec, instance_name, pending_removed);
    }
    res.blocks_removed += pending_removed.size();
    pending_removed.clear();
  };

  for (const auto& ev : batch.events) {
    if (ev.kind == KvEventKind::kAllBlocksCleared) {
      flush_stored();
      flush_removed();
      dual_key.clear();
      if (sink.on_all_cleared) sink.on_all_cleared(model_spec, instance_name);
      ++res.all_cleared;
      continue;
    }

    if (ev.kind == KvEventKind::kBlockStored) {
      flush_removed();
      const uint32_t bs = (ev.block_size > 0) ? ev.block_size : default_block_size;

      bool all_digest32 = !ev.block_hashes.empty();
      for (const auto& k : ev.block_hashes) {
        if (!k.is_digest32) {
          all_digest32 = false;
          break;
        }
      }

      if (all_digest32) {
        for (const auto& k : ev.block_hashes) pending_stored.push_back(k.digest);
        continue;
      }

      // Dual-Key path: reconstruct canonical SHA-256 chain digests from parent + token_ids.
      // First block (parent_hash == nullopt) MUST seed from VllmChainHasher::seed_digest(hash_seed)
      // so reconstructed digests match /query and ChunkTable byte-for-byte.
      bool parent_ok = true;
      Digest32 parent_digest{};
      if (ev.parent_hash.has_value()) {
        if (ev.parent_hash->is_digest32) {
          parent_digest = ev.parent_hash->digest;
        } else {
          auto mapped = dual_key.get(ev.parent_hash->engine_hash);
          if (mapped.has_value()) {
            parent_digest = *mapped;
          } else {
            parent_ok = false;
          }
        }
      } else {
        parent_digest = VllmChainHasher::seed_digest(
            hash_seed.empty() ? std::string_view("vllm-none-hash") : hash_seed);
      }

      if (parent_ok && bs > 0 && !ev.token_ids.empty() &&
          ev.token_ids.size() >= ev.block_hashes.size() * static_cast<size_t>(bs)) {
        VllmChainHasher hasher(parent_digest);
        for (size_t i = 0; i < ev.block_hashes.size(); ++i) {
          const auto& k = ev.block_hashes[i];
          const Digest32 d = hasher.next_block(
              ev.token_ids.data() + i * static_cast<size_t>(bs), bs);
          if (k.is_digest32) {
            pending_stored.push_back(k.digest);
          } else {
            dual_key.put(k.engine_hash, d);
            pending_stored.push_back(d);
          }
        }
      } else {
        for (const auto& k : ev.block_hashes) {
          if (k.is_digest32) {
            pending_stored.push_back(k.digest);
          } else {
            auto mapped = dual_key.get(k.engine_hash);
            if (mapped.has_value()) {
              pending_stored.push_back(*mapped);
            } else {
              ++res.unresolved_int_hashes;
            }
          }
        }
      }
      continue;
    }

    if (ev.kind == KvEventKind::kBlockRemoved) {
      flush_stored();
      for (const auto& k : ev.block_hashes) {
        if (k.is_digest32) {
          pending_removed.push_back(k.digest);
        } else {
          auto mapped = dual_key.take(k.engine_hash);
          if (mapped.has_value()) {
            pending_removed.push_back(*mapped);
          } else {
            ++res.unresolved_int_hashes;
          }
        }
      }
      continue;
    }
  }

  flush_stored();
  flush_removed();
  return res;
}

bool ZmqKvEventSubscriber::compiled_with_zmq() noexcept {
#ifdef KVCM_HAS_ZMQ
  return true;
#else
  return false;
#endif
}

struct ZmqKvEventSubscriber::Impl {
  explicit Impl(HbmEventSink s) : sink(std::move(s)) {}

  struct SubEntry {
    ZmqSubscriptionSpec spec;
    DualKeyMap dual_key;
    void* sock = nullptr;
    ZmqSubscriptionStatus status;

    explicit SubEntry(ZmqSubscriptionSpec sp)
        : spec(std::move(sp)), dual_key(spec.dual_key_capacity) {
      status.endpoint = spec.endpoint;
      status.model_spec = spec.model_spec;
      status.instance_name = spec.instance_name;
      status.topic_prefix = spec.topic_prefix;
    }
  };

  struct Command {
    bool is_add = true;
    ZmqSubscriptionSpec spec;
    std::string remove_endpoint;
  };

  HbmEventSink sink;
  std::mutex lifecycle_mu;
  std::atomic<bool> running{false};
  std::thread worker;

  mutable std::mutex cmd_mu;
  std::deque<Command> cmd_queue;

  mutable std::mutex status_mu;
  std::vector<ZmqSubscriptionStatus> status_snapshot;

#ifdef KVCM_HAS_ZMQ
  void* zmq_ctx = nullptr;
  std::vector<std::unique_ptr<SubEntry>> subs;

  bool start_locked() {
    if (running.load(std::memory_order_acquire)) return true;
    zmq_ctx = zmq_ctx_new();
    if (zmq_ctx == nullptr) return false;
    running.store(true, std::memory_order_release);
    worker = std::thread([this]() { run_loop(); });
    return true;
  }

  void close_sub(SubEntry& entry) {
    if (entry.sock != nullptr) {
      const int linger = 0;
      zmq_setsockopt(entry.sock, ZMQ_LINGER, &linger, sizeof(linger));
      zmq_close(entry.sock);
      entry.sock = nullptr;
    }
    entry.status.connected = false;
  }

  void publish_snapshot() {
    std::vector<ZmqSubscriptionStatus> snap;
    snap.reserve(subs.size());
    for (const auto& s : subs) {
      ZmqSubscriptionStatus st = s->status;
      st.dual_key_size = s->dual_key.size();
      snap.push_back(std::move(st));
    }
    std::lock_guard<std::mutex> lock(status_mu);
    status_snapshot = std::move(snap);
  }

  void process_commands() {
    std::deque<Command> pending;
    {
      std::lock_guard<std::mutex> lock(cmd_mu);
      pending.swap(cmd_queue);
    }
    bool changed = false;
    while (!pending.empty()) {
      Command cmd = std::move(pending.front());
      pending.pop_front();
      if (cmd.is_add) {
        for (auto it = subs.begin(); it != subs.end();) {
          if ((*it)->spec.endpoint == cmd.spec.endpoint) {
            close_sub(**it);
            it = subs.erase(it);
          } else {
            ++it;
          }
        }
        auto entry = std::make_unique<SubEntry>(std::move(cmd.spec));
        void* sock = zmq_socket(zmq_ctx, ZMQ_SUB);
        if (sock != nullptr) {
          const int linger = 0;
          const int rcvhwm = 65536;
          const int reconnect_ivl = 100;
          const int reconnect_max = 5000;
          zmq_setsockopt(sock, ZMQ_LINGER, &linger, sizeof(linger));
          zmq_setsockopt(sock, ZMQ_RCVHWM, &rcvhwm, sizeof(rcvhwm));
          zmq_setsockopt(sock, ZMQ_RECONNECT_IVL, &reconnect_ivl, sizeof(reconnect_ivl));
          zmq_setsockopt(sock, ZMQ_RECONNECT_IVL_MAX, &reconnect_max, sizeof(reconnect_max));
          zmq_setsockopt(sock, ZMQ_SUBSCRIBE, entry->spec.topic_prefix.data(),
                         entry->spec.topic_prefix.size());
          if (zmq_connect(sock, entry->spec.endpoint.c_str()) == 0) {
            entry->sock = sock;
            entry->status.connected = true;
          } else {
            zmq_close(sock);
          }
        }
        subs.push_back(std::move(entry));
        changed = true;
      } else {
        for (auto it = subs.begin(); it != subs.end();) {
          if ((*it)->spec.endpoint == cmd.remove_endpoint) {
            close_sub(**it);
            it = subs.erase(it);
            changed = true;
          } else {
            ++it;
          }
        }
      }
    }
    if (changed) publish_snapshot();
  }

  void drain_socket(SubEntry& entry) {
    for (int iter = 0; iter < 64; ++iter) {
      std::vector<std::vector<uint8_t>> frames;
      bool got_any = false;
      for (;;) {
        zmq_msg_t msg;
        zmq_msg_init(&msg);
        const int rc = zmq_msg_recv(&msg, entry.sock, ZMQ_DONTWAIT);
        if (rc < 0) {
          zmq_msg_close(&msg);
          break;
        }
        got_any = true;
        const size_t sz = zmq_msg_size(&msg);
        std::vector<uint8_t> buf(sz);
        if (sz > 0) std::memcpy(buf.data(), zmq_msg_data(&msg), sz);
        const int more = zmq_msg_more(&msg);
        zmq_msg_close(&msg);
        frames.push_back(std::move(buf));
        if (!more) break;
      }
      if (!got_any) break;

      ++entry.status.msgs_received;
      if (frames.size() < 3) {
        ++entry.status.decode_errors;
        continue;
      }

      try {
        const DecodedEventBatch batch =
            decode_kv_event_batch(frames[2].data(), frames[2].size());

        // 1) Detect publisher restart FIRST so a restarted publisher's new sequence
        //    numbering does not get miscounted as a same-generation seq_gap.
        bool publisher_restarted = false;
        if (!batch.publisher_id.empty()) {
          if (!entry.status.publisher_id.empty() &&
              entry.status.publisher_id != batch.publisher_id) {
            publisher_restarted = true;
            entry.dual_key.clear();
            entry.status.has_seq = false;
            entry.status.last_seq = 0;
            if (sink.on_all_cleared) {
              sink.on_all_cleared(entry.spec.model_spec, entry.spec.instance_name);
            }
            ++entry.status.all_cleared;
            ++entry.status.publisher_restarts;
          }
          entry.status.publisher_id = batch.publisher_id;
        }

        // 2) Frame 1: 8-byte big-endian sequence number (same-generation gap check).
        if (frames[1].size() == 8) {
          const uint64_t seq = read_be_u64(frames[1].data());
          if (!publisher_restarted && entry.status.has_seq && seq > entry.status.last_seq + 1) {
            entry.status.seq_gaps += (seq - entry.status.last_seq - 1);
          }
          entry.status.last_seq = seq;
          entry.status.has_seq = true;
        }

        const ZmqApplyResult applied =
            apply_decoded_batch(batch, entry.spec.model_spec, entry.spec.instance_name,
                                entry.spec.default_block_size, entry.dual_key, sink,
                                entry.spec.hash_seed);
        ++entry.status.batches_applied;
        entry.status.blocks_stored += applied.blocks_stored;
        entry.status.blocks_removed += applied.blocks_removed;
        entry.status.all_cleared += applied.all_cleared;
        entry.status.ignored_non_gpu += applied.ignored_non_gpu;
        entry.status.unresolved_int_hashes += applied.unresolved_int_hashes;
      } catch (...) {
        ++entry.status.decode_errors;
      }
    }
  }

  void run_loop() {
    std::vector<zmq_pollitem_t> items;
    std::vector<SubEntry*> active;
    while (running.load(std::memory_order_acquire)) {
      process_commands();

      items.clear();
      active.clear();
      for (const auto& s : subs) {
        if (s->sock != nullptr) {
          zmq_pollitem_t item{};
          item.socket = s->sock;
          item.fd = 0;
          item.events = ZMQ_POLLIN;
          item.revents = 0;
          items.push_back(item);
          active.push_back(s.get());
        }
      }

      if (items.empty()) {
        std::this_thread::sleep_for(std::chrono::milliseconds(15));
        continue;
      }

      const int rc = zmq_poll(items.data(), static_cast<int>(items.size()), 20);
      if (rc > 0) {
        for (size_t i = 0; i < items.size(); ++i) {
          if ((items[i].revents & ZMQ_POLLIN) != 0) {
            drain_socket(*active[i]);
          }
        }
        publish_snapshot();
      }
    }

    for (auto& s : subs) close_sub(*s);
    subs.clear();
    publish_snapshot();
  }
#endif
};

ZmqKvEventSubscriber::ZmqKvEventSubscriber(HbmEventSink sink)
    : impl_(std::make_unique<Impl>(std::move(sink))) {}

ZmqKvEventSubscriber::~ZmqKvEventSubscriber() { stop(); }

bool ZmqKvEventSubscriber::start() {
#ifdef KVCM_HAS_ZMQ
  std::lock_guard<std::mutex> lock(impl_->lifecycle_mu);
  return impl_->start_locked();
#else
  return false;
#endif
}

void ZmqKvEventSubscriber::stop() {
#ifdef KVCM_HAS_ZMQ
  std::lock_guard<std::mutex> lock(impl_->lifecycle_mu);
  if (impl_->running.exchange(false, std::memory_order_acq_rel)) {
    if (impl_->worker.joinable()) impl_->worker.join();
  }
  if (impl_->zmq_ctx != nullptr) {
    zmq_ctx_term(impl_->zmq_ctx);
    impl_->zmq_ctx = nullptr;
  }
#endif
}

bool ZmqKvEventSubscriber::add_subscription(ZmqSubscriptionSpec spec) {
#ifdef KVCM_HAS_ZMQ
  if (spec.endpoint.empty() || spec.model_spec.empty() || spec.instance_name.empty()) {
    return false;
  }
  std::lock_guard<std::mutex> lock(impl_->lifecycle_mu);
  if (!impl_->start_locked()) return false;
  Impl::Command cmd;
  cmd.is_add = true;
  cmd.spec = std::move(spec);
  {
    std::lock_guard<std::mutex> cmd_lock(impl_->cmd_mu);
    impl_->cmd_queue.push_back(std::move(cmd));
  }
  return true;
#else
  (void)spec;
  return false;
#endif
}

bool ZmqKvEventSubscriber::remove_subscription(const std::string& endpoint) {
#ifdef KVCM_HAS_ZMQ
  if (endpoint.empty()) return false;
  Impl::Command cmd;
  cmd.is_add = false;
  cmd.remove_endpoint = endpoint;
  {
    std::lock_guard<std::mutex> lock(impl_->cmd_mu);
    impl_->cmd_queue.push_back(std::move(cmd));
  }
  return true;
#else
  (void)endpoint;
  return false;
#endif
}

std::vector<ZmqSubscriptionStatus> ZmqKvEventSubscriber::list_subscriptions() const {
  std::lock_guard<std::mutex> lock(impl_->status_mu);
  return impl_->status_snapshot;
}

}  // namespace kvcm::index
