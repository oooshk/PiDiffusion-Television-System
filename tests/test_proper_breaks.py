"""A break is a proper one or it does not happen."""
import copy
import unittest
from unittest import mock

import duration_cache
import schedule_generator as sg

RULES = {"enabled": True, "within_programme_breaks": True, "break_target_seconds": 140,
         "break_min_seconds": 90, "break_max_seconds": 180, "min_adverts_per_break": 2,
         "min_advert_seconds": 8, "max_advert_seconds": 45, "max_advert_seconds_per_hour": 420,
         "min_part_minutes": 8, "blackout_seconds": 0,
         "breaks_by_duration": [{"max_minutes": 25, "breaks": 0}, {"max_minutes": 45, "breaks": 1},
                                {"max_minutes": 75, "breaks": 2}, {"max_minutes": 105, "breaks": 3}]}


def gen(**rules):
    g = sg.TVScheduleGenerator.__new__(sg.TVScheduleGenerator)
    g._advert_rules = lambda: {**RULES, **rules}
    g._real_break_points = lambda p: []
    g._junction_wants_adverts = lambda t: True
    return g


def length(path, probe=True, raw=False):
    return {"/ad": 30.0}.get(path, 1560.0 if "half" in str(path) else 3300.0)


def slot(at, mins, media="/half", **k):
    return {"time": at, "duration": mins, "type": "programs", "title": media, "media": media, **k}


@mock.patch.object(duration_cache, "get_duration", side_effect=length)
class Shares(unittest.TestCase):
    def test_a_quiet_hour_keeps_full_breaks(self, _):
        g = gen()
        s = g._break_shares([slot("10:00", 60, "/hour")], RULES, 140)
        self.assertEqual([s[(0, 0)], s[(0, 1)]], [140, 140])

    def test_a_busy_hour_is_shared_evenly(self, _):
        # Two half hours: a break in each, and one before each, all in one hour.
        s = gen()._break_shares([slot("10:05", 27), slot("10:32", 27)], RULES, 140)
        self.assertEqual({round(v) for v in s.values()}, {105})
        self.assertLessEqual(sum(s.values()), 420)

    def test_too_many_breaks_means_fewer_not_shorter(self, _):
        day = [slot("10:03", 18), slot("10:20", 18), slot("10:40", 18)]
        s = gen()._break_shares(day, RULES, 140)
        self.assertEqual(sorted({round(v) for v in s.values() if v} | {105}), [105])
        self.assertTrue(any(v == 0 for v in s.values()))
        self.assertTrue(all(v == 0 or v >= 90 for v in s.values()))
        self.assertTrue(all(s[(i, -1)] for i in range(3)), "the ends of programmes keep theirs")


@mock.patch.object(duration_cache, "get_duration", side_effect=length)
class Scraps(unittest.TestCase):
    def test_a_stray_advert_is_not_a_break(self, _):
        g = gen()
        day = [slot("10:00", 30, banded_adverts=[["/ad"]], junction_adverts=["/ad"], gap_fill_adverts=["/ad"] * 3)]
        self.assertEqual(g._drop_scraps(day, RULES), 1)
        self.assertEqual(day[0]["banded_adverts"], [[]])
        self.assertEqual(len(day[0]["gap_fill_adverts"]), 3, "with the junction's advert it is a proper run")

    def test_a_stray_advert_before_a_small_filler_goes_too(self, _):
        day = [slot("10:00", 5, no_breaks=True, gap_fill_adverts=["/ad"]), slot("10:06", 30, gap_fill_adverts=["/ad"])]
        self.assertEqual(gen()._drop_scraps(day, RULES), 1)
        self.assertEqual((day[0]["gap_fill_adverts"], day[0]["gap_ads_capped"]), ([], True))
        self.assertEqual(day[1]["gap_fill_adverts"], ["/ad"], "the rest of that run is drawn live")

    def test_a_break_never_booked_is_left_for_playout(self, _):
        day = [slot("10:00", 30, break_plan=[{"at": 700, "target": 140}])]
        self.assertEqual(gen()._drop_scraps(day, RULES), 0)
        self.assertNotIn("adverts", day[0]["break_plan"][0])


@mock.patch.object(duration_cache, "get_duration", side_effect=length)
class Trimming(unittest.TestCase):
    """The rundown is stood in for: every booked run, all in one hour."""
    def trim(self, day, cap):
        g = gen(max_advert_seconds_per_hour=cap)

        def rundown(slots):
            t, out = 36000.0, []
            for i, s in enumerate(slots):
                for kind, runs in (("junction", [s.get("junction_adverts") or []]),
                                   ("banded", s.get("banded_adverts") or [])):
                    for n, run in enumerate(runs):
                        out.append({"kind": "advert-break", "ads_ref": (kind, i, n), "start_secs": t, "dur": 0})
                        for _ in run:
                            out.append({"kind": "advert", "start_secs": t, "dur": 30.0})
                            t += 32
                        out.append({"kind": "programme", "start_secs": t, "dur": 1})
            return out
        g.build_day_rundown = rundown
        g._trim_to_hour_ceiling(day)
        return day

    def test_long_breaks_shrink_before_any_is_lost(self, _):
        day = self.trim([slot("10:00", 55, "/hour", junction_adverts=["/ad"] * 5, banded_adverts=[["/ad"] * 5, ["/ad"] * 4])], 330)
        n = [len(day[0]["junction_adverts"])] + [len(b) for b in day[0]["banded_adverts"]]
        self.assertTrue(all(x >= 3 for x in n), n)
        self.assertLessEqual(sum(n) * 31.7, 330)

    def test_then_a_whole_break_goes_and_none_is_blank_or_short(self, _):
        day = self.trim([slot("10:00", 55, "/hour", junction_adverts=["/ad"] * 3, banded_adverts=[["/ad"] * 3, ["/ad"] * 3])], 200)
        self.assertEqual([len(day[0]["junction_adverts"])] + [len(b) for b in day[0]["banded_adverts"]], [3, 3, 0])


@mock.patch.object(duration_cache, "get_duration", side_effect=length)
class NotTaken(unittest.TestCase):
    def test_the_listing_runs_the_programme_straight_through(self, _):
        g = sg.TVScheduleGenerator(None)
        g._advert_rules = lambda: dict(RULES)
        for extra in ({"banded_adverts": [[], []]}, {"break_plan": [{"at": 1100.0, "target": 140, "adverts": []}]}):
            rows = [r for r in g.build_day_rundown([slot("10:00", 60, "/hour", junction_adverts=[], **copy.deepcopy(extra))])
                    if r.get("path") == "/hour" or r.get("kind") == "break" or "part" in str(r.get("label")).lower()]
            self.assertEqual([r["kind"] for r in rows if r["kind"] in ("programme", "break")], ["programme"], extra)

    def test_one_of_two_breaks_not_taken_leaves_two_parts(self, _):
        g = sg.TVScheduleGenerator(None)
        g._advert_rules = lambda: dict(RULES)
        rows = g.build_day_rundown([slot("10:00", 60, "/hour", junction_adverts=[], banded_adverts=[[], ["/ad"] * 3])])
        self.assertEqual([r["label"][-6:] for r in rows if r["kind"] == "programme"], ["1 of 2", "2 of 2"])


if __name__ == "__main__":
    unittest.main()
