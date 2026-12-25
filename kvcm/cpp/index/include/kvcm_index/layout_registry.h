#pragma once

#include <memory>
#include <shared_mutex>
#include <string>
#include <string_view>
#include <vector>

#include "ankerl/unordered_dense.h"
#include "kvcm_index/chunk_table.h"
#include "kvcm_index/types.h"

namespace kvcm::index {

// Table 2: LayoutRegistry
// Routes each layout_id (model_id + revision + block_size + hash_seed + kv_dtype)
// to its dedicated Table 3 ChunkTable. Heterogeneous P/D TP ratios share the same
// logical layout_id; physical slice mapping belongs to the control/transfer plane.
class LayoutRegistry {
 public:
  struct Defaults {
    uint32_t block_size = 128;
    std::string hash_seed = "vllm-none-hash";
    size_t num_shards = 256;
    size_t max_chunks = 0;
    bool auto_create = true;
  };

  LayoutRegistry() = default;
  explicit LayoutRegistry(Defaults defaults) : defaults_(std::move(defaults)) {}

  // Explicitly register (or retrieve existing matching) layout.
  std::shared_ptr<ChunkTable> register_layout(const LayoutConfig& cfg);

  // Lookup existing layout (returns nullptr if missing).
  std::shared_ptr<ChunkTable> find(std::string_view layout_id) const;

  // Lookup or auto-create layout using defaults (with optional overrides).
  std::shared_ptr<ChunkTable> get_or_create(std::string_view layout_id,
                                            uint32_t block_size_override = 0,
                                            std::string_view hash_seed_override = {});

  std::vector<std::shared_ptr<ChunkTable>> list_tables() const;
  size_t size() const;

 private:
  Defaults defaults_;
  mutable std::shared_mutex mu_;
  ankerl::unordered_dense::map<std::string, std::shared_ptr<ChunkTable>> tables_;
};

}  // namespace kvcm::index
