"""Trims and splits: done in the background, and the original goes only when what
replaces it is whole."""
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import media_editor as me


class Editing(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.src = Path(d.name) / "Show.mp4"
        self.src.write_bytes(b"original")
        self.lengths = {}
        self.made = 1.0             # how much of what was asked for comes out

        def cut(src, start, end, dest, on_secs=lambda s: None):
            on_secs((end or 100.0) - start)
            dest.write_bytes(b"cut")
            self.lengths[str(dest)] = ((end or 100.0) - start) * self.made
            return True
        for name, fake in (("_cut", cut), ("probe_duration", lambda p: self.lengths.get(str(p), 100.0))):
            p = mock.patch.object(me, name, fake)
            p.start()
            self.addCleanup(p.stop)
        me._jobs.clear()

    def finish(self):
        for _ in range(200):
            if all(j["ended"] for j in me.jobs()):
                return me.jobs()
            time.sleep(0.01)
        self.fail("it did not finish")

    def test_replacing_keeps_the_name(self):
        r = me.trim(str(self.src), 10, None, replace_original=True)
        self.assertEqual((r["replaced"], self.src.read_bytes()), (True, b"cut"))
        self.assertEqual([p.name for p in self.src.parent.iterdir()], ["Show.mp4"])

    def test_a_short_result_never_costs_the_original(self):
        self.made = 0.5
        r = me.trim(str(self.src), 10, 90, replace_original=True)
        self.assertEqual((r["replaced"], self.src.read_bytes()), (False, b"original"))
        r = me.split(str(self.src), [50], delete_original=True)
        self.assertTrue(r["warning"] and self.src.exists())

    def test_a_trim_that_trims_nothing_is_refused(self):
        for start, end in ((0, None), (0, 100)):
            self.assertIn("whole file", me.trim(str(self.src), start, end)["error"])

    def test_the_page_does_not_wait(self):
        go = threading.Event()
        real = me.trim
        with mock.patch.object(me, "trim", lambda *a, **k: go.wait(5) and real(*a, **k)):
            told = []
            job = me.start("trim", str(self.src), told.append, start=10, end=None, replace_original=True)
            self.assertIn(job["state"], ("waiting", "running"))
            with self.assertRaises(ValueError):
                me.start("split", str(self.src), times=[5])
            go.set()
            done = self.finish()[0]
        self.assertEqual((done["state"], done["percent"], told[0]["replaced"]), ("done", 100, True))
        self.assertNotIn("_options", done)

    def test_a_failure_is_told_and_the_next_still_runs(self):
        other = self.src.with_name("Other.mp4")
        other.write_bytes(b"x")
        with mock.patch.object(me, "split", side_effect=OSError("share gone")):
            me.start("split", str(self.src), times=[5])
            me.start("trim", str(other), start=5, end=None)
            a, b = self.finish()
        self.assertEqual((a["state"], b["state"]), ("failed", "done"))
        self.assertIn("share gone", a["result"]["error"])
        self.assertTrue(self.src.exists())


if __name__ == "__main__":
    unittest.main()
