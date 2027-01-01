"""The day's opening, and a closedown that goes out as it is made."""
import random
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import direct_playout
import saved_sequences
import schedule_generator as sg
from direct_playout import DirectPlayout
from playout import continuity_script, opening
from tests.test_proper_breaks import RULES

SIX = 6 * 3600
SEQ = {"name": "Good morning", "use_at": ["startup"], "music": {}, "steps": [
    {"type": "fade", "seconds": 1}, {"type": "startup_caption", "hold": 150},
    {"type": "advert_break"}, {"type": "clock", "seconds": 15, "voice": "off"},
    {"type": "ident", "pick": "random", "source": "idents", "voice": "default"},
    {"type": "weather", "when": "today", "voice": "default"}]}


def slot(at, title, mins=60, **k):
    return {"time": at, "title": title, "duration": mins, "type": "films", "media": f"/{title}", **k}


DAY = [{"time": "02:08", "type": "closedown", "duration": 232}, slot("06:00", "Hercules", 103),
       slot("07:43", "Beadle's About", 28), slot("13:00", "Jaws", 120), slot("20:00", "Heat", 170),
       slot("22:30", "Alien", 200), {"time": "02:00", "type": "closedown"}]


def player(**k):
    p = DirectPlayout.__new__(DirectPlayout)
    p.mpv = mock.Mock()
    p.mpv.get.return_value = "/x"
    p.__dict__.update(_stop=threading.Event(), _hold_files=None, _channel_gen=1, _opening=None,
                      _junction_aired_for=None, _overrun_cover_until=0, _seq_step_toured_live=None,
                      _junction_build_local=threading.local(), _junction_next_title=None, _vo={},
                      _log_step_air=lambda *a, **k: None, _log_vo=lambda *a, **k: None)
    p.__dict__.update(k)
    return p


class Wall:
    """A clock for direct_playout and opening, moved on by what is played."""
    def __init__(self, at):
        self.at = float(at)

    def __enter__(self):
        self.ps = [mock.patch.object(direct_playout, "_now_secs", lambda: int(self.at)),
                   mock.patch.object(opening, "_secs_now", lambda: self.at)]
        [x.start() for x in self.ps]
        return self

    def __exit__(self, *a):
        [x.stop() for x in self.ps]


def ready(p, wall, parts, caption="/card", starts=SIX - 200):
    op = {"name": "Good morning", "opens": SIX, "starts": starts, "caption": caption,
          "ready": threading.Event(), "parts": parts, "asked": True}
    op["ready"].set()
    p.aired = []

    def part(f, hold, step, boundary, live_teletext=False, moment=None):
        p.aired.append((f, wall.at))
        wall.at += next(x["secs"] for x in parts if x["file"] == f)
        return True

    def card(f, boundary, hold, loop_held=False):
        p.aired.append((f, wall.at))
        wall.at += hold
    p._play_seq_part, p._play_step_clip = part, card
    p._closing_overrun_secs = lambda: 4
    return op


def bits(*pairs):
    return [{"step": {"type": t}, "file": "/" + t, "secs": s, "ahead": t == "fade"} for t, s in pairs]


class Planning(unittest.TestCase):
    def plan(self, seq=SEQ, day=DAY, **k):
        p = player(**k)
        p._estimate_seq_step_seconds = lambda s: {"fade": 1.0, "clock": 15.0}.get(s["type"], 10.0)
        with mock.patch.object(saved_sequences, "sequence_for_moment", return_value=seq):
            return p._opening_for(SIX, day, 0)

    def test_closedown_stops_early_by_its_length_and_no_adverts(self):
        op = self.plan()
        self.assertEqual(op["starts"], SIX - (1 + 150 + 15 + 20 + 10))
        self.assertNotIn("advert_break", [s["type"] for s in op["steps"]])

    def test_none_without_a_sequence_or_a_night_to_end(self):
        self.assertIsNone(self.plan(seq=None))
        self.assertIsNone(self.plan(day=[{**DAY[0], "time": "05:57"}] + DAY[1:]))
        self.assertIsNone(self.plan(day=[DAY[0], {"type": "adverts"}]))


class Playing(unittest.TestCase):
    PARTS = (("fade", 1.6), ("clock", 15.6), ("ident", 18.0), ("weather", 9.0))

    def play(self, at, **k):
        p = player()
        with Wall(at) as wall:
            op = ready(p, wall, bits(*self.PARTS), **k)
            return p, p._play_opening(op), wall.at

    def test_the_last_item_ends_as_the_programme_is_due(self):
        for late in (0, 3, 60):
            p, ok, end = self.play(SIX - 200 + late)
            self.assertTrue(ok)
            self.assertEqual([f for f, _ in p.aired], ["/fade", "/card", "/clock", "/ident", "/weather"])
            self.assertAlmostEqual(end, SIX, delta=0.1)
            with mock.patch.object(direct_playout, "_now_secs", return_value=SIX):
                self.assertTrue(p._junction_already_aired_for(SIX))

    def test_a_few_seconds_over_are_the_cards_and_not_the_programmes(self):
        for over in (3, 5, 7):
            p, ok, end = self.play(SIX - 44.2 - over)
            self.assertEqual([f for f, _ in p.aired][1], "/card")
            self.assertAlmostEqual(end, SIX, delta=0.1)

    def test_with_no_card_of_its_own_the_test_card_takes_up_the_time(self):
        p = player(_testcard_file=lambda: "/test")
        with Wall(SIX - 60) as wall:
            p._play_opening(ready(p, wall, bits(*self.PARTS), caption=None))
            self.assertAlmostEqual(wall.at, SIX, delta=0.1)
        self.assertEqual(p.aired[1][0], "/test")

    def test_joined_late_it_loses_items_from_the_front(self):
        p, ok, end = self.play(SIX - 30)
        self.assertEqual([f for f, _ in p.aired], ["/card", "/ident", "/weather"])
        self.assertAlmostEqual(end, SIX, delta=0.1)

    def test_too_late_or_nothing_made_is_left_to_the_ordinary_junction(self):
        self.assertFalse(self.play(SIX - 3)[1])
        p = player()
        with Wall(SIX - 200) as wall:
            self.assertFalse(p._play_opening(ready(p, wall, [])))
        self.assertIsNone(p._junction_aired_for)

    def test_joined_late_the_cards_are_taken_up_where_they_would_be(self):
        with Wall(SIX - 80) as w:
            p = player()
            op = ready(p, w, bits(("clock", 20)))
            op["scored"] = 180.0
            starts = []

            def card(f, boundary, hold, loop_held=False, start=0.0):
                starts.append(start)
                w.at += hold
            p._play_step_clip = card
            p._play_opening(op)
        self.assertEqual(starts, [120.0])

    def test_waiting_for_it_the_card_goes_up_once(self):
        p = player()
        with Wall(SIX - 60) as wall:
            op = ready(p, wall, bits(*self.PARTS))
            op["ready"].clear()
            threading.Timer(1.8, op["ready"].set).start()
            self.assertTrue(p._play_opening(op))
        self.assertEqual(p.mpv.loadfile.call_args_list, [mock.call("/card")])
        self.assertEqual(p.aired[-1][0], "/weather")

    def test_somebody_taking_the_screen_ends_it(self):
        p = player()
        with Wall(SIX - 200) as wall:
            op = ready(p, wall, bits(*self.PARTS))
            card = p._play_step_clip

            def taken(*a, **k):
                card(*a, **k)
                p._hold_files = ["/tape"]
            p._play_step_clip = taken
            self.assertTrue(p._play_opening(op))
        self.assertEqual([f for f, _ in p.aired], ["/fade", "/card"])

    def test_the_fill_closes_down_to_its_start_then_opens(self):
        p = player(_current_programme={"title": "Late film"})
        done = []
        p._opening_for = lambda *a: {"starts": SIX - 200, "opens": SIX}
        p._prepare_opening = lambda *a: done.append("made")
        p._hold_closedown = lambda until: done.append(until)
        p._play_opening = lambda op: done.append("opened") or True
        with Wall(3 * 3600):
            p._fill_slack_to(SIX, DAY, 0)
        self.assertEqual(done, ["made", SIX - 200, "opened"])
        done.clear()
        p._play_opening = lambda op: False
        with Wall(3 * 3600):
            p._fill_slack_to(SIX, DAY, 0)
        self.assertEqual(done, ["made", SIX - 200, SIX])

    def test_a_channel_left_while_its_clock_is_made_says_nothing_more(self):
        """TVS, 1 January 2027: its opening's clock took half a minute, the channel was
        changed and the hold gone by then, and its closedown went out on PDNN."""
        for late in ("_opening_for", "_prepare_opening"):
            p = player(_current_programme=None)
            p._tuned_gen = p._channel_gen = 4
            aired = []
            p._opening_for = lambda *a: {"starts": SIX - 200, "opens": SIX}
            p._prepare_opening = lambda *a: None
            made = getattr(p, late)

            def slow(*a, p=p, made=made):
                p._channel_gen = 5
                return made(*a)
            setattr(p, late, slow)
            p._closed_until = lambda until: aired.append("closedown")
            p._play_opening = lambda op: aired.append("opening") or True
            with self.subTest(late=late), Wall(3 * 3600):
                p._fill_slack_to(SIX, DAY, 0)
                self.assertEqual(aired, [])

    def test_joined_a_minute_before_and_not_made_the_programme_is_on_time(self):
        """Coast, 2026-12-31: tuned in at 08:58:54, it began a sign-off at
        08:59:58, and the nine o'clock programme started at 09:02."""
        p = player(_current_programme=None)
        played = []
        p._testcard_file = lambda: "/test"
        p._prepare_opening = lambda *a: None
        p._play_junction_sequence = lambda *a, **k: played.append(a[0]) or True
        for left, card in ((40, True), (2, True), (1, False)):
            with self.subTest(left=left), Wall(SIX - 66) as wall:
                p._junction_aired_for, played[:] = None, []
                op = ready(p, wall, [])
                p._opening_for = lambda *a, op=op: op
                p._load_and_hold = lambda *a, **k: None

                def play(op, wall=wall, left=left):     # waits for what never comes
                    wall.at = SIX - left
                    return False
                p._play_opening = play
                op["starts"] = SIX - 300
                p._fill_slack_to(SIX, DAY, 0)
                self.assertEqual(played, [])
                self.assertEqual([f for f, _at in p.aired], ["/card"] if card else [])
                self.assertLessEqual(wall.at, SIX)
                self.assertTrue(p._junction_already_aired_for(SIX))
                self.assertEqual(p.mpv.command.call_args.args, ("set_property", "loop-file", "no"))

    def test_no_sign_off_is_begun_in_the_last_minute(self):
        for left, want in ((3600, ["closedown"]), (91, ["closedown"]), (60, []), (2, [])):
            p, began = player(), []
            p._play_junction_sequence = lambda m, *a, **k: began.append(m) or True
            p._testcard_file = lambda: None
            with self.subTest(left=left), Wall(SIX - left):
                p._hold_closedown(SIX)
            self.assertEqual(began, want)


class Making(unittest.TestCase):
    def test_the_clock_is_made_for_its_second_and_the_music_runs_on(self):
        p = player()
        steps = [s for s in SEQ["steps"] if s["type"] != "advert_break"]
        op = {"key": ("d", SIX, 1, "/f"), "steps": steps, "cap": 1, "opens": SIX, "starts": SIX - 200,
              "epoch": 1_800_000_000.0, "slots": DAY, "first": 1, "music": {"path": "/m"}, "caption": None}
        made, music = {}, ("/m", 100.0, -6.0)
        p._opening_caption = lambda o: "/card"
        p._opening_music = lambda o: music
        p._build_sequence_step = lambda s: ["/" + s["type"]]
        p._opening_ident = lambda o, s: ["/ident"]
        p._is_clock_card = lambda s: False
        p._estimate_seq_step_seconds = lambda s: 1.0

        def clock(o, m, airs, title, carry, played):
            made.update(airs=airs, title=title, carry=carry, played=played)
            m["music"] = True
            return "/clock"
        p._opening_clock = clock
        p._opening_scored = lambda card, mu, secs, fade: made.update(shown=secs, fade=fade) or "/scored"
        with mock.patch.object(opening.duration_cache, "get_duration",
                               lambda f, **k: {"/ident": 17.4, "/weather": 8.4, "/m": 3600.0}[f]):
            p._make_opening(op)
        rest = 15.6 + 18.0 + 9.0
        self.assertAlmostEqual(made["airs"], op["epoch"] - rest)
        self.assertEqual((made["title"], made["carry"]), ("Hercules", music))
        self.assertAlmostEqual(made["shown"], 200 - 1.6 - rest)
        self.assertEqual(made["played"], made["shown"])
        self.assertFalse(made["fade"])          # it dies away under the clock instead
        self.assertEqual([x["file"] for x in op["parts"]], ["/fade", "/clock", "/ident", "/weather"])
        self.assertEqual(op["caption"], "/scored")


    def test_cards_after_the_caption_belong_to_it(self):
        p = player()
        p._is_clock_card = lambda s: s["asset_id"] == "clock"
        p._estimate_seq_step_seconds = lambda s: 5.0

        def card(a, voice="off"):
            return {"type": "card", "asset_id": a, "hold": 100, "voice": voice}
        seq = {"name": "x", "steps": [{"type": "fade", "seconds": 1}, {"type": "startup_caption", "hold": 100},
                                      card("a"), card("b"), card("clock", "default"), card("c")]}
        with mock.patch.object(saved_sequences, "sequence_for_moment", return_value=seq):
            op = p._opening_for(SIX, DAY, 0)
        self.assertEqual(op["cards"], [2, 3])
        self.assertEqual(op["opens"] - op["starts"], 505)

    def test_a_long_start_up_begins_a_quarter_of_an_hour_before(self):
        p = player()
        p._is_clock_card = lambda s: False
        p._estimate_seq_step_seconds = lambda s: s.get("seconds", 5.0)
        # The emblems, five cards, the clock; as they come back from being saved.
        steps = ([{"type": "fade", "seconds": 1.5}, {"type": "startup_caption", "hold": 158}]
                 + [{"type": "card", "pick": "one", "asset_id": a, "hold": 145 if n else 150, "voice": "off"}
                    for n, a in enumerate("abcde")]
                 + [{"type": "clock", "seconds": 12, "voice": "default"}])
        seq = {"name": "x", "steps": saved_sequences.normalise_steps(steps)}
        with mock.patch.object(saved_sequences, "sequence_for_moment", return_value=seq):
            op = p._opening_for(SIX, DAY, 0)
        self.assertEqual(op["cards"], [2, 3, 4, 5, 6])
        self.assertAlmostEqual(op["opens"] - op["starts"], 900, delta=5)

    def film(self, secs, drawn=("a", "b")):
        """[(clip, how many times)] of a caption and two cards."""
        import producer
        p = player()
        op = {"key": ("film", secs, drawn), "epoch": 1_800_000_000.0, "cap": 0, "cards": [1, 2], "steps": [
            {"type": "startup_caption", "hold": 100},
            *({"type": "card", "asset_id": a, "hold": 200} for a in "ab")]}
        runs = {}

        def run(cmd, out):
            runs[str(out)] = float(cmd[cmd.index("-an") + 2])
            return str(out)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(opening, "CACHE_DIR", Path(d)), \
                mock.patch.object(p, "_opening_run", run), \
                mock.patch.object(producer, "_load_registry", return_value=[{"kinds": ["startup"]}]), \
                mock.patch.object(producer, "render_still", lambda k, c, t, o: o.write_text("caption")), \
                mock.patch.object(producer, "render_still_by_id", lambda a, c, o: a in drawn and o.write_text(a)):
            made = p._opening_film(op, secs)
            files = [x.split("'")[1] for x in Path(made).read_text().splitlines()[1:]]
        return [runs[f] for f in files], len(runs)

    def test_a_quarter_of_an_hour_is_a_few_short_clips(self):
        clips, made = self.film(900.0)
        self.assertEqual(sum(clips), 906)           # a little over, never short
        self.assertLessEqual(made, 9)

    def test_a_card_with_nothing_on_it_gives_its_time_to_the_rest(self):
        self.assertEqual(sum(self.film(900.0, drawn=("a",))[0]), 906)

    def test_a_short_tune_is_whole_and_ends_with_the_cards(self):
        p, op = player(), {"opens": SIX, "starts": SIX - 260}
        with mock.patch.object(opening.duration_cache, "get_duration", return_value=219.0):
            m = ("/four", 5.0, -6.0)
            self.assertTrue(p._opening_whole(op, m))
            self.assertEqual(p._opening_timed(m, 230.0)[1], -11.0)      # quiet first
            self.assertEqual(p._opening_timed(m, 209.0)[1], 10.0)       # or a little way in
            self.assertEqual(p._opening_timed(m, 500.0)[1], 157.0)      # or round again
        with mock.patch.object(opening.duration_cache, "get_duration", return_value=3600.0):
            self.assertFalse(p._opening_whole(op, m))

    def test_with_no_ident_the_clock_says_good_morning(self):
        p = player()
        p._clock_step_hold = lambda s, c: 20.0
        p._clock_vo = lambda *a, **k: {"audio": "/time", "secs": 5.0}
        p._opening_greeting = mock.Mock(return_value={"audio": "/morning", "secs": 25.0})
        clock = {"type": "clock", "voice": "default"}
        op = {"steps": [clock], "epoch": 0}
        for _ in range(2):
            vo, hold = p._opening_clock_voice(op, clock, "X")
        self.assertEqual((vo["audio"], hold), ("/morning", 25.0 + p._VO_LEAD_SECONDS + 1.0))
        p._opening_greeting.assert_called_once()
        op["steps"].append({"type": "ident", "voice": "default"})
        self.assertEqual(p._opening_clock_voice(op, clock, "X")[0]["audio"], "/time")

    def test_made_once_twenty_minutes_ahead_and_a_failure_is_not_waited_for(self):
        op = {"opens": SIX, "starts": SIX - 200, "asked": False, "ready": threading.Event(), "parts": ["x"],
              "name": "Good morning"}
        p, asked = player(), []
        p._ready_for_opening = lambda opens, slots, idx, lead, then: asked.append((opens, lead)) or then()
        p._make_opening = mock.Mock(side_effect=RuntimeError("no card"))
        with self.assertLogs("playout.opening", "ERROR"):
            p._prepare_opening(op, DAY, 0)
            p._prepare_opening(op, DAY, 0)
        self.assertEqual(asked, [(SIX, 1400)])
        self.assertTrue(op["ready"].is_set())
        self.assertEqual(op["parts"], [])


class Words(unittest.TestCase):
    def pick(self, ratings=None):
        with mock.patch("playout.llm_script.sidecar", lambda f: {"rating": (ratings or {}).get(f)}):
            return opening.highlights(DAY, 1)

    def test_one_from_the_day_and_one_from_the_evening(self):
        self.assertEqual(self.pick(), [("Jaws", "13:00"), ("Heat", "20:00")])
        self.assertEqual(self.pick({"/Heat": "18"}), [("Jaws", "13:00")])     # and never 22:30's

    def test_the_greeting(self):
        with mock.patch("station_identity.name", return_value="ETV"):
            line = continuity_script.opening_line("Hercules", self.pick(), 6, random.Random(1))
            self.assertTrue(line.startswith("Good morning"))
            for words in ("ETV", "Hercules", "Later today at one o'clock, Jaws.",
                          "And tonight at eight o'clock, Heat."):
                self.assertIn(words, line)
            self.assertTrue(continuity_script.opening_line("X", [], 14).startswith("Good afternoon"))


class Allowance(unittest.TestCase):
    def test_the_first_programme_needs_no_junction(self):
        g = sg.TVScheduleGenerator(None)
        g._advert_rules = lambda: RULES
        junction = {"steps": [{"type": "advert_break"}, {"type": "ident", "voice": "default"}]}

        def seqs(startup):
            return lambda moment, now=None: startup if moment == "startup" else junction
        g.hours = (6, 2)
        for startup, first in ((SEQ, True), (None, False)):
            with mock.patch.object(saved_sequences, "sequence_for_moment", side_effect=seqs(startup)):
                self.assertEqual(g._junction_sequence_seconds(360) == 0, first)
                self.assertEqual(g._junction_split_estimate(360) == (0.0, 0.0), first)
                self.assertEqual(g._junction_wants_adverts("06:00"), not first)
                self.assertGreater(g._junction_sequence_seconds(420), 0)
                self.assertTrue(g._junction_wants_adverts("07:00"))
        g.hours = (6, 6)            # never closes: nothing comes before its first programme
        with mock.patch.object(saved_sequences, "sequence_for_moment", side_effect=seqs(SEQ)):
            self.assertGreater(g._junction_sequence_seconds(360), 0)


class SignOff(unittest.TestCase):
    """28 December 2026: 23 minutes of test card while 40 clips nobody saw were made."""
    CARD, FADE = {"type": "card", "hold": 30}, {"type": "fade", "seconds": 10}
    TEXT, SNOW = {"type": "teletext", "page": 399, "hold": 7200}, {"type": "standby", "mode": "static"}

    def play(self, steps, live=True):
        p = player()
        self.made, self.aired = [], []

        def build(step, _depth=0):
            self.made.append(step["type"])
            return [f"/{step['type']}{i}" for i in range(3 if step["type"] == "teletext" else 1)]
        p._build_sequence_step = build
        p._clear_hold_playback_state = lambda: None
        p._warm_teletext = lambda step: self.made.append("pages fetched")
        p._ensure_junction_holder = lambda m: None
        p._sustain_teletext_live = lambda step, target: live and (self.aired.append(("live", target)) or True)

        def part(f, hold, step, boundary, live_teletext=False, moment=None):
            self.aired.append((f, hold))
            return len(self.aired) < 9
        p._play_seq_part = part
        p._sustain_step_to = lambda f, step, boundary: self.aired.append((f, "held"))
        with Wall(8000):
            p._play_sign_off(steps, SIX, "closedown2")
        return p

    def test_no_clips_of_pages_that_are_shown_live(self):
        p = self.play([self.CARD, self.FADE, self.TEXT, self.SNOW])
        self.assertEqual(self.made, ["card", "fade", "pages fetched", "standby"])
        self.assertEqual(self.aired, [("/card0", 30), ("/fade0", None), ("live", 15200), ("/standby0", "held")])
        self.assertTrue(p._sign_off_aired)

    def test_teletext_last_runs_to_the_opening(self):
        self.play([self.CARD, {**self.TEXT, "hold": 60}])
        self.assertEqual(self.aired, [("/card0", 30), ("live", SIX)])

    def test_clips_after_all_with_no_music(self):
        self.play([self.TEXT, self.SNOW], live=False)
        self.assertEqual(self.aired, [("/teletext0", 2400), ("/teletext1", 2400), ("/teletext2", 2400),
                                      ("/standby0", "held")])
        self.play([self.TEXT], live=False)
        self.assertEqual([f for f, _ in self.aired], ["/teletext0", "/teletext1", "/teletext2"] * 3)

    def test_nothing_made(self):
        p = player(_ensure_junction_holder=lambda m: None)
        p._build_sequence_step = lambda step, _depth=0: []
        with Wall(8000):
            p._play_sign_off([self.CARD], SIX, "x")
        self.assertFalse(p._sign_off_aired)

    def test_a_hold_ends_the_wait(self):
        p = player(_ensure_junction_holder=lambda m: None)
        p._build_sequence_step = lambda step, _depth=0: time.sleep(5) or []
        threading.Timer(0.3, lambda: setattr(p, "_hold_files", ["/tape"])).start()
        t = time.monotonic()
        p._play_sign_off([self.CARD], SIX, "x")
        self.assertLess(time.monotonic() - t, 2)
        self.assertTrue(p._sign_off_aired)


if __name__ == "__main__":
    unittest.main()
