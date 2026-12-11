# BDF instrument panel glyph reader

`bdf.load()` reads an ASCII BDF 2.1 subset with single-code glyphs, horizontal advances and monochrome bitmap rows. `render()` places glyphs relative to a baseline, applies negative offsets and clips to a bounded panel. It rejects absent characters and incorrect bitmap padding. This profile supports nonempty glyphs up to 64×64, at most 2,048 encodings, and renders up to 256 characters per call.

`render_bundle(stream, text, width, height, baseline)` consumes a `BDP1` bundle: a 4-byte magic followed by up to 16 members, each a 4-byte little-endian length and an independent BDF body. Short reads are fine; EOF may only fall on a member boundary. Every member is fully validated even when an earlier one framed the text. A member with any rule violation is excluded whole and reported, in input order, in the returned `rejected` tuple; its valid glyphs are never used. `render_bundle` returns `(picture, choices, rejected)`, where `choices` holds the 1-based member number picked for each character. Among feasible layouts it minimises the sum of member numbers, breaking ties by lexicographic order of the number tuple. A fully valid bundle with no feasible layout raises `FontError("layout")`; malformed framing raises `FontError("bundle")`. One call allocates under 4 MiB on the CPython 3.11 Python heap.

Python 3.11 standard library. The synthetic fixture defines glyphs A and B. The demo renders the row `##..##.` at the baseline and rejects a damaged bitmap row.

```sh
python3 -B -m unittest -v
python3 -B demo.py
```
