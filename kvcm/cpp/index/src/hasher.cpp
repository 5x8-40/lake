#include "kvcm_index/hasher.h"

#include <openssl/evp.h>
#include <openssl/opensslv.h>

#include <chrono>
#include <cstdio>
#include <cstring>
#include <limits>
#include <stdexcept>
#include <unistd.h>

namespace kvcm::index {

namespace {

constexpr char kHexChars[] = "0123456789abcdef";

inline int hex_val(char c) noexcept {
  if (c >= '0' && c <= '9') return c - '0';
  if (c >= 'a' && c <= 'f') return 10 + (c - 'a');
  if (c >= 'A' && c <= 'F') return 10 + (c - 'A');
  return -1;
}

inline void append_u16_le(std::vector<uint8_t>& buf, uint16_t v) {
  buf.push_back(static_cast<uint8_t>(v & 0xFFU));
  buf.push_back(static_cast<uint8_t>((v >> 8) & 0xFFU));
}

inline void append_u32_le(std::vector<uint8_t>& buf, uint32_t v) {
  buf.push_back(static_cast<uint8_t>(v & 0xFFU));
  buf.push_back(static_cast<uint8_t>((v >> 8) & 0xFFU));
  buf.push_back(static_cast<uint8_t>((v >> 16) & 0xFFU));
  buf.push_back(static_cast<uint8_t>((v >> 24) & 0xFFU));
}

inline void append_u64_le(std::vector<uint8_t>& buf, uint64_t v) {
  for (int i = 0; i < 8; ++i) {
    buf.push_back(static_cast<uint8_t>((v >> (i * 8)) & 0xFFU));
  }
}

// Exact CPython pickle protocol 5 integer encoding (Modules/_pickle.c::save_long).
inline void encode_pickle_int(std::vector<uint8_t>& buf, int64_t v) {
  if (v >= 0 && v <= 255) {
    buf.push_back(0x4B);  // BININT1
    buf.push_back(static_cast<uint8_t>(v));
    return;
  }
  if (v >= 256 && v <= 65535) {
    buf.push_back(0x4D);  // BININT2
    append_u16_le(buf, static_cast<uint16_t>(v));
    return;
  }
  if (v >= std::numeric_limits<int32_t>::min() &&
      v <= std::numeric_limits<int32_t>::max()) {
    buf.push_back(0x4A);  // BININT
    append_u32_le(buf, static_cast<uint32_t>(static_cast<int32_t>(v)));
    return;
  }
  // Outside 32-bit signed range: LONG1 with minimal two's-complement LE bytes.
  uint8_t tmp[9];
  size_t n = 0;
  int64_t cur = v;
  while (true) {
    uint8_t b = static_cast<uint8_t>(cur & 0xFF);
    tmp[n++] = b;
    cur >>= 8;
    const bool sign_bit = (b & 0x80U) != 0;
    if ((cur == 0 && !sign_bit) || (cur == -1 && sign_bit)) {
      break;
    }
  }
  buf.push_back(0x8A);  // LONG1
  buf.push_back(static_cast<uint8_t>(n));
  buf.insert(buf.end(), tmp, tmp + n);
}

// CPython pickle protocol 5 framing helper matching Modules/_pickle.c:
// Writes PROTO 5, then emits FRAME headers when frame payload reaches >= 65536 bytes.
class Pickle5Framer {
 public:
  explicit Pickle5Framer(std::vector<uint8_t>& out) : out_(out) {
    out_.clear();
    out_.push_back(0x80);  // PROTO
    out_.push_back(0x05);  // protocol 5
    begin_frame();
  }

  void begin_frame() {
    frame_header_pos_ = out_.size();
    out_.push_back(0x95);  // FRAME
    for (int i = 0; i < 8; ++i) {
      out_.push_back(0);
    }
    frame_start_pos_ = out_.size();
  }

  void maybe_flush_frame() {
    constexpr size_t kFrameSizeTarget = 64 * 1024;
    if (out_.size() - frame_start_pos_ >= kFrameSizeTarget) {
      commit_frame();
      begin_frame();
    }
  }

  void finish() {
    out_.push_back(0x2E);  // STOP
    commit_frame();
  }

  std::vector<uint8_t>& buf() noexcept { return out_; }

 private:
  void commit_frame() {
    const uint64_t frame_len = out_.size() - frame_start_pos_;
    for (int i = 0; i < 8; ++i) {
      out_[frame_header_pos_ + 1 + i] =
          static_cast<uint8_t>((frame_len >> (i * 8)) & 0xFFU);
    }
  }

  std::vector<uint8_t>& out_;
  size_t frame_header_pos_ = 0;
  size_t frame_start_pos_ = 0;
};

class Sha256MdHolder {
 public:
  Sha256MdHolder() {
#if OPENSSL_VERSION_NUMBER >= 0x30000000L
    // Pre-fetch the SHA-256 provider implementation once globally so OpenSSL 3.0
    // does not take internal provider-lookup locks on every EVP_DigestInit_ex call.
    md_ = EVP_MD_fetch(nullptr, "SHA256", nullptr);
    if (!md_) {
      throw std::runtime_error("OpenSSL EVP_MD_fetch(SHA256) failed");
    }
#else
    md_ = EVP_sha256();
    if (!md_) {
      throw std::runtime_error("OpenSSL EVP_sha256() failed");
    }
#endif
  }

  ~Sha256MdHolder() {
#if OPENSSL_VERSION_NUMBER >= 0x30000000L
    if (md_) {
      EVP_MD_free(md_);
    }
#endif
  }

  Sha256MdHolder(const Sha256MdHolder&) = delete;
  Sha256MdHolder& operator=(const Sha256MdHolder&) = delete;

  const EVP_MD* get() const noexcept { return md_; }

 private:
#if OPENSSL_VERSION_NUMBER >= 0x30000000L
  EVP_MD* md_ = nullptr;
#else
  const EVP_MD* md_ = nullptr;
#endif
};

const EVP_MD* global_sha256_md() {
  static const Sha256MdHolder kHolder;
  return kHolder.get();
}

Digest32 sha256_with_ctx(EVP_MD_CTX* ctx, const uint8_t* data, size_t len) {
  const EVP_MD* const md = global_sha256_md();
  Digest32 out;
  unsigned int out_len = 0;
  if (EVP_DigestInit_ex(ctx, md, nullptr) != 1 ||
      EVP_DigestUpdate(ctx, data, len) != 1 ||
      EVP_DigestFinal_ex(ctx, out.bytes.data(), &out_len) != 1 ||
      out_len != 32) {
    throw std::runtime_error("OpenSSL EVP SHA-256 failed");
  }
  return out;
}

struct ThreadLocalShaCtx {
  EVP_MD_CTX* ctx = nullptr;
  ThreadLocalShaCtx() {
    // Ensure the global EVP_MD holder is initialized before this TLS context so
    // static teardown always happens after TLS teardown (clean under ASan/LSan).
    (void)global_sha256_md();
    ctx = EVP_MD_CTX_new();
    if (!ctx) throw std::bad_alloc();
  }
  ~ThreadLocalShaCtx() {
    if (ctx) EVP_MD_CTX_free(ctx);
  }
};

EVP_MD_CTX* tls_sha256_ctx() {
  thread_local ThreadLocalShaCtx holder;
  return holder.ctx;
}

Digest32 compute_seed_digest_uncached(std::string_view hash_seed) {
  std::vector<uint8_t> buf;
  buf.reserve(hash_seed.size() + 32);
  Pickle5Framer framer(buf);
  auto& b = framer.buf();
  if (hash_seed.size() < 256) {
    b.push_back(0x8C);  // SHORT_BINUNICODE
    b.push_back(static_cast<uint8_t>(hash_seed.size()));
  } else {
    b.push_back(0x8D);  // BINUNICODE
    append_u32_le(b, static_cast<uint32_t>(hash_seed.size()));
  }
  b.insert(b.end(), hash_seed.begin(), hash_seed.end());
  b.push_back(0x94);  // MEMOIZE
  framer.finish();
  return sha256_with_ctx(tls_sha256_ctx(), buf.data(), buf.size());
}

}  // namespace

std::string Digest32::to_hex() const {
  std::string out(64, '0');
  for (size_t i = 0; i < 32; ++i) {
    out[i * 2] = kHexChars[(bytes[i] >> 4) & 0x0FU];
    out[i * 2 + 1] = kHexChars[bytes[i] & 0x0FU];
  }
  return out;
}

std::optional<Digest32> Digest32::from_hex(std::string_view hex) noexcept {
  if (hex.size() != 64) {
    return std::nullopt;
  }
  Digest32 d;
  for (size_t i = 0; i < 32; ++i) {
    const int hi = hex_val(hex[i * 2]);
    const int lo = hex_val(hex[i * 2 + 1]);
    if (hi < 0 || lo < 0) {
      return std::nullopt;
    }
    d.bytes[i] = static_cast<uint8_t>((hi << 4) | lo);
  }
  return d;
}

uint32_t monotonic_now_sec() noexcept {
  static const auto kEpoch = std::chrono::steady_clock::now();
  const auto elapsed = std::chrono::duration_cast<std::chrono::seconds>(
                           std::chrono::steady_clock::now() - kEpoch)
                           .count();
  // Start at 1 so 0 is unambiguously reserved for "no expiry".
  return static_cast<uint32_t>(elapsed + 1);
}

void read_process_memory_bytes(uint64_t& rss_bytes, uint64_t& vm_size_bytes) noexcept {
  rss_bytes = 0;
  vm_size_bytes = 0;
  FILE* fp = std::fopen("/proc/self/statm", "r");
  if (!fp) {
    return;
  }
  unsigned long long vm_pages = 0;
  unsigned long long rss_pages = 0;
  if (std::fscanf(fp, "%llu %llu", &vm_pages, &rss_pages) == 2) {
    const long page_size = ::sysconf(_SC_PAGESIZE);
    if (page_size > 0) {
      vm_size_bytes = static_cast<uint64_t>(vm_pages) * static_cast<uint64_t>(page_size);
      rss_bytes = static_cast<uint64_t>(rss_pages) * static_cast<uint64_t>(page_size);
    }
  }
  std::fclose(fp);
}

VllmChainHasher::VllmChainHasher(std::string_view hash_seed) {
  md_ctx_ = tls_sha256_ctx();
  scratch_.reserve(1024);
  parent_ = seed_digest(hash_seed);
}

VllmChainHasher::~VllmChainHasher() {
  // md_ctx_ is borrowed from thread-local storage (freed on thread exit).
  md_ctx_ = nullptr;
}

VllmChainHasher::VllmChainHasher(VllmChainHasher&& other) noexcept
    : parent_(other.parent_),
      md_ctx_(other.md_ctx_),
      scratch_(std::move(other.scratch_)) {
  other.md_ctx_ = nullptr;
}

VllmChainHasher& VllmChainHasher::operator=(VllmChainHasher&& other) noexcept {
  if (this == &other) {
    return *this;
  }
  parent_ = other.parent_;
  md_ctx_ = other.md_ctx_;
  scratch_ = std::move(other.scratch_);
  other.md_ctx_ = nullptr;
  return *this;
}

Digest32 VllmChainHasher::seed_digest(std::string_view hash_seed) {
  static const Digest32 kDefaultSeed = compute_seed_digest_uncached("vllm-none-hash");
  static const Digest32 kZeroSeed = compute_seed_digest_uncached("0");
  if (hash_seed == "vllm-none-hash") {
    return kDefaultSeed;
  }
  if (hash_seed == "0") {
    return kZeroSeed;
  }
  return compute_seed_digest_uncached(hash_seed);
}

Digest32 VllmChainHasher::next_block(const int64_t* tokens, size_t block_size) {
  scratch_.reserve(block_size * 5 + 64);
  Pickle5Framer framer(scratch_);
  auto& b = framer.buf();

  // Element 0: parent digest (32-byte bytes object)
  b.push_back(0x43);  // SHORT_BINBYTES
  b.push_back(32);
  b.insert(b.end(), parent_.bytes.begin(), parent_.bytes.end());
  b.push_back(0x94);  // MEMOIZE
  framer.maybe_flush_frame();

  // Element 1: tuple of block_size ints
  if (block_size == 0) {
    b.push_back(0x29);  // EMPTY_TUPLE (CPython does not memoize empty tuple)
  } else if (block_size <= 3) {
    for (size_t i = 0; i < block_size; ++i) {
      encode_pickle_int(b, tokens[i]);
      framer.maybe_flush_frame();
    }
    b.push_back(static_cast<uint8_t>(0x84 + block_size));  // TUPLE1/2/3
    b.push_back(0x94);  // MEMOIZE
  } else {
    b.push_back(0x28);  // MARK
    for (size_t i = 0; i < block_size; ++i) {
      encode_pickle_int(b, tokens[i]);
      framer.maybe_flush_frame();
    }
    b.push_back(0x74);  // TUPLE
    b.push_back(0x94);  // MEMOIZE
  }
  framer.maybe_flush_frame();

  // Element 2: extra_keys = None, then outer TUPLE3
  b.push_back(0x4E);  // NONE
  b.push_back(0x87);  // TUPLE3
  b.push_back(0x94);  // MEMOIZE
  framer.finish();

  parent_ = sha256_with_ctx(static_cast<EVP_MD_CTX*>(md_ctx_),
                            scratch_.data(), scratch_.size());
  return parent_;
}

void VllmChainHasher::next_blocks(const int64_t* tokens, size_t block_size,
                                  size_t num_blocks, std::vector<Digest32>& out) {
  out.reserve(out.size() + num_blocks);
  for (size_t i = 0; i < num_blocks; ++i) {
    out.push_back(next_block(tokens + i * block_size, block_size));
  }
}

std::vector<Digest32> VllmChainHasher::hash_chain(const std::vector<int64_t>& token_ids,
                                                  uint32_t block_size,
                                                  std::string_view hash_seed) {
  if (block_size == 0) {
    throw std::invalid_argument("block_size must be > 0");
  }
  const size_t num_blocks = token_ids.size() / block_size;
  std::vector<Digest32> out;
  if (num_blocks == 0) {
    return out;
  }
  VllmChainHasher hasher(hash_seed);
  hasher.next_blocks(token_ids.data(), block_size, num_blocks, out);
  return out;
}

}  // namespace kvcm::index
