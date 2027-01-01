"""Station > Output > Lower the picture: for a viewer that loses the top edge."""

import json
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import direct_playout as dp  # noqa: E402
import hdmi_output  # noqa: E402


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    p = tmp_path / "hdmi_config.json"
    p.write_text(json.dumps({"vo": "gpu", "extra_args": "--drm-mode=1920x1080@50"}))
    monkeypatch.setattr(hdmi_output, "_CONFIG_PATH", p)
    monkeypatch.setattr(dp, "_HDMI_CFG", p)
    return p


def flags():
    mpv = dp.MpvIPC.__new__(dp.MpvIPC)
    mpv.socket_path = "/tmp/none.sock"
    return [a for a in mpv._mpv_args() if a.startswith("--video-margin")]


def test_off_changes_nothing(cfg):
    assert hdmi_output.picture_lower() == 0.0
    assert flags() == []


def test_kept_through_a_restart_and_a_display_save(cfg):
    assert hdmi_output.save_picture_lower(2) == 2.0
    assert flags() == ["--video-margin-ratio-top=0.020"]
    hdmi_output._save_cfg({"vo": "gpu", "audio_delay": 0.1})
    assert flags() == ["--video-margin-ratio-top=0.020"]
    assert json.loads(cfg.read_text())["extra_args"] == "--drm-mode=1920x1080@50"
    hdmi_output.save_picture_lower(0)
    assert flags() == []


@pytest.mark.parametrize("bad,kept", [(-3, 0.0), (80, 5.0), ("x", 0.0), (None, 0.0), (float("nan"), 0.0)])
def test_a_hand_edited_file_cannot_push_it_off_the_screen(cfg, bad, kept):
    assert hdmi_output.picture_lower({"picture_lower": bad}) == kept


def player(answer):
    p = dp.DirectPlayout.__new__(dp.DirectPlayout)
    p.mpv = mock.Mock()
    p.mpv.command.return_value = answer
    p.logo_changed = mock.Mock()
    return p


def test_moves_live_and_takes_the_logo_along():
    p = player({"error": "success"})
    assert p.set_picture_lower(2.5) is True
    p.mpv.command.assert_called_once_with("set_property", "video-margin-ratio-top", 0.025)
    p.logo_changed.assert_called_once()


@pytest.mark.parametrize("answer", [None, {"error": "property unavailable"}])
def test_a_player_that_will_not_is_said_so(answer):
    p = player(answer)
    assert p.set_picture_lower(2) is False
    p.logo_changed.assert_not_called()


def client(monkeypatch, p):
    app = pytest.importorskip("app")
    monkeypatch.setattr(app, "direct_player", p)
    monkeypatch.setattr(app, "_logged_in", lambda: True)
    return app.app.test_client()


def test_the_page_can_set_and_read_it(cfg, monkeypatch):
    p = mock.Mock()
    p.is_running.return_value = True
    p.set_picture_lower.return_value = True
    c = client(monkeypatch, p)
    assert c.get("/api/display/picture-lower").get_json() == {"percent": 0.0, "most": 5.0}
    r = c.post("/api/display/picture-lower", json={"percent": 2})
    assert r.status_code == 200 and r.get_json() == {"percent": 2.0, "most": 5.0, "moved": True}
    p.set_picture_lower.assert_called_once_with(2.0)
    p.restart_player.assert_not_called()
    assert c.get("/api/display/picture-lower").get_json()["percent"] == 2.0


@pytest.mark.parametrize("bad", [-1, 6, "2", None, True])
def test_the_page_cannot_set_nonsense(cfg, monkeypatch, bad):
    p = mock.Mock()
    c = client(monkeypatch, p)
    assert c.post("/api/display/picture-lower", json={"percent": bad}).status_code == 400
    p.set_picture_lower.assert_not_called()
    assert hdmi_output.picture_lower() == 0.0
