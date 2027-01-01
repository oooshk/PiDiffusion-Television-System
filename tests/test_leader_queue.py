"""The VT clock review queue: moved files, and the broadcast switch."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import break_detection  # noqa: E402


class LeaderQueueTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="leaderq_"))
        self.meta = self.root / "metadata"
        self.media = self.root / "media"
        new = self.media / "Channel B" / "Show" / "ep1.mkv"
        new.parent.mkdir(parents=True)
        new.write_bytes(b"x")
        self.side = self.meta / "Progs" / "Channel B" / "Show" / "ep1.mkv.json"
        self.side.parent.mkdir(parents=True)
        # Moved with its file, but the detection still names the old place.
        self.side.write_text(json.dumps({"leader_scan_done": True, "leader_end": 30.0,
                                         "leader_detail": {"end": 30.0, "leader_seconds": 25.0,
                                                           "source": "Progs",
                                                           "path": str(self.media / "Old" / "ep1.mkv")}}))
        self.new = str(new)

    def test_moved_file_is_listed_at_its_new_path_and_healed(self):
        rows = break_detection.pending_leaders(str(self.meta), force=True,
                                               roots={"Progs": str(self.media)})
        self.assertEqual([r["path"] for r in rows], [self.new])
        self.assertEqual(json.loads(self.side.read_text())["leader_detail"]["path"], self.new)

    def test_without_roots_rows_are_unchanged(self):
        rows = break_detection.pending_leaders(str(self.meta), force=True)
        self.assertTrue(rows[0]["path"].endswith("Old/ep1.mkv"))

    def test_rows_carry_the_broadcast_switch(self):
        meta = json.loads(self.side.read_text())
        meta["disabled"] = True
        self.side.write_text(json.dumps(meta))
        rows = break_detection.pending_leaders(str(self.meta), force=True,
                                               roots={"Progs": str(self.media)})
        self.assertTrue(rows[0]["disabled"])


class SuggestedCutTests(unittest.TestCase):
    def test_a_second_before_the_black_ends(self):
        # Exclusive Yarns: black 17.88-21.12, the operator cut at 20.12.
        self.assertEqual(break_detection.suggested_cut(17.88, 21.12), 20.12)

    def test_never_before_the_black_starts(self):
        self.assertEqual(break_detection.suggested_cut(6.92, 7.10), 7.10)
        self.assertEqual(break_detection.suggested_cut(6.92, 8.00), 7.22)


if __name__ == "__main__":
    unittest.main()
