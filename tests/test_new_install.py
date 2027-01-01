"""What somebody meets who has just put the station on a new machine (1 January 2027)."""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

import app as station  # noqa: E402
from playout import testcard  # noqa: E402


class NewInstall(unittest.TestCase):
    def test_there_is_a_font_without_finding_one(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "fonts").mkdir()
            free = (ROOT / "fonts/ShareTechMono-Regular.ttf").read_bytes()
            (Path(d) / "fonts/ShareTechMono-Regular.ttf").write_bytes(free)
            was = os.getcwd()
            os.chdir(d)
            try:
                with mock.patch.object(station, "CONFIG_DIR", Path("config")):
                    station._bootstrap_configs()
                    self.assertEqual(Path("fonts/Courier-Bold.ttf").read_bytes(), free)
                    Path("fonts/Courier-Bold.ttf").write_bytes(b"their own")
                    station._bootstrap_configs()
                    self.assertEqual(Path("fonts/Courier-Bold.ttf").read_bytes(), b"their own")
            finally:
                os.chdir(was)

    @unittest.skipUnless(shutil.which("ffmpeg"), "needs ffmpeg")
    def test_any_name_can_have_a_test_card(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(testcard, "_RAW_PATH", Path(d) / "card.mp4"), mock.patch.object(testcard, "_DURATION_SECONDS", 1):
            for name in ("Kid's TV: 50% more", "Back\\slash, & [brackets]"):
                made = testcard._generate_raw(name)
                self.assertTrue(made and made.stat().st_size, name)

    def test_the_tools_start_from_any_folder(self):
        for tool in ("tag_report.py", "series_order.py", "advert_compliance.py", "audit_schedule.py"):
            r = subprocess.run([sys.executable, str(ROOT / "scripts" / tool), "--help"], capture_output=True, text=True, cwd="/", timeout=60)
            self.assertNotIn("ModuleNotFoundError", r.stderr, tool)


if __name__ == "__main__":
    unittest.main()
