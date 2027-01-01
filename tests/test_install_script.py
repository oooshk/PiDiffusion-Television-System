"""install.sh, as far as it can be tried without installing anything (1 January 2027)."""
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "install.sh"
TEXT = SCRIPT.read_text(encoding="utf-8")


def run(*args, **env):
    return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
                          env={**os.environ, **env}, start_new_session=True)


@unittest.skipIf(os.getuid() == 0, "it is not for root")
class InstallScript(unittest.TestCase):
    def test_it_is_a_sound_script_and_says_how_to_use_it(self):
        self.assertEqual(subprocess.run(["bash", "-n", str(SCRIPT)]).returncode, 0)
        told = run("--help").stdout
        for option in ("--check", "--yes", "--without", "--port", "--container", "--media"):
            self.assertIn(option, told)
        self.assertNotIn("set -uo", told)

    def test_what_it_does_not_understand_stops_it(self):
        for args in (["--everything"], ["--without", "player"], ["--port", "eighty"], ["--port", "99999"], ["--media", "/no/such/folder"]):
            r = run(*args)
            self.assertEqual((r.returncode, "Stopped" in r.stderr), (1, True), args)

    @unittest.skipUnless(subprocess.run("command -v apt-get", shell=True, capture_output=True).returncode == 0, "needs Debian")
    def test_with_nobody_to_ask_it_changes_nothing(self):
        r = run("--here", "--port", "8123")
        self.assertIn("here", r.stdout)
        self.assertTrue(r.returncode == 1 or "nothing to do" in r.stdout, r.stdout + r.stderr)

    def test_every_file_it_fetches_has_a_fingerprint_and_a_fixed_address(self):
        rows = re.findall(r"^(?:VOICES=\"|MODEL=\")?((?:tts_models|models)/[^|\n]+)\|(\d*)\|(\w+)\|([^\"\n]+)", TEXT, re.M)
        self.assertEqual(len(rows), 7)
        for name, _, sha, url in rows:
            self.assertRegex(sha, r"^[0-9a-f]{64}$", name)
            self.assertTrue(url.startswith(("https://", "$KOKORO", "$HF")) and "/main/" not in url, name)

    def test_what_it_looks_for_is_what_the_station_needs(self):
        need = set(re.findall(r"^([A-Za-z0-9_-]+)", (ROOT / "requirements.txt").read_text(), re.M))
        listed = {"flask": "Flask", "PIL": "Pillow", "yt_dlp": "yt-dlp", "piper": "piper-tts", "kokoro_onnx": "kokoro-onnx", "markdown": "Markdown"}
        for module in re.search(r"-c 'import ([^']+)'", TEXT)[1].split(", "):
            self.assertIn(listed.get(module, module), need)
        for unit in ("tvstation.service", "tvstream.service"):
            s = (ROOT / unit).read_text()
            self.assertTrue(re.search("^User=", s, re.M) and re.search("^WorkingDirectory=/home/pi/retro-tv-station$", s, re.M), "what the script changes")

    def test_the_helpers_are_for_whoever_runs_the_station(self):
        for f in ("system-actions-setup.sh", "system-actions-setup-nas-generic.sh", "video-output-setup.sh"):
            s = (ROOT / "docs" / f).read_text()
            self.assertIn("STATION_USER", s)
            self.assertNotRegex(s, r"(?m)^pi ALL", f)

    @unittest.skipUnless(shutil.which("apt-get") and shutil.which("dpkg"), "needs Debian")
    def test_the_container_is_given_only_what_was_chosen(self):
        """With something standing in for Docker."""
        with tempfile.TemporaryDirectory() as d:
            d = Path(d).resolve()
            for f in ("station", "bin", "films", "more films"):
                (d / f).mkdir()
            shutil.copy(SCRIPT, d / "station")
            (d / "station/app.py").touch()
            for name, does in (("docker", f'printf "%s\\n" "$(printf "[%s]" "$@")" >> {d}/asked'), ("curl", "exit 0"), ("ss", "exit 0")):
                (d / "bin" / name).write_text(f"#!/bin/bash\n{does}\n")
                (d / "bin" / name).chmod(0o755)
            go = lambda *a: subprocess.run(["bash", str(d / "station/install.sh"), *a], capture_output=True, text=True, timeout=60,  # noqa: E731
                                           stdin=subprocess.DEVNULL, env={**os.environ, "PATH": f"{d}/bin:{os.environ['PATH']}"}, start_new_session=True)
            r = go("--container", "--yes", "--port", "8123", "--media", str(d / "films"), "--media", str(d / "more films"))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            asked = (d / "asked").read_text().splitlines()
            ran = next(a for a in asked if a.startswith("[run][-d]"))
            for part in (f"[-v][{d}/station:/station]", f"[-v][{d}/films:{d}/films]", f"[-v][{d}/more films:{d}/more films]", "[-p][8123:8080]", f"[--user][{os.getuid()}:{os.getgid()}]"):
                self.assertIn(part, ran)
            self.assertNotIn("privileged", ran)
            self.assertEqual(set(re.findall(r"\[-v\]\[([^:]+)", ran)) - {"/etc/localtime"}, {f"{d}/station", f"{d}/films", f"{d}/more films"})
            self.assertTrue(any(a.startswith("[build]") for a in asked) and any("[--fetch]" in a for a in asked))
            (d / "asked").unlink()
            self.assertEqual(go("--yes").returncode, 0)             # again: as it was told the first time
            self.assertIn(ran, (d / "asked").read_text().splitlines())


if __name__ == "__main__":
    unittest.main()
