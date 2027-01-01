"""Only the right film's subtitles are fetched, and one thrown away stays away."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import subtitle_fetch as sf


def found(title, year=None, season=None, episode=None, kind="Movie", parent=None):
    return {"attributes": {"feature_details": {"movie_name": title, "year": year, "season_number": season,
                                               "episode_number": episode, "feature_type": kind,
                                               "parent_title": parent}}}


class TitleTests(unittest.TestCase):
    def test_the_wrong_ones_found_on_the_air(self):
        for ours, year, theirs in (
                ("Coronation Street", "1985", found("A Nightmare on Elm Street Part 2: Freddy's Revenge", 1985)),
                ("Network 7", "1988", found("7 Mini Commandos", 1987)),
                ("Late Night", "1989", found("Night Game", 1989)),
                ("Transformers", "2007", found("Transformers: Age of Extinction", 2014)),
                ("Mulan", "1998", found("Imagine Me & You", 2005))):
            self.assertFalse(sf._is_the_one(theirs, ours, year), ours)

    def test_sequels_are_other_films(self):
        for ours, theirs in (("Transformers", "Transformers 4"), ("Die Hard", "Die Hard 2"), ("Die Hard 2", "Die Hard"),
                             ("Hercules", "Hercules - Resurrection"), ("Toy Story", "Toy Story III")):
            self.assertFalse(sf._title_matches(ours, theirs), (ours, theirs))

    def test_the_right_ones_still_are(self):
        for ours, year, theirs in (
                ("Die Hard", "1988", found("Die Hard", 1988)),
                ("The Snowman", "1982", found("The Snowman", 1982)),
                ("James Bond Die Another Day", "2002", found("Die Another Day", 2002)),
                ("Merrie Melodies-Robin Hood Makes Good", None, found("Robin Hood Makes Good", 1939)),
                ("Don\u2019t Give Up The Sheep", "1953", found("Don't Give Up the Sheep", 1953)),
                ("Jason and the Argonauts", "1963", found("Jason and the Argonauts", 1963)),
                ("Hercules", "1997", found("Disney's Hercules", 1997)),
                ("Rocky II", None, found("Rocky 2", 1979))):
            self.assertTrue(sf._is_the_one(theirs, ours, year), ours)

    def test_episodes_go_by_their_numbers(self):
        ours = {"series": "Dempsey and Makepeace", "season": 1, "episode": 4}
        ok = found('"Dempsey and Makepeace" Given to Acts of Violence', 1985, 1, 4, "Episode", "Dempsey and Makepeace")
        self.assertTrue(sf._is_the_one(ok, ours["series"], None, ours))
        other = found('"Dempsey and Makepeace" Judgement', 1985, 1, 10, "Episode", "Dempsey and Makepeace")
        self.assertFalse(sf._is_the_one(other, ours["series"], None, ours))
        ducks = {"series": "DuckTales", "season": 1, "episode": 39}
        self.assertTrue(sf._is_the_one(found('"DuckTales" Working for Scales', 1987, 1, 39, "Episode"), "DuckTales", None, ducks))
        self.assertFalse(sf._is_the_one(ok, "Dempsey and Makepeace", "1985"), "which episode is not known")


    def test_awkward_file_names(self):
        name = "Transformers[2007]DvDrip[Eng]-aXXo.avi"
        self.assertEqual(sf._guess_title(name), "Transformers")
        self.assertTrue(sf._is_the_one(found("Transformers", 2007), sf._guess_title(name), "2007"))
        duck = found('"DuckTales" Working for Scales', 1987, 1, 39, "Episode", "DuckTales")
        self.assertTrue(sf._is_the_one(duck, "DuckTales Season01 E39 - Working for Scales"))
        self.assertFalse(sf._is_the_one(duck, "DuckTales - Merit Time Adventure"))


class RemovedTests(unittest.TestCase):
    def test_a_removed_subtitle_is_not_fetched_again_until_one_is_chosen(self):
        d = Path(tempfile.mkdtemp())
        video = d / "Film (1985).mp4"
        video.write_bytes(b"x")
        video.with_suffix(".srt").write_text("wrong")
        with mock.patch.object(sf, "_REMOVED_PATH", d / "bak" / "removed.json"), \
                mock.patch.object(sf, "_search", return_value={"file_id": 1}) as search, \
                mock.patch.object(sf, "_download", return_value=b"text"):
            self.assertIn("removed", sf.remove_sidecar(str(video)))
            self.assertIsNone(sf.fetch_online(str(video), "k"))
            search.assert_not_called()
            sf.save_choice(str(video), 2, "k")
            video.with_suffix(".srt").unlink()
            self.assertIsNotNone(sf.fetch_online(str(video), "k"))


if __name__ == "__main__":
    unittest.main()
