"""Animated trailers somebody has designed: Presentation › Producer."""
import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import channels
import promo_reels as pr
import trailer_looks as tl
from playout import promo_looks as pl

BLUE = tl.STARTERS[0]


class Own(unittest.TestCase):
    def setUp(self):
        root = self.root = Path(self.enterContext(TemporaryDirectory()))
        for a, v in (("CONFIG_DIR", root), ("_CHANNELS_PATH", root / "channels.json"), ("_CHANNEL_CONFIG_DIR", root / "channels")):
            self.enterContext(mock.patch.object(channels, a, v))
        self.enterContext(mock.patch.object(tl, "SAMPLES", root / "samples"))
        self.enterContext(mock.patch.object(pl, "CACHE_DIR", root / "looks"))
        (root / "channels" / "two").mkdir(parents=True)
        (root / "channels.json").write_text(json.dumps({"current": 1, "channels": [
            {"number": 1, "id": "main", "name": "Main", "sources": None}, {"number": 2, "id": "two", "name": "Two", "sources": None}]}))

    def test_kept_by_one_channel(self):
        with channels.scoped(1):
            d = tl.save(BLUE)
            self.assertEqual([x["name"] for x in tl.designs()], ["Blue evening"])
            self.assertIn(d["id"], pl.every())
        with channels.scoped(2):
            self.assertEqual(tl.designs(), [])
            self.assertNotIn(d["id"], pl.every())
            tl.save({**BLUE, "name": "Two's"})
        with channels.scoped(1):
            self.assertEqual(len(tl.designs()), 1)

    def test_changed_copied_and_deleted(self):
        d = tl.save(BLUE)
        with self.assertRaisesRegex(ValueError, "already"):
            tl.save(BLUE)
        tl.save({**d, "word": "Later"}, d["id"])
        self.assertEqual([(x["id"], x["word"]) for x in tl.designs()], [(d["id"], "Later")])
        with self.assertRaisesRegex(ValueError, "no longer"):
            tl.save({**BLUE, "name": "x"}, "own-00000000")
        with mock.patch.object(pr, "rules", lambda: {"promo_reels_look": d["id"]}):
            with self.assertRaisesRegex(ValueError, "use it"):
                tl.delete(d["id"])
        with mock.patch.object(pr, "rules", lambda: {}):
            tl.delete(d["id"])
        self.assertEqual(tl.designs(), [])

    def test_what_is_refused(self):
        for bad, why in (({"name": " "}, "name"), ({"motion": "spin"}, "motion"), ({"font": "/etc/passwd"}, "typeface"),
                         ({"font": "fonts/../app.py"}, "typeface"), ({"colours": {"back": "red"}}, "colour"),
                         ({"ground": "picture"}, "picture"), ({"picture": "/etc/hostname.png"}, "picture"),
                         ({"logo": "graphics/../config/x.png"}, "logo"), ({"picture": "graphics/uploaded/gone.png"}, "no longer"),
                         ({"dim": "dark"}, "number")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, why):
                tl.tidy({**BLUE, **bad})
        self.assertEqual(tl.tidy({**BLUE, "word": "", "dim": 500})["word"], "TONIGHT")

    def test_a_damaged_file_costs_only_what_is_damaged(self):
        d = tl.save(BLUE)
        p = tl._path()
        p.write_text(json.dumps({"looks": [{"id": "own-1", "name": "x", "motion": "gone"}, 4, d]}))
        self.assertEqual([x["id"] for x in tl.designs()], [d["id"]])
        p.write_text("{")
        self.assertEqual(tl.designs(), [])

    def test_the_trailers_can_have_it(self):
        d = tl.save(BLUE)
        e = tl.save({**BLUE, "name": "Another"})
        self.assertEqual(pr.as_rules({"look": d["id"]}), {"promo_reels_look": d["id"]})
        self.assertEqual(pr.settings({"promo_reels_look": d["id"]})["look"], d["id"])
        self.assertEqual(pr.settings({"promo_reels_look": "own-99999999"})["look"], pl.PLAIN)
        self.assertEqual(pr.as_rules({"look": "mix", "mix": [d["id"], "coast"]})["promo_reels_mix"], [d["id"], "coast"])
        self.assertEqual(pl.family(d["id"]), [d["id"], e["id"]])
        with mock.patch.object(pr, "rules", lambda: {"promo_reels_look": d["id"]}):
            self.assertEqual(pr.house_style(), "blue")

    def test_changing_it_makes_the_trailers_again(self):
        d = tl.save(BLUE)
        with mock.patch.object(pr, "_logo", lambda: __file__):
            was, file = pr._logo_now(d["id"]), pl._file(d["id"], "open", "logo.png")
            tl.save({**d, "name": "Only the name"}, d["id"])
            self.assertEqual((pr._logo_now(d["id"]), pl._file(d["id"], "open", "logo.png")), (was, file))
            tl.save({**d, "motion": "iris"}, d["id"])
            self.assertNotEqual(pr._logo_now(d["id"]), was)
            self.assertNotEqual(pl._file(d["id"], "open", "logo.png"), file)
            self.assertNotIn("#", pr._logo_now("coast"))

    def test_every_change_of_picture_hides_what_is_behind_it(self):
        for motion in tl.MOTIONS:
            d = tl.tidy({**BLUE, "motion": motion, "ground": "plain"})
            seen = lambda part, t: tl.part(d, part, t, "no-logo.png").getchannel("A").getextrema()     # noqa: E731
            with self.subTest(motion=motion):
                self.assertEqual(seen("open", 0)[0], 255)
                self.assertEqual(seen("open", tl.TIMES["open"]["secs"] - 0.04)[1], 0)
                self.assertLess(seen("wipe", 0.0)[0], 5)
                for t in (tl.TIMES["wipe"]["shut"], 0.7, tl.TIMES["wipe"]["opens"] - 0.04):
                    self.assertEqual(seen("wipe", t)[0], 255, t)
                self.assertEqual(seen("wipe", tl.TIMES["wipe"]["secs"] - 0.02)[1], 0)
                self.assertGreater(seen("wipe", 1.3)[1] - seen("wipe", 1.3)[0], 200, "part of it has gone")

    def test_every_background_and_every_arrival_is_drawn(self):
        from PIL import Image
        pic = self.root / "p.png"
        Image.new("RGB", (300, 200), (200, 10, 10)).save(pic)
        logo = self.root / "logo.png"
        Image.new("RGBA", (200, 100), (0, 255, 0, 255)).save(logo)
        shots = set()
        for g in tl.GROUNDS:
            d = {**tl.tidy(BLUE), "ground": g, "picture": str(pic)}
            shots.add(tl.part(d, "open", 2.0, str(logo)).tobytes())
        self.assertEqual(len(shots), len(tl.GROUNDS))
        for a in tl.ARRIVALS:
            d = {**tl.tidy(BLUE), "arrival": a, "ground": "plain"}
            with self.subTest(arrival=a):
                self.assertNotEqual(tl.part(d, "open", 0.7, str(logo)).tobytes(), tl.part(d, "open", 2.0, str(logo)).tobytes())
                self.assertEqual(tl.part(d, "open", 2.0, str(logo)).getpixel((640, 266))[:3], (0, 255, 0), "where it belongs")

    def test_long_names_stay_on_the_card_in_every_typeface(self):
        for font in Path("fonts").glob("*.ttf"):
            d = tl.tidy({**BLUE, "font": str(font), "word": "W" * 20})
            words = tl.lineup(d, [("10.35", "W" * 42)] * 5)[1]
            for im in (words, tl.caption(d, "W" * 38, "10.35")):
                self.assertLess(im.getchannel("A").getbbox()[2], 1270, font)

    def test_the_ones_to_start_from_need_nothing_the_public_copy_lacks(self):
        root = Path(tl.__file__).resolve().parent
        fonts = sorted({d["font"] for d in tl.STARTERS} | {tl._BOLD})
        for f in fonts:
            self.assertTrue((root / f).is_file(), f)
        if (root / ".git").exists():
            said = subprocess.run(["git", "check-attr", "export-ignore", "--", *fonts], cwd=root, capture_output=True, text=True, check=True).stdout
            self.assertNotIn(": set", said)

    def test_words_that_will_not_show_up_are_mentioned(self):
        self.assertEqual([tl.hard_to_read(tl.tidy(s)) for s in tl.STARTERS], [""] * len(tl.STARTERS))
        said = tl.hard_to_read(tl.tidy({**BLUE, "colours": {**BLUE["colours"], "words": "#0c2050"}}))
        self.assertEqual(said, "The words will be hard to read on that background.")

    def test_a_real_part_and_a_real_film_are_made(self):
        """In a process that knows nothing of channels, as on the station."""
        d = tl.save(BLUE)
        run = lambda cmd, timeout=60: subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)     # noqa: E731
        made = pl.moves(d["id"], "no-logo.png", run)
        self.assertEqual(sorted(made), ["end", "open", "wipe"])
        for m in made.values():
            self.assertAlmostEqual(pr._length(m["path"]), m["secs"], delta=0.1)
        self.assertEqual(tl.sheet(d, "no-logo.png").suffix, ".jpg")
        name, state = tl.start_film(d, "no-logo.png", run)
        self.assertEqual(state, "making")
        self.assertEqual(tl.start_film({**d, "word": "X"}, "no-logo.png", run)[1], "busy")
        import threading
        next(t for t in threading.enumerate() if t.name == "trailer-sample").join(60)
        self.assertEqual(tl.film_state(name), "ready")
        self.assertAlmostEqual(pr._length(tl.film_file(name)), 13.0, delta=0.3)
        self.assertIsNone(tl.film_file("../../x"))


if __name__ == "__main__":
    sys.exit(unittest.main())
