#pragma once

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <deque>
#include <functional>
#include <list>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <thread>
#include <utility>
#include <vector>

#include "ankerl/unordered_dense.h"
#include "kvcm_index/types.h"

namespace kvcm::index {

// Decoded HBM event representation (transport-agnostic; works with or without libzmq).
enum class KvEventKind : uint8_t {
  kBlockStored = 0,
  kBlockRemoved = 1,
  kAllBlocksCleared = 2,
};

struct DecodedHashKey {
  bool is_digest32 = false;
  Digest32 digest{};
  uint64_t engine_hash = 0;  // 64-bit engine-local hash (e.g. vLLM int64 / SGLang xxhash64)
};

struct DecodedKvEvent {
  KvEventKind kind = KvEventKind::kBlockStored;
  std::vector<DecodedHashKey> block_hashes;
  std::optional<DecodedHashKey> parent_hash;
  std::vector<int64_t> token_ids;
  uint32_t block_size = 0;
  std::string medium;     // empty or "GPU" -> accepted for HbmTable
  std::string ownership;  // non-empty external ownership -> ignored for HbmTable
};

struct DecodedEventBatch {
  double ts = 0.0;
  int32_t data_parallel_rank = -1;
  std::string publisher_id;
  std::vector<DecodedKvEvent> events;
  size_t ignored_non_gpu = 0;
};

// Decode msgpack-encoded vLLM / SGLang / llm-d EventBatch payload.
// Supports both msgspec array_like+tag format (["BlockStored", ...]) and
// tagged map format ({"type": "BlockStored", ...}).
// Throws std::runtime_error on malformed msgpack or unexpected root shape.
DecodedEventBatch decode_kv_event_batch(const uint8_t* data, size_t len);

// Bounded per-subscription LRU mapping engine-local 64-bit block hashes to canonical
// 32-byte SHA-256 chain digests (Dual-Key bridge for engines that publish int64 hashes).
class DualKeyMap {
 public:
  explicit DualKeyMap(size_t max_entries = 262144);

  void put(uint64_t engine_hash, const Digest32& digest);
  std::optional<Digest32> get(uint64_t engine_hash);
  std::optional<Digest32> take(uint64_t engine_hash);
  void clear();
  size_t size() const noexcept { return index_.size(); }

 private:
  size_t max_entries_;
  std::list<std::pair<uint64_t, Digest32>> lru_;
  ankerl::unordered_dense::map<uint64_t,
                               std::list<std::pair<uint64_t, Digest32>>::iterator>
      index_;
};

// Subscription specification & live statistics.
struct ZmqSubscriptionSpec {
  std::string endpoint;       // e.g. "tcp://10.0.0.5:5557" or "inproc://..."
  std::string model_spec;     // target ModelSpec
  std::string instance_name;  // instance name in InstanceDirectory
  std::string topic_prefix;   // optional ZMQ_SUBSCRIBE prefix (empty = subscribe all)
  uint32_t default_block_size = 0;  // fallback block_size if event omits it
  std::string hash_seed;            // model hash_seed for Dual-Key first-block hashing
  size_t dual_key_capacity = 262144;
};

struct ZmqSubscriptionStatus {
  std::string endpoint;
  std::string model_spec;
  std::string instance_name;
  std::string topic_prefix;
  bool connected = false;
  uint64_t last_seq = 0;
  bool has_seq = false;
  std::string publisher_id;
  uint64_t msgs_received = 0;
  uint64_t batches_applied = 0;
  uint64_t blocks_stored = 0;
  uint64_t blocks_removed = 0;
  uint64_t all_cleared = 0;
  uint64_t publisher_restarts = 0;
  uint64_t seq_gaps = 0;
  uint64_t ignored_non_gpu = 0;
  uint64_t unresolved_int_hashes = 0;
  uint64_t decode_errors = 0;
  size_t dual_key_size = 0;
};

struct ZmqApplyResult {
  uint64_t blocks_stored = 0;
  uint64_t blocks_removed = 0;
  uint64_t all_cleared = 0;
  uint64_t ignored_non_gpu = 0;
  uint64_t unresolved_int_hashes = 0;
};

// Callback invoked when a subscription decodes a batch of canonical Digest32 HBM events.
struct HbmEventSink {
  std::function<void(const std::string& model_spec, const std::string& instance_name,
                     const std::vector<Digest32>& stored)>
      on_stored;
  std::function<void(const std::string& model_spec, const std::string& instance_name,
                     const std::vector<Digest32>& removed)>
      on_removed;
  std::function<void(const std::string& model_spec, const std::string& instance_name)>
      on_all_cleared;
};

// Apply a decoded EventBatch through a DualKeyMap and dispatch canonical Digest32 events
// to sink. Also exposed as a pure helper so HTTP / tests / benchmarks can drive it directly.
ZmqApplyResult apply_decoded_batch(const DecodedEventBatch& batch,
                                   const std::string& model_spec,
                                   const std::string& instance_name,
                                   uint32_t default_block_size,
                                   DualKeyMap& dual_key,
                                   const HbmEventSink& sink,
                                   std::string_view hash_seed = "vllm-none-hash");

// Multi-endpoint libzmq SUB poller (uses standard <zmq.h> C API, compatible with libzmq >= 4.3.4).
// Single background thread owns all ZMQ sockets so add/remove from HTTP threads is 100% TSan-clean.
class ZmqKvEventSubscriber {
 public:
  static bool compiled_with_zmq() noexcept;

  explicit ZmqKvEventSubscriber(HbmEventSink sink);
  ~ZmqKvEventSubscriber();

  ZmqKvEventSubscriber(const ZmqKvEventSubscriber&) = delete;
  ZmqKvEventSubscriber& operator=(const ZmqKvEventSubscriber&) = delete;

  // Start / stop the background poller thread. Idempotent.
  bool start();
  void stop();

  // Dynamically add or remove a ZMQ SUB endpoint (deduplicated by endpoint string).
  bool add_subscription(ZmqSubscriptionSpec spec);
  bool remove_subscription(const std::string& endpoint);

  // Snapshot of all active subscriptions and counters.
  std::vector<ZmqSubscriptionStatus> list_subscriptions() const;

 private:
  struct Impl;
  std::unique_ptr<Impl> impl_;
};

}  // namespace kvcm::index
