#include "kvcm_index/hasher.h"

#include <openssl/evp.h>
#include <openssl/opensslv.h>
#include <openssl/rand.h>

#include <chrono>
#include <cstdio>
#include <limits>
#include <memory>
#include <random>
#include <stdexcept>
#include <unistd.h>

namespace kvcm::index {

namespace {

constexpr char kHexChars[] = "0123456789abcdef";
constexpr size_t kPickle5FrameMinSize = 64 * 1024;

inline int hex_val(char c) noexcept {
  if (c >= '0' && c <= '9') return c - '0';
  if (c >= 'a' && c <= 'f') return 10 + (c - 'a');
  if (c >= 'A' && c <= 'F') return 10 + (c - 'A');
  return -1;
}

inline void append_u32_le(std::vector<uint8_t>& buf, uint32_t v) {
  for (int i = 0; i < 4; ++i) buf.push_back(static_cast<uint8_t>((v >> (i * 8)) & 0xFFU));
}

// Portable arithmetic right-shift by 8 bits for signed int64_t under C++17.
inline int64_t asr8(int64_t v) noexcept {
  const uint64_t u = static_cast<uint64_t>(v) >> 8;
  return static_cast<int64_t>(v < 0 ? (u | (~uint64_t{0} << 56)) : u);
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
    buf.push_back(static_cast<uint8_t>(v & 0xFF));
    buf.push_back(static_cast<uint8_t>((v >> 8) & 0xFF));
    return;
  }
  if (v >= std::numeric_limits<int32_t>::min() && v <= std::numeric_limits<int32_t>::max()) {
    buf.push_back(0x4A);  // BININT
    append_u32_le(buf, static_cast<uint32_t>(static_cast<int32_t>(v)));
    return;
  }
  uint8_t tmp[9];
  size_t n = 0;
  for (int64_t cur = v;;) {
    const uint8_t b = static_cast<uint8_t>(static_cast<uint64_t>(cur) & 0xFFU);
    tmp[n++] = b;
    cur = asr8(cur);
    const bool sign = (b & 0x80U) != 0;
    if ((cur == 0 && !sign) || (cur == -1 && sign)) break;
  }
  buf.push_back(0x8A);  // LONG1
  buf.push_back(static_cast<uint8_t>(n));
  buf.insert(buf.end(), tmp, tmp + n);
}

// CPython pickle protocol 5 framing helper (64 KiB FRAME boundaries).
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
    out_.insert(out_.end(), 8, 0);
    frame_start_pos_ = out_.size();
  }
  void maybe_flush_frame() {
    if (out_.size() - frame_start_pos_ >= kPickle5FrameMinSize) {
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
    const uint64_t len = out_.size() - frame_start_pos_;
    for (int i = 0; i < 8; ++i) {
      out_[frame_header_pos_ + 1 + i] = static_cast<uint8_t>((len >> (i * 8)) & 0xFFU);
    }
  }
  std::vector<uint8_t>& out_;
  size_t frame_header_pos_ = 0;
  size_t frame_start_pos_ = 0;
};

const EVP_MD* global_sha256_md() {
#if OPENSSL_VERSION_NUMBER >= 0x30000000L
  static const std::unique_ptr<EVP_MD, decltype(&EVP_MD_free)> kMd(
      EVP_MD_fetch(nullptr, "SHA256", nullptr), &EVP_MD_free);
  if (!kMd) throw std::runtime_error("OpenSSL SHA256 fetch failed");
  return kMd.get();
#else
  return EVP_sha256();
#endif
}

EVP_MD_CTX* tls_sha256_ctx() {
  thread_local std::unique_ptr<EVP_MD_CTX, decltype(&EVP_MD_CTX_free)> ctx(
      EVP_MD_CTX_new(), &EVP_MD_CTX_free);
  if (!ctx) throw std::bad_alloc();
  return ctx.get();
}

Digest32 sha256_with_ctx(EVP_MD_CTX* ctx, const uint8_t* data, size_t len) {
  Digest32 out;
  unsigned int out_len = 0;
  if (EVP_DigestInit_ex(ctx, global_sha256_md(), nullptr) != 1 ||
      EVP_DigestUpdate(ctx, data, len) != 1 ||
      EVP_DigestFinal_ex(ctx, out.bytes.data(), &out_len) != 1 || out_len != 32) {
    throw std::runtime_error("OpenSSL EVP SHA-256 failed");
  }
  return out;
}

Digest32 compute_seed_digest_uncached(std::string_view hash_seed) {
  if (hash_seed.size() > std::numeric_limits<uint32_t>::max()) {
    throw std::invalid_argument("hash_seed length exceeds uint32_t limit");
  }
  std::vector<uint8_t> buf;
  buf.reserve(hash_seed.size() + 32);
  // CPython pickle protocol 5 omits FRAME when a standalone unicode string is >= 64 KiB.
  if (hash_seed.size() >= kPickle5FrameMinSize) {
    buf.push_back(0x80);  // PROTO
    buf.push_back(0x05);  // protocol 5
    buf.push_back(0x58);  // BINUNICODE (4-byte little-endian length)
    append_u32_le(buf, static_cast<uint32_t>(hash_seed.size()));
    buf.insert(buf.end(), hash_seed.begin(), hash_seed.end());
    buf.push_back(0x94);  // MEMOIZE
    buf.push_back(0x2E);  // STOP
    return sha256_with_ctx(tls_sha256_ctx(), buf.data(), buf.size());
  }
  Pickle5Framer framer(buf);
  auto& b = framer.buf();
  if (hash_seed.size() < 256) {
    b.push_back(0x8C);  // SHORT_BINUNICODE
    b.push_back(static_cast<uint8_t>(hash_seed.size()));
  } else {
    b.push_back(0x58);  // BINUNICODE (4-byte little-endian length)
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
  if (hex.size() != 64) return std::nullopt;
  Digest32 d;
  for (size_t i = 0; i < 32; ++i) {
    const int hi = hex_val(hex[i * 2]);
    const int lo = hex_val(hex[i * 2 + 1]);
    if (hi < 0 || lo < 0) return std::nullopt;
    d.bytes[i] = static_cast<uint8_t>((hi << 4) | lo);
  }
  return d;
}

uint32_t monotonic_now_sec() noexcept {
  static const auto kEpoch = std::chrono::steady_clock::now();
  return static_cast<uint32_t>(
      std::chrono::duration_cast<std::chrono::seconds>(
          std::chrono::steady_clock::now() - kEpoch)
          .count() +
      1);
}

uint64_t monotonic_now_ms() noexcept {
  static const auto kEpoch = std::chrono::steady_clock::now();
  return static_cast<uint64_t>(
      std::chrono::duration_cast<std::chrono::milliseconds>(
          std::chrono::steady_clock::now() - kEpoch)
          .count() +
      1);
}

std::string generate_service_boot_id() {
  std::array<uint8_t, 16> raw{};
  if (RAND_bytes(raw.data(), static_cast<int>(raw.size())) != 1) {
    std::random_device rd;
    const uint64_t t = static_cast<uint64_t>(
        std::chrono::steady_clock::now().time_since_epoch().count());
    for (size_t i = 0; i < raw.size(); ++i) {
      raw[i] = static_cast<uint8_t>((rd() ^ (t >> ((i % 8) * 8))) & 0xFFU);
    }
  }
  std::string out(32, '0');
  for (size_t i = 0; i < raw.size(); ++i) {
    out[i * 2] = kHexChars[(raw[i] >> 4) & 0x0FU];
    out[i * 2 + 1] = kHexChars[raw[i] & 0x0FU];
  }
  return out;
}

void read_process_memory_bytes(uint64_t& rss_bytes, uint64_t& vm_size_bytes) noexcept {
  rss_bytes = vm_size_bytes = 0;
  FILE* fp = std::fopen("/proc/self/statm", "r");
  if (!fp) return;
  unsigned long long vm_pages = 0, rss_pages = 0;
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
  scratch_.reserve(1024);
  parent_ = seed_digest(hash_seed);
}

VllmChainHasher::VllmChainHasher(const Digest32& parent_digest)
    : parent_(parent_digest) {
  scratch_.reserve(1024);
}

Digest32 VllmChainHasher::seed_digest(std::string_view hash_seed) {
  static const Digest32 kDefaultSeed = compute_seed_digest_uncached("vllm-none-hash");
  static const Digest32 kZeroSeed = compute_seed_digest_uncached("0");
  if (hash_seed == "vllm-none-hash") return kDefaultSeed;
  if (hash_seed == "0") return kZeroSeed;
  return compute_seed_digest_uncached(hash_seed);
}

Digest32 VllmChainHasher::next_block(const int64_t* tokens, size_t block_size) {
  scratch_.reserve(block_size * 5 + 64);
  Pickle5Framer framer(scratch_);
  auto& b = framer.buf();

  b.push_back(0x43);  // SHORT_BINBYTES
  b.push_back(32);
  b.insert(b.end(), parent_.bytes.begin(), parent_.bytes.end());
  b.push_back(0x94);  // MEMOIZE
  framer.maybe_flush_frame();

  if (block_size == 0) {
    b.push_back(0x29);  // EMPTY_TUPLE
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

  b.push_back(0x4E);  // NONE
  b.push_back(0x87);  // TUPLE3
  b.push_back(0x94);  // MEMOIZE
  framer.finish();

  parent_ = sha256_with_ctx(tls_sha256_ctx(), scratch_.data(), scratch_.size());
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
  if (block_size == 0) throw std::invalid_argument("block_size must be > 0");
  const size_t num_blocks = token_ids.size() / block_size;
  std::vector<Digest32> out;
  if (num_blocks == 0) return out;
  VllmChainHasher hasher(hash_seed);
  hasher.next_blocks(token_ids.data(), block_size, num_blocks, out);
  return out;
}

}  // namespace kvcm::index
