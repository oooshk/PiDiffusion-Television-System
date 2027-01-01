"""Music by the trackful: teletext, the openings, and fetching it."""
import unittest
from unittest import mock

import direct_playout
import download_queue
from direct_playout import DirectPlayout
from playout import opening


class Teletext(unittest.TestCase):
    def player(self):
        p = DirectPlayout.__new__(DirectPlayout)
        p._scanner = mock.Mock()
        p._scanner.get_eligible.return_value = [{"path": f"/m/{n}.mp3"} for n in "abcd"] + [{"path": None}]
        p._channel_allows = lambda f: f != "/m/d.mp3"
        p._safe_exists = lambda f: f != "/m/c.mp3"
        p.mpv = mock.Mock()
        return p

    def test_the_rest_of_the_folder_follows(self):
        self.assertEqual(self.player()._other_tracks("music", "/m/a.mp3"), ["/m/b.mp3"])

    def test_the_moment_between_two_tracks_is_not_the_end(self):
        p = self.player()
        with mock.patch.object(direct_playout.time, "sleep"):
            p.mpv.get.side_effect = [None, "/m/b.mp3"]
            self.assertFalse(p._music_gone(["/m/b.mp3"]))
            p.mpv.get.side_effect = [None, None]
            self.assertTrue(p._music_gone(["/m/b.mp3"]))
            p.mpv.get.side_effect = [None]
            self.assertTrue(p._music_gone([]))


class Opening(unittest.TestCase):
    def test_a_short_track_comes_round_again(self):
        run = mock.Mock(return_value="/x.wav")
        p = DirectPlayout.__new__(DirectPlayout)
        p._opening_run = run
        with mock.patch.object(opening.duration_cache, "get_duration", return_value=180.0):
            p._opening_sound(("/m/a.mp3", 0.0, -6.0), 210.0, 15.0)
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[cmd.index("-ss") + 1], "30.00")
        self.assertIn("-stream_loop", cmd)


class Links(unittest.TestCase):
    def test_one_video_opened_from_a_mix_is_one_video(self):
        for given, want in (
                ("https://m.youtube.com/watch?v=ApPCXX7R0Cc&list=RDApPCXX7R0Cc&start_radio=1&pp=oAcB",
                 "https://m.youtube.com/watch?v=ApPCXX7R0Cc"),
                ("https://youtu.be/4yrng06pkP8?list=RD4yrng06pkP8&t=5", "https://youtu.be/4yrng06pkP8?t=5")):
            self.assertEqual(download_queue.without_mix(given), want)

    def test_a_real_playlist_is_left_alone(self):
        for u in ("https://www.youtube.com/playlist?list=PLabc", "https://www.youtube.com/watch?v=x&list=PLabc",
                  "https://example.com/watch?v=x&list=RDx"):
            self.assertEqual(download_queue.without_mix(u), u)
