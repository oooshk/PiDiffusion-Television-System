"""The news channel's news on the station's other channels, at a time and by a name of theirs;
what the two news channels share; and feeds that are asked as soon as somebody wants them."""
import datetime as dt
import json
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import channels  # noqa: E402
import direct_playout as dp  # noqa: E402
import duration_cache  # noqa: E402
from newsroom import carry, desk, looks, pages, studio, wheel  # noqa: E402
from test_first_week import NewChannel  # noqa: E402
from test_newsroom import item  # noqa: E402

AT = dt.datetime(2027, 1, 1, 18, 0)                         # a Friday
RULE = {"days": ["friday"], "time": "18:00", "duration_minutes": 15, "news": {"from": "pdnn", "title": "ITV National News and Weather", "weather": True}}


def piece(kind, secs, title="", said=(), path=None):
    return {"path": path or f"/{kind}-{title}.mkv", "secs": secs, "title": title, "strip": kind != "card", "said": [[0, 1, desk.spoken(x)] for x in said], "spec": {"kind": kind}}


def half_hour(at="2027-01-01_1800", made=1.0):
    ps = [piece("titles", 18), piece("heads", 30, said=("Good evening.", "Bridge opens", "Rates fall")), piece("hit", 5.6), piece("story", 60, "Trees planted"), piece("story", 70, "Bridge opens"),
          piece("card", 2, "BUSINESS"), piece("story", 90, "Shop shuts"), piece("story", 80, "Rates fall"), piece("card", 2, "ARTS"), piece("story", 75, "Play begins"), piece("brief", 90, "In brief"),
          piece("heads", 30, "again", said=("A reminder",)), piece("story", 70, "Bridge opens"), piece("card", 2, "WEATHER"), piece("weather", 25), piece("count", 30)]
    return {"at": at, "made": made, "secs": 680.0, "file": f"/{at}.mkv", "strips": [], "breaks": [], "pieces": ps}


class WhatIsInIt(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(Path, "exists", lambda self: True)
        p.start()
        self.addCleanup(p.stop)

    def titles(self, room, weather=True):
        got = carry.choose(half_hour(), room, weather)
        self.assertLessEqual(sum(p["secs"] for p in got), room)
        return [p["title"] or p["spec"]["kind"] for p in got]

    def test_a_short_one_has_the_reports_of_its_headlines(self):
        self.assertEqual(self.titles(240), ["heads", "Bridge opens", "BUSINESS", "Rates fall", "WEATHER", "weather"])

    def test_a_longer_one_has_more_in_the_order_it_was_and_nothing_twice(self):
        self.assertEqual(self.titles(1600), ["heads", "Trees planted", "Bridge opens", "BUSINESS", "Shop shuts", "Rates fall", "ARTS", "Play begins", "In brief", "WEATHER", "weather"])

    def test_the_weather_can_be_left_out(self):
        self.assertEqual(self.titles(240, False), ["heads", "Bridge opens", "BUSINESS", "Rates fall"])

    def test_its_lengths(self):
        self.assertEqual([carry.length(x) for x in (None, "x", 1, 14, 25, 90)], [15, 15, 5, 15, 20, 30])
        for m in carry.MINUTES:
            self.assertLess(carry.lasts(m), m * 60 - 40)
            self.assertEqual(duration_cache.get_duration(str(carry._stand_in(3, m))), carry.lasts(m))
        self.assertIsNone(carry.planned("/cache/news/carried/ch3/15/2027-01-01_1800.mkv"))
        self.assertIsNone(carry.planned("/films/news-15.mkv"))


class Drawn(unittest.TestCase):
    def test_any_name_fits_and_the_rest_of_it_stands_still(self):
        from PIL import ImageChops
        for look in ({}, {"look": "pdsn"}):
            for title in ("News", "ITV National News and Weather", "The Ten O'Clock National And International News"):
                p = pages.painter({"kind": "carried", "secs": 9.6, "title": title, "at": 4.0, "name": "PDNN", **look})
                self.assertIs(p(6), p(9))
                plain = pages.painter({"kind": "carried", "secs": 9.6, "title": "-", "at": 4.0, "name": "PDNN", **look})(6)
                box = ImageChops.difference(p(6).convert("RGB"), plain.convert("RGB")).getbbox()
                self.assertGreater(box[0], 30, title)
                self.assertLess(box[2], 1250, title)
                self.assertLess(box[3], 600, title)

    def test_its_opening_has_the_end_of_the_titles_music(self):
        from newsroom import draw
        import numpy as np
        for name in ({"name": "PDNN"}, {"name": "PDSN", "look": "pdsn"}):
            with mock.patch.object(studio, "_name", lambda n: name):
                spec = carry.opening(9, "News")
            self.assertTrue(6 < spec["secs"] < 13, spec["secs"])
            a = draw.sound(spec)
            self.assertEqual(len(a), round(spec["secs"] * draw.RATE))
            loud = lambda s, e: float(np.sqrt((a[round(s * draw.RATE):round(e * draw.RATE)] ** 2).mean()))     # noqa: E731
            self.assertGreater(loud(0, 3), 0.01)
            self.assertGreater(loud(3.8, 5), loud(6, spec["secs"]))


class Station(NewChannel):
    """A station with a news channel, 9, and an ordinary one, 1."""

    def setUp(self):
        super().setUp()
        self.drawn = []

        def run(cmd, timeout, first=False):
            self.drawn.append(cmd)
            if cmd[-1] != "-":
                Path(cmd[-1]).write_bytes(b"film")
            return mock.Mock(returncode=0, stderr="")
        for target, name, value in ((desk, "HOME", Path("cache/news").resolve()), (studio, "_run", run), (studio, "_holding", lambda n, f: False)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        carry._read.clear()
        carry._tried.clear()
        self.add("PDNN", 9)
        self.style(9, "pdnn-format")
        self.me = channels.get(9)["id"]
        self.rule = {**RULE, "news": {**RULE["news"], "from": self.me}}

    def edition(self, at="2027-01-01_1730", made=1.0):
        ed, d = half_hour(at, made), desk.home(9) / "editions"
        d.mkdir(parents=True, exist_ok=True)
        for p in ed["pieces"]:
            f = desk.home(9) / "films" / Path(p["path"]).name.replace(" ", "")
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"x")
            p["path"] = str(f)
        ed["file"] = str(d / f"{at}.mkv")
        Path(ed["file"]).write_bytes(b"x")
        (d / f"{at}.json").write_text(json.dumps(ed))
        return ed

    def on_one(self, rule=None):
        row = carry.slot(rule or self.rule, 18 * 60, 1)
        f = Path(channels.config_write_path("schedule.json", 1))
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps({"friday": [{"time": "17:00", "duration": 60, "type": "programs", "title": "A", "media": "/a.mp4"}, row]}))
        return row


class Carried(Station):
    def test_only_another_channel_can_have_it(self):
        self.assertEqual([c["number"] for c in carry.sources(1)], [9])
        self.assertEqual(carry.sources(9), [])
        self.assertIsNone(carry.slot({**self.rule, "news": {"from": "gone"}}, 0, 1))
        desk.save({"enabled": False}, 9)
        self.assertIsNone(carry.slot(self.rule, 0, 1))

    def test_it_is_put_together_before_it_is_due_and_again_when_there_is_newer_news(self):
        row = self.on_one()
        self.assertTrue(Path(row["media"]).exists())
        self.assertFalse(carry.work(9, AT - dt.timedelta(minutes=20)), "there is no news yet")
        self.edition()
        self.assertFalse(carry.work(9, AT - dt.timedelta(hours=3)), "too soon")
        self.assertTrue(carry.work(9, AT - dt.timedelta(minutes=20)))
        slot, source = carry.live(row, 1, AT + dt.timedelta(seconds=5))
        ed = slot["edition"]
        self.assertEqual((source, ed["at"], ed["of"][0]), (9, "2027-01-01_1800", "2027-01-01_1730"))
        self.assertEqual([r["kind"] for r in ed["rows"]][:2] + [ed["rows"][-1]["kind"]], ["carried", "heads", "carried"])
        self.assertLessEqual(ed["secs"], carry.lasts(15) + 1)
        self.assertFalse((desk.home(9) / "news.mkv").samefile(ed["file"]) if (desk.home(9) / "news.mkv").exists() else False, "it is not the news channel's own")
        self.assertFalse(carry.work(9, AT - dt.timedelta(minutes=19)), "there is nothing newer")
        self.edition("2027-01-01_1800", 2.0)
        self.assertFalse(carry.work(9, AT - dt.timedelta(seconds=20)), "it is about to be on")
        self.assertTrue(carry.work(9, AT - dt.timedelta(minutes=5)))
        self.assertEqual(carry.live(row, 1, AT)[0]["edition"]["of"][0], "2027-01-01_1800")
        opened = [c for c in self.drawn if "newsroom.draw" in c]
        self.assertLessEqual(len(opened), 3, "its opening is drawn once")

    def test_without_one_of_its_own_it_has_the_last_there_was_or_the_cards(self):
        row = self.on_one()
        slot, source = carry.live(row, 1, AT)
        self.assertEqual((slot["media"], slot["media_end"], source), (row["media"], carry.lasts(15), 9))
        ed = self.edition()
        slot, _ = carry.live(row, 1, AT)
        self.assertEqual(slot["media"], ed["file"])
        self.assertNotIn("media_end", slot)                 # that one is shorter
        carry.work(9, AT - dt.timedelta(minutes=20))
        later = carry.live(row, 1, AT + dt.timedelta(days=7))[0]
        self.assertEqual(later["edition"]["at"], "2027-01-01_1800")

    def test_a_news_channel_nobody_watches_makes_what_another_needs(self):
        self.on_one()
        now = AT - dt.timedelta(minutes=20)
        self.assertTrue(carry.wanted(9, AT, now))
        self.assertFalse(carry.wanted(9, AT - dt.timedelta(minutes=30), now))
        self.edition("2027-01-01_1730", time.time())
        desk.save({"always": False}, 9)
        desk._write(desk.home(9) / "stories.json", {"at": time.time(), "tried": time.time(), "items": []})
        made = []
        with mock.patch.object(wheel, "news_slots", lambda n, t: [{"at": AT, "ends": AT + dt.timedelta(minutes=30), "need": 1500, "breaks": 0, "then": None}]), \
                mock.patch.object(studio, "edition", lambda n, at, *a: made.append(at) or True), mock.patch.object(carry, "work", lambda *a: False):
            studio.tick(9, now, False)
            self.assertEqual(made, [AT])
            Path(channels.config_path("schedule.json", 1)).write_text("{}")
            studio.tick(9, now, False)
        self.assertEqual(made, [AT], "only when it does")

    def test_the_player_knows_it_for_the_news(self):
        row = self.on_one()
        self.edition()
        carry.work(9, AT - dt.timedelta(minutes=20))
        p = object.__new__(dp.DirectPlayout)
        p.mpv, p._hold_files, p._stop, p._follow_news = mock.Mock(), None, threading.Event(), lambda: None
        real = dt.datetime

        class Then(real):
            @classmethod
            def now(cls, tz=None):
                return AT
        with mock.patch.object(dp, "datetime", Then):
            slot = p._latest_news(row)
        p.mpv.last_file = slot["media"]
        self.assertEqual(p._news_playing(), (slot["edition"], 9), "the headlines under it are the news channel's")
        self.assertNotIn("news", slot, "what comes before and after it is as for any programme")

    def test_a_week_is_built_with_it_at_its_time(self):
        code, r = self.ask("POST", "/api/recurring-slots?channel=1", slots=[{**self.rule, "days": ["friday", "monday"]}, {"days": ["friday"], "time": "18:15", "tag": "local_news"}])
        self.assertEqual(code, 200, r)
        self.assertEqual([c["name"] for c in self.ask("GET", "/api/recurring-slots?channel=1")[1]["news"]], ["PDNN"])
        from schedule_generator import TVScheduleGenerator
        g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        with channels.scoped(1):
            self.assertEqual([a for a, _ in g._get_recurring_anchors("friday")], [1080, 1095])
            row = g._place_anchor(g._get_recurring_anchors("friday")[0][1], 18 * 60)
            self.assertEqual(g._anchor_guide_secs(row, "friday"), 18 * 3600.0)
            self.assertIsNone(g._anchor_reserve_key(self.rule))
        self.assertEqual((row["time"], row["duration"], row["title"], row["type"]), ("18:00", 15, "ITV National News and Weather", "program"))
        import channel_copy
        self.assertIn("ITV National News", channel_copy._label("recurring_slots.json", self.rule))

    def test_the_page_says_who_carries_it(self):
        self.on_one()
        with mock.patch.object(carry, "coming", lambda n, now, h: [{"number": 1, "at": AT, "ends": AT, "slot": carry.slot(self.rule, 1080, 1)}]):
            got = self.ask("GET", "/api/news?channel=9")[1]
        self.assertEqual(got["carried"], [{"channel": "One", "title": "ITV National News and Weather", "day": "Friday", "at": "18:00", "minutes": 15}])


class Sharing(Station):
    def setUp(self):
        super().setUp()
        self.add("PDSN", 10)
        self.style(10, "pdsn-format")

    def test_the_switch_stops_what_the_two_have_in_common(self):
        s = {"id": "a", "section": "sport", "title": "Cup won", "text": "", "section_title": "SPORT"}
        both = studio._wanted(s, desk.load(9), [{"id": "a", "provider": "piper"}], {"name": "PDNN"})
        self.assertEqual((desk.sister(10), studio._too(9, s)), (9, {"too": "PDSN"}))
        got = self.ask("POST", "/api/news?channel=9", share=False)[1]
        self.assertEqual((got["settings"]["share"], got["sports"], got["news"]), (False, "PDSN", ""))
        self.assertEqual((desk.sister(10), studio._too(9, s)), (None, {}))
        self.assertFalse(studio.borrow(10, s, desk.load(10), [{"id": "a", "provider": "piper"}]))
        self.assertNotEqual(studio._wanted(s, desk.load(9), [{"id": "a", "provider": "piper"}], {"name": "PDNN"}), both)
        got = self.ask("GET", "/api/news?channel=10")[1]
        self.assertEqual((got["news"], got["sister"]), ("PDNN", False))


class AskedNow(Station):
    def test_a_new_feed_is_asked_at_once_whatever_the_newsroom_is_doing(self):
        import teletext_feeds
        go, asked = threading.Event(), []

        def fetch(f):
            asked.append(f["name"])
            go.wait(5)
            return [item(f"Ferry returns to {f['name']}")]
        secs = desk.load(9)["sections"] + [{"title": "LOCAL NEWS", "feeds": [{"name": "Devon", "url": "https://devon.example/rss"}]}]
        with mock.patch.object(teletext_feeds, "_fetch_one_feed", fetch):
            self.assertFalse(self.ask("POST", "/api/news?channel=9", rate=1.1)[1]["work"]["asking"], "nothing about the feeds has changed")
            self.assertTrue(self.ask("POST", "/api/news?channel=9", sections=secs)[1]["work"]["asking"])
            self.assertIsNone(studio.ask(9), "once is enough")
            # Meanwhile a story is filmed: that is not lost when the answers come.
            desk._write(desk.home(9) / "stories.json", {"at": 1, "items": [{"id": desk._key(item("Ferry returns to Devon")["link"])[:12], "section": "local-news", "title": "Ferry returns to Devon", "text": "", "film": {"key": "k"}, "script": {"head": "h"}, "at": time.time()}]})
            go.set()
            until = time.time() + 5
            while studio.state(9)["asking"] and time.time() < until:
                time.sleep(0.02)
        mine = [s for s in desk.stories(9)["items"] if s["section"] == "local-news"]
        self.assertEqual([s["title"] for s in mine], ["Ferry returns to Devon"])
        self.assertEqual(mine[0]["film"], {"key": "k"})


if __name__ == "__main__":
    unittest.main()
