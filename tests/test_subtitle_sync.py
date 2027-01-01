"""Subtitle auto-sync: works from a kept original, writes the exact-stem
sidecar, clears a saved delay, and Restore undoes all of it."""
import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import subtitle_sync

FAKE = """#!/bin/sh
# stand-in for ffsubsync: VIDEO -i IN -o OUT ...
in=""; out=""
while [ $# -gt 0 ]; do
  case "$1" in -i) in="$2"; shift;; -o) out="$2"; shift;; esac; shift
done
sed 's/00:01:00/00:01:12/' "$in" > "$out"
echo "offset seconds: 12.000" 1>&2
echo "framerate scale factor: 1.001" 1>&2
echo 'match: {"score": 900.0, "offset": 12.0, "sure": 9.1, "rival": 2.1, "stay": 2.7}' 1>&2
"""


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        (self.d / "film").mkdir()
        self.video = str(self.d / "film" / "Film.avi")
        Path(self.video).write_bytes(b"x")
        self.srt = self.d / "film" / "English.srt"
        self.srt.write_text("1\n00:01:00,000 --> 00:01:02,000\nHello\n")
        fake = self.d / "ffsubsync"
        fake.write_text(FAKE)
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        self.meta = {"subtitle_delay": 4.5}
        store = mock.Mock()
        store.load.side_effect = lambda *a: dict(self.meta)
        store.update.side_effect = lambda s, r, p, u: self.meta.update(u)
        for p in (mock.patch.object(subtitle_sync, "BACKUP_DIR", self.d / "bak"),
                  mock.patch.object(subtitle_sync, "_FFSUBSYNC", fake),
                  mock.patch.object(subtitle_sync, "_MATCHER", [str(fake)]),
                  mock.patch.object(subtitle_sync, "_background_media_busy", lambda: None),
                  mock.patch.object(subtitle_sync, "quiet_check", None),
                  mock.patch.object(subtitle_sync, "on_changed", None),
                  mock.patch("metadata_store.MetadataStore", return_value=store)):
            p.start()
            self.addCleanup(p.stop)
        subtitle_sync._jobs.clear()

    def _sync(self):
        self.assertEqual(subtitle_sync.start(self.video, "films", str(self.d))["status"], "queued")
        for _ in range(100):
            job = subtitle_sync.status(self.video)["job"] or {}
            if job.get("state") in ("done", "failed"):
                return job
            time.sleep(0.05)
        self.fail("sync did not finish")

    def test_sync_writes_exact_sidecar_and_clears_delay(self):
        job = self._sync()
        self.assertEqual(job["state"], "done", job.get("message"))
        synced = Path(self.video).with_suffix(".srt")
        self.assertIn("00:01:12", synced.read_text())
        self.assertIn("00:01:00", self.srt.read_text())         # original untouched
        self.assertIsNone(self.meta["subtitle_delay"])
        st = subtitle_sync.status(self.video)
        self.assertTrue(st["has_original"])
        self.assertEqual(st["last"]["offset"], 12.0)

    def test_second_sync_works_from_the_original(self):
        self._sync()
        self._sync()
        # Not 00:01:24: the second run started from the kept original.
        self.assertIn("00:01:12", Path(self.video).with_suffix(".srt").read_text())

    def test_restore_puts_everything_back(self):
        self._sync()
        r = subtitle_sync.restore(self.video, "films", str(self.d))
        self.assertEqual(r["status"], "restored")
        self.assertFalse(Path(self.video).with_suffix(".srt").exists())
        self.assertIn("00:01:00", self.srt.read_text())
        self.assertEqual(self.meta["subtitle_delay"], 4.5)
        self.assertFalse(subtitle_sync.status(self.video)["has_original"])
        self.assertTrue(subtitle_sync._settled(self.video), "the operator's choice is not synced away again")
        self.assertEqual(self._sync()["state"], "done", "but the button still works")

    def _with_answer(self, offset, score):
        subtitle_sync._FFSUBSYNC.write_text(FAKE.replace("12.000", offset).replace(
            'echo "framerate', f'echo "score: {score}" 1>&2\necho "framerate'))
        return self._sync()

    def test_an_answer_at_the_limit_or_worth_nothing_is_not_used(self):
        for offset, score in (("120.000", "900.0"), ("-119.990", "900.0"), ("4.000", "-262.000")):
            subtitle_sync._jobs.clear()
            self.assertEqual(self._with_answer(offset, score)["state"], "failed", (offset, score))
            self.assertFalse(Path(self.video).with_suffix(".srt").exists())
            self.assertTrue(subtitle_sync._settled(self.video))
        subtitle_sync._jobs.clear()
        self.assertEqual(self._with_answer("-61.880", "900.0")["state"], "done")

    def test_a_place_that_does_not_stand_out_is_not_used(self):
        # Patrik, Age 1.5 on 2026-12-29: right to begin with, moved 98 seconds.
        for match in ('"sure": 4.57, "rival": 3.12, "stay": 3.12', '"sure": 7.0, "rival": 6.1, "stay": 6.1', '"score": 1'):
            subtitle_sync._jobs.clear()
            subtitle_sync._FFSUBSYNC.write_text(FAKE.replace('"sure": 9.1, "rival": 2.1, "stay": 2.7', match))
            job = self._sync()
            self.assertEqual(job["state"], "failed", match)
            self.assertIn("left as it was", job["message"])
            self.assertFalse(Path(self.video).with_suffix(".srt").exists())
            self.assertTrue(subtitle_sync._settled(self.video))

    def test_restore_outlives_a_sync_that_never_finished(self):
        self._sync()
        subtitle_sync.restore(self.video, "films", str(self.d))
        subtitle_sync._jobs.clear()
        with mock.patch.object(subtitle_sync, "_wait_for_quiet", side_effect=RuntimeError("restarted here")):
            self._sync()
        subtitle_sync._jobs.clear()
        self.assertTrue(subtitle_sync._settled(self.video))
        with mock.patch.object(subtitle_sync, "start") as start:
            subtitle_sync.wanted(self.video)
            time.sleep(0.1)
        start.assert_not_called()

    def test_no_subtitle_is_refused_up_front(self):
        self.srt.unlink()
        self.assertIn("error", subtitle_sync.start(self.video, "films", str(self.d)))


class UpcomingTests(unittest.TestCase):
    def test_only_unsynced_programmes_with_a_subtitle(self):
        import json
        from datetime import date
        d = Path(tempfile.mkdtemp())
        a, b, c = (d / "A.mkv", d / "B.mkv", d / "C.mkv")
        for v in (a, b, c):
            (d / v.stem).mkdir()
        a, b, c = (d / "A" / "A.mkv", d / "B" / "B.mkv", d / "C" / "C.mkv")
        for v in (a, b, c):
            v.write_bytes(b"x")
        a.with_suffix(".srt").write_text("1")
        b.with_suffix(".srt").write_text("1")          # B: already synced
        sched = {"monday": [{"type": "film", "media": str(a)},
                            {"type": "film", "media": str(b)},
                            {"type": "film", "media": str(c)},       # C: no subtitle
                            {"type": "advert", "media": str(a)}]}
        (d / "schedule.json").write_text(json.dumps(sched))
        bak = d / "bak"
        bak.mkdir()
        with mock.patch.object(subtitle_sync, "BACKUP_DIR", bak), \
                mock.patch("channels.list_channels", return_value=[{"number": 3}]), \
                mock.patch("channels.config_path", return_value=d / "schedule.json"):
            subtitle_sync._index_path(str(b)).write_text('{"last": {"offset": 1.0}}')
            got = subtitle_sync.upcoming_unsynced(1, today=date(2026, 12, 14))   # a Monday
        self.assertEqual(got, [str(a)])

    def test_a_one_off_day_stands_in_for_its_weekday(self):
        import json
        from datetime import date
        d = Path(tempfile.mkdtemp())
        for n in "ABC":
            (d / n).mkdir()
            (d / n / f"{n}.mkv").write_bytes(b"x")
            (d / n / f"{n}.srt").write_text("1")
        path = {n: str(d / n / f"{n}.mkv") for n in "ABC"}
        (d / "schedule.json").write_text(json.dumps({
            "thursday": [{"type": "film", "media": path["A"]}], "friday": [{"type": "film", "media": path["C"]}]}))
        (d / "dated_schedules.json").write_text(json.dumps({"dates": {"2026-12-24": {
            "label": "Christmas Eve", "programs": [{"type": "film", "media": path["B"]}]}}}))
        (d / "bak").mkdir()
        with mock.patch.object(subtitle_sync, "BACKUP_DIR", d / "bak"), \
                mock.patch("channels.list_channels", return_value=[{"number": 4}]), \
                mock.patch("channels.config_path", return_value=d / "schedule.json"):
            self.assertEqual(subtitle_sync.upcoming_unsynced(2, today=date(2026, 12, 24)), [path["B"], path["C"]])
            # A copy kept, then a restart before the sync ran: still to do.
            subtitle_sync._index_path(path["B"]).write_text('{"backup": "x"}')
            self.assertIn(path["B"], subtitle_sync.upcoming_unsynced(1, today=date(2026, 12, 24)))


class TurnedOnByAViewer(SyncTests):
    """Runs everything above as well: only the way in differs."""

    def _sync(self):
        with mock.patch.object(subtitle_sync, "source_of", lambda p: ("films", str(self.d))):
            if subtitle_sync._settled(self.video):
                return super()._sync()
            subtitle_sync.wanted(self.video)
            for _ in range(100):
                job = subtitle_sync.status(self.video)["job"] or {}
                if job.get("state") in ("done", "failed"):
                    return job
                time.sleep(0.05)
        self.fail("turning subtitles on did not sync them")

    def test_once_only_and_only_for_the_library(self):
        with mock.patch.object(subtitle_sync, "source_of", lambda p: None), \
                mock.patch.object(subtitle_sync, "start") as start:
            subtitle_sync.wanted(self.video)
            time.sleep(0.1)
            start.assert_not_called()                       # an advert, a generated card
        self._sync()
        with mock.patch.object(subtitle_sync, "start") as start:
            subtitle_sync.wanted(self.video)                # the reload after the next break
            time.sleep(0.1)
            start.assert_not_called()

    def test_it_waits_for_less_quiet_than_the_automatic_pass(self):
        asked = []
        with mock.patch.object(subtitle_sync, "quiet_check", lambda clear: asked.append(clear)):
            self._sync()
            subtitle_sync._jobs.clear()
            SyncTests._sync(self)
        self.assertEqual(asked, [subtitle_sync.QUIET_SECONDS_WANTED, subtitle_sync.QUIET_SECONDS])


class BackgroundWork(unittest.TestCase):
    def test_a_break_scan_is_no_reason_to_wait_but_a_trim_is(self):
        real_open, real_text, real_bytes = open, Path.read_text, Path.read_bytes
        for args, waits in ((b"ffmpeg\0-vf\0blackdetect=d=0.3\0-af\0silencedetect=n=-35dB", False),
                            (b"ffmpeg\0-i\0a.transcoding.mp4", False), (b"ffmpeg\0-ss\0clip.mp4", True)):
            stat_line = "77 (ffmpeg) S " + " ".join(["1"] * 15 + ["19"] + ["0"] * 5)
            with mock.patch("os.listdir", return_value=["77"]), \
                    mock.patch("builtins.open", mock.mock_open(read_data=stat_line)), \
                    mock.patch.object(Path, "read_text", lambda self: "ffmpeg\n"), \
                    mock.patch.object(Path, "read_bytes", lambda self: args):
                self.assertEqual(bool(subtitle_sync._background_media_busy()), waits, args)


if __name__ == "__main__":
    unittest.main()
