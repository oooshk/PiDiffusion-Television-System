"""Channel 4 closes at 23:56. Left on, it held the test card for ever; switched on
after midnight, it filled the night with programmes (2026-12-29)."""
import threading
import unittest
from datetime import datetime
from unittest import mock

import direct_playout
from direct_playout import DirectPlayout

MONDAY = [{"time": "08:00", "duration": 26, "type": "program", "title": "Roseanne"},
          {"time": "23:00", "duration": 56, "type": "program", "title": "Queer as Folk"},
          {"time": "23:56", "duration": 484, "type": "closedown", "title": "Closedown"}]
TUESDAY = [{"time": "08:00", "duration": 58, "type": "program", "title": "Juliet Bravo", "media": "jb.mp4"},
           {"time": "21:00", "duration": 118, "type": "film", "title": "Non-Stop"}]
LATE = [MONDAY[1], {"time": "00:11", "duration": 107, "type": "program", "title": "Frost"},
        {"time": "01:58", "duration": 242, "type": "closedown", "title": "Closedown"}]


class Clock(datetime):
    at = datetime(2026, 12, 29, 6, 40)

    @classmethod
    def now(cls, tz=None):
        return cls.at


class RunningOrder(unittest.TestCase):
    def order(self, monday, tuesday=TUESDAY):
        p = DirectPlayout.__new__(DirectPlayout)
        p._scheduler = mock.Mock()
        p._scheduler.get_day_schedule = lambda day, on=None: {"monday": monday, "tuesday": tuesday}[day]
        with mock.patch.object(direct_playout, "datetime", Clock):
            return [(s["time"], s["type"], s["duration"], bool(s.get("carried"))) for s in p._running_order()]

    def test_still_closed_after_midnight(self):
        self.assertEqual(self.order(MONDAY), [("00:00", "closedown", 480, True), ("08:00", "program", 58, False),
                                              ("21:00", "film", 118, False)])
        self.assertEqual(MONDAY[-1]["time"], "23:56")        # the scheduler's own rows are left alone

    def test_other_nights_as_before(self):
        self.assertEqual([r[0] for r in self.order(LATE)], ["00:11", "01:58", "08:00", "21:00"])
        self.assertEqual([r[0] for r in self.order(MONDAY[:2])], ["08:00", "21:00"])
        ends_at_midnight = MONDAY[:2] + [{**MONDAY[2], "duration": 4}]
        self.assertEqual([r[0] for r in self.order(ends_at_midnight)], ["08:00", "21:00"])
        cover = [{"time": "00:00", "duration": 480, "type": "closedown"}] + TUESDAY
        self.assertEqual([r[0] for r in self.order(MONDAY, cover)], ["00:00", "08:00", "21:00"])


class Holding(unittest.TestCase):
    def player(self):
        p = DirectPlayout.__new__(DirectPlayout)
        p._stop, p._hold_files, p.mpv = threading.Event(), None, mock.Mock()
        p._testcard_file = lambda: "card.mp4"
        p._log_step_air = p._set_dog = lambda *a, **k: None
        return p

    def test_the_test_card_lets_go_at_midnight(self):
        p, t = self.player(), [0.0]
        p._play_junction_sequence = lambda *a, **k: False
        start, shown = 23 * 3600 + 56 * 60, []

        def hold(path, until, max_seconds):
            shown.append(max_seconds)
            t[0] += max_seconds
            self.assertLess(len(shown), 200, "still holding long after midnight")
        p._load_and_hold = hold
        with mock.patch.object(direct_playout, "_now_secs", lambda: int(start + t[0]) % 86400), \
                mock.patch.object(direct_playout.time, "monotonic", lambda: t[0]):
            p._hold_closedown(86400)
        self.assertAlmostEqual(t[0], 240, delta=3)

    def test_goodnight_is_said_once(self):
        steps = [{"type": "card"}, {"type": "bumper"}, {"type": "fade"}, {"type": "teletext"}, {"type": "standby"}]
        for carried, want in ((False, 5), (True, 2)):
            p, got = self.player(), []
            p._closedown_carried = carried
            p._reset_junction_holder = lambda: None
            p._sticky_holder_file = lambda moment: (None, "")
            p._sign_off_aired = True
            p._play_sign_off = lambda s, *a: got.append(len(s))
            with mock.patch("saved_sequences.sequence_for_moment", return_value={"name": "x", "steps": steps}):
                p._play_junction_sequence("closedown", 1000, loop=True)
            self.assertEqual(got, [want])


class GoodnightClock(unittest.TestCase):
    """ETV said goodnight over a still clock, made on air behind 53 seconds of
    test card (29 December 2026)."""
    STEPS = [{"type": "card", "asset_id": "tvs84", "hold": 30, "voice": "default"}, {"type": "teletext"}]
    SLOTS = [{"time": "01:43", "type": "program"}, {"time": "02:08", "type": "closedown"}, {"time": "06:00"}]

    def player(self):
        p = DirectPlayout.__new__(DirectPlayout)
        p._channel_number, p._graphics_config = 3, lambda: {}
        p._producer_template_has_kind = lambda aid, kind: False
        p._junction_build_local = threading.local()
        p._stop, p._hold_files, p.mpv = threading.Event(), None, mock.Mock()
        p._clear_hold_playback_state = p._ensure_junction_holder = lambda *a: None
        return p

    def primed(self, steps=STEPS, slots=SLOTS, at=datetime(2026, 12, 29, 1, 45), idx=0):
        p, built, done = self.player(), [], threading.Event()
        p._build_clock_reel = lambda face, start, end: (built.append((face, start, end)), done.set())
        Clock.at = at
        with mock.patch.object(direct_playout, "datetime", Clock), \
                mock.patch.object(direct_playout.time, "time", lambda: at.timestamp()), \
                mock.patch.object(p, "_clock_reel_for", lambda *a: None, create=True), \
                mock.patch("producer._load_registry", return_value=[{"id": "tvs84", "elements": [{"type": "clock"}]},
                                                                    {"id": "still", "elements": [{"type": "text"}]}]), \
                mock.patch("saved_sequences.sequence_for_moment", return_value={"steps": steps}):
            p._prime_closedown_clock_async(slots, idx)
            done.wait(0.3)
        return built

    def test_made_while_the_last_programme_plays(self):
        (face, start, end), = self.primed()
        goodnight = datetime(2026, 12, 29, 2, 8).timestamp()
        self.assertEqual(face[:2], (3, "tvs84"))
        self.assertLess(start, goodnight)
        self.assertGreater(end, goodnight + 30 + 120)       # the programme may run over

    def test_before_midnight_for_after_it(self):
        (_f, start, _e), = self.primed(at=datetime(2026, 12, 28, 23, 30))
        self.assertAlmostEqual(start, datetime(2026, 12, 29, 2, 8).timestamp() - 30, delta=1)

    def test_only_for_a_clock_that_comes_first(self):
        self.assertEqual(self.primed(steps=[{"type": "card", "asset_id": "still"}] + self.STEPS), [])
        self.assertEqual(self.primed(steps=[{"type": "teletext"}]), [])
        self.assertEqual(self.primed(idx=1), [])

    def test_a_clock_is_made_for_its_own_turn(self):
        """Not for the end of the night, which is when the junction ends."""
        p, turns = self.player(), []
        p._build_sequence_step = lambda step, _depth=0: (
            turns.append(p._junction_build_local.airs) or [step["type"]])
        p._play_sign_off_part = lambda *a: True
        p._sustain_step_to = lambda *a: None
        now = direct_playout.time.time()
        with mock.patch.object(direct_playout.duration_cache, "get_duration", return_value=100.0):
            p._play_sign_off([{"type": "card", "hold": 30}, {"type": "bumper"}, {"type": "clock"}], 21600, "x")
        for turn, want in zip(turns, (0, 30, 130)):
            self.assertAlmostEqual(turn - now, want, delta=2)
        self.assertEqual(len(turns), 3)


class SpokenGoodnight(unittest.TestCase):
    WED = [{"time": "00:00", "type": "closedown"}, {"time": "08:00", "type": "program", "title": "Brookside", "media": "b"}]
    THU = [{"time": "08:00", "type": "program", "title": "Rentaghost: Series 2", "media": "r"}]

    def primed(self, closes, at, planned=None):
        p, done = DirectPlayout.__new__(DirectPlayout), threading.Event()
        p._closedown, p._closedown_priming, p._channel_gen = {}, None, 1
        p._live_day_slots = lambda day: {"wednesday": self.WED, "thursday": self.THU}[day]
        asked = []
        p._planned_line = lambda kind, day: asked.append(day) or planned
        Clock.at = at
        with mock.patch.object(direct_playout, "datetime", Clock), \
                mock.patch.object(direct_playout.time, "time", lambda: at.timestamp()), \
                mock.patch("playout.llm_script.generate_line", return_value=None), \
                mock.patch("voiceover_config.resolve_voice_audio", side_effect=lambda t, k: done.set() or "/a.wav"):
            p._prime_closedown_async([{"time": "23:00", "type": "program"}, {"time": closes, "type": "closedown"}], 0)
            self.assertTrue(done.wait(5))
            for t in threading.enumerate():
                if t.name == "prime-closedown":
                    t.join(5)
        self.assertEqual(asked, [p._closedown["key"]])
        return p._closedown

    def test_kept_for_the_day_it_is_said_and_names_the_next_opening(self):
        late = datetime(2026, 12, 30, 23, 0)                        # Wednesday; closes 00:04 on Thursday
        have = self.primed("00:04", late)
        self.assertEqual(have["key"], "thursday")
        self.assertIn("Rentaghost", have["text"])
        have = self.primed("23:56", late)
        self.assertEqual(have["key"], "wednesday")
        self.assertIn("Rentaghost", have["text"])
        have = self.primed("02:08", datetime(2026, 12, 30, 1, 43))  # already Wednesday; opens that morning
        self.assertEqual(have["key"], "wednesday")
        self.assertIn("Brookside", have["text"])

    def test_the_night_plan_only_if_it_names_the_right_programme(self):
        at = datetime(2026, 12, 30, 1, 43)
        self.assertEqual(self.primed("02:08", at, "Back at eight with Brookside.")["text"], "Back at eight with Brookside.")
        self.assertIn("Brookside", self.primed("02:08", at, "Back at eight with Roseanne.")["text"])

    def test_said_over_the_clock_once(self):
        p = DirectPlayout.__new__(DirectPlayout)
        p._safe_exists, p._log_vo = bool, mock.Mock()
        p._closedown = {"key": "wednesday", "text": "Goodnight.", "audio": "/a.wav"}
        Clock.at = datetime(2026, 12, 30, 2, 8)
        with mock.patch.object(direct_playout, "datetime", Clock), \
                mock.patch.object(direct_playout.duration_cache, "get_duration", return_value=9.0):
            self.assertEqual(p._goodnight_vo(), {"audio": "/a.wav", "secs": 9.0})
            self.assertIsNone(p._goodnight_vo())
            p._closedown = {"key": "tuesday", "text": "Goodnight.", "audio": "/a.wav"}
            self.assertIsNone(p._goodnight_vo())

    def test_only_the_sign_off_says_it(self):
        from playout import clock_reel
        p = GoodnightClock().player()
        p._junction_next_title = None
        p._goodnight_vo = mock.Mock(return_value={"audio": "/a.wav", "secs": 40.0})
        p._clock_reel_for = lambda *a: {"path": "/r"}
        with mock.patch.object(clock_reel, "voice_track", return_value="/v.wav") as voice, \
                mock.patch.object(clock_reel, "make_edl", side_effect=lambda reel, hold, v: (hold, v)):
            step = {"type": "card", "hold": 30, "voice": "default"}
            self.assertEqual(p._clock_reel_clip(step, "tvs84", card=True), (30.0, None))
            p._junction_build_local.signing_off = True
            self.assertEqual(p._clock_reel_clip(step, "tvs84", card=True), (40.0 + p._VO_LEAD_SECONDS + 1, "/v.wav"))
            self.assertEqual(p._clock_reel_clip({**step, "voice": "off"}, "tvs84", card=True), (30.0, None))
            self.assertEqual(voice.call_count, 1)


class PastMidnight(unittest.TestCase):
    """A sequence begun before midnight, held to "24:00", which never comes."""
    def run_from(self, start, call):
        t = [0.0]
        def sleep(s):
            t[0] += s
            self.assertLess(t[0], 3 * 3600, "still up long after midnight")
        with mock.patch.object(direct_playout, "_now_secs", lambda: int(start + t[0]) % 86400), \
                mock.patch.object(direct_playout.time, "monotonic", lambda: t[0]), \
                mock.patch.object(direct_playout.time, "sleep", sleep):
            call(t)
        return t[0]

    def test_a_teletext_page_comes_down(self):
        p = GoodnightClock().player()
        p._scheduler, p._scanner = mock.Mock(), mock.Mock()
        p.mpv.get.return_value = 1
        p._pick_from_source = lambda s: {"path": "/m.mp4"}
        p._safe_exists = lambda f: True
        p._live_teletext_specs = lambda *a: [(301, 1), (302, 1)]
        p._other_tracks = lambda *a: []
        p._clear_dog = p._wait_playing = p._reacquire_audio = lambda *a: None
        p._teletext_page_bgra = lambda *a: None
        with mock.patch("teletext_config.load_teletext_config", return_value={"music_source": "m"}), \
                mock.patch("teletext.resolve_page", return_value={"x": 1}):
            took = self.run_from(86400 - 100, lambda t: p._sustain_teletext_live({"page": 399, "seconds": 30}, 86400))
        self.assertAlmostEqual(took, 100, delta=2)

    def test_the_rest_of_the_sign_off_is_left_to_the_new_day(self):
        p, aired = GoodnightClock().player(), []
        p._build_sequence_step = lambda step, _depth=0: [step["type"]]
        p._sustain_step_to = lambda f, *a: aired.append((f, "held"))
        def call(t):
            def part(f, hold, step, *a):
                aired.append(f)
                t[0] += hold
                return True
            p._play_sign_off_part = part
            p._play_sign_off([{"type": "card", "hold": 30}, {"type": "ident", "hold": 30}, {"type": "testcard"}],
                             86400, "x")
        self.run_from(86400 - 20, call)
        self.assertEqual(aired, ["card"])
        del aired[:]
        self.run_from(80000, call)
        self.assertEqual(aired, ["card", "ident", ("testcard", "held")])


if __name__ == "__main__":
    unittest.main()
