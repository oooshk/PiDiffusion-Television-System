"""Remote viewer: watch a live feed in the browser with the remote beside it.

The feed is whatever address is set on the page (/viewer, Settings): a
Slingbox served by slinger, a TV tuner, an IP camera, an encoder, another
station's stream. Anything ffmpeg can open over the network will do.

Browsers play few stream formats, so ffmpeg re-wraps the feed as fragmented
MP4, which a plain <video> element plays as it arrives. H.264 video is passed
through untouched, which costs the Pi almost nothing; other video has to be
converted, which is a setting because it is real work. Audio is always
re-encoded, which is cheap.

All viewers share ONE connection to the feed and one ffmpeg (class _Feed):
many sources allow only one, and slinger drops viewers when several connect. A
viewer who joins is given the MP4 header, then everything since the last
keyframe, so the picture starts straight away. The feed closes a few seconds
after the last viewer leaves.

If a slinger address is set too, the page gains a tab with the Slingbox's
infrared remote. Button names and codes are read from slinger's own remote
page, so a change to its remote definitions shows up on its own.

Settings live in config/remote_viewer.json (see the .example.json).

Routes:
  GET  /viewer                the page
  GET  /api/viewer/settings   the settings, any password in an address hidden
  POST /api/viewer/settings   change them
  GET  /api/viewer/status     what went wrong last, and the Slingbox buttons
  GET  /api/viewer/live.mp4   the picture
  POST /api/viewer/key        {"key": "Up"}  or  {"digits": "101"}
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import select
import struct
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Dict, Optional

import requests
from flask import Blueprint, Response, jsonify, render_template, request

logger = logging.getLogger(__name__)

viewer_bp = Blueprint("viewer", __name__)

_BASE = Path(__file__).resolve().parent
_CONFIG = _BASE / "config" / "remote_viewer.json"
_DEFAULTS = {
    "name": "",            # shown on the page
    "feed_url": "",        # what to watch
    "shape": "auto",       # or 4:3 / 16:9, for a feed that reports it wrongly
    "convert": False,      # re-encode the video, for a feed that is not H.264
    "slinger_url": "",     # slinger's address, for the Slingbox remote
    "max_viewers": 8,
}
_SHAPES = ("auto", "4:3", "16:9")

# Network addresses only: the feed must not be able to name a file on this box,
# either directly or from inside a playlist.
_FEED_RE = re.compile(r"(?:https?|rtsps?|rtmps?|srt|udp|rtp)://\S+", re.I)
_PROTOCOLS = "http,https,httpproxy,tcp,tls,crypto,hls,udp,rtp,rtsp,rtsps,rtmp,rtmps,srt"
_LOGIN_RE = re.compile(r"(?<=://)[^/@\s]+(?=@)")

_keys: Dict[str, str] = {}
_keys_at = 0.0
_KEYS_TTL = 60
_lock = threading.Lock()
_viewers: Dict[int, "_Feed"] = {}
_feed: Optional["_Feed"] = None
_next_viewer = 0
_last_error = ""

# <button type="submit" name="Up" value="38">Up</button> on slinger's remote
# page (older versions used <input type="submit" ...>; both are read).
_INPUT_RE = re.compile(r"<(?:input|button)\b[^>]*>", re.I)
_ATTR_RE = re.compile(r'(\w+)\s*=\s*"([^"]*)"')


def _cfg() -> dict:
    cfg = dict(_DEFAULTS)
    try:
        cfg.update(json.loads(_CONFIG.read_text()))
    except FileNotFoundError:
        pass
    except Exception:  # noqa: BLE001
        logger.exception("Could not read %s", _CONFIG)
    return cfg


def _hide_login(text: str) -> str:
    """The text with any user:password@ in an address blanked out."""
    return _LOGIN_RE.sub("****", text)


def _check(body: dict, current: dict) -> dict:
    """The current settings updated from a request. Raises ValueError."""
    new = dict(current)
    if "name" in body:
        new["name"] = str(body["name"] or "").strip()[:40]
    for key, what in (("feed_url", "The feed address"), ("slinger_url", "The Slingbox server address")):
        if key not in body:
            continue
        url = str(body[key] or "").strip()
        if url == _hide_login(current[key]):
            continue                        # untouched: keep the hidden login
        if url and not _FEED_RE.fullmatch(url):
            raise ValueError(what + " must be a network address, such as http://… or rtsp://…")
        if key == "slinger_url":
            if url and not url.lower().startswith("http"):
                raise ValueError(what + " must start with http://")
            url = url.rstrip("/")
        new[key] = url
    if "shape" in body:
        if body["shape"] not in _SHAPES:
            raise ValueError("Shape must be one of: " + ", ".join(_SHAPES))
        new["shape"] = body["shape"]
    if "convert" in body:
        new["convert"] = bool(body["convert"])
    return new


def _save(cfg: dict) -> None:
    _CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = _CONFIG.with_suffix(".json.tmp")
    # Private: an address can hold a password.
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(cfg, f, indent=2)
    tmp.replace(_CONFIG)


def _load_keys(force: bool = False) -> Dict[str, str]:
    """Button name -> code, read from slinger's remote page (cached a minute)."""
    global _keys, _keys_at
    with _lock:
        if not force and _keys and time.time() - _keys_at < _KEYS_TTL:
            return _keys
    r = requests.get(_cfg()["slinger_url"] + "/Remote", timeout=4)
    r.raise_for_status()
    keys: Dict[str, str] = {}
    for tag in _INPUT_RE.findall(r.text):
        attrs = {k.lower(): html.unescape(v) for k, v in _ATTR_RE.findall(tag)}
        name = attrs.get("name")
        if name and name != "Digits" and attrs.get("type", "submit").lower() == "submit":
            keys[name] = attrs.get("value", "")
    with _lock:
        _keys, _keys_at = keys, time.time()
    return keys


def _post_remote(data: dict) -> Optional[str]:
    try:
        r = requests.post(_cfg()["slinger_url"] + "/Remote", data=data, timeout=5)
        if r.status_code != 200:
            return f"slinger answered HTTP {r.status_code}"
    except requests.RequestException as e:
        return f"slinger not reachable ({e.__class__.__name__})"
    return None


@viewer_bp.route("/viewer")
def viewer_page():
    return render_template("remote_viewer.html")


def _public(cfg: dict) -> dict:
    out = {k: cfg[k] for k in ("name", "shape", "convert")}
    out["feed_url"] = _hide_login(cfg["feed_url"])
    out["slinger_url"] = _hide_login(cfg["slinger_url"])
    return out


@viewer_bp.route("/api/viewer/settings", methods=["GET", "POST"])
def viewer_settings():
    global _keys, _last_error
    if request.method == "GET":
        return jsonify(_public(_cfg()))
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({"error": "Expected settings as JSON"}), 400
    with _lock:
        try:
            cfg = _check(body, _cfg())
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        try:
            _save(cfg)
        except OSError:
            logger.exception("Could not save %s", _CONFIG)
            return jsonify({"error": "Could not save the settings"}), 500
        _keys, _last_error = {}, ""
        if _feed is not None and not _feed.closed:
            _feed.stop("settings changed")
    return jsonify(_public(cfg))


@viewer_bp.route("/api/viewer/status")
def viewer_status():
    out = {"viewers": len(_viewers), "error": _last_error, "keys": {}, "remote_error": ""}
    if _cfg()["slinger_url"]:
        try:
            out["keys"] = _load_keys()
        except Exception as e:  # noqa: BLE001
            out["remote_error"] = f"Slingbox server not reachable ({e.__class__.__name__})"
    return jsonify(out)


@viewer_bp.route("/api/viewer/key", methods=["POST"])
def viewer_key():
    if not _cfg()["slinger_url"]:
        return jsonify({"error": "No Slingbox server is set"}), 400
    body = request.get_json(silent=True) or {}
    digits = str(body.get("digits") or "").strip()
    if digits:
        if not re.fullmatch(r"\d{1,4}(\.\d{1,2})?", digits):
            return jsonify({"error": "Channel must be digits"}), 400
        err = _post_remote({"Digits": digits})
    else:
        name = str(body.get("key") or "")
        try:
            keys = _load_keys()
            if name not in keys:
                keys = _load_keys(force=True)
        except Exception:  # noqa: BLE001
            return jsonify({"error": "slinger not reachable"}), 502
        if name not in keys:
            return jsonify({"error": f"No button called {name!r}"}), 400
        err = _post_remote({name: keys[name]})
    if err:
        return jsonify({"error": err}), 502
    return jsonify({"ok": True})


def _boxes(b, start: int, end: int):
    """(type, start, end) of each MP4 box in b[start:end]."""
    while start + 8 <= end:
        size, kind = struct.unpack_from(">I4s", b, start)
        if size < 8 or start + size > end:
            return
        yield kind, start, start + size
        start += size


def _child(b, start: int, end: int, *path):
    for want in path:
        for kind, s, e in _boxes(b, start, end):
            if kind == want:
                start, end = s + 8, e
                break
        else:
            return None
    return start, end


class _Fragment:
    """One moof+mdat, with what is needed to start or re-time a viewer on it."""

    def __init__(self, moof: bytes, mdat: bytes, tracks: dict):
        self.moof, self.mdat = moof, mdat
        self.times = []          # (offset of the 64-bit decode time, value, timescale)
        self.key = False         # begins with a video keyframe
        for kind, s, e in _boxes(moof, 8, len(moof)):
            if kind != b"traf":
                continue
            scale, video, default = 1, False, 0
            for k, o, _ in _boxes(moof, s + 8, e):
                flags = struct.unpack_from(">I", moof, o + 8)[0] & 0xFFFFFF
                if k == b"tfhd":
                    scale, video = tracks.get(struct.unpack_from(">I", moof, o + 12)[0], (1, False))
                    if flags & 0x20:
                        at = o + 16 + sum(n for bit, n in ((1, 8), (2, 4), (8, 4), (16, 4)) if flags & bit)
                        default = struct.unpack_from(">I", moof, at)[0]
                elif k == b"tfdt" and moof[o + 8] == 1:
                    self.times.append((o + 12, struct.unpack_from(">Q", moof, o + 12)[0], scale))
                elif k == b"trun" and video:
                    at, sample = o + 16 + (4 if flags & 1 else 0), default
                    if flags & 4:
                        sample = struct.unpack_from(">I", moof, at)[0]
                    elif flags & 0x400:
                        at += (4 if flags & 0x100 else 0) + (4 if flags & 0x200 else 0)
                        sample = struct.unpack_from(">I", moof, at)[0]
                    self.key = not sample & 0x10000

    def start(self) -> float:
        return min((t / scale for _, t, scale in self.times), default=0.0)

    def shifted(self, base: float) -> bytes:
        """This fragment with its clock moved so that `base` becomes zero."""
        moof = bytearray(self.moof)
        for at, t, scale in self.times:
            struct.pack_into(">Q", moof, at, max(0, t - round(base * scale)))
        return bytes(moof) + self.mdat


class _Feed:
    """The one connection to the feed, shared by every viewer."""

    KEEP = 60          # fragments of about half a second
    SILENCE = 20       # seconds without picture before giving up
    LINGER = 8         # seconds to stay connected with nobody watching

    def __init__(self, cfg: dict):
        self.cond = threading.Condition()
        self.init = b""
        self.frags: deque = deque(maxlen=self.KEEP)   # (number, _Fragment)
        self.count = 0
        self.last_key = -1
        self.closed = False
        self.tracks: dict = {}
        self.codec = b""
        self.stopping = ""
        self.complaint = ""         # ffmpeg's last error line
        url = cfg["feed_url"]
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
               "-protocol_whitelist", _PROTOCOLS,
               "-probesize", "1000000", "-analyzeduration", "1500000"]
        if url.lower().startswith("rtsp"):
            cmd += ["-rtsp_transport", "tcp"]
        cmd += ["-i", url, "-map", "0:v:0", "-map", "0:a:0?"]
        if cfg["convert"]:
            cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                    "-crf", "24", "-maxrate", "2500k", "-bufsize", "2500k",
                    "-vf", "scale=-2:'min(576,ih)'", "-pix_fmt", "yuv420p",
                    "-force_key_frames", "expr:gte(t,n_forced*2)"]
        else:
            # Some feeds (slinger's) give video a DTS but no PTS. They have no
            # frame reordering, so the two are equal. Never use arrival time
            # here: packets come in bursts, and that plays back as stutter.
            cmd += ["-c:v", "copy", "-bsf:v", "setts=pts=if(eq(PTS\\,NOPTS)\\,DTS\\,PTS)"]
        if cfg["shape"] != "auto":
            cmd += ["-aspect", cfg["shape"]]
        cmd += [
            # A live source sends the odd corrupt audio packet, mostly as it
            # starts, and a browser abandons the whole video over one.
            # Re-encoding (cheap, audio only) drops them and fills the gap.
            "-c:a", "aac", "-b:a", "96k", "-ac", "2", "-af", "aresample=async=1000",
            "-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof",
            "-frag_duration", "500000", "-flush_packets", "1", "pipe:1",
        ]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        self.listener = threading.Thread(target=self._listen, name="viewer-feed-errors", daemon=True)
        self.listener.start()
        threading.Thread(target=self._run, name="viewer-feed", daemon=True).start()

    def stop(self, why: str) -> None:
        """End this feed. Call with _lock held, so nobody can join it now."""
        self.stopping = why
        self.closed = True
        self.proc.kill()

    def _listen(self) -> None:
        """Drain ffmpeg's errors, keeping the last so the page can show it."""
        for line in self.proc.stderr:
            text = _hide_login(line.decode("utf-8", "replace").strip())
            if text:
                self.complaint = text[-200:]
        self.proc.stderr.close()

    def _run(self) -> None:
        global _last_error
        logger.info("Remote viewer: feed opened")
        why = "it could not be read"
        try:
            why = self._read()
        except Exception:  # noqa: BLE001
            logger.exception("Remote viewer: feed failed")
        finally:
            self.proc.kill()
            self.proc.wait()
            self.listener.join(timeout=1)
            with _lock:
                self.closed = True
                if self.stopping:
                    why = self.stopping
                elif self.count:
                    _last_error = ""        # it worked, so it is worth retrying
                else:
                    if why == "the feed ended" and self.complaint:
                        why = self.complaint
                    _last_error = why
            with self.cond:
                self.cond.notify_all()
            self.proc.stdout.close()
            logger.info("Remote viewer: feed closed: %s", why)

    def _read(self) -> str:
        buf, moof = bytearray(), b""
        heard = watched = time.monotonic()
        while True:
            now = time.monotonic()
            with _lock:
                if any(f is self for f in _viewers.values()):
                    watched = now
                elif now - watched > self.LINGER:
                    self.closed = True      # under _lock: nobody can join now
                    return "nobody watching"
            if not select.select([self.proc.stdout], [], [], 1)[0]:
                if now - heard > self.SILENCE:
                    return "no picture for %ds" % self.SILENCE
                continue
            data = self.proc.stdout.read(65536)
            if not data:
                return "the feed ended"
            heard = now
            buf += data
            while len(buf) >= 8:
                size, kind = struct.unpack_from(">I4s", buf, 0)
                if size < 8:
                    return "unreadable stream"
                if len(buf) < size:
                    break
                box = bytes(buf[:size])
                del buf[:size]
                if kind == b"moof":
                    moof = box
                elif kind == b"mdat" and moof:
                    self._add(_Fragment(moof, box, self.tracks))
                    moof = b""
                elif kind in (b"ftyp", b"moov"):
                    self.init += box
                    if kind == b"moov":
                        self._read_tracks(box)
                        if self.codec not in (b"avc1", b"avc3"):
                            return ("this feed's video is not H.264, so browsers cannot play it: "
                                    "turn on Convert the picture in Settings")

    def _read_tracks(self, moov: bytes) -> None:
        for kind, s, e in _boxes(moov, 8, len(moov)):
            if kind != b"trak":
                continue
            tkhd = _child(moov, s + 8, e, b"tkhd")
            mdhd = _child(moov, s + 8, e, b"mdia", b"mdhd")
            hdlr = _child(moov, s + 8, e, b"mdia", b"hdlr")
            tid = struct.unpack_from(">I", moov, tkhd[0] + (20 if moov[tkhd[0]] else 12))[0]
            scale = struct.unpack_from(">I", moov, mdhd[0] + (20 if moov[mdhd[0]] else 12))[0]
            video = moov[hdlr[0] + 8:hdlr[0] + 12] == b"vide"
            self.tracks[tid] = (scale, video)
            if video:
                stsd = _child(moov, s + 8, e, b"mdia", b"minf", b"stbl", b"stsd")
                self.codec = moov[stsd[0] + 12:stsd[0] + 16]

    def _add(self, frag: _Fragment) -> None:
        with self.cond:
            self.frags.append((self.count, frag))
            if frag.key:
                self.last_key = self.count
            self.count += 1
            self.cond.notify_all()

    def stream(self):
        """Bytes for one viewer: header, then from the last keyframe onwards."""
        following = base = None
        while True:
            with self.cond:
                self.cond.wait_for(lambda: self.closed or (
                    self.last_key >= 0 if following is None else self.count > following))
                if following is None and self.last_key >= 0:
                    following = self.last_key
                ready = [f for n, f in self.frags if following is not None and n >= following]
                if not ready:
                    return                  # feed closed and nothing left to send
                if self.frags[0][0] > following:
                    return                  # too slow to keep up: let it reconnect
                following = self.count
            if base is None:
                base = ready[0].start()
                yield self.init
            for frag in ready:
                yield frag.shifted(base)


@viewer_bp.route("/api/viewer/live.mp4")
def viewer_live():
    global _next_viewer, _feed
    cfg = _cfg()
    if not cfg["feed_url"]:
        return jsonify({"error": "No feed is set"}), 404
    with _lock:
        if len(_viewers) >= int(cfg["max_viewers"]):
            return jsonify({"error": "Too many viewers open"}), 503
        if _feed is None or _feed.closed:
            try:
                _feed = _Feed(cfg)
            except Exception:  # noqa: BLE001
                logger.exception("Remote viewer: could not start ffmpeg")
                return jsonify({"error": "Could not start ffmpeg"}), 500
        feed = _feed
        _next_viewer += 1
        vid = _next_viewer
        _viewers[vid] = feed
    logger.info("Remote viewer: viewer %d opened from %s", vid, request.remote_addr)

    # A browser that stops reading must not hold the feed open for ever.
    sock = request.environ.get("werkzeug.socket")
    if sock is not None:
        sock.settimeout(30)

    resp = Response(feed.stream(), mimetype="video/mp4", headers={
        "Cache-Control": "no-store", "X-Accel-Buffering": "no",
    })

    @resp.call_on_close
    def _left():
        with _lock:
            _viewers.pop(vid, None)
        logger.info("Remote viewer: viewer %d closed", vid)

    return resp
