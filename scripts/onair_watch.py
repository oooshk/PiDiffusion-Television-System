#!/usr/bin/env python3
"""Independent on-air witness: asks the PLAYER (mpv) what it is actually
showing, rather than trusting the station's own as-run log.

Polls mpv once a second over its IPC socket (a second client beside the
station's own) and writes one JSON line per clip to logs/onair_watch.jsonl:

  start/end wall-clock, file, how far it really got (time-pos) against its
  length, video frames dropped while it played, the Pi's load average, and
  why it ended (the next file replaced it, or it reached its end).

For anything that looks like an ident (the name, or a voiced clip whose
.vo.json says it is spoken over one) it also saves the frame on screen two
seconds in, to logs/onair_shots/, so there is a picture of what aired.

Read-only: it never sends the player anything but property reads and
screenshot requests. Run:  nohup venv/bin/python3 scripts/onair_watch.py &
"""

import json
import os
import socket
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOCK = "/tmp/tvstation-mpv.sock"
OUT = ROOT / "logs" / "onair_watch.jsonl"
SHOTS = ROOT / "logs" / "onair_shots"
KEEP_SHOTS = 300


class Mpv:
    def __init__(self, path):
        self.path = path
        self.s = None
        self.buf = b""
        self.rid = 0
        self.events = []

    def connect(self):
        self.close()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(2)
        s.connect(self.path)
        self.s = s

    def close(self):
        if self.s:
            try:
                self.s.close()
            except OSError:
                pass
        self.s, self.buf = None, b""

    def cmd(self, *args):
        self.rid += 1
        rid = self.rid
        self.s.sendall(json.dumps({"command": list(args), "request_id": rid}).encode() + b"\n")
        deadline = time.time() + 2
        while time.time() < deadline:
            while b"\n" in self.buf:
                line, self.buf = self.buf.split(b"\n", 1)
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if "event" in msg:
                    self.events.append(msg)
                    continue
                if msg.get("request_id") == rid:
                    return msg.get("data") if msg.get("error") == "success" else None
            chunk = self.s.recv(65536)
            if not chunk:
                raise ConnectionError("mpv closed the socket")
            self.buf += chunk
        raise TimeoutError("no reply")

    def get(self, prop):
        return self.cmd("get_property", prop)

    def pump(self, secs):
        """Collect events for up to `secs`."""
        self.s.settimeout(secs)
        try:
            chunk = self.s.recv(65536)
            if not chunk:
                raise ConnectionError("mpv closed the socket")
            self.buf += chunk
        except socket.timeout:
            pass
        finally:
            self.s.settimeout(2)
        while b"\n" in self.buf:
            line, self.buf = self.buf.split(b"\n", 1)
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if "event" in msg:
                self.events.append(msg)


def ident_like(path):
    name = os.path.basename(path or "").lower()
    if "ident" in name:
        return True
    if name.startswith("vo_"):
        try:
            d = json.loads(Path(path).with_suffix(".vo.json").read_text())
            return "ident" in (d.get("over") or d.get("over_path") or "").lower()
        except (OSError, ValueError):
            return False
    return False


def describe(path):
    """What a cache file is: voiced clips say what they are spoken over."""
    name = os.path.basename(path or "")
    if name.startswith("vo_"):
        try:
            d = json.loads(Path(path).with_suffix(".vo.json").read_text())
            return f"VO over {d.get('over')}: {d.get('text')!r}"
        except (OSError, ValueError):
            pass
    return name


def prune_shots():
    shots = sorted(SHOTS.glob("*.jpg"))
    for p in shots[:-KEEP_SHOTS]:
        try:
            p.unlink()
        except OSError:
            pass


def main():
    SHOTS.mkdir(parents=True, exist_ok=True)
    mpv = Mpv(SOCK)
    cur = None
    out = open(OUT, "a", buffering=1)

    def finish(reason):
        nonlocal cur
        if not cur:
            return
        cur["end"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-4]
        cur["wall_secs"] = round(time.time() - cur.pop("_t0"), 1)
        cur["ended"] = reason
        cur.pop("_shot_due", None)
        out.write(json.dumps(cur, ensure_ascii=False) + "\n")
        cur = None

    def begin(path):
        nonlocal cur
        cur = {"start": datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-4],
               "path": path, "what": describe(path), "length": None, "reached": 0.0,
               "dropped": 0, "delayed": 0, "load": round(os.getloadavg()[0], 2),
               "ident": ident_like(path), "_t0": time.time(),
               "_shot_due": time.time() + 2.0}

    last_poll = 0.0
    while True:
        try:
            if mpv.s is None:
                mpv.connect()
                mpv.cmd("enable_event", "all")
            mpv.pump(0.2)
            # The player's own notices: every file it starts and why each ended,
            # however short — a clip swapped out within a second still shows.
            for ev in mpv.events:
                name = ev.get("event")
                if name == "end-file":
                    finish((ev.get("reason") or "end-file")
                           + (f" ({ev.get('file_error')})" if ev.get("file_error") else ""))
                elif name == "file-loaded":
                    path = mpv.get("path")
                    if cur and cur["path"] != path:
                        finish("replaced (no end-file seen)")
                    if not cur:
                        begin(path)
            mpv.events.clear()
            if time.time() - last_poll >= 1.0:
                last_poll = time.time()
                path = mpv.get("path")
                if path and cur is None:
                    begin(path)          # joined mid-clip
                if cur:
                    pos = mpv.get("time-pos")
                    if pos is not None:
                        cur["reached"] = round(max(cur["reached"], pos), 2)
                    if cur["length"] is None:
                        cur["length"] = mpv.get("duration")
                    # Both counters are per file in mpv.
                    cur["dropped"] = max(cur["dropped"], mpv.get("frame-drop-count") or 0)
                    cur["delayed"] = max(cur["delayed"], mpv.get("vo-delayed-frame-count") or 0)
                    cur["load"] = max(cur["load"], round(os.getloadavg()[0], 2))
            due = cur.get("_shot_due") if cur else None
            if due and time.time() >= due:
                cur["_shot_due"] = None
                if cur["ident"]:
                    shot = SHOTS / f"{datetime.now():%Y%m%d-%H%M%S}-{os.path.basename(cur['path'])[:40]}.jpg"
                    mpv.cmd("screenshot-to-file", str(shot), "subtitles")
                    cur["shot"] = shot.name if shot.exists() else "FAILED"
                    prune_shots()
        except (OSError, ConnectionError, TimeoutError, ValueError) as e:
            finish(f"lost player ({type(e).__name__})")
            mpv.close()
            time.sleep(3)
            continue

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
