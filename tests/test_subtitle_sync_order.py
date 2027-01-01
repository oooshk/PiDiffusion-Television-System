import tempfile
import unittest
from pathlib import Path
from unittest import mock

import subtitle_sync


class ManualJumpsTheQueue(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.vids = []
        for n in "abcdef":
            v = self.d / f"{n}.mp4"
            v.write_bytes(b"x")
            (self.d / f"{n}.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nhi\n")
            self.vids.append(str(v))
        for p in (mock.patch.object(subtitle_sync, "available", lambda: True),
                  mock.patch("subtitle_fetch.local_sidecar", lambda v: Path(v).with_suffix(".srt")),
                  mock.patch.object(subtitle_sync, "_worker", mock.Mock(is_alive=lambda: True))):
            p.start()
            self.addCleanup(p.stop)
        subtitle_sync._jobs.clear()
        subtitle_sync._queue.clear()
        self.addCleanup(subtitle_sync._queue.clear)
        self.addCleanup(subtitle_sync._jobs.clear)

    def names(self):
        return [Path(v).stem for v in subtitle_sync._queue]

    def test_manual_goes_before_automatic_but_after_earlier_manual(self):
        a, b, c, d, e, f = self.vids
        for v in (a, b, c):
            subtitle_sync.start(v, "s", str(self.d))
        subtitle_sync.start(d, "s", str(self.d), manual=True)
        subtitle_sync.start(e, "s", str(self.d), manual=True)
        self.assertEqual(self.names(), ["d", "e", "a", "b", "c"])

    def test_pressing_an_automatically_queued_one_moves_it_up(self):
        a, b, c, *_ = self.vids
        for v in (a, b, c):
            subtitle_sync.start(v, "s", str(self.d))
        r = subtitle_sync.start(c, "s", str(self.d), manual=True)
        self.assertEqual(r["status"], "already")
        self.assertEqual(self.names(), ["c", "a", "b"])


if __name__ == "__main__":
    unittest.main()
