"""Fixed slots timed for when the channel is shut. Limelight went from nine o'clock to
one, and its ten o'clock film would have opened the day."""
import unittest

from schedule_generator import TVScheduleGenerator


class OutsideHours(unittest.TestCase):
    def slots(self, hours, *times):
        g = TVScheduleGenerator.__new__(TVScheduleGenerator)
        g.hours = hours
        g._get_recurring_anchors = lambda d: sorted((int(t[:2]) * 60 + int(t[3:]), {"time": t}) for t in times)
        g._day_end_min = lambda: round((hours[1] if hours[1] > hours[0] else hours[1] + 24) * 60)
        return [(at / 60, r["time"]) for at, r in g._anchors_within_hours("monday")]

    def test_one_before_the_opening_is_left_out(self):
        self.assertEqual(self.slots((13, 25), "10:00", "12:30", "13:00", "15:00"), [(13, "13:00"), (15, "15:00")])

    def test_one_after_midnight_goes_at_the_end_of_the_day(self):
        self.assertEqual(self.slots((13, 25), "00:30", "21:00"), [(21, "21:00"), (24.5, "00:30")])
        self.assertEqual(self.slots((13, 24), "00:30", "21:00"), [(21, "21:00")])

    def test_a_channel_on_all_day_keeps_every_one(self):
        self.assertEqual(self.slots((0, 24), "00:30", "10:00"), [(0.5, "00:30"), (10, "10:00")])


if __name__ == "__main__":
    unittest.main()
