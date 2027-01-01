"""A programme stops for its adverts on the frame it is meant to, and not when somebody next
looks: PDNN had begun each next report before the break came (1 January 2027)."""
import threading
import time
import unittest

from direct_playout import DirectPlayout

LATE = 10 ** 9


class Player:
    """mpv with a clock four times too fast, which stops at `end` as the real one does."""
    def __init__(self, at, length=1000.0):
        self.base, self.t0, self.length, self.end, self.asked = at, time.monotonic(), length, None, []

    def _pos(self):
        return min(self.base + (time.monotonic() - self.t0) * 4, self.end or self.length, self.length)

    def get(self, name):
        pos = self._pos()
        return {"time-pos": pos, "path": "/news.mkv", "eof-reached": pos >= (self.end or self.length)}.get(name)

    def command(self, *a):
        if a[1] == "file-local-options/end":
            self.asked.append(a[2])
            self.end = None if a[2] == "none" else float(a[2])

    def seek_abs(self, s):
        self.base, self.t0 = s, time.monotonic()


class ExactCut(unittest.TestCase):
    def playout(self, at):
        p = DirectPlayout.__new__(DirectPlayout)
        p.mpv = Player(at)
        p.__dict__.update(_stop=threading.Event(), _hold_files=None, _overload_skip=None, _aston_tick=lambda: None)
        return p

    def test_it_stops_on_the_frame_and_stays_there(self):
        p = self.playout(519.0)
        self.assertTrue(p._play_part("/news.mkv", 522.84, LATE, "News"))
        time.sleep(0.2)                                     # most of a second of it, while the break is made ready
        self.assertAlmostEqual(p.mpv.get("time-pos"), 522.84, 2)
        self.assertEqual(p.mpv.asked, ["522.840"])

    def test_one_that_is_past_it_goes_straight_to_the_break(self):
        p = self.playout(530.0)
        t = time.monotonic()
        p._play_until(522.84, LATE)
        self.assertLess(time.monotonic() - t, 0.2)
        self.assertEqual(p.mpv.asked, [])

    def test_a_break_left_out_is_hopped_over_and_it_plays_on(self):
        p = self.playout(98.0)
        cuts = type("Cuts", (), {"hops_between": lambda self, a, b: [(100.0, 200.0)]})()
        p._play_hopping("/news.mkv", 98.0, 204.0, LATE, "News", cuts)
        self.assertEqual(p.mpv.asked, ["100.000", "none", "204.000"])
        self.assertAlmostEqual(p.mpv.get("time-pos"), 204.0, 2)


if __name__ == "__main__":
    unittest.main()
