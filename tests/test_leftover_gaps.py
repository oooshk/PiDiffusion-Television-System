"""What the hour ceiling takes out is put to use, and special days count as shown."""
import unittest
from datetime import date, timedelta
from unittest import mock

import duration_cache
import saved_sequences
import schedule_generator as sg
from tests.test_proper_breaks import RULES

FILES = {"/half": 1560.0, "/short": 420.0, "/long short": 1500.0, "/hour": 3000.0}


def length(path, probe=True, raw=False):
    return 30.0 if str(path).startswith("/ad") else FILES.get(path)


def slot(at, mins, media="/half", **k):
    return {"time": at, "duration": mins, "type": "programs", "title": media, "media": media,
            "junction_adverts": [], "gap_fill_adverts": [], **k}


SEQ = {"name": "next", "steps": [{"type": "blackout", "seconds": 1}, {"type": "advert_break"}]}


def gen(shorts=(), new=(), **rules):
    g = sg.TVScheduleGenerator(None)
    g._advert_rules = lambda: {**RULES, **rules}
    g._junction_wants_adverts = lambda t: True
    g._junction_split_estimate = lambda m: (60.0, 140.0)
    g._filler_source = lambda: "programs"
    g._get_media_with_metadata = lambda s: [{"path": p, "metadata": {}} for p in shorts]
    g._passes_rules = lambda *a, **k: True
    g._within_day_cap = lambda c, d: c
    g._get_day_advert_bag = lambda: None
    stock = list(new)

    def pick(bag, want, *a, **k):
        out = []
        while stock and 30 * (len(out) + 1) <= want:
            out.append(stock.pop(0))
        return out
    return g, mock.patch("playout.advert_planner.pick_adverts", side_effect=pick)


@mock.patch.object(saved_sequences, "sequence_for_moment", return_value=SEQ)
@mock.patch.object(duration_cache, "flush")
@mock.patch.object(duration_cache, "get_duration", side_effect=length)
class Shorts(unittest.TestCase):
    def test_a_short_goes_in_and_nothing_else_moves(self, *_):
        day = [slot("17:10", 60), slot("17:50", 30, junction_adverts=["/ad"] * 3, anchor="dir:x")]
        g, _p = gen(shorts=["/short", "/long short"])
        before = g._advert_hours(day)[0]
        self.assertAlmostEqual(before[17], 95, delta=3)
        self.assertEqual(g._shorts_into_gaps(day, "sunday"), 1)
        self.assertEqual([(s["time"], s["media"]) for s in day],
                         [("17:10", "/half"), ("17:37", "/short"), ("17:50", "/half")])
        self.assertEqual((day[0]["duration"], day[1]["duration"]), (27, 13))
        self.assertEqual((day[1]["no_breaks"], day[1]["gap_ads_capped"], day[1]["junction_adverts"]), (True, True, []))
        self.assertGreaterEqual(g._spare_before(day, 2), 0)
        self.assertEqual({h: round(s) for h, s in g._advert_hours(day)[0].items()},
                         {h: round(s) for h, s in before.items()})

    def test_what_is_left_after_a_short_is_not_opened_to_adverts(self, *_):
        day = [slot("17:10", 60), slot("17:50", 30, junction_adverts=["/ad"] * 3, anchor="dir:x")]
        g, _p = gen(shorts=["/short"])
        g._shorts_into_gaps(day, "sunday")
        self.assertFalse([r for r in g.build_day_rundown(day) if r.get("live_slot") is not None])

    def test_a_longer_short_replaces_one_that_leaves_a_gap(self, *_):
        FILES["/longer"] = 720.0
        day = [slot("19:00", 27), slot("19:27", 33, "/short", no_breaks=True, reconciled_filler=True, gap_fill_adverts=["/ad"] * 3),
               slot("19:45", 30)]
        g, _p = gen(shorts=["/short", "/longer"])
        self.assertEqual(g._shorts_into_gaps(day, "sunday"), 1)
        self.assertEqual([(s["time"], s["media"]) for s in day], [("19:00", "/half"), ("19:27", "/longer"), ("19:45", "/half")])
        self.assertEqual(day[1]["gap_fill_adverts"], ["/ad"] * 3)
        self.assertEqual(g._shorts_into_gaps(day, "sunday"), 0)

    def test_a_normal_gap_is_left_alone(self, *_):
        day = [slot("17:10", 30), slot("17:40", 30)]
        g, _p = gen(shorts=["/short"])
        self.assertEqual((g._shorts_into_gaps(day, "sunday"), len(day)), (0, 2))

    def test_an_unreadable_length_is_not_spare_time(self, *_):
        day = [slot("17:10", 60, "/unknown"), slot("18:10", 30)]
        g, _p = gen(shorts=["/short"])
        self.assertEqual((g._shorts_into_gaps(day, "sunday"), len(day)), (0, 2))

    def test_a_small_gap_never_gets_one_shown_lately(self, *_):
        day = [slot("17:10", 37), slot("17:45", 30, anchor="dir:x")]
        g, _p = gen(shorts=["/tiny one"])
        FILES["/tiny one"] = 200.0
        g._placed_paths = {"/tiny one"}
        self.assertEqual(g._shorts_into_gaps(day, "sunday"), 0)
        g._placed_paths = set()
        self.assertEqual(g._shorts_into_gaps(day, "sunday"), 1)

    def test_one_not_shown_lately_is_preferred(self, *_):
        FILES["/seen"] = 420.0
        for _ in range(8):
            day = [slot("17:10", 60), slot("17:50", 30, anchor="dir:x")]
            g, _p = gen(shorts=["/seen", "/short"])
            g._placed_paths = {"/seen"}
            g._shorts_into_gaps(day, "sunday")
            self.assertEqual(day[1]["media"], "/short")


@mock.patch.object(saved_sequences, "sequence_for_moment", return_value=SEQ)
@mock.patch.object(duration_cache, "get_duration", side_effect=length)
class Adverts(unittest.TestCase):
    def run_day(self, day, **k):
        g, patch = gen(**k)
        with patch:
            moves = g._adverts_to_gaps(day)
        return g, moves

    def test_a_gap_with_none_gets_a_proper_break(self, *_):
        day = [slot("17:05", 35), slot("17:40", 30)]
        g, moves = self.run_day(day, new=[f"/ad{i}" for i in range(20)])
        self.assertTrue(g._proper_break(day[1]["junction_adverts"], RULES))
        self.assertLessEqual(g._spots_airtime(day[1]["junction_adverts"]), RULES["break_max_seconds"])
        self.assertGreaterEqual(g._spare_before(day, 1), 0)

    def test_a_full_hour_shares_what_it_has(self, *_):
        day = [slot("17:00", 31), slot("17:31", 27, junction_adverts=[f"/ada{i}" for i in range(5)]),
               slot("17:58", 30, junction_adverts=[f"/adb{i}" for i in range(3)])]
        FILES["/tiny"], day[1]["media"] = 1200.0, "/tiny"
        cap = 8 * 32.0
        g, moves = self.run_day(day, new=[f"/adn{i}" for i in range(9)], max_advert_seconds_per_hour=cap)
        self.assertGreater(moves, 0)
        self.assertEqual(sum(len(s["junction_adverts"]) for s in day), 8, "moved, none added")
        self.assertGreater(len(day[2]["junction_adverts"]), 3)
        self.assertTrue(g._proper_break(day[1]["junction_adverts"], RULES))
        self.assertLessEqual(max(g._advert_hours(day)[0].values()), cap)

    def test_adverts_off_means_off(self, *_):
        day = [slot("17:05", 35), slot("17:40", 30)]
        self.assertEqual(self.run_day(day, new=["/ad"] * 9, enabled=False)[1], 0)
        self.assertEqual(day[1]["junction_adverts"], [])


class SpecialDays(unittest.TestCase):
    def test_a_programme_from_a_special_day_near_by_counts_as_shown(self):
        on = date(2026, 12, 27)
        dates = {(on - timedelta(days=n)).isoformat(): {"programs": [{"media": f"/{n}"}, {"type": "closedown"}]}
                 for n in (0, 2, 9)}
        g = sg.TVScheduleGenerator(None, avoid_repeat_days=7)
        with mock.patch("dated_schedules.load", return_value={"dates": dates}):
            self.assertEqual(g._special_day_keys(on), {"/2"})
            g.avoid_repeat_days = 0
            self.assertEqual(g._special_day_keys(on), set())


    def test_a_regular_show_passes_over_an_episode_just_shown(self):
        g = sg.TVScheduleGenerator(None)
        eps = [{"path": f"/show/{n}", "metadata": {}} for n in (1, 2, 3)]
        g._slot_run = lambda bases, source: eps
        g._slot_allows = lambda m: True
        with mock.patch("series_info.load_progress", return_value={}), mock.patch("series_info.mark_aired"), \
             mock.patch.object(duration_cache, "get_duration", return_value=1500.0):
            for special, want in ((set(), "/show/1"), ({"/show/1"}, "/show/2"), ({e["path"] for e in eps}, "/show/1")):
                g._special_keys = special
                self.assertEqual(g._pick_next_in_directory("/show", "programs")["path"], want)


class FilmSlot(unittest.TestCase):
    def test_a_fixed_film_may_change_but_a_cartoon_never_takes_its_place(self):
        lengths = {"film": 6000.0, "fits": 6380.0, "toon": 6370.0, "short": 3000.0, "more parts": 6380.0}
        for only, want in ((("toon",), "film"), (("fits", "toon"), "fits"), (("more parts",), "more parts")):
            g = sg.TVScheduleGenerator(None)
            g.daily_used_content = {"sunday": set()}
            g._advert_rules = dict
            g._anchor_guide_secs = lambda s, d: 40000.0 if s.get("anchor") else None
            g._get_media_with_metadata = lambda s: [
                {"path": p, "metadata": {"tags": ["film", "animation"] if p == "toon" else ["film"]}} for p in only]
            g._held_for_slot = lambda p, m: False
            g._can_air = lambda m, at: True
            g._watershed_violation = lambda meta, m: None
            g._passes_rules = lambda *a: True
            g._within_day_cap = lambda items, d: items
            g._get_program_title = lambda m, k: m["path"]
            g._banded_break_times = lambda p, t, r: [1.0, 2.0] if p == "more parts" else [1.0]
            day = [{"time": "21:00", "type": "films", "media": "film", "title": "Film", "anchor": "tag:film",
                    "banded_adverts": [["ad"]]},
                   {"time": "23:30", "type": "program", "media": "y", "anchor": "dir:y"}]
            with mock.patch("duration_cache.get_duration", side_effect=lambda p, **k: lengths.get(p)):
                g._swap_to_meet_anchor(day, 1, "sunday", 440.0)
            self.assertEqual(day[0]["media"], want)
            self.assertEqual(day[0]["banded_adverts"], [["ad"], []] if want == "more parts" else [["ad"]])


if __name__ == "__main__":
    unittest.main()
