"""An announcement with lead time does not start while the picture is losing frames."""
import threading
import time
import unittest
from unittest import mock

import continuity_tts as ct
import picture_guard as pg
from tests.test_picture_guard import Player


class Room(unittest.TestCase):
    """What the picture says."""
    def setUp(self):
        self.p = Player(duration=6000.0)
        for what, to in (("player", lambda: self.p), ("_shared", pg.Hold()), ("_watching", True)):
            m = mock.patch.object(pg, what, to)
            m.start()
            self.addCleanup(m.stop)

    def look(self, t, drops=0):
        self.p.play(3, drops)
        pg._shared.update(t)
        return pg.no_room()

    def test_no_room_while_frames_are_lost_and_room_once_it_is_steady(self):
        self.look(1000)
        self.assertEqual(self.look(1020), "")
        self.assertIn("losing frames", self.look(1023, drops=40))
        self.assertIn("losing frames", self.look(1040))
        self.assertEqual(self.look(1070), "")

    def test_a_big_film_is_left_alone_and_its_adverts_are_not(self):
        self.p.now.update({"width": 1920, "height": 1036})
        self.assertEqual(pg.no_room(), pg.BIG)
        self.p.now.update({"path": "/m/advert.mp4", "width": 720, "height": 576})
        self.assertEqual(pg.no_room(), "")

    def test_an_ordinary_programme_starts_with_room(self):
        self.assertEqual(pg.no_room(), "")

    def test_nobody_watching_is_no_reason_to_wait(self):
        self.p.now.update({"width": 1920, "height": 1080})
        with mock.patch.object(pg, "_watching", False):
            self.assertEqual(pg.no_room(), "")

    def test_what_is_left(self):
        self.assertEqual(pg.left(), 5900.0)
        self.p.now["duration"] = None
        self.assertIsNone(pg.left())


class Lines(unittest.TestCase):
    """What a line does about it."""
    def setUp(self):
        self.why, self.left = "the picture is losing frames", 3000.0
        for obj, what, to in ((pg, "no_room", lambda: self.why), (pg, "left", lambda: self.left),
                              (ct, "_ASIDE_LOOK", 0.01), (ct, "_synth_cost_estimate", 45.0)):
            m = mock.patch.object(obj, what, to)
            m.start()
            self.addCleanup(m.stop)
        self.addCleanup(lambda: ct._synth_busy and ct._release_synth())

    def ask(self, priority=ct.PRIORITY_BACKGROUND, deadline=None):
        got = []
        t = threading.Thread(target=lambda: got.append(ct._acquire_when_steady(priority, deadline, "Next, a film.")), daemon=True)
        t.start()
        t.join(0.15)
        return t, got

    def test_it_waits_and_goes_when_the_picture_is_steady(self):
        t, got = self.ask()
        self.assertEqual(got, [])
        self.why = ""
        t.join(2)
        self.assertEqual(got, [True])

    def test_one_wanted_now_goes_ahead_of_it(self):
        t, waiting = self.ask()
        _, now = self.ask(ct.PRIORITY_ON_AIR, time.monotonic() + 500)
        self.assertEqual((waiting, now), ([], [True]))
        ct._release_synth()
        self.why = ""
        t.join(2)
        self.assertEqual(waiting, [True])

    def test_it_does_not_wait_past_the_time_it_is_needed(self):
        self.left = 150.0
        self.assertEqual(self.ask()[1], [True])

    def test_nor_past_its_deadline(self):
        self.assertEqual(self.ask(deadline=time.monotonic() + 60)[1], [True])

    def test_nor_for_ever(self):
        with mock.patch.object(ct, "_ASIDE_MOST", 0.05):
            self.assertEqual(self.ask()[1], [True])
            ct._release_synth()
            self.why = pg.BIG
            t, got = self.ask()
            self.assertEqual(got, [], "a big film has breaks, and an end")
            self.left = 20.0
            t.join(2)
            self.assertEqual(got, [True])
        self.assertEqual(ct._aside, 0)

    def test_a_steady_picture_costs_nothing(self):
        self.why = ""
        began = time.monotonic()
        self.assertTrue(ct._acquire_when_steady(ct.PRIORITY_BACKGROUND, None))
        self.assertLess(time.monotonic() - began, 0.1)


if __name__ == "__main__":
    unittest.main()
