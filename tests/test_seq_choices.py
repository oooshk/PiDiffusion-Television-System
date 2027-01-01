"""AND/OR between sequence steps, and the clock's own voice-over line."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import saved_sequences  # noqa: E402


CLOCK = {"type": "card", "asset_id": "clock", "or_next": True}
IDENT = {"type": "ident", "pick": "random"}


class ChoiceTests(unittest.TestCase):
    def test_and_plays_both(self):
        steps = [{"type": "fade"}, {"type": "card", "asset_id": "clock"}, IDENT]
        self.assertEqual(saved_sequences.resolve_choices(steps, "x"), steps)

    def test_or_plays_one(self):
        steps = [{"type": "fade"}, CLOCK, IDENT]
        out = saved_sequences.resolve_choices(steps, "x")
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0], {"type": "fade"})
        self.assertIn(out[1], (CLOCK, IDENT))

    def test_same_junction_same_pick(self):
        steps = [CLOCK, IDENT]
        picks = {saved_sequences.resolve_choices(steps, "seq|junction-1")[0]["type"] for _ in range(20)}
        self.assertEqual(len(picks), 1)

    def test_both_get_picked_across_junctions(self):
        steps = [CLOCK, IDENT]
        picks = {saved_sequences.resolve_choices(steps, f"seq|j{i}")[0]["type"] for i in range(40)}
        self.assertEqual(picks, {"card", "ident"})

    def test_a_run_of_ors_is_one_choice(self):
        a, b, c = {"type": "a", "or_next": True}, {"type": "b", "or_next": True}, {"type": "c"}
        out = saved_sequences.resolve_choices([a, b, c, {"type": "d"}], "s")
        self.assertEqual(len(out), 2)
        self.assertEqual(out[1], {"type": "d"})

    def test_sequence_for_moment_applies_the_choice(self):
        seq = {"id": "s1", "name": "x", "use_at": ["programme_junction"], "active": {},
               "steps": [CLOCK, IDENT]}
        orig = saved_sequences._load
        saved_sequences._load = lambda: [seq]
        try:
            saved_sequences.set_next_programme("Roseanne", (), start="21:30")
            a = saved_sequences.sequence_for_moment("programme_junction")
            b = saved_sequences.sequence_for_moment("programme_junction")
        finally:
            saved_sequences._load = orig
        self.assertEqual(len(a["steps"]), 1)
        self.assertEqual(a["steps"], b["steps"])
        self.assertEqual(len(seq["steps"]), 2, "the saved sequence itself is untouched")


class ClockLineTests(unittest.TestCase):
    def test_names_the_time_and_the_programme(self):
        from playout.continuity_script import clock_vo_line
        for _ in range(20):
            line = clock_vo_line("21:30", "Roseanne")
            self.assertIn("half past nine", line)
            self.assertIn("Roseanne", line)
            self.assertNotIn("{", line)

    def test_without_a_programme(self):
        from playout.continuity_script import clock_vo_line
        self.assertIn("ten o'clock", clock_vo_line("22:00"))


class VoicedEdlTests(unittest.TestCase):
    def test_voice_is_a_second_stream_chosen_at_load(self):
        import tempfile
        import time
        from unittest import mock
        from playout import clock_reel
        tmp = Path(tempfile.mkdtemp(prefix="clock_vo_"))
        with mock.patch.object(clock_reel, "REEL_DIR", tmp):
            edl = clock_reel.make_edl({"path": str(tmp / "reel.mp4"), "t0": time.time() - 10,
                                       "secs": 120.0}, 9.0, voice=str(tmp / "vo.wav"))
            opts = clock_reel.prepare(edl)
        body = Path(edl).read_text()
        self.assertEqual(body.count("!new_stream"), 2)
        self.assertTrue(opts.endswith(",aid=2"))
        self.assertEqual(clock_reel.edl_duration(edl), 9.0)


if __name__ == "__main__":
    unittest.main()
