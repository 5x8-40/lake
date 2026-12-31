#include "kvcm_index/hotness_sketch.h"

#include <algorithm>
#include <stdexcept>

namespace kvcm::index {

namespace {

size_t floor_power_of_two(size_t v) noexcept {
  size_t p = 1;
  while ((p << 1) != 0 && (p << 1) <= v) p <<= 1;
  return p;
}

inline uint64_t mix64(uint64_t x) noexcept {
  x ^= x >> 30;
  x *= 0xbf58476d1ce4e5b9ULL;
  x ^= x >> 27;
  x *= 0x94d049bb133111ebULL;
  return x ^ (x >> 31);
}

}  // namespace

HotnessSketch::HotnessSketch() : HotnessSketch(Config{}) {}

HotnessSketch::HotnessSketch(Config cfg) : cfg_(cfg) {
  if (cfg_.size_bytes < 64) {
    throw std::invalid_argument("HotnessSketch size_bytes must be >= 64");
  }
  row_bytes_ = floor_power_of_two(std::max<size_t>(16, cfg_.size_bytes / kNumRows));
  total_bytes_ = row_bytes_ * kNumRows;
  // 2 counters (4-bit nibbles) per byte -> row_bytes_ * 2 counters (power of 2).
  col_mask_ = (row_bytes_ * 2U) - 1U;
  data_ = std::make_unique<std::atomic<uint8_t>[]>(total_bytes_);
  for (size_t i = 0; i < total_bytes_; ++i) {
    data_[i].store(0, std::memory_order_relaxed);
  }
  last_decay_sec_.store(monotonic_now_sec(), std::memory_order_relaxed);
}

uint8_t HotnessSketch::read_nibble(size_t row, size_t col) const noexcept {
  const size_t byte_idx = row * row_bytes_ + (col >> 1);
  const uint8_t b = data_[byte_idx].load(std::memory_order_relaxed);
  return (col & 1U) ? static_cast<uint8_t>((b >> 4) & 0x0FU)
                    : static_cast<uint8_t>(b & 0x0FU);
}

uint8_t HotnessSketch::inc_nibble(size_t row, size_t col) const noexcept {
  const size_t byte_idx = row * row_bytes_ + (col >> 1);
  const bool hi = (col & 1U) != 0U;
  std::atomic<uint8_t>& cell = data_[byte_idx];
  uint8_t cur = cell.load(std::memory_order_relaxed);
  for (;;) {
    const uint8_t val =
        hi ? static_cast<uint8_t>((cur >> 4) & 0x0FU) : static_cast<uint8_t>(cur & 0x0FU);
    if (val >= 15U) return 15U;
    const uint8_t next_val = static_cast<uint8_t>(val + 1U);
    const uint8_t desired = hi ? static_cast<uint8_t>((cur & 0x0FU) | (next_val << 4))
                               : static_cast<uint8_t>((cur & 0xF0U) | next_val);
    if (cell.compare_exchange_weak(cur, desired, std::memory_order_relaxed,
                                   std::memory_order_relaxed)) {
      return next_val;
    }
  }
}

uint8_t HotnessSketch::record_hit(uint64_t model_hash,
                                  const Digest32& digest) const noexcept {
  const uint64_t h0 = digest.prefix_u64() ^ model_hash;
  const uint64_t h1 = digest.shard_u64() ^ mix64(model_hash + 0x9e3779b97f4a7c15ULL);
  uint8_t min_val = 15U;
  for (size_t r = 0; r < kNumRows; ++r) {
    const uint64_t h = h0 + static_cast<uint64_t>(r) * h1 +
                       mix64(static_cast<uint64_t>(r) + 1ULL);
    const uint8_t v = inc_nibble(r, static_cast<size_t>(h & col_mask_));
    if (v < min_val) min_val = v;
  }
  return min_val;
}

uint8_t HotnessSketch::estimate(uint64_t model_hash,
                                const Digest32& digest) const noexcept {
  const uint64_t h0 = digest.prefix_u64() ^ model_hash;
  const uint64_t h1 = digest.shard_u64() ^ mix64(model_hash + 0x9e3779b97f4a7c15ULL);
  uint8_t min_val = 15U;
  for (size_t r = 0; r < kNumRows; ++r) {
    const uint64_t h = h0 + static_cast<uint64_t>(r) * h1 +
                       mix64(static_cast<uint64_t>(r) + 1ULL);
    const uint8_t v = read_nibble(r, static_cast<size_t>(h & col_mask_));
    if (v < min_val) min_val = v;
  }
  return min_val;
}

void HotnessSketch::decay_all() noexcept {
  for (size_t i = 0; i < total_bytes_; ++i) {
    std::atomic<uint8_t>& cell = data_[i];
    uint8_t cur = cell.load(std::memory_order_relaxed);
    while (cur != 0) {
      const uint8_t desired = static_cast<uint8_t>((cur >> 1) & 0x77U);
      if (cell.compare_exchange_weak(cur, desired, std::memory_order_relaxed,
                                     std::memory_order_relaxed)) {
        break;
      }
    }
  }
  decays_.fetch_add(1, std::memory_order_relaxed);
}

bool HotnessSketch::maybe_decay(uint32_t now_sec) noexcept {
  if (cfg_.halflife_sec == 0) return false;
  if (now_sec == 0) now_sec = monotonic_now_sec();
  uint32_t prev = last_decay_sec_.load(std::memory_order_relaxed);
  if (now_sec < prev || (now_sec - prev) < cfg_.halflife_sec) return false;
  if (!last_decay_sec_.compare_exchange_strong(prev, now_sec, std::memory_order_relaxed)) {
    return false;
  }
  decay_all();
  return true;
}

}  // namespace kvcm::index
