"""The weather on the news: the towns on its map, today's and tomorrow's, and what is said."""
from __future__ import annotations

import logging
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

_KEPT = 1800
_cache: Dict[Any, Any] = {}


def forecast(towns: List[Dict[str, Any]], fetch=None) -> List[Dict[str, Any]]:
    """[{name, lat, lon, days: [{high, low, code, wind, rain}] * 3}], without the towns
    there is no forecast for. Kept half an hour, and the last one when the service is down."""
    import requests
    from teletext_feeds import WEATHER_URL
    key = repr([(t["name"], t["lat"], t["lon"]) for t in towns])
    have = _cache.get(key)
    if have and time.time() - have[0] < _KEPT:
        return have[1]
    if not towns:
        return []
    try:
        ask = fetch or (lambda p: requests.get(WEATHER_URL, params=p, timeout=10).json())
        got = ask({"latitude": ",".join(str(t["lat"]) for t in towns), "longitude": ",".join(str(t["lon"]) for t in towns),
                   "daily": "temperature_2m_max,temperature_2m_min,weather_code,wind_speed_10m_max,precipitation_probability_max",
                   "timezone": "auto", "forecast_days": 3, "wind_speed_unit": "mph"})
        out = []
        for t, one in zip(towns, got if isinstance(got, list) else [got]):
            d = one["daily"]
            days = [{"high": _near(d["temperature_2m_max"][i]), "low": _near(d["temperature_2m_min"][i]), "code": d["weather_code"][i],
                     "wind": _near(d["wind_speed_10m_max"][i]), "rain": d["precipitation_probability_max"][i]} for i in range(len(d["time"]))]
            if days and all(x["high"] is not None and x["low"] is not None for x in days[:2]):
                out.append({**t, "days": days})
    except Exception as e:  # noqa: BLE001 - the last one stands
        logger.warning("News weather: the forecast is not answering: %s", type(e).__name__)
        return have[1] if have else []
    _cache[key] = (time.time(), out)
    return out


def _near(v: Optional[float]) -> Optional[int]:
    return None if v is None else int(v + 0.5) if v >= 0 else -int(-v + 0.5)


_SKY = {0: "sunshine", 1: "sunshine", 2: "sunny spells", 3: "cloud", 45: "fog", 48: "freezing fog", 51: "drizzle", 53: "drizzle", 55: "drizzle", 56: "freezing drizzle", 57: "freezing drizzle",
        61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain", 67: "freezing rain", 71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow", 80: "showers", 81: "showers",
        82: "heavy showers", 85: "snow showers", 86: "heavy snow showers", 95: "thunderstorms", 96: "thunderstorms with hail", 99: "thunderstorms with hail"}


def _list(names: List[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _day(rows: List[Dict[str, Any]], i: int) -> str:
    """What the sky is doing, the commonest first and then where it is otherwise."""
    by: Dict[str, List[str]] = {}
    for t in rows:
        by.setdefault(_SKY.get(t["days"][i]["code"], "changeable weather"), []).append(t["name"])
    kinds = sorted(by.items(), key=lambda k: -len(k[1]))
    if len(kinds) == 1:
        return f"{kinds[0][0]} everywhere"
    first = f"{kinds[0][0]} for most" if len(kinds[0][1]) > len(rows) / 2 else f"{kinds[0][0]} in {_list(kinds[0][1][:3])}"
    return first + ", with " + _list([f"{sky} in {_list(where[:2])}" for sky, where in kinds[1:3]])


def said(rows: List[Dict[str, Any]]) -> List[str]:
    """Three lines: today's sky, today's temperatures, and tomorrow. [] without a forecast."""
    if not rows:
        return []
    if len(rows) == 1:
        a, b = rows[0]["days"][0], rows[0]["days"][1]
        return [f"Now the weather for {rows[0]['name']}. Today there will be {_SKY.get(a['code'], 'changeable weather')}.",
                f"The highest temperature will be {a['high']} {_degrees(a['high'])}, falling to {a['low']} tonight.",
                f"Tomorrow, {_SKY.get(b['code'], 'changeable weather')}, and {b['high']} {_degrees(b['high'])}."]
    warm, cold = max(rows, key=lambda t: t["days"][0]["high"]), min(rows, key=lambda t: t["days"][0]["high"])
    hi, lo = warm["days"][0]["high"], cold["days"][0]["high"]
    temps = f"Temperatures will be around {hi} {_degrees(hi)} everywhere." if hi - lo <= 1 else f"It will be warmest in {warm['name']}, at {hi} {_degrees(hi)}, and coldest in {cold['name']}, at {lo}."
    gale = max(rows, key=lambda t: t["days"][0]["wind"] or 0)
    if (gale["days"][0]["wind"] or 0) >= 35:
        temps += f" It will be windy, with {gale['days'][0]['wind']} miles per hour in {gale['name']}."
    return [f"Now the weather. Today, {_day(rows, 0)}.", temps, f"And tomorrow, {_day(rows, 1)}."]


def _degrees(n: int) -> str:
    return "degree" if abs(n) == 1 else "degrees"
