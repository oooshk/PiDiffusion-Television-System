"""Background work stands aside while the picture is losing frames."""
import subprocess
import time
import unittest
from unittest import mock

import picture_guard as pg


class Player:
    """mpv, as far as the guard can see it."""
    def __init__(self, **now):
        self.now = {"path": "/m/film.mkv", "time-pos": 100.0, "frame-drop-count": 0, "width": 720, "height": 576,
                    "hwdec-current": "no", "pause": False, **now}
        self.mpv = self

    def get(self, prop):
        return self.now.get(prop)

    def play(self, secs, drops=0):
        self.now["time-pos"] += secs
        self.now["frame-drop-count"] += drops


class Guarded(unittest.TestCase):
    def setUp(self):
        self.p = Player()
        p = mock.patch.object(pg, "player", lambda: self.p)
        p.start()
        self.addCleanup(p.stop)


class Watching(Guarded):
    def after(self, watch, t, secs=3, drops=0):
        self.p.play(secs, drops)
        return watch.struggling(t)

    def test_lost_frames_that_can_be_seen(self):
        w = pg.Watch()
        self.assertFalse(w.struggling(100))
        self.assertFalse(self.after(w, 103, drops=1), "one now and then is nothing")
        self.assertTrue(self.after(w, 106, drops=42))
        self.assertFalse(self.after(w, 109))

    def test_a_new_file_or_a_seek_is_given_time_to_settle(self):
        w = pg.Watch()
        w.struggling(100)
        self.p.now.update({"path": "/m/advert.mp4", "time-pos": 1.0, "frame-drop-count": 30})
        self.assertFalse(w.struggling(103))
        self.assertFalse(self.after(w, 106, drops=30))
        self.assertFalse(self.after(w, 109, drops=30))
        self.assertTrue(self.after(w, 112, drops=30), "but not for ever")
        self.assertFalse(self.after(w, 115, secs=900, drops=30), "a seek")

    def test_no_player_is_no_reason_to_stop(self):
        for p in (None, lambda: None):
            with mock.patch.object(pg, "player", p):
                w = pg.Watch()
                self.assertFalse(w.struggling(100) or w.struggling(103) or pg.heavy())

    def test_a_big_film_decoded_in_software(self):
        self.assertFalse(pg.heavy())
        self.p.now.update(width=1920, height=800)
        self.assertTrue(pg.heavy())
        for change in ({"hwdec-current": "drm-copy"}, {"pause": True}, {"width": 1280, "height": 720}):
            with mock.patch.dict(self.p.now, change):
                self.assertFalse(pg.heavy(), change)

    def test_whether_anything_is_on(self):
        self.p._current_programme = self.p._tape_playing = None
        self.assertFalse(pg.showing(), "closedown")
        self.p._tape_playing = {"label": "Tape 1"}
        self.assertTrue(pg.showing())
        self.p._tape_playing, self.p._current_programme = None, {"title": "Porridge"}
        self.assertTrue(pg.showing())
        with mock.patch.object(pg, "player", None):
            self.assertTrue(pg.showing(), "no telling")

    def test_it_waits_longer_each_time_it_was_the_trouble(self):
        h, t, waits = pg.Hold(), 1000.0, []
        h.watch.struggling = lambda now: bad
        for _ in range(5):
            bad = True
            self.assertTrue(h.update(t))
            bad, start = False, t
            while h.update(t):
                t += 1
            waits.append(t - start)
            t += 5
        self.assertEqual(waits, [45, 90, 180, 360, 360])
        t, bad = t + 600, True
        h.update(t)
        self.assertEqual(h._steady, pg.STEADY_SECS, "a fresh trouble much later is not held against it")


class Running(Guarded):
    def setUp(self):
        super().setUp()
        for k, v in (("SAMPLE_SECS", 0.05), ("STEADY_SECS", 0.4)):
            p = mock.patch.object(pg, k, v)
            p.start()
            self.addCleanup(p.stop)

    def test_what_it_did_and_said(self):
        r = pg.run(["sh", "-c", "echo out; echo err 1>&2; sleep 0.2; exit 3"], 5)
        self.assertEqual((r.returncode, r.stdout, r.stderr), (3, "out\n", "err\n"))

    def test_too_long_is_stopped_children_and_all(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            pg.run(["sh", "-c", "sleep 61.73 & wait"], 0.3)
        self.assertEqual(subprocess.run(["pgrep", "-f", "sleep 61.73"], capture_output=True).stdout, b"")

    def test_frozen_while_frames_are_lost_then_finished(self):
        bad, held = [True], []
        with mock.patch.object(pg.Watch, "struggling", lambda self, now=None: bad[0]):
            def on_hold(h):
                held.append((h, time.monotonic()))
                bad[0] = False
            # Half a second of work in a limit of one: the time frozen is not counted.
            r = pg.run(["sh", "-c", "for i in 1 2 3 4 5; do sleep 0.1; echo $i; done"], 1.0, on_hold=on_hold)
        self.assertEqual(r.stdout.split(), list("12345"))
        self.assertEqual([h for h, _ in held], [True, False])
        self.assertGreaterEqual(held[1][1] - held[0][1], 0.35)

    def test_waiting_for_a_big_film_to_end(self):
        self.p.now.update(width=1920, height=1080)
        told = []

        def on_hold(h):
            told.append(h)
            self.p.now.update(width=720, height=576)
        pg.wait(light_only=True, on_hold=on_hold)
        self.assertEqual(told, [True, False])
        self.p.now.update(width=1920, height=1080)
        pg.wait(on_hold=self.fail)                              # only asked about the picture
        pg.wait(light_only=True, stop=lambda: True)             # the night is over

    def test_kept_to_the_last_processors(self):
        with mock.patch("os.cpu_count", return_value=4), mock.patch("shutil.which", return_value="/usr/bin/taskset"):
            self.assertEqual(pg.pinned(["x"], 1), ["taskset", "-c", "3", "x"])
            self.assertEqual(pg.pinned(["x"], 2), ["taskset", "-c", "2,3", "x"])
            self.assertEqual(pg.pinned(["x"], 4), ["x"])


if __name__ == "__main__":
    unittest.main()
