"""The test "Programme" and "Advert": what a station shows before its owner has added
anything of their own.

Every new channel starts on a week of them (first_week.py), and a week built from
the library takes their place. Stations set up before January 2027 may have them as
library entries; there, choosing a real folder of the same kind takes the clip's
place (step_aside)."""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

HOME = Path("media/default-station")
# What the clip stands in for -> the library entry it uses, its file, how long it runs.
STAND_INS = {"program": ("programs", "Programmes/Programme/Programme.mp4", 26 * 60),
             "advert": ("adverts", "Adverts/Advert.mp4", None)}
# Minutes from one programme to the next, and how often the advert is shown in the
# middle of one and between two: seven in the half hour, inside the style's 7 minutes
# of adverts an hour.
_SLOT, _IN_BREAK, _BETWEEN = 30, 4, 3
_SAME = {"programs": "program", "programme": "program", "programmes": "program", "adverts": "advert"}
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")


def kind_of(source: Dict[str, Any]) -> str:
    t = str(source.get("type") or "").lower()
    return _SAME.get(t, t)


def is_stand_in(source: Dict[str, Any]) -> bool:
    """Is this library entry one of the two clips, rather than the owner's own?"""
    path = str(source.get("path") or "")
    return bool(path) and (HOME.resolve() == Path(path) or HOME.resolve() in Path(path).parents)


def make_clip(ready: Path, out: Path, secs: Optional[int]) -> None:
    """`out`, if it is not there: `ready` as it is, or gone round for `secs`."""
    if out.exists():
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    part = out.with_name(".part-" + out.name)
    if secs is None:
        shutil.copyfile(ready, part)
    else:
        r = subprocess.run(["ffmpeg", "-v", "error", "-y", "-stream_loop", "-1", "-i", str(ready), "-t", str(secs),
                            "-c", "copy", "-movflags", "+faststart", str(part)],
                           capture_output=True, text=True, timeout=1800)
        if r.returncode != 0:
            part.unlink(missing_ok=True)
            raise RuntimeError(f"the stand-in programme could not be made: {(r.stderr or '')[-300:]}")
    part.replace(out)


def step_aside(scanner, new: Dict[str, Any]) -> Optional[str]:
    """The owner is adding a folder of their own. If a clip holds the place of that
    kind, the folder takes over its library entry: adverts and programmes are looked
    for under the entry's name. Returns that name, or None if no clip is in the way."""
    if is_stand_in(new) or not new.get("path"):
        return None
    for name, src in list(scanner.sources.items()):
        if is_stand_in(src) and kind_of(src) == kind_of(new):
            scanner.update_source(name, {k: v for k, v in new.items() if k != "name"})
            scanner.update_sources()
            logger.info("Default station: %s takes the place of the stand-in %s", new["path"], kind_of(new))
            return name
    return None


def _week(programme: Path = HOME / STAND_INS["program"][1], advert: Path = HOME / STAND_INS["advert"][1],
          source: str = STAND_INS["program"][0]) -> Dict[str, List[Dict[str, Any]]]:
    """"Programme" on every hour and half hour of the style's broadcast day, with
    "Advert" in each break, then closedown. Laid out here and not by the schedule
    builder, which rightly will not repeat one advert or one programme all day, and
    so leaves the breaks empty and the evening short."""
    import auto_schedule
    cfg = auto_schedule.load_auto_generate_config()
    hours = auto_schedule.per_day_hours_tuples(cfg) or {}
    secs = STAND_INS["program"][2]
    programme, advert = str(Path(programme).resolve()), str(Path(advert).resolve())

    def clock(at: int) -> str:                       # an evening can run on past midnight
        return f"{at // 60 % 24:02d}:{at % 60:02d}"
    import channel_share
    import channels
    me, opens, ends = channels.editing_number(), {}, {}
    for day in _DAYS:
        opens[day], ends[day] = (round(h * 60) for h in channel_share.hours(
            me, day, hours.get(day) or (cfg.get("start_hour", 9), cfg.get("end_hour", 24))))
        if ends[day] <= opens[day]:                  # "12 to 1": it closes after midnight
            ends[day] += 24 * 60
    week: Dict[str, List[Dict[str, Any]]] = {}
    for i, day in enumerate(_DAYS):
        # The goodnight belongs to the evening it ends, and holds until the next
        # morning's opening: the last half hour is its own.
        opening = opens[_DAYS[(i + 1) % 7]]
        always = ends[day] >= 24 * 60 + opening      # round the clock: no goodnight
        shut = 24 * 60 + opening if always else ends[day] - _SLOT
        slots = [{"time": clock(at), "duration": _SLOT, "type": "programs", "source": source,
                  "media": programme, "title": "Programme",
                  "break_plan": [{"at": secs / 2, "target": 27.0 * _IN_BREAK, "adverts": [advert] * _IN_BREAK}],
                  "junction_adverts": [advert] * _BETWEEN} for at in range(opens[day], shut, _SLOT)]
        away = channel_share.away(me, day, opens[day], shut)
        for a, b, who in away:                       # another station has the number
            slots = [s for s in slots if s.get("away") or not a - _SLOT < _at(s, opens[day]) < b]
            slots.append({"time": clock(a), "duration": b - a, "type": "closedown", "anchor": "away",
                          "title": (channels.get(who) or {}).get("name") or f"Channel {who}",
                          "away": {"number": who, "from": a, "at": a, "to": b}})
        slots.sort(key=lambda s: _at(s, opens[day]))
        if not always:
            slots.append({"time": clock(shut), "duration": 24 * 60 - shut + opening,
                          "type": "closedown", "title": "Closedown"})
        week[day] = slots
    return week


def _at(slot: Dict[str, Any], opens: int) -> int:
    """A slot's start in minutes of its own day, which the small hours after it are part of."""
    h, m = slot["time"].split(":")
    at = int(h) * 60 + int(m)
    return at + 1440 if at < opens else at


def lay_out_again(number: int) -> bool:
    """A week that is all stand-ins, made again for the hours a station now has. False
    if it isn't such a week: anything of the operator's own is left alone."""
    import channels
    from scheduler import ScheduleManager
    path = channels.own_config_path("schedule.json", number)
    try:
        shows = [s for d in json.loads(path.read_text()).values() for s in d if s.get("type") != "closedown"]
    except (OSError, ValueError, AttributeError):
        return False
    if not shows or not all(is_stand_in({"path": s.get("media") or ""}) for s in shows):
        return False
    with channels.scoped(number):
        advert = next((a for s in shows for a in s.get("junction_adverts") or []), HOME / STAND_INS["advert"][1])
        week = _week(Path(shows[0]["media"]), Path(advert), source=shows[0].get("source") or "")
        manager = ScheduleManager(str(path))
        return all(manager.update_day_schedule(day, week[day], weekly=True) for day in _DAYS)
