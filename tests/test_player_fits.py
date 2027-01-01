"""An older mpv refuses settings it does not know, and stops (1 January 2027)."""
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import direct_playout as dp
import player_fits as pf

ARGS = ["mpv", "--no-osc", "--sub-border-style=outline-and-shadow", "--sub-outline-color=#FF000000", "--sub-outline-size=1.65", "--profile=fast", "--vo=gpu"]

# Stops at the first thing it does not know, as mpv does.
OLD = """#!/usr/bin/env python3
import socket, sys, time
for a in sys.argv[1:]:
    n = a[2:].split("=")[0]
    if n in ("sub-border-style", "sub-outline-color", "sub-outline-size", "video-sync") or a == "--profile=fast":
        print(f"Error parsing option {n} (option not found)\\nSetting commandline option --{n}={a.partition('=')[2]} failed."); sys.exit(1)
if %r:
    print("No screen"); sys.exit(1)
s = socket.socket(socket.AF_UNIX)
s.bind([a for a in sys.argv if a.startswith("--input-ipc-server=")][0].split("=", 1)[1]); s.listen(); s.accept(); time.sleep(5)
"""


class Fits(unittest.TestCase):
    def test_a_player_that_takes_everything_gets_everything(self):
        self.assertEqual(pf.fitted(ARGS, []), ARGS)

    def test_the_older_way_of_saying_it(self):
        no = ["--sub-border-style=outline-and-shadow", "--sub-outline-color=#FF000000", "--profile=fast"]
        self.assertEqual(pf.fitted(ARGS, no)[:5], ["mpv", "--no-osc", "--sub-border-color=#FF000000", "--sub-outline-size=1.65", "--scale=bilinear"])
        self.assertNotIn("--scale=bilinear", pf.fitted(ARGS, no + ["--scale=bilinear"]))
        self.assertEqual(pf.name_for("sub-outline-color", no), "sub-border-color")
        self.assertEqual(pf.name_for("sub-outline-color", []), "sub-outline-color")

    def test_which_one_it_was(self):
        said = "Error parsing option sub-border-style (option not found)\nSetting commandline option --sub-border-style=outline-and-shadow failed."
        self.assertEqual(pf.refused(said, ARGS, []), ARGS[2])
        self.assertEqual(pf.refused(said, ARGS, [ARGS[2]]), "", "the same one twice would go round for ever")
        self.assertEqual(pf.refused("Setting commandline option --osc=no failed.", ARGS, []), "--no-osc")
        self.assertEqual(pf.refused("Could not open the screen", ARGS, []), "")


class Starting(unittest.TestCase):
    def player(self, fails=False):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        exe = Path(d.name) / "mpv"
        exe.write_text(OLD % fails)
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
        p = mock.patch.dict(os.environ, {"PATH": f"{d.name}:{os.environ['PATH']}"})
        p.start()
        self.addCleanup(p.stop)
        m = dp.MpvIPC(str(Path(d.name) / "s"))
        self.addCleanup(lambda: m.proc and m.proc.poll() is None and m.proc.kill())
        return m

    def test_an_old_player_starts(self):
        m = self.player()
        m.start()
        self.assertIsNone(m.proc.poll())
        self.assertIn("--sub-border-style", " ".join(m._refused))

    def test_one_that_will_not_start_says_why(self):
        with self.assertRaisesRegex(RuntimeError, "No screen"):
            self.player(fails=True).start()


if __name__ == "__main__":
    unittest.main()
