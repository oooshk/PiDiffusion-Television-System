"""Who writes the announcer's lines: a second AI server beside the first.

The first is each channel's own `script_generation` (voiceover_config.json). The
second is one server shared by every channel, kept here, with its own instructions
and temperature: one text did not suit both.

Neither has to need a key, and either may. Both keys are kept here:
config/script_writers.json is readable by the station alone, stays out of git and of
settings backups, and no key is ever sent to the page. The first writer's are kept by
the machine they are for, so channels that share a server share its key.

Which of the two a channel asks first is its own choice (`prefer`), and whether
the other is asked when that one cannot help (`fallback`). See playout/llm_script.py.

A third can run on this machine itself, if it is up to it: local_writer.py.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlsplit

import local_writer

logger = logging.getLogger(__name__)

PATH = Path("config/script_writers.json")
_NOBODY = "http://localhost:11434"      # where a channel is pointed until somebody says otherwise
APIS = ("openai", "ollama")


def _all() -> Dict[str, Any]:
    try:
        got = json.loads(PATH.read_text())
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def _load() -> Dict[str, Any]:
    got = _all().get("second")
    return got if isinstance(got, dict) else {}


def _store(what: Dict[str, Any]) -> None:
    what = {k: v for k, v in what.items() if v}
    if not what:
        PATH.unlink(missing_ok=True)
        return
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".json.tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(what, f, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, PATH)


def _address(url: str, which: str):
    """The address in its parts. ValueError if it will not do."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise ValueError(f"the {which} server's address must look like http://192.168.1.30:8000")
    return parts


def _key(asked: Any) -> str:
    key = str(asked or "").strip()
    if any(ord(c) < 33 or ord(c) > 126 for c in key):
        raise ValueError("the key has a character in it that keys do not have")
    return key


def _machine(url: str) -> str:
    parts = urlsplit((url or "").strip())
    return f"{parts.scheme}://{parts.netloc}".lower()


def main_key(url: str) -> str:
    """The key given for the first writer at this address, or "". For asking it only."""
    kept = _all().get("main_keys")
    return str(kept.get(_machine(url)) or "") if isinstance(kept, dict) else ""


def save_main_key(url: str, key: Any, forget: bool = False) -> bool:
    """Keep a key for the first writer at `url`. A blank one changes nothing unless
    it is to be forgotten. Is there one now?"""
    key = _key(key)
    if key or forget:
        _address(url.strip(), "first")
        have = _all()
        keys = {**(have.get("main_keys") or {}), _machine(url): key}
        _store({**have, "main_keys": {m: k for m, k in keys.items() if k}})
    return bool(main_key(url))


def second() -> Dict[str, Any]:
    """The shared second server, key and all: for asking it, never for the page."""
    got = _load()
    return {**got, "second": True, "temperature": _temperature(got)} if got.get("base_url") else {}


def _temperature(got: Dict[str, Any]) -> float:
    from playout.llm_script import SECOND_TEMPERATURE
    try:
        return min(1.5, max(0.05, float(got.get("temperature") or SECOND_TEMPERATURE)))
    except (TypeError, ValueError):
        return SECOND_TEMPERATURE


def public() -> Dict[str, Any]:
    from playout.llm_script import SECOND_SYSTEM_PROMPT
    got = _load()
    return {"name": got.get("name") or "", "base_url": got.get("base_url") or "", "model": got.get("model") or "",
            "api": got.get("api") or "openai", "key_set": bool(got.get("key")), "temperature": _temperature(got),
            "system_prompt": got.get("system_prompt") or SECOND_SYSTEM_PROMPT,
            "default_system_prompt": SECOND_SYSTEM_PROMPT}


def save(asked: Dict[str, Any]) -> Dict[str, Any]:
    """Store what the page sent. A blank key leaves the one there is, unless the
    address now names another machine: a key is only ever for the one it was
    given for. ValueError, in words, if it will not do."""
    have = _load()
    url = str(asked.get("base_url") or "").strip().rstrip("/")
    if not url:
        _store({**_all(), "second": None})
        return public()
    parts = _address(url, "second")
    api = asked.get("api") or "openai"
    if api not in APIS:
        raise ValueError("there is no such kind of server")
    key = _key(asked.get("key"))
    if not key and not asked.get("forget_key") and urlsplit(have.get("base_url") or "")[:2] == parts[:2]:
        key = have.get("key") or ""
    from playout.llm_script import SECOND_SYSTEM_PROMPT
    # Not sent: as it was. The station's own text is not stored, so that a better
    # one in an update is used.
    told = str(asked.get("system_prompt", have.get("system_prompt")) or "").replace("\r\n", "\n").strip()
    new = {"name": str(asked.get("name") or "").strip()[:40] or "Second writer", "base_url": url,
           "model": str(asked.get("model") or "").strip(), "api": api, "key": key,
           "system_prompt": "" if told == SECOND_SYSTEM_PROMPT.strip() else told[:6000],
           "temperature": _temperature({"temperature": asked.get("temperature", have.get("temperature"))})}
    _store({**_all(), "second": new})
    return public()


def main(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """The channel's own server, from its `script_generation`."""
    url = (cfg.get("base_url") or _NOBODY).rstrip("/")
    return {"name": cfg.get("name") or "First writer", "base_url": url, "model": cfg.get("model") or "qwen2.5:1.5b",
            "api": str(cfg.get("api") or ("openai" if url.endswith("/v1") else "ollama")).lower(), "key": main_key(url)}


def in_order(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The servers to ask for a line, the preferred one first."""
    one, two, here = main(cfg), second(), local_writer.writer()
    prefer = cfg.get("prefer")
    if prefer == "local" and one["base_url"] == _NOBODY and not cfg.get("name"):
        one = {}                            # nobody ever set one: that is only what the box says before it is filled in
    order = {"second": [two, one, here], "local": [here, one, two]}.get(prefer, [one, two, here])
    order = [w for w in order if w]
    return order if cfg.get("fallback", True) else order[:1]


def any_for(cfg: Dict[str, Any]) -> bool:
    """Has this channel a writer, ready or about to be?"""
    return bool(cfg.get("enabled") and (in_order(cfg) or cfg.get("prefer") == "local" and local_writer.config()["on"]))
