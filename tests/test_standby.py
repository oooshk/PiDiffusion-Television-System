"""The standby junction: standby.py and playout/standing_by.py."""
import json
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import pytest

import direct_playout as dp
import producer
import saved_sequences
import standby

COUNT = {"type": "countdown", "text": "{count}", "waiting": "SHORTLY", "font_size": 72, "color": "#ffffff",
         "x_frac": 0.3, "y_frac": 0.7, "w_frac": 0.4, "h_frac": 0.15}
WORDS = {"type": "text", "text": "PLEASE STAND BY", "font_size": 60, "color": "#ffffff", "x_frac": 0.1, "y_frac": 0.3, "w_frac": 0.8, "h_frac": 0.2}


@pytest.fixture(autouse=True)
def station(tmp_path, monkeypatch):
    """One channel, 7, with nothing of its own."""
    cards, seqs = tmp_path / "cards.json", tmp_path / "seqs.json"
    monkeypatch.setattr(standby, "HOME", tmp_path / "standby")
    monkeypatch.setattr(producer, "_registry_path", lambda: cards)
    monkeypatch.setattr(producer, "_registry_write_path", lambda: cards)
    monkeypatch.setattr(producer, "_STORE_DIR", tmp_path / "made")
    monkeypatch.setattr(saved_sequences, "_registry_path", lambda: seqs)
    monkeypatch.setattr(saved_sequences, "_registry_write_path", lambda: seqs)
    monkeypatch.setattr("channels.get", lambda n=None: {"number": 7, "id": "seven", "name": "Seven"})
    monkeypatch.setattr("channels.scoped", lambda n: mock.MagicMock())
    monkeypatch.setattr(standby, "_told", {})
    monkeypatch.setattr(standby, "_rows", {})
    return tmp_path


def card(kinds=(), elements=(WORDS, COUNT), **k):
    items = producer._load_registry()
    t = {"id": f"c{len(items)}", "name": "x", "background": {"type": "color", "color1": "#102040", "frame": False},
         "elements": list(elements), "kinds": list(kinds), "hold_seconds": 4, **k}
    producer._save_registry(items + [t])
    standby._told.clear()
    return t


def probe(f, what, stream="v"):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", stream, "-show_entries", what, "-of", "csv=p=0", str(f)], capture_output=True, text=True)
    return r.stdout.strip()


def test_nothing_changes_for_a_channel_without_one():
    assert not standby.wanted(7) and standby.ready(7) is None
    assert standby.make(7, lambda s: []) is None and not standby.HOME.exists()


def test_a_card_with_the_kind_is_enough_and_is_really_made(monkeypatch):
    monkeypatch.setattr(standby, "_LENGTH", 20)
    card(["standby"])
    assert standby.wanted(7)
    f = standby.make(7, lambda s: [])
    assert f and standby.is_one(f) and standby.ready(7) == f.resolve() and standby.is_made(7)
    assert probe(f, "stream=codec_name,width,height") == "h264,1280,720" and probe(f, "stream=codec_name", "a") == "flac"
    assert float(probe(f, "format=duration")) >= 20
    got = standby.about(f.resolve())
    assert abs(got["round"] - 4) < 0.2 and standby.counts(f.resolve())
    assert standby.make(7, lambda s: []) is None, "once is enough"
    assert not list(standby.folder(7).glob(".making*"))
    # A changed card is made again, and the old one is shown until it is.
    items = producer._load_registry()
    items[0]["elements"][0] = {**WORDS, "text": "BACK SOON"}
    producer._save_registry(items)
    assert not standby.is_made(7) and standby.ready(7) == f.resolve()
    g = standby.make(7, lambda s: [])
    assert g != f and standby.ready(7) == g.resolve() and f.exists(), "it may be on the screen"


def test_the_announcer_is_heard_over_it(monkeypatch, tmp_path):
    say = tmp_path / "say.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=f=500:d=1.5", "-ac", "1", "-ar", "24000", str(say)], check=True)
    monkeypatch.setattr(standby, "_say", lambda t: str(say))
    monkeypatch.setattr(standby, "_LENGTH", 1)
    monkeypatch.setattr(standby, "clean_announce", lambda raw: {"lines": ["Please stand by.", "Sorry."], "every": 0.2})
    t = card()
    saved_sequences.save_sequence("s", [{"type": "producer", "asset_id": t["id"], "seconds": 5}], use_at=["standby"])
    f = standby.make(7, lambda s: [])
    assert f

    def loud(at):
        r = subprocess.run(["ffmpeg", "-ss", str(at), "-t", "0.8", "-i", str(f), "-af", "volumedetect", "-f", "null", "-"], capture_output=True, text=True)
        return float(r.stderr.split("max_volume:")[1].split("dB")[0])
    assert loud(3.3) > -30 and loud(15.3) > -30 and loud(8) < -60


def test_who_speaks_when():
    rows = [{"from": 0.0, "to": 20.0}, {"from": 20.0, "to": 30.0, "say": "Card"}]
    whole, said = standby.spoken_at(30.0, rows, {"lines": ["One", "Two"], "every": 1})
    assert whole == 120.0
    assert [t for t, x in said if x == "Card"] == [21.0, 51.0, 81.0, 111.0]
    assert [(round(t), x) for t, x in said if x != "Card"] == [(3, "One"), (63, "Two")]
    _, said = standby.spoken_at(30.0, [{"from": 0.0, "to": 10.0, "say": "Card"}, {"from": 10.0, "to": 30.0}], {"lines": ["One"], "every": 1})
    assert (11.0, "One") in said, "after the card's own words, not over them"
    assert standby.spoken_at(30.0, [{"from": 0, "to": 30}], {}) == (30.0, [])


def test_what_can_be_in_one(station):
    with pytest.raises(ValueError, match="advert break"):
        saved_sequences.save_sequence("s", [{"type": "advert_break"}], use_at=["standby"])
    saved_sequences.save_sequence("s", [{"type": "advert_break"}], use_at=["break"])
    s = saved_sequences.save_sequence("s", [{"type": "ident"}], use_at=["standby"], announce={"lines": " Hello \n\nthere ", "every": "99"})
    assert s["announce"] == {"lines": ["Hello", "there"], "every": 30}
    assert "announce" not in saved_sequences.update_sequence(s["id"], "s", [{"type": "ident"}], use_at=["break"], announce=s["announce"])


def test_a_step_that_fails_is_left_out(monkeypatch):
    monkeypatch.setattr(standby, "_LENGTH", 1)
    t = card()
    saved_sequences.save_sequence("s", [{"type": "ident"}, {"type": "producer", "asset_id": t["id"]}], use_at=["standby"])

    def build(step):
        raise OSError("the library is away")
    assert len(standby.about(standby.make(7, build).resolve())["rows"]) == 1


def test_one_to_start_from(monkeypatch):
    s = standby.starter(7)
    assert s["use_at"] == ["standby"] and s["announce"]["lines"] == standby.LINES
    t = producer._load_registry()[0]
    assert s["steps"][0]["asset_id"] == t["id"] and any(e["type"] == "countdown" for e in t["elements"])
    assert all((Path(producer.__file__).parent / e["font_file"]).exists() for e in t["elements"] if e.get("font_file"))


# ---- what moves ----
def test_the_countdown_in_words():
    at = datetime(2027, 1, 2, 19, 30)
    w = producer.countdown_words
    assert w({}, 272, at) == "4:32" and w({}, 3905, at) == "1:05:05"
    assert w({"text": "News at {at}, in {count}"}, 9, at) == "News at 7.30, in 0:09"
    assert w({}, None, None) == w({}, 0, at) == "SHORTLY" and w({"waiting": ""}, None, None) == ""


def live(tmp_path, elements, pos=1.0):
    home = standby.HOME / "seven"
    home.mkdir(parents=True)
    f = home / ("a" * 20 + ".mkv")
    f.write_bytes(b"")
    f.with_suffix(".json").write_text(json.dumps({"round": 10.0, "rows": [{"from": 0, "to": 6, "live": elements}, {"from": 6, "to": 10, "live": []}]}))
    m = mock.Mock()
    m.last_file = str(f)
    on = {"path": str(f), "time-pos": pos, "osd-width": 1920, "osd-height": 1080}
    m.get.side_effect = on.get
    now = datetime(2027, 1, 2, 19, 25, 28)
    return standby.Live(m, lambda p, b: p, lambda n: datetime(2027, 1, 2, 19, 30)), m, on, now


def test_it_counts_down_and_goes_when_its_card_does(tmp_path):
    it, m, on, now = live(tmp_path, [COUNT])
    assert it.tick(now)
    put = m.command.call_args.args
    assert put[:2] == ("overlay-add", it.FIRST) and 0.25 * 1920 < put[2] < 0.5 * 1920 and 0.68 * 1080 < put[3] < 0.86 * 1080
    it.tick(now)
    assert m.command.call_count == 1, "drawn only when it says something else"
    it.tick(now + timedelta(seconds=1))
    assert m.command.call_count == 2
    on["time-pos"] = 17.0               # the second time round, the card after
    it.tick(now)
    assert m.command.call_args.args == ("overlay-remove", it.FIRST)
    on["time-pos"] = 21.0
    it.tick(now)
    m.last_file = "/film.mkv"
    it.tick(now)
    assert m.command.call_args.args == ("overlay-remove", it.FIRST) and not it.tick(now)


def test_a_clock_is_drawn_for_the_moment(tmp_path):
    it, m, on, now = live(tmp_path, [{"type": "clock", "color": "#ffffff", "x_frac": 0.4, "y_frac": 0.1, "w_frac": 0.2, "h_frac": 0.3}])
    it.tick(now)
    it.tick(now + timedelta(seconds=5))
    assert m.command.call_count == 1
    it.tick(now + timedelta(seconds=40))
    assert m.command.call_count == 2


# ---- when ----
def player():
    p = object.__new__(dp.DirectPlayout)
    p._channel_number, p._feed, p._stop, p.mpv = 7, None, threading.Event(), mock.Mock()
    p._news_playing = lambda: None
    return p


def test_a_wait_is_a_breakdown_after_ten_seconds(monkeypatch):
    monkeypatch.setattr(standby, "ready", lambda n: Path("/s.mkv"))
    p = player()
    assert [p._standby_for_a_wait("break", float(t)) for t in range(0, 10)] == [None] * 10
    assert p._standby_for_a_wait("break", 10.0) == "/s.mkv"
    assert p._standby_for_a_wait("break", 30.0) is None, "another wait"
    assert [p._standby_for_a_wait("closedown", 30.0 + t) for t in range(20)] == [None] * 20


def test_when_it_will_be_back(monkeypatch):
    from newsroom import desk, studio
    p, now = player(), datetime(2027, 1, 2, 19, 25, 28)
    monkeypatch.setattr(desk, "on", lambda n: False)
    p._running_order = lambda: [{"time": "19:00", "type": "programs"}, {"time": "19:30", "type": "adverts"}, {"time": "20:00", "type": "films"}]
    assert p._standby_due(now) == datetime(2027, 1, 2, 20, 0)
    p._feed = {"up": False}
    assert p._standby_due(now) is None
    p._feed = None
    monkeypatch.setattr(desk, "on", lambda n: True)
    monkeypatch.setattr(studio, "due", lambda n, now, held: now + timedelta(minutes=5))
    assert p._standby_due(now) == now + timedelta(minutes=5)


def test_the_news_shows_it_in_place_of_its_cards(monkeypatch):
    from newsroom import studio, strip
    f = Path("/x/standby/seven") / ("b" * 20 + ".mkv")
    monkeypatch.setattr(standby, "ready", lambda n: f)
    assert studio.cards(9) == f and studio.is_cards(9, str(f)) and not studio.is_cards(9, "/x/film.mkv")
    s = strip.Strip(mock.Mock(last_file=str(f)), None, lambda: (None, 9))
    monkeypatch.setattr(standby, "counts", lambda p: False)
    assert s.wanted() == {"number": 9, "what": "cards"}
    monkeypatch.setattr(standby, "counts", lambda p: True)
    assert s.wanted() is None, "it has a countdown of its own"


def test_by_hand(monkeypatch):
    p = player()
    p.hold = lambda files, label=None: {"held": files}
    monkeypatch.setattr(standby, "ready", lambda n: None)
    monkeypatch.setattr(standby, "wanted", lambda n: False)
    assert "no standby" in p.show_standby()["error"]
    monkeypatch.setattr(standby, "wanted", lambda n: True)
    assert "still being made" in p.show_standby()["error"]
    monkeypatch.setattr(standby, "ready", lambda n: Path("/s.mkv"))
    assert p.show_standby() == {"held": ["/s.mkv"]}


def test_every_channel_has_its_own_made_and_a_failure_waits(monkeypatch):
    p, made = player(), []
    monkeypatch.setattr("channels.list_channels", lambda: [{"number": n} for n in (3, 7, 9)])
    monkeypatch.setattr("picture_guard.wait", lambda *a, **k: None)
    monkeypatch.setattr(standby, "wanted", lambda n: n != 3)
    monkeypatch.setattr(standby, "is_made", lambda n: False)
    p._scanner = None

    def make(n, build, scanner):
        made.append(n)
        return Path("/x") if n == 7 else None
    monkeypatch.setattr(standby, "make", make)
    p._make_standbys()
    p._make_standbys()
    assert made == [7, 9, 7], "the one that is on first; the one that failed not again for a while"
