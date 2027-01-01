"""What a channel fills spare time with (gap_fill.py)."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import channels                                         # noqa: E402
import direct_playout                                   # noqa: E402
import gap_fill                                         # noqa: E402
from direct_playout import DirectPlayout                # noqa: E402


class Gap(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name)
        self.news = False
        for target, name, value in (
                (channels, "config_path", lambda f, n=None: str(self.tmp / f"{n}-{f}")),
                (channels, "config_write_path", lambda f: str(self.tmp / f"{channels.editing_number()}-{f}")),
                (channels, "current_number", lambda: 5), (channels, "get", lambda n=None: {"name": "Five"}),
                (gap_fill, "_news", lambda n: self.news),
                (gap_fill, "_look", lambda paths: [(self.long[Path(p).name], p) for p in paths])):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        gap_fill._found.clear()
        self.long = {"a.mp4": 60.0, "b.mp4": 100.0, "long.mp4": 900.0}
        for n in self.long:
            (self.tmp / n).write_bytes(b"x")

    def only(self, *names):
        return gap_fill.save({"with": "only", "paths": [str(self.tmp / n) for n in names]}, 5)

    def fill(self, secs):
        """What goes out in a gap of so long, as [(file, seconds)]."""
        p, self.now, out = DirectPlayout.__new__(DirectPlayout), 1000.0, []
        p._stop, p._hold_files, p._overrun_cover_until = mock.Mock(is_set=lambda: False), None, 0
        p._safe_exists, p._log_step_air = os.path.exists, lambda *a, **k: None
        p._play_slack_infill = lambda *a, **k: self.fail("something else was looked for")

        def play(f, until, max_seconds=None):
            long = min(self.long[Path(f).name], until - self.now, max_seconds)
            out.append((Path(f).name, round(long)))
            self.now += long
        p._load_and_hold = play
        with mock.patch.object(direct_playout, "_now_secs", lambda: int(self.now)), mock.patch.object(direct_playout.time, "monotonic", lambda: self.now), \
                mock.patch.object(direct_playout.time, "time", lambda: self.now):
            p._fill_slack_to(1000 + secs, [{"time": "10:00", "type": "programs"}], 0)
        self.player = p
        return out

    def test_as_it_always_was_until_told(self):
        self.assertEqual(gap_fill.load(5), {"with": "library", "paths": [], "usual": "library"})
        self.assertEqual(gap_fill.pieces(5), [])
        self.news = True
        self.assertEqual(gap_fill.load(5)["with"], "cards")

    def test_only_what_is_chosen_round_and_round_to_the_next_programme(self):
        self.only("a.mp4", "b.mp4")
        got = self.fill(400)
        self.assertEqual({f for f, _ in got}, {"a.mp4", "b.mp4"})
        self.assertEqual([f for f, _ in got[:4]], ["a.mp4", "b.mp4", "a.mp4", "b.mp4"])
        self.assertGreaterEqual(sum(s for _, s in got), 385)
        self.assertLessEqual(sum(s for _, s in got), 400)

    def test_one_too_long_is_cut(self):
        self.only("long.mp4")
        self.assertEqual(self.fill(300), [("long.mp4", 300)])
        self.assertEqual(self.player._now["title"], "long")

    def test_a_news_channel_shows_its_cards_and_no_programme(self):
        self.news = True
        from newsroom import studio
        with mock.patch.object(studio, "cards", lambda n: self.tmp / "b.mp4"):
            self.assertEqual({f for f, _ in self.fill(450)}, {"b.mp4"})
            self.assertEqual(self.player._now["title"], "Five")
            self.assertIsNone(self.player._pick_slack_short(1000))

    def test_no_programmes(self):
        gap_fill.save({"with": "none"}, 5)
        p = DirectPlayout.__new__(DirectPlayout)
        p._slack_candidates = lambda: self.fail("looked in the library")
        self.assertIsNone(p._pick_slack_short(1000))
        self.assertFalse(p._fill_as_chosen(2000))

    def test_a_filler_in_a_junction_is_one_of_those_chosen(self):
        self.only("a.mp4", "long.mp4")
        p = DirectPlayout.__new__(DirectPlayout)
        self.assertEqual(Path(p._pick_slack_short(1000)).name, "long.mp4")
        self.assertEqual(Path(p._pick_slack_short(300)).name, "a.mp4")

    def test_what_will_not_do(self):
        for bad in ({"with": "only", "paths": []}, {"with": "only", "paths": ["/no/such.mp4"]}, {"with": "anything"}, {"with": "cards"}, {"with": "only", "paths": "a"}):
            with self.assertRaises(ValueError):
                gap_fill.save(bad, 5)
        (self.tmp / "5-gap_fill.json").write_text("[1]")
        self.assertEqual(gap_fill.load(5)["with"], "library")

    def test_each_channel_has_its_own(self):
        self.only("a.mp4")
        self.assertEqual(gap_fill.load(6)["with"], "library")
        self.assertIn(gap_fill.FILE, channels.NOT_SHARED)
        self.assertEqual(json.loads((self.tmp / "5-gap_fill.json").read_text())["with"], "only")

    def test_a_folder_is_walked(self):
        mock.patch.stopall()
        import duration_cache
        (self.tmp / "sub").mkdir()
        for n in ("sub/c.mkv", "sub/.part-d.mkv", "notes.txt"):
            (self.tmp / n).write_bytes(b"x")
        with mock.patch.object(duration_cache, "get_duration", lambda f, **k: None if f.endswith("b.mp4") else 50.0):
            self.assertEqual([Path(f).name for _, f in gap_fill_look((str(self.tmp),))], ["a.mp4", "long.mp4", "c.mkv"])


gap_fill_look = gap_fill._look

if __name__ == "__main__":
    unittest.main()
