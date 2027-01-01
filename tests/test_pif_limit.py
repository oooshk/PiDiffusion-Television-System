"""How many public information films a break may have (28 Dec 2026: five
before Dramarama, with advert time left in the hour and a cartoon to hand)."""
import random
import unittest
from datetime import datetime, timedelta
from unittest import mock

import direct_playout
import playout.advert_planner as ap
from direct_playout import DirectPlayout

T = 16 * 3600 + 40 * 60 + 18                   # the break's booked adverts are over
NEXT = T + 244                                 # the closing cards start here
BOOKED = {"dime": 11.3, "marmite": 30.9, "monster": 30.0, "pif charley": 65.1, "oxo": 40.8, "uniroyal": 13.5}


class Settings(unittest.TestCase):
    def test_what_counts_as_a_number(self):
        for given, want in ((0, 0), ("3", 3), (99, 10), (-1, 0), (None, 2), ("x", 2)):
            self.assertEqual(ap.pif_limit({"max_pifs_per_break": given}), want)
        self.assertEqual(ap.pif_limit({}), 2)

    def test_booking_keeps_to_it(self):
        lengths = {**{f"pif{i}.mp4": 40.0 for i in range(30)}, **{f"Brand{i} - x.mp4": 30.0 for i in range(6)}}
        pifs = {p for p in lengths if p.startswith("pif")}
        with mock.patch.object(ap, "_spot_secs", side_effect=lambda p: lengths[p]):
            for most in (0, 1, 2):
                for _ in range(20):
                    got = ap.pick_adverts(ap.AdvertBag([{"path": p} for p in lengths], pifs), 170, 45, max_pifs=most)
                    self.assertLessEqual(len(pifs & set(got)), most)
                    self.assertGreaterEqual(len(got), 4)
            self.assertGreater(max(len(pifs & set(ap.pick_adverts(ap.AdvertBag(
                [{"path": p} for p in lengths], pifs), 170, 45))) for _ in range(20)), 2)


class Dramarama(unittest.TestCase):
    """The gap as it was: 244 seconds after a break of 192, the hour at 4 of 7 minutes."""

    def fill(self, most, *, hour_used=126.0, later=(), hour_cap=420, seconds=244, capped=True):
        random.seed(1)
        lengths = {**BOOKED, **{f"pif{i}": 45.0 + i for i in range(20)}, **{f"Brand{i} - ad": 28.0 for i in range(40)},
                   **{f"later{i}": s for i, s in enumerate(later)}}
        now, aired = [float(T)], []
        end = T + seconds
        p = DirectPlayout.__new__(DirectPlayout)
        p._stop, p._hold_files, p._overrun_cover_until, p._channel_number = mock.Mock(is_set=lambda: False), None, 0, 3
        p._junction_spots, p._junction_spots_aired = 6, set(BOOKED)
        p._pif_paths = lambda: [k for k in lengths if k.startswith("pif")]
        p._safe_exists, p._log_air, p._clip_hold_cap = (lambda x: True), (lambda *a, **k: None), (lambda x: 999)
        stock = [{"path": k} for k in lengths if k.startswith(("Brand", "pif"))]
        p._draw_advert = lambda: random.choice(stock)

        def play(path, until, max_seconds=None):
            if path != "beat":
                aired.append(path)
                now[0] += lengths[path] + p._CLIP_CHANGEOVER_SECS
        p._load_and_hold = play

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(2026, 12, 28) + timedelta(seconds=now[0])
        slots = [{"type": "programs", "time": "16:12"},
                 {"type": "program", "time": "16:45", "gap_ads_capped": capped,
                  "banded_adverts": [[f"later{i}" for i in range(len(later))]]}, {"type": "program", "time": "17:17"}]
        with mock.patch.object(direct_playout, "datetime", Clock), \
             mock.patch.object(direct_playout, "_now_secs", side_effect=lambda: now[0]), \
             mock.patch.object(direct_playout.time, "monotonic", side_effect=lambda: now[0]), \
             mock.patch.object(direct_playout, "_ensure_blackout_clip", return_value=None), \
             mock.patch.object(direct_playout, "_load_advert_rules", return_value={
                 "enabled": True, "max_pifs_per_break": most, "max_advert_seconds_per_hour": hour_cap,
                 "break_target_seconds": 140, "max_advert_seconds": 45, "min_advert_seconds": 8}), \
             mock.patch.object(direct_playout.duration_cache, "get_duration", side_effect=lambda x, **k: lengths[x]):
            p._ad_ledger()["hours"][(3, datetime(2026, 12, 28, 16))] = hour_used
            p._fill_slack_to(end, slots, 0, adverts_only=True)
            used = p._ad_ledger()["hours"].get((3, datetime(2026, 12, 28, 16)))
        return sum(a.startswith("pif") for a in aired), sum(a.startswith("Brand") for a in aired), end - now[0], used

    def test_one_more_film_then_adverts(self):
        pifs, ads, left, used = self.fill(2, later=(30, 30, 30))
        self.assertEqual(pifs, 1)                      # Charley was the first
        self.assertGreaterEqual(ads, 4)
        self.assertLess(left, 60)
        self.assertLessEqual(used + 3 * 31.7, 420.8)   # the hour, with what it still has to show

    def test_the_setting_is_followed(self):
        self.assertEqual([self.fill(n)[0] for n in (0, 1, 2, 3)], [0, 0, 1, 2])
        self.assertGreaterEqual(self.fill(5)[0], 3)

    def test_no_room_in_the_hour_starts_the_programme_early(self):
        pifs, ads, left, _ = self.fill(2, hour_used=420.0)
        self.assertEqual((pifs, ads), (2, 0) if left < 180 - 45 else (1, 0))
        self.assertLessEqual(left, 180)

    def test_what_the_hour_still_has_to_show_is_kept(self):
        _, ads, _, used = self.fill(2, hour_used=300.0, later=(30, 30, 30))
        self.assertEqual((ads, used), (0, 300.0))

    def test_a_gap_not_marked_as_capped(self):
        self.assertLessEqual(self.fill(1, capped=False)[0], 0)

    def test_no_hourly_limit_is_still_not_an_endless_break(self):
        _, ads, _, _ = self.fill(1, hour_cap=0, seconds=900)
        self.assertLessEqual(ads * 29.7, 360)


class AShortInsteadOfFilms(unittest.TestCase):
    def plan(self, room, booked=tuple(BOOKED), cartoon=262.0):
        p = DirectPlayout.__new__(DirectPlayout)
        p._junction_steps_secs, p._ident_secs_guess = lambda: 55.0, lambda: 14.0
        p._booked_spots = lambda *a: list(booked)
        p._pif_paths = lambda: ["pif charley"]
        p._slack_programme_for = lambda secs: ("roundabout", cartoon) if secs - 5 >= cartoon else (None, 0.0)
        with mock.patch.object(direct_playout, "_now_secs", return_value=0), \
             mock.patch.object(direct_playout.duration_cache, "get_duration", side_effect=lambda x, **k: BOOKED[x]):
            return p._filler_plan(room, [{}, {}], 0, None)

    def test_the_booked_film_makes_way(self):
        got = self.plan(487)
        self.assertEqual((got["path"], got["second"], got["no_pifs"]), ("roundabout", "ident", True))

    def test_it_stays_when_there_is_room_for_both_or_for_neither(self):
        self.assertNotIn("no_pifs", self.plan(560))
        self.assertIsNone(self.plan(420))
        self.assertIsNone(self.plan(487, booked=("dime", "marmite", "monster", "oxo", "uniroyal"), cartoon=300.0))


if __name__ == "__main__":
    unittest.main()
