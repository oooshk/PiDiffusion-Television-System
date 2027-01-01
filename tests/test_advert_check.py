"""Every coming day is held to the hourly advert limit, however it was made."""
import copy
from datetime import date, timedelta

import pytest

import advert_check
import dated_schedules
from scheduler import ScheduleManager

TODAY = date(2026, 12, 24)          # a Thursday


class Gen:
    """The two generator calls the check uses, with 60 s adverts and a limit of 3 an hour.
    An unplanned junction counts as three adverts drawn live, as the real rundown does."""
    def _advert_rules(self):
        return {"max_advert_seconds_per_hour": 180}

    def build_day_rundown(self, slots):
        out = []
        for i, s in enumerate(slots):
            h, m = map(int, s["time"].split(":"))
            t = h * 3600 + m * 60
            j = s.get("junction_adverts")
            n = (3 if j is None and not s.get("no_breaks") else len(j or [])) + sum(
                len(b) for b in s.get("banded_adverts") or [])
            for _ in range(n):
                out.append({"kind": "advert", "start_secs": t, "dur": 60, "ads_ref": None})
                t += 60
            out.append({"kind": "programme", "start_secs": t, "dur": 600})
        return out

    def _banded_break_times(self, media, secs, rules):
        return [secs / 2] if secs > 1500 else []

    def _trim_to_hour_ceiling(self, programs):
        dropped = 0
        for hour in range(24):
            here = [s for s in programs if int(s["time"][:2]) == hour]
            def total():
                return sum((3 if s.get("junction_adverts") is None and not s.get("no_breaks")
                            else len(s.get("junction_adverts") or []))
                           + sum(len(b) for b in s.get("banded_adverts") or []) for s in here)
            while total() > 3:
                run = next((b for s in here for b in (s.get("banded_adverts") or []) + [s.get("junction_adverts") or []] if b), None)
                if not run:
                    break
                run.pop()
                dropped += 1
        return dropped


def prog(at, title, ads=0, **k):
    return {"time": at, "duration": 60, "type": "programs", "title": title, "media": f"/{title}",
            "banded_adverts": [["/ad"] * ads], **k}


@pytest.fixture
def sched(tmp_path, monkeypatch):
    advert_check._checked.clear()
    monkeypatch.setattr("duration_cache.get_duration", lambda p, probe=True, raw=False: LENGTHS.get(p, 1200))
    m = ScheduleManager(str(tmp_path / "schedule.json"))
    for d in advert_check._DAYS:
        m.schedule[d] = [prog("10:00", d, 2, junction_adverts=[])]
    m.save_schedule()
    return m


LENGTHS = {"/long": 3000}


def line_up(slots):
    return [(s["time"], s["duration"], s["title"], s["media"]) for s in slots]


def test_a_day_within_the_limit_is_left_exactly_as_it_was(sched):
    before = copy.deepcopy(sched.schedule)
    assert advert_check.check_channel(Gen(), sched, 3, TODAY) == []
    assert sched.schedule == before


def test_a_hand_edited_weekday_is_trimmed_and_nothing_moves(sched):
    sched.update_day_schedule("sunday", [prog("10:00", "a", 6, junction_adverts=[]), prog("11:00", "b", 1, junction_adverts=[])], weekly=True)
    was = line_up(sched.get_weekly_day("sunday"))
    assert advert_check.check_channel(Gen(), sched, 3, TODAY) == ["2026-12-27"]
    now = sched.get_weekly_day("sunday")
    assert line_up(now) == was
    assert len(now[0]["banded_adverts"][0]) == 3 and len(now[1]["banded_adverts"][0]) == 1


def test_unplanned_breaks_in_a_one_off_day_are_closed(sched):
    """Christmas Day 2026: no junction booked, so playout filled them live."""
    on = TODAY + timedelta(days=1)
    dated_schedules.put(sched._dated_path(), on, [prog("10:00", "a", 1), prog("10:30", "b", 1)], "Christmas Day")
    weekly = copy.deepcopy(sched.get_weekly_day("friday"))
    assert advert_check.check_channel(Gen(), sched, 4, TODAY) == ["2026-12-25"]
    e = dated_schedules.get(sched._dated_path(), on)
    assert e["label"] == "Christmas Day"
    assert [s["junction_adverts"] for s in e["programs"]] == [[], []]
    assert [len(s["banded_adverts"][0]) for s in e["programs"]] == [1, 1]
    assert sched.get_weekly_day("friday") == weekly


def test_today_is_on_air_and_is_not_touched(sched):
    sched.update_day_schedule("thursday", [prog("10:00", "a", 9, junction_adverts=[])], weekly=True)
    assert advert_check.check_channel(Gen(), sched, 3, TODAY) == []
    assert len(sched.get_weekly_day("thursday")[0]["banded_adverts"][0]) == 9


def test_an_unchanged_day_is_not_worked_out_again(sched):
    g = Gen()
    advert_check.check_channel(g, sched, 3, TODAY)
    g.build_day_rundown = g._trim_to_hour_ceiling = lambda *_: pytest.fail("looked again")
    assert advert_check.check_channel(g, sched, 3, TODAY) == []


def test_it_runs_even_with_the_nightly_rebuild_switched_off(sched, monkeypatch):
    import auto_schedule
    seen = []
    monkeypatch.setattr(auto_schedule, "load_auto_generate_config", lambda: {"enabled": False})
    monkeypatch.setattr(auto_schedule, "_special_days_pass", lambda *a: None)
    monkeypatch.setattr(auto_schedule, "_advert_check_pass", lambda *a: seen.append(a[-1]))
    auto_schedule._nightly_pass(None, sched, None)
    assert seen


def test_a_programme_break_nothing_was_booked_into_is_closed(sched):
    sched.update_day_schedule("sunday", [prog("10:00", "long", 0, junction_adverts=["/ad"] * 5, banded_adverts=None)], weekly=True)
    advert_check.check_channel(Gen(), sched, 3, TODAY)
    assert sched.get_weekly_day("sunday")[0]["banded_adverts"] == [[]]


def test_every_length_is_measured_before_the_day_is_judged(sched, monkeypatch):
    asked = []
    monkeypatch.setattr("duration_cache.get_duration", lambda p, probe=True, raw=False: asked.append((p, probe)) or 1200)
    advert_check.hold_day(Gen(), sched.get_weekly_day("friday"), TODAY)
    assert ("/friday", True) in asked


@pytest.mark.parametrize("booked, airs", [([], []), (None, ["/drawn live"])])
def test_a_programme_break_booked_as_empty_airs_no_adverts(booked, airs):
    """Both channels play mid-programme breaks from a sequence, and that path
    treated "none" as "not worked out yet"."""
    from direct_playout import DirectPlayout
    p = DirectPlayout.__new__(DirectPlayout)
    p._break_ctx, p._junction_pre_resolved_adverts, p._advert_break_ceiling = {"adverts": booked}, None, None
    p._pick_break_adverts = lambda *a: ["/drawn live"]
    assert p._build_sequence_step_raw({"type": "advert_break"}) == airs
