"""Tests for ``render_bundle``: package framing, salvage and layout choice."""

from io import BytesIO
import tracemalloc
import unittest

from bdf import FontError, render_bundle


def _row(width, bits):
    digits = ((width + 7) // 8) * 2
    return '%0*X' % (digits, bits << (4 * digits - width))


def _bdf(glyphs):
    out = ['STARTFONT 2.1', 'FONT fixture', 'CHARS %d' % len(glyphs)]
    for name, code, advance, (w, h, x, y), rows in glyphs:
        out += ['STARTCHAR ' + name, 'ENCODING %d' % code,
                'DWIDTH %d 0' % advance, 'BBX %d %d %d %d' % (w, h, x, y),
                'BITMAP']
        out += [_row(w, bits) for bits in rows]
        out += ['ENDCHAR']
    out += ['ENDFONT']
    return ('\n'.join(out) + '\n').encode()


# Member 1: valid A and B plus an unrequested tail glyph used for damage.
M1 = _bdf([
    ('A', 65, 2, (2, 2, 0, 0), [0b11, 0b10]),
    ('B', 66, 2, (4, 2, 1, 0), [0b1000, 0b1110]),
    ('Z', 90, 2, (2, 2, 0, 0), [0b11, 0b10]),
])
M1_BAD = M1.replace(b'BITMAP\nC0\n80\nENDCHAR\nENDFONT',
                    b'BITMAP\nFF\n80\nENDCHAR\nENDFONT')
assert M1_BAD != M1

# Member 2: on its own, A and B touch with no blank column between them.
M2 = _bdf([
    ('A', 65, 2, (3, 2, 0, 0), [0b111, 0b010]),
    ('B', 66, 2, (3, 2, 1, 0), [0b100, 0b111]),
])

# Member 3: A advances one column and B sits farther right.
M3 = _bdf([
    ('A', 65, 1, (1, 2, 0, 0), [0b1, 0b1]),
    ('B', 66, 3, (4, 2, 3, 0), [0b1000, 0b1110]),
])


def bundle(*bodies):
    out = [b'BDP1']
    for body in bodies:
        out.append(len(body).to_bytes(4, 'little'))
        out.append(body)
    return b''.join(out)


class ShortRead:
    """Short-read stream: at most ``chunk`` bytes per read, b'' only at EOF."""

    def __init__(self, data, chunk=3):
        self._data, self._at, self._chunk = data, 0, chunk

    def read(self, n):
        assert n > 0
        stop = min(self._at + n, self._at + self._chunk, len(self._data))
        piece = self._data[self._at:stop]
        self._at = stop
        return piece


def padded_member(padding, damaged):
    """Member with usable A/B and a large comment block before a tail glyph."""
    out = ['STARTFONT 2.1', 'FONT padded', 'CHARS 3',
           'STARTCHAR A', 'ENCODING 65', 'DWIDTH 2 0', 'BBX 2 2 0 0',
           'BITMAP', 'C0', '80', 'ENDCHAR',
           'STARTCHAR B', 'ENCODING 66', 'DWIDTH 2 0', 'BBX 4 2 1 0',
           'BITMAP', '80', 'E0', 'ENDCHAR',
           'STARTCHAR P', 'ENCODING 1000', 'DWIDTH 2 0', 'BBX 2 2 0 0']
    filler = 'COMMENT ' + 'x' * 100
    out += [filler] * (padding // len(filler))
    out += ['BITMAP', 'FF' if damaged else 'C0', '80', 'ENDCHAR', 'ENDFONT']
    return ('\n'.join(out) + '\n').encode()


class BundleTests(unittest.TestCase):
    def test_acceptance_choices_and_pixels(self):
        cases = {
            7: ((3, 2), ('.......', '.......', '.......', '#.#....',
                         '#.###..', '.......')),
            8: ((2, 3), ('........', '........', '........', '###..#..',
                         '.#...###', '........')),
        }
        for width, (choices, pixels) in cases.items():
            picture, picked, rejected = render_bundle(
                ShortRead(bundle(M1_BAD, M2, M3)), 'AB', width, 6, 4)
            self.assertEqual((picked, rejected, picture),
                             (choices, (1,), pixels))

    def test_repaired_member_wins(self):
        picture, picked, rejected = render_bundle(
            ShortRead(bundle(M1, M2, M3)), 'AB', 7, 6, 4)
        self.assertEqual((picked, rejected), ((1, 1), ()))
        self.assertEqual(picture,
                         ('.......', '.......', '.......', '##.#...',
                          '#..###.', '.......'))

    def test_heap_budget(self):
        for damaged in (True, False):
            body = padded_member(8 * 1024 * 1024, damaged)
            stream = ShortRead(bundle(body, M2, M3), chunk=4096)
            tracemalloc.start()
            tracemalloc.reset_peak()
            before = tracemalloc.get_traced_memory()[0]
            try:
                render_bundle(stream, 'AB', 7, 6, 4)
            finally:
                current, peak = tracemalloc.get_traced_memory()
                tracemalloc.stop()
            self.assertLessEqual(peak - before, 4 * 1024 * 1024)

    def test_bundle_errors(self):
        for data in (b'', b'BDP', b'BDP2',
                     b'BDP1',
                     b'BDP1' + (0).to_bytes(4, 'little'),
                     b'BDP1' + (16 * 1024 * 1024 + 1).to_bytes(4, 'little'),
                     b'BDP1' + (5).to_bytes(4, 'little') + b'abc'):
            with self.assertRaises(FontError) as caught:
                render_bundle(BytesIO(data), 'AB', 7, 6, 4)
            self.assertEqual(str(caught.exception), 'bundle')

    def test_layout_errors(self):
        good = bundle(M1, M2, M3)
        for text, width, height, baseline in (
                ('', 7, 6, 4), ('A' * 257, 7, 6, 4), ('AB', 0, 6, 4),
                ('AB', 7, 129, 4), ('AB', 7, 6, 6), ('AB', 3, 6, 4),
                ('AC', 7, 6, 4)):
            with self.assertRaises(FontError) as caught:
                render_bundle(BytesIO(good), text, width, height, baseline)
            self.assertEqual(str(caught.exception), 'layout')


if __name__ == '__main__':
    unittest.main()
