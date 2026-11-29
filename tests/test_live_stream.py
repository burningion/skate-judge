"""Live packet decoding looks back only, survives lost bytes, and ignores how bytes are chunked."""

from pathlib import Path
import struct
import unittest

from capture import live_stream

EXCERPT = Path(__file__).resolve().parents[1] / "ios/SkateJudgeCore/Tests/SkateJudgeCoreTests/Fixtures/live_excerpt.bin"


class LiveStreamTests(unittest.TestCase):
    def test_chunking_does_not_change_samples(self):
        small, large = live_stream.decode_file(EXCERPT, 333), live_stream.decode_file(EXCERPT, 8192)
        self.assertEqual(small, large)
        self.assertGreater(len(small), 8000)
        gaps = [b[0] - a[0] for a, b in zip(small, small[1:])]
        self.assertTrue(all(4000 < gap < 6000 for gap in gaps))  # About 196 Hz, strictly increasing.

    def test_an_earlier_sample_never_depends_on_later_bytes(self):
        data = EXCERPT.read_bytes()
        full = live_stream.decode_file(EXCERPT)
        decoder = live_stream.LiveDecoder()
        prefix = decoder.feed(0, data[:50_000])
        self.assertEqual(prefix, full[:len(prefix)])

    def test_lost_bytes_resync_on_the_next_packet(self):
        data = EXCERPT.read_bytes()
        full = live_stream.decode_file(EXCERPT)
        decoder, samples = live_stream.LiveDecoder(), []
        for offset in range(0, len(data), 1000):
            if not 60_000 <= offset < 63_000:
                samples.extend(decoder.feed(offset, data[offset:offset + 1000]))
        self.assertEqual(decoder.resyncs, 1)
        self.assertTrue(len(full) - 400 < len(samples) < len(full))
        # A missed clock anchor shifts the rate baseline by microseconds for a few
        # seconds; readings are untouched and timing is exact again afterwards.
        import bisect
        times = [s[0] for s in full]
        for sample in samples:
            nearest = min(times[max(0, bisect.bisect_left(times, sample[0]) - 1):][:2], key=lambda t: abs(t - sample[0]))
            self.assertLess(abs(nearest - sample[0]), 200)
            self.assertEqual(sample[1:], full[times.index(nearest)][1:])
        self.assertEqual(samples[-1], full[-1])

    def test_reply_header(self):
        body = struct.pack("<4sII", b"LIV1", 10, 15) + b"abcde"
        self.assertEqual(live_stream.parse_reply(body), (10, 15, b"abcde"))
        for bad in (b"LIV1", struct.pack("<4sII", b"NOPE", 0, 5) + b"abcde",
                    struct.pack("<4sII", b"LIV1", 10, 12) + b"abcde"):
            with self.assertRaises(ValueError):
                live_stream.parse_reply(bad)


if __name__ == "__main__":
    unittest.main()
