import unittest
from unittest import mock

import direct_playout


def engine(sub_track):
    e = direct_playout.DirectPlayout.__new__(direct_playout.DirectPlayout)
    e.mpv = mock.Mock()
    e.mpv.get.side_effect = lambda p: sub_track if p == "current-tracks/sub" else None
    e._say = mock.Mock()
    return e


class SubtitleNotice(unittest.TestCase):
    def test_on_with_a_track(self):
        e = engine({"id": 1})
        e.set_subtitles(True)
        e._say.assert_called_once_with("Subtitles on", 3000, "")

    def test_on_during_adverts_explains_why_nothing_shows(self):
        e = engine(None)
        e.set_subtitles(True)
        text, _, hint = e._say.call_args[0]
        self.assertEqual(text, "Subtitles on")
        self.assertIn("None on this clip", hint)

    def test_off(self):
        e = engine({"id": 1})
        e.set_subtitles(False)
        e._say.assert_called_once_with("Subtitles off", 3000, "")


if __name__ == "__main__":
    unittest.main()
