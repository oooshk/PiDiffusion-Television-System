"""What is seen between two channels: snow, the old one carrying on, or a
needle on a tuning scale (channel_change.py)."""
import os
import threading
import time
from unittest import mock

import pytest

import channel_change as cc
import direct_playout as dp


@pytest.fixture(autouse=True)
def own_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(cc, "CONFIG_PATH", tmp_path / "channel_change.json")
    monkeypatch.setattr(cc, "_SNOW", tmp_path / "snow.bgra")


def test_snow_unless_something_else_was_chosen():
    usual = {"mode": "snow", "scale": "channel"}
    assert cc.load() == usual
    assert cc.save({"mode": "keep"}) == {**usual, "mode": "keep"} == cc.load()
    assert cc.save({"mode": "fireworks", "scale": "wireless"}) == usual
    cc.CONFIG_PATH.write_text("{")
    assert cc.load() == usual
    cc.CONFIG_PATH.write_text('{"mode": "tune"}')       # as saved before there was a choice of scale
    assert cc.load() == {"mode": "tune", "scale": "channel"}


def test_the_readout_counts_through_to_the_new_channel():
    numbers = [1, 2, 3, 7, 9]
    said = [cc.readout("channel", numbers, a / 100) for a in range(0, 401)]
    assert said[0] == "CH 1" and said[-1] == "CH 9" and {"CH 4", "CH 5", "CH 6"} <= set(said)
    for scale, first, last in (("vhf", 45, 214.75), ("uhf", 471.25, 847.25), ("cable", 105.25, 463.25)):
        name, band = cc.BANDS[scale]
        assert (band[0][1], band[-1][1]) == (first, last)
        mhz = [float(cc.readout(scale, numbers, a / 100).split()[-2]) for a in range(0, 401)]
        assert mhz == sorted(mhz) and len(set(mhz)) > 8 and first <= mhz[0] and mhz[-1] <= last
        assert cc.readout(scale, numbers, 2).startswith(name + " ")
        assert cc.scale_image(numbers, 640, 360, scale).getbbox()
    assert cc.readout("uhf", [4], 0.0) and cc.readout("channel", [4], 0.0) == "CH 4" and cc.readout("channel", [], 0) == ""


@pytest.mark.parametrize("scale", [s["id"] for s in cc.SCALES])
def test_each_scale_runs_and_says_where_it_ended(scale, monkeypatch):
    said, draw = [], cc.readout_image
    monkeypatch.setattr(cc, "readout_image", lambda text, *a: said.append(text) or draw(text, *a))
    t = cc.Tuner(Player(), [3, 4, 50], 3, 640, 360, scale=scale)
    t.OUT, t.IN, t.LINGER, t.TICK = 0.1, 0.3, 0.6, 0.01
    t.to(50)
    assert t.opaque.wait(3)
    t.land()
    finish(t)
    assert len(said) > 2 and said[-1] == cc.readout(scale, [3, 4, 50], 2.0)


def test_the_snow_thickens_and_ends_opaque():
    data = open(cc.snow_file(), "rb").read()
    assert len(data) == cc.FRAME * (cc.STEPS * 2 + cc.FULL)
    seen = []
    for level in (0.15, 0.4, 0.7, 1.0):
        at = cc.snow_index(level, 0) * cc.FRAME
        frame = data[at:at + cc.FRAME]
        alpha = frame[3::4]
        seen.append(sum(alpha) / len(alpha))
        assert all(c <= a for c, a in zip(frame[0::4], alpha)), "mpv wants the colour thinned by the alpha"
    assert seen == sorted(seen) and seen[0] < 40 and seen[-1] == 255
    assert cc.snow_index(0.0, 3) is None


class Player:
    def __init__(self):
        self.said = []

    def __call__(self, *a):
        self.said.append(a)


def tuner(player, start=3):
    t = cc.Tuner(player, [3, 4, 5], start, 640, 360)
    t.OUT, t.IN, t.LINGER, t.TICK = 0.1, 0.1, 0.05, 0.01
    return t


def finish(t):
    until = time.time() + 5
    while t.running and time.time() < until:
        time.sleep(0.01)
    assert not t.running


def test_the_needle_waits_short_of_a_channel_that_is_not_ready():
    t = cc.Tuner(Player(), [3, 4, 5], 3, 640, 360)      # at its real speed, without waiting for it
    t.goal = 1.0
    for _ in range(400):
        t.step(0.05)
    assert 0.8 < t.at < 0.95 and t.level == 1 and t.opaque.is_set()
    t.land()
    while t.step(0.02):
        pass
    assert abs(t.at - 1.0) < 0.02 and t.level == 0


def test_it_tidies_up_and_gives_the_sound_back():
    p = Player()
    t = tuner(p)
    t.to(5)
    assert t.opaque.wait(3)
    t.land()
    finish(t)
    gains = [a[2] for a in p.said if a[:2] == ("set_property", "volume-gain")]
    assert min(gains) == -t.QUIET and gains[-1] == 0
    removed = {a[1] for a in p.said[-5:] if a[0] == "overlay-remove"}
    assert removed == {t.SNOW, t.SCALE, t.NEEDLE, t.READOUT}
    needles = [a[2] for a in p.said if a[:2] == ("overlay-add", t.NEEDLE)]
    assert needles[-1] > needles[0] and needles == sorted(needles)


def test_a_second_press_carries_on_from_where_the_needle_is():
    p = Player()
    t = tuner(p)
    t.to(4)
    assert t.opaque.wait(3)
    t.land()
    time.sleep(0.03)
    t.to(3)
    assert not t._landed
    assert t.opaque.wait(3)
    t.land()
    finish(t)
    assert t.goal == 0 and t.at < 0.3, "back towards the first channel"
    assert sum(a[:2] == ("overlay-add", t.SCALE) for a in p.said) == 1


def test_a_failure_never_leaves_snow_on_the_screen(monkeypatch):
    p = Player()
    t = tuner(p)
    monkeypatch.setattr(cc, "scale_image", mock.Mock(side_effect=OSError("no font")))
    t.to(4)
    finish(t)
    assert ("overlay-remove", t.SNOW) in p.said and t.opaque.is_set()


# ---- the hold and the first file ----
def held(keep):
    p = dp.DirectPlayout.__new__(dp.DirectPlayout)
    p.mpv = mock.Mock()
    p._stop, p._hold_changed = threading.Event(), threading.Event()
    p._hold_files, p._hold_label, p._hold_gen, p._hold_freeze = ["/snow.mp4"], "Ch 4", 1, False
    p._hold_start_seconds, p._hold_segments, p._hold_keep = 0.0, None, keep
    return p


def test_the_old_picture_is_left_running():
    p = held(True)
    t = threading.Thread(target=p._play_hold)
    t.start()
    time.sleep(0.1)
    assert t.is_alive() and not p.mpv.loadfile.called
    p._hold_files = None
    p._hold_changed.set()
    t.join(2)
    assert not t.is_alive() and not p.mpv.loadfile.called
    p.mpv.command.assert_any_call("set_property", "loop-file", "no")


def test_a_new_channel_opens_at_its_place_and_a_break_as_before():
    p = held(False)
    p.mpv.get.return_value = 600.2
    p._joining = True
    p._open_at("/film.mkv", 600.0)
    p.mpv.loadfile.assert_called_once_with("/film.mkv", start=600.0)
    assert not p.mpv.seek_abs.called and p._joining is False
    p.mpv.loadfile.reset_mock()
    p._open_at("/film.mkv", 600.0)
    p.mpv.loadfile.assert_called_once_with("/film.mkv")
    p.mpv.seek_abs.assert_called_with(600.0)


def test_a_place_that_was_not_reached_is_looked_for_again():
    p = held(False)
    p.mpv.get.return_value = 0.0
    p._joining = True
    p._open_at("/film.mkv", 600.0)
    p.mpv.seek_abs.assert_called_with(600.0)


def test_start_goes_to_mpv_with_the_file(monkeypatch):
    m = dp.MpvIPC()
    said = []
    monkeypatch.setattr(m, "command", lambda *a: said.append(a) or {"error": "success"})
    monkeypatch.setattr(m, "look_apply", lambda *a: None)
    m.loadfile("/x/cache/thing.mp4", start=12.5)
    load = next(a for a in said if a[0] == "loadfile")
    assert load[2:4] == ("replace", -1) and "start=12.50" in load[4]
    assert m.loads == 1


def test_the_new_picture_is_the_one_waited_for():
    p = held(False)
    p._switch_seq, p._NEW_PICTURE_MAX_SECONDS = 1, 0.3
    now = {"path": "/old.mkv", "time-pos": 50.0, "seeking": False}
    p.mpv.get, p.mpv.feed_url = now.get, None
    p.mpv.showing_last = lambda: dp.MpvIPC.showing_last(p.mpv)
    p.mpv.loads, p.mpv.last_file = 7, "/new.mkv"
    assert not p._new_picture_up(6, 1), "the old file is still the one playing"
    now["path"] = "/new.mkv"
    assert p._new_picture_up(6, 1)
    assert not p._new_picture_up(7, 1), "nothing has been loaded since"
    assert not p._new_picture_up(6, 2), "another press has taken over"


# ---- the time a change takes, and what is left of the old channel ----
def changing():
    p = held(False)
    p.mpv.get.return_value = 600.2
    p._channel_gen, p._channel_number, p._tuning = 1, 3, True
    p._clear_dog = mock.Mock()
    return p


def test_the_old_logo_goes_with_the_old_picture():
    p = changing()
    p._joining = True
    p._open_at("/film.mkv", 600.0)
    p._clear_dog.assert_called_once_with()
    p._open_at("/film.mkv", 900.0)
    p._clear_dog.assert_called_once_with()


def test_the_next_junction_is_not_begun_until_the_picture_is_up():
    p, done = changing(), threading.Event()
    p._once_tuned(done.set, "x")
    assert not done.wait(0.5)
    p._tuning = False
    assert done.wait(2)
    done.clear()
    p._once_tuned(done.set, "x")
    assert done.is_set(), "at once when nothing is being changed"


def test_it_is_dropped_if_the_channel_is_changed_again():
    p, done = changing(), threading.Event()
    p._once_tuned(done.set, "x")
    p._channel_gen, p._tuning = 2, False
    assert not done.wait(0.6)


def holder(monkeypatch, tmp_path, draw):
    import producer
    p = changing()
    p._holder_pick, p._safe_exists = None, lambda f: True
    p._manifest_to_file = lambda m: m
    monkeypatch.setattr(producer, "render_for_context", draw)
    monkeypatch.setattr(dp, "_ensure_blackout_clip", lambda s: "/black.mp4")
    return p


def test_a_holding_card_is_never_waited_for(monkeypatch, tmp_path):
    go, drawn = threading.Event(), []

    def slow(*a, **k):
        go.wait(5)
        drawn.append(1)
        return "/card.mp4"
    p = holder(monkeypatch, tmp_path, slow)
    began = time.time()
    assert p._holder_file("programme_junction", wait=0.2) == ("/black.mp4", "a blank screen")
    assert time.time() - began < 1
    p._sticky_holder_file("programme_junction")
    assert p._holder_pick is None, "the blank is not kept to: the card is coming"
    go.set()
    p._holder_jobs[3].join(2)
    assert p._sticky_holder_file("programme_junction")[0] == "/card.mp4" and p._holder_pick
    assert p._holder_file("programme_junction")[0] == "/card.mp4"


def test_a_station_with_no_holding_card_keeps_its_blank(monkeypatch, tmp_path):
    p = holder(monkeypatch, tmp_path, lambda *a, **k: None)
    assert p._sticky_holder_file("programme_junction")[0] == "/black.mp4" and p._holder_pick
    p._channel_number = 4
    assert p._holders.get(4) is None, "one channel's card is never another's"


def test_a_test_card_is_never_waited_for_either(monkeypatch, tmp_path):
    """Whizzbang's took 47 seconds, with Matinee's film still on the screen (2 January 2027)."""
    go = threading.Event()
    p = holder(monkeypatch, tmp_path, lambda *a, **k: None)
    monkeypatch.setattr(p, "_testcard_file", lambda number=None: go.wait(5) and f"/bars-{number}.mp4", raising=False)
    began = time.time()
    f, what = p._sticky_holder_file("closedown")
    assert f == "/black.mp4" and "blank" in what and time.time() - began < 4
    assert p._holder_pick is None, "the blank is not kept to: the card is coming"
    go.set()
    p._testcard_jobs[3].join(2)
    assert p._sticky_holder_file("closedown") == ("/bars-3.mp4", "test card") and p._holder_pick


def late(monkeypatch, arrives, style="tune"):
    """A change to a channel whose picture comes after `arrives` seconds, or never: what was on behind the
    snow when it cleared."""
    import channel_change, channels
    p = changing()
    p._switch_seq, p._NEW_PICTURE_MAX_SECONDS, p._MOVING_MAX_SECONDS = 0, 0.3, 0
    p._CHANNEL_INTERLUDE_SECONDS, p._CHANNEL_BANNER_SECONDS, p._hold_files, p._hold_gen = 0, 0, None, 0
    on, seen = {"path": "/old.mkv", "time-pos": 50.0, "seeking": False}, []
    p.mpv.get, p.mpv.loads, p.mpv.last_file = on.get, 7, "/old.mkv"

    def load(f, start=0.0):
        p.mpv.last_file = on["path"] = f
        p.mpv.loads += 1
    p.mpv.loadfile = load
    opaque = threading.Event()
    opaque.set()
    p._tuner = mock.Mock(opaque=opaque, IN=0)
    p._tuner.land = lambda: seen.append(on["path"])

    def hold(files, label=None, keep_picture=False):
        p._hold_files, p._hold_label = files, label

    def back():
        p._hold_files = None
        if arrives is not None:
            threading.Timer(arrives, load, ["/new.mkv"]).start()
        return {}
    for name, f in (("hold", hold), ("return_to_schedule", back), ("_same_number", lambda n: False),
                    ("_apply_channel", lambda c: setattr(p, "_channel_number", c["number"]))):
        setattr(p, name, f)
    for name in ("_tune_across", "_wait_old_channel_out", "_after_landing", "_show_channel_osd", "_hide_channel_osd", "_watch_channel_landed"):
        setattr(p, name, lambda *a: None)
    monkeypatch.setattr(channels, "get", lambda n: {"number": n, "name": "Whizzbang"})
    monkeypatch.setattr(channel_change, "load", lambda: {"mode": style})
    monkeypatch.setattr(dp, "_ensure_static_clip", lambda: "/snow.mp4")
    monkeypatch.setattr(dp, "_ensure_blackout_clip", lambda s: "/black.mp4")
    p.switch_channel(7)
    until = time.time() + 5
    while p._tuning and time.time() < until:
        time.sleep(0.02)
    time.sleep(0.1)
    return seen


def test_the_snow_never_clears_on_the_old_channel(monkeypatch):
    assert late(monkeypatch, 0.1)[0] == "/new.mkv"
    assert late(monkeypatch, 0.45)[0] == "/new.mkv", "late, and still waited for"
    assert late(monkeypatch, None)[0] == "/black.mp4", "no picture at all, but not the old one"
