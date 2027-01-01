"""Whose colours, lettering and music the news is in: PDNN's, or its sister PDSN's, for sport.

`art`, `film` and `music` stand for that brand's own (branding/<look>/), for whatever is being
drawn: the look of a channel is in its settings, and what is drawn for it carries the look with it."""
from __future__ import annotations

import importlib
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache, wraps
from typing import Any, Dict

NEWS, SPORT = "pdnn", "pdsn"
LOOKS = (NEWS, SPORT)
_now: ContextVar = ContextVar("look", default=NEWS)

# What is said and shown that is not the same for sport.
WORDS = {
    NEWS: {"news": "News", "programme": "News", "headlines": "These are the headlines.", "again": "A reminder of the headlines.", "brief": "NEWS IN BRIEF",
           "shortly": "News will follow shortly", "next": "The news is next",
           "holding": (("NEWS ON ITS WAY", "Our newsroom is putting together the latest half hour"),
                       ("HEADLINES", "On the hour and the half hour, all day"),
                       ("HOME AND ABROAD", "The stories of the day, as they come in"),
                       ("BUSINESS", "Companies, markets and your money"),
                       ("SPORT", "Results, and the stories behind them"),
                       ("WEATHER", "The forecast, every half hour"))},
    SPORT: {"news": "Sport", "programme": "Sports News", "headlines": "These are the sports headlines.", "again": "A reminder of the sports headlines.", "brief": "SPORT IN BRIEF",
            "shortly": "Sports news will follow shortly", "next": "The sports news is next",
            "holding": (("WARMING UP", "Our newsroom is putting together the latest half hour of sport"),
                        ("HEADLINES", "On the hour and the half hour, all day"),
                        ("FOOTBALL", "From the top of the table to the foot of it"),
                        ("BAT AND RACKET", "Cricket, tennis and golf, at home and away"),
                        ("FULL THROTTLE", "Formula One, and everything else with an engine"),
                        ("ON THE OCHE", "Darts, snooker and the sports that stay indoors"))},
}


def current() -> str:
    return _now.get()


def word(key: str, look: str = "") -> Any:
    return WORDS[look or current()][key]


def of(spec: Dict[str, Any]) -> str:
    look = spec.get("look")
    return look if look in LOOKS else NEWS


@contextmanager
def wearing(look: str):
    """Everything drawn in here is in that look."""
    was = _now.set(look if look in LOOKS else NEWS)
    try:
        yield
    finally:
        _now.reset(was)


def cached(maxsize: int):
    """lru_cache, for what is not the same in another look."""
    def wrap(f):
        @lru_cache(maxsize=maxsize)
        def kept(look, *a):
            return f(*a)

        @wraps(f)
        def call(*a):
            return kept(current(), *a)
        call.cache_clear = kept.cache_clear
        return call
    return wrap


class _Stand:
    def __init__(self, part: str):
        self._part = part

    def __getattr__(self, name: str) -> Any:
        return getattr(importlib.import_module(f"branding.{current()}.{self._part}"), name)


art, film, music = _Stand("art"), _Stand("film"), _Stand("music")
