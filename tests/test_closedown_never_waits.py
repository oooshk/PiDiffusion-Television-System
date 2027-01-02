"""A closedown never sits on a blank screen for something slow (TVS, 2 January 2027)."""
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import continuity_tts as tts
import direct_playout
from direct_playout import DirectPlayout
from playout import clock_reel, film_window


def player():
    p = DirectPlayout.__new__(DirectPlayout)
    p._channel_number, p._channel_gen, p._graphics_config = 3, 0, lambda: {}
    p._junction_build_local, p._stop, p._hold_files, p.mpv = threading.local(), threading.Event(), None, mock.Mock()
    p._holder_pick, p._holders, p._testcards = None, {}, {}
    p._clear_hold_playback_state = lambda *a: None
    p._ensure_junction_holder = mock.Mock()
    p._safe_exists = lambda f: True
    p._with_silent_audio = lambda f: f
    return p


class AsItIsMade(unittest.TestCase):
    def run_it(self, makes, p=None):
        """`makes`: {step: (seconds to make, clips)}. What was shown, and when."""
        p, shown, began = p or player(), [], time.monotonic()

        def make(step, _depth=0):
            secs, clips = makes[step["type"]]
            time.sleep(secs)
            return clips
        p._build_sequence_step = make
        p._play_sign_off_part = lambda f, *a: shown.append((f, time.monotonic() - began)) or True
        p._sustain_step_to = lambda f, *a: shown.append(("held " + f, time.monotonic() - began))
        with mock.patch.object(direct_playout.duration_cache, "get_duration", return_value=1.0):
            p._play_sign_off([{"type": t} for t in makes], 24 * 3600, "x")
        return p, shown

    def test_the_clock_does_not_wait_for_the_anthem(self):
        _p, shown = self.run_it({"card": (0, ["clock"]), "bumper": (1.2, ["anthem"]), "standby": (0, ["end"])})
        self.assertEqual([f for f, _ in shown], ["clock", "anthem", "held end"])
        self.assertLess(shown[0][1], 0.8)

    def test_one_that_cannot_be_made_is_passed_over(self):
        _p, shown = self.run_it({"card": (0, []), "bumper": (0, ["anthem"]), "standby": (0, [])})
        self.assertEqual([f for f, _ in shown], ["anthem", "held anthem"])
        p, shown = self.run_it({"card": (0, []), "standby": (0, [])})
        self.assertEqual((shown, p._sign_off_aired), ([], False))

    def test_the_blank_screen_gives_way_to_the_card(self):
        p = player()
        p.mpv.get.return_value = "/blank.mp4"
        self.run_it({"card": (0.8, ["clock"]), "standby": (0, ["end"])}, p)
        p._ensure_junction_holder.assert_not_called()
        p._testcards = {3: "/card.mp4"}
        self.run_it({"card": (0.8, ["clock"]), "standby": (0, ["end"])}, p)
        p._ensure_junction_holder.assert_called()


class Anthem(unittest.TestCase):
    STEP = {"type": "bumper", "path": "/film.mp4", "window": True}

    def test_on_air_the_film_is_shown_as_it_is_until_its_window_is_made(self):
        p = player()
        p._junction_build_local.airs = time.time()
        p._keep_closedowns_ready = mock.Mock()
        with mock.patch.object(film_window, "ensure") as make, mock.patch.object(film_window, "ready") as ready:
            ready.return_value = None
            self.assertEqual(p._build_sequence_step_raw(self.STEP), ["/film.mp4"])
            p._keep_closedowns_ready.assert_called_once_with(now=True)
            ready.return_value = "/framed.mp4"
            self.assertEqual(p._build_sequence_step_raw(self.STEP), ["/framed.mp4"])
            make.assert_not_called()

    def test_made_ahead_for_every_channel_that_closes(self):
        p, here = player(), []
        with tempfile.TemporaryDirectory() as d:
            for n in (3, 4, 9):
                Path(d, f"{n}").write_text('{"monday": [{"type": "%s"}]}' % ("program" if n == 9 else "closedown"))
            p._testcard_file = lambda n: here.append(("card", n)) or f"/card{n}"
            with mock.patch("channels.list_channels", return_value=[{"number": n} for n in (9, 4, 3)]), \
                    mock.patch("channels.config_path", side_effect=lambda f, n: f"{d}/{n}"), \
                    mock.patch("picture_guard.wait") as steady, \
                    mock.patch("saved_sequences.sequence_for_moment", return_value={"steps": [self.STEP]}), \
                    mock.patch.object(film_window, "ready", return_value=None), \
                    mock.patch.object(film_window, "ensure") as make:
                p._keep_closedowns_ready()
                p._keep_ready_job.join(5)
                p._keep_closedowns_ready()          # looked at a moment ago
                p._keep_ready_job.join(5)
        self.assertEqual(here, [("card", 3), ("card", 4)], "the one that is on first; the news never closes")
        self.assertEqual(steady.call_count, 2)
        make.assert_called_with("/film.mp4", spare=True)
        self.assertEqual(p._testcards, {3: "/card3", 4: "/card4"})


class Clock(unittest.TestCase):
    def test_a_clock_for_a_channel_since_left_is_stopped(self):
        p, got = player(), []
        slow = [sys.executable, "-c", "import time; time.sleep(30)"]
        real = clock_reel._run_while
        with tempfile.TemporaryDirectory() as d, mock.patch.object(clock_reel, "REEL_DIR", Path(d)), \
                mock.patch.object(clock_reel, "_run_while", side_effect=lambda cmd, t, wanted: real(slow, t, wanted)):
            first = threading.Thread(target=lambda: got.append(p._build_clock_reel((9, None, False, True), 0, 60)))
            began = time.monotonic()
            first.start()
            time.sleep(0.3)
            p._channel_gen += 1
            self.assertIsNone(p._build_clock_reel((3, None, False, True), 0, 60, patience=1.5))
            first.join(5)
        self.assertEqual(got, [None])
        self.assertLess(time.monotonic() - began, 6)

    def test_the_goodnight_goes_on_without_one_that_is_late(self):
        p = player()
        p._junction_build_local.signing_off = True
        p._junction_build_local.airs = time.time()
        p._goodnight_vo = lambda: None
        p._build_clock_reel = mock.Mock(return_value=None)
        with mock.patch("producer.clock_template_id", return_value=None):
            self.assertEqual(p._build_sequence_step_raw({"type": "clock", "seconds": 30}), [])
        self.assertEqual(p._build_clock_reel.call_args.kwargs, {"patience": p._CLOCK_PATIENCE_SECS})


class Lines(unittest.TestCase):
    def test_those_for_a_channel_since_left_are_given_up(self):
        p, got, done = player(), [], threading.Event()

        def work():
            try:
                got.append(tts._acquire_when_steady(tts.PRIORITY_BACKGROUND, None, "x"))
            finally:
                done.set()
        self.assertTrue(tts._acquire_synth(tts.PRIORITY_BACKGROUND, None))      # somebody else's is being made
        try:
            queued = len(tts._synth_queue)
            p._prime_thread(work, "prime-test")
            time.sleep(0.3)
            self.assertEqual(len(tts._synth_queue), queued + 1)
            p._channel_gen += 1
            tts.look_again()
            self.assertTrue(done.wait(3))
            self.assertEqual((got, len(tts._synth_queue)), ([], queued))
        finally:
            tts._release_synth()

    def test_one_that_is_still_wanted_gets_its_turn(self):
        p, got, done = player(), [], threading.Event()

        def work():
            got.append(tts._acquire_when_steady(tts.PRIORITY_BACKGROUND, None, "x"))
            tts._release_synth()
            done.set()
        p._prime_thread(work, "prime-test")
        self.assertTrue(done.wait(3))
        self.assertEqual(got, [True])


if __name__ == "__main__":
    unittest.main()
