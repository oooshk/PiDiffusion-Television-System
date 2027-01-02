"""The panels that count what is on the disk: one count at a time, whoever asks (2 January 2027)."""
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import auth

auth.PATH = Path(tempfile.mkdtemp()) / "auth.json"
import app as station                                     # noqa: E402

LOCAL = {"REMOTE_ADDR": "127.0.0.1"}
SIZES = "/api/storage/status"


class SlowPanels(unittest.TestCase):
    def setUp(self):
        for d in (station._swr_cache, station._swr_took):
            p = mock.patch.dict(d, clear=True)
            p.start()
            self.addCleanup(p.stop)
        self.made = []

    def view(self, secs=0.3):
        def count():
            self.made.append(station.request.headers.get("X-Channel"))
            time.sleep(secs)
            return station.jsonify({"n": len(self.made)})
        return count

    def ask(self, path, channel, got):
        got.append(station.app.test_client().get(path, environ_base=LOCAL, headers={"X-Channel": str(channel)}).get_json())

    def at_once(self, path, channels):
        got = []
        ts = [threading.Thread(target=self.ask, args=(path, c, got)) for c in channels]
        [t.start() for t in ts]
        [t.join(10) for t in ts]
        return got

    def test_a_page_opened_again_and_again_counts_once(self):
        with mock.patch.dict(station._swr_originals, {SIZES: self.view()}):
            self.assertEqual(self.at_once(SIZES, [1, 1, 3, 9, 9]), [{"n": 1}] * 5)
        self.assertEqual(len(self.made), 1, "it is the same disk whichever channel asks")

    def test_what_is_a_channels_own_stays_its_own(self):
        with mock.patch.dict(station._swr_originals, {"/api/subtitles": self.view()}):
            self.at_once("/api/subtitles", [1, 3, 3])
        self.assertEqual(sorted(self.made), ["1", "3"])

    def test_a_slow_one_is_not_done_again_every_half_minute(self):
        key = station._swr_key(SIZES, "", "1")
        with mock.patch.dict(station._swr_originals, {SIZES: self.view(0)}), mock.patch.object(station, "_swr_refresh_bg") as again:
            self.ask(SIZES, 1, [])
            old = station._swr_cache[key]
            for took, age, want in ((60, 300, 0), (60, 700, 1), (0.1, 40, 1)):
                again.reset_mock()
                station._swr_took[key] = took
                station._swr_cache[key] = (time.time() - age, *old[1:])
                self.ask(SIZES, 1, [])
                self.assertEqual(again.call_count, want, (took, age))


if __name__ == "__main__":
    unittest.main()
