from io import BytesIO
import unittest

from bdf import FontError, load, render
from demo import main
from sample import FONT


class FontTests(unittest.TestCase):
    def test_baseline_render_and_padding(self):
        main()

    def test_duplicate_encoding_and_missing_glyph(self):
        with self.assertRaisesRegex(FontError, 'duplicate'):
            load(BytesIO(FONT.replace(b'ENCODING 66', b'ENCODING 65')))
        with self.assertRaisesRegex(FontError, 'missing glyph'):
            render(load(BytesIO(FONT)), 'AZ', 7, 4, 2)

    def test_bad_width_and_truncated_font(self):
        for data in (FONT.replace(b'40\n', b'4000\n'), FONT.split(b'ENDFONT')[0]):
            with self.assertRaises(FontError):
                load(BytesIO(data))
