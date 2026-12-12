# BDF instrument panel glyph reader

`bdf.load()` reads an ASCII BDF 2.1 subset with single-code glyphs, horizontal advances and monochrome bitmap rows. `render()` places glyphs relative to a baseline, applies negative offsets and clips to a bounded panel. It rejects absent characters and incorrect bitmap padding. This profile supports nonempty glyphs up to 64×64, at most 2,048 encodings, and renders up to 256 characters per call.

`render_bundle(stream, text, width, height, baseline)` consumes a `BDP1` bundle: a 4-byte magic followed by up to 16 members, each a 4-byte little-endian length and an independent BDF body. Short reads are fine; EOF may only fall on a member boundary. Every member is fully validated even when an earlier one framed the text. A member with any rule violation is excluded whole and reported, in input order, in the returned `rejected` tuple; its valid glyphs are never used. `render_bundle` returns `(picture, choices, rejected)`, where `choices` holds the 1-based member number picked for each character. Among feasible layouts it minimises the sum of member numbers, breaking ties by lexicographic order of the number tuple. A fully valid bundle with no feasible layout raises `FontError("layout")`; malformed framing raises `FontError("bundle")`. One call allocates under 4 MiB on the CPython 3.11 Python heap.

Python 3.11 standard library. The synthetic fixture defines glyphs A and B. The demo renders the row `##..##.` at the baseline and rejects a damaged bitmap row.

## Incremental font volumes

`FontBank` stores glyphs on a block device so a full library survives restarts
and can absorb small patches.

- `FontBank.format(device, stream)` initialises an empty volume from a BDF body
  with 1–128 glyphs and returns the volume.
- `FontBank.open(device)` returns the newest durably committed volume.
- `bank.update(stream)` replaces the encodings named by a BDF body of 1–8
  glyphs, keeping every other encoding. The patch follows `load()`'s format and
  stream conventions. On return the new version is durable; a rejected, empty,
  oversized or unknown-encoding patch raises `FontError` and writes no page.
- `bank.view()` pins the generation visible at call time and returns a view
  with `view.render(text, width, height, baseline)` and `view.close()`. Rendering
  matches `render()`. At most two views may be open; an older view keeps its
  original pixels across later updates.

The device exposes 144 pages (`device.read_page(i)` / `device.write_page(i,
data)`), each holding 1,024 bytes; unwritten pages read `b''`. Updates write new
record pages and then a complete checksummed directory into the slot that is not
live, so a power loss in the middle of an update leaves either the previous
generation or the new one — never a mixture. Recovery reopens the surviving
generation and retries continue cleanly. Opening a healthy volume and creating
its first view reads at most two pages; rendering a view reads at most one page
per distinct glyph. An update writes one page per replaced glyph plus one
commit page, and page reuse keeps updates running past the device's 144 pages.

## Continuous panel frames

`bdf.PanelReceiver(width, height, display)` reads a stream of `PFR1` frames and
drives an exclusive monochrome display. `width` is a multiple of 8 in 8–1024
and `height` is 1–128; the device starts fully off. Each frame is
`PFR1` plus three little-endian u32 fields (body length, frame id, base frame
id), the run-length body and a little-endian CRC-32 over header and body. Each
body byte is one same-row segment: bit 7 is the pixel value and the low seven
bits encode length minus one (1–128); segments never cross a row and fill the
whole panel. A zero base means a full frame; otherwise the body is a per-pixel
XOR diff against one of the two most recently accepted frame ids.

`receiver.feed(stream, row_limit)` consumes exactly one frame (streams may
short-read; an empty read is EOF) and returns `(frame_id, status)`. It compares
the composed target with the last committed device image row by row: no changed
row gives `"unchanged"` with no device call; more changed rows than
`row_limit` (0–`height`) gives `"deferred"` with no device call; otherwise it
calls `display.begin(frame_id)`, `display.stage(row, packed)` once per changed
row (packed bytes use the MSB of each byte for the leftmost pixel) and
`display.commit()`, returning `"shown"`. A `BlockingIOError` from any device
call returns `"busy"`; after a successful `begin`, an unfinished transaction is
always undone with `display.abort()` before `feed` returns. Only a successful
`commit` changes the tracked visible picture. Every fully legal frame is kept as
a reference even when its refresh is deferred or busy, and rejected frames
(`FontError("frame")` for framing/truncation/CRC/segment faults,
`FontError("base")` for frame-id or base-reference faults) change neither the
reference ring nor the visible picture; a complete rejected frame is fully
drained so the stream is at the next frame start. Streaming decode and three
retained packed grids keep the 1024×128 receiver's tracemalloc peak increment
under 80 KiB.

## Offline panel archive

`bdf.PanelArchive` keeps rendered panel captures on a 770-page medium (1,024
bytes per page) so they survive restarts and can still be read when some pages
have degraded.

- `PanelArchive.build(device, width, height, protected, captures)` writes a
  fresh archive and returns once every page is durable. `width` is a multiple
  of 8 in 8–1024, `height` is 1–128, and `protected` names 1–32 distinct
  calibration rows. `captures` holds 1–32 pictures in shooting order; each
  gives exactly `height` rows as `bytes` (one full packed row, MSB left) or
  `None` when the camera never obtained that row. Pictures and rows are
  0-based.
- `PanelArchive.open(device)` recovers the archive using only page reads and
  raises `FontError` on an empty medium. `archive.read_rows(capture, rows)`
  accepts 1–4 distinct row numbers and returns the original byte rows, or
  `None` for a row the camera never obtained, in request order. A damaged page
  is never guessed: a damaged non-calibration row reads `None`, while a
  damaged calibration row is repaired from its duplicate copy.
- `archive.align(capture, template, radius, tolerance)` compares the capture
  with a full reference picture (same row encoding) at every integer offset in
  `-radius..radius` (0–4) horizontally and vertically, positive right/down.
  Shifted-out reference pixels are dropped and the vacated edge is dark; at
  most `tolerance` (0–131072) pixels may differ. Calibration rows the camera
  never obtained, or whose pages are unrecoverable, may each be lit or off
  independently: they make no shift match or fail, but can leave a single
  surviving shift unconfirmed. The result is `("aligned", (dx, dy))` when
  exactly one offset matches every completion, `("mismatch", None)` when no
  completion matches any offset, and `("uncertain", None)` otherwise. Every
  invalid argument raises `FontError`.
- Each capture stores all rows plus a duplicate of the calibration rows, so a
  short read or bit flip on one page never loses a calibration row. The
  directory is replicated in pages 0 and 1: a cold reopen reads at most two
  pages, the first `read_rows` after a cold open at most ten, and the first
  `align` after a cold open at most twenty-four. Opening, reading and aligning
  never write the medium.

```sh
python3 -B -m unittest -v
python3 -B demo.py
```
