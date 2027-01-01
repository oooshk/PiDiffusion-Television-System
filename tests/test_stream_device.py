"""The stream finds the television's graphics device for itself.

The settings said card1. The Pi restarted on 2026-12-22, the two devices swapped
numbers, and the stream's switch came on with no stream behind it.
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import stream_engine as se  # noqa: E402


class DisplayDevice(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.addCleanup(setattr, se, "DRM_ROOT", se.DRM_ROOT)
        se.DRM_ROOT = self.root

    def sockets(self, **status):
        for name, state in status.items():
            p = self.root / name.replace("_", "-")
            p.mkdir()
            (p / "status").write_text(state + "\n")

    def test_the_numbers_swapped(self):
        self.sockets(card0_HDMI_A_1="connected", card0_HDMI_A_2="connected", card0_Writeback_1="unknown")
        self.assertEqual(se.display_device("/dev/dri/card1"), "/dev/dri/card0")
        self.assertEqual(se.display_device(""), "/dev/dri/card0")

    def test_a_right_answer_is_kept(self):
        self.sockets(card0_HDMI_A_1="connected", card1_HDMI_A_1="connected")
        self.assertEqual(se.display_device("/dev/dri/card1"), "/dev/dri/card1")

    def test_television_switched_off(self):
        self.sockets(card1_HDMI_A_1="disconnected")
        self.assertEqual(se.display_device("/dev/dri/card0"), "/dev/dri/card1")

    def test_nothing_to_go_by(self):
        self.assertEqual(se.display_device("/dev/dri/card1"), "/dev/dri/card1")
        self.assertEqual(se.display_device(""), "")

    def test_both_commands_use_it(self):
        self.sockets(card0_HDMI_A_1="connected")
        cfg = se.normalise({"capture": "kms", "kms_device": "/dev/dri/card1"})
        self.assertIn("/dev/dri/card0", se.build_grab_command(cfg, None))
        self.assertIn("/dev/dri/card0", se.build_commands(cfg, False, None)[0])


if __name__ == "__main__":
    unittest.main()
