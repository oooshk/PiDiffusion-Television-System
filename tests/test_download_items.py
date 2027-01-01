"""A multi-video download goes one video at a time; each shows in the queue
with its own status, and one can be cancelled while the rest carry on."""
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yt_dlp

import download_queue
import youtube_download as yd


def fake_ydl_factory(target, behaviour, events):
    """yt_dlp.YoutubeDL stand-in. behaviour[url] is 'ok', 'fail' or 'slow'
    ('slow' reports progress twice, so a skip can land mid-download)."""
    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def download(self, urls):
            (url,) = urls
            vid = url[-3:]
            hooks = self.opts["progress_hooks"]
            info = {"title": f"Title {vid}"}
            for _ in range(2 if behaviour[url] == "slow" else 1):
                events.append(("progress", vid))
                for h in hooks:
                    h({"status": "downloading", "info_dict": info, "_percent_str": "50%"})
            if behaviour[url] == "fail":
                self.opts["logger"].error("ERROR: HTTP Error 403: Forbidden")
                return 1
            (Path(target) / f"Title {vid} [{vid}].mp4").write_bytes(b"x")
            for h in hooks:
                h({"status": "finished", "info_dict": info})
            return 0
    return FakeYDL


class DownloadUrlsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.events = []

    def tearDown(self):
        self.tmp.cleanup()

    def run_urls(self, behaviour, should_skip=None):
        seen = []
        with mock.patch.object(yt_dlp, "YoutubeDL",
                               fake_ydl_factory(self.tmp.name, behaviour, self.events)):
            summary = yd.download_urls(list(behaviour), dest_dir=self.tmp.name,
                                       on_item=lambda i, st, **k: seen.append((i, st)),
                                       should_skip=should_skip)
        return summary, seen

    def test_each_video_reports_its_own_outcome(self):
        summary, seen = self.run_urls({"u/aaa": "ok", "u/bbb": "fail", "u/ccc": "ok"})
        finals = {i: st for i, st in seen if st != "downloading"}
        self.assertEqual(finals, {0: "done", 1: "failed", 2: "done"})
        self.assertEqual(summary["downloaded"], 2)
        self.assertEqual(len(summary["errors"]), 1)

    def test_skip_one_waiting_and_one_mid_download(self):
        skip = set()

        def should_skip(i):
            # Video 1 is skipped once it has started; video 2 before it starts.
            if ("progress", "bbb") in self.events:
                skip.update({1, 2})
            return i in skip
        summary, seen = self.run_urls({"u/aaa": "ok", "u/bbb": "slow", "u/ccc": "ok", "u/ddd": "ok"},
                                      should_skip)
        finals = {i: st for i, st in seen if st != "downloading"}
        self.assertEqual(finals, {0: "done", 1: "skipped", 2: "skipped", 3: "done"})
        self.assertEqual(summary["skipped"], 2)
        self.assertNotIn(("progress", "ccc"), self.events)
        self.assertEqual(summary["downloaded"], 2)


class QueueItemTests(unittest.TestCase):
    def setUp(self):
        with download_queue._lock:
            download_queue._jobs.clear()
        with mock.patch.object(download_queue, "_ensure_worker_locked"):
            self.job = download_queue.enqueue("urls", urls=["u/1", "u/2", "u/3"], titles=["One", "", "Three"])

    def test_items_listed_with_titles(self):
        items = self.job["items"]
        self.assertEqual([i["title"] for i in items], ["One", None, "Three"])
        self.assertEqual({i["status"] for i in items}, {"waiting"})
        self.assertNotIn("cancel", self.job)

    def test_skip_before_start_and_all_skipped_cancels_the_job(self):
        download_queue.skip_item(self.job["id"], 1)
        j = download_queue.list_jobs()[0]
        self.assertEqual(j["items"][1]["status"], "skipped")
        self.assertEqual(j["status"], "queued")
        download_queue.skip_item(self.job["id"], 0)
        download_queue.skip_item(self.job["id"], 2)
        self.assertEqual(download_queue.list_jobs()[0]["status"], "cancelled")
        with self.assertRaises(ValueError):
            download_queue.skip_item(self.job["id"], 0)

    def test_worker_passes_skips_and_settles_items(self):
        download_queue.skip_item(self.job["id"], 1)

        def fake(urls, progress=None, dest_dir=None, should_cancel=None, on_item=None, should_skip=None):
            on_item(0, "done", title="One!", files=["a.mp4"])
            assert should_skip(1)
            on_item(1, "skipped")
            on_item(2, "downloading")
            # job ends with item 2 never reported again (e.g. cancelled)
            return {"downloaded": 1, "requested": 3, "errors": [], "staged": True,
                    "dest": "/s", "new_files": ["a.mp4"], "skipped": 1}
        with mock.patch("youtube_download.download_urls", side_effect=fake), mock.patch("os.nice"):
            download_queue._run_worker()
        j = download_queue.list_jobs()[0]
        self.assertEqual([i["status"] for i in j["items"]], ["done", "skipped", "cancelled"])
        self.assertEqual(j["items"][0]["title"], "One!")
        self.assertEqual(j["status"], "done")


if __name__ == "__main__":
    unittest.main()
