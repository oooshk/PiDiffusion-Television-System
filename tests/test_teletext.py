"""The teletext service: what is in it, how it looks, and that each channel's is its own."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app as station
import channels
import station_identity
import teletext
import teletext_config
import teletext_feeds
import teletext_looks as looks
import teletext_sections as sections
import teletext_service as service
from branding import packs
from scheduler import ScheduleManager

STORIES = [{"title": f"Story number {i} about the harbour", "description": "Something happened. " * 12,
            "source": "TEST", "link": f"https://example.com/{i}"} for i in range(1, 6)]
SLOTS = [{"time": f"{h:02d}:00", "title": f"Programme At {h}", "type": "movies" if h == 21 else "programmes", "media": f"/m/{h}.mp4", "duration": 3600} for h in range(6, 24)]

SCHEDULER = mock.Mock(**{"get_day_schedule.return_value": SLOTS})


def words(page):
    out = []
    for r in page["rows"]:
        spans = r.get("spans", []) if isinstance(r, dict) else [{"text": str(r)}]
        out.append("".join(str(s.get("text", "")) for s in spans))
    return "\n".join(out)


class Station(unittest.TestCase):
    """Two channels in a folder of their own, and nothing fetched."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        cfg = self.tmp / "config"
        (cfg / "channels" / "two").mkdir(parents=True)
        (cfg / "channels" / "two" / "graphics_config.json").write_text(json.dumps({"channel_name": "Second", "channel_short": "Two"}))
        (cfg / "graphics_config.json").write_text(json.dumps({"channel_name": "First Television", "channel_short": "One"}))
        (cfg / "channels.json").write_text(json.dumps({"current": 1, "channels": [
            {"number": 1, "id": "main", "name": "First", "sources": None}, {"number": 2, "id": "two", "name": "Second", "sources": None}]}))
        self.cfg = cfg
        self.fetched = mock.Mock(return_value=[dict(s) for s in STORIES])
        for target, name, value in (
                (channels, "CONFIG_DIR", cfg), (channels, "_CHANNELS_PATH", cfg / "channels.json"),
                (channels, "_CHANNEL_CONFIG_DIR", cfg / "channels"), (teletext, "PAGES_DIR", self.tmp / "none"),
                (teletext_feeds, "_fetch_one_feed", self.fetched), (teletext_feeds, "forecast", lambda *a: {})):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        station_identity._caches.clear()
        teletext_feeds._news_cache.clear()
        self.addCleanup(station_identity._caches.clear)
        self.addCleanup(teletext_feeds._news_cache.clear)
        self.c = station.app.test_client()
        here = channels.scoped(1)               # whatever channel another test was editing
        here.__enter__()
        self.addCleanup(here.__exit__, None, None, None)

    def save(self, number=1, **changes):
        with channels.scoped(number):
            teletext_config.save_teletext_config(changes)

    def post(self, path, **body):
        return self.c.post(path, json=body)


class WhatIsInIt(Station):
    def test_every_ready_made_set_can_be_saved_as_it_stands(self):
        for name in sections.SETS:
            made = sections.ready_made(name)
            self.assertIsNone(sections.problem(made), name)
            again = sections.clean(made)
            self.assertEqual([{**s, "id": 0} for s in again], [{**s, "id": 0} for s in made], name)
            self.assertEqual(len({s["id"] for s in again}), len(again), name)

    def test_the_stations_have_only_what_suits_them(self):
        def feeds(pack):
            return [f["name"] for s in sections.ready_made(packs._pack(pack).TEXT_SET) if s["kind"] == "feed" for f in s["feeds"]]
        self.assertEqual(feeds("whizzbang"), [], "no news for children")
        self.assertEqual(feeds("matinee"), ["Guardian Film"], "and no sport with the films")
        for p in packs.PACKS:
            self.assertIn(packs._pack(p).TEXT_LOOK, looks.LOOKS)

    def test_a_list_that_cannot_work_is_refused_and_says_why(self):
        for raw, why in (
                ([{"kind": "nonsense"}], "no known kind"),
                ([{"kind": "listings", "page": 100}], "101 to 899"),
                ([{"kind": "quiz", "page": 550}], "whole hundred"),
                ([{"kind": "listings"}, {"kind": "listings", "page": 201}], "only be one"),
                ([{"kind": "feed", "title": "A", "page": 300}, {"kind": "feed", "title": "B", "page": 320}], "same page numbers"),
                ([{"kind": "feed", "page": 880}], "899 is the last"),
                ([{"kind": "feed", "feeds": [{"url": "file:///etc/passwd"}]}], "http")):
            self.assertIn(why, sections.problem(raw) or "", raw)

    def test_a_channel_from_before_keeps_the_service_it_had(self):
        self.save(news_feeds=[{"name": "MINE", "url": "https://example.com/rss"}], max_news_stories=7)
        got = sections.of(teletext_config.load_teletext_config())
        self.assertEqual([(s["kind"], s["page"]) for s in got], [("now_next", 101), ("listings", 200), ("feed", 300), ("weather", 400), ("quiz", 500)])
        self.assertEqual((got[2]["feeds"][0]["name"], got[2]["stories"]), ("MINE", 7))

    def test_words_can_be_kept_out_of_the_headlines(self):
        s = {**sections.ready_made("general")[3], "skip": ["number 3"]}
        self.assertEqual(s["kind"], "feed")
        self.assertNotIn("Story number 3 about the harbour", [i["title"] for i in teletext_feeds.items(s)])


class EveryPage(Station):
    def test_every_section_draws_in_every_design(self):
        sched = SCHEDULER
        for look in looks.LOOKS:
            for name in ("general", "children", "films"):
                with teletext_config.trying({"look": look, "sections": sections.ready_made(name)}):
                    for page in [100] + [s["page"] for s in sections.showing()] + ([301] if name != "children" else [501]):
                        got = service.resolve(page, 1, sched)
                        self.assertIsNotNone(got, (look, name, page))
                        self.assertLessEqual(len(got["rows"]), teletext.ROWS, (look, page))
                        im = teletext.render_page(page, got["title"], got["rows"])
                        self.assertGreater(len(im.convert("RGB").getcolors(1 << 20)), 2, (look, name, page))

    def test_the_contents_list_what_there_is_and_the_buttons_go_there(self):
        with teletext_config.trying({"set": "children", "look": "playtime"}):
            page = service.resolve(100, 1, SCHEDULER)
        text = words(page).lower()
        self.assertIn("joke of the day", text)
        self.assertNotIn("news", text)
        self.assertEqual(sorted(page["fastext"]), ["blue", "green", "red", "yellow"])
        with teletext_config.trying({"set": "children"}):
            self.assertTrue(all(service.resolve(p, 1, SCHEDULER) for p in page["fastext"].values()))

    def test_what_is_taken_out_is_not_there_by_its_number_either(self):
        with teletext_config.trying({"set": "children"}):
            self.assertIsNone(service.resolve(300))
            self.assertIsNone(service.resolve(400))
        self.fetched.assert_not_called()

    def test_an_unnamed_station_has_pdtext(self):
        self.assertEqual(service.service_name({}), "One TEXT")
        (self.cfg / "graphics_config.json").write_text("{}")
        station_identity._caches.clear()
        self.assertEqual(service.service_name({}), "PDTEXT")
        self.assertEqual(service.service_name({"header_text": "HELLO"}), "HELLO")


class TheDay(Station):
    WEEK = [("06:00", "Breakfast"), ("17:00", "Teatime"), ("23:00", "Late Film"), ("00:15", "Closedown")]

    def at(self, when, page=200, number=1):
        import datetime as dt
        day = [{"time": t, "title": n, "type": "movies" if "Film" in n else "programmes", "duration": 60} for t, n in self.WEEK]
        for path, more in ((self.cfg / "schedule.json", ""), (self.cfg / "channels/two/schedule.json", " Two")):
            path.write_text(json.dumps({d: [{**x, "title": x["title"] + more} for x in day] for d in service.DAYS}))
        with mock.patch.object(service, "_clock", lambda: dt.datetime.fromisoformat(when)), channels.scoped(number), \
                teletext_config.trying({"set": "general", "look": "pdtext"}):
            return service.resolve(page, 1, ScheduleManager(channels.config_path("schedule.json")))

    def lit(self, page):
        """The programme picked out in the listings."""
        return next((r["spans"][1]["text"].strip() for r in page["rows"] if isinstance(r, dict) and len(r.get("spans", [])) == 2 and r["spans"][0].get("bg")
                     and ":" in r["spans"][0]["text"]), None)

    def test_the_one_picked_out_is_the_one_that_is_on(self):
        for when, want in (("2027-01-07T18:04", "Teatime"), ("2027-01-07T23:30", "Late Film"), ("2027-01-08T00:05", "Late Film"), ("2027-01-07T05:30", None)):
            self.assertEqual(self.lit(self.at(when)), want, when)
        self.assertIn("Thursday", words(self.at("2027-01-08T00:05")), "the night is still going on")
        closed = self.at("2027-01-08T00:30")
        self.assertIn("Friday", words(closed), "and after it, the morning's")
        self.assertIsNone(self.lit(closed))

    def test_what_follows_goes_past_midnight(self):
        text = words(self.at("2027-01-07T23:30", 101))
        self.assertLess(text.index("Late Film"), text.index("Closedown"))
        self.assertLess(text.index("Closedown"), text.index("Breakfast"))

    def test_a_film_already_begun_is_not_still_to_come(self):
        self.assertIn("Today", words(self.at("2027-01-07T18:04", 210)))
        self.assertNotIn("Today", words(self.at("2027-01-07T23:30", 210)))

    def test_every_channels_listings_are_its_own(self):
        self.at("2027-01-07T18:04")                 # writes the two schedules
        self.assertNotIn("Teatime Two", words(self.at("2027-01-07T18:04", number=1)))
        self.assertIn("Teatime Two", words(self.at("2027-01-07T18:04", number=2)))
        seen = []
        real = service.resolve
        with mock.patch.object(service, "resolve", side_effect=lambda *a, **k: seen.append(real(*a, **k)) or seen[-1]):
            self.assertEqual(self.c.get("/api/teletext/200?channel=2").status_code, 200)
        self.assertIn("Teatime Two", words(seen[0]), "and so they are in the browser")


class EachChannelsOwn(Station):
    def test_pages_and_settings_belong_to_one_channel(self):
        r = self.c.post("/api/teletext/pages/110?channel=2", json={"title": "CLUB", "subpages": [{"rows": ["Hello"]}], "template": teletext.OWN_LOOK})
        self.assertEqual(r.status_code, 200, r.get_json())
        self.assertTrue((self.cfg / "channels/two/teletext_pages/110.json").exists())
        self.assertEqual(self.c.post("/api/teletext/service?channel=2", json={"set": "films", "look": "picturehouse"}).status_code, 200)
        one, two = (self.c.get(f"/api/teletext/service?channel={n}").get_json() for n in (1, 2))
        self.assertEqual(two["look"], "picturehouse")
        self.assertNotEqual(one["look"], "picturehouse")
        self.assertIn("FILM QUIZ", [s["title"] for s in two["sections"]])
        with channels.scoped(1):
            self.assertIsNone(service.resolve(110))
        with channels.scoped(2):
            self.assertIn("Hello", words(service.resolve(110)))

    def test_the_first_channels_old_pages_are_seen_until_it_has_its_own(self):
        old = self.tmp / "none"
        old.mkdir()
        (old / "100.json").write_text(json.dumps({"page": 100, "title": "MINE", "subpages": [{"rows": ["My own front page"]}]}))
        self.assertIn("My own front page", words(service.resolve(100)))
        self.assertTrue(teletext.pages_write_dir().samefile(self.cfg / "teletext_pages"))
        self.assertTrue((self.cfg / "teletext_pages/100.json").exists(), "and are not lost when one is changed")
        with teletext_config.trying({"look": "pdtext", "own_contents": False}):
            self.assertNotIn("My own front page", words(service.resolve(100)))

    def test_the_quiz_is_the_channels_own(self):
        q = {"title": "MINE", "intro": ["x"], "questions": [{"question": "Which?", "answers": ["a", "b", "c", "d"], "correct": 2}]}
        self.assertEqual(self.c.post("/api/teletext/quiz?channel=2", json=q).status_code, 200)
        self.assertEqual(self.c.get("/api/teletext/quiz?channel=2").get_json()["questions"][0]["question"], "Which?")
        self.assertNotEqual(self.c.get("/api/teletext/quiz?channel=1").get_json()["questions"][0]["question"], "Which?")


class OnOrOff(Station):
    def test_off_means_no_pages_and_nothing_overnight(self):
        self.assertEqual(self.post("/api/teletext/service", enabled=False).status_code, 200)
        self.assertFalse(teletext_config.enabled())
        self.assertEqual(teletext_config.night_pages(), [])
        self.assertIsNone(service.resolve(100))
        self.post("/api/teletext/service", enabled=True)
        self.assertIsNotNone(service.resolve(100))

    def test_trying_something_saves_nothing(self):
        before = teletext_config.load_teletext_config()
        r = self.post("/api/teletext/service/try", look="variety", set="films", page=100)
        self.assertEqual((r.status_code, r.mimetype.split("/")[0]), (200, "image"))
        self.assertEqual(teletext_config.load_teletext_config(), before)

    def test_what_cannot_be_is_not_saved(self):
        for body in ({"look": "nope"}, {"set": "nope"}, {"buttons": [5]}, {"sections": [{"kind": "quiz", "page": 555}]},
                     {"weather_location": {"name": "X", "lat": 900, "lon": 0}}):
            r = self.post("/api/teletext/service", **body)
            self.assertEqual(r.status_code, 400, body)
            self.assertTrue(r.get_json()["error"])
        self.assertEqual(self.post("/api/teletext/feed-check", url="file:///etc/passwd").status_code, 400)

    def test_the_night_leaves_out_what_needs_somebody_there(self):
        with teletext_config.trying({"set": "general"}):
            pages = [p for p, _ in teletext_config.night_pages()]
        self.assertEqual(pages[0], 100)
        self.assertFalse({101, 500} & set(pages))

    def test_spaces_in_front_of_the_name_set_it_across_the_top_line(self):
        with teletext_config.trying({"header_text": "          HELLO"}):
            line = "".join(x["text"] for x in teletext._status_spans(100, 1, 1))
        self.assertIn(" " * 10 + "HELLO", line)

    def test_the_old_editors_address_still_goes_somewhere(self):
        r = self.c.get("/teletext/editor")
        self.assertEqual((r.status_code, r.headers["Location"].endswith("/#teletext")), (302, True))


class OnTheTelevision(Station):
    """The playout engine's side of it, with a player that only takes notes."""

    def setUp(self):
        super().setUp()
        import threading
        from direct_playout import DirectPlayout
        self.d = object.__new__(DirectPlayout)
        self.d.mpv = mock.Mock(**{"get.side_effect": lambda k: {"osd-width": 640, "osd-height": 480}.get(k)})
        self.d._scheduler, self.d._scanner, self.d._now = SCHEDULER, None, SLOTS[3]
        self.d._hold_gen, self.d._stop = 1, threading.Event()
        self.d._stop.set()                      # so that nothing turns by itself behind the test
        self.d._teletext_state = {"page": None, "subpage": 1, "fastext": {}, "reveal": False, "total_subpages": 1, "carousel": None}
        for name, value in (("up_next", lambda n: SLOTS[4:4 + n]), ("_programme_context", lambda: SLOTS[3]),
                            ("_operator_show_png", mock.Mock(return_value={"status": "ok"})), ("_hold_with_file", mock.Mock(return_value={"status": "ok"}))):
            p = mock.patch.object(self.d, name, value, create=True)
            p.start()
            self.addCleanup(p.stop)

    def test_a_channel_without_text_says_so_and_the_programme_carries_on(self):
        self.save(enabled=False)
        with mock.patch.object(self.d, "_overlay_bytes", return_value="/tmp/x", create=True):
            self.assertIn("no teletext", self.d.show_teletext(100)["error"])
        done = [c.args[0] for c in self.d.mpv.command.call_args_list]
        self.assertEqual(done, ["overlay-add"], "a notice in the corner, and nothing loaded")
        self.assertIsNone(self.d._teletext_state["page"])

    def test_a_page_comes_up_and_its_coloured_button_leads_on(self):
        with teletext_config.trying({"set": "children"}), mock.patch("direct_playout._CD_STANDALONE_DIR", self.tmp / "cd"), \
                mock.patch.object(self.d, "hold", return_value={"status": "ok"}) as hold, \
                mock.patch.object(self.d, "_tt_entry_clear"), mock.patch.object(type(self.d), "teletext_on", lambda s: True):
            self.assertEqual(self.d.show_teletext(100), {"status": "ok"})
            to = self.d._teletext_state["fastext"]["green"]
            self.d._hold_files, self.d._hold_label = ["x"], "Teletext 100"
            self.assertNotIn("error", self.d.teletext_fastext("green"))
            self.assertIn("error", self.d.show_teletext(300), "there is no news here")
        self.assertEqual([c.kwargs["label"] for c in hold.call_args_list], ["Teletext 100", f"Teletext {to}"])

    def test_a_sequences_page_this_channel_lacks_gives_way_to_the_ones_it_has(self):
        with teletext_config.trying({"set": "children"}):
            self.assertIsNone(self.d._step_page({"page": 399}))
            self.assertEqual(self.d._step_page({"page": 200}), 200)
            self.assertIsNone(self.d._step_page({}))

    def test_the_overnight_pages_come_from_the_channels_own_sections(self):
        from playout.teletext_video import _expand_night_specs
        with teletext_config.trying({"set": "films"}):
            got = [p for p, _ in _expand_night_specs(teletext_config.night_pages(), SCHEDULER)]
        self.assertEqual(got[0], 100)
        self.assertTrue({300, 301, 305} <= set(got), got)
        self.assertFalse({306, 400, 500} & set(got), got)

    def test_two_channels_never_share_an_overnight_clip(self):
        from playout.teletext_video import _name_for
        names = set()
        for n in (1, 2):
            with channels.scoped(n):
                names.add(_name_for({"look": "pdtext"}))
        self.assertEqual(len(names), 2)


if __name__ == "__main__":
    unittest.main()
