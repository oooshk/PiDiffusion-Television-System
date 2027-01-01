"""VT clocks between the parts of a recording: what is one, and where the cut goes."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import clock_finder as cf
import inserted_breaks as ib
from clock_finder import H, SIZE, Picture, W


def shade(v):
    return bytes([v]) * SIZE


def clock(hand):
    """Dark, with bright lettering, and one thing moving."""
    px = bytearray([4]) * SIZE
    for i in range(0, SIZE, 14):
        px[i] = 150
    px[(hand * W + hand) % SIZE] = 150
    return bytes(px)


def studio(n):
    return bytes((i * 7 + n * 53) % 200 + 20 for i in range(SIZE))


def tape(*parts, step=5):
    """[(kind, seconds)...] as key pictures every `step` seconds."""
    pics, t = [], 0
    for kind, secs in parts:
        for _ in range(secs // step):
            pics.append(Picture(float(t), {"show": studio(t), "black": shade(1), "clock": clock(t),
                                           "board": bytes(b // 4 + 38 for b in clock(1))}[kind]))
            t += step
    return pics, float(t)


class WhatIsAClock(unittest.TestCase):
    def test_one_between_parts(self):
        pics, d = tape(("show", 600), ("black", 5), ("clock", 130), ("black", 5), ("show", 600))
        self.assertEqual(cf.clocks_in(pics, d), [[605.0, 730.0]])

    def test_the_one_at_the_front_is_not_ours(self):
        pics, d = tape(("clock", 65), ("black", 5), ("show", 600))
        self.assertEqual(cf.clocks_in(pics, d), [])

    def test_an_end_card_is_never_one(self):
        """"TVS Production": as dark and as still, with nothing after it."""
        for tail in (0, 10, 25):
            pics, d = tape(("show", 1400), ("black", 5), ("clock", 30), ("black", tail))
            self.assertEqual(cf.clocks_in(pics, d), [], tail)

    def test_too_short_too_light_or_just_black(self):
        for kind, secs in (("clock", 10), ("board", 60), ("black", 60)):
            pics, d = tape(("show", 600), (kind, secs), ("show", 600))
            self.assertEqual(cf.clocks_in(pics, d), [], kind)


class WhereTheCutGoes(unittest.TestCase):
    def test_a_second_of_black_is_left(self):
        self.assertEqual(cf.cut_in(100.0, 104.0, None), 103.0)

    def test_never_after_the_sound_has_started(self):
        # Summertime Special '88: black 1492.0 to 1495.12, music from 1492.75
        self.assertEqual(cf.cut_in(1492.0, 1495.12, 1492.75), 1492.5)

    def test_stays_inside_the_black(self):
        self.assertEqual(cf.cut_in(100.0, 100.2, None), 100.2)
        self.assertEqual(cf.cut_in(100.0, 104.0, 100.0), 100.3)

    def test_black_runs_from_the_clock_to_the_picture(self):
        c = Picture(0.0, clock(3))
        pics = [Picture(1.0, clock(4)), Picture(2.0, shade(1)), Picture(3.0, shade(2)),
                Picture(4.0, studio(1)), Picture(5.0, shade(1))]
        self.assertEqual([p.t for p in cf.black_beside(pics, c)], [2.0, 3.0])

    def test_a_tape_running_up_to_speed(self):
        """The clock jumping about for two seconds, and one bright flash."""
        c = Picture(0.0, clock(3))
        jump = bytes([4]) * 7 + clock(9)[:-7]
        self.assertGreater(c.apart(Picture(0, jump)), cf.SAME)
        pics = [Picture(1, clock(4)), Picture(2, shade(200))] + [Picture(3 + i / 4, jump) for i in range(8)]
        pics += [Picture(5, shade(1)), Picture(6, shade(1)), Picture(7, studio(1))]
        self.assertEqual([p.t for p in cf.black_beside(pics, c)], [5, 6])

    def test_a_dark_scene_is_not_eaten(self):
        """No black beside the clock: a dark scene, then black much later."""
        c = Picture(0.0, clock(3))
        jump = bytes([4]) * 7 + clock(9)[:-7]
        for scene in (jump, studio(1)):
            pics = [Picture(1, clock(4))] + [Picture(2 + i / 4, scene) for i in range(60)] + [Picture(20, shade(1))]
            self.assertEqual(cf.black_beside(pics, c), [])

    def test_quiet(self):
        self.assertEqual(cf.quiet_until([-55, -54, -36, -20], 0.25), 0.5)
        self.assertIsNone(cf.quiet_until([-55, -54], 0.25))

    def test_a_file_that_cannot_be_read_says_so(self):
        with mock.patch.object(cf, "_run", return_value=None):
            self.assertEqual(cf.find("x.mp4", 1000.0), {"error": "scan failed"})
            self.assertEqual(cf.find("x.mp4", 1000.0, lambda: True), {"error": "cancelled"})


class Kept(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        for name, v in (("_STORE_PATH", Path(d.name) / "ib.json"),
                        ("_cache", {"mtime": None, "data": None, "checked": 0.0})):
            p = mock.patch.object(ib, name, v)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(ib._index.clear)
        ib.save_settings({"enabled": True, "auto_accept_folders": ["/v"]})

    def test_proposed_even_where_adverts_are_accepted_unseen(self):
        ib.save_clocks("/v/a.mp4", "P", {"spans": [{"start": 600.0, "end": 730.0}]})
        self.assertEqual(ib.record("/v/a.mp4")["spans"][0]["status"], "proposed")
        self.assertEqual(ib.accepted_spans("/v/a.mp4"), [])

    def test_one_already_decided_is_not_asked_again(self):
        ib.add_block("/v/a.mp4", "P", 599.0, 731.0)
        ib.save_clocks("/v/a.mp4", "P", {"spans": [{"start": 600.0, "end": 730.0}]})
        self.assertEqual(len(ib.record("/v/a.mp4")["spans"]), 1)

    def test_an_advert_scan_keeps_the_clocks(self):
        ib.save_clocks("/v/a.mp4", "P", {"spans": [{"start": 600.0, "end": 730.0}]})
        rec = ib.save_scan("/v/a.mp4", "P", {"checkable": False, "spans": []})
        self.assertEqual(rec["spans"][0]["kind"], "clock")
        self.assertTrue(rec["clocks_checked"])

    def test_looked_for_only_with_nothing_on_air(self):
        lib = lambda: ["/v/a.mp4"]
        with mock.patch.object(cf, "find", return_value={"spans": []}) as find, \
                mock.patch("duration_cache.get_duration", return_value=1000.0):
            self.assertIsNone(ib.find_clocks_once(lib, lambda: False))
            find.assert_not_called()
            self.assertTrue(ib.find_clocks_once(lib, lambda: True)["clocks_checked"])
            self.assertIsNone(ib.find_clocks_once(lib, lambda: True))    # and only once
            find.assert_called_once()

    def test_shut_means_shut(self):
        """Not a junction, not the goodnight, not the start-up routine."""
        import direct_playout as dp
        slots = [{"type": "programs", "time": "00:41", "duration": 86},
                 {"type": "closedown", "time": "02:07", "duration": 233},
                 {"type": "programs", "time": "06:00", "duration": 44},
                 {"type": "programs", "time": "23:00", "duration": 40},
                 {"type": "closedown", "time": "23:40", "duration": 400}]
        p = dp.DirectPlayout.__new__(dp.DirectPlayout)
        p._ensure_deps, p._running_order, p._current_programme = (lambda: None), (lambda: slots), None
        for at, shut in (("00:10", False), ("01:50", False), ("02:10", False), ("02:30", True), ("05:00", True),
                         ("05:20", False), ("06:00", False), ("13:00", False), ("23:45", False), ("23:59", False)):
            h, m = at.split(":")
            with mock.patch.object(dp, "_now_secs", return_value=int(h) * 3600 + int(m) * 60):
                self.assertEqual(p.well_closed_down(), shut, at)
        p._running_order = lambda: 1 / 0
        self.assertFalse(p.well_closed_down())

    def test_a_look_cut_short_is_done_again(self):
        with mock.patch.object(cf, "find", return_value={"error": "cancelled"}), \
                mock.patch("duration_cache.get_duration", return_value=1000.0):
            ib.find_clocks_once(lambda: ["/v/a.mp4"], lambda: True)
        self.assertIsNone(ib.record("/v/a.mp4"))

    def test_a_block_marked_by_hand_does_not_count_as_scanned(self):
        ib.add_block("/v/a.mp4", "P", 10.0, 20.0)
        with mock.patch.object(ib, "detect", return_value={"checkable": False, "spans": []}) as det, \
                mock.patch("duration_cache.get_duration", return_value=1000.0), \
                mock.patch.object(ib, "_may_run", return_value=True):
            ib.run_once(lambda: ["/v/a.mp4"])
        det.assert_called_once()


if __name__ == "__main__":
    unittest.main()
