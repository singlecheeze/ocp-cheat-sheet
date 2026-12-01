#pragma once

#include <algorithm>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <cstring>
#include <map>
#include <span>
#include <stdexcept>
#include <string>
#include <vector>

namespace bench {
using Clock = std::chrono::steady_clock;
constexpr std::size_t max_window = 64U << 20;
struct Options {
    std::uint64_t payload = 5'000'000'000ULL;
    std::size_t chunk = 4096;
    std::size_t depth = 1;
    void validate() const {
        if (!payload || !chunk || chunk > max_window || !depth || depth > 256)
            throw std::invalid_argument("invalid payload, chunk size or queue depth");
    }
    std::size_t window() const {
        // End windows on operation boundaries; only the final write may be short.
        const auto target = std::clamp(chunk * depth, std::size_t{1} << 20, max_window);
        return std::min<std::uint64_t>(payload, (target / chunk) * chunk);
    }
};

inline std::uint64_t word(std::uint64_t index) {
    return (index + 1) * 0x9e3779b97f4a7c15ULL;
}
// Visit expected bytes in stream order, including unaligned window boundaries.
template<class Visit>
void pattern(std::uint64_t base, std::size_t length, Visit visit) {
    std::size_t i = 0;
    if (const auto skip = base % 8; skip != 0) {
        const auto prefix = word(base / 8);
        i = std::min<std::size_t>(8 - skip, length);
        visit(0, reinterpret_cast<const std::byte*>(&prefix) + skip, i);
    }
    while (length - i >= 8) {
        const auto expected = word((base + i) / 8);
        visit(i, reinterpret_cast<const std::byte*>(&expected), 8);
        i += 8;
    }
    if (i < length) {
        const auto tail = word((base + i) / 8);
        visit(i, reinterpret_cast<const std::byte*>(&tail), length - i);
    }
}
inline void fill(std::span<std::byte> data, std::uint64_t base) {
    pattern(base, data.size(), [&](auto i, auto bytes, auto n) {
        std::memcpy(data.data() + i, bytes, n);
    });
}
inline void verify(std::span<const std::byte> data, std::uint64_t base) {
    pattern(base, data.size(), [&](auto i, auto bytes, auto n) {
        if (std::memcmp(data.data() + i, bytes, n))
            throw std::runtime_error("payload mismatch near byte " + std::to_string(base + i));
    });
}
struct Results {
    std::map<std::int64_t,std::uint64_t> frequencies;
    std::uint64_t writes = 0;
    std::size_t peak = 0;
    Clock::duration active{};
    Clock::duration elapsed{};
    double percentile_us(std::uint64_t p) const {
        auto rank = (writes / 1000) * p + ((writes % 1000) * p + 999) / 1000;
        for (auto [ns, count] : frequencies) {
            if (rank <= count) return ns / 1000.0;
            rank -= count;
        }
        throw std::runtime_error("incomplete latency distribution");
    }
};

// post returns the timestamp just before ibv_post_send; complete returns the
// observed completion's WR id. RC send completions are ordered on a single SQ.
template<class Post, class Complete, class Finish>
Results transmit(const Options& opt, std::span<std::byte> buffer, Post post, Complete complete, Finish finish) {
    Results r;
    std::vector<Clock::time_point> starts(opt.depth);
    std::vector<std::int64_t> samples(1 + (buffer.size() - 1) / opt.chunk);
    const auto begin = Clock::now();
    for (std::uint64_t base = 0; base < opt.payload;) {
        const auto n = std::min<std::uint64_t>(buffer.size(), opt.payload - base);
        fill(buffer.first(n), base);
        const auto count = 1 + (n - 1) / opt.chunk;
        std::size_t posted = 0, received = 0;
        Clock::time_point first, last;
        while (received < count) {
            while (posted < count && posted - received < opt.depth) {
                const auto offset = posted * opt.chunk;
                const auto t = post(offset, std::min<std::size_t>(opt.chunk, n - offset), posted);
                starts[posted % opt.depth] = t;
                if (posted == 0) first = t;
                ++posted;
            }
            const auto id = complete();
            last = Clock::now();
            if (id != received) throw std::runtime_error("unexpected write completion ID");
            samples[received] = std::chrono::duration_cast<std::chrono::nanoseconds>(
                last - starts[received % opt.depth]).count();
            ++received;
        }
        r.active += last - first;
        r.peak = std::max(r.peak, std::min<std::size_t>(opt.depth, count));
        finish();
        base += n;
        if (base == opt.payload) r.elapsed = Clock::now() - begin;
        for (std::size_t i = 0; i < count; ++i) ++r.frequencies[samples[i]];
        r.writes += count;
    }
    return r;
}
template<class Wait, class Acknowledge>
void receive(const Options& opt, std::span<const std::byte> buffer, Wait wait, Acknowledge acknowledge) {
    for (std::uint64_t base = 0; base < opt.payload;) {
        const auto size = std::min<std::uint64_t>(buffer.size(), opt.payload - base);
        wait();
        verify(buffer.first(size), base);
        base += size;
        acknowledge(base < opt.payload);
    }
}
} // namespace bench
