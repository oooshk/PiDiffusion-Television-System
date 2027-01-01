#!/usr/bin/env python3
"""Log every time the HDMI audio stream restarts, and what was on air when it did.

Why: adverts were reported starting with ~2s of silence while the picture ran,
in sync once the sound arrived. Measured 2026-08-03 — mpv is not at fault: it
begins audio within 0.04s of video on every clip, and the ALSA stream keeps a
single unbroken trigger_time across advert->advert, advert->black, black->ident
and ident->programme. What DOES happen is the hardware stream restarting when
audio stops flowing for a while (mpv sitting at EOF on a finished programme,
holding its last frame, with the junction not yet built). The TV drops its HDMI
audio lock during that silence and needs a second or two to re-acquire it, so
the first clip after the gap loses its opening.

This watcher records the restarts so the boundaries can be counted over a full
day instead of inferred from one junction. Read-only: it polls /proc and asks
mpv for `path`. It never sets anything.

    ./scripts/watch_audio_relock.py [hours] [card]
"""
import json
import pathlib
import socket
import sys
import time

SOCK = "/tmp/tvstation-mpv.sock"


def status(card):
    """(state, trigger_time) for the card's playback substream."""
    p = pathlib.Path(f"/proc/asound/card{card}/pcm0p/sub0/status")
    try:
        txt = p.read_text()
    except Exception:  # noqa: BLE001
        return ("CLOSED", None)
    st = trig = None
    for line in txt.splitlines():
        if line.startswith("state:"):
            st = line.split(":", 1)[1].strip()
        elif line.startswith("trigger_time:"):
            trig = line.split(":", 1)[1].strip()
    return (st or "CLOSED", trig)


class Mpv:
    """Minimal IPC client. Replies are matched by request_id — taking whatever
    line comes back next reads one property's value as another's."""

    def __init__(self):
        self.s = None
        self.buf = b""
        self.rid = 0

    def _connect(self):
        if self.s is None:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.settimeout(1.5)
            s.connect(SOCK)
            self.s = s
            self.buf = b""

    def path(self):
        try:
            self._connect()
            self.rid += 1
            rid = self.rid
            self.s.sendall(json.dumps({"command": ["get_property", "path"],
                                       "request_id": rid}).encode() + b"\n")
            deadline = time.time() + 1.2
            while time.time() < deadline:
                chunk = self.s.recv(65536)
                if not chunk:
                    break
                self.buf += chunk
                while b"\n" in self.buf:
                    line, self.buf = self.buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    if d.get("request_id") == rid:
                        return d.get("data")
        except Exception:  # noqa: BLE001
            self.s = None          # dropped socket (app restart) — reconnect next tick
        return None


def main():
    hours = float(sys.argv[1]) if len(sys.argv) > 1 else 10.0
    card = sys.argv[2] if len(sys.argv) > 2 else "2"
    m = Mpv()
    end = time.time() + hours * 3600
    last_trig = None
    last_state = None
    started = time.strftime("%H:%M:%S")
    print(f"# watching card{card} from {started} for {hours:g}h — "
          f"a line per audio-stream restart or state change", flush=True)
    print(f"{'time':10} {'state':9} {'held':>8}  on air when it happened", flush=True)
    while time.time() < end:
        st, trig = status(card)
        if (st, trig) != (last_state, last_trig):
            p = m.path()
            name = (p or "(nothing loaded)").split("/")[-1][:60]
            held = ""
            if trig and last_trig:
                try:
                    held = f"{float(trig) - float(last_trig):8.1f}"
                except ValueError:
                    held = ""
            print(f"{time.strftime('%H:%M:%S'):10} {st:9} {held:>8}  {name}", flush=True)
            last_state, last_trig = st, trig
        time.sleep(0.1)


if __name__ == "__main__":
    main()
