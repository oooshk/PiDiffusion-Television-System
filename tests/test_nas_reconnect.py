"""The NAS is reconnected by the script for the share in use, not a retired one."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import system_paths


class Wrappers(unittest.TestCase):
    def ask(self, states):
        with tempfile.TemporaryDirectory() as d:
            for n, unit in (("", r"mnt-nas\x2dfilms"), ("2", r"mnt-nas\x2dstation")):
                (Path(d) / f"reconnect-nas{n}.sh").write_text(
                    f"systemctl reset-failed '{unit}.automount' '{unit}.mount'\nsystemctl restart '{unit}.automount'\n")
            (Path(d) / "reconnect-nas3.sh").write_text("echo nothing to do with systemd\n")

            def run(cmd, **_kw):
                load, active = states.get(cmd[-1], ("not-found", "inactive"))
                return SimpleNamespace(stdout=f"LoadState={load}\nActiveState={active}\n", returncode=0)
            with mock.patch.object(system_paths.subprocess, "run", run):
                return [(Path(s).name, st) for s, st in system_paths.nas_reconnect_wrappers(d + "/reconnect-nas*.sh")]

    def test_the_retired_share_is_left_out(self):
        self.assertEqual(self.ask({r"mnt-nas\x2dstation.automount": ("loaded", "active")}), [("reconnect-nas2.sh", "active")])

    def test_a_share_that_dropped_says_so(self):
        self.assertEqual(self.ask({r"mnt-nas\x2dstation.automount": ("loaded", "failed")}), [("reconnect-nas2.sh", "failed")])


if __name__ == "__main__":
    unittest.main()
