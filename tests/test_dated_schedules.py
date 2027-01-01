"""One-off schedules for a date (Christmas Day) stand in for that weekday on
that date only, and rebuilds can't overwrite them."""
import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

import dated_builder
import dated_schedules
from scheduler import ScheduleManager

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
XMAS = date(2026, 12, 25)          # a Friday


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        week = {d: [{"time": "06:00", "duration": 60, "type": "programs", "title": f"Regular {d}"}]
                for d in DAYS}
        (self.dir / "schedule.json").write_text(json.dumps(week))
        self.sm = ScheduleManager(str(self.dir / "schedule.json"))
        self.dpath = self.dir / "dated_schedules.json"
        dated_schedules.put(self.dpath, XMAS, [{"time": "15:00", "duration": 10, "type": "programs",
                                                "title": "The Queen"}], "Christmas Day")

    def tearDown(self):
        self.tmp.cleanup()

    def at(self, today, hour=12, minute=0):
        return mock.patch("dated_schedules.datetime", wraps=dated_schedules.datetime,
                          **{"now.return_value": datetime(today.year, today.month, today.day, hour, minute)})


class LookupTests(Base):
    def test_playout_by_date(self):
        self.assertEqual(self.sm.get_day_schedule("friday", on=XMAS)[0]["title"], "The Queen")
        self.assertEqual(self.sm.get_day_schedule("friday", on=date(2026, 12, 18))[0]["title"],
                         "Regular friday")

    def test_weekday_name_means_its_next_occurrence(self):
        with self.at(date(2026, 12, 20)):                 # Sunday before
            self.assertEqual(self.sm.get_day_schedule("friday")[0]["title"], "The Queen")
        with self.at(date(2026, 12, 18)):                 # the Friday before: that's today
            self.assertEqual(self.sm.get_day_schedule("friday")[0]["title"], "Regular friday")
        with self.at(date(2026, 12, 26)):                 # the day after
            self.assertEqual(self.sm.get_day_schedule("friday")[0]["title"], "Regular friday")

    NIGHT = [{"time": "23:00", "duration": 90, "type": "films", "title": "Late film"},
             {"time": "00:30", "duration": 145, "type": "programs", "title": "On at two"},
             {"time": "02:55", "duration": 185, "type": "closedown"}]

    def test_last_nights_page_stays_until_its_listing_is_over(self):
        dated_schedules.put(self.dpath, XMAS, self.NIGHT, "Christmas Day")
        for h, m, title in ((0, 0, "Late film"), (2, 0, "Late film"), (5, 59, "Late film"), (6, 0, "Regular friday")):
            with self.at(date(2026, 12, 26), h, m):
                self.assertEqual(self.sm.get_day_schedule("friday")[0]["title"], title, (h, m))
        with self.at(date(2026, 12, 26), 2):                # and a change made then is to that list
            self.assertTrue(self.sm.update_day_schedule("friday", self.NIGHT[1:]))
        self.assertEqual(dated_schedules.get(self.dpath, XMAS)["programs"][0]["title"], "On at two")
        self.assertEqual(self.sm.get_weekly_day("friday")[0]["title"], "Regular friday")

    def test_next_weeks_one_off_waits_for_last_nights_ordinary_list(self):
        self.sm.schedule["friday"] = self.NIGHT
        with self.at(date(2026, 12, 19), 2):
            self.assertEqual(self.sm.get_day_schedule("friday")[0]["title"], "Late film")
        with self.at(date(2026, 12, 19), 6):
            self.assertEqual(self.sm.get_day_schedule("friday")[0]["title"], "The Queen")

    def test_how_far_a_listing_runs_into_the_morning(self):
        r = dated_schedules.runs_until
        self.assertEqual(r(self.NIGHT), 360)
        self.assertEqual(r([{"time": "23:56", "duration": 484}]), 480)      # closedown from before midnight
        self.assertEqual(r([{"time": "00:00", "duration": 360}, {"time": "06:00", "duration": 60}]), 0)
        self.assertEqual(r([]), 0)
        self.sm.schedule["friday"] = [{"time": "23:00", "duration": 5000, "type": "programs", "title": "Bad row"}]
        with self.at(date(2026, 12, 19), 12):
            self.assertIsNone(self.sm.last_night())

    def test_panel_save_edits_the_one_off_rebuild_writes_the_week(self):
        with self.at(date(2026, 12, 21)):
            self.assertTrue(self.sm.update_day_schedule(
                "friday", [{"time": "15:00", "duration": 12, "type": "programs", "title": "HM"}]))
            self.assertTrue(self.sm.update_day_schedule(
                "friday", [{"time": "06:00", "duration": 30, "type": "programs", "title": "Built"}],
                weekly=True))
        self.assertEqual(dated_schedules.get(self.dpath, XMAS)["programs"][0]["title"], "HM")
        self.assertEqual(dated_schedules.get(self.dpath, XMAS)["label"], "Christmas Day")
        self.assertEqual(self.sm.get_weekly_day("friday")[0]["title"], "Built")

    def test_old_dates_are_dropped_on_save(self):
        dated_schedules.put(self.dpath, date(2020, 1, 1), [], "old")
        self.assertNotIn("2020-01-01", dated_schedules.load(self.dpath)["dates"])
        self.assertIn("2026-12-25", dated_schedules.load(self.dpath)["dates"])

    def test_remove(self):
        self.assertTrue(dated_schedules.remove(self.dpath, XMAS))
        self.assertEqual(self.sm.get_day_schedule("friday", on=XMAS)[0]["title"], "Regular friday")

    def test_a_broken_file_never_hides_the_week(self):
        self.dpath.write_text("{not json")
        self.assertEqual(self.sm.get_day_schedule("friday", on=XMAS)[0]["title"], "Regular friday")


class FakeGen:
    """Just enough of TVScheduleGenerator: 10 min of junction+breaks a slot."""
    media_scanner = mock.Mock(sources={})

    def _hours_for(self, d): return (6, 24)
    def _channel_items(self, x): return []
    def _plan_programme_slot(self, secs, t, limit): return int(secs // 60) + 10, None
    def _programme_slot_minutes(self, secs, no_breaks=False, start_min=None): return int(secs // 60) + 1
    def _resolve_day_adverts(self, programs): pass
    def _trim_to_hour_ceiling(self, programs): pass


class BuilderTests(unittest.TestCase):
    def build(self, items, lengths):
        with mock.patch("playout.advert_planner.AdvertBag"):
            return dated_builder.build(FakeGen(), XMAS, items, next_open="06:00",
                                       durations={k: v * 60 for k, v in lengths.items()})

    def test_lays_out_meets_fixed_times_and_closes_down(self):
        slots = self.build(
            [{"media": "a", "title": "Film", "type": "films", "at": "12:00"},
             {"media": "q", "title": "The Queen", "at": "15:00", "no_breaks": True},
             {"media": "b", "title": "Late film", "type": "films"}],
            {"a": 160, "q": 8, "b": 120})
        got = [(s["time"], s["duration"], s["title"]) for s in slots]
        self.assertEqual(got[0], ("00:00", 720, "Closedown"))
        # Film 160+10 = 170 min -> 14:50; the 10-min gap to the Queen is absorbed.
        self.assertEqual(got[1], ("12:00", 180, "Film"))
        self.assertEqual(got[2], ("15:00", 9, "The Queen"))
        self.assertTrue(slots[2]["no_breaks"])
        self.assertEqual(got[3], ("15:09", 130, "Late film"))
        self.assertEqual(got[4][2], "Closedown")
        self.assertEqual(got[4][0], "17:19")

    def test_running_into_a_fixed_time_is_an_error(self):
        with self.assertRaises(dated_builder.RunningOrderError):
            self.build([{"media": "a", "title": "Long", "at": "14:00"},
                        {"media": "q", "title": "The Queen", "at": "15:00"}], {"a": 90, "q": 8})

    def test_after_midnight_items_keep_their_clock_times(self):
        slots = self.build([{"media": "a", "title": "Bond", "at": "22:00"},
                            {"media": "m", "title": "Midnight Mass", "at": "00:05", "no_breaks": True}],
                           {"a": 115, "m": 60})
        self.assertEqual([s["time"] for s in slots[1:]], ["22:00", "00:05", "01:06"])


class GuideTests(Base):
    def test_guide_reads_the_one_off_for_its_date(self):
        from datetime import datetime
        from playout import epg
        with mock.patch("channels.config_path", return_value=self.dir / "schedule.json"):
            got = epg._programmes_for(3, datetime(2026, 12, 25, 14, 0), datetime(2026, 12, 25, 16, 0))
        self.assertEqual([p["title"] for p in got if p["start"].day == 25 and p["start"].hour == 15],
                         ["The Queen"])


if __name__ == "__main__":
    unittest.main()
