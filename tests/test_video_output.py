"""HDMI <-> composite switch: the boot-file edits and what the player uses.

Run:
    venv/bin/python -m unittest tests.test_video_output -v

The fixtures in tests/fixtures/boot are this station's own config.txt and
cmdline-nfs.txt (addresses changed), so the edits are tested on the files they
will really meet.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import video_output as vo  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures" / "boot"
CONFIG = (FIX / "config.txt").read_text()
CMDLINE = (FIX / "cmdline-nfs.txt").read_text()


class ConfigTxtTests(unittest.TestCase):
    def test_station_config_boots_hdmi(self):
        self.assertEqual(vo.configured_output(CONFIG), "hdmi")
        self.assertEqual(vo.cmdline_name(CONFIG), "cmdline-nfs.txt")

    def test_composite_adds_option_and_tvout(self):
        new = vo.set_config_txt(CONFIG, "composite")
        self.assertEqual(vo.configured_output(new), "composite")
        lines = new.splitlines()
        i = lines.index("dtoverlay=vc4-kms-v3d,composite")
        self.assertEqual(lines[i + 1], "enable_tvout=1")
        # nothing else moved
        self.assertEqual(len(lines), len(CONFIG.splitlines()) + 1)

    def test_round_trip_is_byte_identical(self):
        there = vo.set_config_txt(CONFIG, "composite")
        self.assertEqual(vo.set_config_txt(there, "hdmi"), CONFIG)

    def test_idempotent(self):
        once = vo.set_config_txt(CONFIG, "composite")
        self.assertEqual(vo.set_config_txt(once, "composite"), once)
        self.assertEqual(vo.set_config_txt(CONFIG, "hdmi"), CONFIG)

    def test_keeps_other_overlay_params_and_comments(self):
        text = "[all]\ndtoverlay=vc4-kms-v3d,cma-512  # big\n"
        new = vo.set_config_txt(text, "composite")
        self.assertIn("dtoverlay=vc4-kms-v3d,cma-512,composite  # big\n", new)
        self.assertEqual(vo.set_config_txt(new, "hdmi"), text)

    def test_commented_line_is_ignored(self):
        text = "#dtoverlay=vc4-kms-v3d\ndtoverlay=vc4-kms-v3d\n"
        new = vo.set_config_txt(text, "composite")
        self.assertTrue(new.startswith("#dtoverlay=vc4-kms-v3d\n"))
        self.assertEqual(vo.configured_output(new), "composite")

    def test_refuses_when_no_or_two_overlay_lines(self):
        with self.assertRaises(ValueError):
            vo.set_config_txt("arm_64bit=1\n", "composite")
        with self.assertRaises(ValueError):
            vo.set_config_txt("dtoverlay=vc4-kms-v3d\ndtoverlay=vc4-kms-v3d-pi4\n", "composite")
        self.assertIsNone(vo.configured_output("arm_64bit=1\n"))

    def test_unknown_output_refused(self):
        with self.assertRaises(ValueError):
            vo.set_config_txt(CONFIG, "vga")

    def test_hdmi_leaves_a_hand_added_tvout_elsewhere(self):
        text = "enable_tvout=1\ndtoverlay=vc4-kms-v3d,composite\n"
        self.assertEqual(vo.set_config_txt(text, "hdmi"),
                         "enable_tvout=1\ndtoverlay=vc4-kms-v3d\n")

    def test_cmdline_name_rejects_paths(self):
        with self.assertRaises(ValueError):
            vo.cmdline_name("cmdline=../etc/passwd\n")
        self.assertEqual(vo.cmdline_name("arm_64bit=1\n"), "cmdline.txt")


class CmdlineTests(unittest.TestCase):
    def test_composite_adds_pal(self):
        new = vo.set_cmdline(CMDLINE, "composite")
        self.assertIn(" vc4.tv_norm=PAL", new)
        self.assertTrue(new.startswith(CMDLINE.rstrip("\n")))
        self.assertEqual(new.count("\n"), CMDLINE.count("\n"))

    def test_round_trip_is_byte_identical(self):
        self.assertEqual(vo.set_cmdline(vo.set_cmdline(CMDLINE, "composite"), "hdmi"), CMDLINE)

    def test_existing_norm_replaced_not_duplicated(self):
        new = vo.set_cmdline("a vc4.tv_norm=NTSC b\n", "composite")
        self.assertEqual(new, "a b vc4.tv_norm=PAL\n")

    def test_refuses_multiline(self):
        with self.assertRaises(ValueError):
            vo.set_cmdline("a\nb\n", "composite")


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        shutil.copy(FIX / "config.txt", self.dir / "config.txt")
        shutil.copy(FIX / "cmdline-nfs.txt", self.dir / "cmdline-nfs.txt")
        (self.dir / "cmdline.txt").write_text("the stick's cmdline, not used\n")

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_apply_and_back(self):
        r = vo.apply("composite", self.dir)
        self.assertEqual(sorted(r["changed"]), ["cmdline-nfs.txt", "config.txt"])
        self.assertEqual(vo.configured_output((self.dir / "config.txt").read_text()), "composite")
        self.assertIn("vc4.tv_norm=PAL", (self.dir / "cmdline-nfs.txt").read_text())
        # the cmdline that isn't in use is left alone
        self.assertEqual((self.dir / "cmdline.txt").read_text(), "the stick's cmdline, not used\n")
        backups = sorted(p.name for p in self.dir.glob("*.bak-video-*"))
        self.assertEqual(len(backups), 2)
        self.assertEqual(vo.apply("hdmi", self.dir)["configured"], "hdmi")
        self.assertEqual((self.dir / "config.txt").read_text(), CONFIG)
        self.assertEqual((self.dir / "cmdline-nfs.txt").read_text(), CMDLINE)
        self.assertFalse(list(self.dir.glob("*.tvstation-new")))

    def test_no_change_writes_nothing(self):
        r = vo.apply("hdmi", self.dir)
        self.assertEqual(r["changed"], [])
        self.assertFalse(list(self.dir.glob("*.bak-video-*")))

    def test_status_reports_pending(self):
        drm = self.dir / "drm"
        drm.mkdir()
        (drm / "card1-HDMI-A-2").mkdir()
        st = vo.status(self.dir, drm)
        self.assertEqual((st["booted"], st["configured"], st["pending"]), ("hdmi", "hdmi", False))
        vo.apply("composite", self.dir)
        st = vo.status(self.dir, drm)
        self.assertEqual((st["booted"], st["configured"], st["pending"]), ("hdmi", "composite", True))
        (drm / "card1-HDMI-A-2").rmdir()
        (drm / "card1-Composite-1").mkdir()
        st = vo.status(self.dir, drm)
        self.assertEqual((st["booted"], st["pending"]), ("composite", False))

    def test_status_never_raises(self):
        st = vo.status(self.dir / "missing", self.dir / "missing")
        self.assertIsNone(st["configured"])
        self.assertTrue(st["problem"])


class PlayerTests(unittest.TestCase):
    SAVED = {
        "connector": "HDMI-A-2",
        "audio_device": "alsa/tvstream_tee",
        "extra_args": "--drm-mode=1920x1080@50 --audio-stream-silence=yes",
        "vo": "gpu",
    }

    def test_hdmi_is_untouched(self):
        self.assertIs(vo.effective_display_cfg(self.SAVED, "hdmi"), self.SAVED)

    def test_composite(self):
        eff = vo.effective_display_cfg(self.SAVED, "composite", tee_available=True)
        self.assertEqual(eff["connector"], "auto")
        self.assertEqual(eff["extra_args"], "--audio-stream-silence=yes")
        self.assertEqual(eff["audio_device"], "alsa/tvstream_tee_jack")
        self.assertEqual(eff["vo"], "gpu")
        # the saved settings are not modified
        self.assertEqual(self.SAVED["connector"], "HDMI-A-2")

    def test_jack_without_the_tee(self):
        self.assertEqual(vo.jack_audio_device("alsa/tvstream_tee", False), vo.JACK_DEVICE)
        self.assertEqual(vo.jack_audio_device("alsa/plughw:CARD=vc4hdmi1,DEV=0", True), vo.JACK_DEVICE)
        self.assertEqual(vo.jack_audio_device("", True), vo.JACK_DEVICE)
        self.assertEqual(vo.jack_audio_device("alsa/plughw:CARD=USB,DEV=0", True),
                         "alsa/plughw:CARD=USB,DEV=0")

    def test_audio_card(self):
        self.assertEqual(vo.audio_card_name("hdmi"), "vc4hdmi1")
        self.assertEqual(vo.audio_card_name("composite"), "Headphones")

    def test_this_box_booted_hdmi(self):
        if not Path("/sys/class/drm").exists():
            self.skipTest("no DRM here")
        if not list(Path("/sys/class/drm").glob("card*-HDMI-A-*")):
            self.skipTest("this machine has no HDMI connector")
        self.assertEqual(vo.booted_output(), "hdmi")


class HelperTests(unittest.TestCase):
    def test_helper_version_read_from_text(self):
        d = Path(tempfile.mkdtemp())
        try:
            p = d / "helper"
            self.assertFalse(vo.helper_state(str(p))["installed"])
            shutil.copy(Path(vo.__file__), p)
            self.assertEqual(vo.helper_state(str(p)), {"installed": True, "current": True,
                                                       "version": vo.HELPER_VERSION})
            p.write_text("HELPER_VERSION = 0\n")
            self.assertFalse(vo.helper_state(str(p))["current"])
        finally:
            shutil.rmtree(d)

    def test_cli_version(self):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(vo.main(["--version"]), 0)
        self.assertEqual(buf.getvalue().strip(), str(vo.HELPER_VERSION))


if __name__ == "__main__":
    unittest.main()
