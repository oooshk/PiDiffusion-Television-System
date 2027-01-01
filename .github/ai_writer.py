"""Checks the AI writer on a machine that has just had it installed (install.sh --with ai).
Run with the station's own Python, in its folder. Only for a throwaway machine."""
import json
import os
import subprocess
import sys
import time

import requests

sys.path.insert(0, ".")
AT = f"http://127.0.0.1:{sys.argv[1]}"


def req(url, body=None):
    r = requests.get(AT + url, timeout=300) if body is None else requests.post(AT + url, json=body, timeout=300)
    if r.status_code >= 400:
        sys.exit(f"✘ {url}: {r.status_code} {r.text[:300]}")
    return r.json()


def until(what, secs, why):
    end = time.time() + secs
    while time.time() < end:
        got = what()
        if got:
            return got
        time.sleep(3)
    sys.exit(f"✘ {why}")


def running():
    return subprocess.run(["pgrep", "-af", "llama-server"], capture_output=True, text=True).stdout.strip()


st = req("/api/local-writer")
print("this machine:", st["advice"]["here"], "| advised:", st["advice"]["level"])
assert st["installed"] and st["on"] and st["models"], st
began = time.time()
until(lambda: req("/api/local-writer")["run"]["state"] == "ready", 240, f"it never got ready: {req('/api/local-writer')['run']}")
print(f"✔ {st['models'][0]['name']} is installed and ready ({time.time() - began:.0f}s)")
ch = req("/api/branding-packs")["channel"]
sg = until(lambda: (lambda s: s if s.get("enabled") else None)(req(f"/api/voiceover/config?channel={ch}").get("script_generation") or {}), 60, "the channel was not told to use it")
assert sg.get("prefer") == "local", sg
print("✔ the channel uses it, with nobody having to say so")

req(f"/api/channels/{ch}/first-week", {})
until(lambda: not req(f"/api/channels/{ch}/first-week")["running"], 120, "the test programmes never went on")
good = 0
for _ in range(4):
    a = req("/api/script-writers/try", {"which": "local"})
    good += bool(a["line"])
    print(f"   {a['seconds']}s", a["line"] or f"not used: {a['why']} ({a.get('said', '')[:120]!r})")
assert good, "not one announcement could be used"
print(f"✔ announcements: {good} of 4 good enough for the air")

from newsroom import desk  # noqa: E402
from playout import llm_script  # noqa: E402
port = running().split("--port ")[1].split()[0]
me = {"name": "local", "base_url": f"http://127.0.0.1:{port}", "model": st["model"], "api": "openai", "key": "", "local": True, "timeout_s": 240.0, "temperature": 0.3}
ask = lambda prompt: llm_script._ask(me, {"prompt": prompt, "most": 700}, {"timeout_s": 240.0})     # noqa: E731
STORIES = [
    ("Harbour bridge to close for six weeks of repairs", "The swing bridge at Marlow Quay will close on 4 February for six weeks, the county council has said. Engineers found worn bearings during an inspection in November. Drivers will be sent round by the ring road, and a free ferry will carry people on foot between 7am and 7pm. The work will cost £1.2m. Councillor Ann Peters said the bridge was 90 years old and that the repairs could not wait for the summer."),
    ("Village library saved by its readers", "A library that was due to shut in March will stay open after 140 people offered to help to run it. Thornby library has been open since 1962. The parish council will pay for the building, and volunteers will look after the desk on four days a week. Organiser David Lee said the response had been far bigger than anybody expected. A children's reading club will begin in April."),
    ("Rare owl seen on northern moor", "Birdwatchers have travelled to Harden Moor after a snowy owl was seen there for the first time in 20 years. The bird was photographed by a farmer on Tuesday morning. Wardens have asked visitors to keep to the paths and to leave dogs at home. Snowy owls usually live in the Arctic, and only a few reach Britain each winter."),
]
written, cfg = 0, {**desk.defaults(), "writer": True}
for n, (title, text) in enumerate(STORIES):
    began = time.time()
    got = desk.write({"id": f"trial-{n}", "title": title, "text": text[:300], "link": ""}, cfg, ask=ask, article=lambda _, t=text: t.split("\n"))
    written += got["by"] == "writer"
    print(f"   {time.time() - began:.0f}s by {got['by']}: {got['head']} | {got['read'][:260]}")
assert written, "not one news story could be used: the feed's own words would be read"
print(f"✔ news: {written} of {len(STORIES)} stories in its own words")

req("/api/local-writer/off", {})
until(lambda: not running(), 40, "it is still running after it was turned off")
print("✔ turned off, it stops and gives its memory back")
print(json.dumps({"free": os.statvfs('.').f_bavail * os.statvfs('.').f_frsize // 10**9}), "GB free")
