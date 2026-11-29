#include "live_ring.h"
#include <atomic>
#include <cassert>
#include <thread>
#include <vector>

// Every stream byte is a function of its offset, so any copy can be checked.
static uint8_t expected(uint32_t offset) { return uint8_t(offset * 31 + (offset >> 8)); }

int main() {
  static LiveRing<64, 16> small;
  uint8_t block[64];
  uint32_t offset = 0, head = 0;
  assert(small.read(offset, block, sizeof(block), head) == 0 && head == 0);
  uint32_t written = 0;
  auto write = [&](size_t headerSize, size_t payloadSize) {
    uint8_t h[16], p[16];
    for (size_t i = 0; i < headerSize; ++i) h[i] = expected(written + i);
    for (size_t i = 0; i < payloadSize; ++i) p[i] = expected(written + headerSize + i);
    assert(small.push(h, headerSize, p, payloadSize));
    written += headerSize + payloadSize;
  };
  write(4, 8);
  assert(!small.push(block, 10, block, 7));  // Larger than the declared maximum.
  assert(small.read(offset, block, sizeof(block), head) == 12 && offset == 0 && head == 12);
  for (int i = 0; i < 12; ++i) assert(block[i] == expected(i));
  // A reader that keeps up receives contiguous bytes across the wrap.
  offset = 12;
  for (int n = 0; n < 40; ++n) {
    write(3, 7);
    size_t count = small.read(offset, block, sizeof(block), head);
    assert(count == 10 && head == written);
    for (size_t i = 0; i < count; ++i) assert(block[i] == expected(offset + i));
    offset += count;
  }
  // A reader that fell behind is moved forward past bytes that may be overwritten.
  offset = 0;
  size_t count = small.read(offset, block, sizeof(block), head);
  assert(offset == written + 16 - 64 && count == 48);
  for (size_t i = 0; i < count; ++i) assert(block[i] == expected(offset + i));
  // A small destination returns a prefix; the caller asks again.
  count = small.read(offset, block, 5, head);
  assert(count == 5 && block[4] == expected(offset + 4));
  // An offset from an earlier, longer recording is pulled back to the head.
  offset = written + 100;
  assert(small.read(offset, block, sizeof(block), head) == 0 && offset == written);
  small.reset();
  written = 0;
  offset = 500;
  assert(small.read(offset, block, sizeof(block), head) == 0 && offset == 0 && head == 0);

  // Concurrent writer and reader on the firmware-sized ring: every returned
  // byte must be the right one for its offset, however far the reader lags.
  static LiveRing<32768, 1024> ring;
  std::atomic<bool> done{false};
  std::thread writer([&] {
    uint32_t position = 0;
    std::vector<uint8_t> h(24), p(896);
    for (int n = 0; n < 60000; ++n) {
      size_t payload = 7 * (n % 128 + 1);
      for (size_t i = 0; i < 24; ++i) h[i] = expected(position + i);
      for (size_t i = 0; i < payload; ++i) p[i] = expected(position + 24 + i);
      assert(ring.push(h.data(), 24, p.data(), payload));
      position += 24 + payload;
    }
    done = true;
  });
  std::vector<uint8_t> buffer(8192);
  uint32_t cursor = 0, lastHead = 0;
  uint64_t received = 0;
  for (int n = 0; !done.load() || cursor < lastHead; ++n) {
    uint32_t start = cursor;
    size_t got = ring.read(start, buffer.data(), buffer.size(), lastHead);
    assert(start >= cursor && start + got <= lastHead);
    for (size_t i = 0; i < got; ++i) assert(buffer[i] == expected(start + i));
    cursor = start + got;
    received += got;
    if (n % 7 == 0) std::this_thread::yield();
  }
  writer.join();
  assert(received > 0);
  return 0;
}
