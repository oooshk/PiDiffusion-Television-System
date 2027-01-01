"""A written line that is not an announcement, or gets the time of day wrong, is not used."""
import unittest
from datetime import datetime
from unittest import mock

import direct_playout
from playout import llm_script
from playout.llm_script import _off_script


class OffScript(unittest.TestCase):
    def why(self, line, title="Santa Claus: The Movie", kind="coming_up_next", timed=False, about=""):
        return _off_script(kind, line, title, timed, about)

    def test_the_model_talking_about_its_instructions(self):
        for line in ("ETV is a regional channel, not the BBC or ITV, so no time is stated here.",
                     "I cannot give a time for this programme.",
                     "Here is a short sentence for Santa Claus: The Movie.",
                     "As no time is given, stay tuned for Santa Claus: The Movie.",
                     "The reference says Santa Claus helps a boy in New York."):
            self.assertIn("instructions", self.why(line) or "", line)

    def test_a_part_of_the_day_it_was_not_given(self):
        for line in ("Good evening, and welcome back to the music programme Dial-a-Carol.",
                     "Welcome to ETV, a show called Santa Claus: The Movie is on tonight.",
                     "Get ready for tonight's big film.", "Join us this afternoon for a story."):
            self.assertIn("part of the day", self.why(line) or "", line)
        self.assertIsNone(self.why("Later this evening, at eight o'clock, it's Santa Claus: The Movie.", timed=True))

    def test_a_title_may_say_what_it_likes(self):
        for title, line in (("Good Morning Britain", "Next, it's time for Good Morning Britain."),
                            ("The Tonight Show", "Settle down now for The Tonight Show."),
                            ("BBC Micro: The Story", "Now, BBC Micro: The Story.")):
            self.assertIsNone(self.why(line, title), line)
        self.assertIsNotNone(self.why("Tonight, it's Good Morning Britain.", "Good Morning Britain"))

    def test_the_kind_of_programme_comes_from_the_library(self):
        line = "The next programme on ETV is the animated fantasy film, Santa Claus: The Movie."
        for about in ("", "It is: family, fantasy. About it: A kindly woodcutter becomes Santa Claus."):
            self.assertIn("library", self.why(line, about=about) or "", about)
        self.assertIn("library", self.why("Welcome to the new animation series, Desmond's.", "Desmond's", about="It is: comedy."))
        for title, good, about in (
                ("The Snowman", "Now, the animated classic The Snowman.", "It is: animation, family."),
                ("The Snowman", "Now, a much-loved cartoon, The Snowman.", "It is: animation, family."),
                ("Road Runner Cartoon", "Welcome back to Road Runner Cartoon.", ""),
                ("Cosmos", "Next, the documentary series Cosmos.", "It is: documentary."),
                ("White Christmas", "Next, the musical White Christmas.", "It is: music."),
                ("Roseanne", "Next, a festive visit to the sitcom Roseanne.", "It is: comedy.")):
            self.assertIsNone(self.why(good, title, about=about), good)

    def test_with_nothing_known_no_kind_is_guessed(self):
        line = "Up next is a new look at the classic comedy sketch show Coast to Coast."
        self.assertIn("nobody told it", self.why(line, "Coast to Coast") or "")
        self.assertIsNone(self.why("Next, it's Coast to Coast.", "Coast to Coast"))
        self.assertIsNone(self.why("And now, The Comedy Store.", "The Comedy Store"))

    def test_an_ident_names_what_follows_it(self):
        self.assertIsNone(self.why("This is ETV, and next it's Santa Claus: The Movie.", kind="ident_vo"))
        self.assertIsNone(self.why("This is ETV. Next, Santa Claus, the movie!", kind="ident_vo"))
        self.assertIn("name", self.why("This is ETV, the home of family films.", kind="ident_vo"))

    def test_every_line_names_the_programme(self):
        for line in ("A tale of kindness about a woodcutter who becomes a legend.",
                     "A general knowledge quiz for 16-18-year-olds is now on ETV."):
            self.assertIn("name", self.why(line, about="It is: quiz.") or "", line)
        for title, line in (("Worzel Gummidge: Worzel's Washing Day", "More mischief now, in Worzel Gummidge."),
                            ("Yosemite Sam & Bugs Bunny", "Next, Yosemite Sam and Bugs Bunny."),
                            ("The Magic Roundabout", "Time now for a ride on the Magic Roundabout."),
                            ("Family Fortunes-The Donnellys Vs The Anderssons", "Next, it's Family Fortunes."),
                            ("Hi-De-Hi!", "Now, it's back to the camp for Hi-de-Hi.")):
            self.assertIsNone(self.why(line, title), line)
        self.assertIsNotNone(self.why("Hi there, and welcome back.", "Hi-De-Hi!"))

    def test_such_a_line_is_never_returned(self):
        reply = mock.Mock()
        reply.json.return_value = {"choices": [{"message": {"content": "ETV is not the BBC, so no time is stated here."}}]}
        cfg = {"script_generation": {"enabled": True, "api": "openai", "base_url": "http://x"}}
        with mock.patch.object(llm_script.voiceover_config, "load_voiceover_config", return_value=cfg), \
                mock.patch.object(llm_script.requests, "post", return_value=reply):
            self.assertIsNone(llm_script.generate_line("ident_vo", {"title": "Porridge"}))
            reply.json.return_value["choices"][0]["message"]["content"] = "This is ETV. Next, it's Porridge."
            self.assertEqual(llm_script.generate_line("ident_vo", {"title": "Porridge"}), "This is ETV. Next, it's Porridge.")


class WhenItIsOn(unittest.TestCase):
    def test_the_next_showing_today(self):
        me = mock.Mock()
        me._live_day_slots.return_value = [{"time": "06:00", "title": "Porridge"}, {"time": "19:30", "title": "Porridge"}]
        for now, on in (("01:50", "06:00"), ("12:00", "19:30"), ("21:00", "19:30")):
            with mock.patch.object(direct_playout, "datetime") as d:
                d.now.return_value = datetime.strptime(f"2026-12-25 {now}", "%Y-%m-%d %H:%M")
                self.assertEqual(direct_playout.DirectPlayout._time_for_title(me, "porridge"), on)
        self.assertIsNone(direct_playout.DirectPlayout._time_for_title(me, "Another"))


class TheLineUp(unittest.TestCase):
    def test_goes_by_when_the_programmes_are_on(self):
        from playout import continuity_script as cs
        with mock.patch.object(cs, "datetime") as d, mock.patch.object(cs, "_pick", lambda pool, **k: pool[0]):
            d.now.return_value = datetime(2026, 12, 25, 4, 22)
            both = [("Metal Mickey", "08:00"), ("Worzel Gummidge", "08:33")]
            for said in (cs.evening_promo_line(both), cs.evening_promo_lines(both, final=True)[0],
                         cs.evening_promo_lines(both, final=True)[-1]):
                self.assertIn("this morning", said)
                self.assertNotIn("night", said)
            self.assertIn("this evening", cs.evening_promo_line([("The Two Ronnies", "20:00")]))
            self.assertEqual(cs.lineup_part([]), "through the night")


if __name__ == "__main__":
    unittest.main()
