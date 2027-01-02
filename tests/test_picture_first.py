"""2 January 2027: the picture stuttered on one channel while the news was read for
another, and while a third had its week made over as it opened."""
import sys
import types
from datetime import date, datetime
from unittest import mock

import pytest

import auto_schedule
import continuity_tts
import dated_schedules
from continuity_tts import ContinuityTTS


# ---- the voices ----
@pytest.fixture
def piper(tmp_path, monkeypatch):
    """A stand-in for the engine, and a voice."""
    made, order = [], []

    class Options:
        pass
    ort = types.SimpleNamespace(SessionOptions=Options, ExecutionMode=types.SimpleNamespace(ORT_SEQUENTIAL="one"),
                                InferenceSession=lambda path, opts, providers: made.append((path, opts)) or order.append("loaded") or "session")
    voice = mock.Mock(side_effect=lambda session, config: types.SimpleNamespace(session=session, config=config))
    config = types.SimpleNamespace(PiperConfig=types.SimpleNamespace(from_dict=dict), SynthesisConfig=dict)
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    monkeypatch.setitem(sys.modules, "piper", types.SimpleNamespace(PiperVoice=voice, config=config))
    monkeypatch.setitem(sys.modules, "piper.config", config)
    monkeypatch.setattr(ContinuityTTS, "_piper_voices", {})
    monkeypatch.setattr(continuity_tts.os, "cpu_count", lambda: 4)
    monkeypatch.setattr(ContinuityTTS, "_lower_synthesis_priority", classmethod(lambda cls: order.append("lowered")))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "tts_models").mkdir()
    (tmp_path / "tts_models/v.onnx").write_bytes(b"")
    (tmp_path / "tts_models/v.onnx.json").write_text('{"a": 1}')
    t = ContinuityTTS(tts_provider="piper", voice="v", cache_dir=str(tmp_path / "c")) if "cache_dir" in ContinuityTTS.__init__.__code__.co_varnames \
        else ContinuityTTS(tts_provider="piper", voice="v")
    return types.SimpleNamespace(t=t, made=made, order=order, voice=voice)


def test_piper_leaves_the_picture_its_cores(piper):
    v = piper.t._get_piper_voice()
    (_, opts), = piper.made
    assert opts.intra_op_num_threads == 2 and opts.inter_op_num_threads == 1
    assert v.session == "session" and v.config == {"a": 1}
    assert piper.t._get_piper_voice() is v and len(piper.made) == 1


def test_it_stands_behind_the_picture_before_it_is_loaded(piper):
    piper.t._generate_piper_tts("Good evening.")
    assert piper.order[:2] == ["lowered", "loaded"]


def test_a_voice_is_still_had_if_it_cannot_be_held_back(piper):
    piper.voice.side_effect = TypeError
    piper.voice.load.return_value = "as it comes"
    assert piper.t._get_piper_voice() == "as it comes"


def test_with_nothing_on_it_may_have_them_all(piper, monkeypatch):
    monkeypatch.setattr(continuity_tts, "_all_cores", False)
    monkeypatch.setattr(continuity_tts, "_no_boost_until", 0.0)
    piper.t._get_piper_voice()
    assert continuity_tts.use_all_cores(True)
    piper.t._get_piper_voice()
    assert continuity_tts.use_all_cores(False)
    piper.t._get_piper_voice()
    assert [o.intra_op_num_threads for _, o in piper.made] == [2, 4, 2]


# ---- the week made over ----
def row(time, mins, kind="programs"):
    return {"time": time, "duration": mins, "type": kind}


FOUR = [row("08:00", 900), row("23:00", 57), row("23:57", 483, "closedown")]        # Channel 4's own Friday
TVS = [row("09:25", 800), row("23:30", 164), row("02:14", 226, "closedown")]


def test_when_a_day_closes():
    assert dated_schedules.closes_at(FOUR) == -3
    assert dated_schedules.closes_at(TVS) == 134
    assert dated_schedules.closes_at(TVS[:2]) is None and dated_schedules.closes_at([]) is None


class Sched:
    def __init__(self, rows, until):
        self.rows, self.until = rows, until

    def last_night(self):
        now = auto_schedule.datetime.now()
        return date(2027, 1, 1) if now.hour * 60 + now.minute < self.until else None

    def get_day_name(self, d):
        return "friday"

    def get_day_schedule(self, name, on=None):
        return self.rows


@pytest.mark.parametrize("rows, until, at, over", [
    (FOUR, 480, (4, 0), True), (FOUR, 480, (0, 30), False),
    (TVS, 360, (3, 0), False), (TVS, 360, (4, 0), True),
    ([row("18:00", 600), row("04:00", 240)], 480, (7, 0), False),       # programmes to the end
    (FOUR, 480, (8, 4), True)])
def test_an_hour_into_the_closedown_is_late_enough(monkeypatch, rows, until, at, over):
    now = datetime(2027, 1, 2, *at)
    monkeypatch.setattr(auto_schedule, "datetime", mock.Mock(now=lambda: now))
    assert auto_schedule._list_is_over(Sched(rows, until), now) is over


def test_it_keeps_off_while_somebody_is_watching(monkeypatch):
    made, cfg = [], {"enabled": True, "run_hour": 4}
    at = [datetime(2027, 1, 2, 8, 4)]
    watching = [True]
    monkeypatch.setattr(auto_schedule, "datetime", mock.Mock(now=lambda: at[0]))
    monkeypatch.setattr(auto_schedule, "_being_watched", lambda: watching[0])
    monkeypatch.setattr(auto_schedule, "_last_failure", {})
    monkeypatch.setattr("channels.load", lambda: {"channels": [{"number": 4, "id": "x"}]})
    for name in ("_special_days_pass", "_advert_check_pass", "_write"):
        monkeypatch.setattr(auto_schedule, name, lambda *a: None)
    monkeypatch.setattr(auto_schedule, "load_auto_generate_config", lambda: cfg)
    monkeypatch.setattr(auto_schedule, "_own_last_run_date", lambda c: c.get("last_run_date"))
    monkeypatch.setattr(auto_schedule, "regenerate_yesterday", lambda *a: made.append(at[0].hour) or "friday")
    go = lambda: auto_schedule._nightly_pass(None, Sched(FOUR, 480), None)
    go()
    assert not made
    watching[0] = False
    go()
    go()
    assert made == [8], "once"
    cfg.pop("last_run_date")
    watching[0], at[0] = True, datetime(2027, 1, 2, 22, 1)
    go()
    assert made == [8, 22], "never missed altogether"


def test_nobody_is_watching_a_closed_channel(monkeypatch):
    import picture_guard
    p = types.SimpleNamespace(_current_programme=None, _tape_playing=None)
    monkeypatch.setattr(picture_guard, "player", lambda: p)
    assert not auto_schedule._being_watched()
    p._current_programme = {"title": "Dramarama"}
    assert auto_schedule._being_watched()
    monkeypatch.setattr(picture_guard, "player", None)
    assert not auto_schedule._being_watched()
