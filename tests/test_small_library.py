"""A station with few adverts shows them more often; it does not air empty breaks."""
import unittest
from unittest import mock

import playout.advert_planner as ap

RULES = {"max_advert_plays_per_day": 3, "min_adverts_per_break": 2, "break_min_seconds": 90,
         "min_advert_seconds": 8, "max_advert_seconds": 45, "max_advert_seconds_per_hour": 420}


def library(n):
    return [{"path": f"/ads/{'abcdefghijklmnopqrstuvwxyz'[i % 26]}brand{i}.mp4"} for i in range(n)]


@mock.patch.object(ap, "_spot_secs", lambda p: 600.0 if "long" in p else 30.0)
class SmallLibrary(unittest.TestCase):
    def test_a_full_library_keeps_to_its_rules(self):
        for n in (80, 150, 1299):
            self.assertEqual(ap.for_a_small_library(RULES, library(n)), RULES, n)

    def test_few_are_shown_as_often_as_the_day_needs(self):
        got = [ap.for_a_small_library(RULES, library(n))["max_advert_plays_per_day"] for n in (1, 2, 12, 45)]
        self.assertEqual(got, sorted(got, reverse=True))
        self.assertGreaterEqual(got[0], 2 * 7 * 15)
        self.assertGreater(got[-1], 3)

    def test_a_break_may_be_as_short_as_all_there_is(self):
        one, two, three = (ap.for_a_small_library(RULES, library(n)) for n in (1, 2, 3))
        self.assertEqual((one["min_adverts_per_break"], round(one["break_min_seconds"])), (1, 32))
        self.assertEqual((two["min_adverts_per_break"], round(two["break_min_seconds"])), (2, 63))
        self.assertEqual(three["break_min_seconds"], 90)

    def test_one_that_cannot_be_shown_is_not_counted(self):
        got = ap.for_a_small_library(RULES, library(1) + [{"path": "/ads/long.mp4"}])
        self.assertEqual(got["min_adverts_per_break"], 1)
        self.assertEqual(ap.for_a_small_library(RULES, [{"path": "/ads/long.mp4"}]), RULES)

    def test_no_limit_stays_no_limit(self):
        self.assertEqual(ap.for_a_small_library({**RULES, "max_advert_plays_per_day": 0}, library(2))["max_advert_plays_per_day"], 0)

    def test_nothing_is_shown_twice_in_one_break(self):
        lib = library(3)
        first = ap.pick_adverts(ap.AdvertBag(lib), 70)
        more = ap.pick_adverts(ap.AdvertBag(lib), 70, beside=first)
        self.assertEqual((len(first), len(set(first) & set(more))), (2, 0))
        self.assertEqual(ap.pick_adverts(ap.AdvertBag(lib[:1]), 70, beside=[lib[0]["path"]]), [])


if __name__ == "__main__":
    unittest.main()
