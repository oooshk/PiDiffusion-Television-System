"""The four blanks of the night of 25 December 2026."""
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import continuity_tts
import direct_playout
import producer
import teletext_feeds
import weather_report
from direct_playout import DirectPlayout

TOWN = [{"name": "HOME", "lat": 51.1, "lon": 1.3}]


class WeatherNeverHoldsABreak(unittest.TestCase):
    """23:25: ten seconds of blank screen while the feed did not answer."""
    def setUp(self):
        for store in ("_CONDITIONS", "_CONDITIONS_BUSY", "_TOWNS"):
            getattr(teletext_feeds, store).clear()
        self.release = threading.Event()
        self.addCleanup(self.release.set)

    def slow(self, *a, **k):
        self.release.wait(8)
        raise OSError("no answer")

    def good(self, temp):
        hours = [f"{datetime.now():%Y-%m-%d}T23:00"]
        body = {"current": {"temperature_2m": temp},
                "hourly": {"time": hours, "temperature_2m": [temp], "weather_code": [3]}}
        return mock.Mock(return_value=mock.Mock(json=lambda: body, raise_for_status=lambda: None))

    def test_nothing_in_hand_waits_briefly(self):
        for ask in (lambda: teletext_feeds._fetch_map_at_hour(TOWN, "night"),
                    lambda: teletext_feeds._fetch_map_temperatures(TOWN)):
            with mock.patch.object(teletext_feeds.requests, "get", self.slow):
                began = time.time()
                self.assertEqual(ask(), {})
                self.assertLess(time.time() - began, 4)

    def test_an_old_answer_is_given_at_once_and_kept(self):
        with mock.patch.object(teletext_feeds.requests, "get", self.good(7)):
            self.assertEqual(teletext_feeds._fetch_map_at_hour(TOWN, "night")["HOME"]["temperature_2m"], 7)
        key, (ts, data) = next(iter(teletext_feeds._CONDITIONS.items()))
        teletext_feeds._CONDITIONS[key] = (ts - 1000, data)
        with mock.patch.object(teletext_feeds.requests, "get", self.slow):
            began = time.time()
            self.assertEqual(teletext_feeds._fetch_map_at_hour(TOWN, "night"), data)
            self.assertLess(time.time() - began, 0.5)

    def test_it_is_renewed_behind_the_asker(self):
        with mock.patch.object(teletext_feeds.requests, "get", self.good(7)):
            teletext_feeds._fetch_map_temperatures(TOWN)
        key, (ts, data) = next(iter(teletext_feeds._CONDITIONS.items()))
        teletext_feeds._CONDITIONS[key] = (ts - 1000, data)
        with mock.patch.object(teletext_feeds.requests, "get", self.good(9)):
            teletext_feeds._fetch_map_temperatures(TOWN)
            for _ in range(40):
                if teletext_feeds._fetch_map_temperatures(TOWN)["HOME"]["temperature_2m"] == 9:
                    return
                time.sleep(0.05)
        self.fail("never renewed")

    def test_a_town_known_from_another_card_is_not_unavailable(self):
        """28 December: the map had its figures; the next card said it had none."""
        other = [{"name": "Elsewhere", "lat": 50.0, "lon": 0.0}]
        with mock.patch.object(teletext_feeds.requests, "get", self.good(7)):
            teletext_feeds._fetch_map_temperatures(TOWN)
        same = [{**TOWN[0], "name": "Dover"}] + other
        with mock.patch.object(teletext_feeds.requests, "get", side_effect=OSError("503")):
            got = teletext_feeds._fetch_map_temperatures(same)
            self.assertEqual(got, {"Dover": {"temperature_2m": 7}})
            for k, (ts, d) in list(teletext_feeds._TOWNS.items()):
                teletext_feeds._TOWNS[k] = (ts - 4 * 3600, d)
            self.assertEqual(teletext_feeds._fetch_map_temperatures(same), {})

    def test_a_forecast_with_no_figures_is_left_out(self):
        card = {"id": "w", "kinds": ["weather"], "elements": [{"type": "image", "source": "weather_map"}]}
        with mock.patch.object(producer, "_load_registry", return_value=[card]), \
                mock.patch.object(producer, "_render_and_publish") as draw, \
                mock.patch.object(teletext_feeds, "_fetch_map_temperatures", return_value={}):
            self.assertIsNone(producer.render_for_context("weather", {}, Path("x")))
        draw.assert_not_called()

    def test_a_miss_is_asked_again_after_a_minute(self):
        weather_report._PERIOD_CACHE.clear()
        self.addCleanup(weather_report._PERIOD_CACHE.clear)
        got = mock.Mock(side_effect=[{}, {"HOME": {"temperature_2m": 5.0, "weather_code": 3}}])
        with mock.patch.object(teletext_feeds, "_fetch_map_at_hour", got):
            self.assertEqual(weather_report._period("night"), (None, None))
            self.assertEqual(weather_report._period("night"), (None, None))
            self.assertEqual(got.call_count, 1)
            ts, val = weather_report._PERIOD_CACHE["night"]
            weather_report._PERIOD_CACHE["night"] = (ts - 61, val)
            self.assertEqual(weather_report._period("night"), (5, 3))


class PagesAlreadyShown(unittest.TestCase):
    """05:14: 37 pages logged as shown, half a minute, with the screen empty."""
    def test_nothing_plays_and_nothing_is_logged(self):
        p = DirectPlayout.__new__(DirectPlayout)
        p._stop = threading.Event()
        p._hold_files = None
        p._seq_step_toured_live = None
        tours, logged = [], []
        p._sustain_teletext_live = lambda step, target: tours.append(target) or True
        p._log_step_air = lambda *a, **k: logged.append(a[0])
        p._play_step_clip = mock.Mock(side_effect=AssertionError("played a page clip"))
        step = {"type": "teletext", "hold": 7200}
        with mock.patch.object(direct_playout, "_now_secs", return_value=1000):
            for n in range(38):
                self.assertTrue(p._play_seq_part(f"page{n}", 189, step, 20000,
                                                 live_teletext=True, moment="closedown"))
        self.assertEqual((tours, logged), ([8200], ["page0"]))


class SecondsNothingFits(unittest.TestCase):
    """00:56: 427 passes in six seconds on an advert's last frame."""
    def run_with(self, seconds):
        clock = {"now": 3420 - seconds}
        p = DirectPlayout.__new__(DirectPlayout)
        p._stop = mock.Mock()
        p._stop.is_set.return_value = False
        p._hold_files = None
        p._channel_gen = 1
        fills = []
        p._fill_slack_to = lambda *a, **k: fills.append(clock["now"])

        def wait(secs):
            clock["now"] += secs
            return False
        p._stop.wait.side_effect = wait
        src = Path(direct_playout.__file__).read_text()
        a = src.index("            if start_at > _now_secs():\n                logger.info(\"Slot %d/%d ('%s') is not due")
        b = src.index("            # A re-tune that takes seconds is a screen", a)
        body = "def go(self, slots, idx, tuned_channel, start_at):\n    while True:\n        if True:\n" + \
               src[a:b] + "            return\n"
        scope = {"_now_secs": lambda: clock["now"], "logger": mock.Mock()}
        exec(body, scope)
        scope["go"](p, [{"time": "00:57", "title": "Ghostbusters"}], 0, 1, 3420)
        return clock["now"], len(fills)

    def test_a_few_seconds_start_the_programme(self):
        self.assertEqual(self.run_with(6), (3414, 1))

    def test_minutes_are_filled_not_jumped(self):
        now, fills = self.run_with(200)
        self.assertLessEqual(3420 - now, 15)
        self.assertLess(fills, 110)


class ReadyBeforeOpening(unittest.TestCase):
    """06:00: ten seconds blank, the voice model loading as ETV opened."""
    def setUp(self):
        self.addCleanup(setattr, continuity_tts, "_no_boost_until", continuity_tts._no_boost_until)
        self.addCleanup(setattr, continuity_tts, "_all_cores", continuity_tts._all_cores)
        self.addCleanup(setattr, continuity_tts.ContinuityTTS, "_kokoro_engine",
                        continuity_tts.ContinuityTTS._kokoro_engine)

    def test_the_model_stays_loaded_until_the_opening(self):
        T = continuity_tts.ContinuityTTS
        T._kokoro_engine = None
        continuity_tts._no_boost_until = 0.0
        continuity_tts.use_all_cores(True)

        def load():
            T._kokoro_engine = T._kokoro_engine or object()
            return T._kokoro_engine
        with mock.patch.object(T, "_get_kokoro", side_effect=load):
            self.assertTrue(continuity_tts.ready_for_opening(180))
        self.assertFalse(continuity_tts._all_cores)
        self.assertFalse(continuity_tts.use_all_cores(True))
        self.assertIsNotNone(T._kokoro_engine)

    def test_files_and_voice_once_and_three_minutes_ahead(self):
        with tempfile.TemporaryDirectory() as d:
            ad, film = Path(d) / "ad.mp4", Path(d) / "film.mp4"
            ad.write_bytes(b"x"); film.write_bytes(b"x")
            p = DirectPlayout.__new__(DirectPlayout)
            p._stop = threading.Event()
            p._channel_gen = 1
            seen, voice = [], []
            p._planned_switched_off = lambda paths: seen.append(list(paths)) or set()
            slots = [{"type": "closedown"}, {"junction_adverts": [str(ad)], "media": str(film)}]
            with mock.patch.object(direct_playout, "_now_secs", return_value=21600 - 180), \
                    mock.patch.object(direct_playout.duration_cache, "get_duration", return_value=1.0), \
                    mock.patch.object(continuity_tts, "ready_for_opening",
                                      side_effect=lambda s: voice.append(s) or True):
                p._ready_for_opening(21600, slots, 0)
                p._ready_for_opening(21600, slots, 0)
                for t in threading.enumerate():
                    if t.name == "opening-ready":
                        t.join(10)
            self.assertEqual((seen, voice), ([[str(ad), str(film)]], [180]))

    def test_not_before_its_time(self):
        p = DirectPlayout.__new__(DirectPlayout)
        p._stop = threading.Event()
        p._channel_gen = 1
        p._planned_switched_off = mock.Mock()
        with mock.patch.object(direct_playout, "_now_secs", return_value=10000):
            p._ready_for_opening(21600, [{}, {"media": "/x"}], 0)
            time.sleep(0.3)
        p._stop.set()
        p._planned_switched_off.assert_not_called()


if __name__ == "__main__":
    unittest.main()
