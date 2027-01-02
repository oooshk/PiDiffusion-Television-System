"""Watershed after midnight, unrated films, fixed slots, advert limits,
nightly retry and conversions under load (December 2026 assessment)."""
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import auto_schedule
import direct_playout
import rules_engine as R
import transcode_queue as tq
from direct_playout import DirectPlayout
from playout import advert_planner as ap
from schedule_generator import TVScheduleGenerator, _HourAdvertBudget

RULES = [{"when": "rating", "rating": r, "action": "only_after_time", "time": "21:00"}
         for r in ("15", "18")]


def at(h, m=0):
    return h * 60 + m


class Watershed(unittest.TestCase):
    def test_adult_ratings_by_hour(self):
        for rating in ("15", "18"):
            for when, ok in ((at(5), False), (at(5, 30), False), (at(10), False), (at(20, 59), False),
                             (at(21), True), (at(22), True), (at(0, 30), True), (at(4, 59), True),
                             (24 * 60 + 30, True)):
                self.assertEqual(R.watershed_ok(rating, when, RULES), ok, (rating, when))

    def test_items_own_watershed(self):
        self.assertTrue(R.watershed_ok(None, at(1), RULES, "after_21"))
        self.assertFalse(R.watershed_ok(None, at(12), RULES, "after_21"))
        self.assertFalse(R.watershed_ok(None, at(0, 30), RULES, "before_19"))
        self.assertTrue(R.watershed_ok(None, at(18), RULES, "before_19"))

    def test_unrated_film_waits_for_nine(self):
        film = {"tags": ["film"], "rating": None, "watershed": "any_time"}
        self.assertIsNotNone(R.watershed_reason(film, at(14), RULES))
        self.assertIsNone(R.watershed_reason(film, at(21), RULES))
        self.assertIsNone(R.watershed_reason(film, at(1), RULES))
        self.assertIsNone(R.watershed_reason({**film, "rating": "PG"}, at(14), RULES))
        self.assertIsNone(R.watershed_reason({**film, "watershed": "before_19"}, at(14), RULES))
        self.assertIsNone(R.watershed_reason({"tags": ["comedy"]}, at(14), RULES))

    def test_childrens_filler(self):
        toon = {"tags": ["Cartoon"]}
        self.assertTrue(R.childrens_too_late(toon, at(22, 42)))
        self.assertTrue(R.childrens_too_late(toon, at(0, 50)))
        self.assertFalse(R.childrens_too_late(toon, at(16)))
        self.assertFalse(R.childrens_too_late({"tags": ["drama"]}, at(23)))


class FixedSlots(unittest.TestCase):
    def setUp(self):
        self.items = [
            {"path": "/a", "filename": "a", "metadata": {"tags": ["news"], "rating": "15"}},
            {"path": "/b", "filename": "b", "metadata": {"tags": ["news"], "rating": "PG"}},
            {"path": "/c", "filename": "c", "metadata": {"tags": ["news"]}},
        ]
        g = self.g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        g._get_media_with_metadata = lambda s: self.items
        g._gen_day_name = None
        g._anchor_room_secs = 3600
        self.progress, self.lengths = {}, {"/a": 600, "/b": None, "/c": 1200}
        for p in (mock.patch("series_info.load_progress", side_effect=lambda: self.progress),
                  mock.patch("series_info.mark_aired",
                             side_effect=lambda k, s, e: self.progress.update({k: {"season": s, "episode": e}})),
                  mock.patch("rules_engine.load_rules", return_value=RULES),
                  mock.patch("duration_cache.get_duration",
                             side_effect=lambda p, **k: self.lengths.get(p))):
            p.start()
            self.addCleanup(p.stop)

    def test_tag_slot_respects_ratings_and_unknown_length_never_fits(self):
        self.g._anchor_now_min = at(18)
        self.assertEqual(self.g._pick_next_by_tag("news", "s")["path"], "/c")
        self.assertEqual(self.progress["tag:news"]["episode"], 2)     # place in the WHOLE list

    def test_tag_slot_late(self):
        self.g._anchor_now_min = at(22)
        self.assertEqual(self.g._pick_next_by_tag("news", "s")["path"], "/a")

    def test_nothing_allowed_leaves_the_slot(self):
        self.g._anchor_now_min = at(18)
        self.items = self.items[:1]
        self.assertIsNone(self.g._pick_next_by_tag("news", "s"))

    def test_directory_slot(self):
        self.g._anchor_now_min = at(18)
        self.g._slot_run = lambda bases, source: self.items[:1]
        self.assertIsNone(self.g._pick_next_in_directory("/x", "s"))
        self.g._slot_run = lambda bases, source: self.items
        self.assertEqual(self.g._pick_next_in_directory("/x", "s")["path"], "/c")   # /b unmeasured


class BookedAdverts(unittest.TestCase):
    def pick(self, lengths, ceiling, times=1, **kw):
        bag = ap.AdvertBag([{"path": p} for p in lengths])
        with mock.patch.object(ap, "_spot_secs", side_effect=lambda p: lengths[p]):
            return [ap.pick_adverts(bag, ceiling, 45, min_spot_secs=8, max_plays=3, **kw)
                    for _ in range(times)]

    def test_no_stings_and_changeovers_counted(self):
        lengths = {"sting.mp4": 3.1, **{f"Brand{i} - x.mp4": 30.0 for i in range(9)}}
        for _ in range(20):
            got = self.pick(lengths, 140)[0]
            self.assertNotIn("sting.mp4", got)
            self.assertLessEqual(sum(lengths[p] + ap.SPOT_CHANGEOVER_SECS for p in got), 140.75)
            self.assertEqual(len(got), 4)

    def test_daily_limit(self):
        runs = self.pick({"Only - one.mp4": 30.0}, 60, times=8)
        self.assertEqual(sum(len(r) for r in runs), 3)


class ClosestFiller(unittest.TestCase):
    def test_a_gap_gets_the_filler_that_nearly_fills_it(self):
        lengths = {f"s{i}": 180 for i in range(12)} | {"long": 540, "near": 500, "over": 900}
        g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        g.daily_used_content = {"monday": set()}
        g._filler_source = lambda: "programs"
        g._get_media_with_metadata = lambda s: [{"path": p, "metadata": {}} for p in lengths]
        g._passes_rules = lambda *a, **k: True
        g._within_day_cap = lambda c, d: c
        g._note_show_aired = lambda *a: None
        g._programme_slot_minutes = lambda secs, **k: int(-(-secs // 60))
        with mock.patch("duration_cache.get_duration", side_effect=lambda p, **k: lengths[p]), \
             mock.patch("duration_cache.flush"), mock.patch("duration_cache.memo_stat", return_value=None):
            got = {g._pick_short_filler("monday", 600, 10, closest=True)[0]["path"] for _ in range(2)}
        self.assertEqual(got, {"long", "near"})


class ReconciledGap(unittest.TestCase):
    """A 20-minute hole, a 150 s junction ahead of every programme."""
    def fill(self, minutes, files):
        g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        g._junction_sequence_seconds = lambda m, moment="programme_junction": 150.0
        g._junction_ident_seconds = lambda: 10.0
        g._pick_gap_programme = lambda *a: None
        def pick(day, at_min, room, closest=False):
            fits = [f for f in files if -(-(f + 10) // 60) <= room]
            return ({"path": max(fits)}, 0) if fits else None
        g._pick_short_filler = pick
        g._filler_source = lambda: "programs"
        g._episode_fields = lambda m: {}
        g._get_program_title = lambda m, t: "x"
        out = []
        with mock.patch("duration_cache.get_duration", side_effect=lambda p, **k: float(p)):
            used = g._fill_reconciled_gap(out, "monday", 36000, 36000 + minutes * 60)
        return used, out

    def test_the_closest_fit_is_placed_not_refused(self):
        used, out = self.fill(20, list(range(240, 1200, 30)))
        self.assertTrue(out)
        self.assertGreater(used, 13 * 60)
        self.assertLessEqual(used, 20 * 60 - 180)       # the fixed slot's own junction is kept

    def test_no_room_places_nothing(self):
        self.assertEqual(self.fill(6, [240, 300]), (0.0, []))


class EveryFixedSlot(unittest.TestCase):
    def test_all_the_gaps_of_a_day_are_tried_once(self):
        """Six fixed slots, each with a gap ahead; only three used to be tried."""
        g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        progs = [{"time": "09:00", "duration": 30, "type": "programs", "title": "open"}]
        progs += [{"time": f"{h}:00", "duration": 40, "type": "programs", "title": f"fixed {h}",
                   "anchor": True, "guide_time": f"{h}:00"} for h in range(10, 16)]
        g._anchor_guide_secs = lambda s, d: (int(s["guide_time"][:2]) * 3600.0 if s.get("anchor") else None)
        g._slot_air_seconds = lambda s, a, b: s["duration"] * 60.0
        g._retime_in_place = lambda p, d: None
        g._report_unmeasurable = lambda *a: None
        tried = []
        def fill(out, day, start, until):
            if out:                              # the first pass, which only closes the day up
                return 0.0
            tried.append(until)
            out.append({"time": f"{int(start // 3600)}:{int(start % 3600 // 60):02d}", "duration": 5,
                        "type": "programs", "title": "filler"})
            return 300.0
        g._fill_reconciled_gap = fill
        g._reconcile_day_timings(progs, "monday")
        self.assertEqual(sorted(tried), [h * 3600.0 for h in range(10, 16)])
        self.assertEqual(sum(p["title"] == "filler" for p in progs), 6)


class AdvertHoursAfterRetiming(unittest.TestCase):
    def test_the_last_word_is_a_trim_on_the_final_times(self):
        g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        for left, want in (([0], ["trim"]), ([2, 0], ["trim", "time", "trim"]),
                           ([1] * 9, ["trim", "time"] * 3 + ["trim"])):
            calls, left = [], list(left)
            g._trim_to_hour_ceiling = lambda p: (calls.append("trim"), left.pop(0))[1]
            g._reconcile_day_timings = lambda p, d: calls.append("time")
            g._settle_advert_hours([], "monday")
            self.assertEqual(calls, want)

    def test_an_overfull_hour_is_trimmed_and_counted(self):
        g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        g._advert_rules = lambda: {"max_advert_seconds_per_hour": 60}
        slot = {"junction_adverts": ["a", "b", "c", "d"]}
        def rundown(programs):
            yield {"kind": "advert-break", "ads_ref": ("junction", 0, 0), "start_secs": 0, "dur": 0}
            for i, _ in enumerate(programs[0]["junction_adverts"]):
                yield {"kind": "advert", "start_secs": i * 30, "dur": 28.0}
        g.build_day_rundown = rundown
        self.assertEqual(g._trim_to_hour_ceiling([slot]), 2)
        self.assertEqual(slot["junction_adverts"], ["a", "b"])
        self.assertEqual(g._trim_to_hour_ceiling([slot]), 0)
        # Trimmed in the very last round it was reported as still over, on days
        # with no hour over the limit (29 December 2026).
        for rounds, says in ((2, False), (1, True)):
            slot["junction_adverts"], g._HOUR_TRIM_ROUNDS = ["a", "b", "c", "d"], rounds
            with mock.patch("schedule_generator.logger") as log:
                g._trim_to_hour_ceiling([slot])
            self.assertEqual(log.warning.called, says)


class HoursPastMidnight(unittest.TestCase):
    def test_the_last_hour_of_the_night_is_held_to_the_limit_on_its_own(self):
        g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        g._advert_rules = lambda: {"max_advert_seconds_per_hour": 60}
        slots = [{"junction_adverts": ["a", "b"]}, {"junction_adverts": ["c", "d", "e"]}]
        def rundown(programs):
            for n, s in enumerate(programs):            # 00:10 tonight's list, then 00:10 after midnight
                yield {"kind": "advert-break", "ads_ref": ("junction", n, 0), "start_secs": 600, "dur": 0,
                       "day_offset": n}
                for i, _ in enumerate(s["junction_adverts"]):
                    yield {"kind": "advert", "start_secs": 600 + i * 30, "dur": 28.0, "day_offset": n}
        g.build_day_rundown = rundown
        self.assertEqual(g._trim_to_hour_ceiling(slots), 1)
        self.assertEqual([s["junction_adverts"] for s in slots], [["a", "b"], ["c", "d"]])


class OnTomorrow(unittest.TestCase):
    def test_after_midnight_it_is_the_coming_morning(self):
        from datetime import datetime
        day = direct_playout.DirectPlayout._tomorrow_day
        self.assertEqual(day(datetime(2026, 12, 24, 1, 24)), "thursday")    # Christmas Eve, not Christmas Day
        self.assertEqual(day(datetime(2026, 12, 23, 23, 50)), "thursday")
        self.assertEqual(day(datetime(2026, 12, 24, 6, 0)), "friday")


class NoBreaksMeansNone(unittest.TestCase):
    def test_a_filler_is_not_listed_with_breaks_it_never_gets(self):
        for flag, want in ((True, 0), (False, 1)):
            g = TVScheduleGenerator(None)
            g._banded_break_times = lambda *a: [600.0]
            with mock.patch("duration_cache.get_duration", return_value=1200.0):
                rows = g.build_day_rundown([
                    {"time": "10:00", "type": "programs", "title": "Filler", "media": "/x/f.mp4", "duration": 20,
                     "no_breaks": flag},
                    {"time": "10:30", "type": "programs", "title": "Next", "media": "/x/n.mp4", "duration": 20,
                     "no_breaks": True}])
            self.assertEqual(sum(r.get("label") == "Mid-programme ad break" for r in rows), want)


class LiveDrawInAFullHour(unittest.TestCase):
    def test_open_time_is_closed_to_adverts_before_a_booked_spot_goes(self):
        g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        g._advert_rules = lambda: {"max_advert_seconds_per_hour": 60}
        slot = {"junction_adverts": ["a", "b"]}
        def rundown(programs):
            s = programs[0]
            if not s.get("gap_ads_capped"):
                yield {"kind": "advert", "live_slot": 0, "start_secs": 0, "dur": 50.0}
            yield {"kind": "advert-break", "ads_ref": ("junction", 0, 0), "start_secs": 60, "dur": 0}
            for i, _ in enumerate(s["junction_adverts"]):
                yield {"kind": "advert", "start_secs": 60 + i * 30, "dur": 28.0}
        g.build_day_rundown = rundown
        self.assertEqual(g._trim_to_hour_ceiling([slot]), 1)
        self.assertTrue(slot["gap_ads_capped"])
        self.assertEqual(slot["junction_adverts"], ["a", "b"])


class SwapToMeetAFixedSlot(unittest.TestCase):
    LENGTHS = {"old": 1500.0, "fits": 1880.0, "over": 1990.0, "short": 1700.0, "late": 1885.0, "parts": 1870.0,
               "used": 1882.0}

    def swap(self, gap=440.0, only=None, cuts=1, slot=None):
        g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        g.source_map, g.daily_used_content = {}, {"monday": {"old", "used"}}
        g._advert_rules = dict
        g._anchor_guide_secs = lambda s, d: 40000.0 if s.get("anchor") else None
        g._get_media_with_metadata = lambda s: [{"path": p, "metadata": {"p": p}} for p in self.LENGTHS
                                                if only is None or p in only]
        g._held_for_slot = lambda p, m: False
        g._watershed_violation = lambda meta, m: "after nine" if meta["p"] == "late" else None
        g._passes_rules = lambda *a: True
        g._within_day_cap = lambda items, d: items
        g._note_show_aired = lambda *a: None
        g._get_program_title = lambda m, k: m["path"].title()
        g._banded_break_times = lambda p, t, r: [1.0] * (2 if p == "parts" else cuts)
        progs = [{"time": "09:00", "type": "programs", "media": "x", "anchor": True},
                 {"time": "10:00", "type": "programs", "media": "old", "title": "Old",
                  "break_plan": [{"at": 700, "adverts": ["ad1", "ad2"]}], **(slot or {})},
                 {"time": "11:00", "type": "programs", "media": "y", "anchor": True}]
        with mock.patch("duration_cache.get_duration", side_effect=lambda p, **k: self.LENGTHS.get(p)):
            return g._swap_to_meet_anchor(progs, 2, "monday", gap), progs, g

    def test_the_run_up_ends_on_time_and_keeps_its_adverts(self):
        done, progs, g = self.swap()
        self.assertTrue(done)
        self.assertEqual((progs[1]["media"], progs[1]["title"]), ("fits", "Fits"))
        self.assertEqual(progs[1]["banded_adverts"], [["ad1", "ad2"]])
        self.assertNotIn("break_plan", progs[1])
        self.assertEqual(g.daily_used_content["monday"], {"fits", "used"})

    def test_nothing_suitable_changes_nothing(self):
        for only in (["over"], ["short"], ["late"], ["parts"], ["used"], []):
            done, progs, _ = self.swap(only=only)
            self.assertFalse(done, only)
            self.assertEqual(progs[1]["media"], "old")

    def test_fixed_slots_and_small_gaps_are_left_alone(self):
        self.assertFalse(self.swap(slot={"anchor": True})[0])
        self.assertFalse(self.swap(gap=100.0)[0])


class FilmEndsNearTheNextSlot(unittest.TestCase):
    def pick(self, minutes, room=114):
        g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        g._gen_day_name, g._anchor_room_secs = "monday", (room * 60.0 if room else None)
        g.source_map, g.daily_used_content = {}, {"monday": set()}
        g._put_back = lambda day, paths, keep: self.back.append((sorted(paths), keep))
        self.back = []
        draws = iter([({"path": str(m), "metadata": {"rating": "15"}}, m * 60.0) for m in minutes] + [None] * 20)
        g._pick_media_fitting = lambda *a: next(draws)
        return (g._pick_film_for_slot({}, 21 * 60) or {}).get("path")

    def test_a_better_fit_is_worth_another_draw(self):
        self.assertEqual(self.pick([90, 95, 101, 112]), "101")
        self.assertEqual(self.pick([90, 98, 95]), "98")         # none ends close: the longest
        self.assertEqual(self.pick([90, 112], room=None), "90")  # nothing fixed follows
        self.assertIsNone(self.pick([40, 50]))


class RejectedDraws(unittest.TestCase):
    def gen(self):
        g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        g.daily_used_content = {"monday": {"earlier"}}
        g._show_key = lambda p: "films"
        g._programme_slot_minutes = lambda secs, start_min=None: secs // 60
        order = iter(["a", "b", "earlier", "c", "d"])
        def draw(source, kind, day, now):
            p = next(order)
            g.daily_used_content[day].add(p)
            g._note_show_aired(day, p)
            return {"path": p}
        g._get_media_for_slot = draw
        return g

    def test_only_the_film_that_was_chosen_counts_as_used(self):
        g = self.gen()
        lengths = {"a": 9000, "b": 9000, "earlier": 9000, "c": 5400, "d": 5400}
        with mock.patch("duration_cache.get_duration", side_effect=lambda p, **k: lengths[p]):
            got = g._pick_media_fitting("films", "films", "monday", 720, 100)
        self.assertEqual(got[0]["path"], "c")
        self.assertEqual(g.daily_used_content["monday"], {"earlier", "c"})
        self.assertEqual(g._day_cap_state("monday")["films"], 1)

    def test_a_repeat_beats_an_empty_slot_when_the_rest_are_barred(self):
        g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        g.daily_used_content = {"monday": set()}
        media = [{"path": "seen", "metadata": {"rating": "PG"}}, {"path": "unrated", "metadata": {}}]
        g._get_media_with_metadata = lambda s: media
        g._slot_sized = lambda items, *a: items
        g._within_day_cap = lambda items, d: items
        g._recently_used, g._placed_paths = {"seen"}, set()
        g._watershed_violation = lambda meta, m: None if meta.get("rating") else "no rating"
        g._passes_rules = lambda *a: True
        g.copy_ready_only, g.film_genre_distribution, g._anchored_tags_lower = False, {}, set()
        g._anchored_dirs, g._repeat_dirs = [], set()
        g._note_show_aired = lambda *a: None
        with mock.patch("transcode_queue.load_config", return_value={}):
            self.assertEqual(g._get_media_for_slot("films", "films", "monday", 720)["path"], "seen")
        # One film nobody has seen, but this machine cannot play it.
        media[1]["metadata"] = {"rating": "PG"}
        g.daily_used_content = {"monday": set()}
        with mock.patch("transcode_queue.load_config", return_value={"enabled": True}), \
             mock.patch("transcode_queue.needs_transcode", side_effect=lambda p, **k: p == "unrated"):
            self.assertEqual(g._get_media_for_slot("films", "films", "monday", 720)["path"], "seen")

        # Late at night, the children's programme gives way.
        media[0]["metadata"], media[1]["metadata"] = {"rating": "PG", "tags": ["kids"]}, {"rating": "PG"}
        g._recently_used, g.daily_used_content = set(), {"monday": set()}
        with mock.patch("transcode_queue.load_config", return_value={}):
            self.assertEqual(g._get_media_for_slot("films", "films", "monday", 25 * 60 + 42)["path"], "unrated")

    def test_modern_films_wait_until_nine_when_asked(self):
        g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        films = [{"path": f"/m/{n}.mp4", "metadata": {"rating": "PG"}} for n in
                 ("Goldfinger (1964)", "Noah (2014)", "2001 A Space Odyssey (1968)", "No Year")]
        with mock.patch("auto_schedule.load_auto_generate_config", return_value={"modern_films_from": 0}):
            self.assertIs(g._modern_films_late(films), films)
        with mock.patch("auto_schedule.load_auto_generate_config", return_value={"modern_films_from": 2000}):
            got = g._modern_films_late(films)
        for when, wanted in ((at(14), [True, False, True, True]), (at(21), [True] * 4)):
            self.assertEqual([R.watershed_reason(m["metadata"], when, RULES) is None for m in got], wanted)
        self.assertNotIn("watershed", films[1]["metadata"], "the library record is left as it is")

    def test_two_cartoons_in_a_row_then_a_programme(self):
        g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        lengths = {"toon1": 420, "toon2": 480, "show": 1500, "toon3": 400}
        items = [{"path": p} for p in lengths]
        listing = [{"media": "show"}, {"media": "toon1"}]
        with mock.patch("duration_cache.get_duration", side_effect=lambda p, **k: lengths.get(p)), \
                mock.patch("rules_engine.restricted_tag", return_value="kids, cartoon"):
            for ends_with, wanted in ((listing[:1], 4), (listing, 4), (listing + [{"media": "toon2"}], 1),
                                      (listing + [{"media": "toon2"}, {"type": "closedown"}], 4)):
                g._shorts_so_far = g._shorts_at_end(ends_with)
                self.assertEqual(len(g._slot_sized(items, "programs", "thursday", at(15))), wanted, ends_with)
            # Nothing but cartoons to choose from: better another than a hole.
            g._shorts_so_far = 5
            self.assertEqual(len(g._slot_sized(items[:2], "programs", "thursday", at(15))), 2)

    def test_a_forced_repeat_is_the_one_longest_off_air(self):
        g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        g._placed_paths = {"used this week"}
        with mock.patch("recent_airings.last_seen", side_effect={"a": 50.0, "b": 10.0}.get):
            got = g._longest_off_air([{"path": p} for p in ("a", "b", "used this week")], keep=1)
        self.assertEqual([m["path"] for m in got], ["b"])


class InformationFilmsAreExtendedAdverts(unittest.TestCase):
    """Will it know PIFs are extended adverts, not features?"""

    class Scanner:
        sources = {"PIFs": {"type": "advert", "tags": ["PIF"]}, "adverts": {"type": "advert", "tags": []},
                   "programs": {"type": "program", "tags": ["pif"]}}

        def get_eligible(self, name, *a, **k):
            return [{"path": {"PIFs": "charley", "adverts": "reel", "programs": "feature"}[name]}]

    def test_only_an_advert_source_tagged_pif_counts(self):
        import playout.advert_planner as ap
        self.assertEqual(ap.pif_paths(self.Scanner()), {"charley"})

    def test_a_long_one_fits_a_break_where_a_long_advert_does_not(self):
        import playout.advert_planner as ap
        for path, want in (("charley", ["charley"]), ("reel", [])):
            with mock.patch.object(ap, "_spot_secs", return_value=90.0):
                self.assertEqual(ap.pick_adverts(ap.AdvertBag([{"path": path}], {"charley"}), 140, 45), want)
        self.assertEqual((ap.spot_limit(45, True), ap.spot_limit(45, False), ap.spot_limit(0, True)), (120.0, 45, 0))

    def test_the_player_agrees(self):
        p = direct_playout.DirectPlayout.__new__(direct_playout.DirectPlayout)
        p._pif_paths = lambda: ["charley"]
        self.assertEqual((p._spot_limit("charley", 45), p._spot_limit("reel", 45)), (120.0, 45))


class LiveAdverts(unittest.TestCase):
    NOW = datetime(2026, 12, 22, 18, 40)

    def setUp(self):
        self.p = p = DirectPlayout.__new__(DirectPlayout)
        p._channel_number, p._junction_spots, p._junction_spots_aired = 3, 0, set()
        p._safe_exists = lambda path: True
        self.n = 0
        p._draw_advert = self.draw
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return LiveAdverts.NOW
        for m in (mock.patch.object(direct_playout, "datetime", Clock),
                  mock.patch.object(direct_playout.duration_cache, "get_duration",
                                    side_effect=lambda path, **k: 3.1 if "sting" in path else 10.0)):
            m.start()
            self.addCleanup(m.stop)
        self.rules = {"break_target_seconds": 140, "max_advert_seconds": 45, "min_advert_seconds": 8,
                      "max_advert_plays_per_day": 3, "max_advert_seconds_per_hour": 420}

    def draw(self):
        self.n += 1
        return {"path": f"B{self.n} - x.mp4" if self.n % 2 else f"sting{self.n} - x.mp4"}

    def air(self, seconds, end=None):
        with mock.patch.object(direct_playout.duration_cache, "get_duration",
                               return_value=seconds - self.p._CLIP_CHANGEOVER_SECS):
            self.p._charge_hour("booked", end)

    def test_live_draw_stops_at_the_hours_allowance(self):
        self.air(400)
        got = self.p._pick_break_adverts(self.rules)
        self.assertEqual(len(got), 1)                      # 20 s left: one 11.7 s spot
        self.assertFalse([p for p in got if "sting" in p])
        self.air(20)
        self.assertEqual(self.p._pick_break_adverts(self.rules), [])
        self.assertTrue(self.p._pick_break_adverts(self.rules, by_hand=True))

    def test_other_channel_and_other_hour_do_not_count(self):
        self.air(420, datetime(2026, 12, 22, 17, 59))
        self.p._channel_number = 4
        self.air(420)
        self.p._channel_number = 3
        self.assertEqual(self.p._hour_advert_room(self.rules), 420)

    def test_a_restart_does_not_start_the_hour_again(self):
        self.pifs(1)
        at = lambda h, m: datetime(2026, 12, 22, h, m).timestamp()
        ad = lambda ts, path="ad.mp4", ch=3, kind="advert": {"ts": ts, "kind": kind, "path": path, "channel": ch, "duration": 10.0}
        log = [ad(at(4, 0)), ad(at(9, 0)), ad(at(18, 5)), ad(at(18, 6)), ad(at(18, 7), "pif0.mp4"),
               ad(at(18, 8), ch=4), ad(at(18, 9), kind="program")]
        with mock.patch("playout_log.events_between", side_effect=lambda a, b: [e for e in log if a <= e["ts"] < b]):
            self.p._recall_adverts()
        self.assertAlmostEqual(self.p._hour_advert_room(self.rules), 420 - 2 * 11.7, places=1)
        self.assertEqual((self.p._plays_today("ad.mp4"), self.p._plays_today("pif0.mp4")), (3, 1))
        self.assertEqual(self.p._channel_number, 3)

    def test_a_gap_leaves_the_booked_breaks_their_time(self):
        """00:34 on 2026-12-28: three minutes of adverts, then the junction's two and a break's two."""
        self.pifs(0)
        slots = [{"time": "18:45", "junction_adverts": ["x"] * 10, "break_plan": [{"adverts": ["y"] * 10}]},
                 {"time": "19:30", "junction_adverts": ["z"] * 30}]
        self.air(120)
        # 420 less 120 gone, 117 at the junction to come and 117 inside the programme
        self.assertAlmostEqual(self.p._spare_advert_room(self.rules, slots, -1), 66, delta=1)
        self.assertLessEqual(len(self.p._gap_adverts(self.rules, slots, -1, 0)), 5)
        self.p._junction_spots_aired = {"x"}            # its own have been: only the programme's are to come
        self.assertGreater(self.p._spare_advert_room(self.rules, slots, -1), 160)
        self.air(280)
        self.assertEqual(self.p._gap_adverts(self.rules, slots, -1, 0), [])

    def test_a_spot_over_the_hour_is_split(self):
        self.air(30, datetime(2026, 12, 22, 18, 0, 10))
        hours = {k[1].hour: round(v, 1) for k, v in self.p._ad_ledger()["hours"].items()}
        self.assertEqual(hours, {17: 20.0, 18: 10.0})

    def pifs(self, n):
        class Scanner:
            sources = {"PIFs": {"type": "advert", "tags": ["PIF"]}, "adverts": {"type": "advert", "tags": []}}
            def get_eligible(self, name):
                return [{"path": f"pif{i}.mp4"} for i in range(n)] if name == "PIFs" else [{"path": "ad.mp4"}]
        self.p._scanner, self.p._channel_allows = Scanner(), lambda path: True

    def test_information_films_fill_a_gap_when_the_hour_is_spent(self):
        self.pifs(5)
        self.air(420)
        self.assertEqual(self.p._pick_break_adverts(self.rules), [])
        self.assertEqual(len(self.p._pick_pifs(200)), 3)               # three at a time
        self.assertEqual(len(self.p._pick_pifs(24)), 2)                # 11.7 s each
        self.assertEqual(self.p._pick_pifs(9), [])
        self.assertTrue(all(p.startswith("pif") for p in self.p._pick_pifs(200)))

    def test_information_films_are_not_charged_as_advertising(self):
        self.pifs(1)
        for _ in range(2):
            self.p._charge_hour("pif0.mp4")
        self.assertEqual(self.p._hour_advert_room(self.rules), 420)
        self.assertEqual(self.p._pick_pifs(200), [])                   # twice a day is enough
        self.p._charge_hour("ad.mp4")
        self.assertLess(self.p._hour_advert_room(self.rules), 420)

    def test_the_least_seen_film_goes_first(self):
        self.pifs(4)
        for i in (0, 1, 2):
            self.p._charge_hour(f"pif{i}.mp4")
        self.assertEqual(self.p._pick_pifs(200)[0], "pif3.mp4")

    def test_no_limit_set(self):
        self.air(4000)
        self.assertTrue(self.p._pick_break_adverts({**self.rules, "max_advert_seconds_per_hour": 0}))

    def test_rules_file_follows_the_channel(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "advert_rules.json"
            f.write_text(json.dumps({"max_advert_seconds": 33}))
            with mock.patch("channels.config_path", return_value=str(f)):
                self.assertEqual(direct_playout._load_advert_rules()["max_advert_seconds"], 33)


class NightlyRetry(unittest.TestCase):
    def run_at(self, *times, result=None, over=(0, 0)):
        saved, cfg, calls = [], {"enabled": True, "run_hour": 4}, []
        class Clock(datetime):
            current = None
            @classmethod
            def now(cls, tz=None):
                return cls.current
        auto_schedule._last_failure.clear()
        with mock.patch.object(auto_schedule, "datetime", Clock), \
             mock.patch("channels.load", return_value={"channels": [{"number": 1, "id": "main"}]}), \
             mock.patch("channels.set_editing"), mock.patch("channels.editing_number", return_value=1), \
             mock.patch.object(auto_schedule, "_special_days_pass"), \
             mock.patch.object(auto_schedule, "load_auto_generate_config", side_effect=lambda: cfg), \
             mock.patch.object(auto_schedule, "_own_last_run_date", side_effect=lambda c: c.get("last_run_date")), \
             mock.patch.object(auto_schedule, "_write", side_effect=lambda c: saved.append(dict(c))), \
             mock.patch.object(auto_schedule, "regenerate_yesterday",
                               side_effect=lambda *a: calls.append(1) or (result(len(calls)) if result else None)):
            for h, m in times:
                Clock.current = Clock(2026, 12, 28, h, m)
                sched = mock.Mock()
                sched.last_night.return_value = None if (h, m) >= over else "still on"
                auto_schedule._nightly_pass(None, sched, None)
        return len(calls), cfg

    def test_retries_until_it_works(self):
        n, cfg = self.run_at((4, 0), (4, 5), (4, 30), (4, 35), (5, 0),
                             result=lambda i: "sunday" if i == 2 else None)
        self.assertEqual(n, 2)
        self.assertEqual((cfg["last_run_date"], cfg["last_run_status"]), ("2026-12-28", "ok"))

    def test_waits_until_last_nights_list_is_over(self):
        n, cfg = self.run_at((2, 0), (4, 0), (5, 55), over=(6, 0), result=lambda i: "sunday")
        self.assertEqual((n, cfg.get("last_run_date")), (0, None))
        n, cfg = self.run_at((5, 55), (6, 0), (6, 5), over=(6, 0), result=lambda i: "sunday")
        self.assertEqual((n, cfg["last_run_status"]), (1, "ok"))

    def test_gives_up_after_an_hour_and_a_half(self):
        n, cfg = self.run_at((4, 0), (4, 30), (5, 0), (5, 30), (6, 0), (6, 30))
        self.assertEqual(n, 4)
        self.assertEqual((cfg["last_run_date"], cfg["last_run_status"]), ("2026-12-28", "error"))


class Conversions(unittest.TestCase):
    def test_a_file_that_keeps_failing_is_left_alone(self):
        st, ran = {"failures": {}}, []
        with mock.patch.object(tq, "load_config", return_value=dict(tq._DEFAULTS, enabled=True)), \
             mock.patch.object(tq, "warm_probe", return_value=0), \
             mock.patch.object(tq, "_summary", return_value=([{"path": "/v/bad.mkv", "seconds": 1}], 0)), \
             mock.patch.object(tq, "needs_transcode", return_value=True), \
             mock.patch.object(tq, "load_status", side_effect=lambda: st), \
             mock.patch.object(tq, "_save_status", side_effect=st.update), \
             mock.patch.object(tq, "transcode",
                               side_effect=lambda *a, **k: ran.append(1) or {"ok": False, "error": "x"}):
            for _ in range(5):
                tq.run_once(force=True)
        self.assertEqual(len(ran), tq._MAX_FAILURES)


class OvernightAnnouncements(unittest.TestCase):
    def test_every_channel_is_prepared_with_its_own_schedule(self):
        import channels
        import tts_prime_queue as tp

        class Live:
            _scheduler, _channel_number, _current_programme = "live", 4, None
        live, seen = Live(), []

        def once(player, busy_when=None, force=False):
            seen.append((channels.editing_number(), player._scheduler, player._channel_number,
                         tp._plan_path("monday").name))
            live._current_programme = "a film"
            self.assertFalse(tp._nothing_on_air(player))
            return {"ok": True}

        reg = {"current": 4, "channels": [{"number": 3, "id": "main"}, {"number": 4, "id": "channel-4"}]}
        with mock.patch.object(channels, "load", return_value=reg), \
             mock.patch.object(channels, "config_path", side_effect=lambda f, n=None: f"cfg{n}/{f}"), \
             mock.patch.object(channels, "is_default", side_effect=lambda n=None: n == 3), \
             mock.patch("scheduler.ScheduleManager", side_effect=lambda p: p), \
             mock.patch.object(tp, "load_config", return_value={"enabled": True}), \
             mock.patch.object(tp, "run_once", side_effect=once):
            tp.run_all(live)
        self.assertEqual(seen, [(4, "live", 4, "tts_plan-monday-ch4.json"),
                                (3, "cfg3/schedule.json", 3, "tts_plan-monday.json")])
        self.assertEqual((live._scheduler, live._channel_number), ("live", 4))


class NarrowGuideCells(unittest.TestCase):
    def test_no_box_is_drawn_inside_out(self):
        from PIL import Image, ImageDraw
        from playout import epg
        d = ImageDraw.Draw(Image.new("RGB", (60, 40)))
        for tenth in range(0, 200):
            x0, x1 = 5, 5 + tenth / 10
            if x1 - x0 < epg._GAP + 1:
                continue
            d.rounded_rectangle([x0, 0, x1 - epg._GAP, 20], radius=1)
            if x1 - epg._GAP - x0 >= 8:
                d.rounded_rectangle([x0 + 3, 16, x1 - epg._GAP - 3, 19], radius=1)


if __name__ == "__main__":
    unittest.main()
