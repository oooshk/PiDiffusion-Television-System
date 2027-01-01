"""Figures as a newsreader says them, and pages with no news on them."""
import unittest

from newsroom import desk
from newsroom.aloud import aloud, number, nth, year


class Aloud(unittest.TestCase):
    def says(self, *pairs):
        for a, b in pairs:
            self.assertEqual(aloud(desk.spoken(a)), b, a)

    def test_dates(self):
        self.says(("born on or after 1 January 2009", "born on or after the first of January, two thousand and nine."),
                  ("It was born on June 19 which was a Friday", "It was born on the nineteenth of June which was a Friday."),
                  ("Apollo 8 came down on December 27, 1968", "Apollo eight came down on the twenty seventh of December, nineteen sixty eight."),
                  ("on the 4th July", "on the fourth of July."), ("between 3 and 5 May", "between the third and the fifth of May."),
                  ("In May 10 people died", "In May ten people died."))

    def test_years(self):
        self.says(("In 1966 and in 2011", "In nineteen sixty six and in twenty eleven."), ("since 2000, in 1805", "since two thousand, in eighteen o five."),
                  ("the 2027 season", "the twenty twenty seven season."), ("from 1991 to 2020", "from nineteen ninety one to twenty twenty."),
                  ("in the 1990s and the 1600s", "in the nineteen nineties and the sixteen hundreds."), ("the 2026-27 season", "the twenty twenty six to twenty seven season."),
                  ("the 1,900 workers", "the one thousand nine hundred workers."), ("2,015 people", "two thousand and fifteen people."), ("£2,505 a year", "two thousand five hundred and five pounds a year."))

    def test_times(self):
        self.says(("at 12:15 GMT", "at twelve fifteen."), ("at 09.30 GMT", "at nine thirty."), ("from 6pm on Friday", "from six in the evening on Friday."), ("at 7.30pm tonight", "at seven thirty tonight."),
                  ("until 11:00 on Friday", "until eleven o'clock on Friday."), ("at 12am", "at midnight."), ("at 09:05", "at nine o five."), ("at 9.30 on Friday", "at nine thirty on Friday."), ("held at 4.25%", "held at four point two five percent."), ("at 3:30 p.m. local time", "at three thirty in the afternoon local time."))

    def test_money_measures_and_ages(self):
        self.says(("A £100 payment", "A one hundred pound payment."), ("He paid £100 to them", "He paid one hundred pounds to them."), ("up to $100 Million", "up to one hundred million dollars."), ("£2.50 a week", "two pounds fifty a week."),
                  ("Revenue of £4.038bn", "Revenue of four point nought three eight billion pounds."), ("7ft of snow and 16in of rain", "seven feet of snow and sixteen inches of rain."), ("It fell 50m down a slope", "It fell fifty metres down a slope."),
                  ("A man in his 40s", "A man in his forties."), ("for under-16s", "for under sixteens."), ("the 44th time", "the forty fourth time."), ("almost 26C", "almost twenty six degrees."), ("up 0.5%", "up nought point five percent."))

    def test_scores_and_names(self):
        self.says(("Villa 2-0 Spurs", "Villa two nil Spurs."), ("He won 6-0 6-3 in straight sets", "He won six love six three in straight sets."), ("Bet365", "Bet three six five."), ("the A303", "the A three o three."), ("the A2", "the A2."), ("Call 999", "Call nine nine nine."), ("No. 10 said", "Number ten said."))

    def test_words_are_left_alone(self):
        for t in ("There is nothing in figures here.", "A plan, in full, was agreed.", ""):
            self.assertEqual(aloud(t), t)

    def test_no_figure_is_lost(self):
        self.assertEqual([number(n) for n in (0, 21, 100, 101, 1001, 46000, 125000, 1000000)], ["zero", "twenty one", "one hundred", "one hundred and one", "one thousand and one", "forty six thousand", "one hundred and twenty five thousand", "one million"])
        self.assertEqual([nth(n) for n in (1, 2, 3, 12, 20, 31, 100)], ["first", "second", "third", "twelfth", "twentieth", "thirty first", "one hundredth"])
        self.assertEqual([year(n) for n in (1900, 1901, 2000, 2009, 2010)], ["nineteen hundred", "nineteen o one", "two thousand", "two thousand and nine", "twenty ten"])


class NotNews(unittest.TestCase):
    SORRY = "Sorry, this blog is currently unavailable. Please try again later."

    def test_live_pages_are_known(self):
        for title, link in (("Early Servais double puts Millwall in control vs Wolves LIVE!", "x/football/a-vs-b/live/560791"), ("World Darts", "x/darts/live-blog/12040/y"), ("LIVE: Budget day", "x/a"), ("Budget as it happened", "x/a")):
            self.assertTrue(desk._live({"title": title, "link": link}), title)
        for title, link in (("Cubans say they want lives to improve", "x/news/articles/a"), ("Medallist admits to affair in live TV interview", "x/a"), ("Liverpool live to fight on", "x/olive/a")):
            self.assertFalse(desk._live({"title": title, "link": link}), title)

    def test_an_empty_pages_words_are_dropped(self):
        self.assertEqual(desk._said_something(f"Millwall play Wolves. {self.SORRY}"), "Millwall play Wolves.")
        for t in ("The service was suspended, and passengers were told to try other routes.", "The video was not shown to the jury until Monday.", "The drug is no longer available on the NHS."):
            self.assertEqual(desk._said_something(t), t)

    def test_the_writer_is_not_given_them_and_may_not_say_them(self):
        asked = []
        reply = "HEAD: Millwall and Wolves clash\nREAD: Millwall play Wolves in the league this afternoon at home. Sorry the blog is unavailable."

        def ask(p):
            asked.append(p)
            return reply
        got = desk.write({"id": "a", "title": "Millwall play Wolves", "text": "Millwall play Wolves in the league this afternoon.", "link": "x"}, {**desk.DEFAULTS, "writer": True} if hasattr(desk, "DEFAULTS") else {"writer": True}, ask=ask, article=lambda _l: [self.SORRY])
        self.assertNotIn("currently unavailable", "".join(asked))
        self.assertEqual(got["by"], "feed")
        self.assertNotIn("unavailable", got["read"])


if __name__ == "__main__":
    unittest.main()
