"""A channel change must stop what the old channel was doing. On 2026-12-24 at
17:56 ETV's gap filling carried on for two minutes on Channel 4."""
import threading
import time
import unittest
from unittest import mock

from direct_playout import DirectPlayout


class Switch(unittest.TestCase):
    def player(self):
        p = DirectPlayout.__new__(DirectPlayout)
        p._stop, p._hold_files, p._hold_label, p._channel_gen = threading.Event(), None, None, 5
        p._channel_number = 3
        p._CHANNEL_INTERLUDE_SECONDS, p._CHANNEL_BANNER_SECONDS = 0.1, 0
        p._show_channel_osd = p._hide_channel_osd = p._watch_channel_landed = lambda *a: None
        p.mpv, p._hold_gen, p._after_landing = mock.Mock(loads=0), 0, lambda: None
        p._new_picture_up = lambda loads, seq: True
        p._current_programme, p._aston, p._now = None, None, {}

        def hold(files, label=None, keep_picture=False):
            p._hold_files, p._hold_label, p._hold_gen = files, label, p._hold_gen + 1

        def back():
            p._hold_files = None
            return {}

        def apply(chan):
            p._channel_number, p._channel_gen = chan["number"], p._channel_gen + 1
        p.hold, p.return_to_schedule, p._apply_channel = hold, back, apply
        return p

    def switch(self, p, mode="snow"):
        with mock.patch("channels.get", return_value={"number": 4, "name": "Channel 4"}), \
                mock.patch("channel_change.load", return_value={"mode": mode}), \
                mock.patch("direct_playout._ensure_static_clip", return_value="/snow.mp4"):
            p.switch_channel(4)

    def test_the_snow_waits_for_a_busy_old_channel(self):
        p, aired = self.player(), []

        def old_channel():
            time.sleep(0.6)                     # choosing the next clip, past the interlude
            if p._hold_files is None:
                aired.append("ETV film on Channel 4")
            else:
                p._hold_reached = p._hold_gen
        t = threading.Thread(target=old_channel)
        self.switch(p)
        t.start()
        t.join()
        self.assertEqual(aired, [])
        for _ in range(40):
            if p._hold_files is None:
                break
            time.sleep(0.05)
        self.assertIsNone(p._hold_files, "and then it clears")

    def test_a_loop_quicker_than_the_channel_is_not_waited_for(self):
        """The hold goes up before the channel moves. A loop that reached it in
        between used to cost the whole limit: 17 seconds of snow."""
        p = self.player()
        moved = p._apply_channel

        def apply(chan):
            p._hold_reached = p._hold_gen
            moved(chan)
        p._apply_channel = apply
        began = time.time()
        self.switch(p)
        while p._hold_files is not None and time.time() - began < 3:
            time.sleep(0.02)
        self.assertLess(time.time() - began, 1.5)

    def test_it_does_not_wait_for_ever(self):
        p = self.player()
        p._CHANNEL_OUT_MAX_SECONDS = 0.3
        self.switch(p)
        time.sleep(0.8)
        self.assertIsNone(p._hold_files)

    def test_the_limit_is_inside_the_wedged_channel_check(self):
        self.assertLess(DirectPlayout._CHANNEL_OUT_MAX_SECONDS + DirectPlayout._CHANNEL_INTERLUDE_SECONDS,
                        DirectPlayout._CHANNEL_LANDED_GRACE_SECONDS)


if __name__ == "__main__":
    unittest.main()
