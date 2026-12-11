"""Local acceptance and edge tests for ``bdf.PanelReceiver``.

The canonical 1024x128 short-read scene mirrors the task specification:
all-off frame 1, quota-deferred three-row frame 2, busy frame 3 referencing
frame 2, one-row frame 4 referencing frame 3, a crossing-segment rejection,
and a final frame referencing the older of the last two received frames.
"""

import random
import struct
import tracemalloc
import unittest
import zlib

from bdf import FontError, PanelReceiver

W, H = 1024, 128
STRIDE = W // 8
PACKED_SIZE = H * STRIDE


class ShortRead:
    """Stream returning at most ``chunk`` bytes per ``read(n)``; b'' at EOF."""

    def __init__(self, data, chunk=1):
        self._data, self._at, self._chunk = data, 0, chunk

    def read(self, n):
        assert n > 0
        stop = min(self._at + n, self._at + self._chunk, len(self._data))
        piece = self._data[self._at:stop]
        self._at = stop
        return piece


class Display:
    """Recording packed display with preallocated rows and busy injection."""

    def __init__(self, width=W, height=H, busy=None):
        self.width, self.height = width, height
        self.stride = width // 8
        self.screen = [bytearray(self.stride) for _ in range(height)]
        self.busy = busy  # None | 'begin' | 'stage' | 'commit', fires once
        self._busy_left = 1
        self.begin_ids = []
        self.stages = []
        self.calls = []
        self.commits = 0
        self.aborts = 0
        self._pending = {}
        self._stage_ordinal = 0

    def begin(self, frame_id):
        self.calls.append(('begin', frame_id))
        self.begin_ids.append(frame_id)
        if self.busy == 'begin' and self._busy_left:
            self._busy_left -= 1
            raise BlockingIOError('busy begin')
        self._pending = {}

    def stage(self, row, packed):
        self.calls.append(('stage', row))
        self._stage_ordinal += 1
        if self.busy == 'stage' and self._busy_left:
            self._busy_left -= 1
            raise BlockingIOError('busy stage')
        self.stages.append((row, bytes(packed)))
        self._pending[row] = bytes(packed)

    def commit(self):
        self.calls.append(('commit',))
        self.commits += 1
        if self.busy == 'commit' and self._busy_left:
            self._busy_left -= 1
            raise BlockingIOError('busy commit')
        for row, packed in self._pending.items():
            self.screen[row][:] = packed
        self._pending = {}

    def abort(self):
        self.calls.append(('abort',))
        self.aborts += 1
        self._pending = {}

    def picture(self):
        return b''.join(bytes(row) for row in self.screen)


def set_pixel(rows, r, c, value=1):
    bit = 1 << (7 - (c & 7))
    if value:
        rows[r][c >> 3] |= bit
    else:
        rows[r][c >> 3] &= ~bit


def blank_rows(height, width):
    return [bytearray(width // 8) for _ in range(height)]


def encode(rows, width):
    """RLE-encode packed MSB-left rows into PFR1 body bytes."""
    height = len(rows)
    out = bytearray()
    for r in range(height):
        row = rows[r]
        col = 0
        while col < width:
            value = (row[col >> 3] >> (7 - (col & 7))) & 1
            length = 1
            while (length < 128 and col + length < width
                   and ((row[(col + length) >> 3]
                         >> (7 - ((col + length) & 7))) & 1) == value):
                length += 1
            out.append((value << 7) | (length - 1))
            col += length
    return bytes(out)


def frame(fid, base, body, magic=b'PFR1', body_len=None, crc=None):
    length = len(body) if body_len is None else body_len
    head = magic + struct.pack('<III', length, fid, base)
    checksum = zlib.crc32(head + body) & 0xFFFFFFFF
    if crc is not None:
        checksum = crc
    return head + body + struct.pack('<I', checksum)


def canonical_fixture():
    """Return ``(stream_data, expected_row_127)`` for the acceptance narrative."""
    f1 = blank_rows(H, W)

    f2 = blank_rows(H, W)
    for c in range(W):
        set_pixel(f2, 10, c, 1)           # row 10 fully lit
    set_pixel(f2, 64, 512, 1)            # row 64 single pixel at col 512
    for c in range(100, 200):
        set_pixel(f2, 127, c, 1)         # row 127 run cols 100..199

    f3 = blank_rows(H, W)
    for c in range(100, 200):
        set_pixel(f3, 127, c, 1)         # only the row-127 run survives

    d3 = [bytearray(a[i] ^ b[i] for i in range(STRIDE))
          for a, b in zip(f2, f3)]
    d4 = blank_rows(H, W)                # frame 4 has identical content

    bad = bytearray()                    # CRC-valid, last row segment crosses
    for _ in range(127):
        bad += b'\x7f' * 8
    bad += b'\x7f' * 7 + bytes([0x7e, 0x01])
    bad = bytes(bad)

    data = b''.join([
        frame(1, 0, encode(f1, W)),
        frame(2, 0, encode(f2, W)),
        frame(3, 2, encode(d3, W)),
        frame(4, 3, encode(d4, W)),
        frame(5, 4, bad),
        frame(6, 3, encode(f3, W)),     # diff vs older of last two: frame 3
    ])
    return data, bytes(f3[127])


def run_canonical(chunk, busy='commit'):
    """Drive the full narrative; return ``(receiver, display, data)``."""
    data, expected_row127 = canonical_fixture()
    stream = ShortRead(data, chunk=chunk)
    display = Display(busy=busy)
    receiver = PanelReceiver(W, H, display)

    assert receiver.feed(stream, 0) == (1, 'unchanged')
    assert display.stages == []
    assert display.picture() == b'\x00' * PACKED_SIZE

    assert receiver.feed(stream, 2) == (2, 'deferred')
    assert display.stages == []
    assert display.begin_ids == []
    assert display.picture() == b'\x00' * PACKED_SIZE

    assert receiver.feed(stream, 1) == (3, 'busy')
    assert len(display.stages) == 1
    assert display.stages[0] == (127, expected_row127)
    assert display.aborts == 1
    assert display.picture() == b'\x00' * PACKED_SIZE

    assert receiver.feed(stream, 1) == (4, 'shown')
    assert display.stages[-1] == (127, expected_row127)
    assert bytes(display.screen[127]) == expected_row127
    assert display.aborts == 1

    try:
        receiver.feed(stream, 1)
    except FontError as error:
        assert str(error) == 'frame'
    else:
        raise AssertionError('crossing-segment frame accepted')
    assert [fid for fid, _ in receiver._ring] == [3, 4]

    assert receiver.feed(stream, 1) == (6, 'shown')
    assert display.stages[-1] == (127, b'\x00' * STRIDE)
    assert display.picture() == b'\x00' * PACKED_SIZE
    assert display.aborts == 1
    return receiver, display, data


class CanonicalAcceptance(unittest.TestCase):
    def test_narrative_across_short_read_chunks(self):
        for chunk in (1, 2, 3, 7, 64, 4096):
            run_canonical(chunk=chunk)

    def test_busy_at_begin_and_stage(self):
        data, _ = canonical_fixture()
        for busy, abort_count in (('begin', 0), ('stage', 1)):
            stream = ShortRead(data, chunk=3)
            display = Display(busy=busy)
            receiver = PanelReceiver(W, H, display)
            self.assertEqual(receiver.feed(stream, 0), (1, 'unchanged'))
            self.assertEqual(receiver.feed(stream, 2), (2, 'deferred'))
            self.assertEqual(receiver.feed(stream, 1), (3, 'busy'))
            self.assertEqual(display.aborts, abort_count)
            self.assertEqual(display.picture(), b'\x00' * PACKED_SIZE)
            # Frame 3 was accepted and frame 4 references it within one row.
            self.assertEqual(receiver.feed(stream, 1), (4, 'shown'))
            self.assertEqual(display.stages[-1][0], 127)

    def test_heap_peak_within_80_kib(self):
        data, _ = canonical_fixture()          # fixtures pre-allocated
        stream = ShortRead(data, chunk=1)
        display = Display(busy='commit')      # device rows pre-allocated

        tracemalloc.start()
        tracemalloc.reset_peak()
        before = tracemalloc.get_traced_memory()[0]
        try:
            receiver = PanelReceiver(W, H, display)
            self.assertEqual(receiver.feed(stream, 0), (1, 'unchanged'))
            self.assertEqual(receiver.feed(stream, 2), (2, 'deferred'))
            self.assertEqual(receiver.feed(stream, 1), (3, 'busy'))
            self.assertEqual(receiver.feed(stream, 1), (4, 'shown'))
            with self.assertRaisesRegex(FontError, 'frame'):
                receiver.feed(stream, 1)
            self.assertEqual(receiver.feed(stream, 1), (6, 'shown'))
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLessEqual(peak - before, 80 * 1024)


class ValidationTests(unittest.TestCase):
    def test_constructor_ranges(self):
        display = Display(8, 1)
        for width, height in ((7, 1), (1025, 1), (100, 1), (16, 0),
                              (16, 129), (8, 129), (8.0, 1), (8, True)):
            with self.assertRaises(FontError):
                PanelReceiver(width, height, display)
        for width, height in ((8, 1), (8, 128), (1024, 1), (1024, 128)):
            PanelReceiver(width, height, display)
        self.assertEqual(display.calls, [])

    def test_row_limit_validated_before_read(self):
        class NoRead:
            def read(self, n):
                raise AssertionError('read before validation')

        receiver = PanelReceiver(8, 1, Display(8, 1))
        for limit in (-1, 2, 1.0, '1', True, None):
            with self.assertRaises(FontError):
                receiver.feed(NoRead(), limit)
        for limit in (0, 1):
            with self.assertRaisesRegex(FontError, 'frame'):
                receiver.feed(ShortRead(b'', 1), limit)

    def test_frame_error_categories_and_resync(self):
        w, h = 8, 1
        good = frame(1, 0, bytes([0x07]))
        bad_cases = [
            b'', b'PFR',
            b'XXXX' + struct.pack('<III', 1, 1, 0) + b'\x07' + b'\0' * 4,
            frame(1, 0, b'\x07', body_len=0),
            frame(1, 0, b'\x07', body_len=131073),
            b'PFR1' + struct.pack('<III', 5, 1, 0) + b'\x07\x07',
            good[:-2], good[:-1] + bytes([good[-1] ^ 0xFF]),
            frame(1, 0, bytes([0x08])),       # segment length 9 crosses width 8
        ]
        for data in bad_cases:
            receiver = PanelReceiver(w, h, Display(w, h))
            with self.assertRaisesRegex(FontError, 'frame'):
                receiver.feed(ShortRead(data, 1), 0)

        stream = ShortRead(
            good + frame(2, 99, bytes([0x07])) + frame(2, 0, bytes([0x07])), 2)
        receiver = PanelReceiver(w, h, Display(w, h))
        self.assertEqual(receiver.feed(stream, 0), (1, 'unchanged'))
        with self.assertRaisesRegex(FontError, 'base'):
            receiver.feed(stream, 0)
        self.assertEqual(receiver.feed(stream, 0), (2, 'unchanged'))

    def test_base_must_be_last_two_received(self):
        w, h = 8, 1
        data = (frame(1, 0, bytes([0x87])) + frame(2, 0, bytes([0x07]))
                + frame(3, 2, bytes([0x07])) + frame(4, 1, bytes([0x07]))
                + frame(5, 2, bytes([0x07])))
        stream = ShortRead(data, 4)
        receiver = PanelReceiver(w, h, Display(w, h))
        for fid in (1, 2, 3):
            receiver.feed(stream, 1)
        with self.assertRaisesRegex(FontError, 'base'):
            receiver.feed(stream, 1)
        self.assertEqual(receiver.feed(stream, 1)[0], 5)
        self.assertEqual([fid for fid, _ in receiver._ring], [3, 5])


class RandomModelTests(unittest.TestCase):
    def test_many_random_sequences(self):
        rng = random.Random(408)
        for _ in range(25):
            width = rng.choice([8, 16, 32, 64])
            height = rng.choice([1, 2, 4, 8])
            display = Display(width, height)
            receiver = PanelReceiver(width, height, display)

            model = []
            dev = [bytearray(display.stride) for _ in range(height)]
            data = b''
            quotas = []
            for fid in range(1, rng.randint(1, 20) + 1):
                if not model or rng.random() < 0.5:
                    target = blank_rows(height, width)
                    for _ in range(rng.randint(0, height * width // 3)):
                        set_pixel(target, rng.randrange(height),
                                  rng.randrange(width), rng.randint(0, 1))
                    base = 0
                    body = encode(target, width)
                else:
                    base = rng.choice(model[-2:])[0]
                    base_img = next(img for f, img in model if f == base)
                    diff = blank_rows(height, width)
                    target = [bytearray(base_img[r]) for r in range(height)]
                    for _ in range(rng.randint(0, height * width // 3)):
                        set_pixel(diff, rng.randrange(height),
                                  rng.randrange(width), rng.randint(0, 1))
                    for r in range(height):
                        for i in range(display.stride):
                            target[r][i] ^= diff[r][i]
                    body = encode(diff, width)
                data += frame(fid, base, body)
                model.append((fid, target))
                quotas.append(rng.randint(0, height))

            stream = ShortRead(data, rng.choice([1, 3, 7, 64]))
            for i, quota in enumerate(quotas):
                before = len(display.stages)
                calls_before = len(display.calls)
                result = receiver.feed(stream, quota)
                self.assertEqual(result[0], i + 1)
                target = model[i][1]
                changed = [r for r in range(height)
                           if bytes(target[r]) != bytes(dev[r])]
                new_calls = display.calls[calls_before:]
                if not changed:
                    self.assertEqual(result[1], 'unchanged')
                    self.assertEqual(len(display.stages), before)
                    self.assertFalse(any(c[0] == 'begin' for c in new_calls))
                elif len(changed) > quota:
                    self.assertEqual(result[1], 'deferred')
                    self.assertEqual(len(display.stages), before)
                    self.assertFalse(any(c[0] == 'begin' for c in new_calls))
                else:
                    self.assertEqual(result[1], 'shown')
                    self.assertEqual(
                        [c[0] for c in new_calls],
                        ['begin'] + ['stage'] * len(changed) + ['commit'])
                    new_stages = display.stages[before:]
                    self.assertEqual([r for r, _ in new_stages], changed)
                    for r, packed in new_stages:
                        self.assertEqual(packed, bytes(target[r]))
                    for r in changed:
                        dev[r][:] = target[r]
                    for r in range(height):
                        self.assertEqual(bytes(display.screen[r]), bytes(dev[r]))
            self.assertEqual([f for f, _ in receiver._ring],
                             [f for f, _ in model[-2:]])


if __name__ == '__main__':
    unittest.main(verbosity=2)
