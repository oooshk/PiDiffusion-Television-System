"""Optional login for the control panel, and paired remotes.

Off unless a password has been set (Settings, or the setup wizard's Security
step). When it is on:

- The control panel needs the admin password (a session cookie afterwards), or
  the six figures an authenticator app shows, once one has been added.
- A phone remote — in a browser or the Android app, which shows the same page
  in a WebView — is PAIRED once with a short code shown on the panel, and
  then carries a long-lived device cookie. Paired devices reach the remote
  page and the handful of requests it makes, nothing else, and can be revoked
  one at a time.
- The Pi itself (127.0.0.1) is always let in: the stream engine, the CEC and
  USB remotes and the station's own internal calls all come from there.

Stored in config/auth.json (chmod 600): a scrypt hash of the password, a
random session secret, and a SHA-256 of each device token — never the token
itself. The authenticator's key is there as it is: the station has to work out
the same figures as the app. Forgotten password: scripts/reset_password.py on the Pi.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import struct
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from werkzeug.security import check_password_hash, generate_password_hash

PATH = Path("config/auth.json")
MIN_PASSWORD = 6
PAIR_CODE_SECONDS = 600
MAX_FAILURES = 5          # wrong passwords or codes from one address...
FAIL_WINDOW = 60.0        # ...within this many seconds, then a wait
DEVICE_COOKIE = "station_device"

_lock = threading.Lock()
_fails: Dict[str, List[float]] = {}
_pending: Dict[str, float] = {}      # pairing code -> expiry (memory only)
_seen_write: Dict[str, float] = {}   # device id -> when last_seen was last saved


def _load() -> Dict[str, Any]:
    try:
        return json.loads(PATH.read_text())
    except (OSError, ValueError):
        return {}


def _save(d: Dict[str, Any]) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(d, indent=2))
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, PATH)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# --- the password ---------------------------------------------------------

def enabled() -> bool:
    d = _load()
    return bool(d.get("enabled") and d.get("password_hash"))


def secret_key() -> str:
    """The Flask session secret, made once per install."""
    with _lock:
        d = _load()
        if not d.get("secret"):
            d["secret"] = secrets.token_hex(32)
            _save(d)
        return d["secret"]


def session_epoch() -> int:
    """Bumped whenever the password changes, so every existing login ends."""
    return int(_load().get("epoch", 0))


def set_password(password: str) -> Optional[str]:
    """Turn the login on with this password. Returns an error, or None."""
    if not password or len(password) < MIN_PASSWORD:
        return f"Use at least {MIN_PASSWORD} characters"
    with _lock:
        d = _load()
        d["password_hash"] = generate_password_hash(password, method="scrypt")
        d["enabled"] = True
        d["epoch"] = int(d.get("epoch", 0)) + 1
        d.setdefault("secret", secrets.token_hex(32))
        _save(d)
    return None


def disable() -> None:
    """Turn the login off. Paired devices are kept for if it comes back on."""
    with _lock:
        d = _load()
        d["enabled"] = False
        d.pop("password_hash", None)
        d.pop("totp", None)
        d["epoch"] = int(d.get("epoch", 0)) + 1
        _save(d)


def check_password(password: str) -> bool:
    h = _load().get("password_hash")
    return bool(h and password and check_password_hash(h, password))


# --- an authenticator app (RFC 6238: SHA-1, six figures, thirty seconds) -----
# Another way in, beside the password and never without one: a lost phone must
# not lock anyone out. Six figures are a million guesses and three are right at
# any moment, so wrong ones are counted from everywhere together, not only per
# address; past the limit only the password works, until it is used or a day.

TOTP_STEP = 30
TOTP_WRONG_A_DAY = 20

_totp_new: Dict[str, Any] = {}       # a key shown and not yet confirmed (memory only)
_totp_wrong: List[float] = []
_totp_last = 0                       # the step last let in: each code works once


def totp_code(key: str, step: int) -> str:
    raw = base64.b32decode(key + "=" * (-len(key) % 8))
    mac = hmac.new(raw, struct.pack(">Q", step), hashlib.sha1).digest()
    at = mac[-1] & 15
    return f"{(struct.unpack('>I', mac[at:at + 4])[0] & 0x7FFFFFFF) % 10 ** 6:06d}"


def _totp_step(key: str, code: str) -> Optional[int]:
    """The step `code` belongs to: now, or half a minute either side."""
    code = "".join(str(code or "").split())
    if len(code) != 6 or not (code.isascii() and code.isdigit()):
        return None
    now = int(time.time()) // TOTP_STEP
    return next((s for s in (now, now - 1, now + 1) if hmac.compare_digest(totp_code(key, s), code)), None)


def totp_on() -> bool:
    return enabled() and bool(_load().get("totp"))


def totp_start() -> Dict[str, str]:
    """A new key, and the link an app reads it from. Nothing changes until a
    code made with it comes back (totp_confirm)."""
    key = base64.b32encode(secrets.token_bytes(20)).decode()
    with _lock:
        _totp_new.clear()
        _totp_new.update(key=key, until=time.time() + 600)
    return {"key": key, "link": f"otpauth://totp/PiDiffusion:Control%20panel?secret={key}&issuer=PiDiffusion"}


def totp_confirm(code: str) -> bool:
    global _totp_last
    with _lock:
        key = _totp_new.get("key") if _totp_new.get("until", 0) > time.time() else None
        step = _totp_step(key, code) if key else None
        if step is None:
            return False
        _totp_new.clear()
        _totp_wrong.clear()
        _totp_last = step
        d = _load()
        d["totp"] = key
        _save(d)
    return True


def totp_remove() -> None:
    """Forget the app. Every login ends, in case it was the lost phone's."""
    with _lock:
        d = _load()
        d.pop("totp", None)
        d["epoch"] = int(d.get("epoch", 0)) + 1
        _save(d)


def totp_resting() -> bool:
    """Too many wrong codes in a day: the password only."""
    now = time.time()
    with _lock:
        _totp_wrong[:] = [t for t in _totp_wrong if now - t < 86400]
        return len(_totp_wrong) >= TOTP_WRONG_A_DAY


def check_totp(code: str) -> bool:
    global _totp_last
    if not totp_on() or totp_resting():
        return False
    with _lock:
        step = _totp_step(_load()["totp"], code)
        if step is None or step <= _totp_last:
            _totp_wrong.append(time.time())
            return False
        _totp_last = step
        return True


def totp_forgive() -> None:
    """The password was right: start counting wrong codes again."""
    with _lock:
        _totp_wrong.clear()


# --- slowing down guessing ------------------------------------------------

def blocked(addr: str) -> int:
    """Seconds this address must wait before trying again (0 = go ahead)."""
    now = time.time()
    with _lock:
        recent = [t for t in _fails.get(addr, []) if now - t < FAIL_WINDOW]
        _fails[addr] = recent
        if len(recent) >= MAX_FAILURES:
            return max(1, int(FAIL_WINDOW - (now - recent[0])))
    return 0


def note_failure(addr: str) -> None:
    with _lock:
        _fails.setdefault(addr, []).append(time.time())


def clear_failures(addr: str) -> None:
    with _lock:
        _fails.pop(addr, None)


# --- paired remotes -------------------------------------------------------

def new_pairing_code() -> Dict[str, Any]:
    """A fresh 6-digit code, valid for ten minutes. Only one is live at a
    time: asking again replaces it."""
    code = f"{secrets.randbelow(10 ** 6):06d}"
    with _lock:
        _pending.clear()
        _pending[code] = time.time() + PAIR_CODE_SECONDS
    return {"code": code, "expires_in": PAIR_CODE_SECONDS}


def claim(code: str, name: str = "") -> Optional[str]:
    """Swap a live pairing code for a device token, or None."""
    code = (code or "").strip().replace(" ", "")
    now = time.time()
    with _lock:
        exp = _pending.get(code)
        if not exp or exp < now:
            return None
        _pending.pop(code, None)            # one code, one device
        token = secrets.token_urlsafe(32)
        d = _load()
        d.setdefault("devices", []).append({
            "id": secrets.token_hex(4),
            "name": (name or "Remote").strip()[:40] or "Remote",
            "token_sha256": _hash_token(token),
            "paired": time.strftime("%Y-%m-%d %H:%M"),
            "last_seen": time.strftime("%Y-%m-%d %H:%M"),
        })
        _save(d)
    return token


def device_for(token: Optional[str]) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    want = _hash_token(token)
    for dev in _load().get("devices", []):
        if hmac.compare_digest(dev.get("token_sha256", ""), want):
            _touch(dev["id"])
            return dev
    return None


def _touch(dev_id: str) -> None:
    """Record when a device was last used — at most every ten minutes, so a
    remote being pressed does not rewrite the file on every button."""
    now = time.time()
    if now - _seen_write.get(dev_id, 0) < 600:
        return
    with _lock:
        _seen_write[dev_id] = now
        d = _load()
        for dev in d.get("devices", []):
            if dev.get("id") == dev_id:
                dev["last_seen"] = time.strftime("%Y-%m-%d %H:%M")
        _save(d)


def devices() -> List[Dict[str, Any]]:
    return [{k: v for k, v in dev.items() if k != "token_sha256"}
            for dev in _load().get("devices", [])]


def revoke(dev_id: str) -> bool:
    with _lock:
        d = _load()
        before = len(d.get("devices", []))
        d["devices"] = [x for x in d.get("devices", []) if x.get("id") != dev_id]
        _save(d)
        return len(d["devices"]) < before


# --- what may be reached how ---------------------------------------------

# Always reachable: the login page itself and what it needs, the pairing
# claim, and the probe the Android app uses to find stations on the network.
OPEN_PATHS = ("/login", "/api/auth/login", "/api/auth/status", "/api/auth/pair/claim",
              "/pair", "/static/", "/favicon.ico", "/api/control/mode",
              "/remote.webmanifest")

# What a paired remote may reach: its page and the requests it makes.
DEVICE_PATHS = ("/remote", "/api/remote/", "/api/epg/search")


# What a paired device may reach besides: the Remote viewer's picture and its
# buttons, for the Fire TV app (android/firetv). Not its settings, and not with
# the ?k= key, which sits in the address of a page.
VIEWER_PATHS = ("/api/viewer/live.mp4", "/api/viewer/status", "/api/viewer/key")


# What the house's own key may reach: a paired remote's paths, and the channel
# list to read. Home Assistant asks for nothing else.
HOUSE_READS = ("/api/channels",)


def _under(path: str, prefixes) -> bool:
    return any(path == p.rstrip("/") or path.startswith(p) for p in prefixes)


def is_open(path: str) -> bool:
    return _under(path, OPEN_PATHS)


def device_may(path: str) -> bool:
    return _under(path, DEVICE_PATHS)


def viewer_may(path: str) -> bool:
    return path in VIEWER_PATHS


def house_may(path: str, method: str = "GET") -> bool:
    return device_may(path) or (method in ("GET", "HEAD") and path in HOUSE_READS)


# --- let in without a login: Home Assistant, and embedded remotes -----------
# config/auth.json may hold:
#   allow_ips          addresses let in like the Pi itself. Home Assistant
#                      reaches this Pi through its own router, so its calls
#                      arrive from that router's address.
#   remote_key_sha256  SHA-256 of a key the remote page carries as ?k=... when
#                      it is embedded in an HA dashboard: a browser will not
#                      send the device cookie into a page embedded from another
#                      address. The key opens only what a paired remote may
#                      reach (DEVICE_PATHS).
#   house_key_sha256   SHA-256 of Home Assistant's own key, sent as the header
#                      X-Station-Key. With it allow_ips can be emptied: that
#                      address is a router, so everything behind it was let in
#                      to the whole panel, not only Home Assistant.

def trusted(addr: Optional[str]) -> bool:
    return bool(addr) and addr in (_load().get("allow_ips") or [])


def remote_key_ok(key: Optional[str]) -> bool:
    want = _load().get("remote_key_sha256")
    return bool(want and key) and hmac.compare_digest(_hash_token(key), want)


def new_remote_key() -> str:
    """Make a new remote key (the old one stops working) and return it."""
    key = secrets.token_urlsafe(24)
    with _lock:
        d = _load()
        d["remote_key_sha256"] = _hash_token(key)
        _save(d)
    return key


def house_key_ok(key: Optional[str]) -> bool:
    want = _load().get("house_key_sha256")
    return bool(want and key) and hmac.compare_digest(_hash_token(key), want)


def new_house_key() -> str:
    """Make a new key for Home Assistant (the old one stops working) and return it."""
    key = secrets.token_urlsafe(24)
    with _lock:
        d = _load()
        d["house_key_sha256"] = _hash_token(key)
        _save(d)
    return key


def set_allow_ips(ips: List[str]) -> None:
    with _lock:
        d = _load()
        d["allow_ips"] = list(ips)
        _save(d)
