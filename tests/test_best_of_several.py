"""The nightly rebuild makes the day several times and keeps the best.

A day picked out of a hundred rehearsals is no use if the
station itself takes the first one it draws."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import auto_schedule
import day_score
import recent_airings
import series_library


class BestOfSeveral(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.recent, self.marks = Path(d.name, "recent.json"), Path(d.name, "progress.json")
        self.recent.write_text('{"/old.mp4": 1.0}')
        self.marks.write_text('{"Minder": 1}')
        self.recorded, self.began_with, self.n = [], [], 0
        for p in (mock.patch.object(recent_airings, "_path", return_value=self.recent),
                  mock.patch("series_info._progress_path", return_value=self.marks),
                  mock.patch.object(day_score, "faults", side_effect=lambda g, slots: slots[0]),
                  mock.patch.object(day_score, "score", side_effect=lambda f: f["points"]),
                  mock.patch.object(series_library, "load_library", side_effect=lambda: {"series": {}}),
                  mock.patch.object(series_library, "save_library",
                                    side_effect=lambda lib: self.recorded.extend(
                                        r["last_aired"]["episode"] for r in lib["series"].values()))):
            p.start()
            self.addCleanup(p.stop)

    def build(self, *points):
        def one():
            self.n += 1
            self.began_with.append((self.marks.read_text(), self.recent.read_text()))
            got = points[self.n - 1]
            self.marks.write_text(json.dumps({"Minder": 100 + self.n}))
            self.recent.write_text(json.dumps({f"/try{self.n}.mp4": 5.0}))
            series_library.record_airing("Minder", 1, 100 + self.n)
            if got is None:
                raise RuntimeError("no")
            return None, [{"points": got}]
        return one

    def state(self):
        return json.loads(self.marks.read_text())["Minder"], list(json.loads(self.recent.read_text()))

    def test_keeps_the_best_and_only_its_bookmarks(self):
        got = auto_schedule._best_build(self.build(4, 2, 9), 3, "friday")
        self.assertEqual(got, [{"points": 2}])
        self.assertEqual(self.state(), (102, ["/try2.mp4"]))
        self.assertEqual(self.recorded, [102])
        self.assertEqual(len(set(self.began_with)), 1, "every try starts from the same place")

    def test_stops_at_a_day_with_nothing_to_improve(self):
        auto_schedule._best_build(self.build(4, 0, 0), 3, "friday")
        self.assertEqual((self.n, self.state()[0]), (2, 102))

    def test_a_failed_try_does_not_cost_the_one_in_hand(self):
        self.assertEqual(auto_schedule._best_build(self.build(4, None), 5, "friday"), [{"points": 4}])
        self.assertEqual((self.state(), self.recorded), ((101, ["/try1.mp4"]), [101]))

    def test_a_failure_with_nothing_in_hand_leaves_everything_as_it_was(self):
        with self.assertRaises(RuntimeError):
            auto_schedule._best_build(self.build(None), 5, "friday")
        self.assertEqual((self.state(), self.recorded), ((1, ["/old.mp4"]), []))

    def test_no_further_try_once_the_time_is_up(self):
        clock = iter(range(0, 10000, 200))
        with mock.patch.object(auto_schedule.time, "monotonic", side_effect=lambda: next(clock)):
            auto_schedule._best_build(self.build(4, 4, 4, 4, 4), 5, "friday")
        self.assertEqual(self.n, 2)

    def test_the_button_on_the_panel_still_builds_once(self):
        auto_schedule._best_build(self.build(4, 0), 1, "friday")
        self.assertEqual((self.n, self.recorded), (1, [101]))


class Scoring(unittest.TestCase):
    def faults(self, *day, hours=None):
        slots = [{"time": t, "duration": d, "media": f"{secs}", "type": "programs"} for t, d, secs in day]
        gen = mock.Mock()
        gen._advert_rules.return_value = {"max_advert_seconds_per_hour": 420}
        gen.build_day_rundown.return_value = []
        gen._day_end_min.return_value = 26 * 60
        with mock.patch("duration_cache.get_duration", side_effect=lambda p, **k: float(p)), \
                mock.patch("scripts.advert_compliance.advert_rows", return_value=(hours or {}, [])):
            return day_score.faults(gen, slots)

    def test_a_tidy_day_scores_nothing(self):
        f = self.faults(("18:00", 28, 1500), ("18:30", 26, 1500), ("19:00", 30, 1500))
        self.assertEqual(day_score.score(f), 0)

    def test_gaps_over_four_minutes_and_a_third_cartoon_count(self):
        f = self.faults(("23:40", 10, 400), ("23:58", 7, 400), ("00:05", 7, 400), ("00:12", 30, 1500))
        self.assertEqual((f["gaps"], f["widest"], f["shorts"]), (4, 8, 1))

    def test_running_on_past_closing_time_counts(self):
        # Wednesday 30 December 2026: a 167 minute film at 00:43, closing time two o'clock.
        f = self.faults(("23:43", 60, 3500), ("00:43", 167, 9900))
        self.assertEqual(f["late"], 45)
        self.assertGreater(day_score.score(f), 10)
        self.assertEqual(self.faults(("23:43", 60, 3500), ("00:43", 100, 5900))["late"], 0)
        self.assertEqual(self.faults(("20:00", 30, 1700), ("23:50", 9, 500))["late"], 0)

    def test_an_hour_over_the_limit_outweighs_a_gap(self):
        over = day_score.score(self.faults(("18:00", 30, 1500), hours={18: 480}))
        gap = day_score.score(self.faults(("18:00", 30, 1500), ("18:40", 20, 1500)))
        self.assertGreater(over, gap)


if __name__ == "__main__":
    unittest.main()
