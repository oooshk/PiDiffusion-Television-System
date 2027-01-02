"""Internet TV: a channel that shows a live feed from the network instead of programmes of
its own (Station > Channels > Add a channel > Internet TV).

The player takes the feed itself, as it does a file. There is nothing to schedule, so there
is no week, no adverts, no continuity and no teletext; the guide has one entry, in words of
the owner's own. If the feed stops, a card is shown until it answers again.

Each such channel has config/channels/<id>/internet_tv.json, and having one is what makes it
one. The address can hold a password: the file is private, the page is shown the address
without it, and it is never written to the log.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from remote_viewer import _FEED_RE, _LOGIN_RE, _PROTOCOLS, _hide_login

logger = logging.getLogger(__name__)

FILE = "internet_tv.json"
TITLE = "Internet TV"
START = 25.0                    # seconds a feed has to show a picture
STALL = 15.0                    # seconds without moving before it is given up on
SETTLED = 60.0                  # seconds it has to have run to count as well again
WAITS = (3, 5, 10, 20, 30, 60)  # seconds between tries
_TRY = 15                       # seconds to ask whether a feed answers
_CARD = "This channel is not answering"


# ------------------------------------------------------------------ what is kept
def _path(number: int) -> Path:
    import channels
    return Path(channels.own_config_path(FILE, number))


def load(number: Optional[int] = None) -> Dict[str, Any]:
    """A channel's feed: its address, what the guide says, and whether its logo is shown.
    {} for an ordinary channel."""
    import channels
    number = channels.editing_number() if number is None else number
    if channels.is_default(number):
        return {}                       # the original station is always a station
    try:
        raw = json.loads(_path(number).read_text())
        url = str(raw.get("url") or "")
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, AttributeError):
        logger.warning("Channel %s's Internet TV settings can't be read", number)
        return {}
    if not _FEED_RE.fullmatch(url):
        return {}
    return {"url": url, "title": str(raw.get("title") or TITLE), "logo": bool(raw.get("logo"))}


def on(number: Optional[int] = None) -> bool:
    return bool(load(number))


def public(number: int) -> Dict[str, Any]:
    """What the page may see of it."""
    have = load(number)
    return {**have, "url": _hide_login(have["url"])} if have else {}


def checked(raw: Any, was: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The settings sent, if they will do. ValueError says what is wrong."""
    raw, was = raw if isinstance(raw, dict) else {}, was or {}
    url = str(raw.get("url", was.get("url")) or "").strip()
    if was and url == _hide_login(was["url"]):
        url = was["url"]                # not touched: the login it was shown without is kept
    if not url:
        raise ValueError("Give it the feed's address.")
    if not _FEED_RE.fullmatch(url):
        raise ValueError("The feed's address must start with http://, https://, rtsp://, rtmp://, srt://, udp:// or rtp://.")
    return {"url": url, "title": (str(raw.get("title", was.get("title")) or "").strip() or TITLE)[:60],
            "logo": bool(raw.get("logo", was.get("logo")))}


def save(number: int, raw: Any) -> Dict[str, Any]:
    """Keep a channel's feed. The player picks a change up by itself."""
    import channels
    if channels.is_default(number):
        raise ValueError("The original station can't be an Internet TV channel. Add a channel for it.")
    new, path = checked(raw, load(number)), _path(number)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(new, f, indent=2)
    tmp.replace(path)
    make_card(number)
    return public(number)


def _stamp(number: int) -> int:
    try:
        return _path(number).stat().st_mtime_ns
    except OSError:
        return 0


def listings(number: int, start: datetime, end: datetime) -> List[Dict[str, Any]]:
    """Its row of the guide: the one entry, a day at a time so that it stays put as the guide moves."""
    title, day, out = load(number).get("title") or TITLE, datetime.combine(start.date(), datetime.min.time()), []
    while day < end:
        out.append({"start": day, "end": day + timedelta(days=1), "title": title, "type": "internet", "media": None})
        day += timedelta(days=1)
    return out


# ------------------------------------------------------------------ asking a feed
def _asking(url: str) -> List[str]:
    rtsp = ["-rtsp_transport", "tcp"] if url.lower().startswith("rtsp") else []
    return ["-hide_banner", "-loglevel", "error", "-protocol_whitelist", _PROTOCOLS, *rtsp]


def _run(cmd: List[str], secs: float, still: Callable[[], bool] = lambda: True) -> Optional[bytes]:
    """What a command says, or None: it failed, took too long, or is not wanted any more."""
    with tempfile.TemporaryFile() as out:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.DEVNULL)
        until = time.time() + secs
        try:
            while p.poll() is None:
                if time.time() > until or not still():
                    return None
                time.sleep(0.05)
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
        out.seek(0)
        return out.read() if p.returncode == 0 else None


def ask(url: str, still: Callable[[], bool] = lambda: True, secs: float = _TRY) -> Dict[str, Any]:
    """What a feed is sending now: {} if it does not answer."""
    said = _run(["ffprobe", *_asking(url), "-show_entries", "stream=codec_type,codec_name,width,height,avg_frame_rate",
                 "-of", "json", "-i", url], secs, still)
    try:
        streams = json.loads(said or b"{}").get("streams") or []
    except ValueError:
        return {}
    picture = max((s for s in streams if s.get("codec_type") == "video"), key=lambda s: s.get("height") or 0, default=None)
    if picture is None or not picture.get("height"):
        return {}
    a, _, b = str(picture.get("avg_frame_rate") or "0/1").partition("/")
    fps = float(a) / float(b) if a.isdigit() and b.isdigit() and int(b) else 0.0
    return {"codec": str(picture.get("codec_name") or ""), "width": int(picture.get("width") or 0),
            "height": int(picture["height"]), "fps": round(fps, 2) if fps < 200 else 0.0,
            "sound": any(s.get("codec_type") == "audio" for s in streams)}


_NAMES = {"h264": "H.264", "hevc": "HEVC", "mpeg2video": "MPEG-2", "vp9": "VP9", "av1": "AV1"}


def too_much(got: Dict[str, Any]) -> str:
    """What to say of a picture a Pi 4 is not likely to keep up with. '' if it should."""
    lines, quick = got["height"], got["fps"] > 31
    if got["codec"] == "hevc":
        heavy = lines > 2160
    elif got["codec"] == "h264":
        heavy = lines > 1088 or (lines > 720 and quick)
    else:
        heavy = lines > 720 or (lines > 576 and quick)
    return "This may be more than a Pi 4 can play smoothly. Use a smaller version of it if there is one." if heavy else ""


def test(raw: Any, number: Optional[int] = None) -> Dict[str, Any]:
    """Try an address before it is kept: what it sends, and a picture from it."""
    url = checked(raw, load(number) if number is not None else None)["url"]
    got = ask(url)
    if not got:
        return {"ok": False, "say": "No picture came from that address. Check it is right, and that it is the feed itself: not a web page with a player on it, nor a list of channels."}
    shot = _run(["ffmpeg", *_asking(url), "-i", url, "-map", "0:v:0", "-frames:v", "1", "-vf", "scale=480:-2",
                 "-f", "image2pipe", "-c:v", "mjpeg", "-"], _TRY)
    rate = f", {got['fps']:g} pictures a second" if got["fps"] else ""
    return {"ok": True, "say": f"It works: {got['width']}×{got['height']}{rate}, {_NAMES.get(got['codec'], got['codec'])}, "
                               f"{'with sound' if got['sound'] else 'no sound'}.",
            "warning": too_much(got), "picture": "data:image/jpeg;base64," + base64.b64encode(shot).decode() if shot else ""}


# ------------------------------------------------------------------ playing it
def options(url: str) -> str:
    """The player's settings for a feed, for as long as it is on."""
    lavf = f"protocol_whitelist=[{_PROTOCOLS}]"     # nothing on this box, whatever a playlist says
    # demuxer: a list of channels is not opened, for what is in it would be without these settings.
    own = {"demuxer": "lavf", "ytdl": "no", "network-timeout": "20", "demuxer-lavf-o": lavf, "cache": "yes", "cache-pause-wait": "2",
           "demuxer-max-bytes": "48MiB", "demuxer-max-back-bytes": "0", "hls-bitrate": "8000000", "sid": "no"}
    if _LOGIN_RE.search(url):
        own["msg-level"] = "all=no"     # its complaints name the address
    return ",".join(f"{k}=%{len(v)}%{v}" for k, v in own.items())


_cards: Dict[str, threading.Thread] = {}


def make_card(number: int) -> Optional[str]:
    """The "not answering" card, if it is made. If not it is made now, in the background."""
    import channels
    from playout import offline_card
    import standby
    own = standby.ready(number)         # its own standby junction, if it has one
    if own:
        return str(own)
    name = (channels.get(number) or {}).get("name") or TITLE
    made = offline_card.card_path(name, offline_card.wording(name, _CARD))
    if made.exists():
        return str(made)
    if name not in _cards or not _cards[name].is_alive():
        _cards[name] = threading.Thread(target=offline_card.ensure_offline_card, args=(name, _CARD), daemon=True, name="internet-tv-card")
        _cards[name].start()
    return None


def _watch(p: Any, mine: Callable[[], bool]) -> Optional[str]:
    """Stay with the feed while it runs. Why it stopped, or None if the channel was changed."""
    began = moved = time.time()
    last = looked = None
    while mine():
        if p._stop.wait(0.1):
            return None
        now = time.time()
        if looked is not None and now - looked < 0.5:
            continue
        looked, at = now, p.mpv.get("time-pos") if p.mpv.showing_last() else None
        if (at is not None and at != last) or p.mpv.get("pause") is True:
            last, moved = at, now
        if now - began > 1 and p.mpv.get("idle-active") is True:
            return "it would not open" if last is None else "it ended"
        if p.mpv.get("eof-reached") is True:
            return "it ended"
        if now - moved > (START if last is None else STALL):
            return "no picture came" if last is None else "it stopped moving"
    return None


def play(p: Any) -> None:
    """Show the channel's feed until something else is wanted. Called by the run loop, which
    a hold, a channel change or a change to the feed's settings sends round again."""
    number, gen = p._channel_number, p._channel_gen
    feed, stamp = load(number), _stamp(number)
    if not feed:
        return
    checked_at = [time.time()]

    def mine() -> bool:
        if p._stop.is_set() or p._hold_files is not None or p._channel_gen != gen or p._channel_number != number:
            return False
        if time.time() - checked_at[0] > 2:
            checked_at[0] = time.time()
            return _stamp(number) == stamp
        return True

    p._now = {"title": feed["title"], "type": "internet"}
    p._current_programme = dict(p._now)
    tries = 0
    try:
        while mine():
            p._clear_hold_playback_state()
            p._feed = {"logo": feed["logo"], "up": True}
            began = time.time()
            p.mpv.loadfeed(feed["url"], options(feed["url"]))
            p._set_dog(programme=True)
            why = _watch(p, mine)
            if why is None:
                return
            if time.time() - began > SETTLED:
                tries = 0
            logger.warning("Internet TV: channel %s's feed is off: %s. Trying again until it answers", number, why)
            p._feed = {"logo": False, "up": False}
            card = make_card(number) or p._no_signal()
            if card and mine():
                p.mpv.loadfile(card)
                p.mpv.command("set_property", "loop-file", "inf")
                p._dog_off()
            # The card stays until the feed answers: trying it in the player would be black each time.
            while mine():
                until, tries = time.time() + WAITS[min(tries, len(WAITS) - 1)], tries + 1
                while mine() and time.time() < until:
                    p._stop.wait(0.1)
                if mine() and ask(feed["url"], mine):
                    break
    finally:
        p._feed = None
