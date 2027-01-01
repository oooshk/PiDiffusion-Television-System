"""Slot times round UP to the minute, so no slot starts before the one ahead ends."""
import unittest

import schedule_generator
from schedule_generator import TVScheduleGenerator


class RetimeRoundingTests(unittest.TestCase):
    def _gen(self, airs):
        g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        g._anchor_guide_secs = lambda slot, day: None
        g._slot_air_seconds = lambda slot, prev, nxt: airs[slot["title"]]
        return g

    def test_each_slot_has_room_for_what_airs(self):
        # Channel B, 2026-12-13: 8m26s, 4m19s and 4m20s of real airtime.
        airs = {"A": 506.0, "B": 259.0, "C": 260.0, "D": 600.0}
        rows = [{"time": "20:34", "type": "programs", "title": t} for t in "ABCD"]
        g = self._gen(airs)
        g._retime_in_place(rows, "sunday")
        self.assertEqual([r["time"] for r in rows], ["20:34", "20:43", "20:48", "20:53"])
        mins = [int(r["time"][:2]) * 60 + int(r["time"][3:]) for r in rows]
        for i in range(3):
            self.assertGreaterEqual((mins[i + 1] - mins[i]) * 60, airs[rows[i]["title"]])

    def test_exact_minutes_are_not_pushed_on(self):
        g = self._gen({"A": 600.0, "B": 60.0})
        rows = [{"time": "10:00", "type": "programs", "title": "A"},
                {"time": "10:00", "type": "programs", "title": "B"}]
        g._retime_in_place(rows, "sunday")
        self.assertEqual(rows[1]["time"], "10:10")


if __name__ == "__main__":
    unittest.main()
