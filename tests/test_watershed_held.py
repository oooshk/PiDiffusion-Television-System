"""Closing a day up brings what follows a gap forward, but never past the watershed;
and a week built with nothing said is built to the channel's own Format."""
import unittest
from unittest import mock

from schedule_generator import TVScheduleGenerator

ADULT = {"rating": "18", "tags": ["film"]}


class HeldUntilNine(unittest.TestCase):
    def gen(self, minutes, **meta):
        g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        g._meta_by_path = {"films": meta}
        g._slot_air_seconds = lambda slot, prev, nxt: minutes[slot["title"]] * 60.0
        g._swap_to_meet_anchor = lambda *a: False
        g._report_unmeasurable = lambda *a: None
        g._get_recurring_anchors = lambda day: []
        g._fill_reconciled_gap = lambda *a: 0.0
        return g

    def rows(self, *at):
        return [{"time": t, "duration": 1, "type": "films", "source": "films", "title": n, "media": n} for n, t in at]

    def times(self, g, rows):
        g._reconcile_day_timings(rows, "monday")
        first = [r["time"] for r in rows]
        g._reconcile_day_timings(rows, "monday")
        self.assertEqual([r["time"] for r in rows], first, "the same again the second time")
        return first

    def test_a_film_for_after_nine_waits_for_nine(self):
        g = self.gen({"tea": 60, "late": 100, "later": 90}, tea={"rating": "U"}, late=ADULT, later=ADULT)
        self.assertEqual(self.times(g, self.rows(("tea", "18:00"), ("late", "21:20"), ("later", "23:10"))),
                         ["18:00", "21:00", "22:40"])

    def test_one_that_may_go_out_earlier_still_closes_up(self):
        g = self.gen({"tea": 60, "late": 100}, tea={"rating": "U"}, late={"rating": "PG", "tags": ["film"]})
        self.assertEqual(self.times(g, self.rows(("tea", "18:00"), ("late", "21:20"))), ["18:00", "19:00"])

    def test_past_midnight_is_past_the_watershed(self):
        g = self.gen({"a": 100, "b": 90}, a=ADULT, b=ADULT)
        self.assertEqual(self.times(g, self.rows(("a", "22:30"), ("b", "00:30"))), ["22:30", "00:10"])

    def test_the_space_it_leaves_is_filled(self):
        g = self.gen({"tea": 60, "late": 100}, tea={"rating": "U"}, late=ADULT)
        asked = []
        g._fill_reconciled_gap = lambda out, day, a, b: asked.append((a / 3600, b / 3600)) or 0.0
        g._reconcile_day_timings(self.rows(("tea", "18:00"), ("late", "21:20")), "monday")
        self.assertIn((19.0, 21.0), asked)


class LookingItOver(unittest.TestCase):
    def test_only_a_programme_can_overrun_closing_time(self):
        g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        g._hours_for = lambda day: (10, 23)
        day = [{"time": "10:00", "duration": 770, "type": "films", "title": "A"},
               {"time": "22:50", "duration": 670, "type": "closedown", "title": "Closedown"}]
        self.assertTrue(g.validate_schedule({"monday": day})[0])
        day[0]["duration"] = 800
        self.assertFalse(g.validate_schedule({"monday": day})[0])


class BuiltToItsOwnFormat(unittest.TestCase):
    def test_nothing_said(self):
        import app
        own = {"start_hour": 10, "end_hour": 26, "film_ratio": 0.95, "program_ratio": 0.05, "per_day_hours": {},
               "genre_distribution": {"cartoon": 1.0}, "film_genre_distribution": {"western": 1.0}}
        for said, hours, films in (({}, (10, 26), 0.95),
                                   ({"start_hour": 7, "end_hour": 23, "film_ratio": 0.5, "program_ratio": 0.5}, (7, 23), 0.5)):
            with mock.patch.object(app.auto_schedule, "load_auto_generate_config", return_value=own), \
                    mock.patch.object(app.schedule_generator, "check_media_availability", return_value={"films": True}), \
                    mock.patch.object(app.rebuild_jobs, "start_week", side_effect=lambda ch, build: build(None)), \
                    mock.patch.object(app, "TVScheduleGenerator") as gen, app.app.test_request_context(json=said):
                gen.return_value.validate_schedule.return_value = (True, "")
                gen.return_value.generate_weekly_schedule.return_value = {}
                gen.return_value.estimate_required_media.return_value = {}
                app.api_generate_schedule()
            self.assertEqual((gen.call_args.kwargs["hours"], gen.call_args.kwargs["content_distribution"]["films"]), (hours, films))
            self.assertEqual(gen.call_args.kwargs["film_genre_distribution"], {"western": 1.0})


if __name__ == "__main__":
    unittest.main()
