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

### Moving a live volume onto a replacement medium

When the storage medium itself is replaced, the font is copied onto a second
144-page device in the background while the source keeps serving patches.

- `bank.prepare_move(target)` validates that the target does not already hold a
  published volume (a fresh target is empty), starts the background preparation
  and returns a migration handle. Only one move per source volume exists at a
  time. Preparation writes record pages only, never a directory, so the target
  cannot be mistaken for a published volume by `FontBank.open`.
- `move.refresh()` may be called repeatedly to top the target up. Each
  preparation call (`prepare_move` or `refresh`) writes at most as many target
  pages as the source has glyphs; on return the target holds a full set of
  glyph records. Preparation does not block the source: while any target page
  write is still in flight, source patches commit normally and views render.
  Migration calls serialize among themselves and run concurrently with source
  patches and reads.
- `move.cutover()` returns `"in-use"` without page I/O while a source view is
  open. With no views it compares prepared and current glyphs by metrics and
  bitmap (a patch that restores an old value is not a difference); more than
  eight differing encodings returns `"catchup"`, again with no page I/O, and a
  `refresh()` plus retry follows. Otherwise it writes the at most eight stale
  records and publishes the directory, returns `"switched"`, and the bank now
  reads and patches through the target in the existing volume format, including
  every patch confirmed before the switch. A later call still returns
  `"switched"` with no I/O. One cutover performs at most twenty page accesses
  across both media; a patch interleaved with a switch takes effect as one whole
  update and no normally-returned patch is lost.
- After a process loss, `FontBank.recover_move(source, target)` returns
  `(location, bank)` using only the two media: `"source"` while the switch was
  not durably published (the same target may then be prepared again), or
  `"target"` once it was. The recovered volume keeps every patch confirmed
  before the loss; a torn target write that persisted only a short prefix fails
  its checksum and never looks published.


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

## Physical scan-line wiring

`bdf.ScanWiring(lines)` reconstructs which physical scan line is wired to
which logical panel row when the harness connector has been re-pinned.
`lines` is the common count of physical and logical rows (2–32), each indexed
from 0; the truth is always one permutation, initially unknown.

- `wiring.ingest(stream)` consumes one `SWR1` batch from a short-read-tolerant
  stream (only `read(n)` is offered; an empty read ends the data). A batch is
  the magic `SWR1`, a little-endian u32 record count (1–131072), that many
  12-byte records and a trailing little-endian CRC-32 over the magic, count
  and every record (matching `zlib.crc32`). Each record holds three u32
  bitmaps, bit 0 being row 0: the lit logical rows, the physical rows actually
  sampled, and the sampled rows that read back lit. Out-of-range bits are
  illegal and the third bitmap must be contained in the second. A sampled
  physical row that reads lit must be wired to a lit logical row; one that
  reads dark must be wired to an unlit logical row; rows never sampled are
  unconstrained. The same physical row keeps one logical row across every
  accepted batch.
- A bad magic, count, truncation, bitmap or CRC raises
  `FontError("scan")` and changes no accumulated evidence. When the magic and
  count are legal and the full byte count is present, the whole batch is
  drained even when a record or the CRC is invalid, so the stream stops at the
  start of the next batch.
- `wiring.candidates()` returns, in physical-row order, a tuple of bitmaps of
  the logical rows each physical row may take. A bit is set only when a
  complete permutation consistent with all accepted batches uses that pair;
  when no complete wiring remains the result is `None`.
- `wiring.plan(rows, patterns)` chooses the next test frames for 1–`lines`
  distinct physical rows. `patterns` gives 1–12 distinct, nonzero logical-row
  bitmaps in frame order; the technician probes each named physical row once
  per chosen frame. A frame set qualifies when, for every named row, the row's
  own on/off sequence across those frames is unique among its still-possible
  logical rows. The return value is the ascending tuple of zero-based frame
  indices, minimising the frame count and then the tuple lexicographically.
  Rows already pinned return an empty tuple; when a wiring exists but no
  offered frame set can finish the job the result is `None`; with no complete
  wiring the call raises `FontError("wiring")`. Bad constructor or plan
  arguments raise `FontError`.
- Evidence is kept only as one candidate bitmap per physical row, so the
  retained state is independent of batch size and batch count (at least 64
  batches are supported). From construction through the last operation the
  `tracemalloc` heap-peak increment stays at or below 96 KiB, including a plan
  query over a fresh 32-line instance with all wirings still possible.

```sh
python3 -B -m unittest -v
python3 -B demo.py
```
