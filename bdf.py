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

    def __init__(self, device, generation, active_slot, entries):
        self._device = device
        self._generation = generation
        self._active_slot = active_slot
        self._entries = entries
        self._lock = threading.RLock()
        self._update_lock = threading.Lock()
        self._views = set()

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
        return cls(device, 1, 0, entries)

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
