"""Settings backups include every channel's own folder (config/channels/…),
schedule history and the VCR library, and restore puts them back — still
refusing anything that isn't a settings file."""
import io
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import settings_backup as sb


class SubfolderBackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        c = self.root / "config"
        (c / "channels/channel-4/teletext_pages").mkdir(parents=True)
        (c / "history/main").mkdir(parents=True)
        for rel in ("schedule.json", "channels/channel-4/schedule.json",
                    "channels/channel-4/special_days.json", "channels/channel-4/teletext_pages/100.json",
                    "history/main/2026-12-14.json"):
            (c / rel).write_text('{"x": 1}')
        (c / "channels/channel-4/schedule.json.bak-20261209").write_text("{}")
        (c / "seasons.example.json").write_text("{}")
        self.patches = [mock.patch.object(sb, "ROOT", self.root),
                        mock.patch.object(sb, "BACKUP_DIR", self.root / "backups")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def test_backup_takes_subfolders_and_leaves_rollbacks_and_templates(self):
        arc = sb.create()
        with tarfile.open(arc) as tf:
            names = sorted(tf.getnames())
        self.assertEqual(names, ["config/channels/channel-4/schedule.json",
                                 "config/channels/channel-4/special_days.json",
                                 "config/channels/channel-4/teletext_pages/100.json",
                                 "config/history/main/2026-12-14.json",
                                 "config/schedule.json"])

    def test_restore_puts_subfolders_back(self):
        arc = sb.create()
        (self.root / "config/channels/channel-4/special_days.json").write_text('{"changed": 1}')
        res = sb.restore(arc)
        self.assertIn("config/channels/channel-4/special_days.json", res["restored"])
        self.assertEqual((self.root / "config/channels/channel-4/special_days.json").read_text(), '{"x": 1}')

    def _archive_with(self, name):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tf:
            data = b"{}"
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        p = self.root / "bad.tar.gz"
        p.write_bytes(buf.getvalue())
        return p

    def test_restore_still_refuses_non_settings(self):
        for bad in ("config/channels/../../evil.json", "config/x.sh", "config/.hidden/x.json",
                    "config/schedule.json.bak-1", "other/x.json", "config/a.example.json"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sb.restore(self._archive_with(bad), safety_copy=False)


if __name__ == "__main__":
    unittest.main()


class LoginNeverTravels(unittest.TestCase):
    def test_auth_json_is_not_backed_up_or_restored(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "config").mkdir()
            (root / "config/schedule.json").write_text("{}")
            (root / "config/auth.json").write_text('{"password_hash": "x"}')
            with mock.patch.object(sb, "ROOT", root), mock.patch.object(sb, "BACKUP_DIR", root / "b"):
                with tarfile.open(sb.create()) as tf:
                    self.assertNotIn("config/auth.json", tf.getnames())
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                for name, data in (("config/schedule.json", b"{}"), ("config/auth.json", b"{}")):
                    ti = tarfile.TarInfo(name); ti.size = len(data); tf.addfile(ti, io.BytesIO(data))
            buf.seek(0)
            with tarfile.open(fileobj=buf) as tf:
                names = [m.name for m in sb._checked_members(tf)]
            self.assertEqual(names, ["config/schedule.json"])
