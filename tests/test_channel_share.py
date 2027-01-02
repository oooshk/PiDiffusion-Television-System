"""Stations that share a channel number: a children's channel until six and another
until two, Thames and London Weekend, TV-am in the mornings."""
import json
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import channel_share as cs
import channels
import direct_playout
import duration_cache
import saved_sequences
import schedule_generator as sg
from direct_playout import DirectPlayout

EVERY = list(cs.DAYS)
EVENING = {"days": EVERY, "from": "18:00", "to": "02:00"}
WEEKEND = {"from_day": "friday", "from": "17:15", "to_day": "monday", "to": "06:00"}
BREAKFAST = {"days": EVERY, "from": "06:25", "to": "09:25"}
MON = datetime(2027, 1, 4)              # a Monday


def shows(*spells, step=30):
    """A day listed from one time to another, in minutes from midnight."""
    out = []
    for a, b in spells:
        out += [{"time": f"{m // 60 % 24:02d}:{m % 60:02d}", "duration": step, "type": "programs", "title": f"at {m}",
                 "media": f"/m{m}.mp4"} for m in range(a, b, step)]
    end = spells[-1][1]
    return out + [{"time": f"{end // 60 % 24:02d}:{end % 60:02d}", "duration": 60, "type": "closedown", "title": "Closedown"}]


class Station(unittest.TestCase):
    """Three stations: 7 Kids (06:00 to 18:00), 8 Living (18:00 to 02:00), 9 Other."""
    KIDS, LIVING = [(360, 1080)], [(1080, 1560)]

    def setUp(self):
        d = self.enterContext(TemporaryDirectory())
        root = Path(d)
        for a, v in (("CONFIG_DIR", root), ("_CHANNELS_PATH", root / "channels.json"), ("_CHANNEL_CONFIG_DIR", root / "channels")):
            self.enterContext(mock.patch.object(channels, a, v))
        self.root = root
        (root / "channels.json").write_text(json.dumps({"current": 7, "channels": [
            {"number": n, "id": i, "name": name, "sources": None} for n, i, name in
            ((3, "main", "Main"), (7, "kids", "Kids"), (8, "living", "Living"), (9, "other", "Other"))]}))
        for i, spells in (("kids", self.KIDS), ("living", self.LIVING), ("other", [(360, 1440)])):
            self.list(i, spells)

    def list(self, cid, spells):
        (self.root / "channels" / cid).mkdir(parents=True, exist_ok=True)
        (self.root / "channels" / cid / "schedule.json").write_text(json.dumps({d: shows(*spells) if spells else [] for d in cs.DAYS}))

    def share(self, *times, who=8, **k):
        r = cs.put(who, {"with": 7, "times": list(times), **k})
        self.assertNotIn("error", r)
        return r


class TheRota(Station):
    def whose(self, day, hhmm):
        h, m = map(int, hhmm.split(":"))
        return cs.turn(7, MON + timedelta(days=EVERY.index(day), hours=h, minutes=m))[0]

    def test_by_the_hour_and_past_midnight(self):
        self.share(EVENING)
        self.assertEqual([self.whose("monday", t) for t in ("01:59", "02:00", "17:59", "18:00", "23:59")], [8, 7, 7, 8, 8])
        self.assertEqual(self.whose("sunday", "23:00"), 8)

    def test_from_friday_teatime_to_monday_morning(self):
        self.share(WEEKEND)
        got = [self.whose(*w) for w in (("friday", "17:14"), ("friday", "17:15"), ("saturday", "12:00"), ("sunday", "23:00"),
                                        ("monday", "05:59"), ("monday", "06:00"), ("wednesday", "20:00"))]
        self.assertEqual(got, [7, 8, 8, 8, 8, 7, 7])
        who, a, b = cs.turn(7, MON + timedelta(hours=1))        # Monday, still the weekend's
        self.assertEqual((who, a, b), (8, MON - timedelta(days=2, hours=6, minutes=45), MON + timedelta(hours=6)))

    def test_three_on_one_number(self):
        self.share(WEEKEND)
        self.assertIn("would both be on on Saturday at 06:25", cs.put(9, {"with": 7, "times": [BREAKFAST]})["error"])
        self.share({**BREAKFAST, "days": EVERY[:5]}, who=9)
        self.assertEqual([self.whose("monday", t) for t in ("05:00", "06:10", "06:25", "09:24", "09:25")], [8, 7, 9, 9, 7])

    def test_turns_that_meet_are_one(self):
        self.share({"days": ["monday"], "from": "12:00", "to": "18:00"}, {"days": ["monday"], "from": "18:00", "to": "20:00"})
        self.assertEqual(cs.turn(7, MON + timedelta(hours=13))[1:], (MON + timedelta(hours=12), MON + timedelta(hours=20)))

    def test_what_is_refused(self):
        for raw, why in (({"with": 7, "times": []}, "Say when"), ({"with": 8, "times": [EVENING]}, "Choose the channel"),
                         ({"with": 7, "times": [{"days": [], "from": "1:00", "to": "2:00"}]}, "at least one day"),
                         ({"with": 7, "times": [{"days": EVERY, "from": "18:00", "to": "18:00"}]}, "same time"),
                         ({"with": 7, "times": [{"days": EVERY, "from": "18:00", "to": "18:05"}]}, "at least 15"),
                         ({"with": 7, "times": [{"days": EVERY, "from": "teatime", "to": "18:05"}]}, "hours and minutes"),
                         ({"with": "x", "times": [EVENING]}, "Choose the channel"),
                         ({"with": 7, "times": [EVENING, {"days": ["monday"], "from": "20:00", "to": "21:00"}]}, "overlap")):
            with self.subTest(why):
                self.assertIn(why, cs.put(8, raw)["error"])
        self.share(EVENING)
        self.assertIn("itself a guest", cs.put(9, {"with": 8, "times": [EVENING]})["error"])
        self.assertIn("already has", cs.put(7, {"with": 9, "times": [EVENING]})["error"])

    def test_the_buttons_pass_a_guest_by(self):
        self.assertEqual(channels.step(1, 7), 8)
        self.share(EVENING)
        self.assertEqual((channels.step(1, 7), channels.step(1, 8), channels.step(-1, 9)), (9, 9, 7))
        self.assertEqual(cs.host(8), 7)
        cs.put(8, None)
        self.assertEqual((channels.step(1, 7), cs.host(8)), (8, 8))

    def test_its_number_goes_with_a_change_and_it_outlives_its_host(self):
        self.share(EVENING)
        channels.update(7, {"number": 5})
        self.assertEqual(cs.host(8), 5)
        channels.remove(5)
        self.assertEqual((cs.host(8), [c["number"] for c in cs.dials()]), (8, [3, 8, 9]))

    def test_nothing_is_said_of_sharing_until_somebody_does(self):
        channels.save(channels.load())
        self.assertNotIn("shares", (self.root / "channels.json").read_text())


class WhoIsOn(Station):
    def at(self, h, m=0, day=0):
        return MON + timedelta(days=day, hours=h, minutes=m)

    def test_on_the_clock_when_both_are_on_the_air(self):
        self.share(EVENING)
        self.assertEqual(cs.on(7, self.at(17)), (7, self.at(18)))
        self.assertEqual(cs.on(7, self.at(18)), (8, self.at(29, 30)))

    def test_the_last_one_on_sees_the_night_out(self):
        self.share(EVENING)
        self.assertEqual(cs.on(7, self.at(27))[0], 8)               # three in the morning
        self.assertEqual(cs.on(7, self.at(29, 30)), (7, self.at(42)))     # half an hour before the children's

    def test_one_with_nothing_listed_still_has_its_turn(self):
        self.share(EVENING)
        self.list("living", None)
        self.assertEqual(cs.on(7, self.at(19))[0], 8)

    def test_the_guide_has_one_row_and_says_whose_each_is(self):
        self.list("kids", [(360, 1440)])                            # made before it was shared
        self.share(EVENING)
        self.assertGreater(cs._clash(7), 0)
        rows = cs.listings(7, self.at(17), self.at(26, 30))
        self.assertEqual([(r["start"].hour, r["channel"]) for r in rows if r["start"].minute == 0][:4], [(17, 7), (18, 8), (19, 8), (20, 8)])
        self.assertEqual((rows[-1]["type"], rows[-1]["start"], rows[-1]["channel"]), ("closedown", self.at(26), 8))
        self.assertTrue(all(a["end"] <= b["start"] for a, b in zip(rows, rows[1:])))

    def test_the_guides_picture(self):
        from playout import epg
        self.share(EVENING)
        info = epg.render_epg(None, now=self.at(17, 40), on_air=7, focus_channel=7, focus_at=self.at(18))
        self.assertEqual((info["rows"], info["focused"]["channel"], info["focused"]["title"]), (3, 8, "at 1080"))


class ABuiltDay(Station):
    """The day is laid out round the other station's turn."""
    def hours(self, cid, start, end):
        (self.root / "channels" / cid / "auto_generate_config.json").write_text(json.dumps({"start_hour": start, "end_hour": end}))

    def day(self, number, day="monday", hours=(6, 24), film=1770.0):
        library = [{"path": f"/p{i}.mp4", "filename": f"p{i}.mp4", "metadata": {}} for i in range(200)]
        picked = iter(library)
        with channels.scoped(number), mock.patch.object(saved_sequences, "sequence_for_moment", lambda m, *a: {
                "steps": [{"type": "card", "hold": 30}, {"type": "teletext"}]} if m == "closedown" else None), \
                mock.patch.object(duration_cache, "get_duration", lambda p, probe=True, raw=False: film), \
                mock.patch.object(duration_cache, "flush"):
            g = sg.TVScheduleGenerator(None, hours=hours)
            g.media_scanner = mock.Mock(sources={"programs": {}})
            g.media_scanner.seasonal_mix.return_value = []
            g._advert_rules = lambda: {"enabled": False}
            g._get_recurring_anchors = lambda d: []
            g._get_media_for_slot = lambda *a, **k: next(picked)
            g._choose_content_type = lambda *a: "programs"
            g._pick_media_fitting = g._pick_gap_programme = g._pick_short_filler = lambda *a, **k: None
            g._swap_to_meet_anchor = lambda *a: False
            g._fill_reconciled_gap = lambda *a: 0.0
            g._reserve_anchor_shows = lambda d: None
            return g.generate_day_schedule(day)

    @staticmethod
    def span(slots):
        out, last = [], 0
        for s in slots:
            h, m = map(int, s["time"].split(":"))
            at = h * 60 + m
            at += 1440 if at < last else 0
            last = at
            out.append((at, at + s["duration"], s))
        return out

    def test_the_children_finish_in_time_to_say_goodnight(self):
        self.share(EVENING)
        slots = self.span(self.day(7))
        away = [x for x in slots if x[2].get("away")]
        self.assertEqual([(a, b, s["title"], s["away"]["at"]) for a, b, s in away], [(1078, 1440, "Living", 1080)])
        real = [x for x in slots if x[2]["type"] == "programs"]
        self.assertEqual(real[0][0], 360)
        self.assertLessEqual(max(b for _a, b, _s in real), 1078)
        self.assertGreater(max(b for _a, b, _s in real), 1040)
        self.assertEqual(slots[-1][1], 1440 + 360)

    def test_the_evening_station_keeps_the_hours_of_its_turn(self):
        self.share(EVENING)
        self.hours("kids", 6, 18)
        slots = self.span(self.day(8, hours=(9, 24)))
        real = [x for x in slots if x[2]["type"] == "programs"]
        self.assertEqual(real[0][0], 1080)
        self.assertGreater(real[-1][1], 1500)
        self.assertFalse(any(s.get("away") for _a, _b, s in slots))     # nobody is waiting at two
        self.assertEqual((slots[0][0], slots[0][1]), (0, 1080))

    def test_breakfast_is_cut_out_of_the_morning_to_the_minute(self):
        self.share(BREAKFAST, who=9, goodbye=False)
        slots = self.span(self.day(7))
        (a, b, s), = [x for x in slots if x[2].get("away")]
        self.assertEqual((a, b, s["away"]["number"]), (384, 565, 9))
        after = next(x for x in slots if x[0] >= 565)
        self.assertEqual((after[0], after[2]["type"]), (565, "programs"))
        self.hours("kids", 5, 24)
        mine = self.span(self.day(9, hours=(6, 24)))
        real = [x for x in mine if x[2]["type"] == "programs"]
        self.assertEqual(real[0][0], 385)
        self.assertLessEqual(real[-1][1], 564)

    def test_london_weekend(self):
        self.share(WEEKEND)
        self.hours("kids", 6, 24)
        friday, saturday, monday = (self.span(self.day(8, day=d)) for d in ("friday", "saturday", "monday"))
        self.assertEqual(next(a for a, _b, s in friday if s["type"] == "programs"), 17 * 60 + 15)
        self.assertEqual(next(a for a, _b, s in saturday if s["type"] == "programs"), 360)
        self.assertFalse(any(s["type"] == "programs" for _a, _b, s in monday))
        self.assertFalse(any(s["type"] == "programs" for _a, _b, s in self.span(self.day(7, day="saturday"))))
        thames = [x for x in self.span(self.day(7, day="friday")) if x[2]["type"] == "programs"]
        self.assertLessEqual(thames[-1][1], 17 * 60 + 15)

    def test_a_channel_that_shares_nothing_is_as_it_was(self):
        slots = self.day(9)
        self.assertFalse(any(s.get("away") for s in slots))
        self.assertEqual([s["type"] for s in slots].count("closedown"), 2)


class HandingOver(Station):
    NOW = MON + timedelta(hours=17, minutes=50)

    def player(self, number=7):
        p = DirectPlayout.__new__(DirectPlayout)
        p._stop, p._hold_files, p.mpv = threading.Event(), None, mock.Mock()
        p._channel_number, p._channel_gen, p._closing_down, p._offair = number, 0, False, False
        p._junction_aired_for = None
        p.said = []
        p._now = {}

        def wait(until, *a, **k):
            p.said.append(("fill", until))
            self.now = MON + timedelta(seconds=until)
        p._fill_slack_to = wait

        def sign(steps, until, name, *a):
            p.said.append(("goodnight", len(steps), until, p._closing_down))
            self.now = MON + timedelta(seconds=until)
        p._play_sign_off = sign

        def play(files, first, until, overrun_seconds=0, programme=False):
            p.said.append((files[0], p._channel_number))
            self.now += timedelta(seconds=20)
        p._play_slot = play

        def apply(chan):
            p._channel_number, p._channel_gen = chan["number"], p._channel_gen + 1
        p._apply_channel = apply
        p._after_landing = lambda: None
        p._make_next_ident = lambda who, at: setattr(p, "_next_on", {"key": (who, at), "clip": f"/ident{who}", "ready": mock.Mock()})
        return p

    def setUp(self):
        super().setUp()
        self.now, me = self.NOW, self
        real = datetime

        class Clock(real):
            @classmethod
            def now(cls, tz=None):
                return me.now
        from playout import handover
        for m in (cs, handover, direct_playout):
            self.enterContext(mock.patch.object(m, "datetime", Clock))
        secs = lambda: int((self.now - MON).total_seconds()) % 86400        # noqa: E731
        self.enterContext(mock.patch.object(handover, "_secs_now", secs))
        self.enterContext(mock.patch.object(direct_playout, "_now_secs", secs))
        self.enterContext(mock.patch.object(duration_cache, "get_duration", lambda f, **k: 20.0))
        self.enterContext(mock.patch.object(saved_sequences, "sequence_for_moment", lambda m, *a: {"steps": [
            {"type": "card", "hold": 30}, {"type": "fade", "seconds": 2}, {"type": "teletext"}, {"type": "standby"}]}))

    SLOTS = [{"time": "17:20", "type": "programs", "duration": 28}, {"time": "17:58", "type": "closedown", "away": {}, "duration": 482}]

    def test_goodnight_then_the_next_ones_ident_then_its_programme_on_time(self):
        self.share(EVENING)
        p = self.player()
        self.assertTrue(p._hand_over_after(self.SLOTS, 0))
        six = 18 * 3600
        self.assertEqual(p.said, [("fill", six - 52), ("goodnight", 2, six - 20, True), ("/ident8", 8)])
        self.assertEqual((p._channel_number, self.now), (8, MON + timedelta(hours=18)))
        self.assertTrue(p._came_in_on({"time": "18:00"}))           # from its beginning, with no second introduction
        self.assertFalse(p._came_in_on({"time": "18:30"}))
        self.assertTrue(p._junction_already_aired_for(six))
        self.assertFalse(p._hand_over_now())
        p.mpv.look_apply.assert_called_once()

    def test_no_goodnight_if_it_was_not_wanted(self):
        self.share(EVENING, goodbye=False)
        p = self.player()
        p._hand_over_after(self.SLOTS, 0)
        self.assertEqual([x[0] for x in p.said], ["fill", "/ident8"])

    def handing(self, p, farewell="/farewell7", ready=True):
        said = threading.Event()
        if ready:
            said.set()
        p._make_next_ident = lambda who, at: setattr(p, "_next_on", {
            "key": (who, at), "clip": f"/ident{who}", "ready": mock.Mock(), "farewell": farewell, "said": said})
        real = p._play_sign_off

        def sign(steps, until, name, *a):
            p.steps = steps
            real(steps, until, name)
        p._play_sign_off = sign
        return said

    def test_the_last_words_are_who_is_next_over_its_own_ident(self):
        self.share(EVENING)
        p = self.player()
        self.handing(p)
        self.assertTrue(p._hand_over_after(self.SLOTS, 0))
        self.assertEqual([(s["type"], s.get("path")) for s in p.steps],
                         [("card", None), ("fade", None), ("bumper", "/farewell7"), ("fade", None)])
        six = 18 * 3600
        self.assertEqual((p.said[1][2], p.said[-1]), (six - 20, ("/ident8", 8)))
        self.assertEqual(self.now, MON + timedelta(hours=18))

    def test_with_no_time_for_a_closedown_it_is_only_that(self):
        self.share(EVENING)
        self.now = MON + timedelta(hours=17, minutes=59, seconds=15)
        p = self.player()
        self.handing(p)
        self.assertTrue(p._hand_over_after(self.SLOTS, 0))
        self.assertEqual([s["type"] for s in p.steps], ["bumper", "fade"])
        self.assertEqual(p.said[-1], ("/ident8", 8))

    def test_one_that_could_not_be_made_is_left_out(self):
        self.share(EVENING)
        p = self.player()
        said = self.handing(p, farewell=None, ready=False)
        fill = p._fill_slack_to
        p._fill_slack_to = lambda *a, **k: (fill(*a, **k), said.set())
        self.assertTrue(p._hand_over_after(self.SLOTS, 0))
        self.assertEqual([s["type"] for s in p.steps], ["card", "fade"])

    def test_it_is_said_in_this_stations_name_and_not_if_goodbyes_are_off(self):
        import station_identity
        from playout import continuity_script
        self.share(EVENING)
        p = self.player()
        p._ident_file, p._log_vo = (lambda: "/mine.mp4"), mock.Mock()
        p._clip_with_voiceover = mock.Mock(return_value="/spoken.mp4")
        with mock.patch.object(station_identity, "name", lambda: "Kids"):
            self.assertEqual(p._make_farewell(7, 8), "/spoken.mp4")
            clip, text = p._clip_with_voiceover.call_args[0]
            self.assertEqual(clip, "/mine.mp4")
            self.assertTrue("Kids" in text and "Living" in text and "{" not in text, text)
            for line in continuity_script._HANDOVER:
                self.assertTrue("{next}" in line and "Example Television" in line, line)
            p._clip_with_voiceover.return_value = "/mine.mp4"       # no voice to be had
            self.assertIsNone(p._make_farewell(7, 8))
        self.share(EVENING, goodbye=False)
        self.assertIsNone(p._make_farewell(7, 8))
        self.assertEqual(p._farewell_steps(8, {"farewell": "/x", "said": threading.Event()}), [])

    def test_not_while_there_is_another_programme_to_come(self):
        self.share(EVENING)
        self.now -= timedelta(minutes=5)
        p = self.player()
        self.assertFalse(p._hand_over_after([self.SLOTS[0], {"time": "17:50", "type": "programs"}], 0))
        self.assertEqual((p.said, p._channel_number), ([], 7))

    def test_a_programme_that_ran_over_costs_the_goodnight_not_the_ident(self):
        self.share(EVENING)
        self.now = MON + timedelta(hours=18, minutes=2)
        p = self.player()
        self.assertTrue(p._hand_over_now())                         # come back to, or begun, late
        p = self.player()
        self.now = MON + timedelta(hours=17, minutes=59, seconds=50)
        self.assertTrue(p._hand_over_after(self.SLOTS, 0))
        self.assertEqual(p.said[-1], ("/ident8", 8))
        self.assertNotIn("goodnight", [x[0] for x in p.said])

    def test_put_on_early_it_is_not_taken_off_again(self):
        self.share(EVENING)
        p = self.player()
        self.now = MON + timedelta(hours=17, minutes=59, seconds=40)
        p._put_on(8, MON + timedelta(hours=18))
        self.assertFalse(p._hand_over_now())
        self.assertEqual(p._channel_number, 8)

    def test_overnight_it_is_the_mornings_station_before_it_opens(self):
        self.share(EVENING)
        self.now = MON + timedelta(hours=3)
        p = self.player(8)
        self.assertFalse(p._hand_over_now())
        self.assertEqual(p._shut_until(18 * 3600), 5 * 3600 + 1800)
        self.now = MON + timedelta(hours=5, minutes=30)
        self.assertTrue(p._hand_over_now())
        self.assertEqual((p._channel_number, p.said), (7, []))

    def test_the_watch(self):
        self.list("kids", [(360, 1440)])                            # still listed all evening
        self.share(EVENING)
        p = self.player()
        p.switch_channel = lambda n, handing_over=False: p.said.append((n, handing_over))
        self.now = MON + timedelta(hours=17, minutes=57)
        p._handover_tick()
        self.assertEqual(p._next_on["key"][0], 8)                   # its ident is made beforehand
        self.now = MON + timedelta(hours=18, minutes=1)
        with mock.patch.object(p, "_hold_files", ["/tape"]):
            p._handover_tick()
        self.assertIsNone(p._overdue)                               # a tape is left alone
        p._grace = lambda now: 120
        p._handover_tick()
        self.assertEqual(p.said, [])
        self.now += timedelta(seconds=121)
        p._handover_tick()
        self.assertEqual(p.said, [(8, True)])

    def test_how_long_a_late_programme_is_given(self):
        self.list("kids", [(360, 1440)])
        p = self.player()
        self.now = MON + timedelta(hours=18, minutes=20)
        self.assertEqual(p._grace(self.now), 600 + 180)
        self.now = MON + timedelta(hours=18, minutes=10)
        self.assertEqual(p._grace(self.now), 20)

    def test_a_number_that_nobody_shares_costs_nothing(self):
        p = self.player()
        self.assertFalse(p._hand_over_after(self.SLOTS, 0) or p._hand_over_now())
        self.assertEqual((p._shut_until(999), p.said), (999, []))

    def test_the_remote_gets_whoever_is_on(self):
        self.share(EVENING)
        p = self.player(9)
        p.hold = lambda *a, **k: p.said.append("hold")
        p._show_channel_osd = lambda n: p.said.append(n)
        with mock.patch.object(direct_playout, "_ensure_static_clip", lambda: "/snow"), \
                mock.patch.object(direct_playout.threading, "Thread"), \
                mock.patch("channel_change.load", return_value={"mode": "keep"}):
            self.assertIn("Living is on channel 7 18:00 to 02:00, every day", p.switch_channel(8)["error"])
            self.assertEqual(p.switch_channel(7)["channel"]["number"], 7)
            self.now = MON + timedelta(hours=19)
            p._channel_number, p.said = 9, []
            self.assertEqual(p.switch_channel(7)["channel"]["number"], 8)
            self.assertEqual(p.said, ["hold", 7])                   # the number pressed is the number shown
            self.assertEqual(p.switch_channel(7)["status"], "unchanged")


class StandIns(Station):
    def test_a_week_of_stand_ins_is_laid_out_again_and_a_real_one_is_not(self):
        import default_station as ds
        self.share(EVENING)
        self.assertFalse(ds.lay_out_again(8))
        clip = str((ds.HOME / "generic/Programme.mp4").resolve())
        f = self.root / "channels" / "living" / "schedule.json"
        f.write_text(json.dumps({d: [{"time": "09:00", "duration": 30, "type": "programs", "media": clip, "title": "Programme",
                                      "junction_adverts": ["/ad.mp4"]}] for d in cs.DAYS}))
        self.assertTrue(ds.lay_out_again(8))
        monday = json.loads(f.read_text())["monday"]
        self.assertEqual((monday[0]["time"], monday[0]["media"], monday[0]["junction_adverts"][0], monday[-1]["type"]),
                         ("18:00", clip, "/ad.mp4", "closedown"))
        self.assertEqual(monday[-1]["time"], "01:30")


if __name__ == "__main__":
    unittest.main()
