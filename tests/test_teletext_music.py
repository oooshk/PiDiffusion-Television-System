"""The music under the teletext pages (teletext_config.music): what comes with the
software, unless the station has chosen something, or nothing."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import teletext_config as tc


class Music(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.ours = Path(t.name) / "one.m4a"
        p = mock.patch.object(tc, "DEFAULT_MUSIC", Path(t.name))
        p.start()
        self.addCleanup(p.stop)
        self.asked = []

    def pick(self, source):
        self.asked.append(source)
        return {"path": "/music/one.mp3"} if source == "background music" else None

    def test_ours_unless_something_is_chosen(self):
        self.assertIsNone(tc.music({}, self.pick), "silence until there is one")
        self.ours.write_bytes(b"x")
        self.assertEqual(tc.music({"music_source": ""}, self.pick), str(self.ours))
        self.assertEqual(self.asked, [])
        self.assertEqual(tc.music({"music_source": "background music"}, self.pick), "/music/one.mp3")

    def test_none_means_none(self):
        self.ours.write_bytes(b"x")
        self.assertIsNone(tc.music({"music_source": tc.NO_MUSIC}, self.pick))
        self.assertIsNone(tc.music({"music_source": "an empty folder"}, self.pick))
        self.assertIsNone(tc.music({"music_source": "background music"}, mock.Mock(side_effect=OSError("drive gone"))))

    def test_a_page_gets_it(self):
        from playout.teletext_video import _music_input_args
        self.ours.write_bytes(b"x")
        self.assertIn(str(self.ours), _music_input_args({"music_volume_db": -9}, None, 30))
        self.assertIn("volume=-9dB", _music_input_args({"music_volume_db": -9}, None, 30))
        self.assertIn("lavfi", _music_input_args({"music_source": tc.NO_MUSIC}, None, 30))

    def test_there_are_tunes_in_the_box_with_nobody_s_name_in_them(self):
        mock.patch.stopall()
        ours = sorted((Path(tc.__file__).parent / "branding/teletext").glob("*.m4a"))
        self.assertEqual(len(ours), 2)
        for f in ours:
            self.assertNotIn(b"made with suno", f.read_bytes())


if __name__ == "__main__":
    unittest.main()
