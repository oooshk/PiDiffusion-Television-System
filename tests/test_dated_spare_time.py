"""Spare minutes before a fixed start are shared out, not left as one hole."""
import unittest

from dated_builder import _share_out


def day(*lengths, start=17 * 60):
    out, t = [], start
    for i, n in enumerate(lengths):
        out.append({"time": f"{t // 60:02d}:{t % 60:02d}", "duration": n, "title": str(i), "break_plan": [1]})
        t += n
    return out


class SpareTime(unittest.TestCase):
    def test_shared_over_the_run_and_still_meets_the_fixed_time(self):
        p = day(30, 30, 40, 20)
        _share_out(p, 1, 8)                         # 0 belongs to the run before
        self.assertEqual([s["duration"] for s in p], [30, 32, 43, 23])
        self.assertEqual([s["time"] for s in p], ["17:00", "17:30", "18:02", "18:45"])
        self.assertEqual((18 * 60 + 45 + 23), 17 * 60 + 30 + 90 + 8)

    def test_a_small_one_goes_on_the_last_alone(self):
        p = day(30, 30)
        _share_out(p, 0, 1)
        self.assertEqual([s["duration"] for s in p], [30, 31])
        self.assertIn("break_plan", p[0])

    def test_over_midnight(self):
        p = day(60, 60, start=23 * 60 + 30)
        _share_out(p, 0, 4)
        self.assertEqual([s["time"] for s in p], ["23:30", "00:32"])


if __name__ == "__main__":
    unittest.main()
