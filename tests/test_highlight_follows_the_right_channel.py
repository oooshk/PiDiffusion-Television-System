"""The 'on now' marker in the listings and the Rundown.

What the engine reports describes the channel on the TV. Held against another
channel's listings it matched nothing, and the marker vanished on the first
status poll (28 Dec 2026)."""
import json, re, shutil, subprocess
from pathlib import Path
import pytest

JS = (Path(__file__).resolve().parent.parent / 'static' / 'script.js').read_text(encoding='utf-8')
pytestmark = pytest.mark.skipif(not shutil.which('node'), reason='needs node')


def _fn(name):
    m = re.search(r'^function ' + name + r'\(.*?^}', JS, re.S | re.M)
    assert m, name
    return m.group(0)


RUN = r"""
let scrolled = [];
const mk = (kind, d) => ({ dataset: d, cls: new Set(), marker: { textContent: '' },
    classList: { toggle(c, on) { on ? this.o.cls.add(c) : this.o.cls.delete(c); } },
    querySelector() { return this.marker; }, closest() { return null; },
    scrollIntoView() { scrolled.push(kind + d.time); } });
const epgRows = (IN.day || [[840, 136, 'golden.mkv', 'Golden Gun'], [976, 14, 'capers.mkv', 'Hollywood Capers']])
    .map(([time, duration, media, title]) => mk('e', { time: '' + time, duration: '' + duration, media, title }));
const rdRows = [[57000, 600], [57600, 900], [58500, 900]]
    .map(([start, dur]) => mk('r', { time: '' + Math.floor(start / 60), start: '' + start, dur: '' + dur }));
[...epgRows, ...rdRows].forEach(r => { r.classList.o = r; });
const note = { hidden: true, textContent: '' };
const document = { getElementById: id => id === 'epg' ? { querySelectorAll: () => epgRows }
    : id === 'rundownDrift' ? note : { querySelectorAll: () => rdRows } };
class Date { getHours() { return 16; } getMinutes() { return 5; } }
const currentDay = 'monday', rundownDay = 'monday', currentChannel = 4;
const broadcastToday = () => 'monday', broadcastDayShift = () => 0;
const _rundownClockSecs = () => 57900, _rundownDrift = () => IN.drift;
let _epgFollowedTime = null, _rundownFollowedTime = null;
const { editingChannel, onAirFile, onAirProgramme } = IN;
applyNowHighlight(); applyRundownNowHighlight();
applyNowHighlight(); applyRundownNowHighlight();
console.log(JSON.stringify({ epg: epgRows.filter(r => r.cls.has('epg-row-now')).map(r => IN.day ? +r.dataset.time : r.dataset.title),
    rd: rdRows.filter(r => r.cls.has('rd-row-now')).map(r => +r.dataset.start), note: !note.hidden, scrolled }));
"""


def _run(**given):
    given = {'editingChannel': None, 'onAirFile': None, 'onAirProgramme': None, 'drift': 0, **given}
    src = '\n'.join(['const IN = ' + json.dumps(given) + ';', _fn('pageFollowsTv'),
                     _fn('applyNowHighlight'), _fn('applyRundownNowHighlight'), RUN])
    out = subprocess.run(['node', '-e', src], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_another_channel_keeps_its_marker_whatever_the_tv_is_showing():
    r = _run(editingChannel=3, onAirFile='something-else.mkv', onAirProgramme='Minder', drift=900)
    assert r['epg'] == ['Golden Gun']
    assert r['rd'] == [57600] and r['note'] is False   # not moved by the other channel's lateness
    assert r['scrolled'] == ['e840', 'r960']           # brought into view once, not on every check


def test_the_channel_on_the_tv_still_follows_the_engine():
    assert _run(onAirFile='capers.mkv')['epg'] == ['Hollywood Capers']
    assert _run(editingChannel=4, onAirFile='capers.mkv')['epg'] == ['Hollywood Capers']
    assert _run(onAirFile='advert.mp4', onAirProgramme='Golden Gun')['epg'] == ['Golden Gun']
    assert _run(onAirFile='ident.mp4')['epg'] == []    # between programmes: nothing marked
    late = _run(onAirFile='ident.mp4', drift=600)
    assert late['rd'] == [57000] and late['note'] is True


def test_of_several_showings_it_is_the_one_on_now():
    """A blank channel shows the same test Programme every half hour, and the marker sat on
    the 6 o'clock one all day (31 Dec 2026). The clock here says 16:05."""
    all_day = [[t, 30, 'Programme.mp4', 'Programme'] for t in range(360, 1110, 30)]
    assert _run(day=all_day, onAirFile='Programme.mp4')['epg'] == [960]
    assert _run(day=all_day, onAirFile='Advert.mp4', onAirProgramme='Programme')['epg'] == [960]
    repeat = [[600, 30, 'c.mkv', 'Countdown'], [930, 30, 'c.mkv', 'Countdown'], [960, 30, 'x.mkv', 'Other']]
    assert _run(day=repeat, onAirFile='c.mkv')['epg'] == [930]      # overrunning: still the later showing
    early = [[600, 30, 'c.mkv', 'Countdown'], [968, 30, 'c.mkv', 'Countdown']]
    assert _run(day=early, onAirFile='c.mkv')['epg'] == [968]       # a few minutes early


def _opened(rundown_open, hour):
    """Which day's Rundown is asked for as the page opens at `hour` on a Saturday, and which tabs are lit."""
    load = re.search(r'^async function loadSchedule\(.*?^}', JS, re.S | re.M).group(0)
    src = '\n'.join([r"""
const tabs = ['friday', 'saturday'].map(day => ({ dataset: { day }, on: day === 'saturday', classList: { toggle(c, on) { this.o.on = on; } } })); tabs.forEach(t => { t.classList.o = t; });
const asked = [], document = { querySelectorAll: q => q.includes('[data-day]') ? tabs : [] };
let schedule = {}, datedActive = {}, _openedOnBroadcastDay = false, currentDay = 'saturday', rundownDay = 'saturday', _rundownLoad = """ + str(int(rundown_open)) + r""";
const api = async () => ({}), renderEPG = () => {}, loadRundown = d => asked.push(d), broadcastToday = () => """ + repr('friday' if hour < 2 else 'saturday') + ';', load,
        "loadSchedule().then(loadSchedule).then(() => console.log(JSON.stringify([asked, currentDay, rundownDay, tabs.filter(t => t.on).map(t => t.dataset.day)])));"])
    out = subprocess.run(['node', '-e', src], capture_output=True, text=True, timeout=20)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_after_midnight_the_open_rundown_is_the_night_before_s_too():
    assert _opened(True, 0) == [['friday'], 'friday', 'friday', ['friday']]
    assert _opened(False, 0) == [[], 'friday', 'friday', ['friday']], "it is loaded when it is opened"
    assert _opened(True, 9) == [[], 'saturday', 'saturday', ['saturday']]
