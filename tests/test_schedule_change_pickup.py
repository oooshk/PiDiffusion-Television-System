"""Playout picks up a schedule saved while it is running, between programmes,
instead of airing the list it tuned in with until the next re-tune
(live 2026-12-14: a week rebuild accepted at 15:10 was ignored on air)."""
import unittest
from unittest import mock

import direct_playout
from direct_playout import DirectPlayout


def slot(t, title, dur):
    return {"time": t, "type": "programs", "title": title, "media": f"/m/{title}.mp4", "duration": dur}


OLD = [slot("15:07", "Smile", 9), slot("15:16", "Early Worm", 10), slot("15:26", "Ducksters", 9),
       slot("15:35", "China Jones", 10), slot("15:46", "Yosemite", 10), slot("15:56", "Tom and Jerry", 8),
       slot("16:04", "Finders Keepers", 32)]
NEW = [slot("15:07", "Smile", 9), slot("15:16", "Yosemite", 10), slot("15:26", "Early Worm", 9),
       slot("15:35", "Ducksters", 8), slot("15:43", "Emu's World", 21), slot("16:04", "Finders Keepers", 32)]


def secs(hhmm, extra=0):
    h, m = map(int, hhmm.split(":"))
    return h * 3600 + m * 60 + extra


class ChangedRunningOrderTests(unittest.TestCase):
    def player(self, new):
        p = DirectPlayout.__new__(DirectPlayout)
        p._running_order = lambda: [dict(s) for s in new]
        return p

    def check(self, slots, idx, new, now):
        with mock.patch.object(direct_playout, "_now_secs", return_value=now):
            return self.player(new)._changed_running_order(slots, idx)

    def test_unchanged_schedule_is_left_alone(self):
        self.assertIsNone(self.check(OLD, 3, OLD, secs("15:45")))

    def test_annotations_added_by_playout_are_not_a_change(self):
        annotated = [dict(s, junction_adverts=["a.mp4"]) for s in OLD]
        self.assertIsNone(self.check(annotated, 3, OLD, secs("15:45")))

    def test_rebuilt_afternoon_goes_to_the_next_unstarted_programme(self):
        # China Jones (old idx 3) has just ended at 15:45; the rebuilt list's
        # Emu's World began at 15:43 (two minutes ago — past the grace), so the
        # next programme is Finders Keepers at 16:04, 19 min of fill away.
        # That is more than the fill limit, so it re-tunes by the clock and
        # joins Emu's World part-way.
        how, new, j = self.check(OLD, 3, NEW, secs("15:45"))
        self.assertEqual((how, new[j]["title"]), ("retune", "Finders Keepers"))

    def test_rebuilt_slot_due_now_is_adopted(self):
        how, new, j = self.check(OLD, 3, NEW, secs("15:42", 30))
        self.assertEqual((how, new[j]["title"]), ("adopt", "Emu's World"))

    def test_change_elsewhere_keeps_the_programme_that_was_coming_up(self):
        # Running 3 minutes late, and the evening has changed: Tom and Jerry
        # (still 15:56 in both) must not be skipped for being "already started".
        evening = OLD[:-1] + [slot("16:04", "Something Else", 32)]
        how, new, j = self.check(OLD, 4, evening, secs("15:59"))
        self.assertEqual((how, new[j]["title"]), ("adopt", "Tom and Jerry"))

    def test_nothing_left_today_re_tunes(self):
        how, new, j = self.check(OLD, 6, NEW[:3], secs("16:30"))
        self.assertEqual(how, "retune")
        self.assertEqual(j, 3)

    def test_a_failed_read_keeps_airing(self):
        p = DirectPlayout.__new__(DirectPlayout)
        def boom():
            raise RuntimeError("disk")
        p._running_order = boom
        self.assertIsNone(p._changed_running_order(OLD, 3))


if __name__ == "__main__":
    unittest.main()
