"""The test "Programme" and "Advert" (default_station.py): the week made of them, and
how they make way for an owner's own."""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]

import channels
import default_station as ds
import setup_state
import station_presets
from media_scanner import MediaScanner


class NewStation(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp)
        self.cfg = self.tmp / "config"
        self.cfg.mkdir()
        for f in (ROOT / "config").glob("*.example.json"):
            shutil.copy(f, self.cfg / f.name.replace(".example", ""))
        shutil.copytree(ROOT / "config/presets", self.cfg / "presets")
        for n in (("CONFIG_DIR", self.cfg), ("_CHANNELS_PATH", self.cfg / "channels.json"),
                  ("_CHANNEL_CONFIG_DIR", self.cfg / "channels"), ("_MEDIA_SOURCES_PATH", self.cfg / "media_sources.json")):
            p = mock.patch.object(channels, *n)
            p.start()
            self.addCleanup(p.stop)
        self.scanner = MediaScanner(str(self.cfg / "media_sources.json"))

    def clips(self):
        for _, rel, _ in ds.STAND_INS.values():
            (ds.HOME / rel).parent.mkdir(parents=True, exist_ok=True)
            (ds.HOME / rel).write_bytes(b"x")

    def set_up(self):
        """As a station set up in 2026 has it: the clips are entries in the library."""
        self.clips()
        for what, (name, rel, _) in ds.STAND_INS.items():
            self.scanner.update_source(name, {"path": str((ds.HOME / Path(rel).parts[0]).resolve()), "type": what, "enabled": True})
        with channels.scoped(1):
            self.assertTrue(station_presets.apply("commercial-1980s")["ok"])
            self.saved = ds._week()


class WhatItDoes(NewStation):
    def test_the_week_has_no_holes_and_no_empty_breaks(self):
        self.set_up()
        from playout.advert_planner import load_advert_rules
        for i, day in enumerate(ds._DAYS):
            slots = self.saved[day]
            h, m = map(int, slots[0]["time"].split(":"))
            at = h * 60 + m
            for s in slots:
                self.assertEqual(s["time"], f"{at // 60:02d}:{at % 60:02d}", day)
                at += s["duration"]
            h, m = map(int, self.saved[ds._DAYS[(i + 1) % 7]][0]["time"].split(":"))
            self.assertEqual((slots[-1]["type"], at), ("closedown", 24 * 60 + h * 60 + m), day)
            shown = [s for s in slots if s["type"] == "programs"]
            self.assertGreaterEqual(len(shown), 24)
            for s in shown:
                files = s["junction_adverts"] + s["break_plan"][0]["adverts"]
                self.assertTrue(s["junction_adverts"] and s["break_plan"][0]["adverts"])
                self.assertTrue(all(Path(f).is_file() for f in [s["media"], *files]))
                self.assertLessEqual(2 * len(files) * 27, load_advert_rules()["max_advert_seconds_per_hour"])

    def test_the_stand_ins_do_not_count_as_a_library(self):
        self.set_up()
        self.assertEqual(setup_state.real_sources(), [])
        got = {c["id"]: c for c in setup_state.checklist()}
        self.assertFalse(got["programmes"]["ok"] or got["adverts"]["ok"])
        self.assertIn("test programme plays", got["programmes"]["why"])

    def test_real_material_takes_the_place_of_its_own_kind_only(self):
        self.set_up()
        self.assertEqual(ds.step_aside(self.scanner, {"name": "My ads", "path": "/mnt/ads", "type": "advert", "enabled": True}), "adverts")
        on_disk = {s["name"]: s for s in json.loads((self.cfg / "media_sources.json").read_text())["sources"]}
        self.assertEqual(on_disk["adverts"]["path"], "/mnt/ads", "adverts are looked for under this name")
        self.assertTrue(ds.is_stand_in(on_disk["programs"]))
        self.assertIsNone(ds.step_aside(self.scanner, {"name": "More ads", "path": "/mnt/more", "type": "advert"}))
        self.assertIsNone(ds.step_aside(self.scanner, {"name": "Films", "path": "/mnt/films", "type": "film"}))
        self.assertEqual(ds.step_aside(self.scanner, {"name": "TV", "path": "/mnt/tv", "type": "programmes"}), "programs")


if __name__ == "__main__":
    unittest.main()
