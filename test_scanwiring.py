"""Acceptance and edge tests for ``bdf.ScanWiring``.

The 32-line narrative mirrors the task specification: an initial batch leaves
physical rows 0,1,2 on logical rows 0,1,2 while pinning the other 29 rows; a
CRC-broken batch is rejected with the stream exactly at the next batch start;
a legal batch then pins physical row 2; and a structurally legal but
contradictory batch destroys every complete permutation.
"""

import itertools
import random
import struct
import tracemalloc
import unittest
import zlib

from bdf import FontError, ScanWiring


LINES = 32


class ShortRead:
    """Stream returning at most ``chunk`` bytes per ``read(n)``; b'' at EOF."""

    def __init__(self, data, chunk=3):
        self._data, self._at, self._chunk = data, 0, chunk

    def read(self, n):
        if not n:
            return b''
        stop = min(self._at + n, self._at + self._chunk, len(self._data))
        piece = self._data[self._at:stop]
        self._at = stop
        return piece


def batch(records, magic=b'SWR1', count=None, bad_crc=False):
    if count is None:
        count = len(records)
    body = magic + struct.pack('<I', count)
    for lit, sampled, bright in records:
        body += struct.pack('<III', lit, sampled, bright)
    crc = zlib.crc32(body) & 0xFFFFFFFF
    if bad_crc:
        crc ^= 0xFFFFFFFF
    return body + struct.pack('<I', crc)


def first_batch_records():
    """Physical 0,1,2 may map to logical 0,1,2; the other rows are pinned."""
    outer = sum(1 << row for row in range(3, LINES))
    records = [(outer, 0b111, 0)]
    for logical in range(3, LINES):
        records.append((1 << logical, 1 << logical, 1 << logical))
    return records


class ScanWiringAcceptance(unittest.TestCase):
    def test_narrative_candidates_plan_rejection_and_contradiction(self):
        wiring = ScanWiring(LINES)
        stream = ShortRead(batch(first_batch_records()))
        self.assertEqual(wiring.ingest(stream), 1 + (LINES - 3))

        candidates = wiring.candidates()
        self.assertEqual(len(candidates), LINES)
        for row in (0, 1, 2):
            self.assertEqual(candidates[row], 0b111)
        for row in range(3, LINES):
            self.assertEqual(candidates[row], 1 << row)
        self.assertEqual(wiring.plan((0, 1), (1, 2, 3)), (0, 1))

        # A full-count batch whose CRC is wrong must be rejected without
        # disturbing evidence, leaving the stream on the next batch start.
        pin = [(1, 1 << 2, 1 << 2)]                 # physical 2 -> logical 0
        broken = batch(pin, bad_crc=True)
        following = batch([(7, 7, 7)])
        resync = ShortRead(broken + following, chunk=2)
        with self.assertRaisesRegex(FontError, 'scan'):
            wiring.ingest(resync)
        self.assertEqual(resync._at, len(broken))
        self.assertEqual(wiring.ingest(resync), 1)
        self.assertEqual(wiring.candidates()[2], 0b111)
        self.assertEqual(wiring.plan((0, 1), (1, 2, 3)), (0, 1))

        self.assertEqual(wiring.ingest(ShortRead(batch(pin), chunk=5)), 1)
        candidates = wiring.candidates()
        self.assertEqual(candidates[2], 1)
        self.assertEqual(candidates[0], 0b110)
        self.assertEqual(candidates[1], 0b110)
        self.assertEqual(wiring.plan((0, 1), (1, 2, 3)), (1,))
        self.assertEqual(wiring.plan((2,), (1, 2, 3)), ())

        # Structurally legal evidence that no permutation can satisfy.
        contradiction = batch([(1 << 1, 0b11, 0b11)])
        self.assertEqual(wiring.ingest(ShortRead(contradiction, chunk=4)), 1)
        self.assertIsNone(wiring.candidates())
        with self.assertRaisesRegex(FontError, 'wiring'):
            wiring.plan((0,), (1,))

    def test_heap_peak_within_96_kib(self):
        rng = random.Random(11)
        perm = list(range(LINES))
        rng.shuffle(perm)
        chunks = []
        for index in range(64):
            local = random.Random(5000 + index)
            records = []
            for _ in range(4):
                lit = local.randrange(1, 1 << LINES)
                bright = 0
                for physical in range(LINES):
                    if lit & (1 << perm[physical]):
                        bright |= 1 << physical
                records.append((lit, (1 << LINES) - 1, bright))
            chunks.append(batch(records))
        stream = ShortRead(b''.join(chunks), chunk=13)
        patterns = tuple(sum(1 << row for row in range(LINES)
                             if row & (1 << bit_)) for bit_ in range(5))

        tracemalloc.start()
        tracemalloc.reset_peak()
        baseline = tracemalloc.get_traced_memory()[0]
        try:
            wiring = ScanWiring(LINES)
            for _ in range(64):
                self.assertEqual(wiring.ingest(stream), 4)
            wiring.candidates()
            wiring.plan(tuple(range(LINES)), patterns)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLessEqual(peak - baseline, 96 * 1024)

    def test_heap_peak_with_no_evidence(self):
        patterns = tuple(sum(1 << row for row in range(LINES)
                             if row & (1 << bit_)) for bit_ in range(5))
        tracemalloc.start()
        tracemalloc.reset_peak()
        baseline = tracemalloc.get_traced_memory()[0]
        try:
            wiring = ScanWiring(LINES)
            self.assertEqual(wiring.candidates(),
                             tuple([(1 << LINES) - 1] * LINES))
            result = wiring.plan(tuple(range(LINES)), patterns)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(result, (0, 1, 2, 3, 4))
        self.assertLessEqual(peak - baseline, 96 * 1024)


class ScanWiringModel(unittest.TestCase):
    @staticmethod
    def _bruteforce(lines, possible):
        survivors = [0] * lines
        matched = False
        for perm in itertools.permutations(range(lines)):
            if all(possible[row] & (1 << perm[row]) for row in range(lines)):
                matched = True
                for row, logical in enumerate(perm):
                    survivors[row] |= 1 << logical
        return tuple(survivors) if matched else None

    def test_survivors_match_bruteforce(self):
        rng = random.Random(99)
        for lines in range(2, 7):
            for _ in range(120):
                possible = []
                for _ in range(lines):
                    mask = 0
                    for logical in range(lines):
                        if rng.random() < 0.55:
                            mask |= 1 << logical
                    possible.append(mask or (1 << rng.randrange(lines)))
                wiring = ScanWiring(lines)
                wiring._possible = list(possible)
                self.assertEqual(wiring.candidates(),
                                 self._bruteforce(lines, possible))

    def test_ingested_evidence_matches_bruteforce(self):
        rng = random.Random(7)
        lines = 6
        perm = list(range(lines))
        rng.shuffle(perm)
        wiring = ScanWiring(lines)
        possible = [(1 << lines) - 1] * lines
        full = (1 << lines) - 1
        for _ in range(8):
            records = []
            for _ in range(rng.randint(1, 4)):
                lit = rng.randrange(1, 1 << lines)
                sampled = rng.randrange(0, 1 << lines)
                bright = 0
                for physical in range(lines):
                    if (sampled & (1 << physical)
                            and lit & (1 << perm[physical])):
                        bright |= 1 << physical
                records.append((lit, sampled, bright))
            self.assertEqual(
                wiring.ingest(ShortRead(batch(records),
                                        chunk=rng.choice((1, 2, 5, 64)))),
                len(records))
            for lit, sampled, bright in records:
                for physical in range(lines):
                    if sampled & (1 << physical):
                        if bright & (1 << physical):
                            possible[physical] &= lit
                        else:
                            possible[physical] &= full ^ lit
            self.assertEqual(wiring.candidates(),
                             self._bruteforce(lines, possible))


class ScanWiringValidation(unittest.TestCase):
    def setUp(self):
        self.wiring = ScanWiring(4)
        self.good = batch([(1, 1, 1)])

    def test_constructor(self):
        for lines in (2, 32):
            ScanWiring(lines)
        for lines in (1, 33, 2.0, True, None, '8'):
            with self.assertRaises(FontError):
                ScanWiring(lines)

    def test_framing_and_truncation(self):
        for data in (b'', b'SWR', b'XXXX' + self.good[4:],
                     batch([], count=0), batch([], count=131073)):
            with self.assertRaisesRegex(FontError, 'scan'):
                ScanWiring(4).ingest(ShortRead(data))
        for cut in range(1, len(self.good)):
            with self.assertRaisesRegex(FontError, 'scan'):
                ScanWiring(4).ingest(ShortRead(self.good[:cut]))

    def test_bitmap_errors_drain_full_batch(self):
        full4 = (1 << 4) - 1
        for bad in ([(1 << 4, full4, 0)], [(1, 1 << 4, 0)],
                    [(1, full4, 1 << 4)], [(1, 1, 0), (1, 1, 2)]):
            payload = batch(bad)
            stream = ShortRead(payload + self.good, chunk=2)
            wiring = ScanWiring(4)
            with self.assertRaisesRegex(FontError, 'scan'):
                wiring.ingest(stream)
            self.assertEqual(stream._at, len(payload))
            self.assertEqual(wiring.ingest(stream), 1)

    def test_rejected_batch_preserves_evidence(self):
        self.wiring.ingest(ShortRead(self.good))
        before = self.wiring.candidates()
        with self.assertRaisesRegex(FontError, 'scan'):
            self.wiring.ingest(ShortRead(batch([(1, 1, 0)], bad_crc=True)))
        self.assertEqual(self.wiring.candidates(), before)

    def test_plan_arguments(self):
        for rows in ((), (0, 0), (4,), (-1,), (1.0,), 'ab', b'ab'):
            with self.assertRaises(FontError):
                self.wiring.plan(rows, (1,))
        for patterns in ((), (0,), (1, 1), (16,), (1.0,), 'x',
                         tuple(range(1, 14))):
            with self.assertRaises(FontError):
                self.wiring.plan((0,), patterns)

    def test_plan_results(self):
        # Pin physical rows 2 and 3, leaving physical rows 0 and 1 each free
        # over the two logical rows {0, 1}; either swap stays feasible.
        self.wiring.ingest(ShortRead(batch([
            (1 << 2, 1 << 2, 1 << 2),
            (1 << 3, 1 << 3, 1 << 3),
        ])))
        self.assertEqual(self.wiring.candidates()[0], 0b0011)
        self.assertEqual(self.wiring.plan((0,), (1,)), (0,))
        # Each row is an independent probe over its own two candidates, so the
        # same single frame resolves both rows at once.
        self.assertEqual(self.wiring.plan((0, 1), (1,)), (0,))
        # A frame lighting every row cannot separate identical candidates.
        self.assertIsNone(self.wiring.plan((0,), (0b1111,)))
        # When either single frame works, the smallest index wins; when only
        # the later frame lights logical 1, the answer is that frame's index.
        self.assertEqual(self.wiring.plan((0,), (1, 2)), (0,))
        self.assertEqual(self.wiring.plan((0,), (0b1111, 2)), (1,))
        # Once the row is pinned to one logical row, no frames are needed.
        self.wiring.ingest(ShortRead(batch([(1, 1, 1)])))
        self.assertEqual(self.wiring.plan((0,), (1, 2)), ())

    def test_max_record_count(self):
        records = [(1, 0, 0)] * 131072
        wiring = ScanWiring(2)
        self.assertEqual(
            wiring.ingest(ShortRead(batch(records), chunk=65536)), 131072)


if __name__ == '__main__':
    unittest.main(verbosity=2)
