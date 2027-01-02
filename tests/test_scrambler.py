"""The scrambled channel: scrambler.py and playout/scrambled.py."""
import json
import threading
import time
from unittest import mock

import pytest

import direct_playout as dp
import scrambler


@pytest.fixture(autouse=True)
def own_folder(tmp_path, monkeypatch):
    import channel_change
    monkeypatch.setattr(channel_change, "snow_file", lambda: "/snow.bgra")
    monkeypatch.setattr(scrambler.Scrambler, "TICK", 0.005)
    monkeypatch.setattr(scrambler.Scrambler, "BURST", 0.03)
    monkeypatch.setattr("channels.config_path", lambda f, n=None: tmp_path / f)
    monkeypatch.setattr("channels.config_write_path", lambda f, n=None: tmp_path / f)
    return tmp_path


class Player:
    def __init__(self, may=True):
        self.said, self.may, self.logo = [], may, []
        self.it = scrambler.Scrambler(self, lambda: self.may, self.logo.append)

    def command(self, *a):
        self.said.append(a)
        return {"error": "success"}

    def get(self, what):
        return {"osd-width": 1280, "osd-height": 720}.get(what)

    def look_apply(self):
        self.said.append(("look", bool(self.it.shader())))

    def wait(self, secs=3.0):
        until = time.time() + secs
        while self.it.running and time.time() < until:
            time.sleep(0.005)
        assert not self.it.running


def of(**kw):
    return scrambler.tidy(kw)


def test_nothing_happens_until_it_is_chosen():
    s = scrambler.load()
    assert s["change"] == s["air"] == "never" and not s["everything"]
    assert not any(scrambler.on_this_change(s) for _ in range(50))
    assert all(scrambler.on_this_change(of(change="always")) for _ in range(5))
    some = sum(scrambler.on_this_change(of(change="sometimes")) for _ in range(600))
    assert 120 < some < 290


def test_what_is_sent_is_made_sense_of(own_folder):
    s = scrambler.save({"change": "always", "air": "hourly", "card": "yes", "line1": "  Too\n\x00 many " + "x" * 99, "line2": ""})
    assert s["change"] == "always" and s["air"] == "never" and s["card"] is True and s["line2"] == ""
    assert s["line1"].startswith("Too many xx") and len(s["line1"]) <= scrambler.LINE
    assert scrambler.load() == s == json.loads((own_folder / "scrambler.json").read_text())


def test_it_comes_and_goes_and_leaves_nothing_behind():
    p = Player()
    assert p.it.start(of(change="always"), 0.2)
    p.wait()
    assert ("look", True) in p.said and p.said.count(("look", False)) == 1
    assert p.said.index(("look", True)) < p.said.index(("look", False))
    static, card = scrambler.Scrambler.STATIC, scrambler.Scrambler.CARD
    for n in (static, card):
        mine = [a[0] for a in p.said if a[0].startswith("overlay") and a[1] == n]
        assert "overlay-add" in mine and mine[-1] == "overlay-remove"
    assert [a[1] for a in p.said if a[0] == "af"] == ["add", "remove"]
    assert p.logo == [False, True]
    assert p.said[-1] == ("overlay-remove", static), "the static covers the clearing"


def test_clear_sound_is_left_alone_and_no_words_is_no_card():
    p = Player()
    p.it.start(of(sound="clear", line1="", line2=""), 0.1)
    p.wait()
    assert not [a for a in p.said if a[0] == "af" or a[:2] == ("overlay-add", scrambler.Scrambler.CARD)]


def test_it_stops_when_what_is_on_may_not_be_scrambled():
    p = Player()
    p.it.start(of(), None)
    time.sleep(0.05)
    assert p.it.running
    p.may = False
    p.wait()
    assert p.said[-1][0] == "overlay-remove" and p.it.shader() is None
    assert not p.it.start(of(), 1) and not p.it.running


def test_the_next_file_can_come_up_scrambled():
    p = Player()
    assert p.it.shader() is None
    p.it.arm()
    assert p.it.shader().endswith("scramble.glsl")
    p.it.stop()
    assert p.it.shader() is None and p.said[-1] == ("look", False)


def test_a_failure_puts_the_picture_right():
    p = Player()
    with mock.patch.object(scrambler, "card_image", side_effect=OSError):
        p.it.start(of(), None)
        p.wait()
    assert p.it.shader() is None and p.logo[-1:] == [True]


def test_the_shader_works_at_its_own_size():
    t = scrambler.SHADER.read_text()
    assert t.startswith("//!HOOK MAIN\n//!BIND HOOKED\n//!WIDTH 960\n//!HEIGHT 576") and "OUTPUT" not in t
    assert t.count("HOOKED_tex(") == 1, "one read of the picture: a Pi has to keep up"


def test_it_is_worn_under_the_look_of_the_set(monkeypatch):
    import picture_look as pl
    m = object.__new__(dp.MpvIPC)
    m.last_file, told = "/a.mp4", []
    monkeypatch.setattr(m, "command", lambda *a: told.append(a) or {"error": "success"}, raising=False)
    monkeypatch.setattr(pl, "load", lambda n=None: pl.of_look("mono_405"))
    monkeypatch.setattr(pl, "is_fast", lambda p: False)
    monkeypatch.setattr("channels.current_number", lambda: 3)
    m.scrambled = lambda: "/scramble.glsl"
    m.look_apply()
    sent = next(a[2] for a in told if a[1] == "glsl-shaders")
    assert sent[0] == "/scramble.glsl" and "look_" in sent[1]


# ---- when ----
def station(**s):
    p = object.__new__(dp.DirectPlayout)
    p.mpv, p._stop = mock.Mock(), threading.Event()
    p.mpv.last_file = "/film.mkv"
    p._offair, p._hold_files, p._tuning, p._closing_down, p._feed = False, None, False, False, None
    p._now, p._current_programme, p._channel_number = {"type": "films"}, {"title": "A film"}, 5
    p._news_playing = lambda: None
    p._scrambler = mock.Mock(running=False, _ends=None)
    p._scrambler.start.return_value = True
    scrambler.save(s)
    return p


@pytest.mark.parametrize("change", [
    {"_offair": True}, {"_hold_files": ["/tape"]}, {"_closing_down": True}, {"_now": {"type": "closedown"}},
    {"_feed": {"up": False, "logo": False}}, {"_current_programme": None}, {"_news_playing": lambda: (None, 9)}])
def test_what_is_never_scrambled(change):
    p = station(air="often")
    assert p._may_scramble()
    for k, v in change.items():
        setattr(p, k, v)
    assert not p._may_scramble()


def test_the_news_and_the_announcer_only_if_asked():
    p = station(everything=True)
    p._current_programme, p._news_playing = None, lambda: ({"file": "x"}, 9)
    assert p._may_scramble()
    p._hold_files = ["/teletext"]
    assert not p._may_scramble()


def test_now_and_then_waits_its_time_and_keeps_off_the_end():
    p = station(air="often")
    p.mpv.get.return_value = 600
    p._scramble_tick(1000.0)
    due = p._scramble_due[2]
    assert 1300 <= due <= 1900 and not p._scrambler.start.called
    p._scramble_tick(due - 1)
    assert not p._scrambler.start.called
    p.mpv.get.return_value = 40         # the end card
    p._scramble_tick(due + 1)
    assert not p._scrambler.start.called
    p.mpv.get.return_value = 600
    p._scramble_tick(due + 2)
    assert 4.5 <= p._scrambler.start.call_args.args[1] <= 5.5 and p._scramble_due is None


def test_never_means_never_and_always_goes_on():
    p = station(change="always")
    p._scramble_tick(1e9)
    assert not p._scrambler.start.called
    p = station(air="always")
    p._scramble_tick(0.0)
    assert len(p._scrambler.start.call_args.args) == 1, "no end to it"
    scrambler.save({"air": "never"})
    p._scrambler.running = True
    p._scramble_tick(1.0)
    p._scrambler.stop.assert_called_once_with()


def test_arriving():
    p = station(change="always")
    s = p._scramble_arriving()
    p._scrambler.arm.assert_called_once_with()
    p._scramble_landed(s)
    assert 4.5 <= p._scrambler.start.call_args.args[1] <= 5.5
    p = station()
    assert p._scramble_arriving() is None and not p._scrambler.arm.called


def test_a_closedown_only_if_it_is_chosen():
    """Matinee was set to come up scrambled, and was shut (2 January 2027)."""
    for shut in ({"_closing_down": True}, {"_now": {"type": "closedown"}}):
        for closedown in (False, True):
            p = station(air="often", everything=not closedown, closedown=closedown)
            p._current_programme = None
            for k, v in shut.items():
                setattr(p, k, v)
            assert p._may_scramble() is closedown
            p._scramble_due, p.mpv.get.return_value = (5, "often", 0.0), None       # teletext: nothing to be near the end of
            p._scramble_tick(1.0)
            assert p._scrambler.start.called is closedown
            p._scramble_asked = True
            assert p._may_scramble(), "the button asks for it"
    p = station(closedown=True)
    p._now, p._current_programme = {"type": "startup"}, None
    assert not p._may_scramble()


def test_pages_with_no_picture_under_them_have_static_all_the_while(monkeypatch):
    import channel_change
    seen = []
    monkeypatch.setattr(channel_change, "snow_index", lambda level, tick: seen.append(level) or 1)
    p = Player()
    p.get = lambda what: {"osd-width": 1280, "osd-height": 720, "vid": False}.get(what)
    p.it.start(of(), 0.3)
    p.wait()
    assert min(seen) >= 0.35


def test_how_long_is_the_channel_s_own():
    for sent, kept in ((12, 12), ("8", 8), (0, 2), (500, 30), ("", 5), (None, 5), (True, 5), ("nan", 5), ("inf", 5)):
        assert of(seconds=sent)["seconds"] == kept, sent
    p = station(change="always", air="often", seconds=12)
    p._scramble_landed(p._scramble_arriving())
    assert 10.8 <= p._scrambler.start.call_args.args[1] <= 13.2
    assert p.scramble_now()["seconds"] == p._scrambler.start.call_args.args[1] == 12


def test_settings_from_before_there_was_a_length_still_work(own_folder):
    (own_folder / "scrambler.json").write_text('{"change": "always", "sound": "clear"}')
    assert scrambler.load()["seconds"] == 5 and scrambler.load()["change"] == "always"


def test_the_button():
    p = station()
    assert p.scramble_now()["status"] == "scrambled"
    p._scrambler.running = True
    assert p.scramble_now()["status"] == "clear"
    p._scrambler.running, p._scrambler.start.return_value = False, False
    assert "error" in p.scramble_now() and not p._scramble_asked


def test_the_logo_goes_behind_it_and_comes_back():
    p = station()
    p._dog_up, p._dog_level, seen = True, 0.25, []
    p._dog_mode = lambda gc: "image"
    p._graphics_config, p._stop_dog_anim, p._dog_belongs_here = dict, lambda: None, lambda: True
    p._prepare_dog_frames = lambda *a: seen.append(a) or None
    p._dog_ass = lambda gc, level: seen.append(level)
    p.mpv.get.return_value = 720
    p._scramble_logo(False)
    assert not seen and p._dog_up
    p._scramble_logo(True)
    assert 0.25 in seen, "as faint as it was"
