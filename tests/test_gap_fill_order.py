"""Gap fill: the programme is sized around adverts still booked for the gap."""
import unittest
from unittest import mock

import direct_playout
from direct_playout import DirectPlayout


class GapFillReserveTests(unittest.TestCase):
    def _player(self):
        p = DirectPlayout.__new__(DirectPlayout)
        p._stop = mock.Mock(is_set=lambda: False)
        p._hold_files = None
        p.asked = []
        p._pick_slack_short = lambda secs: p.asked.append(secs) or None
        p._slack_evening_slides = lambda slots, idx: []
        return p

    def test_booked_adverts_are_kept_out_of_the_programme_size(self):
        p = self._player()
        with mock.patch.object(direct_playout, "_now_secs", return_value=1000):
            played = p._play_slack_infill(1500, [], 0, programme_only=True, reserve_secs=120)
        self.assertFalse(played)
        self.assertEqual(p.asked, [375])          # 500 left, less 5, less 120 booked

    def test_no_booking_takes_the_whole_gap(self):
        p = self._player()
        with mock.patch.object(direct_playout, "_now_secs", return_value=1000):
            p._play_slack_infill(1500, [], 0, programme_only=True)
        self.assertEqual(p.asked, [495])



class InformationFilmLimit(unittest.TestCase):
    """ETV, 2026-12-24 17:52: eight minutes of nothing but information films."""
    def ask(self, now, nxt, aired):
        p = DirectPlayout.__new__(DirectPlayout)
        p._pick_pifs = lambda room, limit=3: ["film"] * limit
        with mock.patch.object(direct_playout, "_now_secs", return_value=now):
            return len(p._more_pifs(nxt, aired, nxt, limit=4))

    def test_four_and_then_the_next_programme(self):
        self.assertEqual(self.ask(64500, 64800, 0), 3)
        self.assertEqual(self.ask(64600, 64800, 3), 1)
        self.assertEqual(self.ask(64650, 64800, 4), 0)

    def test_but_not_many_minutes_early(self):
        self.assertEqual(self.ask(64300, 64800, 4), 1)

    def test_nor_over_nine_o_clock(self):
        nine = 21 * 3600
        self.assertEqual(self.ask(nine - 100, nine, 6), 1)
        self.assertEqual(self.ask(nine - 100, nine + 300, 6), 1)
        self.assertEqual(self.ask(nine + 100, nine + 200, 6), 0)


class FillerPickedAheadTests(unittest.TestCase):
    def test_programme_and_length_for_the_break_to_leave(self):
        p = DirectPlayout.__new__(DirectPlayout)
        p._pick_slack_short = lambda secs: "/x/cartoon.mp4" if secs >= 300 else None
        with mock.patch.object(direct_playout.duration_cache, "get_duration", return_value=400.0):
            path, secs = p._slack_programme_for(500)
        self.assertEqual(path, "/x/cartoon.mp4")
        self.assertAlmostEqual(secs, 400.0 + DirectPlayout._CLIP_CHANGEOVER_SECS)

    def test_too_short_a_gap_picks_nothing(self):
        p = DirectPlayout.__new__(DirectPlayout)
        p._pick_slack_short = lambda secs: self.fail("should not look")
        self.assertEqual(p._slack_programme_for(100), (None, 0.0))



class FillerPlanTests(unittest.TestCase):
    def _player(self, longest):
        p = DirectPlayout.__new__(DirectPlayout)
        p._junction_steps_secs = lambda: 60.0
        p._ident_secs_guess = lambda: 12.0
        p._spots_seconds = lambda spots: 200.0
        p._booked_spots = lambda junction, slot, room: ["a.mp4"]
        p.sized = []

        def pick(secs):
            p.sized.append(secs)
            return ("/x/cartoon.mp4", float(longest)) if secs >= longest else (None, 0.0)
        p._slack_programme_for = pick
        return p

    def test_a_long_filler_gets_a_second_break(self):
        p = self._player(longest=1200)
        with mock.patch.object(direct_playout, "_now_secs", return_value=0):
            plan = p._filler_plan(2000, [{}, {}], 0, None)
        # 2000 less the first junction (60 + 200 booked) less a second (60 + 180)
        self.assertEqual(p.sized, [1500])
        self.assertEqual(plan["second"], "junction")

    def test_a_cartoon_goes_into_the_programme_on_its_ident(self):
        """Donald Duck, 3 minutes, had a full break either side (Dec 2026)."""
        p = self._player(longest=300)
        with mock.patch.object(direct_playout, "_now_secs", return_value=0):
            plan = p._filler_plan(1000, [{}, {}], 0, None)
        self.assertEqual(p.sized, [728])
        self.assertEqual(plan["second"], "ident")

    def test_nothing_fits(self):
        p = self._player(longest=900)
        with mock.patch.object(direct_playout, "_now_secs", return_value=0):
            self.assertIsNone(p._filler_plan(1000, [{}, {}], 0, None))


class FillerRepeatTests(unittest.TestCase):
    NOW = 1_000_000_000.0
    DAY = 86400.0

    def _pick(self, pool, last, room=400, times=30):
        got = set()
        for _ in range(times):
            p = DirectPlayout.__new__(DirectPlayout)
            p._slack_candidates = lambda: sorted(pool, reverse=True)
            p._filler_last_aired = dict(last)
            p._safe_exists = lambda path: True
            p._pick_slack_short_sampled = lambda *a: self.fail("the pool is there")
            with mock.patch.object(direct_playout.time, "time", return_value=self.NOW):
                got.add(p._pick_slack_short(room))
        return got

    def test_three_minute_items_are_not_programmes(self):
        self.assertEqual(self._pick([(195.0, "donald")], {}, room=230), {None})

    def test_one_aired_this_week_rests_while_others_fit(self):
        pool = [(390.0, "a"), (380.0, "b"), (330.0, "c"), (250.0, "short")]
        self.assertEqual(self._pick(pool, {"a": self.NOW - self.DAY}), {"b", "c"})

    def test_all_recent_takes_the_one_longest_off_air(self):
        pool = [(390.0, "a"), (380.0, "b")]
        self.assertEqual(self._pick(pool, {"a": self.NOW - self.DAY, "b": self.NOW - 2 * self.DAY}), {"b"})

    def test_never_twice_in_half_a_day(self):
        self.assertEqual(self._pick([(390.0, "a")], {"a": self.NOW - 3600}), {None})

    def test_the_memory_comes_from_the_as_run_log(self):
        import json, tempfile, playout_log
        from pathlib import Path
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "log.jsonl"
            f.write_text("\n".join([json.dumps({"ts": 5, "kind": "program", "path": "a"}), "{broken \"program\"",
                                    json.dumps({"ts": 9, "kind": "program", "path": "a"}),
                                    json.dumps({"ts": 9, "kind": "advert", "path": "x"})]))
            p = DirectPlayout.__new__(DirectPlayout)
            p._filler_last_aired = {"b": 7.0}
            with mock.patch.object(playout_log, "_LOG_PATH", f):
                p._load_filler_history()
        self.assertEqual(p._filler_history(), {"a": 9.0, "b": 7.0})


if __name__ == "__main__":
    unittest.main()
