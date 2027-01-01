"""Era presets: what one changes on a channel, what it leaves, and taking it back."""
import json
from pathlib import Path

import pytest

import channels
import picture_look
import station_presets as sp
from tag_taxonomy import CATEGORIES

ALL = [p["id"] for p in sp.list_presets()]
NIGHTLY = {"enabled": True, "avoid_repeat_days": 14, "modern_films_from": 2000, "last_run_at": "monday",
           "start_hour": 6, "end_hour": 2, "per_day_hours": {"saturday": {"start": 7, "end": 2}}}


@pytest.fixture
def station(tmp_path, monkeypatch):
    cfg = tmp_path / "config"
    (cfg / "channels" / "two").mkdir(parents=True)
    for name, value in {"_ROOT": tmp_path, "CONFIG_DIR": cfg, "_CHANNEL_CONFIG_DIR": cfg / "channels",
                        "_CHANNELS_PATH": cfg / "channels.json", "_MEDIA_SOURCES_PATH": cfg / "media_sources.json"}.items():
        monkeypatch.setattr(channels, name, value)
    old = {"dayparts.json": {"dayparts": [{"name": "old", "time_range": "06:00-02:00"}]},
           "recurring_slots.json": {"slots": [{"days": ["monday"], "time": "19:00", "series": "Bergerac"}]},
           "advert_rules.json": {"enabled": True, "max_pifs_per_break": 2, "max_advert_seconds_per_hour": 420},
           "auto_generate_config.json": NIGHTLY}
    for name, value in old.items():
        (cfg / name).write_text(json.dumps(value))
    assert str(sp._writable()["dayparts"]).startswith(str(tmp_path))
    return cfg, old


def now(cfg):
    return {p.name: json.loads(p.read_text()) for p in cfg.glob("*.json")}


@pytest.mark.parametrize("preset", ALL)
def test_every_preset_is_sound(preset):
    p = sp.load(preset)
    assert p["id"] == preset and not sp.validate(p)
    films = p["content_mix"].get("film_genre_distribution") or {}
    assert not [t for t in [*sp.required_tags(p), *films] if t not in CATEGORIES]
    for mix in (p["content_mix"].get("genre_distribution"), films):
        assert not mix or sum(mix.values()) == pytest.approx(1, abs=0.02)
    assert picture_look.of_look(p.get("picture") or "off")["look"] == (p.get("picture") or "off")


def test_how_the_station_is_run_is_left_alone(station):
    cfg, _ = station
    assert sp.apply("commercial-1990s")["ok"]
    got = now(cfg)
    auto = got["auto_generate_config.json"]
    assert {k: auto[k] for k in ("enabled", "avoid_repeat_days", "modern_films_from", "last_run_at")} == \
        {k: NIGHTLY[k] for k in ("enabled", "avoid_repeat_days", "modern_films_from", "last_run_at")}
    assert "saturday" not in auto["per_day_hours"] or auto["per_day_hours"]["saturday"] != NIGHTLY["per_day_hours"]["saturday"]
    assert got["advert_rules.json"]["max_pifs_per_break"] == 2


def test_the_regular_programmes_stay_if_asked(station):
    cfg, old = station
    sp.apply("commercial-1990s", keep_regular=True)
    assert now(cfg)["recurring_slots.json"] == old["recurring_slots.json"]
    sp.apply("commercial-1990s")
    assert now(cfg)["recurring_slots.json"] != old["recurring_slots.json"]


@pytest.mark.parametrize("preset", ["baird-1932", "us-1990s", "public-service"])
def test_undo_puts_everything_back(station, preset):
    cfg, old = station
    sp.apply(preset)
    assert sp.last_applied()["preset"] == preset
    auto = json.loads((cfg / "auto_generate_config.json").read_text())
    (cfg / "auto_generate_config.json").write_text(json.dumps({**auto, "last_run_at": "tuesday"}))
    assert sp.undo()["ok"]
    # Except what has happened since.
    assert now(cfg) == {**old, "auto_generate_config.json": {**NIGHTLY, "last_run_at": "tuesday"}}
    assert sp.last_applied() is None and not sp.undo()["ok"]


def test_undo_is_all_or_nothing(station):
    cfg, _ = station
    sp.apply("commercial-1970s")
    after = now(cfg)
    next(cfg.glob("dayparts.json.prepreset-*")).unlink()
    assert not sp.undo()["ok"] and now(cfg) == after and sp.last_applied()


def test_several_in_a_row_are_undone_one_at_a_time(station):
    cfg, old = station
    seen = [now(cfg)]
    for preset in ("commercial-1970s", "baird-1932", "film-channel"):
        sp.apply(preset)
        seen.append({k: v for k, v in now(cfg).items() if k != "preset_undo.json"})
    for before in reversed(seen[:-1]):
        assert sp.undo()["ok"]
        assert {k: v for k, v in now(cfg).items() if k != "preset_undo.json"} == before
    assert now(cfg) == old


def test_only_the_channel_being_edited(station):
    cfg, old = station
    (cfg / "channels.json").write_text(json.dumps({"current": 1, "channels": [
        {"number": 1, "name": "One", "slug": "one"}, {"number": 2, "name": "Two", "slug": "two"}]}))
    with channels.scoped(2):
        assert sp.apply("us-1950s")["ok"] and picture_look.load()["look"] == "mono_525"
        assert sp.last_applied()
    with channels.scoped(1):
        assert picture_look.load()["look"] == "off" and sp.last_applied() is None
    assert {k: v for k, v in now(cfg).items() if k in old} == old
    # And the other way: the first channel's look is not everybody's.
    with channels.scoped(2):
        sp.undo()
    with channels.scoped(1):
        sp.apply("baird-1932")
    with channels.scoped(2):
        assert picture_look.load()["look"] == "off"


def test_a_broad_label_is_not_kept_for_one_slot():
    slots = sp.to_config(sp.load("us-1990s"))["recurring_slots"]["slots"]
    assert slots and all(s.get("shared") or s.get("random") for s in slots)
    assert all(s["source"] == "films" for s in slots if s["tag"] == "film")
