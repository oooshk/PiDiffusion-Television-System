"""Subtitle appearance: the default is mpv's own look, and choices map onto
the right mpv options."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import subtitle_style


class StyleTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(subtitle_style, "_PATH", Path(tempfile.mkdtemp()) / "s.json")
        p.start()
        self.addCleanup(p.stop)

    def test_default_is_the_look_before_this_existed(self):
        o = subtitle_style.mpv_options()
        self.assertEqual(o["sub-border-style"], "outline-and-shadow")
        self.assertEqual(o["sub-font-size"], "38")
        self.assertEqual(o["sub-outline-size"], "1.65")
        self.assertEqual(o["sub-color"], "#FFFFFFFF")

    def test_box_uses_the_chosen_colour_and_opacity(self):
        cfg = subtitle_style.save({"style": "band", "box_colour": "navy", "box_opacity": 50,
                                   "text_colour": "yellow", "size": "large"})
        o = subtitle_style.mpv_options(cfg)
        self.assertEqual(o["sub-border-style"], "background-box")
        self.assertEqual(o["sub-back-color"], "#800A1630")
        self.assertEqual(o["sub-color"], "#FFFFE14D")
        self.assertEqual(o["sub-font-size"], "48")

    def test_rubbish_is_ignored(self):
        cfg = subtitle_style.save({"style": "sparkly", "size": "huge", "box_opacity": 5,
                                   "unknown": 1})
        self.assertEqual((cfg["style"], cfg["size"], cfg["box_opacity"]), ("outline", "medium", 20))
        self.assertNotIn("unknown", cfg)


if __name__ == "__main__":
    unittest.main()
