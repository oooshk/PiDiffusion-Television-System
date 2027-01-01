"""Pieces of a video that has since finished are leftovers, not unfinished
downloads; yt-dlp's working pieces aren't listed as staged videos."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import youtube_download as yd


class LeftoverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        old = time.time() - 3600
        for n in ("Frost Ep1 [rysEJR5DvfU].f137.mp4", "Frost Ep1 [rysEJR5DvfU].f140-1.m4a",
                  "Frost Ep1 [rysEJR5DvfU].temp.mp4", "Frost Ep1 [rysEJR5DvfU].mp4.part",
                  "Beadle [49KTuU45N48].mp4.part", "You Bet [n8ENzmIQao8].mp4.part",
                  "Houseparty [MbSr1c7ZIv0].mp4", "Houseparty [MbSr1c7ZIv0].mp4.part"):
            p = self.dir / n
            p.write_bytes(b"x")
            os.utime(p, (old, old))
        self.p = mock.patch.object(yd, "STAGING_DIR", self.dir)
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def test_staged_list_hides_working_pieces(self):
        self.assertEqual([f["filename"] for f in yd.list_staged()], ["Houseparty [MbSr1c7ZIv0].mp4"])

    def test_split_by_whether_the_video_finished(self):
        library = yd.finished_ids_in(["Frost Ep1 [rysEJR5DvfU].mp4", "Beadle [49KTuU45N48].mp4"])
        got = {i["filename"]: i["finished"] for i in yd.list_incomplete(library)}
        self.assertEqual(got, {
            "Frost Ep1 [rysEJR5DvfU].f137.mp4": True, "Frost Ep1 [rysEJR5DvfU].f140-1.m4a": True,
            "Frost Ep1 [rysEJR5DvfU].temp.mp4": True, "Frost Ep1 [rysEJR5DvfU].mp4.part": True,
            "Beadle [49KTuU45N48].mp4.part": True,
            "Houseparty [MbSr1c7ZIv0].mp4.part": True,        # finished copy is in staging
            "You Bet [n8ENzmIQao8].mp4.part": False})

    def test_tidy_leftovers_keeps_the_unfinished(self):
        library = yd.finished_ids_in(["Frost Ep1 [rysEJR5DvfU].mp4", "Beadle [49KTuU45N48].mp4"])
        res = yd.clear_incomplete(finished_only=True, finished_ids=library)
        self.assertEqual(len(res["deleted"]), 6)
        left = sorted(p.name for p in self.dir.iterdir())
        self.assertEqual(left, ["Houseparty [MbSr1c7ZIv0].mp4", "You Bet [n8ENzmIQao8].mp4.part"])

    def test_downloader_tidies_only_the_finished_videos_pieces(self):
        gone = yd.tidy_pieces(["Frost Ep1 [rysEJR5DvfU].mp4"], [self.dir])
        self.assertEqual(len(gone), 4)
        left = sorted(p.name for p in self.dir.iterdir())
        self.assertEqual(left, ["Beadle [49KTuU45N48].mp4.part", "Houseparty [MbSr1c7ZIv0].mp4",
                                "Houseparty [MbSr1c7ZIv0].mp4.part", "You Bet [n8ENzmIQao8].mp4.part"])
        self.assertEqual(yd.tidy_pieces(["no id here.mp4"], [self.dir]), [])


if __name__ == "__main__":
    unittest.main()
