#pragma once

#include <cstddef>
#include <cstdint>
#include <string_view>
#include <vector>

#include "kvcm_index/types.h"

namespace kvcm::index {

// vLLM 0.30.0 compatible SHA-256 chain hasher matching:
//   parent = sha256(pickle.dumps(hash_seed, protocol=5)).digest()
//   for chunk in full_blocks(token_ids, block_size):
//       parent = sha256(pickle.dumps((parent, tuple(chunk), None), protocol=5)).digest()
class VllmChainHasher {
 public:
  explicit VllmChainHasher(std::string_view hash_seed = "vllm-none-hash");
  explicit VllmChainHasher(const Digest32& parent_digest);
  ~VllmChainHasher() = default;
  VllmChainHasher(const VllmChainHasher&) = delete;
  VllmChainHasher& operator=(const VllmChainHasher&) = delete;
  VllmChainHasher(VllmChainHasher&&) noexcept = default;
  VllmChainHasher& operator=(VllmChainHasher&&) noexcept = default;

  static Digest32 seed_digest(std::string_view hash_seed);

  const Digest32& current_parent() const noexcept { return parent_; }
  void reset_parent(const Digest32& parent_digest) noexcept { parent_ = parent_digest; }

  Digest32 next_block(const int64_t* tokens, size_t block_size);
  void next_blocks(const int64_t* tokens, size_t block_size, size_t num_blocks,
                   std::vector<Digest32>& out);

  static std::vector<Digest32> hash_chain(const std::vector<int64_t>& token_ids,
                                          uint32_t block_size,
                                          std::string_view hash_seed = "vllm-none-hash");

 private:
  Digest32 parent_;
  std::vector<uint8_t> scratch_;
};

}  // namespace kvcm::index
