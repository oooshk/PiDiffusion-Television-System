"""Saved special days: date rules (incl. Easter), storage, and the yearly
put-on-air pass."""
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import dated_schedules
import special_days as sd
from scheduler import ScheduleManager

DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


class RuleTests(unittest.TestCase):
    def test_easter(self):
        self.assertEqual(sd.easter_sunday(2026), date(2026, 4, 5))
        self.assertEqual(sd.easter_sunday(2027), date(2027, 3, 28))
        self.assertEqual(sd.easter_sunday(2028), date(2028, 4, 16))
        self.assertEqual(sd.easter_sunday(1987), date(1987, 4, 19))

    def test_rules(self):
        self.assertEqual(sd.date_for({"type": "easter", "offset": -2}, 2027), date(2027, 3, 26))
        self.assertEqual(sd.date_for({"type": "easter", "offset": 1}, 2027), date(2027, 3, 29))
        self.assertEqual(sd.date_for({"type": "fixed", "month": 12, "day": 25}, 2027), date(2027, 12, 25))
        # Last Monday in August; first Monday in May.
        self.assertEqual(sd.date_for({"type": "nth_weekday", "month": 8, "weekday": 0, "n": -1}, 2027),
                         date(2027, 8, 30))
        self.assertEqual(sd.date_for({"type": "nth_weekday", "month": 5, "weekday": 0, "n": 1}, 2027),
                         date(2027, 5, 3))
        self.assertEqual(sd.date_for({"type": "nth_weekday", "month": 12, "weekday": 3, "n": -1}, 2026),
                         date(2026, 12, 31))

    def test_next_date_counts_today_then_rolls_to_next_year(self):
        xmas = {"type": "fixed", "month": 12, "day": 25}
        self.assertEqual(sd.next_date(xmas, date(2026, 12, 25)), date(2026, 12, 25))
        self.assertEqual(sd.next_date(xmas, date(2026, 12, 26)), date(2027, 12, 25))

    def test_describe_and_validate(self):
        self.assertEqual(sd.describe({"type": "easter", "offset": -2}), "Good Friday")
        self.assertEqual(sd.describe({"type": "fixed", "month": 12, "day": 25}), "25 December every year")
        self.assertEqual(sd.describe({"type": "nth_weekday", "month": 8, "weekday": 0, "n": -1}),
                         "Last Monday in August")
        with self.assertRaises(ValueError):
            sd.validate_rule({"type": "fixed", "month": 2, "day": 30})
        with self.assertRaises(ValueError):
            sd.validate_rule({"type": "whenever"})


class StoreAndAutoTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        (d / "schedule.json").write_text(json.dumps(
            {x: [{"time": "06:00", "duration": 60, "type": "programs", "title": "Regular"}] for x in DAYS}))
        self.sm = ScheduleManager(str(d / "schedule.json"))
        self.media = d / "film.mp4"
        self.media.write_bytes(b"x")
        self.path = sd.path_beside(self.sm.schedule_path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_upsert_cleans_items_and_keeps_id(self):
        i = sd.upsert(self.path, None, "Easter Sunday", {"type": "easter", "offset": 0},
                      [{"media": str(self.media), "title": " ", "type": "film", "at": "6:5"},
                       {"media": ""}], auto=True)
        e = sd.load(self.path)["days"][i]
        self.assertEqual(e["items"], [{"media": str(self.media), "title": "film", "type": "films", "at": "06:05"}])
        self.assertTrue(e["auto"])
        self.assertEqual(sd.upsert(self.path, i, "Easter Day", e["rule"], e["items"]), i)
        self.assertEqual(sd.load(self.path)["days"][i]["name"], "Easter Day")
        self.assertTrue(sd.delete(self.path, i))
        self.assertFalse(sd.load(self.path)["days"])

    def _auto(self, today, **kw):
        sd.upsert(self.path, "x", "Christmas Day", {"type": "fixed", "month": 12, "day": 25},
                  [{"media": str(self.media), "title": "Film", "at": "06:00"}], **kw)
        built = [{"time": "06:00", "duration": 90, "type": "films", "title": "Film"}]
        with mock.patch("dated_builder.build", return_value=built) as b:
            done = sd.auto_apply(mock.Mock(), self.sm, today=today)
        return done, b

    def test_auto_puts_it_on_air_three_weeks_ahead_once(self):
        done, b = self._auto(date(2026, 12, 1), auto=True)       # 24 days out: not yet
        self.assertEqual(done, [])
        done, b = self._auto(date(2026, 12, 4), auto=True)       # 21 days out
        self.assertEqual(done, ["Christmas Day 2026-12-25"])
        self.assertEqual(b.call_args[0][1], date(2026, 12, 25))
        self.assertEqual(self.sm.get_day_schedule("friday", on=date(2026, 12, 25))[0]["title"], "Film")
        # Already there (maybe edited since): left alone.
        dated_schedules.put(dated_schedules.path_beside(self.sm.schedule_path), date(2026, 12, 25),
                            [{"time": "06:00", "duration": 5, "type": "programs", "title": "Edited"}], "Christmas Day")
        done, b = self._auto(date(2026, 12, 10), auto=True)
        self.assertEqual(done, [])
        self.assertEqual(self.sm.get_day_schedule("friday", on=date(2026, 12, 25))[0]["title"], "Edited")

    def test_not_auto_means_never_by_itself(self):
        done, b = self._auto(date(2026, 12, 20), auto=False)
        self.assertEqual(done, [])
        b.assert_not_called()

    def test_missing_file_is_logged_not_aired(self):
        self.media.unlink()
        with self.assertLogs("special_days", "ERROR"):
            done, b = self._auto(date(2026, 12, 20), auto=True)
        self.assertEqual(done, [])


if __name__ == "__main__":
    unittest.main()
