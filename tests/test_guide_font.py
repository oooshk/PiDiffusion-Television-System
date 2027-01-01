"""The guide draws in the family chosen in its settings, found in fonts/."""
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from playout import epg

DEJAVU = Path("/usr/share/fonts/truetype/dejavu")


@unittest.skipUnless((DEJAVU / "DejaVuSans.ttf").is_file(), "needs the DejaVu fonts")
class GuideFontTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        for f in ("DejaVuSans.ttf", "DejaVuSans-Bold.ttf"):
            shutil.copy(DEJAVU / f, self.dir / f)
        epg._families_cache.clear()
        self.addCleanup(shutil.rmtree, self.dir)
        self.addCleanup(epg._families_cache.clear)

    def test_families_by_their_own_names(self):
        with mock.patch.object(epg, "_FONTS_DIR", self.dir):
            fams = epg.font_families()
        self.assertEqual(set(fams["DejaVu Sans"]), {"Book", "Bold"})

    def test_bold_for_titles_and_the_other_for_text(self):
        with mock.patch.object(epg, "_FONTS_DIR", self.dir), \
                mock.patch("guide_config.load", return_value={"font": "DejaVu Sans"}):
            epg._use_guide_font()
        self.assertTrue(epg._FONT_BOLD.endswith("DejaVuSans-Bold.ttf"))
        self.assertTrue(epg._FONT_MONO.endswith(".ttf"))

    def test_unknown_family_keeps_the_old_faces(self):
        with mock.patch.object(epg, "_FONTS_DIR", self.dir), \
                mock.patch("guide_config.load", return_value={"font": "Nope"}):
            epg._use_guide_font()
        self.assertEqual(epg._FONT_BOLD, "fonts/clearfacegothic-bold.ttf")


if __name__ == "__main__":
    unittest.main()
