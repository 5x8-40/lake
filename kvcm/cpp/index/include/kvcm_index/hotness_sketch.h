#pragma once

#include <atomic>
#include <cstddef>
#include <cstdint>
#include <memory>

#include "kvcm_index/types.h"

namespace kvcm::index {

// Fixed-memory 4-row Count-Min Sketch (TinyLFU style) with 4-bit saturating counters (0..15).
// Completely decoupled from ChunkRow (zero heap growth, lock-free atomic updates, periodic
// right-shift half-life decay driven by background GC).
class HotnessSketch {
 public:
  struct Config {
    size_t size_bytes = kDefaultHotnessSketchBytes;  // default 8 MiB (must be >= 64 B)
    uint32_t halflife_sec = kDefaultHotnessHalflifeSec;  // default 300 s
  };

  static constexpr size_t kNumRows = 4;

  HotnessSketch();
  explicit HotnessSketch(Config cfg);

  HotnessSketch(const HotnessSketch&) = delete;
  HotnessSketch& operator=(const HotnessSketch&) = delete;

  // Increment frequency estimate for (model_hash, digest) and return the new estimate (0..15).
  uint8_t record_hit(uint64_t model_hash, const Digest32& digest) const noexcept;

  // Read-only frequency estimate (0..15) without mutating counters.
  uint8_t estimate(uint64_t model_hash, const Digest32& digest) const noexcept;

  // Halve all 4-bit counters in place ((byte >> 1) & 0x77).
  void decay_all() noexcept;

  // Decay if at least halflife_sec has elapsed since the previous decay.
  bool maybe_decay(uint32_t now_sec) noexcept;

  size_t size_bytes() const noexcept { return total_bytes_; }
  uint32_t halflife_sec() const noexcept { return cfg_.halflife_sec; }
  uint64_t decays() const noexcept { return decays_.load(std::memory_order_relaxed); }

 private:
  uint8_t read_nibble(size_t row, size_t col) const noexcept;
  uint8_t inc_nibble(size_t row, size_t col) const noexcept;

  Config cfg_;
  size_t row_bytes_ = 0;
  size_t col_mask_ = 0;
  size_t total_bytes_ = 0;
  std::unique_ptr<std::atomic<uint8_t>[]> data_;
  std::atomic<uint32_t> last_decay_sec_{0};
  std::atomic<uint64_t> decays_{0};
};

}  // namespace kvcm::index
