"""The break bumpers' own sound level (Presentation > Breaks)."""
import sys
import threading
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import direct_playout as dp  # noqa: E402
from playout import advert_planner as ap  # noqa: E402


@pytest.mark.parametrize("percent,db", [(100, 0), (50, -10), (25, -20), (0, -33.2), (300, 0), ("x", 0), (None, 0), (float("nan"), 0)])
def test_half_is_ten_down(percent, db):
    assert ap.bumper_gain({"break_bumper_volume": percent}) == pytest.approx(db, abs=0.05)


def test_left_alone_unless_asked():
    assert ap.bumper_gain({}) == 0
    assert ap._DEFAULTS["break_bumper_volume"] == 100


def ipc():
    m = dp.MpvIPC.__new__(dp.MpvIPC)
    m.command = mock.Mock(return_value={"error": "success"})
    for n in ("look_apply", "_select_audio_track_for", "_select_subtitles_for"):
        setattr(m, n, mock.Mock())
    m._sub_delay_path, m._sub_delay, m._sub_delay_base_path, m._sid = None, 0.0, None, "no"
    return m


def loads(m):
    return [c.args for c in m.command.call_args_list if c.args[0] == "loadfile"]


def test_only_the_next_file_is_turned_down(tmp_path):
    m = ipc()
    m.next_gain = -10.0
    with mock.patch("picture_box.crop_for", return_value=None), mock.patch("film_speed.speed_of", return_value=1.0):
        m.loadfile(str(tmp_path / "bumper.mp4"))
        m.loadfile(str(tmp_path / "advert.mp4"))
    first, second = loads(m)
    assert first[-1] == "volume-gain=-10"
    assert "volume-gain" not in str(second)


def played(typ, moment):
    p = dp.DirectPlayout.__new__(dp.DirectPlayout)
    p.mpv, p._stop, p._hold_files = mock.Mock(next_gain=0.0), threading.Event(), None
    p._seq_step_toured_live = None
    p._log_step_air = p._note_spot = mock.Mock()
    p._advert_boundary = lambda f, b: b
    got = []
    p._play_step_clip = lambda *a, **k: got.append(p.mpv.next_gain)
    with mock.patch.object(ap, "bumper_gain", return_value=-10.0), mock.patch.object(dp, "_now_secs", return_value=0):
        p._play_seq_part("x.mp4", None, {"type": typ}, 100, moment=moment)
    assert p.mpv.next_gain == 0.0
    return got


@pytest.mark.parametrize("typ,moment,db", [("bumper", "break", -10.0), ("advert_break", "break", 0.0),
                                           ("bumper", "closedown", 0.0), ("ident", "programme_junction", 0.0)])
def test_the_bumpers_of_a_break_and_nothing_else(typ, moment, db):
    assert played(typ, moment) == [db]
