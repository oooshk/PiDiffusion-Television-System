"""When a channel's standby junction goes up, and having it made: see standby.py."""
from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Optional

import standby

logger = logging.getLogger(__name__)


class StandbyMixin:
    _STANDBY_AFTER = 10.0               # seconds of waiting before a wait is a breakdown
    _wait_began: Optional[tuple] = None     # (when this wait began, when it was last asked about)

    def _standby_for_a_wait(self, moment: str, now: Optional[float] = None) -> Optional[str]:
        """The standby, for a wait in a junction that has gone on too long. Asked about once a
        second or so for as long as the wait lasts: a gap in the asking is a new one."""
        now = time.monotonic() if now is None else now
        was = self._wait_began
        began = was[0] if was and now - was[1] < 3.0 else now
        self._wait_began = (began, now)
        if moment == "closedown" or now - began < self._STANDBY_AFTER:
            return None
        f = standby.ready(self._channel_number)
        return str(f) if f else None

    def _standby_due(self, now: datetime) -> Optional[datetime]:
        """When there will be something on: the next half hour of news that will be ready, or the next programme."""
        number = self._channel_number
        if self._feed is not None:
            return None                 # a feed answers when it answers
        news = self._news_playing()
        from newsroom import desk, studio
        if news or desk.on(number):
            self._standby_said = studio.due(news[1] if news else number, now, getattr(self, "_standby_said", None))
            return self._standby_said
        secs = now.hour * 3600 + now.minute * 60 + now.second
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        from direct_playout import _slot_secs
        later = [s for s in map(_slot_secs, (x for x in self._running_order() if x.get("type") in self._PROG_TYPES)) if s > secs]
        return midnight + timedelta(seconds=min(later)) if later else None

    def show_standby(self) -> dict:
        """Put it up by hand, and hold it."""
        number = self._channel_number
        f = standby.ready(number)
        if f is None:
            if standby.wanted(number):
                self._standby_wake.set()
                return {"error": "It is still being made. Try again in a minute or two."}
            return {"error": "This channel has no standby junction. Make one in Presentation > Junctions."}
        return self.hold([str(f)], label="Please stand by")

    _standby_wake = threading.Event()

    def _standby_loop(self) -> None:
        """Keep every channel's made, the one that is on first; and draw what moves on it."""
        live = standby.Live(self.mpv, self._overlay_bytes, self._standby_due)
        threading.Thread(target=live.run, args=(self._stop,), daemon=True, name="standby-clock").start()
        self._stop.wait(45)                 # off the cold tune-in
        while not self._stop.is_set():
            try:
                self._make_standbys()
            except Exception:  # noqa: BLE001
                logger.exception("The standby junctions could not be looked at")
            self._standby_wake.wait(60)
            self._standby_wake.clear()

    _standby_failed: dict = {}

    def _make_standbys(self) -> None:
        import channels
        import picture_guard
        on = self._channel_number
        for c in sorted(channels.list_channels(), key=lambda c: (c["number"] != on, c["number"])):
            n = c["number"]
            if self._stop.is_set():
                return
            if not standby.wanted(n) or time.monotonic() - self._standby_failed.get(n, -9e9) < 1800:
                continue
            if standby.is_made(n):
                continue
            picture_guard.wait("the standby junction", light_only=True, stop=self._stop.is_set)
            try:
                if standby.make(n, self._build_sequence_step, self._scanner) is None and not standby.is_made(n):
                    raise RuntimeError("nothing came of it")
            except Exception:  # noqa: BLE001 - there is the plain card
                self._standby_failed = {**self._standby_failed, n: time.monotonic()}
                logger.exception("Channel %s's standby could not be made; trying again in half an hour", n)
