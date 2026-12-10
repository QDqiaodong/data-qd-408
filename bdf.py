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


def load(stream):
    source = records(stream)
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
    for _ in range(count):
        key, name = next_record(source)
        if key != 'STARTCHAR' or not name:
            raise FontError('expected STARTCHAR')
        code, entry = glyph(source)
        if code in result:
            raise FontError('duplicate character encoding')
        result[code] = entry
    if next_record(source) != ('ENDFONT', '') or next(source, None) is not None:
        raise FontError('invalid end of font')
    return result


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
