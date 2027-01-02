"""Two or more stations on one channel number, by the hour or by the day.

As the satellites did (a children's channel until six, another until two in the
morning) and as ITV did (Thames until Friday teatime, then London Weekend until
Monday morning; TV-am from 06:25 to 09:25 every day).

Each is an ordinary station with its own brand, schedule, adverts, announcer and
teletext. The one whose number it is, the host, has it whenever nobody else does.
The others say when they have it, in channels.json:

  "shares": {"with": "<the host's id>", "goodbye": true, "times": [
      {"days": ["monday", ...], "from": "18:00", "to": "02:00"},
      {"from_day": "friday", "from": "17:15", "to_day": "monday", "to": "06:00"}]}

A guest keeps its own number, out of the way, and has it back when it stops sharing.

A turn that begins while its station is still shut is left until shortly before its
first programme: whoever was on last stays closed down until then, rather than handing
over one goodnight to another.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
DAY, WEEK = 1440, 7 * 1440
LEAST = 15                      # minutes; a shorter turn is a slip of the finger
BEFORE = timedelta(minutes=30)  # a station that opens the day has the number this long before
_PROGRAMMES = ("programs", "program", "programme", "films", "film")


# ------------------------------------------------------------------ what is kept
def _mins(text: Any) -> int:
    h, m = str(text).strip().split(":")
    h, m = int(h), int(m)
    if not (0 <= m < 60 and 0 <= h <= 24 and h * 60 + m <= DAY):
        raise ValueError
    return h * 60 + m


def _clock(m: int) -> str:
    return f"{m // 60 % 24:02d}:{m % 60:02d}"


def _time(raw: Any) -> Dict[str, Any]:
    """One of a guest's times, in the shape it is kept in. ValueError says what is wrong."""
    if not isinstance(raw, dict):
        raise ValueError("A time needs a start and an end")
    try:
        a, b = _mins(raw.get("from")), _mins(raw.get("to"))
    except ValueError:
        raise ValueError("Give the times as hours and minutes, such as 18:00") from None
    if raw.get("from_day"):
        first, last = str(raw["from_day"]).lower(), str(raw.get("to_day") or "").lower()
        if first not in DAYS or last not in DAYS:
            raise ValueError("Choose the day it starts and the day it ends")
        out = {"from_day": first, "from": _clock(a), "to_day": last, "to": _clock(b)}
        long = (DAYS.index(last) * DAY + b - DAYS.index(first) * DAY - a) % WEEK
        if not long:
            raise ValueError("It starts and ends at the same moment")
    else:
        days = [d for d in DAYS if d in {str(x).lower() for x in raw.get("days") or []}]
        if not days:
            raise ValueError("Choose at least one day")
        out = {"days": days, "from": _clock(a), "to": _clock(b)}
        long = (b - a) % DAY
        if not long:
            raise ValueError("It starts and ends at the same time. To give a station the whole day, "
                             "put it on a number of its own")
    if long < LEAST:
        raise ValueError(f"A turn is at least {LEAST} minutes")
    return out


def tidy(raw: Any) -> Optional[Dict[str, Any]]:
    """A guest's entry as read back, or None. Never raises: a bad time is dropped."""
    if not isinstance(raw, dict) or not raw.get("with"):
        return None
    times = []
    for t in raw.get("times") or []:
        try:
            times.append(_time(t))
        except (ValueError, TypeError):
            logger.warning("channels.json: a shared time makes no sense: %r", t)
    return {"with": str(raw["with"]), "goodbye": raw.get("goodbye") is not False, "times": times} if times else None


def spans(times: List[Dict[str, Any]]) -> List[Tuple[int, int]]:
    """[(start, end)] in minutes from Monday 00:00. The end may be past the week's."""
    out = []
    for t in times:
        a, b = _mins(t["from"]), _mins(t["to"])
        if t.get("from_day"):
            at = DAYS.index(t["from_day"]) * DAY + a
            out.append((at, at + (DAYS.index(t["to_day"]) * DAY + b - at) % WEEK))
        else:
            out += [(DAYS.index(d) * DAY + a, DAYS.index(d) * DAY + a + (b - a) % DAY) for d in t["days"]]
    return sorted(out)


def say(t: Dict[str, Any]) -> str:
    if t.get("from_day"):
        return f"{t['from_day'].title()} {t['from']} to {t['to_day'].title()} {t['to']}"
    days = t["days"]
    if len(days) == 7:
        who = "every day"
    elif days == list(DAYS[:5]):
        who = "Monday to Friday"
    elif days == list(DAYS[5:]):
        who = "Saturday and Sunday"
    else:
        who = ", ".join(d.title() for d in days)
    return f"{t['from']} to {t['to']}, {who}"


# ------------------------------------------------------------------ who is with whom
def _all(reg: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    import channels
    return (reg or channels.load())["channels"]


def host(number: int) -> int:
    """The number a station is found on: its own, or the one it shares."""
    chans = _all()
    me = next((c for c in chans if c["number"] == number), None)
    if me and me.get("shares"):
        return next((c["number"] for c in chans if c["id"] == me["shares"]["with"]), number)
    return number


def guests(dial: int) -> List[Dict[str, Any]]:
    chans = _all()
    me = next((c for c in chans if c["number"] == dial), None)
    return [c for c in chans if me and (c.get("shares") or {}).get("with") == me["id"]]


def shared(number: int) -> bool:
    return bool(guests(host(number)))


def dials() -> List[Dict[str, Any]]:
    """The channels there is a button for: every station but the guests."""
    return [c for c in _all() if not c.get("shares")]


def _taken(dial: int) -> List[Tuple[int, int, int]]:
    """The guests' turns, (start, end, number), each also as last week's and next's."""
    out = []
    for c in guests(dial):
        for a, b in spans(c["shares"]["times"]):
            out += [(a + w, b + w, c["number"]) for w in (-WEEK, 0, WEEK)]
    return sorted(out)


def _turn(dial: int, at: int) -> Tuple[int, int, int]:
    """(whose, from, until) at minute `at` of the week, joined up where one of a
    station's turns runs straight into its next. A whole week either way if nobody shares."""
    taken = _taken(dial)
    now = next((t for t in taken if t[0] <= at < t[1]), None)
    if now is None:
        a = max((t[1] for t in taken if t[1] <= at), default=at - WEEK)
        b = min((t[0] for t in taken if t[0] > at), default=at + WEEK)
        return dial, a, b
    a, b, who = now
    more = True
    while more:
        more = False
        for x, y, w in taken:
            if w == who and x <= b < y:
                b, more = y, True
            elif w == who and x < a <= y:
                a, more = x, True
        if b - a >= WEEK:
            break
    return who, a, b


def turn(dial: int, when: datetime) -> Tuple[int, datetime, datetime]:
    """Whose turn it is on this number, when it began and when it ends."""
    monday = (when - timedelta(days=when.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    who, a, b = _turn(dial, int((when - monday).total_seconds() // 60))
    return who, monday + timedelta(minutes=a), monday + timedelta(minutes=b)


# ------------------------------------------------------------------ who is really on
def _first(number: int, start: datetime, end: datetime) -> Optional[datetime]:
    """When a station should come on in a turn: at once if it has a programme going, and
    a little before its first if it is shut. None if it has nothing at all."""
    from playout import epg
    at = [p["start"] for p in epg.programmes_between(number, start, end)
          if p["type"] in _PROGRAMMES and p["start"] < end]
    if not at:
        return None
    return start if min(at) <= start + timedelta(minutes=10) else max(start, min(at) - BEFORE)


def on(dial: int, when: datetime) -> Tuple[int, datetime]:
    """(the station to be seen on this number, when the next one takes over)."""
    who, since, until = turn(dial, when)
    if until - since >= timedelta(minutes=WEEK):
        return who, until
    first = _first(who, since, min(until, since + timedelta(days=2)))
    if first is not None and first > when:
        before = turn(dial, since - timedelta(minutes=1))[0]
        return before, first
    then, begins, ends = turn(dial, until + timedelta(minutes=1))
    return who, _first(then, begins, min(ends, begins + timedelta(days=2))) or until


def on_now(dial: int, when: Optional[datetime] = None) -> int:
    try:
        return on(dial, when or datetime.now())[0] if guests(dial) else dial
    except Exception:  # noqa: BLE001 - a number always has somebody on it
        logger.exception("Could not tell who has channel %s", dial)
        return dial


# ------------------------------------------------------------------ for the schedule builder
def _day_of(day: str, minute: int = 0) -> int:
    return DAYS.index(day) * DAY + minute


def hours(number: int, day: str, own: Tuple[float, float]) -> Tuple[float, float]:
    """A day's hours. A guest that comes on and goes off within a day keeps the hours
    of its turn, whatever it kept on a number of its own."""
    if day not in DAYS or host(number) == number:
        return own
    mine = [(a, b) for a, b, who in _taken(host(number))
            if who == number and b - a < DAY and _day_of(day) <= a < _day_of(day) + DAY]
    if not mine:
        return own
    a, b = min(m[0] for m in mine) - _day_of(day), max(m[1] for m in mine) - _day_of(day)
    return a / 60, b / 60


def away(number: int, day: str, start: int, end: int) -> List[Tuple[int, int, int]]:
    """[(from, to, who has it)] while a station is off its number between two minutes
    of a day (past 1440 is the small hours after it)."""
    if day not in DAYS or not shared(number):
        return []
    dial, base, out = host(number), _day_of(day), []
    at = base + start
    while at < base + end:
        who, _a, b = _turn(dial, at)
        if who != number:
            out.append((at - base, min(b, base + end) - base, who))
        at = b
    return out


def open_at(number: int, day: str, minute: int) -> bool:
    """Is a station broadcasting at this minute of a day, going by the hours it keeps?"""
    import auto_schedule
    import channels
    day = DAYS[(DAYS.index(day) + minute // DAY) % 7]
    minute %= DAY
    with channels.scoped(number):
        cfg = auto_schedule.load_auto_generate_config()
    per_day = auto_schedule.per_day_hours_tuples(cfg)
    for back in (0, 1):                 # today's hours, and last night's past midnight
        d = DAYS[DAYS.index(day) - back]
        a, b = hours(number, d, per_day.get(d) or (cfg.get("start_hour", 7), cfg.get("end_hour", 24)))
        if a * 60 <= minute + back * DAY < (b if b > a else b + 24) * 60:
            return True
    return False


# ------------------------------------------------------------------ the change itself
GOODBYE_MOST = 120                      # seconds


def says_goodbye(number: int, to: int) -> bool:
    """Does this station say goodnight before `to` comes on? Kept with the guest."""
    import channels
    for n in (number, to):
        share = (channels.get(n) or {}).get("shares")
        if share:
            return share["goodbye"]
    return False


def goodbye(seq: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The part of a closedown that can be said to somebody else's opening: what comes
    before the pages or the card that see the night out."""
    out = []
    for s in (seq or {}).get("steps") or []:
        try:
            hold = float(s["hold"]) if s.get("hold") is not None else None
        except (TypeError, ValueError):
            hold = None
        if s.get("type") in ("teletext", "standby", "testcard", "closedown", "advert_break") or hold == 0:
            break
        out.append(s)
    return out


# ------------------------------------------------------------------ setting it up
def put(number: int, raw: Any) -> Dict[str, Any]:
    """Share a number, or stop: `raw` is {"with": <number>, "times", "goodbye"} or None."""
    import channels
    with channels._lock:
        reg = channels.load()
        me = next((c for c in reg["channels"] if c["number"] == number), None)
        if me is None:
            return {"error": f"No channel {number}"}
        if not raw:
            me.pop("shares", None)
        else:
            try:
                dial = int(raw.get("with"))
                to = next((c for c in reg["channels"] if c["number"] == dial), None)
                if to is None or to is me:
                    return {"error": "Choose the channel it is to share"}
                import internet_tv
                if internet_tv.on(number) or internet_tv.on(dial):
                    return {"error": "An Internet TV channel has a number to itself: there is no programme to change over at"}
                if to.get("shares"):
                    return {"error": f"{to['name']} is itself a guest on another channel"}
                if guests(number):
                    return {"error": f"{me['name']} already has {guests(number)[0]['name']} as a guest, "
                                     f"so it can't be a guest too"}
                times = [_time(t) for t in raw.get("times") or []]
            except (TypeError, ValueError) as e:
                return {"error": str(e) if isinstance(e, ValueError) and "invalid literal" not in str(e)
                        else "Choose the channel it is to share"}
            if not times:
                return {"error": "Say when it is on"}
            have = [(a, b, me["name"]) for a, b in spans(times)]
            for c in guests(dial):
                if c is not me and c["number"] != number:
                    have += [(a, b, c["name"]) for a, b in spans(c["shares"]["times"])]
            have = sorted(have + [(a + WEEK, b + WEEK, n) for a, b, n in have])
            for (a, b, n), (x, _y, m) in zip(have, have[1:]):
                if x < b:
                    what = "Two of its own times overlap" if n == m else f"{n} and {m} would both be on"
                    return {"error": f"{what} on {DAYS[x // DAY % 7].title()} at {_clock(x % DAY)}"}
            if sum(b - a for a, b, _n in have) / 2 >= WEEK:
                return {"error": f"That leaves {to['name']} no time at all"}
            me["shares"] = {"with": to["id"], "goodbye": raw.get("goodbye") is not False, "times": times}
        if not channels.save(reg):
            return {"error": "Could not save the channel registry"}
        logger.info("Channel %s %s", number, "shares %s: %s" % (
            dial, "; ".join(say(t) for t in times)) if raw else "has its own number again")
        return {"channel": channels.get(number)}


def about(number: int) -> Dict[str, Any]:
    """What the page shows of a shared number: who is on when, over the week."""
    dial = host(number)
    names = {c["number"]: c["name"] for c in _all()}
    week, at = [], 0
    while at < WEEK:
        who, _a, b = _turn(dial, at)
        week.append({"from": at, "to": min(b, WEEK), "number": who, "name": names.get(who, "")})
        at = b
    now = on_now(dial)
    out = {"dial": dial, "on": now, "on_name": names.get(now, ""), "week": week,
           "stations": [{"number": dial, "name": names.get(dial, ""), "host": True}] + [
               {"number": c["number"], "name": c["name"], "goodbye": c["shares"]["goodbye"],
                "times": c["shares"]["times"], "say": [say(t) for t in c["shares"]["times"]]} for c in guests(dial)]}
    for s in out["stations"]:
        s["clash"] = _clash(s["number"])
    try:
        out["next"] = on(dial, datetime.now())[1].isoformat() if len(out["stations"]) > 1 else None
    except Exception:  # noqa: BLE001
        out["next"] = None
    return out


def _clash(number: int) -> int:
    """How many of its listed programmes begin while somebody else has the number:
    made before it was shared, and never to be seen."""
    import channels
    from direct_playout import _slot_secs, _split_broadcast_day
    if not shared(number):
        return 0
    try:
        week = json.loads(channels.config_path("schedule.json", number).read_text())
    except (OSError, ValueError):
        return 0
    n, dial = 0, host(number)
    for day in DAYS:
        head, tail = _split_broadcast_day([s for s in week.get(day) or [] if not s.get("disabled")])
        for slots, on_day in ((head, 0), (tail, DAY)):
            n += sum(s.get("type") in _PROGRAMMES
                     and _turn(dial, (_day_of(day) + on_day + _slot_secs(s) // 60) % WEEK)[0] != number for s in slots)
    return n


def listings(dial: int, start: datetime, end: datetime) -> List[Dict[str, Any]]:
    """What is on this NUMBER between two times: each station's own programmes in its
    own turns, every one saying whose it is."""
    from playout import epg
    out: List[Dict[str, Any]] = []
    for number in [dial] + [c["number"] for c in guests(dial)]:
        for p in epg.programmes_between(number, start, end):
            who, since, until = turn(dial, p["start"])
            if p["type"] in _PROGRAMMES:
                if who == number:
                    out.append({**p, "channel": number})
                elif turn(dial, p["end"] - timedelta(minutes=1))[0] == number and p["end"] > until:
                    out.append({**p, "start": until, "channel": number})    # joined part-way through
    out.sort(key=lambda p: p["start"])
    for p, after in zip(out, out[1:]):
        p["end"] = min(p["end"], after["start"])
    out = [p for p in out if p["end"] > p["start"]]
    # Between them, and before the first and after the last: shut, whoever's turn it is.
    full, at = [], start
    for p in out + [None]:
        to = p["start"] if p else end
        if to - at >= timedelta(minutes=10):
            full.append({"start": at, "end": to, "title": "Closedown", "type": "closedown", "media": None,
                         "channel": on_now(dial, at + timedelta(minutes=1))})
        if p:
            full.append(p)
            at = max(at, p["end"])
    return full
