import json
import logging
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any
from pathlib import Path

logger = logging.getLogger(__name__)


class ScheduleManager:
    """Manages weekly EPG and determines what should play at any given time."""

    def __init__(self, schedule_path: str):
        """Initialize scheduler with EPG config."""
        self.schedule_path = Path(schedule_path)
        self.schedule = self._load_schedule()
        self.current_program_index = 0
        self.current_day = None

    def _load_schedule(self) -> Dict[str, List[Dict[str, Any]]]:
        """Load weekly schedule from JSON config."""
        try:
            with open(self.schedule_path, 'r') as f:
                return json.load(f)
        except Exception as e:
            logger.error(f"Failed to load schedule: {e}")
            return {day: [] for day in ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']}

    def save_schedule(self) -> bool:
        """Save current schedule to JSON config."""
        try:
            with open(self.schedule_path, 'w') as f:
                json.dump(self.schedule, f, indent=2)
            return True
        except Exception as e:
            logger.error(f"Failed to save schedule: {e}")
            return False

    def get_day_name(self, date: datetime = None) -> str:
        """Get day name (monday-sunday) for given date."""
        if date is None:
            date = datetime.now()
        days = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']
        return days[date.weekday()]

    def time_to_minutes(self, time_str: str) -> int:
        """Convert HH:MM to minutes since midnight."""
        try:
            h, m = map(int, time_str.split(':'))
            return h * 60 + m
        except:
            return 0

    def minutes_to_time(self, minutes: int) -> str:
        """Convert minutes since midnight to HH:MM."""
        h = minutes // 60
        m = minutes % 60
        return f"{h:02d}:{m:02d}"

    def get_current_time_minutes(self) -> int:
        """Get current time as minutes since midnight."""
        now = datetime.now()
        return now.hour * 60 + now.minute

    def get_current_program(self, date: datetime = None) -> Optional[Dict[str, Any]]:
        """Get the program currently playing or should be playing.

        Skips `epg_hidden` entries — a pre-resolved advert run that fills
        what would otherwise be an unlisted inter-programme gap (see
        schedule_generator._pad_to_nice_start): direct_playout.py's own
        get_day_schedule() reads it directly to actually play it, but this
        method backs display/announcement surfaces (Now & Next, the Control
        Desk, the API), which should keep showing real programmes, not
        "Advertisement", exactly as before this existed."""
        if date is None:
            date = datetime.now()

        day_name = self.get_day_name(date)
        current_minutes = self.get_current_time_minutes()

        day_schedule = self.get_day_schedule(day_name)

        # Find program that contains current time
        for program in day_schedule:
            if program.get('epg_hidden'):
                continue
            start_min = self.time_to_minutes(program['time'])
            duration = program.get('duration', 30)
            end_min = start_min + duration

            if start_min <= current_minutes < end_min:
                return {
                    **program,
                    'start_time_minutes': start_min,
                    'end_time_minutes': end_min,
                    'day': day_name
                }

        # If nothing found, return first program after current time
        for program in day_schedule:
            if program.get('epg_hidden'):
                continue
            start_min = self.time_to_minutes(program['time'])
            if start_min > current_minutes:
                duration = program.get('duration', 30)
                return {
                    **program,
                    'start_time_minutes': start_min,
                    'end_time_minutes': start_min + duration,
                    'day': day_name
                }

        # Otherwise, wrap to next day's first program
        next_date = date + timedelta(days=1)
        next_day = self.get_day_name(next_date)
        next_schedule = self.get_day_schedule(next_day)
        for program in next_schedule:
            if program.get('epg_hidden'):
                continue
            start_min = self.time_to_minutes(program['time'])
            duration = program.get('duration', 30)
            return {
                **program,
                'start_time_minutes': start_min,
                'end_time_minutes': start_min + duration,
                'day': next_day
            }

        return None

    def get_next_programs(self, count: int = 3, date: datetime = None) -> List[Dict[str, Any]]:
        """Get next N programs in schedule.

        Skips `epg_hidden` entries (see get_current_program) — they're real
        airtime direct_playout.py will play, just not something this
        display-facing method should ever surface as an upcoming "programme"."""
        if date is None:
            date = datetime.now()

        programs = []
        current = self.get_current_program(date)

        if not current:
            return programs

        day_name = current['day']
        day_schedule = self.get_day_schedule(day_name)

        # Find index of current program
        current_idx = None
        for i, prog in enumerate(day_schedule):
            if prog['time'] == current['time'] and prog.get('type') == current.get('type'):
                current_idx = i
                break

        if current_idx is None:
            return programs

        # Get next programs from same day
        for i in range(current_idx + 1, len(day_schedule)):
            if len(programs) >= count:
                break
            prog = day_schedule[i]
            if prog.get('epg_hidden'):
                continue
            start_min = self.time_to_minutes(prog['time'])
            duration = prog.get('duration', 30)
            programs.append({
                **prog,
                'start_time_minutes': start_min,
                'end_time_minutes': start_min + duration,
                'day': day_name
            })

        # If need more programs, wrap to next day
        if len(programs) < count:
            next_date = date + timedelta(days=1)
            next_day = self.get_day_name(next_date)
            next_schedule = self.get_day_schedule(next_day)

            for prog in next_schedule:
                if len(programs) >= count:
                    break
                if prog.get('epg_hidden'):
                    continue
                start_min = self.time_to_minutes(prog['time'])
                duration = prog.get('duration', 30)
                programs.append({
                    **prog,
                    'start_time_minutes': start_min,
                    'end_time_minutes': start_min + duration,
                    'day': next_day
                })

        return programs[:count]

    # ---- Dated (one-off) schedules — see dated_schedules.py ----
    def _dated_path(self) -> Path:
        import dated_schedules
        return dated_schedules.path_beside(self.schedule_path)

    def last_night(self):
        """Yesterday's date while yesterday's listing is still on air — its
        programmes after midnight, then its closedown, up to this morning's
        opening — else None. Never past noon, whatever a bad row says."""
        import dated_schedules
        now = dated_schedules.datetime.now()
        d = now.date() - timedelta(days=1)
        slots = self.get_day_schedule(self.get_day_name(d), on=d)
        return d if now.hour * 60 + now.minute < min(720, dated_schedules.runs_until(slots)) else None

    def dated_for(self, day_name: str, on=None):
        """(date, entry) when `day_name` — on `on`, or its next occurrence —
        has a one-off schedule of its own, else None. Last night's weekday
        means last night until its listing is over: from midnight it used to
        mean next week, so on 25 December at two in the morning Thursday's page
        had lost the Christmas Eve that was still on air."""
        import dated_schedules
        try:
            d = on or dated_schedules.upcoming_date(day_name)
            if not on and (d - dated_schedules.datetime.now().date()).days == 6:
                d = self.last_night() or d
            entry = dated_schedules.get(self._dated_path(), d)
        except Exception:  # noqa: BLE001 — never let this hide the real week
            logger.exception("Dated schedule lookup failed for %s", day_name)
            return None
        return (d, entry) if entry else None

    def get_day_schedule(self, day_name: str, on=None) -> List[Dict[str, Any]]:
        """A day's schedule. `on` (a date) asks for that actual date — what
        playout does; without it the weekday means its next occurrence
        (today counts). Either way a one-off schedule for that date wins over
        the regular week."""
        hit = self.dated_for(day_name, on)
        if hit:
            return hit[1].get("programs") or []
        return self.schedule.get(day_name, [])

    def get_weekly_day(self, day_name: str) -> List[Dict[str, Any]]:
        """The regular week's day, ignoring any one-off date."""
        return self.schedule.get(day_name, [])

    def update_day_schedule(self, day_name: str, new_schedule: List[Dict[str, Any]],
                            weekly: bool = False) -> bool:
        """Save a day. From the panel (weekly=False) this saves what the panel
        showed — the one-off date when the coming one has its own schedule.
        Builders and rebuilds pass weekly=True: they write the regular week
        and can never overwrite a one-off date."""
        if day_name not in self.schedule:
            logger.error(f"Invalid day: {day_name}")
            return False
        if not weekly:
            hit = self.dated_for(day_name)
            if hit:
                import dated_schedules
                try:
                    dated_schedules.put(self._dated_path(), hit[0], new_schedule,
                                        hit[1].get("label") or "")
                    return True
                except Exception:  # noqa: BLE001
                    logger.exception("Could not save the dated schedule for %s", hit[0])
                    return False

        self.schedule[day_name] = new_schedule
        return self.save_schedule()

    def add_program(self, day_name: str, program: Dict[str, Any]) -> bool:
        """Add program to specific day."""
        if day_name not in self.schedule:
            logger.error(f"Invalid day: {day_name}")
            return False

        self.schedule[day_name].append(program)
        self.schedule[day_name].sort(key=lambda p: self.time_to_minutes(p['time']))
        return self.save_schedule()

    def remove_program(self, day_name: str, time_str: str) -> bool:
        """Remove program from specific day."""
        if day_name not in self.schedule:
            return False

        self.schedule[day_name] = [p for p in self.schedule[day_name] if p['time'] != time_str]
        return self.save_schedule()
