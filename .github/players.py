"""Starts the player that came with this system, as the station does, and plays something on it.
Only for a throwaway machine: see workflows/players.yml."""
import subprocess
import sys
import time
import json
from pathlib import Path

sys.path.insert(0, ".")
Path("config").mkdir(exist_ok=True)
Path("config/hdmi_config.json").write_text(json.dumps({"vo": "null", "hwdec": "no", "extra_args": "--ao=null"}))
import direct_playout as dp  # noqa: E402

print(subprocess.run(["mpv", "--version"], capture_output=True, text=True).stdout.splitlines()[0])
subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=25:d=20", "-f", "lavfi", "-i", "sine=d=20", "/tmp/x.mp4"], check=True)
m = dp.MpvIPC()
m.start()
print("left out or put another way:", m._refused or "nothing")
m.command("loadfile", "/tmp/x.mp4")
time.sleep(3)
a = m.get("time-pos")
time.sleep(2)
b = m.get("time-pos")
print("played from", a, "to", b)
m.proc.terminate()
# and with a picture drawn the usual way: it cannot open a screen here, but it must not trip over a setting
cfg = m._mpv_args()
Path("config/hdmi_config.json").write_text("{}")
m2 = dp.MpvIPC("/tmp/other.sock")
try:
    m2.start()
    m2.proc.terminate()
except RuntimeError as e:
    print("with no screen:", str(e)[-200:])
    assert "commandline option" not in str(e), e
sys.exit(not (a is not None and b and b > a + 1))
