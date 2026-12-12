"""Acceptance and edge tests for ``bdf.PanelArchive``."""

import random
import unittest

from bdf import FontError, PanelArchive

W, H = 1024, 128
STRIDE = W // 8


class Device:
    """A 770-page medium with per-page fault injection."""

    def __init__(self):
        self.pages = [b''] * 770
        self.reads = 0
        self.writes = 0
        self.faults = {}          # index -> 0 short | 1 flipped bit
        self.read_log = []

    def read_page(self, index):
        self.reads += 1
        self.read_log.append(index)
        data = self.pages[index]
        if index in self.faults and data:
            if self.faults[index] == 0:
                return bytes(data[:len(data) // 2])
            broken = bytearray(data)
            broken[len(broken) // 3] ^= 0x01
            return bytes(broken)
        return data

    def write_page(self, index, data):
        self.writes += 1
        self.pages[index] = bytes(data)


def rows_from_seed(seed, width=W, height=H):
    rng = random.Random(seed)
    out = []
    for _ in range(height):
        out.append(bytes(rng.getrandbits(8) for _ in range(width // 8)))
    return out


def shift(picture, dx, dy, width=W, height=H):
    """Reference picture occupied by a capture shifted right/down by (dx, dy)."""
    stride = width // 8
    full = (1 << width) - 1
    bits = [int.from_bytes(row, 'big') for row in picture]
    out = []
    for r in range(height):
        source = r - dy
        if 0 <= source < height:
            value = bits[source]
            value = (value >> dx) if dx >= 0 else (value << -dx) & full
        else:
            value = 0
        out.append(value.to_bytes(stride, 'big'))
    return out


class ArchiveTests(unittest.TestCase):
    def test_build_open_roundtrip(self):
        device = Device()
        picture = rows_from_seed(1)
        protected = (0, 5, 40, 127)
        archive = PanelArchive.build(device, W, H, protected, [picture])
        self.assertIsInstance(archive, PanelArchive)
        self.assertGreater(device.writes, 0)
        device.reads = 0
        reopened = PanelArchive.open(device)
        self.assertLessEqual(device.reads, 2)
        self.assertEqual(reopened.read_rows(0, (127, 0, 40, 5)), tuple(
            picture[r] for r in (127, 0, 40, 5)))

    def test_calibration_recovered_under_fault(self):
        device = Device()
        template = rows_from_seed(2)
        picture = shift(template, 3, -2)
        protected = (10, 60, 100)
        PanelArchive.build(device, W, H, protected, [picture])
        archive = PanelArchive.open(device)
        self.assertEqual(archive.align(0, template, 4, 0), ('aligned', (3, -2)))
        # Damage whatever page the archive actually read for row 10.
        target = archive._base[0] + archive._position[10] // archive._rows_per_page
        device.faults[target] = 0
        device.reads = 0
        cold = PanelArchive.open(device)
        self.assertLessEqual(device.reads, 2)
        got = cold.read_rows(0, (100, 10, 60))
        self.assertEqual(got, (picture[100], picture[10], picture[60]))
        device.faults[target] = 1
        self.assertEqual(cold.align(0, template, 4, 0), ('aligned', (3, -2)))

    def test_missing_calibration_row_is_uncertain(self):
        device = Device()
        template = rows_from_seed(3)
        picture = shift(template, 3, -2)
        protected = (10, 60, 100)
        captured = [row if r != 60 else None for r, row in enumerate(picture)]
        PanelArchive.build(device, W, H, protected, [captured])
        archive = PanelArchive.open(device)
        self.assertIsNone(archive.read_rows(0, (60,))[0])
        self.assertEqual(archive.align(0, template, 4, 0), ('uncertain', None))

    def test_mismatch(self):
        device = Device()
        picture = rows_from_seed(4)
        protected = (10, 60, 100)
        PanelArchive.build(device, W, H, protected, [picture])
        archive = PanelArchive.open(device)
        # A wholly different template disagrees well past the tolerance.
        wrong = [b'\xff' * STRIDE if row == b'\x00' * STRIDE
                 else b'\x00' * STRIDE for row in picture]
        self.assertEqual(archive.align(0, wrong, 2, 4), ('mismatch', None))

    def test_validation(self):
        device = Device()
        picture = rows_from_seed(5)
        for args in ((7, 1), (1025, 1), (100, 1), (8, 0), (8, 129), (8.0, 1),
                     (8, True)):
            with self.assertRaises(FontError):
                PanelArchive.build(device, args[0], args[1], (0,), [picture])
        for protected in ((), (0, 0), (128,), (1.0,), (0,) * 33):
            with self.assertRaises(FontError):
                PanelArchive.build(device, 8, 8, protected,
                                   [b'' for _ in range(8)])
        archive = PanelArchive.build(device, W, H, (10, 60), [picture])
        with self.assertRaises(FontError):
            archive.read_rows(0, ())
        with self.assertRaises(FontError):
            archive.read_rows(0, (0, 0))
        with self.assertRaises(FontError):
            archive.read_rows(0, (0, 1, 2, 3, 4))
        with self.assertRaises(FontError):
            archive.read_rows(9, (0,))
        with self.assertRaises(FontError):
            archive.align(0, picture, 5, 0)
        with self.assertRaises(FontError):
            archive.align(0, picture, 0, 131073)
        with self.assertRaises(FontError):
            PanelArchive.open(Device())

    def test_open_tolerates_one_directory_replica(self):
        device = Device()
        picture = rows_from_seed(9)
        PanelArchive.build(device, W, H, (10, 60), [picture])
        for page in (0, 1):
            device.faults = {page: 0}
            archive = PanelArchive.open(device)
            self.assertEqual(archive.read_rows(0, (10, 60)),
                             (picture[10], picture[60]))
            device.faults = {page: 1}
            archive = PanelArchive.open(device)
            self.assertEqual(archive.read_rows(0, (10, 60)),
                             (picture[10], picture[60]))

    def test_faulted_page_out_of_order_recovery(self):
        device = Device()
        picture = rows_from_seed(10)
        protected = (3, 40, 77)
        archive = PanelArchive.build(device, W, H, protected, [picture])
        # Fault the page actually holding these calibration rows.
        page = archive._base[0] + archive._position[40] // archive._rows_per_page
        for state in (0, 1):
            device.faults = {page: state}
            cold = PanelArchive.open(device)
            got = cold.read_rows(0, (77, 3, 40))
            self.assertEqual(got, (picture[77], picture[3], picture[40]))
        # An unprotected row on that page may be lost; it is never guessed.
        cold = PanelArchive.open(device)
        others = [r for r in (41, 42, 43) if r not in protected]
        result = cold.read_rows(0, others[:1])
        self.assertIn(result[0], (picture[others[0]], None))

    def test_ambiguous_offsets_are_uncertain(self):
        device = Device()
        # A blank capture against a blank template matches every offset.
        blank = [b'\x00' * STRIDE] * H
        PanelArchive.build(device, W, H, (0, 60), [blank])
        archive = PanelArchive.open(device)
        self.assertEqual(archive.align(0, blank, 2, 0), ('uncertain', None))

    def test_template_shift_edge_is_dark(self):
        device = Device()
        template = rows_from_seed(12)
        picture = shift(template, 2, 3)
        PanelArchive.build(device, W, H, (0, 1, 126, 127), [picture])
        archive = PanelArchive.open(device)
        self.assertEqual(archive.align(0, template, 4, 0), ('aligned', (2, 3)))
        left = shift(template, -4, -4)
        PanelArchive.build(device, W, H, (0, 1, 126, 127), [left])
        archive = PanelArchive.open(device)
        self.assertEqual(archive.align(0, template, 4, 0), ('aligned', (-4, -4)))

    def test_capacity_and_bounds(self):
        device = Device()
        picture = rows_from_seed(6)
        # 32 full 1024x128 captures just fit normal-width rows.
        PanelArchive.build(device, W, H, (0,), [picture] * 32)
        # A narrow, shallow archive holds all 32.
        small = [b'\x00']
        archive = PanelArchive.build(device, 8, 1, (0,), [small] * 32)
        self.assertEqual(archive.read_rows(31, (0,)), (b'\x00',))
        with self.assertRaises(FontError):
            PanelArchive.build(device, 8, 1, (0,), [small] * 33)

    def test_short_read_of_protected_row(self):
        device = Device()
        picture = rows_from_seed(7)
        protected = (0, 50, 127)
        archive = PanelArchive.build(device, W, H, protected, [picture])
        main = archive._base[0] + archive._position[50] // archive._rows_per_page
        dup = archive._base[0] + archive._main_pages + 1 // archive._rows_per_page
        for faulted in (main, dup):
            device.faults = {faulted: 0}
            cold = PanelArchive.open(device)
            self.assertEqual(cold.read_rows(0, (0, 50, 127)),
                             (picture[0], picture[50], picture[127]))
            device.faults = {faulted: 1}
            cold = PanelArchive.open(device)
            self.assertEqual(cold.read_rows(0, (0, 50, 127)),
                             (picture[0], picture[50], picture[127]))

    def test_cold_read_budgets(self):
        device = Device()
        template = rows_from_seed(8)
        picture = shift(template, -1, 4)
        PanelArchive.build(device, W, H, (0, 60, 127), [picture])
        device.reads = 0
        cold = PanelArchive.open(device)
        self.assertLessEqual(device.reads, 2)
        cold.read_rows(0, (0, 127))
        self.assertLessEqual(device.reads, 12)
        device.reads = 0
        again = PanelArchive.open(device)
        self.assertLessEqual(device.reads, 2)
        self.assertEqual(again.align(0, template, 4, 0), ('aligned', (-1, 4)))
        self.assertLessEqual(device.reads, 26)


if __name__ == '__main__':
    unittest.main(verbosity=2)
