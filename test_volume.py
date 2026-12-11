"""Tests for ``FontBank``: incremental font volumes over a 144-page device."""

from io import BytesIO
import threading
import unittest

from bdf import FontBank, FontError, Glyph, render


def _row(width, bits):
    digits = ((width + 7) // 8) * 2
    return '%0*X' % (digits, bits << (4 * digits - width))


def _bdf(glyphs):
    """Build a BDF body from ``(code, advance, (w, h, x, y), rows)`` tuples."""
    out = ['STARTFONT 2.1', 'FONT volume', 'CHARS %d' % len(glyphs)]
    for code, advance, (w, h, x, y), rows in glyphs:
        out += ['STARTCHAR g%d' % code, 'ENCODING %d' % code,
                'DWIDTH %d 0' % advance, 'BBX %d %d %d %d' % (w, h, x, y),
                'BITMAP']
        out += [_row(w, bits) for bits in rows]
        out += ['ENDCHAR']
    out += ['ENDFONT']
    return ('\n'.join(out) + '\n').encode()


def _glyphs(count=128):
    return [(65 + i, 2, (2, 2, 0, 0), [0b10, 0b01]) for i in range(count)]


def _font(overrides=None):
    """The initial glyph map as ``load`` would return it, with overrides."""
    font = {65 + i: Glyph(2, 2, 0, 0, 2, (0b10, 0b01)) for i in range(128)}
    font.update(overrides or {})
    return font


INITIAL = _bdf(_glyphs())
REPLACE_AB = _bdf([(65, 2, (2, 2, 0, 0), [0b11, 0b00]),
                   (66, 2, (2, 2, 0, 0), [0b00, 0b11])])


class Device:
    """A 144-page device: unwritten pages read empty, every write is counted."""

    def __init__(self):
        self.pages = [b''] * 144
        self.reads = 0
        self.writes = 0
        self.fail_at = None
        self.prefix = 0

    def read_page(self, index):
        self.reads += 1
        return self.pages[index]

    def write_page(self, index, data):
        assert len(data) == 1024
        self.writes += 1
        if self.fail_at is not None and self.writes == self.fail_at:
            self.pages[index] = bytes(data[:self.prefix])
            raise OSError('power loss')
        self.pages[index] = bytes(data)


def _volume(data=INITIAL):
    device = Device()
    bank = FontBank.format(device, BytesIO(data))
    return device, FontBank.open(device)


class VolumeTests(unittest.TestCase):
    def test_format_open_and_read_budget(self):
        device = Device()
        bank = FontBank.format(device, BytesIO(INITIAL))
        self.assertIsInstance(bank, FontBank)
        device.reads = 0
        opened = FontBank.open(device)
        view = opened.view()
        self.assertEqual(device.reads, 2)          # two directory slots
        view.render('AB', 7, 5, 3)
        self.assertLessEqual(device.reads, 4)

    def test_update_budget_and_pixels(self):
        device, bank = _volume()
        view = bank.view()
        before = view.render('ABC', 8, 4, 3)
        before_ab = view.render('AB', 8, 4, 3)
        device.writes = 0
        bank.update(BytesIO(REPLACE_AB))
        self.assertLessEqual(device.writes, 8)
        # The pre-update view still renders its pinned generation.
        self.assertEqual(view.render('ABC', 8, 4, 3), before)
        fresh = bank.view()
        changed = fresh.render('AB', 8, 4, 3)
        self.assertNotEqual(changed, before_ab)
        self.assertEqual(view.render('AB', 8, 4, 3), before_ab)
        # C was untouched by the patch, so its pixels are unchanged.
        self.assertEqual(fresh.render('C', 8, 4, 3),
                         render(_font({67: Glyph(2, 2, 0, 0, 2, (0b10, 0b01))}),
                                'C', 8, 4, 3))
        self.assertEqual(changed, render(_font({
            65: Glyph(2, 2, 0, 0, 2, (0b11, 0b00)),
            66: Glyph(2, 2, 0, 0, 2, (0b00, 0b11))}), 'AB', 8, 4, 3))

        view.close()
        fresh.close()
        device.writes = 0
        bank.update(BytesIO(_bdf([(65 + i, 2, (2, 2, 0, 0), [0b11, 0b11])
                                  for i in range(8)])))
        self.assertLessEqual(device.writes, 20)

    def test_view_limit(self):
        _, bank = _volume()
        first, second = bank.view(), bank.view()
        with self.assertRaises(FontError):
            bank.view()
        first.close()
        third = bank.view()
        second.close()
        third.close()

    def test_invalid_patches_write_nothing(self):
        bad = [
            _bdf([]),
            _bdf([(65 + i, 2, (2, 2, 0, 0), [0b11, 0b11]) for i in range(9)]),
            _bdf([(1000, 2, (2, 2, 0, 0), [0b11, 0b11])]),
            INITIAL.replace(b'40\n', b'4000\n'),
        ]
        for patch in bad:
            device, bank = _volume()
            device.writes = 0
            with self.assertRaises(FontError):
                bank.update(BytesIO(patch))
            self.assertEqual(device.writes, 0)

    def test_power_loss_is_all_old_or_all_new(self):
        machine = Device()
        FontBank.format(machine, BytesIO(INITIAL))
        bank = FontBank.open(machine)
        old = bank.view().render('AB', 6, 4, 2)

        pristine = Device()
        FontBank.format(pristine, BytesIO(INITIAL))
        other = FontBank.open(pristine)
        other.update(BytesIO(REPLACE_AB))
        new = other.view().render('AB', 6, 4, 2)
        self.assertNotEqual(old, new)

        for ordinal in range(1, 4):
            for prefix in (0, 100, 512, 1023):
                device = Device()
                FontBank.format(device, BytesIO(INITIAL))
                bank = FontBank.open(device)
                device.writes = 0
                device.fail_at = ordinal
                device.prefix = prefix
                with self.assertRaises(OSError):
                    bank.update(BytesIO(REPLACE_AB))
                device.fail_at = None

                reopened = FontBank.open(device)
                view = reopened.view()
                self.assertIn(view.render('AB', 6, 4, 2), (old, new))
                view.close()
                reopened.update(BytesIO(REPLACE_AB))
                view = reopened.view()
                self.assertEqual(view.render('AB', 6, 4, 2), new)
                view.close()

    def test_view_reads_during_pending_write(self):
        entered = threading.Event()
        release = threading.Event()

        class Stalling(Device):
            armed = False

            def write_page(self, index, data):
                if self.armed and not entered.is_set():
                    entered.set()
                    release.wait(5)
                super().write_page(index, data)

        device = Stalling()
        FontBank.format(device, BytesIO(INITIAL))
        bank = FontBank.open(device)
        view = bank.view()
        before = view.render('AB', 6, 4, 2)
        device.armed = True

        outcome = {}

        def update():
            try:
                bank.update(BytesIO(REPLACE_AB))
                outcome['done'] = True
            except Exception as error:  # pragma: no cover - surfaced below
                outcome['error'] = error

        worker = threading.Thread(target=update)
        worker.start()
        self.assertTrue(entered.wait(5))
        self.assertEqual(view.render('AB', 6, 4, 2), before)
        self.assertNotIn('done', outcome)
        release.set()
        worker.join(5)
        self.assertTrue(outcome.get('done'))
        view.close()
        fresh = bank.view()
        self.assertNotEqual(fresh.render('AB', 6, 4, 2), before)
        fresh.close()

    def test_sustained_updates_beyond_page_count(self):
        _, bank = _volume()
        for i in range(200):
            rows = [0b01, 0b10] if i % 2 else [0b10, 0b01]
            bank.update(BytesIO(_bdf([(65 + i % 3, 2, (2, 2, 0, 0), rows)])))
        view = bank.view()
        self.assertEqual(len(view.render('ABC', 8, 4, 3)), 4)
        view.close()


if __name__ == '__main__':
    unittest.main()
