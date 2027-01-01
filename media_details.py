"""Facts about one library file for the Edit window: what ffprobe says about
it (length, picture, size, audio and subtitle tracks) and when it was and will
next be on, across every channel."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime

logger = logging.getLogger(__name__)

_media_probe_cache = {}


def probe(path):
    """Length, picture, size and audio/subtitle tracks of one file, for the
    Edit window's header and its audio-track choice. ffprobe over the NAS
    costs a second or two, so answers are cached by (path, mtime)."""
    import subprocess
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_mtime)
    if key in _media_probe_cache:
        return _media_probe_cache[key]
    try:
        out = subprocess.run(
            ['ffprobe', '-v', 'error', '-show_entries',
             'format=duration,bit_rate:stream=index,codec_type,codec_name,width,height,'
             'channels,r_frame_rate:stream_tags=language,title',
             '-of', 'json', path],
            capture_output=True, text=True, timeout=20)
        raw = json.loads(out.stdout or '{}')
    except Exception:  # noqa: BLE001
        return None
    info = {'size': st.st_size, 'duration': None, 'width': None, 'height': None,
            'vcodec': None, 'fps': None, 'audio': [], 'subtitles': []}
    try:
        info['duration'] = float((raw.get('format') or {}).get('duration') or 0) or None
    except (TypeError, ValueError):
        pass
    a_n = s_n = 0
    for s in raw.get('streams') or []:
        kind, tags = s.get('codec_type'), s.get('tags') or {}
        if kind == 'video' and info['vcodec'] is None and (s.get('width') or 0) > 0:
            info.update(width=s.get('width'), height=s.get('height'), vcodec=s.get('codec_name'))
            try:
                n, dnm = (s.get('r_frame_rate') or '0/1').split('/')
                info['fps'] = round(float(n) / float(dnm), 3) if float(dnm) else None
            except (ValueError, ZeroDivisionError):
                pass
        elif kind == 'audio':
            a_n += 1          # mpv numbers audio tracks from 1, in file order
            info['audio'].append({'track': a_n, 'codec': s.get('codec_name'),
                                  'channels': s.get('channels'),
                                  'language': tags.get('language'), 'title': tags.get('title')})
        elif kind == 'subtitle':
            s_n += 1
            info['subtitles'].append({'track': s_n, 'codec': s.get('codec_name'),
                                      'language': tags.get('language'), 'title': tags.get('title')})
    if len(_media_probe_cache) > 200:
        _media_probe_cache.clear()
    _media_probe_cache[key] = info
    return info


def history(path, days_back=7, days_ahead=7):
    """When this file was on (from the archived schedules) and when it is next
    on (from each channel's weekly schedule), across every channel."""
    import channels
    import schedule_history
    from datetime import date as _date, timedelta as _td
    aired, upcoming = [], []
    today = _date.today()
    names = ('monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday')
    now_hm = datetime.now().strftime('%H:%M')
    for c in channels.list_channels():
        num, cname = c['number'], c.get('name') or f"Channel {c['number']}"
        for back in range(days_back, 0, -1):
            d = today - _td(days=back)
            for s in schedule_history.load(num, d) or []:
                if s.get('media') == path:
                    aired.append({'channel': num, 'channel_name': cname,
                                  'date': d.isoformat(), 'time': s.get('time')})
        try:
            sched = json.loads(channels.config_path('schedule.json', num).read_text())
        except (OSError, ValueError):
            continue
        for ahead in range(days_ahead):
            d = today + _td(days=ahead)
            for s in sched.get(names[d.weekday()]) or []:
                if s.get('media') != path:
                    continue
                entry = {'channel': num, 'channel_name': cname,
                         'date': d.isoformat(), 'time': s.get('time')}
                if ahead == 0 and (s.get('time') or '') < now_hm:
                    aired.append(entry)          # earlier today
                else:
                    upcoming.append(entry)
    aired.sort(key=lambda e: (e['date'], e['time'] or ''), reverse=True)
    upcoming.sort(key=lambda e: (e['date'], e['time'] or ''))
    return {'aired': aired, 'upcoming': upcoming}
