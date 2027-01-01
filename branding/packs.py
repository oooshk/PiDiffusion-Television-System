"""Ready-made station branding that comes with the code: a logo, idents, break
bumpers, a start-up, a closedown and a trailer look, put on ONE channel by asking.

Never applied by itself, and never to a channel nobody named: another station's
mark must not turn up on air (see station_identity.DEFAULT_LOGO). What the channel
had is kept: its own designs and sequences stay in their lists, only no longer
used at the moments the pack takes over, and every settings file changed is first
copied to <name>.prepack-<time> beside it.

A pack is a package in this folder with a `pack` module: LABEL, ABOUT, NAME, KIND,
FILMS, MUSIC, pictures(folder, name, kind), designs(files), sequences(files, ids),
RULES, TEXT, TEXT_LOOK and TEXT_SET.
"""
from __future__ import annotations

import importlib
import json
import logging
import os
import re
import shutil
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

PACKS = ("channel_coast", "matinee", "whizzbang", "limelight", "nightwave", "pdnn", "pdsn")
STORE = Path("graphics/packs")
# Shown on the page before a pack is chosen (scripts/draw_brand_previews.py).
CARDS = {"clock": "Clock", "day1": "Start-up", "next": "Coming up next", "lineup": "Evening line-up", "days": "Weather", "trailer": "Trailer"}
_CHANGED = ("graphics_config.json", "producer_templates.json", "saved_sequences.json", "advert_rules.json", "teletext_config.json")
_lock = threading.Lock()
_state: Dict[str, Any] = {"running": False}


def _pack(pack_id: str):
    if pack_id not in PACKS:
        raise ValueError("there is no such branding")
    return importlib.import_module(f"branding.{pack_id}.pack")


def available() -> List[Dict[str, str]]:
    return [{"id": p, "label": m.LABEL, "about": m.ABOUT, "name": m.NAME, "kind": m.KIND, "text": {"look": m.TEXT_LOOK, "set": m.TEXT_SET, "name": m.TEXT}, "genre": m.GENRE, "short": m.SHORT, "format": m.FORMAT,
             "announcer": getattr(m, "ANNOUNCER", None),
             "films": [{"what": w, "title": t} for w, (t, _s) in m.FILMS.items()],
             "music": [{"what": w, "title": f"{w.title()} music".replace("Startup", "Start-up")} for w in m.MUSIC],
             "cards": [{"what": w, "title": t} for w, t in CARDS.items()]}
            for p in PACKS for m in (_pack(p),)]


def sample(pack_id: str, what: str) -> Path:
    """A ready-made film or tune, for the page to play. ValueError if there is none."""
    pack = _pack(pack_id)
    suffix = ".mp4" if what in pack.FILMS else ".m4a" if what in pack.MUSIC else None
    f = Path(pack.__file__).resolve().parent / "ready" / f"{what}{suffix}"
    if suffix is None or not f.exists():
        raise ValueError("there is nothing like that to show")
    return f


def state() -> Dict[str, Any]:
    return dict(_state)


def _write(path: Path, what: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(json.dumps(what, indent=2))
    os.replace(tmp, path)


def _read(filename: str, other: Any) -> Any:
    import channels
    try:
        return json.loads(Path(channels.config_path(filename)).read_text())
    except (OSError, ValueError):
        return other


def _keep(stamp: str) -> None:
    """A copy of every settings file that is about to change."""
    import channels
    for f in _CHANGED:
        now, mine = Path(channels.config_path(f)), Path(channels.config_write_path(f))
        if now.exists():
            mine.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(now, mine.with_name(f"{mine.name}.prepack-{stamp}"))


def _home(kind: str, channel: Dict[str, Any]) -> Optional[Path]:
    """The channel's OWN folder in the `idents` or `bumpers` library, if it has
    one: films put there are also found by whatever draws an ident at random. A
    folder shared with another channel will not do, or its idents would go out there."""
    import channels
    folder = channel["id"]
    if folder not in (channel.get("folders") or {}).get(kind, []):
        return None
    for s in (channels._load_media_sources() or {}).get("sources", []):
        if s.get("name") == kind and s.get("enabled", True) and s.get("path"):
            home = Path(s["path"]) / folder
            try:
                return home if home.is_dir() and os.access(home, os.W_OK) else None
            except OSError:
                return None
    return None


def _made(pack_id: str, what: str, out: Path, name: str, kind: str) -> None:
    """One film or tune at `out`: the ready-made one, or drawn with its own name."""
    pack = _pack(pack_id)
    ready = Path(pack.__file__).parent / "ready" / (what + out.suffix)
    out.parent.mkdir(parents=True, exist_ok=True)
    if ready.exists() and (what in pack.MUSIC or (name, kind) == (pack.NAME, pack.KIND)):
        part = out.with_name(".part-" + out.name)
        shutil.copyfile(ready, part)
        part.replace(out)
        return
    from promo_reels import _run                        # politely, behind whatever is on air
    r = _run([sys.executable, "-m", "branding.make",
              json.dumps({"pack": pack_id, "what": what, "out": str(out), "name": name, "kind": kind})], 5400)
    if r.returncode != 0 or not out.exists():
        raise RuntimeError(f"the {what} could not be made: {(r.stderr or '')[-300:]}")


def _put_by(sequences: List[Dict[str, Any]], now: set, folder: Path) -> None:
    """Films made for this channel under a name it no longer has. In its ident folder
    they would still be drawn at random, so they go into `folder`/earlier instead."""
    films = set()
    for path in {str(x["path"]) for s in sequences for x in s.get("steps") or [] if x.get("path")} - now:
        for title in _titles():
            if path.endswith(f" - {title}.mp4"):            # and the rest made with it, used by no sequence
                films |= {Path(path[:-len(f"{title}.mp4")] + f"{t}.mp4") for t in _titles()}
    for film in sorted(f for f in films if str(f) not in now and f.is_file()):
        try:
            (folder / "earlier").mkdir(parents=True, exist_ok=True)
            shutil.move(str(film), str(folder / "earlier" / film.name))
        except OSError as e:
            logger.warning("The earlier film %s could not be put by: %s", film.name, e)


def _titles() -> List[str]:
    from .kit import TITLES
    return [t for t, _sort in TITLES.values()]


def apply(pack_id: str, number: int, name: str = "", kind: Optional[str] = None, step=lambda text: None) -> Dict[str, Any]:
    """Put the pack on channel `number`. With `name`, everything is drawn with that
    name instead of the pack's own; `kind` is the small line under it."""
    import channels
    import producer
    import saved_sequences
    pack = _pack(pack_id)
    channel = channels.get(number)
    if not channel:
        raise ValueError(f"there is no channel {number}")
    name = re.sub(r"\s+", " ", name or "").strip()[:32] or pack.NAME
    name = pack.NAME if name.upper() == pack.NAME else name
    kind = pack.KIND if kind is None else re.sub(r"\s+", " ", kind).strip()[:40]
    with channels.scoped(number):
        folder = STORE / pack_id / channel["id"]
        text_before = _read("teletext_config.json", {})
        step("Drawing the logo")
        files = {k: str(v.resolve()) for k, v in pack.pictures(folder, name, kind).items()}
        for n, (what, (title, sort)) in enumerate(pack.FILMS.items(), 1):
            step(f"Making the films, {n} of {len(pack.FILMS)}: {title.lower()}")
            home = (_home(sort, channel) if sort else None) or folder
            out = home / f"{_filed(name)} - {title}.mp4"
            _made(pack_id, what, out, name, kind)
            files[what] = str(out.resolve())
        for what in pack.MUSIC:
            step("Making the music")
            out = folder / f"{what}.m4a"
            _made(pack_id, what, out, name, kind)
            files[what] = str(out.resolve())

        # Nothing on the channel has changed until here.
        _keep(datetime.now().strftime("%Y%m%d-%H%M%S"))
        g = _read("graphics_config.json", {})
        g.update({"channel_name": _shown(name), "station_logo": files["logo"],
                  "dog_image": files["mark"], "dog_mode": "image", "dog_enabled": True})
        if not g.get("branding"):           # its first: the goodnight is one big logo already
            g["dog_hide_closedown"] = True
        g.update(getattr(pack, "SCREEN", {}))
        g["branding"] = {"pack": pack_id, "name": g["channel_name"], "kind": kind}
        if name == pack.NAME:
            g["channel_short"] = pack.SHORT
        _write(Path(channels.config_write_path("graphics_config.json")), g)

        designs = pack.designs(files)
        taken = {k for d in designs for k in d["kinds"]}
        old = _read("producer_templates.json", [])
        called = (pack.LABEL, *getattr(pack, "WAS", ()))
        mine = {f"{c}: {d['name']}" for d in designs for c in called}
        for t in old:                                   # two designs for one moment: the first wins
            t["kinds"] = [k for k in (t.get("kinds") or []) if k not in taken]
        _write(Path(channels.config_write_path("producer_templates.json")), [t for t in old if t.get("name") not in mine])
        ids = {}
        for n, d in enumerate(designs, 1):
            step(f"Making the designs, {n} of {len(designs)}")
            made = producer.create_producer_template(f"{pack.LABEL}: {d['name']}", d["elements"], d["background"],
                                                     d.get("hold", 5.0), d["kinds"])
            if not made:
                raise RuntimeError(f"the design {d['name']!r} could not be made")
            ids[d["key"]] = made["id"]

        step("Setting up the start-up, breaks and closedown")
        new = pack.sequences(files, ids)
        names = {f"{c}: {s['name']}" for s in new for c in called}
        moments = {m for s in new for m in s["use_at"]}
        before = _read("saved_sequences.json", [])
        kept = [s for s in before if s.get("name") not in names]
        for s in kept:
            s["use_at"] = [m for m in (s.get("use_at") or []) if m not in moments]
        _write(Path(channels.config_write_path("saved_sequences.json")), kept)
        for s in new:
            saved_sequences.save_sequence(f"{pack.LABEL}: {s['name']}", s["steps"], use_at=s["use_at"], music=s.get("music"))

        _put_by([s for s in before if s.get("name") in names], set(files.values()), folder)

        rules = _read("advert_rules.json", {})
        rules.update(pack.RULES)
        _write(Path(channels.config_write_path("advert_rules.json")), rules)
        text = _read("teletext_config.json", {})
        if text == text_before:             # otherwise it was set up while this was going on
            if name == pack.NAME:
                text["header_text"] = pack.TEXT
            text["look"] = pack.TEXT_LOOK
            if not isinstance(text.get("sections"), list):       # nobody has chosen its pages yet
                text["set"] = pack.TEXT_SET
            _write(Path(channels.config_write_path("teletext_config.json")), text)
    logger.info("Branding %s put on channel %s as %r", pack_id, number, name)
    return {"channel": number, "name": name, "designs": len(ids), "sequences": len(new)}


def on(number: int) -> Optional[Dict[str, Any]]:
    """The pack this channel has, and the name its films were made with: {pack, label,
    name, kind, channel, stale}. `stale` when the channel has since been given another."""
    import channels
    with channels.scoped(number):
        g = _read("graphics_config.json", {})
        now = str((channels.get(number) or {}).get("name") or "").strip()
        for s in _read("saved_sequences.json", []):
            pack_id = next((p for p in PACKS for m in (_pack(p),) for c in (m.LABEL, *getattr(m, "WAS", ()))
                            if s.get("use_at") and str(s.get("name")).startswith(f"{c}: ")), None)
            for f in (Path(str(x["path"])) for x in s.get("steps") or [] if pack_id and x.get("path")):
                end = next((f" - {t}.mp4" for t in _titles() if f.name.endswith(f" - {t}.mp4")), None)
                if end:
                    noted, made = g.get("branding") or {}, f.name[:-len(end)]
                    noted = noted if noted.get("pack") == pack_id else {}
                    return {"pack": pack_id, "label": _pack(pack_id).LABEL, "name": made, "kind": noted.get("kind", _pack(pack_id).KIND),
                            "own": now.upper() == _pack(pack_id).NAME, "channel": now, "stale": bool(now) and _filed(now).casefold() != made.casefold()}
    return None


def _filed(name: str) -> str:
    return _shown(name).replace("/", "-")


def _shown(name: str) -> str:
    """As it is written and said: Limelight for LIMELIGHT, but PDNN and TVS are initials."""
    return name.title() if name.isupper() and len(name) > 4 else name


def rename(number: int, name: str = "", step=lambda text: None) -> Dict[str, Any]:
    """Draw the channel's pack again with the name the channel has now (or `name`): its
    logo, stills, films and cards. Its designs and sequences are left as they are, changed or
    not, but for which films they play."""
    import channels
    import producer
    have = on(number)
    if not have:
        raise ValueError("this channel has no ready-made branding")
    pack_id, pack, channel = have["pack"], _pack(have["pack"]), channels.get(number)
    name = re.sub(r"\s+", " ", name or have["channel"]).strip()[:32]
    name = pack.NAME if name.upper() == pack.NAME else name
    shown = _shown(name)
    with channels.scoped(number):
        folder, films = STORE / pack_id / channel["id"], {}
        for n, (what, (title, sort)) in enumerate(pack.FILMS.items(), 1):
            step(f"Making the films, {n} of {len(pack.FILMS)}: {title.lower()}")
            out = ((_home(sort, channel) if sort else None) or folder) / f"{_filed(name)} - {title}.mp4"
            _made(pack_id, what, out, name, have["kind"])
            films[title] = str(out.resolve())
        step("Drawing the logo")
        pack.pictures(folder, name, have["kind"])

        _keep(datetime.now().strftime("%Y%m%d-%H%M%S"))
        before = _read("saved_sequences.json", [])
        after = json.loads(json.dumps(before))
        for x in (x for s in after for x in s.get("steps") or []):
            for title, film in films.items():
                if str(x.get("path") or "").endswith(f"/{have['name']} - {title}.mp4"):
                    x["path"] = film
        _write(Path(channels.config_write_path("saved_sequences.json")), after)
        g = _read("graphics_config.json", {})
        if str(g.get("channel_name") or "").casefold() in ("", have["name"].casefold()):
            g["channel_name"], g["channel_short"] = shown, pack.SHORT if name == pack.NAME else shown
        g["branding"] = {"pack": pack_id, "name": shown, "kind": have["kind"]}
        _write(Path(channels.config_write_path("graphics_config.json")), g)
        step("Drawing its cards with the new name")
        producer.draw_again()
        old = [str(x.get("path") or "") for s in before for x in s.get("steps") or []]
        _put_by([{"steps": [{"path": p} for p in old for t in films if p.endswith(f"/{have['name']} - {t}.mp4")]}], set(films.values()), folder)
    logger.info("Branding %s on channel %s drawn again as %r (was %r)", pack_id, number, shown, have["name"])
    return {"channel": number, "name": shown, "renamed": True}


def start(pack_id: str, number: int, name: str = "", kind: Optional[str] = None, after=lambda: None, again: bool = False) -> bool:
    """apply(), in the background, then `after`. False if one is being put on already.
    `again`: rename(), for the pack the channel has."""
    _pack(pack_id)
    with _lock:
        if _state.get("running"):
            return False
        _state.clear()
        _state.update(running=True, channel=number, step="Starting")

    def work():
        try:
            say = lambda s: _state.update(step=s)       # noqa: E731
            done = rename(number, name, step=say) if again else apply(pack_id, number, name, kind, step=say)
            after()
            _state.update(done=done, step="")
        except Exception as e:  # noqa: BLE001 - told on the page
            logger.exception("Branding %s could not be put on channel %s", pack_id, number)
            _state.update(error=str(e), step="")
        finally:
            _state["running"] = False
    threading.Thread(target=work, daemon=True, name="branding-pack").start()
    return True
