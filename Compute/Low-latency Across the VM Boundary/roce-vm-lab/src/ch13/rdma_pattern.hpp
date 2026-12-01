// ch13/rdma_pattern.hpp - the deterministic byte pattern both sides of the
// one-sided RDMA write agree on, so a successful write can be verified without
// ever sending the data over a normal channel. Pure logic, no RDMA headers, so
// it builds and tests on the host with no VM and no rdma-core (see
// tests/rdma_pattern_test.cpp); the verbs program includes it in the guest.
#pragma once

#include <cstddef>
#include <cstdint>
#include <span>

namespace ch13 {

// The seed keeps the pattern from starting at zero, so an all-zero buffer (a
// registered-but-never-written region) never reads as a valid match.
inline constexpr std::uint8_t pattern_seed = 0x2b;

// The expected byte at offset i. A simple affine sequence over the byte range:
// cheap to compute, and distinct enough that a partial or shifted write fails
// verification at the first wrong byte.
[[nodiscard]] constexpr std::uint8_t pattern_byte(std::size_t i) noexcept {
  return static_cast<std::uint8_t>(((i * 7U) + pattern_seed) & 0xffU);
}

// Fill a buffer with the pattern. The client does this before the write.
inline void fill_pattern(std::span<std::byte> buf) noexcept {
  for (std::size_t i = 0; i < buf.size(); ++i) {
    buf[i] = static_cast<std::byte>(pattern_byte(i));
  }
}

// Count the leading bytes that match the pattern; equal to buf.size() on a full
// match, or the offset of the first wrong byte otherwise. The server runs this
// after the write lands to confirm the bytes arrived intact.
[[nodiscard]] inline std::size_t verify_pattern(
    std::span<const std::byte> buf) noexcept {
  for (std::size_t i = 0; i < buf.size(); ++i) {
    if (buf[i] != static_cast<std::byte>(pattern_byte(i))) {
      return i;
    }
  }
  return buf.size();
}

}  // namespace ch13
