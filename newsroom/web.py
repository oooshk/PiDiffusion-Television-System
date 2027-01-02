"""The News page (static/news.js): what it reads and changes. Every request is about the
channel being worked on, as everywhere else in the app."""
from __future__ import annotations

import hashlib
import io
import re
from datetime import datetime
from pathlib import Path

from flask import Blueprint, jsonify, request, send_file

from . import carry, desk, looks, studio, wheel

news_bp = Blueprint("news", __name__)
PICTURES = Path("graphics/news")


def _number() -> int:
    import channels
    return channels.editing_number()


def _pictures(number: int) -> Path:
    return PICTURES / f"ch{number}"


@news_bp.route("/api/news", methods=["GET", "POST"])
def news():
    """All the page shows; a POST first saves whichever settings are sent."""
    number = _number()
    if request.method == "POST":
        try:
            asked = request.get_json(silent=True) or {}
            for r in (asked.get("reports") or {}).get("items") or []:
                if not _playable(str((r or {}).get("path") or "")):
                    raise ValueError(f"{Path(str((r or {}).get('path'))).name} can't be found.")
            where = str((asked.get("reports") or {}).get("folder") or "").strip()
            if where and not Path(where).is_dir():
                raise ValueError(f"The folder {where} can't be found.")
            feeds = [s["feeds"] for s in desk.load(number)["sections"] if s["on"]]
            new = desk.save(asked, number)
            if asked.get("enabled") is True:
                desk.share_writer(number)
            if new["enabled"] and any(f not in feeds for f in (s["feeds"] for s in new["sections"] if s["on"])):
                studio.ask(number)                          # there is something to see as soon as it answers
        except (ValueError, TypeError, AttributeError) as e:
            return jsonify({"error": str(e) or "That could not be understood."}), 400
    return jsonify(_all(number))


def _playable(path: str) -> bool:
    return Path(path).suffix.lower() in wheel.FILMS and Path(path).is_file()


def _all(number: int) -> dict:
    import channels
    import script_writers
    import teletext_sections
    import voiceover_config
    cfg, have = desk.load(number), desk.stories(number)
    going = studio.order(number, cfg)
    at = {s["id"]: i for i, s in enumerate(going)}
    titles = {s["id"]: s["title"] for s in cfg["sections"]}
    rows = going + [{**s, "section_title": titles.get(s["section"], "")} for s in have["items"] if s["id"] not in at]
    now, slots = datetime.now(), []
    eds = studio.editions(number)
    for s in wheel.news_slots(number, now)[:3]:
        ed = next((e for e in eds if e["at"] == studio.stem(s["at"])), None)
        slots.append({"at": s["at"].strftime("%H:%M"), "day": s["at"].strftime("%A"), "ready": bool(ed), "rows": ed["rows"] if ed else []})
    writing = voiceover_config.load_voiceover_config().get("script_generation") or {}
    voices = voiceover_config.list_available_voices()
    return {
        "channel": number, "name": (channels.get(number) or {}).get("name", ""), "on_air": channels.current_number() == number, "settings": cfg, "gathered": have["at"],
        "stories": [{"id": s["id"], "title": s["title"], "text": s.get("text", ""), "section": s["section"], "section_title": s["section_title"], "source": s.get("source", ""), "link": s.get("link", ""),
                     "own": s["id"].startswith("own-"), "hidden": s["id"] in cfg["hidden"], "top": s["id"] in cfg["top"], "running": s["id"] in at, "filmed": bool(studio.made(number, s)),
                     "script": {k: s["script"].get(k) for k in ("head", "facts", "read", "by")} if s.get("script") else None} for s in rows],
        "work": studio.state(number), "slots": slots, "latest": eds[0] if eds else None,
        "voices": [{"id": v["id"], "label": v.get("label") or v["id"], "quick": p == "piper"} for p in ("piper", "kokoro") for v in voices.get(p, [])],
        "reading": [w["id"] for w in studio.newsreaders(cfg)],
        "writer": script_writers.any_for(writing),
        "suggest": [dict(f) for f in teletext_sections.FEEDS],
        "week": any(s.get("news") for s in wheel._slots(number, now)),
        "sports": (desk.sports_channel() or {}).get("name", "") if desk.look(number) == looks.NEWS else "",
        "news": next((c["name"] for c in channels.list_channels() if c["number"] != number and desk.on(c["number"]) and desk.look(c["number"]) == looks.NEWS), "") if desk.look(number) == looks.SPORT else "",
        "sister": desk.sister(number) is not None,
        "carried": [{"channel": (channels.get(x["number"]) or {}).get("name", ""), "title": x["slot"]["title"], "day": x["at"].strftime("%A"), "at": x["at"].strftime("%H:%M"), "minutes": x["slot"]["carries"].get("minutes")}
                    for x in carry.coming(number, now, 24)],
    }


@news_bp.route("/api/news/reports-folder")
def reports_folder():
    """What is in the folder the special reports come from, or would be: ?path="""
    where = request.args.get("path") or ""
    if not Path(where).is_dir():
        return jsonify({"error": "That folder can't be found."}), 404
    films = wheel.folder(where)
    return jsonify({"count": len(films), "titles": [f["title"] for f in films[:60]]})


@news_bp.route("/api/news/refresh", methods=["POST"])
def refresh():
    """Ask the feeds now, rather than when it is time, whatever the newsroom is doing."""
    studio.ask(_number())
    return jsonify({"ok": True})


@news_bp.route("/api/news/clear", methods=["POST"])
def clear():
    """Throw out all the news there is, and ask the feeds for more."""
    if (request.get_json(silent=True) or {}).get("sure") is not True:
        return jsonify({"error": "Nothing was cleared out: it was not confirmed."}), 400
    number = _number()
    gone = studio.clear(number)
    studio.ask(number)
    studio.off_the_screen(number)
    return jsonify({"ok": True, "films": gone})


@news_bp.route("/api/news/story/<sid>", methods=["POST"])
def story(sid):
    """{"hidden": bool} or {"top": bool} of one story."""
    number, asked = _number(), request.get_json(silent=True) or {}
    cfg = desk.load(number)
    change = {}
    for k in ("hidden", "top"):
        if k in asked:
            change[k] = [i for i in cfg[k] if i != sid] + ([sid] if asked[k] else [])
    if asked.get("hidden"):
        change["top"] = [i for i in cfg["top"] if i != sid]
    desk.save(change, number)
    return jsonify(_all(number))


@news_bp.route("/api/news/story/<sid>/still.jpg")
def still(sid):
    """A story as it looks, whether or not it has been filmed yet."""
    number = _number()
    cfg = desk.load(number)
    titles = {s["id"]: s["title"] for s in cfg["sections"]}
    s = next((x for x in studio.order(number, cfg) + desk.stories(number)["items"] if x["id"] == sid), None)
    if not s:
        return jsonify({"error": "That story has gone."}), 404
    from . import pages
    script = s.get("script") or desk.plain(s)
    spec = {"kind": "story", "secs": 12, "section": s.get("section_title") or titles.get(s["section"], "NEWS"), "head": script["head"], "facts": script["facts"],
            "text": "" if script["facts"] else s.get("text", "")[:260], "picture": studio.picture(number, s.get("picture") or ""), "source": s.get("source") or "", **studio._name(number)}
    return _jpeg(pages.still(spec))


def _jpeg(im):
    out = io.BytesIO()
    im.convert("RGB").save(out, "JPEG", quality=85)
    out.seek(0)
    return send_file(out, mimetype="image/jpeg", max_age=0)


@news_bp.route("/api/news/own", methods=["POST"])
@news_bp.route("/api/news/own/<sid>", methods=["DELETE"])
def own(sid=""):
    number = _number()
    if request.method == "DELETE":
        if not desk.drop_own(sid, number):
            return jsonify({"error": "That story has gone already."}), 404
        return jsonify(_all(number))
    asked = request.get_json(silent=True) or {}
    pic = str(asked.get("picture") or "")
    if pic:                                                 # only one that was sent here
        pic = str(_pictures(number) / Path(pic).name)
        if not Path(pic).is_file():
            return jsonify({"error": "That picture is not here any more. Choose it again."}), 400
    try:
        desk.add_own({**asked, "picture": pic}, number)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    return jsonify(_all(number))


@news_bp.route("/api/news/picture", methods=["POST"])
def picture():
    """A picture for a story of one's own. Returns the name to save with it."""
    from PIL import Image
    f = request.files.get("file")
    data = f.read(15_000_001) if f else b""
    if not data or len(data) > 15_000_000:
        return jsonify({"error": "Choose a picture of up to 15 MB."}), 400
    try:
        im = Image.open(io.BytesIO(data))
        if im.width * im.height > 60_000_000:
            return jsonify({"error": "That picture is too large."}), 400
        im = im.convert("RGB")
    except Exception:  # noqa: BLE001
        return jsonify({"error": "That is not a picture this can read."}), 400
    im.thumbnail((1400, 1400))
    folder = _pictures(_number())
    folder.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha1(data).hexdigest()[:20] + ".jpg"
    im.save(folder / name, "JPEG", quality=90)
    return jsonify({"picture": name})


@news_bp.route("/api/news/picture/<name>")
def picture_back(name):
    f = _pictures(_number()) / name
    if not re.fullmatch(r"[0-9a-f]{20}\.jpg", name) or not f.is_file():
        return jsonify({"error": "No such picture"}), 404
    return send_file(f.resolve(), mimetype="image/jpeg")
