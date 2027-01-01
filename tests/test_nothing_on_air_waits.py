"""Things that left the screen blank on 25 December 2026 while a break waited."""
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import direct_playout
import weather_report as wr

ANSWER = {"current": {"temperature_2m": 12.2, "weather_code": 3, "wind_speed_10m": 9},
          "daily": {"time": ["2026-12-25"], "temperature_2m_max": [13], "temperature_2m_min": [11],
                    "weather_code": [3], "precipitation_probability_max": [10], "wind_speed_10m_max": [12]}}


class Weather(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.dict(wr._cache, {"ts": 0.0, "data": None}, clear=True),
                  mock.patch.object(wr, "_location", lambda: (51.1, 1.3, "Dover"))):
            p.start()
            self.addCleanup(p.stop)
        self.asked = []

    def feed(self, answer):
        def get(*_a, **_k):
            self.asked.append(threading.current_thread().name)
            if isinstance(answer, Exception):
                raise answer
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: answer)
        return mock.patch.object(wr.requests, "get", get)

    def settle(self):
        for t in threading.enumerate():
            if t.name == "weather-fetch":
                t.join(5)

    def test_an_old_forecast_is_given_at_once_and_renewed_behind(self):
        with self.feed(ANSWER):
            self.assertEqual(wr.summary()["now"]["temp"], 12)
            wr.summary()
            self.assertEqual(len(self.asked), 1, "fresh: not asked again")
            wr._cache["ts"] -= wr._CACHE_SECONDS + 1
            with mock.patch.object(wr.time, "localtime", lambda *_a: (2026, 12, 25)):
                self.assertEqual(wr.summary()["now"]["temp"], 12)
            self.settle()
        self.assertEqual(self.asked[1:], ["weather-fetch"], "never by the one who asked")

    def test_a_dead_feed_keeps_the_forecast_but_not_for_ever(self):
        with self.feed(ANSWER):
            wr.summary()
        with self.feed(OSError("no route")), mock.patch.object(wr.time, "localtime", lambda *_a: (2026, 12, 25)):
            wr._cache["ts"] -= wr._CACHE_SECONDS + 1
            for _ in range(5):
                self.assertEqual(wr.summary()["now"]["temp"], 12)
                self.settle()
            self.assertEqual(len(self.asked), 2, "a dead feed is not asked every time")
            wr._cache["ts"] -= wr._GOOD_FOR
            self.assertIsNone(wr.summary()["now"]["temp"])

    def test_yesterdays_forecast_is_not_todays(self):
        with self.feed(ANSWER):
            wr.summary()
        go = threading.Event()

        def slow(*_a, **_k):
            go.wait(5)
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: ANSWER)
        with mock.patch.object(wr.requests, "get", slow):
            wr._cache["ts"] -= 86400
            began = time.monotonic()
            self.assertIsNone(wr.summary()["now"]["temp"])
            self.assertLess(time.monotonic() - began, 1.0, "and nobody waited for the new one")
            go.set()
            self.settle()
            self.assertEqual(wr.summary()["now"]["temp"], 12)

    def test_no_forecast_at_all(self):
        with self.feed(OSError("no route")):
            self.assertIsNone(wr.summary()["today"]["high"])


class EmptyBreak(unittest.TestCase):
    def test_an_empty_break_does_not_go_through_the_library(self):
        engine = next(c for c in vars(direct_playout).values()
                      if isinstance(c, type) and "_junction_has_step" in vars(c))
        e = engine.__new__(engine)
        e._break_ctx, e._junction_pre_resolved_adverts = None, []
        e._scanner = mock.Mock()
        self.assertEqual(e._build_sequence_step({"type": "advert_break"}), [])
        e._scanner.get_eligible.assert_not_called()


if __name__ == "__main__":
    unittest.main()
