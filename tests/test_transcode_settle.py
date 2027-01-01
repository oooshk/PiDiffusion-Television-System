import os
import signal
import subprocess
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path
from unittest import mock

import picture_guard
import transcode_queue as tq


class FakeProc:
    pid = 0

    def __init__(self, steps, clock):
        self.steps, self.clock, self.signals = steps, clock, []
        self.returncode = None

    def communicate(self, timeout=None):
        if self.steps[0] <= 0:
            self.returncode = 1
            return ("", "stopped for the test")
        self.steps[0] -= 1
        self.clock[0] += 5
        raise subprocess.TimeoutExpired("ffmpeg", timeout)

    def send_signal(self, sig):
        self.signals.append((self.clock[0], sig))

    def kill(self):
        self.steps[0] = 0


class ConversionWaitsForQuiet(unittest.TestCase):
    def run_with(self, loads, showing=True, picture=None, limit_minutes=100000, slow=False):
        """loads: list of (seconds, processors the station is using) spans, checked every 5 s."""
        seq = [l for secs, l in loads for _ in range(secs // 5)]
        clock = [0.0]
        steps = [len(seq)]
        proc = FakeProc(steps, clock)
        it = iter(seq)
        cfg = dict(tq.load_config(), max_load=1.5, resume_settle_minutes=5,
                   timeout_floor_minutes=limit_minutes, nice=0, threads=1, threads_closed=1, slow_by_day=slow, realtime_factor=1)
        self.pinned = []
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "film.mkv"
            src.write_bytes(b"x")
            with mock.patch.object(tq.subprocess, "Popen", return_value=proc), \
                 mock.patch.object(tq.time, "time", side_effect=lambda: clock[0]), \
                 mock.patch.object(tq, "_OtherWork", return_value=mock.Mock(cores=lambda: next(it, 0.5))), \
                 mock.patch.object(tq.os, "cpu_count", return_value=3), \
                 mock.patch.object(picture_guard, "showing", side_effect=lambda: showing if isinstance(showing, bool)
                                   else showing(clock[0]) if callable(showing) else clock[0] < showing[0]), \
                 mock.patch.object(picture_guard, "heavy", side_effect=lambda: bool(picture and picture[0] <= clock[0] < picture[1])), \
                 mock.patch.object(tq, "_shape", return_value={"fps": Fraction(24), "seconds": 60.0, "offset": 0.0,
                                                               "sound": True, "hdr": False}), \
                 mock.patch.object(tq._Governor, "_pin", side_effect=lambda pid, n: self.pinned.append(n)):
                self.result = tq.transcode(str(src), cfg)
        return [(t, "stop" if s == signal.SIGSTOP else "cont") for t, s in proc.signals]

    def test_resumes_only_after_five_quiet_minutes(self):
        got = self.run_with([(30, 4.0), (240, 1.0), (120, 1.0)])
        self.assertEqual([k for _, k in got], ["stop", "cont"])
        stop_t, cont_t = got[0][0], got[1][0]
        self.assertGreaterEqual(cont_t - stop_t, 300)

    def test_a_brief_dip_does_not_resume(self):
        got = self.run_with([(30, 4.0), (60, 1.0), (30, 2.0), (200, 1.0), (30, 2.0)])
        self.assertEqual([k for _, k in got], ["stop"])

    def test_pausing_again_soon_doubles_the_wait(self):
        got = self.run_with([(10, 4.0), (320, 1.0), (30, 4.0), (420, 1.0), (300, 1.0)])
        kinds = [k for _, k in got]
        self.assertEqual(kinds, ["stop", "cont", "stop", "cont"])
        self.assertGreaterEqual(got[3][0] - got[2][0], 600)

    def test_overnight_nothing_stops_it(self):
        self.assertEqual(self.run_with([(600, 4.0)], showing=False), [])

    def test_a_big_film_stops_it_however_little_else_there_is(self):
        got = self.run_with([(1200, 0.5)], picture=(60, 300))
        self.assertEqual([k for _, k in got], ["stop", "cont"])
        self.assertGreaterEqual(got[1][0], 600)

    def test_waiting_does_not_use_up_its_time(self):
        self.run_with([(2400, 0.5)], picture=(60, 1800), limit_minutes=20)
        self.assertEqual(self.result["error"], "stopped for the test")      # 5 minutes of work, 30 of waiting
        self.run_with([(2400, 0.5)], limit_minutes=20)
        self.assertIn("timed out", self.result["error"])

    def test_closedown_lets_it_go_on(self):
        got = self.run_with([(1200, 3.5)], showing=(100,))
        self.assertEqual([k for _, k in got], ["stop", "cont"])
        self.assertEqual(got[1][0], 100 + tq._CLOSED_AFTER)

    def test_the_moment_between_two_clips_is_not_closedown(self):
        # 08:00 on 2026-12-25: resumed in the break after a film, paused again at 08:02.
        got = self.run_with([(1200, 3.5)], showing=lambda t: not 100 <= t < 110)
        self.assertEqual([k for _, k in got], ["stop"])


    def test_by_day_it_goes_on_slowly_however_busy_the_station_is(self):
        self.assertEqual(self.run_with([(1200, 3.8)], slow=True), [])

    def test_slowly_or_not_it_still_stops_for_a_big_film(self):
        got = self.run_with([(1200, 3.8)], picture=(60, 300), slow=True)
        self.assertEqual([k for _, k in got], ["stop", "cont"])
        self.assertLessEqual(got[1][0], 300 + tq._AFTER_BIG + 5, "and goes on as soon as it is over")

    def test_by_day_lost_frames_still_mean_a_long_wait(self):
        with mock.patch.object(picture_guard.Watch, "struggling", side_effect=[False, True] + [False] * 999):
            got = self.run_with([(1200, 3.8)], slow=True)
        self.assertEqual([k for _, k in got], ["stop", "cont"])
        self.assertGreaterEqual(got[1][0] - got[0][0], 300)

    def test_frames_lost_while_waiting_for_a_big_film(self):
        with mock.patch.object(picture_guard.Watch, "struggling", side_effect=[False] * 20 + [True] + [False] * 999):
            got = self.run_with([(1200, 3.8)], picture=(60, 120), slow=True)
        self.assertEqual([k for _, k in got], ["stop", "cont"])
        self.assertGreaterEqual(got[1][0], 120 + 300)

    def test_one_processor_by_day_and_three_in_closedown(self):
        with mock.patch.object(tq.os, "cpu_count", return_value=4):
            g = tq._Governor(dict(tq._DEFAULTS), None)
            self.assertEqual((g._hands(False), g._hands(True)), (1, 3))
            self.assertEqual((g._cores(1), g._cores(3)), ([3], [1, 2, 3]))


class InPieces(unittest.TestCase):
    """Roger Rabbit was begun eleven times and lost at every restart (28 Dec 2026)."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.src = Path(d.name) / "film.mkv"
        self.src.write_bytes(b"original")
        self.cuts, self.stop_after = [], 99
        for p in (mock.patch.object(tq._Governor, "run", self._run),
                  mock.patch.object(tq, "_shape", side_effect=lambda s: {"fps": Fraction(24000, 1001), "seconds": 600.0,
                                                                         "offset": 0.021, "sound": True, "hdr": False}),
                  mock.patch.object(tq, "_verify", side_effect=lambda *a: self.verdict),
                  mock.patch("playout.asset_pipeline.probe_duration", return_value=2877 * 1001 / 24000)):
            p.start()
            self.addCleanup(p.stop)
        self.verdict = None

    def _run(self, cmd, timeout):
        if "concat" in cmd:
            self.listing = Path(cmd[cmd.index("concat") + 4]).read_text()
        elif len(self.cuts) >= self.stop_after:
            return "cancelled"
        else:
            self.cuts.append(float(cmd[cmd.index("-ss") + 1]))
        Path(cmd[-1]).write_bytes(b"new")
        return None

    def test_a_restart_costs_only_the_piece_in_hand(self):
        seen, cfg = [], dict(tq._DEFAULTS)
        self.stop_after = 2
        self.assertEqual(tq.transcode(str(self.src), cfg, on_progress=lambda *a: seen.append(a))["error"], "cancelled")
        self.assertEqual(self.src.read_bytes(), b"original")
        self.stop_after = 99
        self.assertTrue(tq.transcode(str(self.src), cfg, on_progress=lambda *a: seen.append(a))["ok"])
        self.assertEqual(seen, [(n, 5) for n in range(1, 6)])
        self.assertEqual(len(self.cuts), 5)
        frame = 1001 / 24000
        for k, at in enumerate(self.cuts):
            self.assertAlmostEqual(at, 0.021 + (k * 2877 - 0.25) * frame, places=5)
        self.assertEqual(self.listing.count("file "), 5)
        self.assertEqual(self.listing.count("duration "), 4)
        self.assertEqual(self.src.read_bytes(), b"new")
        self.assertEqual(sorted(p.name for p in self.src.parent.iterdir()), ["film.mkv", "film.mkv.pre-transcode"])

    def test_pieces_of_another_copy_or_other_settings_are_not_used(self):
        self.stop_after = 2
        tq.transcode(str(self.src), dict(tq._DEFAULTS))
        self.stop_after, self.cuts = 99, []
        self.assertTrue(tq.transcode(str(self.src), dict(tq._DEFAULTS, crf=23))["ok"])
        self.assertEqual(len(self.cuts), 5)

    def test_a_film_that_comes_out_wrong_is_left_alone_and_begun_again(self):
        self.verdict = "output has no sound"
        self.assertFalse(tq.transcode(str(self.src), dict(tq._DEFAULTS))["ok"])
        self.assertEqual([p.name for p in self.src.parent.iterdir()], ["film.mkv"])
        self.assertEqual(self.src.read_bytes(), b"original")


class WhoseTurn(unittest.TestCase):
    def test_the_awkward_ones_wait_behind_the_rest(self):
        queue = [{"path": p} for p in "abcde"]          # shortest first
        order = lambda tried, pieces={}: "".join(j["path"] for j in tq._in_turn(queue, tried, pieces))
        self.assertEqual(order({"a": 11, "b": 3, "c": 3, "d": 3, "e": 3}), "bcdea")
        self.assertEqual(order({"a": 2}), "bcdea")
        self.assertEqual(order({"a": 1}), "abcde")
        self.assertEqual(order({"a": 2}, {"d": [3, 60]}), "dbcea", "the one under way is finished first")
        self.assertEqual(order({"d": 2}, {"d": [3, 60]}), "abced", "unless it is stuck")

    def test_pieces_of_a_film_replaced_by_hand_are_cleared_away(self):
        with tempfile.TemporaryDirectory() as d:
            gone, waiting = Path(d) / "a.mkv", Path(d) / "b.mkv"
            for f in (gone, waiting):
                tq._work_dir(f).mkdir()
            away = "/not/mounted/c.mkv"
            with mock.patch.object(tq, "_save_status"):
                left = tq._drop_leftovers([{"path": str(waiting)}], {str(gone): [1, 9], str(waiting): [1, 9], away: [1, 9]})
            self.assertEqual(set(left), {str(waiting), away})
            self.assertEqual([p.name for p in Path(d).iterdir()], [".b.transcoding.pieces"])


class ItsOwnWorkDoesNotCount(unittest.TestCase):
    """From 2026-12-23 it was paused for the load it made itself, at every start."""

    def test_only_what_the_others_use(self):
        w = tq._OtherWork(1)
        # 4 processors, five seconds at a time (2000 ticks): two for the
        # conversion, half of one for the station.
        reads = iter([(i * 2000, i * 1250, i * 1000) for i in range(6)])
        with mock.patch.object(w, "_read", side_effect=lambda: next(reads)), \
                mock.patch.object(tq.os, "cpu_count", return_value=4):
            got = [w.cores() for _ in range(6)]
        self.assertEqual(got[:3], [None] * 3, "too soon to say")
        self.assertEqual(got[3:], [0.5] * 3)

    def test_it_reads_a_real_process(self):
        w = tq._OtherWork(os.getpid())
        total, busy, own = w._read()
        self.assertTrue(total > busy > 0 and own > 0)


if __name__ == "__main__":
    unittest.main()
