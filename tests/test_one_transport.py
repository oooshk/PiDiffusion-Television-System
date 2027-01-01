"""Catch-up or a video recorder, never both, and one set of playback keys."""
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import guide_config
import vcr
from direct_playout import DirectPlayout

ROOT = Path(__file__).resolve().parent.parent


class OneChoice(unittest.TestCase):
    def setUp(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        for target, name in ((guide_config, "_PATH"), (vcr, "_CONFIG_PATH")):
            p = mock.patch.object(target, name, d / f"{target.__name__}.json")
            p.start()
            self.addCleanup(p.stop)

    def both(self):
        return guide_config.catchup_enabled(), vcr.enabled()

    def test_each_puts_the_other_away(self):
        self.assertEqual(self.both(), (True, False))
        vcr.save_config({"enabled": True})
        self.assertEqual(self.both(), (False, True))
        guide_config.save({"catchup_enabled": True})
        self.assertEqual(self.both(), (True, False))

    def test_neither_is_allowed(self):
        guide_config.save({"catchup_enabled": False})
        vcr.save_config({"enabled": False})
        self.assertEqual(self.both(), (False, False))

    def test_other_settings_leave_the_choice_alone(self):
        vcr.save_config({"default_speed": "LP"})
        self.assertEqual(self.both(), (True, False))
        vcr.save_config({"enabled": True})
        guide_config.save({"history_days": 3})
        self.assertEqual(self.both(), (False, True))


def player(**kw):
    p = DirectPlayout.__new__(DirectPlayout)
    p.__dict__.update({"_hold_files": None, "_hold_label": None, "_hold_segments": None,
                       "_hold_freeze": False, "_hold_then": "loop", "_tape_paused": False,
                       "_pre_guide": None, **kw})
    return p


class TransportState(unittest.TestCase):
    def kind(self, **kw):
        return player(**kw).transport_state()["transport"]

    def test_what_can_be_paused(self):
        f = ["/x.mp4"]
        self.assertIsNone(self.kind())
        self.assertEqual(self.kind(_hold_files=f, _hold_label="Highway", _hold_then="guide"), "catchup")
        self.assertEqual(self.kind(_hold_files=f, _hold_label="Showreel", _hold_then="schedule"), "clip")
        self.assertEqual(self.kind(_hold_files=f, _hold_label="Tape: TAPE 3", _hold_segments=[{}]), "tape")

    def test_what_nobody_pauses(self):
        for label, freeze in (("Guide backdrop", True), ("Tapes backdrop", True), ("Teletext 100", True),
                              ("Off air", True), ("Clock", False), ("Test Card", False), ("Ch 4", False)):
            self.assertIsNone(self.kind(_hold_files=["/x"], _hold_label=label, _hold_freeze=freeze), label)

    def test_the_guide_remembers_catch_up(self):
        p = player(_hold_files=["/x"], _hold_label="Guide backdrop", _hold_freeze=True, _pre_guide={"kind": "hold"})
        self.assertTrue(p.transport_state()["resume"])
        p._pre_guide = {"kind": "schedule"}
        self.assertFalse(p.transport_state()["resume"])

    def test_pausing_catch_up_is_reported(self):
        p = player(_hold_files=["/x"], _hold_label="Highway", _hold_then="guide")
        p.mpv = mock.Mock()
        p.mpv.get.return_value = False
        p.hold_transport("pause")
        self.assertTrue(p.transport_state()["paused"])
        p.hold_transport("play")
        self.assertFalse(p.transport_state()["paused"])


@unittest.skipUnless(shutil.which("node"), "needs node")
class KeysShown(unittest.TestCase):
    def view(self, **m):
        js = (ROOT / "static/transport.js").read_text() + f"\nconsole.log(JSON.stringify(transportView({json.dumps(m)})))"
        return json.loads(subprocess.run(["node", "-e", js], capture_output=True, text=True, check=True, timeout=20).stdout)

    def test_catch_up_shows_no_tape_keys(self):
        v = self.view(catchup=True, transport="catchup")
        self.assertEqual((v["skip"], v["wind"], v["recorder"], v["play"]["label"]), (True, False, False, "Pause"))
        self.assertEqual(self.view(transport="catchup", paused=True)["play"]["label"], "Play")

    def test_a_tape_winds_and_does_not_skip(self):
        v = self.view(tape_mode=True, transport="tape")
        self.assertEqual((v["skip"], v["wind"], v["recorder"], v["record"]), (False, True, True, False))
        self.assertEqual(self.view(tape_mode=True, transport="tape", winding=True)["play"]["act"], "play")

    def test_live_television_has_no_playback_keys(self):
        for m in ({}, {"tape_mode": True}, {"catchup": True}):
            v = self.view(**m)
            self.assertFalse(v["skip"] or v["wind"] or v["play"] or v["stop"], m)

    def test_the_guide(self):
        self.assertIsNone(self.view(epg=True)["play"])
        self.assertEqual(self.view(epg=True, resume=True)["play"]["label"], "Carry on watching")
        self.assertTrue(self.view(epg=True, tape_mode=True)["record"])


class Pages(unittest.TestCase):
    """Rows set to hidden stayed on screen, because the styling set display."""

    def test_hidden_means_hidden_and_there_is_one_play_key(self):
        css = (ROOT / "static/styles.css").read_text()
        self.assertIn(".handset-remote [hidden] { display: none !important; }", css)
        for name, handset in (("remote.html", False), ("schedule_editor.html", True)):
            page = (ROOT / "templates" / name).read_text()
            if not handset:
                self.assertIn("\n[hidden] { display: none !important; }", page)
            self.assertIn("/static/transport.js", page)
            acts = re.findall(r'data-act="(\w+)"', page)
            for one in ("pause", "stop", "tape_rw", "tape_ff", "record", "show_tapes"):
                self.assertEqual(acts.count(one), 1, (name, one))
            for gone in ("tape_play", "tape_pause", "tape_stop"):
                self.assertNotIn(gone, acts, name)


if __name__ == "__main__":
    unittest.main()
