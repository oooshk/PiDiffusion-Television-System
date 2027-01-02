"""31 December 2026: Whizzbang closes at 19:26. Its whole goodnight began again each
time it was come back to, the logo stayed up over it, and the night's work, begun at
seven in the evening, ran the machine out of memory."""
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import direct_playout
import headroom
from direct_playout import DirectPlayout

CLOCK, GOODNIGHT, FADE = {"type": "card", "hold": 30}, {"type": "bumper", "path": "/g.mp4"}, {"type": "fade", "seconds": 2}
PAGES, SNOW = {"type": "teletext", "page": 399, "hold": 7200}, {"type": "standby", "mode": "static"}
STEPS = [CLOCK, GOODNIGHT, FADE, PAGES, SNOW]
SLOT = {"time": "19:26", "type": "closedown"}
LISTED = 19 * 3600 + 26 * 60


def player():
    p = DirectPlayout.__new__(DirectPlayout)
    p._stop, p._hold_files, p.mpv = threading.Event(), None, mock.Mock()
    p._channel_number, p._closedown_slot = 7, SLOT
    return p


class ComingBack(unittest.TestCase):
    def left(self, p, after, late=True, steps=STEPS):
        """What is left `after` seconds from its listed time."""
        p._joined_late = late
        with mock.patch.object(direct_playout, "_now_secs", lambda: LISTED + after), \
                mock.patch.object(direct_playout.time, "time", lambda: 1000.0 + after), \
                mock.patch.object(direct_playout.duration_cache, "get_duration", lambda f: 64.0):
            return p._sign_off_left(steps)

    def test_what_would_be_on_by_now(self):
        for after, first, count in ((40, "bumper", 4), (90, "fade", 3), (97, "teletext", 2), (3600, "teletext", 2), (7400, "standby", 1), (30000, "standby", 1)):
            with self.subTest(after):
                got = self.left(player(), after)
                self.assertEqual((got[0]["type"], len(got)), (first, count))

    def test_the_pages_keep_to_their_two_hours(self):
        self.assertAlmostEqual(self.left(player(), 3600)[0]["hold"], 7200 - (3600 - 96), delta=1)
        self.assertEqual(PAGES["hold"], 7200)               # the saved sequence is left alone

    def test_a_goodnight_that_began_late_is_counted_from_when_it_did(self):
        p = player()
        self.assertEqual(self.left(p, 900, late=False), STEPS)      # a film ran over: all of it
        self.assertEqual(self.left(p, 945)[0]["type"], "bumper")
        self.assertEqual(self.left(p, 1000)[0]["type"], "teletext")
        p._channel_number = 8                                       # another channel's is its own
        self.assertEqual(self.left(p, 1000)[0]["type"], "teletext")
        self.assertEqual(p._signed_off.keys(), {7})

    def test_after_midnight_it_is_counted_from_the_evening_before(self):
        """Channel 4, shut from 23:57 with two hours of teletext and then the test card,
        was still starting the teletext at seven in the morning (2 January 2027)."""
        def left(at, p=None, late=True, carried=True):
            p = p or player()
            p._closedown_slot = {"time": "00:00", "began": "23:57", "type": "closedown", "carried": True} if carried else {"time": "23:57"}
            p._joined_late, p._closedown_carried = late, carried
            with mock.patch.object(direct_playout, "_now_secs", lambda: int(at % 86400)), \
                    mock.patch.object(direct_playout, "datetime", mock.Mock(now=lambda: datetime(2027, 1, 1) + timedelta(seconds=at))), \
                    mock.patch.object(direct_playout.time, "time", lambda: 1000.0 + at), \
                    mock.patch.object(direct_playout.duration_cache, "get_duration", lambda f: 64.0):
                return p._sign_off_left(STEPS)
        midnight = 86400
        self.assertEqual(left(midnight + 7 * 3600), [SNOW])
        self.assertEqual(left(midnight + 7200), [SNOW])
        got = left(midnight + 3600)
        self.assertEqual(got[1:], [SNOW])
        self.assertAlmostEqual(got[0]["hold"], 7200 - (3780 - 96), delta=1)
        self.assertAlmostEqual(left(midnight, late=False)[0]["hold"], 7200 - (180 - 96), delta=1)     # watched over midnight
        p = player()                                                # a film ran over, and it began at 23:59
        self.assertEqual(left(midnight - 60, p, late=False, carried=False), STEPS)
        self.assertAlmostEqual(left(midnight + 3600, p)[0]["hold"], 7200 - (3660 - 96), delta=1)

    def test_pages_to_the_end_of_the_night_and_no_pages(self):
        self.assertEqual(self.left(player(), 9000, steps=[CLOCK, {"type": "teletext"}, SNOW])[0]["type"], "teletext")
        self.assertEqual(self.left(player(), 9000, steps=[CLOCK, {"type": "testcard"}]), [{"type": "testcard"}])


class Silent(unittest.TestCase):
    def test_pages_are_drawn_live_with_no_music(self):
        self.assertEqual(self.played("-"), (["/silence.m4a"], []))

    def test_the_station_s_own_two_tunes_take_turns_when_nothing_is_chosen(self):
        import teletext_config
        first, then = self.played("")
        self.assertEqual(sorted(first + then), teletext_config.our_music())
        self.assertEqual((len(first), len(then)), (1, 1))

    def played(self, music):
        p, loaded = player(), []
        p._scanner, p._scheduler = None, None
        p._live_teletext_specs = lambda step, cfg: [(100, 1)]
        p._clear_dog = p._reacquire_audio = p._wait_playing = lambda *a: None
        p._teletext_page_bgra = lambda *a: p._stop.set()
        p._safe_exists = lambda f: True
        p.mpv.get.return_value = None
        p.mpv.loadfile = loaded.append
        with mock.patch("teletext_config.load_teletext_config", return_value={"music_source": music}), \
                mock.patch("teletext.resolve_page", return_value={"rows": []}), \
                mock.patch.object(direct_playout, "_now_secs", lambda: LISTED), \
                mock.patch.object(direct_playout, "_silence", lambda: "/silence.m4a"):
            self.assertTrue(p._sustain_teletext_live(PAGES, LISTED + 60))
        return loaded, [c.args[1] for c in p.mpv.command.call_args_list if c.args[0] == "loadfile"]

    def test_silence_is_made_once(self):
        with TemporaryDirectory() as d, mock.patch.object(direct_playout, "_BLACKOUT_DIR", Path(d)):
            made = direct_playout._silence()
            self.assertTrue(made and Path(made).stat().st_size)
            with mock.patch.object(direct_playout.subprocess, "run", side_effect=AssertionError):
                self.assertEqual(direct_playout._silence(), made)


class NoLogo(unittest.TestCase):
    def shown(self, **gc):
        p, seen = player(), []
        p._graphics_config = lambda: gc
        p._restore_mute_osd = lambda: None
        p._dog_off = lambda: seen.append("off")
        p._set_dog_inner = lambda gc, *a, **k: seen.append("on")
        p._closed_until = lambda until: p._set_dog()
        p._hold_closedown(LISTED + 600)
        p._set_dog(programme=True)
        return seen

    def test_hidden_from_the_goodnight_and_back_for_the_programmes(self):
        self.assertEqual(self.shown(dog_hide_closedown=True), ["off", "off", "on"])

    def test_as_it_was_unless_asked(self):
        self.assertEqual(self.shown(), ["on", "on"])


class Memory(unittest.TestCase):
    def setUp(self):
        self.free, self.now = 3000, 0.0
        for a, k in (("_asked", {}), ("_begun", {}), ("_last", None)):
            self.enterContext(mock.patch.object(headroom, a, k))
        self.enterContext(mock.patch.object(headroom, "_memory", lambda: {"MemAvailable": self.free, "SwapFree": 0, "MemTotal": 3800}))
        self.enterContext(mock.patch.object(headroom.time, "monotonic", lambda: self.now))

    def ask(self, kind, at):
        self.now = at
        return headroom.may_start(kind)

    def test_one_at_a_time_and_in_turn(self):
        self.assertTrue(self.ask("conversion", 1000))
        self.assertFalse(self.ask("speech", 1010))          # begun, but not grown to its size yet
        self.free = 1900
        self.assertFalse(self.ask("speech", 1100))
        self.free = 3000                                    # that piece is done
        self.assertFalse(self.ask("conversion", 1150))      # the next waits: the other has been asking
        self.assertTrue(self.ask("speech", 1160))
        self.assertTrue(self.ask("conversion", 1300))

    def test_nobody_waits_for_one_that_stopped_asking(self):
        self.assertTrue(self.ask("conversion", 1000))
        self.assertFalse(self.ask("speech", 1010))
        self.assertTrue(self.ask("conversion", 1200))

    def test_a_smaller_machine_still_does_them(self):
        with mock.patch.object(headroom, "_memory", lambda: {"MemAvailable": 1300, "SwapFree": 0, "MemTotal": 1900}):
            self.assertTrue(headroom.enough())


if __name__ == "__main__":
    unittest.main()
