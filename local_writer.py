"""An AI writer on this machine: llama.cpp's server and a small model, run by the station.

For a machine with power to spare. It is what script_writers.py calls "local", a third
writer beside the channel's own server and the shared one. Nothing of it is there until
it is asked for, on Presentation › Announcer or with `install.sh --with ai`.

Everything is under ai/: the program, and the models, which are one file each. It needs no
administrator and no service. The station starts it, at the lowest priority and first to
go if the memory runs out, and it answers this machine alone. After a quarter of an hour
with nothing to write it puts the model down and gives its memory back.

    venv/bin/python local_writer.py --install       the program and the usual model, and on
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import shutil
import socket
import subprocess
import tarfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urlsplit

logger = logging.getLogger(__name__)

HOME = Path("ai")
CONFIG = Path("config/local_writer.json")
BUILD = "b13865"
_FROM = f"https://github.com/ggml-org/llama.cpp/releases/download/{BUILD}/llama-{BUILD}-bin-ubuntu-"
ENGINES = {
    "aarch64": {"url": _FROM + "arm64.tar.gz", "size": 20400000, "sha256": "c1f1f775a5068b63501403f010005776331a9384a2ac13b06eb983092ed96b13"},
    "x86_64": {"url": _FROM + "x64.tar.gz", "size": 24927653, "sha256": "ddd9c07014aaf3c89a2875bd7c1bf7049552616146c5fcf6900aa45b988e8ba3"},
}
_HF = "https://huggingface.co/unsloth/"
# Those offered. The first is the one the station's own instructions were tried with.
MODELS = [
    {"id": "Qwen3.5-2B-Q4_K_M", "name": "Qwen3.5 2B", "size": 1280835840, "needs_gb": 3,
     "about": "The usual one. Good announcements, and news stories in its own words.",
     "url": _HF + "Qwen3.5-2B-GGUF/resolve/f6d5376be1edb4d416d56da11e5397a961aca8ae/Qwen3.5-2B-Q4_K_M.gguf",
     "sha256": "aaf42c8b7c3cab2bf3d69c355048d4a0ee9973d48f16c731c0520ee914699223"},
    {"id": "Qwen3.5-0.8B-Q4_K_M", "name": "Qwen3.5 0.8B", "size": 532517120, "needs_gb": 2,
     "about": "Less than half the work, and plainer. For announcements only.",
     "url": _HF + "Qwen3.5-0.8B-GGUF/resolve/6ab461498e2023f6e3c1baea90a8f0fe38ab64d0/Qwen3.5-0.8B-Q4_K_M.gguf",
     "sha256": "bd258782e35f7f458f8aced1adc053e6e92e89bc735ba3be89d38a06121dc517"},
    {"id": "Qwen3.5-4B-Q4_K_M", "name": "Qwen3.5 4B", "size": 2740937888, "needs_gb": 5,
     "about": "Better with the news, and twice the work. For a PC.",
     "url": _HF + "Qwen3.5-4B-GGUF/resolve/e87f176479d0855a907a41277aca2f8ee7a09523/Qwen3.5-4B-Q4_K_M.gguf",
     "sha256": "00fe7986ff5f6b463e62455821146049db6f9313603938a70800d1fb69ef11a4"},
]
_IDLE_SECONDS = 900
_SPARE = 1_000_000_000              # of the disk, left free whatever is fetched
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,100}")

_lock = threading.Lock()
_wake = threading.Event()
_job: Dict[str, Any] = {}           # what is being fetched
_run: Dict[str, Any] = {"state": "off", "port": None, "model": None, "why": ""}
_proc: Optional[subprocess.Popen] = None


# ------------------------------------------------------------ what is here
def config() -> Dict[str, Any]:
    try:
        got = json.loads(CONFIG.read_text())
        got = got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        got = {}
    return {"on": got.get("on") is True, "model": str(got.get("model") or ""), "adopt": got.get("adopt") is True}


def _save(**new: Any) -> Dict[str, Any]:
    cfg = {**config(), **new}
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    os.replace(tmp, CONFIG)
    _wake.set()
    return cfg


def engine() -> Optional[Path]:
    """The server's program, or None."""
    f = HOME / "engine" / f"llama-{BUILD}" / "llama-server"
    return f if f.is_file() else None


def models() -> List[Dict[str, Any]]:
    known = {m["id"]: m for m in MODELS}
    out = []
    for f in sorted((HOME / "models").glob("*.gguf")):
        try:
            size = f.stat().st_size
        except OSError:
            continue
        out.append({"id": f.stem, "name": known.get(f.stem, {}).get("name") or f.stem, "size": size, "usual": f.stem == MODELS[0]["id"]})
    return out


def _path(model: str) -> Path:
    if not _ID.fullmatch(model or ""):
        raise ValueError("there is no such model")
    return HOME / "models" / f"{model}.gguf"


def advice() -> Dict[str, str]:
    """Whether this machine should do its own writing: {level: no|maybe|yes, text}."""
    board = ""
    try:
        board = Path("/proc/device-tree/model").read_text(errors="ignore").strip("\0 \n")
    except OSError:
        pass
    try:
        gb = int(re.search(r"MemTotal:\s+(\d+)", Path("/proc/meminfo").read_text())[1]) / 1048576
    except (OSError, TypeError):
        gb = 0.0
    cores = os.cpu_count() or 1
    here = f"{board or 'This machine'}, {gb:.0f} GB of memory"
    pi = re.search(r"Raspberry Pi (?:Compute Module )?(\d+)", board)
    if platform.machine() not in ENGINES:
        return {"level": "never", "here": here, "text": "This machine can't run one: it needs a 64-bit system."}
    if (pi and int(pi[1]) < 5) or "Zero" in board or gb < 5.5 or cores < 4:
        return {"level": "no", "here": here, "text": "Not advised here. A Raspberry Pi 4, or anything as small, has all it can do with the picture, the voices and the news. "
                                                     "The writing would be slow, and the picture could suffer. Use a writer on another computer."}
    if pi or gb < 11 or cores < 6:
        return {"level": "maybe", "here": here, "text": "This machine should manage announcements. Stories for a news channel will be slow, so keep to one news channel, and see how the picture is."}
    return {"level": "yes", "here": here, "text": "This machine has room for one."}


# ------------------------------------------------------------ fetching
def look_up(url: str) -> Dict[str, Any]:
    """What is at an address somebody has pasted: {id, name, size, url, sha256}. ValueError, in
    words, if it is not a model that can be had from there. Only Hugging Face: it says how big a
    file is and what its fingerprint should be."""
    import requests
    parts = urlsplit((url or "").strip())
    bits = [unquote(b) for b in parts.path.split("/") if b]
    if parts.scheme != "https" or parts.hostname not in ("huggingface.co", "www.huggingface.co") or len(bits) < 5 or bits[2] not in ("resolve", "blob"):
        raise ValueError("paste the address of one .gguf file on huggingface.co: open the model's Files page and copy the link of its download arrow")
    name = bits[-1]
    if not name.lower().endswith(".gguf") or not _ID.fullmatch(name[:-5]):
        raise ValueError("that isn't a .gguf file, which is the kind this needs")
    if re.search(r"-\d{5}-of-\d{5}$", name[:-5]):
        raise ValueError("that model is in several pieces. Choose one that is a single file")
    if name.lower().startswith("mmproj"):
        raise ValueError("that is the part of a model that looks at pictures. Choose the model itself")
    bits[2] = "resolve"
    clean = "https://huggingface.co/" + "/".join(bits)
    try:
        r = requests.head(clean, timeout=15, allow_redirects=False)
    except requests.RequestException:
        raise ValueError("huggingface.co did not answer") from None
    if r.status_code in (401, 403):
        raise ValueError("that model asks for an account and an agreement first. Choose one that doesn't")
    size, sha = r.headers.get("X-Linked-Size"), (r.headers.get("X-Linked-ETag") or "").strip('"')
    if r.status_code >= 400 or not str(size or "").isdigit() or not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise ValueError("there is no such file there")
    return {"id": name[:-5], "name": name[:-5], "size": int(size), "url": clean, "sha256": sha}


class _Stopped(Exception):
    pass


def _fetch(what: Dict[str, Any], to: Path) -> None:
    """Into place whole, or not at all. Goes on with one that was cut off."""
    import requests
    to.parent.mkdir(parents=True, exist_ok=True)
    part = to.with_name(to.name + ".part")
    have = part.stat().st_size if part.exists() else 0
    size = what["size"]
    if shutil.disk_usage(to.parent).free < size - have + _SPARE:
        raise ValueError(f"there isn't room: it needs {(size - have + _SPARE) / 1e9:.1f} GB free")
    with requests.get(what["url"], stream=True, timeout=(15, 60), headers={"Range": f"bytes={have}-"} if have else {}) as r:
        if r.status_code == 416:                    # all of it was there
            pass
        else:
            r.raise_for_status()
            if r.status_code != 206:
                have = 0
            total = have + int(r.headers.get("Content-Length") or 0)
            _job.update(got=have, size=total)
            with open(part, "ab" if have else "wb") as f:
                for chunk in r.iter_content(1 << 20):
                    if _job.get("stop"):
                        raise _Stopped()
                    f.write(chunk)
                    have += len(chunk)
                    _job["got"] = have
    _job["what"] = f"Checking {what['name']}"
    sha = hashlib.sha256()
    with open(part, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            sha.update(chunk)
    if sha.hexdigest() != what["sha256"]:
        part.unlink(missing_ok=True)
        raise ValueError(f"{what['name']} did not arrive whole. Try again")
    os.replace(part, to)


def _get_engine() -> None:
    if engine():
        return
    what = {**ENGINES[platform.machine()], "name": "the program"}
    _job.update(what="Fetching the program", got=0, size=what["size"])
    box = HOME / "engine"
    tar = box / f"{BUILD}.tar.gz"
    _fetch(what, tar)
    new = box / "new"
    shutil.rmtree(new, ignore_errors=True)
    with tarfile.open(tar) as t:
        if hasattr(tarfile, "data_filter"):
            t.extractall(new, filter="data")
        else:
            t.extractall(new)                       # an old Python: the fingerprint has been checked
    shutil.rmtree(box / f"llama-{BUILD}", ignore_errors=True)
    os.replace(new / f"llama-{BUILD}", box / f"llama-{BUILD}")
    shutil.rmtree(new, ignore_errors=True)
    tar.unlink(missing_ok=True)
    for old in box.glob("llama-b*"):
        if old.name != f"llama-{BUILD}":
            shutil.rmtree(old, ignore_errors=True)


def _get(what: Dict[str, Any]) -> None:
    try:
        _get_engine()
        _job.update(what=f"Fetching {what['name']}", got=0, size=what["size"])
        _fetch(what, _path(what["id"]))
        had = config()
        if not had["model"] or not _path(had["model"]).exists():
            _save(model=what["id"])
        _job.update(done=True, what=f"{what['name']} is here")
        logger.info("AI writer: %s fetched", what["id"])
    except _Stopped:
        _job.update(done=True, what="Stopped. It carries on from there if you fetch it again")
    except Exception as e:  # noqa: BLE001
        why = str(e) if isinstance(e, ValueError) else f"the download failed ({type(e).__name__}). Try again, and it carries on from there"
        logger.warning("AI writer: %s not fetched: %s", what.get("id"), e)
        _job.update(done=True, error=why[:1].upper() + why[1:] + ("" if why.endswith(".") else "."))


def get(model: str = "", url: str = "", wait: bool = False) -> Dict[str, Any]:
    """Fetch one of MODELS, or what is at an address. The program too, the first time."""
    if platform.machine() not in ENGINES:
        raise ValueError("this machine can't run one: it needs a 64-bit system")
    what = look_up(url) if url else next((m for m in MODELS if m["id"] == model), None)
    if not what:
        raise ValueError("there is no such model")
    with _lock:
        if _job and not _job.get("done"):
            raise ValueError("another is being fetched")
        if _path(what["id"]).exists() and engine():
            raise ValueError("that one is here already")
        _job.clear()
        _job.update(id=what["id"], what=f"Fetching {what['name']}", got=0, size=what["size"], done=False)
    t = threading.Thread(target=_get, args=(what,), daemon=True, name="ai-model-fetch")
    t.start()
    while wait and t.is_alive():
        t.join(1)
    return state()


def stop_fetching() -> Dict[str, Any]:
    _job["stop"] = True
    return state()


def remove(model: str) -> Dict[str, Any]:
    f = _path(model)
    if not f.exists():
        raise ValueError("that model isn't here")
    f.unlink()
    cfg = config()
    if cfg["model"] == model:
        left = models()
        _save(model=left[0]["id"] if left else "", **({} if left else {"on": False}))
    return state()


# ------------------------------------------------------------ running it
def threads() -> int:
    """What it may use: half of a small machine, and most of a big one, but never all of it."""
    n = os.cpu_count() or 2
    return max(1, n // 2) if n <= 8 else min(8, n - 4)


def _command(model: Path, port: int) -> List[str]:
    import headroom
    cmd = [str(engine().resolve()), "-m", str(model), "--host", "127.0.0.1", "--port", str(port), "-c", "6144", "-np", "1", "-t", str(threads()),
           "--cache-ram", "0", "--sleep-idle-seconds", str(_IDLE_SECONDS), "--offline", "--no-ui", "--alias", model.stem]
    if shutil.which("nice"):
        cmd = ["nice", "-n", "15", *cmd]
    if shutil.which("setpriv"):                     # goes when the station goes, however that happens
        cmd = ["setpriv", "--pdeathsig", "TERM", *cmd]
    return headroom.first_to_go(cmd)


def _free_port() -> int:
    for port in range(8083, 8099):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise OSError("there is no free port")


def _end() -> None:
    global _proc
    if _proc and _proc.poll() is None:
        _proc.terminate()
        try:
            _proc.wait(10)
        except subprocess.TimeoutExpired:
            _proc.kill()
            _proc.wait(5)
    _proc = None


def _answers(port: int) -> bool:
    import requests
    try:
        return requests.get(f"http://127.0.0.1:{port}/health", timeout=3).status_code == 200
    except requests.RequestException:
        return False


def _tend() -> None:
    """Keep what should be running running."""
    global _proc
    falls, rest, last, since = 0, 0.0, None, 0.0
    while True:
        try:
            cfg, prog = config(), engine()
            if cfg["adopt"]:                        # put in by install.sh, which has no channels to ask
                _save(adopt=False)
                adopt()
            f = _path(cfg["model"]) if cfg["model"] else None
            want = str(f) if cfg["on"] and prog and f and f.exists() else None
            if want != last:                        # a new choice is a new start, whatever became of the last
                _end()
                falls, rest, last = 0, 0.0, want
            if not want:
                _run.update(state="off", model=None, port=None, why="")
            elif _proc and _proc.poll() is not None:
                falls, _proc = (falls if time.monotonic() - since < 3600 else 0) + 1, None
                rest = time.monotonic() + min(600, 20 * 2 ** falls)
                _run.update(state="failed", port=None, why="It stopped by itself. The reason is in logs/local_writer.log" + ("" if falls < 3 else ", and it may be too big for this machine"))
                logger.warning("AI writer: stopped by itself (%d)", falls)
            elif not _proc and time.monotonic() >= rest:
                port = _free_port()
                Path("logs").mkdir(exist_ok=True)
                with open("logs/local_writer.log", "wb") as log:
                    _proc = subprocess.Popen(_command(f.resolve(), port), stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
                since = time.monotonic()
                _run.update(state="starting", model=cfg["model"], port=port, why="")
            elif _proc and _run["state"] != "ready" and _answers(_run["port"]):
                _run.update(state="ready")
                logger.info("AI writer: %s is ready, on this machine", _run["model"])
        except Exception as e:  # noqa: BLE001
            logger.exception("AI writer could not be looked after")
            _run.update(state="failed", why=f"It could not be started ({type(e).__name__})")
        _wake.wait(2 if _run["state"] == "starting" else 15)
        _wake.clear()


def start() -> None:
    for f in HOME.glob("*/*.part"):                 # a download nobody came back to
        if time.time() - f.stat().st_mtime > 7 * 86400:
            f.unlink(missing_ok=True)
    threading.Thread(target=_tend, daemon=True, name="local-writer").start()


# ------------------------------------------------------------ for the rest of the station
def writer() -> Dict[str, Any]:
    """What to ask, as script_writers has it, or {} when there is nobody to ask."""
    if _run["state"] != "ready" or not config()["on"]:
        return {}
    name = next((m["name"] for m in models() if m["id"] == _run["model"]), _run["model"])
    # It takes its time, and nothing on the air waits for it.
    return {"name": f"{name}, on this machine", "base_url": f"http://127.0.0.1:{_run['port']}", "model": _run["model"], "api": "openai", "key": "", "local": True, "timeout_s": 240.0}


def adopt(number: Optional[int] = None) -> List[int]:
    """Have channels that have no writer use this one: all of them, or `number`. Those that did."""
    import channels
    import voiceover_config
    if not config()["on"]:
        return []
    done = []
    for c in channels.list_channels():
        if number is not None and c["number"] != number:
            continue
        with channels.scoped(c["number"]):
            if not (voiceover_config.load_voiceover_config().get("script_generation") or {}).get("enabled"):
                voiceover_config.save_voiceover_config({"script_generation": {"enabled": True, "prefer": "local"}})
                done.append(c["number"])
    return done


def turn(on: bool) -> Dict[str, Any]:
    cfg = config()
    if on:
        here = [m["id"] for m in models()]
        if not engine() or not here:
            raise ValueError("fetch a model first")
        _save(on=True, model=cfg["model"] if cfg["model"] in here else here[0])
        adopt()
    else:
        _save(on=False)
    return state()


def use(model: str) -> Dict[str, Any]:
    if not _path(model).exists():
        raise ValueError("that model isn't here")
    _save(model=model)
    return state()


def state() -> Dict[str, Any]:
    cfg, here = config(), models()
    ids = {m["id"] for m in here}
    return {"on": cfg["on"], "model": cfg["model"], "installed": engine() is not None, "models": here, "advice": advice(),
            "offer": [{"id": m["id"], "name": m["name"], "about": m["about"], "needs_gb": m["needs_gb"], "size": m["size"]} for m in MODELS if m["id"] not in ids],
            "job": {k: v for k, v in _job.items() if k != "stop"} or None,
            "run": {"state": _run["state"] if cfg["on"] else "off", "why": _run["why"] if cfg["on"] else ""},
            "free": shutil.disk_usage(HOME if HOME.exists() else ".").free}


def _install() -> int:
    """For install.sh: the program and the usual model, switched on."""
    os.chdir(Path(__file__).resolve().parent)
    try:
        if not models():
            get(MODELS[0]["id"])
            while not _job.get("done"):
                time.sleep(2)
                if _job.get("size"):
                    print(f"\r  {_job['what']}: {100 * _job.get('got', 0) / _job['size']:.0f}%      ", end="", flush=True)
            print()
            if _job.get("error"):
                raise ValueError(_job["error"])
        _get_engine()
    except Exception as e:  # noqa: BLE001
        print(f"  {e}")
        return 1
    if not config()["on"]:
        _save(on=True, model=config()["model"] or models()[0]["id"], adopt=True)
    return 0


if __name__ == "__main__":
    import sys
    sys.exit(_install() if sys.argv[1:] == ["--install"] else (print(__doc__) or 2))
