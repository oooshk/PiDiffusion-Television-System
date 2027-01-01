"""Subtitles for adverts (heard) and promo reels (known)."""
import json
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

import advert_subtitles as ads
import promo_reels as pr


class Words(unittest.TestCase):
    def test_only_what_is_said(self):
        heard = ads.cues("1\r\n00:00:00,000 --> 00:00:02,000\r\n [Music]\r\n\r\n2\n00:00:02,000 --> 00:00:04,500\n - Do the Shake\n n' Vac (singing)\n\n"
                         "3\n00:00:04,500 --> 00:00:06,000\n Do the Shake n' Vac\n\n4\n00:00:06,000 --> 00:00:40,000\n Put the freshness back ♪\n\n"
                         "5\n00:00:31,000 --> 00:00:33,000\n Thank you.\n")
        self.assertEqual(ads.spoken(heard, 30.0), [(2.0, 4.5, "Do the Shake n' Vac"), (6.0, 30.0, "Put the freshness back")])

    def test_music_alone_is_no_words(self):
        self.assertEqual(ads.spoken([(0, 2, "(upbeat music)"), (2, 4, "Thank you.")], 20.0), [])
        self.assertEqual(ads.spoken([], 20.0), [])

    def test_written_and_read_back(self):
        lines = [(0.5, 2.25, "One"), (61.0, 63.004, "Two")]
        self.assertEqual(ads.cues(ads.srt(lines)), lines)


class Hint(unittest.TestCase):
    def test_the_brand_and_not_the_rest_of_the_file_name(self):
        for name, want in (("Cadbury Roses Christmas Advert (1985) [aFfguav9VWc].mp4", "Cadbury Roses Christmas"),
                           ("Aero Chocolate Retro Advert ｜ Classic ＂Bubbles of Nothing＂ TV Commercial 1989 [964ZlmXwaxY].mp4",
                            "Aero Chocolate Bubbles of Nothing"),
                           ("Seat Ibiza car ad UK TV 1980s advert [nrK8YxXim7g].mp4", "Seat Ibiza car"),
                           ("Babycham advert 11.mp4", "Babycham 11")):
            self.assertEqual(ads.hint("/a/" + name), f"British television advert: {want}.")
        self.assertEqual(ads.hint("/a/TV advert 1984.mp4"), "British television advert.")


class Which(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.adverts, self.films = self.d / "Adverts", self.d / "Movies"
        for f in (self.adverts, self.films):
            f.mkdir()
        for n in ("a", "b", "c", "done"):
            (self.adverts / f"{n}.mp4").write_bytes(b"x")
        (self.adverts / "done.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n")
        (self.films / "film.mp4").write_bytes(b"x")
        for name, value in (("_NOTES", self.d / "notes.json"), ("_EVENTS", self.d / "events.jsonl"),
                            ("_ASIDE", self.d / "aside"), ("_advert_roots", lambda: [str(self.adverts)])):
            p = mock.patch.object(ads, name, value)
            p.start()
            self.addCleanup(p.stop)

    def path(self, n):
        return str(self.adverts / f"{n}.mp4")

    def test_tomorrows_breaks_then_the_most_aired_each_once(self):
        rows = [{"kind": "advert", "path": self.path(n)} for n in "aabccc"] + [{"kind": "advert", "path": str(self.films / "film.mp4")},
                                                                             {"kind": "advert", "path": self.path("gone")}]
        ads._EVENTS.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json \"advert\"\n")
        with mock.patch.object(ads, "_planned", lambda on: [self.path("done"), self.path("b")] if on == date(2026, 12, 25) else []):
            self.assertEqual(ads.waiting(date(2026, 12, 25)), [self.path("b"), self.path("c"), self.path("a")])
            ads._note(self.path("c"), "no words")
            self.assertEqual(ads.waiting(date(2026, 12, 25)), [self.path("b"), self.path("a")], "not tried again")

    def test_another_films_subtitles_are_moved_away_and_kept(self):
        (self.adverts / "a.srt").write_text("1\n00:03:49,000 --> 00:03:50,000\nSmash Palace.\n\n2\n01:44:47,000 --> 01:44:48,000\nEnd\n")
        import duration_cache
        with mock.patch.object(duration_cache, "get_duration", lambda *_a, **_k: 29.0):
            self.assertEqual(ads.set_aside_strangers(), 1)
        self.assertFalse((self.adverts / "a.srt").exists())
        self.assertTrue((self.d / "aside" / "a.srt").exists())
        self.assertTrue((self.adverts / "done.srt").exists(), "its own are left")

    def test_the_picture_and_the_voices_come_first(self):
        import picture_guard
        import tts_prime_queue
        with mock.patch.object(pr, "making", lambda: False), mock.patch.object(ads, "_idle_cores", lambda: 3.0), \
                mock.patch.object(picture_guard, "showing", lambda: True), mock.patch.object(picture_guard, "heavy", lambda: False):
            self.assertIsNone(ads.in_the_way())
            self.assertTrue(ads.in_the_way(lambda: True))
            with mock.patch.object(ads, "_idle_cores", lambda: 1.0):
                self.assertEqual(ads.in_the_way(), "the station is busy")
            with mock.patch.object(picture_guard, "heavy", lambda: True):
                self.assertEqual(ads.in_the_way(), "a big film is on")
                with mock.patch.object(picture_guard, "showing", lambda: False):
                    self.assertIsNone(ads.in_the_way(), "closed down")
            with tts_prime_queue._worker_lock:
                self.assertIn("announcements", ads.in_the_way())


class StandingAside(unittest.TestCase):
    """listen() with a real process and a pretend station."""

    def run_with(self, reasons, cmd=("sleep", "0.3"), **limits):
        import picture_guard
        import transcode_queue
        answers = iter(reasons)
        with mock.patch.object(transcode_queue, "_in_the_way", lambda *_a: next(answers, None)), \
                mock.patch.object(transcode_queue._OtherWork, "cores", lambda _s: 1.0), \
                mock.patch.object(picture_guard, "showing", lambda: True), \
                mock.patch.multiple(ads, **{"_LOOK": 0.05, "_SETTLED": 0.1, "_HELD_MOST": 5.0, **limits}):
            began = time.monotonic()
            code, _err = ads.listen(list(cmd), 5.0)
            return code, time.monotonic() - began

    def test_it_finishes_when_nothing_is_in_the_way(self):
        self.assertEqual(self.run_with([])[0], 0)

    def test_it_stops_and_goes_on(self):
        code, took = self.run_with([None, "busy", "busy", "busy"], cmd=("sh", "-c", "for i in 1 2 3 4 5 6; do sleep 0.05; done"))
        self.assertEqual(code, 0)
        self.assertGreater(took, 0.4, "it stood still for a while")

    def test_kept_waiting_it_gives_up_its_place(self):
        with self.assertRaises(ads.Later):
            self.run_with(["busy"] * 99, cmd=("sleep", "9"), _HELD_MOST=0.2)

    def test_a_big_film_gets_the_memory_back_at_once(self):
        import picture_guard
        with mock.patch.object(picture_guard, "heavy", lambda: True), self.assertRaises(ads.Later):
            began = time.monotonic()
            try:
                self.run_with(["a big film is on"] * 99, cmd=("sleep", "9"))
            finally:
                self.assertLess(time.monotonic() - began, 1.0)

    def test_long_lines_are_two_at_a_time(self):
        got = ads.split(0.0, 10.0, "word " * 40)
        self.assertGreater(len(got), 2)
        self.assertAlmostEqual(got[-1][1], 10.0)


class Promos(unittest.TestCase):
    def test_each_line_is_up_while_it_is_spoken(self):
        def v(text, secs):
            return {"path": "v.wav", "secs": secs, "gain": 0.0, "text": text}
        clips = [{"path": f"{i}.mp4", "start": 60.0, "gain": 0.0, "strap": f"s{i}.png",
                  "when": v(f"At {i}", 2.0), "what": v("word " * 30, 6.0)} for i in range(2)]
        close = v("Only on ETV.", 3.0)
        got = pr.captions(clips, close, 5.0)
        cmd, total = pr.command(clips, Path("card.png"), close, Path("o.mp4"), 5.0)
        graph = cmd[cmd.index("-filter_complex") + 1]
        self.assertEqual(got[0], (0.5, 2.5, "At 0"))
        self.assertIn("adelay=500:all=1[p0]", graph)
        self.assertIn(f"adelay={int(got[1][0] * 1000)}:all=1[q0]", graph, "the same moment as the sound")
        self.assertTrue(all(len(t) <= ads._LINE for _a, _b, t in got))
        self.assertAlmostEqual(got[2][1], got[1][0] + 6.0, places=3)
        self.assertAlmostEqual(got[-1][1], total - 1.8, places=3)
        self.assertTrue(all(a[1] <= b[0] + 0.001 for a, b in zip(got, got[1:])), "one at a time")


if __name__ == "__main__":
    unittest.main()
