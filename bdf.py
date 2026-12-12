"""Read BDF monochrome glyphs and place them on a bounded baseline grid."""

from dataclasses import dataclass
import re
import struct
import threading
import zlib


class FontError(ValueError):
    pass


@dataclass(frozen=True)
class Glyph:
    width: int
    height: int
    x: int
    y: int
    advance: int
    rows: tuple[int, ...]


def records(stream):
    for _ in range(150000):
        raw = stream.readline(1025)
        if not raw:
            return
        if len(raw) > 1024:
            raise FontError('line exceeds limit')
        try:
            line = raw.decode('ascii').strip()
        except UnicodeError as error:
            raise FontError('expected ASCII BDF source') from error
        key, _, rest = line.partition(' ')
        if key:
            yield key, rest.strip()
    raise FontError('font exceeds line budget')


def integers(text, count):
    tokens = text.split()
    if len(tokens) != count or any(not re.fullmatch(r'-?[0-9]{1,7}', x) for x in tokens):
        raise FontError('invalid numeric field')
    return tuple(map(int, tokens))


def next_record(source):
    try:
        return next(source)
    except StopIteration as error:
        raise FontError('unexpected end of font') from error


def glyph(source):
    fields = {}
    for key, rest in source:
        if key == 'BITMAP':
            break
        if key in ('ENCODING', 'BBX', 'DWIDTH'):
            if key in fields:
                raise FontError('repeated glyph metric')
            fields[key] = rest
        elif key not in ('COMMENT', 'SWIDTH'):
            raise FontError('unsupported glyph field')
    else:
        raise FontError('missing BITMAP')
    if set(fields) != {'ENCODING', 'BBX', 'DWIDTH'}:
        raise FontError('missing glyph metric')
    (code,) = integers(fields['ENCODING'], 1)
    w, h, x, y = integers(fields['BBX'], 4)
    advance, vertical = integers(fields['DWIDTH'], 2)
    if not (0 <= code <= 0x10FFFF and 1 <= w <= 64 and 1 <= h <= 64
            and -64 <= x <= 64 and -64 <= y <= 64 and 0 <= advance <= 128 and vertical == 0):
        raise FontError('glyph metrics outside supported profile')
    digits = ((w + 7) // 8) * 2
    padding = 4 * digits - w
    bitmap = []
    for _ in range(h):
        row, suffix = next_record(source)
        if suffix or not re.fullmatch(r'[0-9A-Fa-f]{%d}' % digits, row):
            raise FontError('invalid bitmap row width')
        bits = int(row, 16)
        if bits & ((1 << padding) - 1):
            raise FontError('nonzero bitmap padding')
        bitmap.append(bits >> padding)
    if next_record(source) != ('ENDCHAR', ''):
        raise FontError('expected ENDCHAR')
    return code, Glyph(w, h, x, y, advance, tuple(bitmap))


def _parse_font(source, wanted=None):
    """Apply the public BDF rules, retaining only codes in ``wanted``."""
    if next_record(source) != ('STARTFONT', '2.1'):
        raise FontError('expected BDF version 2.1')
    for key, rest in source:
        if key == 'CHARS':
            count, = integers(rest, 1)
            break
        if key in ('STARTCHAR', 'ENDFONT'):
            raise FontError('missing CHARS')
    else:
        raise FontError('missing CHARS')
    if not 0 <= count <= 2048:
        raise FontError('glyph count exceeds limit')
    result = {}
    seen = set()
    for _ in range(count):
        key, name = next_record(source)
        if key != 'STARTCHAR' or not name:
            raise FontError('expected STARTCHAR')
        code, entry = glyph(source)
        if code in seen:
            raise FontError('duplicate character encoding')
        seen.add(code)
        if wanted is None or code in wanted:
            result[code] = entry
    if next_record(source) != ('ENDFONT', '') or next(source, None) is not None:
        raise FontError('invalid end of font')
    return result


def load(stream):
    return _parse_font(records(stream))


def render(font, text, width, height, baseline):
    if (any(type(v) is not int for v in (width, height, baseline)) or not 1 <= width <= 1024
            or not 1 <= height <= 128 or not 0 <= baseline < height or len(text) > 256):
        raise FontError('invalid panel dimensions or text size')
    canvas = [bytearray(b'.' * width) for _ in range(height)]
    pen = 0
    for char in text:
        if ord(char) not in font:
            raise FontError(f'missing glyph for U+{ord(char):04X}')
        g = font[ord(char)]
        for r, bits in enumerate(g.rows):
            row = baseline - (g.y + g.height - 1 - r)
            if 0 <= row < height:
                for column in range(g.width):
                    x = pen + g.x + column
                    if 0 <= x < width and bits & (1 << (g.width - 1 - column)):
                        canvas[row][x] = ord('#')
        pen += g.advance
    return tuple(line.decode('ascii') for line in canvas)


_BUNDLE_MAGIC = b'BDP1'
_MEMBER_LIMIT = 16
_BODY_LIMIT = 16 * 1024 * 1024
_TOTAL_LIMIT = 64 * 1024 * 1024


class _BundleError(FontError):
    def __init__(self):
        super().__init__('bundle')


def _read_amount(stream, size):
    """Read one nonempty chunk of at most ``size`` bytes, strictly typed."""
    chunk = stream.read(size)
    if not isinstance(chunk, (bytes, bytearray)) or len(chunk) > size:
        raise _BundleError()
    return bytes(chunk)


class _Body:
    """A fixed-length member region exposed as a byte line source."""

    def __init__(self, stream, size):
        self._stream = stream
        self._left = size
        self._buffer = bytearray()

    def readline(self, limit=1024):
        while True:
            newline = self._buffer.find(b'\n')
            if newline >= 0:
                stop = min(newline + 1, limit)
                chunk = bytes(self._buffer[:stop])
                del self._buffer[:stop]
                return chunk
            if len(self._buffer) >= limit:
                chunk = bytes(self._buffer[:limit])
                del self._buffer[:limit]
                return chunk
            if self._left == 0:
                chunk = bytes(self._buffer)
                self._buffer.clear()
                return chunk
            want = limit - len(self._buffer)
            if want > self._left:
                want = self._left
            piece = _read_amount(self._stream, want)
            if not piece:
                raise _BundleError()
            self._buffer += piece
            self._left -= len(piece)

    def drain(self):
        """Consume any unread remainder so parsing stops exactly at the end."""
        self._buffer.clear()
        while self._left:
            piece = _read_amount(self._stream, min(self._left, 65536))
            if not piece:
                raise _BundleError()
            self._left -= len(piece)


def _read_header(stream):
    """Read a 4-byte little-endian length; ``None`` at a clean boundary EOF."""
    head = bytearray()
    while len(head) < 4:
        chunk = _read_amount(stream, 4 - len(head))
        if not chunk:
            if not head:
                return None
            raise _BundleError()
        head += chunk
    return int.from_bytes(head, 'little')


def _ink_bounds(g, baseline, height):
    """Ink presence and clipping for ``g``: (ink, left, right, fits_rows)."""
    top = baseline - g.y - g.height + 1
    ink = False
    low_row = high_row = low_col = high_col = 0
    for r, bits in enumerate(g.rows):
        if not bits:
            continue
        left = g.width - bits.bit_length()
        right = g.width - (bits & -bits).bit_length()
        if not ink:
            ink = True
            low_row = high_row = r
            low_col, high_col = left, right
        else:
            if r > high_row:
                high_row = r
            if left < low_col:
                low_col = left
            if right > high_col:
                high_col = right
    if not ink:
        return False, 0, 0, True
    fits = 0 <= top + low_row and top + high_row < height
    return True, g.x + low_col, g.x + high_col, fits


def _glyph_options(fonts, codes, baseline, height):
    per_code = {}
    for code in codes:
        options = []
        for number, font in fonts:
            g = font.get(code)
            if g is None:
                continue
            ink, left, right, fits = _ink_bounds(g, baseline, height)
            options.append((number, g.advance, ink, left, right, fits))
        per_code[code] = options
    return per_code


def _prune(states):
    """Keep only Pareto-optimal states for each pen.

    A state with a no-farther-right last ink column and a no-larger packed
    prefix (cost, then lexicographic tuple) can never be beaten by one with
    both larger.  Inked-column spacing for the rest of the text is identical
    otherwise, so the dominated state is discarded.
    """
    kept = {}
    pen = -1
    best = None
    for key in sorted(states):
        value = states[key]
        current_pen = key >> 11
        if current_pen != pen:
            pen, best = current_pen, None
        if best is not None and best <= value:
            continue
        kept[key] = value
        if best is None or value < best:
            best = value
    return kept


def _choose(per_code, codes, width):
    """Total-minimal then lexicographically-minimal legal member choice."""
    lists = [per_code[code] for code in codes]
    count = len(lists)
    legal = [[option for option in options if not option[2] or option[5]]
             for options in lists]

    # Positions with no ink option at all are free: any blank glyph keeps the
    # pen advancing but constrains nothing, so the cheapest member is optimal.
    # Only the cost/lex contribution of the inked prefix can affect layout.
    last_ink = -1
    for i in range(count - 1, -1, -1):
        if any(o[2] for o in legal[i]):
            last_ink = i
            break

    suffix = []
    for i in range(last_ink + 1, count):
        blank = [o[0] for o in legal[i] if not o[2]]
        if not blank:
            raise FontError('layout')
        suffix.append(min(blank))
    suffix = tuple(suffix)

    # A state is (pen, last-ink-right) mapped to one int: the summed member
    # ids above 5 bits per position and the choice tuple below, earliest
    # choice most significant.  Member ids are 1..16, so five bits suffice,
    # and integer order is exactly (total cost, lexicographic tuple) order.
    bits = 5 * (last_ink + 1)
    frontier = {0: 0}  # pen 0, no previous ink -> key 0
    for i in range(last_ink + 1):
        step = (1 << bits) + (1 << (5 * (last_ink - i)))
        following = {}
        for key, value in frontier.items():
            pen = key >> 11
            previous = (key & 2047) - 1
            for number, advance, ink, left_off, right_off, _ in legal[i]:
                if ink:
                    left = pen + left_off
                    right = pen + right_off
                    if left < 0 or right >= width:
                        continue
                    if previous >= 0 and left < previous + 2:
                        continue
                    next_previous = right
                else:
                    next_previous = previous
                next_pen = pen + advance
                new_key = (next_pen << 11) + next_previous + 1
                new_value = value + number * step
                current = following.get(new_key)
                if current is None or new_value < current:
                    following[new_key] = new_value
        if not following:
            raise FontError('layout')
        frontier = _prune(following)
    value = min(frontier.values())
    prefix = tuple((value >> (5 * (last_ink - i))) & 0x1F
                   for i in range(last_ink + 1))
    return prefix + suffix


def _frame(fonts_by_number, choices, codes, width, height, baseline):
    canvas = [bytearray(b'.' * width) for _ in range(height)]
    pen = 0
    for code, number in zip(codes, choices):
        g = fonts_by_number[number][code]
        for r, bits in enumerate(g.rows):
            row = baseline - (g.y + g.height - 1 - r)
            if not 0 <= row < height:
                continue
            base = pen + g.x
            for column in range(g.width):
                if bits & (1 << (g.width - 1 - column)):
                    x = base + column
                    if 0 <= x < width:
                        canvas[row][x] = ord('#')
        pen += g.advance
    return tuple(line.decode('ascii') for line in canvas)


def render_bundle(stream, text, width, height, baseline):
    if (any(type(v) is not int for v in (width, height, baseline))
            or not 1 <= width <= 1024 or not 1 <= height <= 128
            or not 0 <= baseline < height
            or not isinstance(text, str) or not 1 <= len(text) <= 256):
        raise FontError('layout')

    head = bytearray()
    while len(head) < 4:
        chunk = _read_amount(stream, 4 - len(head))
        if not chunk:
            raise _BundleError()
        head += chunk
    if bytes(head) != _BUNDLE_MAGIC:
        raise _BundleError()

    codes = tuple(ord(char) for char in text)
    wanted = set(codes)
    fonts = []
    rejected = []
    index = 0
    total = 0
    while True:
        size = _read_header(stream)
        if size is None:
            break
        if not 1 <= size <= _BODY_LIMIT:
            raise _BundleError()
        index += 1
        if index > _MEMBER_LIMIT:
            raise _BundleError()
        total += size
        if total > _TOTAL_LIMIT:
            raise _BundleError()
        body = _Body(stream, size)
        try:
            entry = _parse_font(records(body), wanted)
        except _BundleError:
            raise
        except FontError:
            rejected.append(index)
        else:
            fonts.append((index, entry))
        finally:
            body.drain()

    if index == 0:
        raise _BundleError()

    options = _glyph_options(fonts, wanted, baseline, height)
    choices = _choose(options, codes, width)
    by_number = dict(fonts)
    return (_frame(by_number, choices, codes, width, height, baseline),
            choices, tuple(rejected))


# Incremental font volume ---------------------------------------------------
#
# Page 0 and page 1 are checksummed directory slots; pages 2..143 are record
# slots holding at most one glyph each.  A directory maps each encoding to its
# record page.  An update copies the replaced glyphs into pages that no
# directory or live view needs, then commits a complete new directory into the
# slot that is not live.  A torn commit cannot pass its checksum, so reopening
# observes either the entire old directory or the entire new one.  Record pages
# referenced by a live view are never reused, so a view keeps its generation.

_PAGE_SIZE = 1024
_PAGE_COUNT = 144
_SLOT_FIRST = 2
_SLOT_COUNT = _PAGE_COUNT - _SLOT_FIRST
_BODY_SIZE = _PAGE_SIZE - 4
_DIRECTORY_MAGIC = b'BDFV'
_RECORD_MAGIC = b'BDFG'
_VOLUME_CAPACITY = 128
_PATCH_LIMIT = 8
_MAX_VIEWS = 2
_RECORD_HEADER = struct.Struct('>4sIBBbbBBH')
_DIRECTORY_HEADER = struct.Struct('>4sIH')
_DIRECTORY_ENTRY = struct.Struct('>IH')


class _VolumeError(FontError):
    """A damaged or inconsistent page; callers only ever see ``FontError``."""


def _checksum(data):
    return zlib.crc32(data) & 0xFFFFFFFF


def _seal(body):
    if len(body) > _BODY_SIZE:
        raise FontError('font volume page overflow')
    padded = bytes(body) + bytes(_BODY_SIZE - len(body))
    return padded + struct.pack('<I', _checksum(padded))


def _unseal(page, label):
    if not isinstance(page, (bytes, bytearray)) or len(page) != _PAGE_SIZE:
        raise _VolumeError('invalid %s page' % label)
    body = bytes(page[:_BODY_SIZE])
    if struct.unpack('<I', page[_BODY_SIZE:])[0] != _checksum(body):
        raise _VolumeError('invalid %s checksum' % label)
    return body


def _pack_record(code, entry):
    rows = b''.join(struct.pack('>Q', bits) for bits in entry.rows)
    body = _RECORD_HEADER.pack(_RECORD_MAGIC, code, entry.width, entry.height,
                               entry.x, entry.y, entry.advance, 0, len(rows))
    return _seal(body + rows)


def _unpack_record(page):
    body = _unseal(page, 'record')
    magic, code, width, height, x, y, advance, flags, length = (
        _RECORD_HEADER.unpack_from(body))
    if magic != _RECORD_MAGIC or flags != 0:
        raise _VolumeError('invalid record header')
    if not (0 <= code <= 0x10FFFF and 1 <= width <= 64 and 1 <= height <= 64
            and -64 <= x <= 64 and -64 <= y <= 64 and 0 <= advance <= 128
            and length == 8 * height
            and _RECORD_HEADER.size + length <= _BODY_SIZE):
        raise _VolumeError('invalid record metrics')
    offset = _RECORD_HEADER.size
    rows = tuple(struct.unpack('>Q', body[offset + 8 * r:offset + 8 * r + 8])[0]
                 for r in range(height))
    return code, Glyph(width, height, x, y, advance, rows)


def _pack_directory(generation, entries):
    body = _DIRECTORY_HEADER.pack(_DIRECTORY_MAGIC, generation, len(entries))
    for code, page in sorted(entries.items()):
        body += _DIRECTORY_ENTRY.pack(code, page)
    return _seal(body)


def _unpack_directory(page):
    body = _unseal(page, 'directory')
    magic, generation, count = _DIRECTORY_HEADER.unpack_from(body)
    if magic != _DIRECTORY_MAGIC or count > _VOLUME_CAPACITY:
        raise _VolumeError('invalid directory header')
    if _DIRECTORY_HEADER.size + _DIRECTORY_ENTRY.size * count > _BODY_SIZE:
        raise _VolumeError('invalid directory size')
    entries = {}
    seen = set()
    at = _DIRECTORY_HEADER.size
    for _ in range(count):
        code, page = _DIRECTORY_ENTRY.unpack_from(body, at)
        at += _DIRECTORY_ENTRY.size
        if code in entries or not _SLOT_FIRST <= page < _PAGE_COUNT or page in seen:
            raise _VolumeError('invalid directory entry')
        entries[code] = page
        seen.add(page)
    return generation, entries


class FontBank:
    """A persistent glyph volume that can absorb small BDF patches.

    ``format`` creates a volume from an initial BDF body; ``open`` recovers the
    newest committed generation from the device.  ``update`` replaces the
    encodings named by a small BDF body and commits them durably.
    """

    def __init__(self, device, generation, active_slot, entries, glyphs=None):
        self._device = device
        self._generation = generation
        self._active_slot = active_slot
        self._entries = entries
        # In-memory copy of the currently committed glyphs.  A migration
        # snapshots this under ``_lock`` and then writes the target without
        # holding the lock, so a source update can still commit while a target
        # page write is in flight and the pages it freed cannot be read back
        # out from under the migration.
        self._glyphs = dict(glyphs) if glyphs is not None else {}
        self._lock = threading.RLock()
        self._update_lock = threading.Lock()
        self._views = set()
        # Only one background move per source volume at a time.
        self._active_move = None
        # Set once a move has durably redirected this bank to its target.
        self._switched = False

    # -- construction -----------------------------------------------------

    @classmethod
    def format(cls, device, stream):
        font = _parse_font(records(stream))
        if not 1 <= len(font) <= _VOLUME_CAPACITY:
            raise FontError('invalid initial font size')
        if len(font) > _SLOT_COUNT:
            raise FontError('font volume is full')
        pages = [_pack_record(code, font[code]) for code in sorted(font)]
        entries = {code: _SLOT_FIRST + index
                   for index, code in enumerate(sorted(font))}
        directory = _pack_directory(1, entries)
        empty = _pack_directory(0, {})
        for index, page in enumerate(pages):
            device.write_page(_SLOT_FIRST + index, page)
        device.write_page(0, directory)
        # Scrub any stale directory in the other slot so a reused device cannot
        # resurrect an older generation.
        device.write_page(1, empty)
        return cls(device, 1, 0, entries, font)

    @classmethod
    def open(cls, device):
        best = None
        for slot in (0, 1):
            try:
                generation, entries = _unpack_directory(device.read_page(slot))
            except _VolumeError:
                continue
            if best is None or generation > best[0]:
                best = (generation, slot, entries)
        if best is None:
            raise FontError('no valid font volume')
        generation, slot, entries = best
        return cls(device, generation, slot, entries)

    # -- updates ----------------------------------------------------------

    def update(self, stream):
        """Replace the encodings in ``stream``; commit before returning."""
        patch = _parse_font(records(stream))
        if not 1 <= len(patch) <= _PATCH_LIMIT:
            raise FontError('invalid patch size')
        with self._update_lock:
            self._commit(patch)

    def _commit(self, patch):
        with self._lock:
            current = dict(self._entries)
            generation = self._generation
            active = self._active_slot
            for code in patch:
                if code not in current:
                    raise FontError('patch references an absent encoding')
        free = self._free_pages(current)
        if len(free) < len(patch):
            # A long-lived view may pin generations whose pages are no longer
            # referenced by the live directory.  Copy its glyphs into memory so
            # those pages become reusable; pixel output is unchanged.
            for view in list(self._views):
                view._materialize()
            free = self._free_pages(current)
            if len(free) < len(patch):
                raise FontError('font volume is full')

        # Every write below is a fresh page, so an interruption here leaves the
        # live directory untouched and the previous generation fully readable.
        placements = {}
        for code, page in zip(sorted(patch), free):
            self._device.write_page(page, _pack_record(code, patch[code]))
            placements[code] = page

        updated = dict(current)
        updated.update(placements)
        new_generation = generation + 1
        target = 1 - active
        self._device.write_page(target, _pack_directory(new_generation, updated))

        with self._lock:
            self._entries = updated
            self._generation = new_generation
            self._active_slot = target
            self._glyphs.update(patch)

    def _free_pages(self, current):
        with self._lock:
            reserved = set(current.values())
            for view in self._views:
                reserved.update(view._pages)
        return [page for page in range(_SLOT_FIRST, _PAGE_COUNT)
                if page not in reserved]

    # -- reading ----------------------------------------------------------

    def view(self):
        """Pin the currently committed generation and return a reader."""
        with self._lock:
            if len(self._views) >= _MAX_VIEWS:
                raise FontError('too many open views')
            view = _VolumeView(self, dict(self._entries))
            self._views.add(view)
            return view

    def _release(self, view):
        with self._lock:
            self._views.discard(view)

    # -- medium migration -------------------------------------------------

    def _snapshot_glyphs(self):
        """Return every committed glyph, loading lazily-cached ones once.

        The fills happen under ``_lock``; every page read is on a page that the
        live directory currently references, so it cannot be reused underneath
        the read.  The returned map is independent of later updates.
        """
        with self._lock:
            missing = [code for code in self._entries if code not in self._glyphs]
            for code in missing:
                page = self._entries[code]
                found_code, entry = _unpack_record(self._device.read_page(page))
                if found_code != code:
                    raise _VolumeError('record does not match its directory')
                self._glyphs[code] = entry
            return dict(self._glyphs)

    def prepare_move(self, target):
        """Prepare ``target`` in the background; return a migration handle."""
        move = _VolumeMove(self, target)
        with self._lock:
            if self._active_move is not None:
                raise FontError('a volume migration is already in progress')
            # Reserve the single migration slot before touching the target so
            # concurrent preparation attempts cannot both register.
            self._active_move = move
        try:
            # A target carrying a durably published volume is never a migration
            # destination: cold ``open`` must keep treating it as published, and
            # a brand new target (or one holding only torn staging pages) has no
            # valid directory.  At most two reads, and none on the source.
            published = False
            for slot in (0, 1):
                try:
                    _unpack_directory(target.read_page(slot))
                except _VolumeError:
                    continue
                published = True
                break
            if published:
                raise FontError('target medium already holds a font volume')
            move.refresh()
        except BaseException:
            self._clear_move(move)
            raise
        return move

    def _clear_move(self, move):
        with self._lock:
            if self._active_move is move:
                self._active_move = None

    @classmethod
    def recover_move(cls, source, target):
        """Reconstruct where a volume lives after a process loss.

        The decision uses only the two media: the target is authoritative once
        it holds a durably published directory; otherwise the source remains
        the live volume and the target may be prepared again.
        """
        published = False
        for slot in (0, 1):
            try:
                _unpack_directory(target.read_page(slot))
            except _VolumeError:
                continue
            published = True
            break
        if published:
            return 'target', cls.open(target)
        return 'source', cls.open(source)


class _VolumeMove:
    """Background copy of one committed volume onto a second 144-page device.

    Preparation only ever writes record pages on the target: no directory is
    published until ``cutover``, so the target never looks like a finished
    volume to :meth:`FontBank.open`.  Each preparation call writes no more
    target pages than the source has glyphs.  Migration calls serialize on
    ``_op_lock``; the lock is not held while target pages are written, so
    source patches and reads stay concurrent with preparation.
    """

    def __init__(self, bank, target):
        self._bank = bank
        self._target = target
        self._codes = sorted(bank._entries)
        self._op_lock = threading.Lock()
        self._switched = False
        self._prepared = {}

    def _target_page(self, rank):
        # Stable per-code placement: a re-preparation overwrites the same page
        # in place instead of allocating fresh target pages.
        return _SLOT_FIRST + rank

    def refresh(self):
        """Top the target up with every glyph the source can confirm now."""
        if self._switched:
            raise FontError('volume migration has already switched media')
        with self._op_lock:
            font = self._bank._snapshot_glyphs()
            writes = 0
            budget = len(self._codes)
            for rank, code in enumerate(self._codes):
                entry = font[code]
                if self._prepared.get(code) == entry:
                    continue
                if writes >= budget:
                    break
                self._target.write_page(self._target_page(rank),
                                        _pack_record(code, entry))
                writes += 1
                self._prepared[code] = entry

    def cutover(self):
        """Retire the source medium once the target is current and unused."""
        if self._switched:
            return 'switched'
        bank = self._bank
        with self._op_lock:
            # Exclusive of source patches: a patch either fully commits before
            # the switch is examined or runs entirely against the target after
            # it.  ``_lock`` then makes the in-use check and the publishing
            # writes atomic against new views, and serializes with refresh's
            # snapshot.  Total cutover I/O is target writes only, never reads.
            with bank._update_lock, bank._lock:
                if bank._views:
                    return 'in-use'
                font = bank._snapshot_glyphs()
                differing = 0
                for code in self._codes:
                    if self._prepared.get(code) != font[code]:
                        differing += 1
                if differing > 8:
                    return 'catchup'

                entries = {}
                for rank, code in enumerate(self._codes):
                    entries[code] = self._target_page(rank)
                    if self._prepared.get(code) != font[code]:
                        self._target.write_page(
                            self._target_page(rank),
                            _pack_record(code, font[code]))
                # Publishing the directory is the one durable point of switch:
                # a torn page fails its checksum, so recovery keeps the source
                # until this write succeeds as a whole page.
                self._target.write_page(
                    0, _pack_directory(bank._generation, entries))
                self._target.write_page(
                    1, _pack_directory(0, {}))

                bank._device = self._target
                bank._entries = entries
                bank._active_slot = 0
                bank._glyphs = dict(font)
                bank._switched = True
                bank._active_move = None
                self._switched = True
                return 'switched'


class _VolumeView:
    """A lazily-read, pinned snapshot of one committed generation."""

    def __init__(self, bank, entries):
        self._bank = bank
        self._device = bank._device
        self._entries = entries
        self._pages = frozenset(entries.values())
        self._glyphs = {}
        self._closed = False
        self._lock = threading.Lock()

    def render(self, text, width, height, baseline):
        if self._closed:
            raise FontError('view is closed')
        if (any(type(v) is not int for v in (width, height, baseline))
                or not 1 <= width <= 1024 or not 1 <= height <= 128
                or not 0 <= baseline < height
                or not isinstance(text, str) or len(text) > 256):
            raise FontError('invalid panel dimensions or text size')
        with self._lock:
            if self._closed:
                raise FontError('view is closed')
            glyphs = {}
            for char in text:
                code = ord(char)
                entry = self._glyphs.get(code)
                if entry is None:
                    page = self._entries.get(code)
                    if page is None:
                        raise FontError(f'missing glyph for U+{code:04X}')
                    found_code, entry = _unpack_record(self._device.read_page(page))
                    if found_code != code:
                        raise _VolumeError('record does not match its directory')
                    self._glyphs[code] = entry
                glyphs[code] = entry
        return render(glyphs, text, width, height, baseline)

    def _materialize(self):
        """Load every pinned glyph so its device pages can be reused."""
        with self._lock:
            for code, page in self._entries.items():
                if code not in self._glyphs:
                    found_code, entry = _unpack_record(self._device.read_page(page))
                    if found_code != code:
                        raise _VolumeError('record does not match its directory')
                    self._glyphs[code] = entry
            self._pages = frozenset()

    def close(self):
        if not self._closed:
            self._closed = True
            self._bank._release(self)


# Continuous PFR1 panel receiver --------------------------------------------
#
# A PFR1 frame is a 16-byte header (magic ``PFR1`` plus three little-endian
# u32: body length, frame id, base frame id), the run-length body, and a
# little-endian CRC-32 over header and body.  Each body byte is one segment:
# bit 7 is the pixel value and bits 0..6 encode length minus one (1..128).
# Segments stay inside one row and together fill the whole panel.
#
# The receiver keeps the packed image currently committed to the display and
# the packed images of the two most recently *accepted* frames.  A frame is
# accepted as soon as it is fully and legally received, whether or not the
# refresh is unchanged, deferred by the row quota or reported busy: later
# differential frames may therefore reference it even when it never reached the
# device.  Bodies are decoded streaming so no body-sized buffer is retained.

_PANEL_MAGIC = b'PFR1'
_PANEL_HEADER = struct.Struct('<4sIII')
_PANEL_CRC = struct.Struct('<I')
_PANEL_BODY_MIN = 1
_PANEL_BODY_MAX = 131072
_PANEL_WIDTH_MIN = 8
_PANEL_WIDTH_MAX = 1024
_PANEL_HEIGHT_MIN = 1
_PANEL_HEIGHT_MAX = 128
_PANEL_READ_CHUNK = 2048


class PanelReceiver:
    """Receive consecutive ``PFR1`` frames and drive an exclusive display.

    ``width`` is a multiple of 8 in 8..1024, ``height`` in 1..128.  The
    display starts fully off and is owned exclusively by this receiver.
    """

    def __init__(self, width, height, display):
        if (type(width) is not int or type(height) is not int
                or not _PANEL_WIDTH_MIN <= width <= _PANEL_WIDTH_MAX
                or width % 8 != 0
                or not _PANEL_HEIGHT_MIN <= height <= _PANEL_HEIGHT_MAX):
            raise FontError('invalid panel dimensions')
        self._width = width
        self._height = height
        self._stride = width // 8
        self._frame_bytes = height * self._stride
        self._display = display
        # Packed rows use the MSB of each byte as the leftmost pixel.
        # ``_vis`` mirrors the last successfully committed device image;
        # ``_ring`` is the ordered (frame_id, grid) list of the at most two
        # most recently accepted frames, oldest first; ``_work`` is the scratch
        # grid used while decoding the current frame and is never one of the
        # retained grids.
        self._vis = bytearray(self._frame_bytes)
        self._work = bytearray(self._frame_bytes)
        self._ring = []
        self._last_id = 0

    @staticmethod
    def _read_exact(stream, size):
        """Read exactly ``size`` bytes through possibly short ``read(n)``."""
        data = bytearray()
        while len(data) < size:
            chunk = stream.read(size - len(data))
            if not chunk:
                raise FontError('frame')
            data.extend(chunk)
        return bytes(data)

    def _decode_body(self, stream, body_len, crc, work):
        """Stream one body, update ``crc`` and decode segments into ``work``.

        Returns ``(crc, malformed, row, col)``.  All body bytes are consumed
        even after a segment error so the stream stays at the next frame.
        """
        width = self._width
        height = self._height
        stride = self._stride
        row = 0
        col = 0
        malformed = False
        remaining = body_len
        while remaining > 0:
            piece = stream.read(min(_PANEL_READ_CHUNK, remaining))
            if not piece:
                raise FontError('frame')
            crc = zlib.crc32(piece, crc)
            for descriptor in piece:
                length = (descriptor & 0x7F) + 1
                value = descriptor >> 7
                if row >= height or col + length > width:
                    # A segment crosses a row boundary or runs past the panel.
                    malformed = True
                    continue
                offset = row * stride
                end = col + length
                # Fill the run as contiguous bit masks over the packed bytes;
                # bit 7 of each byte is the leftmost pixel of that byte.
                first_byte = col >> 3
                last_byte = (end - 1) >> 3
                for byte_index in range(first_byte, last_byte + 1):
                    first_col = max(col, byte_index << 3)
                    last_col = min(end, (byte_index << 3) + 8) - 1
                    high_bit = 7 - (first_col & 7)
                    low_bit = 7 - (last_col & 7)
                    mask = (((1 << (high_bit + 1)) - 1)
                            & ~((1 << low_bit) - 1))
                    target = offset + byte_index
                    if value:
                        work[target] |= mask
                    else:
                        work[target] &= ~mask
                col = end
                if col == width:
                    row += 1
                    col = 0
            remaining -= len(piece)
        return crc & 0xFFFFFFFF, malformed, row, col

    def _refresh(self, frame_id, work, changed):
        """Stage exactly the changed rows and commit.

        A ``BlockingIOError`` from any device call is reported as ``busy``;
        after a successful ``begin`` the transaction is always undone with
        ``abort`` on an unsuccessful exit.
        """
        display = self._display
        stride = self._stride
        try:
            display.begin(frame_id)
        except BlockingIOError:
            # A failed begin leaves no transaction behind.
            return 'busy'
        try:
            for row in changed:
                offset = row * stride
                packed = bytes(work[offset:offset + stride])
                display.stage(row, packed)
            display.commit()
        except BlockingIOError:
            display.abort()
            return 'busy'
        except BaseException:
            display.abort()
            raise
        return 'shown'

    def _accept(self, frame_id, work, shown):
        """Record an accepted frame in the two-slot reference ring."""
        self._last_id = frame_id
        self._ring.append((frame_id, work))
        if len(self._ring) > 2:
            _, retired = self._ring.pop(0)
            # The evicted grid becomes the next decode scratch.
            self._work = retired
        elif self._work is work:
            # The scratch grid is now a retained reference; allocate a fresh
            # one so decoding the next frame cannot overwrite a reference.
            self._work = bytearray(self._frame_bytes)
        if shown:
            self._vis[:] = work

    def feed(self, stream, row_limit):
        """Receive one PFR1 frame and return ``(frame_id, status)``.

        Status is one of ``"unchanged"``, ``"deferred"``, ``"shown"`` or
        ``"busy"``.  Protocol framing/CRC/segment faults raise
        ``FontError("frame")``; frame-id or base-reference faults raise
        ``FontError("base")``.
        """
        if (type(row_limit) is not int
                or not 0 <= row_limit <= self._height):
            raise FontError('invalid row limit')

        header = self._read_exact(stream, _PANEL_HEADER.size)
        magic, body_len, frame_id, base_id = _PANEL_HEADER.unpack(header)
        if (magic != _PANEL_MAGIC
                or not _PANEL_BODY_MIN <= body_len <= _PANEL_BODY_MAX):
            raise FontError('frame')

        work = self._work
        crc = zlib.crc32(header)
        crc_value, malformed, row, col = self._decode_body(
            stream, body_len, crc, work)

        crc_field = self._read_exact(stream, _PANEL_CRC.size)
        if _PANEL_CRC.unpack(crc_field)[0] != crc_value:
            raise FontError('frame')
        if malformed or row != self._height or col != 0:
            raise FontError('frame')

        # Structural validity is established before any semantic rejection,
        # and rejected frames never touch the reference ring or visible grid.
        if frame_id <= self._last_id:
            raise FontError('base')
        base_grid = None
        if base_id != 0:
            for referenced_id, grid in self._ring:
                if referenced_id == base_id:
                    base_grid = grid
                    break
            if base_grid is None:
                raise FontError('base')

        if base_grid is not None:
            for index in range(self._frame_bytes):
                work[index] ^= base_grid[index]

        changed = []
        vis = self._vis
        stride = self._stride
        for r in range(self._height):
            offset = r * stride
            for index in range(stride):
                if work[offset + index] != vis[offset + index]:
                    changed.append(r)
                    break

        if not changed:
            status = 'unchanged'
        elif len(changed) > row_limit:
            status = 'deferred'
        else:
            status = self._refresh(frame_id, work, changed)

        # Every fully legal frame is referenceable from the next feeds, even
        # when its refresh was deferred or the device reported busy.
        self._accept(frame_id, work, status == 'shown')
        return frame_id, status




# Offline panel archive ------------------------------------------------------
#
# The medium has 770 pages of 1,024 bytes.  Each capture owns a main region
# holding every row and a duplicate region holding only the calibration rows.
# Within the main region the calibration rows come first, so both the
# duplicate and a calibration read touch few pages.  A page that short-reads
# or flips a bit fails its CRC, so a damaged calibration page is recovered
# from its duplicate without guessing any pixel.
#
# A full-size capture (1024x128) with 32 calibration rows needs 19 main pages
# plus 5 duplicate pages, so 32 captures plus the two directory replicas fill
# the 770 pages exactly.  The directory records each capture's present-row
# bitmap, so a cold reopen reads only pages 0 and 1 and never the data pages.

_ARCHIVE_PAGES = 770
_ARCHIVE_PAGE_SIZE = 1024
_ARCHIVE_PAYLOAD = _ARCHIVE_PAGE_SIZE - 4
_ARCHIVE_MAGIC = b'PDA1'
_ARCHIVE_VERSION = 1
_ARCHIVE_CAPTURES_MAX = 32
_ARCHIVE_PROTECTED_MAX = 32
_ARCHIVE_RADIUS_MAX = 4
_ARCHIVE_TOLERANCE_MAX = 128 * 1024
_ARCHIVE_ROWS_MIN = 1
_ARCHIVE_ROWS_MAX = 4
_ARCHIVE_BITMAP = 16
_ARCHIVE_DIR = struct.Struct('>4sBBHHBBH')
_ARCHIVE_ENTRY = struct.Struct('>H')
_ARCHIVE_DATA_FIRST = 2

_ARCHIVE_MISSING = object()
_ARCHIVE_BAD = object()


class _ArchivePageError(FontError):
    """A damaged or inconsistent archive page; never escapes the module."""


def _archive_seal(body):
    if len(body) > _ARCHIVE_PAYLOAD:
        raise FontError('panel archive page overflow')
    padded = bytes(body) + bytes(_ARCHIVE_PAYLOAD - len(body))
    return padded + struct.pack('<I', zlib.crc32(padded) & 0xFFFFFFFF)


def _archive_unseal(page):
    if not isinstance(page, (bytes, bytearray)) or len(page) != _ARCHIVE_PAGE_SIZE:
        raise _ArchivePageError('invalid archive page')
    body = bytes(page[:_ARCHIVE_PAYLOAD])
    if struct.unpack('<I', page[_ARCHIVE_PAYLOAD:])[0] != (zlib.crc32(body) & 0xFFFFFFFF):
        raise _ArchivePageError('invalid archive page')
    return body


def _archive_is_int(value):
    return type(value) is int


def _archive_check_dimensions(width, height):
    if (not _archive_is_int(width) or not _archive_is_int(height)
            or not 8 <= width <= 1024 or width % 8 != 0
            or not 1 <= height <= 128):
        raise FontError('invalid panel dimensions')


def _archive_check_protected(protected, height):
    try:
        rows = list(protected)
    except TypeError as error:
        raise FontError('invalid calibration rows') from error
    if not 1 <= len(rows) <= _ARCHIVE_PROTECTED_MAX:
        raise FontError('invalid calibration rows')
    seen = set()
    for row in rows:
        if (not _archive_is_int(row) or not 0 <= row < height
                or row in seen):
            raise FontError('invalid calibration rows')
        seen.add(row)
    return tuple(sorted(rows))


def _archive_bitmap(present):
    bitmap = bytearray(_ARCHIVE_BITMAP)
    for row in present:
        bitmap[row >> 3] |= 1 << (7 - (row & 7))
    return bytes(bitmap)


def _archive_has(bitmap, row):
    return bool(bitmap[row >> 3] & (1 << (7 - (row & 7))))


class PanelArchive:
    """A durable, partial-read-tolerant archive of monochrome panel captures.

    ``build`` lays up to 32 captures on a 770-page medium and durably writes
    them.  ``open`` recovers the archive using only page reads, and
    ``read_rows``/``align`` never write the medium.
    """

    def __init__(self, device, width, height, protected, base, bitmaps, count):
        self._device = device
        self._width = width
        self._height = height
        self._stride = width // 8
        self._protected = tuple(protected)
        self._protected_set = frozenset(protected)
        self._protected_index = {row: index
                                 for index, row in enumerate(self._protected)}
        self._base = tuple(base)
        self._bitmaps = tuple(bitmaps)
        self._count = count
        self._rows_per_page = _ARCHIVE_PAYLOAD // self._stride
        self._main_pages = (height + self._rows_per_page - 1) // self._rows_per_page
        self._dup_pages = ((len(self._protected) + self._rows_per_page - 1)
                           // self._rows_per_page)
        self._order = list(self._protected) + [
            row for row in range(height) if row not in self._protected_set]
        self._position = {row: index for index, row in enumerate(self._order)}
        self._cache = {}

    # -- construction -----------------------------------------------------

    @classmethod
    def build(cls, device, width, height, protected, captures):
        _archive_check_dimensions(width, height)
        protected = _archive_check_protected(protected, height)
        try:
            captures = list(captures)
        except TypeError as error:
            raise FontError('invalid captures') from error
        if not 1 <= len(captures) <= _ARCHIVE_CAPTURES_MAX:
            raise FontError('invalid capture count')
        stride = width // 8
        normalized = []
        for picture in captures:
            try:
                rows = list(picture)
            except TypeError as error:
                raise FontError('invalid capture') from error
            if len(rows) != height:
                raise FontError('invalid capture height')
            for row in rows:
                if row is None:
                    continue
                if not isinstance(row, (bytes, bytearray)):
                    raise FontError('invalid capture row')
                if len(row) != stride:
                    raise FontError('invalid capture row width')
            normalized.append(rows)
        captures = normalized

        count = len(captures)
        rows_per_page = _ARCHIVE_PAYLOAD // stride
        main_pages = (height + rows_per_page - 1) // rows_per_page
        dup_pages = (len(protected) + rows_per_page - 1) // rows_per_page
        block = main_pages + dup_pages
        if _ARCHIVE_DATA_FIRST + count * block > _ARCHIVE_PAGES:
            raise FontError('panel archive is full')

        protected_set = frozenset(protected)
        order = list(protected) + [row for row in range(height)
                                   if row not in protected_set]
        bases = []
        bitmaps = []
        page = _ARCHIVE_DATA_FIRST
        for rows in captures:
            bases.append(page)
            present = {row for row in range(height) if rows[row] is not None}
            bitmaps.append(_archive_bitmap(present))
            main = [bytearray(_ARCHIVE_PAYLOAD) for _ in range(main_pages)]
            for position, row in enumerate(order):
                value = rows[row]
                if value is None:
                    continue
                offset = (position % rows_per_page) * stride
                main[position // rows_per_page][offset:offset + stride] = value
            for index, body in enumerate(main):
                device.write_page(page + index, _archive_seal(body))
            duplicate = [bytearray(_ARCHIVE_PAYLOAD) for _ in range(dup_pages)]
            for position, row in enumerate(protected):
                value = rows[row]
                if value is None:
                    continue
                offset = (position % rows_per_page) * stride
                duplicate[position // rows_per_page][offset:offset + stride] = value
            for index, body in enumerate(duplicate):
                device.write_page(page + main_pages + index,
                                  _archive_seal(body))
            page += block

        directory = cls._pack_directory(width, height, protected, bases, bitmaps)
        # Data pages are durable before any directory pointer names them.
        device.write_page(0, directory)
        device.write_page(1, directory)
        return cls(device, width, height, protected, bases, bitmaps, count)

    @staticmethod
    def _pack_directory(width, height, protected, bases, bitmaps):
        body = _ARCHIVE_DIR.pack(_ARCHIVE_MAGIC, _ARCHIVE_VERSION, 0,
                                 width, height, len(bases), len(protected), 0)
        body += bytes(protected)
        for base, bitmap in zip(bases, bitmaps):
            body += _ARCHIVE_ENTRY.pack(base) + bitmap
        return _archive_seal(body)

    @classmethod
    def open(cls, device):
        for page in (0, 1):
            try:
                body = _archive_unseal(device.read_page(page))
            except Exception:
                continue
            try:
                return cls(device, *cls._parse_directory(body))
            except (FontError, struct.error, ValueError):
                continue
        raise FontError('no panel archive')

    @staticmethod
    def _parse_directory(body):
        if len(body) < _ARCHIVE_DIR.size:
            raise _ArchivePageError('invalid archive directory')
        (magic, version, flags, width, height, count, protected_count,
         reserved) = _ARCHIVE_DIR.unpack_from(body)
        if (magic != _ARCHIVE_MAGIC or version != _ARCHIVE_VERSION
                or flags != 0 or reserved != 0):
            raise _ArchivePageError('invalid archive directory')
        _archive_check_dimensions(width, height)
        if not 1 <= count <= _ARCHIVE_CAPTURES_MAX:
            raise _ArchivePageError('invalid archive directory')
        if not 1 <= protected_count <= _ARCHIVE_PROTECTED_MAX:
            raise _ArchivePageError('invalid archive directory')
        at = _ARCHIVE_DIR.size
        span = protected_count + (_ARCHIVE_ENTRY.size + _ARCHIVE_BITMAP) * count
        if at + span > _ARCHIVE_PAYLOAD:
            raise _ArchivePageError('invalid archive directory')
        protected = _archive_check_protected(body[at:at + protected_count],
                                             height)
        at += protected_count
        stride = width // 8
        rows_per_page = _ARCHIVE_PAYLOAD // stride
        main_pages = (height + rows_per_page - 1) // rows_per_page
        dup_pages = (protected_count + rows_per_page - 1) // rows_per_page
        block = main_pages + dup_pages
        bases = []
        bitmaps = []
        expected = _ARCHIVE_DATA_FIRST
        for _ in range(count):
            base, = _ARCHIVE_ENTRY.unpack_from(body, at)
            bitmap = bytes(body[at + _ARCHIVE_ENTRY.size:
                                at + _ARCHIVE_ENTRY.size + _ARCHIVE_BITMAP])
            at += _ARCHIVE_ENTRY.size + _ARCHIVE_BITMAP
            if base != expected or base + block > _ARCHIVE_PAGES:
                raise _ArchivePageError('invalid archive directory')
            for row in range(height, _ARCHIVE_BITMAP * 8):
                if _archive_has(bitmap, row):
                    raise _ArchivePageError('invalid archive directory')
            bases.append(base)
            bitmaps.append(bitmap)
            expected += block
        if expected > _ARCHIVE_PAGES:
            raise _ArchivePageError('invalid archive directory')
        return width, height, protected, bases, bitmaps, count

    # -- page access ------------------------------------------------------

    def _body(self, index):
        cached = self._cache.get(index, _ARCHIVE_MISSING)
        if cached is _ARCHIVE_MISSING:
            try:
                cached = _archive_unseal(self._device.read_page(index))
            except Exception:
                cached = None
            self._cache[index] = cached
        return cached

    def _slot(self, page_index, slot):
        body = self._body(page_index)
        if body is None:
            return _ARCHIVE_BAD
        offset = slot * self._stride
        return body[offset:offset + self._stride]

    def _recover(self, capture, row):
        """Return a stored present row, ``_ARCHIVE_BAD``, or ``None`` (absent)."""
        if not _archive_has(self._bitmaps[capture], row):
            return None
        position = self._position[row]
        value = self._slot(self._base[capture] + position // self._rows_per_page,
                           position % self._rows_per_page)
        if value is _ARCHIVE_BAD and row in self._protected_set:
            index = self._protected_index[row]
            value = self._slot(self._base[capture] + self._main_pages
                               + index // self._rows_per_page,
                               index % self._rows_per_page)
        return value

    # -- reading ----------------------------------------------------------

    def read_rows(self, capture, rows):
        if not _archive_is_int(capture) or not 0 <= capture < self._count:
            raise FontError('invalid capture index')
        if isinstance(rows, (str, bytes, bytearray)):
            raise FontError('invalid rows')
        try:
            requested = list(rows)
        except TypeError as error:
            raise FontError('invalid rows') from error
        if not _ARCHIVE_ROWS_MIN <= len(requested) <= _ARCHIVE_ROWS_MAX:
            raise FontError('invalid rows')
        seen = set()
        for row in requested:
            if not _archive_is_int(row) or not 0 <= row < self._height:
                raise FontError('invalid row index')
            if row in seen:
                raise FontError('invalid row index')
            seen.add(row)
        result = []
        for row in requested:
            value = self._recover(capture, row)
            result.append(None if value is _ARCHIVE_BAD else value)
        return tuple(result)

    def align(self, capture, template, radius, tolerance):
        if not _archive_is_int(capture) or not 0 <= capture < self._count:
            raise FontError('invalid capture index')
        if (not _archive_is_int(radius)
                or not 0 <= radius <= _ARCHIVE_RADIUS_MAX):
            raise FontError('invalid radius')
        if (not _archive_is_int(tolerance)
                or not 0 <= tolerance <= _ARCHIVE_TOLERANCE_MAX):
            raise FontError('invalid tolerance')
        try:
            rows = list(template)
        except TypeError as error:
            raise FontError('invalid template') from error
        if len(rows) != self._height:
            raise FontError('invalid template height')
        template_bits = []
        for row in rows:
            if not isinstance(row, (bytes, bytearray)):
                raise FontError('invalid template row')
            if len(row) != self._stride:
                raise FontError('invalid template row width')
            template_bits.append(int.from_bytes(bytes(row), 'big'))

        width = self._width
        height = self._height
        full = (1 << width) - 1
        known = []
        unknown = 0
        for row in self._protected:
            value = self._recover(capture, row)
            if isinstance(value, (bytes, bytearray)):
                known.append((row, int.from_bytes(value, 'big')))
            else:
                # A calibration row the camera never obtained (or one lost to
                # an unrecoverable page fault) carries pixels that might each
                # be lit or off.  No shift can rely on it, and it may hide a
                # difference, so a completion could disagree with the others.
                unknown += width

        def differences(dx, dy):
            total = 0
            for row, bits in known:
                source = row - dy
                if 0 <= source < height:
                    reference = template_bits[source]
                    if dx >= 0:
                        expected = reference >> dx
                    else:
                        expected = (reference << -dx) & full
                else:
                    expected = 0
                total += (expected ^ bits).bit_count()
            return total

        candidates = []
        for dy in range(-radius, radius + 1):
            for dx in range(-radius, radius + 1):
                if differences(dx, dy) <= tolerance:
                    candidates.append((dx, dy))

        if not candidates:
            return ('mismatch', None)
        if len(candidates) == 1:
            dx, dy = candidates[0]
            # Even the worst completion of the unknown calibration pixels must
            # still match this one offset for the answer to be certain.
            if differences(dx, dy) + unknown <= tolerance:
                return ('aligned', (dx, dy))
        return ('uncertain', None)


# Physical-to-logical scan-line wiring --------------------------------------
#
# An SWR1 batch is the magic ``SWR1``, a little-endian u32 record count, that
# many 12-byte records (three u32 bitmaps) and a trailing little-endian
# CRC-32 over everything before it.  Each record pairs the lit logical rows of
# one test frame with the physical rows actually sampled, marking which of the
# sampled rows read back lit.  A fixed physical-to-logical permutation must
# explain every accepted record: a sampled row reads lit exactly when its
# logical row was lit, while rows the probe never reached are unconstrained.
# Only the per-physical-row masks of still-possible logical rows are retained,
# so evidence from arbitrarily many batches stays within a fixed footprint.

_SCAN_MAGIC = b'SWR1'
_SCAN_HEADER = struct.Struct('<4sI')
_SCAN_RECORD = struct.Struct('<III')
_SCAN_CRC = struct.Struct('<I')
_SCAN_RECORDS_MIN = 1
_SCAN_RECORDS_MAX = 131072
_SCAN_PATTERNS_MIN = 1
_SCAN_PATTERNS_MAX = 12


class _ScanError(FontError):
    """A malformed SWR1 batch; callers only ever see ``FontError``."""

    def __init__(self):
        super().__init__('scan')


def _scan_read(stream, size):
    """Read exactly ``size`` bytes through possibly short ``read(n)``."""
    data = bytearray()
    while len(data) < size:
        chunk = stream.read(size - len(data))
        if not isinstance(chunk, (bytes, bytearray)) or len(chunk) > size - len(data):
            raise _ScanError()
        if not chunk:
            raise _ScanError()
        data.extend(chunk)
    return bytes(data)


class ScanWiring:
    """Narrow the physical-to-logical scan-line permutation from SWR1 batches.

    ``lines`` is the common count of physical and logical rows (2..32).  Each
    accepted batch tightens the set of logical rows each physical row may be
    wired to; rejected batches leave all accumulated evidence untouched and the
    stream positioned at the start of the next batch.
    """

    def __init__(self, lines):
        if type(lines) is not int or not 2 <= lines <= 32:
            raise FontError('invalid scan line count')
        self._lines = lines
        self._full = (1 << lines) - 1
        # Possible logical-row bitmap per physical row; zero marks "no
        # surviving assignment" once the evidence becomes contradictory.
        self._possible = [self._full] * lines

    # -- batch ingestion ---------------------------------------------------

    def ingest(self, stream):
        """Validate and absorb one SWR1 batch; return its record count."""
        valid = self._full
        # A truncated read raises at once: no batch boundary exists to land on.
        header = _scan_read(stream, _SCAN_HEADER.size)
        magic, count = _SCAN_HEADER.unpack(header)
        if magic != _SCAN_MAGIC or not _SCAN_RECORDS_MIN <= count <= _SCAN_RECORDS_MAX:
            raise _ScanError()
        checksum = zlib.crc32(header)

        # Local candidate masks; they replace the live evidence only after the
        # whole batch has been drained and validated, so a rejection leaves the
        # stream on the next batch start and all earlier evidence untouched.
        possible = list(self._possible)
        malformed = False
        for _ in range(count):
            record = _scan_read(stream, _SCAN_RECORD.size)
            checksum = zlib.crc32(record, checksum)
            lit, sampled, bright = _SCAN_RECORD.unpack(record)
            if (lit & ~valid or sampled & ~valid or bright & ~valid
                    or bright & ~sampled):
                malformed = True
                continue
            if malformed:
                continue
            dark = sampled & ~bright
            for row in self._set_bits(bright):
                possible[row] &= lit
            for row in self._set_bits(dark):
                possible[row] &= valid ^ lit

        crc_field = _SCAN_CRC.unpack(_scan_read(stream, _SCAN_CRC.size))[0]
        if malformed or crc_field != checksum & 0xFFFFFFFF:
            raise _ScanError()

        self._possible = possible
        return count

    @staticmethod
    def _set_bits(bitmap):
        while bitmap:
            low = bitmap & -bitmap
            yield low.bit_length() - 1
            bitmap ^= low

    # -- candidate queries -------------------------------------------------

    def _survivors(self):
        """Per-physical-row candidate masks plus the matching check.

        A logical row stays listed for a physical row only when a complete
        permutation consistent with every accepted batch uses the pair.  A
        maximum bipartite matching decides feasibility; an edge belongs to
        some perfect matching exactly when it is the matched edge or lies on
        an alternating cycle, detected through equal strong components in the
        matching-oriented digraph (unmatched edges physical->logical, matched
        edges logical->physical).  All graph state is compact integer arrays
        (bitmask adjacency) so the working set stays a few KiB.  Returns
        ``(survivor_masks, feasible)``; masks are all zero without a wiring.
        """
        possible = self._possible
        lines = self._lines
        if any(mask == 0 for mask in possible):
            return [0] * lines, False

        size = 2 * lines
        # Bitmask adjacency: each graph vertex keeps its neighbours as one int.
        adjacency = [0] * size
        # Kuhn augmenting-path matching, physical rows on the left.
        match_logical = [-1] * lines       # physical -> matched logical
        match_physical = [-1] * lines      # logical -> matched physical
        seen = [0] * lines                 # mark timestamp per augmentation

        def augment(physical, mark):
            options = possible[physical]
            while options:
                low = options & -options
                options ^= low
                logical = low.bit_length() - 1
                if seen[logical] == mark:
                    continue
                seen[logical] = mark
                owner = match_physical[logical]
                if owner < 0 or augment(owner, mark):
                    match_physical[logical] = physical
                    match_logical[physical] = logical
                    return True
            return False

        for physical in range(lines):
            if not augment(physical, physical + 1):
                return [0] * lines, False

        # Unmatched edges run physical -> logical; matched ones logical ->
        # physical.  An unmatched edge whose ends share a strong component
        # closes an alternating cycle and therefore belongs to some perfect
        # matching.  ``work`` is shared across all SCC bookkeeping arrays.
        for physical in range(lines):
            matched = match_logical[physical]
            options = possible[physical]
            while options:
                low = options & -options
                options ^= low
                logical = low.bit_length() - 1
                if logical == matched:
                    adjacency[lines + logical] |= 1 << physical
                else:
                    adjacency[physical] |= 1 << (lines + logical)

        work = [0] * (3 * size)
        index_stamp = work[0:size]
        lowlink = work[size:2 * size]
        components = work[2 * size:3 * size]
        for slot in range(size):
            index_stamp[slot] = -1
            components[slot] = -1
        on_stack = bytearray(size)
        stack = []
        counter = 0

        def strong_connect(vertex):
            nonlocal counter
            index_stamp[vertex] = lowlink[vertex] = counter
            counter += 1
            stack.append(vertex)
            on_stack[vertex] = 1
            neighbours = adjacency[vertex]
            while neighbours:
                low = neighbours & -neighbours
                neighbours ^= low
                neighbour = low.bit_length() - 1
                if index_stamp[neighbour] < 0:
                    strong_connect(neighbour)
                    if lowlink[neighbour] < lowlink[vertex]:
                        lowlink[vertex] = lowlink[neighbour]
                elif on_stack[neighbour] and index_stamp[neighbour] < lowlink[vertex]:
                    lowlink[vertex] = index_stamp[neighbour]
            if lowlink[vertex] == index_stamp[vertex]:
                component = index_stamp[vertex]
                while True:
                    member = stack.pop()
                    on_stack[member] = 0
                    components[member] = component
                    if member == vertex:
                        break

        for vertex in range(size):
            if index_stamp[vertex] < 0:
                strong_connect(vertex)

        survivors = [0] * lines
        for physical in range(lines):
            mask = possible[physical]
            row_component = components[physical]
            kept = 0
            while mask:
                low = mask & -mask
                mask ^= low
                logical = low.bit_length() - 1
                if (match_logical[physical] == logical
                        or row_component == components[lines + logical]):
                    kept |= low
            survivors[physical] = kept
        return survivors, True

    def candidates(self):
        """Possible logical-row bitmaps in physical-row order, or ``None``."""
        survivors, feasible = self._survivors()
        if not feasible:
            return None
        return tuple(survivors)

    # -- test-frame planning -----------------------------------------------

    def plan(self, rows, patterns):
        """Pick the fewest frames that disambiguate the given physical rows."""
        lines = self._lines
        if isinstance(rows, (str, bytes, bytearray)):
            raise FontError('invalid scan rows')
        try:
            chosen_rows = list(rows)
        except TypeError as error:
            raise FontError('invalid scan rows') from error
        if not 1 <= len(chosen_rows) <= lines:
            raise FontError('invalid scan rows')
        seen = set()
        for row in chosen_rows:
            if type(row) is not int or not 0 <= row < lines or row in seen:
                raise FontError('invalid scan rows')
            seen.add(row)

        if isinstance(patterns, (str, bytes, bytearray)):
            raise FontError('invalid scan patterns')
        try:
            frame_patterns = list(patterns)
        except TypeError as error:
            raise FontError('invalid scan patterns') from error
        if not _SCAN_PATTERNS_MIN <= len(frame_patterns) <= _SCAN_PATTERNS_MAX:
            raise FontError('invalid scan patterns')
        seen_patterns = set()
        full = self._full
        # Compact per-logical-row signature: bit k is set when frame k lights
        # the logical row.  A frame subset projects each signature onto the
        # chosen positions; the probe identifies the wiring only while every
        # candidate logical row of a physical row yields a distinct projected
        # signature for that row.
        signature_by_logical = [0] * lines
        for index, pattern in enumerate(frame_patterns):
            if (type(pattern) is not int or pattern == 0
                    or pattern & ~full or pattern in seen_patterns):
                raise FontError('invalid scan patterns')
            seen_patterns.add(pattern)
            lit = pattern
            while lit:
                low = lit & -lit
                lit ^= low
                signature_by_logical[low.bit_length() - 1] |= 1 << index

        survivors, feasible = self._survivors()
        if not feasible:
            raise FontError('wiring')

        # A row already pinned to one logical row needs no further evidence.
        targets = [row for row in chosen_rows if survivors[row].bit_count() > 1]
        if not targets:
            return ()

        frame_count = len(frame_patterns)

        def distinguishes(selection):
            # Project each full signature onto the chosen frame positions;
            # with at most twelve frames every projection is a small int, so
            # the per-row check needs no tuple or large allocation.
            projection_mask = 0
            for index in selection:
                projection_mask |= 1 << index
            for row in targets:
                options = survivors[row]
                row_seen = 0
                while options:
                    low = options & -options
                    options ^= low
                    logical = low.bit_length() - 1
                    signature = signature_by_logical[logical] & projection_mask
                    bit = 1 << signature
                    if row_seen & bit:
                        return False
                    row_seen |= bit
            return True

        for size in range(1, frame_count + 1):
            for selection in self._combinations(frame_count, size):
                if distinguishes(selection):
                    return tuple(selection)
        return None

    @staticmethod
    def _combinations(count, size):
        """Yield index tuples of length ``size`` from ``range(count)``."""
        if size == 0:
            yield ()
            return
        indices = list(range(size))
        while True:
            yield tuple(indices)
            edge = size - 1
            while edge >= 0 and indices[edge] == count - size + edge:
                edge -= 1
            if edge < 0:
                return
            indices[edge] += 1
            for following in range(edge + 1, size):
                indices[following] = indices[following - 1] + 1
