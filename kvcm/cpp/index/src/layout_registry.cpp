#include "kvcm_index/layout_registry.h"

#include <mutex>
#include <stdexcept>

namespace kvcm::index {

std::shared_ptr<ChunkTable> LayoutRegistry::register_layout(const LayoutConfig& cfg) {
  if (cfg.layout_id.empty()) {
    throw std::invalid_argument("layout_id must not be empty");
  }
  if (cfg.block_size == 0) {
    throw std::invalid_argument("block_size must be > 0");
  }
  std::unique_lock<std::shared_mutex> lock(mu_);
  auto it = tables_.find(cfg.layout_id);
  if (it != tables_.end()) {
    const auto& existing = it->second->config();
    if (existing.block_size != cfg.block_size || existing.hash_seed != cfg.hash_seed) {
      throw std::invalid_argument("layout_id already registered with conflicting config: " +
                                  cfg.layout_id);
    }
    return it->second;
  }
  LayoutConfig normalized = cfg;
  if (normalized.num_shards == 0) {
    normalized.num_shards = defaults_.num_shards;
  }
  if (normalized.hash_seed.empty()) {
    normalized.hash_seed = defaults_.hash_seed;
  }
  auto table = std::make_shared<ChunkTable>(std::move(normalized));
  tables_.emplace(cfg.layout_id, table);
  return table;
}

std::shared_ptr<ChunkTable> LayoutRegistry::find(std::string_view layout_id) const {
  std::shared_lock<std::shared_mutex> lock(mu_);
  auto it = tables_.find(std::string(layout_id));
  if (it == tables_.end()) {
    return nullptr;
  }
  return it->second;
}

std::shared_ptr<ChunkTable> LayoutRegistry::get_or_create(
    std::string_view layout_id,
    uint32_t block_size_override,
    std::string_view hash_seed_override) {
  if (layout_id.empty()) {
    throw std::invalid_argument("layout_id must not be empty");
  }
  {
    std::shared_lock<std::shared_mutex> lock(mu_);
    auto it = tables_.find(std::string(layout_id));
    if (it != tables_.end()) {
      return it->second;
    }
  }
  if (!defaults_.auto_create) {
    return nullptr;
  }

  std::unique_lock<std::shared_mutex> lock(mu_);
  const std::string key(layout_id);
  auto it = tables_.find(key);
  if (it != tables_.end()) {
    return it->second;
  }
  LayoutConfig cfg;
  cfg.layout_id = key;
  cfg.block_size = (block_size_override > 0) ? block_size_override : defaults_.block_size;
  cfg.hash_seed = hash_seed_override.empty() ? defaults_.hash_seed
                                             : std::string(hash_seed_override);
  cfg.num_shards = defaults_.num_shards;
  cfg.max_chunks = defaults_.max_chunks;
  auto table = std::make_shared<ChunkTable>(std::move(cfg));
  tables_.emplace(key, table);
  return table;
}

std::vector<std::shared_ptr<ChunkTable>> LayoutRegistry::list_tables() const {
  std::shared_lock<std::shared_mutex> lock(mu_);
  std::vector<std::shared_ptr<ChunkTable>> out;
  out.reserve(tables_.size());
  for (const auto& kv : tables_) {
    out.push_back(kv.second);
  }
  return out;
}

size_t LayoutRegistry::size() const {
  std::shared_lock<std::shared_mutex> lock(mu_);
  return tables_.size();
}

}  // namespace kvcm::index
