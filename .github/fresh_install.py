"""Sets up a station that has just been installed, as the wizard does, and checks that it plays.
Only for a throwaway machine: see workflows/fresh-install.yml."""
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HOW = sys.argv[1]
FILMS = Path.home() / "films"
BOX = ["docker", "exec", "pidiffusion"] if HOW == "container" else []


def req(url, body=None, method=None):
    data = None if body is None else json.dumps(body).encode()
    r = urllib.request.Request(f"http://127.0.0.1:{os.environ.get('PORT', 80)}" + url, data, {"Content-Type": "application/json"}, method=method or ("GET" if data is None else "POST"))
    try:
        with urllib.request.urlopen(r, timeout=180) as f:
            raw = f.read()
            return json.loads(raw) if "json" in f.headers["Content-Type"] else raw
    except urllib.error.HTTPError as e:
        sys.exit(f"✘ {url}: {e.code} {e.read()[:500]}")


def until(what, secs, why):
    end = time.time() + secs
    while time.time() < end:
        got = what()
        if got:
            return got
        time.sleep(2)
    sys.exit(f"✘ {why}")


def ok(text):
    print("✔", text, flush=True)


def mpv(name):
    ask = ("import socket,json;s=socket.socket(socket.AF_UNIX);s.settimeout(5);s.connect('/tmp/tvstation-mpv.sock');"
           f"s.sendall(json.dumps({{'command':['get_property','{name}'],'request_id':7}}).encode()+b'\\n');f=s.makefile()\n"
           "for l in f:\n  d=json.loads(l)\n  if d.get('request_id')==7: print(json.dumps(d.get('data'))); break")
    r = subprocess.run([*BOX, "python3", "-c", ask], capture_output=True, text=True, timeout=30)
    return json.loads(r.stdout) if r.stdout.strip() else None


def playing():
    until(lambda: mpv("path"), 120, "nothing is on")
    path, a = mpv("path"), mpv("time-pos")
    seen = {path}
    moved = False
    for _ in range(20):
        time.sleep(1)
        p, b = mpv("path"), mpv("time-pos")
        moved = moved or (p != path or (b or 0) > (a or 0))
        seen.add(p)
        path, a = p, b
    if not moved:
        sys.exit(f"✘ the picture is not moving: {seen}")
    ok(f"playing: {', '.join(Path(str(p)).name for p in seen)}; screen {mpv('current-vo')}, sound {mpv('current-ao')}")


if HOW == "again":
    until(lambda: subprocess.run(["curl", "-sf", "-o", "/dev/null", "http://127.0.0.1/"]).returncode == 0, 90, "it did not come back")
    if not req("/api/setup")["complete"]:
        sys.exit("✘ it has forgotten that it was set up")
    playing()
    sys.exit()

st = req("/api/setup")
assert not st["complete"], "a new station says it has been set up already"
for page in ("/", "/remote", "/help", "/help/11-viewers-remotes", "/static/help/demo.mp4"):
    assert len(req(page)) > 1000, page
ok("the control panel, the remote and the handbook open")

packs = req("/api/branding-packs")
ch = packs["channel"]
req("/api/branding-packs/channel_coast", {"channel": ch, "name": ""})
done = until(lambda: (lambda s: s if not s.get("running") else None)(req("/api/branding-packs")["state"]), 900, "the brand never finished")
assert not done.get("error"), done
ok("a ready-made station is on")

r = req(f"/api/channels/{ch}/first-week", {})
week = until(lambda: (lambda s: s if not s["running"] else None)(req(f"/api/channels/{ch}/first-week")), 300, "the test programmes never went on")
assert week["stand_ins"] and not week["error"], week
for step in st["order"]:
    req("/api/setup/step", {"step": step["id"], "how": "done"})
assert req("/api/setup/finish", {})["complete"]
ok(f"with no files at all: {week['stand_ins']} test programmes over {week['days']} days")

line = req("/api/voiceover/test", {"text": "Good evening, and welcome to a brand new station.", "now": True})
assert not line.get("error"), line
ok("the announcer speaks")
for voice in ("bm_george", "bf_emma"):
    assert not req("/api/voiceover/test", {"text": "Here is the news.", "voice": voice, "now": True}).get("error"), voice
for voice in ("en_GB-cori-medium", "en_GB-northern_english_male-medium"):
    assert not req("/api/voiceover/test", {"text": "Here is the news.", "provider": "piper", "voice": voice, "now": True}).get("error"), voice
ok("and so do the newsreaders, in both voice engines")

# These machines have no graphics chip and no sound card. Straight on, there is a plain screen to draw to.
def draw(vo):
    req("/api/hdmi/settings", {"vo": vo, "hwdec": "no", "extra_args": "--ao=null"})
    for _ in range(20):
        time.sleep(1)
        if mpv("current-vo") == vo:
            return True
    return False


if HOW == "container" or not draw("drm"):
    print("  (no screen on this machine: the player draws to nothing)")
    draw("null")
req("/api/hdmi", {"enabled": True})
playing()

# Now with files of their own.
FILMS.mkdir(exist_ok=True)
make = [*BOX, "ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=10", "-f", "lavfi", "-i", "sine=440:r=48000", "-c:v", "libx264", "-preset", "ultrafast", "-g", "100", "-c:a", "aac"]
for folder, names, secs in (("Programmes/A Series", [f"A Series S01E{n:02d}" for n in range(1, 9)], 1500), ("Films", ["A Film (1984)", "Another Film (1979)"], 5400), ("Adverts", [f"Advert {n}" for n in range(1, 7)], 30)):
    (FILMS / folder).mkdir(parents=True, exist_ok=True)
    first = FILMS / folder / f"{names[0]}.mp4"
    subprocess.run([*make, "-t", str(secs), str(first)], check=True)
    for n in names[1:]:
        subprocess.run(["cp", str(first), str(FILMS / folder / f"{n}.mp4")], check=True)
for name, kind, folder in (("Programmes", "program", "Programmes"), ("Films", "film", "Films"), ("Adverts", "advert", "Adverts")):
    v = req("/api/media-sources/validate-path", {"path": str(FILMS / folder)})
    assert v["valid"] and v["file_count"], v
    old = next((s for s in req("/api/media-sources/config")["sources"] if s["type"].startswith(kind) and str(s.get("path", "")).startswith("/path/to/your")), None)
    if old:
        req("/api/media-sources/" + urllib.request.quote(old["name"]), {**old, "path": str(FILMS / folder), "enabled": True}, "PUT")
    else:
        req("/api/media-sources", {"name": name, "path": str(FILMS / folder), "type": kind, "recursive": True, "enabled": True})
req("/api/media-sources/rescan", {})
time.sleep(15)
req(f"/api/channels/{ch}/first-week", {"build": True})
week = until(lambda: (lambda s: s if not s["running"] else None)(req(f"/api/channels/{ch}/first-week")), 900, "the week was never built")
assert week["programmes"] and not week["error"], week
ok(f"a week from the library: {week['programmes']} programmes over {week['days']} days; on now: {(week['now'] or {}).get('title')}")
req("/api/channels/switch", {"number": ch, "rejoin": True})            # the wizard's "Put it on the TV now"
until(lambda: str(mpv("path")).startswith(str(FILMS)), 60, f"their own programme is not on: {mpv('path')}")
playing()
bad = Path("logs/tvstation.log").read_text(errors="replace").count("Traceback")
print(f"{'✔ no' if not bad else '! ' + str(bad)} errors in the log")
