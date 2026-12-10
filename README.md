# BDF instrument panel glyph reader

`bdf.load()` reads an ASCII BDF 2.1 subset with single-code glyphs, horizontal advances and monochrome bitmap rows. `render()` places glyphs relative to a baseline, applies negative offsets and clips to a bounded panel. It rejects absent characters and incorrect bitmap padding. This profile supports nonempty glyphs up to 64×64, at most 2,048 encodings, and renders up to 256 characters per call.

Python 3.11 standard library. The synthetic fixture defines glyphs A and B. The demo renders the row `##..##.` at the baseline and rejects a damaged bitmap row.

```sh
python3 -B -m unittest -v
python3 -B demo.py
```
