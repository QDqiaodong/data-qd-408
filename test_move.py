"""Acceptance tests for background font-volume migration (``prepare_move``)."""

from io import BytesIO
import threading
import unittest

from bdf import FontBank, FontError, Glyph, render
from test_volume import _bdf, _glyphs, Device, INITIAL


def _patch(codes, rows):
    return _bdf([(code, 2, (2, 2, 0, 0), list(rows)) for code in codes])


ROWS_A = (0b11, 0b00)
ROWS_B = (0b01, 0b10)
ROWS_C = (0b00, 0b11)
ROWS_0 = (0b10, 0b01)


class StallingDevice(Device):
    """Blocks the first write to one page until an external event fires."""

    def __init__(self, stall_page):
        super().__init__()
        self._stall_page = stall_page
        self.armed = False
        self.entered = threading.Event()
        self.release = threading.Event()

    def write_page(self, index, data):
        if self.armed and index == self._stall_page and not self.entered.is_set():
            self.entered.set()
            assert self.release.wait(10)
        super().write_page(index, data)


class PoisonDevice(Device):
    """A removed medium: every access fails."""

    def read_page(self, index):
        raise OSError('medium removed')

    def write_page(self, index, data):
        raise OSError('medium removed')


def _source():
    device = Device()
    bank = FontBank.format(device, BytesIO(INITIAL))
    return device, FontBank.open(device)


class MoveAcceptanceTests(unittest.TestCase):
    def test_full_maintenance_scenario_with_full_volume(self):
        source, bank = _source()
        target = StallingDevice(stall_page=2 + 127)   # last glyph page

        view = bank.view()
        before = view.render('ABC', 8, 4, 3)

        # First preparation stalls on the final target glyph page.  Nine source
        # glyphs (already staged) are patched while that write has not returned.
        target.armed = True
        outcome = {}

        def prepare():
            try:
                outcome['move'] = bank.prepare_move(target)
            except Exception as error:  # pragma: no cover - surfaced below
                outcome['error'] = error

        worker = threading.Thread(target=prepare)
        worker.start()
        self.assertTrue(target.entered.wait(10))

        nine = list(range(65, 74))
        bank.update(BytesIO(_patch(nine[:8], ROWS_A)))
        bank.update(BytesIO(_patch(nine[8:], ROWS_A)))
        self.assertNotIn('move', outcome)

        target.release.set()
        worker.join(10)
        self.assertNotIn('error', outcome)
        move = outcome['move']

        # The pinned source view still shows the pixels it opened with.
        self.assertEqual(view.render('ABC', 8, 4, 3), before)

        # The target is only staging: it must not look like a published volume.
        with self.assertRaises(FontError):
            FontBank.open(target)

        source.writes = source.reads = target.writes = target.reads = 0

        # Open views block retirement, and the refusal costs no page I/O.
        self.assertEqual(move.cutover(), 'in-use')
        self.assertEqual((source.reads, source.writes,
                          target.reads, target.writes), (0, 0, 0, 0))

        view.close()
        self.assertEqual(move.cutover(), 'catchup')
        self.assertEqual((source.reads, source.writes,
                          target.reads, target.writes), (0, 0, 0, 0))

        # The source keeps accepting patches after either refusal.
        bank.update(BytesIO(_patch([82], ROWS_B)))
        bank.update(BytesIO(_patch([82], ROWS_0)))

        # refresh() tops the target up: nine stale glyphs, within the N budget.
        move.refresh()
        self.assertLessEqual(target.writes, 128)
        self.assertEqual(target.writes, 9)
        with self.assertRaises(FontError):
            FontBank.open(target)

        # Even when the two volumes hold identical glyphs, an open view still
        # forbids retirement.
        held = bank.view()
        self.assertEqual(move.cutover(), 'in-use')
        held.close()

        # Move the nine away from their prepared values and back (no net diff),
        # then change eight other glyphs: exactly eight differences remain.
        bank.update(BytesIO(_patch(nine[:8], ROWS_B)))
        bank.update(BytesIO(_patch(nine[8:], ROWS_B)))
        bank.update(BytesIO(_patch(nine[:8], ROWS_A)))
        bank.update(BytesIO(_patch(nine[8:], ROWS_A)))
        eight = list(range(74, 82))
        bank.update(BytesIO(_patch(eight, ROWS_C)))

        target.writes = target.reads = source.writes = source.reads = 0
        self.assertEqual(move.cutover(), 'switched')
        # Eight catch-up records plus the two directory pages; no source I/O,
        # and comfortably inside the 20-access cutover budget.
        self.assertEqual(target.writes, 10)
        self.assertEqual((source.reads, source.writes, target.reads),
                         (0, 0, 0))
        self.assertLessEqual(target.reads + target.writes
                             + source.reads + source.writes, 20)

        # A repeated cutover is idempotent and performs no I/O at all.
        target.writes = target.reads = source.writes = source.reads = 0
        self.assertEqual(move.cutover(), 'switched')
        self.assertEqual((source.reads, source.writes,
                          target.reads, target.writes), (0, 0, 0, 0))

        # Pull the source medium: the same bank now lives entirely on target.
        dead_source = PoisonDevice()
        dead_source.pages = source.pages
        fresh = bank.view()
        fresh.render(''.join(chr(c) for c in range(65, 193)), 1024, 8, 4)
        fresh.close()

        source.writes = 0
        bank.update(BytesIO(_patch([90], ROWS_B)))
        self.assertEqual(source.writes, 0)

        # Cold open the target alone and verify every changed and unchanged
        # glyph.
        cold = FontBank.open(target)
        expected = {65 + i: Glyph(2, 2, 0, 0, 2, ROWS_0) for i in range(128)}
        for code in nine:
            expected[code] = Glyph(2, 2, 0, 0, 2, ROWS_A)
        for code in eight:
            expected[code] = Glyph(2, 2, 0, 0, 2, ROWS_C)
        expected[90] = Glyph(2, 2, 0, 0, 2, ROWS_B)
        check = ''.join(chr(c) for c in (nine + eight + [82, 90]))
        cold_view = cold.view()
        self.assertEqual(cold_view.render(check, 200, 6, 3),
                         render(expected, check, 200, 6, 3))
        cold_view.close()

        # Recovery from the two media picks the target after a durable switch.
        position, recovered = FontBank.recover_move(dead_source, target)
        self.assertEqual(position, 'target')
        recovered.update(BytesIO(_patch([91], ROWS_B)))
        rv = recovered.view()
        self.assertEqual(rv.render('Z[', 12, 4, 2),
                         render({90: Glyph(2, 2, 0, 0, 2, ROWS_B),
                                 91: Glyph(2, 2, 0, 0, 2, ROWS_B)},
                                'Z[', 12, 4, 2))
        rv.close()

    def test_refresh_budget_and_idempotence(self):
        _, bank = _source()
        target = Device()
        move = bank.prepare_move(target)
        self.assertLessEqual(target.writes, 128)
        self.assertEqual(target.writes, 128)

        target.writes = 0
        move.refresh()
        self.assertEqual(target.writes, 0)

        bank.update(BytesIO(_patch([65, 66], ROWS_A)))
        move.refresh()
        self.assertEqual(target.writes, 2)
        move.refresh()
        self.assertEqual(target.writes, 2)

    def test_only_one_move_per_source_and_published_target_rejected(self):
        _, bank = _source()
        first = Device()
        move = bank.prepare_move(first)
        with self.assertRaises(FontError):
            bank.prepare_move(Device())

        other_bank_device = Device()
        FontBank.format(other_bank_device, BytesIO(INITIAL))
        with self.assertRaises(FontError):
            bank.prepare_move(other_bank_device)

        # Once the move finishes, the migration slot is released.
        move.refresh()
        self.assertEqual(move.cutover(), 'switched')
        third = Device()
        next_move = bank.prepare_move(third)
        self.assertEqual(next_move.cutover(), 'switched')

    def test_patches_commit_while_a_target_write_is_pending(self):
        _, bank = _source()
        target = StallingDevice(stall_page=2 + 10)
        target.armed = True
        outcome = {}

        def prepare():
            try:
                bank.prepare_move(target)
            except Exception as error:  # pragma: no cover - surfaced below
                outcome['error'] = error

        worker = threading.Thread(target=prepare)
        worker.start()
        self.assertTrue(target.entered.wait(10))
        bank.update(BytesIO(_patch([65, 66, 67], ROWS_A)))
        target.release.set()
        worker.join(10)
        self.assertNotIn('error', outcome)

        view = bank.view()
        self.assertEqual(view.render('ABC', 12, 4, 2),
                         render({c: Glyph(2, 2, 0, 0, 2, ROWS_A)
                                 for c in (65, 66, 67)}, 'ABC', 12, 4, 2))
        view.close()

    def test_torn_prepare_leaves_source_live_and_allows_reprepare(self):
        source, bank = _source()
        target = Device()
        target.fail_at = 40
        target.prefix = 333
        with self.assertRaises(OSError):
            bank.prepare_move(target)
        target.fail_at = None

        # The source committed generation is intact and still patchable.
        bank.update(BytesIO(_patch([65], ROWS_A)))
        view = bank.view()
        self.assertEqual(view.render('A', 6, 4, 2),
                         render({65: Glyph(2, 2, 0, 0, 2, ROWS_A)},
                                'A', 6, 4, 2))
        view.close()

        position, recovered = FontBank.recover_move(source, target)
        self.assertEqual(position, 'source')
        move = recovered.prepare_move(target)
        move.refresh()
        self.assertEqual(move.cutover(), 'switched')

    def test_torn_switch_directory_recovers_to_source_and_retries(self):
        source, bank = _source()
        target = Device()

        # Confirmed patches that must survive the failed switch.
        bank.update(BytesIO(_patch(list(range(65, 73)), ROWS_A)))
        move = bank.prepare_move(target)
        self.assertEqual(target.writes, 128)
        move.refresh()
        self.assertEqual(target.writes, 128)

        # Make the publishing directory write land as a short torn page.
        target.writes = 0
        target.fail_at = 1
        target.prefix = 127
        with self.assertRaises(OSError):
            move.cutover()
        target.fail_at = None

        position, recovered = FontBank.recover_move(source, target)
        self.assertEqual(position, 'source')
        view = recovered.view()
        check = ''.join(chr(c) for c in range(65, 73))
        self.assertEqual(view.render(check, 40, 4, 2),
                         render({c: Glyph(2, 2, 0, 0, 2, ROWS_A)
                                 for c in range(65, 73)},
                                check, 40, 4, 2))
        view.close()

        # The same target can be prepared again and the retry switches.
        move = recovered.prepare_move(target)
        move.refresh()
        target.writes = target.reads = source.writes = source.reads = 0
        self.assertEqual(move.cutover(), 'switched')
        self.assertLessEqual(target.reads + target.writes
                             + source.reads + source.writes, 20)

        position, switched = FontBank.recover_move(source, target)
        self.assertEqual(position, 'target')
        switched.update(BytesIO(_patch([80], ROWS_C)))
        view = switched.view()
        self.assertEqual(view.render('P', 6, 4, 2),
                         render({80: Glyph(2, 2, 0, 0, 2, ROWS_C)},
                                'P', 6, 4, 2))
        view.close()

    def test_concurrent_refresh_and_patches_never_lose_a_patch(self):
        _, bank = _source()
        target = Device()
        move = bank.prepare_move(target)
        stop = threading.Event()
        errors = []

        def patcher():
            i = 0
            while not stop.is_set():
                code = 65 + (i % 128)
                rows = ROWS_A if i % 2 else ROWS_0
                try:
                    bank.update(BytesIO(_patch([code], rows)))
                except Exception as error:  # pragma: no cover - surfaced below
                    errors.append(error)
                i += 1

        def refresher():
            for _ in range(60):
                try:
                    move.refresh()
                except Exception as error:  # pragma: no cover - surfaced below
                    errors.append(error)

        workers = [threading.Thread(target=patcher) for _ in range(3)]
        for worker in workers:
            worker.start()
        refresher = threading.Thread(target=refresher)
        refresher.start()
        refresher.join(15)
        stop.set()
        for worker in workers:
            worker.join(10)
        self.assertEqual(errors, [])

        move.refresh()
        held = bank.view()
        self.assertEqual(move.cutover(), 'in-use')
        held.close()
        self.assertEqual(move.cutover(), 'switched')

        cold = FontBank.open(target)
        cv = cold.view()
        live = bank.view()
        for code in range(65, 193):
            self.assertEqual(cv.render(chr(code), 6, 4, 2),
                             live.render(chr(code), 6, 4, 2))
        cv.close()
        live.close()

    def test_small_volume_cutover_budget(self):
        device = Device()
        small = _bdf(_glyphs(3))
        bank = FontBank.format(device, BytesIO(small))
        target = Device()
        move = bank.prepare_move(target)
        bank.update(BytesIO(_patch([65, 66, 67], ROWS_A)))
        move.refresh()
        target.writes = target.reads = device.writes = device.reads = 0
        self.assertEqual(move.cutover(), 'switched')
        self.assertLessEqual(target.reads + target.writes
                             + device.reads + device.writes, 20)
        reopened = FontBank.open(target)
        view = reopened.view()
        self.assertEqual(view.render('ABC', 12, 4, 2),
                         render({c: Glyph(2, 2, 0, 0, 2, ROWS_A)
                                 for c in (65, 66, 67)}, 'ABC', 12, 4, 2))
        view.close()


if __name__ == '__main__':
    unittest.main()
