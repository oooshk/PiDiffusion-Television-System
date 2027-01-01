"""PDSN: the news channel's machinery with sport in every section, in colours of its own, sharing
PDNN's reports of sport."""
import datetime as dt
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import channels  # noqa: E402
from newsroom import desk, looks, pages, presenters, strip, studio, wheel  # noqa: E402
from test_first_week import NewChannel  # noqa: E402

PICTURE = studio.picture
WHO = [{"id": "a-voice", "provider": "piper"}, {"id": "b-voice", "provider": "piper"}]


class Look(unittest.TestCase):
    def test_what_is_drawn_for_sport_is_green_and_the_news_stays_blue(self):
        hue = lambda im: im.convert("RGB").resize((1, 1)).getpixel((0, 0))
        for kind, more in (("card", {"title": "GOLF"}), ("count", {"of": 20}), ("holding", {"cards": [["A", "b"]]})):
            r, g, b = hue(pages.still({"kind": kind, "secs": 20, "name": "PDSN", "look": "pdsn", **more}))
            self.assertGreater(g, 1.4 * b, kind)
            r, g, b = hue(pages.still({"kind": kind, "secs": 20, "name": "PDNN", **more}))
            self.assertGreater(b, 1.4 * g, kind)
        self.assertEqual(looks.current(), looks.NEWS, "the look was left on")

    def test_a_page_keeps_its_look_when_another_is_drawn_between(self):
        a = pages.painter({"kind": "card", "secs": 2, "name": "PDSN", "look": "pdsn", "title": "GOLF"})
        before = a(1.5).tobytes()
        pages.painter({"kind": "card", "secs": 2, "name": "PDNN", "title": "GOLF"})(1.5)
        self.assertEqual(a(1.5).tobytes(), before)

    def test_every_kind_of_word_is_there_for_both(self):
        self.assertEqual(set(looks.WORDS[looks.NEWS]), set(looks.WORDS[looks.SPORT]))
        self.assertEqual(pages.HELD * 37.5 * len(looks.word("holding", looks.SPORT)) % 360, 0)
        with looks.wearing("pdsn"):
            self.assertEqual(strip.waiting(None, 0), "Sports news will follow shortly")
            self.assertNotEqual(strip.draw("A", "11:00", 1280, 54).tobytes(), None)
        self.assertEqual(strip.waiting(None, 0), "News will follow shortly")

    def test_the_bed_goes_round_without_a_gap(self):
        import numpy as np
        from branding.pdsn import music
        from branding.channel_coast.music import RATE
        a = music.bed(40.0, "heads")
        self.assertEqual(len(a), 40 * RATE)
        loud = [float(np.sqrt((a[i * RATE // 2:(i + 1) * RATE // 2] ** 2).mean())) for i in range(79)]
        self.assertGreater(min(loud), 0.02)
        self.assertLess(float(abs(np.diff(a, axis=0)).max()), 0.2)

    def test_its_ready_made_films_are_as_long_as_the_studio_thinks(self):
        import subprocess
        from branding.pdsn import film
        for what in ("titles", "hit"):
            f = studio._ready({"kind": what, "name": "PDSN", "look": "pdsn"})
            self.assertIn("pdsn", str(f))
            secs = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(f)], capture_output=True, text=True).stdout)
            self.assertAlmostEqual(secs, film.FILMS[what][1], delta=0.06)
        self.assertIsNone(studio._ready({"kind": "titles", "name": "Pi Sport", "look": "pdsn"}))
        self.assertIn("pdnn", str(studio._ready({"kind": "titles", "name": "PDNN"})))


class Words(unittest.TestCase):
    def test_a_lists_commas_come_back(self):
        src = "England will play Ireland, France and Italy at Twickenham, London, on 28 August, 11 September and 18 September."
        self.assertEqual(desk.paused("England will host Ireland France and Italy at home.", src), "England will host Ireland, France and Italy at home.")
        self.assertEqual(desk.paused("The matches are on August 28 September 11 and September 18.", src), "The matches are on August 28, September 11 and September 18.")
        self.assertEqual(desk.paused("England host Ireland France Italy", src), "England host Ireland, France and Italy")
        for right in ("England will host Ireland, France and Italy.", "He was born in May 1990 in France.", "New Ireland Frances won.", "It is on 28 August at Twickenham."):
            self.assertEqual(desk.paused(right, src), right)

    def test_nobody_elses_we_is_read_out_as_the_newsreaders(self):
        src = "England have three fortunate opponents in the excellent Ireland side. Borthwick said: We're fortunate to have three excellent opponents in Ireland."
        self.assertEqual(desk.borne_out("England have three excellent opponents. We're fortunate to have three excellent opponents in Ireland. Our opponents are excellent.", src), "England have three excellent opponents.")
        said = "Borthwick said we are fortunate to have three excellent opponents."
        self.assertEqual(desk.borne_out(said, src), said)

    def test_the_idents_keep_their_own_recordings_and_the_long_one_fills_in(self):
        from unittest import mock
        import numpy as np
        from branding import track
        from branding.channel_coast.music import RATE
        from branding.pdsn import music
        used, real = {}, track.cut

        def told(what):
            return lambda f, *a, **k: used.setdefault(what, f.name) and real(f, *a, **k)
        for what, make in {**music.PIECES, "stab": music.stab, "bed": lambda: music.bed(30)}.items():
            with mock.patch.object(music, "cut", side_effect=told(what)), mock.patch.object(track, "cut", side_effect=told(what)):
                make()
        self.assertEqual(used, {"titles": "titles.mp3", "stab": "titles.mp3", "ident": "ident.mp3", "short": "ident.mp3", "out": "ident.mp3", "in": "ident.mp3",
                                "hit": "ident.mp3", "goodnight": "bed.mp3", "startup": "bed.mp3", "bed": "bed.mp3"})
        a = music.bed(150, "count")                             # long enough that it must go round again
        self.assertEqual(len(a), 150 * RATE)
        at, step = int((music.TURN - music.PARTS["count"][0]) * RATE), lambda x: float(abs(np.diff(x, axis=0)).max())
        self.assertLess(step(a[at - 900:at + 900]), 1.5 * step(a))
        for i in range(0, 150, 5):                              # and there is never a hole in it
            self.assertGreater(float(np.sqrt((a[i * RATE:(i + 5) * RATE] ** 2).mean())), 0.03, i)
        self.assertLess(float(abs(music.bed(192, "holding")[-RATE // 20:]).max()), 0.02)     # the holding cards end as it does

    def test_the_channel_nobody_watches_still_has_its_turn(self):
        from newsroom import studio
        run, count, last, got = 0, 0, {}, []
        for _ in range(12):                                     # the watched channel, 9, never runs out of work
            n = studio.in_turn([9, 10, 11], 9, run, last)[0]
            count += 1
            last[n] = count
            run = run + 1 if n == 9 else 0
            got.append(n)
        self.assertEqual(got, [9, 9, 10, 9, 9, 11] * 2)
        self.assertEqual(studio.in_turn([10], 3, 0, {}), [10])  # and with no news on the channel being watched


class TwoChannels(NewChannel):
    def setUp(self):
        super().setUp()
        self.add("PDNN", 9)
        self.add("PDSN", 10)
        self.style(9, "pdnn-format")
        self.style(10, "pdsn-format")
        for target, name, value in ((studio, "newsreaders", lambda cfg: WHO if looks.of(cfg) == "pdnn" else WHO[1:]),
                                    (studio, "read", lambda n, text, who, rate, make_it=True: desk.home(n) / f"{who['id']}.wav"), (studio, "length", lambda p: 4.0),
                                    (studio, "picture", lambda n, w: ""), (studio, "make", self.make)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.drawn = []

    def make(self, number, spec):
        f = studio.film(number, spec)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"film")
        self.drawn.append((number, spec))
        return f

    def story(self, n, section, sid="s1", title="A late goal settles the derby", **more):
        s = {"id": sid, "section": section, "title": title, "text": "It came in the last minute of the match.", "source": "BBC Sport", "link": "https://x/1", "picture": "", "at": dt.datetime.now().timestamp(),
             "script": {"head": title, "facts": [], "read": "It came in the last minute.", "by": "writer", "asked": studio._brief_to(desk.load(n))}, **more}
        desk._write(desk.home(n) / "stories.json", {"at": s["at"], "items": [*(x for x in desk.stories(n)["items"] if x["id"] != sid), s]})
        return next(x for x in studio.order(n, desk.load(n)) if x["id"] == sid)

    def test_what_a_sports_channel_begins_with(self):
        cfg = desk.load(10)
        self.assertEqual((cfg["look"], cfg["together"], cfg["weather"]["on"], cfg["presenters"]), ("pdsn", False, False, True))
        self.assertEqual(desk.load(9)["look"], "pdnn")
        self.assertNotIn("sport", [s["id"] for s in cfg["sections"]], "that is PDNN's own")
        self.assertLessEqual(len(cfg["sections"]), 12)
        self.assertEqual(desk.clean({"sections": cfg["sections"], "strip": False}, cfg)["look"], "pdsn")
        self.assertEqual((wheel.title(10), wheel.title(9)), ("PDSN Sports News", "PDNN News"))
        self.assertEqual((desk.sister(10), desk.sister(9), desk.sports_channel()["number"]), (9, None, 10))
        self.assertIn("sports news", desk.instructions(cfg))
        self.assertNotIn("sports news", desk.instructions(desk.load(9)))

    def test_pdnns_films_are_named_as_they_were(self):
        """Or all of a day's reports would be made again after an update."""
        self.assertEqual(studio._name(9), {"name": "PDNN"})
        self.assertEqual(studio._plain_piece(9, "titles")["spec"], {"kind": "titles", "secs": 18.0, "music": [{"what": "titles"}], "name": "PDNN"})
        self.assertEqual(studio._plain_piece(9, "hit")["secs"], studio.HIT)
        self.assertEqual(studio._name(10), {"name": "PDSN", "look": "pdsn"})

    def test_a_report_both_want_is_made_once_in_both_colours(self):
        self.story(9, "sport")
        s = self.story(10, "top")
        cfg = desk.load(10)
        self.assertTrue(studio.borrow(10, s, cfg, WHO[1:]))
        self.assertEqual([(n, x["name"], x.get("too")) for n, x in self.drawn], [(9, "PDNN", "PDSN")])
        m = studio.made(10, s)
        self.assertEqual(m["path"].stat().st_ino, studio.made(9, studio.order(9, desk.load(9))[0])["path"].stat().st_ino)
        kept = desk.stories(10)["items"][0]
        self.assertEqual(kept["film"]["of"], studio._wanted(s, cfg, WHO[1:], studio._name(10)), "or it would be made again")
        studio.made(9, studio.order(9, desk.load(9))[0])["path"].unlink()
        self.assertTrue(studio.made(10, s), "PDNN tidying its own away takes nothing from PDSN")
        self.assertEqual(studio.borrow(9, self.story(9, "sport"), desk.load(9), WHO), False, "nothing goes the other way")

    def test_the_top_stories_leave_the_rest_for_their_own_sections(self):
        import time
        from email.utils import formatdate
        subjects = "goalkeeper bowler scrum racket putter jockey cyclist hurdler swimmer archer".split()
        row = lambda i, hours=1: {"title": f"{subjects[i].title()} {chr(97 + i) * 4} {chr(97 + i) * 5}", "link": f"https://x/{i}", "description": "", "at": formatdate(time.time() - hours * 3600), "source": "x"}
        feeds = {"rss.xml": [row(i) for i in range(10)], "tennis/rss.xml": [row(8), row(3)], "golf/rss.xml": [row(4, 50)]}
        fetch = lambda f: feeds.get(f["url"].split("/sport/")[-1], [])
        got = desk.gather(10, desk.load(10), fetch)["items"]
        by = lambda k: [s["link"][-1] for s in got if s["section"] == k]
        self.assertEqual(by("top"), list("012345"))
        self.assertEqual(by("tennis"), ["8"])

    def test_what_only_it_has_is_its_own(self):
        s, cfg = self.story(10, "football", "s2"), desk.load(10)
        self.assertFalse(studio.borrow(10, s, cfg, WHO[1:]))
        self.assertTrue(studio.film_story(10, s, cfg, WHO[1:]))
        n, spec = self.drawn[-1]
        self.assertEqual((n, spec["look"], spec["name"], spec.get("too"), spec["desk"]["cast"]), (10, "pdsn", "PDSN", None, [presenters.SPORT]))

    def test_another_story_under_the_same_id_is_not_borrowed(self):
        self.story(9, "sport", title="Something else altogether")
        self.assertFalse(studio.borrow(10, self.story(10, "top"), desk.load(10), WHO[1:]))

    def test_the_news_says_where_there_is_more(self):
        self.assertEqual(studio._more(9, {"id": "sport"}), "More on PDSN, channel 10")
        self.assertEqual(studio._more(9, {"id": "world"}), "")
        self.assertEqual(studio._more(10, {"id": "sport"}), "")
        desk.save({"enabled": False}, 10)
        self.assertEqual(studio._more(9, {"id": "sport"}), "")

    def test_it_is_said_to_be_sport(self):
        s, cfg = self.story(10, "football", "s2"), desk.load(10)
        h = studio.heads_spec(10, [s], cfg, WHO[1:], dt.datetime(2027, 1, 1, 9, 0))
        self.assertEqual(h["said"][0][2], "Good morning. These are the sports headlines.")
        self.assertEqual(h["desk"]["cast"], [presenters.SPORT])
        self.assertAlmostEqual(h["secs"] * 25, round(h["secs"] * 25), 6)
        h = studio.heads_spec(9, [self.story(9, "home")], desk.load(9), WHO, dt.datetime(2027, 1, 1, 9, 0))
        self.assertEqual((h["said"][0][2], h["desk"]["cast"], h["secs"] % 2), ("Good morning. These are the headlines.", ["a", "b"], 0))

    def test_a_photograph_is_fetched_once(self):
        import hashlib
        where = "https://x.example/p.jpg"
        name = hashlib.sha1(where.encode()).hexdigest()[:20] + ".jpg"
        f = desk.home(9) / "pics" / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"jpg")
        with mock.patch("requests.get", side_effect=AssertionError("fetched again")):
            self.assertEqual(PICTURE(10, where), str(desk.home(10) / "pics" / name))


if __name__ == "__main__":
    unittest.main()
