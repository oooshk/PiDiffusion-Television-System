"""Setup's "Put it on the TV now", when that channel is on already (1 January 2027)."""
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import app as station
import direct_playout as dp


class Rejoin(unittest.TestCase):
    def player(self):
        p = SimpleNamespace(_channel_number=1, _hold_gen=0, _CHANNEL_HOLD_PREFIX="ch:", _CHANNEL_INTERLUDE_SECONDS=0.05, held=[], back=[])
        p.hold = lambda files, label="": (p.held.append(label), setattr(p, "_hold_gen", p._hold_gen + 1))
        p.return_to_schedule = lambda: p.back.append(1)
        return p

    def test_it_goes_to_the_clock_after_a_moment(self):
        p = self.player()
        with mock.patch.object(dp, "_ensure_static_clip", return_value="snow.mp4"):
            self.assertEqual(dp.DirectPlayout.rejoin(p), {"status": "rejoined"})
        time.sleep(0.2)
        self.assertEqual((p.held, p.back), (["ch:1"], [1]))

    def test_something_put_up_meanwhile_stays(self):
        p = self.player()
        with mock.patch.object(dp, "_ensure_static_clip", return_value="snow.mp4"):
            dp.DirectPlayout.rejoin(p)
        p.hold([], "teletext")
        time.sleep(0.2)
        self.assertEqual(p.back, [])

    def test_only_when_it_is_asked_for(self):
        p = mock.Mock()
        p.switch_channel.return_value = {"status": "unchanged"}
        p.rejoin.return_value = {"status": "rejoined"}
        with mock.patch.object(station, "direct_player", p), mock.patch.object(station, "_retarget_channel_configs"):
            c = station.app.test_client()
            self.assertEqual(c.post("/api/channels/switch", json={"number": 1}).get_json()["status"], "unchanged")
            p.rejoin.assert_not_called()        # the same number on a remote does nothing, as ever
            self.assertEqual(c.post("/api/channels/switch", json={"number": 1, "rejoin": True}).get_json()["status"], "rejoined")


if __name__ == "__main__":
    unittest.main()
