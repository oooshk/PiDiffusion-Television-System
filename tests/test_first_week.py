"""A channel that has just been added: on the air at once with the generic Programme and
Advert, then with a week of its own (first_week.py), and what re-adding one does."""
import datetime as dt
import json
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

import auth

auth.PATH = Path(tempfile.mkdtemp()) / "auth.json"        # keep the login off and out of config/
import channels
import default_station
import direct_playout as dp
import first_week as fw
import rebuild_jobs
import remote_actions
from test_default_station import NewStation

import app as station

LOCAL = {"REMOTE_ADDR": "127.0.0.1"}
THU = dt.datetime(2026, 12, 31, 16, 10)


class NewChannel(NewStation):
    def setUp(self):
        super().setUp()
        for target, name, value in ((fw, "_clips", self.put_clips), (rebuild_jobs, "_persist", lambda job: None)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        fw._state.clear()
        rebuild_jobs._JOBS.clear()
        channels.save({"current": 1, "channels": [{"number": 1, "id": "main", "name": "One", "sources": None, "folders": {}}]})
        self.web = station.app.test_client()

    def put_clips(self):
        for f in (fw.PROGRAMME, fw.ADVERT):
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"x")

    def ask(self, method, url, **body):
        r = self.web.open(url, method=method, environ_base=LOCAL, json=body or ({} if method == "POST" else None))
        return r.status_code, r.get_json()

    def add(self, name="Whizzbang", number=7, **more):
        code, r = self.ask("POST", "/api/channels", name=name, number=number, **more)
        self.assertLess(code, 300, r)
        return r["channel"]

    def style(self, number, preset):
        code, r = self.ask("POST", f"/api/presets/{preset}/apply?channel={number}")
        self.assertEqual(code, 200, r)

    def settled(self, number=7):
        until = time.time() + 20
        while time.time() < until:
            _, st = self.ask("GET", f"/api/channels/{number}/first-week")
            if not st["running"]:
                return st
            time.sleep(0.02)
        self.fail("it never finished")

    def week(self, *slots):
        return {"schedule": {d: [dict(s) for s in slots] for d in fw.DAYS}}


SHOW = {"time": "06:00", "duration": 60, "type": "programs", "source": "Programming", "media": "/lib/Bagpuss.mp4", "title": "Bagpuss"}


class OnTheAir(NewChannel):
    def test_something_is_on_as_soon_as_it_is_added(self):
        self.add()
        self.assertEqual(self.ask("POST", "/api/channels/7/first-week")[0], 202)
        st = self.settled()
        self.assertEqual((st["days"], st["programmes"], st["new"], st["error"]), (7, 0, True, ""))
        self.assertGreater(st["stand_ins"], 100)

    def test_every_slot_plays_a_file_that_is_there(self):
        self.add()
        self.ask("POST", "/api/channels/7/first-week")
        self.settled()
        p = dp.DirectPlayout.__new__(dp.DirectPlayout)
        with mock.patch.object(dp.DirectPlayout, "_ensure_deps"), channels.scoped(7):
            for slot in fw._load(7)["thursday"]:
                if slot["type"] == "closedown":
                    continue
                files = p._resolve_slot_files(slot)
                self.assertTrue(files and all(Path(f).exists() for f in files), slot)
            for f in (fw.PROGRAMME, fw.ADVERT):
                self.assertTrue(channels.allows_path(str(f.resolve()), {"Programming": {"path": "/lib"}}, 7))

    def test_it_keeps_the_hours_of_every_ready_made_style(self):
        for i, (preset, first, last) in enumerate((("whizzbang-format", "06:00", "18:30"), ("limelight-format", "12:00", "00:30"),
                                                   ("matinee-format", "10:00", "01:30"), ("nightwave-format", "17:00", "03:30"))):
            n = 20 + i
            self.add(preset, n)
            self.style(n, preset)
            self.ask("POST", f"/api/channels/{n}/first-week")
            self.settled(n)
            day = fw._load(n)["wednesday"]
            self.assertEqual((day[0]["time"], day[-1]["type"], day[-1]["time"]), (first, "closedown", last), preset)
            self.assertTrue(all(0 <= int(s["time"][:2]) < 24 for s in day))

    def test_the_station_agrees_what_is_on_all_round_the_clock(self):
        from scheduler import ScheduleManager
        for n, preset in ((20, "whizzbang-format"), (23, "nightwave-format")):
            self.add(preset, n)
            self.style(n, preset)
            self.ask("POST", f"/api/channels/{n}/first-week")
            self.settled(n)
            p = dp.DirectPlayout.__new__(dp.DirectPlayout)
            p._scheduler, week, on = ScheduleManager(str(channels.config_path("schedule.json", n))), fw._load(n), 0
            for half in range(48):
                at = THU.replace(hour=0, minute=10) + dt.timedelta(minutes=30 * half)
                clock = type("Clock", (dt.datetime,), {"now": classmethod(lambda cls, tz=None, at=at: at)})
                with mock.patch.object(dp, "datetime", clock), mock.patch.object(dp.DirectPlayout, "_ensure_deps"):
                    slots, now = p._todays_slots_now_idx()
                slot = slots[now] if now >= 0 else {}
                playing = slot.get("title") if slot.get("type") != "closedown" else None
                self.assertEqual(fw.on_now(week, at).get("title"), playing, (preset, at))
                on += bool(playing)
            self.assertEqual(on, {20: 25, 23: 21}[n], preset)

    def test_one_open_all_hours_never_closes(self):
        self.add()
        with mock.patch("auto_schedule.load_auto_generate_config", return_value={"start_hour": 0, "end_hour": 24}):
            self.ask("POST", "/api/channels/7/first-week")
            self.settled()
        for day in fw._load(7).values():
            self.assertEqual((len(day), {s["type"] for s in day}), (48, {"programs"}))

    def test_a_week_from_the_library_takes_its_place_without_being_asked(self):
        self.add()
        self.style(7, "whizzbang-format")
        with mock.patch.object(station, "_week_builder", return_value=lambda progress: self.week(SHOW)):
            self.ask("POST", "/api/channels/7/first-week", build=True)
            st = self.settled()
        self.assertEqual((st["programmes"], st["new"], st["days"]), (7, False, 7))
        day = fw._load(7)["monday"]
        self.assertEqual(day[0]["title"], "Bagpuss")
        self.assertEqual([s["time"] for s in day[1:3]], ["07:00", "07:30"], "the rest of the day is not left empty")
        self.assertEqual(rebuild_jobs.get(st["job"])["status"], "saved")

    def test_with_nothing_to_build_from_the_test_programmes_stay(self):
        self.add()
        with mock.patch.object(station, "_week_builder", side_effect=station._CannotBuild("No media sources configured")):
            self.ask("POST", "/api/channels/7/first-week", build=True)
        st = self.settled()
        self.assertEqual((st["programmes"], st["days"], st["why_not"]), (0, 7, "No media sources configured"))
        with mock.patch.object(station, "_week_builder", return_value=lambda progress: self.week()):
            self.ask("POST", "/api/channels/7/first-week", build=True)
        self.assertEqual(self.settled()["days"], 7)

    def test_a_build_that_fails_says_so_and_leaves_something_on(self):
        self.add()
        with mock.patch.object(station, "_week_builder", return_value=mock.Mock(side_effect=OSError("the NAS went away"))):
            self.ask("POST", "/api/channels/7/first-week", build=True)
            st = self.settled()
        self.assertEqual((st["error"], st["days"]), ("the NAS went away", 7))

    def test_a_week_of_its_own_is_never_touched(self):
        self.add()
        path = Path(channels.config_write_path("schedule.json", 7))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.week(SHOW)["schedule"]))
        self.assertEqual(self.ask("POST", "/api/channels/7/first-week", build=True)[0], 409)
        self.assertEqual(json.loads(path.read_text())["monday"][0]["title"], "Bagpuss")

    def test_one_made_by_hand_meanwhile_wins(self):
        self.add()
        going, carry_on = threading.Event(), threading.Event()

        def build(progress):
            going.set()
            carry_on.wait(10)
            return self.week({**SHOW, "title": "Built"})
        with mock.patch.object(station, "_week_builder", return_value=build):
            self.ask("POST", "/api/channels/7/first-week", build=True)
            self.assertTrue(going.wait(10))
            Path(channels.config_write_path("schedule.json", 7)).write_text(json.dumps(self.week(SHOW)["schedule"]))
            carry_on.set()
            st = self.settled()
        self.assertEqual(fw._load(7)["monday"][0]["title"], "Bagpuss")
        self.assertTrue(rebuild_jobs.get(st["job"])["needs_review"])


class OnNow(NewChannel):
    def test_what_is_on_and_when_it_opens(self):
        whole = {d: [SHOW, {"time": "19:00", "type": "closedown", "duration": 660}] for d in fw.DAYS}
        self.assertEqual(fw.on_now(whole, THU)["title"], "Bagpuss")
        self.assertEqual(fw.on_now(whole, THU.replace(hour=23)), {"off": True, "opens": "06:00", "day": "tomorrow"})
        self.assertEqual(fw.on_now(whole, THU.replace(hour=3)), {"off": True, "opens": "06:00", "day": "today"})
        late = {d: [{**SHOW, "time": "22:00"}, {**SHOW, "time": "00:30", "title": "Late"}, {"time": "02:00", "type": "closedown"}] for d in fw.DAYS}
        self.assertEqual(fw.on_now(late, THU.replace(hour=1))["title"], "Late")
        self.assertTrue(fw.on_now(late, THU.replace(hour=3))["off"])


class AddedAgain(NewChannel):
    def had_one(self):
        self.add(sources=["Programming"], folders={"Programming": ["Childrens"]})
        Path(channels.config_write_path("schedule.json", 7)).write_text(json.dumps(self.week(SHOW)["schedule"]))
        self.assertEqual(self.ask("DELETE", "/api/channels/7")[0], 200)

    def test_it_starts_clean_and_the_old_one_is_kept(self):
        self.had_one()
        self.assertEqual([c["programmes"] for c in self.ask("GET", "/api/channels/left-behind")[1]["channels"]], [7])
        self.add()
        self.assertTrue(fw.is_new(7))
        self.assertEqual(channels.folders_for(7), {})
        kept = list((self.cfg / "channels").glob("whizzbang.removed-*/schedule.json"))
        self.assertEqual(len(kept), 1)
        self.assertIn("Bagpuss", kept[0].read_text())
        self.assertEqual(self.ask("GET", "/api/channels/left-behind")[1]["channels"], [])

    def test_or_is_brought_back_as_it_was(self):
        self.had_one()
        self.add(number=9, bring_back=True)
        self.assertFalse(fw.is_new(9))
        self.assertEqual((channels.sources_for(9), channels.folders_for(9)), (["Programming"], {"Programming": ["Childrens"]}))


class Numbers(NewChannel):
    def test_only_figures_from_1_to_99(self):
        for bad in ("abc", "", "1.5", "-4", 0, 100, "7x", "٣", True, [7], 7.5):
            code, r = self.ask("POST", "/api/channels", name="X", number=bad)
            self.assertEqual(code, 400, bad)
            self.assertIn("1 to 99", r["error"])
        self.add("Seven", " 7 ")
        self.add("Ninety nine", 99)
        self.assertEqual([c["number"] for c in channels.list_channels()], [1, 7, 99])
        self.assertEqual(self.ask("POST", "/api/channels/7", number="abc")[0], 400)
        self.assertEqual(self.ask("POST", "/api/channels/7", number="99")[0], 400)

    def test_up_and_down_go_over_the_gaps(self):
        for n in (2, 3, 7, 9):
            self.add(f"Ch {n}", n)
        self.assertEqual([channels.step(1, n) for n in (1, 2, 3, 7, 9)], [2, 3, 7, 9, 1])

    def test_one_from_before_the_limit_can_still_be_renamed(self):
        channels.save({"current": 1, "channels": [{"number": 1, "id": "main", "name": "One"}, {"number": 150, "id": "old", "name": "Old"}]})
        self.assertEqual(self.ask("POST", "/api/channels/150", name="New", number=150)[0], 200)

    def test_the_remote_waits_to_see_if_1_is_12(self):
        self.add("Twelve", 12)
        went = []
        with mock.patch.object(remote_actions, "_call", lambda m, u, body, *a: went.append(body["number"])), \
                mock.patch.object(remote_actions, "_DIGIT_WAIT", 0.15):
            remote_actions._digit_buffer = ""
            remote_actions._fire_channel_digit("1")
            self.assertEqual(went, [])
            remote_actions._fire_channel_digit("2")
            time.sleep(0.3)
            self.assertEqual(went, [12])
            remote_actions._fire_channel_digit("1")
            time.sleep(0.3)
            self.assertEqual(went, [12, 1])


class TheClips(NewChannel):
    def test_they_come_with_the_code(self):
        from branding import stand_in
        for what in ("programme", "advert"):
            self.assertGreater(stand_in.ready(what).stat().st_size, 100_000)
        self.assertTrue(default_station.is_stand_in({"path": str(fw.PROGRAMME.resolve())}))
