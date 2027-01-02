"""Junction clocks out of a pre-built reel (playout/clock_reel.py)."""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from playout import clock_reel  # noqa: E402


class EdlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="clock_reel_"))
        self.reel_dir = mock.patch.object(clock_reel, "REEL_DIR", self.tmp)
        self.reel_dir.start()
        self.reel_path = str(self.tmp / "reel,with comma.mp4")
        Path(self.reel_path).write_bytes(b"x")
        self.t0 = float(int(time.time()) - 20)
        self.reel = {"path": self.reel_path, "t0": self.t0, "secs": 120.0,
                     "face": clock_reel.face_key(4, "abc", False, True)}

    def tearDown(self):
        self.reel_dir.stop()

    def _segment(self, edl):
        line = Path(edl).read_text().strip().splitlines()[-1]
        start, length = line.rsplit(",", 2)[1:]
        return float(start), float(length)

    def test_offset_is_written_at_load_time(self):
        edl = clock_reel.make_edl(self.reel, 6.0)
        with mock.patch("time.time", return_value=self.t0 + 47.0):
            opts = clock_reel.prepare(edl)
        start, length = self._segment(edl)
        self.assertAlmostEqual(start, 47.0 + clock_reel._LOAD_LATENCY, places=2)
        self.assertEqual(length, 6.0)
        self.assertTrue(opts.startswith("hwdec=no,vf=%"))
        # The length-quoted graph is exactly as long as it says.
        n = int(opts.split("%")[1])
        self.assertEqual(len(opts.split("%", 2)[2]), n)

    def test_offset_clamped_to_the_reel(self):
        edl = clock_reel.make_edl(self.reel, 6.0)
        with mock.patch("time.time", return_value=self.t0 + 500.0):
            clock_reel.prepare(edl)
        self.assertEqual(self._segment(edl)[0], 114.0)
        with mock.patch("time.time", return_value=self.t0 - 30.0):
            clock_reel.prepare(edl)
        self.assertEqual(self._segment(edl)[0], 0.0)

    def test_edl_duration_is_the_hold(self):
        edl = clock_reel.make_edl(self.reel, 8.5)
        self.assertEqual(clock_reel.edl_duration(edl), 8.5)
        import duration_cache
        self.assertEqual(duration_cache.get_duration(edl), 8.5)

    def test_other_files_untouched(self):
        self.assertIsNone(clock_reel.prepare("/some/programme.mkv"))

    def test_covers(self):
        face = self.reel["face"]
        self.assertTrue(clock_reel.covers(self.reel, face, self.t0 + 10, self.t0 + 100))
        self.assertFalse(clock_reel.covers(self.reel, face, self.t0 - 1, self.t0 + 10))
        self.assertFalse(clock_reel.covers(self.reel, face, self.t0 + 10, self.t0 + 121))
        self.assertFalse(clock_reel.covers(self.reel, clock_reel.face_key(4, None, False, True),
                                           self.t0 + 10, self.t0 + 20))


class PlayoutTests(unittest.TestCase):
    """The junction's use of reels, with the build stubbed out."""

    def setUp(self):
        import direct_playout
        self.dp_mod = direct_playout
        self.dp = direct_playout.DirectPlayout.__new__(direct_playout.DirectPlayout)
        self.dp._channel_number = 4
        self.dp._channel_gen = 0
        self.dp._graphics_config = lambda: {}
        self.dp._junction_boundary_epoch = None
        import threading
        self.dp._junction_build_local = threading.local()
        self.dp._junction_next_title = None
        self.built = []
        self.tmp = Path(tempfile.mkdtemp(prefix="clock_reel_dp_"))
        self.p = mock.patch.object(clock_reel, "REEL_DIR", self.tmp)
        self.p.start()

        def fake_build(t0, seconds, *face, wanted=None):
            path = self.tmp / f"reel_{len(self.built)}.mp4"
            path.write_bytes(b"x")
            self.built.append((t0, seconds, face))
            return {"path": str(path), "t0": float(int(t0)), "secs": float(seconds),
                    "face": clock_reel.face_key(*face)}
        self.b = mock.patch.object(clock_reel, "build_reel", side_effect=fake_build)
        self.b.start()

    def tearDown(self):
        self.p.stop()
        self.b.stop()

    def test_primed_reel_is_used_without_building(self):
        face = self.dp._clock_face({}, "c4design")
        now = time.time()
        self.dp._build_clock_reel(face, now - 10, now + 200)
        self.assertEqual(len(self.built), 1)
        clip = self.dp._clock_reel_clip({"type": "card", "asset_id": "c4design"},
                                        template_id="c4design", card=True)
        self.assertTrue(clip.endswith(".edl"))
        self.assertEqual(len(self.built), 1)

    def test_cold_build_aims_its_first_tick_at_ready_time(self):
        with mock.patch("producer.clock_template_id", return_value=None):
            now = time.time()
            clip = self.dp._clock_reel_clip({"type": "clock", "seconds": 6})
        self.assertTrue(clip.endswith(".edl"))
        t0, seconds, face = self.built[0]
        self.assertGreater(t0, now + 3)
        self.assertGreaterEqual(seconds, 6 + 4)
        self.assertTrue(face[3], "second hand on by default")

    def test_card_reel_covers_its_airtime_before_the_ident(self):
        now = time.time()
        self.dp._junction_boundary_epoch = now + 300
        self.dp._clock_reel_clip({"type": "card", "asset_id": "c4design"},
                                 template_id="c4design", card=True)
        t0, seconds, _ = self.built[0]
        airs = now + 300 - 6 - self.dp._CLOCK_REEL_IDENT_GUESS
        self.assertLessEqual(t0, airs)
        self.assertGreaterEqual(t0 + seconds, airs + 6)

    def _shown_out(self, clip, at):
        """How wrong the clock is when `clip` goes out at `at`."""
        with mock.patch("time.time", return_value=at):
            return clock_reel.seconds_out(clip)

    def test_a_clock_behind_the_adverts_shows_its_own_time(self):
        """The opening of 27 December: made at 08:00:01, on at 08:02:17."""
        now = time.time()
        self.dp._junction_boundary_epoch = now - 1
        for lead in (55, 136, 180):
            self.dp._clock_reels = []
            self.dp._junction_build_local.airs = now + lead
            with mock.patch("producer.clock_template_id", return_value=None):
                clip = self.dp._clock_reel_clip({"type": "clock", "seconds": 6})
            for drift in (0, 10):
                self.assertLess(self._shown_out(clip, now + lead + drift), 1.0, (lead, drift))
            # Ready before its turn, at about a second a second.
            self.assertLessEqual(self.built[-1][1], lead - 10)

    def test_the_junction_tells_the_clock_when_its_turn_is(self):
        import contextlib
        import threading
        dp = self.dp
        told = {}

        def build(step):
            told[step["type"]] = getattr(dp._junction_build_local, "airs", None)
            return {"fade": ["f"], "advert_break": ["a", "b", "c"], "clock": ["k"]}[step["type"]]
        dp._stop, dp._hold_files, dp._fill_rendering_since = threading.Event(), None, None
        dp._junction_spots = 1
        for name, value in {"_with_bumper_roles": lambda st: st, "_build_sequence_step": build,
                            "_possibility_step_is_cold": lambda st: False,
                            "_estimate_seq_step_seconds": lambda st: 1.0,
                            "_voiceover_deadline": lambda b: contextlib.nullcontext(),
                            "_clear_hold_playback_state": lambda: None,
                            "_ensure_junction_holder": lambda *a, **k: None,
                            "_vo_clip_note": lambda f: "",
                            "_play_seq_part": lambda *a, **k: True, "mpv": mock.Mock()}.items():
            setattr(dp, name, value)
        secs = {"f": 0.5, "a": 30.0, "b": 40.0, "c": 50.0, "k": 6.0}
        now = time.time()
        with mock.patch.object(self.dp_mod, "_now_secs", return_value=100), \
                mock.patch.object(self.dp_mod.duration_cache, "get_duration", side_effect=lambda f: secs[f]):
            self.assertTrue(dp._run_junction_steps(
                "programme_junction", [{"type": "fade"}, {"type": "advert_break"}, {"type": "clock"}],
                4000, pre_resolved_adverts=["a", "b", "c"]))
        self.assertAlmostEqual(told["clock"] - now, 120.5 + 4 * dp._CLIP_CHANGEOVER_SECS, delta=3)

    def test_a_wrong_clock_is_left_out(self):
        import threading
        now = time.time()
        reel = {"path": str(self.tmp / "r.mp4"), "t0": now - 200, "secs": 10.0}
        clip = clock_reel.make_edl(reel, 6.0)
        self.assertGreater(clock_reel.seconds_out(clip), 100)
        self.assertEqual(clock_reel.seconds_out("/some/programme.mkv"), 0.0)
        self.dp._stop, self.dp._hold_files = threading.Event(), None
        self.dp._play_step_clip = mock.Mock()
        self.dp._log_step_air = mock.Mock()
        self.dp._seq_step_toured_live = None
        with mock.patch.object(self.dp_mod, "_now_secs", return_value=100):
            self.assertTrue(self.dp._play_seq_part(clip, None, {"type": "clock"}, 200))
            self.dp._play_step_clip.assert_not_called()
            self.assertTrue(self.dp._play_seq_part("/a.mp4", None, {"type": "card"}, 200))
            self.dp._play_step_clip.assert_called_once()

    def test_voiced_clock_is_held_for_its_line(self):
        now = time.time()
        self.dp._junction_boundary_epoch = now + 300
        self.dp._junction_next_title = "Roseanne"
        wav = self.tmp / "line.wav"
        import subprocess
        subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                        "-i", "sine=f=800:d=4", str(wav)], check=True)
        self.dp._safe_exists = lambda p: os.path.exists(p)
        self.dp._clock_vo_cache = {"key": ("Roseanne", int((now + 300) // 60)),
                                   "audio": str(wav), "secs": 4.0}
        clip = self.dp._clock_reel_clip({"type": "card", "asset_id": "c4design", "voice": "default"},
                                        template_id="c4design", card=True)
        self.assertEqual(clock_reel.edl_duration(clip), 1.0 + 4.0 + 1.0)
        self.assertIn("!new_stream", Path(clip).read_text())

    def test_long_hold_and_voiced_clock_keep_the_old_build(self):
        self.assertIsNone(self.dp._clock_reel_clip({"type": "clock", "seconds": 600}))
        self.assertIsNone(self.dp._clock_reel_clip({"type": "clock", "voiceover": "Goodnight"}))
        self.assertEqual(self.built, [])

    def test_ticking_can_still_be_turned_off(self):
        self.assertFalse(self.dp._clock_face({"show_seconds": False}, "x")[3])

    def test_loadfile_passes_the_clock_options(self):
        edl = clock_reel.make_edl({"path": str(self.tmp / "r.mp4"), "t0": time.time() - 5,
                                   "secs": 60.0}, 6.0)
        mpv = self.dp_mod.MpvIPC.__new__(self.dp_mod.MpvIPC) \
            if hasattr(self.dp_mod, "MpvIPC") else None
        if mpv is None:
            self.skipTest("mpv wrapper class not found")
        calls = []
        mpv.command = lambda *a: calls.append(a) or {"error": "success"}
        mpv._sub_delay_path = None
        mpv._sub_delay_base = 0.0
        mpv._sub_delay_base_path = None
        mpv._sub_delay = 0.0
        mpv._sid = "no"
        mpv._select_audio_track_for = lambda p: None
        mpv.loadfile(edl)
        load = [c for c in calls if c[0] == "loadfile"][0]
        self.assertEqual(load[1:3], (edl, "replace"))
        self.assertTrue(load[4].startswith("hwdec=no,vf="))


if __name__ == "__main__":
    unittest.main()
