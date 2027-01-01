import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from flask import Flask

import remote_viewer as rv


def box(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I4s", len(body) + 8, kind) + body


def moof(ticks: int, sample_flags: int) -> bytes:
    """A fragment holding track 1 at `ticks`, whose first sample has these flags."""
    tfhd = box(b"tfhd", struct.pack(">II", 0x020000, 1))
    tfdt = box(b"tfdt", struct.pack(">IQ", 0x01000000, ticks))
    trun = box(b"trun", struct.pack(">III", 0x000004, 1, sample_flags))
    return box(b"moof", box(b"traf", tfhd + tfdt + trun))


class Fragments(unittest.TestCase):
    TRACKS = {1: (1000, True)}

    def test_keyframe_is_recognised(self):
        self.assertTrue(rv._Fragment(moof(0, 0x02000000), b"", self.TRACKS).key)
        self.assertFalse(rv._Fragment(moof(0, 0x01010000), b"", self.TRACKS).key)

    def test_clock_is_moved_for_a_late_viewer(self):
        frag = rv._Fragment(moof(7500, 0x02000000), b"data", self.TRACKS)
        self.assertEqual(frag.start(), 7.5)
        out = frag.shifted(7.0)
        self.assertTrue(out.endswith(b"data"))
        self.assertEqual(rv._Fragment(out[:-4], b"", self.TRACKS).start(), 0.5)


class Settings(unittest.TestCase):
    def setUp(self):
        self.path = Path(tempfile.mkdtemp()) / "remote_viewer.json"
        patch = mock.patch.object(rv, "_CONFIG", self.path)
        patch.start()
        self.addCleanup(patch.stop)
        app = Flask(__name__)
        app.register_blueprint(rv.viewer_bp)
        self.client = app.test_client()

    def post(self, **body):
        return self.client.post("/api/viewer/settings", json=body)

    def test_nothing_to_watch_until_a_feed_is_set(self):
        self.assertEqual(self.client.get("/api/viewer/settings").json["feed_url"], "")
        self.assertEqual(self.client.get("/api/viewer/live.mp4").status_code, 404)

    def test_only_network_addresses(self):
        for bad in ("/etc/passwd", "file:///etc/passwd", "concat:a|b", "-i x", "http://a b"):
            self.assertEqual(self.post(feed_url=bad).status_code, 400, bad)
        for good in ("http://10.0.0.5/live", "rtsp://cam/1", "udp://@239.0.0.1:1234", ""):
            self.assertEqual(self.post(feed_url=good).status_code, 200, good)

    def test_password_is_hidden_but_survives_a_save(self):
        url = "rtsp://me:secret@cam/1"
        self.assertNotIn("secret", self.post(feed_url=url).get_data(as_text=True))
        shown = self.client.get("/api/viewer/settings").json["feed_url"]
        self.assertEqual(shown, "rtsp://****@cam/1")
        self.post(feed_url=shown, name="Camera")
        saved = json.loads(self.path.read_text())
        self.assertEqual((saved["feed_url"], saved["name"]), (url, "Camera"))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)


class OwnTab(unittest.TestCase):
    def test_the_control_panel_opens_the_viewer_in_its_own_tab(self):
        from pathlib import Path
        page = (Path(__file__).resolve().parent.parent / "templates/schedule_editor.html").read_text()
        self.assertIn('<a href="/viewer" target="station-viewer"', page)


if __name__ == "__main__":
    unittest.main()
