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
//
// Default hash_seed is "vllm-none-hash" (vLLM 0.30.0 when PYTHONHASHSEED is unset).
// Also supports "0" (when PYTHONHASHSEED=0) and arbitrary UTF-8 seeds.
class VllmChainHasher {
 public:
  explicit VllmChainHasher(std::string_view hash_seed = "vllm-none-hash");
  ~VllmChainHasher();

  VllmChainHasher(const VllmChainHasher&) = delete;
  VllmChainHasher& operator=(const VllmChainHasher&) = delete;
  VllmChainHasher(VllmChainHasher&& other) noexcept;
  VllmChainHasher& operator=(VllmChainHasher&& other) noexcept;

  // Compute the initial parent digest for a seed string.
  static Digest32 seed_digest(std::string_view hash_seed);

  // Hash one full block advancing the internal parent chain state.
  Digest32 next_block(const int64_t* tokens, size_t block_size);

  // Hash `num_blocks` consecutive blocks starting at `tokens` into `out` (appends).
  void next_blocks(const int64_t* tokens, size_t block_size, size_t num_blocks,
                   std::vector<Digest32>& out);

  // Convenience one-shot helper for all full blocks of `token_ids`.
  static std::vector<Digest32> hash_chain(const std::vector<int64_t>& token_ids,
                                          uint32_t block_size,
                                          std::string_view hash_seed = "vllm-none-hash");

  const Digest32& current_parent() const noexcept { return parent_; }

 private:
  Digest32 parent_;
  void* md_ctx_ = nullptr;  // EVP_MD_CTX*
  std::vector<uint8_t> scratch_;
};

}  // namespace kvcm::index
