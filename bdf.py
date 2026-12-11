"""Read BDF monochrome glyphs and place them on a bounded baseline grid."""

from dataclasses import dataclass
import re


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
