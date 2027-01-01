"""The Rundown follows what is actually on: playout stamps when what is on
screen changed, and programme rows say where in the file they start."""
import time
import unittest
from unittest import mock

from direct_playout import DirectPlayout


class NowSinceTests(unittest.TestCase):
    def test_assigning_now_stamps_the_time(self):
        p = DirectPlayout.__new__(DirectPlayout)
        p._now = {"title": "Break", "type": "break"}
        t0 = p.__dict__["_now_since"]
        self.assertAlmostEqual(t0, time.time(), delta=1)
        time.sleep(0.01)
        p._now = {"title": "Film", "type": "film"}
        self.assertGreater(p.__dict__["_now_since"], t0)
        self.assertEqual(p._now["title"], "Film")

    def test_live_position_reads_the_file_position_for_a_programme(self):
        p = DirectPlayout.__new__(DirectPlayout)
        p._now = {"title": "Film", "type": "film"}
        p._hold_files = None
        p.is_offair = lambda: False
        p.mpv = mock.Mock(last_file="/f/x.mkv")
        p.mpv.get.return_value = 1234.5
        r = p.live_position()
        self.assertEqual((r["kind"], r["file"], r["position"]), ("film", "/f/x.mkv", 1234.5))

    def test_no_position_during_a_break(self):
        p = DirectPlayout.__new__(DirectPlayout)
        p._now = {"title": "Mid", "type": "break"}
        p._hold_files = None
        p.is_offair = lambda: False
        p.mpv = mock.Mock(last_file="/ads/a.mp4")
        self.assertIsNone(p.live_position()["position"])
        p.mpv.get.assert_not_called()


class PartOffsetTests(unittest.TestCase):
    def test_parts_carry_where_they_start_in_the_file(self):
        from schedule_generator import TVScheduleGenerator
        slots = [{"time": "21:00", "duration": 60, "type": "films", "title": "Film",
                  "media": "/f/x.mkv",
                  "break_plan": [{"at": 1200.0, "target": 120, "adverts": ["/a.mp4"]},
                                 {"at": 2400.0, "target": 120, "adverts": ["/a.mp4"]}]},
                 {"time": "22:10", "duration": 30, "type": "programs", "title": "Next",
                  "media": "/f/y.mkv"}]
        with mock.patch("duration_cache.get_duration", return_value=3300.0):
            items = TVScheduleGenerator(None).build_day_rundown(slots)
        parts = [i for i in items if i.get("kind") == "programme" and i.get("path") == "/f/x.mkv"]
        self.assertEqual([p.get("media_start") for p in parts], [0.0, 1200.0, 2400.0])


if __name__ == "__main__":
    unittest.main()
