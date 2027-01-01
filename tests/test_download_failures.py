"""A YouTube download that fails part-way is reported as failed, retried once,
and its leftovers are listed (live 2026-12-14: a 403 read as "done, 0 files"
and the staged list stayed empty with no reason given)."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import download_queue
import youtube_download as yd


class FakeYDL:
    """Stands in for yt_dlp.YoutubeDL: each pass runs the next scripted step."""
    def __init__(self, log, step):
        self.log, self.step = log, step

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class RetryTests(unittest.TestCase):
    def run_passes(self, steps, wanted=1):
        made = {"n": 0}
        files = {"n": 0}

        def make(log):
            i = made["n"]
            made["n"] += 1
            return FakeYDL(log, steps[i])

        def run(ydl):
            ok, err = ydl.step
            if err:
                ydl.log.error("ERROR: " + err)
            files["n"] += ok
            return {"title": "T"}

        info, errors = yd._run_with_retry(make, run, lambda: wanted, lambda: files["n"])
        return made["n"], errors, files["n"]

    def test_clean_download_runs_once(self):
        self.assertEqual(self.run_passes([(1, None)]), (1, [], 1))

    def test_403_is_retried_and_the_retry_succeeds(self):
        passes, errors, got = self.run_passes([(0, "HTTP Error 403: Forbidden"), (1, None)])
        self.assertEqual((passes, errors, got), (2, [], 1))

    def test_still_failing_after_the_retry_keeps_the_reason(self):
        passes, errors, got = self.run_passes([(0, "HTTP Error 403: Forbidden")] * 2)
        self.assertEqual((passes, got), (2, 0))
        self.assertEqual(errors, ["HTTP Error 403: Forbidden"])

    def test_no_retry_without_an_error(self):
        # Nothing new but no error either (already downloaded): one pass.
        self.assertEqual(self.run_passes([(0, None)])[0], 1)


class QueueStatusTests(unittest.TestCase):
    def run_job(self, summary):
        with download_queue._lock:
            download_queue._jobs.clear()
        with mock.patch.object(download_queue, "_ensure_worker_locked"):
            job = download_queue.enqueue("url", url="https://youtu.be/x")
        with mock.patch("youtube_download.download_url", return_value=summary), \
                mock.patch("os.nice"):
            download_queue._run_worker()
        return next(j for j in download_queue.list_jobs() if j["id"] == job["id"])

    def test_nothing_downloaded_with_an_error_is_a_failure(self):
        j = self.run_job({"downloaded": 0, "requested": 1, "errors": ["HTTP Error 403: Forbidden"],
                          "staged": True, "dest": "/s", "new_files": []})
        self.assertEqual(j["status"], "error")
        self.assertIn("403", j["error"])

    def test_a_download_is_still_done(self):
        j = self.run_job({"downloaded": 1, "requested": 1, "errors": [],
                          "staged": True, "dest": "/s", "new_files": ["a.mp4"]})
        self.assertEqual((j["status"], j["error"]), ("done", None))

    def test_partial_playlist_is_done_with_its_errors(self):
        j = self.run_job({"downloaded": 2, "requested": 3, "errors": ["Video unavailable"],
                          "staged": True, "dest": "/s", "new_files": ["a.mp4", "b.mp4"]})
        self.assertEqual(j["status"], "done")
        self.assertEqual(j["summary"]["errors"], ["Video unavailable"])


class IncompleteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.p = mock.patch.object(yd, "STAGING_DIR", self.dir)
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def touch(self, name, age):
        f = self.dir / name
        f.write_bytes(b"x" * 10)
        t = time.time() - age
        os.utime(f, (t, t))

    def test_old_parts_are_listed_and_cleared_fresh_ones_and_media_kept(self):
        self.touch("Old [a].mp4.part", 3600)
        self.touch("Writing now [b].f299.mp4.part", 5)
        self.touch("Done [c].mp4", 3600)
        self.assertEqual([i["filename"] for i in yd.list_incomplete()], ["Old [a].mp4.part"])
        self.assertEqual([i["filename"] for i in yd.list_staged()], ["Done [c].mp4"])
        r = yd.clear_incomplete()
        self.assertEqual(r["deleted"], ["Old [a].mp4.part"])
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()),
                         ["Done [c].mp4", "Writing now [b].f299.mp4.part"])


if __name__ == "__main__":
    unittest.main()
