"""One station handing its channel number over to another: see channel_share.py.

Between two that are both on the air: what is on finishes, the one going off has its
closedown and then says over its own ident goodbye and who is next, and the next one's
ident brings on its first programme at its listed time. No snow and no channel number: nobody has changed channel.

Overnight there is nothing to see. The number goes to the one that opens next a
while before it does, so that its start-up is made and played in the usual way.

A programme listed across the change (a schedule made before the number was shared)
is let finish if it has a quarter of an hour or less to run, and otherwise left.
"""
from __future__ import annotations

import copy
import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import duration_cache

logger = logging.getLogger(__name__)

_SLACK = 5                      # seconds: near enough to be called now
_LATE_START = 300               # a first programme this late is still shown whole


class HandoverMixin:
    """Mixed into DirectPlayout."""

    _HANDOVER_READY_SECS = 300  # the next one's ident is made this long before
    _HANDOVER_WAIT_SECS = 900   # the most a programme may run over the change
    _came_on: Optional[Tuple[int, datetime]] = None     # put on a little before its turn
    _handed_into: Optional[Tuple[Any, int]] = None      # (day, start) of the programme its ident introduced
    _next_on: Optional[Dict[str, Any]] = None           # {"key", "clip", "ready", "farewell", "said"}

    # ------------------------------------------------------------ whose turn it is
    def _turn_over(self) -> Optional[Tuple[int, datetime]]:
        """(the next station on this number, when). Now or earlier if it should be on
        already; None if the number is not shared."""
        try:
            import channel_share
            dial, now = channel_share.host(self._channel_number), datetime.now()
            if not channel_share.guests(dial):
                return None
            came = self._came_on
            early = came is not None and came[0] == self._channel_number and came[1] > now
            who, until = channel_share.on(dial, came[1] if early else now)
            if who != self._channel_number:
                return who, now
            return channel_share.on(dial, until)[0], until
        except Exception:  # noqa: BLE001 - the one that is on stays on
            logger.exception("Could not tell who is next on this channel")
            return None

    def _same_number(self, number: Any) -> bool:
        """Is this station, or one it shares its number with, the one being watched?"""
        try:
            import channel_share
            return channel_share.host(int(number)) == channel_share.host(self._channel_number)
        except Exception:  # noqa: BLE001
            return number == self._channel_number

    def _number_shown(self) -> int:
        import channel_share
        return channel_share.host(self._channel_number)

    @staticmethod
    def _today_secs(at: datetime) -> int:
        """A moment on today's clock. Midnight tonight is 24:00, and so is anything past it."""
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        return max(0, min(86400, int((at - midnight).total_seconds())))

    # ------------------------------------------------------------ the run loop's part
    def _hand_over_now(self) -> bool:
        """The number goes to the station whose turn it is, if that isn't this one.
        True if it did: the run loop tunes in again."""
        turn = self._turn_over()
        if turn is None or turn[0] == self._channel_number or turn[1] > datetime.now() + timedelta(seconds=_SLACK):
            return False
        self._put_on(*turn)
        return True

    def _put_on(self, number: int, at: datetime) -> bool:
        import channels
        chan = channels.get(number)
        if not chan:
            return False
        was = self._channel_number
        self._came_on = (number, at)
        self._apply_channel(chan)
        self.mpv.look_apply()
        threading.Thread(target=self._after_landing, daemon=True, name="handover-landed").start()
        logger.info("Channel %s: %s hands over to %s '%s'", self._number_shown(), was, number, chan["name"])
        return True

    def _shut_until(self, nxt: int) -> int:
        """A closedown goes on to `nxt`, or to the next station's turn if that is sooner."""
        turn = self._turn_over()
        return nxt if turn is None or turn[0] == self._channel_number else min(nxt, self._today_secs(turn[1]))

    def _hand_over_after(self, slots: List[dict], idx: int) -> bool:
        """A programme has finished. If the next station's turn comes before anything
        else of this one's, see the time out and hand over. True if the run loop is to
        tune in again (or somebody took the screen)."""
        turn = self._turn_over()
        if turn is None or turn[0] == self._channel_number:
            return False
        who, at = turn
        left = (at - datetime.now()).total_seconds()
        if left > self._HANDOVER_READY_SECS * 4:
            return False
        ident = self._next_ident(who, at)
        lasts = self._ident_lasts(ident)
        goodbye, farewell = self._goodbye_steps(who), self._farewell_steps(who, ident)
        last = sum(self._goodbye_secs(s) for s in farewell)
        says = sum(self._goodbye_secs(s) for s in goodbye) + last
        now = _secs_now()
        after = next((_start(s) - now for s in slots[idx + 1:] if s.get("type") in self._PROG_TYPES), None)
        if after is not None and after < left - lasts - says - 60:
            return False                        # there is another programme before then
        live = lambda: not self._stop.is_set() and self._hold_files is None     # noqa: E731
        if left - lasts < says * 0.6:
            goodbye, says = [], last            # no time for all of it
            if left - lasts < last:
                farewell, says = [], 0.0
        begins = self._today_secs(at - timedelta(seconds=lasts + says))
        # On time, whether or not the ident is finished: that is being made as this runs.
        # Only up to this one: what is listed after it is not to be announced.
        self._fill_slack_to(begins, slots[:idx + 1], idx)
        if farewell:
            farewell = self._farewell_steps(who, ident)     # made by now, or there is none
        if goodbye + farewell and live():
            self._closing_down = True
            try:
                logger.info("Handing over: goodbye first (%.0fs)", says)
                self._play_sign_off(goodbye + farewell, self._today_secs(at - timedelta(seconds=lasts)), "Goodnight")
            finally:
                self._closing_down = False
        if not live():
            return True
        if (at - timedelta(seconds=lasts) - datetime.now()).total_seconds() > 60:
            return False                        # filled no further than midnight: come round again
        late, clip = datetime.now() > at, ident["clip"]
        if not self._put_on(who, at):
            return False
        opens = 0 if at.time() == datetime.min.time() else self._today_secs(at)
        if clip and live():
            self._now = {"title": "Station ident", "type": "continuity"}
            self._play_slot([clip], 0, 86400 if late else self._today_secs(at), overrun_seconds=20)
            self._handed_into = (at.date(), opens)
            self._mark_junction_aired_for(opens)
        return True

    def _came_in_on(self, slot: dict) -> bool:
        """Has the ident that introduces this programme just been seen, at a change of
        station? Then it is shown from its beginning, if it isn't much too late."""
        into = self._handed_into
        return bool(into and into == (datetime.now().date(), _start(slot))
                    and _secs_now() - into[1] <= _LATE_START)

    # ------------------------------------------------------------ what is said
    def _goodbye_steps(self, who: int) -> List[dict]:
        try:
            import channel_share
            import saved_sequences
            if not channel_share.says_goodbye(self._channel_number, who):
                return []
            steps = channel_share.goodbye(saved_sequences.sequence_for_moment("closedown", datetime.now()))
            while steps and sum(self._goodbye_secs(s) for s in steps) > channel_share.GOODBYE_MOST:
                steps = steps[1:]               # the goodnight itself comes last
            return steps
        except Exception:  # noqa: BLE001
            logger.exception("Handing over without a goodnight")
            return []

    def _farewell_steps(self, who: int, ident: Dict[str, Any]) -> List[dict]:
        """"Goodbye from Kids. Coming up next, Living", over this station's own ident.
        While it is being made there is a step without a path, to keep its place."""
        import channel_share
        if not channel_share.says_goodbye(self._channel_number, who):
            return []
        said, clip = ident.get("said"), ident.get("farewell")
        if said is None or (said.is_set() and not clip):
            return []
        # Nothing to see after it: the last step is held until it is time.
        return [{"type": "bumper", "path": clip, "title": "Goodbye", "voice": "off"},
                {"type": "fade", "seconds": 0.5, "voice": "off"}] if clip or not said.is_set() else []

    def _goodbye_secs(self, step: dict) -> float:
        hold = step.get("hold")
        if isinstance(hold, (int, float)) and not isinstance(hold, bool) and hold > 0:
            return float(hold)
        return float(self._estimate_seq_step_seconds(step))

    def _next_ident(self, who: int, at: datetime) -> Dict[str, Any]:
        """The next station's ident: {"clip"} has its announcer over it once that is
        made, is the ident alone before then, and is None if there isn't one."""
        if not self._next_on or self._next_on["key"] != (who, at):
            self._make_next_ident(who, at)
        return self._next_on

    @staticmethod
    def _ident_lasts(ident: Dict[str, Any]) -> float:
        if not ident["ready"].is_set():
            return 20.0
        return float(duration_cache.get_duration(ident["clip"]) or 0.0) if ident["clip"] else 0.0

    def _make_next_ident(self, who: int, at: datetime) -> None:
        import channels
        got: Dict[str, Any] = {"key": (who, at), "clip": None, "ready": threading.Event(),
                               "farewell": None, "said": threading.Event()}
        self._next_on = got
        view, me = self._as_station(who), self._channel_number

        def make() -> None:
            try:
                with channels.scoped(who):
                    from playout import epg
                    first = next((p for p in epg.programmes_between(who, at, at + timedelta(hours=2))
                                  if p["type"] in self._PROG_TYPES and p["end"] > at), None)
                    got["clip"] = view._ident_file()
                    if first and got["clip"]:
                        got["clip"] = (view._coming_up_clip(first["title"]) or (got["clip"],))[0]
            except Exception:  # noqa: BLE001 - it comes on without one
                logger.exception("Handing over: the next station's ident could not be made")
            finally:
                got["ready"].set()
            try:
                with channels.scoped(me):
                    got["farewell"] = self._make_farewell(me, who)
            except Exception:  # noqa: BLE001
                logger.exception("Handing over: the goodbye could not be made")
            finally:
                got["said"].set()
        threading.Thread(target=make, daemon=True, name="handover-ident").start()

    def _make_farewell(self, me: int, who: int) -> Optional[str]:
        """This station's ident with its announcer handing over by name, or None."""
        import channel_share
        import channels
        from playout.continuity_script import handover_line
        if not channel_share.says_goodbye(me, who):
            return None
        ident = self._ident_file()
        text = handover_line((channels.get(who) or {}).get("name") or "")
        clip = self._clip_with_voiceover(ident, text, ident=True) if ident and text else None
        if not clip or clip == ident:           # nothing could be said
            return None
        logger.info("Handing over: %s", text)
        self._log_vo("handover", text)
        return clip

    def _as_station(self, number: int) -> Any:
        """This player as it would be on another station: a copy, to make things with."""
        import channels
        from scheduler import ScheduleManager
        view = copy.copy(self)
        view._scheduler = ScheduleManager(str(channels.config_path("schedule.json", number)))
        view._channel_number = number
        view._vo = {"title": None, "path": None}
        return view

    # ------------------------------------------------------------ the watch kept on it
    def _handover_loop(self) -> None:
        while not self._stop.wait(5):
            try:
                self._handover_tick()
            except Exception:  # noqa: BLE001
                logger.exception("Handover check failed")

    def _handover_tick(self) -> None:
        turn = self._turn_over()
        if turn is None or turn[0] == self._channel_number:
            self._overdue = None
            return
        (who, at), now = turn, datetime.now()
        if at > now:
            self._overdue = None
            made = self._next_on
            if (not self._closing_down and at - now <= timedelta(seconds=self._HANDOVER_READY_SECS)
                    and not (made and made["key"] == (who, at))):
                self._make_next_ident(who, at)
            return
        if self._hold_files is not None or self.is_offair():
            self._overdue = None                # teletext, a tape: it changes over when that is done with
            return
        if self._overdue is None:
            self._overdue = now + timedelta(seconds=self._grace(now))
        if now >= self._overdue:
            self._overdue = None
            logger.info("Channel %s: %s's turn is over and it is still on", self._number_shown(), self._channel_number)
            self.switch_channel(who, handing_over=True)

    _overdue: Optional[datetime] = None

    def _grace(self, now: datetime) -> float:
        """How long what is on may go on for: to its end, if that is near."""
        from playout import epg
        on = [p for p in epg.programmes_between(self._channel_number, now - timedelta(hours=5), now)
              if p["type"] in self._PROG_TYPES and p["end"] > now]
        left = (on[-1]["end"] - now).total_seconds() if on else 0.0
        return left + 180 if 0 < left <= self._HANDOVER_WAIT_SECS else 20.0


def _secs_now() -> int:
    t = time.localtime()
    return t.tm_hour * 3600 + t.tm_min * 60 + t.tm_sec


def _start(slot: dict) -> int:
    h, m = str(slot.get("time") or "0:0").split(":")[:2]
    return int(h) * 3600 + int(m) * 60
