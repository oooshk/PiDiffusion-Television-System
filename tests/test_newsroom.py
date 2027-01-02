"""The rolling news channel (newsroom/): what it takes from a feed, what it will read out,
how a half hour is filled, its day in the schedule, its page, and how it is played."""
import datetime as dt
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import wave
from email.utils import formatdate
from pathlib import Path
from unittest import mock

import auth

auth.PATH = Path(tempfile.mkdtemp()) / "auth.json"        # keep the login off and out of config/
import app as station                                     # noqa: E402
import channels                                           # noqa: E402
import direct_playout as dp                               # noqa: E402
import station_presets                                    # noqa: E402
import teletext_feeds                                     # noqa: E402
from newsroom import carry, desk, looks, pages, strip, studio, weather, wheel  # noqa: E402
from test_first_week import NewChannel                    # noqa: E402

LOCAL = {"REMOTE_ADDR": "127.0.0.1"}


def item(title, text="", ago=3600, **more):
    return {"title": title, "description": text, "source": "A Feed", "link": "https://news.example/" + title.replace(" ", "-"), "picture": "", "at": formatdate(time.time() - ago), **more}


class Away(unittest.TestCase):
    """In an empty folder, with one channel, 9."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        (self.dir / "config").mkdir()
        for target, name, value in ((channels, "config_path", self.where), (channels, "config_write_path", self.where), (desk, "HOME", self.dir / "cache/news")):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def where(self, filename, number=None, **_):
        return self.dir / "config" / filename

    def cfg(self, **asked):
        return desk.save({"enabled": True, **asked}, 9)


class FromTheFeeds(Away):
    def gather(self, feeds, **asked):
        secs = [{"id": k, "title": k, "stories": 3, "feeds": [{"name": k, "url": f"https://{k}.example"}]} for k in feeds]
        self.cfg(sections=secs, **asked)
        desk.gather(9, fetch=lambda f: feeds[f["name"]])
        return [s["title"] for s in desk.running_order(9)]

    def test_the_same_story_from_two_feeds_is_told_once(self):
        got = self.gather({"home": [item("Storm Eric to bring snow and ice across Scotland")],
                           "world": [item("Snow and ice across Scotland as Storm Eric arrives"), item("Election called in France")]})
        self.assertEqual(got, ["Storm Eric to bring snow and ice across Scotland", "Election called in France"])

    def test_old_stories_and_unwanted_words_are_left_out(self):
        got = self.gather({"home": [item("Quiz: how well do you know the year?"), item("Bridge opens", ago=3 * 86400), item("Rail fares frozen"), item("Footballer signs")]}, skip=["quiz", "footballer"])
        self.assertEqual(got, ["Rail fares frozen"])

    def test_a_lighter_story_keeps_for_a_week(self):
        got = self.gather({"home": [item("Bridge opens", ago=3 * 86400)], desk.FINALLY: [item("Dog finds its way home", ago=3 * 86400), item("Oldest cheese found", ago=9 * 86400)]})
        self.assertEqual(got, ["Dog finds its way home"])

    def test_a_feed_that_does_not_answer_keeps_what_it_had(self):
        feeds = {"home": [item("Rail fares frozen")], "world": [item("Election called in France")]}
        self.gather(feeds)
        feeds["home"] = []
        desk.gather(9, fetch=lambda f: feeds[f["name"]])
        self.assertEqual([s["title"] for s in desk.running_order(9)], ["Rail fares frozen", "Election called in France"])

    def test_what_the_owner_puts_at_the_top_leaves_out_and_writes(self):
        self.gather({"home": [item("One thing happened"), item("Another event entirely"), item("Third matter of note"), item("Fourth business today")]})
        by = {s["title"]: s["id"] for s in desk.stories(9)["items"]}
        self.cfg(top=[by["Third matter of note"]], hidden=[by["One thing happened"]])
        desk.add_own({"title": "Village fete", "text": "It rained.", "section": "home"}, 9)
        desk.add_own({"title": "Gone by", "text": "Over.", "section": "home", "until": "2020-01-01"}, 9)
        got = desk.running_order(9)
        self.assertEqual([s["title"] for s in got], ["Third matter of note", "Village fete", "Another event entirely"])
        self.assertEqual(desk.leads(got, desk.load(9))[0]["title"], "Third matter of note")

    def test_a_picture_is_taken_from_the_feed_at_full_size(self):
        import xml.etree.ElementTree as ET
        m = 'xmlns:media="http://search.yahoo.com/mrss/"'
        small = ET.fromstring(f'<item {m}><media:thumbnail width="240" url="https://ichef.bbci.co.uk/ace/standard/240/a.jpg"/></item>')
        self.assertEqual(teletext_feeds._picture(small), "https://ichef.bbci.co.uk/ace/standard/976/a.jpg")
        self.assertEqual(teletext_feeds._picture(ET.fromstring('<item><enclosure type="image/png" url="file:///etc/passwd"/></item>')), "")


class Words(unittest.TestCase):
    def test_figures_are_said_as_people_say_them(self):
        for a, b in (("Costs £2.5bn", "Costs 2.5 billion pounds."), ("Down to -8C", "Down to minus 8 degrees."), ("70mph winds", "70 miles per hour winds."),
                     ("A £1,400 bill", "A 1400 pounds bill."), ("Up 3%", "Up 3 percent."), ("The UK's plan", "The U K's plan.")):
            self.assertEqual(desk.spoken(a), b)

    SOURCE = "Rail fares in England will rise by 3.8% in March, ministers said. Passenger groups called it unfair."

    def reply(self, read, head="Rail fares to rise"):
        return f"HEAD: {head}\nFACT: Fares rise 3.8% in March\nREAD: {read}"

    def test_a_good_answer_is_used(self):
        got = desk.read_back(self.reply("Rail fares in England are to go up by 3.8% in March. Passenger groups say the rise is unfair."), self.SOURCE)
        self.assertEqual((got["head"], got["facts"]), ("Rail fares to rise", ["Fares rise 3.8% in March"]))
        self.assertIn("3.8 percent", got["read"])

    def test_what_is_not_in_the_source_is_never_read_out(self):
        for read, why in (("Rail fares in England are to go up by 4.9% in March. Passenger groups say it is unfair.", "4.9"),
                          ("Rail fares in England are to go up in March, and the minister Heidi Alexander said it was fair to all.", "Heidi"),
                          ("Too short.", "too short"), ("no such form", "")):
            with self.assertRaises(ValueError) as e:
                desk.read_back(self.reply(read) if why else read, self.SOURCE)
            self.assertIn(why, str(e.exception))

    def test_a_fact_on_the_screen_is_one_the_source_states(self):
        source = "The sale of cigarettes to anyone born on or after 1 January 2009 is banned. The law starts today. Shops face fines of £200."
        got = desk.read_back("HEAD: Cigarette ban begins\nFACT: Law starts January 2009\nFACT: Shops face fines of £200\nREAD: Cigarettes can no longer be sold to anyone born on or after the first of January 2009. Shops that do so face fines.", source)
        self.assertEqual(got["facts"], ["Shops face fines of £200"])

    def test_a_capital_that_begins_a_line_is_no_name(self):
        self.assertIsNone(desk.unsupported("Fares to rise\nEffective in March\nCommuters are cross. Anger grows.", "fares will rise in march and people are cross"))
        self.assertEqual(desk.unsupported("Fares to rise\nSaid by Effective Ltd", "fares will rise, said by ltd"), "the name Effective")

    def test_without_a_usable_answer_the_source_is_read(self):
        story = {"id": "a", "title": "Rail fares to rise", "text": self.SOURCE, "link": ""}
        for ask in (lambda p: self.reply("The Queen opened 900 stations in Atlantis today, to the delight of everybody who was there."), mock.Mock(side_effect=OSError)):
            got = desk.write(story, {"writer": True}, ask=ask, article=lambda link: [])
            self.assertEqual((got["by"], got["read"]), ("feed", desk.spoken(self.SOURCE)))

    def test_nothing_a_voice_trips_over_is_read_out(self):
        for a, b in (("Revealed: the plan — in full", "Revealed, the plan, in full."), ("A one-off; aged 10–15 (or so)…", "A one off, aged 10 to 15, or so."),
                     ("They won 2-1", "They won 2 1."), ("From 18:00 to 9:30", "From 6 pm to 9 30."), ("Snow above 200m", "Snow above 200 metres."),
                     ("20m households", "20 million households."), ("The U.S. and/or M&S", "The U S and or M and S."), ("Is it over? No - not yet: wait", "Is it over? No, not yet, wait.")):
            self.assertEqual(desk.spoken(a), b)
            self.assertNotRegex(desk.spoken(a), r"[:;()\[\]/–—…-]")

    def test_the_writer_is_asked_for_as_much_as_the_source_can_bear(self):
        """Asked for 110 words from a summary of 23, it made up the other 70."""
        long = "The bridge at Otley was closed on Monday after a lorry struck it. " * 20
        self.assertIn("110 to 150 words", desk.instructions({}, long))
        thin = desk.instructions({}, self.SOURCE)
        self.assertNotIn("110", thin)
        self.assertIn("no more than 25 words", thin)
        with self.assertRaisesRegex(ValueError, "longer than the story"):
            desk.read_back(self.reply("Rail fares in England will rise in March. Rail fares will rise in England. In March rail fares in England rise. Fares in England will rise. In England in March fares will rise. The rail fares rise in March."), self.SOURCE)
        self.assertIn("Mention the weather.", desk.instructions({"writing": "Mention the weather."}, long))
        self.assertNotIn("{", thin)

    def test_a_sentence_that_is_the_writers_own_idea_is_left_out(self):
        good = "Rail fares in England will rise in March. Passenger groups called the rise unfair."
        self.assertEqual(desk.borne_out(good + " Engineers celebrated their wonderful holiday abroad.", self.SOURCE), good)

    def test_it_has_a_second_go_and_is_told_what_was_wrong(self):
        asked, answers = [], [self.reply("Rail fares in England will rise by 9.9% in March. Passenger groups called it unfair."), self.reply("Rail fares in England will rise by 3.8% in March. Passenger groups called it unfair.")]
        got = desk.write({"id": "a", "title": "Rail fares to rise", "text": self.SOURCE, "link": ""}, {"writer": True}, ask=lambda p: (asked.append(p), answers[len(asked) - 1])[1], article=lambda link: [])
        self.assertEqual((got["by"], len(asked)), ("writer", 2))
        self.assertIn("the figure 9.9", asked[1])

    def test_the_owners_words_are_left_alone(self):
        got = desk.write({"id": "own-1", "title": "Fete", "text": "Gran won 900 raffles."}, {"writer": True}, ask=mock.Mock(side_effect=AssertionError))
        self.assertEqual((got["read"], got["by"]), ("Gran won 900 raffles.", "you"))


def piece(secs, kind="story"):
    return {"spec": {"kind": kind}, "secs": secs, "title": kind, "strip": True, "said": []}


class HalfHour(unittest.TestCase):
    def fill(self, need, stories, brief=True):
        opening = [piece(18, "titles"), piece(24, "heads"), piece(5.6, "hit")]
        sections = [[piece(2, "card")] + [piece(s) for s in row] for row in stories]
        closing = [piece(2, "card"), piece(31, "weather")]
        made = (lambda room: piece(8 * min(8, int(room // 8)), "brief") if room >= 8 else None) if brief else lambda r: None
        return studio.plan(need, opening, sections, closing, piece(20, "heads"), made)

    def test_it_is_as_long_as_it_has_to_be(self):
        for need in (290, 600, 1100.5, 1589, 1800):
            for rows in ([[20, 24, 19], [31, 18]], [[22] * 6] * 6, [[14]], []):
                got, left = self.fill(need, rows)
                self.assertAlmostEqual(sum(p["secs"] for p in got) + left, need, 3)
                self.assertTrue(studio.COUNT[0] <= left <= studio.COUNT[1], (need, rows, left))
                kinds = [p["spec"]["kind"] for p in got]
                self.assertEqual(kinds[:3], ["titles", "heads", "hit"])
                self.assertEqual(kinds.count("weather"), 1)

    def test_news_in_brief_is_now_and_then(self):
        """Eight lots of it in one half hour, and four in a row (2 January 2027)."""
        def made(room):
            return piece(45, "brief") if room >= 45 else piece(room, "brief") if room >= 9 else None
        opening, closing = [piece(18, "titles"), piece(26, "heads"), piece(5.6, "hit")], [piece(2, "card"), piece(24, "weather")]
        half_four = [[58, 10, 52, 12, 79, 87, 49, 84, 45, 13], [12, 57, 14, 15, 57], [52], [33]]
        for rows, most in ((half_four, 4), ([[50] * 4] * 7, 3), ([[50, 50], [50, 50], [50, 50], [50]], 7)):
            sections = [[piece(2, "card")] + [piece(s) for s in row] for row in rows]
            got, left = studio.plan(1600, opening, sections, closing, piece(20, "heads"), made)
            kinds = [p["spec"]["kind"] for p in got]
            self.assertLessEqual(kinds.count("brief"), most, rows)
            self.assertGreater(kinds.count("brief"), 0)
            self.assertFalse(any(a == b == "brief" for a, b in zip(kinds, kinds[1:])), "never two together")
            self.assertTrue(studio.COUNT[0] <= left <= studio.COUNT[1])

    def test_the_adverts_come_between_two_stories(self):
        got, _ = self.fill(1589, [[22] * 6] * 6)
        got.append(piece(40, "count"))
        ats = studio.breaks_at(got, 2, 3)
        self.assertEqual(len(ats), 2)
        self.assertGreater(ats[1] - ats[0], 120)
        t, ends = 0, {}
        for p in got:
            t += p["secs"]
            ends[round(t, 2)] = p["spec"]["kind"]
        for at in ats:
            self.assertIn(at, ends)
            self.assertNotEqual(ends[at], "card")

    def test_it_says_what_comes_next(self):
        self.assertEqual(studio._clock(dt.datetime(2027, 1, 1, 13, 0), 1590), "1.30")
        self.assertEqual(studio._clock(dt.datetime(2027, 1, 1, 11, 30), 1590), "12 o'clock")

    def test_subtitles_follow_what_is_said(self):
        got = studio._subtitles([(61.5, 71.5, "One short sentence here for you. " * 4)])
        self.assertTrue(got.startswith("1\n00:01:01,500 --> "))
        self.assertIn("00:01:11,500", got.splitlines()[-3] + got.splitlines()[-2] + got)
        self.assertLessEqual(max(len(x) for x in got.splitlines()), 42)


class Studio(Away):
    """A half hour made through to the end, with a hum for a voice and nothing really drawn."""

    def setUp(self):
        super().setUp()
        self.ran = []

        def say(text, who, rate):
            import numpy as np
            return 0.3 * np.sin(np.arange(int(22050 * max(1, len(text.split()) / 2.7))) / 9), 22050

        def run(cmd, timeout, first=False):
            self.ran.append(cmd)
            if cmd[-1] != "-":                                          # a listen, not a film
                Path(cmd[-1]).write_bytes(b"film")
            return mock.Mock(returncode=0, stderr="")
        self.really = studio._run
        for target, name, value in ((studio, "_say_it", say), (studio, "_run", run), (studio, "newsreaders", lambda cfg: [{"id": "a", "provider": "piper"}, {"id": "b", "provider": "piper"}]),
                                    (weather, "forecast", lambda towns: []), (studio, "_name", lambda n: {"name": "PDNN"})):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.cfg(writer=False)
        import random
        r = random.Random(1)
        words = iter(" ".join("".join(r.choice("bcdfglmnprst") + r.choice("aeiou") for _ in range(4)) for _ in range(5)).capitalize() for _ in range(3000))
        desk.gather(9, fetch=lambda f: [item(next(words), f"{next(words)} {next(words)} it was said.") for _ in range(8)])
        self.assertGreater(len(desk.running_order(9)), 30)

    def film_all(self):
        cfg = desk.load(9)
        for s in studio.order(9, cfg):
            self.assertTrue(studio.made(9, s) or studio.film_story(9, s, cfg, studio.newsreaders(cfg)))

    def test_from_the_feeds_to_a_half_hour(self):
        when = dt.datetime(2027, 1, 1, 13, 0)
        silent = studio.edition(9, when, 1589, 2, now=when - dt.timedelta(minutes=5))      # before anybody has read anything
        heads, told = self.heads(silent)
        self.assertEqual(len(heads), 2)                                 # no time for more, and no headline without a report
        self.assertLessEqual(set(heads), set(told))
        films = [r["kind"] for r in silent["rows"] if r["kind"] in ("heads", "story", "weather")]
        self.assertLess(len(set(films)) + len(set(told)), 6, "a new channel waits too long for its first news: these are what take a Pi minutes")
        self.film_all()
        ed = studio.edition(9, when, 1589, 2, {"what": "SPECIAL REPORT", "next": "The Canals"})
        self.assertAlmostEqual(ed["secs"], 1589 + studio.SPARE, 1)
        self.assertEqual(len(ed["breaks"]), 2)
        self.assertEqual(ed["rows"][-1]["kind"], "count")
        self.assertTrue(Path(ed["file"]).exists() and Path(ed["file"]).with_suffix(".srt").exists())
        words = " ".join(Path(ed["file"]).with_suffix(".srt").read_text().split())
        one = next(p for p in ed["pieces"] if p["spec"]["kind"] == "story")
        at = lambda a: studio._subtitles([(a, a + 1, "x")]).split("\n")[1][:12]  # noqa: E731
        start = next(r["at"] for r in ed["rows"] if r["kind"] == "story")
        self.assertNotIn(at(start + one["said"][0][0]), words, "a headline is on the screen already")
        self.assertIn(at(start + one["said"][1][0])[:8], words, "the story is not")
        self.assertEqual(studio.editions(9)[0]["at"], "2027-01-01_1300")
        self.assertTrue((desk.home(9) / "news.mkv").exists())
        for a, b in ed["strips"]:
            self.assertFalse(any(a < cut < b for cut in ed["breaks"]), "the strip is up as the adverts start")

    def test_clearing_it_out_leaves_what_is_on_and_what_is_the_owner_s(self):
        self.film_all()
        when = dt.datetime(2027, 1, 1, 13, 0)
        on = studio.edition(9, when, 1589, 2, now=when)
        later = studio.edition(9, when.replace(hour=14), 1589, 2, now=when)
        desk.add_own({"title": "Fete on Sunday", "text": "It is on the green.", "section": "home"}, 9)
        settings = desk.load(9)
        (desk.home(9) / "films" / "mine.mkv").write_text("not one of ours")
        self.assertGreater(studio.clear(9, when.replace(minute=10)), 0)
        self.assertEqual(desk.stories(9)["items"], [])
        self.assertEqual(desk.load(9), settings)
        self.assertEqual([e["at"] for e in studio.editions(9)], [on["at"]])
        self.assertFalse(Path(later["file"]).exists())
        self.assertTrue(all(Path(p["path"]).exists() for p in on["pieces"]), "the player has it open")
        self.assertTrue((desk.home(9) / "films" / "mine.mkv").exists())
        self.assertTrue(studio.standby(9).exists())
        TheDay.put(self, [TheDay.news(self, f"{h:02d}:{m:02d}") for h in range(24) for m in (0, 30)])
        shown = lambda h, m: wheel.live(TheDay.news(self, f"{h:02d}:{m:02d}"), 9, when.replace(hour=h, minute=m))["media"]  # noqa: E731
        for late in ("repeat", "once"):
            self.cfg(late=late)
            (desk.home(9) / "seen.json").unlink(missing_ok=True)
            self.assertEqual([studio.is_cards(9, shown(*t)) for t in ((13, 0), (13, 30), (14, 0))], [True] * 3, "it is not put on again")
        self.assertIsNone(carry._edition(9, when), "nor on another channel")
        desk._write(desk.home(9) / "stories.json", {"at": time.time(), "tried": time.time(), "items": []})
        for at, want in ((when.replace(minute=35), 30), (when.replace(minute=10), 30)):
            with mock.patch.object(studio, "edition", return_value=None) as makes, mock.patch.object(studio, "repeat") as again:
                studio.tick(9, at, True)
            self.assertEqual(makes.call_args[0][1].minute, want, "news is made for a half hour that has begun, and not from the old one")
            again.assert_not_called()
        self.assertEqual(studio.clear(9, when), 0, "a second time there is nothing left to throw out")

    def test_clearing_it_out_puts_the_cards_on_if_it_is_being_watched(self):
        for on, playing, want in ((9, ({"at": "x"}, 9), True), (9, (None, 9), False), (9, None, False), (3, ({"at": "x"}, 9), False)):
            p = mock.Mock(_channel_number=on)
            p._news_playing.return_value = playing
            with mock.patch.object(studio, "_player", lambda: p):
                self.assertEqual(studio.off_the_screen(9), want, (on, playing))
            self.assertEqual(p.rejoin.called, want)
        self.assertFalse(studio.off_the_screen(9), "no player")

    def test_with_few_reports_it_is_filled_with_other_news_read_aloud(self):
        """The first half hour live had one report, and went round every minute and a half."""
        cfg, when = desk.load(9), dt.datetime(2027, 1, 1, 3, 0)
        for s in studio.order(9, cfg)[:2]:
            studio.film_story(9, s, cfg, studio.newsreaders(cfg))
        specs = []
        with mock.patch.object(studio, "make", lambda n, spec, real=studio.make: (specs.append(spec), real(n, spec))[1]):
            ed = studio.edition(9, when, 1589, 2, now=when - dt.timedelta(minutes=11.9))
            self.assertFalse(any(s.get("voices") for s in specs if s["kind"] == "brief"), "no time left to record them")
            specs.clear()
            ed = studio.edition(9, when, 1589, 2, now=when - dt.timedelta(minutes=13))
        briefs = [s for s in specs if s["kind"] == "brief"]
        heads = [r["head"] for s in briefs for r in s["stories"]]
        self.assertGreater(len(heads), 40)
        self.assertGreater(len(set(heads)), 30)
        self.assertLessEqual(max(map(heads.count, heads)) - min(map(heads.count, heads)), 1, "all of them before any again")
        for s in briefs:
            self.assertEqual(len(s["voices"]), 2 * len(s["stories"]), "a headline, and the rest of it")
            self.assertAlmostEqual(sum(r["secs"] for r in s["stories"]), s["secs"], 1)
        told = [r["title"] for r in ed["rows"] if r["kind"] == "story"]
        self.assertLessEqual(max(map(told.count, told)), 4)

    def test_reports_join_take_turns_and_drop_off(self):
        self.film_all()
        cfg, when = desk.load(9), dt.datetime(2027, 1, 1, 13, 0)
        first = desk.running_order(9)
        r = iter(range(9999))
        desk.gather(9, fetch=lambda f: [item(f"Brandnew{next(r)} zonk{next(r)} quib{next(r)}", f"Flarn{next(r)} dro{next(r)} happened.") for _ in range(8)])       # the feeds have all moved on
        new = desk.running_order(9)
        self.assertFalse({s["id"] for s in first} & {s["id"] for s in new})
        pool = desk.pool(9, new, cfg)
        self.assertEqual({s["id"] for s in pool}, {s["id"] for s in first}, "what was filmed is kept")
        self.assertFalse({s["id"] for s in desk.others(9, new, cfg)} & {s["id"] for s in first})
        self.film_all()
        with mock.patch.object(studio, "made", lambda n, s, real=studio.made: (m := real(n, s)) and {**m, "secs": 55.0}):
            a, b = (self.heads(studio.edition(9, when.replace(hour=h), 1589, 2, now=when))[1] for h in (13, 14))
        self.assertEqual(max(a.count(x) for x in a), 1, "nothing twice in one half hour")
        self.assertGreater(len(set(b) - set(a)), len(set(b)) * 0.6, "and mostly others the next hour")
        have = desk.stories(9)
        desk._write(desk.home(9) / "stories.json", {**have, "items": [{**s, "at": time.time() - 25 * 3600} for s in have["items"]]})
        self.assertEqual(desk.pool(9, [], cfg), [], "a day old, it drops off")

    def test_the_news_in_brief_is_what_has_not_been_read_out(self):
        self.film_all()
        specs = []
        with mock.patch.object(studio, "make", lambda n, spec: (specs.append(spec), studio.film(n, spec))[1]):
            studio.edition(9, dt.datetime(2027, 1, 1, 13, 0), 1589, 2)
        brief = next(s for s in specs if s["kind"] == "brief")
        read = {s["script"]["head"] for s in desk.running_order(9)}
        self.assertFalse(read & {s["head"] for s in brief["stories"]})

    def test_in_brief_the_headline_is_read_and_then_the_rest(self):
        cfg, who = desk.load(9), [{"id": "a", "provider": "piper"}]
        blast = {"id": "1", "section": "world", "section_title": "THE WORLD", "title": "Explosion shakes New York street", "text": "The blast, which appears to be accidental, happened in the East Village at midday."}
        bare = {"id": "2", "section": "world", "section_title": "THE WORLD", "title": "Pope gets a puppy", "text": "It is white."}
        self.assertEqual(desk.in_brief(blast), ["Explosion shakes New York street.", blast["text"]])
        self.assertEqual(desk.in_brief({**blast, "script": {"head": "Blast in New York"}})[0], "Blast in New York.")
        self.assertEqual(desk.in_brief(bare), ["Pope gets a puppy. It is white."], "its headline is in it already")
        self.assertEqual(len(desk.in_brief({**blast, "text": "Explosion shakes street in New York, New York street explosion shakes"})), 1)
        with mock.patch.object(studio, "read", lambda n, t, *a: Path(t[:5] + ".wav")), mock.patch.object(studio, "length", lambda v: 3.0):
            spec = studio._brief(9, [blast, bare], 60, cfg, who)["spec"]
        self.assertEqual([(a, b) for a, b, _ in spec["said"]], [(0.7, 3.7), (4.2, 7.2), (9.7, 12.7)])
        self.assertEqual([v["at"] for v in spec["voices"]], [0.7, 4.2, 9.7])
        self.assertEqual(sum(r["secs"] for r in spec["stories"]), spec["secs"])
        with mock.patch.object(studio, "read", lambda n, t, *a: None if t.startswith("The blast") else Path("v.wav")), mock.patch.object(studio, "length", lambda v: 3.0):
            self.assertEqual(studio._brief(9, [blast], 60, cfg, who)["spec"]["voices"], [], "never the headline alone because there was no time for the rest")

    def test_the_lighter_ones_are_told_and_never_in_brief(self):
        cfg = desk.load(9)
        todo = desk.to_film(studio.order(9, cfg), cfg)
        self.assertEqual({s["id"] for s in todo}, {s["id"] for s in studio.order(9, cfg)})
        n = len(desk.leads(todo, cfg))
        self.assertEqual([s["section"] == desk.FINALLY for s in todo[:n + 3]], [False] * n + [True, True, False], "made right after the headlines'")
        rest = [s["section"] for s in todo[n + 2:]]
        self.assertEqual(len(set(rest[:4])), 4, "then one from each section in turn")
        for filmed in (False, True):                    # just cleared out; and with everything made
            if filmed:
                self.film_all()
            specs = []
            with mock.patch.object(studio, "make", lambda n, spec: (specs.append(spec), studio.film(n, spec))[1]):
                studio.edition(9, dt.datetime(2027, 1, 1, 13, 0), 1589, 2)
            said = {r["section"] for s in specs if s["kind"] == "brief" for r in s["stories"]}
            self.assertTrue(said)
            self.assertNotIn("AND FINALLY", said)
        self.assertFalse(desk.light({"section": desk.FINALLY}, {"look": looks.SPORT}), "there it is the other sports")

    def test_the_music_goes_away_under_whoever_speaks_next(self):
        """After a reminder of the headlines it stopped dead (2 January 2027)."""
        import subprocess
        import numpy as np
        from newsroom import draw
        d = desk.home(9) / "films"
        d.mkdir(parents=True, exist_ok=True)

        def sound(f):
            got = subprocess.run(["ffmpeg", "-v", "error", "-i", str(f), "-f", "f32le", "-ac", "1", "-ar", str(draw.RATE), "-"], capture_output=True, check=True).stdout
            return np.frombuffer(got, "<f4")
        report = d / "report.mkv"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=navy:s=1280x720:r=25", "-f", "lavfi", "-i", f"anullsrc=r={draw.RATE}:cl=stereo", "-t", "10", "-c:v", "libx264", "-preset", "ultrafast",
                        "-pix_fmt", "yuv420p", "-c:a", "flac", "-frame_size", str(draw.BLOCK), "-sample_fmt", "s16", str(report)], check=True)
        draw.run_on({"of": str(report), "kind": "heads", "from": 12.0}, d / "on.mkv")
        heads = draw.sound({"kind": "heads", "name": "PDNN", "secs": 12.0, "music": [{"what": "bed", "secs": 12.0}], "ends": "on"}, desk.home(9) / "music").mean(axis=1)
        x = sound(d / "on.mkv")
        rms = lambda a: float(np.sqrt((a ** 2).mean()))  # noqa: E731
        each = [rms(x[i * draw.RATE:(i + 1) * draw.RATE]) for i in range(10)]
        self.assertAlmostEqual(len(x), len(sound(report)), delta=draw.BLOCK)
        self.assertGreater(each[0], 0.6 * rms(heads[-draw.RATE:]), "it goes on as it was")
        self.assertGreater(rms(heads[-draw.RATE // 50:]), 0.2 * rms(heads[-draw.RATE:]), "and did not end before it")
        self.assertLess(each[4], 0.35 * each[0])
        self.assertLess(max(each[6:]), 1e-4, "and then is gone")
        k = lambda *kinds: [{"spec": {"kind": x}, "secs": 10.0} for x in kinds]  # noqa: E731
        row = k("heads", "hit", "story", "brief", "story", "heads", "story", "brief", "card", "story")
        self.assertEqual(studio._goes_on(row, []), {4, 6})
        self.assertEqual(studio._goes_on(row, [40.0]), {6}, "not after the adverts")

    def test_the_countdown_is_really_drawn(self):
        """Its "of" was taken for the report that music goes on under, and no half hour could
        be finished (2 January 2027). Everything else here only pretends to draw."""
        import subprocess
        import sys
        end = studio._end(9, dt.datetime(2027, 1, 1, 13, 0), 1589, 4.0, None)["spec"]
        d = desk.home(9) / "films"
        d.mkdir(parents=True, exist_ok=True)
        (d / "end.json").write_text(json.dumps({**end, "secs": 1.0}))
        r = subprocess.run([sys.executable, "-m", "newsroom.draw", str(d / "end.json"), str(d / "end.mkv")], capture_output=True, text=True)
        self.assertEqual((r.returncode, (d / "end.mkv").exists()), (0, True), r.stderr[-300:])

    def test_the_titles_come_with_it(self):
        import subprocess
        studio._run = self.really
        for what, secs in (("titles", studio.TITLES), ("hit", studio.HIT)):
            f = studio.make(9, {"kind": what, "secs": secs, "name": "PDNN"})
            got = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_name,width,height,r_frame_rate,sample_rate:format=duration", "-of", "json", str(f)], capture_output=True, text=True).stdout
            got = json.loads(got)
            self.assertAlmostEqual(float(got["format"]["duration"]), secs, 1)
            v, a = got["streams"]                                       # as draw.py makes all the others, or they could not be joined
            self.assertEqual((v["codec_name"], v["width"], v["height"], v["r_frame_rate"], a["codec_name"], a["sample_rate"]), ("h264", 1280, 720, "25/1", "flac", "48000"))
        self.assertIsNone(studio._ready({"kind": "titles", "name": "Another News"}))

    def test_a_half_hour_can_be_heard_after_its_titles(self):
        """Live, 1 January 2027: 3.00 went out with sound for eight seconds. The titles'
        sound was in shorter blocks than the Pi makes, and theirs is the label that counts."""
        import subprocess
        studio._run = self.really
        d = desk.home(9)
        d.mkdir(parents=True, exist_ok=True)

        def piece(name, block, secs=3):
            f = d / name
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=navy:s=1280x720:r=25", "-f", "lavfi", "-i", "sine=440:r=48000", "-t", str(secs), "-ac", "2",
                            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "flac", "-sample_fmt", "s16", "-frame_size", str(block), str(f)], check=True)
            return f

        def join(*files):
            return studio._join(9, dt.datetime(2027, 1, 1, 3, 0), [{"path": str(f), "secs": 3.0, "strip": False, "spec": {"kind": "brief"}, "title": "", "said": []} for f in files], [], lambda: False)
        short, long = piece("short.mkv", 2048), piece("long.mkv", 4608)
        with self.assertRaisesRegex(RuntimeError, "no sound 3 seconds in"):
            join(short, long, long)
        self.assertEqual(list((d / "editions").glob("*")), [], "and nothing silent is left to be put out")
        with mock.patch.object(studio, "_ready", lambda spec: short if spec["kind"] == "titles" else None):
            titles = studio.make(9, {"kind": "titles", "name": "PDNN"})
        here = piece("here.mkv", 0)                                     # whatever this machine makes
        self.assertTrue(join(titles, here, here))

    def test_cards_of_its_own_until_there_is_news(self):
        import subprocess
        from newsroom import pages
        f = studio.standby(9)
        probe = lambda f, what: subprocess.run(["ffprobe", "-v", "error", "-show_entries", what, "-of", "csv=p=0", str(f)], capture_output=True, text=True).stdout.split()
        self.assertAlmostEqual(float(probe(f, "format=duration")[0]), 1620, delta=2)
        self.assertEqual(float(probe(studio.READY / "holding.mkv", "format=duration")[0]) // 1, pages.HELD * 12)
        self.assertEqual(pages.HELD * 37.5 * len(looks.word("holding")) % 360, 0, "the world jumps when it goes round again")
        self.assertEqual(self.ran, [])

    def test_the_cards_stay_as_they_are_when_the_news_comes(self):
        studio.standby(9)
        f = studio.cards(9)
        self.assertEqual(f.name, "cards.mkv")
        was = f.stat().st_ino
        new = desk.home(9) / "new.mkv"
        new.write_bytes(b"news")
        studio._stand_by(9, new)                    # the player would end a programme changed under it
        self.assertEqual(studio.cards(9).stat().st_ino, was)
        self.assertEqual((desk.home(9) / "news.mkv").read_bytes(), b"news")

    def test_two_present_together(self):
        cfg, who = {**desk.load(9), "together": True}, [{"id": "a", "provider": "piper"}, {"id": "b", "provider": "piper"}]
        story = lambda i, **k: {"id": f"s{i}", "title": f"Story {i}", "section": cfg["sections"][0]["id"], "section_title": "X", "text": "", **k}  # noqa: E731
        rows = [story(1), story(2), story(3)]
        with mock.patch.object(desk, "running_order", lambda n, c: rows):
            self.assertEqual([studio._reader(s, cfg, who)["id"] for s in studio.order(9, cfg)], ["a", "b", "a"])
            rows[:] = [story(0), story(1, film={"turn": 0}), story(2, film={"turn": 1}), story(4)]      # news has come in above them
            got = studio.order(9, cfg)
            self.assertEqual([studio._reader(s, cfg, who)["id"] for s in got][1:], ["a", "b", "a"], "what was filmed would be made again")
            self.assertEqual({studio._reader(s, {**cfg, "together": False}, who)["id"] for s in got}, {"a"}, "a section each")
        said = []
        with mock.patch.object(studio, "read", lambda n, t, w, r, *a: said.append(w["id"]) or Path("v.wav")), mock.patch.object(studio, "length", lambda v: 3.0):
            heads = [story(i) for i in range(4)]
            studio.heads_spec(9, heads, cfg, who, dt.datetime(2027, 1, 1, 9))
            studio.heads_spec(9, heads, cfg, who, dt.datetime(2027, 1, 1, 9), again=True)
            self.assertEqual(said, ["a", "a", "b", "a", "b"] + ["b", "b", "a", "b", "a"])
            said.clear()
            with mock.patch.object(studio.weather, "forecast", lambda t: [1]), mock.patch.object(studio.weather, "said", lambda t: ["Dry."]):
                studio.weather_spec(9, cfg, who, dt.datetime(2027, 1, 1, 9))
                studio.weather_spec(9, {**cfg, "together": False}, who, dt.datetime(2027, 1, 1, 9))
            self.assertEqual(said, ["b", "a"])

    def heads(self, ed):
        """The headlines of a half hour, and the stories told in it."""
        script = {desk.spoken(s["script"]["head"]): s["script"]["head"] for s in desk.running_order(9) if s.get("script")}
        said = [x for p in ed["pieces"] if p["title"] == "Headlines" for _, _, x in p["said"]]
        return list(dict.fromkeys(script[x] for x in said if x in script)), [p["title"] for p in ed["pieces"] if p["spec"]["kind"] == "story"]

    def test_every_headline_has_a_report_and_it_ends_on_a_lighter_note(self):
        when = dt.datetime(2027, 1, 1, 13, 0)
        ed = studio.edition(9, when, 1589, 2, now=when - dt.timedelta(minutes=22))
        heads, told = self.heads(ed)
        self.assertEqual(len(heads), 4, "there was time to read all four")
        self.assertLessEqual(set(heads), set(told))
        self.film_all()
        light = {s["script"]["head"] for s in desk.running_order(9) if s["section"] == desk.FINALLY}
        both = []
        for hour in (13, 14):
            with mock.patch.object(studio, "made", lambda n, s, real=studio.made: (m := real(n, s)) and {**m, "secs": 55.0}):       # as long as they really are
                ed = studio.edition(9, when.replace(hour=hour), 1589, 2, now=when - dt.timedelta(minutes=22))
            heads, told = self.heads(ed)
            self.assertLessEqual(set(heads), set(told))
            self.assertFalse(set(heads) & light)
            self.assertEqual(len(set(told[-2:]) & light), 2)
            self.assertGreaterEqual(len({r["title"] for r in ed["rows"] if r["kind"] == "card"}), 6, "every section has a story")
            both.append(set(told[-2:]))
        self.assertFalse(both[0] & both[1], "other ones the next hour")

    def test_the_last_hours_news_again_at_half_past(self):
        self.film_all()
        ed = studio.edition(9, dt.datetime(2027, 1, 1, 13, 0), 1589, 2)
        n, ends = sum("newsroom.draw" in c for c in self.ran), []
        real = studio._end
        with mock.patch.object(studio, "_end", lambda *a: ends.append(real(*a)) or ends[-1]):
            for need in (1589, 1560, 1615):                             # no two half hours have adverts as long
                again = studio.repeat(9, json.loads(json.dumps(ed)), dt.datetime(2027, 1, 1, 13, 30), need, 2)
                self.assertAlmostEqual(again["secs"], need + studio.SPARE, 1)
                self.assertEqual([r["title"] for r in again["rows"]][:6], [r["title"] for r in ed["rows"]][:6])
                self.assertEqual((again["at"], len(again["breaks"])), ("2027-01-01_1330", 2))
        self.assertEqual({e["spec"]["next"] for e in ends}, {"at 2 o'clock"}, "the first counted down to half past")
        self.assertLessEqual(sum("newsroom.draw" in c for c in self.ran) - n, 3, "only the end of it is drawn again")
        self.assertIsNone(studio.repeat(9, ed, dt.datetime(2027, 1, 1, 13, 30), 700, 1), "a short one after a report is made for itself")

    def test_new_on_the_hour_and_the_same_at_half_past(self):
        slot = lambda h, m: {"at": dt.datetime(2027, 1, 1, h, m), "ends": dt.datetime(2027, 1, 1, h, m) + dt.timedelta(minutes=30), "need": 1589, "breaks": 2, "then": None}  # noqa: E731
        did = []
        desk._write(desk.home(9) / "stories.json", {**desk.stories(9), "at": time.time(), "tried": time.time()})
        for fresh, have, want in (("hour", ["2027-01-01_1300"], ["again 13:30"]), ("hour", ["2027-01-01_1200"], ["new 13:30"]), ("half", ["2027-01-01_1300"], ["new 13:30"])):
            did.clear()
            self.cfg(fresh=fresh, writer=False)
            with mock.patch.object(wheel, "news_slots", lambda n, now: [slot(13, 0), slot(13, 30), slot(14, 0)]), \
                    mock.patch.object(studio, "editions", lambda n: [{"at": a, "made": time.time(), "file": "/x"} for a in have]), \
                    mock.patch.object(studio, "edition", lambda n, at, *a: did.append(f"new {at:%H:%M}") or {}), \
                    mock.patch.object(studio, "repeat", lambda n, ed, at, *a: did.append(f"again {at:%H:%M}") or ed):
                studio.tick(9, dt.datetime(2027, 1, 1, 13, 16), True)
            self.assertEqual(did, want, (fresh, have))

    def test_a_page_is_up_long_enough_to_be_read(self):
        from newsroom import pages
        few, many = {"head": "Bridge opens", "text": "It did."}, {"head": "Bridge opens", "text": "word " * 60}
        self.assertEqual(pages.held(few), 12)
        self.assertGreaterEqual(pages.held(many), 24)
        paint = pages.painter({"kind": "brief", "stories": [{**few, "section": "A"}, {**many, "section": "B"}], "name": "PDNN"} | {"secs": 38})
        self.assertIs(paint(5), paint(11.9))
        self.assertIsNot(paint(11.9), paint(12.5))
        self.assertIs(paint(13), paint(37.9))

    def test_a_long_story_stands_still_once_its_picture_has_come_nearer(self):
        from newsroom import pages
        paint = pages.painter({"kind": "story", "secs": 60, "section": "BRITAIN", "head": "Bridge opens", "facts": ["It is long", "It is high"], "text": "", "picture": "", "source": "", "name": "PDNN"})
        self.assertIsNot(paint(5), paint(5.04))
        self.assertIs(paint(40), paint(59))
        still = sum(paint(t / 5) is paint(t / 5 + 0.04) for t in range(0, 295))
        self.assertGreater(still, 220, "the Pi draws every one of them")

    def test_the_newsreaders_are_seen(self):
        from newsroom import pages, presenters
        self.assertEqual(presenters.cast(["en_GB-cori-medium", "en_GB-northern_english_male-medium"]), ["a", "b"])
        for who in presenters.WHO:
            self.assertEqual(len(presenters._person(who)[1]), len(presenters.SHEET))
        cfg = desk.load(9)
        who = studio.newsreaders(cfg)
        s = studio.order(9, cfg)[0]
        studio.film_story(9, s, cfg, who)
        spec = studio.story_spec(9, s, cfg, who)
        d = spec["desk"]
        self.assertTrue(spec["said"][0][1] < d["secs"] < spec["said"][1][0], "the cut is between the headline and the story")
        paint = pages.painter(spec)
        talking, after = [paint(spec["said"][0][0] + i / 25) for i in range(0, 20, 2)], paint(spec["secs"] - 0.1)
        self.assertGreater(len({im.tobytes() for im in talking}), 2, "the mouth moves")
        self.assertNotEqual(talking[0].tobytes(), after.tobytes())
        heads = studio.heads_spec(9, [s], cfg, who, dt.datetime(2027, 1, 1, 5))
        self.assertEqual(len(heads["desk"]["cast"]), min(2, len(who)))
        up = studio._seated(heads)
        self.assertTrue(heads["said"][0][1] - 1.5 < up < heads["stories"][0]["at"], "the latest headlines run under them until theirs begin")
        pages.painter(heads)(1.0)
        off = {**cfg, "presenters": False}
        self.assertNotIn("desk", studio.story_spec(9, s, off, who))
        self.assertNotIn("desk", studio.heads_spec(9, [s], off, who, dt.datetime(2027, 1, 1, 5)))
        self.assertNotEqual(studio._wanted(s, cfg, who, studio._name(9)), studio._wanted(s, off, who, studio._name(9)))

    def test_sport_is_made_for_both_channels(self):
        from branding.pdnn import art
        from newsroom import pages, presenters
        cfg = desk.load(9)
        who = [{"id": "one", "provider": "piper"}, {"id": "two", "provider": "piper"}]
        sport, news = {"section": "sport", "turn": 0}, {"section": "world", "turn": 0}
        cfg.update(presenters=True, together=True)
        self.assertEqual((studio._face(sport, cfg, who), studio._reader(sport, cfg, who)["id"]), (presenters.SPORT, "two"))
        self.assertEqual(studio._reader(news, cfg, who)["id"], "one")
        with mock.patch.object(studio, "_name", lambda n: {"name": "PDNN"}):
            self.assertEqual((studio._too(9, sport), studio._too(9, news)), ({"too": "PDSN"}, {}))
        with mock.patch.object(studio, "_name", lambda n: {"name": "Town News"}):
            self.assertEqual(studio._too(9, sport), {})
        both, one = pages._ground("PDNN", "PDSN"), pages._ground("PDNN")
        self.assertEqual(both.getpixel((40, 300)), one.getpixel((40, 300)))
        r, g, b, _ = both.getpixel((1240, 300))
        self.assertGreater(g, b, "green at the other side")
        self.assertNotEqual(art.slabs(40, "PDSN").tobytes(), art.slabs(40, "PDNN").tobytes())

    def test_the_headline_is_read_again_before_its_story(self):
        cfg = desk.load(9)
        s = studio.order(9, cfg)[0]
        studio.film_story(9, s, cfg, studio.newsreaders(cfg))
        head, story = studio.made(9, desk.running_order(9)[0])["said"]
        self.assertEqual((head[2], story[2]), (desk.spoken(s["script"]["head"]), s["script"]["read"]))
        self.assertGreater(story[0], head[1] + 0.3)
        self.assertGreater(s["film"]["secs"], story[1])

    def test_nothing_is_made_twice(self):
        self.film_all()
        n, cfg = len(self.ran), desk.load(9)
        for s in studio.order(9, cfg):
            self.assertFalse(studio.film_story(9, s, cfg, studio.newsreaders(cfg)))
        self.assertEqual(len(self.ran), n)
        self.cfg(rate=1.2)                                              # but a new speed is a new reading
        cfg = desk.load(9)
        self.assertTrue(studio.film_story(9, studio.order(9, cfg)[0], cfg, studio.newsreaders(cfg)))

    def test_tidying_keeps_what_is_in_use_and_what_is_not_its_own(self):
        films = desk.home(9) / "films"
        films.mkdir(parents=True)
        for name, days in (("a" * 20 + ".mkv", 5), ("b" * 20 + ".mkv", 1), ("My holiday.mkv", 50)):
            (films / name).write_bytes(b"x")
            os.utime(films / name, (time.time() - days * 86400,) * 2)
        studio.tidy(9)
        self.assertEqual({f.name for f in films.iterdir()}, {"b" * 20 + ".mkv", "My holiday.mkv"})

    def test_a_recording_is_trimmed_and_evened_out(self):
        f = studio.read(9, "One two three four five.", {"id": "a", "provider": "piper"}, 1.0)
        with wave.open(str(f)) as w:
            self.assertEqual(w.getframerate(), 22050)
        self.assertAlmostEqual(studio.length(f), 5 / 2.7, 1)

    def test_a_picture_is_never_fetched_from_a_machine_at_home(self):
        with mock.patch("requests.get", side_effect=AssertionError("it was asked for")):
            for where in ("http://127.0.0.1/x.jpg", "http://192.168.1.50/x.jpg", "http://localhost:80/x.jpg"):
                self.assertEqual(studio.picture(9, where), "")


class TheDay(Away):
    def test_reports_come_from_their_own_folder(self):
        with tempfile.TemporaryDirectory() as t, mock.patch("duration_cache.get_duration", lambda p, **k: 1500.0):
            for i in range(30):
                Path(t, "old" if i % 2 else "", ).mkdir(exist_ok=True)
                Path(t, "old" if i % 2 else "", f"Report {i:02d}.mp4").write_bytes(b"x")
            Path(t, "notes.txt").write_text("no")
            self.assertEqual(len(wheel.folder(t)), 30)
            one = {"path": str(Path(t, "Report 00.mp4")), "title": "Mine", "until": ""}
            cfg = self.cfg(reports={"on": True, "every_hours": 3, "minute": 30, "items": [one], "folder": t})
            day, after = wheel.reports(cfg, "2027-01-01"), wheel.reports(cfg, "2027-01-02")
            self.assertEqual((day[0]["title"], len(day), len({r["path"] for r in day})), ("Mine", 11, 11))
            self.assertFalse({r["path"] for r in day[1:]} & {r["path"] for r in after[1:]}, "others the next day")
            cfg["reports"]["on"] = False
            self.assertEqual(wheel.reports(cfg, "2027-01-01"), [])
        cfg["reports"].update(on=True, items=[])
        self.assertEqual(wheel.reports(cfg, "2027-01-01"), [], "a folder that has gone")

    def test_reports_take_their_turn_and_the_half_hours_keep_their_times(self):
        cfg = self.cfg(reports={"every_hours": 3, "minute": 30, "items": []})
        films = [{"title": "A", "path": "/a", "minutes": 47}, {"title": "B", "path": "/b", "minutes": 28}]
        day = wheel.lay_out(0, 1440, cfg, films)
        at = 0
        for p in day:
            self.assertEqual(p["at"], at)
            at += p["minutes"]
            self.assertGreaterEqual(p["minutes"], 5)
        self.assertEqual(at, 1440)
        told = [(p["at"], p["report"]["title"]) for p in day if p.get("report")]
        self.assertEqual(told[:3], [(30, "A"), (210, "B"), (390, "A")])
        self.assertEqual([p["minutes"] for p in day if 200 <= p["at"] < 300], [28, 32, 30])
        self.assertEqual({p["minutes"] for p in wheel.lay_out(0, 1440, cfg, [])}, {30})

    def put(self, slots):
        (self.dir / "config/schedule.json").write_text(json.dumps({d: slots for d in ("thursday", "friday", "saturday")}))

    def news(self, at, mins=30, **more):
        return {"time": at, "duration": mins, "type": "programs", "title": "PDNN News", "news": "bulletin", "media": "/standby.mkv",
                "break_plan": [{"at": 600, "target": 105.5, "adverts": ["/ad"]}, {"at": 1200, "target": 95.5, "adverts": ["/ad"]}], **more}

    def test_it_knows_how_long_each_must_be_and_what_follows(self):
        self.put([self.news("23:00"), {**self.news("23:30", 60), "news": "report", "title": "The Canals"}, self.news("00:30")])
        rows = wheel.news_slots(9, dt.datetime(2027, 1, 1, 23, 10))
        self.assertEqual((rows[0]["need"], rows[0]["breaks"], rows[0]["then"]["next"]), (1599, 2, "The Canals"))
        self.assertEqual(rows[1]["at"], dt.datetime(2027, 1, 2, 0, 30))

    def test_what_is_played_is_the_half_hour_made_for_it_or_the_latest(self):
        ed = lambda at: {"at": at, "file": f"/{at}.mkv", "secs": 1600, "breaks": [500.0, 1100.0], "strips": []}  # noqa: E731
        with mock.patch.object(studio, "editions", lambda n: [ed("2027-01-01_1330"), ed("2027-01-01_1300"), ed("2027-01-01_1000")]):
            got = wheel.live(self.news("13:00"), 9, dt.datetime(2027, 1, 1, 13, 4))
            self.assertEqual((got["media"], [b["at"] for b in got["break_plan"]]), ("/2027-01-01_1300.mkv", [500.0, 1100.0]))
            self.assertEqual(wheel.live(self.news("12:00"), 9, dt.datetime(2027, 1, 1, 12, 0))["media"], "/2027-01-01_1000.mkv")
        with mock.patch.object(studio, "editions", lambda n: []):
            self.assertEqual(wheel.live(self.news("13:00"), 9, dt.datetime(2027, 1, 1, 13, 4))["media"], str(studio.READY / "holding.mkv"))

    def test_what_is_on_when_the_next_half_hour_is_late(self):
        self.put([self.news(f"{h:02d}:{m:02d}") for h in range(24) for m in (0, 30)])
        at = lambda h, m: dt.datetime(2027, 1, 1, h, m)  # noqa: E731
        ed = {"at": "2027-01-01_1300", "file": "/one.mkv", "secs": 1600, "breaks": [], "strips": [], "made": at(12, 55).timestamp()}
        cards = str(studio.READY / "holding.mkv")
        for late, want in (("repeat", ["/one.mkv"] * 4), ("once", ["/one.mkv"] * 2 + [cards] * 2), ("cards", ["/one.mkv"] + [cards] * 3)):
            self.cfg(late=late, fresh="half")
            self.nobody()
            with mock.patch.object(studio, "editions", lambda n: [ed]):
                self.assertEqual([wheel.live(self.news(f"{w.hour:02d}:{w.minute:02d}"), 9, w)["media"] for w in (at(13, 0), at(13, 30), at(14, 0), at(14, 30))], want, late)
                self.assertEqual(studio.due(9, at(13, 40)), at(14, 0) if late == "repeat" else None, late)      # the cards do not promise what is not being made
                # Finished late, it has not been on: it is not a repeat at half past.
                self.nobody()
                with mock.patch.object(studio, "editions", lambda n: []):
                    self.assertEqual(wheel.live(self.news("13:00"), 9, at(13, 0))["media"], cards)
                with mock.patch.dict(ed, {"made": at(13, 10).timestamp()}):
                    self.assertEqual(wheel.live(self.news("13:30"), 9, at(13, 30))["media"], "/one.mkv", late)
        self.nobody()
        self.cfg(late="cards", fresh="hour")                            # what is meant to be on again at half past is not late
        with mock.patch.object(studio, "editions", lambda n: [ed]):
            self.assertEqual([wheel.live(self.news(f"{w.hour:02d}:{w.minute:02d}"), 9, w)["media"] for w in (at(13, 0), at(13, 30), at(14, 0))], ["/one.mkv"] * 2 + [cards])
        self.cfg(late="tomorrow")
        self.assertEqual(desk.load(9)["late"], "cards")

    def nobody(self):
        (desk.home(9) / "seen.json").unlink(missing_ok=True)

    def test_turning_over_shows_the_last_news_however_long_ago_it_was_made(self):
        """1 January 2027: turned to at 18:01, PDSN had news from four o'clock and showed its
        cards, with two advert breaks one after another."""
        self.put([self.news(f"{h:02d}:{m:02d}") for h in range(24) for m in (0, 30)])
        at = lambda h, m: dt.datetime(2027, 1, 1, h, m)  # noqa: E731
        ed = {"at": "2027-01-01_1600", "file": "/four.mkv", "secs": 1600, "breaks": [500.0, 1100.0], "strips": [], "made": at(16, 5).timestamp()}
        new = {**ed, "at": "2027-01-01_1830", "file": "/new.mkv", "made": at(18, 4).timestamp()}
        on = lambda h, m, late=0: wheel.live(self.news(f"{h:02d}:{m:02d}"), 9, at(h, m + late))  # noqa: E731
        for late in ("repeat", "once", "cards"):
            self.cfg(late=late, fresh="hour")
            self.nobody()
            with mock.patch.object(studio, "editions", lambda n: [ed]):
                self.assertEqual([on(18, 0, 1)["media"], on(18, 0, 9)["media"]], ["/four.mkv"] * 2, late)       # and after a look at another channel
            with mock.patch.object(studio, "editions", lambda n: [new, ed]):
                self.assertEqual(on(18, 0, 12)["media"], "/four.mkv", "not before its time")
                self.assertEqual(on(18, 30)["media"], "/new.mkv", late)
        # Seen as often as it may be, it gives way to the cards, which have no adverts in them ...
        self.cfg(late="cards", fresh="half")
        self.nobody()
        with mock.patch.object(studio, "editions", lambda n: [ed]):
            on(18, 0, 1)
            self.assertEqual(studio.due(9, at(18, 1)), None)
            got = on(18, 30)
            self.assertEqual((got["media"], got["break_plan"]), (str(studio.READY / "holding.mkv"), []))
            self.assertEqual(on(19, 0)["media"], str(studio.READY / "holding.mkv"), "the cards are not a fresh start")
            # ... until somebody turns over again.
            self.assertEqual(on(21, 0, 5)["media"], "/four.mkv")

    def test_an_edition_is_made_just_before_it_is_wanted(self):
        self.cfg(refresh_minutes=30, fresh="half")
        desk._write(desk.home(9) / "stories.json", {"at": time.time(), "tried": time.time(), "items": []})
        self.put([self.news("13:00"), self.news("13:30"), self.news("14:00")])
        made = []
        have = [{"at": "2027-01-01_1300", "made": time.time(), "file": "", "secs": 1}]
        with mock.patch.object(studio, "editions", lambda n: have), mock.patch.object(studio, "edition", lambda n, when, *a: made.append(when.strftime("%H:%M"))), \
                mock.patch.object(studio, "newsreaders", lambda c: [{"id": "", "provider": ""}]):
            studio.tick(9, dt.datetime(2027, 1, 1, 13, 5), True)
            self.assertEqual(made, [])
            studio.tick(9, dt.datetime(2027, 1, 1, 13, 15), True)
            self.assertEqual(made, ["13:30"])
            studio.tick(9, dt.datetime(2027, 1, 1, 13, 15), False)      # somebody is watching another channel
            self.assertEqual(made, ["13:30"])


class Player:
    def __init__(self):
        self.calls, self.pos, self.last_file = [], 100.0, "/ed.mkv"

    def command(self, *a):
        self.calls.append(a[:2])

    def get(self, name):
        return {"osd-width": 1280, "osd-height": 720, "time-pos": self.pos}.get(name)


class TheStrip(Away):
    def test_it_is_up_only_where_the_half_hour_has_room_for_it(self):
        self.cfg()
        player, ed = Player(), {"file": "/ed.mkv", "strips": [[50, 200]]}
        on = [(ed, 9)]
        s = strip.Strip(player, lambda path, data: path, lambda: on[0])
        with mock.patch.object(strip, "stories", lambda n: [["One headline"], ["A second"]]):
            s.tick(1_000_000)
            self.assertEqual(player.calls, [("overlay-add", strip.OVERLAY)])
            s.tick(1_000_001)                                           # nothing has changed
            self.assertEqual(len(player.calls), 1)
            player.pos = 210.0
            s.tick(1_000_002)
            self.assertEqual(player.calls[-1], ("overlay-remove", strip.OVERLAY))
            player.pos, n = 100.0, len(player.calls)
            on[0] = None                                                # an advert, or something cut to
            s.tick(1_000_003)
            self.assertEqual(len(player.calls), n)
            self.cfg(strip=False, clock=False)
            on[0] = (ed, 9)
            s._read = 0
            s.tick(1_000_100)
            self.assertEqual(len(player.calls), n)

    def test_a_long_headline_is_shown_to_its_end(self):
        long = "Stop young people being 'left behind', archbishop to say in new year message to the whole of the country tonight, and to all who govern it"
        got = strip.parts(long, 1280, 54, True)
        self.assertGreater(len(got), 1)
        self.assertEqual(" ".join(x.strip("… ") for x in got), long)
        self.assertEqual([x.endswith(" …") for x in got], [True] * (len(got) - 1) + [False], "dots only while there is more to come")
        self.assertEqual(strip.parts("Bridge opens", 1280, 54, True), ["Bridge opens"])
        said, real, s = [], strip.draw, strip.Strip(Player(), lambda path, data: path, lambda: ({"strips": [[0, 999]]}, 9))
        self.cfg()
        with mock.patch.object(strip, "stories", lambda n: [[long], ["Bridge opens"]]), mock.patch.object(strip, "draw", lambda t, *a, **k: said.append((t, k["star"])) or real(t, *a, **k)):
            for i in range(0, 60, 7):
                s.tick(1_000_000 + i)
        self.assertEqual(said[:len(got) + 1], [(x, not i) for i, x in enumerate(got)] + [("Bridge opens", True)], "a star where a story starts")

    def follow(self, stories, left, size=(1280, 54, True)):
        """What is up, from a strip that lasts `left` seconds: [(line, star)]"""
        s, out = strip.Strip(Player(), None, None), []
        s._stories = stories
        for i in range(int(left * 2)):
            x = s._line(1_000_000 + i / 2, left - i / 2, size)
            if not out or out[-1] != x:
                out.append(x)
        return s, out

    def test_no_story_is_left_unfinished(self):
        long = ["A headline", "What there is to say of it goes on for a good deal longer than one line of the strip has room for, and ends here."]
        lines = [p for x in long for p in strip.parts(x, 1280, 54, True)]
        need = sum(strip.secs(x) + 0.5 for x in lines)
        for left in (need * 0.7, need, need + 3, need * 1.6, need * 2.5):
            s, got = self.follow([long, ["Another"]], left)
            self.assertFalse(got[-1][0].endswith("…"), left)
            self.assertIn(got[-1][0], (lines[-1], "Another"), left)
        self.assertEqual([x for x, _ in self.follow([long, ["Another"]], need * 0.7)[1]], ["Another"], "there was no time for the first")
        self.assertEqual(self.follow([long], 2.5)[1], [("A headline", True)], "a few seconds: a headline by itself")

    def test_a_new_story_is_told_next(self):
        s, got = self.follow([["One"], ["Two"], ["Three"]], 12)
        self.assertEqual([x for x, _ in got], ["One", "Two"])
        s._stories = [["One"], ["New"], ["Two"], ["Three"]]
        seen = []
        for i in range(60):
            x = s._line(1_000_012 + i / 2, 600, (1280, 54, True))[0]
            if not seen or seen[-1] != x:
                seen.append(x)
        self.assertEqual(seen[:5], ["Two", "New", "Three", "One", "Two"] if seen[0] == "Two" else ["New", "Three", "One", "Two", "New"])

    def test_what_is_told_of_a_story(self):
        told = strip.told
        self.assertEqual(told("Bills up by a quarter", "Gas and electricity cost more as the weather turns colder"), ["Bills up by a quarter", "Gas and electricity cost more as the weather turns colder."])
        self.assertEqual(told("Charlton sign winger March", "Charlton Athletic sign former Brighton winger Solly March on a short-term deal."), ["Charlton Athletic sign former Brighton winger Solly March on a short-term deal."], "the headline is all in it")
        self.assertEqual(told("Bridge opens", ""), ["Bridge opens"])
        self.assertEqual(told("Bridge opens", "Crowds came early to see it. The mayor said that the..."), ["Bridge opens", "Crowds came early to see it."], "what the feed broke off is left out")
        self.assertEqual(told("Bridge opens", "Crowds came early to see the…"), ["Bridge opens"])
        self.assertEqual(told("Bridge opens", "Crowds came early to see it. " + "It was a long time in the making " * 10 + "."), ["Bridge opens", "Crowds came early to see it."])

    def test_one_channel_never_shows_the_others_stories(self):
        self.cfg()
        on, said, real = [9], [], strip.draw
        s = strip.Strip(Player(), lambda path, data: path, lambda: ({"strips": [[0, 999]]}, on[0]))
        with mock.patch.object(strip, "stories", lambda n: [[f"Of channel {n}"]]), mock.patch.object(strip, "draw", lambda t, *a, **k: said.append(t) or real(t, *a, **k)):
            s.tick(1_000_000)
            on[0] = 10
            s.tick(1_000_001)
        self.assertEqual(said, ["Of channel 9", "Of channel 10"])

    def test_the_star_is_the_channels_own(self):
        seen = set()
        for look in looks.LOOKS:
            with looks.wearing(look):
                a, b = (strip.draw("Bridge opens", "13:05", 1280, 54, star=x) for x in (True, False))
                self.assertNotEqual(a.tobytes(), b.tobytes())
                edge = 273                                              # between the star and the words
                self.assertEqual(a.crop((edge, 0, 1280, 54)).tobytes(), b.crop((edge, 0, 1280, 54)).tobytes(), "the words stay where they are")
                seen.add(a.tobytes())
        self.assertEqual(len(seen), 2)

    def test_the_time_is_up_all_through_the_news(self):
        self.cfg(strip=False)
        ed = {"file": "/ed.mkv", "strips": [[50, 200]], "rows": [{"kind": "titles", "at": 0, "secs": 12}, {"kind": "heads", "at": 12, "secs": 30}]}
        player, drawn = Player(), []
        s = strip.Strip(player, lambda path, data: path, lambda: (ed, 9))
        real = strip.draw_clock
        with mock.patch.object(strip, "draw_clock", lambda c, w, h: drawn.append(c) or real(c, w, h)):
            for i, (pos, up) in enumerate(((5.0, False), (20.0, True), (41.9, False), (100.0, True), (210.0, False))):
                player.pos = pos
                s.tick(1_000_000 + i)
                self.assertEqual(s.up is not None, up, pos)
            self.assertEqual(drawn, [dt.datetime.fromtimestamp(1_000_000).strftime("%H:%M")] * 2)
            self.cfg(strip=False, clock=False)
            player.pos, s._read = 20.0, 0
            s.tick(1_000_200)
            self.assertIsNone(s.up)

    def test_the_cards_count_down_to_the_news(self):
        self.cfg()
        when, said = dt.datetime(2027, 1, 1, 3, 0), []
        now = when.timestamp() - 761
        real = strip.draw
        s = strip.Strip(Player(), lambda path, data: path, lambda: (None, 9))
        with mock.patch.object(strip, "draw", lambda t, c, w, h, label: said.append((label, t, c)) or real(t, c, w, h, label)), mock.patch.object(studio, "due", lambda n, at, held=None: when):
            s.tick(now)
            s.tick(now + 1)
            s.tick(when.timestamp())
        self.assertEqual(said, [("PLEASE STAND BY", "News at 3.00, in 12:41", "02:47"), ("PLEASE STAND BY", "News at 3.00, in 12:40", "02:47"), ("PLEASE STAND BY", "The news is next", "03:00")])
        self.assertEqual(strip.waiting(None, now), "News will follow shortly")
        self.assertEqual(strip.waiting(when, when.timestamp() - 9000), "News at 3.00")

    def test_when_the_news_is_due(self):
        now = dt.datetime(2027, 1, 1, 2, 40)
        slots = [{"at": dt.datetime(2027, 1, 1, h, m)} for h, m in ((2, 30), (3, 0), (3, 30))]
        three, half = slots[1]["at"], slots[2]["at"]
        with mock.patch.object(wheel, "news_slots", lambda n, at: slots), mock.patch.object(studio, "editions", lambda n: []), mock.patch.object(studio, "_pace", 10.0), \
                mock.patch.dict(studio._making, {}, clear=True):
            self.assertIsNone(studio.due(9, now), "nobody can say yet")
            studio._making[9] = {"left": 60, "since": now.timestamp()}      # ten minutes' work
            self.assertEqual(studio.due(9, now), three)
            studio._making[9]["left"] = 130                                 # over the hour
            self.assertEqual(studio.due(9, now, three), half)
            studio._making[9]["left"] = 110                                 # just in time: not promised again
            self.assertEqual(studio.due(9, now, half), half)
            self.assertEqual(studio.due(9, now, three), three)
            with mock.patch.object(studio, "editions", lambda n: [{"at": "2027-01-01_0230", "made": 0}]):
                studio._making.clear()
                self.assertEqual(studio.due(9, now), three)

    def test_a_still_page_is_made_once_and_the_music_kept_ready(self):
        import subprocess
        import tempfile
        from pathlib import Path
        from newsroom import draw
        spec = {"kind": "brief", "name": "PDNN", "secs": 21.4, "voices": [], "music": [{"what": "bed", "secs": 21.4}],
                "stories": [{"section": "BRITAIN", "head": f"Story {i}", "text": "A little more of it.", "secs": n} for i, n in enumerate((11.44, 9.96))]}
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "films" / "a.mkv"
            out.parent.mkdir()
            with tempfile.TemporaryDirectory() as parts:
                listed = draw._frames(spec, Path(parts)).read_text().split("\n")[:-1]
                self.assertEqual((len(listed), len(list(Path(parts).glob("*.mkv")))), (11, 5))
            draw.make(spec, out)
            at = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "packet=pts_time", "-of", "csv=p=0", str(out)], capture_output=True, text=True).stdout.split()
            self.assertEqual([round(float(x.strip(",")) * 25) for x in at], list(range(535)))
            kept = list((Path(d) / "music").iterdir())
            self.assertEqual(len(kept), 1)
            self.assertEqual(draw.sound(spec, Path(d) / "music").shape, draw.sound(spec).shape)
            self.assertEqual(list((Path(d) / "music").iterdir()), kept)

    def test_relatives_belong_to_the_right_person(self):
        """On air, 1 January 2027: "Her sisters were told", of a killer. They were her victim's."""
        source = "Child killer has died\nMartin's sisters were told the killer had died after they contacted the Probation Service. His mother spoke of it too. The family was told later."
        for said, want in (("Her sisters were told of it.", "Martin's sisters were told of it."), ("His mother spoke too.", "His mother spoke too."), ("Their father was told of it.", "")):
            self.assertEqual(desk.related(said, source), want)
        self.assertEqual(desk.borne_out("Her sisters were told the killer had died. Their father was told later.", source), "Martin's sisters were told the killer had died.")

    def test_a_headline_stays_near_the_source_s_own(self):
        title = "From Gucci to Lululemon: How a boss's blunder can hurt a business"
        self.assertEqual(desk.titled("Gucci boss insults customers like cows", title), title)
        self.assertEqual(desk.titled("Energy bills rise for millions", "Energy bills rise for millions as new price cap kicks in"), "Energy bills rise for millions")
        self.assertEqual(desk.borne_out("The newsreader says that rising numbers of toddlers are treated.", "Rising numbers of toddlers are being treated"), "Rising numbers of toddlers are treated.")

    def test_a_report_says_a_thing_once(self):
        source = "Asa Tribe had surgery on Christmas Eve to save his vision. His parents travelled from Jersey to Johannesburg."
        self.assertEqual(desk.borne_out(" ".join([source] * 4), source), source)

    def test_what_may_be_so_is_not_said_outright(self):
        title = "Tribe could have lost some sight in right eye without Christmas operation"
        self.assertEqual(desk.titled("Asa Tribe lost sight in right eye without Christmas surgery", title), title)
        self.assertEqual(desk.titled("Tribe could have lost sight in right eye", title), "Tribe could have lost sight in right eye")
        source = "Temperatures came close to breaking an all time record during the summer.\nRainfall broke records in January."
        self.assertFalse(desk._borne_out("Temperatures breaking all time record", source))
        self.assertTrue(desk._borne_out("Rainfall broke records", source))

    def test_a_headline_too_long_ends_where_a_clause_does(self):
        self.assertEqual(desk.short("Storm Eric to bring snow and strong winds as warnings issued for parts of UK on New Year's Eve"), "Storm Eric to bring snow and strong winds")
        self.assertEqual(desk.short("For the First Time, Visitors Can Explore the Centuries-Old Underground Tunnels Beneath Rome's Capitoline Hill"), "For the First Time, Visitors Can Explore the Centuries-Old Underground Tunnels")
        self.assertEqual(desk.short("Two Nazi-Looted Masterpieces Were Almost Sold for $214 Each. Now, They Could Fetch Up to $600,000 Apiece"), "Two Nazi-Looted Masterpieces Were Almost Sold for $214 Each")
        self.assertEqual(desk.spoken("195.6mm fell and it was 15.4C"), "195.6 millimetres fell and it was 15.4 degrees.")

    def test_a_film_to_watch_is_no_story(self):
        """Its page has other films' words on it: a meteor shower had Cuba in it."""
        self.assertTrue(desk._to_watch({"link": "https://www.bbc.co.uk/news/videos/c64gnjx2v7n4o?at_medium=RSS"}))
        self.assertFalse(desk._to_watch({"link": "https://www.bbc.co.uk/news/articles/c64gnjx2v7n4o"}))

    def test_a_second_report_on_a_subject_waits(self):
        from newsroom import studio
        s = [{"id": str(i), "section": "home", "title": t} for i, t in enumerate(("Energy bills rise for millions as new price cap kicks in", "Household energy bills forecast to fall in spring", "Wildcats breed in England for first time in a century"))]
        secs = {x["id"]: 50.0 for x in s}
        self.assertEqual([x["id"] for x in studio.choose(110 + studio.CARD, s[:1], s, secs, {"2": 5})], ["0", "2"])
        self.assertEqual(len(studio.choose(160 + studio.CARD, s[:1], s, secs, {})), 3)

    def test_the_reporter_s_own_words_are_left_out(self):
        source = "They wore tartan kilts. I was one of them and asked the same question. He said my father wore one."
        self.assertEqual(desk.borne_out(source, source), "They wore tartan kilts. He said my father wore one.")

    def test_a_summary_that_is_the_headline_is_not_read_as_well(self):
        t = "Why it's getting easier to end your subscriptions"
        self.assertEqual(desk.plain({"title": t, "text": t})["read"], t + ".")
        self.assertEqual(desk.spoken("It cost $140.9 million"), "It cost 140.9 million dollars.")

    def test_yesterday_s_news_is_only_to_fill_up_with(self):
        """A business story 36 hours old had been told 19 times: it was the only one of its section."""
        from newsroom import studio
        now, cfg = time.time(), {"look": "pdnn", "top": [], "headlines": 2, "sections": [{"id": "home", "amount": 3}, {"id": "business", "amount": 3}]}
        s = [{"id": f"h{i}", "section": "home", "title": f"Zonk{i} quib{i}", "at": now - 3600 * (i + 1)} for i in range(6)]
        s.insert(0, {"id": "b", "section": "business", "title": "Gucci blunder", "at": now - 20 * 3600})
        secs, old = {x["id"]: 50.0 for x in s}, lambda x: desk.is_old(x, cfg)
        had = lambda room: [x["id"] for x in studio.choose(room, [], s, secs, {"h0": 9}, None, old)]  # noqa: E731
        self.assertNotIn("b", had(studio.CARD + 250))
        self.assertIn("b", had(2 * studio.CARD + 350), "there is room for everything")
        self.assertEqual([x["id"] for x in desk.leads(s, cfg)], ["h0", "h1"])
        self.assertEqual([x["id"] for x in desk.leads(s[:1], cfg)], ["b"], "better than no headline")
        self.assertFalse(desk.is_old({"id": "own-1", "at": 1, "section": "home"}, cfg))
        self.assertFalse(desk.is_old({"id": "x", "at": now - 90 * 3600, "section": desk.FINALLY}, cfg))
        self.assertFalse(desk.is_old(s[0], {"look": "pdsn"}), "most sports are not played every day")

    def test_how_much_of_a_section(self):
        from newsroom import studio
        s = [{"id": f"{k}{i}", "section": k, "title": f"{k} {i}"} for k in ("home", "sport") for i in range(8)]
        secs = {x["id"]: 50.0 for x in s}
        n = lambda amount: sum(x["section"] == "sport" for x in studio.choose(420, [], s, secs, {}, {"sport": amount}))  # noqa: E731
        self.assertEqual((n(1), n(2)), (1, 2))
        self.assertTrue(n(2) < n(3) < n(4))
        cfg = desk.clean({"sections": [{"title": "Home", "stories": 6}, {"title": "Sport", "stories": 6, "amount": 1}, {"title": "Arts", "amount": 9}]}, desk.defaults())
        self.assertEqual([x["amount"] for x in cfg["sections"]], [3, 1, 4])
        old = [{k: v for k, v in x.items() if k != "amount"} for x in desk.sections()]
        with tempfile.TemporaryDirectory() as t, mock.patch("channels.config_path", lambda *a: t + "/news_config.json"):
            Path(t, "news_config.json").write_text(json.dumps({"sections": old}))
            self.assertEqual({x["amount"] for x in desk.load(9)["sections"]}, {desk.NORMAL})
        self.assertEqual([x["id"] for x in desk.leads(s, {**cfg, "top": [], "headlines": 3})], ["home0", "home1", "home2"])

    def test_sentences_have_a_rest_between_them(self):
        """Piper sets them hard against each other."""
        import tempfile
        import types
        import wave
        import numpy as np
        import continuity_tts
        one = types.SimpleNamespace(audio_float_array=np.r_[np.zeros(3000), np.full(10000, 0.5), np.zeros(3000)], sample_rate=10000)
        with tempfile.TemporaryDirectory() as t:
            tts = continuity_tts.ContinuityTTS(cache_dir=t, tts_provider="piper", voice="x", pause=0.6)
            with wave.open(t + "/a.wav", "wb") as w:
                tts._with_pauses([one, one], w)
            with wave.open(t + "/a.wav") as w:
                self.assertEqual(w.getnframes(), 2 * (10000 + 200 + 399) + 6000)
            self.assertNotEqual(tts._get_cache_key("a"), continuity_tts.ContinuityTTS(cache_dir=t, tts_provider="piper", voice="x")._get_cache_key("a"))

    def test_library_pictures(self):
        from newsroom import clips, pages
        self.assertEqual(clips.subject("Two arrested after man dies in Slough triple stabbing")[:1], ["police"])
        self.assertEqual(clips.subject("Trump raises tariffs on Canadian cars")[0], "washington")
        self.assertEqual(clips.subject("Young people unhappy, said Una"), [])            # not the UN
        self.assertEqual(clips.subject("UN calls for calm"), ["un"])
        with tempfile.TemporaryDirectory() as t, mock.patch.object(clips, "HOME", Path(t)):
            self.assertEqual(clips.choose("Snow falls in Devon"), "")
            (Path(t) / "snow").mkdir()
            for n, c in ("a", "red"), ("b", "blue"):
                subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"color={c}:s=640x480:d=1:r=10", str(Path(t, "snow", f"{n}.mp4"))], check=True)
            used = set()
            one, two = clips.choose("Snow falls in Devon", used), clips.choose("More snow on the way", used)
            self.assertEqual(len({one, two}), 2)
            self.assertEqual(clips.choose("Snow again", used), "")
            f = clips.ready(one)
            self.addCleanup(Path(f).unlink)
            film = clips.Film(f)
            self.assertEqual(film.frame(0.0).size, (1280, 720))
            self.assertIsNotNone(film.frame(3.0))           # longer than it lasts: round again
            film.close()
            paint = pages.heads({"stories": [{"head": "Snow", "picture": "", "section": "BRITAIN", "at": 0.5, "clip": f}], "name": "PDNN"}, 5.0)
            r, g, b, _ = paint(3.0).getpixel((1000, 300))
            self.assertTrue(max(r, b) > 200 and g < 60)
            self.assertEqual(clips.ready(str(Path(t, "none.mp4"))), "")

    def test_a_headline_with_no_picture_does_not_name_its_section(self):
        from PIL import Image
        asked = []
        with mock.patch.object(pages.art, "big", side_effect=lambda w, *a: asked.append(w) or Image.new("RGBA", (9, 9))):
            pages._blank("")
            self.assertEqual(asked, [])
            pages._blank("FRANCE")
        self.assertEqual(asked, ["FRANCE"])

    def test_home_news_is_called_what_it_is_asked_to_be(self):
        cfg = desk.defaults()
        self.assertEqual(cfg["sections"][0]["title"], "HOME NEWS")
        cfg["sections"][0]["title"] = "New Zealand"
        new = desk.clean({"sections": cfg["sections"]}, desk.defaults())
        self.assertEqual((new["sections"][0]["id"], new["sections"][0]["title"]), ("home", "NEW ZEALAND"))

    def test_the_board_of_headlines(self):
        from newsroom import pages
        rows = [{"head": h, "picture": "", "section": "BRITAIN", "at": 4.0 + 4 * i} for i, h in enumerate(("One", "Two", "Three"))]
        paint = pages.heads({"stories": rows, "name": "PDNN", "board": {"at": 16.0, "ins": [16.4, 16.9, 17.4]}}, 22.0)
        self.assertIs(paint(19.0), paint(21.0))             # it costs nothing once they are all there
        self.assertNotEqual(paint(16.8).tobytes(), paint(19.0).tobytes())
        self.assertNotEqual(paint(15.0).tobytes(), paint(19.0).tobytes())

    def test_no_two_headlines_on_one_subject(self):
        rows = [{"id": str(i), "section": "home", "title": t} for i, t in enumerate(("Energy bills rise as new price cap kicks in", "Energy price cap jumps 26%", "Bridge opens in Leeds"))]
        cfg = {"top": [], "headlines": 2}
        self.assertEqual([s["id"] for s in desk.leads(rows, cfg)], ["0", "2"])
        self.assertEqual([s["id"] for s in desk.leads(rows, {**cfg, "top": ["0", "1"]})], ["0", "1"], "unless they were put there")

    def test_a_name_without_its_accents_is_the_same_name(self):
        self.assertIsNone(desk.unsupported("The forecaster Meteo-France issued warnings.", "Warnings were issued by Météo-France."))
        self.assertIn("Meteo", desk.unsupported("The forecaster Meteo-France issued warnings.", "Warnings were issued.") or "")

    def test_at_least_is_not_lost(self):
        source = "At least 60 dead after avalanche buries village\nAt least 60 people were killed and 12 hurt, police said. Up to £1,500 each. More than two million were told. It was 7 miles away."
        for said, want in (("Sixty dead after avalanche", "At least sixty dead after avalanche"), ("Avalanche kills 60 people.", "Avalanche kills at least 60 people."),
                           ("At least 60 people died. 12 were hurt.", "At least 60 people died. 12 were hurt."), ("The 60 people were named.", "The 60 people were named."),
                           ("Each will get £1,500.", "Each will get up to £1,500."), ("It was 7 miles away in 1960.", "It was 7 miles away in 1960.")):
            self.assertEqual(desk.hedged(said, source), want)
            self.assertEqual(desk.hedged(want, source), want)
        both = source + " Later the toll was put at 60 exactly."
        self.assertEqual(desk.hedged("Sixty dead after avalanche", both), "Sixty dead after avalanche", "the source says it both ways")
        self.assertEqual(desk.hedged("Ban for 18 year olds", "A ban for under 18s. Those under 18 are covered."), "Ban for under 18 year olds")

    def test_it_learns_how_long_drawing_takes(self):
        piece = lambda n: {"spec": {"kind": "brief", "n": n, "secs": 64.0}, "secs": 64.0}  # noqa: E731
        each = 25 + 64 * studio._WORK["brief"]
        with mock.patch.object(studio, "_pace", 1.0), mock.patch.dict(studio._making, {}, clear=True), mock.patch.object(studio.time, "time", lambda: clock[0]):
            clock = [1000.0]
            studio._drawing(9, [piece(1), piece(2)] * 12)                   # two pages, twelve times round: drawn once each
            self.assertEqual(studio._making[9], {"left": each * 2, "since": 1000.0})
            clock[0] += each * 3                                            # three times as long as it should
            studio._drawing(9, [piece(2)])
            self.assertEqual((studio._pace, studio._making[9]["left"]), (2.0, each))

    def test_it_fits_any_screen(self):
        small = {"ml": 19, "mr": 19, "mt": 21, "mb": 0}                     # two parts in a hundred off the top, to clear a curved set
        self.assertEqual(strip.box(1920, 1080, small), (19, 21 + round(1059 * 606 / 720), 1882, round(1059 * 660 / 720) - round(1059 * 606 / 720)))
        self.assertEqual(strip.box(1920, 1080, {"ml": 251, "mr": 252, "mt": 21, "mb": 0}), strip.box(1920, 1080), "an advert's shape")
        for w, h in ((1920, 1080), (1280, 720), (720, 576), (1024, 768)):
            x, y, bw, bh = strip.box(w, h)
            self.assertTrue(x >= 0 and y > h / 2 and x + bw <= w and y + bh <= h, (w, h))
            self.assertEqual(strip.draw("A headline a good deal longer than there is any room for on a strip like this one, and then some more of it", "13:05", bw, bh).size, (bw, bh))


class Playout(unittest.TestCase):
    def setUp(self):
        self.p = object.__new__(dp.DirectPlayout)
        self.p.mpv, self.p._hold_files, self.p._stop = Player(), None, threading.Event()
        self.p._follow_news = lambda: None

    def test_the_latest_is_played_and_known_to_be_the_news(self):
        ed = {"file": "/ed.mkv", "strips": []}
        with mock.patch.object(wheel, "live", lambda slot, n, now: {**slot, "media": "/ed.mkv", "edition": ed}), mock.patch.object(channels, "current_number", lambda: 9):
            self.assertEqual(self.p._latest_news({"news": "bulletin", "media": "/standby"})["media"], "/ed.mkv")
            self.assertEqual(self.p._news_playing(), (ed, 9))
            self.p.mpv.last_file = "/advert.mp4"
            self.assertIsNone(self.p._news_playing())
            self.p.mpv.last_file = str(studio.desk.home(9) / "cards.mkv")
            self.assertEqual(self.p._news_playing(), (None, 9), "the cards count down")
            slot = {"media": "/film.mkv"}
            self.assertIs(self.p._latest_news(slot), slot)
            self.assertIsNone(self.p._news_playing(), "not on another channel")
            self.assertIsNone(self.p._edition)


class Setting(Away):
    def test_everything_is_kept_within_bounds(self):
        got = self.cfg(refresh_minutes=0, headlines=99, breaks="two", rate=float("nan"), voices=["a", "b", "c", "d"], skip=["", " x  y "],
                       weather={"towns": [{"name": "york", "lat": 999, "lon": "a"}, {"name": ""}]}, reports={"every_hours": 0, "minute": 44})
        self.assertEqual((got["refresh_minutes"], got["headlines"], got["breaks"], got["rate"], got["voices"], got["skip"]), (10, 6, 2, 1.0, ["a", "b", "c"], ["x y"]))
        self.assertEqual(got["weather"]["towns"], [{"name": "York", "lat": 90, "lon": 0}])
        self.assertEqual((got["reports"]["every_hours"], got["reports"]["minute"]), (1, 30))

    def test_what_will_not_do_is_refused_and_nothing_changes(self):
        self.cfg()
        for bad in ({"sections": []}, {"sections": [{"title": "A", "feeds": [{"url": "file:///etc/passwd"}]}]}, {"sections": [{"title": "A"}, {"title": "a"}]}):
            with self.assertRaises(ValueError):
                desk.save(bad, 9)
        self.assertEqual(len(desk.load(9)["sections"]), 7)


class AWholeChannel(NewChannel):
    """Through the web, as somebody would set one up."""

    def setUp(self):
        super().setUp()
        for target, name, value in ((studio, "_stand_by", lambda n, f: ((desk.home(n)).mkdir(parents=True, exist_ok=True), (desk.home(n) / "news.mkv").write_bytes(b"x"))),):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.add("PDNN", 9)

    def test_a_ready_made_one_is_news_from_midnight_to_midnight(self):
        self.style(9, "pdnn-format")
        self.assertTrue(desk.on(9))
        self.assertFalse(desk.on(1))
        self.ask("POST", "/api/channels/9/first-week", build=True)
        st = self.settled(9)
        week = json.loads(Path(channels.config_path("schedule.json", 9)).read_text())
        self.assertEqual(st["error"], "")
        for name, day in week.items():
            self.assertEqual(sum(s["duration"] for s in day), 1440, name)
            self.assertEqual({s.get("news") for s in day}, {"bulletin"}, name)
            self.assertEqual(day[0]["time"], "00:00")
        self.style(9, "coast-format" if "coast-format" in [p["id"] for p in station_presets.list_presets()] else "nightwave-format")
        self.assertFalse(desk.on(9), "another style does not put it back to ordinary programmes")

    def test_it_shares_the_writer_another_channel_has(self):
        import voiceover_config
        def writer(n, patch=None):
            with channels.scoped(n):
                return (voiceover_config.save_voiceover_config({"script_generation": patch}) if patch else voiceover_config.load_voiceover_config())["script_generation"]
        self.style(9, "pdnn-format")
        self.assertFalse(writer(9, {"enabled": False})["enabled"])          # a file of its own, as a new channel has
        writer(1, {"enabled": True, "base_url": "http://writer:1", "model": "m", "prefer": "second", "system_prompt": "As a pirate"})
        self.style(9, "pdnn-format")
        got = writer(9)
        self.assertEqual((got["enabled"], got["base_url"], got["model"], got["prefer"]), (True, "http://writer:1", "m", "second"))
        self.assertNotEqual(got.get("system_prompt"), "As a pirate")
        writer(9, {"enabled": True, "base_url": "http://own:1"})
        self.page("POST", "/api/news", enabled=True)
        self.assertEqual(writer(9)["base_url"], "http://own:1", "one of its own is left alone")

    def test_the_news_is_read_before_tomorrows_announcements(self):
        import threading
        import time
        import continuity_tts as tts
        done = []

        def line(name, priority):
            with tts.synthesis_priority(priority):
                self.assertTrue(tts._acquire_synth(*tts._current_request()))
                done.append(name)
                tts._release_synth()
        self.assertTrue(tts._acquire_synth(tts.PRIORITY_BACKGROUND, None))       # one is being made
        gap = mock.patch.object(tts, "NEWS_KEEPS_ITS_TURN", 0.1)
        gap.start()
        self.addCleanup(gap.stop)
        ts = []
        for name, p in (("tomorrow", tts.PRIORITY_BACKGROUND), ("news", tts.PRIORITY_NEWS), ("on air", tts.PRIORITY_ON_AIR)):
            ts.append(threading.Thread(target=line, args=(name, p)))
            ts[-1].start()
            time.sleep(0.05)
        tts._release_synth()
        for t in ts:
            t.join(5)
        self.assertEqual(done, ["on air", "news", "tomorrow"])

    def test_announcements_wait_while_the_news_is_drawn(self):
        import threading
        import time
        import continuity_tts as tts
        got = []

        def announcement():
            tts._acquire_synth(tts.PRIORITY_BACKGROUND, None)
            got.append(time.monotonic())
            tts._release_synth()
        try:
            tts.news_turn(30)
            t = threading.Thread(target=announcement, daemon=True)
            t.start()
            time.sleep(0.2)
            self.assertEqual(got, [])
            self.assertTrue(tts._acquire_synth(tts.PRIORITY_ON_AIR, time.monotonic() + 900), "one that is wanted now does not")
            tts._release_synth()
            tts.news_turn(0)
            t.join(5)
            self.assertEqual(len(got), 1)
        finally:
            tts.news_turn(0)

    def test_an_announcement_does_not_slip_in_between_two_lines_of_news(self):
        import threading
        import time
        import continuity_tts as tts
        done = []

        def tomorrow():
            self.assertTrue(tts._acquire_synth(tts.PRIORITY_BACKGROUND, None))
            done.append("tomorrow")
            tts._release_synth()
        with mock.patch.object(tts, "NEWS_KEEPS_ITS_TURN", 0.4):
            self.assertTrue(tts._acquire_synth(tts.PRIORITY_NEWS, None))
            t = threading.Thread(target=tomorrow)
            t.start()
            for _ in range(3):
                done.append("news")
                tts._release_synth()
                time.sleep(0.1)                                     # the newsroom tidies the line, and wants the next
                self.assertTrue(tts._acquire_synth(tts.PRIORITY_NEWS, None))
            tts._release_synth()
            began = time.monotonic()
            t.join(5)
        self.assertEqual(done, ["news"] * 3 + ["tomorrow"])
        self.assertTrue(0.3 < time.monotonic() - began < 2, "it is let in once the news is done")

    def test_a_slow_voice_does_not_read_if_there_is_a_quick_one(self):
        import voiceover_config
        both = {"kokoro": [{"id": "george"}], "piper": [{"id": "cori"}, {"id": "alan"}]}
        for have, announcer, chosen, want in ((both, "george", [], ["cori"]), (both, "alan", [], ["alan"]), ({"kokoro": both["kokoro"]}, "george", [], ["george"]), (both, "alan", ["george", "cori"], ["george", "cori"])):
            with mock.patch.object(voiceover_config, "list_available_voices", lambda: have), mock.patch.object(voiceover_config, "active_voice", lambda c: announcer):
                self.assertEqual([w["id"] for w in studio.newsreaders({"voices": chosen})], want)
        with mock.patch.object(voiceover_config, "list_available_voices", lambda: both), mock.patch.object(voiceover_config, "active_voice", lambda c: "alan"):
            self.assertEqual([w["id"] for w in studio.newsreaders({"voices": [], "together": True})], ["alan", "cori"])

    def test_another_style_leaves_no_news_settings_behind(self):
        self.style(9, "nightwave-format")
        self.assertFalse(Path(channels.config_path("news_config.json", 9)).exists())

    def page(self, method, url, **body):
        return self.ask(method, url + "?channel=9", **body)

    def test_the_page(self):
        code, r = self.page("POST", "/api/news", enabled=True, headlines=5)
        self.assertEqual((code, r["settings"]["enabled"], r["settings"]["headlines"]), (200, True, 5))
        code, r = self.page("POST", "/api/news", sections=[{"title": "X", "feeds": [{"url": "nonsense"}]}])
        self.assertEqual(code, 400)
        self.assertIn("https://", r["error"])
        self.assertEqual(self.page("POST", "/api/news", reports={"items": [{"path": "/etc/passwd"}]})[0], 400)
        code, r = self.page("POST", "/api/news/own", title="Fete", text="It was dry.", section="home")
        sid = r["stories"][0]["id"]
        self.assertTrue(r["stories"][0]["own"])
        self.assertEqual(self.page("POST", "/api/news/own", title="Fete", text="")[0], 400)
        self.assertEqual(self.page("POST", "/api/news/own", title="Fete", text="Dry.", picture="../../../etc/passwd")[0], 400)
        pic = self.web.get(f"/api/news/story/{sid}/still.jpg?channel=9", environ_base=LOCAL)
        self.assertEqual((pic.status_code, pic.data[:2]), (200, b"\xff\xd8"))
        self.assertTrue(self.page("POST", f"/api/news/story/{sid}", top=True)[1]["stories"][0]["top"])
        self.assertEqual(self.page("DELETE", f"/api/news/own/{sid}")[1]["stories"], [])
        self.assertEqual(self.page("DELETE", f"/api/news/own/{sid}")[0], 404)
        self.assertEqual(self.page("POST", "/api/news/clear")[0], 400, "only when it is confirmed")
        with mock.patch.object(studio, "ask") as ask, mock.patch.object(studio, "clear", return_value=3) as clear, mock.patch.object(studio, "off_the_screen") as off:
            self.assertEqual(self.page("POST", "/api/news/clear", sure=True), (200, {"ok": True, "films": 3}))
            clear.assert_called_once_with(9)
            off.assert_called_once_with(9)
            ask.assert_called_once_with(9)
        self.assertEqual(self.ask("GET", "/api/news?channel=1")[1]["settings"]["enabled"], False)

    def test_a_picture_of_ones_own(self):
        import io
        from PIL import Image
        f = io.BytesIO()
        Image.new("RGB", (2000, 1000), (200, 30, 30)).save(f, "PNG")
        send = lambda data: self.web.post("/api/news/picture?channel=9", environ_base=LOCAL, data={"file": (io.BytesIO(data), "x.png")})  # noqa: E731
        name = send(f.getvalue()).get_json()["picture"]
        self.assertEqual(self.web.get(f"/api/news/picture/{name}?channel=9", environ_base=LOCAL).status_code, 200)
        self.assertEqual(send(b"not a picture").status_code, 400)
        self.assertEqual(self.page("POST", "/api/news/own", title="Fete", text="Dry.", picture=name)[0], 200)


del NewChannel

if __name__ == "__main__":
    unittest.main()
