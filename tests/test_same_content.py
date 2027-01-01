"""Two files of one film or programme count as one for repeat avoidance."""
import unittest
from unittest import mock

import duration_cache
import same_content
import schedule_generator as sg

M = "/nas/Movies/"
C = "/nas/Programmes/ITV/coast to coast/"
LEN = {
    M + "Annie 1982 BONE.mkv": 7600, M + "Annie/Annie 1982 edge.mkv": 7610, M + "Annie.2014.avi": 7080,
    M + "St.Vincent.2014.avi": 6100, M + "St.Vincent.2014-RARBG/St.Vincent.2014.avi": 6100,
    M + "Hairspray.2007.mp4": 6960, M + "Hairspray.1988.m4v": 5500,
    M + "The Breakfast Club .avi": 5800, M + "The Breakfast Club (1985)/The Breakfast Club (1985).mp4": 5820,
    M + "Heat.mkv": 9000, M + "a/ETRG.mp4": 20, M + "b/ETRG.mp4": 20,
    C + "Coast to Coast People： 4.11.91 [TeJDM2SBxL8].mp4": 1500, C + "Coast to Coast People： 4.11.91.mp4": 1500,
    C + "TVS Coast to Coast 1991.mp4": 1500, "/nas/A/S01E01.mkv": 1500, "/nas/B/S01E01.mkv": 1500,
}
TITLES = {"Annie": "Annie", "St.V": "St Vincent", "Hair": "Hairspray", "The B": "The Breakfast Club",
          "Heat": "Heat", "a/ET": "Programme", "b/ET": "Programme"}


def film(p):
    return {"path": p, "metadata": {"title": next(v for k, v in TITLES.items() if p[len(M):].startswith(k))}}


FILMS = [film(p) for p in LEN if p.startswith(M)]
SHOWS = [{"path": p, "metadata": {"title": "x"}} for p in LEN if not p.startswith(M)]


def length(path, probe=True, raw=False):
    return LEN.get(path)


class Twins(unittest.TestCase):
    def setUp(self):
        self.t = same_content.twins(FILMS, SHOWS, LEN.get)

    def test_copies_of_one_film(self):
        self.assertEqual(self.t[M + "Annie 1982 BONE.mkv"], {M + "Annie/Annie 1982 edge.mkv"})
        self.assertIn(M + "St.Vincent.2014.avi", self.t[M + "St.Vincent.2014-RARBG/St.Vincent.2014.avi"])
        # No year in one name: the title and the length settle it.
        self.assertIn(M + "The Breakfast Club .avi",
                      self.t[M + "The Breakfast Club (1985)/The Breakfast Club (1985).mp4"])

    def test_two_films_of_one_name_stay_two(self):
        for p in ("Hairspray.2007.mp4", "Hairspray.1988.m4v", "Annie.2014.avi", "Heat.mkv", "a/ETRG.mp4"):
            self.assertNotIn(M + p, self.t)

    def test_same_length_but_another_year_is_another_film(self):
        a, b = M + "Annie 1982.mkv", M + "Annie 2014.mkv"
        self.assertEqual(same_content.twins([film(a), film(b)], [], lambda p: 7000.0), {})

    def test_an_unknown_length_joins_nothing(self):
        a, b = M + "Heat.mkv", M + "Heat.avi"
        self.assertEqual(same_content.twins([film(a), film(b)], [], lambda p: None), {})

    def test_same_title_and_year_needs_no_length(self):
        a, b, extra = M + "Heat 1995.mkv", M + "x/Heat.1995.avi", M + "x/Heat.1995.featurette.mkv"
        self.assertIn(a, same_content.twins([film(a), {**film(a), "path": b}], [], lambda p: None))
        t = same_content.twins([film(a), {**film(a), "path": b}, {**film(a), "path": extra}], [],
                               lambda p: 1500.0 if p == extra else 9000.0)
        self.assertEqual((t[a], extra in t), ({b}, False))

    def test_programmes_by_name_within_one_folder(self):
        self.assertEqual(self.t[C + "Coast to Coast People： 4.11.91.mp4"],
                         {C + "Coast to Coast People： 4.11.91 [TeJDM2SBxL8].mp4"})
        for p in ("/nas/A/S01E01.mkv", C + "TVS Coast to Coast 1991.mp4"):
            self.assertNotIn(p, self.t)

    def test_three_copies_all_know_each_other(self):
        ps = [M + "Heat.mkv", M + "Heat.avi", M + "Heat.mp4"]
        t = same_content.twins([film(p) for p in ps], [], lambda p: 9000.0)
        self.assertEqual({p: len(t[p]) for p in ps}, {p: 2 for p in ps})


@mock.patch.object(duration_cache, "get_duration", side_effect=length)
class InTheBuilder(unittest.TestCase):
    def gen(self):
        g = sg.TVScheduleGenerator(None)
        g._get_media_with_metadata = lambda s: FILMS if s == "films" else SHOWS
        return g

    def test_using_one_copy_uses_both_that_day(self, _d):
        g = self.gen()
        one, two = M + "St.Vincent.2014.avi", M + "St.Vincent.2014-RARBG/St.Vincent.2014.avi"
        g.daily_used_content["monday"].add(one)
        self.assertIn(two, g.daily_used_content["monday"])
        g.daily_used_content["monday"].discard(one)
        self.assertFalse(g.daily_used_content["monday"])

    def test_a_copy_shown_lately_or_elsewhere_in_the_week_is_seen(self, _d):
        g = self.gen()
        one, two = (C + "Coast to Coast People： 4.11.91 [TeJDM2SBxL8].mp4", C + "Coast to Coast People： 4.11.91.mp4")
        g._placed_paths = g._with_copies({one})
        items = [{"path": two}, {"path": C + "TVS Coast to Coast 1991.mp4"}]
        self.assertEqual([m["path"] for m in g._unseen(items, media=lambda m: m)], [items[1]["path"]])

    def test_the_news_slot_passes_over_the_other_copy(self, _d):
        g = self.gen()
        news = [{"path": p, "filename": p.split("/")[-1], "metadata": {"tags": ["local_news"]}}
                for p in sorted(LEN) if p.startswith(C)]
        g._get_media_with_metadata = lambda s: FILMS if s == "films" else news
        g._slot_allows = lambda m: True
        g._anchor_room_secs = None
        g._placed_paths = g._with_copies({C + "Coast to Coast People： 4.11.91 [TeJDM2SBxL8].mp4"})
        with mock.patch("series_info.load_progress", return_value={}), mock.patch("series_info.mark_aired"):
            self.assertEqual(g._pick_next_by_tag("local_news", "local news")["path"], C + "TVS Coast to Coast 1991.mp4")
            # A repeat still beats an empty slot.
            g._placed_paths = g._with_copies({m["path"] for m in news})
            self.assertIsNotNone(g._pick_next_by_tag("local_news", "local news"))

    def test_only_what_really_aired_goes_on_the_record(self, _d):
        g = self.gen()
        g.avoid_repeat_days = 7
        one = M + "St.Vincent.2014.avi"
        with mock.patch("recent_airings.mark") as mark:
            g._mark_placed([[{"media": one}]])
        self.assertEqual(set(mark.call_args[0][0]), {one})
        self.assertEqual(len(g._placed_paths), 2)

    def test_a_library_that_cannot_be_read_does_not_stop_a_build(self, _d):
        g = self.gen()
        g._get_media_with_metadata = mock.Mock(side_effect=OSError("NAS away"))
        self.assertEqual(g._with_copies({"/x"}), {"/x"})


if __name__ == "__main__":
    unittest.main()
