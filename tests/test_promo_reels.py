"""Promo reels: booked by the schedule, made overnight, aired only while true."""
import json
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import duration_cache
import promo_reels as pr
import schedule_generator as sg
from direct_playout import DirectPlayout


def s(at, title, mins=30, **k):
    return {"time": at, "title": title, "duration": mins, "type": "programs", "media": f"/m/{title}.mp4", **k}


def evening():
    return [s("16:30", "Dramarama"), s("17:10", "Blockbusters"), s("17:45", "Inki", 9, no_breaks=True),
            s("18:00", "News", 20), s("18:30", "Family Fortunes"), s("19:30", "Coronation Street"),
            s("20:00", "The Krypton Factor"), s("21:00", "Minder", 115), s("22:57", "The Professionals", 60),
            s("00:05", "CATS Eyes", 60), {"time": "02:00", "type": "closedown", "title": "Closedown", "duration": 200}]


class Booking(unittest.TestCase):
    def test_two_a_night_an_hour_apart_with_something_to_trail(self):
        day = evening()
        got = [day[i]["time"] for i in pr.book(day, {})]
        self.assertEqual(got, ["17:10", "19:30"])
        self.assertEqual([x["time"] for x in day if x.get("promo_reel")], got)

    def test_switched_off_takes_the_old_bookings_away(self):
        day = evening()
        pr.book(day, {})
        pr.book(day, {"promo_reels_enabled": False})
        self.assertFalse(any(x.get("promo_reel") for x in day))

    def test_what_is_trailed(self):
        day = evening()
        names = [x["title"] for x in pr.later(day, 1)]
        self.assertEqual(names, ["News", "Family Fortunes", "Coronation Street", "The Krypton Factor",
                                 "Minder", "The Professionals"], "no fillers, nothing after midnight")
        self.assertEqual(pr._spread(names, 3)[-1], "The Professionals")
        self.assertEqual(len(pr._spread(names, 5)), 5)


class StillTrue(unittest.TestCase):
    def setUp(self):
        self.dir = mock.patch.object(pr, "REEL_DIR", Path(tempfile.mkdtemp()))
        self.dir.start()
        self.day = evening()
        pr.book(self.day, {})
        self.now = datetime(2026, 12, 28, 17, 6)
        stem = pr._stem(3, "2026-12-28", "17:10")
        stem.parent.mkdir(parents=True)
        stem.with_suffix(".mp4").write_bytes(b"x")
        stem.with_suffix(".json").write_text(json.dumps(
            {"listed": [pr._entry(x) for x in pr._spread(pr.later(self.day, 1), 5)]}))

    def tearDown(self):
        self.dir.stop()

    def test_it_airs_while_every_programme_in_it_is_where_it_says(self):
        self.assertTrue(pr.ready_for(3, self.day, 1, self.now))

    def test_not_once_one_has_moved_gone_or_been_switched_off(self):
        for change in ({"time": "21:05"}, {"media": "/m/other.mp4"}, {"disabled": True}):
            day = [dict(x) for x in self.day]
            day[7].update(change)
            self.assertIsNone(pr.ready_for(3, day, 1, self.now), change)

    def test_nor_for_another_channel_day_or_an_unbooked_junction(self):
        self.assertIsNone(pr.ready_for(4, self.day, 1, self.now))
        self.assertIsNone(pr.ready_for(3, self.day, 1, datetime(2026, 12, 29, 17, 6)))
        self.assertIsNone(pr.ready_for(3, self.day, 4, self.now))


class Station:
    """The generator's sums, with every advert 30 s and 60 s of cards and idents."""
    def __init__(self, room):
        self.room = room

    def _actual_tail_room_seconds(self, slots, i):
        return self.room

    def _junction_furniture_seconds(self, at):
        return 60.0

    def _booked_advert_seconds(self, paths):
        return 30.0 * len(paths or [])

    def _proper_break(self, run, rules):
        return len(run) >= 2


class Settings(unittest.TestCase):
    def test_what_is_stored_is_kept_within_reason(self):
        self.assertEqual(pr.settings({}), {"enabled": True, "per_evening": 2, "programmes": 3, "seconds": 50,
                                           "start": "17:00", "end": "21:30", "look": "producer", "mix": [], "voice": ""})
        got = pr.settings({"promo_reels_per_evening": 99, "promo_reels_seconds": "x", "promo_reels_start": "25:00",
                           "evening_promo_end": "22:00"})
        self.assertEqual((got["per_evening"], got["seconds"], got["start"], got["end"]), (4, 50, "17:00", "22:00"))
        self.assertFalse(pr.settings({"promo_reels_per_evening": 0})["enabled"])

    def test_what_the_page_sends(self):
        self.assertEqual(pr.as_rules({"enabled": False}), {"promo_reels_enabled": False})
        self.assertEqual(pr.as_rules({"per_evening": 3, "start": "18:00", "end": "22:00"}),
                         {"promo_reels_per_evening": 3, "promo_reels_start": "18:00", "promo_reels_end": "22:00"})
        for bad in ({"per_evening": 9}, {"seconds": "long"}, {"start": "6pm"}, {"start": "21:00", "end": "18:00"}):
            with self.assertRaises(ValueError):
                pr.as_rules(bad)

    def test_their_own_voice_or_the_rota(self):
        cfg = {"voice": "bm_daniel", "speaking_rate": 1.3, "vo_shifts": [
            {"from": "09:31", "to": "23:30", "voice": "bf_emma"},
            {"from": "23:31", "to": "09:30", "voice": "bm_george", "speaking_rate": 0.9}]}
        at = datetime(2026, 12, 28, 17, 10)
        with mock.patch.object(pr, "voices", return_value=[{"id": v, "label": v} for v in ("bm_george", "bm_lewis")]):
            for asked, want in (("", ("bf_emma", 1.3)), ("bm_lewis", ("bm_lewis", 1.3)),
                                ("bm_george", ("bm_george", 0.9)), ("gone", ("bf_emma", 1.3))):
                self.assertEqual(pr._presenter(cfg, at, asked), want, asked)
            self.assertEqual(pr.as_rules({"voice": "bm_lewis"}), {"promo_reels_voice": "bm_lewis"})
            self.assertEqual(pr.as_rules({"voice": ""}), {"promo_reels_voice": ""})
            with self.assertRaises(ValueError):
                pr.as_rules({"voice": "gone"})
        rec = {"listed": [], "room": 50, "programmes": 3}
        self.assertTrue(pr._current(rec, [], 50, 3, "producer", ""), "made before there was a choice")
        self.assertFalse(pr._current(rec, [], 50, 3, "producer", "bm_lewis"), "made again in the new voice")

    def test_the_booking_follows_them(self):
        day = evening()
        pr.book(day, {"promo_reels_per_evening": 1, "promo_reels_seconds": 30, "promo_reels_start": "19:00"})
        self.assertEqual([(x["time"], x["promo_reel"]) for x in day if x.get("promo_reel")], [("19:30", 30)])


class DaysAlreadyBuilt(unittest.TestCase):
    ONE = {"promo_reels_per_evening": 1}

    def test_off_and_fewer_need_no_room(self):
        day = evening()
        pr.book(day, {})
        self.assertEqual(pr.rebook(day, self.ONE, Station(None))["removed"], ["19:30"])
        self.assertEqual(pr.rebook(day, {"promo_reels_enabled": False}, Station(None))["removed"], ["17:10"])
        self.assertFalse(any("promo_reel" in x for x in day))

    def test_a_new_one_takes_spare_time_then_the_last_adverts(self):
        for room, left in ((60 + 120 + 50, 4), (60 + 120, 2), (60 + 90, None)):
            day = evening()
            day[1]["junction_adverts"], day[1]["gap_fill_adverts"] = ["a", "b", "c"], ["d"]
            before = json.dumps(day)
            did = pr.rebook(day, self.ONE, Station(room))
            if left is None:
                self.assertEqual((did["no_room"], json.dumps(day)), (["17:10"], before), "nothing touched")
                continue
            self.assertEqual((did["added"], day[1]["promo_reel"]), (["17:10"], 50))
            self.assertEqual(len(day[1]["junction_adverts"] + day[1]["gap_fill_adverts"]), left)
            self.assertEqual(day[1]["junction_adverts"][:2], ["a", "b"])

    def test_what_has_gone_out_today_is_left(self):
        day = evening()
        pr.book(day, {})
        did = pr.rebook(day, {"promo_reels_enabled": False}, Station(None), after=18 * 60)
        self.assertEqual((did["removed"], day[1].get("promo_reel")), (["19:30"], 50))

    def test_saving_the_same_again_changes_nothing(self):
        day = evening()
        pr.book(day, {})
        before = json.dumps(day)
        self.assertFalse(any(pr.rebook(day, {}, Station(None)).values()))
        self.assertEqual(json.dumps(day), before)


class OnThePage(StillTrue):
    def view(self, now, cfg=None):
        with mock.patch.object(pr, "rules", return_value=cfg or {}), \
                mock.patch.object(pr, "booked", side_effect=lambda p, c, d: (
                    self.day, [i for i, x in enumerate(self.day) if x.get("promo_reel")])):
            return {(r["day"], r["time"]): r["state"] for r in pr.overview(None, 3, now)}

    def test_how_far_each_has_got(self):
        self.assertEqual(self.view(self.now), {("Monday", "17:10"): "made", ("Monday", "19:30"): "waiting",
                                               ("Tuesday", "17:10"): "waiting", ("Tuesday", "19:30"): "waiting"})
        aired = [{"title": "Later this evening", "channel": 3}]
        with mock.patch("playout_log.events_between", side_effect=lambda a, b: aired if datetime.fromtimestamp(b).hour == 17 else []):
            got = self.view(datetime(2026, 12, 28, 23, 0))
        self.assertEqual((got["Monday", "17:10"], got["Monday", "19:30"]), ("aired", "missed"))
        self.assertEqual(self.view(self.now, {"promo_reels_enabled": False}), {})
        self.assertEqual(self.view(self.now, {"promo_reels_programmes": 1})["Monday", "17:10"], "older",
                         "made to the old settings, and still what goes out unless made again")
        self.day[7]["disabled"] = True                       # something it names has gone
        self.assertEqual(self.view(self.now, {"promo_reels_programmes": 1})["Monday", "17:10"], "waiting")

    def test_only_a_finished_reel_can_be_watched(self):
        self.assertTrue(pr.clip_file(3, "2026-12-28_1710.mp4"))
        for name in ("../ch3/2026-12-28_1710.mp4", "2026-12-28_1710.json", "2026-12-28_1930.mp4", ""):
            self.assertIsNone(pr.clip_file(3, name))

    def test_switched_off_or_longer_than_its_booking_it_does_not_air(self):
        with mock.patch.object(pr, "rules", return_value={"promo_reels_enabled": False}):
            self.assertIsNone(pr.ready_for(3, self.day, 1, self.now))
        stem = pr._stem(3, "2026-12-28", "17:10")
        rec = json.loads(stem.with_suffix(".json").read_text())
        stem.with_suffix(".json").write_text(json.dumps({**rec, "seconds": 48.0}))
        self.assertTrue(pr.ready_for(3, self.day, 1, self.now))
        self.day[1]["promo_reel"] = 30
        self.assertIsNone(pr.ready_for(3, self.day, 1, self.now))


class Making(unittest.TestCase):
    def test_a_reel_is_held_to_the_time_booked(self):
        full = pr.fit([2.2, 1.6, 1.6], [4.5, 5, 5], 3)
        self.assertGreaterEqual(full, 3.0)
        self.assertLessEqual(2.2 + 3.2 + 14.5 + 3 * 1.6 + 3 * full + 3 + 2.6 - 3 * pr._MIX_SECS, pr.RESERVE_SECS)
        self.assertIsNone(pr.fit([3, 3, 3], [9, 9, 9], 5))

    def test_a_written_line_must_name_the_programme(self):
        self.assertTrue(pr._good_line("The Krypton Factor puts them through it.", "The Krypton Factor"))
        self.assertFalse(pr._good_line("A quiz to test the brightest.", "The Krypton Factor"))
        self.assertFalse(pr._good_line(None, "Minder"))
        self.assertFalse(pr._good_line("Join the family from Fresh Fields in France.", "French Fields"))
        self.assertTrue(pr._good_line("More mishaps on You\u2019ve Been Framed!", "You've Been Framed"))

    def test_an_adult_programme_is_listed_but_not_shown_before_nine(self):
        day = evening()
        seen = []
        with mock.patch.object(pr, "_meta", side_effect=lambda p: {"rating": "18"} if "Minder" in p else {"rating": "PG"}), \
                mock.patch("rules_engine.load_rules", return_value=[
                    {"when": "rating", "rating": "18", "action": "only_after_time", "time": "21:00"}]), \
                mock.patch.object(pr, "REEL_DIR", Path(tempfile.mkdtemp())), \
                mock.patch.object(pr, "pick_clip", side_effect=lambda x, n: seen.append(x["title"])):
            self.assertIsNone(pr.make(3, datetime(2026, 12, 28), day, 5))
        self.assertNotIn("Minder", seen)
        self.assertIn("The Professionals", seen)
        self.assertIn("Minder", [x["title"] for x in pr.later(day, 5)])

    def test_the_shows_name_not_the_files(self):
        for title, name in (
                ("Soap | Episode #7 | FULL EPISODE | S1EP7 | Classic TV Rewind", "Soap"),
                ("Spitting Image: | Full Episode", "Spitting Image"),
                ("Auf Wiedersehen, Pet - S1 Ep 4 | Suspicion | Full Episode", "Auf Wiedersehen, Pet"),
                ("Cilla's Surprise, Surprise! \u2022 Full Episode \u2022: \u2022 16 Feb", "Cilla's Surprise, Surprise!"),
                ("Mr Bates vs The Post Office - Ep 1 | Support Our", "Mr Bates vs The Post Office"),
                ("The Dukes of Hazzard Full Episodes: | Best Comedy Series", "The Dukes of Hazzard"),
                ("Friday Night Live - Channel 4, 1988", "Friday Night Live"),
                ("French Fields", "French Fields"), ("Will & Grace: New Will City", "Will & Grace: New Will City")):
            self.assertEqual(pr.show_name(title), name)

    def test_unrated_and_kept_until_nine_is_not_seen_before_it(self):
        with mock.patch("rules_engine.load_rules", return_value=[]), \
                mock.patch.object(pr, "_meta", return_value={"rating": None}):
            self.assertFalse(pr._may_show(s("22:00", "Spitting Image"), 19 * 60 + 30))
            self.assertTrue(pr._may_show(s("22:00", "Spitting Image"), 21 * 60 + 15))
            self.assertTrue(pr._may_show(s("20:00", "You've Been Framed"), 19 * 60 + 30))

    def test_what_is_not_seen_is_named_over_the_line_up(self):
        e = [pr._entry(s(t, n)) for t, n in (("20:30", "Soap"), ("21:00", "Minder"), ("23:30", "CATS Eyes"))]
        with mock.patch.object(pr, "_written", return_value=None), mock.patch("station_identity.name", return_value="Channel 4"):
            lines, close = pr.script(e[:1], e)
            self.assertEqual(lines, ["Later on this evening, at half past eight.", "Soap."])
            self.assertEqual(close, "Also this evening, at nine o'clock, Minder, and at half past eleven, CATS Eyes. "
                                    "That's all still to come, here on Channel 4 this evening.")
            self.assertEqual(pr.script(e, e)[1], "And that's all still to come, here on Channel 4 this evening.")

    def test_each_clip_has_its_own_strap_and_lines(self):
        v = {"path": "v.wav", "secs": 2.0, "gain": 0.0}
        clips = [{"path": f"{i}.mp4", "start": 60.0, "gain": 0.0, "strap": f"s{i}.png", "when": v, "what": v}
                 for i in range(3)]
        cmd, total = pr.command(clips, Path("card.png"), v, Path("o.mp4"), 5.0)
        files = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-i"]
        self.assertEqual((files[:4], files[-3:]), (["0.mp4", "1.mp4", "2.mp4", "card.png"], ["s0.png", "s1.png", "s2.png"]))
        self.assertEqual(cmd[cmd.index("-pix_fmt") + 1], "yuv420p", "4:4:4 plays in VLC and in no browser")
        self.assertIn("[13:v]", cmd[cmd.index("-filter_complex") + 1])
        self.assertAlmostEqual(total, 3 * 10.6 + 4.6 - 3 * pr._MIX_SECS, places=2)


class Looks(unittest.TestCase):
    V = {"path": "v.wav", "secs": 2.5, "gain": 0.0, "text": "Later on this evening."}

    def clips(self, n=3):
        return [{"path": f"{i}.mp4", "start": 60.0, "gain": 0.0, "strap": f"s{i}.png", "when": self.V, "what": self.V}
                for i in range(n)]

    def moves(self, look):
        from playout.promo_looks import LOOKS
        return {k: {**v, "path": f"{k}.mp4"} for k, v in LOOKS[look].items() if isinstance(v, dict)}

    def test_every_input_is_used_and_in_its_place(self):
        from playout.promo_looks import LOOKS, PLAIN
        for look in set(LOOKS) - {PLAIN}:
            with self.subTest(look=look):
                m = self.moves(look)
                cmd, total = pr.command(self.clips(), Path("card.png"), self.V, Path("o.mp4"), 4.0, m, Path("w.png"))
                files = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-i"]
                want = ["w.png", "open.mp4"] + ["wipe.mp4"] * 2 * ("wipe" in m) + ["end.mp4"] * ("end" in m)
                self.assertEqual(files[14:], want)
                graph = cmd[cmd.index("-filter_complex") + 1]
                for i in range(len(files)):
                    self.assertRegex(graph, rf"\[{i}:[va]")
                self.assertAlmostEqual(total, pr._times(self.clips(), self.V, 4.0, m)[1])

    def test_the_change_of_programme_is_hidden_by_the_wipe(self):
        """The mix from one to the next must begin and end while it is shut."""
        from playout.promo_looks import LOOKS
        for look, about in LOOKS.items():
            if "wipe" in about:
                self.assertGreaterEqual(about["wipe"]["opens"] - about["wipe"]["shut"], pr._MIX_SECS, look)

    def test_the_first_line_is_heard_over_the_opening_and_it_still_fits(self):
        m = self.moves("coast")
        times, _ = pr._times(self.clips(), self.V, 4.0, m)
        self.assertEqual((times[0]["at"], times[0]["when"], times[0]["strap"]), (0.0, 1.0, 3.6))
        self.assertGreaterEqual(times[0]["up"], m["open"]["clear"])
        full = pr.fit([2.5] * 3, [2.5] * 3, 4.0, 50, m)
        self.assertLessEqual(pr._timing([2.5] * 3, [2.5] * 3, 4.0, full, m)[1], 50)
        self.assertEqual(pr.captions(self.clips(1), self.V, 4.0, m)[0][0], 1.0)

    def test_choosing_one(self):
        self.assertEqual(pr.as_rules({"look": "matinee"}), {"promo_reels_look": "matinee"})
        self.assertEqual(pr.settings({"promo_reels_look": "matinee"})["look"], "matinee")
        self.assertEqual(pr.settings({"promo_reels_look": "gone"})["look"], "producer")
        with self.assertRaises(ValueError):
            pr.as_rules({"look": "gone"})
        rec = {"listed": [], "room": 50, "programmes": 3}
        self.assertTrue(pr._current(rec, [], 50, 3, "producer"))
        self.assertFalse(pr._current(rec, [], 50, 3, "coast"), "made again in the new look")

    def test_mixed_no_two_of_an_evening_are_alike_and_it_comes_out_the_same_again(self):
        """2026-12-29: three looks each, "randomising which are produced"."""
        from playout.promo_looks import LOOKS, MIX
        three = ["coast", "limelight", "matinee"]
        want = pr.settings({"promo_reels_look": MIX, "promo_reels_mix": three})
        self.assertEqual((want["look"], sorted(want["mix"])), (MIX, sorted(three)))
        day = [s("17:00", "A", promo_reel=50), s("18:00", "B"), s("19:00", "C", promo_reel=50),
               s("20:00", "D"), s("21:00", "E", promo_reel=50), s("22:00", "F", promo_reel=50)]
        orders = set()
        for n in range(1, 29):
            on = datetime(2027, 1, n)
            got = [pr.look_for(3, on, day, i, want) for i in (0, 2, 4, 5)]
            self.assertEqual((sorted(got[:3]), got[3]), (sorted(three), got[0]))
            self.assertEqual(got, [pr.look_for(3, on, day, i, want) for i in (0, 2, 4, 5)])
            orders.add(tuple(got[:3]))
        self.assertGreater(len(orders), 3, "not the same order every day")
        self.assertEqual(pr.look_for(3, on, day, 2, pr.settings({"promo_reels_look": "coast"})), "coast")
        for wrong in ({"look": MIX}, {"look": MIX, "mix": ["matinee"]}, {"look": MIX, "mix": ["matinee", "gone"]}):
            with self.assertRaises(ValueError):
                pr.as_rules(wrong)
        self.assertEqual(pr.as_rules({"look": MIX, "mix": ["matinee", "coast"]}),
                         {"promo_reels_look": MIX, "promo_reels_mix": [k for k in LOOKS if k in ("coast", "matinee")]})
        self.assertEqual(pr.settings({"promo_reels_look": MIX})["look"], "producer", "nothing to mix")

    def test_a_look_that_cannot_be_drawn_leaves_a_plain_trailer(self):
        with mock.patch("producer._load_registry", return_value=[]), \
                mock.patch("producer._default_logo_path", return_value=""):
            self.assertEqual(pr._dressing("coast"), ("producer", "", {}))

    def test_the_logo_is_the_one_on_the_cards_in_use(self):
        with TemporaryDirectory() as d:
            wave, tie, other = (str(Path(d) / n) for n in ("wave.png", "tie.png", "other.png"))
            for f in (wave, tie):
                Path(f).write_bytes(b"x")

            def cards(*kinds):
                return [{"kinds": k, "elements": [{"type": "logo", "image_path": f}]} for f, k in kinds]
            for deck, want in ((cards((wave, []), (wave, []), (tie, ["promo"])), tie),       # the old look, put by
                               (cards((tie, ["promo"]), (wave, []), (wave, [])), tie),
                               (cards((wave, []), (tie, []), (tie, [])), tie),               # nothing said to be in use
                               (cards((other, ["promo"])), wave)):                           # its file has gone
                with self.subTest(want=want), mock.patch("producer._load_registry", return_value=deck), \
                        mock.patch("producer._default_logo_path", return_value=wave):
                    self.assertEqual(pr._logo(), want)

    def test_one_made_with_another_logo_is_made_again(self):
        rec = {"listed": [], "look": "coast", "room": 50, "programmes": 3, "voice": ""}
        with mock.patch.object(pr, "_same", return_value=True):
            self.assertTrue(pr._current(rec, [], 50, 3, "coast", "", "tie@2"))      # from before it was noted
            self.assertTrue(pr._current({**rec, "logo": "tie@2"}, [], 50, 3, "coast", "", "tie@2"))
            self.assertFalse(pr._current({**rec, "logo": "wave@1"}, [], 50, 3, "coast", "", "tie@2"))

    def test_every_moving_part_covers_the_screen_when_it_must_and_then_leaves_it(self):
        from playout import promo_looks as pl
        for (look, part), paint in pl._MOVES.items():
            about = pl.LOOKS[look][part]
            with self.subTest(look=look, part=part):
                def alpha(t):
                    return paint(t, "no-logo.png").getchannel("A").getextrema()
                if part == "wipe":
                    self.assertEqual(alpha(about["shut"])[0], 255)
                    self.assertEqual(alpha(about["opens"] - 0.05)[0], 255)
                if part == "open":
                    self.assertEqual(alpha(0)[0], 255)
                if part != "end":
                    self.assertLess(alpha(about["secs"] - 0.02)[1], 90)

    def test_long_names_stay_on_the_card(self):
        from playout import promo_looks as pl
        for look, (caption, lineup) in pl._CARDS.items():
            words = lineup([("10.35", "W" * 42)] * 5, "no-logo.png", None)[1]
            for im in (words, caption("W" * 38, "10.35")):
                self.assertLess(im.getchannel("A").getbbox()[2] if im is words or not pl.LOOKS[look].get("to_the_edge") else 0, 1270, look)


class OnAir(unittest.TestCase):
    BODY = [{"type": "fade"}, {"type": "bumper"}, {"type": "advert_break"},
            {"type": "bumper", "bumper_role": "close"}, {"type": "coming_up"}, {"type": "on_tomorrow"}]

    def test_after_the_break_instead_of_the_coming_up_cards(self):
        p = DirectPlayout.__new__(DirectPlayout)
        p._channel_number = 3
        with mock.patch.object(pr, "ready_for", return_value="/r.mp4"):
            got = p._with_promo_reel(self.BODY, [], 0)
        self.assertEqual([x["type"] for x in got],
                         ["fade", "bumper", "advert_break", "bumper", "promo_reel", "on_tomorrow"])
        with mock.patch.object(pr, "ready_for", side_effect=OSError):
            self.assertEqual(p._with_promo_reel(self.BODY, [], 0), self.BODY)

    def test_the_schedule_counts_its_time_but_not_as_advertising(self):
        g = sg.TVScheduleGenerator(None)
        plain, reel = s("19:30", "A", junction_adverts=[]), s("19:30", "A", junction_adverts=[], promo_reel=50)
        self.assertAlmostEqual(g._junction_air_seconds(reel, 1170) - g._junction_air_seconds(plain, 1170), 50.0)
        seq = {"name": "j", "steps": [{"type": "bumper"}, {"type": "advert_break"}, {"type": "ident"}]}
        with mock.patch("saved_sequences.sequence_for_moment", return_value=seq), \
                mock.patch.object(duration_cache, "get_duration", return_value=1500.0):
            rows = g.build_day_rundown([s("19:00", "Z", banded_adverts=[]), {**reel, "junction_adverts": ["/ad"]}])
        kinds = [r["kind"] for r in rows]
        self.assertIn("Promo reel: later this evening", [r["label"] for r in rows])
        self.assertGreater(kinds.index("promo"), kinds.index("advert"))


class ChangedWhileMaking(unittest.TestCase):
    """The 1987 look, saved 40 seconds into a run, was not used for any of it
    (2026-12-29): today's had been passed over as finished, tomorrow's begun."""
    def run_it(self, change_at, looks=("1989", "1987")):
        look, made, calls, done = [looks[0]], {}, [], threading.Event()
        finished = self.finished = []

        def make(channel, day, slots, i, hold):
            calls.append(i)
            self.assertEqual(pr.making_for(), 3)
            want = pr.settings()["look"]
            if made.get((day.day, i)) == want:
                return "had"
            hold()
            if len(calls) == change_at:
                look[0] = looks[1]
            hold()
            made[day.day, i] = want
            finished.append((day.day, i))
            return "new"
        with mock.patch.object(pr, "settings", side_effect=lambda *a: {"enabled": look[0] != "off", "look": look[0]}), \
                mock.patch.object(pr, "booked", side_effect=lambda *a: ([{"time": "23:58"}, {"time": "23:59"}], [0, 1])), \
                mock.patch.object(pr, "_hold_for", return_value=lambda: None), \
                mock.patch.object(pr, "make", side_effect=make), \
                mock.patch.object(pr, "datetime", mock.Mock(now=lambda: datetime(2026, 12, 29, 8, 47))):
            self.assertTrue(pr.make_now(None, 3))
            for _ in range(200):
                if not pr.making():
                    break
                done.wait(0.02)
        self.assertFalse(pr.making())
        self.assertIsNone(pr.making_for(), "nobody's, once done")
        return made, len(calls)

    def test_a_change_reaches_every_one(self):
        every = {(d, i): "1987" for d in (29, 30) for i in (0, 1)}
        for at in (1, 2, 3, 4):
            self.assertEqual(self.run_it(at)[0], every, at)

    def test_todays_are_made_first_after_a_change(self):
        """Changed during tomorrow's, today's new ones waited for all of those."""
        self.run_it(3)
        self.assertEqual(self.finished[-4:], [(29, 0), (29, 1), (30, 0), (30, 1)])

    def test_no_change_makes_each_once(self):
        made, calls = self.run_it(0)
        self.assertEqual((set(made.values()), len(made), calls), ({"1989"}, 4, 4))

    def test_switched_off_part_way_stops(self):
        self.assertEqual(self.run_it(2, ("1989", "off"))[0], {(29, 0): "1989"})


if __name__ == "__main__":
    unittest.main()
