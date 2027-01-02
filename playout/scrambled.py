"""When a channel is scrambled: see scrambler.py for what that is, and for the settings."""
from __future__ import annotations

import logging
import random
import threading
import time
from typing import Optional

import scrambler
import standby

logger = logging.getLogger(__name__)


class ScrambledMixin:
    _scrambler: Optional[scrambler.Scrambler] = None
    _scramble_hides_logo = False        # DirectPlayout._set_dog_inner looks at it
    _scramble_asked = False             # by the button: over anything but a hold
    _scramble_due: Optional[tuple] = None       # (the channel, how often, when on the monotonic clock)
    _SCRAMBLE_CLEAR_OF_END = 60         # seconds: an end card is never covered by one nobody asked for

    def _scramble(self) -> scrambler.Scrambler:
        if self._scrambler is None:
            self._scrambler = scrambler.Scrambler(self.mpv, self._may_scramble, self._scramble_logo)
            self.mpv.scrambled = self._scrambler.shader
        return self._scrambler

    def _may_scramble(self) -> bool:
        """Whether what is on is the channel's own output, and of a kind it may be done to."""
        if self._offair or (self._hold_files is not None and not self._tuning):
            return False                # standby, teletext, a tape, something put on by hand
        if self._scramble_closed():
            return self._scramble_asked or scrambler.load(self._channel_number)["closedown"]
        if (self._now or {}).get("type") in ("startup", "testcard"):
            return False                # nobody scrambled an empty channel
        if self._feed is not None and not self._feed["up"] or standby.is_one(self.mpv.last_file):
            return False                # it is off already
        if self._scramble_asked or scrambler.load(self._channel_number)["everything"]:
            return True
        return (self._current_programme is not None or self._feed is not None) and not self._news_playing()

    def _scramble_closed(self) -> bool:
        return bool(self._closing_down or (self._now or {}).get("type") == "closedown")

    def _scramble_logo(self, show: bool) -> None:
        """The logo is in the picture, and would stand clean in front of it. What it was doing it goes on with."""
        with self._dog_lock:
            self._scramble_hides_logo = not show
            if self._dog_up:
                self._set_dog_inner(self._graphics_config(), self._dog_level)

    def _scramble_arriving(self) -> Optional[dict]:
        """A channel has been switched to, and its picture is about to be looked for. Its
        settings, if it is to come up scrambled."""
        try:
            self._scramble_asked = False
            s = scrambler.load(self._channel_number)
            if s["air"] == "always" or scrambler.on_this_change(s):
                self._scramble().arm()
                return s
            if self._scrambler is not None:
                self._scrambler.stop()
        except Exception:  # noqa: BLE001 — a decoration, never the picture
            logger.exception("Could not scramble the new channel")
        return None

    def _scramble_landed(self, s: dict) -> None:
        """The new channel's picture is up: scrambled for a while, as the decoder finds its place."""
        seconds = None if s["air"] == "always" else scrambler.a_while(s)
        if self._scramble().start(s, seconds):
            logger.info("Channel %s came up scrambled", self._channel_number)

    def scramble_now(self) -> dict:
        """The button. Pressed again while it is on, it clears."""
        it = self._scramble()
        if it.running:
            self._scramble_asked = False
            it.stop()
            if scrambler.load(self._channel_number)["air"] == "always":
                return {"status": "clear", "say": "Clear. This channel is set to be scrambled all the time, so it will be back."}
            return {"status": "clear"}
        self._scramble_asked = True
        s = scrambler.load(self._channel_number)
        if self._tuning or not it.start(s, s["seconds"]):
            self._scramble_asked = False
            return {"error": "There is no programme on to scramble just now."}
        threading.Thread(target=self._scramble_forget, args=(it,), daemon=True, name="scramble-button").start()
        return {"status": "scrambled", "seconds": s["seconds"]}

    def _scramble_forget(self, it) -> None:
        while it.running and not self._stop.wait(0.2):
            pass
        self._scramble_asked = False

    def _scramble_loop(self) -> None:
        while not self._stop.wait(2):
            try:
                self._scramble_tick(time.monotonic())
            except Exception:  # noqa: BLE001
                logger.exception("Scrambled channel check failed")

    def _scramble_tick(self, now: float) -> None:
        s = scrambler.load(self._channel_number)
        often, it = s["air"], self._scrambler
        if often not in scrambler.GAPS:
            self._scramble_due = None
            if often == "always" and not self._tuning and not (it and it.running):
                self._scramble().start(s)
            elif often == "never" and it and it.running and it._ends is None:
                it.stop()                       # it was turned off while it was on
            return
        if it and it.running:
            if it._ends is None:
                it.stop()                       # no longer all the time
            return
        if self._scramble_due is None or self._scramble_due[:2] != (self._channel_number, often):
            self._scramble_due = (self._channel_number, often, now + random.uniform(*scrambler.GAPS[often]))
        if now < self._scramble_due[2] or self._tuning or not self._may_scramble():
            return                              # one that is due waits for a programme
        left = self.mpv.get("time-remaining")
        if not self._scramble_closed() and (left is None or float(left) < self._SCRAMBLE_CLEAR_OF_END):
            return
        if self._scramble().start(s, scrambler.a_while(s)):
            logger.info("Scrambled for a few seconds (%s)", often)
            self._scramble_due = None
