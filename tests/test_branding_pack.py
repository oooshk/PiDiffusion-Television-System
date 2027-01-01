"""The branding that comes with the station (branding/packs.py)."""
import importlib
import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]

import channels
import producer
import saved_sequences
from branding import kit, make, packs
from branding.channel_coast import pack
from branding.channel_coast.music import RATE
from playout import promo_looks


class PutOnAChannel(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        cfg = self.tmp / "config"
        for c in ("one", "two"):
            (cfg / "channels" / c).mkdir(parents=True)
        self.lib = self.tmp / "idents"
        (self.lib / "two").mkdir(parents=True)
        (cfg / "media_sources.json").write_text(json.dumps({"sources": [{"name": "idents", "path": str(self.lib), "type": "ident"}]}))
        (cfg / "channels.json").write_text(json.dumps({"current": 1, "channels": [
            {"number": 1, "id": "one", "name": "One", "sources": None}, {"number": 2, "id": "two", "name": "Two", "sources": None,
                                                                         "folders": {"idents": ["two"]}}]}))
        for c in ("one", "two"):
            d = cfg / "channels" / c
            (d / "graphics_config.json").write_text(json.dumps({"channel_name": c, "dog_scale": 0.2}))
            (d / "producer_templates.json").write_text(json.dumps([{"id": "old", "name": "Old clock", "kinds": ["clock", "testcard"], "elements": []}]))
            (d / "saved_sequences.json").write_text(json.dumps([{"id": "s", "name": "Old break", "use_at": ["break"], "steps": [{"type": "advert_break"}]}]))
            (d / "advert_rules.json").write_text(json.dumps({"max_advert_seconds_per_hour": 420}))
            (d / "teletext_config.json").write_text(json.dumps({"header_text": "ETV TEXT"}))
        self.d = cfg / "channels"
        os.symlink(ROOT / "fonts", self.tmp / "fonts")
        for n in ("CONFIG_DIR", cfg), ("_CHANNELS_PATH", cfg / "channels.json"), ("_CHANNEL_CONFIG_DIR", self.d), ("_MEDIA_SOURCES_PATH", cfg / "media_sources.json"):
            p = mock.patch.object(channels, *n)
            p.start()
            self.addCleanup(p.stop)
        self.made = []

        def film_or_tune(_pack, what, out, name, kind):
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"x")
            self.made.append((what, out, name))
        for p in (mock.patch.object(packs, "_made", film_or_tune), mock.patch.object(packs, "STORE", self.tmp / "packs"),
                  mock.patch.object(producer, "_encode_held_clip", lambda png, raw, *a, **k: bool(raw.write_bytes(b"x") or True)),
                  mock.patch.object(producer, "_STORE_DIR", self.tmp / "producer")):
            p.start()
            self.addCleanup(p.stop)

    def read(self, channel, name):
        return json.loads((self.d / channel / name).read_text())

    def test_the_channel_named_gets_it_and_no_other(self):
        before = {f.name: f.read_text() for f in (self.d / "one").iterdir()}
        packs.apply("channel_coast", 2)
        self.assertEqual(before, {f.name: f.read_text() for f in (self.d / "one").iterdir()})
        g = self.read("two", "graphics_config.json")
        self.assertEqual((g["channel_name"], g["channel_short"], g["dog_scale"]), ("Coast", "Coast", 0.2))
        self.assertTrue(g["dog_hide_closedown"])
        (self.d / "two" / "graphics_config.json").write_text(json.dumps({**g, "dog_hide_closedown": False}))
        packs.apply("channel_coast", 2)
        self.assertFalse(self.read("two", "graphics_config.json")["dog_hide_closedown"], "its owner's choice is kept")
        g = self.read("two", "graphics_config.json")
        self.assertTrue(Path(g["station_logo"]).exists() and Path(g["dog_image"]).exists())
        self.assertEqual(self.read("two", "advert_rules.json"), {"max_advert_seconds_per_hour": 420, "promo_reels_look": "coast"})
        self.assertEqual(self.read("two", "teletext_config.json")["header_text"], pack.TEXT)

    def test_any_of_them_can_be_put_on(self):
        for p in packs.PACKS:
            with self.subTest(p):
                packs.apply(p, 2)
                mine = part_of(p, "pack")
                self.assertEqual(self.read("two", "graphics_config.json")["channel_name"], mine.NAME if p in ("pdnn", "pdsn") else mine.NAME.title())
                self.assertEqual(self.read("two", "advert_rules.json")["promo_reels_look"], mine.RULES["promo_reels_look"])
                on = [s["name"] for s in self.read("two", "saved_sequences.json") if s["use_at"]]
                self.assertEqual({n.split(":")[0] for n in on}, {mine.LABEL})

    def test_what_it_had_is_kept_but_stands_down(self):
        packs.apply("channel_coast", 2)
        old = next(t for t in self.read("two", "producer_templates.json") if t["name"] == "Old clock")
        self.assertEqual(old["kinds"], ["testcard"])         # the pack has no test card of its own
        seqs = self.read("two", "saved_sequences.json")
        self.assertEqual(next(s for s in seqs if s["name"] == "Old break")["use_at"], [])
        self.assertEqual(sorted(m for s in seqs for m in s["use_at"]), ["break", "closedown", "programme_junction", "startup"])
        self.assertEqual(len(list((self.d / "two").glob("*.prepack-*"))), 5)

    def test_putting_it_on_twice_leaves_one_of_each(self):
        packs.apply("channel_coast", 2)
        first = [t["name"] for t in self.read("two", "producer_templates.json")]
        packs.apply("channel_coast", 2)
        self.assertEqual(first, [t["name"] for t in self.read("two", "producer_templates.json")])
        self.assertEqual(len(self.read("two", "saved_sequences.json")), 5)

    def test_every_step_plays_something_that_is_there(self):
        packs.apply("channel_coast", 2)
        ids = {t["id"] for t in self.read("two", "producer_templates.json")}
        for s in self.read("two", "saved_sequences.json"):
            for step in s["steps"]:
                if step.get("path"):
                    self.assertTrue(Path(step["path"]).exists(), step)
                if step.get("asset_id"):
                    self.assertIn(step["asset_id"], ids)

    def test_idents_go_in_the_channels_own_folder_never_a_shared_one(self):
        packs.apply("channel_coast", 2)
        self.assertEqual({o.parent for w, o, _n in self.made if w in ("ident", "short")}, {self.lib / "two"})
        self.made.clear()
        packs.apply("channel_coast", 1)
        self.assertFalse([o for _w, o, _n in self.made if self.lib in o.parents])

    def test_another_name(self):
        packs.apply("channel_coast", 2, "Harbour TV")
        self.assertEqual(self.read("two", "graphics_config.json")["channel_name"], "Harbour TV")
        self.assertEqual({n for _w, _o, n in self.made}, {"Harbour TV"})
        self.assertEqual(self.read("two", "teletext_config.json")["header_text"], "ETV TEXT")

    def test_a_channel_given_another_name_is_drawn_again_with_it(self):
        packs.apply("whizzbang", 2, "Two")
        self.assertFalse(packs.on(2)["stale"])
        g = {**self.read("two", "graphics_config.json"), "dog_image": "/my own.png", "dog_opacity": 0.5}
        (self.d / "two" / "graphics_config.json").write_text(json.dumps(g))
        seqs = self.read("two", "saved_sequences.json")
        next(s for s in seqs if s["name"] == "Whizzbang: Closedown")["steps"].append({"type": "testcard"})      # changed by hand
        (self.d / "two" / "saved_sequences.json").write_text(json.dumps(seqs))
        mine = self.lib / "two" / "Mine - Ident.mp4"
        mine.write_bytes(b"x")

        channels.update(2, {"name": "Whizzbang"})
        self.assertTrue(channels.name_follows(2, "Two"))
        have = packs.on(2)
        self.assertEqual((have["pack"], have["name"], have["channel"], have["stale"], have["own"]), ("whizzbang", "Two", "Whizzbang", True, True))
        self.made.clear()
        card = next(t for t in self.read("two", "producer_templates.json") if t["name"] == "Whizzbang: Holder")
        with channels.scoped(2):
            import producer
            before = producer._logo_cache_key(card)
            self.assertTrue(before, "a finished card is kept by the pictures in it")
        old = Path(card["file_path"]).stat().st_mtime - 100
        os.utime(card["file_path"], (old, old))
        packs.rename(2)
        with channels.scoped(2):
            self.assertNotEqual(producer._logo_cache_key(card), before, "its logo has been drawn again")
            self.assertEqual(producer.draw_again(), 0, "none is left with the old name")
            os.utime(card["file_path"], (old, old))
            self.assertEqual(producer.draw_again(lambda: False), 0, "not while somebody is watching")
            self.assertEqual(producer.draw_again(), 1)
        self.assertGreater(Path(card["file_path"]).stat().st_mtime, old + 50)
        self.assertEqual({n for _w, _o, n in self.made}, {"WHIZZBANG"})
        after = self.read("two", "saved_sequences.json")
        used = [Path(x["path"]) for s in after for x in s["steps"] if x.get("path")]
        self.assertTrue(used and all(f.exists() and f.name.startswith("Whizzbang - ") for f in used), used)
        self.assertEqual(next(s for s in after if s["name"] == "Whizzbang: Closedown")["steps"][-1], {"type": "testcard"})
        self.assertEqual(sorted(f.name for f in (self.lib / "two").iterdir()), ["Mine - Ident.mp4", "Whizzbang - Ident.mp4", "Whizzbang - Short ident.mp4"])
        g = self.read("two", "graphics_config.json")
        self.assertEqual((g["channel_name"], g["dog_image"], g["dog_opacity"], g["branding"]["name"]), ("Whizzbang", "/my own.png", 0.5, "Whizzbang"))
        self.assertFalse(packs.on(2)["stale"])
        self.assertIsNone(packs.on(1))

    def test_a_name_of_its_own_on_screen_does_not_follow(self):
        (self.d / "two" / "graphics_config.json").write_text(json.dumps({"channel_name": "Second Television", "channel_short": "STV"}))
        channels.update(2, {"name": "Deux"})
        self.assertFalse(channels.name_follows(2, "Two"))
        self.assertEqual(self.read("two", "graphics_config.json")["channel_name"], "Second Television")

    def test_one_that_has_been_renamed_gives_way_to_its_new_self(self):
        with mock.patch.multiple(pack, LABEL="Channel Coast", NAME="CHANNEL COAST"):
            packs.apply("channel_coast", 2)
        mine = self.lib / "two" / "my own ident.mp4"
        mine.write_bytes(b"x")
        self.assertTrue((self.lib / "two/Channel Coast - Ident.mp4").exists())
        packs.apply("channel_coast", 2)
        for f in ("producer_templates.json", "saved_sequences.json"):
            self.assertNotIn("Channel Coast", (self.d / "two" / f).read_text())
        # Its old idents would still be drawn at random: put by, not thrown away.
        self.assertEqual(sorted(f.name for f in (self.lib / "two").iterdir()), ["Coast - Ident.mp4", "Coast - Short ident.mp4", "my own ident.mp4"])
        self.assertTrue((self.tmp / "packs/channel_coast/two/earlier/Channel Coast - Ident.mp4").exists())

    def test_nothing_changes_if_a_film_cannot_be_made(self):
        before = {f.name: f.read_text() for f in (self.d / "two").iterdir()}
        with mock.patch.object(packs, "_made", side_effect=RuntimeError("no")), self.assertRaises(RuntimeError):
            packs.apply("channel_coast", 2)
        self.assertEqual(before, {f.name: f.read_text() for f in (self.d / "two").iterdir()})

    def test_no_such_channel_or_pack(self):
        self.assertRaises(ValueError, packs.apply, "channel_coast", 9)
        self.assertRaises(ValueError, packs.start, "../x", 2)


def part_of(pack_id, name):
    return importlib.import_module(f"branding.{pack_id}.{name}")


class EveryPack(unittest.TestCase):
    def each(self):
        for p in packs.PACKS:
            with self.subTest(p):
                yield p, part_of(p, "pack")

    def test_what_it_starts_with_suits_it(self):
        """Nothing in its evening, or after its closedown, that its own teletext does not have."""
        import teletext_sections
        files = {w: f"/{w}" for w in (*kit.TITLES, "startup", "logo", "mark", "holder", "night", "sea")}
        for p, pack in self.each():
            ids = {k: k for k in ("clock", "day1", "day10", "day19", "chart")}
            steps = {s["use_at"][0]: s["steps"] for s in pack.sequences(files, ids)}
            between, text = steps["programme_junction"], next(x for x in steps["closedown"] if x["type"] == "teletext")
            self.assertNotIn("page", text, "its own overnight pages, whichever they are")
            has = any(x["kind"] == "weather" for x in teletext_sections.ready_made(pack.TEXT_SET))
            news = pack.RULES.get("evening_promo_enabled") is False      # straight from the adverts to the news
            self.assertEqual(news, p in ("pdnn", "pdsn"))
            self.assertEqual(any(x.get("asset_id") == "chart" for x in between), has and not news)
            self.assertEqual(any(x["type"] == "coming_up" for x in between), not news)
            self.assertFalse(between[-2].get("or_next"), "the last choice is not followed by another")

    def test_it_ships_whole_and_names_nobody_real(self):
        for p, pack in self.each():
            for what, suffix in [(w, "mp4") for w in pack.FILMS] + [(w, "m4a") for w in pack.MUSIC]:
                f = Path(pack.__file__).parent / "ready" / f"{what}.{suffix}"
                self.assertGreater(f.stat().st_size, 10_000, f)
            self.assertTrue((ROOT / f"static/branding/{p}.jpg").exists())
            for f in Path(pack.__file__).parent.glob("*.py"):
                self.assertIsNone(re.search(r"/mnt/|TVS|Channel 4|clearface", f.read_text()), f)

    def test_every_one_is_a_pidiffusion_station(self):
        self.assertEqual({part_of(p, "pack").KIND for p in packs.PACKS}, {"A PIDIFFUSION STATION"})

    def test_every_one_wears_a_star_of_its_own(self):
        import numpy as np
        from branding import badge
        self.assertEqual(len({str(v) for v in badge.OWN.values()}), len(packs.PACKS))
        for p, pack in self.each():
            rays = [r for r in badge.OWN[pack.STAR][0] if min(r) < 200]     # not white: the lettering is that
            with tempfile.TemporaryDirectory() as d:
                with_it = np.asarray(Image.open(pack.pictures(Path(d) / "a")["logo"]).convert("RGBA")).astype(int)
                bare = np.asarray(Image.open(pack.pictures(Path(d) / "b", pack.NAME, "FOR ALL THE FAMILY")["logo"]).convert("RGBA")).astype(int)
            # Its star's own colours, down by the line that says whose station it is.
            inks = [np.array([min(255, int(v * k + more)) for v in ray]) for ray in rays for k, more in ((1, 0), (0.72, 0), (1.18, 26))]
            seen = []
            for a in (with_it, bare):
                a = a[int(a.shape[0] * 0.88):, :a.shape[1] // 3]
                seen.append(sum(int(((a[..., 3] > 200) & (abs(a[..., :3] - ink).max(axis=-1) < 8)).sum()) for ink in inks))
            self.assertGreater(seen[0], seen[1] + 20, p)
            self.assertTrue((ROOT / f"static/branding/{p}-icon.png").exists())

    def test_each_has_hours_and_adverts_that_suit_it(self):
        import station_presets
        got = {p: station_presets.load(pack.FORMAT) for p, pack in self.each()}
        for p, f in got.items():
            self.assertEqual((f["brand"], station_presets.validate(f)), (p, []))
        rules = {p: station_presets.to_config(f)["advert_rules"] for p, f in got.items()}
        self.assertEqual(len({json.dumps(r, sort_keys=True) for r in rules.values()}), len(packs.PACKS) - 1, "only the news and the sports news have the same")
        self.assertEqual({p for p, r in rules.items() if not r["within_programme_breaks"]}, {"matinee", "whizzbang"})
        self.assertTrue(all(r["break_fill_enabled"] for r in rules.values()))
        self.assertEqual(got["matinee"]["content_mix"]["film_ratio"], 0.95)
        self.assertEqual(got["whizzbang"]["broadcast_day"]["end"], "19:00")

    def test_all_of_it_can_be_seen_first(self):
        import app
        web = app.app.test_client()
        for p, about in zip(packs.PACKS, web.get("/api/branding-packs").get_json()["packs"]):
            with self.subTest(p):
                self.assertTrue(about["genre"])
                self.assertEqual({x["what"] for x in about["films"]}, {"ident", "short", "out", "in", "goodnight"})
                for x in about["films"] + about["music"]:
                    r = web.get(f"/api/branding-packs/{p}/sample/{x['what']}", headers={"Range": "bytes=0-99"})
                    self.assertEqual((r.status_code, len(r.data)), (206, 100), x)
                    self.assertTrue(r.mimetype.startswith("video/" if x in about["films"] else "audio/"))
                    r.close()
                for x in about["cards"]:
                    self.assertTrue((ROOT / f"static/branding/{p}/{x['what']}.jpg").exists(), x)

    def test_nothing_else_can_be_fetched(self):
        import app
        web = app.app.test_client()
        for at in ("channel_coast/sample/programme", "channel_coast/sample/pack", "nobody/sample/ident", "channel_coast/sample/..%2Fpack"):
            self.assertEqual(web.get(f"/api/branding-packs/{at}").status_code, 404, at)

    def test_no_two_are_alike(self):
        for what in ("LABEL", "NAME", "TEXT", "ABOUT"):
            self.assertEqual(len({getattr(part_of(p, "pack"), what) for p in packs.PACKS}), len(packs.PACKS))

    def test_the_designs_use_fonts_that_ship(self):
        files = {k: "x.png" for k in ("logo", "mark", "sea", "night", "holder")}
        for _p, pack in self.each():
            for d in pack.designs(files):
                self.assertTrue(set(d["kinds"]) <= set(producer.CARD_KINDS))
                for e in d["elements"]:
                    if e["type"] == "text":
                        self.assertTrue((ROOT / e["font_file"]).exists())

    def test_films_and_music_are_as_long_as_each_other(self):
        for p, _pack in self.each():
            for what in ("ident", "short", "out", "in"):
                tune = part_of(p, "music").PIECES[what]()
                self.assertAlmostEqual(len(tune) / RATE, part_of(p, "film").FILMS[what][1], 1)
                self.assertLess(float(abs(tune).max()), 0.85)

    def test_the_ident_lands_on_the_chord_and_ends_dark(self):
        import numpy as np
        for p, _pack in self.each():
            paint, secs = part_of(p, "film").FILMS["ident"]
            seen = lambda t: float(np.asarray(paint(t).convert("L")).mean())
            self.assertLess(seen(0.0), 1)
            self.assertGreater(*((seen(4.6), seen(1.0)) if secs < 10 else (seen(9.6), seen(5.0))))
            self.assertLess(seen(secs - 0.02), 1)

    def test_another_name_fits_the_picture(self):
        for p in packs.PACKS[1:]:
            w = kit.lettering(part_of(p, "art"), *kit.WORDS_BOX, "THE LONGEST NAME A STATION HAS HAD"[:32], "")
            self.assertLessEqual(w.width, kit.WORDS_BOX[0])

    def test_any_name_can_be_filmed(self):
        for p in packs.PACKS:
            for name, kind in (("THE LONGEST NAME A STATION HAS HAD"[:32], ""), ("7", "A LINE OF THE LONGEST SORT THERE CAN BE"[:40])):
                for what, t in (("ident", 6.0), ("in", 1.2), ("goodnight", 5.0)):
                    im = part_of(p, "film").FILMS[what][0](t, name, kind)
                    self.assertEqual(im.size, (1280, 720), (p, name, what))

    def test_the_wipe_hides_the_change(self):
        for _p, pack in self.each():
            look = pack.RULES["promo_reels_look"]
            w = promo_looks.LOOKS[look]["wipe"]
            with tempfile.TemporaryDirectory() as d:
                pack.pictures(Path(d))
                mark = f"{d}/logo.png"
                seen = lambda part, t: promo_looks._MOVES[(look, part)](t, mark).getchannel("A").getextrema()
                for t in (w["shut"], 0.7, w["opens"] - 0.05):
                    self.assertEqual(seen("wipe", t), (255, 255), t)
                self.assertEqual(seen("wipe", w["secs"] - 0.02)[1], 0)
                self.assertEqual(seen("open", 3.68)[1], 0)

    def test_the_maker_finds_every_brands_parts(self):
        done = []
        for p, _pack in self.each():
            with mock.patch.object(make, "write", side_effect=lambda what, out, pieces: done.append(what in pieces) or out), \
                    mock.patch.object(make.subprocess, "run", side_effect=lambda cmd, **k: Path(cmd[-1]).write_bytes(b"x")):
                with tempfile.TemporaryDirectory() as d:
                    make.make(p, "startup", f"{d}/a.m4a")
        self.assertEqual(done, [True] * len(packs.PACKS))


class Initials(unittest.TestCase):
    def test_initials_stay_in_capitals_and_a_word_does_not(self):
        from branding import packs
        for name, want in (("PDNN", "PDNN"), ("TVS", "TVS"), ("LIMELIGHT", "Limelight"), ("COAST", "Coast"), ("Whizzbang +1", "Whizzbang +1")):
            self.assertEqual(packs._shown(name), want)
        self.assertEqual(packs._filed("A/B"), "A-B")
