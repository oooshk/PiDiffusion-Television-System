"""A YouTube login for the downloader, for when YouTube will not serve this connection
without one.

YouTube does not take a name and password from yt-dlp, only the cookies of a browser that
is signed in, as a "cookies.txt" file. Whoever holds them is signed in as that account, so
config/youtube_login.json is readable by the station alone, stays out of git and of the
settings backup, and nothing in it is ever logged or sent to a page. Only YouTube's own
cookies are kept of what is handed over, and they go to nobody but YouTube.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

PATH = Path("config/youtube_login.json")
_MOST = 2_000_000                          # characters; a whole browser's cookies are well under this
_HEADER = "# Netscape HTTP Cookie File\n\n"
_SIGNED_IN = ("SAPISID", "__Secure-1PAPISID", "__Secure-3PAPISID")     # one of these, with LOGIN_INFO
_lock = threading.Lock()


def _ours(text: str) -> List[List[str]]:
    """YouTube's cookies out of a cookies.txt, as its seven columns each."""
    out = []
    for line in text.replace("\0", "").splitlines():
        line = line.strip("\r\n ").removeprefix("#HttpOnly_")
        if not line or line.startswith("#"):
            continue
        # Pasted from a page the tabs may have become spaces.
        row = line.split("\t") if "\t" in line else re.split(r"\s+", line, maxsplit=6)
        if len(row) != 7:
            continue
        host = row[0].lower().lstrip(".")
        if (host == "youtube.com" or host.endswith(".youtube.com")) and re.fullmatch(r"\d*(\.\d+)?", row[4]):
            out.append(row)
    return out


def _signed_in(rows: List[List[str]]) -> bool:
    names = {r[5] for r in rows if r[6]}
    return "LOGIN_INFO" in names and any(n in names for n in _SIGNED_IN)


def _text(rows: List[List[str]]) -> str:
    return _HEADER + "".join("\t".join(r) + "\n" for r in rows)


def _load() -> Dict[str, Any]:
    try:
        got = json.loads(PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logger.warning("The saved YouTube login could not be read")
        return {}
    return got if isinstance(got, dict) and isinstance(got.get("cookies"), str) else {}


def _store(what: Dict[str, Any]) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".json.tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(what, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, PATH)


def save(text: str) -> None:
    """Keep this login in place of any other. ValueError, in words for the page, if
    there is not one in it."""
    text = text if isinstance(text, str) else ""
    if not text.strip():
        raise ValueError("Choose the cookies file, or paste what is in it")
    if len(text) > _MOST:
        raise ValueError("That is too big to be a cookies file")
    if text.lstrip()[0] in "[{":
        raise ValueError("That one is in JSON. Export it again as “cookies.txt” (Netscape) instead")
    rows = _ours(text)
    if not rows:
        raise ValueError("There are no YouTube cookies in that. A name and password will not do: YouTube only takes a cookies.txt file")
    if not _signed_in(rows):
        raise ValueError("Those cookies are from a browser that was not signed in to YouTube. Sign in first, then export them")
    with _lock:
        _store({"cookies": _text(rows), "added_at": time.time(), "ended": False})


def remove() -> bool:
    with _lock:
        was = PATH.exists()
        PATH.unlink(missing_ok=True)
    return was


def public() -> Dict[str, Any]:
    """What a page may know: whether there is one, since when, and whether YouTube has
    ended it. Never what is in it."""
    got = _load()
    return {"set": bool(got), "added_at": got.get("added_at"), "ended": bool(got.get("ended"))}


class Lent:
    """The login as yt-dlp wants it, for one run. It writes back what YouTube renewed
    meanwhile, which give_back() keeps."""

    def __init__(self, cookies: str) -> None:
        self._was = cookies
        self.ended = False
        self.file = io.StringIO(cookies)

    def give_back(self) -> None:
        rows = _ours(self.file.getvalue())
        with _lock:
            now = _load()
            if now.get("cookies") != self._was:
                return                     # taken away, or changed for another, meanwhile
            if self.ended:
                logger.warning("YouTube has ended the login that was saved for downloads")
                _store({**now, "ended": True})
            elif _signed_in(rows) and _text(rows) != self._was:
                _store({**now, "cookies": _text(rows)})


def lend() -> Optional[Lent]:
    """The login, or None if there is none that is any use."""
    got = _load()
    return Lent(got["cookies"]) if got and not got.get("ended") else None
