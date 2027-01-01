"""The web UI's switch for the network stream.

The stream itself runs in its own service (stream_engine.py, tvstream.service),
deliberately outside this process, so nothing here starts or stops ffmpeg. This
only writes "enabled" into config/stream_config.json, which the engine polls,
and reads back the status file the engine writes every two seconds.

That split means the switch works the same whether or not the engine is running
at the moment you press it: the setting is saved, and the engine follows it as
soon as it is up. And nothing on the request path can block on the encoder.

Routes:
  GET  /api/stream                   status for the sidebar
  POST /api/stream {"enabled": bool} switch it on or off
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict

from flask import Blueprint, jsonify, request

logger = logging.getLogger(__name__)

stream_bp = Blueprint("stream", __name__)

_BASE = Path(__file__).resolve().parent
_CONFIG = _BASE / "config" / "stream_config.json"
_EXAMPLE = _BASE / "config" / "stream_config.example.json"
_DEFAULT_OUT = "/dev/shm/tvstream"
_lock = threading.Lock()

# The engine rewrites its status every 2s; older than this and it is not running.
_ENGINE_STALE_SECS = 10


def _read_config() -> Dict[str, Any]:
    for p in (_CONFIG, _EXAMPLE):
        try:
            return json.loads(p.read_text())
        except FileNotFoundError:
            continue
        except Exception:  # noqa: BLE001
            logger.exception("Could not read %s", p)
            return {}
    return {}


def _write_enabled(enabled: bool) -> None:
    with _lock:
        cfg = _read_config()
        cfg["enabled"] = bool(enabled)
        _CONFIG.parent.mkdir(parents=True, exist_ok=True)
        tmp = _CONFIG.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, indent=2) + "\n")
        os.replace(tmp, _CONFIG)  # the engine never sees a half-written file


def _status() -> Dict[str, Any]:
    cfg = _read_config()
    enabled = bool(cfg.get("enabled"))
    out_dir = Path(str(cfg.get("out_dir") or _DEFAULT_OUT))
    try:
        port = int(cfg.get("port") or 8060)
    except (TypeError, ValueError):
        port = 8060
    key = str(cfg.get("access_key") or "").strip()

    engine: Dict[str, Any] = {}
    try:
        engine = json.loads((out_dir / "status.json").read_text())
    except FileNotFoundError:
        pass
    except Exception:  # noqa: BLE001 — caught mid-replace; next poll is fine
        pass
    alive = bool(engine) and time.time() - float(engine.get("updated") or 0) < _ENGINE_STALE_SECS

    if not alive:
        state = "no_service"
    elif enabled and engine.get("state") == "off":
        state = "starting"  # switched on, engine not yet caught up (<1s)
    elif not enabled and engine.get("state") not in (None, "off"):
        state = "stopping"
    else:
        state = engine.get("state") or "off"

    return {
        "enabled": enabled,
        "service": alive,
        "state": state,
        "error": engine.get("error") or "",
        "capture": cfg.get("capture") or "test",
        "audio": engine.get("audio") or "",
        "encoder": engine.get("encoder") or "",
        "fps": engine.get("fps") or "",
        "fps_target": engine.get("fps_target") or cfg.get("fps") or 25,
        "speed": engine.get("speed") or "",
        "viewers": engine.get("viewers") or 0,
        "live_since": engine.get("live_since"),
        "resolution": engine.get("resolution") or "",
        "port": port,
        "path": "/stream.m3u8",
        "remote_path": f"/k/{key}/stream.m3u8" if key else "",
    }


@stream_bp.route("/api/stream", methods=["GET"])
def stream_status():
    return jsonify(_status())


@stream_bp.route("/api/stream", methods=["POST"])
def stream_switch():
    body = request.get_json(silent=True) or {}
    if "enabled" not in body:
        return jsonify({"error": "Send {\"enabled\": true|false}"}), 400
    try:
        _write_enabled(bool(body["enabled"]))
    except OSError as e:
        logger.exception("Could not save the stream switch")
        return jsonify({"error": f"Could not save the setting: {e}"}), 500
    logger.info("Network stream switched %s from the web UI",
                "ON" if body["enabled"] else "OFF")
    return jsonify(_status())
