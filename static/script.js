/* ============================================================
   Playout Control UI  (station identity is configurable — see
   station_identity.py / the Branding tab)
   ============================================================ */

// HTML-escape for text going into innerHTML. Nine functions had defined their
// own local copy of this and three others called esc() with none in scope —
// which is a ReferenceError, not a missing character: the whole innerHTML
// assignment is abandoned. That is why the Producer's "Use automatically for"
// card-type pills never appeared (loadPrKinds), why its token warning never
// showed (prCheckTokens) and why the Library's metadata modal was blank
// (metadataModal). One definition here, in scope for all of them; the existing
// locals simply shadow it and are unaffected.
const esc = (s) => String(s ?? '').replace(/[&<>"]/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

let currentDay = 'monday';
let schedule = {};
let sources = [];          // [{name, path, type, recursive, enabled, file_count}]
let generated = null;

const DAYS = ['monday','tuesday','wednesday','thursday','friday','saturday','sunday'];

/* ---------- Which channel is this TAB editing? ---------- */
// The channel on air and the channel you are looking at are different things:
// opening Channel B's schedule must not retune the television. This is the
// second one, and it is per BROWSER TAB, not per station — two tabs can edit
// two channels at once, which is why it rides on the request rather than
// living in any server-side "current".
//
// null means "whichever channel is on air" — the right default, and what a
// single-channel station always is. Kept in localStorage so a reload doesn't
// silently drop you back onto the transmitter's channel mid-edit.
const EDIT_CH_KEY = 'tvstation.editingChannel';
let editingChannel = null;
try {
    const raw = localStorage.getItem(EDIT_CH_KEY);
    if (raw !== null && raw !== '') editingChannel = +raw || null;
} catch (e) { /* private mode / storage disabled — follow the on-air channel */ }

function setEditingChannel(number) {
    editingChannel = number || null;
    try {
        if (editingChannel === null) localStorage.removeItem(EDIT_CH_KEY);
        else localStorage.setItem(EDIT_CH_KEY, String(editingChannel));
    } catch (e) { /* not fatal — it just won't survive a reload */ }
    paintBrandForChannel();
    showNewsTab();
    // EVERY per-channel view must be re-read for the channel now being edited,
    // not just the settings panels. Each of these is backed by a file the
    // channel can have its own copy of (schedule.json, recurring_slots.json,
    // series_schedule.json, saved_sequences.json — see channels.config_path),
    // so leaving them alone means the page goes on showing whichever station
    // happened to be selected when it loaded.
    //
    // That is not a cosmetic staleness. Reported on air 2026-11-18: the guide
    // listed Coronation Street while You've Been Framed was playing, and
    // Channel B appeared to have almost nothing scheduled — the engine and the
    // player agreed with each other throughout, and only the VIEW was wrong.
    // An operator cannot tell a stale listing from a station playing the wrong
    // programme, so this reads as a serious playout fault when it is a refresh
    // that never happened.
    const perChannel = ['loadSchedule', 'loadRecurringSlots', 'loadSeriesLibrary',
                        'loadSavedSequences', 'loadTranscode', 'loadCoverageIfShown', 'loadTeletext', 'loadNews'];
    for (const fn of perChannel) {
        try { if (typeof window[fn] === 'function') window[fn](); }
        catch (e) { /* one panel failing must not stop the rest refreshing */ }
    }
    // The rundown is the expensive one — it projects a whole day element by
    // element — so it is rebuilt only when it is actually on screen, the same
    // rule the schedule-save path already uses.
    try {
        if (document.querySelector('.panel[data-panel="rundown"]')?.classList.contains('active')
            && typeof loadRundown === 'function') {
            loadRundown(rundownDay);
        }
    } catch (e) { /* not fatal */ }
}

// The name in the top left is the STATION YOU ARE EDITING. It is rendered into
// the page by Flask ({{ channel_name }}) from whichever channel is ON AIR, so
// it could only ever be right for that one — pick another station and the whole
// UI scoped to it while the masthead still said Channel A. Repainted from the same
// per-channel graphics config the branding itself comes from (see
// GraphicsGenerator._current), so the two can never disagree.
async function paintBrandForChannel() {
    const el = document.getElementById('brandName');
    if (!el) return;
    const g = await api('/api/graphics/config');
    if (!g || g.error) return;
    const name = g.channel_name || el.textContent;
    el.textContent = name;
    const logo = document.getElementById('brandLogo');
    if (logo && g.channel_short) logo.textContent = g.channel_short;
    // The tab title too — with several stations open it is the only thing
    // telling them apart.
    document.title = `${name} · Playout Control`;
}

/* ---------- API ---------- */
async function api(endpoint, method = 'GET', body = null) {
    try {
        // no-store: this is a live-data app — never let the browser serve a
        // stale cached GET (e.g. the rundown after a schedule regen).
        const opt = { method, cache: 'no-store', headers: { 'Content-Type': 'application/json' } };
        // Tell the server which channel this tab is about. It is free to
        // ignore it: everything that acts on the transmission (the Control
        // Desk, the channel switch, HDMI) is pinned to the channel on air
        // server-side — see _ON_AIR_ENDPOINTS in app.py.
        if (editingChannel !== null) opt.headers['X-Channel'] = String(editingChannel);
        if (body) opt.body = JSON.stringify(body);
        const res = await fetch(endpoint, opt);
        const json = await res.json().catch(() => ({}));
        // The optional login ended (password changed elsewhere, or switched
        // on): send this browser to the login page rather than leave every
        // panel showing "Log in first".
        if (res.status === 401 && json.login) {
            location.href = '/login?next=' + encodeURIComponent(location.pathname + location.hash);
            return { error: json.error };
        }
        if (!res.ok) return { error: json.error || `HTTP ${res.status}` };
        return json;
    } catch (e) {
        return { error: e.message };
    }
}

/* ---------- Listed times ---------- */
// Published TV listings have always been rounded: a programme billed for 9.00
// might really start at 8.58. Only the text is tidied — data-time below keeps
// the REAL minute, so the "on now" highlight and everything timing-related
// stay exact. Mirrors listing_times.round_hhmm on the Python side, which does
// the same for the teletext listings.
let _listRoundStep = 0;
function roundListed(hhmm) {
    if (!_listRoundStep || !hhmm) return hhmm;
    const m = /^(\d{1,2}):(\d{2})/.exec(String(hhmm).trim());
    if (!m) return hhmm;
    const step = _listRoundStep;
    let r = Math.floor((+m[1] * 60 + +m[2] + step / 2) / step) * step;
    r = ((r % 1440) + 1440) % 1440;
    return String(Math.floor(r / 60)).padStart(2, '0') + ':' + String(r % 60).padStart(2, '0');
}

/* ---------- Toasts ---------- */
// On-screen logo: show the numbers beside the sliders, and only the fields that
// matter for the choice of when to show it.
let dogShiftSaved = { x: 0, y: 0 };
function showDogShift(at) {
    [['X', at.x, 'left', 'right'], ['Y', at.y, 'up', 'down']].forEach(([a, v, less, more]) => {
        document.getElementById(`dogShift${a}`).value = v;
        document.getElementById(`dogShift${a}Val`).textContent = v ? `${Math.abs(v)}% ${v < 0 ? less : more}` : 'not moved';
    });
}
function syncDogTiming() {
    const el = (id) => document.getElementById(id);
    el('dogClearVal').textContent = `${el('dogClear').value}%`;
    el('dogFaintVal').textContent = `${el('dogFaint').value}%`;
    const show = el('dogShow').value;
    el('dogShowHint').style.display = show === 'always' ? 'none' : '';
    el('dogFirstField').style.display = show === 'always' ? 'none' : '';
    el('dogFaintField').style.display = show === 'first_faint' ? '' : 'none';
}

function toast(msg, type = 'info') {
    const t = document.createElement('div');
    t.className = `toast ${type}`;
    t.textContent = msg;
    document.getElementById('toasts').appendChild(t);
    setTimeout(() => { t.style.opacity = '0'; t.style.transition = 'opacity .3s'; }, 2600);
    setTimeout(() => t.remove(), 3000);
}

/* ---------- Side file preview ----------
   Plays a Library or staged-Downloads file in a docked panel, in THIS browser.
   It is not a Control Desk action: nothing here cuts to air, and the panel
   says so. Deliberately a side panel rather than a modal so the list you
   clicked from stays visible — the job is usually "what actually is this
   file", working down a folder of fresh downloads. */
function previewFile(url, name, opts) {
    const panel = document.getElementById('filePreview');
    const video = document.getElementById('filePreviewVideo');
    const err = document.getElementById('filePreviewError');
    if (!panel || !video) return;
    let { start = null, end = null } = opts || {};
    // A window in a file the browser can't open itself (.mkv, .avi, …) is
    // fetched as an MP4 excerpt the server makes as it sends — the Chernobyl
    // .mkv episodes in the VT clock queue fetched and never played. The
    // excerpt's 0 is `start` in the file; video.dataset.offset says so, for
    // anything reading the player's position (⤓ Cut at player position).
    video.dataset.offset = '0';
    try {
        const u = new URL(url, location.href);
        const p = u.searchParams.get('path') || '';
        if (u.pathname === '/api/media/stream' && start != null && end != null
                && !/\.(mp4|m4v|webm|mov)$/i.test(p)) {
            const x = new URL('/api/media/excerpt', location.href);
            x.searchParams.set('source', u.searchParams.get('source') || '');
            x.searchParams.set('path', p);
            x.searchParams.set('start', Math.max(0, start).toFixed(2));
            x.searchParams.set('end', end.toFixed(2));
            url = x.pathname + x.search;
            video.dataset.offset = String(Math.max(0, start));
            end = null; start = null;          // the excerpt IS the window
        }
    } catch (e) { /* not a URL we know: play it as given */ }
    document.getElementById('filePreviewName').textContent = name || 'Preview';
    // The tab link gets a media fragment so opening it lands in the same place.
    document.getElementById('filePreviewOpen').href = start ? `${url}#t=${Math.floor(start)}` : url;
    err.textContent = '';
    // Only reload the file when it actually changes. Re-assigning src would
    // re-fetch a 2GB file off the NAS every time you audition the next episode
    // of the SAME file, which is the common case here.
    const want = new URL(url, location.href).href;
    if (video.src !== want) video.src = url;
    if (start != null) {
        const seek = () => { try { video.currentTime = start; } catch (e) {} };
        if (video.readyState >= 1) seek(); else video.addEventListener('loadedmetadata', seek, { once: true });
    }
    // Stop at the window's end so auditioning episode 3 doesn't run on into
    // episode 4 — the boundary is the thing being judged.
    video.ontimeupdate = (end != null)
        ? () => { if (video.currentTime >= end) { video.pause(); video.ontimeupdate = null; } }
        : null;
    panel.hidden = false;
    // Some library files are containers a browser can't decode (mkv, wmv, odd
    // codecs). Say which, and point at the tab link — the file itself is fine,
    // it just isn't playable HERE, and a silent black rectangle reads as a
    // broken file when it isn't one.
    video.onerror = () => {
        err.textContent = 'This format won\'t play in the browser — try the tab link.';
    };
    video.play().catch(() => { /* autoplay refused: the controls still work */ });
}

function closeFilePreview() {
    const panel = document.getElementById('filePreview');
    const video = document.getElementById('filePreviewVideo');
    if (!panel || !video) return;
    // Drop the source, not just the panel: a hidden <video> left with a src
    // keeps the connection open and carries on pulling the file off the NAS.
    video.pause();
    video.removeAttribute('src');
    video.load();
    panel.hidden = true;
}

document.getElementById('filePreviewClose')?.addEventListener('click', closeFilePreview);
document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !document.getElementById('filePreview')?.hidden) closeFilePreview();
});

/* ---------- "E" — edit whatever is on air right now ----------
   Spotting a wrong title or a missing tag while watching, then hunting the
   file down in the Library, is the long way round to a two-second fix.

   Asks the ENGINE what it has loaded rather than reading the schedule: the
   two drift apart legitimately (a programme starts early once its closing
   ident has aired, and idents/adverts are on screen without being schedule
   rows), and editing the row the clock points at would sometimes open the
   wrong file. Fetched at the keypress, not from the status poll, so it is
   true at the moment you ask. */
async function editOnAirNow() {
    const r = await api('/api/playback/on-air-file');
    if (!r || r.error) { toast((r && r.error) || 'Could not ask the player', 'err'); return; }
    if (!r.file) { toast('Nothing is playing', 'err'); return; }
    if (!r.item) {
        // Generated interstitials (idents, cards, test patterns) have no
        // library entry and nothing to edit — say which file, so it is obvious
        // why, rather than appearing to do nothing.
        toast(`On air is ${r.file.split('/').pop()} — not a library file, so there's nothing to edit`, 'err');
        return;
    }
    metadataModal(r.item);
}

document.addEventListener('keydown', (e) => {
    if (e.key !== 'e' && e.key !== 'E') return;
    if (e.ctrlKey || e.metaKey || e.altKey) return;          // leave browser/OS chords alone
    if (document.querySelector('.modal-backdrop')) return;    // a modal is already up
    const t = e.target;
    if (t && (t.matches('input, textarea, select') || t.isContentEditable)) return;  // typing
    e.preventDefault();
    editOnAirNow();
});

// Click anywhere off the panel to close it — the panel covers part of the page
// and reaching for its ✕ is a detour when you just want the page back.
// Two things are deliberately NOT "outside":
//   - the panel itself, so using the video's own controls doesn't dismiss it;
//   - anything that OPENS a preview, so clicking the next file (or the next
//     episode's ▶) switches what is playing instead of closing and reopening,
//     which would otherwise flicker and re-fetch the file.
document.addEventListener('click', (e) => {
    const panel = document.getElementById('filePreview');
    if (!panel || panel.hidden) return;
    if (panel.contains(e.target)) return;
    if (e.target.closest('.file-play, [data-ep-play], [data-lib-play], [data-play-staged], [data-ib-play]')) return;
    // The VT-clock cut controls work WITH the player: pause it, then "Cut at
    // player position" or nudge. Closing it on those clicks would defeat them.
    if (e.target.closest('.leader-cut')) return;
    // The same for the Edit window's own players (its header thumbnail and
    // ▶ Preview, the Leader detection tools) and Split / Trim's timeline, where
    // you move the playhead while it plays. Without these the click that opened
    // the player reached here too and shut it again at once — "Preview does
    // nothing" (2026-12-13).
    if (e.target.closest('.ed-thumb, [data-role="previewBtn"], [data-role="leaderGroup"], .sp-tl')) return;
    closeFilePreview();
});

/* ---------- Modals ---------- */
// opts.onClose(how) runs once the popup is gone: how is 'cancel' (✕, Cancel,
// the backdrop, Escape) or 'done' (the code closed it after doing its job).
// A popup may set node._canClose = () => bool to ask before a cancel — the
// Edit window's "unsaved changes" — and it now covers Escape as well as clicks.
function openModal(tplId, setup, opts = {}) {
    const tpl = document.getElementById(tplId);
    const node = tpl.content.firstElementChild.cloneNode(true);
    const root = document.getElementById('modalRoot');
    let closed = false;
    const close = (how) => {
        how = how === 'done' ? 'done' : 'cancel';
        if (closed) return;
        if (how === 'cancel' && node._canClose && !node._canClose()) return;
        closed = true;
        node.remove();
        document.removeEventListener('keydown', esc);
        if (opts.onClose) opts.onClose(how);
    };
    node.addEventListener('click', (e) => {
        if (e.target === node || e.target.closest('[data-close]')) close('cancel');
    });
    // Escape closes the TOP popup only, not every one that is open.
    const esc = (e) => { if (e.key === 'Escape' && root.lastElementChild === node) close('cancel'); };
    document.addEventListener('keydown', esc);
    root.appendChild(node);
    if (setup) setup(node, close);
    return { node, close };
}

/* ---------- Time helpers ---------- */
const tmin = (t) => { const [h,m] = (t||'0:0').split(':').map(Number); return h*60+m; };
const cap = (s) => s.charAt(0).toUpperCase() + s.slice(1);
// Tidy scraped titles for display (mirror of title_utils.clean_title): yt-dlp's
// filename-safe glyphs ⧸⧹ / full-width : ? etc. + a trailing [videoid].
const cleanTitle = (s) => {
    if (!s) return s || '';
    s = s.replace(/⧸/g, '/').replace(/⧹/g, '\\').replace(/：/g, ':').replace(/？/g, '?')
         .replace(/＂/g, '"').replace(/＊/g, '*').replace(/｜/g, '|').replace(/＜/g, '<').replace(/＞/g, '>');
    s = s.replace(/\s*[\[(][A-Za-z0-9_-]{8,}[\])]\s*$/, '');
    s = s.replace(/\s*\/{2,}\s*/g, ' / ').replace(/\s*\\+\s*/g, ' ').replace(/\s{2,}/g, ' ');
    return s.replace(/^[\s\-/\\]+|[\s\-/\\]+$/g, '');
};
// Download search: a result the station may already have (library_index.py).
function dlHaveBadge(have) {
    if (!have) return '';
    // Shown from the library folder down: the drive or NAS mount above it is noise.
    const full = String(have.path || '');
    const root = sources.map(s => String(s.path || '').replace(/\/+$/, ''))
        .filter(p => p && full.startsWith(p + '/')).sort((a, b) => b.length - a.length)[0];
    const rel = root ? root.split('/').pop() + full.slice(root.length) : full.replace(/^\/(mnt|media)\/[^/]+\//, '');
    const where = rel.split('/').filter(Boolean).slice(0, -1).join(' › ') || 'staging';
    if (have.kind === 'queued') return ` <span class="dl-have is-same" title="${esc(have.path || 'staging')}">✓ In the download queue</span>`;
    return have.kind === 'same'
        ? ` <span class="dl-have is-same" title="${esc(have.path)}">✓ Already have it — ${esc(where)}</span>`
        : ` <span class="dl-have is-similar" title="${esc(have.path)}">≈ Looks like ${esc(cleanTitle(have.name))} (${esc(where)})</span>`;
}

const todayName = () => DAYS[(new Date().getDay() + 6) % 7];  // getDay() is Sun=0; DAYS starts Monday
// Minutes-since-midnight -> "HH:MM", wrapping past 24h (a late-running slot's
// breaks can land after midnight).
function fmtClock(totalMin) {
    totalMin = ((Math.round(totalMin) % 1440) + 1440) % 1440;
    const h = Math.floor(totalMin / 60), m = totalMin % 60;
    return String(h).padStart(2, '0') + ':' + String(m).padStart(2, '0');
}

/* ============================================================
   Schedule (EPG)
   ============================================================ */
let _openedOnBroadcastDay = false;

// One-off dated schedules standing in for a weekday this week (Christmas Day):
// {friday: {date, label}}. See dated_schedules.py.
let datedActive = {};

async function loadSchedule() {
    const [data, dated] = await Promise.all([api('/api/schedule'), api('/api/dated-schedules')]);
    schedule = data && !data.error ? data : {};
    datedActive = (dated && !dated.error && dated.active) || {};
    // Open on the day whose listing is actually on air. broadcastToday() needs
    // the schedule to know how far last night runs, so this cannot be settled
    // at init — the day tabs are set to the calendar day there and corrected
    // here, once, on the first load. Once only: re-running it would drag the
    // operator back off whatever day they had since clicked, and the nightly
    // schedule refresh calls this too.
    if (!_openedOnBroadcastDay) {
        _openedOnBroadcastDay = true;
        const live = broadcastToday();
        if (live !== currentDay) {
            currentDay = live;
            rundownDay = live;
            document.querySelectorAll('.day-tab[data-day]').forEach(
                t => t.classList.toggle('active', t.dataset.day === currentDay));
            // The Rundown may be open already, as it is after a change of channel, and
            // showing the calendar day's: it said Friday over Saturday's list (2 January 2027).
            if (_rundownLoad) loadRundown(live);
        }
    }
    renderEPG();
}

/* ---------- Broadcast-day ordering ----------
   A day's array is TWO runs, not one: everything up to midnight, then the
   after-midnight tail that finishes that day's night (mirrors
   _split_broadcast_day in direct_playout.py — keep the two in step).

   Flat-sorting a day by time-of-day throws that tail to the FRONT of its own
   day, which is what put "Closedown 00:00, 540m" on top of a 01:05 programme
   that actually belongs to the NEXT night: two different nights drawn on one
   axis. The stored order is already correct — the sort was destroying it.

   The wrap is unambiguous in the stored order: the one place the clock goes
   backwards, from the late evening into the small hours. */
const _WRAP_MINS = 12 * 60;

function wrapIndex(day) {
    let prev = null;
    for (let k = 0; k < day.length; k++) {
        const c = tmin(day[k].time);
        if (prev !== null && c < prev && prev >= _WRAP_MINS && c < _WRAP_MINS) return k;
        prev = c;
    }
    return -1;   // an ordinary day that ends before midnight
}

// [{p, i}] in broadcast order, carrying the STORED index — the row
// Edit/Delete/info buttons address schedule[currentDay][i], so rendered order
// and stored order no longer have to be the same thing.
function broadcastOrder(day) {
    const pairs = day.map((p, i) => ({ p, i }));
    const byTime = (a, b) => tmin(a.p.time) - tmin(b.p.time);
    const w = wrapIndex(day);
    if (w < 0) return pairs.sort(byTime);
    return pairs.slice(0, w).sort(byTime).concat(pairs.slice(w).sort(byTime));
}

// Sort a day IN PLACE, sorting WITHIN each run and never moving an item across
// the wrap — for the save path, which writes this array straight back to
// schedule.json. `wrapAt` is the wrap index taken BEFORE the array was
// mutated; pass -1 for a day that doesn't wrap.
function sortWithinBroadcastDay(day, wrapAt) {
    const byTime = (a, b) => tmin(a.time) - tmin(b.time);
    if (wrapAt < 0) { day.sort(byTime); return day; }
    const head = day.slice(0, wrapAt).sort(byTime);
    const tail = day.slice(wrapAt).sort(byTime);
    day.length = 0;
    Array.prototype.push.apply(day, head.concat(tail));
    return day;
}

// Where a NEWLY ADDED slot goes in a day that runs past midnight: into the
// after-midnight tail only if its time actually falls inside the span that
// tail already covers, otherwise into the main run. Without the span test an
// ordinary 10:00 addition — a small number, but nowhere near the small hours —
// sorted into the tail and appeared after the sign-off.
// Returns where the wrap sits AFTER the insert, so the caller doesn't have to
// re-derive it (inserting into the main run pushes the wrap along by one).
function insertIntoBroadcastDay(day, prog, wrapAt) {
    if (wrapAt < 0) { day.push(prog); return -1; }
    const tail = day.slice(wrapAt).map(p => tmin(p.time));
    const t = tmin(prog.time);
    if (t < _WRAP_MINS && t >= Math.min(...tail) && t <= Math.max(...tail)) {
        day.push(prog);              // joins the after-midnight run
        return wrapAt;
    }
    day.splice(wrapAt, 0, prog);     // joins the main run
    return wrapAt + 1;
}

// How far the PREVIOUS day's broadcast day reaches into this one, in minutes
// past midnight — the end of its after-midnight tail (which includes that
// day's own sign-off closedown). 0 when the previous day ends before midnight.
function prevDayCoversUntil(dayName) {
    const prev = DAYS[(DAYS.indexOf(dayName) + 6) % 7];
    const arr = schedule[prev] || [];
    const w = wrapIndex(arr);
    if (w < 0) return 0;
    return Math.max(...arr.slice(w).map(p => tmin(p.time) + (+p.duration || 0)));
}

// Which day's BROADCAST day is on air right now — the day whose listing the
// television is currently working through. Overnight that is YESTERDAY: a day's
// listing runs past midnight, so at 01:35 on Monday what is on screen is the
// tail of SUNDAY's listing and lives in Sunday's array.
//
// This is what "today" has to mean for anything asking "is this row on air",
// and it is the UI half of direct_playout._running_order. Before it, the on-air
// programme was highlighted on NEITHER page overnight: Monday's, because the
// programme isn't in Monday's array, and Sunday's, because the clock said it
// wasn't Sunday.
//
// Falls back to the calendar day until the schedule has loaded, which is right
// — prevDayCoversUntil needs it, and with no data there is no tail to be in.
function broadcastToday() {
    const t = todayName();
    const now = new Date();
    const nowMin = now.getHours() * 60 + now.getMinutes();
    const y = DAYS[(DAYS.indexOf(t) + 6) % 7];
    // A listing with no after-midnight rows can still run past midnight: a film
    // that started at 23:26, or a closedown from 23:56 to eight.
    const last = (schedule[y] || []).length && wrapIndex(schedule[y]) < 0
        ? Math.max(...schedule[y].map(p => tmin(p.time) + (+p.duration || 0))) - 1440 : 0;
    return nowMin < Math.max(prevDayCoversUntil(t), last) ? y : t;
}

// How many days past the START of `day`'s broadcast day "now" is: 0 during that
// day's own hours, 1 once it has run past midnight. Matches the `day_offset`
// the rundown puts on each row, and the EPG's after-midnight tail.
function broadcastDayShift(day) {
    return (DAYS.indexOf(todayName()) - DAYS.indexOf(day) + 7) % 7;
}

// The banner over a day that is a one-off date this week: what it is, that
// edits apply to that date only, and a way back to the regular day.
function renderDatedBanner() {
    const epg = document.getElementById('epg');
    if (!epg) return;
    let el = document.getElementById('datedBanner');
    if (!el) {
        el = document.createElement('div');
        el.id = 'datedBanner';
        el.className = 'dated-banner';
        epg.before(el);
    }
    const d = datedActive[currentDay];
    if (!d) { el.hidden = true; el.innerHTML = ''; return; }
    const when = new Date(d.date + 'T12:00:00');
    const nice = when.toLocaleDateString('en-GB', { weekday: 'long', day: 'numeric', month: 'long' });
    const after = new Date(when.getTime() + 7 * 86400000)
        .toLocaleDateString('en-GB', { day: 'numeric', month: 'long' });
    el.hidden = false;
    el.innerHTML = `<b>🎄 ${esc(nice)}${d.label ? ` — ${esc(d.label)}` : ''}</b>
        <span>This ${esc(cap(currentDay))} has its own one-off schedule. Changes here apply to ${esc(nice)} only;
        rebuilds don't touch it, and the regular ${esc(cap(currentDay))} returns on ${esc(after)}.</span>
        <button type="button" class="btn btn-ghost btn-sm" data-dated-drop="${esc(d.date)}">Use the regular ${esc(cap(currentDay))} instead</button>`;
    el.querySelector('[data-dated-drop]').addEventListener('click', async () => {
        if (!confirm(`Remove the one-off schedule for ${nice}?\n\nThat day goes back to the regular ${cap(currentDay)}. This can't be undone from the panel.`)) return;
        const r = await api(`/api/dated-schedules/${d.date}`, 'DELETE');
        if (!r || r.error) { toast((r && r.error) || 'Could not remove it', 'err'); return; }
        toast(`${nice} now uses the regular ${cap(currentDay)}`, 'ok');
        await loadSchedule();
    });
}

/* ---------- Special days (special_days.py) ----------
   Saved line-ups with the date they fall on, recalled every year. The list
   window puts one on air for its next date; the editor builds the running
   order from library search and previews the laid-out day. */
const SD_MONTHS = ['January','February','March','April','May','June','July','August',
                   'September','October','November','December'];
const sdNiceDate = (iso) => new Date(iso + 'T12:00:00')
    .toLocaleDateString('en-GB', { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' });

// The Special days card sits on the Rules tab under Seasonal content. It is
// also in the template; made here too so a panel served by an older template
// (one cached before a restart) still gets it.
function ensureSpecialDaysCard() {
    let list = document.getElementById('specialDaysList');
    if (list) return list;
    const seasons = document.getElementById('seasonsTable');
    const after = seasons && seasons.closest('.card');
    if (!after) return null;
    const card = document.createElement('div');
    card.className = 'card';
    card.id = 'specialDaysCard';
    card.innerHTML = `
        <div class="panel-head" style="margin-bottom:8px">
            <h2 style="margin:0">Special days</h2>
            <button id="btnAddSpecialDay" class="btn btn-primary btn-sm">+ Add Special Day</button>
        </div>
        <p class="hint">Where Seasonal content above nudges what gets picked over weeks, a special day is one
            whole day with a line-up of its own: Christmas Day, Easter Sunday, a bank holiday. Each is saved with
            the date it falls on and kept from year to year. Putting it on air lays it out for its next date;
            that day's tab on the Schedule then shows it, and edits there change that year only. Edit it here to
            change it for every year after.</p>
        <div id="specialDaysList" class="sd-list"><p class="empty">Loading…</p></div>`;
    after.after(card);
    // Added after the tab has opened and folded its cards, so fold and wire
    // this one the same way here.
    wireCollapsibleCards();
    card.classList.add('collapsed');
    return document.getElementById('specialDaysList');
}

let _sdWired = false;
async function loadSpecialDays() {
    const list = ensureSpecialDaysCard();
    if (!list) return;
    if (!_sdWired) {
        _sdWired = true;
        document.getElementById('btnAddSpecialDay')
            ?.addEventListener('click', () => specialDayModal(null, loadSpecialDays));
    }
    const load = loadSpecialDays;
    const r = await api('/api/special-days');
    if (!r || r.error) { list.innerHTML = `<p class="empty">${esc((r && r.error) || 'Could not load')}</p>`; return; }
    if (!r.days.length) {
        list.innerHTML = '<p class="empty">No special days saved yet.</p>';
        return;
    }
    list.innerHTML = r.days.map(d => `
        <div class="sd-row" data-id="${esc(d.id)}">
            <div class="sd-row-main">
                <b>${esc(d.name)}</b>
                <span class="sd-meta">${esc(d.rule_text)} · ${d.items.length} item${d.items.length === 1 ? '' : 's'}${d.auto ? ' · on air by itself each year' : ''}</span>
                <span class="sd-meta">Next: ${d.next_date ? esc(sdNiceDate(d.next_date)) : '?'}
                    ${d.on_air ? '<span class="sd-tag ok">on air for that date</span>' : '<span class="sd-tag">not on air yet</span>'}</span>
                ${d.missing.length ? `<span class="sd-warn">⚠ ${d.missing.length} file${d.missing.length === 1 ? '' : 's'} no longer found — edit to replace</span>` : ''}
            </div>
            <div class="sd-row-btns">
                <button type="button" class="btn btn-sm btn-ghost" data-sd="edit">Edit</button>
                <button type="button" class="btn btn-sm btn-primary" data-sd="air" ${d.missing.length ? 'disabled' : ''}>${d.on_air ? 'Rebuild' : 'Put on air'} for ${d.next_date ? esc(new Date(d.next_date + 'T12:00:00').toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' })) : '?'}</button>
                <button type="button" class="btn btn-sm btn-ghost" data-sd="del" title="Forget this saved day">🗑</button>
            </div>
        </div>`).join('');
    list.querySelectorAll('.sd-row').forEach(row => {
        const d = r.days.find(x => x.id === row.dataset.id);
        row.querySelector('[data-sd="edit"]').addEventListener('click', () => specialDayModal(d, load));
        row.querySelector('[data-sd="del"]').addEventListener('click', async () => {
            if (!confirm(`Forget the saved special day "${d.name}"?\n\nA line-up already on air for a date stays until you remove it from that day's banner on the Schedule tab.`)) return;
            const x = await api(`/api/special-days/${encodeURIComponent(d.id)}`, 'DELETE');
            if (x && x.error) toast(x.error, 'err'); else load();
        });
        row.querySelector('[data-sd="air"]').addEventListener('click', async (e) => {
            const nice = sdNiceDate(d.next_date);
            if (d.on_air && !confirm(`${nice} already has its line-up.\n\nRebuild it from the saved "${d.name}"? Any changes made to that date on the Schedule tab are replaced.`)) return;
            e.target.disabled = true;
            const x = await api('/api/special-days/lay-out', 'POST',
                { name: d.name, date: d.next_date, items: d.items, save: true });
            e.target.disabled = false;
            if (!x || x.error) { toast((x && x.error) || 'Could not put it on air', 'err'); return; }
            toast(`${d.name} is on air for ${nice}`, 'ok');
            load();
            loadSchedule();
        });
    });
}

// The editor is laid out like the library's Edit window (header, section nav,
// footer) and uses its styles. Its markup lives here rather than in the page
// template so it changes with script.js, no restart needed.
const SD_EDIT_HTML = `
<div class="modal-backdrop">
  <form data-role="form" class="modal modal-edit sd-edit" autocomplete="off">
    <div class="ed-head">
      <div class="ed-thumb sd-badge" data-role="badge"><b>?</b><span></span></div>
      <div class="ed-head-main">
        <h2 data-role="title">New special day</h2>
        <div class="ed-facts" data-role="facts"></div>
        <div class="ed-chips" data-role="chips"></div>
      </div>
      <div class="ed-head-actions">
        <button type="button" class="btn btn-ghost" data-role="previewBtn">▶ Preview the day</button>
        <button type="submit" class="btn btn-primary" data-role="submit">Save</button>
        <button type="button" class="modal-x" data-close title="Close">✕</button>
      </div>
    </div>
    <div class="ed-body">
      <nav class="ed-nav">
        <button type="button" data-sec="when"><b>Name &amp; date</b><small>what it is, when it falls</small></button>
        <button type="button" data-sec="order" class="active"><b>Running order</b><small>programmes, pinned times</small></button>
        <button type="button" data-sec="preview"><b>Preview the day</b><small>real times, breaks added</small></button>
      </nav>
      <div class="ed-main">
        <section class="ed-sec" data-sec="when">
          <h3 class="ed-sec-title">Name &amp; date <span>Saved with its rule, so it comes round every year</span></h3>
          <div class="ed-group">
            <div class="ed-group-title">Identity</div>
            <div class="ed-grid">
              <div class="field ed-w2"><label>Name</label><input type="text" data-f="name" placeholder="e.g. Easter Sunday" required></div>
            </div>
          </div>
          <div class="ed-group">
            <div class="ed-group-title">Falls on</div>
            <div class="ed-grid">
              <div class="field ed-w2"><label>Rule</label>
                <select data-f="rtype">
                  <option value="fixed">The same date every year</option>
                  <option value="easter">A day around Easter (moves every year)</option>
                  <option value="nth_weekday">A weekday in a month (e.g. last Monday in August)</option>
                </select></div>
              <div class="field" data-rule="fixed"><label>Day</label><input type="number" data-f="day" min="1" max="31" value="25"></div>
              <div class="field" data-rule="fixed"><label>Month</label><select data-f="month" data-months></select></div>
              <div class="field" data-rule="easter"><label>Which day</label>
                <select data-f="offset">
                  <option value="-2">Good Friday</option><option value="-1">Easter Saturday</option>
                  <option value="0" selected>Easter Sunday</option><option value="1">Easter Monday</option>
                  <option value="-7">Palm Sunday</option><option value="-21">Mothering Sunday</option>
                </select></div>
              <div class="field" data-rule="nth_weekday"><label>Which</label>
                <select data-f="n"><option value="1">First</option><option value="2">Second</option>
                  <option value="3">Third</option><option value="4">Fourth</option><option value="-1">Last</option></select></div>
              <div class="field" data-rule="nth_weekday"><label>Weekday</label>
                <select data-f="weekday"><option value="0">Monday</option><option value="1">Tuesday</option>
                  <option value="2">Wednesday</option><option value="3">Thursday</option><option value="4">Friday</option>
                  <option value="5">Saturday</option><option value="6">Sunday</option></select></div>
              <div class="field" data-rule="nth_weekday"><label>Month</label><select data-f="nmonth" data-months></select></div>
            </div>
            <p class="hint" data-role="when"></p>
          </div>
          <div class="ed-group">
            <div class="ed-group-title">Every year</div>
            <label class="sd-check"><input type="checkbox" data-f="auto">
              <span>Put it on air by itself, three weeks before the date<br>
              <span class="hint-inline">Only if that date doesn't already have its own line-up. You can still change it on the Schedule tab before it airs.</span></span></label>
          </div>
        </section>

        <section class="ed-sec active" data-sec="order">
          <h3 class="ed-sec-title">Running order <span>In the order they go out</span></h3>
          <div class="sd-order-grid">
            <div class="ed-group">
              <div class="ed-group-title">The day <span data-role="count"></span></div>
              <p class="hint" style="margin:0 0 10px">Give an item a time to pin it there; the first item needs one. The rest
                follow on, with breaks and adverts added as on any day. Tick <b>No breaks</b> for services, the King's or
                Queen's speech and anything that shouldn't be interrupted.</p>
              <div data-role="items" class="sd-items"></div>
            </div>
            <div class="ed-group">
              <div class="ed-group-title">Add from the library</div>
              <div class="sd-search">
                <input type="search" data-role="q" placeholder="Title, series, folder or tag…" autocomplete="off" enterkeyhint="search">
                <button type="button" class="btn btn-primary" data-role="go">🔍 Search</button>
              </div>
              <div class="hint" data-role="rcount">Programmes and films only. Click one to add it to the end of the day.</div>
              <div data-role="results" class="sd-results"></div>
            </div>
          </div>
        </section>

        <section class="ed-sec" data-sec="preview">
          <h3 class="ed-sec-title">Preview the day <span data-role="pdate">Laid out exactly as it would go out</span></h3>
          <div class="ed-group">
            <div class="ed-group-title">Listing</div>
            <div data-role="preview" class="sd-preview"><p class="empty">Press <b>▶ Preview the day</b> to lay it out.</p></div>
          </div>
        </section>
      </div>
    </div>
    <div class="ed-foot">
      <span class="hint" data-role="dirtyNote"></span>
      <span class="grow"></span>
      <button type="button" class="btn btn-ghost" data-close>Cancel</button>
      <button type="submit" class="btn btn-primary">Save</button>
    </div>
  </form>
</div>`;

function specialDayModal(entry, onSaved) {
    if (!document.getElementById('tpl-special-day-edit')) {
        const t = document.createElement('template');
        t.id = 'tpl-special-day-edit';
        t.innerHTML = SD_EDIT_HTML.trim();
        document.body.appendChild(t);
    }
    const items = (entry && entry.items || []).map(it => ({ ...it }));
    openModal('tpl-special-day-edit', (node, close) => {
        const q1 = (s) => node.querySelector(s);
        const f = (k) => node.querySelector(`[data-f="${k}"]`);
        node.querySelectorAll('[data-months]').forEach(sel => {
            sel.innerHTML = SD_MONTHS.map((m, i) => `<option value="${i + 1}">${m}</option>`).join('');
        });
        f('month').value = '12';
        f('nmonth').value = '8';
        f('n').value = '-1';
        if (entry) {
            f('name').value = entry.name || '';
            f('auto').checked = !!entry.auto;
            const r = entry.rule || {};
            f('rtype').value = r.type || 'fixed';
            if (r.type === 'fixed') { f('day').value = r.day; f('month').value = String(r.month); }
            if (r.type === 'easter') f('offset').value = String(r.offset || 0);
            if (r.type === 'nth_weekday') { f('n').value = String(r.n); f('weekday').value = String(r.weekday); f('nmonth').value = String(r.month); }
        }

        // Sections, as in the Edit window.
        const show = (sec) => {
            node.querySelectorAll('.ed-nav [data-sec]').forEach(b => b.classList.toggle('active', b.dataset.sec === sec));
            node.querySelectorAll('.ed-sec').forEach(s => s.classList.toggle('active', s.dataset.sec === sec));
            q1('.ed-main').scrollTop = 0;
        };
        node.querySelectorAll('.ed-nav [data-sec]').forEach(b => b.addEventListener('click', () => show(b.dataset.sec)));
        if (!entry) show('when');

        let dirty = false;
        const markDirty = () => { dirty = true; q1('[data-role="dirtyNote"]').textContent = 'Unsaved changes'; };
        node._canClose = () => !dirty || confirm('Close without saving your changes?');
        node.addEventListener('input', (e) => { if (e.target.dataset.role !== 'q') markDirty(); });

        const rule = () => {
            const t = f('rtype').value;
            if (t === 'fixed') return { type: t, month: +f('month').value, day: +f('day').value };
            if (t === 'easter') return { type: t, offset: +f('offset').value };
            return { type: t, month: +f('nmonth').value, weekday: +f('weekday').value, n: +f('n').value };
        };
        const ruleText = () => {
            const r = rule();
            if (r.type === 'fixed') return `${r.day} ${SD_MONTHS[r.month - 1]} every year`;
            if (r.type === 'easter') return f('offset').selectedOptions[0].textContent + ' (moves with Easter)';
            return `${f('n').selectedOptions[0].textContent} ${f('weekday').selectedOptions[0].textContent} in ${SD_MONTHS[r.month - 1]}`;
        };
        // Header: date badge, name, next date, chips. The next date is the
        // server's to work out (Easter), so it's filled from a preview or the list.
        let nextIso = entry && entry.next_date;
        const head = () => {
            const name = f('name').value.trim();
            q1('[data-role="title"]').textContent = name || (entry ? 'Special day' : 'New special day');
            const b = q1('[data-role="badge"]');
            if (nextIso) {
                const d = new Date(nextIso + 'T12:00:00');
                b.querySelector('b').textContent = d.getDate();
                b.querySelector('span').textContent = d.toLocaleDateString('en-GB', { month: 'short', year: 'numeric' });
            } else {
                b.querySelector('b').textContent = '🎄';
                b.querySelector('span').textContent = '';
            }
            const pinned = items.filter(i => i.at).length;
            q1('[data-role="facts"]').textContent = [
                ruleText(),
                nextIso ? `next ${sdNiceDate(nextIso)}` : null,
                `${items.length} item${items.length === 1 ? '' : 's'}${pinned ? `, ${pinned} at a set time` : ''}`,
            ].filter(Boolean).join(' · ');
            q1('[data-role="chips"]').innerHTML = [
                f('auto').checked ? '<span class="ed-chip is-green">On air by itself each year</span>'
                                  : '<span class="ed-chip is-grey">Put on air by hand</span>',
                entry && entry.on_air ? '<span class="ed-chip is-blue">On air for its next date</span>' : '',
                entry && entry.missing && entry.missing.length ? `<span class="ed-chip is-red">${entry.missing.length} file(s) missing</span>` : '',
            ].join('');
            q1('[data-role="count"]').textContent = items.length ? `· ${items.length}` : '';
        };
        const showRule = () => {
            node.querySelectorAll('[data-rule]').forEach(el => { el.hidden = el.dataset.rule !== f('rtype').value; });
            q1('[data-role="when"]').textContent = ruleText();
        };
        node.addEventListener('change', () => { showRule(); head(); });
        f('name').addEventListener('input', head);
        showRule();

        const box = q1('[data-role="items"]');
        const render = () => {
            head();
            if (!items.length) {
                box.innerHTML = '<p class="empty">Nothing yet. Search the library and click a programme to add it.</p>';
                return;
            }
            box.innerHTML = items.map((it, i) => `
                <div class="sd-item" data-i="${i}">
                    <input type="time" class="sd-at" value="${esc(it.at || '')}" title="Pin to this start time (leave blank to follow on)">
                    <div class="sd-item-main">
                        <input type="text" class="sd-title" value="${esc(it.title || '')}">
                        <span class="sd-file" title="${esc(it.media)}">${it.type === 'films' ? '🎬 ' : ''}${esc(it.media.split('/').pop())}</span>
                    </div>
                    <label class="sd-nb"><input type="checkbox" ${it.no_breaks ? 'checked' : ''}> No breaks</label>
                    <span class="sd-item-btns">
                        <button type="button" class="btn btn-sm btn-ghost" data-mv="-1" ${i === 0 ? 'disabled' : ''} title="Move up">↑</button>
                        <button type="button" class="btn btn-sm btn-ghost" data-mv="1" ${i === items.length - 1 ? 'disabled' : ''} title="Move down">↓</button>
                        <button type="button" class="btn btn-sm btn-ghost" data-rm title="Remove">✕</button>
                    </span>
                </div>`).join('');
            box.querySelectorAll('.sd-item').forEach(row => {
                const i = +row.dataset.i;
                row.querySelector('.sd-at').addEventListener('change', (e) => { items[i].at = e.target.value; head(); });
                row.querySelector('.sd-title').addEventListener('input', (e) => { items[i].title = e.target.value; });
                row.querySelector('.sd-nb input').addEventListener('change', (e) => { items[i].no_breaks = e.target.checked; });
                row.querySelectorAll('[data-mv]').forEach(b => b.addEventListener('click', () => {
                    const j = i + Number(b.dataset.mv);
                    [items[i], items[j]] = [items[j], items[i]];
                    markDirty(); render();
                }));
                row.querySelector('[data-rm]').addEventListener('click', () => {
                    items.splice(i, 1); markDirty(); render(); markAdded();
                });
            });
        };

        // Library search: as you type, on Enter, or the Search button.
        const q = q1('[data-role="q"]');
        const results = q1('[data-role="results"]');
        const rcount = q1('[data-role="rcount"]');
        const SHOW = 60;
        let found = [], seq = 0, timer = null;
        const isProg = (x) => /^(program|programs|programme|film|films)$/.test(x.type || '');
        const nameOf = (x) => cleanTitle((x.metadata && x.metadata.title) || x.filename.replace(/\.[^.]+$/, ''));
        const markAdded = () => {
            const have = new Set(items.map(i => i.media));
            results.querySelectorAll('.sd-result').forEach(b => {
                b.classList.toggle('added', have.has(found[+b.dataset.k].path));
            });
        };
        const search = async () => {
            clearTimeout(timer);
            const term = q.value.trim();
            if (term.length < 2) { results.innerHTML = ''; rcount.textContent = 'Type at least two letters.'; return; }
            const mine = ++seq;
            rcount.textContent = 'Searching…';
            // types= narrows it on the server; the filter here covers a server
            // started before that existed, which returns every kind.
            const r = await api(`/api/library/search?q=${encodeURIComponent(term)}&types=program,film&limit=2000`);
            if (mine !== seq) return;
            if (!r || r.error) { rcount.textContent = (r && r.error) || 'Search failed'; results.innerHTML = ''; return; }
            found = (r.items || []).filter(isProg);
            rcount.textContent = !found.length ? `Nothing matches "${term}" among programmes and films.`
                : found.length > SHOW ? `${found.length} matches, first ${SHOW} shown. Add another word to narrow it.`
                : `${found.length} match${found.length === 1 ? '' : 'es'}. Click one to add it to the end of the day.`;
            results.innerHTML = found.slice(0, SHOW).map((x, k) => `
                <button type="button" class="sd-result" data-k="${k}">
                    <b>${x.type.startsWith('film') ? '🎬 ' : ''}${esc(nameOf(x))}</b>
                    <span>${esc(x.source)}${x.duration ? ` · ${Math.round(x.duration / 60)} min` : ''}${x.metadata && x.metadata.tags && x.metadata.tags.length ? ' · ' + esc(x.metadata.tags.slice(0, 4).join(', ')) : ''}</span>
                </button>`).join('');
            results.querySelectorAll('.sd-result').forEach(b => b.addEventListener('click', () => {
                const x = found[+b.dataset.k];
                items.push({ media: x.path, type: x.type.startsWith('film') ? 'films' : 'programs',
                             title: nameOf(x), ...(items.length ? {} : { at: '06:00' }) });
                markDirty(); render(); markAdded();
                box.lastElementChild && box.lastElementChild.scrollIntoView({ block: 'nearest' });
                toast(`Added "${nameOf(x)}"`, 'ok');
            }));
            markAdded();
        };
        q.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); search(); } });
        q.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(search, 300); });
        q1('[data-role="go"]').addEventListener('click', search);
        render();

        // Preview.
        const preview = q1('[data-role="preview"]');
        q1('[data-role="previewBtn"]').addEventListener('click', async (e) => {
            show('preview');
            if (!items.length) { preview.innerHTML = '<p class="empty">Add some programmes first.</p>'; return; }
            preview.innerHTML = '<p class="empty">Laying out the day…</p>';
            e.target.disabled = true;
            const r = await api('/api/special-days/lay-out', 'POST', { rule: rule(), items });
            e.target.disabled = false;
            if (!r || r.error) {
                preview.innerHTML = `<p class="sd-warn">⚠ ${esc((r && r.error) || 'Could not lay it out')}</p>`;
                return;
            }
            nextIso = r.date; head();
            q1('[data-role="pdate"]').textContent = `${sdNiceDate(r.date)}, as it would go out`;
            const rows = r.programs.filter((p, i) => !(i === 0 && p.type === 'closedown'));
            preview.innerHTML = rows.map(p => `
                <div class="sd-prow${p.type === 'closedown' ? ' muted' : ''}">
                    <span class="sd-ptime">${esc(p.time)}</span>
                    <span class="sd-ptitle">${esc(p.title)}</span>
                    <span class="sd-pdur">${p.duration} min${p.no_breaks ? ' · no breaks' : ''}</span>
                </div>`).join('');
        });

        q1('[data-role="form"]').addEventListener('submit', async (e) => {
            e.preventDefault();
            if (!f('name').value.trim()) { show('when'); f('name').focus(); toast('Give it a name', 'err'); return; }
            if (!items.length) { show('order'); toast('Add at least one programme', 'err'); return; }
            if (!items[0].at) { show('order'); toast('Give the first item a start time', 'err'); return; }
            const r = await api('/api/special-days', 'POST', { id: entry && entry.id, name: f('name').value.trim(),
                                                               rule: rule(), items, auto: f('auto').checked });
            if (!r || r.error) { toast((r && r.error) || 'Could not save', 'err'); return; }
            dirty = false;
            toast(`Saved "${f('name').value.trim()}"`, 'ok');
            close('done');
            if (onSaved) onSaved();
        });
    });
}

function renderEPG() {
    renderDatedBanner();
    // Rendered in broadcast order, NOT sorted in place. The stored array keeps
    // the order the generator wrote (which is already correct), and each row
    // carries its own stored index — so Edit/Delete still open the right item
    // without the display having to lie about the running order.
    //
    // The leading 00:00 closedown row is then trimmed to whatever the previous
    // day does NOT already cover. It exists as a playout safety net, and the
    // generator's own comment concedes it duplicates the preceding day's
    // trailing closedown — so listing it whole double-counts. Saturday runs
    // 09:00 -> 04:31 Sunday and its own closedown covers 04:31 -> 09:00, so
    // Sunday owns none of 00:00-09:00 and the 540m row is simply wrong. Trimmed
    // to nothing it disappears; partly covered it starts where the previous day
    // actually finishes. Mirrors DirectPlayout._running_order.
    const coveredUntil = prevDayCoversUntil(currentDay);
    // Where this day's after-midnight tail begins, in STORED indices. Every row
    // from here on is listed under today but actually airs TOMORROW morning, and
    // the listing has to say so — otherwise Sunday simply ends with "01:07 The
    // Golden Girls" and reads as Sunday's small hours, which is the confusion
    // reported on 2026-08-10. broadcastOrder only sorts WITHIN each run, so the
    // tail is exactly the entries whose stored index is >= the wrap.
    const wrapAt = wrapIndex(schedule[currentDay] || []);
    let _epgDayBreakShown = false;
    const epgDayBreak = (i) => {
        if (_epgDayBreakShown || wrapAt < 0 || i < wrapAt) return '';
        _epgDayBreakShown = true;
        const nextDay = DAYS[(DAYS.indexOf(currentDay) + 1) % 7] || 'the next day';
        return `<div class="epg-daybreak">↓ after midnight — ${cap(nextDay)} morning</div>`;
    };
    const day = broadcastOrder(schedule[currentDay] || []).flatMap(({ p, i }) => {
        if (!(p.type === 'closedown' && tmin(p.time) === 0 && coveredUntil > 0)) return [{ p, i }];
        const left = (+p.duration || 0) - coveredUntil;
        if (left <= 0) return [];
        return [{ p: { ...p, time: fmtClock(coveredUntil), duration: left, _trimmed: true }, i }];
    });
    const epg = document.getElementById('epg');
    if (!day.length) { epg.innerHTML = '<p class="empty">No programmes scheduled for ' + cap(currentDay) + '</p>'; return; }
    epg.innerHTML = day.map(({ p, i }) => {
        const label = cleanTitle(p.title) || (p.source ? cap(p.source) : cap(p.type));
        const sub = p.title && p.source ? ` <small>· ${p.source}</small>` : '';
        // Break times are the Rundown's to show: a guess was listed here as well, and
        // the two never agreed.
        const off = !!p.disabled;
        // Rows in the after-midnight tail air on the NEXT calendar day. The
        // now-highlight needs to know which side of the wrap a row is on, the
        // same way the rundown uses day_offset.
        const afterMidnight = wrapAt >= 0 && i >= wrapAt ? ' data-after-midnight="1"' : '';
        return epgDayBreak(i) + `<div class="epg-row"${off ? ' style="opacity:.45"' : ''}${afterMidnight} data-type="${p.type}" data-time="${tmin(p.time)}" data-duration="${p.duration || 0}"${p.media ? ` data-media="${esc(p.media)}"` : ''}${p.title ? ` data-title="${esc(p.title)}"` : ''}${off ? ' data-disabled="1"' : ''}>
            <span class="time">${roundListed(p.time)}</span>
            <span class="dur">${p.duration}m</span>
            <span class="title">${p.media ? `<a class="epg-info" data-info="${i}" title="Programme info">${label}</a>` : label}${sub} <span class="badge">${p.type}</span>${off ? ' <span class="badge">disabled</span>' : ''}</span>
            <span class="row-actions">
                <button class="btn btn-ghost btn-sm" data-edit="${i}">Edit</button>
                <button class="btn btn-ghost btn-sm" data-slot="${i}" title="This slot in ${cap(currentDay)}'s schedule — its time, length, or switching it off. Edit changes the programme itself.">Slot…</button>
                <button class="btn btn-danger btn-sm" data-del="${i}">✕</button>
            </span>
        </div>`;
    }).join('');
    applyNowHighlight();
}

/* ---------- "On air now" row highlight ---------- */
// Tracks the currently-followed row's start time so we only auto-scroll when
// the on-air item actually CHANGES (or the caller forces it, e.g. opening the
// tab) — never fighting a user who's scrolled elsewhere in the rundown.
let _epgFollowedTime = null;
// What the engine says is on screen, from /api/system-status: the file it last
// loaded, and the programme that slot belongs to (which survives that
// programme's own ad breaks). Null until the first poll lands.
let onAirFile = null;
let onAirProgramme = null;

// Is this page looking at the channel the TV is showing? What the engine reports
// (its file, its programme, how late it is running) only describes that channel.
// Held against another channel's listings it matched no row, which reads as "an
// ident or a break is on", so the marker was taken off a few seconds after the
// page opened. Another channel goes by the clock: what it would be showing now.
function pageFollowsTv() {
    return editingChannel === null || editingChannel === currentChannel;
}

/* Which row is on air.
   Prefers the FILE the engine actually has loaded over the wall clock, because
   the two drift apart by design: a programme starts early once its closing
   ident has aired, listed times are rounded on purpose, and an overrun pushes
   everything after it. Highlighting by clock meant the marker sat on a row
   that was not what you were watching.
   The clock is still the fallback — for a day that is not today (no engine
   answer applies), and for the moments when what is on screen is not a slot at
   all: idents, ad breaks, junction cards, the closedown loop. In those, no row
   is highlighted, which is the honest answer rather than pointing at whichever
   programme the clock has landed inside. */
function applyNowHighlight(forceScroll = false) {
    const epg = document.getElementById('epg');
    // "Today" means the BROADCAST day on air, not the calendar day — overnight
    // the programme on screen is listed under yesterday. See broadcastToday().
    const isToday = currentDay === broadcastToday();
    // Which side of the wrap the on-air moment is on for THIS page: 0 during the
    // day's own hours, 1 once its listing has run past midnight. A row only
    // matches the clock if it sits on that same side, so viewing Monday at 01:35
    // cannot light up Monday's tail — that airs on Tuesday.
    const shift = broadcastDayShift(currentDay);
    const now = new Date();
    const nowMin = now.getHours() * 60 + now.getMinutes();
    let nowRow = null;

    const rows = Array.from(epg.querySelectorAll('.epg-row'));
    // A day can show the same thing more than once: a repeat, or the test Programme
    // every half hour. Of the rows that match, it is the one nearest the clock.
    const nearest = (same) => {
        const at = nowMin + shift * 1440, off = (r) => {
            const from = +r.dataset.time + (r.dataset.afterMidnight ? 1440 : 0);
            return Math.max(from - at, at - (from + +r.dataset.duration) + 1, 0);
        };
        return rows.filter(r => !r.dataset.disabled && same(r)).sort((a, b) => off(a) - off(b))[0] || null;
    };
    // First choice: the row whose file the engine actually has loaded.
    let fileRow = null;
    const engine = isToday && pageFollowsTv();
    if (engine && onAirFile) {
        fileRow = nearest(r => r.dataset.media && r.dataset.media === onAirFile);
    }
    // Second: an ad break INSIDE a programme is still that programme's slot —
    // the engine keeps a programme_context across its own breaks for exactly
    // this reason — so keep the marker on it rather than dropping it for three
    // minutes every break.
    if (!fileRow && engine && onAirProgramme) {
        fileRow = nearest(r => r.dataset.title && r.dataset.title === onAirProgramme);
    }
    // Otherwise the engine is on something that is not a slot at all: a
    // junction ident, the ad run between programmes, a closedown loop, a
    // Control Desk hold. Highlight nothing — the clock would point at a
    // programme that is demonstrably not what is on screen.
    const interstitial = engine && !!onAirFile && !fileRow;

    epg.querySelectorAll('.epg-row').forEach(row => {
        const start = +row.dataset.time, dur = +row.dataset.duration;
        // A tail row is only "now" when this page's broadcast day has already
        // crossed midnight, and a pre-midnight row only before it has.
        // Counted from this page's own midnight, so a row that began before
        // midnight is still "now" after it.
        const from = start + (row.dataset.afterMidnight ? 1440 : 0), at = nowMin + shift * 1440;
        const isNow = fileRow ? row === fileRow
                    : interstitial ? false
                    : (isToday && !row.dataset.disabled && at >= from && at < from + dur);
        row.classList.toggle('epg-row-now', isNow);
        if (isNow) nowRow = row;
    });
    if (nowRow && (forceScroll || nowRow.dataset.time !== _epgFollowedTime)) {
        nowRow.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
    _epgFollowedTime = nowRow ? nowRow.dataset.time : null;
}

async function saveDay(day) {
    const res = await api(`/api/schedule/${day}`, 'POST', { programs: schedule[day] || [] });
    if (res.error) toast('Save failed: ' + res.error, 'err');
    return !res.error;
}

// What moving or resizing slot `index` would do to the rest of the day, the
// way playout really treats it: every slot plays until the next one starts.
// Overlaps are never merged and nothing resumes, so the earlier of two
// overlapping programmes is cut off, and two at the same time means one of
// them doesn't air. Times are compared on the broadcast day: a slot in the
// after-midnight tail is a day later, and the slot stays on its own side of
// midnight when saved (see sortWithinBroadcastDay).
function slotClashes(day, index, time, dur) {
    const w = wrapIndex(day);
    const side = (i) => (w >= 0 && i >= w) ? 1 : 0;
    const at = (i, t) => tmin(t) + side(i) * 1440;
    const s = at(index, time), e = s + (+dur || 0);
    let same = null, prev = null, next = null;
    day.forEach((p, i) => {
        if (i === index || p.disabled || p.type === 'closedown') return;
        const ps = at(i, p.time), pe = ps + (+p.duration || 0);
        const o = { p, i, ps, pe, sameSide: side(i) === side(index) };
        if (ps === s) { same = same || o; return; }
        if (ps < s && (!prev || ps > prev.ps)) prev = o;
        if (ps > s && (!next || ps < next.ps)) next = o;
    });
    return {
        s, e, same,
        cuts: prev && prev.pe > s ? prev : null,       // we start inside it
        cutBy: next && next.ps < e ? next : null,      // the next one starts inside us
    };
}

function programModal(index = null) {
    const editing = index !== null;
    openModal('tpl-program-modal', (node, close) => {
        node.querySelector('[data-role="title"]').textContent = editing
            ? `Edit slot — ${cap(currentDay)} ${schedule[currentDay][index].time || ''}`.trim()
            : 'Add Programme';
        const srcSel = node.querySelector('[data-f="source"]');
        sources.forEach(s => srcSel.insertAdjacentHTML('beforeend', `<option value="${s.name}">${s.name}</option>`));
        const f = (k) => node.querySelector(`[data-f="${k}"]`);
        if (editing) {
            const p = schedule[currentDay][index];
            f('time').value = p.time || '';
            f('duration').value = p.duration || 30;
            // Editing a slot only MOVES it. Its type, source, title and length
            // belong to the programme and the rebuild, not to this form, so
            // they are shown but not editable (saving through here used to
            // turn a closedown row or a film into a "program"). Deleting is
            // the ✕ on the row.
            ['duration', 'type', 'source', 'title'].forEach(k => {
                const fld = f(k).closest('.field');
                if (fld) fld.hidden = true;
            });
            const facts = document.createElement('div');
            facts.className = 'field span2 hint';
            facts.innerHTML = `<b>${esc(cleanTitle(p.title) || cap(p.type || 'slot'))}</b> · ${esc(p.type || '')} · ${+p.duration || 0} min`
                + (p.source ? ` · ${esc(p.source)}` : '')
                + '<br>Only the start time changes here. The length comes from the programme itself.';
            f('time').closest('.field').before(facts);
            f('time').closest('.field').classList.add('span2');
            f('source').value = p.source || '';
            f('title').value = p.title || '';

            // Disable/Delete — remove a scheduled slot from the playout (a
            // reversible skip, or a permanent removal) without leaving the
            // editor, same actions the Library page offers per-file.
            const zone = node.querySelector('[data-role="dangerZone"]');
            zone.style.display = 'flex';
            node.querySelector('[data-role="deleteBtn"]').hidden = true;
            const toggleBtn = node.querySelector('[data-role="toggleDisabled"]');
            const setToggleLabel = () => {
                toggleBtn.textContent = schedule[currentDay][index].disabled ? 'Enable' : 'Disable';
            };
            setToggleLabel();
            toggleBtn.addEventListener('click', async () => {
                const slot = schedule[currentDay][index];
                slot.disabled = !slot.disabled;
                if (await saveDay(currentDay)) {
                    toast(slot.disabled ? 'Disabled — will be skipped in the playout' : 'Enabled', 'ok');
                    setToggleLabel();
                    renderEPG();
                } else {
                    slot.disabled = !slot.disabled;   // save failed — revert
                }
            });
            node.querySelector('[data-role="deleteBtn"]').addEventListener('click', async () => {
                const p2 = schedule[currentDay][index];
                if (!confirm(`Remove this programme from ${cap(currentDay)}'s schedule?\n\n${p2.title || p2.type}, ${p2.time}`)) return;
                schedule[currentDay] = schedule[currentDay].filter(x => x !== p2);
                if (await saveDay(currentDay)) { toast('Programme removed', 'ok'); renderEPG(); close(); }
            });

            // Clash check: say what moving or resizing this slot does to its
            // neighbours before it is saved, and offer a swap when it would
            // land on another programme.
            const name = (q) => esc(cleanTitle(q.title) || cap(q.type || 'slot'));
            const origTime = p.time, origDur = +p.duration || 0;
            const box = document.createElement('div');
            box.className = 'slot-clash span2';
            node.querySelector('.modal-foot').before(box);
            const paint = () => {
                const day = schedule[currentDay] || [];
                const me = day[index];
                const t = f('time').value, d = +me?.duration || 0;
                if (!me || !t) { box.innerHTML = ''; return; }
                const c = slotClashes(day, index, t, d);
                const lines = [];
                if (c.same) lines.push(`<li class="bad"><b>${name(c.same.p)}</b> also starts at ${fmtClock(c.s)}. Two slots at the same time means <b>one of them won't air</b>.</li>`);
                if (c.cuts) lines.push(`<li class="bad"><b>${name(c.cuts.p)}</b> (${fmtClock(c.cuts.ps)}, ${c.cuts.pe - c.cuts.ps} min) would be <b>cut off at ${fmtClock(c.s)}</b>, ${c.cuts.pe - c.s} min before its end. It does not carry on afterwards.</li>`);
                if (c.cutBy) lines.push(`<li class="bad">This would be <b>cut off at ${fmtClock(c.cutBy.ps)}</b>, ${c.e - c.cutBy.ps} min early, when <b>${name(c.cutBy.p)}</b> starts.</li>`);
                if (t !== origTime) lines.push(`<li>Nothing moves up into its old place (${fmtClock(tmin(origTime))}–${fmtClock(tmin(origTime) + origDur)}): the station fills that time with adverts and short filler until the next programme.</li>`);
                if (lines.length && currentDay === broadcastToday())
                    lines.push(`<li>This is today: the station takes up the change when the programme on air now ends, not the moment you save.</li>`);
                const target = c.same || c.cuts;
                const canSwap = target && target.sameSide && t !== origTime;
                box.innerHTML = lines.length ? `<ul>${lines.join('')}</ul>` + (canSwap
                    ? `<button type="button" class="btn btn-ghost btn-sm" data-role="swapBtn" title="Swaps the two slots' times as they are saved now — other changes in this form are not saved">⇄ Swap with ${name(target.p)} instead — it moves to ${esc(origTime)}</button>`
                    : '') : '';
                const sw = box.querySelector('[data-role="swapBtn"]');
                if (sw) sw.addEventListener('click', () => swapWith(target.i));
            };
            const swapWith = async (j) => {
                const day = schedule[currentDay];
                const me = day[index], other = day[j];
                if (!me || !other) return;
                const a = me.time, b = other.time;
                const lens = (+me.duration || 0) !== (+other.duration || 0)
                    ? `\n\nThey are different lengths (${me.duration} and ${other.duration} min), so check the times either side afterwards.` : '';
                if (!confirm(`Swap these two slots?\n\n${cleanTitle(me.title) || me.type} moves to ${b}\n${cleanTitle(other.title) || other.type} moves to ${a}${lens}`)) return;
                const wrapAt = wrapIndex(day);
                me.time = b; other.time = a;
                sortWithinBroadcastDay(day, wrapAt);
                if (await saveDay(currentDay)) { toast('Swapped', 'ok'); renderEPG(); close(); }
                else { me.time = a; other.time = b; sortWithinBroadcastDay(day, wrapAt); }
            };
            f('time').addEventListener('input', paint);
            paint();
        }
        node.querySelector('[data-role="form"]').addEventListener('submit', async (e) => {
            e.preventDefault();
            if (editing) {
                // Time only — see above. Everything else is kept as stored.
                const day = schedule[currentDay];
                const t = f('time').value;
                if (!t || !day[index]) return;
                const old = day[index].time;
                const wrapAt = wrapIndex(day);
                day[index] = { ...day[index], time: t };
                sortWithinBroadcastDay(day, wrapAt);
                if (await saveDay(currentDay)) { toast(t === old ? 'No change' : `Moved to ${t}`, 'ok'); renderEPG(); close(); }
                return;
            }
            const prog = {
                ...(editing ? schedule[currentDay][index] : {}),
                time: f('time').value,
                duration: parseInt(f('duration').value) || 30,
                type: f('type').value,
                title: f('title').value.trim(),
            };
            if (f('source').value) prog.source = f('source').value;
            if (!prog.title) delete prog.title;
            schedule[currentDay] = schedule[currentDay] || [];
            // The wrap is read BEFORE the array is touched — afterwards the
            // edit itself can move it. Sorting is then done WITHIN each run
            // only. A flat sort here was destructive: this array is saved
            // straight back to schedule.json, so editing any programme on a day
            // that runs past midnight permanently re-ordered its after-midnight
            // tail to the front of the file. Once that happened the wrap was
            // gone and nothing could tell the tail apart from early-morning
            // programming — the bug baked in, unrecoverable.
            let wrapAt = wrapIndex(schedule[currentDay]);
            // An edit replaces in place, so the wrap can't move; an insert
            // reports where it ended up.
            if (editing) schedule[currentDay][index] = prog;
            else wrapAt = insertIntoBroadcastDay(schedule[currentDay], prog, wrapAt);
            sortWithinBroadcastDay(schedule[currentDay], wrapAt);
            if (await saveDay(currentDay)) { toast(editing ? 'Programme updated' : 'Programme added', 'ok'); renderEPG(); close(); }
        });
    });
}

/* ============================================================
   Line-up grid — every folder against every channel
   ============================================================
   The one place a channel's folders are chosen for the whole library. Each
   source is a row you can open, each folder underneath it, and one column per
   channel. Every tick is its own additive call (see channels.set_lineup_*), so
   two people editing different channels cannot overwrite each other and a
   half-finished grid is never a half-saved channel. */
let lineupData = null;
let lineupOpen = {};        // source name -> folders expanded
let lineupDeep = {};        // "source|folder" -> the folders inside it expanded
let lineupPick = {};        // "channel|source" -> choosing folders in a whole source
// The ticked folder that already covers `rel` ("Shows" covers "Shows/Minder"), the
// same rule channels.allows_path schedules by. '' is the loose files only.
const coveringFolder = (picked, rel) => picked.find(p => p && rel.startsWith(p + '/'));

async function loadLineupGrid() {
    const box = document.getElementById('lineupGrid');
    if (!box) return;
    box.innerHTML = '<p class="empty">Loading…</p>';
    const r = await api('/api/channels/lineup');
    if (!r || r.error) { box.innerHTML = `<p class="empty">${esc((r && r.error) || 'Could not load the line-up')}</p>`; return; }
    lineupData = r;
    renderLineupGrid();
}

function renderLineupGrid() {
    const box = document.getElementById('lineupGrid');
    if (!box || !lineupData) return;
    const chans = lineupData.channels || [];
    const head = chans.map(c => `<th style="text-align:center;white-space:nowrap">${esc(String(c.number))} · ${esc(c.name)}`
        + (c.number === lineupData.current ? ' <span class="muted">(on air)</span>' : '') + '</th>').join('');
    const rows = [];
    for (const s of (lineupData.sources || [])) {
        const open = !!lineupOpen[s.name];
        const cells = chans.map(c => {
            const st = (s.channels || {})[String(c.number)] || {};
            const label = st.in_lineup ? (st.whole ? 'whole source' : `${(st.folders || []).length} folder(s)`) : 'not used';
            return `<td style="text-align:center">
                <input type="checkbox" ${st.in_lineup ? 'checked' : ''}
                       data-lg-src="${esc(s.name)}" data-lg-ch="${c.number}" title="${esc(label)}">
                <div class="muted" style="font-size:.72rem">${esc(label)}</div>
                ${open && st.in_lineup && st.whole && (s.folders || []).length
                    ? `<button type="button" class="btn btn-ghost btn-sm" data-lg-pick="${esc(c.number + '|' + s.name)}">${
                        lineupPick[c.number + '|' + s.name] ? 'Cancel' : 'Choose folders'}</button>` : ''}</td>`;
        }).join('');
        rows.push(`<tr style="border-top:1px solid var(--line,#333)">
            <td><button type="button" class="btn btn-ghost btn-sm" data-lg-toggle="${esc(s.name)}"
                        style="min-width:26px">${open ? '▾' : '▸'}</button>
                <strong>${esc(s.name)}</strong>
                <span class="muted">${s.file_count ?? 0} file(s)${s.enabled === false ? ' · disabled' : ''}</span></td>
            ${cells}</tr>`);
        if (!open) continue;
        // Each folder straight above its own contents ("Both", "Both/Kids", "Both 2").
        const key = (f) => f.rel.replace(/\//g, '\u0001');
        const folderRows = [{ rel: '', count: s.root_count || 0 }].concat(
            [...(s.folders || [])].sort((a, b) => (key(a) < key(b) ? -1 : 1)));
        const inside = (rel) => (s.folders || []).filter(x => x.rel.startsWith(rel + '/'));
        for (const f of folderRows) {
            // One level at a time: a folder shows once everything above it is open.
            const parts = f.rel.split('/');
            if (parts.some((_, i) => i && !lineupDeep[s.name + '|' + parts.slice(0, i).join('/')])) continue;
            const kids = f.rel ? inside(f.rel) : [];
            const deep = !!lineupDeep[s.name + '|' + f.rel];
            const fcells = chans.map(c => {
                const st = (s.channels || {})[String(c.number)] || {};
                const picked = st.folders || [];
                // Included by something above it: shown ticked, and greyed
                // because the tick to change is the one it comes from.
                const via = !st.in_lineup ? ''
                    : st.whole ? (lineupPick[c.number + '|' + s.name] ? '' : 'the whole source')
                    : (coveringFolder(picked, f.rel) || '');
                const on = !!via || picked.includes(f.rel);
                // Closed, a tick further down would be out of sight.
                const below = !on && !deep && st.in_lineup ? kids.filter(k => picked.includes(k.rel)).length : 0;
                // A folder tick under a source the channel does not use at all
                // would be a setting with no effect — offered, but said so.
                return `<td style="text-align:center"><input type="checkbox" ${on ? 'checked' : ''} ${via ? 'disabled' : ''}
                          data-lg-src="${esc(s.name)}" data-lg-ch="${c.number}" data-lg-folder="${esc(f.rel)}"
                          data-lg-whole="${st.whole ? '1' : ''}"
                          title="${via ? esc('Included with ' + via) : st.in_lineup ? '' : 'This channel does not use this source'}">${
                          below ? `<div class="muted" style="font-size:.72rem">${below} inside</div>` : ''}</td>`;
            }).join('');
            const total = kids.reduce((n, k) => n + k.count, f.count);
            rows.push(`<tr><td style="padding-left:${34 + (parts.length - 1) * 24}px">
                ${kids.length ? `<button type="button" class="btn btn-ghost btn-sm" data-lg-deep="${esc(s.name + '|' + f.rel)}"
                        aria-label="Folders inside ${esc(f.rel)}" style="min-width:26px">${deep ? '▾' : '▸'}</button>`
                    : '<span style="display:inline-block;width:30px"></span>'}
                <span title="${esc(f.rel)}">${f.rel ? esc(parts[parts.length - 1]) : '<em>files loose in the source root</em>'}</span>
                <span class="muted">${total} file(s)</span></td>${fcells}</tr>`);
        }
    }
    box.innerHTML = `<div style="overflow-x:auto"><table class="lib-table" style="min-width:520px">
        <thead><tr><th>Source / folder</th>${head}</tr></thead><tbody>${rows.join('')}</tbody></table></div>`;
    box.querySelectorAll('[data-lg-toggle]').forEach(b => b.addEventListener('click', () => {
        lineupOpen[b.dataset.lgToggle] = !lineupOpen[b.dataset.lgToggle];
        renderLineupGrid();
    }));
    box.querySelectorAll('[data-lg-deep]').forEach(b => b.addEventListener('click', () => {
        lineupDeep[b.dataset.lgDeep] = !lineupDeep[b.dataset.lgDeep];
        renderLineupGrid();
    }));
    box.querySelectorAll('[data-lg-pick]').forEach(b => b.addEventListener('click', () => {
        lineupPick[b.dataset.lgPick] = !lineupPick[b.dataset.lgPick];
        renderLineupGrid();
    }));
    box.querySelectorAll('input[data-lg-src]').forEach(cb => cb.addEventListener('change', () => onLineupTick(cb)));
}

async function onLineupTick(cb) {
    const source = cb.dataset.lgSrc;
    const ch = +cb.dataset.lgCh;
    const folder = cb.dataset.lgFolder;
    const add = cb.checked;
    cb.disabled = true;
    let r;
    if (folder === undefined) {
        r = await api(`/api/channels/${ch}/lineup/source`, 'POST', { source, add });
    } else {
        // Narrowing a whole source is a big consequence for one tick — the same
        // confirmation the Library panel asks for, and for the same reason.
        if (add && cb.dataset.lgWhole === '1' && !confirm(
            `"${source}" is currently used WHOLE on channel ${ch}.\n\n`
            + `Ticking "${folder || 'the source root'}" narrows it to just the folders you tick — `
            + `everything else in "${source}" stops being scheduled on that channel.\n\nGo ahead?`)) {
            cb.checked = false; cb.disabled = false; return;
        }
        r = await api(`/api/channels/${ch}/lineup`, 'POST', { source, folder, add });
    }
    cb.disabled = false;
    if (!r || r.error) { toast((r && r.error) || 'Could not change the line-up', 'err'); cb.checked = !add; return; }
    toast('Line-up updated', 'ok');
    lineupPick = {};
    loadLineupGrid();       // re-read rather than patch: the source/folder rules interact
}

document.getElementById('btnReloadLineup')?.addEventListener('click', loadLineupGrid);

/* ============================================================
   Media sources
   ============================================================ */
async function loadSources() {
    const data = await api('/api/media-sources/config');
    sources = data && data.sources ? data.sources : [];
    renderSources();
    renderLibrarySourceTabs();
    renderCdSources();
}

/* ============================================================
   NAS servers + storage offload
   ============================================================ */
let nasServers = [];

async function loadNasServers() {
    const data = await api('/api/nas-servers');
    nasServers = (data && data.servers) || [];
    const list = document.getElementById('nasServersList');
    if (!list) return;
    if (!nasServers.length) { list.innerHTML = '<p class="empty">None configured.</p>'; return; }
    list.innerHTML = nasServers.map(s => `
        <div class="stack-row" style="gap:8px;align-items:center;padding:4px 0">
            <span style="font-size:1.1em">${s.mounted ? '🟢' : '🔴'}</span>
            <strong>${s.name}</strong>
            <span class="muted">\\\\${s.host}\\${s.share} → ${s.mount_point}</span>
            ${s.managed ? '' : '<span class="hint-inline">(pre-existing, not managed here)</span>'}
            <span class="grow"></span>
            <button type="button" class="btn btn-danger btn-sm" data-nas-remove="${encodeURIComponent(s.name)}">Remove</button>
        </div>`).join('');
    list.querySelectorAll('[data-nas-remove]').forEach(btn => {
        btn.addEventListener('click', () => removeNasServer(decodeURIComponent(btn.dataset.nasRemove)));
    });
}

async function removeNasServer(name) {
    const s = nasServers.find(x => x.name === name) || {};
    // Two genuinely different actions behind one button, so say which one this
    // is: the app can only really unmount what it mounted itself (slots 2-4).
    const appMounted = s.managed && s.slot >= 2;
    const msg = appMounted
        ? `Remove “${name}”?\n\nIt will be unmounted and its /etc/fstab entry and saved credentials removed. Files on the NAS itself are not touched.`
        : `Remove “${name}” from this list?\n\nThis share was set up outside the app (in /etc/fstab), so it stays mounted — it just won't be listed here any more.`;
    if (!confirm(msg)) return;
    const r = await api(`/api/nas-servers/${encodeURIComponent(name)}`, 'DELETE');
    if (r && r.error) { toast(r.error, 'err'); return; }
    toast(r.unmounted ? `“${name}” unmounted and removed`
                      : `“${name}” removed from the list${r.still_mounted ? ' (still mounted by the OS)' : ''}`, 'ok');
    loadNasServers();
    loadStorage();          // a category's server may no longer be listed
}

function nasServerModal() {
    openModal('tpl-nas-server-modal', (node, close) => {
        const f = (k) => node.querySelector(`[data-f="${k}"]`);
        const authSel = f('auth');
        const credFields = node.querySelectorAll('[data-role="credFields"]');
        const syncCredFields = () => {
            const show = authSel.value === 'credentials';
            credFields.forEach(el => { el.style.display = show ? '' : 'none'; });
        };
        authSel.addEventListener('change', syncCredFields);
        syncCredFields();

        node.querySelector('[data-role="form"]').addEventListener('submit', async (e) => {
            e.preventDefault();
            const body = {
                name: f('name').value.trim(),
                host: f('host').value.trim(),
                share: f('share').value.trim(),
                auth: authSel.value,
                username: f('username').value.trim(),
                password: f('password').value,
            };
            const btn = node.querySelector('[data-role="submit"]');
            btn.disabled = true; btn.textContent = 'Mounting…';
            const r = await api('/api/nas-servers', 'POST', body);
            btn.disabled = false; btn.textContent = 'Mount & Add';
            if (r.error) { toast(r.error, 'err'); return; }
            toast(`${body.name} mounted`, 'ok');
            close();
            loadNasServers();
        });
    });
}
document.getElementById('btnAddNasServer')?.addEventListener('click', () => nasServerModal());

function fmtBytes(n) {
    if (!n) return '0 B';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let i = 0;
    while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
    return `${n.toFixed(i === 0 ? 0 : 1)} ${units[i]}`;
}

async function loadDiskOverview() {
    const data = await api('/api/storage/disk-overview');
    const disks = (data && data.disks) || [];
    const el = document.getElementById('diskOverview');
    if (!el) return;
    if (!disks.length) { el.innerHTML = ''; return; }
    el.innerHTML = `<table class="lib-table" style="margin-bottom:4px"><thead><tr><th>Disk</th><th>Used</th><th>Free</th><th>Total</th><th style="min-width:120px"></th></tr></thead><tbody>` +
        disks.map(d => {
            const pct = d.total_bytes ? Math.round(100 * d.used_bytes / d.total_bytes) : 0;
            const barColor = pct >= 90 ? 'var(--danger, #d33)' : pct >= 75 ? 'var(--warn, #d90)' : 'var(--accent)';
            return `<tr>
                <td>${d.name}<div class="muted" style="font-size:.8em">${d.path}</div></td>
                <td>${fmtBytes(d.used_bytes)}</td>
                <td>${fmtBytes(d.free_bytes)}</td>
                <td>${fmtBytes(d.total_bytes)}</td>
                <td><div style="background:var(--panel-2);border-radius:4px;overflow:hidden;height:8px">
                    <div style="width:${pct}%;background:${barColor};height:100%"></div>
                </div><div class="muted" style="font-size:.75em">${pct}%</div></td>
            </tr>`;
        }).join('') + `</tbody></table>`;
}

async function loadStorage() {
    const data = await api('/api/storage/status');
    const cats = (data && data.categories) || [];
    const list = document.getElementById('storageList');
    if (!list) return;
    if (!cats.length) { list.innerHTML = '<p class="empty">Nothing to show.</p>'; return; }
    // Which NAS "Remote" can mean. More than one registered => the choice has to
    // be shown, otherwise "Remote" silently means whichever one the backend
    // defaults to and there's no way to tell, let alone choose.
    const srv = await api('/api/storage/servers');
    const servers = (srv && srv.servers) || [];
    const serverPicker = (c) => {
        if (servers.length < 2) return '';
        const opts = servers.map(s =>
            `<option value="${s.mount_point}"${s.mount_point === c.mount_point ? ' selected' : ''}>${s.name}</option>`).join('');
        return `<select data-storage-server="${c.category}" data-risky="${c.risky}" style="max-width:170px"
                        title="Which NAS this is stored on"${c.state === 'remote' ? '' : ' disabled'}>${opts}</select>`;
    };
    list.innerHTML = cats.map(c => `
        <div class="stack-row" style="gap:10px;align-items:center;padding:6px 0;border-bottom:1px solid var(--line)">
            <div style="flex:1">
                <strong>${c.label}</strong>${c.risky ? ' <span class="hint-inline">(read live on air)</span>' : ''}
                <div class="muted">${fmtBytes(c.size_bytes)} · ${c.state}${c.state === 'remote' && c.server ? ` on ${c.server}` : ''}${c.state === 'remote' && !c.reachable ? ' — ⚠ NAS unreachable' : ''}</div>
            </div>
            ${serverPicker(c)}
            <label class="switch-row" style="margin:0">
                <span class="hint-inline">${c.state === 'remote' ? 'Remote' : 'Local'}</span>
                <span class="switch"><input type="checkbox" data-storage-toggle="${c.category}" data-risky="${c.risky}" ${c.state === 'remote' ? 'checked' : ''}><span class="slider"></span></span>
            </label>
        </div>`).join('');
    list.querySelectorAll('[data-storage-toggle]').forEach(input => {
        input.addEventListener('change', () => onStorageToggle(input));
    });
    // Changing the picker while already remote MOVES the files to that NAS.
    list.querySelectorAll('[data-storage-server]').forEach(sel => {
        sel.addEventListener('change', () => {
            const category = sel.dataset.storageServer;
            const name = sel.options[sel.selectedIndex]?.text || sel.value;
            if (!confirm(`Move ${category} to “${name}”?\n\nIts files will be transferred to that NAS.`)) {
                loadStorage();      // put the picker back
                return;
            }
            migrateStorage(category, 'remote', sel.value, sel.dataset.risky === 'true');
        });
    });
}

async function onStorageToggle(input) {
    const category = input.dataset.storageToggle;
    const target = input.checked ? 'remote' : 'local';
    // Send the NAS shown alongside this row, so switching to Remote goes where
    // the picker says rather than to the backend's default server.
    const sel = input.closest('.stack-row')?.querySelector('[data-storage-server]');
    const ok = await migrateStorage(category, target, target === 'remote' ? (sel?.value || null) : null,
                                    input.dataset.risky === 'true', input);
    if (!ok) input.checked = !input.checked;
}

async function migrateStorage(category, target, server, risky, input = null) {
    let confirmRisk = false;
    if (risky && target === 'remote') {
        if (!confirm('This category is read live while on air — moving it to the NAS means a network hiccup could black the screen. Move it anyway?')) {
            return false;
        }
        confirmRisk = true;
    }
    if (input) input.disabled = true;
    const res = await api(`/api/storage/${category}/migrate`, 'POST',
                          { target, confirm_risk: confirmRisk, server });
    if (res.error) {
        toast('Failed: ' + res.error, 'err');
        if (input) input.disabled = false;
        return false;
    }
    toast(`Moving ${category} to ${target}…`, 'ok');
    pollStorageJob();
    return true;
}

async function pollStorageJob() {
    const job = await api('/api/storage/job');
    if (job.status === 'running') {
        setTimeout(pollStorageJob, 2000);
        return;
    }
    if (job.status === 'error') toast(`Storage move failed: ${job.error}`, 'err');
    else if (job.status === 'done') toast('Storage move complete', 'ok');
    loadStorage();
}

async function loadCacheJanitor() {
    const s = await api('/api/cache-janitor/status');
    if (!s || !s.config) return;
    document.getElementById('cacheJanitorEnabled').checked = !!s.config.enabled;
    document.getElementById('cacheJanitorMaxGb').value = s.config.max_size_gb;
    document.getElementById('cacheJanitorMinAge').value = s.config.min_age_hours;
    document.getElementById('cacheJanitorDynMaxGb').value = s.config.producer_dynamic_max_size_gb;
    document.getElementById('cacheJanitorDynMinAge').value = s.config.producer_dynamic_min_age_hours;
    document.getElementById('cacheJanitorDynPngAge').value = s.config.producer_dynamic_png_max_age_hours;
    const el = document.getElementById('cacheJanitorStatus');
    if (el) {
        el.textContent = `Render cache: ${fmtBytes(s.current_size_bytes)} of ${fmtBytes(s.cap_bytes)} cap` +
            (s.over_cap ? ' — over cap, will trim on next pass' : '');
    }
    const dynEl = document.getElementById('cacheJanitorDynStatus');
    if (dynEl && s.producer_dynamic) {
        const d = s.producer_dynamic;
        dynEl.textContent = `Producer scratch: ${fmtBytes(d.current_size_bytes)} of ${fmtBytes(d.cap_bytes)} cap` +
            (d.over_cap ? ' — over cap, will trim on next pass' : '');
    }
}

document.getElementById('btnSaveCacheJanitor')?.addEventListener('click', async () => {
    const res = await api('/api/cache-janitor/config', 'POST', {
        enabled: document.getElementById('cacheJanitorEnabled').checked,
        max_size_gb: parseFloat(document.getElementById('cacheJanitorMaxGb').value) || 8,
        min_age_hours: parseInt(document.getElementById('cacheJanitorMinAge').value) || 24,
        producer_dynamic_max_size_gb: parseFloat(document.getElementById('cacheJanitorDynMaxGb').value) || 1.0,
        producer_dynamic_min_age_hours: parseInt(document.getElementById('cacheJanitorDynMinAge').value) || 48,
        producer_dynamic_png_max_age_hours: parseInt(document.getElementById('cacheJanitorDynPngAge').value) || 6,
    });
    if (res.error) toast('Failed: ' + res.error, 'err');
    else { toast('Saved', 'ok'); loadCacheJanitor(); }
});

document.getElementById('btnRunCacheJanitor')?.addEventListener('click', async () => {
    const btn = document.getElementById('btnRunCacheJanitor');
    btn.disabled = true; btn.textContent = 'Running…';
    const res = await api('/api/cache-janitor/run-now', 'POST', {});
    btn.disabled = false; btn.textContent = '▶ Run cleanup now';
    if (res.error) { toast('Failed: ' + res.error, 'err'); return; }
    toast(res.evicted ? `Freed ${fmtBytes(res.freed_bytes)} (${res.evicted} entries)` : 'Nothing to evict', 'ok');
    loadCacheJanitor();
    loadDiskOverview();
});

function usePrUploadedImage(path) {
    const field = document.getElementById('prEditImagePath');
    if (!field || !path) return;
    field.value = path;
    // A fixed picture is only drawn when the element is on "static" — leaving
    // it on "poster"/"weather_map" would quietly ignore the file just chosen,
    // which looks like the upload failed.
    const src = document.getElementById('prEditSource');
    if (src && src.value !== 'static') src.value = 'static';
    updateSelectedPrElement();
    selectPrElement(prSelectedId);
}

async function renderPrUploadedImages(list) {
    const box = document.getElementById('prUploadedImages');
    if (!box) return;
    if (!list) {
        const r = await api('/api/producer/images');
        list = (r && r.images) || [];
    }
    const esc = (s) => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
    box.innerHTML = list.length
        ? 'Uploaded: ' + list.slice(0, 12).map(i =>
            `<a href="#" data-pr-image="${esc(i.path)}" title="${esc(i.size_kb)} kB — click to use on this element">${esc(i.name)}</a>`
          ).join(' · ')
        : '';
}

async function loadSubtitles() {
    const s = await api('/api/subtitles');
    if (!s || !s.config) return;
    document.getElementById('subtitlesEnabled').checked = !!s.config.enabled;
    document.getElementById('subtitlesAdverts').checked = !!s.config.adverts;
    const ad = s.adverts || {};
    document.getElementById('subtitleAdvertStatus').textContent = !s.config.adverts ? 'Promo trailers always have theirs.'
        : [`${ad.done} done`, ad.no_words && `${ad.no_words} with no words`, ad.failed && `${ad.failed} could not be read`,
           ad.left != null && `${ad.left} to go`, ad.current ? `listening to "${ad.current}"` : ad.why && `waiting: ${ad.why}`]
            .filter(Boolean).join(' · ');
    paintCardStates();
    document.getElementById('subtitlesDaysAhead').value = s.config.days_ahead;
    document.getElementById('subtitlesThreads').value = s.config.threads;
    document.getElementById('subtitlesInterval').value = s.config.check_interval_minutes;
    document.getElementById('subtitlesFactor').value = s.config.realtime_factor;

    // "" = let find_model's preference order decide; anything else is the
    // operator overriding it, which beats deleting a 488MB file to change model.
    const sel = document.getElementById('subtitlesModel');
    if (sel) {
        sel.innerHTML = '<option value="">Auto (best installed)</option>' +
            (s.models || []).map(m =>
                `<option value="${m.name}">${m.name} (${m.size_mb} MB)</option>`).join('');
        sel.value = s.config.model || '';
    }

    // Say precisely what is missing rather than just failing quietly later —
    // "it isn't working" is a miserable thing to diagnose from a log.
    const av = document.getElementById('subtitleAvailability');
    if (av) {
        if (s.availability.ready) {
            av.innerHTML = `✅ Transcriber ready — <code>${s.availability.model.split('/').pop()}</code>`;
        } else {
            av.innerHTML = '⚠️ Cannot transcribe yet. Missing: ' +
                s.availability.missing.map(m => `<br>&nbsp;&nbsp;• ${m}`).join('');
        }
    }

    const st = document.getElementById('subtitleStatus');
    if (st) {
        if (s.status.running && s.status.current) {
            st.textContent = `Transcribing "${s.status.current}" (started ${s.status.current_started})`;
        } else if (s.status.last_error) {
            st.textContent = `Last error: ${s.status.last_error}`;
        } else if (s.status.last_done) {
            st.textContent = `Last done: "${s.status.last_done}" at ${s.status.last_done_at} — ${s.status.completed} total`;
        } else {
            st.textContent = 'Idle.';
        }
    }

    const q = document.getElementById('subtitleQueue');
    if (q) {
        q.innerHTML = s.queue_length
            ? `<strong>${s.queue_length}</strong> waiting:<br>` + s.queue.map(
                j => `&nbsp;&nbsp;• ${j.name} <em>(airs ${j.airs})</em>`).join('<br>')
            : 'Nothing in the next few days needs subtitles.';
    }
}

document.getElementById('btnSaveSubtitles')?.addEventListener('click', async () => {
    const res = await api('/api/subtitles/config', 'POST', {
        enabled: document.getElementById('subtitlesEnabled').checked,
        adverts: document.getElementById('subtitlesAdverts').checked,
        days_ahead: parseInt(document.getElementById('subtitlesDaysAhead').value) || 3,
        threads: parseInt(document.getElementById('subtitlesThreads').value) || 2,
        check_interval_minutes: parseInt(document.getElementById('subtitlesInterval').value) || 20,
        realtime_factor: parseInt(document.getElementById('subtitlesFactor').value) || 15,
        model: document.getElementById('subtitlesModel').value,
    });
    if (res.error) toast('Failed: ' + res.error, 'err');
    else { toast('Saved', 'ok'); loadSubtitles(); }
});

document.getElementById('btnRunSubtitles')?.addEventListener('click', async () => {
    const btn = document.getElementById('btnRunSubtitles');
    btn.disabled = true; btn.textContent = 'Started…';
    const res = await api('/api/subtitles/run-now', 'POST', {});
    btn.disabled = false; btn.textContent = '▶ Transcribe next now';
    if (res.error) { toast('Failed: ' + res.error, 'err'); return; }
    // It takes hours, so the button only ever means "started" — the status
    // line above is where the answer actually turns up.
    toast('Started — see the status line', 'ok');
    setTimeout(loadSubtitles, 1500);
});

// An hour (0-23) from whatever was typed. "23:00" in a number box arrives as
// 2300, which used to be stored raw and then taken % 24 on the server —
// turning an intended 23:00-07:00 window into 20:00-04:00, and making the
// settings look as though they had not been saved. Mirrors
// transcode_queue._hour so both ends agree.
function transcodeHour(raw, fallback) {
    let v = parseInt(raw, 10);
    if (isNaN(v)) return fallback;
    if (v > 23) v = Math.floor(v / 100);     // 2300 -> 23, 700 -> 7
    return Math.max(0, Math.min(23, v));
}

async function loadConsoleOffair() {
    const s = await api('/api/display/console-offair');
    const sw = document.getElementById('cdConsoleOffairToggle');
    if (sw && s && !s.error) sw.checked = !!s.enabled;
}

document.getElementById('cdConsoleOffairToggle')?.addEventListener('change', async (e) => {
    const res = await api('/api/display/console-offair', 'POST', { enabled: e.target.checked });
    if (res.error) {
        toast('Failed: ' + res.error, 'err');
        e.target.checked = !e.target.checked;
        return;
    }
    toast(e.target.checked
        ? 'Off Air will show the console'
        : 'Off Air will hold on black', 'ok');
});

async function loadAudioHealth() {
    const s = await api('/api/audio-health');
    if (!s || !s.config) return;
    const sw = document.getElementById('cdAudioHealthToggle');
    if (sw) sw.checked = !!s.config.enabled;
    const hint = document.getElementById('cdAudioHealthHint');
    if (!hint) return;
    const st = s.status || {};
    if (!s.config.enabled) {
        hint.textContent = 'Off — nothing is watched and nothing is taken off air.';
        return;
    }
    // Deliberately reports what it can PROVE. The Pi cannot hear the room, so
    // "no events" must not be dressed up as "your sound is fine".
    const counts = `${st.xruns || 0} dropout(s), ${st.reopens || 0} stream restart(s), ` +
                   `${st.skips || 0} programme(s) pulled`;
    const last = st.last_event
        ? `<br>Last: ${st.last_event} <em>(${st.last_event_at})</em>`
        : '<br>Nothing seen yet.';
    hint.innerHTML = `Stream is <code>${s.alsa_state}</code> on card ${s.card}. Since start: ${counts}.${last}`;
}

document.getElementById('cdAudioHealthToggle')?.addEventListener('change', async (e) => {
    const res = await api('/api/audio-health/config', 'POST', { enabled: e.target.checked });
    if (res.error) {
        toast('Failed: ' + res.error, 'err');
        e.target.checked = !e.target.checked;
        return;
    }
    toast(e.target.checked ? 'Audio recovery on' : 'Audio recovery off', 'ok');
    loadAudioHealth();
});

// Overnight continuity priming. One switch and a line of plain English about
// what is stored — the pacing knobs (window, budget, load cap) stay in the
// config file, because the only decision an operator has here is whether the
// announcer is recorded in advance or made up on the night.
async function loadTtsPrime() {
    const s = await api('/api/tts-prime');
    if (!s || !s.config) return;
    const sw = document.getElementById('cdTtsPrimeToggle');
    if (sw) sw.checked = !!s.config.enabled;
    const hint = document.getElementById('cdTtsPrimeHint');
    if (!hint) return;
    if (!s.config.enabled) {
        hint.innerHTML = 'Off — every line is written and spoken at the junction that needs it.';
        return;
    }
    const st = s.status || {}, plan = s.plan || {};
    const stored = plan.lines
        ? (plan.live
            ? `<strong>${plan.lines}</strong> line(s) ready for today.`
            : `${plan.lines} line(s) stored for ${plan.for_day} — not today's, so they will not be used.`)
        : 'Nothing recorded yet.';
    const last = st.last_run
        ? ` Last pass ${st.last_run}: ${st.last_synthesised} spoken, ${st.last_cached} already had, ` +
          `${Math.round((st.last_seconds || 0) / 60)} min.`
        : '';
    const err = st.last_error ? ` <strong>${st.last_error}</strong>` : '';
    hint.innerHTML = `${stored}${last} Window ${String(s.config.night_start_hour).padStart(2, '0')}:00–` +
        `${String(s.config.night_end_hour).padStart(2, '0')}:00 — ${s.gate}.${err}`;
}

document.getElementById('cdTtsPrimeToggle')?.addEventListener('change', async (e) => {
    const res = await api('/api/tts-prime/config', 'POST', { enabled: e.target.checked });
    if (res.error) {
        toast('Failed: ' + res.error, 'err');
        e.target.checked = !e.target.checked;   // put it back; nothing was saved
        return;
    }
    toast(e.target.checked
        ? 'On — tomorrow’s continuity will be recorded overnight'
        : 'Off — lines are made at the junction', 'ok');
    loadTtsPrime();
});

document.getElementById('btnTtsPrimeNow')?.addEventListener('click', async () => {
    const res = await api('/api/tts-prime/run-now', 'POST', {});
    if (res.error) { toast('Failed: ' + res.error, 'err'); return; }
    // Hours of work on a Pi — say so, rather than leaving a button that looks
    // like it did nothing. The panel refresh picks the result up when it lands.
    toast('Recording tomorrow’s continuity — this takes a while', 'ok');
    setTimeout(loadTtsPrime, 5000);
});

// The announcer's weather vocabulary. Reports how much of it is recorded PER
// VOICE, because the shift rota means a library that is complete for the day
// announcer is empty for the night one — and a forecast at 2am would then go
// back to being synthesised with nothing on screen to show why.
async function loadWeatherFragments() {
    const s = await api('/api/weather-fragments');
    if (!s || !s.config) return;
    const sw = document.getElementById('cdWeatherFragToggle');
    if (sw) sw.checked = !!s.config.enabled;
    const hint = document.getElementById('cdWeatherFragHint');
    if (!hint) return;
    const cov = s.coverage || {}, st = s.status || {};
    const voices = cov.voices || [];
    if (!cov.total) {
        hint.innerHTML = 'No vocabulary worked out yet — press <strong>Regenerate fragments</strong>.';
        return;
    }
    const per = voices.length
        ? voices.map(v => {
            const done = v.have >= v.total;
            return `${done ? '✅' : '⏳'} <strong>${v.voice}</strong> ${v.have}/${v.total}` +
                   ` (${v.percent}%)${v.uncut ? ` — ${v.uncut} uncut` : ''}`;
        }).join(' &nbsp; ')
        : 'No Kokoro announcer is configured, so there is nothing to record.';
    const last = st.last_run
        ? ` Last pass ${st.last_run}: ${st.last_made} recorded` +
          `${st.last_failed ? `, ${st.last_failed} failed` : ''}, ` +
          `${Math.round((st.last_seconds || 0) / 60)} min` +
          `${st.last_stopped ? ` (stopped: ${st.last_stopped})` : ''}.`
        : '';
    const running = st.running
        ? ` <strong>Recording now${st.last_voice ? ' — ' + st.last_voice : ''}.</strong>` : '';
    const err = st.last_error ? ` <strong>${st.last_error}</strong>` : '';
    hint.innerHTML = `${per}<br>${s.config.enabled ? '' : 'Switched off. '}` +
        `${cov.total} phrase(s) in the vocabulary, worked out from ` +
        `${(cov.lines_sampled || 0).toLocaleString()} sample forecasts.${last}${running} ` +
        `Window ${String(s.config.night_start_hour).padStart(2, '0')}:00–` +
        `${String(s.config.night_end_hour).padStart(2, '0')}:00 — ${s.gate}.${err}`;
}

document.getElementById('cdWeatherFragToggle')?.addEventListener('change', async (e) => {
    const res = await api('/api/weather-fragments/config', 'POST', { enabled: e.target.checked });
    if (res.error) {
        toast('Failed: ' + res.error, 'err');
        e.target.checked = !e.target.checked;   // put it back; nothing was saved
        return;
    }
    toast(e.target.checked
        ? 'On — the weather vocabulary will be recorded overnight'
        : 'Off — forecasts are spoken as before', 'ok');
    loadWeatherFragments();
});

document.getElementById('btnWeatherFragNow')?.addEventListener('click', async () => {
    const res = await api('/api/weather-fragments/run-now', 'POST', {});
    if (res.error) { toast('Failed: ' + res.error, 'err'); return; }
    toast('Recording the weather vocabulary — hours of work, a bit at a time', 'ok');
    setTimeout(loadWeatherFragments, 5000);
});

// Regenerating works out the vocabulary again from the forecast code as it is
// NOW, then carries on recording whatever is missing. This is what to press
// after rewording a forecast or changing the weather map's towns.
document.getElementById('btnWeatherFragRebuild')?.addEventListener('click', async () => {
    const res = await api('/api/weather-fragments/run-now', 'POST', { rebuild: true });
    if (res.error) { toast('Failed: ' + res.error, 'err'); return; }
    toast('Working the vocabulary out again, then recording what’s missing', 'ok');
    setTimeout(loadWeatherFragments, 8000);
});

async function loadTranscode() {
    const s = await api('/api/transcode');
    if (!s || !s.config) return;
    const c = s.config;
    // The master switch now sits at the top of the same card (Library ›
    // Processing › Playable formats).
    attention.convert = c.enabled ? (s.queue_length || 0) : 0;
    renderNeedsAttention();
    const cdSw = document.getElementById('cdTranscodeToggle');
    if (cdSw) cdSw.checked = !!c.enabled;
    paintCardStates();
    const cdHint = document.getElementById('cdTranscodeHint');
    if (cdHint) {
        const n = s.queue_length || 0;
        cdHint.innerHTML = !c.enabled
            ? 'Off — every file is scheduled as normal, nothing is converted.'
            : (n ? `${n} file(s) held back awaiting conversion — ${s.gate}.`
                 : `Nothing held back. ${s.gate}.`) +
              '';
    }
    document.getElementById('transcodeNightStart').value = c.night_start_hour;
    document.getElementById('transcodeNightEnd').value = c.night_end_hour;
    document.getElementById('transcodeWhenIdle').checked = !!c.run_when_idle;
    document.getElementById('transcodeSlowByDay').checked = !!c.slow_by_day;
    document.getElementById('transcodeIdleBox').hidden = !!c.slow_by_day;
    document.getElementById('transcodeThreadsClosed').value = c.threads_closed;
    document.getElementById('transcodeMaxLoad').value = c.max_load;
    document.getElementById('transcodeMaxDepth').value = c.max_bit_depth;
    document.getElementById('transcodeHevc').checked = !!c.convert_hevc;
    document.getElementById('transcodeKeepOriginals').checked = !!c.keep_originals;
    document.getElementById('transcodeCrf').value = c.crf;
    document.getElementById('transcodeMaxHeight').value = c.max_height;
    document.getElementById('transcodeThreads').value = c.threads;
    document.getElementById('transcodeInterval').value = c.check_interval_minutes;

    // Why it is or isn't working right now. Without this, "enabled but nothing
    // happening" is indistinguishable from broken, when it usually just means
    // the machine is too busy at this moment — which is the intended behaviour.
    const gate = document.getElementById('transcodeGate');
    if (gate) {
        const load = (s.load === null || s.load === undefined) ? '?' : s.load;
        gate.innerHTML = !c.enabled
            ? 'Switched off — nothing is converted, and nothing is held back from the schedule.'
            : (s.may_run_now ? '🟢 Able to convert now' : '⏸️ Waiting') +
              ` — ${s.gate}. Current load: <code>${load}</code>`;
    }

    const st = document.getElementById('transcodeStatus');
    if (st) {
        if (s.status.running && s.status.current) {
            const p = (s.queue || []).find(j => j.name === s.status.current)?.pieces;
            st.textContent = `Converting "${s.status.current}"` +
                (p ? `: ${p[0]} of ${p[1]} pieces done (${Math.round(100 * p[0] / p[1])}%)` : ` (started ${s.status.current_started})`);
        } else if (s.status.last_error) {
            st.textContent = `Last error: ${s.status.last_error}`;
        } else if (s.status.last_done) {
            const rate = s.status.last_rate ? ` — ${s.status.last_rate}× real time` : '';
            st.textContent = `Last done: "${s.status.last_done}" at ${s.status.last_done_at}${rate} — ${s.status.completed} total`;
        } else {
            st.textContent = 'Idle.';
        }
    }

    const q = document.getElementById('transcodeQueue');
    if (q) {
        // "0 to convert" while the library is still being checked would read as
        // "nothing to do" when it means "nothing looked at yet" — so say which.
        const scanning = s.pending_scan
            ? `<br><em>Still checking the library — ${s.pending_scan} file(s) to go.</em>` : '';
        q.innerHTML = (s.queue_length
            ? `<strong>${s.queue_length}</strong> waiting to convert (in this order, and held off air meanwhile):<br>` +
              s.queue.map(j => `&nbsp;&nbsp;• ${j.name} <em>(${j.minutes} min${j.pieces ? `, ${Math.round(100 * j.pieces[0] / j.pieces[1])}% done` : ''})</em>`).join('<br>')
            : 'Nothing needs converting.') + scanning;
    }
}

// The Station Output switch saves on the spot — it is a toggle, not a form,
// and must behave like the toggles either side of it.
document.getElementById('cdTranscodeToggle')?.addEventListener('change', async (e) => {
    const res = await api('/api/transcode/config', 'POST', { enabled: e.target.checked });
    if (res.error) {
        toast('Failed: ' + res.error, 'err');
        e.target.checked = !e.target.checked;   // put it back; nothing was saved
        return;
    }
    toast(e.target.checked
        ? 'On — unplayable files will be held back and converted'
        : 'Off — every file is scheduled as normal', 'ok');
    loadTranscode();
});

document.getElementById('transcodeSlowByDay')?.addEventListener('change', (e) => {
    document.getElementById('transcodeIdleBox').hidden = e.target.checked;
});

document.getElementById('btnSaveTranscode')?.addEventListener('click', async () => {
    const res = await api('/api/transcode/config', 'POST', {
        // Not sent from here: the master switch is the Station Output toggle,
        // and omitting it means saving these settings can never silently flip
        // the facility on or off behind the operator's back.
        night_start_hour: transcodeHour(document.getElementById('transcodeNightStart').value, 1),
        night_end_hour: transcodeHour(document.getElementById('transcodeNightEnd').value, 6),
        run_when_idle: document.getElementById('transcodeWhenIdle').checked,
        slow_by_day: document.getElementById('transcodeSlowByDay').checked,
        threads_closed: parseInt(document.getElementById('transcodeThreadsClosed').value) || 3,
        max_load: parseFloat(document.getElementById('transcodeMaxLoad').value) || 1.5,
        max_bit_depth: parseInt(document.getElementById('transcodeMaxDepth').value) || 8,
        convert_hevc: document.getElementById('transcodeHevc').checked,
        keep_originals: document.getElementById('transcodeKeepOriginals').checked,
        crf: parseInt(document.getElementById('transcodeCrf').value) || 20,
        // Not `|| 0` — 0 is the meaningful "keep the original size" value and
        // would be indistinguishable from a blank box under a falsy fallback.
        max_height: parseInt(document.getElementById('transcodeMaxHeight').value) || 0,
        threads: parseInt(document.getElementById('transcodeThreads').value) || 2,
        check_interval_minutes: parseInt(document.getElementById('transcodeInterval').value) || 20,
    });
    if (res.error) toast('Failed: ' + res.error, 'err');
    else { toast('Saved', 'ok'); loadTranscode(); }
});

/* ---------- Technical leaders (VT clocks) ----------
   An off-air recording often starts with an engineering clock that was never
   transmitted. Detection finds the first black+silence window; CONFIRMATION is
   the whole point of this code, because a VT clock and a film's silent
   distributor card produce exactly the same signature and only the picture
   tells them apart. Everything here therefore ends in two frames and a
   yes/no — never an automatic trim. */

// The frame being TRIMMED and the first frame KEPT. Not "either side of the
// boundary": the boundary is the END of the black, so the frame just before it
// is black and answers nothing.
function leaderFramesHtml(frames) {
    const label = { trimmed: 'Trimmed — never airs', kept: 'Kept — first frame on air' };
    return (frames || []).map(f => `
        <figure class="leader-frame is-${esc(f.label)}">
            <img src="/${f.thumbnail}?t=${Date.now()}" alt="${esc(label[f.label] || f.label)}">
            <figcaption>${esc(label[f.label] || f.label)}
                <span class="muted">@ ${f.seconds}s</span></figcaption>
        </figure>`).join('');
}

async function leaderFramesFor(source, path, force) {
    const r = await api('/api/leaders/frames', 'POST', { source, path, force: !!force });
    if (r.error) return { error: r.error };
    return r;
}

// `confirmed` false means "not a leader" — it is rejected, not merely left
// alone, so a later re-scan finding the same black doesn't ask again.
async function leaderDecide(source, path, confirmed, end) {
    const body = { source, path, confirmed: !!confirmed };
    if (confirmed && end != null && end !== '') body.end = end;
    return api('/api/leaders/confirm', 'POST', body);
}

async function loadLeaders() {
    const r = await api('/api/leaders');
    if (!r || r.error || !r.config) return;
    attention.leaders = r.config.enabled ? (r.count || 0) : 0;
    renderNeedsAttention();
    const sw = document.getElementById('cdLeaderToggle');
    if (sw) sw.checked = !!r.config.enabled;
    paintCardStates();
    const n = r.count || 0;
    const hint = document.getElementById('cdLeaderHint');
    if (hint) {
        hint.textContent = !r.config.enabled
            ? 'Off — nothing is scanned and nothing is trimmed; every file airs exactly as it is.'
            : (n ? `${n} file(s) with a possible leader (VT clock, line-up card) waiting for you to look at them — `
                 + 'Library › Needs attention › Leaders.'
                 : 'On — the background pass is working through the library. Anything it finds '
                 + 'appears in Library › Needs attention › Leaders.');
    }
    const summary = document.getElementById('leaderReviewSummary');
    if (summary) summary.textContent = !r.config.enabled ? '(switched off)' : (n ? `(${n})` : '(none)');
    return r;
}

document.getElementById('cdLeaderToggle')?.addEventListener('change', async (e) => {
    const res = await api('/api/leaders/config', 'POST', { enabled: e.target.checked });
    if (res.error) {
        toast('Failed: ' + res.error, 'err');
        e.target.checked = !e.target.checked;   // put it back; nothing was saved
        return;
    }
    toast(e.target.checked
        ? 'On — leaders will be found and offered for review. Nothing is trimmed until you accept it.'
        : 'Off — nothing is scanned, and nothing is trimmed', 'ok');
    loadLeaders();
});

/* ---------- Library › VT clocks awaiting review ----------
   Six hundred of these is normal after the first pass over a big library, so
   the list is a PAGE of cards, not all of them. Frames are grabbed only for
   cards that come into view, two at a time: each is an ffmpeg seek over the
   share, and asking for twelve hundred at once used to hold the panel (and the
   NAS) for minutes. Filters, the page, edited cuts and the selection all live
   in leaderState, so a decision removes one card without starting over. */
const LEADER_PAGE = 10;
const leaderState = {
    rows: [], enabled: false, loaded: false, page: 0,
    sel: new Set(),        // paths ticked for a bulk decision
    cuts: new Map(),       // path -> cut (seconds) as edited, when it differs
    frames: new Map(),     // path -> frames html (server-grabbed), once fetched
};
const _lfmt = (n) => (+n || 0).toFixed(2);

function leaderCut(row) {
    return leaderState.cuts.has(row.path) ? leaderState.cuts.get(row.path) : (+row.end || 0);
}

function leaderFiltered() {
    const q = (document.getElementById('leaderFilter')?.value || '').toLowerCase().trim();
    const src = document.getElementById('leaderSource')?.value || '';
    const conf = document.getElementById('leaderConfidence')?.value || '';
    const sort = document.getElementById('leaderSort')?.value || 'title';
    let rows = leaderState.rows.filter(r =>
        (!src || r.source === src) && (!conf || (r.confidence || '') === conf)
        && (!q || (r.title || '').toLowerCase().includes(q) || (r.path || '').toLowerCase().includes(q)));
    const by = {
        title: (a, b) => (a.title || '').localeCompare(b.title || '') || (a.path || '').localeCompare(b.path || ''),
        short: (a, b) => (+a.leader_seconds || 0) - (+b.leader_seconds || 0),
        long: (a, b) => (+b.leader_seconds || 0) - (+a.leader_seconds || 0),
        new: (a, b) => String(b.detected_at || '').localeCompare(String(a.detected_at || '')),
    }[sort];
    return rows.sort(by);
}

function leaderCardHtml(row) {
    const i = leaderState.rows.indexOf(row);
    const cut = leaderCut(row);
    const edited = leaderState.cuts.has(row.path);
    const conf = esc(row.confidence || '');
    return `
        <div class="card leader-card" data-li="${i}">
            <div class="leader-head">
                <label class="check" title="Tick for a bulk decision"><input type="checkbox" data-leader-sel${leaderState.sel.has(row.path) ? ' checked' : ''}></label>
                <strong>${esc(row.title || '')}</strong>
                ${row.disabled ? '<span class="badge">Switched off</span>' : ''}
                ${conf ? `<span class="badge leader-conf is-${conf}">${conf}</span>` : ''}
                <span class="muted">${esc(row.source || '')}</span>
            </div>
            <div class="lib-filename-small">${esc(row.path || '')}</div>
            <div class="hint">${(+row.leader_seconds || 0).toFixed(1)}s of picture, then black to ${_lfmt(row.end)}s.
                Suggested cut: <strong>${_lfmt(row.end)}s</strong>.</div>
            <div class="thumb-strip" data-leader-frames>${leaderState.frames.get(row.path) || '<span class="hint">Frames load when this card is on screen…</span>'}</div>
            <div class="thumb-strip leader-mine" data-leader-mine${edited ? '' : ' hidden'}></div>
            <div class="leader-cut">
                <label>Cut at <input type="number" class="leader-cut-input mono" min="0" step="0.1" value="${_lfmt(cut)}"> s</label>
                <button type="button" class="btn btn-ghost btn-sm" data-nudge="-1">−1s</button>
                <button type="button" class="btn btn-ghost btn-sm" data-nudge="-0.1">−0.1</button>
                <button type="button" class="btn btn-ghost btn-sm" data-nudge="0.1">+0.1</button>
                <button type="button" class="btn btn-ghost btn-sm" data-nudge="1">+1s</button>
                <button type="button" class="btn btn-ghost btn-sm" data-leader-reset${edited ? '' : ' hidden'}>↺ Suggested</button>
                <span class="leader-sep"></span>
                <button type="button" class="btn btn-ghost btn-sm" data-leader-play="cut" title="Plays a few seconds either side of the cut in the preview panel">▶ Play across the cut</button>
                <button type="button" class="btn btn-ghost btn-sm" data-leader-play="top" title="Plays the whole leader, from the very start to just past the cut">▶ From the top</button>
                <button type="button" class="btn btn-ghost btn-sm" data-leader-here title="Pause the preview where the programme starts, then press this">⤓ Cut at player position</button>
            </div>
            <div class="stack-row" style="gap:6px;margin-top:6px;align-items:center">
                <button type="button" class="btn btn-primary btn-sm" data-leader-accept>✓ Trim it</button>
                <button type="button" class="btn btn-ghost btn-sm" data-leader-reject>✗ Not a leader</button>
                <span class="leader-sep"></span>
                <button type="button" class="btn btn-ghost btn-sm" data-leader-disable title="${row.disabled ? 'Let this file be scheduled again' : 'Switch this file off: it won’t be scheduled (as Disable in its edit page)'}">${row.disabled ? 'Enable' : 'Disable'}</button>
                <button type="button" class="btn btn-danger btn-sm" data-leader-delete title="Delete this file permanently from disk (as Delete in its edit page)">🗑 Delete</button>
                <span class="hint" data-leader-status></span>
            </div>
        </div>`;
}

// Frames on demand: an IntersectionObserver queues a card when it scrolls
// into view, and at most two grabs run at once.
let _leaderObserver = null;
const _leaderQueue = [];
let _leaderBusy = 0;
function _leaderPump() {
    while (_leaderBusy < 2 && _leaderQueue.length) {
        const card = _leaderQueue.shift();
        const row = leaderState.rows[+card.dataset.li];
        if (!row || !card.isConnected || leaderState.frames.has(row.path)) continue;
        _leaderBusy++;
        leaderFramesFor(row.source, row.path, false).then(r => {
            const html = r.error ? `<span class="hint">${esc(r.error)}</span>` : leaderFramesHtml(r.frames);
            if (!r.error) leaderState.frames.set(row.path, html);
            const strip = card.isConnected && card.querySelector('[data-leader-frames]');
            if (strip) strip.innerHTML = html;
        }).finally(() => { _leaderBusy--; _leaderPump(); });
    }
}
function _leaderWatch(box) {
    if (_leaderObserver) _leaderObserver.disconnect();
    _leaderQueue.length = 0;
    const cards = [...box.querySelectorAll('.leader-card')];
    if (!('IntersectionObserver' in window)) { _leaderQueue.push(...cards); _leaderPump(); return; }
    _leaderObserver = new IntersectionObserver((entries) => {
        entries.forEach(en => {
            if (!en.isIntersecting) return;
            _leaderObserver.unobserve(en.target);
            _leaderQueue.push(en.target);
        });
        _leaderPump();
    }, { rootMargin: '200px 0px' });
    cards.forEach(c => _leaderObserver.observe(c));
}

// The cut as edited: show the last trimmed and first kept frame AT THAT CUT.
// GET /api/media/frame renders any format (ffmpeg), so this works for the
// AVI/HEVC files the browser itself can't play.
function _leaderPaintMine(card, row) {
    const strip = card.querySelector('[data-leader-mine]');
    const reset = card.querySelector('[data-leader-reset]');
    const edited = leaderState.cuts.has(row.path);
    if (reset) reset.hidden = !edited;
    if (!strip) return;
    strip.hidden = !edited;
    if (!edited) { strip.innerHTML = ''; return; }
    const cut = leaderCut(row);
    const url = (t) => `/api/media/frame?source=${encodeURIComponent(row.source)}&path=${encodeURIComponent(row.path)}&t=${Math.max(0, t).toFixed(2)}&w=320`;
    strip.innerHTML = `
        <figure class="leader-frame is-trimmed"><img src="${url(cut - 0.5)}" alt="Last trimmed" loading="lazy">
            <figcaption>Your cut: last trimmed <span class="muted">@ ${_lfmt(Math.max(0, cut - 0.5))}s</span></figcaption></figure>
        <figure class="leader-frame is-kept"><img src="${url(cut + 0.04)}" alt="First kept" loading="lazy">
            <figcaption>Your cut: first on air <span class="muted">@ ${_lfmt(cut)}s</span></figcaption></figure>`;
}

function leaderSetCut(card, row, value) {
    let v = Math.max(0, Math.round((+value || 0) * 100) / 100);
    if (Math.abs(v - (+row.end || 0)) < 0.005) leaderState.cuts.delete(row.path);
    else leaderState.cuts.set(row.path, v);
    const input = card.querySelector('.leader-cut-input');
    if (input && document.activeElement !== input) input.value = _lfmt(leaderCut(row));
    clearTimeout(card._mineTimer);
    card._mineTimer = setTimeout(() => _leaderPaintMine(card, row), 350);  // typing: one grab, not one per key
}

function leaderPaintBulk() {
    const n = leaderState.sel.size;
    const all = leaderFiltered().length;
    document.getElementById('leaderSelCount').textContent = n ? `${n} selected` : '';
    document.getElementById('leaderSelectNone').hidden = !n;
    document.getElementById('leaderSelectAll').textContent = `Select all matching (${all})`;
    document.getElementById('leaderSelectAll').disabled = !all;
    document.getElementById('leaderBulkReject').disabled = !n;
    ['leaderBulkDelete', 'leaderBulkDisable'].forEach(id => {
        const b = document.getElementById(id); if (b) b.disabled = !n; });
    document.getElementById('leaderBulkAccept').disabled = !n;
}

function renderLeaderReview() {
    const box = document.getElementById('leaderReviewList');
    const pager = document.getElementById('leaderPager');
    if (!box) return;
    const bar = (on) => document.querySelectorAll('#leaderReviewPanel .review-toolbar, #leaderReviewPanel .review-bulk')
        .forEach(el => { el.hidden = !on; });
    if (!leaderState.enabled) {
        bar(false); pager.innerHTML = '';
        box.innerHTML = '<p class="empty">Switched off — turn on “Trim leaders off the front” '
                      + 'in Library › Processing › Leader trimming to start looking for them.</p>';
        return;
    }
    if (!leaderState.rows.length) {
        bar(false); pager.innerHTML = '';
        box.innerHTML = '<p class="empty">Nothing waiting — no unreviewed leaders have been found.</p>';
        return;
    }
    bar(true);
    // Sources list follows what is actually in the queue.
    const srcSel = document.getElementById('leaderSource');
    const want = [...new Set(leaderState.rows.map(r => r.source).filter(Boolean))].sort();
    const have = [...srcSel.options].slice(1).map(o => o.value);
    if (want.join('\n') !== have.join('\n')) {
        const keep = srcSel.value;
        srcSel.innerHTML = '<option value="">All sources</option>' + want.map(s => {
            const n = leaderState.rows.filter(r => r.source === s).length;
            return `<option value="${esc(s)}">${esc(s)} (${n})</option>`;
        }).join('');
        srcSel.value = want.includes(keep) ? keep : '';
    }
    const rows = leaderFiltered();
    const pages = Math.max(1, Math.ceil(rows.length / LEADER_PAGE));
    leaderState.page = Math.min(Math.max(0, leaderState.page), pages - 1);
    const from = leaderState.page * LEADER_PAGE;
    const shown = rows.slice(from, from + LEADER_PAGE);
    box.innerHTML = shown.length ? shown.map(leaderCardHtml).join('')
                                 : '<p class="empty">Nothing matches those filters.</p>';
    pager.innerHTML = rows.length > LEADER_PAGE ? `
        <button type="button" class="btn btn-ghost btn-sm" data-leader-page="${leaderState.page - 1}"${leaderState.page ? '' : ' disabled'}>‹ Previous</button>
        <span class="hint-inline">${from + 1}–${from + shown.length} of ${rows.length}${rows.length !== leaderState.rows.length ? ` matching (${leaderState.rows.length} in all)` : ''} · page ${leaderState.page + 1} of ${pages}</span>
        <button type="button" class="btn btn-ghost btn-sm" data-leader-page="${leaderState.page + 1}"${leaderState.page < pages - 1 ? '' : ' disabled'}>Next ›</button>`
        : (rows.length ? `<span class="hint-inline">${rows.length} of ${leaderState.rows.length}</span>` : '');
    box.querySelectorAll('.leader-card').forEach(card => {
        const row = leaderState.rows[+card.dataset.li];
        if (row && leaderState.cuts.has(row.path)) _leaderPaintMine(card, row);
    });
    _leaderWatch(box);
    leaderPaintBulk();
}

async function loadLeaderReview() {
    const box = document.getElementById('leaderReviewList');
    if (!box) return;
    if (!leaderState.loaded) box.innerHTML = '<p class="empty">Loading…</p>';
    const r = await api('/api/leaders');
    if (!r || r.error) {
        box.innerHTML = `<p class="empty">${esc((r && r.error) || 'Could not load the queue')}</p>`;
        return;
    }
    leaderState.rows = r.pending || [];
    leaderState.enabled = !!(r.config || {}).enabled;
    leaderState.loaded = true;
    const live = new Set(leaderState.rows.map(x => x.path));
    for (const p of [...leaderState.sel]) if (!live.has(p)) leaderState.sel.delete(p);
    for (const p of [...leaderState.cuts.keys()]) if (!live.has(p)) leaderState.cuts.delete(p);
    renderLeaderReview();
    const summary = document.getElementById('leaderReviewSummary');
    const n = r.count || 0;
    if (summary) summary.textContent = !leaderState.enabled ? '(switched off)' : (n ? `(${n})` : '(none)');
}

// One decision taken: drop that card here rather than reloading the queue,
// which would lose the page, the filters and every frame already grabbed.
function leaderForget(paths) {
    const gone = new Set(paths);
    leaderState.rows = leaderState.rows.filter(r => !gone.has(r.path));
    gone.forEach(p => { leaderState.sel.delete(p); leaderState.cuts.delete(p); leaderState.frames.delete(p); });
    attention.leaders = leaderState.enabled ? leaderState.rows.length : 0;
    renderNeedsAttention();
    const summary = document.getElementById('leaderReviewSummary');
    if (summary) summary.textContent = leaderState.rows.length ? `(${leaderState.rows.length})` : '(none)';
    renderLeaderReview();
}

document.getElementById('leaderReviewPanel')?.addEventListener('toggle', (e) => {
    if (e.target.open) loadLeaderReview();
});
['leaderFilter', 'leaderSource', 'leaderConfidence', 'leaderSort'].forEach(id => {
    const el = document.getElementById(id);
    el?.addEventListener(id === 'leaderFilter' ? 'input' : 'change', () => { leaderState.page = 0; renderLeaderReview(); });
});
document.getElementById('leaderPager')?.addEventListener('click', (e) => {
    const b = e.target.closest('[data-leader-page]');
    if (!b || b.disabled) return;
    leaderState.page = +b.dataset.leaderPage;
    renderLeaderReview();
    document.getElementById('leaderReviewPanel')?.scrollIntoView({ block: 'start', behavior: 'smooth' });
});
document.getElementById('leaderSelectAll')?.addEventListener('click', () => {
    leaderFiltered().forEach(r => leaderState.sel.add(r.path));
    renderLeaderReview();
});
document.getElementById('leaderSelectNone')?.addEventListener('click', () => {
    leaderState.sel.clear();
    renderLeaderReview();
});

// Disable / Delete: the same two actions as a file's edit page — switch the
// file off air, or delete it from disk. Neither answers the leader question.
async function leaderSetDisabled(row, off) {
    const r = await api(`/api/metadata/${encodeURIComponent(row.source)}`, 'POST', { path: row.path, disabled: off });
    if (r && !r.error) row.disabled = !!off;
    return r;
}
async function leaderDeleteFile(row) {
    return api('/api/media/delete', 'POST', { source: row.source, path: row.path });
}
async function leaderBulkFiles(action) {
    const rows = leaderState.rows.filter(r => leaderState.sel.has(r.path));
    if (!rows.length) return;
    const del = action === 'delete';
    const names = rows.slice(0, 8).map(r => r.title).join('\n') + (rows.length > 8 ? `\n…and ${rows.length - 8} more` : '');
    if (!confirm(del
        ? `Delete ${rows.length} file(s) permanently from disk?\n\n${names}\n\nThis cannot be undone.`
        : `Disable ${rows.length} file(s)? They won’t be scheduled until switched back on (Library › Switched off).`)) return;
    const status = document.getElementById('leaderSelCount');
    const done = [];
    let failed = 0;
    for (const [k, row] of rows.entries()) {
        status.textContent = `Working… ${k + 1} of ${rows.length}`;
        const r = del ? await leaderDeleteFile(row) : await leaderSetDisabled(row, true);
        if (!r || r.error) failed++; else done.push(row.path);
    }
    toast(`${del ? 'Deleted' : 'Disabled'}: ${done.length}${failed ? ` · ${failed} failed` : ''}`, failed ? 'err' : 'ok');
    if (del) { leaderForget(done); loadLeaders(); }
    else renderLeaderReview();
}

async function leaderBulk(mode) {
    const accept = mode === true;
    const rows = leaderState.rows.filter(r => leaderState.sel.has(r.path));
    if (!rows.length) return;
    const edited = rows.filter(r => leaderState.cuts.has(r.path)).length;
    const msg = accept
        ? `Trim the front off ${rows.length} file(s), each at its own cut${edited ? ` (${edited} of them as you edited them)` : ' (as suggested)'}?\n\n`
          + 'Only do this when you have checked them, e.g. every episode of one series with the same clock. '
          + 'A wrong trim makes that programme start late every time it airs.'
        : `Mark ${rows.length} file(s) as "not a leader"? They will air whole, and a later scan won't ask about them again.`;
    if (!confirm(msg)) return;
    const status = document.getElementById('leaderSelCount');
    const done = [];
    let failed = 0;
    document.getElementById('leaderBulkAccept').disabled = true;
    document.getElementById('leaderBulkReject').disabled = true;
    for (const [k, row] of rows.entries()) {
        status.textContent = `Working… ${k + 1} of ${rows.length}`;
        const r = await leaderDecide(row.source, row.path, accept, accept ? leaderCut(row) : null);
        if (r && r.error) failed++; else done.push(row.path);
    }
    toast(`${accept ? 'Trimming' : 'Left whole'}: ${done.length}${failed ? ` · ${failed} failed — they are still in the list` : ''}`,
          failed ? 'err' : 'ok');
    leaderForget(done);
    loadLeaders();
}
document.getElementById('leaderBulkAccept')?.addEventListener('click', () => leaderBulk(true));
document.getElementById('leaderBulkReject')?.addEventListener('click', () => leaderBulk(false));
document.getElementById('leaderBulkDelete')?.addEventListener('click', () => leaderBulkFiles('delete'));
document.getElementById('leaderBulkDisable')?.addEventListener('click', () => leaderBulkFiles('disable'));

document.getElementById('leaderReviewList')?.addEventListener('change', (e) => {
    const card = e.target.closest('.leader-card');
    const row = card && leaderState.rows[+card.dataset.li];
    if (!row) return;
    if (e.target.matches('[data-leader-sel]')) {
        if (e.target.checked) leaderState.sel.add(row.path); else leaderState.sel.delete(row.path);
        leaderPaintBulk();
    } else if (e.target.matches('.leader-cut-input')) {
        leaderSetCut(card, row, e.target.value);
        e.target.value = _lfmt(leaderCut(row));
    }
});
document.getElementById('leaderReviewList')?.addEventListener('input', (e) => {
    if (!e.target.matches('.leader-cut-input')) return;
    const card = e.target.closest('.leader-card');
    const row = card && leaderState.rows[+card.dataset.li];
    if (row && e.target.value !== '' && isFinite(+e.target.value)) leaderSetCut(card, row, e.target.value);
});

document.getElementById('leaderReviewList')?.addEventListener('click', async (e) => {
    const card = e.target.closest('.leader-card');
    const row = card && leaderState.rows[+card.dataset.li];
    if (!row) return;
    const nudge = e.target.closest('[data-nudge]');
    if (nudge) { leaderSetCut(card, row, leaderCut(row) + (+nudge.dataset.nudge)); return; }
    if (e.target.closest('[data-leader-reset]')) { leaderSetCut(card, row, row.end); return; }
    const url = `/api/media/stream?source=${encodeURIComponent(row.source)}&path=${encodeURIComponent(row.path)}`;
    const play = e.target.closest('[data-leader-play]');
    if (play) {
        const cut = leaderCut(row);
        previewFile(url, `${row.title} — leader`, play.dataset.leaderPlay === 'top'
            ? { start: 0, end: cut + 4 } : { start: Math.max(0, cut - 6), end: cut + 8 });
        return;
    }
    if (e.target.closest('[data-leader-here]')) {
        const video = document.getElementById('filePreviewVideo');
        const playing = video && !document.getElementById('filePreview')?.hidden && video.currentSrc
            && (() => { try { return new URL(video.currentSrc).searchParams.get('path') === row.path; } catch (e) { return false; } })();
        if (!playing) { toast('Play this file first (▶ Play across the cut), pause it where the programme starts, then press this', 'err'); return; }
        leaderSetCut(card, row, video.currentTime + (+video.dataset.offset || 0));
        toast(`Cut set to ${_lfmt(leaderCut(row))}s`, 'ok');
        return;
    }
    if (e.target.closest('[data-leader-disable]')) {
        const off = !row.disabled;
        const r = await leaderSetDisabled(row, off);
        if (r && !r.error) { toast(off ? 'Disabled — won’t be scheduled' : 'Enabled', 'ok'); renderLeaderReview(); }
        else toast((r && r.error) || 'Failed', 'err');
        return;
    }
    if (e.target.closest('[data-leader-delete]')) {
        if (!confirm(`Delete this file permanently from disk?\n\n${row.path.split('/').pop()}\n\nThis cannot be undone.`)) return;
        const r = await leaderDeleteFile(row);
        if (r && !r.error) { toast('Deleted', 'ok'); leaderForget([row.path]); loadLeaders(); }
        else toast((r && r.error) || 'Delete failed', 'err');
        return;
    }
    const btn = e.target.closest('[data-leader-accept],[data-leader-reject]');
    if (!btn) return;
    const accept = btn.matches('[data-leader-accept]');
    const cut = leaderCut(row);
    const status = card.querySelector('[data-leader-status]');
    // Trim it: no popup — the first press arms the button and says exactly
    // what a second press will do; it disarms itself after a few seconds.
    if (accept && !btn._armed) {
        btn._armed = true;
        btn._label = btn._label || btn.textContent;
        btn.textContent = `Press again to trim ${_lfmt(cut)}s`;
        btn.classList.add('is-armed');
        clearTimeout(btn._disarm);
        btn._disarm = setTimeout(() => {
            btn._armed = false; btn.textContent = btn._label; btn.classList.remove('is-armed');
        }, 4000);
        return;
    }
    if (accept) { clearTimeout(btn._disarm); btn._armed = false; btn.classList.remove('is-armed'); btn.textContent = btn._label; }
    card.querySelectorAll('[data-leader-accept],[data-leader-reject]').forEach(b => { b.disabled = true; });
    const r = await leaderDecide(row.source, row.path, accept, accept ? cut : null);
    if (r.error) {
        if (status) status.textContent = r.error;
        toast(r.error, 'err');
        card.querySelectorAll('[data-leader-accept],[data-leader-reject]').forEach(b => { b.disabled = false; });
        return;
    }
    toast(accept ? `Trimming ${_lfmt(cut)}s from its next showing` : 'Left whole', 'ok');
    leaderForget([row.path]);
    loadLeaders();
});

document.getElementById('btnRunTranscode')?.addEventListener('click', async () => {
    const btn = document.getElementById('btnRunTranscode');
    btn.disabled = true; btn.textContent = 'Started…';
    const res = await api('/api/transcode/run-now', 'POST', {});
    btn.disabled = false; btn.textContent = '▶ Convert next now';
    if (res.error) { toast('Failed: ' + res.error, 'err'); return; }
    toast('Started — see the status line', 'ok');
    setTimeout(loadTranscode, 1500);
});

function renderSources() {
    const list = document.getElementById('mediaSourcesList');
    const count = document.getElementById('sourcesFoldCount');
    if (count) {
        const off = sources.filter(s => s.enabled === false).length;
        count.textContent = `(${sources.length}${off ? `, ${off} switched off` : ''})`;
    }
    if (!sources.length) { list.innerHTML = '<p class="empty">No media sources. Add one to get started.</p>'; return; }
    list.innerHTML = sources.map(s => `
        <div class="source-card ${s.enabled === false ? 'disabled' : ''}">
            <div class="sc-name sc-open" data-open-src="${s.name}" title="Open this folder in the Library — browse, edit, move, split or delete its files">📁 ${s.name} <span class="sc-type">${s.type}</span></div>
            <div class="sc-path">${s.path}</div>
            <div class="sc-count">${s.file_count ?? 0} files${s.recursive ? ' · recursive' : ''}${(s.tags && s.tags.length) ? ' · ' + s.tags.map(t => '#' + t).join(' ') : ''}</div>
            <div class="sc-actions">
                <button class="btn btn-primary btn-sm" data-open-src="${s.name}" title="Browse this folder's files">📂 Open</button>
                <button class="btn btn-ghost btn-sm" data-rescan-src="${s.name}" title="Rescan just this folder — picks up files added since the last scan">🔄 Rescan</button>
                <button class="btn btn-ghost btn-sm" data-edit-src="${s.name}">Edit</button>
                <button class="btn btn-danger btn-sm" data-del-src="${s.name}">Delete</button>
            </div>
        </div>`).join('');
}

function sourceModal(name = null) {
    const editing = name !== null;
    const existing = editing ? sources.find(s => s.name === name) : null;
    openModal('tpl-source-modal', (node, close) => {
        node.querySelector('[data-role="title"]').textContent = editing ? 'Edit Media Source' : 'Add Media Source';
        const f = (k) => node.querySelector(`[data-f="${k}"]`);
        const status = node.querySelector('[data-role="pathstatus"]');
        // Folder tags: one row per tagged subfolder. Kept as rows rather than a
        // free-text blob so a path can be picked with the same browser used for
        // the source itself, instead of being typed by hand.
        const folderTagsBox = node.querySelector('[data-role="folderTags"]');
        function addFolderTagRow(path = '', tags = '') {
            const row = document.createElement('div');
            row.className = 'path-row';
            row.style.marginBottom = '6px';
            row.innerHTML = `
                <input type="text" data-ft="path" placeholder="subfolder path" value="${(path || '').replace(/"/g, '&quot;')}" style="flex:2">
                <input type="text" data-ft="tags" placeholder="tags, comma-separated" value="${(tags || '').replace(/"/g, '&quot;')}" style="flex:1">
                <button type="button" class="btn btn-ghost btn-sm" data-ft-browse>📂</button>
                <button type="button" class="btn btn-danger btn-sm" data-ft-del>✕</button>`;
            row.querySelector('[data-ft-browse]').addEventListener('click', async () => {
                const chosen = await pickFolder(row.querySelector('[data-ft="path"]').value.trim()
                                                || f('path').value.trim());
                if (chosen) row.querySelector('[data-ft="path"]').value = chosen.replace(/\/+$/, '');
            });
            row.querySelector('[data-ft-del]').addEventListener('click', () => row.remove());
            folderTagsBox.appendChild(row);
        }
        node.querySelector('[data-role="addFolderTag"]').addEventListener('click', () => addFolderTagRow());

        if (editing) {
            f('name').value = existing.name; f('name').disabled = true;
            f('type').value = existing.type || 'program';
            f('path').value = existing.path || '';
            f('tags').value = (existing.tags || []).join(', ');
            f('recursive').checked = existing.recursive !== false;
            f('enabled').checked = existing.enabled !== false;
            (existing.folder_tags || []).forEach(ft => addFolderTagRow(ft.path, (ft.tags || []).join(', ')));
        }
        const validate = async () => {
            const p = f('path').value.trim();
            if (!p) return;
            status.textContent = 'Checking…'; status.className = 'path-status';
            const v = await api('/api/media-sources/validate-path', 'POST', { path: p });
            if (v.valid) { status.textContent = `✓ ${v.file_count} video files found`; status.className = 'path-status ok'; }
            else { status.textContent = `✕ ${v.error}`; status.className = 'path-status bad'; }
        };
        f('path').addEventListener('change', validate);
        node.querySelector('[data-role="browse"]').addEventListener('click', async () => {
            const chosen = await pickFolder(f('path').value.trim());
            if (chosen) { f('path').value = chosen; validate(); }
        });
        const serverPick = node.querySelector('[data-role="server-pick"]');
        if (serverPick) {
            serverPick.innerHTML += nasServers.map(s => `<option value="${s.mount_point}">${s.name} (${s.mount_point})</option>`).join('');
            serverPick.addEventListener('change', () => {
                if (serverPick.value) { f('path').value = serverPick.value; validate(); }
            });
        }
        node.querySelector('[data-role="form"]').addEventListener('submit', async (e) => {
            e.preventDefault();
            const cfg = {
                name: f('name').value.trim(),
                path: f('path').value.trim(),
                type: f('type').value,
                tags: f('tags').value.split(',').map(s => s.trim()).filter(Boolean),
                recursive: f('recursive').checked,
                enabled: f('enabled').checked,
                broadcast_rules: existing?.broadcast_rules || {},
                folder_tags: [...folderTagsBox.querySelectorAll('.path-row')].map(r => ({
                    path: r.querySelector('[data-ft="path"]').value.trim().replace(/\/+$/, ''),
                    tags: r.querySelector('[data-ft="tags"]').value.split(',').map(s => s.trim()).filter(Boolean),
                })).filter(ft => ft.path && ft.tags.length),
            };
            const res = editing
                ? await api(`/api/media-sources/${name}`, 'PUT', cfg)
                : await api('/api/media-sources', 'POST', cfg);
            if (res.error) { toast('Failed: ' + res.error, 'err'); return; }
            toast(editing ? 'Source updated' : 'Source added', 'ok');
            close(); await loadSources();
        });
    });
}

/* ============================================================
   Library — directory browser + metadata editor
   ============================================================ */
let libraryItems = [];
let libraryFiltered = [];
let currentLibrarySource = null;
let selectedLibraryPaths = new Set();
// Folder browsing inside the open source ('' = the source's root folder).
// Flat mode (every file of the source, subfolders included) is the old view.
let libraryFolder = '';
// The open folder's subfolder buttons start folded: a source like Films keeps
// each film in its own folder, so unfolded it was hundreds of buttons.
let librarySubsOpen = false;
let libraryFlat = (() => {
    try { return sessionStorage.getItem('tvstation.libFlat') === '1'; } catch (e) { return false; }
})();

// Folder of `it` relative to the open source's root ('' = root), or null when
// the item isn't under it (cross-source search/tag modes).
function libRelDir(it) {
    const src = sources.find(s => s.name === currentLibrarySource);
    if (!src || !it.path) return null;
    const root = src.path.replace(/\/+$/, '') + '/';
    if (!it.path.startsWith(root)) return null;
    const rel = it.path.slice(root.length);
    const i = rel.lastIndexOf('/');
    return i < 0 ? '' : rel.slice(0, i);
}

function renderLibFolderBar(q) {
    const bar = document.getElementById('libFolderBar');
    if (!bar) return;
    if (librarySearchMode || libraryTagMode || !currentLibrarySource) { bar.style.display = 'none'; return; }
    // Subfolders directly below the current folder, with recursive file counts.
    const sub = new Map();
    const pre = libraryFolder ? libraryFolder + '/' : '';
    for (const it of libraryItems) {
        const d = libRelDir(it);
        if (d === null || !(d + '/').startsWith(pre) || d === libraryFolder) continue;
        const name = d.slice(pre.length).split('/')[0];
        sub.set(name, (sub.get(name) || 0) + 1);
    }
    const crumbs = [`<button class="lib-crumb" data-lib-folder="">📁 ${esc(currentLibrarySource)}</button>`];
    let acc = '';
    for (const part of (libraryFolder ? libraryFolder.split('/') : [])) {
        acc = acc ? acc + '/' + part : part;
        crumbs.push(`<span class="muted">›</span><button class="lib-crumb" data-lib-folder="${esc(acc)}">${esc(part)}</button>`);
    }
    const subs = [...sub.entries()].sort((a, b) => a[0].localeCompare(b[0])).map(([n, c]) =>
        `<button class="lib-subfolder" data-lib-folder="${esc(pre + n)}" title="Open this folder">📂 ${esc(n)} <span class="muted">(${c})</span></button>`).join('');
    bar.style.display = '';
    bar.innerHTML = `<div class="lib-crumbs">${crumbs.join(' ')}
            <label class="hint" style="margin-left:auto;display:inline-flex;gap:5px;align-items:center"
                   title="List every file in this folder and all its subfolders">
                <input type="checkbox" id="libFlat" ${libraryFlat ? 'checked' : ''}> Include subfolders</label></div>
        ${subs ? `<button type="button" class="btn btn-ghost btn-sm" id="libSubsToggle" style="margin:4px 0">📂 ${sub.size} subfolder${sub.size === 1 ? '' : 's'} ${librarySubsOpen ? '▾' : '▸'}</button>
            <div class="lib-subfolders"${librarySubsOpen ? '' : ' hidden'}>${subs}</div>` : ''}
        ${q ? '<div class="hint">Filtering searches this folder and everything below it.</div>' : ''}`;
}

function openLibraryFolder(folder) {
    libraryFolder = folder || '';
    librarySubsOpen = false;
    selectedLibraryPaths.clear();
    renderLibraryTable();
}

// Open a source (optionally a subfolder of it) in the Library — what a source
// card on the Media Sources page does when clicked.
async function openSourceInLibrary(name, folder = '') {
    const src = sources.find(s => s.name === name);
    if (src && src.in_lineup === false && !libraryShowAll) {
        libraryShowAll = true;
        try { sessionStorage.setItem('tvstation.libShowAll', '1'); } catch (e) { /* not fatal */ }
    }
    goToTab('library');
    await loadLibrarySource(name);
    if (folder) openLibraryFolder(folder);
}

function fmtDuration(seconds) {
    if (!seconds && seconds !== 0) return '—';
    seconds = Math.round(seconds);
    const h = Math.floor(seconds / 3600), m = Math.floor((seconds % 3600) / 60), s = seconds % 60;
    return h > 0 ? `${h}h ${m}m` : `${m}m ${s}s`;
}

// Show everything on the box, rather than only what this channel programmes.
// Off by default — the Library is where you decide what a CHANNEL shows, and a
// list identical on every station was no use for that. Kept in sessionStorage
// so ticking it survives the reload a channel switch does.
let libraryShowAll = (() => {
    try { return sessionStorage.getItem('tvstation.libShowAll') === '1'; } catch (e) { return false; }
})();

function setLibraryShowAll(on) {
    libraryShowAll = !!on;
    try { sessionStorage.setItem('tvstation.libShowAll', on ? '1' : '0'); } catch (e) { /* not fatal */ }
    renderLibrarySourceTabs();
    if (currentLibrarySource) loadLibrarySource(currentLibrarySource);
    else libraryPickPrompt();
}

function libraryPickPrompt() {
    libraryItems = [];
    const bar = document.getElementById('libFolderBar');
    if (bar) bar.style.display = 'none';
    const tbody = document.getElementById('libraryBody');
    if (tbody) tbody.innerHTML = '<tr><td colspan="9" class="empty">Pick a section above to list what is in it.</td></tr>';
}

let libraryHiddenOffLineup = 0;

// What this view is NOT showing, said out loud above the table. A filtered list
// that doesn't announce itself is how "my files have disappeared" starts.
function renderLibraryLineupNote(name, r) {
    let note = document.getElementById('libLineupNote');
    if (!note) {
        const tabs = document.getElementById('librarySourceTabs');
        if (!tabs) return;
        note = document.createElement('p');
        note.id = 'libLineupNote';
        note.className = 'hint';
        tabs.insertAdjacentElement('afterend', note);
    }
    const hidden = r.hidden_off_lineup || 0;
    if (r.showing_all) {
        note.innerHTML = `Showing every file on the box. <span class="muted">Ticked folders in the line-up panel below are what this channel actually schedules from.</span>`;
    } else if (hidden) {
        note.innerHTML = `Showing the ${(r.items || []).length} file(s) this channel programmes from `
            + `<strong>${esc(name)}</strong>. <span class="muted">${hidden} more are in the source but outside `
            + `this channel's folders — open the line-up panel below to change that, or tick "Show everything".</span>`;
    } else {
        note.textContent = '';
    }
}

function renderLibrarySourceTabs() {
    const el = document.getElementById('librarySourceTabs');
    if (!sources.length) { el.innerHTML = '<p class="empty">No media sources configured yet</p>'; return; }
    // Sources this channel cannot programme from are hidden, not disabled: a
    // tab you may click but that can never contribute to this station is just
    // a question with no answer.
    const shown = libraryShowAll ? sources : sources.filter(s => s.in_lineup !== false);
    const off = sources.length - shown.length;
    if (!shown.length) {
        el.innerHTML = '<p class="empty">This channel programmes from none of the box\'s sources yet — '
            + 'add one to its line-up, or show everything.</p>';
    } else {
        if (currentLibrarySource && !shown.some(s => s.name === currentLibrarySource)) currentLibrarySource = null;
        el.innerHTML = shown.map(s => `<button data-lib-src="${s.name}" class="${s.name === currentLibrarySource ? 'active' : ''}">${esc(s.name)} <span class="muted">(${s.file_count ?? 0})</span></button>`).join('');
    }
    el.insertAdjacentHTML('beforeend',
        `<label style="margin-left:10px;display:inline-flex;gap:5px;align-items:center" class="hint">
            <input type="checkbox" id="libShowAll" ${libraryShowAll ? 'checked' : ''}>
            Show everything on the box${off && !libraryShowAll ? ` <span class="muted">(${off} source(s) not in this channel's line-up)</span>` : ''}
         </label>`);
    document.getElementById('libShowAll')?.addEventListener('change', (e) => setLibraryShowAll(e.target.checked));
}

async function loadLibrarySource(name) {
    if (name !== currentLibrarySource) libraryFolder = '';
    currentLibrarySource = name;
    selectedLibraryPaths.clear();
    // Opening a source tab leaves BOTH cross-source modes. Leaving the search
    // flag set would tell renderLibraryTable these items are already matched,
    // and the box's text would stop filtering this source at all.
    if (libraryTagMode || librarySearchMode) {
        libraryTagMode = null;
        librarySearchMode = null;
        document.getElementById('tagModeBar').style.display = 'none';
    }
    renderLibrarySourceTabs();
    const tbody = document.getElementById('libraryBody');
    tbody.innerHTML = '<tr><td colspan="9" class="empty">Loading…</td></tr>';
    const loadToken = ++_librarySourceLoadToken;
    const r = await api(`/api/media-sources/${name}/items` + (libraryShowAll ? '?all=1' : ''));
    // A source load can take 20s over NFS. If a search (or tag browse, or
    // another tab) took over the table meanwhile, this answer is stale:
    // dropping it is what stops the whole source landing on top of the
    // search results, unfiltered. (2026-12-02)
    if (loadToken !== _librarySourceLoadToken || librarySearchMode || libraryTagMode) return;
    if (r.error) { tbody.innerHTML = `<tr><td colspan="9" class="empty">${r.error}</td></tr>`; return; }
    libraryItems = r.items || [];
    libraryHiddenOffLineup = r.hidden_off_lineup || 0;
    renderLibraryLineupNote(name, r);
    populateBulkTagSeries();
    renderLibraryTable();
    // The line-up panel is ABOUT the open source, so it follows the tabs rather
    // than going stale behind them — but only if it is open, since loading it
    // walks the scan results for every source.
    if (document.getElementById('lineupPanel')?.open) loadLineupPanel();
}

function populateBulkTagSeries() {
    const sel = document.getElementById('bulkTagSeries');
    if (!sel) return;
    // Distinct series (case-insensitive) in the open source, with episode counts.
    const counts = new Map();  // lower -> {name, n}
    for (const it of libraryItems) {
        const s = (it.metadata?.series || '').trim();
        if (!s) continue;
        const k = s.toLowerCase();
        if (counts.has(k)) counts.get(k).n++;
        else counts.set(k, { name: s, n: 1 });
    }
    const rows = [...counts.values()].sort((a, b) => a.name.localeCompare(b.name));
    const prev = sel.value;
    sel.innerHTML = '<option value="">— choose —</option>' +
        rows.map(r => `<option value="${r.name.replace(/"/g, '&quot;')}">${r.name} (${r.n})</option>`).join('');
    if (rows.some(r => r.name === prev)) sel.value = prev;
}

async function applyBulkTag(mode) {
    const series = document.getElementById('bulkTagSeries').value;
    const tags = document.getElementById('bulkTagTags').value.trim();
    const status = document.getElementById('bulkTagStatus');
    if (!series) { toast('Choose a series', 'err'); return; }
    if (!tags) { toast('Enter at least one tag', 'err'); return; }
    status.textContent = 'Working…';
    const r = await api('/api/media/bulk-tag', 'POST', {
        source: currentLibrarySource, series, tags, mode,
    });
    if (r.error) { status.textContent = ''; toast(r.error, 'err'); return; }
    const verb = mode === 'remove' ? 'Removed from' : 'Added to';
    status.textContent = `${verb} ${r.updated} episode(s) of “${series}”.`;
    toast(`${verb} ${r.updated} episode(s)`, 'ok');
    loadLibrarySource(currentLibrarySource);
}
document.getElementById('bulkTagApply')?.addEventListener('click', () => applyBulkTag('add'));
document.getElementById('bulkTagRemove')?.addEventListener('click', () => applyBulkTag('remove'));

document.getElementById('btnDetectSeries')?.addEventListener('click', async (e) => {
    if (!currentLibrarySource) return;
    const btn = e.target;
    const status = document.getElementById('detectSeriesStatus');
    btn.disabled = true;
    status.textContent = 'Scanning…';
    const r = await api('/api/media/backfill-series', 'POST', { source: currentLibrarySource });
    btn.disabled = false;
    if (r.error) { status.textContent = ''; toast(r.error, 'err'); return; }
    status.textContent = `Checked ${r.checked} file(s), found a series for ${r.updated} that didn't have one.`;
    toast(r.updated ? `Found a series for ${r.updated} file(s)` : 'No new series found', 'ok');
    if (r.updated) loadLibrarySource(currentLibrarySource);
});

/* ---------- Split/trim timeline ----------
   A scrollable, zoomable filmstrip over one media file. Frames come from
   /api/media/frame (ffmpeg single-frame, disk-cached both server- and
   browser-side), NOT an HTML5 <video>: much of this library is XviD/AVI/HEVC
   that browsers can't decode, and ffmpeg renders any of it. Thumbnails are
   fetched lazily for the visible span only — a 90-minute film at high zoom is
   thousands of frames and eagerly loading them would hang the tab.
*/
const TL_THUMB_W = 96;      // px per filmstrip thumbnail
const TL_TRACK_H = 76;

function tlFmt(s) {
    s = Math.max(0, s || 0);
    const m = Math.floor(s / 60), sec = s - m * 60;
    return `${m}:${sec.toFixed(1).padStart(4, '0')}`;
}

function buildTimeline(node, item, src, duration, opts) {
    const q = (r) => node.querySelector(`[data-role="${r}"]`);
    const scroll = q('tlScroll'), track = q('tlTrack'), strip = q('tlStrip');
    const marks = q('tlMarks'), head = q('tlHead'), preview = q('tlPreview'), timeEl = q('tlTime');
    const shadeL = q('tlShadeL'), shadeR = q('tlShadeR');
    const dur = Math.max(0.1, duration || 0);
    const frameUrl = (t, w) =>
        `/api/media/frame?source=${encodeURIComponent(src)}&path=${encodeURIComponent(item.path)}&t=${t.toFixed(2)}&w=${w}`;

    const st = {
        pps: 0,                 // pixels per second (zoom)
        playhead: 0,
        mode: 'split',          // 'split' | 'trim'
        splits: [],
        trimIn: 0,
        trimOut: dur,
        onChange: (opts && opts.onChange) || (() => {}),
    };

    const fitPps = () => Math.max(0.5, (scroll.clientWidth || 600) / dur);
    const clamp = (t) => Math.max(0, Math.min(dur, t));

    // ---- filmstrip (lazy, visible-span only) ----
    let stripTiles = new Map();   // key: tile index -> element
    function renderStrip() {
        const thumbSecs = TL_THUMB_W / st.pps;
        const first = Math.max(0, Math.floor(scroll.scrollLeft / TL_THUMB_W) - 2);
        const count = Math.ceil((scroll.clientWidth || 600) / TL_THUMB_W) + 4;
        const need = new Set();
        for (let i = first; i < first + count; i++) {
            const t = i * thumbSecs;
            if (t > dur) break;
            need.add(i);
            if (stripTiles.has(i)) continue;
            const img = document.createElement('img');
            img.style.left = `${i * TL_THUMB_W}px`;
            img.style.width = `${TL_THUMB_W}px`;
            img.loading = 'lazy';
            img.src = frameUrl(t, TL_THUMB_W * 2);   // 2x for crispness on HiDPI
            img.onerror = () => { img.replaceWith(tlGap(i)); stripTiles.set(i, tlGap(i)); };
            strip.appendChild(img);
            stripTiles.set(i, img);
        }
        // Drop tiles that scrolled far out of view so the DOM stays small.
        for (const [i, el] of stripTiles) {
            if (!need.has(i) && (i < first - 12 || i > first + count + 12)) {
                el.remove(); stripTiles.delete(i);
            }
        }
    }
    function tlGap(i) {
        const d = document.createElement('div');
        d.className = 'tl-gap';
        d.style.left = `${i * TL_THUMB_W}px`;
        d.style.width = `${TL_THUMB_W}px`;
        return d;
    }
    function resetStrip() {
        strip.innerHTML = ''; stripTiles = new Map(); renderStrip();
    }

    // ---- preview frame at the playhead (debounced: one ffmpeg run per pause) ----
    let previewTimer = null;
    function updatePreview() {
        timeEl.textContent = tlFmt(st.playhead);
        clearTimeout(previewTimer);
        previewTimer = setTimeout(() => { preview.src = frameUrl(st.playhead, 480); }, 140);
    }

    // ---- markers ----
    function renderMarks() {
        marks.innerHTML = '';
        const add = (t, cls, label, onDelete) => {
            const el = document.createElement('div');
            el.className = `tl-mark ${cls}`;
            el.style.left = `${t * st.pps}px`;
            el.dataset.label = label;
            if (onDelete) {
                const x = document.createElement('div');
                x.className = 'tl-mark-x'; x.textContent = '×';
                x.addEventListener('pointerdown', (e) => e.stopPropagation());
                x.addEventListener('click', (e) => { e.stopPropagation(); onDelete(); });
                el.appendChild(x);
            }
            marks.appendChild(el);
            return el;
        };
        if (st.mode === 'split') {
            st.splits.forEach((t, i) => {
                const el = add(t, '', tlFmt(t), () => { st.splits.splice(i, 1); commit(); });
                dragMark(el, (nt) => { st.splits[i] = nt; st.splits.sort((a, b) => a - b); });
            });
        } else {
            dragMark(add(st.trimIn, 'tl-mark-in', `in ${tlFmt(st.trimIn)}`, null),
                     (nt) => { st.trimIn = Math.min(nt, st.trimOut - 0.1); });
            dragMark(add(st.trimOut, 'tl-mark-out', `out ${tlFmt(st.trimOut)}`, null),
                     (nt) => { st.trimOut = Math.max(nt, st.trimIn + 0.1); });
        }
        // Trim mode dims what will be discarded.
        const on = st.mode === 'trim';
        shadeL.style.display = shadeR.style.display = on ? 'block' : 'none';
        if (on) {
            shadeL.style.left = '0px';
            shadeL.style.width = `${st.trimIn * st.pps}px`;
            shadeR.style.left = `${st.trimOut * st.pps}px`;
            shadeR.style.width = `${Math.max(0, (dur - st.trimOut) * st.pps)}px`;
        }
        head.style.left = `${st.playhead * st.pps}px`;
    }

    // Pointer events, so a finger can drag a marker on a phone as well as a
    // mouse can (the markers have touch-action: none, so the drag doesn't
    // scroll the strip instead).
    function dragMark(el, setter) {
        el.addEventListener('pointerdown', (e) => {
            if (e.button) return;
            e.preventDefault(); e.stopPropagation();
            const move = (ev) => {
                const r = track.getBoundingClientRect();
                setter(clamp((ev.clientX - r.left) / st.pps));
                st.playhead = clamp((ev.clientX - r.left) / st.pps);
                renderMarks(); updatePreview();
            };
            const up = () => {
                document.removeEventListener('pointermove', move);
                document.removeEventListener('pointerup', up);
                document.removeEventListener('pointercancel', up);
                commit();
            };
            document.addEventListener('pointermove', move);
            document.addEventListener('pointerup', up);
            document.addEventListener('pointercancel', up);
        });
    }

    // ---- zoom / layout ----
    function layout(keepCentreSecs) {
        track.style.width = `${Math.max(dur * st.pps, scroll.clientWidth || 600)}px`;
        resetStrip(); renderMarks();
        if (keepCentreSecs != null) {
            scroll.scrollLeft = keepCentreSecs * st.pps - (scroll.clientWidth || 600) / 2;
        }
    }
    function zoom(factor) {
        const centre = (scroll.scrollLeft + (scroll.clientWidth || 600) / 2) / st.pps;
        st.pps = Math.max(fitPps() / 4, Math.min(240, st.pps * factor));
        layout(centre);
    }

    // ---- interaction ----
    scroll.addEventListener('scroll', renderStrip);
    track.addEventListener('mousedown', (e) => {
        if (e.target.closest('.tl-mark')) return;
        const r = track.getBoundingClientRect();
        st.playhead = clamp((e.clientX - r.left) / st.pps);
        renderMarks(); updatePreview();
    });
    scroll.addEventListener('wheel', (e) => {
        if (!e.ctrlKey) return;          // plain wheel keeps scrolling the strip
        e.preventDefault();
        zoom(e.deltaY < 0 ? 1.25 : 0.8);
    }, { passive: false });
    q('tlZoomIn').addEventListener('click', () => zoom(1.5));
    q('tlZoomOut').addEventListener('click', () => zoom(1 / 1.5));
    q('tlFit').addEventListener('click', () => { st.pps = fitPps(); layout(0); scroll.scrollLeft = 0; });
    q('tlNudgeBack').addEventListener('click', () => { st.playhead = clamp(st.playhead - 0.1); renderMarks(); updatePreview(); });
    q('tlNudgeFwd').addEventListener('click', () => { st.playhead = clamp(st.playhead + 0.1); renderMarks(); updatePreview(); });
    q('tlBack1')?.addEventListener('click', () => { st.playhead = clamp(st.playhead - 1); renderMarks(); updatePreview(); });
    q('tlFwd1')?.addEventListener('click', () => { st.playhead = clamp(st.playhead + 1); renderMarks(); updatePreview(); });
    q('tlPlay')?.addEventListener('click', () => previewFile(
        `/api/media/stream?source=${encodeURIComponent(src)}&path=${encodeURIComponent(item.path)}`,
        `${(item.metadata && item.metadata.title) || item.filename} — from ${tlFmt(st.playhead)}`,
        { start: st.playhead, end: Math.min(dur, st.playhead + 30) }));
    // The modal is laid out after this runs; fit the strip to the real width
    // once it has one, rather than the 600px guess.
    requestAnimationFrame(() => { if (scroll.clientWidth) { st.pps = fitPps(); layout(null); } });

    function commit() { renderMarks(); st.onChange(st); }

    st.setMode = (m) => {
        st.mode = m;
        q('tlAction').textContent = m === 'split' ? '＋ Split at playhead' : '[ Set In at playhead';
        q('tlAction2').style.display = m === 'split' ? 'none' : '';
        q('tlAction2').textContent = 'Set Out at playhead ]';
        renderMarks();
    };
    q('tlAction').addEventListener('click', () => {
        if (st.mode === 'split') {
            if (!st.splits.some(t => Math.abs(t - st.playhead) < 0.05)) {
                st.splits.push(+st.playhead.toFixed(2));
                st.splits.sort((a, b) => a - b);
            }
        } else {
            st.trimIn = Math.min(st.playhead, st.trimOut - 0.1);
        }
        commit();
    });
    q('tlAction2').addEventListener('click', () => {
        st.trimOut = Math.max(st.playhead, st.trimIn + 0.1);
        commit();
    });

    st.setSplits = (arr) => { st.splits = (arr || []).filter(n => n > 0 && n < dur).sort((a, b) => a - b); renderMarks(); };
    st.setTrim = (a, b) => { st.trimIn = clamp(a || 0); st.trimOut = clamp(b == null ? dur : b); renderMarks(); };
    st.duration = dur;

    st.pps = fitPps();
    st.setMode('split');
    layout(null);
    updatePreview();
    return st;
}

// Trims and splits are done in the background by the station, one at a time. The
// Library shows them until a while after they finish; an open Split / Trim window
// shows its own.
let editJobs = [];
let editJobsTimer = null;
const editJobsTold = new Set();
function editJobText(j) {
    const doing = j.kind === 'split' ? 'Splitting' : 'Trimming';
    if (j.state === 'waiting') return 'Waiting for the one before it';
    if (j.state === 'running') {
        const s = j.seconds_left;
        return `${doing}, ${j.percent}%${s == null ? '' : s < 60 ? ' · under a minute left' : ` · about ${Math.round(s / 60)} min left`}`;
    }
    const r = j.result || {};
    if (r.error) return `Not done: ${r.error}. The original is as it was.`;
    if (r.warning) return r.warning;
    const what = j.kind === 'split' ? `Split into ${(r.outputs || []).length} files`
        : r.replaced ? 'Trimmed, and the original replaced' : 'Trimmed copy made';
    return what + (r.note ? `. ${r.note}` : '');
}
function editJobHtml(j) {
    return `<div class="edit-job is-${(j.result || {}).warning ? 'failed' : j.state}"><b>${esc(j.name)}</b><span>${esc(editJobText(j))}</span>`
        + (j.state === 'running' ? `<progress max="100" value="${j.percent}"></progress>` : '') + '</div>';
}
async function watchEditJobs() {
    clearTimeout(editJobsTimer);
    const r = await api('/api/media/edit-jobs');
    if (r && r.jobs) editJobs = r.jobs;
    const busy = editJobs.some(j => !j.ended);
    const box = document.getElementById('editJobs');
    if (box) {
        box.hidden = !editJobs.length;
        box.innerHTML = (busy ? '<p class="hint">Working in the background. There is no need to wait here.</p>' : '') + editJobs.map(editJobHtml).join('');
    }
    document.querySelectorAll('[data-edit-job]').forEach(el => {
        const j = editJobs.find(x => x.id === +el.dataset.editJob);
        if (j) el.innerHTML = editJobHtml(j);
    });
    const ended = editJobs.filter(j => j.ended && !editJobsTold.has(j.id));
    ended.forEach(j => {
        editJobsTold.add(j.id);
        if (Date.now() / 1000 - j.ended < 60) toast(`${j.name}: ${editJobText(j)}`, j.state === 'failed' ? 'err' : 'ok');
    });
    if (ended.length && currentLibrarySource && box && box.offsetParent) loadLibrarySource(currentLibrarySource);
    if (busy) editJobsTimer = setTimeout(watchEditJobs, 3000);
}

function splitModal(item, opts = {}) {
    const src = item.source || currentLibrarySource;
    // Opened from an Edit window: closing goes back to it.
    openModal('tpl-split-modal', (node, close) => {
        const f = (k) => node.querySelector(`[data-f="${k}"]`);
        const q = (r) => node.querySelector(`[data-role="${r}"]`);
        const m = item.metadata || {};
        const title = cleanTitle(m.title || item.filename);
        q('title').textContent = `Split / Trim: ${title}`;
        q('filename').textContent = item.path;
        if (m.thumbnail) q('thumb').innerHTML = `<img src="/${esc(m.thumbnail)}" alt="">`;
        if (opts.backToEdit) { q('backBtn').hidden = false; q('cancelBtn').textContent = '← Back to Edit'; }

        let dur = +m.duration || 0;
        api(`/api/media/details?source=${encodeURIComponent(src)}&path=${encodeURIComponent(item.path)}`).then(r => {
            const p = (r && r.probe) || {};
            if (!dur && p.duration) dur = +p.duration;
            const bits = [];
            if (p.duration || dur) bits.push(fmtDuration(p.duration || dur));
            if (p.width) bits.push(`${p.width}×${p.height}${p.vcodec ? ' ' + p.vcodec.toUpperCase() : ''}`);
            if (p.size) bits.push(p.size > 1e9 ? `${(p.size / 1e9).toFixed(1)} GB` : `${Math.round(p.size / 1e6)} MB`);
            bits.push(src);
            q('facts').textContent = bits.join('  ·  ');
        });

        const splitPane = q('splitPane'), trimPane = q('trimPane');
        const tabSplit = q('tabSplit'), tabTrim = q('tabTrim');
        const doSplit = q('doSplit'), doTrim = q('doTrim');
        let tl = null;
        const isSplit = () => splitPane.style.display !== 'none';
        const setTab = (split) => {
            tabSplit.classList.toggle('active', split);
            tabTrim.classList.toggle('active', !split);
            splitPane.style.display = split ? '' : 'none';
            trimPane.style.display = split ? 'none' : '';
            doSplit.hidden = !split;
            doTrim.hidden = split;
            if (tl) tl.setMode(split ? 'split' : 'trim');
            paintSummary();
        };
        tabSplit.addEventListener('click', () => setTab(true));
        tabTrim.addEventListener('click', () => setTab(false));

        // What the result will be, in words: the parts and their lengths, or
        // what a trim keeps and loses at each end.
        const splitTimes = () => (f('times').value || '').split(',').map(s => parseFloat(s.trim()))
            .filter(n => n > 0 && (!dur || n < dur)).sort((a, b) => a - b);
        const paintSummary = () => {
            const len = (a, b) => fmtDuration(Math.max(0, b - a));
            if (isSplit()) {
                const pts = splitTimes();
                if (!pts.length || !dur) { q('splitParts').innerHTML = ''; q('footNote').textContent = ''; return; }
                const edges = [0, ...pts, dur];
                q('splitParts').innerHTML = edges.slice(0, -1).map((a, i) =>
                    `<div class="sp-part"><b>Part ${i + 1}</b><span class="mono">${tlFmt(a)} → ${tlFmt(edges[i + 1])}</span><span>${len(a, edges[i + 1])}</span></div>`).join('');
                q('footNote').textContent = `${pts.length + 1} new files`;
            } else {
                const a = parseFloat(f('start').value) || 0;
                const b = f('end').value.trim() === '' ? dur : parseFloat(f('end').value);
                if (!dur) { q('trimSummary').textContent = ''; return; }
                q('trimSummary').innerHTML = `<div class="sp-part"><b>Keeps</b><span class="mono">${tlFmt(a)} → ${tlFmt(b)}</span><span>${len(a, b)}</span></div>`
                    + `<div class="sp-part is-lost"><b>Loses</b><span>${len(0, a)} from the start · ${len(b, dur)} from the end</span><span></span></div>`;
                q('footNote').textContent = `Keeps ${len(a, b)} of ${fmtDuration(dur)}`;
            }
        };
        f('times').addEventListener('input', paintSummary);
        f('start').addEventListener('input', paintSummary);
        f('end').addEventListener('input', paintSummary);

        // Timeline. Needs a duration: the cached one, else a probe (the same
        // fallback the Control Desk scrubber uses). Without one there is nothing
        // to lay out, so it stays hidden and the number fields still work.
        (async () => {
            if (!dur || !isFinite(dur)) {
                const r = await api(`/api/media/duration?path=${encodeURIComponent(item.path)}`);
                dur = (r && r.duration) || 0;
            }
            if (!dur || dur < 1) { node.querySelectorAll('[data-tl]').forEach(el => { el.hidden = true; }); return; }
            tl = buildTimeline(node, item, src, dur, {
                onChange: (s) => {
                    // Timeline -> fields.
                    f('times').value = s.splits.map(n => n.toFixed(2)).join(', ');
                    f('start').value = s.trimIn.toFixed(2);
                    f('end').value = (s.trimOut >= s.duration - 0.05) ? '' : s.trimOut.toFixed(2);
                    paintSummary();
                },
            });
            tl.setMode(isSplit() ? 'split' : 'trim');
            // Fields -> timeline, so typing and Suggest still drive the strip.
            f('times').addEventListener('change', () => tl.setSplits(splitTimes()));
            const syncTrim = () => tl.setTrim(parseFloat(f('start').value) || 0,
                                              f('end').value.trim() === '' ? null : parseFloat(f('end').value));
            f('start').addEventListener('change', syncTrim);
            f('end').addEventListener('change', syncTrim);
            paintSummary();
        })();

        const suggestStatus = q('suggestStatus');
        q('suggest').addEventListener('click', async (e) => {
            const btn = e.currentTarget; btn.disabled = true;
            suggestStatus.textContent = 'Scanning… (decodes the whole file, may take a minute)';
            const r = await api('/api/media/suggest-splits', 'POST', { source: src, path: item.path });
            btn.disabled = false;
            if (r.error) { suggestStatus.textContent = r.error; return; }
            const pts = r.points || [];
            f('times').value = pts.join(', ');
            if (tl) tl.setSplits(pts);
            paintSummary();
            suggestStatus.textContent = pts.length
                ? `Found ${pts.length} likely cut point(s). Check them on the timeline before splitting.`
                : 'No clear black/silence boundaries found — set the cut points on the timeline.';
        });

        // Under way: the window says so, and that there is nothing to wait for.
        const started = (r) => {
            if (!r.job) { toast(r.error || 'It could not be started', 'err'); return; }
            const split = r.job.kind === 'split';
            node.querySelectorAll('.sp-tabs, .sp-main').forEach(el => { el.style.display = 'none'; });
            doSplit.hidden = doTrim.hidden = true;
            q('started').hidden = false;
            q('startedTitle').textContent = split ? 'The split has started' : 'The trim has started';
            q('startedJob').dataset.editJob = r.job.id;
            q('startedJob').innerHTML = editJobHtml(r.job);
            q('footNote').textContent = '';
            if (!opts.backToEdit) q('cancelBtn').textContent = 'Close';
            watchEditJobs();
        };

        doSplit.addEventListener('click', async () => {
            const times = splitTimes();
            if (!times.length) { toast('Set at least one split point', 'err'); return; }
            const deleteOriginal = f('splitAfter').value === 'delete';
            if (deleteOriginal && !confirm('Delete the original after splitting? This cannot be undone.')) return;
            doSplit.disabled = true;
            started(await api('/api/media/split', 'POST', { source: src, path: item.path, times, delete_original: deleteOriginal }));
            doSplit.disabled = false;
        });

        doTrim.addEventListener('click', async () => {
            const start = parseFloat(f('start').value) || 0;
            const endRaw = f('end').value.trim();
            const end = endRaw === '' ? null : parseFloat(endRaw);
            const after = f('trimAfter').value;
            const deleteOriginal = after === 'delete';
            const replaceOriginal = after === 'replace';
            if ((deleteOriginal || replaceOriginal)
                && !confirm(replaceOriginal
                    ? 'Replace the original with the trimmed copy? Once the copy is made, the original is deleted and cannot be recovered.'
                    : 'Delete the original after trimming? This cannot be undone.')) return;
            doTrim.disabled = true;
            started(await api('/api/media/trim', 'POST', {
                source: src, path: item.path, start, end,
                delete_original: deleteOriginal, replace_original: replaceOriginal,
            }));
            doTrim.disabled = false;
        });
    }, { onClose: (how) => { if (how === 'cancel' && opts.backToEdit) metadataModal(item); } });
}

function renderLibraryTable() {
    const q = (document.getElementById('librarySearch').value || '').toLowerCase().trim();
    // In cross-source search mode the server has already matched these items,
    // over more fields than this filter knows about (series, canonical tags).
    // Re-filtering by the box's text would drop anything matched on a field the
    // row doesn't spell out — and it would do it on every unrelated re-render
    // too, e.g. after editing an item's metadata.
    const preMatched = librarySearchMode !== null && librarySearchMode.toLowerCase() === q;
    // Folder view: only this folder's own files — or, with "Include
    // subfolders" or while filtering, everything at or below it.
    const crossSource = librarySearchMode || libraryTagMode;
    const pre = libraryFolder ? libraryFolder + '/' : '';
    const inFolder = crossSource ? libraryItems : libraryItems.filter(it => {
        const d = libRelDir(it);
        if (d === null) return true;
        return (libraryFlat || q) ? (d === libraryFolder || (d + '/').startsWith(pre)) : d === libraryFolder;
    });
    renderLibFolderBar(q);
    libraryFiltered = (!q || preMatched) ? inFolder : inFolder.filter(it =>
        (it.metadata?.title || '').toLowerCase().includes(q) || (it.filename || '').toLowerCase().includes(q)
        || (it.metadata?.tags || []).some(t => t.toLowerCase().includes(q)));

    // Selection survives a re-render (e.g. after a search or a reload) by
    // path, not row index — drop anything no longer in view/existence.
    const stillPresent = new Set(libraryItems.map(it => it.path));
    for (const p of selectedLibraryPaths) if (!stillPresent.has(p)) selectedLibraryPaths.delete(p);

    const tbody = document.getElementById('libraryBody');
    if (!libraryFiltered.length) {
        const why = (!q && !crossSource && document.querySelector('#libFolderBar .lib-subfolder'))
            ? 'No files directly in this folder — open one from the 📂 subfolders button above, or tick “Include subfolders”' : 'No files match';
        tbody.innerHTML = `<tr><td colspan="9" class="empty">${why}</td></tr>`; updateLibBulkBar(); return;
    }

    tbody.innerHTML = libraryFiltered.map((it, i) => {
        const m = it.metadata || {};
        const tags = (m.tags || []).map(t => `<span class="lib-tag" data-tag-pick="${t}" title="Browse all ‘${t}’">${t}</span>`).join('') || '<span class="muted">—</span>';
        const srcBadge = it.source ? `<span class="badge" title="source">${it.source}</span> ` : '';
        const rating = m.rating ? `<span class="rating-pill r${m.rating}">${m.rating}</span>` : '<span class="muted">—</span>';
        const breaks = (m.break_points || []).length;
        const thumb = m.thumbnail
            ? `<img class="lib-row-thumb" src="/${m.thumbnail}" alt="">`
            : `<div class="lib-row-thumb-empty"></div>`;
        const episodeBadge = (m.season != null && m.episode != null)
            ? ` <span class="badge" title="${m.series || ''}">S${m.season}E${m.episode}</span>` : '';
        const off = !!m.disabled;
        const checked = selectedLibraryPaths.has(it.path) ? ' checked' : '';
        return `<tr${off ? ' style="opacity:.45"' : ''}>
            <td><input type="checkbox" data-lib-check="${i}"${checked}></td>
            <td class="lib-thumb-cell">${thumb}</td>
            <td><span class="lib-title file-play" data-lib-play="${i}" title="Preview in your browser (not on air)">${m.title || it.filename}</span>${episodeBadge}${off ? ' <span class="badge">disabled</span>' : ''}<span class="lib-filename-small">${srcBadge}${it.filename}</span></td>
            <td class="mono">${fmtDuration(m.duration)}</td>
            <td>${rating}</td>
            <td class="muted">${m.watershed || 'any_time'}</td>
            <td class="lib-tags-cell">${tags}</td>
            <td>${breaks ? breaks : '<span class="muted">0</span>'}</td>
            <td style="white-space:nowrap">
                <button class="btn btn-ghost btn-sm" data-lib-edit="${i}">Edit</button>
                <button class="btn btn-ghost btn-sm" data-lib-split="${i}">Split/Trim</button>
                <button class="btn btn-ghost btn-sm" data-lib-move="${i}" title="Move this file to another source or folder">Move</button>
                <button class="btn btn-ghost btn-sm" data-lib-toggle="${i}">${off ? 'Enable' : 'Disable'}</button>
                <button class="btn btn-danger btn-sm" data-lib-del="${i}">Delete</button>
            </td>
        </tr>`;
    }).join('');
    updateLibBulkBar();
}

/* ---------- Library bulk actions (checkbox multi-select) ---------- */
function updateLibBulkBar() {
    const bar = document.getElementById('libBulkBar');
    const n = selectedLibraryPaths.size;
    bar.style.display = n ? 'flex' : 'none';
    if (n) document.getElementById('libBulkCount').textContent = `${n} selected`;
    const selectAll = document.getElementById('libSelectAll');
    const visible = libraryFiltered.map(it => it.path);
    selectAll.checked = visible.length > 0 && visible.every(p => selectedLibraryPaths.has(p));
    selectAll.indeterminate = !selectAll.checked && visible.some(p => selectedLibraryPaths.has(p));
    // In cross-source tag-browse mode, selected items can each belong to a
    // DIFFERENT source, so nothing is excluded here — /api/media/move still
    // rejects a no-op move (same source -> same source) per item.
    const excludeSource = libraryTagMode ? null : currentLibrarySource;
    const moveSel = document.getElementById('libBulkMoveTarget');
    if (moveSel && moveSel.dataset.forSource !== String(excludeSource)) {
        moveSel.innerHTML = '<option value="">Move to…</option>' +
            sources.filter(s => s.name !== excludeSource).map(s => `<option value="${s.name}">${s.name}</option>`).join('');
        moveSel.dataset.forSource = String(excludeSource);
    }
}

// Reload whatever's currently on screen after a bulk action — a per-source
// tab, or the cross-source tag-browse view if that's what's open (reloading
// via loadLibrarySource there would silently exit tag-browse mode).
function reloadLibraryView() {
    if (libraryTagMode) selectTag(libraryTagMode);
    else if (currentLibrarySource) loadLibrarySource(currentLibrarySource);
}

document.getElementById('libSelectAll')?.addEventListener('change', (e) => {
    const on = e.target.checked;
    for (const it of libraryFiltered) {
        if (on) selectedLibraryPaths.add(it.path);
        else selectedLibraryPaths.delete(it.path);
    }
    renderLibraryTable();
});
document.getElementById('libBulkClear')?.addEventListener('click', () => {
    selectedLibraryPaths.clear();
    renderLibraryTable();
});
document.getElementById('libBulkDisable')?.addEventListener('click', () => bulkSetDisabled(true));
document.getElementById('libBulkEnable')?.addEventListener('click', () => bulkSetDisabled(false));
document.getElementById('libBulkDelete')?.addEventListener('click', bulkDeleteSelected);
document.getElementById('libBulkMove')?.addEventListener('click', bulkMoveSelected);
document.getElementById('libFolderBar')?.addEventListener('click', (e) => {
    if (e.target.closest('#libSubsToggle')) {
        librarySubsOpen = !librarySubsOpen;
        renderLibFolderBar(document.getElementById('librarySearch')?.value?.trim().toLowerCase() || '');
        return;
    }
    const b = e.target.closest('[data-lib-folder]');
    if (b) openLibraryFolder(b.dataset.libFolder);
});
document.getElementById('libFolderBar')?.addEventListener('change', (e) => {
    if (e.target.id !== 'libFlat') return;
    libraryFlat = e.target.checked;
    try { sessionStorage.setItem('tvstation.libFlat', libraryFlat ? '1' : '0'); } catch (err) { /* not fatal */ }
    renderLibraryTable();
});
document.getElementById('libBulkBrowse')?.addEventListener('click', async () => {
    const chosen = await pickFolder('');
    if (!chosen) return;
    const sel = document.getElementById('libBulkMoveTarget');
    let opt = Array.from(sel.options).find(o => o.value === chosen);
    if (!opt) {
        opt = document.createElement('option');
        opt.value = chosen;
        opt.textContent = chosen;
        sel.appendChild(opt);
    }
    sel.value = chosen;
});

async function bulkSetDisabled(disabled) {
    const items = libraryItems.filter(it => selectedLibraryPaths.has(it.path));
    if (!items.length) return;
    let ok = 0;
    for (const it of items) {
        const src = it.source || currentLibrarySource;
        const r = await api(`/api/metadata/${encodeURIComponent(src)}`, 'POST', { path: it.path, disabled });
        if (r && !r.error) ok++;
    }
    toast(`${disabled ? 'Disabled' : 'Enabled'} ${ok}/${items.length} file(s)`, ok === items.length ? 'ok' : 'err');
    reloadLibraryView();
}

async function bulkDeleteSelected() {
    const items = libraryItems.filter(it => selectedLibraryPaths.has(it.path));
    if (!items.length) return;
    if (!confirm(`Delete ${items.length} file(s) permanently from disk?\n\nThis cannot be undone.`)) return;
    let ok = 0;
    for (const it of items) {
        const src = it.source || currentLibrarySource;
        const r = await api('/api/media/delete', 'POST', { source: src, path: it.path });
        if (r && !r.error) ok++;
    }
    toast(`Deleted ${ok}/${items.length} file(s)`, ok === items.length ? 'ok' : 'err');
    selectedLibraryPaths.clear();
    reloadLibraryView();
}

async function bulkMoveSelected() {
    const target = document.getElementById('libBulkMoveTarget').value;
    if (!target) { toast('Choose a destination', 'err'); return; }
    // A value that matches a known source name moves into that source (as
    // before); anything else is a raw folder path from Browse… / a new
    // folder, moved there directly regardless of source registration.
    const isKnownSource = sources.some(s => s.name === target);
    const items = libraryItems.filter(it => selectedLibraryPaths.has(it.path));
    if (!items.length) return;
    if (!confirm(`Move ${items.length} file(s) to "${target}"?`)) return;
    let ok = 0;
    for (const it of items) {
        const src = it.source || currentLibrarySource;
        if (isKnownSource && src === target) continue;   // already there — nothing to do
        const body = isKnownSource
            ? { source: src, path: it.path, target_source: target }
            : { source: src, path: it.path, target_path: target };
        const r = await api('/api/media/move', 'POST', body);
        if (r && !r.error) ok++;
    }
    toast(`Moved ${ok}/${items.length} file(s)`, ok === items.length ? 'ok' : 'err');
    selectedLibraryPaths.clear();
    reloadLibraryView();
}

// A first guess at the real title, to prefill the manual search box so the
// operator edits rather than types from scratch. Strips the release-scene
// furniture — year, resolution, source, codec, group — the same shapes
// subtitle_fetch._guess_title strips server-side. Deliberately rough: it is a
// starting point in an editable box, and the operator is about to correct it.
// (That it CANNOT be made reliable is the reason the manual box exists.)
function cleanGuessFromFilename(filename) {
    let s = String(filename || '').replace(/\.[^.]+$/, '');
    s = s.replace(/[[(][^\])]*[\])]/g, ' ');
    s = s.replace(/\b(1080p|720p|480p|2160p|4k|bluray|brrip|bdrip|webrip|web-?dl|hdtv|hdrip|dvdrip|dvdscr|xvid|x264|x265|hevc|h264|h265|aac|ac3|dts|yify|rarbg|etrg|repack|proper|remastered|extended|unrated|multi-?subs?|full episode)\b.*$/i, ' ');
    s = s.replace(/\b(19|20)\d{2}\b.*$/, ' ');      // the year and everything after it
    s = s.replace(/[._]+/g, ' ').replace(/\s+/g, ' ').trim();
    return s;
}

/* The Edit window's frame (2026-12-13 redesign): section switching, hiding
   what does not apply to this TYPE of file, the header's facts and status
   chips, the audio-track list, airing history, preview, and a guard against
   closing with unsaved changes. The tools inside each section are wired by
   metadataModal as before — they find their controls by data-role, wherever
   the layout puts them. */
function edWindowSetup(node, item, src, m, f) {
    const q = (s) => node.querySelector(s);
    const qa = (s) => node.querySelectorAll(s);

    // Sections.
    const show = (sec) => {
        qa('.ed-nav [data-sec]').forEach(b => b.classList.toggle('active', b.dataset.sec === sec));
        qa('.ed-sec').forEach(s => s.classList.toggle('active', s.dataset.sec === sec));
        q('.ed-main').scrollTop = 0;
    };
    qa('.ed-nav [data-sec]').forEach(b => b.addEventListener('click', () => show(b.dataset.sec)));

    // Only what applies to this type: adverts and idents have no subtitles,
    // episodes or synopsis; films have no ident voice-over.
    const applyType = () => {
        const t = f('type').value === 'films' ? 'film' : f('type').value;
        qa('[data-types]').forEach(el => {
            el.hidden = !el.dataset.types.split(' ').includes(t);
        });
        const cur = q('.ed-nav [data-sec].active');
        if (cur && cur.hidden) show('overview');
    };
    f('type').addEventListener('change', applyType);
    applyType();

    // Preview: the thumbnail and the button both play the file.
    // A file the browser can play is played whole. Anything else (.avi, .mkv,
    // HEVC…) only plays as an excerpt the server converts as it sends, so it
    // gets a minute from a tenth of the way in — past any leader and titles.
    const preview = () => {
        const url = `/api/media/stream?source=${encodeURIComponent(src)}&path=${encodeURIComponent(item.path)}`;
        if (/\.(mp4|m4v|webm|mov)$/i.test(item.path)) { previewFile(url, m.title || item.filename); return; }
        const d = +m.duration || 0;
        const start = d > 120 ? Math.min(d * 0.1, 300) : 0;
        previewFile(url, `${m.title || item.filename} — a minute from ${tlFmt(start)}`,
                    { start, end: d ? Math.min(d, start + 60) : start + 60 });
    };
    q('[data-role="preview"]').addEventListener('click', preview);
    q('[data-role="previewBtn"]').addEventListener('click', preview);

    // Break points read as times, not just seconds.
    const bt = q('[data-role="breakTimes"]');
    const paintBreaks = () => {
        const pts = f('break_points').value.split(',').map(s => +s.trim()).filter(n => n > 0);
        bt.textContent = pts.length ? 'At ' + pts.map(s => {
            const h = Math.floor(s / 3600), mm = Math.floor(s % 3600 / 60), ss = Math.round(s % 60);
            return (h ? h + ':' + String(mm).padStart(2, '0') : mm) + ':' + String(ss).padStart(2, '0');
        }).join(', ') : '';
    };
    f('break_points').addEventListener('input', paintBreaks);
    paintBreaks();

    // Status chips, from what is already known about the file.
    const chips = [];
    const chip = (text, tone) => chips.push(`<span class="ed-chip is-${tone}">${esc(text)}</span>`);
    if (m.disabled) chip('Disabled — never scheduled', 'red');
    if (m.rating) chip(`Rated ${m.rating}` + (m.watershed && m.watershed !== 'any_time'
        ? ` · ${m.watershed.replace('after_', 'after ').replace('before_', 'before ')}:00` : ''), 'amber');
    if ((m.break_points || []).length) chip(`${m.break_points.length} break point${m.break_points.length > 1 ? 's' : ''}`, 'teal');
    if (m.leader_confirmed) chip('Leader trimmed', 'green');
    else if (m.leader_end && !m.leader_rejected) chip('Leader found — needs a look', 'amber');
    if (m.multi_episode) chip('Several episodes', 'teal');
    if (m.subtitles === 'always') chip('Subtitles always on', 'blue');
    if (m.no_filler) chip('Not a gap filler', 'grey');
    const chipsEl = q('[data-role="chips"]');
    const paintChips = (extra) => { chipsEl.innerHTML = chips.join('') + (extra || ''); };
    paintChips();

    // File facts, audio tracks and history: one request, a probe of the file.
    api(`/api/media/details?source=${encodeURIComponent(src)}&path=${encodeURIComponent(item.path)}`).then(r => {
        const facts = q('[data-role="facts"]');
        if (!r || r.error) { facts.textContent = (r && r.error) || 'Could not read the file'; return; }
        const p = r.probe || {};
        const typeName = (f('type').selectedOptions[0] || {}).textContent || '';
        const bits = [typeName];
        if (m.series) bits.push(m.season != null && m.episode != null
            ? `${m.series} S${String(m.season).padStart(2, '0')}E${String(m.episode).padStart(2, '0')}` : m.series);
        if (p.duration) bits.push(fmtDuration(p.duration));
        if (p.width) bits.push(`${p.width}×${p.height}${p.vcodec ? ' ' + p.vcodec.toUpperCase() : ''}`);
        if (p.size) bits.push(p.size > 1e9 ? `${(p.size / 1e9).toFixed(1)} GB` : `${Math.round(p.size / 1e6)} MB`);
        bits.push(src);
        facts.textContent = bits.filter(Boolean).join('  ·  ');
        const ff = q('[data-role="fileFacts"]');
        if (ff) ff.textContent = [p.fps ? `${p.fps} fps` : '',
            p.audio && p.audio.length ? `${p.audio.length} audio track${p.audio.length > 1 ? 's' : ''}` : 'no audio',
            p.subtitles && p.subtitles.length ? `${p.subtitles.length} embedded subtitle track(s)` : ''].filter(Boolean).join('  ·  ');

        // Audio tracks: the choice is only offered when there IS one.
        const wasDirty = node._edDirty();
        const sel = f('audio_track');
        const tracks = p.audio || [];
        sel.innerHTML = '<option value="">Automatic</option>' + tracks.map(t => {
            const lang = t.language && t.language !== 'und' ? t.language.toUpperCase() : '';
            const label = [`Track ${t.track}`, lang, t.title, t.codec && t.codec.toUpperCase(),
                           t.channels ? (t.channels === 6 ? '5.1' : t.channels === 2 ? 'stereo' : t.channels === 1 ? 'mono' : t.channels + 'ch') : '']
                .filter(Boolean).join(' · ');
            return `<option value="${t.track}">${esc(label)}</option>`;
        }).join('');
        sel.value = m.audio_track ? String(m.audio_track) : '';
        sel.disabled = tracks.length < 2 && !m.audio_track;
        if (tracks.length < 2) q('[data-role="audioHint"]').textContent =
            tracks.length ? 'This file has one soundtrack, so there is nothing to choose.' : 'No soundtrack found in this file.';
        // The list arrives after the first snapshot; re-take it, unless the
        // operator has already started editing (then their edits stay "unsaved").
        if (!wasDirty) node._edBaseline = node._edSnapshot();

        // History.
        const h = r.history || { aired: [], upcoming: [] };
        const when = (e) => {
            const d = new Date(e.date + 'T00:00');
            return `<div class="ed-hist-row"><b>${d.toLocaleDateString(undefined, { weekday: 'short', day: 'numeric', month: 'short' })} ${esc(e.time || '')}</b> <span>${esc(e.channel_name)}</span></div>`;
        };
        q('[data-role="histUpcoming"]').innerHTML = h.upcoming.length ? h.upcoming.map(when).join('')
            : '<span class="hint">Not scheduled in the next 7 days.</span>';
        q('[data-role="histAired"]').innerHTML = h.aired.length ? h.aired.map(when).join('')
            : '<span class="hint">Not on in the last 7 days.</span>';
        if (h.upcoming.length) {
            const n = h.upcoming[0], d = new Date(n.date + 'T00:00');
            paintChips(`<span class="ed-chip is-blue">Next on ${esc(d.toLocaleDateString(undefined, { weekday: 'short' }))} ${esc(n.time || '')} · ${esc(n.channel_name)}</span>`);
        }
    });

    // Unsaved changes: closing by the backdrop or Cancel asks first.
    node._edSnapshot = () => [...qa('[data-f]')].map(el => el.type === 'checkbox' ? el.checked : el.value).join('\u0001');
    node._edBaseline = node._edSnapshot();
    node._edDirty = () => node._edSnapshot() !== node._edBaseline;
    const note = q('[data-role="dirtyNote"]');
    node.addEventListener('input', () => { note.textContent = node._edDirty() ? 'Unsaved changes' : ''; });
    node.addEventListener('change', () => { note.textContent = node._edDirty() ? 'Unsaved changes' : ''; });
    node._canClose = () => !node._edDirty() || confirm('Close without saving your changes?');
}

function metadataModal(item) {
    // In cross-source tag-browse mode each row carries its own source; fall
    // back to the currently-open source tab in normal per-source browsing.
    const src = item.source || currentLibrarySource;
    openModal('tpl-metadata-modal', (node, close) => {
        const m = item.metadata || {};
        const f = (k) => node.querySelector(`[data-f="${k}"]`);
        node.querySelector('[data-role="title"]').textContent = cleanTitle(m.title || item.filename);
        node.querySelector('[data-role="filename"]').textContent = item.path;
        f('title').value = m.title || '';
        f('type').value = m.type || 'programme';
        f('series').value = m.series || '';
        f('season').value = m.season ?? '';
        f('episode').value = m.episode ?? '';
        f('rating').value = m.rating || '';
        {
            // A hand-typed value from before this was a list is kept, not lost.
            const ws = m.watershed || 'any_time';
            if (![...f('watershed').options].some(o => o.value === ws)) {
                f('watershed').insertAdjacentHTML('beforeend', `<option value="${esc(ws)}">${esc(ws)}</option>`);
            }
            f('watershed').value = ws;
        }
        f('plot').value = m.plot || '';
        f('no_filler').checked = !!m.no_filler;
        f('subtitles').value = m.subtitles || '';
        f('subtitle_delay').value = m.subtitle_delay ?? '';
        f('tags').value = (m.tags || []).join(', ');
        f('followed_by_tag').value = m.sequence?.followed_by_tag || '';
        f('preceded_by_tag').value = m.sequence?.preceded_by_tag || '';
        f('preferred_ident_tag').value = m.branding?.preferred_ident_tag || '';
        f('preferred_bumper_tag').value = m.branding?.preferred_bumper_tag || '';
        f('voiceover_cue_seconds').value = m.voiceover_cue_seconds ?? '';
        if (f('ident_vo')) f('ident_vo').value = m.ident_vo || '';
        f('break_points').value = (m.break_points || []).join(', ');
        f('notes').value = m.notes || '';

        const thumbEl = node.querySelector('[data-role="thumb"]');
        const thumbLarge = node.querySelector('[data-role="thumbLarge"]');
        const showThumb = (path) => {
            const src = `/${path}?t=${Date.now()}`;
            thumbEl.innerHTML = `<img src="${src}" alt="">`;
            if (thumbLarge) thumbLarge.innerHTML = `<img src="${src}" alt="thumbnail">`;
        };
        if (m.thumbnail) showThumb(m.thumbnail);
        else if (thumbLarge) thumbLarge.innerHTML = '<span class="ed-thumb-none">No thumbnail yet</span>';
        edWindowSetup(node, item, src, m, f);

        node.querySelector('[data-role="genThumb"]').addEventListener('click', async (e) => {
            const btn = e.target;
            btn.disabled = true; btn.textContent = 'Generating…';
            const r = await api(`/api/metadata/${src}/thumbnail`, 'POST', {
                path: item.path, force: !!m.thumbnail,
            });
            btn.disabled = false; btn.textContent = 'Generate thumbnail';
            if (r.error) { toast(r.error, 'err'); return; }
            m.thumbnail = r.thumbnail;
            item.metadata.thumbnail = r.thumbnail;
            showThumb(r.thumbnail);
            toast('Thumbnail generated', 'ok');
            renderLibraryTable();
        });

        // "Look up this title now" — the enrichment pass, for this one file,
        // while the operator waits. It FORCES the OMDb re-ask (see
        // enrichment.enrich_now): an item that has already been asked has its
        // rating/plot/genre gaps permanently closed, so without that this
        // button would do nothing on exactly the items somebody opens.
        //
        // The fields are refilled from what comes back, but only where they
        // are still EMPTY — a lookup must never overwrite something the
        // operator typed by hand, and this form may have unsaved edits in it.
        const lookupBtn = node.querySelector('[data-role="lookupInfo"]');
        const lookupStatus = node.querySelector('[data-role="lookupStatus"]');
        lookupBtn?.addEventListener('click', async () => {
            lookupBtn.disabled = true;
            lookupBtn.textContent = 'Looking…';
            lookupStatus.textContent = '';
            const r = await api('/api/enrichment/enrich-one', 'POST',
                                { source: src, path: item.path, force: true });
            lookupBtn.disabled = false;
            lookupBtn.textContent = '🔎 Look up this title now';
            if (r.error) { lookupStatus.textContent = r.error; toast(r.error, 'err'); return; }
            const got = r.metadata || {};
            const fill = (key, value) => {
                const el = f(key);
                if (!el || value == null || value === '') return false;
                if ((el.value || '').trim() !== '') return false;   // never clobber
                el.value = value;
                return true;
            };
            const shown = [];
            if (fill('title', got.title)) shown.push('title');
            if (fill('rating', got.rating)) shown.push('rating');
            if (fill('tags', (got.tags || []).join(', '))) shown.push('tags');
            if (fill('notes', got.plot)) shown.push('synopsis');
            if (got.thumbnail) { item.metadata.thumbnail = got.thumbnail; showThumb(got.thumbnail); }
            const filled = r.filled || [];
            if (!filled.length) {
                lookupStatus.textContent = r.asked_omdb
                    ? 'Nothing new — the lookup ran and had nothing to add for this title.'
                    : 'Nothing new.';
                toast('Nothing new to add', 'info');
                return;
            }
            lookupStatus.textContent = `Found: ${filled.join(', ')}`
                + (shown.length ? ` — filled ${shown.join(', ')} above (Save to keep).`
                                : ' — the fields above already had values, so nothing was overwritten.');
            toast(`Looked up: ${filled.join(', ')}`, 'ok');
            renderLibraryTable();
        });

        // ...and the manual half, which is the one that matters for the items
        // that are stuck. The automatic pass derives a name from the FILENAME,
        // and a release name is often not a title anyone can look up —
        // "porkys.1982.720p.bluray…" returns nothing from OMDb while "Porky's"
        // returns the film. Measured 2026-08-15: 207 items already asked and
        // still with no synopsis, which is exactly this. So: type the real
        // name, pick the entry, and it is applied by imdbID — no title
        // matching left to get wrong.
        const omdbQuery = node.querySelector('[data-role="omdbQuery"]');
        const omdbSearch = node.querySelector('[data-role="omdbSearch"]');
        const omdbResults = node.querySelector('[data-role="omdbResults"]');
        if (omdbQuery) omdbQuery.value = m.title || cleanGuessFromFilename(item.filename);

        const runOmdbSearch = async () => {
            const q = (omdbQuery.value || '').trim();
            if (!q) { toast('Type a name to search for', 'err'); return; }
            omdbSearch.disabled = true; omdbSearch.textContent = 'Searching…';
            omdbResults.innerHTML = '';
            const r = await api('/api/enrichment/search', 'POST', { query: q });
            omdbSearch.disabled = false; omdbSearch.textContent = 'Search';
            if (r.error) { omdbResults.innerHTML = `<span class="hint">${esc(r.error)}</span>`; return; }
            const rows = r.results || [];
            if (!rows.length) {
                omdbResults.innerHTML = `<span class="hint">${esc(r.message || 'Nothing found.')}</span>`;
                return;
            }
            omdbResults.innerHTML = rows.map(x => `
                <div style="display:flex;align-items:center;gap:8px;padding:3px 0">
                    <button type="button" class="btn btn-ghost btn-sm" data-omdb="${esc(x.imdb_id)}">Use this</button>
                    <span>${esc(x.title)} <span class="muted">(${esc(x.year || '')}${x.type ? ' · ' + esc(x.type) : ''})</span></span>
                </div>`).join('');
        };
        omdbSearch?.addEventListener('click', runOmdbSearch);
        omdbQuery?.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') { e.preventDefault(); runOmdbSearch(); }
        });

        omdbResults?.addEventListener('click', async (e) => {
            const btn = e.target.closest('[data-omdb]');
            if (!btn) return;
            btn.disabled = true;
            const r = await api('/api/enrichment/apply', 'POST',
                                { source: src, path: item.path, imdb_id: btn.dataset.omdb });
            btn.disabled = false;
            if (r.error) { toast(r.error, 'err'); return; }
            const got = r.metadata || {};
            const fill = (key, value) => {
                const el = f(key);
                if (!el || value == null || value === '') return false;
                if ((el.value || '').trim() !== '') return false;
                el.value = value; return true;
            };
            fill('title', got.title);
            fill('rating', got.rating);
            fill('tags', (got.tags || []).join(', '));
            fill('notes', got.plot);
            const filled = r.filled || [];
            const chosen = r.chosen || {};
            lookupStatus.textContent = filled.length
                ? `Took ${filled.join(', ')} from ${chosen.title} (${chosen.year}) — Save to keep.`
                : `${chosen.title} (${chosen.year}) added nothing new — those fields already had values.`;
            toast(filled.length ? `Applied ${chosen.title}` : 'Nothing new to add', filled.length ? 'ok' : 'info');
            renderLibraryTable();
        });

        // Subtitle file: what this title actually has, and a manual search to
        // fix it. The automatic fetch refuses any result whose title it
        // doesn't recognise (right for something running unattended, but it
        // leaves films like The China Syndrome with nothing and no
        // explanation), so this shows the whole result list — with the
        // automatic pass's own verdict on each — and lets the operator choose.
        const subCurrent = node.querySelector('[data-role="subCurrent"]');
        const subRemove = node.querySelector('[data-role="subRemove"]');
        const subStatus = node.querySelector('[data-role="subStatus"]');
        const subResults = node.querySelector('[data-role="subResults"]');
        let haveApiKey = true;

        const refreshSub = async () => {
            const r = await api(`/api/subtitles/for-file?source=${encodeURIComponent(src)}`
                                + `&path=${encodeURIComponent(item.path)}`);
            if (r.error) { subCurrent.textContent = r.error; return; }
            haveApiKey = r.have_api_key !== false;
            if (r.sidecar) {
                const kb = r.bytes ? ` · ${Math.round(r.bytes / 1024)} KB` : '';
                // A non-exact match is a generic .srt picked up from the
                // folder — the usual reason a subtitle belongs to a different
                // film, so say it rather than just showing the name.
                subCurrent.innerHTML = `Using <strong>${esc(r.name)}</strong>${kb}`
                    + (r.exact ? '' : ' <em>— a generic .srt found in the same folder, '
                                    + 'not named after this file</em>');
                subRemove.hidden = false;
            } else {
                subCurrent.textContent = 'No subtitle file for this one.';
                subRemove.hidden = true;
            }
        };
        refreshSub();

        // Auto-sync: ffsubsync re-times the .srt against the soundtrack, in
        // the background. Polled while it runs; see subtitle_sync.py.
        const subSync = node.querySelector('[data-role="subSync"]');
        const subSyncUndo = node.querySelector('[data-role="subSyncUndo"]');
        const subSyncStatus = node.querySelector('[data-role="subSyncStatus"]');
        let subSyncTimer = null;
        const paintSync = (s) => {
            if (!subSync || !s) return;
            if (!s.available) {
                subSync.disabled = true;
                subSyncStatus.textContent = 'ffsubsync is not installed on this box.';
                return;
            }
            const job = s.job || {};
            const busy = ['queued', 'waiting', 'running'].includes(job.state);
            subSync.disabled = busy;
            subSync.textContent = busy ? '⏳ Syncing…' : '🎧 Auto-sync subtitles';
            subSyncUndo.hidden = busy || !s.has_original;
            if (job.message) {
                subSyncStatus.textContent = job.message;
            } else if (s.last) {
                const bits = [];
                if (s.last.offset != null) bits.push(`moved ${s.last.offset >= 0 ? '+' : ''}${(+s.last.offset).toFixed(1)}s`);
                if (s.last.scale != null && Math.abs(s.last.scale - 1) > 1e-4) bits.push(`speed ×${(+s.last.scale).toFixed(4)}`);
                subSyncStatus.textContent = `Auto-synced ${s.last.at}${bits.length ? ' (' + bits.join(', ') + ')' : ''}.`;
            } else if (s.failed) {
                subSyncStatus.textContent = `Not synced (${s.failed.at}): ${s.failed.why || 'it did not finish'}.`;
            } else {
                subSyncStatus.textContent = '';
            }
            clearTimeout(subSyncTimer);
            if (busy && node.isConnected) subSyncTimer = setTimeout(pollSync, 5000);
            if (job.state === 'done' && f('subtitle_delay')) f('subtitle_delay').value = '';
        };
        const pollSync = async () => {
            const r = await api(`/api/subtitles/autosync?source=${encodeURIComponent(src)}`
                                + `&path=${encodeURIComponent(item.path)}`);
            if (!r.error) paintSync(r);
        };
        if (subSync) {
            pollSync();
            subSync.addEventListener('click', async () => {
                const r = await api('/api/subtitles/autosync', 'POST', { source: src, path: item.path });
                if (r.error) { toast(r.error, 'err'); subSyncStatus.textContent = r.error; return; }
                toast('Subtitle sync queued — runs in the background', 'info');
                pollSync();
            });
            subSyncUndo.addEventListener('click', async () => {
                if (!confirm('Put the original subtitle file back (and any delay it had)?')) return;
                const r = await api('/api/subtitles/autosync/restore', 'POST', { source: src, path: item.path });
                if (r.error) { toast(r.error, 'err'); return; }
                toast(`Restored ${r.name}`, 'ok');
                pollSync();
                refreshSub();
            });
        }

        subRemove.addEventListener('click', async () => {
            if (!confirm('Delete the subtitle file for this title?\n\nIt is removed from disk; '
                         + 'you can search for a replacement afterwards.')) return;
            const r = await api('/api/subtitles/remove', 'POST', { source: src, path: item.path });
            if (r.error) { toast(r.error, 'err'); return; }
            toast(`Removed ${r.removed}`, 'ok');
            refreshSub();
        });

        const renderSubResults = (results) => {
            subResults.innerHTML = '';
            results.forEach(c => {
                const row = document.createElement('div');
                row.className = 'sub-result';
                const bits = [];
                if (c.hash_match) bits.push('<span class="sub-tag is-good">matches this file</span>');
                if (!c.plausible) bits.push('<span class="sub-tag is-warn">title doesn’t match</span>');
                if (c.hearing_impaired) bits.push('<span class="sub-tag">HoH</span>');
                if (c.fps) bits.push(`<span class="sub-tag">${esc(c.fps)} fps</span>`);
                const se = (c.season != null && c.episode != null)
                    ? ` S${String(c.season).padStart(2, '0')}E${String(c.episode).padStart(2, '0')}` : '';
                row.innerHTML =
                    `<div class="sub-result-main">`
                    + `<div><strong>${esc(c.movie_name || '(untitled)')}</strong>`
                    + `${c.year ? ' (' + esc(c.year) + ')' : ''}${esc(se)}</div>`
                    + `<div class="mono hint">${esc(c.release || '')}</div>`
                    + `<div class="hint">${(c.downloads || 0).toLocaleString()} downloads ${bits.join(' ')}</div>`
                    + `</div>`;
                const use = document.createElement('button');
                use.type = 'button';
                use.className = 'btn btn-ghost btn-sm';
                use.textContent = 'Use this';
                use.addEventListener('click', async () => {
                    subResults.querySelectorAll('button').forEach(b => b.disabled = true);
                    subStatus.textContent = 'Downloading…';
                    const r = await api('/api/subtitles/choose', 'POST',
                                        { source: src, path: item.path, file_id: c.file_id });
                    subResults.querySelectorAll('button').forEach(b => b.disabled = false);
                    if (r.error) { subStatus.textContent = r.error; toast(r.error, 'err'); return; }
                    subStatus.textContent = `Saved as ${r.name}.`;
                    toast('Subtitle saved', 'ok');
                    subResults.innerHTML = '';
                    refreshSub();
                });
                row.appendChild(use);
                subResults.appendChild(row);
            });
        };

        node.querySelector('[data-role="subSearch"]').addEventListener('click', async (e) => {
            const btn = e.target;
            if (!haveApiKey) {
                toast('Set an OpenSubtitles API key first (Library › Processing › Subtitles)', 'err');
                return;
            }
            btn.disabled = true;
            subStatus.textContent = 'Searching OpenSubtitles…';
            subResults.innerHTML = '';
            const r = await api('/api/subtitles/search', 'POST', {
                source: src, path: item.path,
                query: node.querySelector('[data-role="subQuery"]').value.trim(),
                season: node.querySelector('[data-role="subSeason"]').value,
                episode: node.querySelector('[data-role="subEpisode"]').value,
            });
            btn.disabled = false;
            if (r.error) { subStatus.textContent = r.error; toast(r.error, 'err'); return; }
            if (!r.results || !r.results.length) {
                subStatus.textContent = `Nothing came back for "${r.query || ''}". `
                    + 'Try the title on its own, or a different wording.';
                return;
            }
            subStatus.textContent = `${r.results.length} result(s) for "${r.query || ''}" `
                + '— check the release name against your copy before choosing.';
            renderSubResults(r.results);
        });

        // Frame chooser: the 10% grab lands on a title card or a fade often
        // enough to be worth offering alternatives, so this shows five points
        // through the file and takes whichever one actually looks like the
        // programme. Nothing is generated until it's opened — five ffmpeg
        // seeks per library row, up front, would be a poor trade for a strip
        // most files never need.
        const pickBtn = node.querySelector('[data-role="pickThumb"]');
        const picker = node.querySelector('[data-role="thumbPicker"]');
        const strip = node.querySelector('[data-role="thumbStrip"]');
        const pickStatus = node.querySelector('[data-role="thumbPickStatus"]');
        pickBtn.addEventListener('click', async () => {
            if (!picker.hidden) { picker.hidden = true; pickBtn.textContent = 'Choose a different frame…'; return; }
            picker.hidden = false;
            pickBtn.textContent = 'Hide frames';
            strip.innerHTML = '<span class="hint">Grabbing frames…</span>';
            pickStatus.textContent = '';
            const r = await api(`/api/metadata/${src}/thumbnail/candidates`, 'POST', { path: item.path });
            if (r.error) { strip.innerHTML = ''; pickStatus.textContent = r.error; toast(r.error, 'err'); return; }
            strip.innerHTML = '';
            r.candidates.forEach(c => {
                const b = document.createElement('button');
                b.type = 'button';
                b.className = 'thumb-choice' + (r.chosen_fraction === c.fraction ? ' is-chosen' : '');
                b.title = `${c.percent}% into the file`;
                b.innerHTML = `<img src="/${c.thumbnail}?t=${Date.now()}" alt="frame at ${c.percent}%">`
                            + `<span>${c.percent}%</span>`;
                b.addEventListener('click', async () => {
                    strip.querySelectorAll('.thumb-choice').forEach(x => x.disabled = true);
                    pickStatus.textContent = 'Saving that frame at full size…';
                    const cr = await api(`/api/metadata/${src}/thumbnail/choose`, 'POST',
                                         { path: item.path, fraction: c.fraction });
                    strip.querySelectorAll('.thumb-choice').forEach(x => x.disabled = false);
                    if (cr.error) { pickStatus.textContent = cr.error; toast(cr.error, 'err'); return; }
                    m.thumbnail = cr.thumbnail;
                    item.metadata.thumbnail = cr.thumbnail;
                    item.metadata.chosen_thumbnail_fraction = cr.chosen_fraction;
                    showThumb(cr.thumbnail);
                    strip.querySelectorAll('.thumb-choice').forEach(x => x.classList.remove('is-chosen'));
                    b.classList.add('is-chosen');
                    pickStatus.textContent = 'Saved. This frame is kept even if the thumbnail is regenerated.';
                    toast(`Thumbnail set from ${c.percent}% in`, 'ok');
                    renderLibraryTable();
                });
                strip.appendChild(b);
            });
        });

        // --- leader detection (a VT clock or line-up card at the head) ----
        // The same detector, store and decision as Library › Needs attention ›
        // Leaders — this is the one-file view of it, with that queue card's
        // tools: the two frames AT THE CUT AS EDITED, nudges, play across the
        // cut, cut at the player position, and a two-press Trim (no popup).
        // Nothing here is part of Save: a decision takes effect when made.
        const lq = (r) => node.querySelector(`[data-role="${r}"]`);
        const ldStatus = lq('leaderStatus'), ldEnd = lq('leaderEnd'), ldReset = lq('ldReset');
        const ldConfirm = lq('leaderConfirm'), ldReject = lq('leaderReject'), ldDetect = lq('leaderDetect');
        const ldCutImg = lq('ldCutImg'), ldKeepImg = lq('ldKeepImg');
        const ld = { suggested: 0, end: 0, confirmed: false, rejected: false, enabled: true };
        const ldUrl = (t) => `/api/media/frame?source=${encodeURIComponent(src)}`
            + `&path=${encodeURIComponent(item.path)}&t=${Math.max(0, t).toFixed(2)}&w=480`;
        const ldCut = () => Math.max(0, Math.round((+ldEnd.value || 0) * 100) / 100);
        const ldSame = (a, b) => Math.abs(a - b) < 0.005;
        let ldTimer = null;
        const ldDisarm = () => {
            clearTimeout(ldConfirm._disarm);
            ldConfirm._armed = false;
            ldConfirm.classList.remove('is-armed');
        };
        const ldPaint = () => {
            const cut = ldCut();
            ldDisarm();
            ldReset.hidden = !(ld.suggested > 0) || ldSame(cut, ld.suggested);
            lq('ldCutAt').textContent = cut > 0 ? `@ ${Math.max(0, cut - 0.5).toFixed(2)}s` : '';
            lq('ldKeepAt').textContent = `@ ${cut.toFixed(2)}s`;
            clearTimeout(ldTimer);     // typing: one frame grab, not one per key
            ldTimer = setTimeout(() => {
                const box = ldCutImg.parentNode;
                if (cut > 0) { ldCutImg.src = ldUrl(cut - 0.5); box.classList.remove('is-empty'); }
                else { ldCutImg.removeAttribute('src'); box.classList.add('is-empty'); }
                ldKeepImg.src = ldUrl(cut + 0.04);
            }, 350);
            const already = ld.confirmed && ldSame(cut, ld.end);
            ldConfirm.textContent = already ? '✓ Trimmed here' : (ld.confirmed ? '✓ Trim here instead' : '✓ Trim it');
            ldConfirm.disabled = !(cut > 0) || already;
            ldReject.textContent = ld.confirmed ? '✗ Stop trimming — air it whole' : '✗ Not a leader';
            ldReject.hidden = ld.rejected || !(ld.confirmed || ld.suggested > 0);
        };
        const ldSet = (v) => { ldEnd.value = Math.max(0, Math.round((+v || 0) * 100) / 100).toFixed(2); ldPaint(); };
        ldEnd.addEventListener('input', ldPaint);
        ldEnd.addEventListener('change', () => ldSet(ldEnd.value));
        node.querySelectorAll('[data-ld-nudge]').forEach(b =>
            b.addEventListener('click', () => ldSet(ldCut() + (+b.dataset.ldNudge))));
        ldReset.addEventListener('click', () => ldSet(ld.suggested));

        const ldStream = `/api/media/stream?source=${encodeURIComponent(src)}&path=${encodeURIComponent(item.path)}`;
        lq('ldPlayCut').addEventListener('click', () => {
            const cut = ldCut();
            previewFile(ldStream, `${m.title || item.filename} — across the cut`, { start: Math.max(0, cut - 6), end: cut + 8 });
        });
        lq('ldPlayTop').addEventListener('click', () =>
            previewFile(ldStream, `${m.title || item.filename} — the leader`, { start: 0, end: Math.max(ldCut(), 8) + 4 }));
        lq('ldHere').addEventListener('click', () => {
            const video = document.getElementById('filePreviewVideo');
            const playing = video && !document.getElementById('filePreview')?.hidden && video.currentSrc
                && (() => { try { return new URL(video.currentSrc).searchParams.get('path') === item.path; } catch (e) { return false; } })();
            if (!playing) { toast('Play it first (▶ Play across the cut), pause where the programme starts, then press this', 'err'); return; }
            ldSet(video.currentTime + (+video.dataset.offset || 0));
            toast(`Cut set to ${ldCut().toFixed(2)}s`, 'ok');
        });

        const refreshLeader = async () => {
            const r = await api(`/api/leaders/for-file?source=${encodeURIComponent(src)}`
                                + `&path=${encodeURIComponent(item.path)}`);
            if (!r || r.error) { ldStatus.textContent = (r && r.error) || ''; return; }
            const d = r.detail || {};
            Object.assign(ld, { enabled: !!r.enabled, confirmed: !!r.confirmed, rejected: !!r.rejected,
                                end: +r.end || 0, suggested: +d.end || +r.end || 0 });
            const off = ld.enabled ? '' : ' <em>Leader trimming is switched off station-wide '
                + '(Library › Processing), so nothing is actually trimmed yet.</em>';
            if (ld.confirmed) {
                ldStatus.innerHTML = `<span class="ed-chip is-green">Trimmed</span> Playout starts this file `
                    + `<strong>${ld.end.toFixed(2)}s</strong> in, every time it airs.${off}`;
            } else if (ld.rejected) {
                ldStatus.innerHTML = '<span class="ed-chip is-grey">Not a leader</span> This file airs whole.'
                    + (ld.suggested ? ' Changed your mind? Check the frames and Trim it.' : '');
            } else if (ld.end > 0) {
                ldStatus.innerHTML = `<span class="ed-chip is-amber">Found — check it</span> `
                    + `${(+(d.leader_seconds || 0)).toFixed(1)}s of picture, then black. `
                    + `Suggested cut <strong>${ld.suggested.toFixed(2)}s</strong>`
                    + (d.confidence ? ` (${esc(String(d.confidence))} confidence)` : '')
                    + '. Look at the two frames before trimming.' + off;
            } else if (r.scan_done) {
                ldStatus.innerHTML = '<span class="ed-chip is-grey">None found</span> Nothing on the front of this file. '
                    + 'If there is one, set the cut by hand below.';
            } else {
                ldStatus.innerHTML = '<span class="ed-chip is-grey">Not looked yet</span> '
                    + (ld.enabled ? 'The background pass will get to it, or press Look again.'
                                  : 'Press Look again to check this file now.') + off;
            }
            ldSet(ld.confirmed ? ld.end : (ld.end || ld.suggested || 0));
        };
        refreshLeader();

        ldDetect.addEventListener('click', async () => {
            ldDetect.disabled = true;
            ldDetect.textContent = 'Looking…';
            ldStatus.textContent = 'Decoding the first couple of minutes…';
            const r = await api('/api/leaders/detect', 'POST', { source: src, path: item.path });
            ldDetect.disabled = false;
            ldDetect.textContent = '🔍 Look again';
            if (r.error) { ldStatus.textContent = r.error; toast(r.error, 'err'); return; }
            if (!r.found) toast('No leader on the front of this one', 'info');
            refreshLeader();
        });

        ldConfirm.addEventListener('click', async () => {
            const cut = ldCut();
            if (!(cut > 0)) { toast('Give the cut point in seconds', 'err'); return; }
            // First press arms it and says exactly what the second press does.
            if (!ldConfirm._armed) {
                ldConfirm._armed = true;
                ldConfirm.classList.add('is-armed');
                ldConfirm.textContent = `Press again to start it ${cut.toFixed(2)}s in`;
                ldConfirm._disarm = setTimeout(ldPaint, 4000);
                return;
            }
            ldDisarm();
            ldConfirm.disabled = true;
            const r = await leaderDecide(src, item.path, true, cut);
            if (r.error) { ldStatus.textContent = r.error; toast(r.error, 'err'); ldPaint(); return; }
            toast(`Trimming ${cut.toFixed(2)}s from its next showing`, 'ok');
            refreshLeader();
            loadLeaders();
        });

        ldReject.addEventListener('click', async () => {
            ldReject.disabled = true;
            const r = await leaderDecide(src, item.path, false);
            ldReject.disabled = false;
            if (r.error) { toast(r.error, 'err'); return; }
            toast('Left whole', 'ok');
            refreshLeader();
            loadLeaders();
        });

        // --- several episodes in one file -------------------------------
        // Mark, detect, review, confirm. The review table is the point: a
        // proposed join is a guess until someone has looked at it, and the
        // origin column says which ones the detector actually found.
        const epMinutes = node.querySelector('[data-role="epMinutes"]');
        const epStatus = node.querySelector('[data-role="epStatus"]');
        const epTable = node.querySelector('[data-role="epTable"]');
        const hhmmss = (s) => {
            s = Math.max(0, Math.round(+s || 0));
            return `${Math.floor(s / 3600)}:${String(Math.floor(s % 3600 / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`;
        };
        const secs = (t) => {
            const p = String(t).split(':').map(Number);
            if (p.some(isNaN)) return null;
            return p.length === 3 ? p[0] * 3600 + p[1] * 60 + p[2] : p.length === 2 ? p[0] * 60 + p[1] : p[0];
        };
        let epList = [];

        function renderEpTable(state) {
            if (!epList.length) { epTable.innerHTML = ''; return; }
            const guesses = epList.filter(e => e.origin === 'even split').length;
            epTable.innerHTML = `
                <table class="lib-table" style="font-size:.8rem;margin-top:8px">
                  <thead><tr><th style="width:34px">#</th><th>Title</th>
                    <th style="width:96px">Start</th><th style="width:96px">End</th>
                    <th style="width:120px">Where it came from</th></tr></thead>
                  <tbody>${epList.map((e, i) => `
                    <tr${e.origin === 'even split' ? ' class="pr-token-row-never"' : ''}>
                      <td>${i + 1}</td>
                      <td><input data-ep-title="${i}" value="${esc(e.title || '')}" style="width:100%"></td>
                      <td><input data-ep-start="${i}" value="${hhmmss(e.start)}" style="width:88px"></td>
                      <td><input data-ep-end="${i}" value="${hhmmss(e.end)}" style="width:88px"></td>
                      <td class="pr-token-kinds">${esc(e.origin || '')}</td>
                    </tr>`).join('')}</tbody>
                </table>
                ${guesses ? `<div class="pr-token-warn" style="margin-top:6px">⚠ ${guesses} of these
                    joins is an even-split <strong>guess</strong>, not a join the detector found. Check those
                    first.</div>` : ''}
                <div class="stack-row" style="margin-top:6px">
                  <button type="button" class="btn btn-primary btn-sm" data-role="epConfirm">✓ Confirm — start scheduling these</button>
                </div>`;
            epTable.querySelectorAll('[data-ep-title]').forEach(inp => inp.addEventListener('input',
                () => { epList[+inp.dataset.epTitle].title = inp.value; }));
            epTable.querySelectorAll('[data-ep-start],[data-ep-end]').forEach(inp =>
                inp.addEventListener('change', () => {
                    const i = +(inp.dataset.epStart ?? inp.dataset.epEnd);
                    const v = secs(inp.value);
                    if (v === null) { toast('Times look like 1:23:45', 'err'); return; }
                    if (inp.dataset.epStart !== undefined) epList[i].start = v; else epList[i].end = v;
                    epList[i].origin = 'edited by hand';
                    renderEpTable(state);
                }));
            const cbtn = epTable.querySelector('[data-role="epConfirm"]');
            if (cbtn) cbtn.addEventListener('click', async () => {
                const r = await api('/api/episodes/confirm', 'POST',
                    { source: src, path: item.path, episodes: epList });
                if (r.error) {
                    // The server validates too — it is the last gate before
                    // these become schedulable, so its complaints are shown
                    // in full rather than summarised away.
                    epStatus.innerHTML = `<span style="color:var(--red)">${esc(r.error)}</span>`
                        + ((r.problems || []).length ? `<ul style="margin:4px 0 0 18px">`
                            + r.problems.map(p => `<li>${esc(p)}</li>`).join('') + '</ul>' : '');
                    return;
                }
                epStatus.textContent = `Confirmed — this file now schedules as ${epList.length} separate programmes.`;
                toast(`${epList.length} episodes confirmed`, 'ok');
                refreshEpisodeBadge();
            });
        }

        function showEpisodeState(m2) {
            const block = (m2 || {}).multi_episode || null;
            epList = ((m2 || {}).episodes || []).map(e => ({ ...e }));
            if (block && block.expected_minutes) epMinutes.value = block.expected_minutes;
            const state = block && block.state;
            epStatus.textContent =
                state === 'needs_scan' ? 'Marked as multi-episode — the joins have not been found yet.'
                : state === 'proposed' ? 'Joins proposed. Review them, tweak anything wrong, then confirm.'
                : state === 'confirmed' ? `Confirmed — scheduling as ${epList.length} separate programmes.`
                : '';
            renderEpTable(state);
        }
        showEpisodeState(m);

        node.querySelector('[data-role="epMark"]').addEventListener('click', async () => {
            const mins = +epMinutes.value;
            if (!mins) { toast('Roughly how many minutes is an episode?', 'err'); return; }
            const r = await api('/api/episodes/mark', 'POST',
                { source: src, path: item.path, expected_minutes: mins });
            if (r.error) { toast(r.error, 'err'); return; }
            epStatus.textContent = 'Marked. Now press “Find the joins”.';
            refreshEpisodeBadge();
        });
        node.querySelector('[data-role="epDetect"]').addEventListener('click', async (e) => {
            const btn = e.target;
            btn.disabled = true;
            epStatus.textContent = 'Scanning… this decodes the whole file, so it takes a while. '
                                 + 'It runs in the background — you can leave this page.';
            const r = await api('/api/episodes/detect', 'POST', { source: src, path: item.path });
            btn.disabled = false;
            if (r.error) { epStatus.textContent = r.error; toast(r.error, 'err'); return; }
            toast('Scanning for episode joins — the Library badge will show when it is ready', 'ok');
            refreshEpisodeBadge();
        });
        node.querySelector('[data-role="epClear"]').addEventListener('click', async () => {
            const r = await api('/api/episodes/clear', 'POST', { source: src, path: item.path });
            if (r.error) { toast(r.error, 'err'); return; }
            epList = []; epStatus.textContent = 'Back to a single programme.';
            renderEpTable(null); refreshEpisodeBadge();
        });

        const detectBtn = node.querySelector('[data-role="detectBreaks"]');
        const detectStatus = node.querySelector('[data-role="detectStatus"]');
        detectBtn.addEventListener('click', async () => {
            detectBtn.disabled = true;
            detectStatus.textContent = 'Scanning… this can take several minutes for a full-length programme.';
            const started = await api(`/api/metadata/${src}/detect-breaks`, 'POST', { path: item.path });
            if (started.error) { toast(started.error, 'err'); detectBtn.disabled = false; detectStatus.textContent = ''; return; }
            const poll = async () => {
                const st = await api(`/api/metadata/${src}/detect-breaks?path=${encodeURIComponent(item.path)}`);
                if (st.status === 'running' || st.status === 'started') { setTimeout(poll, 4000); return; }
                detectBtn.disabled = false;
                if (st.status === 'error') { detectStatus.textContent = ''; toast(st.error || 'Detection failed', 'err'); return; }
                if (st.status === 'done') {
                    const high = (st.result || []).filter(c => c.confidence >= 0.8).map(c => c.time);
                    f('break_points').value = high.join(', ');
                    detectStatus.textContent = `Found ${st.result.length} candidate(s), ${high.length} high-confidence.`;
                    toast('Break detection complete', 'ok');
                }
            };
            setTimeout(poll, 4000);
        });

        node.querySelectorAll('[data-role="openSplit"], [data-role="openSplit2"]').forEach(b =>
            b.addEventListener('click', () => {
                if (node._edDirty && node._edDirty() &&
                    !confirm('You have unsaved changes here. Open Split / Trim and lose them?')) return;
                close('done');
                splitModal(item, { backToEdit: true });
            }));

        // Move to another source
        const moveSel = node.querySelector('[data-role="moveSource"]');
        if (moveSel) {
            moveSel.innerHTML = sources.filter(s => s.name !== src)
                .map(s => `<option value="${s.name}">${s.name}</option>`).join('')
                || '<option value="">(no other source)</option>';
            node.querySelector('[data-role="moveBtn"]').addEventListener('click', async () => {
                const tgt = moveSel.value;
                if (!tgt) return;
                if (!confirm(`Move this file to “${tgt}”?\n\n${item.filename}`)) return;
                const r = await api('/api/media/move', 'POST', { source: src, path: item.path, target_source: tgt });
                if (r && !r.error) { toast(`Moved to ${tgt}`, 'ok'); close('done'); loadLibrarySource(currentLibrarySource); }
                else toast((r && r.error) || 'Move failed', 'err');
            });
        }

        // Disable/Delete — the same per-file actions the Library table's row
        // buttons offer, available here too since this modal is also reached
        // from a Rundown item's link (an advert or programme playing today).
        const toggleBtn = node.querySelector('[data-role="toggleDisabled"]');
        const setToggleLabel = () => {
            toggleBtn.textContent = (item.metadata && item.metadata.disabled) ? 'Enable' : 'Disable';
        };
        setToggleLabel();
        toggleBtn.addEventListener('click', async () => {
            const now = !(item.metadata && item.metadata.disabled);
            const r = await api(`/api/metadata/${encodeURIComponent(src)}`, 'POST', { path: item.path, disabled: now });
            if (r && !r.error) {
                item.metadata = r;
                toast(now ? 'Disabled — won’t be scheduled' : 'Enabled', 'ok');
                setToggleLabel();
                renderLibraryTable();
            } else toast((r && r.error) || 'Failed', 'err');
        });
        node.querySelector('[data-role="deleteBtn"]').addEventListener('click', async () => {
            if (!confirm(`Delete this file permanently from disk?\n\n${item.filename}\n\nThis cannot be undone.`)) return;
            const r = await api('/api/media/delete', 'POST', { source: src, path: item.path });
            if (r && !r.error) {
                toast('Deleted', 'ok');
                close('done');
                loadLibrarySource(src);
                if (document.querySelector('.panel[data-panel="rundown"]')?.classList.contains('active')) loadRundown(rundownDay);
            } else toast((r && r.error) || 'Delete failed', 'err');
        });

        node.querySelector('[data-role="form"]').addEventListener('submit', async (e) => {
            e.preventDefault();
            const splitList = (v) => v.split(',').map(s => s.trim()).filter(Boolean);
            const updates = {
                path: item.path,
                title: f('title').value.trim(),
                type: f('type').value,
                series: f('series').value.trim() || null,
                season: f('season').value ? +f('season').value : null,
                episode: f('episode').value ? +f('episode').value : null,
                rating: f('rating').value || null,
                watershed: f('watershed').value.trim() || 'any_time',
                subtitles: f('subtitles').value || null,
                subtitle_delay: f('subtitle_delay').value !== '' ? +f('subtitle_delay').value : null,
                tags: splitList(f('tags').value),
                sequence: {
                    followed_by_tag: f('followed_by_tag').value.trim() || undefined,
                    preceded_by_tag: f('preceded_by_tag').value.trim() || undefined,
                },
                branding: {
                    preferred_ident_tag: f('preferred_ident_tag').value.trim() || undefined,
                    preferred_bumper_tag: f('preferred_bumper_tag').value.trim() || undefined,
                },
                voiceover_cue_seconds: f('voiceover_cue_seconds').value !== '' ? +f('voiceover_cue_seconds').value : null,
                ...(f('ident_vo') ? { ident_vo: f('ident_vo').value || null } : {}),
                break_points: splitList(f('break_points').value).map(Number).filter(n => !isNaN(n)),
                notes: f('notes').value,
                plot: f('plot').value.trim() || null,
                audio_track: f('audio_track').value ? +f('audio_track').value : null,
                no_filler: f('no_filler').checked || null,
            };
            const r = await api(`/api/metadata/${src}`, 'POST', updates);
            if (r.error) { toast(r.error, 'err'); return; }
            item.metadata = r;
            toast('Metadata saved', 'ok');
            renderLibraryTable();
            close('done');
        });
    });
}

document.getElementById('librarySourceTabs')?.addEventListener('click', (e) => {
    const src = e.target.closest('[data-lib-src]');
    if (src) loadLibrarySource(src.dataset.libSrc);
});
document.getElementById('libraryBody')?.addEventListener('click', async (e) => {
    const play = e.target.closest('[data-lib-play]');
    if (play) {
        const it = libraryFiltered[+play.dataset.libPlay];
        // Tag-browse mode mixes sources in one list, so take the item's own
        // source when it carries one rather than the selected tab.
        const src = it.source || currentLibrarySource;
        previewFile(`/api/media/stream?source=${encodeURIComponent(src)}&path=${encodeURIComponent(it.path)}`,
                    (it.metadata && it.metadata.title) || it.filename);
        return;
    }
    const edit = e.target.closest('[data-lib-edit]');
    if (edit) { metadataModal(libraryFiltered[+edit.dataset.libEdit]); return; }
    const spl = e.target.closest('[data-lib-split]');
    if (spl) { splitModal(libraryFiltered[+spl.dataset.libSplit]); return; }
    const mv = e.target.closest('[data-lib-move]');
    if (mv) {
        selectedLibraryPaths.clear();
        selectedLibraryPaths.add(libraryFiltered[+mv.dataset.libMove].path);
        renderLibraryTable();
        const bar = document.getElementById('libBulkBar');
        bar?.scrollIntoView({ behavior: 'smooth', block: 'center' });
        document.getElementById('libBulkMoveTarget')?.focus();
        return;
    }
    const tog = e.target.closest('[data-lib-toggle]');
    if (tog) {
        const it = libraryFiltered[+tog.dataset.libToggle];
        const src = it.source || currentLibrarySource;
        const now = !(it.metadata && it.metadata.disabled);
        const r = await api(`/api/metadata/${encodeURIComponent(src)}`, 'POST', { path: it.path, disabled: now });
        if (r && !r.error) { toast(now ? 'Disabled — won’t be scheduled' : 'Enabled', 'ok'); loadLibrarySource(currentLibrarySource); }
        else toast((r && r.error) || 'Failed', 'err');
        return;
    }
    const del = e.target.closest('[data-lib-del]');
    if (del) {
        const it = libraryFiltered[+del.dataset.libDel];
        const src = it.source || currentLibrarySource;
        if (!confirm(`Delete this file permanently from disk?\n\n${it.filename}\n\nThis cannot be undone.`)) return;
        const r = await api('/api/media/delete', 'POST', { source: src, path: it.path });
        if (r && !r.error) { toast('Deleted', 'ok'); loadLibrarySource(currentLibrarySource); }
        else toast((r && r.error) || 'Delete failed', 'err');
    }
});
document.getElementById('libraryBody')?.addEventListener('change', (e) => {
    const chk = e.target.closest('[data-lib-check]');
    if (!chk) return;
    const it = libraryFiltered[+chk.dataset.libCheck];
    if (!it) return;
    if (chk.checked) selectedLibraryPaths.add(it.path);
    else selectedLibraryPaths.delete(it.path);
    updateLibBulkBar();
});
/* Library search: filter the open source instantly, then widen to every
   source. The instant pass is what makes typing feel responsive and is right
   far more often than not — but a library split across ten sources means the
   thing you are looking for is regularly not in the tab you happen to have
   open, and "no files match" was a lie in that case.
   So: filter locally on every keystroke, and after a pause (long enough that
   this is one request per search, not one per letter) ask the server across
   all sources. Clearing the box goes back to the open source. */
let _librarySearchTimer = null;
let _librarySourceLoadToken = 0;
let _librarySearchSeq = 0;
let librarySearchMode = null;   // active cross-source term, or null

document.getElementById('librarySearch')?.addEventListener('input', (e) => {
    const q = (e.target.value || '').trim();
    renderLibraryTable();                       // instant, within the open source
    clearTimeout(_librarySearchTimer);
    if (!q) {
        if (librarySearchMode) clearLibrarySearchMode();
        return;
    }
    if (q.length < 2) return;                   // one letter matches everything
    _librarySearchTimer = setTimeout(() => searchAllSources(q), 400);
});

async function searchAllSources(q) {
    const tbody = document.getElementById('libraryBody');
    const bar = document.getElementById('tagModeBar');
    const seq = ++_librarySearchSeq;
    const bar0 = document.getElementById('tagModeBar');
    bar0.style.display = '';
    bar0.innerHTML = `Searching all sources for “<strong>${esc(q)}</strong>”…`;
    const r = await api(`/api/library/search?q=${encodeURIComponent(q)}`);
    if (seq !== _librarySearchSeq) return;      // a newer search superseded this one
    if (!r || r.error) { bar0.innerHTML = 'Search failed — showing matches in this tab only.'; return; }
    // The box may have moved on while this was in flight; a stale result
    // replacing what the user is now typing about is worse than no result.
    if ((document.getElementById('librarySearch').value || '').trim() !== q) return;
    librarySearchMode = q;
    libraryTagMode = null;
    document.querySelectorAll('#librarySourceTabs button').forEach(b => b.classList.remove('active'));
    libraryItems = r.items || [];
    selectedLibraryPaths.clear();
    bar.style.display = '';
    bar.innerHTML = `Showing <strong>${r.shown}</strong>`
        + (r.truncated ? ` of <strong>${r.count}</strong>` : '')
        + ` match(es) for “<strong>${esc(q)}</strong>” across all sources.`
        + (r.truncated ? ' <span class="muted">Narrow the term to see the rest.</span>' : '')
        + ` <button class="btn btn-ghost btn-sm" id="librarySearchClear">← Back to ${esc(currentLibrarySource || 'sources')}</button>`;
    document.getElementById('librarySearchClear').addEventListener('click', () => {
        document.getElementById('librarySearch').value = '';
        clearLibrarySearchMode();
    });
    // Rendered WITHOUT re-filtering: the server already matched on the same
    // fields, and re-applying the box's text would drop items matched on a
    // tag or series that the row itself doesn't spell out.
    renderLibraryTable();
}

function clearLibrarySearchMode() {
    librarySearchMode = null;
    document.getElementById('tagModeBar').style.display = 'none';
    if (currentLibrarySource) loadLibrarySource(currentLibrarySource);
}

/* ---------- Tag browser: browse the whole library by tag ---------- */
let libraryTagMode = null;   // active tag, or null in normal per-source mode

async function loadTagBrowser() {
    const cloud = document.getElementById('tagCloud');
    cloud.innerHTML = '<span class="muted">Loading…</span>';
    const r = await api('/api/tags');
    if (!r || r.error) { cloud.innerHTML = `<span class="muted">${(r && r.error) || 'Failed to load tags'}</span>`; return; }
    document.getElementById('tagBrowserSummary').textContent = `${r.total_tagged}/${r.total_items} items tagged`;
    const chips = (r.tags || []).filter(t => t.canonical || t.count > 0).map(t => {
        const cls = 'tagchip' + (t.count ? '' : ' tagchip-empty') + (t.canonical ? '' : ' tagchip-custom');
        const tip = `${t.count} item(s)${t.sources && t.sources.length ? ' · ' + t.sources.join(', ') : ''}`;
        return `<button class="${cls}" data-tag-pick="${t.tag}" ${t.count ? '' : 'disabled'} title="${tip}">${t.tag}<span class="tagchip-n">${t.count}</span></button>`;
    }).join('');
    cloud.innerHTML = chips || '<span class="muted">No tags yet — run Library Enrichment, or tag items below.</span>';
}

async function selectTag(tag) {
    libraryTagMode = tag;
    selectedLibraryPaths.clear();
    document.querySelectorAll('#librarySourceTabs button').forEach(b => b.classList.remove('active'));
    const tbody = document.getElementById('libraryBody');
    tbody.innerHTML = '<tr><td colspan="9" class="empty">Loading…</td></tr>';
    const r = await api(`/api/library/by-tag?tag=${encodeURIComponent(tag)}`);
    if (r.error) { tbody.innerHTML = `<tr><td colspan="9" class="empty">${r.error}</td></tr>`; return; }
    libraryItems = r.items || [];
    const bar = document.getElementById('tagModeBar');
    bar.style.display = '';
    bar.innerHTML = `Showing <strong>${r.count}</strong> item(s) tagged “<strong>${r.tag}</strong>” across all sources. <button class="btn btn-ghost btn-sm" id="tagModeClear">← Back to sources</button>`;
    document.getElementById('tagModeClear').addEventListener('click', clearTagMode);
    renderLibraryTable();
}

function clearTagMode() {
    libraryTagMode = null;
    document.getElementById('tagModeBar').style.display = 'none';
    if (currentLibrarySource) loadLibrarySource(currentLibrarySource);
}

// Lazy-load the tag cloud the first time the panel is expanded (it scans every
// source, so don't pay for it until asked).
document.getElementById('tagBrowserPanel')?.addEventListener('toggle', (e) => {
    if (e.target.open) loadTagBrowser();
});

/* ---------- This source in the channel's line-up ----------
   Adding a folder to a channel used to mean leaving the library you were
   looking at, opening the channel dialog, and finding the same folder again in
   a tick-tree of up to four hundred. This puts the same decision where the
   content is. Additive server-side (/api/channels/<n>/lineup), so a click here
   cannot clobber a folder map another tab is editing. */
async function loadLineupPanel() {
    const box = document.getElementById('lineupFolders');
    const src = currentLibrarySource;
    if (!box || !src) return;
    const ch = editedChannel();
    const chan = channelList.find(c => c.number === ch);
    document.getElementById('lineupChannelName').textContent =
        chan ? `${chan.number} · ${chan.name}` : 'this channel';
    box.innerHTML = '<p class="empty">Loading…</p>';
    if (!Object.keys(channelFolders).length) await loadChannelFolders();
    // Straight from the registry each time rather than a cached copy: this is
    // the one panel whose whole job is to show what is actually saved.
    const r = await api('/api/channels');
    const live = (r && r.channels || []).find(c => c.number === ch);
    const picked = ((live || {}).folders || {})[src] || null;
    const whole = picked === null;
    const dirs = channelFolders[src] || [];
    const summary = document.getElementById('lineupSummary');
    if (summary) {
        summary.textContent = whole
            ? '— the whole source'
            : `— ${picked.length} folder(s) picked`;
    }
    const chip = (rel, label) => {
        const on = !whole && picked.includes(rel);
        return `<button type="button" class="btn ${on ? 'btn-primary' : 'btn-ghost'} btn-sm"
                        data-lineup-folder="${esc(rel)}" data-lineup-on="${on ? '1' : ''}" style="margin:2px"
                        title="${on ? 'In the line-up — click to take it out' : 'Click to add it to the line-up'}">${on ? '✓ ' : '+ '}${esc(label)}</button>`;
    };
    box.innerHTML =
        `<p class="hint">${whole
            ? `<strong>${esc(src)}</strong> is used whole on this channel — every folder in it can be scheduled.`
            : `<strong>${esc(src)}</strong> is narrowed to the folders marked ✓. Nothing else in it is scheduled on this channel.`}</p>`
        + chip('', 'Files loose in the source root')
        + (dirs.length ? dirs.map(d => chip(d, d)).join('')
                       : '<p class="empty">No folders with media in this source</p>');
    box.querySelectorAll('[data-lineup-folder]').forEach(b => {
        b.addEventListener('click', () => toggleLineupFolder(
            src, b.dataset.lineupFolder, whole, !!b.dataset.lineupOn));
    });
}

async function toggleLineupFolder(source, folder, wholeNow, isOn) {
    const ch = editedChannel();
    // Picking the FIRST folder narrows a source that is currently used whole —
    // a big consequence for one click, so it is the one case that asks. See
    // channels.set_lineup_folder.
    if (wholeNow && !confirm(
        `"${source}" is currently used WHOLE on this channel.\n\n`
        + `Adding "${folder || 'the source root'}" will narrow it to just the folders you pick — `
        + `everything else in "${source}" will stop being scheduled on this channel.\n\nGo ahead?`)) return;
    const r = await api(`/api/channels/${ch}/lineup`, 'POST',
                        { source, folder, add: !isOn });
    if (!r || r.error) { toast((r && r.error) || 'Could not change the line-up', 'err'); return; }
    toast(r.whole ? `${source} is used whole again` : `Line-up updated — ${(r.folders[source] || []).length} folder(s)`, 'ok');
    loadLineupPanel();
}

document.getElementById('lineupPanel')?.addEventListener('toggle', (e) => {
    if (e.target.open) loadLineupPanel();
});

/* ---------- Multi-episode review queue ----------
   The Library badge counts these; this is where you actually look at them.
   Every action here goes through the endpoints that already existed
   (/api/episodes/detect, /confirm, /clear) — the queue had a backend and a
   badge and nothing in between. */
function _epHHMMSS(seconds) {
    const s = Math.max(0, Math.round(seconds || 0));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
    return `${h}:${String(m).padStart(2, '0')}:${String(r).padStart(2, '0')}`;
}

// "1:23:45" / "23:45" / "845" -> seconds. NaN when it isn't a time at all, so
// a typo is caught here and reported rather than being sent to the server as a
// silent 0 — which would validate fine and confirm the wrong boundary.
function _epParseHMS(text) {
    const t = String(text ?? '').trim();
    if (!t) return NaN;
    if (!/^\d+(:\d{1,2}){0,2}(\.\d+)?$/.test(t)) return NaN;
    const parts = t.split(':').map(Number);
    return parts.reduce((acc, n) => acc * 60 + n, 0);
}

function renderEpisodeReview(rows, scanning) {
    const box = document.getElementById('episodeReviewList');
    const summary = document.getElementById('episodeReviewSummary');
    if (!box) return;
    if (!rows || !rows.length) {
        box.innerHTML = '<p class="empty">Nothing waiting — no files are marked as multi-episode.</p>';
        if (summary) summary.textContent = '';
        return;
    }
    const proposed = rows.filter(r => r.state === 'proposed').length;
    const needs = rows.filter(r => r.state === 'needs_scan').length;
    if (summary) summary.textContent = `${proposed} to review, ${needs} to scan`;

    box.innerHTML = rows.map((r, i) => {
        const busy = scanning && scanning === r.path;
        // A proposal that is mostly "even split" was not detected, it was
        // divided up — say so loudly, because accepting it unread is how a
        // programme ends up cut mid-scene.
        const allGuessed = r.episodes > 0 && r.guessed_joins >= r.episodes - 1;
        const warn = r.state === 'proposed' && allGuessed
            ? `<div class="hint" style="color:var(--amber)"><strong>No joins were actually detected.</strong>
               All ${r.guessed_joins} boundaries are even splits of the runtime — check them before accepting.</div>`
            : '';
        const windows = (r.windows || []).map((w, wi) => {
            const guess = (w.origin || '') === 'even split';
            return `<tr data-ep-row="${i}" data-ep-win="${wi}">
                <td class="mono">${w.index}</td>
                <td>${esc(w.title || '')}</td>
                <td><input class="ep-start mono" size="8" value="${_epHHMMSS(w.start)}"
                           title="Start of this episode (h:mm:ss)"></td>
                <td><input class="ep-end mono" size="8" value="${_epHHMMSS(w.end)}"
                           title="End of this episode (h:mm:ss)"></td>
                <td class="mono ep-len">${_epHHMMSS((w.end || 0) - (w.start || 0))}</td>
                <td>${guess ? '<span class="badge" title="A guess: the runtime was divided up, no join was found here">even split</span>'
                            : esc(w.origin || 'detected')}</td>
                <td style="white-space:nowrap">
                    <button class="btn btn-ghost btn-sm" data-ep-play="start" title="Play from this episode's start">▶ start</button>
                    <button class="btn btn-ghost btn-sm" data-ep-play="end" title="Play the last 20s, to check where it ends">▶ end</button>
                </td>
            </tr>`;
        }).join('');
        const table = windows ? `<table class="lib-table" style="font-size:.78rem;margin-top:6px">
            <thead><tr><th>#</th><th>Episode</th><th>Start</th><th>End</th><th>Length</th><th>Boundary</th><th></th></tr></thead>
            <tbody>${windows}</tbody></table>
            <p class="hint" style="margin:4px 0 0">Edit a start or end to nudge a boundary, then Accept. <strong>▶ start</strong> plays from that point; <strong>▶ end</strong> jumps to the last 20 seconds so you can hear whether the episode really finishes there. Playback stops at the boundary rather than running into the next episode.</p>` : '';
        const stateBadge = r.state === 'proposed'
            ? `<span class="badge">${r.episodes} episodes proposed</span>`
            : '<span class="badge">not yet scanned</span>';
        const actions = r.state === 'proposed'
            ? `<button class="btn btn-primary btn-sm" data-ep-confirm="${i}">✓ Accept these ${r.episodes}</button>
               <button class="btn btn-ghost btn-sm" data-ep-rescan="${i}"${busy ? ' disabled' : ''}>Re-scan</button>`
            : `<button class="btn btn-primary btn-sm" data-ep-rescan="${i}"${busy ? ' disabled' : ''}>${busy ? 'Scanning…' : 'Scan now'}</button>`;
        return `<div class="card" style="margin:8px 0;padding:10px">
            <div class="stack-row" style="gap:8px;align-items:baseline;flex-wrap:wrap">
                <strong style="flex:1;min-width:200px">${esc(r.title || '')}</strong>
                ${stateBadge}
                <span class="muted" style="font-size:.75rem">${esc(r.source || '')} · ~${r.expected_minutes || '?'} min/episode</span>
            </div>
            <div class="lib-filename-small">${esc(r.path || '')}</div>
            ${warn}
            ${table}
            <div class="stack-row" style="gap:6px;margin-top:8px">
                ${actions}
                <span class="grow" style="flex:1"></span>
                <button class="btn btn-danger btn-sm" data-ep-clear="${i}">Discard — it's a single programme</button>
            </div>
        </div>`;
    }).join('');
    box._rows = rows;
}

async function loadEpisodeReview() {
    const box = document.getElementById('episodeReviewList');
    if (!box) return;
    // ?windows=1: the badge poll deliberately doesn't ask for these.
    const r = await api('/api/episodes/pending?windows=1');
    if (!r || r.error) { box.innerHTML = `<p class="empty">${esc((r && r.error) || 'Could not load the queue')}</p>`; return; }
    renderEpisodeReview(r.pending || [], r.scanning);
}

document.getElementById('episodeReviewPanel')?.addEventListener('toggle', (e) => {
    if (e.target.open) loadEpisodeReview();
});

// The badge is what tells you there is something to review, so it is also what
// takes you to it. Clicking it must not also fall through to the tab button it
// sits inside twice — the tab handler switches to Library, this opens the queue.
document.getElementById('episodeBadge')?.addEventListener('click', (e) => {
    e.stopPropagation();
    const tab = document.querySelector('.tab[data-tab="library"]');
    if (tab) tab.click();
    const panel = document.getElementById('episodeReviewPanel');
    if (panel) {
        panel.open = true;
        loadEpisodeReview();
        panel.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
    }
});

// Live length as a boundary is typed, so a nonsense window is obvious before
// the server is asked about it.
document.getElementById('episodeReviewList')?.addEventListener('input', (e) => {
    const tr = e.target.closest('tr[data-ep-win]');
    if (!tr || !e.target.matches('.ep-start, .ep-end')) return;
    const s = _epParseHMS(tr.querySelector('.ep-start').value);
    const en = _epParseHMS(tr.querySelector('.ep-end').value);
    const cell = tr.querySelector('.ep-len');
    const bad = !isFinite(s) || !isFinite(en) || en <= s;
    cell.textContent = bad ? '—' : _epHHMMSS(en - s);
    cell.style.color = bad ? 'var(--amber)' : '';
});

// Audition a boundary: play from an episode's start, or the last 20s before
// its end (where a wrong boundary actually shows itself).
document.getElementById('episodeReviewList')?.addEventListener('click', (e) => {
    const play = e.target.closest('[data-ep-play]');
    if (!play) return;
    const tr = play.closest('tr[data-ep-win]');
    const box = document.getElementById('episodeReviewList');
    const row = ((box && box._rows) || [])[+tr.dataset.epRow];
    if (!row) return;
    const s = _epParseHMS(tr.querySelector('.ep-start').value);
    const en = _epParseHMS(tr.querySelector('.ep-end').value);
    if (!isFinite(s) || !isFinite(en)) { toast('That start/end isn\'t a valid time', 'err'); return; }
    const atEnd = play.dataset.epPlay === 'end';
    const url = `/api/media/stream?source=${encodeURIComponent(row.source)}&path=${encodeURIComponent(row.path)}`;
    previewFile(url, `${row.title} — episode ${tr.querySelector('td').textContent.trim()}`,
                atEnd ? { start: Math.max(s, en - 20), end: en } : { start: s, end: en });
});

document.getElementById('episodeReviewList')?.addEventListener('click', async (e) => {
    const box = document.getElementById('episodeReviewList');
    const rows = (box && box._rows) || [];
    const btn = e.target.closest('[data-ep-confirm],[data-ep-rescan],[data-ep-clear]');
    if (!btn) return;
    const d = btn.dataset;
    const row = rows[+(d.epConfirm ?? d.epRescan ?? d.epClear)];
    if (!row) return;
    const body = { source: row.source, path: row.path };

    if (d.epClear !== undefined) {
        if (!confirm(`Treat "${row.title}" as one ordinary programme again? The proposed episodes are discarded.`)) return;
        btn.disabled = true;
        const r = await api('/api/episodes/clear', 'POST', body);
        if (r && r.error) { toast(r.error, 'err'); btn.disabled = false; return; }
        toast('Back to a single programme', 'ok');
    } else if (d.epConfirm !== undefined) {
        // Send the boundaries AS EDITED, not the stored proposal — otherwise
        // typing a correction and pressing Accept would silently confirm the
        // wrong one, which is the worst outcome this panel could have.
        const card = btn.closest('.card');
        const trs = Array.from(card.querySelectorAll('tr[data-ep-win]'));
        const episodes = [];
        for (const tr of trs) {
            const start = _epParseHMS(tr.querySelector('.ep-start').value);
            const end = _epParseHMS(tr.querySelector('.ep-end').value);
            if (!isFinite(start) || !isFinite(end)) {
                toast(`Episode ${tr.querySelector('td').textContent.trim()}: start/end isn't a valid time`, 'err');
                return;
            }
            const w = (row.windows || [])[+tr.dataset.epWin] || {};
            episodes.push({ ...w, start, end });
        }
        btn.disabled = true;
        const r = await api('/api/episodes/confirm', 'POST', { ...body, episodes });
        if (r && r.error) {
            // validate() returns problems in words meant to be read — show them
            // all, not a truncated toast.
            const msg = (r.problems && r.problems.join(' · ')) || r.error;
            toast(msg, 'err');
            btn.disabled = false;
            return;
        }
        toast(`Accepted — ${episodes.length} episodes can now be scheduled separately`, 'ok');
    } else {
        btn.disabled = true;
        const r = await api('/api/episodes/detect', 'POST', body);
        if (r && r.error) { toast(r.error, 'err'); btn.disabled = false; return; }
        toast('Scanning — this decodes the whole file, give it a minute', 'ok');
        // The scan runs on a background thread; poll until it clears.
        const poll = setInterval(async () => {
            const p = await api('/api/episodes/pending?windows=1');
            if (!p || p.error) return;
            renderEpisodeReview(p.pending || [], p.scanning);
            refreshEpisodeBadge();
            if (!p.scanning) clearInterval(poll);
        }, 4000);
        return;
    }
    loadEpisodeReview();
    refreshEpisodeBadge();
});
// A tag chip anywhere — the cloud or an item row — browses that tag.
document.addEventListener('click', (e) => {
    const chip = e.target.closest('[data-tag-pick]');
    if (!chip || chip.disabled) return;
    const panel = document.getElementById('tagBrowserPanel');
    if (panel) panel.open = true;
    selectTag(chip.dataset.tagPick);
});

/* ============================================================
   Rules & Junctions — dayparts, rules, junction templates
   ============================================================ */
let dayparts = [];
let rulesList = [];
let rulesTabLoaded = false;
const DAYS7 = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'];

async function loadRulesTab() {
    const [dp, rl, sn] = await Promise.all([api('/api/dayparts'), api('/api/rules'), api('/api/seasons')]);
    dayparts = dp.dayparts || [];
    rulesList = rl.rules || [];
    seasonsList = sn.seasons || [];
    rulesTabLoaded = true;
    renderDayparts(); renderRules(); renderSeasons();
    loadSpecialDays();
    loadPresets();
    loadTheme();
}

// ---- Picture look -------------------------------------------------------
// The preview runs the player's own shader on a still, in the browser. Nothing
// reaches the channel until "Use on this channel".
const LOOK_SLIDERS = { scanlines: 'Line strength', soft: 'Softness', curve: 'Curved glass', glow: 'Glow',
                       noise: 'Snow', vignette: 'Dark corners', flicker: 'Flicker',
                       hue: 'Wandering tint', bleed: 'Colour smear', dots: 'Crawling dots', setup: 'Raised black' };
const LOOK_US = ['hue', 'bleed', 'dots'];      // the American system's own; nothing to act on without colour
let _look = null;
const lookEl = (id) => document.getElementById(id);

function lookStill() {
    // A test picture of our own: colour, faces of brightness, fine detail and dark.
    const c = document.createElement('canvas'); c.width = 800; c.height = 600;
    const g = c.getContext('2d');
    const sky = g.createLinearGradient(0, 0, 0, 380);
    sky.addColorStop(0, '#2f6fc0'); sky.addColorStop(1, '#cfe3f3');
    g.fillStyle = sky; g.fillRect(0, 0, 800, 380);
    g.fillStyle = '#f7e8a0'; g.beginPath(); g.arc(630, 110, 46, 0, 7); g.fill();
    g.fillStyle = '#3c7d45'; g.beginPath(); g.moveTo(0, 380); g.quadraticCurveTo(220, 250, 460, 380); g.fill();
    g.fillStyle = '#5d9a4f'; g.beginPath(); g.moveTo(300, 380); g.quadraticCurveTo(590, 270, 800, 380); g.fill();
    g.fillStyle = '#d9c48c'; g.fillRect(0, 380, 800, 220);
    g.fillStyle = '#a33a2c'; g.fillRect(470, 300, 210, 160);
    g.fillStyle = '#5c2018'; g.beginPath(); g.moveTo(450, 300); g.lineTo(575, 220); g.lineTo(700, 300); g.fill();
    g.fillStyle = '#ffe9a8'; g.fillRect(500, 335, 45, 45); g.fillRect(605, 335, 45, 45); g.fillStyle = '#3a2417'; g.fillRect(555, 380, 40, 80);
    g.fillStyle = '#22304a'; g.fillRect(200, 400, 170, 200);
    g.fillStyle = '#e3b089'; g.beginPath(); g.ellipse(285, 315, 62, 80, 0, 0, 7); g.fill();
    g.fillStyle = '#4a2c18'; g.beginPath(); g.ellipse(285, 262, 68, 42, 0, 3.1, 6.35); g.fill();
    g.fillStyle = '#fff'; g.fillRect(253, 300, 20, 9); g.fillRect(297, 300, 20, 9);
    g.fillStyle = '#1c1c1c'; g.fillRect(260, 300, 8, 9); g.fillRect(304, 300, 8, 9);
    g.strokeStyle = '#9c4a3a'; g.lineWidth = 5; g.beginPath(); g.arc(285, 340, 24, .4, 2.7); g.stroke();
    g.fillStyle = '#fff'; g.fillRect(265, 400, 40, 70); g.fillStyle = '#c02a2a'; g.fillRect(279, 400, 13, 90);
    g.fillStyle = '#111'; g.fillRect(0, 548, 800, 52);
    g.fillStyle = '#fff'; g.font = '600 30px sans-serif'; g.fillText('Coming up next', 24, 585);
    return c;
}

async function lookDraw() {
    const want = _look.settings, r = await api('/api/picture-look/shader', 'POST', want);
    if (want !== _look.settings) return;            // moved on while asking
    lookEl('lookSay').textContent = r.error || drawPictureLook(lookEl('lookCanvas'), _look.still, r.shader, r.mono);
}

function lookShow() {
    const s = _look.settings;
    lookEl('lookPick').value = s.look;
    lookEl('lookAbout').textContent = (_look.looks.find(x => x.id === s.look || x.look === s.look) || { about: 'Your own mix.' }).about;
    lookEl('lookColour').value = s.colour; lookEl('lookLines').value = s.lines;
    _look.sliders.forEach(k => { lookEl('look_' + k).value = s[k]; lookEl('lookv_' + k).textContent = s[k] ? s[k] + '%' : 'off'; });
    LOOK_US.forEach(k => { lookEl('look_' + k).disabled = s.colour !== 'colour' || s.lines === '30'; });
    lookDraw();
}

async function loadPictureLook() {
    if (!lookEl('lookPick')) return;
    const r = await api('/api/picture-look');
    if (r.error) { lookEl('lookSay').textContent = r.error; return; }
    _look = { ...r, still: (_look && _look.still) || lookStill() };
    lookEl('lookPick').innerHTML = r.looks.map(x => `<option value="${x.look}">${x.name}</option>`).join('') + '<option value="own">My own mix</option>';
    lookEl('lookSliders').innerHTML = r.sliders.map(k => (k === 'hue' ? '<p class="hint look-us">“Never The Same Color”: the American system’s own faults</p>' : '') + `<div class="look-row"><label for="look_${k}">${LOOK_SLIDERS[k]}</label>
        <input type="range" id="look_${k}" min="0" max="100" step="5"><span id="lookv_${k}"></span></div>`).join('');
    const change = (patch) => { _look.settings = { ..._look.settings, ...patch, look: 'own' }; lookShow(); };
    lookEl('lookPick').onchange = (e) => {
        const x = _look.looks.find(l => l.look === e.target.value);
        _look.settings = x ? { ...x } : { ..._look.settings, look: 'own' }; lookShow();
    };
    lookEl('lookColour').onchange = (e) => change({ colour: e.target.value });
    lookEl('lookLines').onchange = (e) => change({ lines: e.target.value,
        ...(e.target.value !== 'none' && !_look.settings.scanlines ? { scanlines: 45 } : {}) });
    r.sliders.forEach(k => { lookEl('look_' + k).oninput = (e) => change({ [k]: +e.target.value }); });
    const save = async (what, said) => {
        const got = await api('/api/picture-look', 'POST', what);
        if (got.error) { toast(got.error, 'err'); return; }
        _look.settings = got.settings; lookShow(); toast(said, 'ok');
    };
    lookEl('btnLookSave').onclick = () => save(_look.settings, 'Saved for this channel. If it is on now, it shows at once; the logo follows at the next programme or break.');
    lookEl('btnLookOff').onclick = () => save({ look: 'off' }, 'Back to a clean picture');
    lookShow();
}

// ---- Station presets (quick set) ----------------------------------------
const PRESET_PLACES = [['GB', 'United Kingdom'], ['US', 'United States'], ['AU', 'Australia'], ['NZ', 'New Zealand'], ['', 'Any country'], ['ready', 'Ready-made stations']];
const htmlSafe = (s) => String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

function presetOptions(list) {
    const place = (p) => p.brand ? 'ready' : PRESET_PLACES.some(([c]) => c && c === p.country) ? p.country : '';
    const from = (p) => +(/\d{4}/.exec(p.years) || [9999])[0];
    return PRESET_PLACES.map(([c, label]) => {
        const mine = list.filter(p => place(p) === c).sort((a, b) => from(a) - from(b) || a.name.localeCompare(b.name));
        return mine.length ? `<optgroup label="${label}">${mine.map(p => `<option value="${htmlSafe(p.id)}">${htmlSafe(p.name)}</option>`).join('')}</optgroup>` : '';
    }).join('');
}

async function loadPresets() {
    const sel = document.getElementById('presetSelect');
    if (!sel) return;
    const r = await api('/api/presets');
    const list = (r && r.presets) || [];
    sel.innerHTML = list.length ? '<option value="">Choose a preset…</option>' + presetOptions(list)
        : '<option value="">No presets installed</option>';
    const last = r && r.last, undo = document.getElementById('btnPresetUndo');
    undo.hidden = !last;
    document.getElementById('presetLast').textContent = last
        ? `This channel was set to “${last.name}” on ${new Date(last.at).toLocaleString('en-GB', { day: 'numeric', month: 'long', hour: '2-digit', minute: '2-digit' })}.` : '';
}

async function previewPreset() {
    const esc = htmlSafe;
    const sel = document.getElementById('presetSelect');
    const box = document.getElementById('presetPreview');
    const applyBtn = document.getElementById('btnPresetApply');
    applyBtn.disabled = true;
    if (!sel.value) { box.innerHTML = '<p class="hint">Choose a preset first.</p>'; return; }
    box.innerHTML = '<p class="hint">Looking…</p>';
    const r = await api(`/api/presets/${encodeURIComponent(sel.value)}/preview`);
    if (!r || !r.ok) { box.innerHTML = `<p class="hint err">${esc((r && r.error) || 'Preview failed')}</p>`; return; }
    const cov = r.coverage || {}, cfg = r.config || {}, ch = r.channel || {};
    const ads = cfg.advert_rules || {}, gen = cfg.auto_generate || {};
    const clock = (h) => h === 0 || h === 24 ? 'midnight' : `${String(h).padStart(2, '0')}:00`;
    const hours = (d) => (d.start === 0 && d.end === 24) ? 'round the clock' : `${clock(d.start)} to ${clock(d.end)}`;
    const base = { start: gen.start_hour, end: gen.end_hour };
    const other = Object.entries(gen.per_day_hours || {}).filter(([, d]) => d.start !== base.start || d.end !== base.end)
        .map(([d, v]) => `${d[0].toUpperCase() + d.slice(1)} ${hours(v)}`).join(', ');
    const chip = (t) => {
        const n = (cov.counts || {})[t] ?? 0;
        return `<span class="hint-inline" style="margin-right:8px">${esc(t.replace('_', ' '))} <strong class="${n === 0 ? 'err' : (n < 3 ? 'warn' : 'ok')}">${n}</strong></span>`;
    };
    const row = (k, v) => `<dt>${k}</dt><dd>${v}</dd>`;
    box.innerHTML = `
        <div class="card" style="background:rgba(255,255,255,.03)">
          <p style="margin:0 0 8px"><strong>${esc(r.preset.name)}</strong>
             <span class="muted">${esc(r.preset.description || '')}</span></p>
          <dl class="preset-facts">
            ${row('On air', esc(hours(base)) + (other ? `<br><span class="muted">${esc(other)}</span>` : ''))}
            ${row('Adverts', ads.enabled === false ? 'none' : `${((ads.max_advert_seconds_per_hour || 0) / 60).toFixed(1).replace('.0', '')} minutes an hour`)}
            ${row('Films', `${Math.round((gen.film_ratio || 0) * 100)}% of the day`)}
            ${row('Picture', esc(r.picture || 'Clean picture'))}
            ${row('In your library', (cov.wanted || []).map(chip).join('') + (cov.missing && cov.missing.length ? `<br><span class="muted">Nothing labelled ${esc(cov.missing.join(', ').replace(/_/g, ' '))}: those times take other programmes.</span>` : ''))}
          </dl>
          ${ch.regular ? `<label class="check"><input type="checkbox" id="presetKeep" checked> Keep this channel’s ${ch.regular} regular programmes</label>
             <p class="hint" style="margin:2px 0 0 26px">${ch.regular_outside_hours ? `${ch.regular_outside_hours} of them are at a time when this preset is off the air, so those would not be shown.` : 'All of them fall inside the new hours.'} Untick to use the preset’s own few instead.</p>` : ''}
          ${(ch.rules_without_a_time || []).length ? `<p class="hint">These scheduling rules name a time of day the preset does not have, so they would do nothing: ${esc(ch.rules_without_a_time.join(', '))}.</p>` : ''}
          <p class="hint">The nightly rebuild stays ${ch.nightly ? 'on' : 'off'}, and trailers, repeats and start-up settings stay as they are.</p>
          ${(r.preset.notes || []).length ? `<details><summary class="hint">About this preset</summary><ul class="hint">${r.preset.notes.map(n => `<li>${esc(n)}</li>`).join('')}</ul></details>` : ''}
          ${(r.problems && r.problems.length) ? `<p class="hint err">Preset problems: ${esc(r.problems.join('; '))}</p>` : ''}
        </div>`;
    applyBtn.disabled = !!(r.problems && r.problems.length);
}

async function applyPreset() {
    const sel = document.getElementById('presetSelect');
    if (!sel.value) return;
    const name = sel.options[sel.selectedIndex].text, keep = document.getElementById('presetKeep');
    if (!confirm(`Set this channel to “${name}”?\n\nThe picture and the advert limits change straight away. The hours and the programmes change in days built from now on, by you or by the nightly rebuild. You can undo this.`)) return;
    const r = await api(`/api/presets/${encodeURIComponent(sel.value)}/apply`, 'POST', { keep_regular: !!(keep && keep.checked) });
    if (!r || !r.ok) { toast((r && r.error) || 'It could not be applied', 'err'); return; }
    toast(`This channel is now set to “${name}”. The new hours start with the next days that are built.`, 'ok');
    presetChanged();
}

async function presetChanged() {
    rulesTabLoaded = false;
    document.getElementById('presetPreview').innerHTML = '';
    document.getElementById('btnPresetApply').disabled = true;
    loadPictureLook();
    await loadRulesTab();
}

async function undoPreset() {
    if (!confirm('Put this channel back to how it was before its last preset?\n\nChanges made to its hours, times of day, adverts and picture since then go back too.')) return;
    const r = await api('/api/presets/undo', 'POST', {});
    if (!r || !r.ok) { toast((r && r.error) || 'It could not be undone', 'err'); return; }
    toast('Put back as it was', 'ok');
    presetChanged();
}

document.getElementById('btnPresetPreview')?.addEventListener('click', previewPreset);
document.getElementById('btnPresetApply')?.addEventListener('click', applyPreset);
document.getElementById('btnPresetUndo')?.addEventListener('click', undoPreset);
document.getElementById('presetSelect')?.addEventListener('change', previewPreset);

// ---- Theme ---------------------------------------------------------------
// The server says what fits and why; the ticks are the operator's. Nothing is
// saved until "Use this theme".
let _theme = null;      // { theme, found, ticked: Map(key -> name) }
const thEl = (id) => document.getElementById(id);
const hoursText = (h) => h < 1 ? `${Math.round(h * 60)} min` : `${h < 10 ? h.toFixed(1).replace('.0', '') : Math.round(h)} h`;

async function loadTheme() {
    if (!thEl('themeText')) return;
    const r = await api('/api/theme');
    if (r.error) { thEl('themeState').textContent = r.error; return; }
    _theme = { theme: r.theme, resting: [], found: null, ticked: new Map(Object.entries(r.theme.shows)) };
    thEl('themeText').value = r.theme.text;
    thEl('themeDays').innerHTML = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'].map(d =>
        `<label class="check theme-day"><input type="checkbox" value="${d}" ${!r.theme.days.length || r.theme.days.includes(d) ? 'checked' : ''}> ${d[0].toUpperCase() + d.slice(1, 3)}</label>`).join('');
    const some = !!(r.theme.from || r.theme.days.length);
    document.querySelector(`input[name="themeWhen"][value="${some ? 'some' : 'all'}"]`).checked = true;
    if (r.theme.from) { thEl('themeFrom').value = r.theme.from; thEl('themeTo').value = r.theme.to; }
    themeSay(); themeResting();
    if (r.job && r.job.running) themeWatch();
}

async function themeResting() {
    const t = _theme.theme;
    _theme.resting = [];
    if (!t.on || t.from || t.days.length) return;
    const r = await api('/api/theme/resting');
    if (t !== _theme.theme) return;         // changed while asking
    _theme.resting = r.resting || []; themeSay();
}

function themeSay() {
    const t = _theme.theme, n = Object.keys(t.shows).length;
    thEl('btnThemeOff').hidden = !t.on;
    if (!t.on) { thEl('themeState').textContent = n ? 'No theme is on. The last list is kept: press Find programmes to see it.' : ''; return; }
    const when = t.from || t.days.length ? `${t.days.length ? t.days.map(d => d[0].toUpperCase() + d.slice(1)).join(', ') : 'every day'}${t.from ? `, ${t.from} to ${t.to}` : ''}` : 'all the time';
    const rest = _theme.resting || [];
    thEl('themeState').textContent = `On: “${t.text}”, ${n} programmes${t.own_folder ? " and the channel's own folder" : ''}, ${when}. It takes effect in the weeks built from now on.`
        + (rest.length ? ` Regular programmes with nothing on the list are rested: ${rest.slice(0, 6).join(', ')}${rest.length > 6 ? ` and ${rest.length - 6} more` : ''}.` : '');
}

async function themeFind() {
    const text = thEl('themeText').value.trim();
    if (!text) { thEl('themeText').focus(); return; }
    const b = thEl('btnThemeFind');
    b.disabled = true; b.textContent = 'Looking…';
    const r = await api('/api/theme/suggest', 'POST', { text });
    b.disabled = false; b.textContent = 'Find programmes';
    if (r.error) { thEl('themeState').textContent = r.error; return; }
    // Asked about the saved theme again, or the same one after a helper has run: keep the operator's ticks.
    const same = (_theme.askedText || _theme.theme.text) === text && _theme.ticked.size;
    if (!same) _theme.ticked = new Map(r.shows.filter(s => s.verdict === 'yes').map(s => [s.key, s.name]));
    else r.shows.forEach(s => {     // a year or a kind learnt since then
        const was = _theme.found && _theme.found.shows.find(x => x.key === s.key);
        if (was && was.verdict !== s.verdict) { if (s.verdict === 'yes') _theme.ticked.set(s.key, s.name); else if (was.verdict === 'yes') _theme.ticked.delete(s.key); }
    });
    _theme.found = r; _theme.askedText = text;
    thEl('themeOwnRow').hidden = !r.own_folder;
    thEl('themeOwnPath').textContent = r.own_folder ? `(${r.own_folder})` : '';
    if (thEl('themeBox').hidden) thEl('themeOwn').checked = !!r.own_folder && (_theme.theme.own_folder || !_theme.theme.on);
    thEl('themeBox').hidden = false; thEl('themeFilter').value = '';
    themeList();
}

function themeShown() {
    const q = thEl('themeFilter').value.trim().toLowerCase();
    const all = _theme.found.shows;
    if (q) return all.filter(s => s.name.toLowerCase().includes(q)).slice(0, 200);
    const rank = (s) => s.verdict === 'yes' ? 0 : s.verdict === 'maybe' ? 1 : 2;
    return all.filter(s => s.verdict !== 'no' || _theme.ticked.has(s.key)).sort((a, b) => rank(a) - rank(b) || b.hours - a.hours);
}

function themeList() {
    const rows = themeShown(), q = thEl('themeFilter').value.trim();
    const group = (title, list) => list.length ? `<h3>${title} <span class="hint-inline">${list.length}</span></h3>` + list.map(s =>
        `<label class="theme-row"><input type="checkbox" value="${htmlSafe(s.key)}" ${_theme.ticked.has(s.key) ? 'checked' : ''}>
         <span class="theme-name">${htmlSafe(s.name)}${s.film ? ' <span class="muted">film</span>' : s.files > 1 ? ` <span class="muted">${s.files} episodes</span>` : ''}</span>
         <span class="theme-why">${htmlSafe(s.why)}</span><span class="theme-hours">${hoursText(s.hours)}</span></label>`).join('') : '';
    thEl('themeList').innerHTML = q ? (group('Found in the library', rows) || '<p class="hint">Nothing of that name.</p>')
        : group('Fits', rows.filter(s => s.verdict === 'yes')) + group('Have a look at these', rows.filter(s => s.verdict === 'maybe'))
          + group('Added by you', rows.filter(s => s.verdict === 'no')) || '<p class="hint">Nothing in the library fits. Search for programmes to add, or try other words.</p>';
    themeSum();
}

function themeWeekHours() {
    const f = _theme.found;
    if (document.querySelector('input[name="themeWhen"]:checked').value === 'all') return f.week;
    const [a, b] = ['themeFrom', 'themeTo'].map(i => { const [h, m] = (thEl(i).value || '0:0').split(':'); return +h + m / 60; });
    return ((b - a + 24) % 24 || 24) * thEl('themeDays').querySelectorAll('input:checked').length;
}

function themeSum() {
    const f = _theme.found, w = f.want;
    const own = !!f.own_folder && thEl('themeOwn').checked;
    const picked = f.shows.filter(s => _theme.ticked.has(s.key) || (own && s.own));
    const hours = picked.reduce((n, s) => n + s.hours, 0), week = themeWeekHours();
    // About a fifth of the time on air is adverts, idents and the like.
    const days = week ? hours / (week * 0.8) * 7 : 0;
    const either = w.either || [];
    const said = [either.join(' or '), ...w.labels.filter(l => !either.includes(l)), w.years ? (w.years[0] === w.years[1] ? w.years[0] : `${w.years[0]} to ${w.years[1]}`) : '', ...w.words.map(x => `“${x}”`)].filter(Boolean).join(' and ');
    const last = !picked.length ? '' : days >= 28 ? 'Enough for a month or more without a repeat.'
        : days >= 7 ? `Enough for about ${Math.round(days)} days before something has to be repeated.`
        : `<strong class="warn">Thin: things would repeat after ${days < 1.5 ? 'about a day' : `about ${Math.round(days)} days`}.</strong> ${week > 30 ? 'A few hours an evening would suit it better.' : 'Fewer days, or a shorter time, would suit it better.'}`;
    thEl('themeSum').innerHTML = `Looking for ${htmlSafe(said)}. <strong>${picked.length} ${own ? 'chosen' : 'ticked'}, ${hoursText(hours)}.</strong> ${last}`;
    const help = [];
    if (w.years && f.undated) help.push(`<button type="button" class="btn btn-ghost btn-sm" data-help="years">Look up the year of ${f.undated} with no date</button>`);
    if (w.labels.some(l => l === 'music' || l === 'history')) help.push('<button type="button" class="btn btn-ghost btn-sm" data-help="kinds">Have the AI check for quizzes and cartoons</button>');
    if (!_theme.watching) thEl('themeHelp').innerHTML = help.join('');
}

async function themeHelp(what) {
    const r = await api(`/api/theme/${what}`, 'POST', { text: _theme.askedText });
    if (r.error) { toast(r.error, 'err'); return; }
    themeWatch();
}

async function themeWatch() {
    if (_theme.watching) return;
    _theme.watching = true;
    const name = { years: 'Looking up years', kinds: 'Checking' };
    for (;;) {
        const j = await api('/api/theme/job');
        if (j.error || !j.running) {
            _theme.watching = false;
            if (j.said) toast(j.said, 'info');
            if (_theme.found) await themeFind(); else thEl('themeHelp').innerHTML = '';
            return;
        }
        thEl('themeHelp').innerHTML = `<span class="hint">${name[j.what] || 'Working'}: ${j.done} of ${j.of || '…'}. You can carry on, or leave this page.</span>
            <button type="button" class="btn btn-ghost btn-sm" data-help="stop">Stop</button>`;
        await new Promise(ok => setTimeout(ok, 2500));
    }
}

async function themeSave(on) {
    const some = document.querySelector('input[name="themeWhen"]:checked').value === 'some';
    const days = [...thEl('themeDays').querySelectorAll('input:checked')].map(x => x.value);
    if (on && some && !days.length) { toast('Pick at least one day', 'err'); return; }
    const t = on ? { on: true, text: _theme.askedText, years: _theme.found.want.years, shows: Object.fromEntries(_theme.ticked),
                     own_folder: !!_theme.found.own_folder && thEl('themeOwn').checked,
                     from: some ? thEl('themeFrom').value : '', to: some ? thEl('themeTo').value : '', days: some ? days : [] }
                 : { ..._theme.theme, on: false };
    const r = await api('/api/theme', 'POST', t);
    if (r.error) { toast(r.error, 'err'); return; }
    _theme.theme = r.theme; _theme.resting = []; themeSay(); themeResting();
    toast(on ? 'Theme saved. Build a new week to see it.' : 'The theme is off. The list is kept.', 'ok');
}

(function () {
    if (!thEl('themeCard')) return;
    thEl('btnThemeFind').onclick = themeFind;
    thEl('themeText').onkeydown = (e) => { if (e.key === 'Enter') themeFind(); };
    thEl('themeFilter').oninput = themeList;
    thEl('themeList').onchange = (e) => {
        const s = _theme.found.shows.find(x => x.key === e.target.value);
        if (e.target.checked) _theme.ticked.set(s.key, s.name); else _theme.ticked.delete(s.key);
        themeSum();
    };
    thEl('themeOwn').onchange = themeSum;
    thEl('btnThemeAll').onclick = () => { themeShown().forEach(s => _theme.ticked.set(s.key, s.name)); themeList(); };
    thEl('btnThemeNone').onclick = () => { themeShown().forEach(s => _theme.ticked.delete(s.key)); themeList(); };
    thEl('themeHelp').onclick = (e) => { const b = e.target.closest('[data-help]'); if (b) themeHelp(b.dataset.help); };
    document.querySelector('.theme-when').onchange = (e) => {
        if (e.target.name !== 'themeWhen') document.querySelector('input[name="themeWhen"][value="some"]').checked = true;
        themeSum();
    };
    thEl('btnThemeSave').onclick = () => themeSave(true);
    thEl('btnThemeOff').onclick = () => themeSave(false);
})();

async function saveDayparts() {
    const r = await api('/api/dayparts', 'POST', { dayparts });
    if (r.error) toast(r.error, 'err'); else toast('Dayparts saved', 'ok');
    return !r.error;
}
async function saveRulesList() {
    const r = await api('/api/rules', 'POST', { rules: rulesList });
    if (r.error) toast(r.error, 'err'); else toast('Rules saved', 'ok');
    return !r.error;
}
let seasonsList = [];
async function saveSeasonsList() {
    const r = await api('/api/seasons', 'POST', { seasons: seasonsList });
    if (r.error) toast(r.error, 'err'); else toast('Seasons saved', 'ok');
    return !r.error;
}

function renderDayparts() {
    const tbody = document.getElementById('daypartsBody');
    if (!dayparts.length) { tbody.innerHTML = '<tr><td colspan="4" class="empty">No dayparts defined</td></tr>'; return; }
    tbody.innerHTML = dayparts.map((d, i) => `
        <tr><td class="lib-title">${d.name}</td><td class="mono">${d.time_range || ''}</td>
        <td class="muted">${d.day ? cap(d.day) : 'every day'}</td>
        <td><button class="btn btn-ghost btn-sm" data-dp-edit="${i}">Edit</button>
            <button class="btn btn-danger btn-sm" data-dp-del="${i}">✕</button></td></tr>`).join('');
}

function daypartModal(index = null) {
    const editing = index !== null;
    openModal('tpl-daypart-modal', (node, close) => {
        node.querySelector('[data-role="title"]').textContent = editing ? 'Edit Daypart' : 'Add Daypart';
        const f = (k) => node.querySelector(`[data-f="${k}"]`);
        if (editing) {
            const d = dayparts[index];
            f('name').value = d.name || '';
            f('day').value = d.day || '';
            const [s, e] = (d.time_range || '00:00-00:00').split('-');
            f('start').value = s; f('end').value = e;
        }
        node.querySelector('[data-role="form"]').addEventListener('submit', async (e) => {
            e.preventDefault();
            const d = {
                name: f('name').value.trim(),
                time_range: `${f('start').value}-${f('end').value}`,
            };
            if (f('day').value) d.day = f('day').value;
            if (editing) dayparts[index] = d; else dayparts.push(d);
            if (await saveDayparts()) { renderDayparts(); close(); }
        });
    });
}

function renderRules() {
    const tbody = document.getElementById('rulesBody');
    if (!rulesList.length) { tbody.innerHTML = '<tr><td colspan="5" class="empty">No rules defined</td></tr>'; return; }
    const detail = (r) => {
        if (r.action === 'only_after_time') return `after ${r.time}`;
        if (r.action === 'only_before_time') return `before ${r.time}`;
        if (r.target_tag) return `→ ${r.target_tag}${r.exclusive ? ' (only at this time)' : ''}`;
        return '';
    };
    const when = (r) => {
        if (r.when === 'rating') return `rating ${r.rating}`;
        if (r.when === 'daypart') return `daypart: ${r.daypart}`;
        if (r.when === 'day') return `day: ${(r.day || []).join(', ')}`;
        if (r.when === 'after_programme') return `after: ${r.programme_tag}`;
        return r.when || '';
    };
    tbody.innerHTML = rulesList.map((r, i) => `
        <tr><td class="mono">${r.id || ''}</td><td>${when(r)}</td>
        <td class="badge">${(r.action || '').replace(/_/g, ' ')}</td><td class="muted">${detail(r)}</td>
        <td><button class="btn btn-ghost btn-sm" data-rule-edit="${i}">Edit</button>
            <button class="btn btn-danger btn-sm" data-rule-del="${i}">✕</button></td></tr>`).join('');
}

function _ruleModalSyncVisibility(node) {
    const when = node.querySelector('[data-f="when"]').value;
    const action = node.querySelector('[data-f="action"]').value;
    node.querySelectorAll('[data-cond]').forEach(el => el.style.display = el.dataset.cond === when ? '' : 'none');
    const actGroup = ['insert_bumper_with_tag', 'insert_ident_with_tag', 'restrict_to_tag', 'play_next_with_tag'].includes(action) ? 'tag'
        : (action === 'only_after_time' || action === 'only_before_time') ? 'time' : null;
    node.querySelectorAll('[data-act]').forEach(el => el.style.display = 'none');
    if (actGroup) node.querySelectorAll(`[data-act="${actGroup}"]`).forEach(el => el.style.display = '');
    if (action === 'insert_bumper_with_tag') node.querySelectorAll('[data-act="position"]').forEach(el => el.style.display = '');
    // "Only at this time" means something only for a daypart restriction.
    if (action === 'restrict_to_tag' && when === 'daypart')
        node.querySelectorAll('[data-act="exclusive"]').forEach(el => el.style.display = '');
}

function ruleModal(index = null) {
    const editing = index !== null;
    openModal('tpl-rule-modal', (node, close) => {
        node.querySelector('[data-role="title"]').textContent = editing ? 'Edit Rule' : 'Add Rule';
        const f = (k) => node.querySelector(`[data-f="${k}"]`);
        const daypartSel = node.querySelector('[data-role="daypartSelect"]');
        daypartSel.innerHTML = dayparts.map(d => `<option value="${d.name}">${d.name}</option>`).join('');
        const dayChecks = node.querySelector('[data-role="dayChecks"]');
        dayChecks.innerHTML = DAYS7.map(d => `<label><input type="checkbox" value="${d}"> ${cap(d)}</label>`).join('');

        if (editing) {
            const r = rulesList[index];
            f('id').value = r.id || ''; f('id').disabled = true;
            f('when').value = r.when || 'rating';
            f('action').value = r.action || 'only_after_time';
            if (r.rating) f('rating').value = String(r.rating);
            if (r.daypart) daypartSel.value = r.daypart;
            if (r.programme_tag) f('programme_tag').value = r.programme_tag;
            if (r.time) f('time').value = r.time;
            if (r.target_tag) f('target_tag').value = r.target_tag;
            if (r.position) f('position').value = r.position;
            f('exclusive').checked = !!r.exclusive;
            (r.day || []).forEach(d => { const cb = dayChecks.querySelector(`input[value="${d}"]`); if (cb) cb.checked = true; });
        }
        _ruleModalSyncVisibility(node);
        f('when').addEventListener('change', () => _ruleModalSyncVisibility(node));
        f('action').addEventListener('change', () => _ruleModalSyncVisibility(node));

        node.querySelector('[data-role="form"]').addEventListener('submit', async (e) => {
            e.preventDefault();
            const when = f('when').value, action = f('action').value;
            const r = { id: f('id').value.trim() || `rule_${Date.now()}`, when, action };
            if (when === 'rating') r.rating = f('rating').value;
            if (when === 'daypart') r.daypart = daypartSel.value;
            if (when === 'day') r.day = [...dayChecks.querySelectorAll('input:checked')].map(c => c.value);
            if (when === 'after_programme') r.programme_tag = f('programme_tag').value.trim();
            if (action === 'only_after_time' || action === 'only_before_time') r.time = f('time').value;
            if (['insert_bumper_with_tag', 'insert_ident_with_tag', 'restrict_to_tag', 'play_next_with_tag'].includes(action))
                r.target_tag = f('target_tag').value.trim();
            if (action === 'insert_bumper_with_tag') r.position = f('position').value;
            if (action === 'restrict_to_tag' && when === 'daypart' && f('exclusive').checked) r.exclusive = true;

            if (editing) rulesList[index] = r; else rulesList.push(r);
            if (await saveRulesList()) { renderRules(); close(); }
        });
    });
}

function renderSeasons() {
    const tbody = document.getElementById('seasonsBody');
    if (!seasonsList.length) { tbody.innerHTML = '<tr><td colspan="6" class="empty">No seasons defined</td></tr>'; return; }
    const when = (s) => s.anchor === 'easter'
        ? `Easter ${s.offset_start_days >= 0 ? '+' : ''}${s.offset_start_days}d → ${s.offset_end_days >= 0 ? '+' : ''}${s.offset_end_days}d`
        : `${s.start || '01-01'} → ${s.end || '12-31'}`;
    tbody.innerHTML = seasonsList.map((s, i) => `
        <tr><td class="lib-title">${s.label || s.id || ''}</td><td class="mono">${when(s)}</td>
        <td class="muted">${(s.tags || []).join(', ')}</td>
        <td class="mono">${s.exclusive ? 'exclusive' : (s.strength ?? '')}${s.only_in_season ? ' · season only' : ''}</td>
        <td class="muted">${(s.applies_to || []).join(', ')}</td>
        <td><button class="btn btn-ghost btn-sm" data-season-edit="${i}">Edit</button>
            <button class="btn btn-danger btn-sm" data-season-del="${i}">✕</button></td></tr>`).join('');
}

function _seasonModalSyncVisibility(node) {
    const anchorType = node.querySelector('[data-f="anchor_type"]').value;
    node.querySelectorAll('[data-cond]').forEach(el => el.style.display = el.dataset.cond === anchorType ? '' : 'none');
}

function seasonModal(index = null) {
    const editing = index !== null;
    openModal('tpl-season-modal', (node, close) => {
        node.querySelector('[data-role="title"]').textContent = editing ? 'Edit Season' : 'Add Season';
        const f = (k) => node.querySelector(`[data-f="${k}"]`);
        const strengthVal = node.querySelector('[data-role="strengthVal"]');
        const appliesToBox = node.querySelector('[data-role="appliesTo"]');
        f('strength').addEventListener('input', () => { strengthVal.textContent = f('strength').value; });

        if (editing) {
            const s = seasonsList[index];
            f('label').value = s.label || '';
            f('anchor_type').value = s.anchor === 'easter' ? 'easter' : 'fixed';
            if (s.anchor === 'easter') {
                f('offset_start_days').value = s.offset_start_days ?? -14;
                f('offset_end_days').value = s.offset_end_days ?? 1;
            } else {
                f('start').value = s.start || '';
                f('end').value = s.end || '';
            }
            f('tags').value = (s.tags || []).join(', ');
            f('strength').value = s.strength ?? 0.85;
            strengthVal.textContent = f('strength').value;
            f('exclusive').checked = !!s.exclusive;
            f('only_in_season').checked = !!s.only_in_season;
            const applies = s.applies_to || [];
            appliesToBox.querySelectorAll('input[type="checkbox"]').forEach(cb => { cb.checked = applies.includes(cb.value); });
        }
        _seasonModalSyncVisibility(node);
        f('anchor_type').addEventListener('change', () => _seasonModalSyncVisibility(node));

        node.querySelector('[data-role="form"]').addEventListener('submit', async (e) => {
            e.preventDefault();
            const anchorType = f('anchor_type').value;
            const s = {
                id: editing ? seasonsList[index].id : `season_${Date.now()}`,
                label: f('label').value.trim(),
                tags: f('tags').value.split(',').map(t => t.trim()).filter(Boolean),
                strength: +f('strength').value,
                exclusive: f('exclusive').checked,
                only_in_season: f('only_in_season').checked,
                applies_to: [...appliesToBox.querySelectorAll('input:checked')].map(cb => cb.value),
            };
            if (anchorType === 'easter') {
                s.anchor = 'easter';
                s.offset_start_days = +f('offset_start_days').value;
                s.offset_end_days = +f('offset_end_days').value;
            } else {
                s.start = f('start').value.trim();
                s.end = f('end').value.trim();
            }
            if (editing) seasonsList[index] = s; else seasonsList.push(s);
            if (await saveSeasonsList()) { renderSeasons(); close(); }
        });
    });
}

// Rules tab delegated listeners
document.getElementById('daypartsBody')?.addEventListener('click', async (e) => {
    const ed = e.target.dataset.dpEdit, del = e.target.dataset.dpDel;
    if (ed !== undefined) daypartModal(+ed);
    else if (del !== undefined) {
        const victim = dayparts[+del];
        if (!victim || !confirm(`Delete daypart "${victim.name}"?`)) return;
        dayparts.splice(+del, 1); if (await saveDayparts()) renderDayparts();
    }
});
document.getElementById('btnAddDaypart')?.addEventListener('click', () => daypartModal());

document.getElementById('rulesBody')?.addEventListener('click', async (e) => {
    const ed = e.target.dataset.ruleEdit, del = e.target.dataset.ruleDel;
    if (ed !== undefined) ruleModal(+ed);
    else if (del !== undefined) {
        const victim = rulesList[+del];
        if (!victim || !confirm(`Delete rule "${victim.id}"?`)) return;
        rulesList.splice(+del, 1); if (await saveRulesList()) renderRules();
    }
});
document.getElementById('btnAddRule')?.addEventListener('click', () => ruleModal());

document.getElementById('seasonsBody')?.addEventListener('click', async (e) => {
    const ed = e.target.dataset.seasonEdit, del = e.target.dataset.seasonDel;
    if (ed !== undefined) seasonModal(+ed);
    else if (del !== undefined) {
        const victim = seasonsList[+del];
        if (!victim || !confirm(`Delete season "${victim.label || victim.id}"?`)) return;
        seasonsList.splice(+del, 1); if (await saveSeasonsList()) renderSeasons();
    }
});
document.getElementById('btnAddSeason')?.addEventListener('click', () => seasonModal());

/* ============================================================
   Folder picker  ->  returns Promise<path|null>
   ============================================================ */
function pickFolder(startPath = '') {
    return new Promise((resolve) => {
        let current = startPath;
        openModal('tpl-folder-modal', (node, close) => {
            const listEl = node.querySelector('[data-role="list"]');
            const curEl = node.querySelector('[data-role="curpath"]');
            const statusEl = node.querySelector('[data-role="status"]');
            const shortEl = node.querySelector('[data-role="shortcuts"]');
            let resolved = false;
            let shortcutsDone = false;
            const done = (val) => { if (!resolved) { resolved = true; resolve(val); } close(); };
            node.addEventListener('click', (e) => { if (e.target.hasAttribute('data-close')) done(null); });

            async function nav(path) {
                listEl.innerHTML = '<div class="picker-item muted">Loading…</div>';
                const data = await api('/api/browse-directories?path=' + encodeURIComponent(path || ''));
                current = data.path;
                curEl.textContent = current;
                if (!shortcutsDone) {
                    shortcutsDone = true;
                    const addShortcut = (name, path, title) => {
                        const b = document.createElement('button');
                        b.className = 'btn btn-ghost'; b.textContent = name;
                        if (title) b.title = title;
                        b.onclick = () => nav(path);
                        shortEl.appendChild(b);
                    };
                    (data.shortcuts || []).forEach(s => addShortcut(s.name, s.path));
                    // append any mounted network shares
                    api('/api/network-mounts').then(r => {
                        (r.mounts || []).forEach(m => addShortcut(m.name, m.path, `${m.device} (${m.fstype})`));
                    });
                }
                let html = '';
                if (data.parent) html += `<div class="picker-item up" data-go="${encodeURIComponent(data.parent)}"><span class="ico">↰</span> ..</div>`;
                if (data.error) html += `<div class="picker-item muted">${data.error}</div>`;
                (data.dirs || []).forEach(d => {
                    html += `<div class="picker-item" data-go="${encodeURIComponent(d.path)}"><span class="ico">📁</span> ${d.name}</div>`;
                });
                if (!data.dirs?.length && !data.error) html += '<div class="picker-item muted">No subfolders</div>';
                listEl.innerHTML = html;
                // show file count for current folder
                const v = await api('/api/media-sources/validate-path', 'POST', { path: current });
                statusEl.textContent = v.valid ? `${v.file_count} video files here` : (v.error || '');
            }
            listEl.addEventListener('click', (e) => {
                const item = e.target.closest('[data-go]');
                if (item) nav(decodeURIComponent(item.dataset.go));
            });
            // jump straight to a typed path / network mount
            const jump = node.querySelector('[data-role="jump"]');
            const jumpGo = () => { const v = jump.value.trim(); if (v) nav(v); };
            node.querySelector('[data-role="jumpgo"]').addEventListener('click', jumpGo);
            jump.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); jumpGo(); } });

            node.querySelector('[data-role="choose"]').addEventListener('click', () => done(current));
            wireNewFolderButton(node, () => current, nav);
            nav(startPath);
        });
    });
}

// Shared by pickFolder() and pickFile() (same modal template) — lets you
// create a new (optionally nested, e.g. "Promos/2026") subfolder under the
// folder currently being browsed, instead of only picking ones that already
// exist on disk.
function wireNewFolderButton(node, getCurrent, nav) {
    const btn = node.querySelector('[data-role="newfolder"]');
    if (!btn) return;
    btn.addEventListener('click', async () => {
        const name = prompt('New folder name (e.g. "Promos" or "Promos/2026" for nested):');
        if (!name || !name.trim()) return;
        const parent = getCurrent();
        const r = await api('/api/browse-directories/mkdir', 'POST', { parent, name: name.trim() });
        if (r.error) { toast('Failed: ' + r.error, 'err'); return; }
        toast('Folder created', 'ok');
        nav(parent);
    });
}

/* ============================================================
   File picker (same browser, plus files matching `extensions`)
   ->  returns Promise<path|null>
   ============================================================ */
function pickFile(startPath = '', extensions = []) {
    return new Promise((resolve) => {
        let current = startPath;
        const extsParam = extensions.join(',');
        openModal('tpl-folder-modal', (node, close) => {
            node.querySelector('[data-role="title"]').textContent = 'Choose a file';
            node.querySelector('[data-role="choose"]').style.display = 'none';
            node.querySelector('[data-role="newfolder"]').style.display = 'none';
            const listEl = node.querySelector('[data-role="list"]');
            const curEl = node.querySelector('[data-role="curpath"]');
            const statusEl = node.querySelector('[data-role="status"]');
            const shortEl = node.querySelector('[data-role="shortcuts"]');
            let resolved = false;
            let shortcutsDone = false;
            const done = (val) => { if (!resolved) { resolved = true; resolve(val); } close(); };
            node.addEventListener('click', (e) => { if (e.target.hasAttribute('data-close')) done(null); });

            async function nav(path) {
                listEl.innerHTML = '<div class="picker-item muted">Loading…</div>';
                const data = await api('/api/browse-directories?exts=' + encodeURIComponent(extsParam)
                    + '&path=' + encodeURIComponent(path || ''));
                current = data.path;
                curEl.textContent = current;
                if (!shortcutsDone) {
                    shortcutsDone = true;
                    const addShortcut = (name, path, title) => {
                        const b = document.createElement('button');
                        b.className = 'btn btn-ghost'; b.textContent = name;
                        if (title) b.title = title;
                        b.onclick = () => nav(path);
                        shortEl.appendChild(b);
                    };
                    (data.shortcuts || []).forEach(s => addShortcut(s.name, s.path));
                    api('/api/network-mounts').then(r => {
                        (r.mounts || []).forEach(m => addShortcut(m.name, m.path, `${m.device} (${m.fstype})`));
                    });
                }
                let html = '';
                if (data.parent) html += `<div class="picker-item up" data-go="${encodeURIComponent(data.parent)}"><span class="ico">↰</span> ..</div>`;
                if (data.error) html += `<div class="picker-item muted">${data.error}</div>`;
                (data.dirs || []).forEach(d => {
                    html += `<div class="picker-item" data-go="${encodeURIComponent(d.path)}"><span class="ico">📁</span> ${d.name}</div>`;
                });
                (data.files || []).forEach(f => {
                    html += `<div class="picker-item" data-pick="${encodeURIComponent(f.path)}"><span class="ico">🖼️</span> ${f.name}</div>`;
                });
                if (!data.dirs?.length && !data.files?.length && !data.error) html += '<div class="picker-item muted">Nothing here</div>';
                listEl.innerHTML = html;
                statusEl.textContent = (data.files || []).length ? `${data.files.length} matching file(s) here` : '';
            }
            listEl.addEventListener('click', (e) => {
                const pick = e.target.closest('[data-pick]');
                if (pick) { done(decodeURIComponent(pick.dataset.pick)); return; }
                const item = e.target.closest('[data-go]');
                if (item) nav(decodeURIComponent(item.dataset.go));
            });
            const jump = node.querySelector('[data-role="jump"]');
            const jumpGo = () => {
                const v = jump.value.trim();
                if (!v) return;
                // a typed path ending in one of the accepted extensions is a
                // file choice; anything else is folder navigation
                const ext = v.split('.').pop().toLowerCase();
                if (extensions.includes(ext)) done(v); else nav(v);
            };
            jump.placeholder = 'Paste a folder to browse, or a full file path';
            node.querySelector('[data-role="jumpgo"]').textContent = 'Go';
            node.querySelector('[data-role="jumpgo"]').addEventListener('click', jumpGo);
            jump.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); jumpGo(); } });

            nav(startPath);
        });
    });
}

/* ============================================================
   Recurring programmes — fixed weekly time-anchors
   ============================================================ */
let recurringSlots = [];
let newsSources = [];       // the news channels whose news this one can carry

async function loadRecurringSlots() {
    const r = await api('/api/recurring-slots');
    recurringSlots = r.slots || [];
    newsSources = r.news || [];
    renderRecurringSlots();
}

async function saveRecurringSlots() {
    const r = await api('/api/recurring-slots', 'POST', { slots: recurringSlots });
    if (r.error) toast(r.error, 'err'); else toast('Recurring slots saved — applies on next Generate', 'ok');
    return !r.error;
}

function renderRecurringSlots() {
    const tbody = document.getElementById('recurringBody');
    if (!recurringSlots.length) { tbody.innerHTML = '<tr><td colspan="5" class="empty">No recurring slots yet</td></tr>'; return; }
    tbody.innerHTML = recurringSlots.map((s, i) => `
        <tr>
            <td class="lib-title">${s.news ? `📰 ${esc(s.news.title)}<div class="muted">from ${esc((newsSources.find(c => c.id === s.news.from) || {}).name || 'a news channel that is not there now')}</div>` : s.series || (s.directory ? '📂 ' + [s.directory, ...(s.then || [])].map(d => d.split('/').pop()).join(' → ') : (s.random ? '🎬 Any suitable ' + s.tag : '#' + s.tag))}${s.note ? `<div class="muted">${s.note}</div>` : ''}</td>
            <td class="muted">${(s.days || []).map(d => d.slice(0, 3)).join(', ')}</td>
            <td class="mono">${s.time}</td>
            <td class="muted">${s.duration_minutes ? s.duration_minutes + 'm' : 'episode length'}</td>
            <td><button class="btn btn-ghost btn-sm" data-rec-edit="${i}">Edit</button>
                <button class="btn btn-danger btn-sm" data-rec-del="${i}">✕</button></td>
        </tr>`).join('');
}

function recurringModal(index = null) {
    const editing = index !== null;
    openModal('tpl-recurring-modal', (node, close) => {
        node.querySelector('[data-role="title"]').textContent = editing ? 'Edit Recurring Slot' : 'Add Recurring Slot';
        const f = (k) => node.querySelector(`[data-f="${k}"]`);
        const dayChecks = node.querySelector('[data-role="dayChecks"]');
        dayChecks.innerHTML = DAYS7.map(d => `<label><input type="checkbox" value="${d}"> ${cap(d)}</label>`).join('');

        const sourceSel = node.querySelector('[data-role="sourceSelect"]');
        sourceSel.innerHTML = (sources.length ? sources : [{ name: 'programs' }, { name: 'films' }])
            .map(s => `<option value="${s.name}">${s.name}</option>`).join('');

        const seriesField = node.querySelector('[data-role="seriesField"]');
        const tagField = node.querySelector('[data-role="tagField"]');
        const directoryField = node.querySelector('[data-role="directoryField"]');
        // Follow-on shows ("then") and off-peak repeats only exist for a
        // folder slot — the scheduler reads them as more folders.
        const thenField = node.querySelector('[data-role="thenField"]');
        const repeatsField = node.querySelector('[data-role="repeatsField"]');
        const thenList = node.querySelector('[data-role="thenList"]');
        const addThenRow = (path = '') => {
            const row = document.createElement('div');
            row.className = 'path-row then-row';
            row.innerHTML = `<input type="text" placeholder="e.g. /mnt/nas/Programmes/Kids Show">
                <button type="button" class="btn btn-ghost btn-sm" data-then="browse" title="Choose a folder">📂</button>
                <button type="button" class="btn btn-ghost btn-sm" data-then="up" title="Run this one earlier">↑</button>
                <button type="button" class="btn btn-ghost btn-sm" data-then="remove" title="Take this show out of the slot">✕</button>`;
            row.querySelector('input').value = path;
            thenList.appendChild(row);
            return row;
        };
        thenList.addEventListener('click', async (e) => {
            const b = e.target.closest('[data-then]');
            if (!b) return;
            const row = b.closest('.then-row');
            const input = row.querySelector('input');
            if (b.dataset.then === 'remove') row.remove();
            else if (b.dataset.then === 'up' && row.previousElementSibling) row.parentNode.insertBefore(row, row.previousElementSibling);
            else if (b.dataset.then === 'browse') {
                const chosen = await pickFolder(input.value.trim() || f('directory').value.trim());
                if (chosen) input.value = chosen.replace(/\/+$/, '');
            }
        });
        node.querySelector('[data-role="thenAdd"]').addEventListener('click', () => addThenRow().querySelector('input').focus());
        const syncMatchMode = () => {
            const mode = f('match_mode').value;
            seriesField.style.display = mode === 'series' ? '' : 'none';
            tagField.style.display = mode === 'tag' ? '' : 'none';
            directoryField.style.display = mode === 'directory' ? '' : 'none';
            thenField.style.display = mode === 'directory' ? '' : 'none';
            repeatsField.style.display = mode === 'directory' ? '' : 'none';
            node.querySelectorAll('[data-role="newsField"]').forEach(x => { x.style.display = mode === 'news' ? '' : 'none'; });
            node.querySelectorAll('[data-role="lengthField"], [data-role="sourceField"]').forEach(x => { x.style.display = mode === 'news' ? 'none' : ''; });
        };
        const was = editing ? recurringSlots[index].news : null;
        if (!newsSources.length && !was) f('match_mode').querySelector('[value="news"]').remove();
        f('news_from').innerHTML = newsSources.map(c => `<option value="${esc(c.id)}">${esc(c.name)}, channel ${c.number}</option>`).join('')
            + (was && !newsSources.some(c => c.id === was.from) ? `<option value="${esc(was.from)}">A news channel that is not there now</option>` : '');
        f('match_mode').addEventListener('change', syncMatchMode);
        node.querySelector('[data-role="browseDir"]')?.addEventListener('click', async () => {
            const chosen = await pickFolder(f('directory').value.trim());
            if (chosen) f('directory').value = chosen.replace(/\/+$/, '');
        });

        if (editing) {
            const s = recurringSlots[index];
            f('match_mode').value = s.news ? 'news' : s.directory ? 'directory' : (s.tag ? 'tag' : 'series');
            f('series').value = s.series || '';
            f('tag').value = s.tag || '';
            f('directory').value = s.directory || '';
            f('time').value = s.time || '';
            f('duration_minutes').value = s.duration_minutes || '';
            if (s.source) sourceSel.value = s.source;
            (s.days || []).forEach(d => { const cb = dayChecks.querySelector(`input[value="${d}"]`); if (cb) cb.checked = true; });
            (s.then || []).forEach(p => addThenRow(p));
            f('repeats').checked = !!s.repeats;
            f('note').value = s.note || '';
            if (s.news) {
                f('news_from').value = s.news.from;
                f('news_title').value = s.news.title || '';
                f('news_weather').checked = s.news.weather !== false;
                f('news_minutes').value = String(s.duration_minutes || 15);
            }
        }
        syncMatchMode();

        node.querySelector('[data-role="form"]').addEventListener('submit', async (e) => {
            e.preventDefault();
            const days = [...dayChecks.querySelectorAll('input:checked')].map(c => c.value);
            if (!days.length) { toast('Pick at least one day', 'err'); return; }
            const mode = f('match_mode').value;
            const matchValue = f(mode === 'news' ? 'news_title' : mode === 'directory' ? 'directory'
                               : mode === 'tag' ? 'tag' : 'series').value.trim();
            if (!matchValue) {
                toast({ directory: 'Choose a folder', tag: 'Enter a tag', news: 'Give the news a name on this channel' }[mode] || 'Enter a series name', 'err');
                return;
            }
            const slot = {
                days,
                time: f('time').value,
                source: sourceSel.value,
            };
            if (mode === 'news') {
                delete slot.source;
                slot.news = { from: f('news_from').value, title: matchValue, weather: f('news_weather').checked };
                slot.duration_minutes = +f('news_minutes').value;
            } else if (mode === 'directory') slot.directory = matchValue.replace(/\/+$/, '');
            else if (mode === 'tag') slot.tag = matchValue;
            else slot.series = matchValue;
            if (!slot.news && f('duration_minutes').value) slot.duration_minutes = +f('duration_minutes').value;
            const note = f('note').value.trim();
            if (note) slot.note = note;
            if (slot.directory) {
                if (f('repeats').checked) slot.repeats = true;
                const then = [...thenList.querySelectorAll('.then-row input')]
                    .map(i => i.value.trim().replace(/\/+$/, '')).filter(Boolean);
                if (then.length) slot.then = then;
            }
            // Keep what this form still has no box for, while the slot is the same kind.
            const was = editing ? recurringSlots[index] : {};
            if (was.random && slot.tag === was.tag) slot.random = true;
            if (was.shared && slot.tag === was.tag) slot.shared = true;
            if (editing) recurringSlots[index] = slot; else recurringSlots.push(slot);
            if (await saveRecurringSlots()) { renderRecurringSlots(); close(); }
        });
    });
}

document.getElementById('recurringBody')?.addEventListener('click', async (e) => {
    const ed = e.target.dataset.recEdit, del = e.target.dataset.recDel;
    if (ed !== undefined) recurringModal(+ed);
    else if (del !== undefined) {
        const victim = recurringSlots[+del];
        if (!victim || !confirm(`Delete recurring slot "${victim.news ? victim.news.title : victim.series || (victim.directory ? victim.directory.split('/').pop() : '#' + victim.tag)}" (${victim.time})?`)) return;
        recurringSlots.splice(+del, 1); if (await saveRecurringSlots()) renderRecurringSlots();
    }
});
document.getElementById('btnAddRecurring')?.addEventListener('click', () => recurringModal());

/* ============================================================
   Series scheduling — per-series record + cadence
   ============================================================ */
let seriesLibrary = [];
let seriesLibraryScanned = null;

const seriesEsc = (s) => String(s ?? '').replace(/[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

function seriesCadenceLabel(sc) {
    if (!sc) return '';
    if (sc.days && sc.days.length && sc.time)
        return `${sc.days.map(d => cap(d).slice(0, 3)).join(', ')} ${sc.time}`;
    if (sc.episodes_per_week) return `${sc.episodes_per_week}/week`;
    return '';
}

// Series this channel cannot reach are hidden by default — see /api/series.
// Same reasoning as the Library's own toggle, and kept the same way, so a
// channel switch (which reloads) does not silently change what you are looking
// at halfway through a comparison.
let seriesShowAll = (() => {
    try { return sessionStorage.getItem('tvstation.seriesShowAll') === '1'; } catch (e) { return false; }
})();
let seriesHiddenOffLineup = 0;

async function loadSeriesLibrary() {
    const r = await api('/api/series' + (seriesShowAll ? '?all=1' : ''));
    if (r.error) { toast(r.error, 'err'); return; }
    seriesLibrary = r.series || [];
    seriesLibraryScanned = r.updated_at;
    seriesHiddenOffLineup = r.hidden_off_lineup || 0;
    renderSeriesLibrary();
}

function setSeriesShowAll(on) {
    seriesShowAll = !!on;
    try { sessionStorage.setItem('tvstation.seriesShowAll', on ? '1' : '0'); } catch (e) { /* not fatal */ }
    loadSeriesLibrary();
}

function renderSeriesLibrary() {
    const tbody = document.getElementById('seriesBody');
    if (!tbody) return;
    const stamp = document.getElementById('seriesScanned');
    if (stamp) {
        // Said in words, because "87 series" quietly becoming "41 series" after
        // a channel switch is the kind of change an operator should be told
        // about rather than left to notice.
        const base = seriesLibraryScanned
            ? `Library last scanned ${new Date(seriesLibraryScanned).toLocaleString()} — ${seriesLibrary.length} series`
            : 'Never scanned. Scan the library to see episode counts and set a cadence';
        stamp.innerHTML = esc(base)
            + (seriesShowAll
                ? ' — showing everything on the box.'
                : (seriesHiddenOffLineup
                    ? ` this channel can schedule. <span class="muted">${seriesHiddenOffLineup} more are on the box but not in this channel's line-up.</span>`
                    : '.'))
            + ` <label style="margin-left:8px;display:inline-flex;gap:5px;align-items:center">
                   <input type="checkbox" id="seriesShowAll" ${seriesShowAll ? 'checked' : ''}> Show everything</label>`;
        document.getElementById('seriesShowAll')?.addEventListener('change', (e) => setSeriesShowAll(e.target.checked));
    }
    const needle = (document.getElementById('seriesFilter')?.value || '').trim().toLowerCase();
    // Default to hiding one-episode "series": the filename parser reads an
    // episode code out of a lot of scraped one-off uploads, and 30 rows of
    // those bury the dozen shows an operator actually wants to pace.
    const onlyMulti = document.getElementById('seriesOnlyMulti')?.checked;
    const rows = seriesLibrary.filter(r =>
        (!onlyMulti || (r.episode_count || 0) > 1) &&
        (!needle || (r.name || r.key).toLowerCase().includes(needle)));
    if (!rows.length) {
        tbody.innerHTML = `<tr><td colspan="7" class="empty">${
            seriesLibraryScanned ? 'No series match' : 'Not scanned yet'}</td></tr>`;
        return;
    }
    tbody.innerHTML = rows.map(r => {
        const seasons = (r.season_numbers || []).length;
        const missing = r.missing || [];
        const la = r.last_aired;
        const cad = seriesCadenceLabel(r.schedule);
        return `
        <tr>
            <td class="lib-title">${seriesEsc(r.name || r.key)}${
                r.missing_from_library ? ' <span class="muted">(not in library)</span>' : ''}</td>
            <td class="muted">${r.episode_count || 0}${seasons ? ` in ${seasons} season${seasons > 1 ? 's' : ''}` : ''}</td>
            <td class="muted" title="${seriesEsc(missing.join(', '))}">${
                missing.length ? missing.length + ' gap' + (missing.length > 1 ? 's' : '') : '—'}</td>
            <td class="muted">${la ? `S${la.season}E${la.episode}` : '—'}</td>
            <td class="muted">${r.total_airings || 0}</td>
            <td class="mono">${cad ? seriesEsc(cad) : '<span class="muted">free</span>'}</td>
            <td><button class="btn btn-ghost btn-sm" data-series-edit="${seriesEsc(r.key)}">Edit</button></td>
        </tr>`;
    }).join('');
}

function seriesCadenceModal(key) {
    const rec = seriesLibrary.find(r => r.key === key);
    if (!rec) return;
    openModal('tpl-series-modal', (node, close) => {
        const f = (k) => node.querySelector(`[data-f="${k}"]`);
        const sc = rec.schedule || {};
        node.querySelector('[data-role="seriesName"]').textContent = rec.name || rec.key;
        const counts = Object.entries(rec.source_counts || {})
            .map(([src, n]) => `${n} in ${src}`).join(', ');
        node.querySelector('[data-role="seriesFacts"]').textContent =
            `${rec.episode_count || 0} episodes${counts ? ' (' + counts + ')' : ''}` +
            ((rec.missing || []).length ? ` · missing ${rec.missing.join(', ')}` : '');

        const dayChecks = node.querySelector('[data-role="dayChecks"]');
        dayChecks.innerHTML = DAYS7.map(d => `<label><input type="checkbox" value="${d}"> ${cap(d)}</label>`).join('');
        const sourceSel = node.querySelector('[data-role="sourceSelect"]');
        sourceSel.innerHTML = (sources.length ? sources : [{ name: 'programs' }, { name: 'films' }])
            .map(s => `<option value="${s.name}">${s.name}</option>`).join('');

        f('episodes_per_week').value = sc.episodes_per_week || '';
        f('time').value = sc.time || '';
        f('duration_minutes').value = sc.duration_minutes || '';
        if (sc.source) sourceSel.value = sc.source;
        (sc.days || []).forEach(d => {
            const cb = dayChecks.querySelector(`input[value="${d}"]`);
            if (cb) cb.checked = true;
        });

        const save = async (schedule) => {
            const r = await api('/api/series/schedule', 'POST',
                                { series: rec.name || rec.key, schedule });
            if (r.error) { toast(r.error, 'err'); return; }
            toast('Saved — applies on next Generate', 'ok');
            await loadSeriesLibrary();
            close();
        };

        node.querySelector('[data-role="clear"]').addEventListener('click', () => save({}));
        node.querySelector('[data-role="form"]').addEventListener('submit', async (e) => {
            e.preventDefault();
            const days = [...dayChecks.querySelectorAll('input:checked')].map(c => c.value);
            const time = f('time').value;
            // Days and a time only mean anything together — half of one would
            // be stored and then silently ignored by the generator, which is
            // worse than refusing it here.
            if (days.length && !time) { toast('Pick a time for those days', 'err'); return; }
            if (time && !days.length) { toast('Tick the day(s) that time applies to', 'err'); return; }
            await save({
                episodes_per_week: +f('episodes_per_week').value || 0,
                days, time,
                source: days.length ? sourceSel.value : '',
                duration_minutes: +f('duration_minutes').value || 0,
            });
        });
    });
}

document.getElementById('seriesBody')?.addEventListener('click', (e) => {
    const key = e.target.dataset.seriesEdit;
    if (key !== undefined) seriesCadenceModal(key);
});
document.getElementById('seriesFilter')?.addEventListener('input', renderSeriesLibrary);
document.getElementById('seriesOnlyMulti')?.addEventListener('change', renderSeriesLibrary);
document.getElementById('btnScanSeries')?.addEventListener('click', async (e) => {
    const btn = e.target;
    btn.disabled = true; btn.textContent = 'Scanning…';
    const r = await api('/api/series/scan', 'POST', {});
    btn.disabled = false; btn.textContent = '↻ Scan library';
    if (r.error) toast(r.error, 'err');
    else { toast(`Scanned ${r.count} series`, 'ok'); loadSeriesLibrary(); }
});

/* ============================================================
   Analytics
   ============================================================ */
let analyticsLoaded = false;
let producerStudioLoaded = false;
// Assigned inside DOMContentLoaded (it closes over the downloads-tab helpers),
// but declared here at module scope so the module-level activateTab() can call
// it — otherwise clicking the Downloads tab throws "loadStagedDownloads is not
// defined".
let loadStagedDownloads;
// Same reason as loadStagedDownloads above — the Downloads tab handler calls it
// from module scope, but it's defined inside DOMContentLoaded alongside the rest
// of the downloader UI.
let refreshDownloadQueue;
let loadWishList;          // and the same again

async function loadAnalytics() {
    const r = await api('/api/analytics?events=600');
    if (r.error) { toast(r.error, 'err'); return; }
    analyticsLoaded = true;
    renderAdvertMinutes(r.advert_minutes_by_hour || {});
    renderViolations(r.violations || []);
    renderPlayoutEvents(r.events || []);
    renderEnrichmentActions(r.enrichment_actions || []);
}

const _enrActionLabel = { thumbnail: '🖼 Thumbnail', breaks: '⏱ Break points', tags: '🏷 Tags', rating: '🔖 Rating' };
function renderEnrichmentActions(actions) {
    const tbody = document.getElementById('enrichmentActionsBody');
    if (!actions.length) { tbody.innerHTML = '<tr><td colspan="5" class="empty">Nothing yet</td></tr>'; return; }
    tbody.innerHTML = actions.map(a => `
        <tr>
            <td class="mono">${new Date(a.ts * 1000).toLocaleString()}</td>
            <td>${_enrActionLabel[a.action] || a.action}</td>
            <td class="muted">${a.source || ''}</td>
            <td>${a.item || ''}</td>
            <td class="muted">${a.detail || ''}</td>
        </tr>`).join('');
}

/* ---------- Producer studio init (runs when the Producer tab is opened) ---------- */
async function loadProducerStudio() {
    producerStudioLoaded = true;
    loadProducerTemplates();
    loadPrFonts();
    loadPrKinds();
    loadPrTokenHelp();
    updatePrCanvasBg();
    schedulePrPreview();
    wireShowreel();
}

// "Play everything I've made, so I can judge it." Cards render fresh on the way
// out, so a long reel takes a moment to start — say so rather than leaving a
// dead button, and name what actually went in, since a card that builds to
// nothing is exactly what the operator is here to find out about.
function wireShowreel() {
    const btn = document.getElementById('btnShowreel');
    if (!btn || btn.dataset.wired) return;
    btn.dataset.wired = '1';
    const status = document.getElementById('showreelStatus');
    btn.addEventListener('click', async () => {
        const cards = document.getElementById('reelCards')?.checked !== false;
        const sequences = document.getElementById('reelSequences')?.checked !== false;
        if (!cards && !sequences) { toast('Tick cards, sequences, or both', 'err'); return; }
        btn.disabled = true;
        const was = btn.textContent;
        btn.textContent = 'Building…';
        if (status) status.textContent = 'Rendering each card fresh — this can take a moment the first time.';
        try {
            const r = await api('/api/control/showreel', 'POST', { cards, sequences });
            if (!r || r.error) {
                toast((r && r.error) || 'Could not build the showreel', 'err');
                if (status) status.textContent = (r && r.error) || '';
                return;
            }
            const reel = r.reel || {};
            const made = reel.made || [];
            const nCards = made.filter(m => m.kind === 'card').length;
            const nSeqs = made.filter(m => m.kind === 'sequence').length;
            toast(`Showreel on air — ${nCards} card(s), ${nSeqs} sequence(s)`, 'ok');
            const skipped = reel.skipped || [];
            if (status) {
                status.textContent = `${reel.clips} clip(s) playing, then back to the schedule.`
                    + (skipped.length ? `  Skipped: ${skipped.map(s => `${s.name} (${s.why})`).join(', ')}` : '');
            }
        } finally {
            btn.disabled = false;
            btn.textContent = was;
        }
    });
}

// The {token} reference, built from producer.TOKENS so the list can never drift
// from what the renderer actually resolves. Clicking a code drops it into the
// text box at the cursor — quicker, and it can't be mistyped.
async function loadPrTokenHelp() {
    const box = document.getElementById('prTokenHelp');
    const toggle = document.getElementById('prTokenHelpToggle');
    if (!box || !toggle || box.dataset.loaded) return;
    const r = await api('/api/producer/tokens');
    const tokens = (r && r.tokens) || [];
    if (!tokens.length) return;
    const byKind = (r && r.by_kind) || {};
    const universal = (r && r.universal) || [];
    const esc = (s) => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
    // Which card types actually supply each code. Without this the list reads
    // as "here are 28 codes, use any of them", and the ones a given card is
    // never given go to air as raw text.
    const suppliedBy = (name) => {
        if (universal.includes(name)) return 'any card';
        const ks = Object.keys(byKind).filter(k => (byKind[k].fills || []).includes(name));
        return ks.length ? ks.map(k => PR_KIND_SHORT[k] || k).join(', ') : 'manual cards only';
    };
    box.innerHTML = `<p class="hint" style="margin-bottom:6px">A code the card isn't given is
        <strong>not</strong> hidden — it goes on screen as the literal text. The preview fills
        every code from examples, so check the "supplied to" column against the card types you
        ticked above.</p>
        <table class="lib-table" style="font-size:.82rem">
        <thead><tr><th style="width:130px">Code</th><th>What it becomes</th>
            <th style="width:150px">Example</th><th style="width:160px">Supplied to</th></tr></thead>
        <tbody>${tokens.map(t => `
            <tr>
                <td><a href="#" class="mono" data-pr-token="${esc(t.name)}" title="Insert into the text box">{${esc(t.name)}}</a></td>
                <td class="muted">${esc(t.desc)}</td>
                <td class="muted">${esc(t.sample)}</td>
                <td class="pr-token-kinds">${esc(suppliedBy(t.name))}</td>
            </tr>`).join('')}</tbody></table>`;
    box.dataset.loaded = '1';
    box.querySelectorAll('[data-pr-token]').forEach(a => {
        a.addEventListener('click', (e) => {
            e.preventDefault();
            const ta = document.getElementById('prEditText');
            if (!ta) return;
            const tok = `{${a.dataset.prToken}}`;
            const at = ta.selectionStart ?? ta.value.length;
            ta.value = ta.value.slice(0, at) + tok + ta.value.slice(ta.selectionEnd ?? at);
            ta.selectionStart = ta.selectionEnd = at + tok.length;
            ta.dispatchEvent(new Event('input', { bubbles: true }));
            ta.focus();
        });
    });
    toggle.addEventListener('click', (e) => {
        e.preventDefault();
        const open = box.style.display === 'none';
        box.style.display = open ? '' : 'none';
        toggle.textContent = open ? 'Hide codes ▴' : 'Show all codes ▾';
    });
}

// Populate the aston "Banner design" picker: built-in default + every saved
// Producer template. Returns the loaded list so callers can chain a value-set.
async function loadAstonTemplateOptions() {
    const sel = document.getElementById('astonTemplate');
    const current = sel.value;
    const r = await api('/api/producer');
    const items = (r && r.templates) || [];
    sel.innerHTML = '<option value="">Built-in default</option>'
        + items.map(t => `<option value="${t.id}">${t.name}</option>`).join('');
    sel.value = current;   // keep whatever was selected, if it still exists
    return items;
}

/* ---------- Producer: drag-and-resize layout canvas ----------
   Every element is a bounding box {id, type, x_frac, y_frac, w_frac, h_frac,
   ...type fields}, all fractions (0-1) of the 1280x720 canvas, anchored at
   the TOP-LEFT corner — free to drag (move) and resize (corner handle).
   The interactive canvas is a lightweight CSS approximation; the preview
   pane alongside it is the exact PIL-rendered frame (see refreshPrPreview),
   fetched from the same renderer the final clip uses. */
const PR_CANVAS_W = 1280, PR_CANVAS_H = 720;
const PR_MIN_FRAC = 0.03;

let prElements = [];
let editingTplId = null;   // non-null while editing an existing producer template
let prBackground = { type: 'house', frame: true, frame_color: '#f0a830', direction: 'vertical' };
let prSelectedId = null;
let prNextId = 1;
let prDrag = null;       // {id, mode:'move'|'resize', offX, offY, startW, startH, startXf, startYf}
let prFonts = [];
let prPreviewTimer = null;
let prFontsLoaded = false;

const PR_ICON = { text: '📝', image: '🖼', logo: '🏷', rect: '▭', clock: '🕐', countdown: '⏳' };
const PR_TYPE_LABEL = { text: 'Text', image: 'Image zone', logo: 'Station logo', rect: 'Panel / shape', clock: 'Clock', countdown: 'Countdown' };

const PR_SOURCE_LABEL = { poster: 'Auto: Programme poster', weather_map: 'Auto: Weather map',
                          station_logo: 'Auto: Station logo' };

function prElementLabel(el) {
    if (el.type === 'text') return el.text || 'Text area';
    if (el.type === 'countdown') return (el.text || '{count}').replace('{count}', '4:32').replace('{at}', '7.30');
    if (el.type === 'image') {
        if (el.source && el.source !== 'static') return PR_SOURCE_LABEL[el.source] || el.source;
        return el.image_path ? el.image_path.split('/').pop() : 'Image zone (empty)';
    }
    if (el.type === 'logo') return el.image_path ? el.image_path.split('/').pop() : 'Station logo (default)';
    return PR_TYPE_LABEL[el.type] || el.type;
}

function prDefaultsFor(type) {
    const n = prElements.filter(e => e.type === type).length;
    const cascade = (n % 5) * 0.02;
    if (type === 'text') return { x_frac: 0.15 + cascade, y_frac: 0.15 + cascade, w_frac: 0.7, h_frac: 0.18,
        text: 'CAPTION', font_file: 'fonts/Courier-Bold.ttf', font_size: 42, color: '#f5f0e1',
        align: 'center', valign: 'middle' };
    if (type === 'image') return { x_frac: 0.3 + cascade, y_frac: 0.28 + cascade, w_frac: 0.4, h_frac: 0.4,
        image_path: '', fit: 'contain', source: 'static', fade_edge: 'none', fade_amount: 0.35 };
    if (type === 'logo') return { x_frac: 0.06 + cascade, y_frac: 0.06 + cascade, w_frac: 0.16, h_frac: 0.14,
        image_path: '', fit: 'contain' };
    if (type === 'rect') return { x_frac: 0.25 + cascade, y_frac: 0.25 + cascade, w_frac: 0.5, h_frac: 0.3,
        fill_color: '#0a1420', opacity: 1, border_color: '#f0a830', border_width: 4, radius: 12 };
    if (type === 'clock') return { x_frac: 0.7 + cascade, y_frac: 0.6 + cascade,
        w_frac: 180 / PR_CANVAS_W, h_frac: 180 / PR_CANVAS_H, color: '#f5f0e1' };
    if (type === 'countdown') return { x_frac: 0.3 + cascade, y_frac: 0.7 + cascade, w_frac: 0.4, h_frac: 0.16, text: '{count}', waiting: 'SHORTLY',
        font_file: 'fonts/FiraSansCondensed-Bold.ttf', font_size: 72, color: '#f0a830', align: 'center', valign: 'middle' };
    return { x_frac: 0.4, y_frac: 0.4, w_frac: 0.2, h_frac: 0.2 };
}

function renderPrCanvas() {
    const canvas = document.getElementById('prCanvas');
    canvas.innerHTML = prElements.map(el => `
        <div class="pr-element${el.id === prSelectedId ? ' selected' : ''}"
             data-pr-el="${el.id}"
             style="left:${(el.x_frac * 100).toFixed(2)}%;top:${(el.y_frac * 100).toFixed(2)}%;
                    width:${(el.w_frac * 100).toFixed(2)}%;height:${(el.h_frac * 100).toFixed(2)}%">
            <span class="pr-label">${PR_ICON[el.type] || ''} ${prElementLabel(el)}</span>
            ${el.id === prSelectedId ? '<div class="pr-resize-handle" data-pr-resize="' + el.id + '"></div>' : ''}
        </div>`).join('');
}

function renderPrElementList() {
    // Every path that changes an element ends here, so it is the one place
    // that catches a token typed, pasted, edited or deleted.
    if (typeof prCheckTokens === 'function') prCheckTokens();
    const list = document.getElementById('prElementList');
    if (!prElements.length) { list.innerHTML = ''; return; }
    list.innerHTML = prElements.map((el, i) => `
        <div class="pr-el-row${el.id === prSelectedId ? ' selected' : ''}" data-pr-row="${el.id}">
            <span>${PR_ICON[el.type] || ''}</span>
            <span style="flex:1">${prElementLabel(el)}</span>
            <span class="pr-el-type">${PR_TYPE_LABEL[el.type] || el.type} · layer ${i + 1}/${prElements.length}</span>
        </div>`).join('');
}

function addPrElement(type) {
    const el = Object.assign({ id: prNextId++, type }, prDefaultsFor(type));
    prElements.push(el);
    renderPrCanvas();
    renderPrElementList();
    selectPrElement(el.id);
    schedulePrPreview();
}

function selectPrElement(id) {
    prSelectedId = id;
    const el = prElements.find(e => e.id === id);
    const editor = document.getElementById('prElementEditor');
    if (!el) { editor.style.display = 'none'; renderPrCanvas(); renderPrElementList(); return; }
    editor.style.display = '';
    const show = (fieldId, on) => { document.getElementById(fieldId).style.display = on ? '' : 'none'; };
    const isCount = el.type === 'countdown', isText = el.type === 'text' || isCount, isImageLike = el.type === 'image' || el.type === 'logo', isRect = el.type === 'rect', isClock = el.type === 'clock';
    const isAutoSourced = el.type === 'image' && el.source && el.source !== 'static';
    show('prEditTextField', isText);
    show('prEditWaitingField', isCount);
    show('prEditFontFamilyField', isText);
    show('prEditFontSizeField', isText);
    show('prEditColorField', isText || isClock);
    show('prEditAlignField', isText);
    show('prEditValignField', isText);
    show('prEditSourceField', el.type === 'image');
    show('prEditImageField', isImageLike && !isAutoSourced);
    show('prEditWeatherDayField', el.type === 'image' && el.source === 'weather_symbol');
    show('prEditFitField', isImageLike);
    show('prEditFadeEdgeField', el.type === 'image');
    show('prEditFadeAmountField', el.type === 'image' && el.fade_edge && el.fade_edge !== 'none');
    show('prEditFillField', isRect);
    show('prEditOpacityField', isRect);
    show('prEditBorderField', isRect);
    show('prEditBorderWidthField', isRect);
    show('prEditRadiusField', isRect);
    show('prEditClockSecondsField', isClock);
    show('prEditFaceField', isClock);
    show('prEditShapeField', isRect);
    show('prEditClockGapField', isRect);
    show('prEditClockGapSizeField', isRect && !!el.clock_gap);

    if (isText) {
        document.getElementById('prEditText').value = el.text || '';
        document.getElementById('prEditWaiting').value = el.waiting ?? 'SHORTLY';
        document.getElementById('prEditFontFamily').value = el.font_file || 'fonts/Courier-Bold.ttf';
        document.getElementById('prEditFontSize').value = el.font_size || 42;
        document.getElementById('prEditColor').value = el.color || '#f5f0e1';
        document.getElementById('prEditAlign').value = el.align || 'center';
        document.getElementById('prEditValign').value = el.valign || 'middle';
    } else if (isImageLike) {
        if (el.type === 'image') {
            document.getElementById('prEditSource').value = el.source || 'static';
            document.getElementById('prEditWeatherDay').value = el.weather_day || 'now';
            document.getElementById('prEditFadeEdge').value = el.fade_edge || 'none';
            document.getElementById('prEditFadeAmount').value = el.fade_amount ?? 0.35;
        }
        document.getElementById('prEditImagePath').value = el.image_path || '';
        document.getElementById('prEditFit').value = el.fit || 'contain';
        renderPrUploadedImages();
    } else if (isRect) {
        document.getElementById('prEditFillOn').checked = !!el.fill_color;
        document.getElementById('prEditFill').value = el.fill_color || '#0a1420';
        document.getElementById('prEditOpacity').value = el.opacity ?? 1;
        document.getElementById('prEditBorderOn').checked = !!el.border_color;
        document.getElementById('prEditBorder').value = el.border_color || '#f0a830';
        document.getElementById('prEditBorderWidth').value = el.border_width ?? 4;
        document.getElementById('prEditRadius').value = el.radius ?? 12;
        document.getElementById('prEditShape').value = el.shape || '';
        document.getElementById('prEditClockGap').checked = !!el.clock_gap;
        document.getElementById('prEditClockGapSize').value = el.clock_gap_size ?? 1;
    } else if (isClock) {
        document.getElementById('prEditColor').value = el.color || '#f5f0e1';
        document.getElementById('prEditClockSeconds').checked = !!el.show_seconds;
        document.getElementById('prEditFace').value = el.face || 'regional';
    }
    renderPrCanvas();
    renderPrElementList();
}

function updateSelectedPrElement() {
    const el = prElements.find(e => e.id === prSelectedId);
    if (!el) return;
    if (el.type === 'text' || el.type === 'countdown') {
        el.text = document.getElementById('prEditText').value;
        if (el.type === 'countdown') el.waiting = document.getElementById('prEditWaiting').value;
        el.font_file = document.getElementById('prEditFontFamily').value;
        el.font_size = +document.getElementById('prEditFontSize').value;
        el.color = document.getElementById('prEditColor').value;
        el.align = document.getElementById('prEditAlign').value;
        el.valign = document.getElementById('prEditValign').value;
    } else if (el.type === 'image' || el.type === 'logo') {
        if (el.type === 'image') {
            el.source = document.getElementById('prEditSource').value;
            el.weather_day = document.getElementById('prEditWeatherDay').value;
            el.fade_edge = document.getElementById('prEditFadeEdge').value;
            el.fade_amount = +document.getElementById('prEditFadeAmount').value;
        }
        el.image_path = document.getElementById('prEditImagePath').value;
        el.fit = document.getElementById('prEditFit').value;
    } else if (el.type === 'rect') {
        el.fill_color = document.getElementById('prEditFillOn').checked ? document.getElementById('prEditFill').value : null;
        el.opacity = +document.getElementById('prEditOpacity').value;
        el.border_color = document.getElementById('prEditBorderOn').checked ? document.getElementById('prEditBorder').value : null;
        el.border_width = +document.getElementById('prEditBorderWidth').value;
        el.radius = +document.getElementById('prEditRadius').value;
        el.shape = document.getElementById('prEditShape').value;
        el.clock_gap = document.getElementById('prEditClockGap').checked;
        el.clock_gap_size = +document.getElementById('prEditClockGapSize').value || 1;
        document.getElementById('prEditClockGapSizeField').style.display = el.clock_gap ? '' : 'none';
    } else if (el.type === 'clock') {
        el.color = document.getElementById('prEditColor').value;
        el.show_seconds = document.getElementById('prEditClockSeconds').checked;
        el.face = document.getElementById('prEditFace').value;
    }
    renderPrCanvas();
    renderPrElementList();
    schedulePrPreview();
}

function prCollectElements() {
    return prElements.map(({ id, ...rest }) => rest);
}

async function loadPrFonts() {
    if (prFontsLoaded) return;
    prFontsLoaded = true;
    const r = await api('/api/producer/fonts');
    prFonts = (r && r.fonts) || [];
    const sel = document.getElementById('prEditFontFamily');
    sel.innerHTML = prFonts.map(f => `<option value="${f.path}">${f.name}</option>`).join('')
        || '<option value="fonts/Courier-Bold.ttf">Courier-Bold</option>';
}

let prKindsLoaded = false;
// Which tokens fill for which card type, from producer.KIND_CONTEXT_KEYS —
// see prCheckTokens for why the editor needs to know.
let prTokenFills = {};      // kind -> {fills:[], never:[]}
let prTokenDesc = {};       // token -> description, for the warning text

async function loadPrKinds() {
    if (prKindsLoaded) return;
    prKindsLoaded = true;
    const r = await api('/api/producer/kinds');
    const kinds = (r && r.kinds) || [];
    // Pills rather than a row of loose checkboxes: a card can serve several
    // roles at once (the "Break and Coming up" design is both a break card and
    // a promo), so this stays multi-select — it just reads as one control.
    document.getElementById('prKindsList').innerHTML = kinds.map(k => `
        <button type="button" class="pr-kind-pill" data-kind="${k.value}" aria-pressed="false"
                title="${esc(k.label)}">${esc(k.label)}</button>`).join('');
    document.querySelectorAll('.pr-kind-pill').forEach(b => {
        b.addEventListener('click', () => {
            const on = b.classList.toggle('is-on');
            b.setAttribute('aria-pressed', on ? 'true' : 'false');
            prCheckTokens();
            prSyncOptionsUI();
        });
    });
    const t = await api('/api/producer/tokens');
    prTokenFills = (t && t.by_kind) || {};
    (t && t.tokens || []).forEach(x => { prTokenDesc[x.name] = x.desc; });
    prCheckTokens();
}

// Per-design options (2026-12-03): the outlook range for the weather outlook
// card, and the transition between cards for promo/line-up runs.
function prSyncOptionsUI() {
    const k = prCollectKinds();
    document.getElementById('prOutlookOpts').style.display = k.includes('weather_5day') ? '' : 'none';
    document.getElementById('prTransitionOpts').style.display = k.includes('promo') ? '' : 'none';
}
function prSetOptions(o) {
    o = o || {};
    const ol = o.outlook || { ranges: ['five'], mode: 'fixed' };
    document.querySelectorAll('.pr-ol-range').forEach(c => { c.checked = (ol.ranges || []).includes(c.value); });
    document.getElementById('prOlMode').value = ol.mode === 'vary' ? 'vary' : 'fixed';
    const tr = o.transition || {};
    document.getElementById('prTrType').value = tr.type || 'fade';
    document.getElementById('prTrSecs').value = tr.seconds || 0.6;
    prSyncOptionsUI();
}
function prCollectOptions() {
    const k = prCollectKinds(), o = {};
    if (k.includes('weather_5day')) {
        o.outlook = {
            ranges: Array.from(document.querySelectorAll('.pr-ol-range:checked')).map(c => c.value),
            mode: document.getElementById('prOlMode').value,
        };
    }
    if (k.includes('promo')) {
        o.transition = { type: document.getElementById('prTrType').value,
                         seconds: +document.getElementById('prTrSecs').value || 0.6 };
    }
    return o;
}

function prCollectKinds() {
    return Array.from(document.querySelectorAll('.pr-kind-pill.is-on')).map(el => el.dataset.kind);
}

function prSetKinds(kinds) {
    document.querySelectorAll('.pr-kind-pill').forEach(b => {
        const on = (kinds || []).includes(b.dataset.kind);
        b.classList.toggle('is-on', on);
        b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    prCheckTokens();
}

// Warn about {tokens} this card will never be given.
//
// Two things make this necessary rather than nice. A token with nothing behind
// it is not blanked — the literal "{time}" goes out on screen. And the live
// preview fills EVERY token from sample values, so the design looks right
// while you build it and is wrong only on air. Reported after a break card
// carried {time}.
function prCheckTokens() {
    const box = document.getElementById('prTokenWarn');
    if (!box) return;
    const kinds = prCollectKinds();
    const used = new Set();
    (prElements || []).forEach(el => {
        const s = `${el.text || ''}`;
        (s.match(/\{(\w+)\}/g) || []).forEach(m => used.add(m.slice(1, -1)));
    });
    if (!kinds.length || !used.size) {
        // Manual-only cards are filled by whoever cuts them, so there is no
        // "wrong" token to warn about.
        box.style.display = 'none';
        return;
    }
    const problems = [];
    used.forEach(tok => {
        const bad = kinds.filter(k => (prTokenFills[k]?.never || []).includes(tok));
        if (bad.length) problems.push({ tok, bad });
    });
    if (!problems.length) { box.style.display = 'none'; return; }
    box.style.display = '';
    box.innerHTML = `<strong>⚠ These will show as raw text on air:</strong><ul style="margin:4px 0 0 18px">`
        + problems.map(p => {
            const names = p.bad.map(k => (PR_KIND_SHORT[k] || k)).join(', ');
            return `<li><code>{${esc(p.tok)}}</code> — not given to ${esc(names)} cards`
                 + (prTokenDesc[p.tok] ? `. <span class="hint-inline">${esc(prTokenDesc[p.tok])}</span>` : '')
                 + `</li>`;
        }).join('')
        + `</ul><div class="hint" style="margin-top:4px">The preview above fills every token from
           examples, so this will look fine while you design it. Remove the token, or untick the
           card type that doesn't supply it.</div>`;
}

const PR_KIND_SHORT = {
    break_cap: 'break', promo: 'coming-up-next', weather: 'weather',
    weather_map: 'weather map', weather_5day: 'five-day', testcard: 'test card',
    startup: 'start-up', clock: 'clock', holder: 'holder', catchup: 'catch-up',
    promo_strap: 'promo strap', promo_lineup: 'evening line-up', film_window: 'film in a window', startup_more: 'start-up card', standby: 'standby',
};

// Push the current prBackground object back into every background input and
// toggle the same field visibilities the prBgType/prBgFrame change handlers
// do — used when loading a template in for editing (the fiddly bit centralised).
function syncPrBgUI() {
    const bg = prBackground || {};
    const type = bg.type || 'house';
    document.getElementById('prBgType').value = type;
    document.getElementById('prBgFit').value = bg.fit || 'cover';
    document.getElementById('prBgColor1').value = bg.color1 || '#0a1420';
    document.getElementById('prBgColor2').value = bg.color2 || '#142842';
    document.getElementById('prBgDirection').value = bg.direction || 'vertical';
    document.getElementById('prBgImagePath').value = bg.image_path || '';
    const frameOn = bg.frame !== false;
    document.getElementById('prBgFrame').checked = frameOn;
    document.getElementById('prBgFrameColor').value = bg.frame_color || '#f0a830';
    const show = (id, on) => { document.getElementById(id).style.display = on ? '' : 'none'; };
    show('prBgFitField', type === 'image');
    show('prBgImageField', type === 'image');
    show('prBgColor1Field', type === 'color');
    show('prBgColor2Field', type === 'color');
    show('prBgDirectionField', type === 'color');
    show('prBgFrameField', type !== 'transparent');
    show('prBgFrameColorField', type !== 'transparent' && frameOn);
    updatePrCheckerBg();
}

function updatePrCanvasBg() {
    const canvas = document.getElementById('prCanvas');
    if (prBackground.type === 'color') {
        canvas.style.background = `linear-gradient(180deg, ${prBackground.color1 || '#0a1420'}, ${prBackground.color2 || prBackground.color1 || '#0a1420'})`;
    } else {
        canvas.style.background = '';  // falls back to the house-style CSS gradient, or the checker (below) for transparent
    }
    updatePrCheckerBg();
}

// Toggle the checkerboard backdrop (canvas + rendered preview) on/off with
// the "transparent" background type — the only type where it's meaningful.
function updatePrCheckerBg() {
    const on = prBackground.type === 'transparent';
    document.getElementById('prCanvas').classList.toggle('pr-checker-bg', on);
    document.getElementById('prPreviewImg').classList.toggle('pr-checker-bg', on);
}

function schedulePrPreview() {
    clearTimeout(prPreviewTimer);
    document.getElementById('prPreviewSpinner').style.display = '';
    prPreviewTimer = setTimeout(refreshPrPreview, 350);
}

async function refreshPrPreview() {
    const spinner = document.getElementById('prPreviewSpinner');
    try {
        const resp = await fetch('/api/producer/preview', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ background: prBackground, elements: prCollectElements() }),
        });
        spinner.style.display = 'none';
        if (!resp.ok) return;
        const blob = await resp.blob();
        const img = document.getElementById('prPreviewImg');
        const prevUrl = img.dataset.prevUrl;
        img.src = URL.createObjectURL(blob);
        img.dataset.prevUrl = img.src;
        if (prevUrl) URL.revokeObjectURL(prevUrl);
    } catch (e) {
        spinner.style.display = 'none';
    }
}

const _producerKindLabel = { text: 'Text', image: 'Image', logo: 'Logo', rect: 'Panel', clock: 'Clock' };
const _producerCardKindBadge = { break_cap: 'Break', promo: 'Now & next', weather: 'Weather', testcard: 'Test card', startup: 'Start-up', clock: 'Clock', holder: 'Holder', catchup: 'Catch-up' };
function renderProducerTable(templates) {
    const tbody = document.getElementById('producerBody');
    if (!templates.length) { tbody.innerHTML = '<tr><td colspan="6" class="empty">None saved yet</td></tr>'; return; }
    tbody.innerHTML = templates.map(t => `
        <tr>
            <td>${t.id ? `<img src="/api/producer/${t.id}/thumbnail" style="width:64px;aspect-ratio:16/9;object-fit:cover;border-radius:4px" loading="lazy" onerror="this.style.display='none'">` : ''}</td>
            <td class="lib-title">${t.name}</td>
            <td class="muted">${(t.elements || []).map(e => _producerKindLabel[e.type] || e.type).join(', ')}</td>
            <td class="muted">${(t.kinds || []).length ? (t.kinds || []).map(k => _producerCardKindBadge[k] || k).join(', ') : '<span class="hint-inline">manual only</span>'}</td>
            <td class="mono">${t.hold_seconds > 0 ? t.hold_seconds.toFixed(1) + 's' : '∞'}</td>
            <td>
                <button class="btn btn-ghost btn-sm" data-pt-preview="${t.id}">Preview</button>
                <button class="btn btn-primary btn-sm" data-pt-air="${t.id}">📡 Air</button>
                <button class="btn btn-ghost btn-sm" data-pt-edit="${t.id}">✏️ Edit</button>
                <button class="btn btn-danger btn-sm" data-pt-del="${t.id}">✕</button>
            </td>
        </tr>`).join('');
}

async function loadProducerTemplates() {
    const r = await api('/api/producer');
    producerTemplates = (r && r.templates) || [];  // also feeds seqStepLabel's producer lookup
    renderProducerTable(producerTemplates);
    renderSavedSeqList();       // which names the cards in each
}

// Load a saved template back into the design studio for editing. Elements get
// fresh client-side ids (selection/z-order machinery keys off them); saving
// PUTs to the same template id so junction designations + Control Desk survive.
async function loadTemplateForEdit(t) {
    editingTplId = t.id;
    document.getElementById('prName').value = t.name || '';
    document.getElementById('prHoldSeconds').value = t.hold_seconds ?? 5;
    prBackground = Object.assign({ type: 'house' }, t.background || {});
    syncPrBgUI();
    prElements = (t.elements || []).map(e => Object.assign({ id: prNextId++ }, e));
    prSelectedId = null;
    document.getElementById('prElementEditor').style.display = 'none';
    await loadPrKinds();  // ensure the kind checkboxes exist before ticking them
    const kinds = t.kinds || [];
    prSetKinds(kinds);
    prSetOptions(t.options);
    updatePrCanvasBg();
    renderPrCanvas();
    renderPrElementList();
    schedulePrPreview();
    document.getElementById('btnPrSave').textContent = '🎬 Save changes';
    const note = document.getElementById('prEditNote');
    note.style.display = '';
    note.innerHTML = `Editing <strong>${t.name}</strong> — <a href="#" id="prEditCancel">start a new one</a>`;
    document.getElementById('prEditCancel').addEventListener('click', (ev) => { ev.preventDefault(); resetProducerForm(); });
    document.getElementById('producerStudio').classList.remove('collapsed');
}

function exitTplEdit() {
    editingTplId = null;
    document.getElementById('btnPrSave').textContent = '🎬 Generate & Save';
    document.getElementById('prEditNote').style.display = 'none';
}

// Clear the studio back to a blank new-template state (also leaves edit mode).
function resetProducerForm() {
    document.getElementById('prName').value = '';
    prSetKinds([]);
    prSetOptions({});
    prElements = [];
    prSelectedId = null;
    document.getElementById('prElementEditor').style.display = 'none';
    renderPrCanvas();
    renderPrElementList();
    schedulePrPreview();
    exitTplEdit();
}

function renderAdvertMinutes(byHour) {
    const tbody = document.getElementById('advertMinutesBody');
    const entries = Object.entries(byHour);
    if (!entries.length) { tbody.innerHTML = '<tr><td colspan="2" class="empty">No advert breaks logged yet</td></tr>'; return; }
    tbody.innerHTML = entries.map(([hour, mins]) => `
        <tr><td class="mono">${hour}</td><td>${mins.toFixed(1)}</td></tr>`).join('');
}

function renderViolations(list) {
    const tbody = document.getElementById('violationsBody');
    if (!list.length) { tbody.innerHTML = '<tr><td colspan="2" class="empty">No violations logged</td></tr>'; return; }
    tbody.innerHTML = list.map(line => {
        const m = line.match(/^(\S+)\s+(.*)$/);
        return `<tr><td class="mono">${m ? m[1] : ''}</td><td class="muted">${m ? m[2] : line}</td></tr>`;
    }).join('');
}

let lastPlayoutEvents = [];
// Switched-off state of as-run files, learnt as they are toggled here, so the
// button reads right without a Library lookup per row.
const asrunOff = {};
function renderPlayoutEvents(list) {
    lastPlayoutEvents = list;
    const tbody = document.getElementById('playoutEventsBody');
    // Voice-over lines have their own tab (On Air › Voice-over lines); here
    // they would only bury the programmes, so they are hidden unless asked for.
    if (!document.getElementById('asrunShowVo')?.checked) list = list.filter(e => e.kind !== 'vo');
    const where = document.getElementById('asrunWhere')?.value || '';
    if (where) list = list.filter(e => (e.context || '').startsWith(where));
    if (!list.length) { tbody.innerHTML = '<tr><td colspan="7" class="empty">Nothing logged yet</td></tr>'; return; }
    const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    tbody.innerHTML = list.map(e => {
        const ctx = e.context || '';
        const gap = ctx === 'gap fill';
        // On screen noticeably shorter than the file = cut short.
        const short = e.aired != null && e.duration && e.aired + 1.5 < e.duration;
        const len = e.aired != null && Math.abs(e.aired - (e.duration || 0)) > 1.5
            ? `${fmtDuration(e.aired)} <span class="${short ? 'cov-warn' : 'muted'}">of ${fmtDuration(e.duration || 0)}${short ? ' — cut short' : ''}</span>`
            : fmtDuration(e.duration || e.aired || 0);
        const title = e.path
            ? `<a class="rd-link" data-asrun-path="${esc(e.path)}" title="${esc(e.path)}">${esc(e.title || '')}</a>`
            : esc(e.title || '');
        const off = e.path && (e.path in asrunOff ? asrunOff[e.path] : !!e.disabled);
        const act = e.path
            ? `<button class="btn btn-ghost btn-sm" data-asrun-toggle="${esc(e.path)}">${off ? 'Switch on' : 'Switch off'}</button>`
            : '';
        return `<tr${gap ? ' class="asrun-gap"' : ''}>
            <td class="mono">${new Date(e.ts * 1000).toLocaleString()}</td>
            <td class="muted">${esc(cap(e.kind || ''))}</td>
            <td class="muted">${gap ? '<span class="cov-pill cov-st-warn">Gap fill</span>' : esc(ctx)}</td>
            <td class="lib-title">${title}${off ? ' <span class="badge">off</span>' : ''}</td>
            <td class="muted">${len}</td>
            <td class="muted">${e.text ? `"${esc(e.text)}"` : ''}</td>
            <td>${act}</td>
        </tr>`;
    }).join('');
}

document.getElementById('asrunWhere')?.addEventListener('change', () => renderPlayoutEvents(lastPlayoutEvents));
document.getElementById('playoutEventsBody')?.addEventListener('click', async (e) => {
    const link = e.target.closest('[data-asrun-path]');
    const tog = e.target.closest('[data-asrun-toggle]');
    if (!link && !tog) return;
    e.preventDefault();
    const path = (link || tog).dataset.asrunPath || (link || tog).dataset.asrunToggle;
    const r = await api(`/api/media/find?path=${encodeURIComponent(path)}`);
    if (!r || !r.item) { toast(r?.error || 'That file is no longer in the Library', 'info'); return; }
    if (link) { metadataModal(r.item); return; }
    // Do what the button SAID, not the opposite of whatever the file is now.
    const now = tog.textContent.trim() === 'Switch off';
    const s = await api(`/api/metadata/${encodeURIComponent(r.item.source)}`, 'POST', { path, disabled: now });
    if (!s || s.error) { toast((s && s.error) || 'Failed', 'err'); return; }
    asrunOff[path] = now;
    toast(now ? 'Switched off — it won’t be picked again' : 'Switched back on', 'ok');
    renderPlayoutEvents(lastPlayoutEvents);
});

document.getElementById('btnRefreshAnalytics')?.addEventListener('click', loadAnalytics);

/* ============================================================
   Auto-generate
   ============================================================ */
function syncRatios() {
    const ids = [['filmRatio','filmOut'],['programRatio','programOut']];
    let sum = 0;
    ids.forEach(([i,o]) => { const v = +document.getElementById(i).value; sum += v; document.getElementById(o).textContent = v + '%'; });
    const s = document.getElementById('ratioSum');
    s.textContent = sum + '%'; s.classList.toggle('bad', sum !== 100);
}

/* ---------- Programme genre mix (sub-split of the Programmes share) ---------- */
const GEN_GENRES = ['comedy', 'drama', 'documentary', 'fantasy', 'variety', 'crime', 'music', 'kids'];

function buildGenreSliders() {
    const el = document.getElementById('genreRatios');
    if (!el || el.children.length) return;   // once
    el.innerHTML = GEN_GENRES.map(g =>
        `<div class="ratio"><span>${cap(g)}</span><input type="range" class="genre-slider" data-genre="${g}" min="0" max="100" value="0"><output>0%</output></div>`).join('');
    el.querySelectorAll('.genre-slider').forEach(s => {
        s.addEventListener('input', () => {
            // interlock: the genre bars can never total more than 100%
            const others = [...document.querySelectorAll('.genre-slider')].filter(x => x !== s).reduce((a, x) => a + +x.value, 0);
            if (others + +s.value > 100) s.value = Math.max(0, 100 - others);
            syncGenres();
        });
        // Persist to the auto-generate config on release (merged, so the
        // nightly job picks up the genre mix too — same store as the hours).
        s.addEventListener('change', () => api('/api/auto-generate/config', 'POST', { genre_distribution: collectGenres() }));
    });
    syncGenres();
}

function syncGenres() {
    let sum = 0;
    document.querySelectorAll('.genre-slider').forEach(s => { sum += +s.value; if (s.nextElementSibling) s.nextElementSibling.textContent = s.value + '%'; });
    const badge = document.getElementById('genreSum');
    if (badge) { badge.textContent = sum === 0 ? 'off' : sum + '%'; badge.classList.toggle('bad', sum > 100); }
}

function collectGenres() {
    const out = {};
    document.querySelectorAll('.genre-slider').forEach(s => { const v = +s.value; if (v > 0) out[s.dataset.genre] = v / 100; });
    return out;
}

function loadGenres(gd) {
    buildGenreSliders();
    gd = gd || {};
    document.querySelectorAll('.genre-slider').forEach(s => { s.value = Math.round((gd[s.dataset.genre] || 0) * 100); });
    syncGenres();
}

/* ---------- Film genre mix (sub-split of the Films share) — same pattern as above ---------- */
const GEN_FILM_GENRES = ['action', 'comedy', 'horror', 'sci-fi', 'thriller', 'drama', 'fantasy', 'adventure'];

function buildFilmGenreSliders() {
    const el = document.getElementById('filmGenreRatios');
    if (!el || el.children.length) return;   // once
    el.innerHTML = GEN_FILM_GENRES.map(g =>
        `<div class="ratio"><span>${cap(g)}</span><input type="range" class="film-genre-slider" data-genre="${g}" min="0" max="100" value="0"><output>0%</output></div>`).join('');
    el.querySelectorAll('.film-genre-slider').forEach(s => {
        s.addEventListener('input', () => {
            // interlock: the film-genre bars can never total more than 100%
            const others = [...document.querySelectorAll('.film-genre-slider')].filter(x => x !== s).reduce((a, x) => a + +x.value, 0);
            if (others + +s.value > 100) s.value = Math.max(0, 100 - others);
            syncFilmGenres();
        });
        s.addEventListener('change', () => api('/api/auto-generate/config', 'POST', { film_genre_distribution: collectFilmGenres() }));
    });
    syncFilmGenres();
}

function syncFilmGenres() {
    let sum = 0;
    document.querySelectorAll('.film-genre-slider').forEach(s => { sum += +s.value; if (s.nextElementSibling) s.nextElementSibling.textContent = s.value + '%'; });
    const badge = document.getElementById('filmGenreSum');
    if (badge) { badge.textContent = sum === 0 ? 'off' : sum + '%'; badge.classList.toggle('bad', sum > 100); }
}

function collectFilmGenres() {
    const out = {};
    document.querySelectorAll('.film-genre-slider').forEach(s => { const v = +s.value; if (v > 0) out[s.dataset.genre] = v / 100; });
    return out;
}

function loadFilmGenres(gd) {
    buildFilmGenreSliders();
    gd = gd || {};
    document.querySelectorAll('.film-genre-slider').forEach(s => { s.value = Math.round((gd[s.dataset.genre] || 0) * 100); });
    syncFilmGenres();
}

/* ---------- Per-day broadcast hours ---------- */
const GEN_DAYS = ['monday','tuesday','wednesday','thursday','friday','saturday','sunday'];
// {monday:{start:7,end:24}, ...} — the single source of truth for the per-day
// hours table; persisted to the auto-generate config so it survives reloads.
let perDayHours = {};

function defaultPerDayHours(startH = 7, endH = 24) {
    const o = {};
    GEN_DAYS.forEach(d => { o[d] = { start: startH, end: endH }; });
    return o;
}

function renderPerDayHours() {
    const body = document.getElementById('perDayHoursBody');
    if (!body) return;
    body.innerHTML = GEN_DAYS.map(d => {
        const h = perDayHours[d] || { start: 7, end: 24 };
        return `<tr>
            <td>${cap(d)}</td>
            <td><input type="number" min="0" max="23" data-day="${d}" data-edge="start" value="${h.start}" style="width:70px"></td>
            <td><input type="number" min="1" max="24" data-day="${d}" data-edge="end" value="${h.end}" style="width:70px"></td>
        </tr>`;
    }).join('');
    body.querySelectorAll('input[data-day]').forEach(inp => {
        inp.addEventListener('change', onPerDayHourChange);
    });
}

async function onPerDayHourChange(e) {
    const day = e.target.dataset.day, edge = e.target.dataset.edge;
    let v = parseInt(e.target.value, 10);
    if (isNaN(v)) { v = edge === 'start' ? 7 : 24; e.target.value = v; }
    if (!perDayHours[day]) perDayHours[day] = { start: 7, end: 24 };
    perDayHours[day][edge] = v;
    await savePerDayHours();          // persist immediately so it survives reloads
    toast(`${cap(day)} hours saved`, 'info');
}

// Persist per-day hours (and a sensible default derived from Monday) to the
// auto-generate config — the same store the nightly job reads, so manual and
// automatic generation share one set of hours.
async function savePerDayHours() {
    const mon = perDayHours.monday || { start: 7, end: 24 };
    await api('/api/auto-generate/config', 'POST', {
        per_day_hours: perDayHours,
        start_hour: mon.start,
        end_hour: mon.end,
        copy_ready_only: document.getElementById('copyReadyOnly').checked,
        avoid_repeat_days: parseInt(document.getElementById('avoidRepeatDays').value, 10) || 0,
    });
}

async function generateSchedule() {
    const film = +document.getElementById('filmRatio').value / 100;
    const prog = +document.getElementById('programRatio').value / 100;
    if (Math.abs(film + prog - 1) > 0.01) { toast('Ratios must sum to 100%', 'err'); return; }
    const st = document.getElementById('generatorStatus');
    st.textContent = '⏳ Generating…';
    const mon = perDayHours.monday || { start: 7, end: 24 };
    const res = await api('/api/schedule/generate', 'POST', {
        per_day_hours: perDayHours,
        start_hour: mon.start, end_hour: mon.end,   // fallback for any missing day
        film_ratio: film, program_ratio: prog,
        genre_distribution: collectGenres(),
        film_genre_distribution: collectFilmGenres(),
        copy_ready_only: document.getElementById('copyReadyOnly').checked,
        avoid_repeat_days: parseInt(document.getElementById('avoidRepeatDays').value, 10) || 0,
    });
    // The week is now built by a background job on the Pi (rebuild_jobs.py):
    // this returns at once, rebuild_watch.js shows it running on every page,
    // and the review pops up wherever you are when it's done (2026-11-16).
    if (res.error) {
        st.textContent = '❌ ' + res.error; toast(res.error, 'err');
        window.RebuildWatch && window.RebuildWatch.refresh();
        return;
    }
    const who = (res.job && res.job.channel_name) || 'the schedule';
    st.textContent = `⏳ Rebuilding ${who} in the background — carry on; the new week pops up for review when it's ready.`;
    toast(`Rebuilding ${who} in the background`, 'info');
    window.RebuildWatch && window.RebuildWatch.refresh();
}

// A week accepted from the rebuild pop-up (rebuild_watch.js), on this page:
// show it if it's the channel this tab is looking at.
window.addEventListener('rebuild-saved', (e) => {
    const st = document.getElementById('generatorStatus');
    if (st) st.textContent = '✓ New week saved';
    toast('New week saved', 'ok');
    try { loadSchedule(); } catch (err) { /* not on a page with the grid */ }
});

/* ---------- Nightly auto-generate ---------- */
async function loadAutoGenerateConfig() {
    const c = await api('/api/auto-generate/config');
    if (!c || c.error) return;
    document.getElementById('autoGenerateEnabled').checked = !!c.enabled;
    // Seed the per-day hours table: start from the saved default window, then
    // apply any per-day overrides the config carries. Missing days inherit the
    // default so every weekday always shows a row.
    perDayHours = defaultPerDayHours(c.start_hour ?? 7, c.end_hour ?? 24);
    if (c.per_day_hours && typeof c.per_day_hours === 'object') {
        for (const [d, h] of Object.entries(c.per_day_hours)) {
            if (h && h.start != null && h.end != null) perDayHours[d] = { start: h.start, end: h.end };
        }
    }
    renderPerDayHours();
    document.getElementById('copyReadyOnly').checked = !!c.copy_ready_only;
    if (c.avoid_repeat_days !== undefined)
        document.getElementById('avoidRepeatDays').value = c.avoid_repeat_days;
    document.getElementById('modernFilmsFrom').value = c.modern_films_from || 0;
    document.getElementById('avoidOtherChannels').checked = !!c.avoid_other_channels;
    if (c.film_ratio != null) document.getElementById('filmRatio').value = Math.round(c.film_ratio * 100);
    if (c.program_ratio != null) document.getElementById('programRatio').value = Math.round(c.program_ratio * 100);
    syncRatios();
    loadGenres(c.genre_distribution);
    loadFilmGenres(c.film_genre_distribution);
    renderAutoGenerateStatus(c);
}

function renderAutoGenerateStatus(c) {
    const el = document.getElementById('autoGenerateStatus');
    if (!c.enabled) { el.textContent = ''; return; }
    el.textContent = c.last_run_date
        ? `Last ran ${c.last_run_date} — refreshed ${cap(c.last_run_day || '?')} (${c.last_run_status || '?'})`
        : 'Enabled — first run once tonight\'s listing has finished and tomorrow\'s is on air';
}

function showPreview(res) {
    openModal('tpl-preview-modal', (node, close) => {
        const c = node.querySelector('[data-role="content"]');
        let html = '<h4>Availability</h4><table>';
        for (const [s, n] of Object.entries(res.availability || {})) html += `<tr><td>${s}</td><td>${n} files</td></tr>`;
        html += '</table>';
        DAYS.forEach(day => {
            html += `<h4>${cap(day)}</h4><table>`;
            (generated[day] || []).forEach(p => html += `<tr><td>${p.time}</td><td>${p.type}</td><td>${p.title || ''}</td></tr>`);
            html += '</table>';
        });
        c.innerHTML = html;
        node.querySelector('[data-role="accept"]').addEventListener('click', async () => {
            const results = await Promise.all(DAYS.map(d => generated[d] ? api(`/api/schedule/${d}?weekly=1`, 'POST', { programs: generated[d] }) : Promise.resolve({})));
            if (results.some(r => r.error)) { toast('Some days failed to save', 'err'); return; }
            toast('Schedule saved', 'ok'); close(); await loadSchedule();
        });
    });
}

/* ============================================================
   Status, playback, clock
   ============================================================ */
function tickClock() {
    const now = new Date();
    document.getElementById('clock').textContent = now.toLocaleTimeString('en-GB');
    tickCountdowns();
}

// "Up Next" countdowns. Each upcoming programme gets its own live timer that
// ticks down every second. Deadlines are computed once per 5s status poll
// (from each slot's scheduled start, which the engine holds to) and then
// counted down client-side against Date.now() so they run smoothly instead of
// jumping in 5s steps. Works in direct mode too, where the engine sends no
// per-item seconds and the list comes from the EPG (which carries the times).
let upNextItems = [];   // [{time, title, deadline|null}] deadline = ms epoch of start
let nextBreakDeadline = null;   // ms epoch of the next commercial break, or null
let nextBreakOnNow = false;     // true when a break is estimated to be running right now
let nextResumeDeadline = null;  // ms epoch programme resumes, while a break is on now

// What's shown under the persistent programme title when the thing literally
// on screen isn't the programme itself — see current_program vs
// programme_context in refreshStatus().
const ON_AIR_BANNER_LABELS = {
    break: '📢 Commercial Break Running',
    continuity: '📢 Commercial Break Running',
    programme_junction: '🔀 Coming Up Next…',
    closedown: '🌙 Closedown',
    // Something is OVER the top of the scheduled programme — a tape, a Control
    // Desk clip, teletext, the guide. The title above is the slot the clock is
    // in (see DirectPlayout._programme_context); this says that is not what is
    // on the screen. Named where it is built, so it can say WHICH.
    hold: '⏸ Held — not what is on screen',
};

function _nowSecsIntoDay() {
    const d = new Date();
    return d.getHours() * 3600 + d.getMinutes() * 60 + d.getSeconds();
}

// ms-epoch deadline for a programme's start, or null if it can't be placed.
// Prefers the engine's own seconds-until, then the schedule's minutes-into-day,
// then a parsed "HH:MM"; a `fallbackSecs` (the current show's seconds_remaining)
// covers the very next item when nothing else is available.
function _itemDeadline(p, fallbackSecs) {
    let until = null;
    if (p.seconds_until != null) until = +p.seconds_until;
    else if (p.start_time_minutes != null) until = p.start_time_minutes * 60 - _nowSecsIntoDay();
    else if (typeof p.time === 'string' && /^\d{1,2}:\d{2}/.test(p.time)) {
        const [hh, mm] = p.time.split(':').map(Number);
        until = hh * 3600 + mm * 60 - _nowSecsIntoDay();
    } else if (fallbackSecs != null) until = fallbackSecs;
    if (until == null) return null;
    if (until < 0) until += 86400;  // wrapped past midnight
    return Date.now() + until * 1000;
}

function _fmtCountdown(sec) {
    sec = Math.max(0, sec);
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    const mm = String(m).padStart(2, '0'), ss = String(s).padStart(2, '0');
    return (h > 0 ? `${h}:${mm}:${ss}` : `${mm}:${ss}`);
}

function tickCountdowns() {
    // ONE countdown only: the header, ticking down to the next change (the
    // first upcoming item). The user doesn't want a countdown on every
    // upcoming programme — just "how long until the current thing ends".
    const head = document.getElementById('nextCountdown');
    if (head) {
        const d0 = upNextItems.length ? upNextItems[0].deadline : null;
        head.textContent = d0 != null ? 'in ' + _fmtCountdown(Math.round((d0 - Date.now()) / 1000)) : '';
    }
    const brk = document.getElementById('breakCountdown');
    const brkLine = document.getElementById('nextBreakLine');
    if (brk && brkLine) {
        if (nextBreakOnNow) {
            brkLine.style.display = '';
            brk.textContent = nextResumeDeadline != null
                ? '🔴 resuming in ' + _fmtCountdown(Math.round((nextResumeDeadline - Date.now()) / 1000))
                : '🔴 on now';
        } else if (nextBreakDeadline != null) {
            brkLine.style.display = '';
            brk.textContent = 'in ' + _fmtCountdown(Math.round((nextBreakDeadline - Date.now()) / 1000));
        } else {
            brkLine.style.display = 'none';
        }
    }
}

let lastPlayoutError = null;

// How many multi-episode files are waiting for a scan or a review. Shown on
// the Library tab because a proposal nobody looks at is worse than none: the
// file appears handled and quietly never airs.
// Counts behind Library's "Needs attention" strip, filled in by the loaders
// that already fetch them (episode badge poll, loadLeaders, loadTranscode).
const attention = { episodes: 0, episodesAll: null, leaders: null, inserted: null, convert: 0 };

async function refreshEpisodeBadge() {
    const el = document.getElementById('episodeBadge');
    if (!el) return;
    try {
        const r = await api('/api/episodes/pending');
        const c = (r && r.counts) || {};
        const n = (c.needs_scan || 0) + (c.proposed || 0);
        attention.episodes = c.proposed || 0;
        attention.episodesAll = n;
        renderNeedsAttention();
        el.hidden = !n;
        el.textContent = n || '';
        el.title = n ? `${c.proposed || 0} waiting to be reviewed, ${c.needs_scan || 0} not yet scanned `
                       + '— click to open the review queue'
                     : '';
    } catch (e) { /* the badge is never worth an error */ }
}

// Which sources the banner is currently showing, so a steady fault doesn't
// rebuild the DOM (or re-toast) on every poll.
let deadSourceNames = '';

function renderDeadSources(dead) {
    const el = document.getElementById('deadSourceBanner');
    if (!el) return;
    const list = Array.isArray(dead) ? dead : [];
    const key = list.map(d => d.name).join('|');
    if (key === deadSourceNames) return;
    deadSourceNames = key;
    el.hidden = !list.length;
    if (!list.length) { el.textContent = ''; return; }
    const names = list.map(d => d.name).join(', ');
    const plural = list.length > 1;
    el.innerHTML =
        `<span>⚠ Media source${plural ? 's' : ''} unreadable: <strong></strong></span>`
        + `<span class="dsb-paths"></span>`
        + `<span class="dsb-hint">Nothing can be scheduled or played from `
        + `${plural ? 'them' : 'it'} until the mount is back. Days built now will be `
        + `incomplete — check the NAS, then regenerate.</span>`;
    // textContent, not interpolation: a source name or path is operator input
    // and must never be able to inject markup into the page.
    el.querySelector('strong').textContent = names;
    el.querySelector('.dsb-paths').textContent = list.map(d => d.path).join('  ·  ');
}

async function refreshStatus() {
    const s = await api('/api/system-status');
    if (!s || s.error === undefined && s.stream === undefined) return;
    const live = s.stream && s.stream.running;   // the local TV output (direct player)
    const building = !!s.building;

    const pill = document.getElementById('onAirPill');
    if (building) { pill.textContent = '● STARTING'; pill.className = 'pill pill-live'; }
    else { pill.textContent = live ? '● ON AIR' : '● OFF AIR'; pill.className = 'pill ' + (live ? 'pill-live' : 'pill-idle'); }

    // Keep the EPG's "on air now" row tracking playout rather than only
    // updating when the schedule happens to re-render (day tab click, edit).
    // The engine's own answer for what is on screen arrives on this poll and
    // costs nothing to carry — it is recorded at loadfile time, not asked of
    // mpv here (see direct_playout.MpvIPC.loadfile).
    onAirFile = s.on_air_file || null;
    onAirProgramme = (s.programme_context && s.programme_context.title) || null;
    applyNowHighlight();

    // A media source the station cannot read — the cause behind compressed
    // listings, slack fill and an early closedown, and the thing that went
    // unseen for six days in November 2026. Stays up for as long as the fault
    // does; there is deliberately no dismiss.
    renderDeadSources(s.dead_sources);

    // surface a build error once
    if (s.error && !building && !live && s.error !== lastPlayoutError) { toast(s.error, 'err'); lastPlayoutError = s.error; }
    if (live) lastPlayoutError = null;

    // Control Desk "ON HOLD" banner — whatever's been cut to loops until
    // Return to Schedule (or another action) is pressed; make that state
    // impossible to miss regardless of which tab you're on.
    const holdCard = document.getElementById('cdReturnCard');
    if (holdCard) {
        holdCard.style.display = (live && s.held) ? '' : 'none';
        if (live && s.held && s.current_program) {
            document.getElementById('cdHoldWhat').textContent = s.current_program.title || '';
        }
    }

    const cp = document.getElementById('currentProgram');
    if (building) cp.innerHTML = '<p class="muted">⏳ Building today’s schedule…</p>';
    else {
        // programme_context is the programme this slot belongs to — it stays
        // put through the programme's OWN breaks/junctions. current_program
        // is whatever's literally on screen this second (which legitimately
        // becomes "break"/"continuity"/etc during one) — used here only to
        // decide whether to show a banner underneath, not as the title.
        const persistent = s.programme_context;
        const onScreen = s.current_program;
        if (persistent && persistent.title) {
            const meta = [persistent.time, (persistent.duration ? persistent.duration + 'min' : null), persistent.type].filter(Boolean).join(' · ');
            // Unscheduled slack fill is really on air but nothing listed it —
            // say so, rather than letting it read like a scheduled programme.
            const bannerText = persistent.unscheduled
                ? 'Unscheduled — filling a gap in the schedule'
                : (onScreen && onScreen.type === 'hold' && onScreen.title)
                    // Name what is over the top, so the card is not read as
                    // "this programme is on screen" while a tape is playing.
                    ? `⏸ ${cleanTitle(onScreen.title)} is on screen, over the schedule`
                    : (onScreen && ON_AIR_BANNER_LABELS[onScreen.type]);
            cp.innerHTML = `<div class="now-title">${cleanTitle(persistent.title) || cap(persistent.type || '')}</div><div class="now-meta">${meta}</div>`
                + (bannerText ? `<div class="now-banner" style="margin-top:5px;padding:3px 8px;background:var(--accent-soft,#eef2ff);color:var(--accent-d,#2540a8);border-radius:6px;font-size:.82em;font-weight:600;display:inline-block">${bannerText}</div>` : '');
        } else if (onScreen && !onScreen.error) {
            const meta = [onScreen.time, (onScreen.duration ? onScreen.duration + 'min' : null), onScreen.type].filter(Boolean).join(' · ');
            cp.innerHTML = `<div class="now-title">${cleanTitle(onScreen.title) || cap(onScreen.type || '')}</div><div class="now-meta">${meta}</div>`;
        } else cp.innerHTML = '<p class="muted">Idle</p>';
    }

    // Up next: engine's running order when on air, else the EPG.
    const nl = document.getElementById('nextPrograms');
    let upcoming = (live && s.up_next && s.up_next.length) ? s.up_next : null;
    if (!upcoming) { const next = await api('/api/next-programs?count=4'); upcoming = next.programs || []; }

    const secsRemaining = s.current_program && s.current_program.seconds_remaining;
    upNextItems = upcoming.map((p, i) => ({
        time: p.time, title: cleanTitle(p.title) || cap(p.type || ''),
        deadline: _itemDeadline(p, i === 0 ? secsRemaining : null),
    }));
    nl.innerHTML = upNextItems.length
        ? upNextItems.map((it) => `<li><span class="t">${it.time || '▸'}</span> ${it.title}</li>`).join('')
        : '<li class="muted">—</li>';

    const nb = await api('/api/next-break');
    nextBreakOnNow = !!(nb && nb.kind === 'now');
    nextBreakDeadline = (nb && nb.seconds_until != null && !nextBreakOnNow) ? Date.now() + nb.seconds_until * 1000 : null;
    nextResumeDeadline = (nextBreakOnNow && nb.resume_seconds_until != null) ? Date.now() + nb.resume_seconds_until * 1000 : null;
    tickCountdowns();
}

/* ============================================================
   Wiring
   ============================================================ */
/* ---------- Tab switching (also used to jump here from the sidebar) ---------- */
/* ---------- Collapsible cards ------------------------------------------------
   Every card inside a tab folds to just its heading, and a tab opens with them
   folded, so finding one section doesn't mean scrolling past all the others.
   Applies only to cards in a .panel — the sidebar's own cards (Control Desk,
   Teletext keypad) are always-on tools, not things to hunt through.
   Panel cards start folded, so a tab opens as a plain list of section names,
   except where a tab holds only one card: that one opens (see singleCardTab). */
function wireCollapsibleCards(root = document) {
    root.querySelectorAll('.panel .card').forEach(card => {
        if (card.dataset.collapsyWired) return;
        // A card that IS its tab (the teletext viewer/editor) never folds:
        // its "heading" is the switch between the two, not a title.
        if (card.hasAttribute('data-no-collapse')) return;
        // The heading to keep visible: a plain <h2>, or the .panel-head that
        // pairs one with a button. Must be a DIRECT child — a nested <h2> deeper
        // in the card is a subheading, not the card's own title.
        const head = card.querySelector(':scope > h2, :scope > .panel-head');
        if (!head) return;
        card.dataset.collapsyWired = '1';
        head.classList.add('collapsy');
        const caret = document.createElement('span');
        caret.className = 'collapsy-caret';
        caret.textContent = '▾';
        head.insertBefore(caret, head.firstChild);
        head.addEventListener('click', (e) => {
            // A .panel-head holds working controls (Refresh, etc.) — clicking
            // those must do their job, not fold the card away underneath them.
            if (e.target.closest('button, a, input, select, label') || card.parentElement.dataset.sections || card.parentElement.dataset.single) return;
            card.classList.toggle('collapsed');
        });
    });
}

function collapseCardsIn(panelName) {
    const panel = document.querySelector(`.panel[data-panel="${panelName}"]`);
    if (!panel) return;
    if (panel.sectionsOpen) { panel.sectionsOpen(); return; }       // guided.js shows one at a time
    panel.querySelectorAll(':scope > .card, :scope > * > .card').forEach(c => {
        if (c.dataset.collapsyWired) c.classList.add('collapsed');
    });
}

/* Which panels edit CHANNEL config rather than box-wide settings, and which
   file each one writes. Without this the tabs are silently scoped to whatever
   is on air: you could retune the Producer cards believing you were on Channel A and
   actually be editing Channel B. Panels not listed here (Library and Station
   groups, and On Air, which always follows the channel on air) are box-wide and
   get no banner — claiming they were per-channel would be worse than saying
   nothing. */
const CHANNEL_SCOPED_PANELS = {
    schedule:  ['schedule.json'],
    rundown:   ['schedule.json'],
    generate:  ['auto_generate_config.json'],
    regulars:  ['recurring_slots.json', 'seasons.json'],
    // Presentation: every tab here is this channel's own.
    junctions: ['saved_sequences.json'],
    breaks:    ['advert_rules.json'],
    announcer: ['voiceover_config.json', 'advert_rules.json'],
    trailers:  ['advert_rules.json'],
    branding:  ['graphics_config.json'],
    producer:  ['producer_templates.json'],
    // Format's Broadcast day card saves start-up/closedown into advert_rules.json.
    rules:     ['rules.json', 'dayparts.json', 'advert_rules.json'],
    teletext:  ['teletext_config.json'],
    news:      ['news_config.json'],
};

async function showChannelScopeBanner(panelName) {
    const panel = document.querySelector(`.panel[data-panel="${panelName}"]`);
    const files = CHANNEL_SCOPED_PANELS[panelName];
    if (!panel) return;
    let bar = panel.querySelector('.channel-scope');
    if (!files || channelList.length < 2) { if (bar) bar.remove(); return; }
    if (!bar) {
        bar = document.createElement('div');
        bar.className = 'channel-scope';
        panel.insertBefore(bar, panel.firstChild);
    }
    const edit = editedChannel();
    const me = channelList.find(c => c.number === edit);
    const r = await api(`/api/channels/config-status?number=${edit}`);
    const st = (r && r.config) ? r.config.filter(c => files.includes(c.file)) : [];
    const inherited = st.filter(c => !c.own);
    // SAY SOMETHING OR SAY NOTHING. Its threshold used to be "this station has
    // more than one channel", so the moment a second one existed it appeared on
    // every scoped tab — including the ordinary case, where you are editing the
    // channel that is on air and it owns its own settings, which is what anyone
    // would assume anyway. Reported as a blue bar turning up all over the UI
    // with no channel chosen at all, which is exactly when it is least useful.
    //
    // The two things worth interrupting for are: you are editing a channel that
    // is NOT on air, and a change here will FORK an inherited file. Neither is
    // guessable from the tab you are looking at; "this is normal" is.
    if (edit === currentChannel && !inherited.length) { bar.remove(); return; }
    bar.classList.toggle('is-offair', edit !== currentChannel);
    bar.innerHTML = `<span class="channel-no">${me ? me.number : '?'}</span>
        <span>Editing <strong>${esc(me ? me.name : 'this channel')}</strong>`
        // The banner has to name the channel it is ACTUALLY scoped to, not the
        // one on air: it used to read "Editing Channel A" on every tab whatever you
        // had open, which made it worse than no banner at all.
        + (edit !== currentChannel ? ` <em>(not on air)</em>` : '')
        + (inherited.length
            ? ` — still using the main station's ${inherited.map(c => esc(c.label.toLowerCase())).join(', ')},
                so changes here will fork a copy for this channel.`
            : ` — this channel's own settings.`)
        + `</span>`;
}

// Tabs that were renamed or folded into others by the 2026-12 layout change,
// so a stashed tab name or an old deep link still lands somewhere sensible.
const TAB_ALIASES = { controldesk: 'live', analytics: 'asrun' };
function resolveTab(name) { return TAB_ALIASES[name] || name; }

// Live now folds like every other tab (asked for 2026-12-16): it had grown to
// Quick Buttons, Cut to…, Subtitles and the review card, too long to scroll.
// Voice-over lines and What's covered stay open: their one card IS the tab.
const OPEN_CARD_TABS = new Set(['volines', 'coverage']);
// A tab with only one card opens it: folding the only thing on the page just
// adds a click (Junctions, Breaks, Switched off).
function singleCardTab(name) {
    const panel = document.querySelector(`.panel[data-panel="${name}"]`);
    return !!panel && panel.querySelectorAll(':scope > .card, :scope > * > .card').length === 1;
}

function activateTab(name) {
    name = resolveTab(name);
    document.querySelectorAll('.tab').forEach(t => t.classList.toggle('active', t.dataset.tab === name));
    document.querySelectorAll('.panel').forEach(p => p.classList.toggle('active', p.dataset.panel === name));
    showChannelScopeBanner(name);
    NewsPanel.close();
    LocalWriter.close();
    TeletextPanel.close();       // its viewer stops asking for pages; opened again below
    wireCollapsibleCards();      // panels built lazily still get wired
    if (!OPEN_CARD_TABS.has(name) && !singleCardTab(name)) collapseCardsIn(name);
    // Producer's loader also wires the showreel (now on Live) and fills the
    // card lists the Sequence Builder (now Junctions) picks from.
    if ((name === 'live' || name === 'junctions') && !producerStudioLoaded) loadProducerStudio();
    // Cards and sequences saved since the page opened belong in "Cut to…".
    if (name === 'live' && document.getElementById('cdButtonGrid')) loadControlButtons();
    if (name === 'library') { watchEditJobs(); loadInsertedBreaks(); }
    if (name === 'schedule') {
        applyNowHighlight(true);   // jump straight to the on-air item
    } else if (name === 'library' && !libraryItems.length && sources.length && currentLibrarySource) {
        loadLibrarySource(currentLibrarySource);
    } else if (name === 'library') {
        // Nothing is opened for you: Films alone is ~300 folders, and opening it
        // unasked filled the page before anything had been chosen (2026-12-15).
        renderLibrarySourceTabs();
        if (!currentLibrarySource) libraryPickPrompt();
    } else if (name === 'remotes' || name === 'security') {
        loadSecurityCard();
    } else if (name === 'media') {
        loadLineupGrid();   // the grid is about the channels, which change under it
    } else if ((name === 'rules' || name === 'regulars') && !rulesTabLoaded) {
        loadRulesTab();
    } else if (name === 'coverage') {
        loadCoverage(false);
    } else if (name === 'switchedoff') {
        loadSwitchedOff();
    } else if (name === 'asrun') {
        loadAnalytics();
    } else if (name === 'volines') {
        loadVoLinesTab();
    } else if (name === 'channels') {
        loadChannelChange();
        renderChannelsPage();
    } else if (name === 'branding' || name === 'producer') {
        if (!producerStudioLoaded) loadProducerStudio();     // identity, logo, banner and studio share a loader
        if (name === 'branding') loadPacks();
    } else if (name === 'teletext') {
        TeletextPanel.open();
    } else if (name === 'news') {
        NewsPanel.open();
    } else if (name === 'internet') {
        InternetTV.open();
    } else if (name === 'announcer') {
        LocalWriter.open();
    } else if (name === 'downloads') {
        loadStagedDownloads();
        loadWishList();
        refreshDownloadQueue();     // shows anything still queued/running from earlier
    } else if (name === 'enrichment') {
        loadEnrichmentPanel();
        loadInsertedBreaks();
        loadAnalytics();        // "Recent enrichment actions" lives on Processing now
    } else if (name === 'live') {
        loadControlButtons();   // refresh so new Producer cards / sequences show in the assign picker
    } else if (name === 'rundown') {
        // Always opens on what's on air now; pick another day from there.
        // (showRundownFor loads its own day straight after this.)
        loadRundown(broadcastToday());
    }
}

/* ============================================================
   Tab groups + Help — grouping is a DOM-only reshuffle (data-group on each
   .tab in the markup); activateTab() above still only matches data-tab/
   data-panel, so none of the panels' own JS needed to change for this.
   ============================================================ */
const GROUP_META = {
    onair: { desc: 'What is happening now, and what to do about it. Follows the channel on air.' },
    programming: { desc: 'What airs on this channel, and when. Format shapes the day, Days pins shows to it, Build makes the week, What’s covered checks it.' },
    presentation: { desc: 'How this channel looks and sounds around its programmes: its branding, cards, junctions, breaks, trailers, announcer and teletext.' },
    library: { desc: 'The files every channel shares: where they come from, what is known about them, and the background jobs that get them ready to air.' },
    station: { desc: 'The box itself, for every channel: channel list, picture and sound output, what viewers can call up, remotes, login and upkeep.' },
};
// Groups whose tabs are station-wide: the channel strip greys out there.
const STATION_WIDE_GROUPS = new Set(['library', 'station']);

// Each tab's chapter in the handbook (docs/help/, served at /help). The ❓ Help
// button opens it directly — no intermediate popup.
const HELP_DOC = {
    live: '09-live-control', asrun: '09-live-control#the-as-run-log', volines: '09-live-control#voice-over-lines',
    schedule: '04-schedule', rundown: '04-schedule#the-rundown', generate: '04-schedule#build', rules: '04-schedule#format',
    regulars: '04-schedule#days', coverage: '04-schedule#whats-covered',
    branding: '07-graphics-branding', producer: '07-graphics-branding#the-producer', junctions: '05-junctions-continuity',
    breaks: '06-adverts-breaks', trailers: '05-junctions-continuity#trailers', announcer: '05-junctions-continuity#the-announcer',
    teletext: '08-teletext', news: '16-news-channel', internet: '10-channels-output#internet-tv',
    library: '02-media-library', media: '02-media-library#sources', enrichment: '02-media-library#processing',
    switchedoff: '02-media-library#switched-off', downloads: '03-downloads',
    channels: '10-channels-output', output: '10-channels-output#output', viewer: '11-viewers-remotes',
    remotes: '11-viewers-remotes#remotes', security: '13-maintenance#login-and-security', maint: '13-maintenance#system',
};

function showHelp(tabName) {
    // New tab, not this one: the station UI is a live control surface and
    // navigating it away mid-operation is worse than a second tab.
    window.open(`/help/${HELP_DOC[tabName] || 'index'}`, '_blank', 'noopener');
}

function currentActiveTab() {
    return document.querySelector('#mainTabs .tab.active')?.dataset.tab || 'schedule';
}

function showGroup(group, tabToActivate) {
    document.querySelectorAll('.tab-group').forEach(g => g.classList.toggle('active', g.dataset.group === group));
    document.body.classList.toggle('station-wide-group', STATION_WIDE_GROUPS.has(group));
    document.querySelectorAll('#mainTabs .tab').forEach(t => { t.hidden = t.dataset.group !== group || !!t.dataset.off; });
    document.getElementById('groupDesc').textContent = (GROUP_META[group] || {}).desc || '';
    const target = tabToActivate || [...document.querySelectorAll(`#mainTabs .tab[data-group="${group}"]`)].find(t => !t.dataset.off)?.dataset.tab;
    if (target) activateTab(target);
}

// Under Programming, a tab with the channel's own name on it is there only while the channel being
// edited is a news channel. One is made with the ready-made PDNN style, or from its Edit window
// (Station › Channels). What is only for choosing programmes ([data-not-news]) then has nothing to
// do, so it is faded and cannot be changed by mistake.
function showNewsTab() {
    const tab = document.querySelector('#mainTabs .tab[data-tab="news"]');
    if (!tab || !channelList.length) return;
    const channel = channelList.find(c => c.number === editedChannel()), on = !!channel?.news;
    tab.textContent = (on && channel.name) || 'News';
    tab.dataset.off = on ? '' : '1';
    tab.hidden = !on || !document.querySelector(`.tab-group.active[data-group="${tab.dataset.group}"]`);
    document.querySelectorAll('[data-not-news]').forEach(x => { x.inert = on; x.classList.toggle('not-news', on); });
    document.querySelectorAll('[data-news-note]').forEach(x => {
        x.hidden = !on;
        x.innerHTML = on ? `<strong>${esc(channel.name)} makes its own programmes.</strong> What is faded here is for choosing programmes from the library. To show films between the news, give its special reports a folder of their own. <button type="button" class="btn btn-ghost btn-sm">${esc(channel.name)} settings</button>` : '';
        x.querySelector('button')?.addEventListener('click', () => goToTab('news'));
    });
    if (!on && tab.classList.contains('active')) goToTab('schedule');
}

// A channel that shows a live feed (static/internet_tv.js) has a tab of its own in place of those for
// programmes and for what goes round them. Branding stays, for its logo.
function showInternetTab() {
    const mine = document.querySelector('#mainTabs .tab[data-tab="internet"]');
    if (!mine || !channelList.length) return;
    const channel = channelList.find(c => c.number === editedChannel()), on = !!channel?.internet;
    mine.textContent = (on && channel.name) || 'Internet TV';
    const group = document.querySelector('.tab-group.active')?.dataset.group;
    document.querySelectorAll('#mainTabs .tab[data-group="programming"], #mainTabs .tab[data-group="presentation"]').forEach(t => {
        if (t.dataset.tab === 'news' || t.dataset.tab === 'branding') return;
        t.dataset.off = on === (t === mine) ? '' : '1';
        t.hidden = t.dataset.group !== group || !!t.dataset.off;
    });
    const now = document.querySelector('#mainTabs .tab.active');
    if (now?.dataset.off) goToTab(!on ? 'schedule' : group === 'presentation' ? 'branding' : 'internet');
}

// Jump straight to a specific tab, switching groups first if needed — used
// by the "On Air Now" sidebar card, which used to call activateTab() alone
// and would otherwise leave the tab hidden if another group was showing.
function goToTab(name) {
    name = resolveTab(name);
    const tabEl = document.querySelector(`#mainTabs .tab[data-tab="${name}"]`);
    showGroup(tabEl ? tabEl.dataset.group : 'programming', name);
}

/* ---------- Rundown (projected element-by-element timeline) ---------- */
// Defaults to 'monday' here but corrected to todayName() at init (see the
// currentDay comment near the bottom) — without that, the Rundown tab always
// opens on Monday's timeline regardless of what day it actually is, which
// reads as "the rundown doesn't match what's playing" when really you're just
// looking at a different day than the one on air.
let rundownDay = 'monday';
const RUNDOWN_ICON = {
    programme: '📺', break: '📣', 'advert-break': '📣', bumper: '🎬', promo: '📰',
    card: '🖼️', ident: '📡', clock: '🕐', fade: '⬛', junction: '↪', closedown: '🌙', slot: '•',
    advert: '📺', gapfill: '⏩',
};
function fmtDur(s) {
    s = Math.round(s || 0);
    if (s < 60) return s + 's';
    const m = Math.floor(s / 60), sec = s % 60;
    return sec ? `${m}m ${sec}s` : `${m}m`;
}
function _rundownRowHtml(it) {
    const icon = RUNDOWN_ICON[it.kind] || '•';
    // Clickable names -> Library details (same idea as the schedule listing's
    // programme title). Adverts come through as a `paths` list whose order
    // matches the comma-separated titles in `detail`, so each title becomes
    // its own link; anything we don't have a path for stays plain text.
    const esc = (s) => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
    let detailInner = esc(it.detail || '');
    const paths = it.paths || [];
    if (paths.length && it.detail) {
        // Rebuild the detail string, linking the advert titles within it.
        const titles = it.detail.split(',').map(s => s.trim()).filter(Boolean);
        if (titles.length) {
            let pi = 0;
            detailInner = titles.map(title => {
                // Titles are derived from the file stems, in the same order
                // as `paths` — but the string can carry non-advert wrapper
                // text ("bumper → … → resume card"), so only link the parts
                // that still have a path left to consume.
                const bare = title.replace(/^bumper\s*→\s*/, '').replace(/\s*→\s*resume card$/, '');
                const pre = title.startsWith('bumper') ? 'bumper → ' : '';
                const post = /resume card$/.test(title) ? ' → resume card' : '';
                const path = pi < paths.length ? paths[pi++] : null;
                const body = path
                    ? `<a class="rd-link" data-rd-path="${esc(path)}" title="Library details">${esc(bare)}</a>`
                    : esc(bare);
                return pre + body + post;
            }).join(', ');
        }
    }
    const detail = it.detail ? `<span class="rd-detail">${detailInner}</span>` : '';
    const dur = it.dur ? `<span class="rd-dur">${fmtDur(it.dur)}</span>` : '';
    return `<div class="rd-row rd-${it.kind}" data-time="${tmin(it.time)}" data-dur="${it.dur || 0}" data-start="${it.start_secs ?? ''}" data-day-offset="${it.day_offset || 0}"${it.path ? ` data-path="${esc(it.path)}"` : ''}${it.media_start != null ? ` data-media-start="${it.media_start}"` : ''}>
        <span class="rd-marker"></span>
        <span class="rd-time">${it.time}</span>
        <span class="rd-icon">${icon}</span>
        <span class="rd-label">${it.path
            ? `<a class="rd-link" data-rd-path="${esc(it.path)}" title="Library details">${esc(it.label || '')}</a>`
            : esc(it.label || '')}${detail}</span>
        ${dur}
    </div>`;
}

// The broadcast day runs 06:00 to 06:00, so a day's rundown covers aired
// items from 06:00 on its date to 06:00 the next morning.
async function _mergeAiredGapFill(items, mine) {
    const ago = (DAYS.indexOf(todayName()) - DAYS.indexOf(rundownDay) + 7) % 7;
    if (ago > 1) return;
    const base = new Date(); base.setHours(0, 0, 0, 0); base.setDate(base.getDate() - ago);
    const from = base.getTime() / 1000 + 6 * 3600, to = from + 86400;
    const r = await api(`/api/rundown/gap-fills?from=${from}&to=${to}`);
    if (mine !== _rundownLoad || !r || r.error) return;
    const ch = editingChannel ?? currentChannel;
    const aired = (r.events || []).filter(e => e.context === 'gap fill' && e.ts >= from && e.ts < to
        && (ch == null || e.channel == null || e.channel === ch));
    const abs = (it) => (it.start_secs || 0) + (it.day_offset && it.start_secs < 86400 ? 86400 : 0);
    for (const e of aired) {
        const secs = e.ts - base.getTime() / 1000;
        const d = new Date(e.ts * 1000);
        const row = {
            time: `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`,
            kind: 'gapfill', label: `Aired in the gap: ${e.title || ''}`,
            detail: e.kind === 'advert' ? 'advert' : (e.kind === 'program' ? 'programme' : e.kind),
            dur: e.aired || e.duration || 1, start_secs: secs % 86400,
            day_offset: secs >= 86400 ? 1 : 0, path: e.path || undefined,
        };
        let at = items.findIndex(it => abs(it) > secs);
        if (at < 0) at = items.length;
        items.splice(at, 0, row);
    }
}

let _rundownLoad = 0;
async function loadRundown(day) {
    rundownDay = day || rundownDay;
    // The tabs and the listing must never disagree about the day.
    document.querySelectorAll('#rundownDayTabs .day-tab')
        .forEach(t => t.classList.toggle('active', t.dataset.day === rundownDay));
    const mine = ++_rundownLoad;
    const box = document.getElementById('rundownList');
    box.innerHTML = '<p class="empty">Loading…</p>';
    const r = await api(`/api/schedule/${rundownDay}/rundown`);
    if (mine !== _rundownLoad) return;      // another day was picked while this loaded
    // Rows that occupy no airtime are structural labels, not anything a viewer
    // ever sees — the "Junction -> <programme>" header, and (now that each spot
    // is listed in its own right) the "Ad break" grouping header. The Rundown is
    // meant to be what actually plays, so they're dropped here. The API still
    // returns them; this is purely a display choice.
    const items = ((r && r.items) || []).filter(e => (e.dur || 0) > 0);
    if (!items.length) { box.innerHTML = '<p class="empty">Nothing scheduled for this day.</p>'; return; }
    // Gap fillers are picked at air time, so the projection can only say
    // "Gap — short programme or promo". Once one has aired, list what it
    // actually was, from the as-run log, under that placeholder.
    try { await _mergeAiredGapFill(items, mine); } catch (e) { /* the projection still stands */ }
    if (mine !== _rundownLoad) return;

    // Group consecutive individual adverts (a break/junction can list a dozen+
    // spots back to back) into one collapsible block — collapsed by default so
    // the actual programme timeline isn't buried, expandable per-block on click.
    const groups = [];
    for (const it of items) {
        const last = groups[groups.length - 1];
        if (it.kind === 'advert' && last && last.type === 'adverts') last.items.push(it);
        else if (it.kind === 'advert') groups.push({ type: 'adverts', items: [it] });
        else groups.push({ type: 'single', item: it });
    }

    // A day's last slot routinely runs past midnight, so the tail of this list
    // actually airs TOMORROW. Mark the crossing once, where it happens, so those
    // rows read as the next day's small hours rather than as a baffling second
    // 00:00-02:00 stretch at the bottom of today.
    let _dayBreakShown = false;
    const dayBreak = (it) => {
        if (_dayBreakShown || !(it.day_offset > 0)) return '';
        _dayBreakShown = true;
        const nextDay = DAYS[(DAYS.indexOf(rundownDay) + 1) % 7] || 'the next day';
        return `<div class="rd-daybreak">↓ after midnight — ${cap(nextDay)} morning</div>`;
    };

    box.innerHTML = groups.map((g, gi) => {
        if (g.type === 'single') return dayBreak(g.item) + _rundownRowHtml(g.item);
        if (g.items.length === 1) return dayBreak(g.items[0]) + _rundownRowHtml(g.items[0]);
        const totalDur = g.items.reduce((s, it) => s + (it.dur || 0), 0);
        const first = g.items[0];
        const label = `${g.items.length} adverts`;
        const summary = `<div class="rd-row rd-advert-group">
            <span class="rd-marker"></span>
            <span class="rd-time">${first.time}</span>
            <span class="rd-icon">📣</span>
            <span class="rd-label"><button type="button" class="rd-group-toggle" data-toggle-group="${gi}" data-group-label="${label}" style="background:none;border:none;padding:0;font:inherit;color:inherit;cursor:pointer;text-decoration:underline dotted">▸ ${label}</button></span>
            <span class="rd-dur">${fmtDur(totalDur)}</span>
        </div>`;
        return dayBreak(first) + summary + `<div data-group-items="${gi}" style="display:none">${g.items.map(_rundownRowHtml).join('')}</div>`;
    }).join('');
    if (rundownDay !== broadcastToday()) {
        box.insertAdjacentHTML('afterbegin', `<div class="rd-daybreak">This is ${cap(rundownDay)}’s rundown, not what’s on now. `
            + `<button type="button" class="btn" data-rd-today>Show ${cap(broadcastToday())}</button></div>`);
        box.querySelector('[data-rd-today]').addEventListener('click', () => loadRundown(broadcastToday()));
    }

    applyRundownNowHighlight(true);   // jump straight to the on-air item
    refreshRundownLive();             // then line it up with what is really on
    loadRundownVoPreview();
    loadNextBreakPreview();
}

document.getElementById('rundownList')?.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-toggle-group]');
    if (!btn) return;
    const itemsBox = document.querySelector(`[data-group-items="${btn.dataset.toggleGroup}"]`);
    if (!itemsBox) return;
    const expand = itemsBox.style.display === 'none';
    itemsBox.style.display = expand ? '' : 'none';
    btn.textContent = (expand ? '▾ ' : '▸ ') + btn.dataset.groupLabel;
});

/* ---------- Rundown: predicted adverts for the VERY NEXT break only ----------
   Ad rotation is a live, constantly-moving shuffled bag with no persisted
   history — a break hours away could draw from a totally different bag state
   by the time it airs, so a prediction for it would just be misleading. Only
   the next upcoming break (today) gets a preview; everything else keeps the
   existing "~N adverts" estimate. */
async function loadNextBreakPreview() {
    // The broadcast day on air, not the calendar day: overnight the next break
    // is in YESTERDAY's listing, which is the page the operator is on.
    if (rundownDay !== broadcastToday()) return;
    const box = document.getElementById('rundownList');
    if (!box) return;
    const now = new Date();
    const nowMin = now.getHours() * 60 + now.getMinutes();
    const rows = [...box.querySelectorAll('.rd-break, .rd-advert-break')];
    const next = rows.find(row => +row.dataset.time >= nowMin);
    if (!next) return;
    const target = +next.dataset.dur || 150;
    const r = await api(`/api/schedule/next-break-preview?target_seconds=${target}`);
    const items = (r && r.items) || [];
    const label = next.querySelector('.rd-label');
    if (!label || label.querySelector('.rd-ad-preview')) return;   // already shown for this row
    const esc = (s) => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    const preview = document.createElement('div');
    preview.className = 'rd-ad-preview';
    preview.innerHTML = items.length
        ? `<span class="hint-inline">Predicted (next break only):</span> ${items.map(it => esc(it.title)).join(' · ')}`
        : `<span class="hint-inline">No advert prediction available.</span>`;
    label.appendChild(preview);
}

/* ---------- Rundown "on air now" highlight + follow (mirrors applyNowHighlight) ---------- */
let _rundownFollowedTime = null;
// Open the Rundown on `day` and bring `slot`'s own row into view — the
// schedule listing's "what does this programme actually look like on air?"
// jump. Matches on the slot's file first (the showing nearest its time) and falls back to its
// start time, since a rundown row's time is the element's, not the slot's.
async function showRundownFor(day, slot) {
    rundownDay = day;
    document.querySelectorAll('#rundownDayTabs .day-tab')
        .forEach(t => t.classList.toggle('active', t.dataset.day === day));
    goToTab('rundown');
    await loadRundown(day);
    const box = document.getElementById('rundownList');
    if (!box) return;
    const media = slot.media || slot.path || '', want = tmin(slot.time) * 60;
    let row = media
        ? [...box.querySelectorAll('.rd-row[data-path]')].filter(r => r.dataset.path === media)
            .sort((a, b) => Math.abs((+a.dataset.start || 0) - want) - Math.abs((+b.dataset.start || 0) - want))[0]
        : null;
    if (!row) {
        row = [...box.querySelectorAll('.rd-row')]
            .find(r => Math.abs((+r.dataset.start || 0) - want) < 90);
    }
    if (!row) { toast('That programme has no rundown row yet — try Refresh', 'info'); return; }
    row.scrollIntoView({ behavior: 'smooth', block: 'center' });
    row.classList.add('rd-row-flash');
    setTimeout(() => row.classList.remove('rd-row-flash'), 1600);
}

/* ---------- Rundown: follow what is ACTUALLY on air ----------
   The rows are a projection. Breaks start and end a few seconds either side of
   it, and a restart or a late junction moves everything after; a highlight
   driven by the clock alone then trails reality ("the break has ended, but the
   rundown is still on it"). So the station reports what is on screen, since
   when, and how far into its file (/api/rundown/live), and the highlight runs
   on the projection shifted by the measured difference — on the BOX's clock,
   since the browser's may not agree with it. */
let _rdLive = null;   // { serverSecs, fetchedAt, live }

async function refreshRundownLive() {
    if (!document.querySelector('.panel[data-panel="rundown"]')?.classList.contains('active')) return;
    const r = await api('/api/rundown/live');
    if (!r || r.error || r.server_secs == null) return;
    _rdLive = { serverSecs: r.server_secs, fetchedAt: Date.now(), live: r };
    applyRundownNowHighlight();
}

function _rundownClockSecs() {
    if (_rdLive && Date.now() - _rdLive.fetchedAt < 120000) {
        return (_rdLive.serverSecs + (Date.now() - _rdLive.fetchedAt) / 1000) % 86400;
    }
    const n = new Date();
    return n.getHours() * 3600 + n.getMinutes() * 60 + n.getSeconds();
}

// Seconds the station is BEHIND the projection (negative = ahead), or 0 when
// nothing on screen can be matched to a row.
function _rundownDrift(box, shift) {
    if (!_rdLive || Date.now() - _rdLive.fetchedAt > 120000) return 0;
    const L = _rdLive.live || {};
    if (L.offair || L.held) return 0;
    const at = _rdLive.serverSecs;                 // the moment the reading was taken
    const rowsOf = (sel) => [...box.querySelectorAll(sel)]
        .filter(r => (+r.dataset.dayOffset || 0) === shift && r.dataset.start !== '');
    let best = null;
    const consider = (drift) => {
        if (Math.abs(drift) <= 1800 && (best === null || Math.abs(drift) < Math.abs(best))) best = drift;
    };
    if (L.position != null && L.file) {
        // A programme: where the file IS against where the projection has it.
        rowsOf('.rd-programme[data-media-start]').filter(r => r.dataset.path === L.file).forEach(r => {
            const ms = +r.dataset.mediaStart, dur = +r.dataset.dur;
            if (L.position < ms - 5 || L.position > ms + dur + 60) return;
            consider(at - (+r.dataset.start + (L.position - ms)));
        });
    } else if (L.since && /break|junction|closedown/.test(L.kind || '')) {
        // A break or junction: when it actually started against its row.
        const sinceSecs = at - (_rdLive.live.server_epoch - L.since);
        rowsOf('.rd-break, .rd-junction, .rd-advert-break, .rd-closedown')
            .forEach(r => consider(sinceSecs - +r.dataset.start));
    }
    return best === null ? 0 : best;
}

function applyRundownNowHighlight(forceScroll = false) {
    const box = document.getElementById('rundownList');
    if (!box) return;
    // The BROADCAST day on air, not the calendar day — see broadcastToday().
    const isToday = rundownDay === broadcastToday();
    // Which side of midnight this page's on-air moment is on, to be compared
    // against each row's own day_offset below.
    const shift = broadcastDayShift(rundownDay);
    const drift = isToday && pageFollowsTv() ? _rundownDrift(box, shift) : 0;
    const nowSecs = _rundownClockSecs() - drift;
    let note = document.getElementById('rundownDrift');
    if (!note) {
        note = document.createElement('div');
        note.id = 'rundownDrift';
        note.className = 'hint';
        note.style.cssText = 'padding:8px 14px;margin:0;border-bottom:1px solid var(--line)';
        box.parentNode.insertBefore(note, box);
    }
    const ad = Math.round(Math.abs(drift));
    note.hidden = !isToday || ad < 5;
    note.textContent = ad >= 5
        ? `On air is running ${ad >= 90 ? Math.round(ad / 60) + ' min' : ad + 's'} ${drift > 0 ? 'behind' : 'ahead of'} this rundown — the highlight follows what is actually on.`
        : '';
    let nowRow = null;
    box.querySelectorAll('.rd-row').forEach(row => {
        // Everything here is in SECONDS. data-start is the element's exact start
        // (build_day_rundown's emit()) and data-dur its length — NOT minutes.
        // Two traps this has already fallen into:
        //   * comparing data-dur (seconds) against a MINUTES clock, so a 458s
        //     programme claimed a 458-MINUTE window and half the day lit up red
        //     (fixed 2026-07-25, silently lost to a concurrent script.js
        //     overwrite, re-fixed 2026-07-26 — check here first if it returns);
        //   * using the displayed HH:MM, which makes every junction step inside
        //     the same minute match at once.
        // NB don't copy applyNowHighlight()'s pattern — its data-duration really
        // IS in minutes (slot.duration). The lookalike highlight functions have
        // different unit contracts on purpose.
        const dur = +row.dataset.dur;
        const startS = row.dataset.start !== '' ? +row.dataset.start : (+row.dataset.time) * 60;
        // Third trap: rows past midnight (a late film plus its breaks, or the
        // whole after-midnight tail) carry a start_secs wrapped into
        // 00:00-0x:xx, so they collide with this day's own small hours and —
        // sitting last in the list — used to win the match, jumping the
        // highlight and the auto-scroll to the wrong night.
        //
        // The test is not "day_offset 0" but "day_offset matches how far past
        // this page's own day we actually are". Overnight, viewing Sunday, the
        // live rows ARE the day_offset 1 ones — that is Sunday's tail, and it is
        // what is on screen. Pinning it to 0 meant the on-air programme was
        // highlighted on no page at all between midnight and the morning.
        // Both are counted from this page's own midnight, so a part that began
        // before midnight is still "now" after it.
        const from = startS + (+row.dataset.dayOffset && startS < 86400 ? 86400 : 0);
        const at = nowSecs + shift * 86400;
        const isNow = isToday && dur > 0 && at >= from && at < from + dur;
        row.classList.toggle('rd-row-now', isNow);
        const marker = row.querySelector('.rd-marker');
        if (marker) marker.textContent = isNow ? '❯' : '';
        if (isNow) nowRow = row;
    });
    // If the on-air row is inside a collapsed advert group, expand it — no
    // point highlighting something the user can't actually see.
    if (nowRow) {
        const collapsedParent = nowRow.closest('[data-group-items]');
        if (collapsedParent && collapsedParent.style.display === 'none') {
            collapsedParent.style.display = '';
            const toggleBtn = box.querySelector(`[data-toggle-group="${collapsedParent.dataset.groupItems}"]`);
            if (toggleBtn) toggleBtn.textContent = '▾ ' + toggleBtn.dataset.groupLabel;
        }
    }
    if (nowRow && (forceScroll || nowRow.dataset.time !== _rundownFollowedTime)) {
        nowRow.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
    _rundownFollowedTime = nowRow ? nowRow.dataset.time : null;
}

/* ---------- Rundown: voice-over lines, as generated (often ahead of air) ---------- */
// The Rundown used to end with the last 8 voice-over lines. They have their own
// tab now (On Air › Voice-over lines); this keeps its old name because the
// Rundown and the 20 s refresh still call it, but it only fetches while that
// tab is open — the Pi has better things to do than refill a hidden list.
async function loadRundownVoPreview() {
    if (!document.querySelector('.panel[data-panel="volines"]')?.classList.contains('active')) return;
    loadVoLines();
}

/* ============================================================
   Library Enrichment — background thumbnail/breaks/tags/rating fill-in
   ============================================================ */
let enrichmentPollTimer = null;

function renderEnrichmentGaps(gaps) {
    const tbody = document.getElementById('enrGapsBody');
    if (!gaps) { tbody.innerHTML = '<tr><td colspan="2" class="empty">—</td></tr>'; return; }
    const rows = [
        ['Thumbnails', gaps.thumbnail], ['Ad-break points', gaps.breaks],
        ['Tags', gaps.tags], ['Rating classification', gaps.rating],
        ['Subtitles', gaps.subtitles],
    ];
    // Only meaningful while the facility is switched on — with it off the
    // count is 0 for everything, which would read as "all done" rather than
    // "not asked for". See Control Desk → Station Output.
    if (gaps.leader) rows.push(['Leader not yet checked', gaps.leader]);
    tbody.innerHTML = rows.map(([label, n]) => `
        <tr><td>${label}</td><td class="mono">${n} <span class="muted">/ ${gaps.total_items}</span></td></tr>`).join('');
}

function renderEnrichmentStatus(status) {
    const el = document.getElementById('enrStatusLine');
    if (!status) { el.textContent = ''; return; }
    if (status.current) {
        el.textContent = `● Working — ${status.current.step} (${status.current.source} / ${status.current.path})`;
    } else if (status.running) {
        el.textContent = '● Running…';
    } else if (status.last_pass_finished_at) {
        el.textContent = `Idle — last pass processed ${status.processed_this_pass} item(s) at ${new Date(status.last_pass_finished_at).toLocaleTimeString()}`;
    } else {
        el.textContent = 'Idle — hasn’t run yet';
    }
    // Why online lookups are paused, if they are — otherwise a used-up OMDb
    // allowance or a rejected key just looks like nothing happening.
    let note = document.getElementById('enrOnlineNote');
    if (!note) {
        note = document.createElement('div');
        note.id = 'enrOnlineNote';
        note.className = 'hint';
        note.style.marginTop = '4px';
        el.parentNode.insertBefore(note, el.nextSibling);
    }
    note.textContent = status.online_lookup_note || '';
    note.style.color = status.online_lookup_note ? 'var(--amber, #d08a1e)' : '';
}

async function loadEnrichmentPanel() {
    const r = await api('/api/enrichment');
    if (!r || r.error) return;
    const c = r.config || {};
    document.getElementById('enrEnabled').checked = !!c.enabled;
    document.getElementById('enrFillThumbnails').checked = c.fill_thumbnails !== false;
    document.getElementById('enrFillBreaks').checked = c.fill_breaks !== false;
    document.getElementById('enrFillTags').checked = c.fill_tags !== false;
    document.getElementById('enrFillRating').checked = c.fill_rating !== false;
    document.getElementById('enrFillSubtitles').checked = c.fill_subtitles !== false;
    document.getElementById('enrItemIntervalMin').value = Math.round((c.item_interval_seconds ?? 900) / 60);
    document.getElementById('enrMaxCheap').value = c.max_cheap_items_per_tick ?? 10;
    document.getElementById('enrOnlineLookup').checked = !!c.online_lookup_enabled;
    document.getElementById('enrOmdbKey').value = c.omdb_api_key || '';
    document.getElementById('enrSubsOnline').checked = !!c.fetch_subtitles_online;
    document.getElementById('enrOpenSubsKey').value = c.opensubtitles_api_key || '';
    paintCardStates();
    renderEnrichmentStatus(r.status);
    renderEnrichmentGaps(r.gaps);

    clearTimeout(enrichmentPollTimer);
    if (document.querySelector('.panel[data-panel="enrichment"]')?.classList.contains('active')) {
        enrichmentPollTimer = setTimeout(loadEnrichmentPanel, 5000);
    }
}

/* ============================================================
   Channels — several stations from one Pi
   ============================================================
   The wordmark IS the selector: click it for the station's other channels,
   the way the badge on a set was the thing you pressed. See channels.py. */
let channelList = [];
let currentChannel = null;     // on air — what the television is showing
// The channel this tab is EDITING, resolved against the real list. Falls back
// to the on-air one, which is also what a single-channel station always gets.
function editedChannel() {
    if (editingChannel === null) return currentChannel;
    return channelList.some(c => c.number === editingChannel) ? editingChannel : currentChannel;
}

// A reload asks the station for about ninety things at once. Sent the moment a
// channel was changed, they kept its picture waiting: 18 seconds instead of 4
// (1 January 2027). So it waits until the television has the new picture. What
// was on the page is the old channel's, so nothing on it can be pressed meanwhile
// but the channel buttons.
let reloadWaiting = false;
async function reloadOnceTuned() {
    if (reloadWaiting) return;
    reloadWaiting = true;
    document.querySelectorAll('.main .panel').forEach(p => { if (!p.querySelector('#cdChannelRow')) p.inert = true; });
    const until = Date.now() + 25000;
    do {
        await new Promise(done => setTimeout(done, 1000));
        const r = await api('/api/channels');
        if (!r.error && !r.tuning) break;
    } while (Date.now() < until);
    location.reload();
}

async function loadChannels() {
    if (reloadWaiting) return;
    const r = await api('/api/channels');
    if (r.error) return;
    const wasOnAir = currentChannel;
    channelList = r.channels || [];
    currentChannel = r.current;
    // The television was retuned from somewhere else — CH+/CH- here, the phone
    // remote, the TV's own remote via CEC — while this tab is following the
    // channel on air. Every panel still holds the OLD channel's listings, so
    // reload exactly as "Put to air" does. Without this the rundown kept
    // showing Channel A after a switch to Channel B (reported 2026-12-09).
    if (wasOnAir !== null && wasOnAir !== currentChannel && editingChannel === null) {
        stashTabForReload();
        reloadOnceTuned();
        return;
    }
    // A channel picked for editing and since deleted (or a stale localStorage
    // value from another station) must not leave the UI pinned to a channel
    // that no longer exists — every panel would silently read the on-air
    // config while the chrome claimed otherwise.
    if (editingChannel !== null && !channelList.some(c => c.number === editingChannel)) {
        setEditingChannel(null);
    }
    const edit = editedChannel();
    const me = channelList.find(c => c.number === edit);
    const onAir = channelList.find(c => c.number === currentChannel);
    // Only show the number alongside the name once there is more than one
    // channel — on a single-channel station "1 ·" is noise.
    // With the channel strip showing every channel and which is on air, the
    // masthead only needs to say which one this page is editing.
    const sub = document.getElementById('brandSub');
    if (sub) sub.textContent = channelList.length > 1 && me
        ? (edit === currentChannel
            ? `Channel ${me.number} · Playout Control`
            // Say plainly that the gallery and the transmitter are looking at
            // different things — otherwise every panel on screen is Channel
            // 4's while the TV in the corner is still playing Channel A.
            : `Editing · TV is on ${onAir ? onAir.name : '?'}`)
        : 'Playout Control';
    document.body.classList.toggle('off-air-edit',
        channelList.length > 1 && edit !== currentChannel);
    renderChannelStrip();
    showNewsTab();
    showInternetTab();
    if (document.querySelector('.panel[data-panel="channels"]')?.classList.contains('active')) renderChannelsPage();
    if (document.querySelector('.panel[data-panel="branding"]')?.classList.contains('active')) loadPacks();
    // CH+/CH- on the sidebar remote — only worth showing once there is more
    // than one channel to step between. This is the REMOTE, so it reads the
    // channel ON AIR, never the one being edited: it steps the television.
    const row = document.getElementById('cdChannelRow');
    if (row) {
        row.hidden = channelList.length < 2;
        const lbl = document.getElementById('cdChannelNow');
        if (lbl && onAir) lbl.textContent = `CH ${String(onAir.dial || onAir.number).padStart(2, '0')}`;
    }
}

// Step what the TELEVISION is showing. Deliberately separate from the wordmark
// menu, which is about which channel the UI is looking at.
async function stepChannelOnAir(delta) {
    const r = await api('/api/channels/switch', 'POST', { delta });
    if (r.error) { toast(r.error, 'err'); return; }
    if (r.channel) toast(`Tuned to ${r.channel.number} · ${r.channel.name}`, 'ok');
    await loadChannels();
}

function renderChannelMenu() {
    const menu = document.getElementById('channelMenu');
    if (!menu) return;
    const edit = editedChannel();
    // Two different things on one row, deliberately: picking a channel here
    // only points the UI at it, and "Put to air" is a separate, explicit
    // press. Selecting a station used to retune the television, so looking at
    // Channel B's listings took Channel A off the air mid-programme.
    const rows = channelList.map(c => {
        const onAir = c.number === currentChannel;
        const being = c.number === edit;
        const srcs = c.internet ? 'Internet TV: a live feed' : c.sources === null || c.sources === undefined
            ? 'every source' : (c.sources.length ? c.sources.join(', ') : 'no sources yet');
        return `<div class="channel-row${being ? ' is-current' : ''}">
            <button type="button" class="channel-item" data-ch="${c.number}"
                    aria-current="${being ? 'true' : 'false'}">
                <span class="channel-no">${c.number}</span>
                <span class="channel-name">${esc(c.name)}<small>${esc(srcs)}</small></span>
                ${onAir ? '<span class="sub-tag is-good">on air</span>' : ''}
                ${being && !onAir ? '<span class="sub-tag">editing</span>' : ''}
            </button>
            ${onAir ? '' : `<button type="button" class="channel-air" data-ch-air="${c.number}"
                    title="Tune the television to ${esc(c.name)}">Put to air</button>`}
        </div>`;
    }).join('');
    menu.innerHTML = rows + '<hr>'
        + '<button type="button" class="channel-item" data-ch-add="1">'
        + '<span class="channel-no">+</span><span class="channel-name">Add a channel…'
        + '<small>name, number, what it may show, look and first week</small></span></button>'
        + (channelList.length > 1
            ? '<button type="button" class="channel-item" data-ch-edit="1">'
              + '<span class="channel-no">✎</span><span class="channel-name">Edit channels…'
              + '<small>rename, renumber, choose what it shows, remove</small></span></button>'
              + '<button type="button" class="channel-item" data-ch-copy="1">'
              + '<span class="channel-no">⇄</span><span class="channel-name">Copy settings…'
              + '<small>pick settings on one channel and copy them to another</small></span></button>'
            : '');
}

function closeChannelMenu() {
    const menu = document.getElementById('channelMenu');
    const sw = document.getElementById('channelSwitch');
    if (menu) menu.hidden = true;
    if (sw) sw.setAttribute('aria-expanded', 'false');
}

// Switching channel reloads the page (see editChannel), which would otherwise
// dump you back on Schedule. Comparing two stations' Producer cards means going
// Producer, switch, Producer, switch, and re-navigating every time turns a
// comparison into an errand. sessionStorage, not local: it is a hand-off to the
// very next load of THIS tab, not a preference, so a browser reopened tomorrow
// still starts where it always did.
const REOPEN_TAB_KEY = 'tvstation.reopenTab';

function stashTabForReload() {
    try { sessionStorage.setItem(REOPEN_TAB_KEY, currentActiveTab()); } catch (e) { /* no storage — opens on Schedule */ }
}

function takeStashedTab() {
    try {
        const t = resolveTab(sessionStorage.getItem(REOPEN_TAB_KEY) || '');
        sessionStorage.removeItem(REOPEN_TAB_KEY);   // one-shot: consumed by the reload it was stashed for
        return t && document.querySelector(`#mainTabs .tab[data-tab="${t}"]`) ? t : null;
    } catch (e) { return null; }
}

// Point the UI at a channel. Touches nothing on air — this is the fix for
// "switch between setups without the TV turning over".
function editChannel(number) {
    closeChannelMenu();
    if (editedChannel() === (number || currentChannel)) return;
    stashTabForReload();
    setEditingChannel(number === currentChannel ? null : number);
    const c = channelList.find(x => x.number === number);
    toast(c ? `Editing ${c.number} · ${c.name}` : 'Editing channel', 'ok');
    // A full reload, deliberately — same reasoning as putting a channel to
    // air below. Almost every tab caches something channel-scoped (the
    // schedule, Producer templates, sequences, teletext, branding), and
    // refreshing them piecemeal would leave whichever one was missed showing
    // the other station's data — the kind of fault you only find weeks later.
    setTimeout(() => location.reload(), 400);
}

// Retune the TELEVISION. Now only ever reached by an explicit "Put to air"
// press (or CH+/CH- on the remote), never by looking at a channel.
async function switchToChannel(number) {
    closeChannelMenu();
    const r = await api('/api/channels/switch', 'POST', { number });
    if (r.error) { toast(r.error, 'err'); return; }
    if (r.status === 'unchanged') return;
    toast(`Tuning to ${r.channel.number} · ${r.channel.name}…`, 'ok');
    stashTabForReload();   // same reasoning as editChannel: don't lose the panel you were on
    // Putting a channel to air also moves the UI onto it — an operator who
    // just took a channel to air means to be looking at it, and leaving the
    // panels on the old one would be a trap.
    setEditingChannel(null);
    // A full reload, deliberately. Almost every tab caches something that is
    // channel-scoped — the schedule, Producer templates, sequences, teletext,
    // branding — and refreshing them piecemeal would leave whichever one was
    // missed showing the old station's data, which is exactly the kind of
    // fault you only find weeks later. Channel changes are rare; a reload is
    // cheap and provably complete.
    reloadOnceTuned();
}

let channelFolders = {};   // {source: [relative dir, ...]}, from /api/channels/folders

async function loadChannelFolders() {
    // Fetched once per dialog rather than on page load: it walks the scan
    // results for every source, which is not worth paying for on a page that
    // may never open the channel picker.
    const r = await api('/api/channels/folders');
    channelFolders = (r && !r.error && r.folders) ? r.folders : {};
}

// A new channel goes through the setup wizard's channel steps (name and
// style, what it may show, look and sound, first week).
function addChannelGuided() {
    closeChannelMenu();
    if (typeof window.openSetupWizard !== 'function') { toast('The setup pages did not load. Refresh this page and try again.', 'err'); return; }
    window.openSetupWizard({ mode: 'channel' });
}

// Which folders each channel uses is one table for all of them, on Library ›
// Sources. The channel window had a second copy that only reached some folders.
function showChannelFolders() {
    goToTab('media');
    const card = document.getElementById('lineupGrid')?.closest('.card');
    if (card) { card.classList.remove('collapsed'); card.scrollIntoView({ behavior: 'smooth', block: 'start' }); }
}

// Copy chosen settings from one channel to another (channel_copy.py). Only what
// differs is offered: ticking something already the same would do nothing.
// `focus`: the settings file whose screen this was opened from. It is listed
// first and already open, so the button does what it says where it is.
function copySettingsModal(focus) {
    closeChannelMenu();
    const opts = channelList.map(c => `<option value="${c.number}">${c.number} ${esc(c.name)}</option>`).join('');
    const node = document.createElement('div');
    node.className = 'modal-backdrop';
    node.innerHTML = `<div class="modal modal-wide" role="dialog" aria-label="Copy settings between channels">
        <div class="modal-head"><h2>Copy settings</h2><button type="button" class="modal-x" data-close aria-label="Close">✕</button></div>
        <div class="modal-body">
            <div class="field"><label for="copyFrom">Copy from</label><select id="copyFrom">${opts}</select></div>
            <div class="field"><label for="copyTo">Copy to</label><select id="copyTo">${opts}</select></div>
            <div class="span2" data-role="done" hidden></div>
            <div class="span2 copy-areas" data-role="areas"></div>
            <div class="hint span2">A channel always keeps its own name, logos and schedule.</div>
            <div class="modal-foot span2">
                <span style="flex:1"></span>
                <button type="button" class="btn btn-ghost" data-close>Close</button>
                <button type="button" class="btn btn-primary" data-role="go" disabled>Copy</button>
            </div>
        </div></div>`;
    const $ = (q) => node.querySelector(q);
    const from = $('#copyFrom'), to = $('#copyTo'), box = $('[data-role="areas"]');
    const go = $('[data-role="go"]'), done = $('[data-role="done"]');
    const nameOf = (n) => (channelList.find(c => c.number === +n) || {}).name || `channel ${n}`;
    let areas = [], changed = false, asked = 0;
    const close = () => {
        node.remove();
        document.removeEventListener('keydown', onKey);
        // Every open tab was filled in from the old settings.
        if (changed) location.reload();
    };
    const onKey = (e) => { if (e.key === 'Escape') close(); };
    document.addEventListener('keydown', onKey);

    const count = () => {
        const n = box.querySelectorAll('[data-item]:checked').length;
        go.disabled = !n;
        go.textContent = n ? `Copy ${n} to ${nameOf(to.value)}` : 'Copy';
        box.querySelectorAll('[data-area]').forEach(a => {
            const items = [...a.closest('details').querySelectorAll('[data-item]')];
            const on = items.filter(i => i.checked).length;
            a.checked = on > 0 && on === items.length;
            a.indeterminate = on > 0 && on < items.length;
        });
    };
    const load = async () => {
        const mine = ++asked;
        go.disabled = true;
        if (from.value === to.value) { areas = []; box.innerHTML = '<p class="muted">Choose two different channels.</p>'; return; }
        box.innerHTML = '<p class="muted">Comparing…</p>';
        // Both ways round: things only the OTHER channel has are a difference too.
        // Channel A's 2 seasons against Channel B's 8 read as "already the same".
        const [r, back] = await Promise.all([
            api(`/api/channels/copy-settings?from=${from.value}&to=${to.value}`),
            api(`/api/channels/copy-settings?from=${to.value}&to=${from.value}`)]);
        if (mine !== asked) return;         // another channel was picked meanwhile
        if (r.error) { areas = []; box.innerHTML = `<p class="muted">${esc(r.error)}</p>`; return; }
        areas = focus ? r.areas.filter(a => a.file === focus).concat(r.areas.filter(a => a.file !== focus)) : r.areas;
        const extras = {};
        ((back && back.areas) || []).forEach(a => { extras[a.file] = a.items.filter(it => it.state === 'new').length; });
        box.innerHTML = areas.map((a, ai) => {
            const more = extras[a.file] || 0;
            const only = more ? `${more} only on ${esc(nameOf(to.value))}` : '';
            const swap = more ? `<button type="button" class="btn btn-ghost btn-sm" data-swap="${esc(a.file)}">Copy from ${esc(nameOf(to.value))} instead</button>` : '';
            const diff = a.items.map((it, ii) => ({ ...it, ii })).filter(it => it.state !== 'same');
            if (!diff.length) return `<div class="copy-same"><span>${esc(a.label)}</span><span class="muted">${only || (a.items.length ? 'already the same' : 'nothing to copy')} ${swap}</span></div>`;
            return `<details ${a.file === focus ? 'open' : ''}>
                <summary><input type="checkbox" data-area="${ai}" aria-label="All of ${esc(a.label)}">
                    <span>${esc(a.label)}</span><span class="muted">${diff.length} to copy${only ? ' · ' + only : ''}</span></summary>
                ${diff.map(it => `<label class="copy-item"><input type="checkbox" data-item="${ai}:${it.ii}">
                    <span>${esc(cap(it.label))}</span>
                    <span class="muted">${it.from !== undefined
                        ? `${esc(it.to)} → <strong>${esc(it.from)}</strong>`
                        : (it.state === 'new' ? `not on ${esc(nameOf(to.value))} yet` : 'replaces its version')}</span></label>`).join('')}
                ${a.list ? `<label class="copy-item copy-replace"><input type="checkbox" data-replace="${ai}">
                    <span>Also remove the ones ${esc(nameOf(to.value))} has that ${esc(nameOf(from.value))} doesn't</span></label>` : ''}
            </details>`;
        }).join('');
        count();
    };

    box.addEventListener('click', (e) => {
        if (e.target.matches('[data-area]')) e.stopPropagation();
        if (e.target.matches('[data-swap]')) {
            focus = e.target.dataset.swap;
            [from.value, to.value] = [to.value, from.value];
            load();
        }
    });
    box.addEventListener('change', (e) => {
        if (e.target.matches('[data-area]')) {
            const d = e.target.closest('details');
            d.querySelectorAll('[data-item]').forEach(i => { i.checked = e.target.checked; });
            if (e.target.checked) d.open = true;
        } else if (e.target.matches('[data-replace]') && e.target.checked) {
            // Removing the rest only makes sense with the full set going across.
            e.target.closest('details').querySelectorAll('[data-item]').forEach(i => { i.checked = true; });
        } else if (e.target.matches('[data-item]') && !e.target.checked) {
            const r = e.target.closest('details').querySelector('[data-replace]');
            if (r) r.checked = false;
        }
        count();
    });
    from.addEventListener('change', () => {
        if (from.value === to.value) to.value = String((channelList.find(c => c.number !== +from.value) || {}).number);
        load();
    });
    to.addEventListener('change', () => {
        if (from.value === to.value) from.value = String((channelList.find(c => c.number !== +to.value) || {}).number);
        load();
    });
    go.addEventListener('click', async () => {
        const body = {};
        box.querySelectorAll('[data-item]:checked').forEach(i => {
            const [ai, ii] = i.dataset.item.split(':').map(Number);
            (body[ai] = body[ai] || { file: areas[ai].file, keys: [] }).keys.push(areas[ai].items[ii].key);
        });
        box.querySelectorAll('[data-replace]:checked').forEach(r => {
            const b = body[r.dataset.replace];
            if (!b) return;
            b.replace = true;               // the unchanged ones stay too
            b.keys = areas[r.dataset.replace].items
                .filter(it => b.keys.includes(it.key) || (it.state === 'same' && it.from === undefined)).map(it => it.key);
        });
        go.disabled = true;
        const target = +to.value;
        const r = await api('/api/channels/copy-settings', 'POST', { from: +from.value, to: target, areas: Object.values(body) });
        if (r.error) { toast(r.error, 'err'); count(); return; }
        changed = true;
        done.hidden = false;
        done.className = 'span2 copy-done';
        done.innerHTML = `<div><strong>Copied to ${esc(nameOf(target))}:</strong>
                ${r.copied.map(c => `${esc(c.label)} (${c.count})`).join(', ')}
                <button type="button" class="btn btn-ghost btn-sm" data-role="undo">Undo</button></div>
            ${r.brought.length ? `<div>Also brought the cards those sequences use: ${r.brought.map(esc).join(', ')}</div>` : ''}
            ${r.warnings.map(w => `<div>⚠ ${esc(w)}</div>`).join('')}`;
        done.querySelector('[data-role="undo"]').addEventListener('click', async (e) => {
            e.target.disabled = true;
            const u = await api('/api/channels/copy-settings', 'POST', { undo: r.stamp, to: target });
            if (u.error) { toast(u.error, 'err'); return; }
            done.textContent = `Undone. ${nameOf(target)} is back as it was.`;
            load();
        });
        load();
    });
    node.addEventListener('click', (e) => { if (e.target === node || e.target.hasAttribute('data-close')) close(); });
    // The channel this tab is showing is the likeliest one to copy from.
    from.value = String(editedChannel());
    to.value = String((channelList.find(c => c.number !== +from.value) || {}).number);
    document.getElementById('modalRoot').appendChild(node);
    load();
}

// The same window from the screens the settings live on; on its own in the
// channel menu nobody found it (2026-12-09).
[['#btnAddDaypart', 'dayparts.json'], ['#btnAddRule', 'rules.json'], ['#btnAddSeason', 'seasons.json'],
 ['#btnAddRecurring', 'recurring_slots.json'],
 ['.panel[data-panel="generate"] .card > h2', 'auto_generate_config.json'],
 ['.panel[data-panel="junctions"] .card > h2', 'saved_sequences.json']].forEach(([where, file]) => {
    const at = document.querySelector(where);
    if (!at) return;
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'btn btn-ghost btn-sm'; b.dataset.copyFrom = file;
    b.textContent = '⇄ Copy between channels';
    b.addEventListener('click', async () => {
        if (!channelList.length) await loadChannels();
        if (channelList.length < 2) { toast('There is only one channel', 'err'); return; }
        copySettingsModal(file);
    });
    if (at.tagName === 'H2') { b.style.float = 'right'; at.before(b); }
    else { b.style.marginLeft = 'auto'; b.style.marginRight = '8px'; at.before(b); }
});

/* A box for a channel number: figures only, 1 to 99, and not one that is taken.
   `taken` is the other channels; `say(text, bad)` tells the reader. Returns a
   function that gives the number, or null if it will not do. */
const CHANNEL_NUMBER_HINT = '1 to 99. Gaps are fine: 1, 2, 3, 7, 9.';
function channelNumberBox(input, taken, say) {
    const check = () => {
        input.value = input.value.replace(/\D/g, '').replace(/^0+/, '').slice(0, 2);
        const n = Number(input.value), other = taken.find(c => c.number === n);
        const why = !input.value ? 'Give it a number from 1 to 99.' : other ? `${n} is ${other.name}’s. Pick another.` : '';
        say(why || CHANNEL_NUMBER_HINT, !!why);
        input.setAttribute('aria-invalid', String(!!why));
        return why ? null : n;
    };
    input.addEventListener('input', check);
    return check;
}

function editChannelModal(number) {
    closeChannelMenu();
    const c = channelList.find(x => x.number === number);
    if (!c) return;
    openModal('tpl-channel-modal', (node, close) => {
        node.querySelector('[data-role="title"]').textContent = `Edit channel ${c.number}`;
        node.querySelector('[data-f="name"]').value = c.name;
        node.querySelector('[data-f="number"]').value = c.number;
        const numberSay = node.querySelector('[data-role="numberSay"]');
        const theNumber = channelNumberBox(node.querySelector('[data-f="number"]'), channelList.filter(x => x.number !== c.number),
            (text, bad) => { numberSay.textContent = text; numberSay.classList.toggle('bad', bad); });
        // Own-vs-inherited, with an explicit fork/revert per file. Not offered
        // for the original station, which owns the shared files by definition.
        const splitWrap = node.querySelector('[data-role="splitWrap"]');
        const splitBox = node.querySelector('[data-role="split"]');
        const renderSplit = async () => {
            const r = await api(`/api/channels/config-status?number=${c.number}`);
            if (r.error || !r.config) return;
            splitWrap.hidden = !!c.default || !!c.internet;
            splitBox.innerHTML = r.config.map(s => `<div class="channel-split">
                <span class="channel-name">${esc(s.label)}</span>
                <span class="sub-tag ${s.own ? 'is-good' : ''}">${s.own ? 'its own' : 'inherited'}</span>
                <button type="button" class="btn btn-ghost btn-sm"
                        data-split="${esc(s.file)}" data-do="${s.own ? 'revert' : 'fork'}" data-label="${esc(s.label)}">
                    ${s.own ? 'Use the main station\'s' : 'Make its own'}</button>
            </div>`).join('');
        };
        renderSplit();
        splitBox.addEventListener('click', async (e) => {
            const b = e.target.closest('[data-split]');
            if (!b) return;
            if (b.dataset.do === 'revert' && !confirm(`Use the main station's "${b.dataset.label}" on ${c.name}?\n\n`
                + `${c.name}'s own is set aside, not deleted, but there is no button to bring it back. `
                + '"Make its own" afterwards starts from a copy of the main station\'s.')) return;
            b.disabled = true;
            const r = await api(`/api/channels/config/${encodeURIComponent(b.dataset.split)}`,
                                'POST', { action: b.dataset.do, number: c.number });
            b.disabled = false;
            if (r.error) { toast(r.error, 'err'); return; }
            toast(r.status === 'forked' ? 'Now has its own copy' : 'Back to the main station\'s', 'ok');
            renderSplit();
        });

        node.querySelector('[data-role="newsRow"]').hidden = !!c.news || !!c.internet;
        node.querySelector('[data-role="makeNews"]').addEventListener('click', async () => {
            if (!confirm(`Make ${c.name} a news channel?\n\nIts other programmes are left out the next time its week is built.`)) return;
            // Not api(): that speaks for the channel being edited, which need not be this one.
            const r = await fetch('/api/news', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Channel': String(c.number) }, body: '{"enabled": true}' })
                .then(x => x.json()).catch(() => ({ error: 'The station did not answer' }));
            if (r.error) { toast(r.error, 'err'); return; }
            close();
            if (editedChannel() === c.number) { await loadChannels(); goToTab('news'); }
            else editChannel(c.number);
            toast('It is a news channel. Press Build the week (Programming › Build) to put the news on', 'ok');
        });

        const rm = node.querySelector('[data-role="remove"]');
        // The original station runs on the shared config and cannot be put
        // back once removed, so it isn't offered — see channels.remove.
        rm.style.display = (channelList.length > 1 && !c.default) ? '' : 'none';
        if (c.default) {
            node.querySelector('[data-f="name"]').closest('.field').insertAdjacentHTML('afterend',
                '<div class="hint span2">This is the original station — it runs on the shared '
                + 'config, so it can be renamed and renumbered but not removed. To undo '
                + 'channels altogether, delete <code>config/channels.json</code>.</div>');
        }
        rm.addEventListener('click', async () => {
            if (!confirm(`Remove channel ${c.number} "${c.name}"?\n\n`
                + 'Its schedule and settings are kept. Add a channel with the same name '
                + 'and you can choose to bring them back, or start again.')) return;
            const r = await api(`/api/channels/${c.number}`, 'DELETE');
            if (r.error) { toast(r.error, 'err'); return; }
            toast('Channel removed', 'ok');
            close();
            await loadChannels();
        });
        node.querySelector('[data-role="form"]').addEventListener('submit', async (e) => {
            e.preventDefault();
            // One from before there was a limit may keep its number.
            const same = node.querySelector('[data-f="number"]').value === String(c.number);
            const number = same ? c.number : theNumber();
            if (number === null) return;
            const r = await api(`/api/channels/${c.number}`, 'POST', {
                name: node.querySelector('[data-f="name"]').value.trim(),
                number: number,
            });
            if (r.error) { toast(r.error, 'err'); return; }
            toast('Channel saved', 'ok');
            close();
            await loadChannels();
            // The new name is in the settings already; the brand's films have the old one drawn in them.
            const b = r.branding;
            if (b && confirm(`Its logo, idents and goodnight still say “${b.name}”.\n\nDraw them again as “${b.channel}”? ${packAgainTakes(b)} The channel stays on meanwhile.`)) redrawPack(r.channel.number);
        });
    });
}

document.addEventListener('DOMContentLoaded', () => {
    // tabs
    // tab groups (top level of the two-level nav)
    document.getElementById('tabGroups').addEventListener('click', (e) => {
        if (!e.target.dataset.group) return;
        showGroup(e.target.dataset.group);
    });
    document.getElementById('btnTabHelp').addEventListener('click', () => showHelp(currentActiveTab()));
    // Where the last channel switch left us, if that is why we just reloaded —
    // see stashTabForReload. Anything else (a plain F5, a fresh visit) opens on
    // Schedule as it always has.
    const resumeTab = takeStashedTab();
    if (resumeTab) goToTab(resumeTab);
    else showGroup('programming', 'schedule');  // set initial hidden state for the other groups' tabs

    // Channel strip (top bar) and the Station › Channels tab. The old wordmark
    // menu is gone: picking a channel to EDIT is one click on the strip, and
    // putting one to air is a separate, armed press — see renderChannelStrip.
    wireChannelStrip();
    loadChannels();
    document.getElementById('btnChannelUp')?.addEventListener('click', () => stepChannelOnAir(1));
    document.getElementById('btnChannelDown')?.addEventListener('click', () => stepChannelOnAir(-1));

    document.getElementById('mainTabs').addEventListener('click', (e) => {
        if (!e.target.dataset.tab) return;
        activateTab(e.target.dataset.tab);
    });

    // "On Air Now" card jumps to the Schedule tab and scrolls to the
    // currently-airing row (only meaningful if it's today's listing).
    document.getElementById('onAirNowCard').addEventListener('click', () => {
        // The day the programme is LISTED under, which overnight is yesterday.
        // Reported: "it opens mondays listings page when the last modification
        // you made placed all the early hours monday stuff in sundays listings".
        currentDay = broadcastToday();
        document.querySelectorAll('#dayTabs .day-tab').forEach(t => t.classList.toggle('active', t.dataset.day === currentDay));
        renderEPG();
        goToTab('schedule');
        const row = document.querySelector('.epg-row-now');
        if (row) {
            row.scrollIntoView({ behavior: 'smooth', block: 'center' });
            row.classList.add('flash');
            setTimeout(() => row.classList.remove('flash'), 2000);
        }
    });
    // day tabs
    document.getElementById('dayTabs').addEventListener('click', (e) => {
        if (!e.target.dataset.day) return;
        document.querySelectorAll('#dayTabs .day-tab').forEach(t => t.classList.toggle('active', t === e.target));
        currentDay = e.target.dataset.day;
        renderEPG();
    });
    document.getElementById('rundownDayTabs').addEventListener('click', (e) => {
        if (!e.target.dataset.day) return;
        document.querySelectorAll('#rundownDayTabs .day-tab').forEach(t => t.classList.toggle('active', t === e.target));
        loadRundown(e.target.dataset.day);
    });
    document.getElementById('btnRundownRefresh').addEventListener('click', () => loadRundown(rundownDay));
    // Rundown name -> that file's Library details, so an advert can be edited
    // (rename/tag/split/trim) straight from the timeline it appears in.
    document.getElementById('rundownList')?.addEventListener('click', async (e) => {
        const link = e.target.closest('[data-rd-path]');
        if (!link) return;
        e.preventDefault();
        const r = await api(`/api/media/find?path=${encodeURIComponent(link.dataset.rdPath)}`);
        if (r && r.item) metadataModal(r.item);
        else toast(r?.error || 'No library entry for that file', 'info');
    });
    // EPG row actions (delegated)
    document.getElementById('epg').addEventListener('click', async (e) => {
        const infoEl = e.target.closest('[data-info]');
        if (infoEl) {
            // Click the programme title -> jump to it in the RUNDOWN, which is
            // where its junction, ad breaks and individual adverts are laid
            // out (each of those is itself clickable through to the Library).
            // renderEPG carries the STORED index on every row now (rendered
            // order is broadcast order, which is no longer the same thing), so
            // address the stored array directly rather than a re-sorted copy.
            const slot = (schedule[currentDay] || [])[+infoEl.dataset.info];
            if (!slot) return;
            await showRundownFor(currentDay, slot);
            return;
        }
        const ed = e.target.dataset.edit, del = e.target.dataset.del,
              slotEd = e.target.dataset.slot;
        // Edit opens the FULL Library editor for the programme in this slot —
        // the same one "E" opens for whatever is on air, and the same one the
        // Rundown's links go to. Spotting a wrong title or a missing synopsis
        // in the listings and getting the cut-down slot form instead was the
        // long way round to the thing you actually wanted to change.
        //
        // The slot's own fields — time, duration, type, source, disable — are
        // a different subject, and still reachable on ⏱. A row with no media
        // behind it (a card, a break, a bare title) has no Library entry at
        // all, so Edit falls back to the slot form: it is the only editor that
        // means anything there.
        if (ed !== undefined) {
            const slot = (schedule[currentDay] || [])[+ed];
            const media = slot && slot.media;
            if (!media) { programModal(+ed); return; }
            const r = await api(`/api/media/find?path=${encodeURIComponent(media)}`);
            if (r && r.item) metadataModal(r.item);
            else {
                toast(r?.error || 'No Library entry for that file — opening the slot instead', 'info');
                programModal(+ed);
            }
        }
        else if (slotEd !== undefined) programModal(+slotEd);
        else if (del !== undefined) {
            const victim = (schedule[currentDay] || [])[+del];   // stored index — see above
            if (!victim) return;
            if (!confirm(`Remove this programme from ${cap(currentDay)}'s schedule?\n\n${victim.title || victim.type}, ${victim.time}`)) return;
            schedule[currentDay] = (schedule[currentDay] || []).filter(p => p !== victim);
            if (await saveDay(currentDay)) { toast('Programme removed', 'ok'); renderEPG(); }
        }
    });
    document.getElementById('btnAddProgram').addEventListener('click', () => programModal());
    document.getElementById('btnSpecialDays')?.remove();   // moved to Rules › Special days

    // source actions (delegated)
    document.getElementById('mediaSourcesList').addEventListener('click', async (e) => {
        const ed = e.target.dataset.editSrc, del = e.target.dataset.delSrc, rescan = e.target.dataset.rescanSrc;
        const open = e.target.closest('[data-open-src]')?.dataset.openSrc;
        if (open) { openSourceInLibrary(open); return; }
        if (ed) sourceModal(ed);
        else if (del) {
            if (!confirm(`Delete source "${del}"?`)) return;
            const r = await api(`/api/media-sources/${del}`, 'DELETE');
            if (r.error) toast(r.error, 'err'); else { toast('Source deleted', 'ok'); loadSources(); }
        } else if (rescan) {
            e.target.disabled = true;
            const r = await api(`/api/media-sources/${rescan}/rescan`, 'POST');
            e.target.disabled = false;
            if (r.error) toast(r.error, 'err');
            else { toast(`${rescan}: ${r.count} files found`, 'ok'); loadSources(); }
        }
    });
    document.getElementById('btnAddSource').addEventListener('click', () => sourceModal());

    // "Scan Media" — rescan EVERY source, ignoring the disk cache. Distinct
    // from a source's own 🔄, which only refreshes that one folder: this also
    // clears the whole scan cache and pre-warms silent-audio remuxes for any
    // new idents/bumpers/adverts, so the first junction to reach one isn't the
    // thing that builds it. The button existed once and had gone missing —
    // media_scanner still tells you to press it — which left a full rescan
    // reachable only by hand after, say, dropping 300 files into a folder.
    async function scanAllMedia(btn) {
        const original = btn.textContent;
        btn.disabled = true;
        btn.textContent = 'Scanning…';
        // Deliberately no timeout guard here: a cold walk of every share can
        // take a minute, and the honest thing is to sit there saying so.
        const r = await api('/api/media-sources/rescan', 'POST');
        btn.disabled = false;
        btn.textContent = original;
        if (r && r.error) { toast(r.error, 'err'); return; }
        const counts = r.counts || {};
        const total = Object.values(counts).reduce((a, b) => a + b, 0);
        toast(`Scanned ${Object.keys(counts).length} source(s) — ${total} files`, 'ok');
        loadSources();
        // Refresh whichever library source is open, so newly-found files show
        // up without needing a tab switch.
        if (currentLibrarySource) loadLibrarySource(currentLibrarySource);
    }
    document.getElementById('btnScanAllMedia')?.addEventListener('click', (e) => scanAllMedia(e.target));
    document.getElementById('btnScanAllMediaLib')?.addEventListener('click', (e) => scanAllMedia(e.target));

    // Teletext keypad — direct on-screen teletext control from the web UI,
    // same actions a physical remote fires via remote_actions.py (see
    // cec_remote.py/local_remote.py), for whenever the remote isn't handy.
    (function initTeletextKeypad() {
        let digits = '';
        let digitTimer = null;
        const digitsEl = document.getElementById('cdTtxDigits');
        const resetDigits = () => { digits = ''; digitsEl.textContent = '– – –'; };
        // Which page toggles subtitles is a regional convention (888 is the UK
        // one), so it comes from config/teletext_config.json rather than being
        // baked in here — otherwise this keypad and the physical remote could
        // disagree about the same three digits. Fetched once on load, with the
        // historic 888 as the fallback if the config can't be read; '' is a
        // legitimate setting meaning "no page toggles subtitles" (US line-21
        // captioning), and never matches a typed page because it isn't 3 digits.
        let subtitlesPage = '888';
        api('/api/teletext/config').then(cfg => {
            if (cfg && !cfg.error && typeof cfg.subtitles_page === 'string') subtitlesPage = cfg.subtitles_page;
        });
        async function submitPage(page) {
            digitsEl.textContent = page.split('').join(' ');
            if (subtitlesPage && page === subtitlesPage) {
                // The subtitle shortcut: drop any teletext hold and
                // TOGGLE subtitles (no `enabled` in the body — the endpoint
                // flips whatever's currently set), rather than trying to show
                // a literal (non-existent) page there. Matches
                // remote_actions.py's own special-case for the physical
                // remote's digit buffer, which sends an empty body for
                // exactly this reason — a real 888 press toggles, it doesn't
                // just always turn subtitles on with no way back off.
                await api('/api/playback/return-to-schedule', 'POST', {});
                const r = await api('/api/control/subtitles', 'POST', {});
                toast(r.error || `Subtitles ${r.subtitles ? 'on' : 'off'}`, r.error ? 'err' : 'info');
                document.getElementById('cdSubtitlesToggle').checked = !!r.subtitles;
                setTimeout(resetDigits, 800);
                return;
            }
            const r = await api('/api/control/teletext', 'POST', { page: +page });
            toast(r.error || `Teletext ${page}`, r.error ? 'err' : 'info');
            setTimeout(resetDigits, 800);
        }
        document.querySelectorAll('.cd-ttx-key').forEach(btn => {
            btn.addEventListener('click', () => {
                clearTimeout(digitTimer);
                digits += btn.dataset.digit;
                digitsEl.textContent = digits.split('').join(' ');
                if (digits.length >= 3) {
                    const page = digits;
                    digits = '';
                    submitPage(page);
                } else {
                    digitTimer = setTimeout(resetDigits, 3000);   // matches remote_actions.py's own digit timeout
                }
            });
        });
        document.getElementById('btnTtxText').addEventListener('click', async () => {
            const r = await api('/api/control/teletext', 'POST', {});
            if (r.error) toast(r.error, 'err');
        });
        document.getElementById('btnTtxReveal').addEventListener('click', async () => {
            const r = await api('/api/control/teletext/reveal', 'POST', {});
            if (r.error) toast(r.error, 'err');
        });
        // The colour keys. OPTIONAL, and the `?.` is load-bearing: the sidebar
        // handset draws its fastext row from data-act (it goes through the same
        // dispatcher the physical remote uses) and carries no per-colour ids, so
        // this found null and threw — at INIT, inside this IIFE, which abandoned
        // every panel set up below it. The whole page came up with no schedule
        // and "Idle" for what was on air, while the television played on
        // perfectly, because none of this is what puts pictures on the
        // television. Bind to an element that might not be there with `?.`.
        ['red', 'green', 'yellow', 'blue'].forEach(colour => {
            document.getElementById(`btnTtx${cap(colour)}`)?.addEventListener('click', async () => {
                const r = await api('/api/control/teletext/fastext', 'POST', { colour });
                if (r.error) toast(r.error, 'err');
            });
        });
        document.getElementById('btnTtxSubpagePrev').addEventListener('click', async () => {
            const r = await api('/api/control/teletext/subpage', 'POST', { delta: -1 });
            if (r.error) toast(r.error, 'err');
        });
        document.getElementById('btnTtxSubpageNext').addEventListener('click', async () => {
            const r = await api('/api/control/teletext/subpage', 'POST', { delta: 1 });
            if (r.error) toast(r.error, 'err');
        });
        document.getElementById('btnTtxReturn').addEventListener('click', async () => {
            const r = await api('/api/playback/return-to-schedule', 'POST', {});
            toast(r.error || 'Returned to schedule', r.error ? 'err' : 'info');
        });
        document.getElementById('btnNowNext').addEventListener('click', async () => {
            const r = await api('/api/control/now-next', 'POST', {});
            if (r.error) toast(r.error, 'err');
            else toast(`Now & Next: ${r.now || '—'} → ${r.next || '—'}`, 'ok');
        });
    })();

    // generator
    // Persist the films/programmes split on release, the same way the genre
    // sliders just below already do. Without this the only thing that ever
    // wrote these was the auto-generate ON/OFF switch, so setting 70/30 and
    // moving on looked like it reverted to 50/50 — the config had never been
    // told. Both values go together: dragging either moves the other, and only
    // the one being dragged fires the event.
    const saveRatios = () => api('/api/auto-generate/config', 'POST', {
        film_ratio: +document.getElementById('filmRatio').value / 100,
        program_ratio: +document.getElementById('programRatio').value / 100,
    });
    document.getElementById('filmRatio').addEventListener('input', (e) => {
        document.getElementById('programRatio').value = 100 - +e.target.value;
        syncRatios();
    });
    document.getElementById('programRatio').addEventListener('input', (e) => {
        document.getElementById('filmRatio').value = 100 - +e.target.value;
        syncRatios();
    });
    document.getElementById('filmRatio').addEventListener('change', saveRatios);
    document.getElementById('programRatio').addEventListener('change', saveRatios);
    document.getElementById('generatorForm').addEventListener('submit', (e) => { e.preventDefault(); generateSchedule(); });
    document.getElementById('copyReadyOnly').addEventListener('change', async (e) => {
        await savePerDayHours();   // persists per-day hours + this toggle together
        toast(e.target.checked ? 'Fast-only scheduling on — saved' : 'Fast-only scheduling off — saved', 'info');
    });
    document.getElementById('btnRegenDay').addEventListener('click', async (e) => {
        const btn = e.target, day = document.getElementById('regenDay').value;
        // Regenerate from the SAVED settings. (This used to call savePerDayHours()
        // first "so the regen uses what's on screen" — but that persisted whatever
        // the hours table happened to hold and wiped the real broadcast hours to
        // 00:00. Never let a regen button rewrite config; use Generate Weekly /
        // the hours table to change settings.)
        btn.disabled = true; const label = btn.textContent; btn.textContent = 'Regenerating…';
        const r = await api(`/api/auto-generate/run/${day}`, 'POST');
        btn.disabled = false; btn.textContent = label;
        if (r.error) { toast(r.error, 'err'); return; }
        toast(`Regenerated ${day} (${r.slots} slots)`, 'ok');
        if (typeof loadSchedule === 'function') await loadSchedule();
        // Point the Rundown at the day we just rebuilt and refresh it if it's on
        // screen, so it reflects the regen instead of showing the old timeline.
        rundownDay = day;
        document.querySelectorAll('#rundownDayTabs .day-tab')
            .forEach(t => t.classList.toggle('active', t.dataset.day === day));
        if (document.querySelector('.panel[data-panel="rundown"]')?.classList.contains('active')) {
            loadRundown(day);
        }
    });
    syncRatios();

    // The repeat window had NO save of its own. The only things that ever
    // persisted it were incidental — the Auto-Generate toggle below, saving
    // per-day hours, or generating a schedule — all of which happen to read
    // the field on their way past. So typing a value and moving on lost it
    // silently, and the panel re-read whatever was last written by one of
    // those: reported as "it doesn't save, Channel A always shows 2".
    //
    // Saved on change, like the other immediate controls, and echoed back so
    // the operator can see it took rather than having to trust it.
    document.getElementById('avoidRepeatDays')?.addEventListener('change', async (e) => {
        const v = Math.max(0, parseInt(e.target.value, 10) || 0);
        e.target.value = v;
        const r = await api('/api/auto-generate/config', 'POST', { avoid_repeat_days: v });
        if (r.error) { toast('Failed: ' + r.error, 'err'); return; }
        toast(v ? `Won't repeat within ${v} day${v === 1 ? '' : 's'}` : 'Repeats allowed any time', 'ok');
    });

    document.getElementById('modernFilmsFrom')?.addEventListener('change', async (e) => {
        const v = Math.max(0, parseInt(e.target.value, 10) || 0);
        e.target.value = v;
        const r = await api('/api/auto-generate/config', 'POST', { modern_films_from: v });
        if (r.error) { toast('Failed: ' + r.error, 'err'); return; }
        toast(v ? `Films from ${v} on wait until 9pm` : 'Films of any year at any time', 'ok');
    });

    document.getElementById('avoidOtherChannels')?.addEventListener('change', async (e) => {
        const r = await api('/api/auto-generate/config', 'POST', { avoid_other_channels: e.target.checked });
        if (r.error) { toast('Failed: ' + r.error, 'err'); e.target.checked = !e.target.checked; return; }
        toast(e.target.checked ? "Won't show what another channel has that day" : 'May show what another channel has that day', 'ok');
    });

    // nightly auto-generate — reuses whatever mix/per-day hours are set above
    document.getElementById('autoGenerateEnabled').addEventListener('change', async (e) => {
        const film = +document.getElementById('filmRatio').value / 100;
        const prog = +document.getElementById('programRatio').value / 100;
        const mon = perDayHours.monday || { start: 7, end: 24 };
        const r = await api('/api/auto-generate/config', 'POST', {
            enabled: e.target.checked,
            per_day_hours: perDayHours,
            start_hour: mon.start, end_hour: mon.end,
            film_ratio: film, program_ratio: prog,
            copy_ready_only: document.getElementById('copyReadyOnly').checked,
            avoid_repeat_days: parseInt(document.getElementById('avoidRepeatDays').value, 10) || 0,
        });
        if (r.error) { toast(r.error, 'err'); e.target.checked = !e.target.checked; return; }
        toast(e.target.checked ? 'Auto-generate on — refreshes each night' : 'Auto-generate off', 'info');
        renderAutoGenerateStatus(r.config);
    });
    loadAutoGenerateConfig();

    // advert rules
    let breaksByDuration = [];
    function renderBreaksTable() {
        const tbody = document.getElementById('breaksBody');
        tbody.innerHTML = breaksByDuration.map((b, i) => `
            <tr>
                <td><input type="number" min="1" data-band="max" data-i="${i}" value="${b.max_minutes}" style="width:90px"></td>
                <td><input type="number" min="0" max="10" data-band="breaks" data-i="${i}" value="${b.breaks}" style="width:70px"></td>
                <td><button type="button" class="btn btn-danger btn-sm" data-band-del="${i}">✕</button></td>
            </tr>`).join('');
    }
    // Advert presets — a dropdown that FILLS the form from a real broadcaster's
    // rules. Deliberately doesn't save: the operator sees what it changed and
    // presses Save themselves, so a preset can't quietly rewrite the channel.
    let advertPresets = [];
    // Rules a preset carries that the form has no field for — the break-sizing
    // trio in particular (break_min/max_seconds, break_fill_target_seconds),
    // which is what actually sizes the slot-filling breaks most programmes get.
    // Without this they'd be dropped on Save and the preset would only half
    // apply: 1980s spot lengths, 6-minute breaks. Held until Save so the
    // preset still can't change anything on its own.
    const AD_FORM_KEYS = new Set([
        'enabled', 'within_programme_breaks', 'break_target_seconds', 'max_advert_seconds',
        'min_part_minutes', 'gap_advert_max_seconds', 'blackout_enabled', 'blackout_seconds',
        'closedown_teletext_enabled', 'startup_sequence_enabled', 'startup_caption_minutes',
        'startup_clock_minutes', 'breaks_by_duration',
    ]);
    let presetExtraRules = {};
    api('/api/advert-presets').then(r => {
        advertPresets = (r && r.presets) || [];
        const sel = document.getElementById('adPreset');
        if (!sel || !advertPresets.length) return;
        sel.innerHTML = '<option value="">Choose a preset…</option>' +
            advertPresets.map(p => `<option value="${p.id}">${p.name} — ${p.adverts_per_hour} min/hr</option>`).join('');
        sel.addEventListener('change', () => {
            const p = advertPresets.find(x => x.id === sel.value);
            document.getElementById('adPresetDesc').textContent = p ? p.desc : '';
        });
    });
    document.getElementById('btnApplyAdPreset')?.addEventListener('click', () => {
        const p = advertPresets.find(x => x.id === document.getElementById('adPreset').value);
        if (!p) { toast('Pick a preset first', 'err'); return; }
        const r = p.rules;
        const set = (id, v) => { if (v !== undefined) document.getElementById(id).value = v; };
        const chk = (id, v) => { if (v !== undefined) document.getElementById(id).checked = !!v; };
        chk('adEnabled', r.enabled ?? true);
        chk('adWithin', r.within_programme_breaks ?? true);
        set('adTarget', r.break_target_seconds);
        set('adMaxSecs', r.max_advert_seconds);
        set('adGapMax', r.gap_advert_max_seconds);
        chk('adBlackout', r.blackout_enabled);
        set('adBlackoutSecs', r.blackout_seconds);
        if (r.breaks_by_duration) {
            breaksByDuration = r.breaks_by_duration.map(b => ({ ...b }));
            renderBreaksTable();
        }
        presetExtraRules = {};
        Object.keys(r).forEach(k => { if (!AD_FORM_KEYS.has(k)) presetExtraRules[k] = r[k]; });
        // Say what's going in that they can't see, rather than applying it silently.
        const extra = Object.keys(presetExtraRules).length
            ? `, plus ${Object.keys(presetExtraRules).length} setting(s) with no field here `
              + `(${Object.keys(presetExtraRules).join(', ')})`
            : '';
        toast(`"${p.name}" filled in${extra} — review and Save`, 'ok');
    });

    document.getElementById('adBumperVol').addEventListener('input', e => {
        document.getElementById('adBumperVolVal').textContent = `${e.target.value}%`;
    });
    api('/api/advert-rules').then(r => {
        if (!r || r.error) return;
        document.getElementById('adEnabled').checked = r.enabled !== false;
        document.getElementById('adWithin').checked = r.within_programme_breaks !== false;
        document.getElementById('adTarget').value = r.break_target_seconds ?? 180;
        document.getElementById('adMaxSecs').value = r.max_advert_seconds ?? 150;
        document.getElementById('adMinPart').value = r.min_part_minutes ?? 5;
        document.getElementById('adGapMax').value = r.gap_advert_max_seconds ?? '';
        document.getElementById('adMaxPifs').value = r.max_pifs_per_break ?? 2;
        document.getElementById('adBlackout').checked = r.blackout_enabled !== false;
        document.getElementById('adBlackoutSecs').value = r.blackout_seconds ?? 0.5;
        document.getElementById('adBumperVol').value = r.break_bumper_volume ?? 100;
        document.getElementById('adBumperVolVal').textContent = `${document.getElementById('adBumperVol').value}%`;
        document.getElementById('adClosedownTeletext').checked = r.closedown_teletext_enabled !== false;
        document.getElementById('adStartupSequence').checked = r.startup_sequence_enabled !== false;
        document.getElementById('adStartupCaptionMinutes').value =
            r.startup_caption_minutes ?? r.startup_iba_minutes ?? 3;
        document.getElementById('adStartupClockMinutes').value = r.startup_clock_minutes ?? 2;
        breaksByDuration = (r.breaks_by_duration || []).slice().sort((a, b) => a.max_minutes - b.max_minutes);
        renderBreaksTable();
    });
    document.getElementById('breaksBody').addEventListener('input', (e) => {
        const i = +e.target.dataset.i;
        if (e.target.dataset.band === 'max') breaksByDuration[i].max_minutes = +e.target.value;
        if (e.target.dataset.band === 'breaks') breaksByDuration[i].breaks = +e.target.value;
    });
    document.getElementById('breaksBody').addEventListener('click', (e) => {
        const i = e.target.dataset.bandDel;
        if (i !== undefined) { breaksByDuration.splice(+i, 1); renderBreaksTable(); }
    });
    document.getElementById('btnAddBreakBand').addEventListener('click', () => {
        breaksByDuration.push({ max_minutes: 60, breaks: 2 });
        renderBreaksTable();
    });
    document.getElementById('advertForm').addEventListener('submit', async (e) => {
        e.preventDefault();
        const r = await api('/api/advert-rules', 'POST', {
            ...presetExtraRules,
            enabled: document.getElementById('adEnabled').checked,
            within_programme_breaks: document.getElementById('adWithin').checked,
            break_target_seconds: +document.getElementById('adTarget').value,
            max_advert_seconds: +document.getElementById('adMaxSecs').value,
            min_part_minutes: +document.getElementById('adMinPart').value,
            // Blank means "same as break length" — stored as null rather than 0,
            // which would mean "no adverts in gaps at all".
            gap_advert_max_seconds: document.getElementById('adGapMax').value === ''
                ? null : +document.getElementById('adGapMax').value,
            max_pifs_per_break: Math.max(0, Math.min(10, Math.round(+document.getElementById('adMaxPifs').value || 0))),
            blackout_enabled: document.getElementById('adBlackout').checked,
            blackout_seconds: +document.getElementById('adBlackoutSecs').value,
            break_bumper_volume: +document.getElementById('adBumperVol').value,
            closedown_teletext_enabled: document.getElementById('adClosedownTeletext').checked,
            startup_sequence_enabled: document.getElementById('adStartupSequence').checked,
            startup_caption_minutes: +document.getElementById('adStartupCaptionMinutes').value,
            startup_clock_minutes: +document.getElementById('adStartupClockMinutes').value,
            breaks_by_duration: breaksByDuration.slice().sort((a, b) => a.max_minutes - b.max_minutes),
        });
        if (r.error) toast(r.error, 'err'); else toast('Advert rules saved. They apply from the next programme', 'ok');
    });

    // What the channel fills spare time with (gap_fill.py).
    (() => {
        const el = (id) => document.getElementById(id);
        if (!el('gapFillForm')) return;
        const ways = [['cards', 'Only its own holding cards', 'News on its way, with the channel’s music'],
                      ['library', 'Anything suitable from its library', 'The longest programme that fits, then adverts and information films'],
                      ['only', 'Only what I choose', 'Nothing else goes out, not even adverts'],
                      ['none', 'No programmes', 'Adverts, information films and idents']];
        let paths = [];
        const way = () => (el('gapFillWays').querySelector('input:checked') || {}).value;
        const draw = () => {
            el('gapFillChosen').hidden = way() !== 'only';
            el('gapFillPaths').innerHTML = paths.map((p, i) => `<li style="display:flex;gap:8px;align-items:center;margin:4px 0"><span style="flex:1;overflow-wrap:anywhere" title="${esc(p)}">${esc(p.split('/').filter(Boolean).slice(-2).join(' / '))}</span>
                <button type="button" class="btn btn-ghost btn-sm" data-gap-del="${i}" aria-label="Remove ${esc(p.split('/').pop())}">Remove</button></li>`).join('') || '<li class="hint">Nothing chosen yet.</li>';
        };
        const show = (d) => {
            paths = d.paths || [];
            el('gapFillWays').innerHTML = ways.filter(w => w[0] !== 'cards' || d.usual === 'cards').map(([id, name, what]) =>
                `<label class="check"><input type="radio" name="gapWay" value="${id}"${d.with === id ? ' checked' : ''}> <span>${name} <span class="hint-inline">${what}</span></span></label>`).join('');
            draw();
        };
        const add = (p) => { if (p && !paths.includes(p)) paths.push(p); draw(); };
        el('gapFillWays').addEventListener('change', draw);
        el('gapFillPaths').addEventListener('click', (e) => {
            const i = e.target.dataset.gapDel;
            if (i !== undefined) { paths.splice(+i, 1); draw(); el('btnGapFile').focus(); }
        });
        el('btnGapFile').addEventListener('click', async () => add(await pickFile('', ['mp4', 'mkv', 'avi', 'mov', 'm4v', 'mpg', 'mpeg', 'ts', 'webm', 'wmv'])));
        el('btnGapFolder').addEventListener('click', async () => add(await pickFolder('')));
        el('gapFillForm').addEventListener('submit', async (e) => {
            e.preventDefault();
            const r = await api('/api/gap-fill', 'POST', { with: way(), paths });
            if (r.error) { toast(r.error, 'err'); return; }
            show(r);
            toast('Saved. It applies from the next gap', 'ok');
        });
        api('/api/gap-fill').then(d => { if (d && !d.error) show(d); });
    })();

    // Promo trailers (promo_reels.py): settings, and what is booked and made.
    (() => {
        const el = (id) => document.getElementById(id);
        if (!el('trailerForm')) return;
        const fields = { per_evening: 'trCount', programmes: 'trProgrammes', seconds: 'trSeconds', start: 'trStart', end: 'trEnd', look: 'trLook', voice: 'trVoice' };
        const states = { made: 'Ready', waiting: 'To be made overnight', older: 'Ready, made with the earlier settings', aired: 'Shown', missed: 'Not shown' };
        let timer = null, channel = null, saved = '';
        const mixed = () => [...el('trMix').querySelectorAll('input:checked')].map(i => i.value);
        const showMix = () => { el('trMix').hidden = el('trLook').value !== 'mix'; };
        const asked = () => {
            const body = { enabled: el('trOn').checked };
            if (body.enabled) {
                Object.entries(fields).forEach(([k, id]) => { body[k] = el(id).type === 'number' ? +el(id).value : el(id).value; });
                if (body.look === 'mix') body.mix = mixed();
            }
            return body;
        };
        const dim = () => Object.values(fields).forEach(id => { el(id).disabled = !el('trOn').checked; });
        // What "Mix them up" picks from: what was saved, or the looks of the one in use.
        let lastLook = '', families = {};
        const paint = (r, form) => {
            if (!r || r.error) return;
            channel = r.channel;
            if (form) {
                el('trLook').innerHTML = r.looks.map(([k, label]) => `<option value="${esc(k)}">${esc(label)}</option>`).join('');
                const gone = r.settings.voice && !r.voices.some(([k]) => k === r.settings.voice);
                el('trVoice').innerHTML = [['', 'Whoever is on the presenter rota'], ...r.voices, ...(gone ? [[r.settings.voice, `${r.settings.voice} (not available: the rota is used)`]] : [])]
                    .map(([k, label]) => `<option value="${esc(k)}">${esc(label)}</option>`).join('');
                el('trOn').checked = r.settings.enabled;
                Object.entries(fields).forEach(([k, id]) => {
                    el(id).value = r.settings[k];
                    if (r.limits[k]) [el(id).min, el(id).max] = r.limits[k];
                });
                families = r.mix || {};
                if (r.settings.look !== 'mix') lastLook = r.settings.look;
                const ticked = r.settings.mix && r.settings.mix.length ? r.settings.mix : families[lastLook] || [];
                el('trMix').innerHTML = r.looks.filter(([k]) => k !== 'mix').map(([k, label]) =>
                    `<label class="check"><input type="checkbox" value="${esc(k)}"${ticked.includes(k) ? ' checked' : ''}> ${esc(label)}</label>`).join('');
                showMix();
                dim();
                saved = JSON.stringify(asked());
            }
            const waiting = r.reels.some(x => x.state === 'waiting' || x.state === 'older');
            el('trBody').innerHTML = r.reels.map(x => `<tr><td>${esc(x.day)} ${esc(x.time)}</td><td>${esc(x.before)}</td>
                <td>${esc(x.titles.join(', ')) || '—'}</td>
                <td>${esc(x.state === 'waiting' && r.making_here ? (r.held ? 'Paused for the picture' : 'Being made') : states[x.state])}</td>
                <td>${x.clip ? `<button type="button" class="btn btn-ghost btn-sm" data-clip="${esc(x.clip)}">Watch</button>` : ''}</td></tr>`).join('')
                || `<tr><td colspan="5">${r.settings.enabled ? 'None booked.' : 'Trailers are off.'}</td></tr>`;
            el('btnTrMake').hidden = !waiting && !r.making;
            el('btnTrMake').disabled = r.making;
            el('btnTrMake').textContent = r.making ? (r.held ? 'Paused while the picture needs the machine' : r.making_here ? 'Making trailers…' : 'Making the other channel’s trailers…')
                : r.reels.some(x => x.state === 'older') ? 'Make them again with these settings' : 'Make the missing ones now';
            clearTimeout(timer);
            if (r.making) timer = setTimeout(async () => paint(await api('/api/promo-reels')), 15000);
        };
        const load = async (form) => paint(await api('/api/promo-reels'), form);
        el('trOn').addEventListener('change', dim);
        el('trLook').addEventListener('change', () => {
            if (el('trLook').value !== 'mix') lastLook = el('trLook').value;
            else if (!mixed().length) el('trMix').querySelectorAll('input').forEach(i => { i.checked = (families[lastLook] || []).includes(i.value); });
            showMix();
        });
        const save = async () => {
            const r = await api('/api/promo-reels', 'POST', asked());
            if (r.error) { toast(r.error, 'err'); return false; }
            const bits = [['added', 'added'], ['removed', 'taken out'], ['changed', 'changed']]
                .filter(([k]) => r.did[k]).map(([k, w]) => `${r.did[k]} ${w}`);
            toast('Trailer settings saved' + (bits.length ? ` — this week: ${bits.join(', ')}` : '')
                + (r.did.no_room ? `. ${r.did.no_room} had no room and will wait until that day is next rebuilt` : '')
                + (!r.reels.some(x => x.state === 'older') ? '' : r.making_here ? '. The ones being made will follow them'
                    : '. Trailers already made keep their old look until you press “Make them again”'), 'ok');
            paint(r, true);
            return true;
        };
        el('trailerForm').addEventListener('submit', (e) => { e.preventDefault(); save(); });
        el('btnTrMake').addEventListener('click', async () => {
            // What is picked on the page is what is made, saved or not.
            if (JSON.stringify(asked()) !== saved && (!el('trailerForm').reportValidity() || !await save())) return;
            const r = await api('/api/promo-reels/make', 'POST', {});
            if (r.error) { toast(r.error, 'err'); return; }
            toast('Making the trailers. It pauses while a big film is on', 'ok');
            setTimeout(load, 1000);
        });
        el('trBody').addEventListener('click', (e) => {
            const name = e.target.dataset.clip;
            if (!name) return;
            el('trVideo').hidden = false;
            el('trVideo').src = `/api/promo-reels/clip/${channel}/${name}`;
            el('trVideo').play().catch(() => {});
        });
        el('trVideo').addEventListener('error', () => {
            if (el('trVideo').getAttribute('src')) toast('That trailer could not be played here. Reload the page and try again', 'err');
        });
        // One of the channel's own designs (trailer_looks.js) was made, changed, chosen or deleted.
        document.addEventListener('trailer-looks-changed', () => { if (JSON.stringify(asked()) === saved) load(true); });
        load(true);
    })();

    // downloader (yt-dlp) — paste URL, download to staging, then sort
    let downloadDestFolders = [];

    async function loadDownloadDestFolders() {
        if (downloadDestFolders.length) return downloadDestFolders;
        const [r, ch] = await Promise.all([api('/api/media-sources/config'), api('/api/channels')]);
        // A source that every channel takes only PART of (its line-up names
        // top-level folders and not the whole source) is split by channel:
        // saving to its top would put a file on no channel at all. Offer the
        // folders the channels actually use instead, saying which channels
        // each one feeds. Worked out from the channels' own line-ups, so it
        // follows whatever layout a station has — it used to be this box's
        // per-channel folder names typed in.
        const chans = (ch && ch.channels) || [];
        const splitFolders = (src) => {
            const uses = new Map();          // top-level folder -> [channel names]
            for (const c of chans) {
                if (c.sources && !c.sources.includes(src)) continue;
                const f = (c.folders || {})[src];
                if (!f || !f.length || f.includes('')) return null;   // someone takes it whole
                for (const top of new Set(f.map(x => x.split('/')[0]).filter(Boolean))) {
                    if (!uses.has(top)) uses.set(top, []);
                    uses.get(top).push(c.name);
                }
            }
            return uses.size ? uses : null;
        };
        const seen = new Set();
        downloadDestFolders = (r && r.sources || [])
            .filter(s => s.path && !seen.has(s.path) && seen.add(s.path))
            .flatMap(s => {
                const split = splitFolders(s.name);
                if (!split) return [{ name: s.name, path: s.path, source: s.name }];
                return [...split.entries()].sort((a, b) => a[0].localeCompare(b[0])).map(([top, names]) => ({
                    name: `${s.name}: ${top} (${names.length === chans.length && chans.length > 1 ? 'all channels' : names.join(', ')})`,
                    path: `${s.path.replace(/\/+$/, '')}/${top}`, source: s.name }));
            });
        return downloadDestFolders;
    }

    function renderStaged(files) {
        const tbody = document.getElementById('stagedBody');
        // The list reloads under the user — on its own while a download runs, and
        // after every move — so carry the per-row state across the re-render.
        // Losing it silently is how you tick twenty files, have the table
        // refresh, and then move whatever handful stayed ticked.
        const prev = new Map();
        tbody.querySelectorAll('tr[data-file]').forEach(tr => {
            prev.set(tr.dataset.file, {
                checked: tr.querySelector('.staged-check').checked,
                dest: tr.querySelector('.staged-dest').value,
            });
        });
        if (!files || !files.length) {
            tbody.innerHTML = '<tr><td colspan="5" class="empty">Nothing staged — download something above</td></tr>';
            syncStagedSelectAll();
            updateStagedBulkBar();
            return;
        }
        const opts = downloadDestFolders.map(f =>
            `<option value="${f.path.replace(/"/g, '&quot;')}">${f.name}</option>`).join('');
        tbody.innerHTML = files.map(f => {
            const fn = f.filename.replace(/"/g, '&quot;');
            return `
            <tr data-file="${fn}">
                <td><input type="checkbox" class="staged-check"></td>
                <td title="${fn}"><span class="file-play" data-play-staged="1"
                    title="Preview in your browser (not on air)">${esc(f.filename)}</span></td>
                <td class="muted">${f.size_human}</td>
                <td>
                    <div class="path-row">
                        <select class="staged-dest">${opts}</select>
                        <button type="button" class="btn btn-ghost btn-sm staged-browse" title="Send to any folder">📂</button>
                    </div>
                </td>
                <td>
                    <button class="btn btn-sm staged-move">Move</button>
                    <button class="btn btn-sm staged-delete">Delete</button>
                </td>
            </tr>`;
        }).join('');
        tbody.querySelectorAll('tr[data-file]').forEach(tr => {
            const was = prev.get(tr.dataset.file);
            if (!was) return;                       // newly arrived: leave unticked
            tr.querySelector('.staged-check').checked = was.checked;
            if (was.dest) restoreSelectValue(tr.querySelector('.staged-dest'), was.dest);
        });
        syncStagedSelectAll();
        updateStagedBulkBar();
    }

    // A folder chosen through 📂 Browse… isn't one of the media sources, so
    // rebuilding a destination <select> from that list drops it and quietly
    // resets the box to "Send to…". Put the option back before restoring.
    function restoreSelectValue(sel, value) {
        if (!value) return;
        if (!Array.from(sel.options).some(o => o.value === value)) {
            const opt = document.createElement('option');
            opt.value = value;
            opt.textContent = value;
            sel.appendChild(opt);
        }
        sel.value = value;
    }

    function syncStagedSelectAll() {
        const all = document.getElementById('stagedSelectAll');
        const boxes = document.querySelectorAll('#stagedBody .staged-check');
        const checked = document.querySelectorAll('#stagedBody .staged-check:checked');
        all.checked = boxes.length > 0 && checked.length === boxes.length;
        all.indeterminate = checked.length > 0 && checked.length < boxes.length;
    }

    function updateStagedBulkBar() {
        const checked = document.querySelectorAll('#stagedBody .staged-check:checked');
        const bar = document.getElementById('stagedBulkBar');
        bar.style.display = checked.length ? 'flex' : 'none';
        document.getElementById('stagedBulkCount').textContent = `${checked.length} selected`;
    }

    function populateStagedBulkDest() {
        const sel = document.getElementById('stagedBulkDest');
        const current = sel.value;
        sel.innerHTML = '<option value="">Send to…</option>' +
            downloadDestFolders.map(f => `<option value="${f.path.replace(/"/g, '&quot;')}">${f.name}</option>`).join('');
        restoreSelectValue(sel, current);
    }

    document.getElementById('stagedSelectAll').addEventListener('change', (e) => {
        document.querySelectorAll('#stagedBody .staged-check').forEach(c => { c.checked = e.target.checked; });
        syncStagedSelectAll();
        updateStagedBulkBar();
    });

    document.getElementById('stagedBody').addEventListener('change', (e) => {
        if (e.target.classList.contains('staged-check')) {
            syncStagedSelectAll();
            updateStagedBulkBar();
        }
    });

    document.getElementById('stagedBulkClear').addEventListener('click', () => {
        document.querySelectorAll('#stagedBody .staged-check').forEach(c => { c.checked = false; });
        syncStagedSelectAll();
        updateStagedBulkBar();
    });

    document.getElementById('stagedBulkBrowse').addEventListener('click', async () => {
        const chosen = await pickFolder('');
        if (!chosen) return;
        restoreSelectValue(document.getElementById('stagedBulkDest'), chosen);
    });

    function selectedStagedFilenames() {
        return Array.from(document.querySelectorAll('#stagedBody .staged-check:checked'))
            .map(c => c.closest('tr').dataset.file);
    }

    document.getElementById('stagedBulkMove').addEventListener('click', async () => {
        const filenames = selectedStagedFilenames();
        const dest = document.getElementById('stagedBulkDest').value;
        if (!filenames.length) return;
        if (!dest) { toast('Pick a destination first', 'err'); return; }
        const r = await api('/api/downloads/move-many', 'POST', { filenames, dest });
        if (r.error) { toast(r.error, 'err'); return; }
        const errCount = Object.keys(r.errors || {}).length;
        toast(errCount ? `Moved ${r.moved.length}, ${errCount} failed` : `Moved ${r.moved.length} file(s)`, errCount ? 'err' : 'ok');
        loadStagedDownloads();
    });

    document.getElementById('stagedBulkDelete').addEventListener('click', async () => {
        const filenames = selectedStagedFilenames();
        if (!filenames.length) return;
        if (!confirm(`Delete ${filenames.length} file(s)? This cannot be undone.`)) return;
        const r = await api('/api/downloads/delete-many', 'POST', { filenames });
        if (r.error) { toast(r.error, 'err'); return; }
        const errCount = Object.keys(r.errors || {}).length;
        toast(errCount ? `Deleted ${r.deleted.length}, ${errCount} failed` : `Deleted ${r.deleted.length} file(s)`, errCount ? 'err' : 'ok');
        loadStagedDownloads();
    });

    function populateDownloadDest() {
        const opts = '<option value="">Staging folder (sort afterwards)</option>' +
            downloadDestFolders.map(f =>
                `<option value="${f.path.replace(/"/g, '&quot;')}">${f.name}</option>`).join('');
        ['downloadDest', 'downloadSearchDest'].forEach(id => {
            const sel = document.getElementById(id);
            if (!sel) return;
            const current = sel.value;
            const wish = sel.querySelector('option[data-wish]');
            sel.innerHTML = opts;
            if (wish) sel.appendChild(wish);
            sel.value = current;
        });
    }

    loadStagedDownloads = async function () {
        await loadDownloadDestFolders();
        populateDownloadDest();
        populateStagedBulkDest();
        const r = await api('/api/downloads/staged');
        renderStaged(r && r.files);
        renderIncomplete((r && r.incomplete) || []);
        renderLeftovers((r && r.leftovers) || []);
    };

    // Unfinished downloads: .part files a failed download left in staging.
    // The table hides them (they aren't playable), so a download that failed
    // part-way left the list empty with no hint why, while the leftovers built
    // up on the NAS. Say so under the table, and offer to clear them.
    // Pieces left in staging by videos that have since finished (a re-download
    // often comes in another format, so its old .part is never reused). Not
    // "unfinished" — just space to reclaim.
    function renderLeftovers(items) {
        let el = document.getElementById('stagedLeftovers');
        if (!el) {
            el = document.createElement('div');
            el.id = 'stagedLeftovers';
            el.className = 'hint';
            el.style.marginTop = '8px';
            (document.getElementById('stagedIncomplete') || document.getElementById('stagedTable')).after(el);
        }
        if (!items.length) { el.innerHTML = ''; return; }
        const bytes = items.reduce((n, i) => n + (i.size || 0), 0);
        const size = bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round(bytes / 1e6))} MB`;
        const vids = new Set(items.map(i => i.video_id || i.filename)).size;
        el.innerHTML = `<b>${items.length} leftover piece${items.length === 1 ? '' : 's'}</b> (${size}) from ${vids} video${vids === 1 ? '' : 's'}
            that ${vids === 1 ? 'has' : 'have'} since finished downloading — not needed any more.
            <button type="button" class="btn btn-ghost btn-sm" id="stagedTidyLeftovers" style="margin-left:6px">🗑 Tidy up</button>`;
        el.querySelector('#stagedTidyLeftovers').addEventListener('click', async () => {
            if (!confirm(`Delete ${items.length} leftover piece${items.length === 1 ? '' : 's'} (${size}) from staging?\n\nEach belongs to a video that is already downloaded and in the library or staging. Nothing finished is touched.`)) return;
            const res = await api('/api/downloads/staged/incomplete?which=leftovers', 'DELETE');
            const n = (res && res.deleted || []).length, bad = Object.keys((res && res.errors) || {}).length;
            toast(`Tidied ${n} file${n === 1 ? '' : 's'}${bad ? ` · ${bad} could not be deleted` : ''}`, bad ? 'err' : 'ok');
            loadStagedDownloads();
        });
    }

    function renderIncomplete(items) {
        let el = document.getElementById('stagedIncomplete');
        if (!el) {
            el = document.createElement('div');
            el.id = 'stagedIncomplete';
            el.className = 'hint';
            el.style.marginTop = '8px';
            document.getElementById('stagedTable').after(el);
        }
        if (!items.length) { el.innerHTML = ''; return; }
        // One row per VIDEO: the YouTube id is the last [xxxxxxxxxxx] in the
        // name (the downloader's "%(title)s [%(id)s]" pattern), and a video can
        // leave more than one .part (separate picture and sound streams).
        const byId = new Map();
        for (const i of items) {
            const ids = [...i.filename.matchAll(/\[([A-Za-z0-9_-]{11})\]/g)];
            const id = ids.length ? ids[ids.length - 1][1] : null;
            const key = id || i.filename;
            const name = i.filename.replace(/\s*\[[A-Za-z0-9_-]{11}\].*$/, '').replace(/\.part$/, '');
            const g = byId.get(key) || { id, name, size: 0 };
            g.size += i.size || 0;
            byId.set(key, g);
        }
        const vids = [...byId.values()];
        const fmt = (n) => n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : `${Math.max(1, Math.round(n / 1e6))} MB`;
        const total = fmt(vids.reduce((n, v) => n + v.size, 0));
        el.innerHTML = `<b>${vids.length} unfinished download${vids.length > 1 ? 's' : ''}</b> (${total}) left in staging —
            YouTube stopped sending them part-way. Tick any to download again: each carries on from where it stopped.
            <details style="margin-top:4px"><summary>Show them</summary>
                <label style="display:flex;gap:8px;align-items:center;margin:6px 0 2px;font-weight:600">
                    <input type="checkbox" data-inc-all style="width:auto"> All</label>
                <div>${vids.map((v, k) => `<label style="display:flex;gap:8px;align-items:center;margin:2px 0">
                    <input type="checkbox" data-inc="${k}" style="width:auto"${v.id ? '' : ' disabled title="No YouTube id in the name — can only be cleared"'}>
                    <span>${esc(v.name)} <span class="muted">${fmt(v.size)}</span></span></label>`).join('')}</div>
                <button type="button" class="btn btn-primary btn-sm" data-inc-redo disabled style="margin-top:6px">⟳ Download again</button>
            </details>
            <button type="button" class="btn btn-ghost btn-sm" id="stagedClearIncomplete" style="margin-top:6px">🗑 Clear unfinished downloads</button>`;
        const boxes = [...el.querySelectorAll('[data-inc]:not(:disabled)')];
        const redo = el.querySelector('[data-inc-redo]');
        const all = el.querySelector('[data-inc-all]');
        const sync = () => {
            const n = boxes.filter(b => b.checked).length;
            redo.disabled = !n;
            redo.textContent = n ? `⟳ Download ${n} again` : '⟳ Download again';
            all.checked = n > 0 && n === boxes.length;
        };
        boxes.forEach(b => b.addEventListener('change', sync));
        all.addEventListener('change', () => { boxes.forEach(b => { b.checked = all.checked; }); sync(); });
        redo.addEventListener('click', async () => {
            const picked = boxes.filter(b => b.checked).map(b => vids[+b.dataset.inc]);
            if (!picked.length) return;
            redo.disabled = true;
            // Into STAGING (dest ''), where the .part files are, so yt-dlp
            // resumes them rather than starting afresh somewhere else.
            const res = await api('/api/downloads/fetch-many', 'POST', {
                urls: picked.map(v => `https://www.youtube.com/watch?v=${v.id}`),
                titles: picked.map(v => v.name), dest: '' });
            if (!res || res.error) { toast((res && res.error) || 'Could not queue them', 'err'); sync(); return; }
            toast(`Queued ${picked.length} to download again — they resume into staging`, 'ok');
            refreshDownloadQueue();
        });
        el.querySelector('#stagedClearIncomplete').addEventListener('click', async () => {
            if (!confirm(`Delete ${vids.length} unfinished download${vids.length > 1 ? 's' : ''} (${total}) from staging?\n\nThey can't be played. Downloading a video again starts it from scratch once its partial file is gone.`)) return;
            const res = await api('/api/downloads/staged/incomplete', 'DELETE');
            const n = (res && res.deleted || []).length, bad = Object.keys((res && res.errors) || {}).length;
            toast(`Cleared ${n} file${n === 1 ? '' : 's'}${bad ? ` · ${bad} could not be deleted` : ''}`, bad ? 'err' : 'ok');
            loadStagedDownloads();
        });
    }

    document.getElementById('refreshStagedBtn').addEventListener('click', loadStagedDownloads);

    document.getElementById('stagedBody').addEventListener('click', async (e) => {
        const row = e.target.closest('tr[data-file]');
        if (!row) return;
        const filename = row.dataset.file;
        if (e.target.closest('[data-play-staged]')) {
            previewFile(`/api/downloads/staged/file?filename=${encodeURIComponent(filename)}`, filename);
        } else if (e.target.classList.contains('staged-browse')) {
            const chosen = await pickFolder('');
            if (!chosen) return;
            restoreSelectValue(row.querySelector('.staged-dest'), chosen);
        } else if (e.target.classList.contains('staged-move')) {
            const dest = row.querySelector('.staged-dest').value;
            if (!dest) { toast('Add a media source folder first, or use 📂 Browse…', 'err'); return; }
            e.target.disabled = true;
            const r = await api('/api/downloads/move', 'POST', { filename, dest });
            if (r.error) { toast(r.error, 'err'); e.target.disabled = false; return; }
            toast(`Moved to ${dest}`, 'ok');
            loadStagedDownloads();
        } else if (e.target.classList.contains('staged-delete')) {
            if (!confirm(`Delete "${filename}"? This cannot be undone.`)) return;
            const r = await api('/api/downloads/delete', 'POST', { filename });
            if (r.error) { toast(r.error, 'err'); return; }
            toast('Deleted', 'ok');
            loadStagedDownloads();
        }
    });

    // The queue view, shared by "paste a URL" and "search + tick results" —
    // both just add to the same backend queue (download_queue.py), so listing
    // and reporting is identical either way. Nothing here disables the submit
    // button: being able to queue the next one WHILE this one runs is the point.
    let _dlPoll = null, _dlEvery = 0;
    const _dlHandled = new Set();     // job ids whose completion we've acted on
    const _dlOpen = new Set();        // job ids whose list of videos is open: the rows are redrawn as it works
    let _stagedRefreshedAt = 0;       // throttle for the mid-download staging refresh

    function renderDownloadQueueRows(jobs) {
        const box = document.getElementById('downloadQueue');
        if (!box) return;
        if (!jobs.length) { box.innerHTML = '<p class="empty">Nothing queued.</p>'; return; }
        const icon = { queued: '⏳', running: '⬇️', done: '✅', error: '⚠️', cancelled: '⛔' };
        const esc = (s) => String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
        box.innerHTML = jobs.map(j => {
            const p = j.progress || {};
            let detail = '';
            if (j.status === 'running') {
                const bits = [];
                if (p.current) bits.push(esc(p.current));
                if (p.percent) bits.push(p.percent);
                if (p.total) bits.push(`item ${p.done || 0}/${p.total}`);
                detail = p.status === 'resting' ? ['a short rest before the next one', ...bits].join(' · ')
                    : bits.join(' · ') || 'starting…';
            } else if (j.status === 'done') {
                const s = j.summary || {};
                const where = s.staged ? 'staging' : (downloadDestFolders.find(f => f.path === s.dest)?.name || s.dest);
                const failed = Math.max(0, (s.requested || 0) - (s.downloaded || 0));
                detail = `${s.downloaded || 0} file(s) → ${esc(where)}`
                    + (failed && (s.errors || []).length ? ` · ${failed} failed: ${esc(s.errors[s.errors.length - 1])}` : '');
            } else if (j.status === 'error') {
                detail = esc(j.error || 'failed');
            } else if (j.status === 'cancelled') {
                detail = 'cancelled';
            } else {
                detail = j.held ? 'waiting for YouTube' : 'waiting';
            }
            const cancellable = j.status === 'queued' || j.status === 'running';
            // Each video in a multi-video job, with its own ✕ (2026-12-14).
            const items = j.items || [];
            const itIcon = { waiting: '⏳', downloading: '⬇️', done: '✅', failed: '⚠️',
                             skipped: '⛔', skipping: '⛔', cancelled: '⛔', retried: '🔁' };
            const itText = { waiting: 'waiting', downloading: 'downloading', done: 'done', failed: 'failed',
                             skipped: 'skipped', skipping: 'skipping…', cancelled: 'cancelled', retried: 'tried again' };
            const vidName = (it) => {
                if (it.title) return cleanTitle(it.title);
                const m = it.url.match(/[?&]v=([A-Za-z0-9_-]{11})/);
                return m ? `YouTube video ${m[1]}` : it.url;
            };
            const counts = items.reduce((c, it) => { c[it.status] = (c[it.status] || 0) + 1; return c; }, {});
            const sumLine = ['downloading', 'waiting', 'done', 'failed', 'retried', 'skipped', 'cancelled']
                .filter(k => counts[k]).map(k => `${counts[k]} ${itText[k]}`).join(' · ');
            const itemRows = items.map((it, k) => {
                const live = cancellable && (it.status === 'waiting' || it.status === 'downloading');
                return `<div class="dlq-item dlq-${it.status}">
                    <span>${itIcon[it.status] || '•'}</span>
                    <span class="dlq-name" title="${esc(it.url)}">${esc(vidName(it))}</span>
                    <span class="muted dlq-state" title="${esc(it.error || '')}">${it.status === 'downloading' && p.percent ? esc(p.percent) : itText[it.status] || esc(it.status)}${it.status === 'failed' && it.error ? ': ' + esc(it.error) : ''}</span>
                    ${live ? `<button type="button" class="btn btn-ghost btn-sm dlq-x" data-dl-skip="${j.id}:${k}" title="Cancel just this video">✕</button>`
                           : it.status === 'failed' ? `<button type="button" class="btn btn-ghost btn-sm dlq-x" data-dl-retry="${j.id}:${k}" title="Try this video again" aria-label="Try this video again">↻</button>`
                           : '<span class="dlq-x"></span>'}
                </div>`;
            }).join('');
            const itemList = !items.length ? '' : cancellable
                ? `<div class="dlq-items">${itemRows}</div>`
                : `<details class="dlq-items" data-dl-list="${j.id}"${_dlOpen.has(j.id) ? ' open' : ''}><summary class="muted">${items.length} video${items.length === 1 ? '' : 's'}: ${esc(sumLine)}</summary>${itemRows}</details>`;
            // Failed ones can be asked for again: they join the back of the queue.
            const again = items.length ? counts.failed || 0 : (j.status === 'error' && !j.retried ? 1 : 0);
            const retryBtn = again ? `<button type="button" class="btn btn-ghost btn-sm" data-dl-retry="${j.id}" title="Try what failed again">Retry${again > 1 ? ` ${again} failed` : ''}</button>` : '';
            return `<div class="dlq-job" style="padding:5px 0;border-bottom:1px solid var(--line)">
              <div class="stack-row" style="gap:8px;align-items:center">
                <span>${icon[j.status] || '•'}</span>
                <span style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap"
                      title="${esc(j.label)}">${esc(j.label)}${items.length && cancellable ? ` <span class="muted">· ${esc(sumLine)}</span>` : ''}</span>
                <span class="muted" style="flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${detail}</span>
                ${retryBtn}
                ${cancellable ? `<button type="button" class="btn btn-danger btn-sm" data-dl-cancel="${j.id}" title="Cancel this whole download${items.length > 1 ? ` (all ${items.length} videos)` : ''}">Cancel${items.length > 1 ? ' all' : ''}</button>`
                              : retryBtn ? '' : '<span style="width:62px"></span>'}
              </div>
              ${itemList}
            </div>`;
        }).join('');
        box.querySelectorAll('[data-dl-list]').forEach(d => {
            d.addEventListener('toggle', () => {
                // A list being replaced by its redrawn self is not somebody closing it.
                if (d.isConnected) _dlOpen[d.open ? 'add' : 'delete'](Number(d.dataset.dlList));
            });
        });
        box.querySelectorAll('[data-dl-retry]').forEach(b => {
            b.addEventListener('click', async () => {
                const [jid, k] = b.dataset.dlRetry.split(':');
                b.disabled = true;
                const r = await api(`/api/downloads/queue/${jid}${k === undefined ? '' : `/items/${k}`}/retry`, 'POST');
                if (!r || r.error) { toast((r && r.error) || 'Could not try it again', 'err'); b.disabled = false; return; }
                toast('Added to the end of the queue', 'ok');
                refreshDownloadQueue();
            });
        });
        box.querySelectorAll('[data-dl-skip]').forEach(b => {
            b.addEventListener('click', async () => {
                const [jid, k] = b.dataset.dlSkip.split(':');
                b.disabled = true;
                const r = await api(`/api/downloads/queue/${jid}/items/${k}`, 'DELETE');
                if (!r || r.error) { toast((r && r.error) || 'Could not cancel it', 'err'); b.disabled = false; return; }
                toast(r.status === 'skipping' ? 'Stopping that video — the rest carry on' : 'Taken out of the queue', 'ok');
                refreshDownloadQueue();
            });
        });
        box.querySelectorAll('[data-dl-cancel]').forEach(b => {
            b.addEventListener('click', async () => {
                b.disabled = true;
                const r = await api(`/api/downloads/queue/${b.dataset.dlCancel}`, 'DELETE');
                if (r && r.error) { toast(r.error, 'err'); b.disabled = false; return; }
                toast(r.status === 'cancelling' ? 'Cancelling…' : 'Cancelled', 'ok');
                refreshDownloadQueue();
            });
        });
    }

    // The YouTube login for downloads: the page only ever hears whether there is one.
    let _ytLogin = { set: false };
    function showYtLogin(r) {
        if (!r || r.error) return;
        _ytLogin = r;
        const since = r.added_at ? new Date(r.added_at * 1000).toLocaleDateString('en-GB', { day: 'numeric', month: 'long' }) : '';
        document.getElementById('ytLoginState').textContent = !r.set ? '(optional)' : r.ended ? '⚠️ ended by YouTube: put in a new one' : `✅ saved ${since}`;
        document.getElementById('btnYtLoginRemove').hidden = !r.set;
        document.getElementById('btnYtLoginSave').textContent = r.set ? 'Save new login' : 'Save login';
    }
    document.getElementById('btnYtLoginSave')?.addEventListener('click', async (e) => {
        const file = document.getElementById('ytLoginFile'), text = document.getElementById('ytLoginText'), msg = document.getElementById('ytLoginMsg');
        e.target.disabled = true;
        const f = file.files[0];
        const r = f && f.size > 2000000 ? { error: 'That is too big to be a cookies file' }
            : await api('/api/downloads/youtube-login', 'POST', { cookies: f ? await f.text() : text.value });
        e.target.disabled = false;
        if (!r || r.error) { msg.textContent = (r && r.error) || 'It could not be saved'; return; }
        file.value = ''; text.value = '';
        msg.textContent = r.trying ? 'Saved. Trying what was waiting now.' : 'Saved. The next YouTube download uses it.';
        refreshDownloadQueue();
    });
    document.getElementById('btnYtLoginRemove')?.addEventListener('click', async () => {
        if (!confirm('Remove the YouTube login from this machine?')) return;
        const r = await api('/api/downloads/youtube-login', 'DELETE');
        document.getElementById('ytLoginMsg').textContent = r && !r.error ? 'Removed.' : 'It could not be removed';
        refreshDownloadQueue();
    });

    // YouTube refuses a connection that has asked for too much, for a while.
    function showDownloadHold(hold, waiting) {
        const box = document.getElementById('downloadHold');
        if (!box) return;
        box.hidden = !hold;
        if (!hold) { box.innerHTML = ''; return; }
        const t = new Date(hold.until * 1000);
        const day = t.toDateString() === new Date().toDateString() ? '' : ` on ${t.toLocaleDateString('en-GB', { weekday: 'long' })}`;
        const at = t.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });
        box.innerHTML = `⏸️ <strong>YouTube is refusing this connection for now</strong>, because of too many requests. `
            + (waiting ? `Nothing in the queue is lost: it will be tried again at ${at}${day}.` : `Anything you add from there will wait until ${at}${day}.`)
            + ` ${_ytLogin.set && !_ytLogin.ended ? 'It refused the saved login too.' : 'A spare YouTube login, below, may get round it.'} Other sites still work. `
            + (waiting ? '<button type="button" class="btn btn-ghost btn-sm" title="If YouTube still refuses, the next wait is longer">Try now</button>' : '');
        box.querySelector('button')?.addEventListener('click', async (e) => {
            e.target.disabled = true;
            const r = await api('/api/downloads/queue/go', 'POST');
            if (!r || r.error) toast((r && r.error) || 'Could not try it', 'err');
            else toast('Trying YouTube again, within a few seconds', 'ok');
            refreshDownloadQueue();
        });
    }

    refreshDownloadQueue = async function () {
        const r = await api('/api/downloads/queue');
        const jobs = (r && r.jobs) || [];
        renderDownloadQueueRows(jobs);
        showYtLogin(r && r.login);
        showDownloadHold(r && r.hold, jobs.some(j => j.held));

        // Per-job completion side effects, once each. The station has already
        // looked at the folder by the time it calls a job done.
        let finished = false, inLibrary = false;
        for (const j of jobs) {
            if (j.status !== 'done' || _dlHandled.has(j.id)) continue;
            _dlHandled.add(j.id);
            if (!(j.summary || {}).staged) inLibrary = true;
            finished = true;
        }
        if (inLibrary) loadWishList();
        if (finished) loadStagedDownloads();
        for (const j of jobs) {
            if (j.status === 'error' && !_dlHandled.has(j.id)) {
                _dlHandled.add(j.id);
                toast(j.error || 'Download failed', 'err');
            }
        }

        const busy = jobs.some(j => j.status === 'queued' || j.status === 'running');

        // A playlist job drops files into staging one at a time, but the
        // completion hook above only fires once at the very end — so all through
        // a long job the staging table showed the files as of the last finished
        // job and nothing since. Tick "select all" on that stale table and you
        // move only what it happened to be showing, then the rest appear on the
        // post-move refresh looking exactly as if the move hadn't worked. Keep
        // it current as the files land; throttled, since each refresh lists a
        // folder that usually lives on the NAS.
        const moving = jobs.some(j => j.status === 'running' || (j.status === 'queued' && !j.held));
        if (moving && Date.now() - _stagedRefreshedAt > 5000) {
            _stagedRefreshedAt = Date.now();
            loadStagedDownloads();
        }

        const statusEl = document.getElementById('downloadStatus');
        if (statusEl) {
            const running = jobs.find(j => j.status === 'running');
            const waiting = jobs.filter(j => j.status === 'queued').length;
            statusEl.textContent = running
                ? `Downloading${waiting ? ` — ${waiting} more waiting` : ''}…`
                : '';
        }
        // Poll only while something is actually happening, and seldom while it
        // only waits for YouTube: that can be a day.
        const every = moving ? 1500 : busy ? 15000 : 0;
        if (every !== _dlEvery) {
            clearInterval(_dlPoll);
            _dlPoll = every ? setInterval(refreshDownloadQueue, every) : null;
            _dlEvery = every;
        }
    };

    document.getElementById('btnClearFinishedDownloads')?.addEventListener('click', async () => {
        const r = await api('/api/downloads/queue/finished', 'DELETE');
        if (r && r.error) { toast(r.error, 'err'); return; }
        toast(`Cleared ${r.removed || 0}`, 'ok');
        refreshDownloadQueue();
    });

    document.getElementById('downloadForm').addEventListener('submit', async (e) => {
        e.preventDefault();
        const url = document.getElementById('downloadUrl').value.trim();
        if (!url) return;
        const dest = document.getElementById('downloadDest').value;
        // Already on the station? Ask before fetching it again.
        const chk = await api(`/api/downloads/check?url=${encodeURIComponent(url)}`);
        if (chk && chk.have && !confirm(`This video is already on the station:\n\n${chk.have.path}\n\nDownload it again anyway?`)) return;
        const started = await api('/api/downloads/fetch', 'POST', { url, dest });
        if (started.error) { toast(started.error, 'err'); return; }
        // Clear the box straight away so the next URL can be pasted in behind
        // this one — the whole point of the queue.
        document.getElementById('downloadUrl').value = '';
        toast('Added to the download queue', 'ok');
        refreshDownloadQueue();
    });

    // ---- Wish list: what this channel would like to have (wish_list.py) ----
    let _wish = null, _wishEditing = '';
    const wEl = (id) => document.getElementById(id);

    loadWishList = async function () { wishShow(await api('/api/wish-list')); };

    function wishShow(r) {
        if (r.error) { if (_wish) toast(r.error, 'err'); else wEl('wishList').innerHTML = `<p class="hint">${esc(r.error)}</p>`; return false; }
        _wish = r;
        wEl('wishFor').textContent = `(for ${r.channel})`;
        const o = r.offer;
        if (r.folder) {
            wEl('wishFolder').innerHTML = `<p class="hint">New programmes go in <strong>${esc(r.folder)}</strong>, in a folder for each type and title.`
                + (r.ready ? '' : ' <strong class="warn">That folder cannot be reached at the moment.</strong>')
                + (r.also_on.length ? ` <strong class="warn">${esc(r.also_on.join(' and '))} can show them too</strong>, because ${r.also_on.length > 1 ? 'they use' : 'it uses'} the whole of that library folder. Change it under Station › Channels.` : '') + '</p>';
        } else if (o.sources.length) {
            wEl('wishFolder').innerHTML = `<p class="hint">This channel has no folder of its own yet, so downloads go to staging.</p>
                <div class="path-row"><select id="wishSource" aria-label="Inside">${o.sources.map(s => `<option value="${esc(s.name)}">${esc(s.name)} (${esc(s.path)})</option>`).join('')}</select>
                <input type="text" id="wishFolderName" value="${esc(o.folder)}" maxlength="80" aria-label="Folder name">
                <button type="button" class="btn btn-sm" id="btnWishFolder">Create this folder</button></div>`;
        } else wEl('wishFolder').innerHTML = '';
        const types = [...new Set(r.titles.map(t => t.type))].sort();
        wEl('wishTypes').innerHTML = types.map(t => `<option value="${esc(t)}">`).join('');
        const have = (t) => !t.files ? '' : `<span class="wish-have ${t.here ? 'is-here' : ''}">✓ Have it: ${t.files} file${t.files > 1 ? 's' : ''}${t.here === t.files ? '' : t.here ? `, ${t.here} on this channel` : ', not on this channel'}</span>`;
        const limits = (t) => [t.min_mins && t.max_mins ? `${t.min_mins} to ${t.max_mins} min` : t.min_mins ? `${t.min_mins} min or longer` : t.max_mins ? `up to ${t.max_mins} min` : '',
            t.count ? `${t.count} at a time` : ''].filter(Boolean).join(', ');
        const starter = r.starters.map(s => `<button type="button" class="btn btn-ghost btn-sm" data-wish-starter="${esc(s.id)}">Add the “${esc(s.name)}” list (${s.count})</button>`).join(' ');
        wEl('wishList').innerHTML = types.map(type => {
            const mine = r.titles.filter(t => t.type === type);
            return `<h3 class="wish-group">${esc(type)} <span class="hint-inline">${mine.length}, have ${mine.filter(t => t.files).length}</span></h3>` + mine.map(t =>
                `<div class="wish-row" data-wish="${esc(t.id)}"><span class="wish-name">${esc(t.name)}${limits(t) ? `<span class="wish-note">${esc(limits(t))}</span>` : ''}${t.note ? `<span class="wish-note">${esc(t.note)}</span>` : ''}</span>
                 <span>${have(t)}</span><span class="wish-acts"><button type="button" class="btn btn-sm" data-wish-do="search">🔍 Search</button>
                 <button type="button" class="btn btn-ghost btn-sm" data-wish-do="edit" aria-label="Change ${esc(t.name)}">✎</button>
                 <button type="button" class="btn btn-ghost btn-sm" data-wish-do="remove" aria-label="Take ${esc(t.name)} off the list">✕</button></span></div>`).join('');
        }).join('') + (r.titles.length ? '' : `<p class="empty">Nothing on the list yet.</p><p>${starter}</p>`);
        return true;
    }

    async function wishChange(what, body) {
        const r = await api(`/api/wish-list/${what}`, 'POST', body);
        if (r.error) { toast(r.error, 'err'); return false; }
        return wishShow(r);
    }

    function wishForm(t) {
        _wishEditing = t ? t.id : '';
        wEl('wishName').value = t ? t.name : ''; wEl('wishType').value = t ? t.type : '';
        wEl('wishSearch').value = t ? t.search : ''; wEl('wishKind').value = t ? t.kind : 'both';
        wEl('wishNote').value = t ? t.note : '';
        wEl('wishMin').value = t?.min_mins || ''; wEl('wishMax').value = t?.max_mins || ''; wEl('wishCount').value = t?.count || '';
        wEl('wishForm').hidden = false; wEl('wishName').focus();
    }

    // Search with the title's own words, and offer its own folder to save in.
    function wishFind(t) {
        wEl('downloadSearchQuery').value = t.search;
        wEl('downloadSearchKind').value = t.kind;
        wEl('downloadSearchLength').value = t.min_mins || t.max_mins ? 'custom' : '';
        wEl('downloadSearchMinMin').value = t.min_mins || ''; wEl('downloadSearchMaxMin').value = t.max_mins || '';
        wEl('downloadSearchCount').value = t.count || '';
        wEl('downloadSearchLength').dispatchEvent(new Event('change'));
        const sel = wEl('downloadSearchDest');
        sel.querySelector('option[data-wish]')?.remove();
        sel.value = '';
        if (t.dest && _wish.ready) {
            const o = new Option(`${t.type} › ${t.name}`, t.dest, true, true);
            o.dataset.wish = t.id; o.title = t.dest;
            sel.appendChild(o);
        }
        wEl('downloadSearchCard').classList.remove('collapsed');
        wEl('downloadSearchCard').scrollIntoView({ behavior: 'smooth' });
        wEl('downloadSearchForm').dispatchEvent(new Event('submit', { cancelable: true }));
    }

    wEl('btnWishAdd').onclick = () => { wEl('wishCard').classList.remove('collapsed'); wishForm(null); };
    wEl('btnWishCancel').onclick = () => { wEl('wishForm').hidden = true; };
    wEl('wishForm').onsubmit = async (e) => {
        e.preventDefault();
        const val = (id) => wEl(id).value.trim();
        const t = { name: val('wishName'), type: val('wishType'), search: val('wishSearch'), kind: val('wishKind'), note: val('wishNote'),
                    min_mins: val('wishMin'), max_mins: val('wishMax'), count: val('wishCount') };
        if (_wishEditing) t.id = _wishEditing;
        if (await wishChange('title', t)) wEl('wishForm').hidden = true;
    };
    wEl('wishFolder').onclick = async (e) => {
        if (e.target.id !== 'btnWishFolder') return;
        const source = wEl('wishSource').value, folder = wEl('wishFolderName').value.trim();
        const path = _wish.offer.sources.find(s => s.name === source).path.replace(/\/+$/, '');
        if (!folder || !confirm(`Create this folder and let this channel show what is in it?\n\n${path}/${folder}\n\nNothing already in the library is moved.`)) return;
        if (await wishChange('folder', { source, folder })) { downloadDestFolders = []; await loadDownloadDestFolders(); populateDownloadDest(); toast('Folder created', 'ok'); }
    };
    wEl('wishList').onclick = (e) => {
        const s = e.target.closest('[data-wish-starter]');
        if (s) { wishChange('starter', { id: s.dataset.wishStarter }); return; }
        const b = e.target.closest('[data-wish-do]');
        if (!b) return;
        const t = _wish.titles.find(x => x.id === b.closest('[data-wish]').dataset.wish);
        if (b.dataset.wishDo === 'search') wishFind(t);
        else if (b.dataset.wishDo === 'edit') wishForm(t);
        else if (confirm(`Take “${t.name}” off the wish list?` + (t.files ? '\n\nIts files stay in the library.' : ''))) wishChange('remove', { id: t.id });
    };

    // One result, or one video of a playlist opened up under it.
    const searchRow = (v, inList) => `
            <tr class="${inList ? 'dl-in-list' : ''}">
                <td><input type="checkbox" class="${v.is_playlist ? 'dl-list-open' : 'dl-search-pick'}" data-url="${esc(v.url)}" data-title="${esc(v.title || '')}" data-secs="${+v.duration || 0}"
                    aria-label="${esc(v.title || '')}" 
                    ${v.have ? `data-have="${esc(v.have.kind)}" data-have-name="${esc(v.have.name)}"` : ''}></td>
                <td title="${esc(v.title || '')}">${v.is_playlist ? '<span class="hint-inline" title="Tick it to see what is in it">📚 playlist</span> ' : ''}${v.url ? `<a href="${esc(v.url)}" target="_blank" rel="noopener">${esc(v.title || v.url)}</a>` : esc(v.title || '')}${dlHaveBadge(v.have)}</td>
                <td class="muted">${esc(v.channel || '')}</td>
                <td class="muted">${v.is_playlist ? '—' : (v.duration_str || '')}</td>
            </tr>`;

    // Rough figures for good-quality video, and the downloader's own speed limit
    // (youtube_download._RATE_LIMIT_BYTES_PER_SEC).
    const DL_BYTES_PER_HOUR = 1.2e9, DL_BYTES_PER_SEC = 3 * 1024 * 1024;
    function searchPicked() {
        const picked = Array.from(document.querySelectorAll('.dl-search-pick:checked'));
        const secs = picked.reduce((n, c) => n + (+c.dataset.secs || 0), 0);
        const bytes = secs / 3600 * DL_BYTES_PER_HOUR;
        return { picked, secs, bytes, tooBig: _wish && _wish.free !== null && bytes > _wish.free * 0.95 };
    }
    function searchSum() {
        const { picked, secs, bytes, tooBig } = searchPicked();
        const gb = (n) => n >= 1e10 ? Math.round(n / 1e9) : (n / 1e9).toFixed(1);
        document.getElementById('downloadSearchSum').textContent = !picked.length ? ''
            : `${picked.length} ticked, ${hoursText(secs / 3600)}. Roughly ${gb(bytes)} GB and ${hoursText(bytes / DL_BYTES_PER_SEC / 3600)} to download.`
              + (_wish && _wish.free !== null ? ` ${gb(_wish.free)} GB free.` : '') + (tooBig ? ' That may not fit.' : '');
    }

    // ---- How long, and how many: which of the videos listed are ticked ----
    const searchCount = () => Math.max(0, Math.floor(+document.getElementById('downloadSearchCount').value || 0));

    // Hide the videos that are not the length asked for. One whose length YouTube
    // does not give is hidden as well: it can't be said to fit.
    function searchFit() {
        const [lo, hi] = downloadSearchLengthRange();
        document.querySelectorAll('.dl-search-pick').forEach(c => {
            const s = +c.dataset.secs;
            c.closest('tr').hidden = !!(lo || hi) && (!s || (!!lo && s < lo) || (!!hi && s > hi));
            if (c.closest('tr').hidden) c.checked = false;
        });
        document.querySelectorAll('.dl-list-open:checked').forEach(box => {
            const rows = [];
            let r = box.closest('tr').nextElementSibling;
            for (; r?.classList.contains('dl-in-list'); r = r.nextElementSibling) rows.push(r);
            if (!rows.length) return;            // still being looked up
            const n = rows.filter(x => !x.hidden).length, of = +box.dataset.total || rows.length;
            box.closest('tr').lastElementChild.textContent = n < rows.length ? `${n} of ${of} fit` : of > rows.length ? `${rows.length} of ${of}` : `${rows.length} videos`;
        });
    }

    // Tick from the top until there are as many as asked for. What came straight
    // from the search is only ticked if a number was given and there is no playlist
    // to pick from instead; what is in a playlist is what was asked to be seen.
    function searchTick(boxes) {
        const count = searchCount();
        const on = new Set([...document.querySelectorAll('.dl-search-pick:checked')].map(c => c.dataset.url));
        const direct = count && !document.querySelector('.dl-list-open');
        boxes.forEach(c => {
            const row = c.closest('tr');
            if (c.checked || row.hidden || c.dataset.have || on.has(c.dataset.url) || (count && on.size >= count)
                || !(direct || row.classList.contains('dl-in-list'))) return;
            c.checked = true; on.add(c.dataset.url);
        });
        searchSum();
    }

    function searchLimitsChanged() {
        searchFit();
        const all = document.querySelectorAll('.dl-search-pick');
        all.forEach(c => { c.checked = false; });
        searchTick(all);
    }
    ['downloadSearchLength', 'downloadSearchMinMin', 'downloadSearchMaxMin', 'downloadSearchCount'].forEach(id =>
        document.getElementById(id).addEventListener('change', searchLimitsChanged));

    document.getElementById('downloadSearchBody').addEventListener('change', async (e) => {
        const box = e.target;
        if (!box.classList.contains('dl-list-open')) { searchSum(); return; }
        const row = box.closest('tr');
        if (!box.checked) {
            while (row.nextElementSibling?.classList.contains('dl-in-list')) row.nextElementSibling.remove();
            searchSum();
            return;
        }
        box.disabled = true;
        const said = row.lastElementChild;
        said.textContent = 'Looking…';
        const r = await api(`/api/downloads/playlist?url=${encodeURIComponent(box.dataset.url)}`);
        box.disabled = false;
        if (!row.isConnected) return;           // another search since
        if (r.error || !r.videos.length) {
            box.checked = false; said.textContent = '—';
            toast(r.error || 'There is nothing in that playlist', 'err');
            return;
        }
        box.dataset.total = r.total;
        row.insertAdjacentHTML('afterend', r.videos.map(v => searchRow(v, true)).join(''));
        searchFit();
        const mine = [];
        for (let n = row.nextElementSibling; n?.classList.contains('dl-in-list'); n = n.nextElementSibling) mine.push(n.querySelector('.dl-search-pick'));
        searchTick(mine);
        if (mine.every(c => c.closest('tr').hidden)) toast('Nothing in that playlist is the length you asked for', 'err');
    });

    document.getElementById('downloadSearchForm').addEventListener('submit', async (e) => {
        e.preventDefault();
        // A search of your own is not for the last wish: don't file it with that.
        const destSel = document.getElementById('downloadSearchDest');
        if (e.isTrusted && destSel.selectedOptions[0]?.dataset.wish) destSel.value = '';
        const q = document.getElementById('downloadSearchQuery').value.trim();
        if (!q) return;
        const btn = document.getElementById('downloadSearchBtn');
        const table = document.getElementById('downloadSearchTable');
        const body = document.getElementById('downloadSearchBody');
        const actions = document.getElementById('downloadSearchActions');
        btn.disabled = true;
        table.style.display = '';
        body.innerHTML = '<tr><td colspan="4" class="empty">Searching…</td></tr>';
        searchSum();
        actions.style.display = 'none';
        const params = new URLSearchParams({ q, kind: document.getElementById('downloadSearchKind').value });
        const [minSecs, maxSecs] = downloadSearchLengthRange();
        if (minSecs) params.set('min_secs', minSecs);
        if (maxSecs) params.set('max_secs', maxSecs);
        // Some will be owned already, so look at more than are wanted.
        if (searchCount()) params.set('max', Math.min(30, Math.max(15, searchCount() * 2)));
        const r = await api(`/api/downloads/search?${params}`);
        btn.disabled = false;
        if (r.error) { toast(r.error, 'err'); table.style.display = 'none'; return; }
        const results = r.results || [];
        if (!results.length) {
            body.innerHTML = '<tr><td colspan="4" class="empty">No results</td></tr>';
            return;
        }
        body.innerHTML = results.map(v => searchRow(v)).join('');
        actions.style.display = '';
        searchFit();
        searchTick(document.querySelectorAll('.dl-search-pick'));
    });

    // The Length picker, as [minSeconds, maxSeconds]. Presets are stored as
    // "from-to" strings so there's one place defining them (the <select>), and
    // "custom" reads the two minute boxes instead.
    function downloadSearchLengthRange() {
        const v = document.getElementById('downloadSearchLength').value;
        if (!v) return [null, null];
        if (v === 'custom') {
            const toSecs = (id) => {
                const raw = document.getElementById(id).value.trim();
                if (!raw) return null;
                const mins = parseFloat(raw);
                return Number.isFinite(mins) && mins > 0 ? Math.round(mins * 60) : null;
            };
            const [a, b] = [toSecs('downloadSearchMinMin'), toSecs('downloadSearchMaxMin')];
            return a && b && a > b ? [b, a] : [a, b];
        }
        const [lo, hi] = v.split('-');
        return [lo ? +lo : null, hi ? +hi : null];
    }

    document.getElementById('downloadSearchLength').addEventListener('change', (e) => {
        document.getElementById('downloadSearchLengthCustom').style.display =
            e.target.value === 'custom' ? '' : 'none';
    });

    document.getElementById('downloadSelectedBtn').addEventListener('click', async () => {
        const checked = Array.from(document.querySelectorAll('.dl-search-pick:checked'));
        if (!checked.length) { toast('Tick at least one result first', 'err'); return; }
        const dupes = checked.filter(c => c.dataset.have);
        if (dupes.length && !confirm(
            `${dupes.length} of these may already be on the station:\n\n`
            + dupes.slice(0, 8).map(c => `• ${c.dataset.title}\n   ${c.dataset.have === 'same' ? 'already have this video' : c.dataset.have === 'queued' ? 'already asked for' : 'looks like'}: ${c.dataset.haveName}`).join('\n')
            + (dupes.length > 8 ? `\n…and ${dupes.length - 8} more` : '')
            + `\n\nDownload ${checked.length === dupes.length ? 'them' : `all ${checked.length}`} anyway? (Cancel to untick them first.)`)) return;
        const { secs, tooBig } = searchPicked();
        const over = searchCount() && checked.length > searchCount();
        if ((checked.length > 20 || tooBig || over) && !confirm(`Download ${checked.length} videos, ${hoursText(secs / 3600)} in all?`
            + (over ? `\n\nYou asked for ${searchCount()} at most.` : '')
            + (tooBig ? '\n\nThere may not be room for them.' : ''))) return;
        const urls = checked.map(c => c.dataset.url);
        const titles = checked.map(c => c.dataset.title || '');
        const dest = document.getElementById('downloadSearchDest').value;
        const started = await api('/api/downloads/fetch-many', 'POST', { urls, titles, dest });
        if (started.error) { toast(started.error, 'err'); return; }
        // Marked as asked for, so the next batch from the same list leaves them out.
        checked.forEach(c => {
            c.checked = false;
            if (c.dataset.have) return;
            c.dataset.have = 'queued'; c.dataset.haveName = c.dataset.title;
            c.closest('tr').children[1].insertAdjacentHTML('beforeend', dlHaveBadge({ kind: 'queued', path: dest }));
        });
        searchSum();
        toast(`${urls.length} added to the download queue`, 'ok');
        refreshDownloadQueue();
    });

    // voice-over
    let voVoicesByProvider = {}, voManners = [], voStyles = {};

    function renderVoVoiceOptions() {
        const provider = document.getElementById('voProvider').value;
        const sel = document.getElementById('voVoice');
        const voices = voVoicesByProvider[provider] || [];
        sel.innerHTML = voices.map(v => `<option value="${v.id}">${v.label}</option>`).join('')
            || '<option value="">(no voices available)</option>';
    }

    let voLlmDefaultPrompt = '', voLlm2DefaultPrompt = '';
    Promise.all([api('/api/voiceover/voices'), api('/api/voiceover/config')]).then(([voices, cfg]) => {
        if (voices && !voices.error) {
            voVoicesByProvider = voices.voices || {};
            voManners = voices.manners || [];
        }
        if (cfg && !cfg.error) {
            document.getElementById('voProvider').value = cfg.provider || 'piper';
            renderVoVoiceOptions();
            document.getElementById('voVoice').value = cfg.voice || '';
            document.getElementById('voRate').value = cfg.speaking_rate ?? 1.0;
            document.getElementById('voOverlay').checked = cfg.overlay_enabled !== false;
            document.getElementById('voDropLate').checked = cfg.drop_late_voiceovers !== false;
            document.getElementById('voMaxWait').value = cfg.voiceover_max_wait_seconds ?? 20;
            document.getElementById('voClosingOverrun').value = cfg.closing_ident_overrun_seconds ?? 4;
            // The measured cost of one line, so "longest wait" can be set
            // against what this machine actually does rather than a guess.
            const costEl = document.getElementById('voSynthCost');
            if (costEl && cfg.synthesis_cost_estimate) {
                costEl.textContent = Math.round(cfg.synthesis_cost_estimate);
            }
            document.getElementById('voDuck').value = cfg.overlay_duck_db ?? -18;
            // short_ident_vo is per ident now (Library › Edit); nothing to load here.
            voShifts = Array.isArray(cfg.vo_shifts) ? cfg.vo_shifts : [];
            voStyles = cfg.voice_styles || {};
            voLlmDefaultPrompt = cfg.default_system_prompt || '';
            showWriting(cfg);
        }
        renderVoShifts();
    });
    // Turning on the writer on this machine gives it to channels that had none: this page too.
    window.reloadVoiceover = async () => {
        const cfg = await api('/api/voiceover/config');
        if (cfg && !cfg.error) showWriting(cfg);
    };
    document.getElementById('voLlmSame').addEventListener('change', async (e) => {
        const on = e.target.checked;
        const r = await api('/api/script-writers/same', 'POST', { on });
        if (r.error) { e.target.checked = !on; toast(r.error, 'err'); return; }
        await window.reloadVoiceover();
        toast(on ? 'Every station now uses these AI settings' : 'Each station is back to its own AI settings', 'ok');
    });
    function showWriting(cfg) {
        const sg = cfg.script_generation || {}, same = !!cfg.same_writing;
        document.getElementById('voLlmSame').checked = same;
        document.getElementById('voLlmSameHint').textContent = same
            ? '(what you save here is used by all of them; each one\'s own settings are kept for when this is off)'
            : '(off: each station has its own)';
        document.getElementById('voLlmWhose').textContent = same ? "(every station's)" : "(this channel's own)";
        document.getElementById('voLlmEnabled').checked = !!sg.enabled;
        document.getElementById('voLlmBaseUrl').value = sg.base_url || 'http://localhost:11434';
        document.getElementById('voLlmModel').value = sg.model || 'qwen2.5:1.5b';
        document.getElementById('voLlmName').value = sg.name || '';
        document.getElementById('voLlmApi').value = sg.api || (/\/v1\/?$/.test(sg.base_url || '') ? 'openai' : 'ollama');
        document.getElementById('voLlmFallback').checked = sg.fallback !== false;
        showMainKey(cfg.main_key_set);
        showSecondWriter(cfg.second_writer || {}, sg.prefer, cfg.local_writer);
        document.getElementById('voLlmTimeout').value = sg.timeout_s ?? 12;
        document.getElementById('voLlmTemperature').value = sg.temperature ?? 0.8;
        document.getElementById('voLlmSystemPrompt').value = sg.system_prompt || voLlmDefaultPrompt;
    }
    document.getElementById('btnVoLlmPromptReset').addEventListener('click', () => {
        document.getElementById('voLlmSystemPrompt').value = voLlmDefaultPrompt;
    });

    document.getElementById('voProvider').addEventListener('change', () => { renderVoVoiceOptions(); renderVoShifts(); });

    // ----- Presenter shift rota: a different announcer voice by time of day -----
    let voShifts = [];
    function voVoiceOptionsHtml(selected) {
        const voices = voVoicesByProvider[document.getElementById('voProvider').value] || [];
        return voices.map(v => `<option value="${v.id}"${v.id === selected ? ' selected' : ''}>${v.label}</option>`).join('');
    }
    function renderVoShifts() {
        const el = document.getElementById('voShifts');
        if (!el) return;
        el.innerHTML = voShifts.length ? voShifts.map((s, i) => `
            <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:6px">
                <input type="time" data-vsh-from="${i}" value="${s.from || ''}" style="width:120px;flex:0 0 auto">
                <span>→</span>
                <input type="time" data-vsh-to="${i}" value="${s.to || ''}" style="width:120px;flex:0 0 auto">
                <select data-vsh-voice="${i}" style="flex:1 1 140px;min-width:140px">${voVoiceOptionsHtml(s.voice)}</select>
                <input type="number" data-vsh-rate="${i}" value="${s.speaking_rate ?? ''}" min="0.5" max="2" step="0.05"
                       placeholder="rate" title="Speaking rate for this presenter — blank uses the main Speaking rate above"
                       style="width:82px;flex:0 0 auto">
                <button type="button" class="btn btn-danger btn-sm" data-vsh-del="${i}" style="flex:0 0 auto">✕</button>
            </div>`).join('') : '<p class="hint">No shifts set — one voice all day.</p>';
        renderVoStyles();
    }

    // Everyone who speaks on this channel, each with how they sound.
    function renderVoStyles() {
        const el = document.getElementById('voStyles'), provider = document.getElementById('voProvider').value;
        if (!['kokoro', 'piper'].includes(provider)) {
            el.innerHTML = '<p class="hint">Only the voices made on this box (Kokoro and Piper) can be changed.</p>';
            return;
        }
        const main = document.getElementById('voVoice').value;
        const who = [...new Set([main, ...voShifts.map(s => s.voice)])].filter(Boolean);
        el.innerHTML = '';
        for (const id of who) {
            const v = (voVoicesByProvider[provider] || []).find(x => x.id === id);
            const row = document.createElement('div');
            row.className = 'vstyle-row';
            row.innerHTML = `<div class="vstyle-who"><strong>${esc(v ? v.label : id)}</strong> <button type="button" class="btn btn-ghost btn-sm">▶ Test</button></div><div></div>`;
            const shift = voShifts.find(s => s.voice === id && s.speaking_rate);
            row.querySelector('button').addEventListener('click', (e) =>
                testVoice(e.currentTarget, id, (id !== main && shift) ? +shift.speaking_rate : +document.getElementById('voRate').value));
            VoiceStyle.draw(row.lastElementChild, voManners, voStyles[id], (style) => { voStyles[id] = style; });
            el.appendChild(row);
        }
    }
    document.getElementById('voVoice').addEventListener('change', renderVoStyles);
    document.getElementById('btnAddVoShift').addEventListener('click', () => {
        voShifts.push({ from: '06:00', to: '09:30', voice: document.getElementById('voVoice').value });
        renderVoShifts();
    });
    document.getElementById('voShifts').addEventListener('click', (e) => {
        const del = e.target.dataset.vshDel;
        if (del !== undefined) { voShifts.splice(+del, 1); renderVoShifts(); }
    });
    document.getElementById('voShifts').addEventListener('input', (e) => {
        const t = e.target;
        if (t.dataset.vshFrom !== undefined) voShifts[+t.dataset.vshFrom].from = t.value;
        else if (t.dataset.vshTo !== undefined) voShifts[+t.dataset.vshTo].to = t.value;
        else if (t.dataset.vshVoice !== undefined) { voShifts[+t.dataset.vshVoice].voice = t.value; renderVoStyles(); }
        else if (t.dataset.vshRate !== undefined) {
            // Blank means "no override" — must stay absent rather than become 0,
            // so the backend falls back to the global rate (voiceover_config's
            // active_speaking_rate).
            const sh = voShifts[+t.dataset.vshRate];
            if (t.value === '') delete sh.speaking_rate; else sh.speaking_rate = +t.value;
        }
    });
    document.getElementById('btnSaveVoShifts').addEventListener('click', async () => {
        const clean = voShifts.filter(s => s.from && s.to && s.voice);
        const r = await api('/api/voiceover/config', 'POST', { vo_shifts: clean, voice_styles: voStyles });
        if (r.error) toast(r.error, 'err'); else toast(`Shift rota saved (${clean.length} shift${clean.length === 1 ? '' : 's'})`, 'ok');
    });

    document.getElementById('voiceoverForm').addEventListener('submit', async (e) => {
        e.preventDefault();
        const r = await api('/api/voiceover/config', 'POST', {
            provider: document.getElementById('voProvider').value,
            voice: document.getElementById('voVoice').value,
            voice_styles: voStyles,
            speaking_rate: +document.getElementById('voRate').value,
            overlay_enabled: document.getElementById('voOverlay').checked,
            overlay_duck_db: +document.getElementById('voDuck').value,
            drop_late_voiceovers: document.getElementById('voDropLate').checked,
            voiceover_max_wait_seconds: +document.getElementById('voMaxWait').value,
            closing_ident_overrun_seconds: +document.getElementById('voClosingOverrun').value,
        });
        if (r.error) toast(r.error, 'err'); else toast('Voice-over settings saved — applies on next Start', 'ok');
    });

    // Plays in this page, once made. During a big film the station asks first.
    async function testVoice(btn, voice, rate) {
        const status = document.getElementById('voTestStatus'), audioEl = document.getElementById('voTestAudio');
        const now = btn.dataset.now === '1'; delete btn.dataset.now;
        btn.disabled = true; btn.textContent = 'Making it…'; status.textContent = 'Making the line. It can take a minute.';
        const r = await api('/api/voiceover/test', 'POST', { now, voice, speaking_rate: rate, style: voStyles[voice],
            text: document.getElementById('voTestText').value.trim(),
            provider: document.getElementById('voProvider').value,
        });
        btn.disabled = false; btn.textContent = '▶ Test';
        if (r.error) { status.textContent = ''; toast(r.error, 'err'); return; }
        if (r.status === 'held') {
            btn.dataset.now = '1'; btn.textContent = '▶ Test anyway'; status.textContent = r.why;
            return;
        }
        audioEl.src = r.audio_url + '?t=' + Date.now();
        audioEl.style.display = '';
        audioEl.play().catch(() => {});
        status.textContent = 'Ready: press play to hear it again.';
    }
    document.getElementById('btnTestVoice').addEventListener('click', (e) =>
        testVoice(e.currentTarget, document.getElementById('voVoice').value, +document.getElementById('voRate').value));

    function showMainKey(set) {
        const box = document.getElementById('voLlmKey');
        box.value = '';
        box.placeholder = set ? 'Saved. Type a new one to change it' : 'None';
    }
    let localWriterName = '';
    function showSecondWriter(w, prefer, here) {
        if (here) localWriterName = here.on ? here.name : '';
        const el = (id) => document.getElementById(id);
        el('voLlm2Name').value = w.name || '';
        el('voLlm2Api').value = w.api || 'openai';
        el('voLlm2BaseUrl').value = w.base_url || '';
        el('voLlm2Model').value = w.model || '';
        el('voLlm2Key').value = '';
        el('voLlm2Key').placeholder = w.key_set ? 'Saved. Type a new one to change it' : 'None';
        el('voLlm2Temperature').value = w.temperature ?? 0.6;
        el('voLlm2SystemPrompt').value = w.system_prompt || '';
        voLlm2DefaultPrompt = w.default_system_prompt || '';
        const first = el('voLlmName').value.trim() || 'First writer';
        el('voLlmPrefer').innerHTML = `<option value="main">${esc(first)}</option>`
            + (w.base_url ? `<option value="second">${esc(w.name)}</option>` : '')
            + (localWriterName ? `<option value="local">${esc(localWriterName)}</option>` : '');
        el('voLlmPrefer').value = (prefer === 'second' && w.base_url) || (prefer === 'local' && localWriterName) ? prefer : 'main';
        el('voLlmFallback').disabled = !w.base_url && !localWriterName;
        document.querySelector('[data-llm-try="second"]').disabled = !w.base_url;
    }
    document.getElementById('btnVoLlm2PromptReset').addEventListener('click', () => {
        document.getElementById('voLlm2SystemPrompt').value = voLlm2DefaultPrompt;
    });
    // On the page, not on each button: the one for this machine is drawn later.
    document.addEventListener('click', async (e) => {
        const btn = e.target.closest('[data-llm-try]');
        if (!btn) return;
        let out = document.getElementById('voLlmTried');
        if (btn.dataset.llmTry === 'local') {
            out = btn.parentElement.nextElementSibling;
        }
        btn.disabled = true;
        out.textContent = 'Asking…';
        const r = await api('/api/script-writers/try', 'POST', { which: btn.dataset.llmTry });
        btn.disabled = false;
        out.textContent = r.error ? r.error
            : r.line ? `${r.name}, in ${r.seconds} s: “${r.line}”`
            : `${r.name || 'That writer'}: no line for ${r.title}: ${r.why}.` + (r.said ? ` It said: “${r.said}”` : '');
    });

    document.getElementById('voLlmForm').addEventListener('submit', async (e) => {
        e.preventDefault();
        const second = await api('/api/script-writers/second', 'POST', {
            name: document.getElementById('voLlm2Name').value.trim(),
            base_url: document.getElementById('voLlm2BaseUrl').value.trim(),
            model: document.getElementById('voLlm2Model').value.trim(),
            api: document.getElementById('voLlm2Api').value,
            key: document.getElementById('voLlm2Key').value,
            temperature: +document.getElementById('voLlm2Temperature').value,
            system_prompt: document.getElementById('voLlm2SystemPrompt').value.trim(),
        });
        if (second.error) { toast(second.error, 'err'); return; }
        const prefer = document.getElementById('voLlmPrefer').value;
        showSecondWriter(second.second_writer, prefer);
        const mine = await api('/api/script-writers/main-key', 'POST', {
            base_url: document.getElementById('voLlmBaseUrl').value.trim() || 'http://localhost:11434',
            key: document.getElementById('voLlmKey').value,
        });
        if (mine.error) { toast(mine.error, 'err'); return; }
        showMainKey(mine.key_set);
        const r = await api('/api/voiceover/config', 'POST', {
            script_generation: {
                enabled: document.getElementById('voLlmEnabled').checked,
                name: document.getElementById('voLlmName').value.trim(),
                api: document.getElementById('voLlmApi').value,
                prefer: document.getElementById('voLlmPrefer').value,
                fallback: document.getElementById('voLlmFallback').checked,
                base_url: document.getElementById('voLlmBaseUrl').value.trim() || 'http://localhost:11434',
                model: document.getElementById('voLlmModel').value.trim() || 'qwen2.5:1.5b',
                timeout_s: +document.getElementById('voLlmTimeout').value,
                temperature: +document.getElementById('voLlmTemperature').value,
                system_prompt: document.getElementById('voLlmSystemPrompt').value.trim(),
            },
        });
        if (r.error) toast(r.error, 'err'); else toast('AI script settings saved', 'ok');
    });

    // The on-air switch is meaningless on its own: rounding what a viewer HEARS
    // while the listing next to it shows the exact minute is worse than either
    // alone. listing_times.on_air_step enforces the same dependency server-side
    // — this only keeps the UI honest about it.
    function syncRoundOnAirEnabled() {
        const parent = document.getElementById('roundListedTimes');
        const child = document.getElementById('roundOnAirTimes');
        const row = document.getElementById('roundOnAirRow');
        if (!parent || !child || !row) return;
        child.disabled = !parent.checked;
        row.style.opacity = parent.checked ? '' : '.5';
        row.title = parent.checked ? '' : 'Turn on listed-time rounding first';
    }

    async function saveRoundingConfig(msg) {
        // script.js reloads live but templates only load on a service restart,
        // so there is a window where this new code runs against the OLD page —
        // which has no on-air switch at all. Read both defensively: a missing
        // control must leave its setting alone, not throw and lose the save.
        const listedEl = document.getElementById('roundListedTimes');
        const onAirEl = document.getElementById('roundOnAirTimes');
        if (!listedEl) return;
        const listed = listedEl.checked;
        const onAir = onAirEl ? onAirEl.checked : undefined;
        _listRoundStep = listed ? 5 : 0;
        if (typeof renderEPG === 'function') { try { renderEPG(); } catch (err) {} }
        const body = { round_listed_times: listed, round_listed_times_minutes: 5 };
        if (onAir !== undefined) body.round_on_air_times = onAir;
        const r = await api('/api/graphics/config', 'POST', body);
        if (r && r.error) { toast(r.error, 'err'); return; }
        toast(msg, 'ok');
    }

    document.getElementById('roundListedTimes')?.addEventListener('change', async (e) => {
        syncRoundOnAirEnabled();
        await saveRoundingConfig(e.target.checked
            ? 'Listed times rounded to 5 minutes — nothing airs any differently'
            : 'Listed times shown exactly');
    });

    document.getElementById('roundOnAirTimes')?.addEventListener('change', async (e) => {
        await saveRoundingConfig(e.target.checked
            ? 'Announcements and cards will use rounded times too'
            : 'On-air times spoken and printed exactly');
    });

    loadPictureLook();
    // DOG (on-screen logo)
    api('/api/graphics/config').then(c => {
        if (!c || c.error) return;
        // Listed-time rounding: set the step BEFORE the grid is next drawn, and
        // redraw now so switching tabs isn't needed to see it applied.
        // Both default ON when the key is absent — matching listing_times'
        // _DEFAULT_ROUND_* on the Python side. `!== false` rather than a truthy
        // test, so an unset key reads as on here exactly as it does there; a
        // UI that disagreed with the renderer about the default would show
        // switches that don't describe what is going out.
        const listedOn = c.round_listed_times !== false;
        const onAirOn = c.round_on_air_times !== false;
        _listRoundStep = listedOn ? (c.round_listed_times_minutes || 5) : 0;
        const rlt = document.getElementById('roundListedTimes');
        if (rlt) rlt.checked = listedOn;
        const roa = document.getElementById('roundOnAirTimes');
        if (roa) roa.checked = onAirOn;
        syncRoundOnAirEnabled();
        if (typeof renderEPG === 'function') { try { renderEPG(); } catch (e) {} }
        document.getElementById('comingUpAstonToggle').checked = c.coming_up_aston !== false;  // default on
        document.getElementById('astonLeadSeconds').value = c.coming_up_aston_lead_seconds ?? 30;
        document.getElementById('astonDisplaySeconds').value = c.coming_up_aston_display_seconds ?? 0;
        document.getElementById('astonTags').value = (c.coming_up_aston_tags || []).join(', ');
        document.getElementById('astonStart').value = c.coming_up_aston_start || '00:00';
        document.getElementById('astonEnd').value = c.coming_up_aston_end || '00:00';
        document.getElementById('astonSize').value = c.coming_up_aston_size || 'medium';
        loadAstonTemplateOptions().then(() => {
            document.getElementById('astonTemplate').value = c.aston_template_id || '';
        });
        // dog_mode is the single source of truth going forward; derive it from
        // the older dog_enabled/show_channel_logo pair for configs saved before
        // this control existed, same fallback direct_playout.py uses.
        let dogMode = c.dog_mode;
        if (dogMode !== 'off' && dogMode !== 'text' && dogMode !== 'image') {
            dogMode = c.dog_enabled ? 'image' : (c.show_channel_logo === false ? 'off' : 'text');
        }
        document.getElementById('dogMode').value = dogMode;
        document.getElementById('dogImageField').style.display = dogMode === 'image' ? '' : 'none';
        document.getElementById('dogScaleField').style.display = dogMode === 'image' ? '' : 'none';
        document.getElementById('dogImage').value = c.dog_image || '';
        const dogScale = c.dog_scale ?? 0.12;
        document.getElementById('dogScale').value = dogScale;
        document.getElementById('dogScaleVal').textContent = `${Math.round(dogScale * 100)}%`;
        if (c.dog_position) document.getElementById('dogPosition').value = c.dog_position;
        document.getElementById('dogShiftFields').style.display = dogMode === 'image' ? '' : 'none';
        dogShiftSaved = { x: Math.round((c.dog_shift_x || 0) * 1000) / 10, y: Math.round((c.dog_shift_y || 0) * 1000) / 10 };
        showDogShift(dogShiftSaved);
        const clear = (v, d) => Math.round((1 - (v ?? d)) * 100);
        document.getElementById('dogClear').value = clear(c.dog_opacity, 0.85);
        document.getElementById('dogFaint').value = clear(c.dog_faint_opacity, 0.25);
        document.getElementById('dogShow').value =
            ['first', 'first_faint'].includes(c.dog_show) ? c.dog_show : 'always';
        document.getElementById('dogFirstSeconds').value = c.dog_first_seconds ?? 60;
        syncDogTiming();
        document.getElementById('dogHideClosedown').checked = !!c.dog_hide_closedown;
        document.getElementById('dogBurnAll').checked = !!c.dog_burn_all;
        document.getElementById('dogFadeEnabled').checked = !!c.dog_fade_enabled;
        document.getElementById('stationName').value = c.channel_name || 'Example Television';
        document.getElementById('stationShort').value = c.channel_short || 'ETV';
        document.getElementById('stationLogo').value = c.station_logo || '';
    });
    document.getElementById('stationIdentityForm').addEventListener('submit', async (e) => {
        e.preventDefault();
        const st = document.getElementById('stationIdentityStatus');
        const name = document.getElementById('stationName').value.trim();
        const short = document.getElementById('stationShort').value.trim();
        if (!name || !short) { st.textContent = 'Both a name and a call sign are required.'; return; }
        // The logo is optional, so blank is a valid saved value ("no logo"),
        // not a reason to refuse the save.
        const logo = document.getElementById('stationLogo').value.trim();
        const r = await api('/api/graphics/config', 'POST',
                            { channel_name: name, channel_short: short, station_logo: logo });
        if (r.error) { toast(r.error, 'err'); st.textContent = r.error; return; }
        // Reflect it immediately in the chrome the user is looking at.
        document.getElementById('brandName').textContent = name;
        document.getElementById('brandLogo').textContent = short;
        document.title = `${name} · Playout Control`;
        st.textContent = 'Saved. Idents and the announcer follow as new clips are made.';
        toast('Station identity saved', 'ok');
    });
    document.getElementById('comingUpAstonToggle').addEventListener('change', async (e) => {
        const r = await api('/api/graphics/config', 'POST', { coming_up_aston: e.target.checked });
        if (r.error) toast(r.error, 'err'); else toast(`“Coming up next” banner ${e.target.checked ? 'on' : 'off'}`, 'info');
    });
    document.getElementById('cdSubtitlesToggle').addEventListener('change', async (e) => {
        const r = await api('/api/control/subtitles', 'POST', { enabled: e.target.checked });
        if (r.error) toast(r.error, 'err'); else toast(`Subtitles ${e.target.checked ? 'on' : 'off'}`, 'info');
    });
    api('/api/control/subtitles').then(r => {
        if (r && !r.error) document.getElementById('cdSubtitlesToggle').checked = !!r.enabled;
    });

    /* ---------- On-screen guide + catch-up ----------
       Box-wide settings: the guide is a grid of EVERY channel, so a
       per-channel version of "is the guide on" has no sensible answer. */
    // Catch-up OR a video recorder OR neither. Two settings on the station, which
    // turns one off when the other goes on; one choice here.
    let guideCatchupOn = false, vcrOn = false;
    function paintMissedMode() {
        const el = document.getElementById('missedMode');
        if (el) el.value = vcrOn ? 'tape' : guideCatchupOn ? 'catchup' : 'off';
        const ads = document.getElementById('catchupAdvertsField');
        if (ads) ads.hidden = vcrOn || !guideCatchupOn;
    }
    function paintGuideCfg(c) {
        if (!c || c.error) return;
        document.getElementById('guideEnabled').checked = !!c.enabled;
        guideCatchupOn = !!c.catchup_enabled;
        paintMissedMode();
        document.getElementById('catchupAdverts').value = c.catchup_adverts || 'off';
        document.getElementById('catchupAdvertLength').hidden = (c.catchup_adverts || 'off') === 'off';
        document.getElementById('catchupAdvertSecs').value = c.catchup_advert_seconds ?? 60;
        document.getElementById('catchupAdvertSecsVal').textContent = c.catchup_advert_seconds ?? 60;
        const gf = document.getElementById('guideFont');
        if (gf && Array.isArray(c.font_families)) {
            const fams = c.font_families.includes(c.font) || !c.font ? c.font_families
                : [c.font, ...c.font_families];
            gf.innerHTML = fams.map(f => `<option value="${esc(f)}">${esc(f)}</option>`).join('');
            gf.value = c.font || '';
        }
        document.getElementById('guideHistoryDays').value = c.history_days ?? 7;
        document.getElementById('guideHistoryVal').textContent = c.history_days ?? 7;
        // Say what is actually held, rather than implying a week that has not
        // accumulated yet — the archive only starts from the day it was added.
        const hint = document.getElementById('guideHistoryHint');
        if (hint && c.history_days_held !== undefined) {
            const held = c.history_days_held
                ? `Holding ${c.history_days_held} day${c.history_days_held > 1 ? 's' : ''} so far, from ${c.history_from}.`
                : 'Nothing archived yet — it starts building from today.';
            hint.innerHTML = hint.innerHTML.split('<em class="held"')[0]
                + `<em class="held" style="display:block;margin-top:4px;opacity:.85">${held}</em>`;
        }
    }
    const saveGuideCfg = async (patch) => paintGuideCfg(await api('/api/guide/config', 'POST', patch));
    document.getElementById('guideEnabled')?.addEventListener('change', (e) => {
        saveGuideCfg({ enabled: e.target.checked });
        toast(`On-screen guide ${e.target.checked ? 'on' : 'off'}`, 'info');
    });
    document.getElementById('missedMode')?.addEventListener('change', async (e) => {
        const want = e.target.value;
        const r = want === 'tape' ? await api('/api/vcr/config', 'POST', { enabled: true })
            : await api('/api/guide/config', 'POST', { catchup_enabled: want === 'catchup' });
        const r2 = want === 'off' && !r?.error ? await api('/api/vcr/config', 'POST', { enabled: false }) : r;
        const bad = !r || r.error || !r2 || r2.error;
        toast(bad ? ((r && r.error) || (r2 && r2.error) || 'Could not save that')
            : { tape: 'Tape mode on, catch-up off', catchup: 'Catch-up on, tape mode off',
                off: 'Catch-up and tape mode are both off' }[want], bad ? 'err' : 'ok');
        paintGuideCfg(await api('/api/guide/config'));
        paintVcr(await api('/api/vcr/status'));
        paintHandset();
    });
    document.getElementById('catchupAdverts')?.addEventListener('change', async (e) => {
        const want = e.target.value;
        await saveGuideCfg({ catchup_adverts: want });
        toast({ off: 'No adverts in catch-up', skippable: 'Catch-up has adverts you can skip',
            locked: "Catch-up has adverts that can't be skipped" }[want]
            + '. This applies from the next programme you choose.', 'ok');
    });
    let catchupSecsTimer = null;
    document.getElementById('catchupAdvertSecs')?.addEventListener('input', (e) => {
        document.getElementById('catchupAdvertSecsVal').textContent = e.target.value;
        clearTimeout(catchupSecsTimer);
        catchupSecsTimer = setTimeout(() => saveGuideCfg({ catchup_advert_seconds: +e.target.value }), 500);
    });
    document.getElementById('guideFont')?.addEventListener('change', (e) => {
        saveGuideCfg({ font: e.target.value });
        toast(`Guide font: ${e.target.value}`, 'info');
    });
    let guideHistTimer = null;
    document.getElementById('guideHistoryDays')?.addEventListener('input', (e) => {
        document.getElementById('guideHistoryVal').textContent = e.target.value;
        clearTimeout(guideHistTimer);
        guideHistTimer = setTimeout(() => saveGuideCfg({ history_days: +e.target.value }), 500);
    });
    api('/api/guide/config').then(paintGuideCfg);

    /* ---------- Tape mode ----------
       One switch for the whole station, not a per-channel setting: either
       there is a video recorder in the house or there is not. With it on,
       there is no catch-up — you cannot watch what you did not tape. Chosen
       with catch-up in the one list above (missedMode). */
    function paintVcr(st) {
        if (!st || st.error) return;
        // The switch itself may not be on the page — script.js reloads live but
        // TEMPLATES are cached until a restart, so between deploying this and
        // restarting the station the JS is new and the HTML is not. Bail rather
        // than throw into a promise nobody is watching.
        if (!document.getElementById('missedMode')) return;
        const cfg = st.config || st;
        const on = !!cfg.enabled;
        vcrOn = on;
        paintMissedMode();
        document.getElementById('vcrPanel').hidden = !on;
        document.getElementById('vcrSpeed').value = cfg.default_speed || 'SP';
        document.getElementById('vcrCapacity').checked = !!cfg.capacity_enabled;
        document.getElementById('vcrOneAtATime').checked = !!cfg.one_at_a_time;
        if (!on) return;
        const when = (iso) => {
            try { return new Date(iso).toLocaleString([], {
                weekday: 'short', hour: '2-digit', minute: '2-digit',
                day: 'numeric', month: 'short' }); } catch (e) { return iso || ''; }
        };
        const timers = (st.timers || []).filter(t => t.status === 'armed');
        const rec = st.recording;
        document.getElementById('vcrTimers').innerHTML = timers.length
            ? timers.map(t => `<div style="display:flex;gap:8px;align-items:center;margin:3px 0">
                 <span style="color:${rec && rec.id === t.id ? 'var(--red,#e83e3a)' : 'inherit'}">
                   ${rec && rec.id === t.id ? '● ' : ''}${esc(when(t.start))} — ${esc(t.title || 'Timer')}
                   <em style="opacity:.7">${esc(t.channel_name || ('CH ' + t.channel))} · ${esc(t.speed)} · ${t.minutes}min · PLUS+ ${esc(t.code)}</em>
                 </span>
                 <button class="btn btn-ghost btn-sm" data-vcr-cancel="${esc(t.id)}" style="margin-left:auto">Cancel</button>
               </div>`).join('')
            : 'No timers set. Open the guide on the television and press RECORD, or key in a code above.';
        const tapes = st.tapes || [];
        document.getElementById('vcrTapes').innerHTML = tapes.length
            ? tapes.map(t => `<div style="display:flex;gap:8px;align-items:center;margin:3px 0">
                 <span>📼 <strong>${esc(t.label)}</strong> ${esc(t.title || '')}
                   <em style="opacity:.7">${esc(t.channel_name || '')} · ${esc(when(t.start || t.recorded))} · ${esc(t.speed)} · ${t.minutes}min${t.ran_out ? ' · tape ran out' : ''}</em>
                 </span>
                 <button class="btn btn-ghost btn-sm" data-vcr-play="${esc(t.id)}" style="margin-left:auto">Play</button>
                 <button class="btn btn-danger btn-sm" data-vcr-wipe="${esc(t.id)}">Wipe</button>
               </div>`).join('')
            : 'No tapes yet. A tape appears here once its timer has finished — not before, which is the whole point of it.';
    }
    const saveVcr = async (patch) => {
        await api('/api/vcr/config', 'POST', patch);
        paintVcr(await api('/api/vcr/status'));
    };
    document.getElementById('vcrSpeed')?.addEventListener('change', (e) => saveVcr({ default_speed: e.target.value }));
    document.getElementById('vcrCapacity')?.addEventListener('change', (e) => saveVcr({ capacity_enabled: e.target.checked }));
    document.getElementById('vcrOneAtATime')?.addEventListener('change', (e) => saveVcr({ one_at_a_time: e.target.checked }));
    document.getElementById('vcrCodeBtn')?.addEventListener('click', async () => {
        const code = (document.getElementById('vcrCode').value || '').trim();
        if (!code) return;
        const r = await api('/api/vcr/timers', 'POST', { code });
        if (r.error) { toast(r.error, 'err'); return; }
        document.getElementById('vcrCode').value = '';
        toast(`Timer set — ${r.resolved?.title || 'programme'}`, 'ok');
        if (r.warning) toast(r.warning, 'info');
        paintVcr(await api('/api/vcr/status'));
    });
    document.addEventListener('click', async (e) => {
        const cancel = e.target.closest('[data-vcr-cancel]');
        const play = e.target.closest('[data-vcr-play]');
        const wipe = e.target.closest('[data-vcr-wipe]');
        if (!cancel && !play && !wipe) return;
        if (cancel) {
            const r = await api('/api/vcr/timers/' + cancel.dataset.vcrCancel, 'DELETE');
            toast(r.error || 'Timer cancelled', r.error ? 'err' : 'ok');
        } else if (play) {
            const r = await api('/api/vcr/tapes/' + play.dataset.vcrPlay + '/play', 'POST', {});
            toast(r.error || 'Playing on air', r.error ? 'err' : 'ok');
        } else if (wipe) {
            if (!confirm('Wipe this tape? The programme file itself is untouched — a tape is only a reference to it.')) return;
            const r = await api('/api/vcr/tapes/' + wipe.dataset.vcrWipe, 'DELETE');
            toast(r.error || 'Tape wiped', r.error ? 'err' : 'ok');
        }
        paintVcr(await api('/api/vcr/status'));
    });
    api('/api/vcr/status').then(paintVcr);

    /* ---------- The sidebar handset ----------
       Buttons carrying data-act go straight to /api/remote/<action> — the SAME
       names the physical remote and the phone fire, so all three surfaces
       cannot drift apart. Buttons with their own long-standing handlers
       (Text, Reveal, the digits, CH+/-, Live TV, Now & Next) keep those and
       carry no data-act; giving one both would fire it twice. */
    document.getElementById('sidebarRemote')?.addEventListener('click', async (e) => {
        const b = e.target.closest('[data-act]');
        if (!b) return;
        const r = await api('/api/remote/' + encodeURIComponent(b.dataset.act), 'POST', {});
        if (r && r.error) toast(r.error, 'err');
        // Answered before it has acted, so look once it has.
        setTimeout(paintHandset, 700); setTimeout(paintHandset, 2000);
    });

    // What the handset SAYS it will do, kept honest against what is on screen.
    // Polled rather than pushed: the television can be driven from the phone or
    // a physical remote at the same time, and a sidebar showing stale labels is
    // how you end up pressing the wrong thing.
    let lastTapeMode = null;   // see the re-sync below; null forces one at load
    async function paintHandset() {
        const el = document.getElementById('sidebarRemote');
        if (!el || el.offsetParent === null) return;   // not on screen, don't poll
        const m = await api('/api/control/mode');
        if (!m || m.error) return;
        const $ = (id) => document.getElementById(id);
        const chip = $('hsChip');
        chip.textContent = m.offair ? 'OFF AIR'
            : 'CH ' + String(m.channel ?? '--').padStart(2, '0');
        chip.classList.toggle('off', !!m.offair);
        $('hsNow').textContent = m.now || '—';
        $('hsVol').textContent = m.mute ? 'MUTED' : 'VOL ' + (m.volume ?? '--');
        $('hsMode').textContent = m.plus_entry ? 'numbers: PLUS+ code'
            : m.teletext ? 'numbers: teletext page' : 'numbers: channel';
        $('cdTtxDigits')?.classList.toggle('text', !!m.teletext);
        $('btnTtxText').classList.toggle('lit', !!m.teletext);
        $('hsMute').classList.toggle('lit', !!m.mute);
        // While the guide or the shelf is up the arrows drive IT — the server
        // does the remapping (remote_actions._GUIDE_REMAP / _TAPES_REMAP), so
        // all this does is stop the labels lying about what they will do.
        const g = !!m.epg, tp = !!m.tapes;
        $('hsGuide').classList.toggle('lit', g);
        $('hsChUp').textContent = tp ? 'Tape up' : (g ? 'Channel up' : 'Channel');
        $('hsChDn').textContent = tp ? 'Tape down' : (g ? 'Channel down' : 'Channel');
        $('hsPrev').textContent = g ? 'Earlier' : 'Subpage';
        $('hsNext').textContent = g ? 'Later' : 'Subpage';
        $('hsOkLbl').textContent = tp ? 'OK · Play tape' : (g ? 'OK · Play' : 'Reveal');
        $('hsOkIcon').textContent = tp ? '📼' : (g ? '▶' : '👁');
        $('btnTtxReveal').classList.toggle('lit', g || tp);
        $('hsSecTtx').textContent = tp ? 'Tapes' : (g ? 'Guide' : 'Teletext');
        $('hsDpad').classList.toggle('idle', !(g || tp));

        paintTransport(m, 'hs');    // which playback keys there are: static/transport.js
        const vcr = !!m.tape_mode;
        // The switch can be thrown from anywhere — this page, another tab, the
        // API, a restart. The control room's own tape panel reads the config
        // ONCE at page load, so without this it goes on showing the deck, the
        // tape list and a disabled catch-up switch long after tape mode has
        // gone off underneath it. A comparison per poll; a fetch only when the
        // answer actually changes.
        if (vcr !== lastTapeMode) {
            lastTapeMode = vcr;
            api('/api/vcr/status').then(paintVcr);
            api('/api/guide/config').then(paintGuideCfg);
        }
        $('hsTapes').classList.toggle('lit', tp);
        // The speed key reads as the switch it is: what the deck is SET to.
        $('hsSpeed').firstChild.textContent = m.tape_speed || 'SP';
        $('hsPlus').classList.toggle('lit', !!m.plus_entry);
        // The counter, so the handset agrees with the television about where
        // the tape is. On the shelf every tape's position is already on screen.
        const c = m.tape_counter;
        const showCount = !!m.tape_playing && typeof c === 'number';
        $('hsCounter').hidden = !showCount;
        if (showCount) {
            const s = Math.max(0, Math.round(c));
            $('hsCounter').textContent =
                `${(m.tape_playing || {}).label || 'TAPE'}   `
                + `${Math.floor(s / 3600)}:${String(Math.floor(s / 60) % 60).padStart(2, '0')}`
                + `:${String(s % 60).padStart(2, '0')}`;
        }
    }
    paintHandset();
    setInterval(paintHandset, 5000);
    let cdSubDelayTimer = null;
    document.getElementById('cdSubDelay').addEventListener('input', (e) => {
        document.getElementById('cdSubDelayVal').textContent = (+e.target.value).toFixed(1);
        clearTimeout(cdSubDelayTimer);
        cdSubDelayTimer = setTimeout(() => api('/api/control/subtitle-delay', 'POST', { delay: +e.target.value }), 150);
    });
    api('/api/control/subtitle-delay').then(r => {
        if (r && !r.error) {
            document.getElementById('cdSubDelay').value = r.delay;
            document.getElementById('cdSubDelayVal').textContent = (+r.delay).toFixed(1);
        }
    });

    // Auto-sync for whatever is on air (subtitle_sync.py), polled while it runs.
    const cdEl = (id) => document.getElementById(id);
    let cdSyncTimer = null;
    const paintCdSync = (r) => {
        const btn = cdEl('cdSubSync'), undo = cdEl('cdSubSyncUndo'), st = cdEl('cdSubSyncStatus');
        if (!btn || !r) return;
        clearTimeout(cdSyncTimer);
        if (!r.available) { btn.disabled = true; st.textContent = 'ffsubsync is not installed on this box.'; return; }
        if (!r.file) { btn.disabled = true; undo.hidden = true; st.textContent = r.reason || ''; return; }
        const job = r.job || {};
        const busy = ['queued', 'waiting', 'running'].includes(job.state);
        btn.disabled = busy;
        btn.textContent = busy ? '⏳ Syncing…' : "🎧 Auto-sync what's playing";
        undo.hidden = busy || !r.has_original;
        let msg = job.message || '';
        if (!msg && r.last) {
            const bits = [];
            if (r.last.offset != null) bits.push(`moved ${r.last.offset >= 0 ? '+' : ''}${(+r.last.offset).toFixed(1)}s`);
            if (r.last.scale != null && Math.abs(r.last.scale - 1) > 1e-4) bits.push(`speed ×${(+r.last.scale).toFixed(4)}`);
            msg = `Auto-synced ${r.last.at}${bits.length ? ' (' + bits.join(', ') + ')' : ''}`;
        } else if (!msg && r.failed) {
            msg = `Not synced (${r.failed.at}): ${r.failed.why || 'it did not finish'}. If it is out of step, use the offset below`;
        }
        st.textContent = `${r.title || ''}${msg ? ' — ' + msg : ''}`;
        cdSyncTimer = setTimeout(pollCdSync, busy ? 5000 : 30000);
    };
    const pollCdSync = async () => paintCdSync(await api('/api/subtitles/autosync-now'));
    if (cdEl('cdSubSync')) {
        pollCdSync();
        cdEl('cdSubSync').addEventListener('click', async () => {
            const r = await api('/api/subtitles/autosync-now', 'POST', { action: 'sync' });
            if (r.error) { toast(r.error, 'err'); cdEl('cdSubSyncStatus').textContent = r.error; return; }
            toast('Auto-sync started — the new subtitles go on air when it finishes', 'info');
            paintCdSync(r);
        });
        cdEl('cdSubSyncUndo').addEventListener('click', async () => {
            if (!confirm('Put the original subtitle file back for what is playing?')) return;
            const r = await api('/api/subtitles/autosync-now', 'POST', { action: 'restore' });
            if (r.error) { toast(r.error, 'err'); return; }
            toast('Original subtitle restored', 'ok');
            paintCdSync(r);
        });
        api('/api/subtitles/autosync-config').then(c => {
            if (!c || c.error) return;
            cdEl('cdSubSyncAuto').checked = !!c.auto_upcoming;
            cdEl('cdSubSyncDays').value = String(c.days_ahead || 2);
        });
        const saveAuto = async () => {
            const c = await api('/api/subtitles/autosync-config', 'POST',
                                { auto_upcoming: cdEl('cdSubSyncAuto').checked, days_ahead: +cdEl('cdSubSyncDays').value });
            if (!c.error) toast(c.auto_upcoming ? `Auto-sync on for the next ${c.days_ahead} day(s)` : 'Auto-sync before air: off', 'ok');
        };
        cdEl('cdSubSyncAuto').addEventListener('change', saveAuto);
        cdEl('cdSubSyncDays').addEventListener('change', saveAuto);
    }

    // Station › Subtitles & guide › Subtitles: how they look (subtitle_style.py).
    // Saved on every change and applied to the screen at once.
    (() => {
        const el = (id) => document.getElementById(id);
        if (!el('subStyle')) return;
        const ids = { style: 'subStyle', size: 'subSize', text_colour: 'subTextColour',
                      box_colour: 'subBoxColour', font: 'subFont', position: 'subPosition' };
        const boxedRows = () => document.querySelectorAll('[data-sub-boxed]').forEach(
            r => { r.hidden = el('subStyle').value === 'outline'; });
        const paint = (c) => {
            el('subFont').innerHTML = '<option value="">Default (sans-serif)</option>'
                + (c.fonts || []).map(f => `<option value="${esc(f)}">${esc(f)}</option>`).join('');
            Object.entries(ids).forEach(([k, id]) => { el(id).value = c[k] ?? ''; });
            el('subBoxOpacity').value = c.box_opacity;
            el('subBoxOpacityVal').textContent = c.box_opacity;
            el('subBold').checked = !!c.bold;
            boxedRows();
        };
        let t = null;
        const save = () => {
            clearTimeout(t);
            t = setTimeout(async () => {
                const body = { box_opacity: +el('subBoxOpacity').value, bold: el('subBold').checked };
                Object.entries(ids).forEach(([k, id]) => { body[k] = el(id).value; });
                const c = await api('/api/subtitles/style', 'POST', body);
                if (c.error) toast(c.error, 'err'); else toast('Subtitle style saved', 'ok');
            }, 250);
        };
        Object.values(ids).forEach(id => el(id).addEventListener('change', () => { boxedRows(); save(); }));
        el('subBold').addEventListener('change', save);
        el('subBoxOpacity').addEventListener('input', (e) => {
            el('subBoxOpacityVal').textContent = e.target.value; save();
        });
        api('/api/subtitles/style').then(c => { if (c && !c.error) paint(c); });
    })();
    document.getElementById('btnSaveAston').addEventListener('click', async () => {
        const st = document.getElementById('astonSettingsStatus');
        const tags = document.getElementById('astonTags').value.split(',').map(t => t.trim()).filter(Boolean);
        const r = await api('/api/graphics/config', 'POST', {
            coming_up_aston_lead_seconds: +document.getElementById('astonLeadSeconds').value || 30,
            coming_up_aston_display_seconds: +document.getElementById('astonDisplaySeconds').value || 0,
            coming_up_aston_tags: tags,
            coming_up_aston_start: document.getElementById('astonStart').value || '00:00',
            coming_up_aston_end: document.getElementById('astonEnd').value || '00:00',
            coming_up_aston_size: document.getElementById('astonSize').value,
            aston_template_id: document.getElementById('astonTemplate').value || '',
        });
        if (r.error) { toast(r.error, 'err'); st.textContent = r.error; return; }
        st.textContent = 'Saved. Applies to the next programme junction.';
        toast('Banner settings saved', 'ok');
    });
    document.getElementById('btnAstonQuickStart').addEventListener('click', async () => {
        const btn = document.getElementById('btnAstonQuickStart');
        btn.disabled = true;
        try {
            // Same geometry/palette as the built-in hard-coded aston in
            // direct_playout.py's _aston_bgra, expressed as Producer
            // fractions of the 1280x720 canvas — a recognisable starting
            // point rather than a blank transparent canvas.
            const body = {
                name: 'Coming Up Next (custom)',
                background: { type: 'transparent' },
                kinds: [],
                hold_seconds: 5,
                elements: [
                    { type: 'rect', x_frac: 0, y_frac: 0.884, w_frac: 1.0, h_frac: 0.116,
                      fill_color: '#0a1420', opacity: 0.85 },
                    { type: 'rect', x_frac: 0, y_frac: 0.884, w_frac: 0.006, h_frac: 0.116,
                      fill_color: '#f0a830', opacity: 0.25 },
                    { type: 'text', x_frac: 0.0375, y_frac: 0.898, w_frac: 0.5, h_frac: 0.03,
                      text: 'COMING UP NEXT', color: '#f0a830', align: 'left', valign: 'top', font_size: 16 },
                    { type: 'text', x_frac: 0.0375, y_frac: 0.93, w_frac: 0.9, h_frac: 0.05,
                      text: '{title}', color: '#f5f0e1', align: 'left', valign: 'top', font_size: 24 },
                ],
            };
            const r = await api('/api/producer', 'POST', body);
            if (r.error) { toast(r.error, 'err'); return; }
            toast('Starter banner created — edit it in Producer, then come back and save', 'ok');
            await loadProducerStudio();
            goToTab('producer');
            loadTemplateForEdit(r.template);
            await loadAstonTemplateOptions();
            document.getElementById('astonTemplate').value = r.template.id;
        } finally {
            btn.disabled = false;
        }
    });

    // HDMI-CEC remote control + local remote control (Bluetooth/USB/IR/
    // keyboard) — two independent input paths driving the same playout
    // actions. See cec_remote.py / local_remote.py.
    function keyForAction(keyMap, action, fallback) {
        for (const [k, v] of Object.entries(keyMap || {})) if (v === action) return k;
        return fallback;
    }
    api('/api/cec').then(c => {
        if (!c || c.error) return;
        document.getElementById('cecToggle').checked = !!c.enabled;
        document.getElementById('cecDevice').value = c.device || '/dev/cec1';
        document.getElementById('cecKeySubtitles').value = keyForAction(c.key_map, 'toggle_subtitles', 'sub-picture');
        document.getElementById('cecKeyTeletext').value = keyForAction(c.key_map, 'show_teletext', 'electronic-program-guide');
        document.getElementById('cecKeyReturn').value = keyForAction(c.key_map, 'return_to_schedule', 'back');
        document.getElementById('cecKeyReveal').value = keyForAction(c.key_map, 'teletext_reveal', '');
        document.getElementById('cecKeyRed').value = keyForAction(c.key_map, 'fastext_red', 'f2-red');
        document.getElementById('cecKeyGreen').value = keyForAction(c.key_map, 'fastext_green', 'f3-green');
        document.getElementById('cecKeyYellow').value = keyForAction(c.key_map, 'fastext_yellow', 'f4-yellow');
        document.getElementById('cecKeyBlue').value = keyForAction(c.key_map, 'fastext_blue', 'f1-blue');
        document.getElementById('cecLastSeen').textContent = c.last_seen || '—';
    });
    document.getElementById('cecToggle').addEventListener('change', async (e) => {
        const r = await api('/api/cec', 'POST', { enabled: e.target.checked });
        if (r.error) toast(r.error, 'err'); else toast(`CEC remote control ${e.target.checked ? 'on' : 'off'}`, 'info');
    });
    document.getElementById('btnSaveCec').addEventListener('click', async () => {
        const st = document.getElementById('cecSettingsStatus');
        const keyMap = {};
        keyMap[document.getElementById('cecKeySubtitles').value.trim() || 'sub-picture'] = 'toggle_subtitles';
        keyMap[document.getElementById('cecKeyTeletext').value.trim() || 'electronic-program-guide'] = 'show_teletext';
        keyMap[document.getElementById('cecKeyReturn').value.trim() || 'back'] = 'return_to_schedule';
        keyMap[document.getElementById('cecKeyRed').value.trim() || 'f2-red'] = 'fastext_red';
        keyMap[document.getElementById('cecKeyGreen').value.trim() || 'f3-green'] = 'fastext_green';
        keyMap[document.getElementById('cecKeyYellow').value.trim() || 'f4-yellow'] = 'fastext_yellow';
        keyMap[document.getElementById('cecKeyBlue').value.trim() || 'f1-blue'] = 'fastext_blue';
        const revealKey = document.getElementById('cecKeyReveal').value.trim();
        if (revealKey) keyMap[revealKey] = 'teletext_reveal';
        const r = await api('/api/cec', 'POST', {
            device: document.getElementById('cecDevice').value.trim() || '/dev/cec1',
            key_map: keyMap,
        });
        if (r.error) { toast(r.error, 'err'); st.textContent = r.error; return; }
        st.textContent = 'Saved.';
        toast('CEC settings saved', 'ok');
    });

    // Local remote: every action in remote_actions.ACTIONS is mappable, built
    // from the catalogue the API hands back (remote_actions.catalogue()) rather
    // than a fixed set of fields in the template. The panel used to cover eight
    // actions out of fifty-three — the rest were reachable from the phone
    // remote and /api/remote/<action> but could not be put on a physical key
    // without hand-editing config/local_remote_config.json.
    let localRemoteCatalogue = [];

    // Every key bound to this action, in map order.
    function keysFor(keyMap, action) {
        return Object.entries(keyMap || {}).filter(([, v]) => v === action).map(([k]) => k);
    }
    function noKeyHint() {
        const e = document.createElement('span');
        e.className = 'hint-inline local-key-none';
        e.textContent = 'not mapped';
        return e;
    }
    // One bound key, with its own remove button. Clearing a row is removing
    // its chips, so there is no separate Clear.
    function keyChip(name) {
        const chip = document.createElement('span');
        chip.className = 'local-key-chip';
        chip.dataset.key = name;
        chip.style.cssText = 'display:inline-flex;align-items:center;gap:3px;padding:1px 4px;border:1px solid currentColor;border-radius:3px;opacity:.85;font-size:.9em';
        const t = document.createElement('span');
        t.textContent = name;
        const x = document.createElement('button');
        x.type = 'button';
        x.className = 'btn-remove-key';
        x.textContent = '\u00d7';
        x.title = 'Remove ' + name;
        x.style.cssText = 'background:none;border:0;cursor:pointer;padding:0 1px;font-size:1.05em;line-height:1;color:inherit';
        chip.append(t, x);
        return chip;
    }

    function localKeyRows() {
        return Array.from(document.querySelectorAll('#localKeyMapList .local-key-keys'));
    }
    function chipKeys(holder) {
        return Array.from(holder.querySelectorAll('.local-key-chip')).map(c => c.dataset.key);
    }

    // Managed actions are sent with the save so the server can tell a CLEARED
    // mapping from one this panel never mentioned — without it, emptying a
    // field left the old key in place. See local_remote.save_config.
    function localManagedActions() {
        return localRemoteCatalogue.flatMap(g => g.actions.map(a => a.action));
    }

    function updateLocalKeyHints() {
        const rows = localKeyRows();
        const mapped = rows.filter(h => chipKeys(h).length);
        const countEl = document.getElementById('localKeyMappedCount');
        if (countEl) countEl.textContent = `${mapped.length} of ${rows.length} mapped`;
        // One key cannot drive two actions — the key map is keyed BY key name,
        // so the last one written silently wins. Say so instead.
        const seen = {}, dupes = new Set();
        rows.forEach(h => chipKeys(h).forEach(k => {
            if (seen[k]) dupes.add(k); else seen[k] = true;
        }));
        const warn = document.getElementById('localKeyDupWarning');
        if (!warn) return;
        if (dupes.size) {
            warn.style.display = '';
            warn.textContent = `${[...dupes].join(', ')} ${dupes.size > 1 ? 'are' : 'is'} mapped to more than one action — only one will work. Clear the others.`;
        } else {
            warn.style.display = 'none';
        }
    }

    function renderLocalKeyMap(catalogue, keyMap) {
        localRemoteCatalogue = catalogue || [];
        const list = document.getElementById('localKeyMapList');
        if (!list) return;
        list.innerHTML = '';
        localRemoteCatalogue.forEach(group => {
            const wrap = document.createElement('div');
            wrap.className = 'local-key-group';
            const h = document.createElement('div');
            h.className = 'hint';
            h.style.cssText = 'margin:10px 0 4px;font-weight:600;opacity:.85';
            h.textContent = group.group;
            wrap.appendChild(h);
            group.actions.forEach(a => {
                const row = document.createElement('div');
                row.className = 'stack-row local-key-row';
                row.style.cssText = 'gap:8px;align-items:center;margin-bottom:4px';
                row.dataset.label = (a.label + ' ' + a.action).toLowerCase();
                // Label PLUS what this key becomes on the other screens.
                // fire() rewrites 19 of these actions by screen, and 15 rows
                // are only ever the far side of that rewrite — flat rows made
                // "Guide: up" look like the way to walk the guide, when it
                // does nothing on live television and "Channel up" is the
                // binding that actually works on all three screens.
                const lab = document.createElement('span');
                lab.style.cssText = 'flex:1 1 40%;min-width:0;display:flex;flex-direction:column;gap:1px';
                const labName = document.createElement('span');
                labName.textContent = a.label;
                labName.title = a.action;
                lab.appendChild(labName);
                if (a.auto_from && a.auto_from.length) {
                    // Reached automatically. Still bindable — a handset with
                    // spare buttons may want a dedicated one — but it is not
                    // where most people should start.
                    row.classList.add('local-key-derived');
                    labName.style.opacity = '.7';
                    const auto = document.createElement('span');
                    auto.className = 'hint-inline';
                    auto.style.cssText = 'font-size:.85em;opacity:.75';
                    auto.textContent = 'automatic from ' + a.auto_from.join(' / ')
                        + ' — a separate key here is optional';
                    lab.appendChild(auto);
                } else if (a.on_guide || a.on_shelf || a.note) {
                    const ctx = document.createElement('span');
                    ctx.className = 'hint-inline';
                    ctx.style.cssText = 'font-size:.85em;opacity:.75';
                    if (a.note) {
                        ctx.textContent = a.note;
                    } else {
                        const bits = [];
                        if (a.on_guide) bits.push('on the guide: ' + a.on_guide);
                        if (a.on_shelf) bits.push('on the shelf: ' + a.on_shelf);
                        ctx.textContent = bits.join(' · ');
                    }
                    lab.appendChild(ctx);
                }
                // MANY keys per action, not one. Several actions are bound to
                // two or three keys by default (KEY_TEXT and KEY_EPG both show
                // teletext; KEY_OK and KEY_SELECT are both select; every digit
                // has a top-row AND a numpad key), and a single-input row
                // silently dropped all but the first the moment you saved.
                const keys = document.createElement('span');
                keys.className = 'local-key-keys';
                keys.dataset.action = a.action;
                keys.style.cssText = 'flex:1 1 38%;min-width:0;display:flex;flex-wrap:wrap;gap:4px;align-items:center';
                keysFor(keyMap, a.action).forEach(k => keys.appendChild(keyChip(k)));
                if (!keys.children.length) keys.appendChild(noKeyHint());
                const learn = document.createElement('button');
                learn.type = 'button';
                learn.className = 'btn btn-ghost btn-learn-key';
                learn.textContent = 'Learn';
                row.append(lab, keys, learn);
                wrap.appendChild(row);
            });
            list.appendChild(wrap);
        });
        updateLocalKeyHints();
        applyLocalKeyFilter();
    }

    function renderLocalRemote(c) {
        document.getElementById('localRemoteToggle').checked = !!c.enabled;
        const sel = document.getElementById('localRemoteDevice');
        const wanted = sel.value || c.device || '';
        sel.innerHTML = '<option value="">Auto</option>';
        (c.devices || []).filter(d => d.has_keys).forEach(d => {
            const opt = document.createElement('option');
            opt.value = d.path;
            opt.textContent = `${d.name} (${d.path}${d.phys ? ', ' + d.phys : ''})`;
            sel.appendChild(opt);
        });
        sel.value = wanted;
        // The listener's own view of the world. An empty dropdown plus a
        // "running" flag and no last key is exactly the state this box sat in
        // for four weeks (a 2.4GHz dongle unplugged, ~90,000 log lines of
        // "no input device found" that nothing in the UI ever showed), so say
        // it here rather than leaving the operator to guess.
        const seen = document.getElementById('localRemoteLastSeen');
        if (seen) seen.textContent = c.last_seen || '—';
        const st = document.getElementById('localRemoteSettingsStatus');
        if (st && c.enabled && !(c.devices || []).some(d => d.has_keys)) {
            st.textContent = 'No input device is connected, so nothing can reach the station. '
                + 'A USB or 2.4GHz remote needs its receiver plugged in; a Bluetooth one needs pairing above.';
        }
        renderLocalKeyMap(c.catalogue, c.key_map);
    }

    function loadLocalRemote() {
        return api('/api/local-remote').then(c => {
            if (!c || c.error) return null;
            renderLocalRemote(c);
            return c;
        });
    }
    loadLocalRemote();

    function applyLocalKeyFilter() {
        const el = document.getElementById('localKeyFilter');
        const q = (el ? el.value : '').trim().toLowerCase();
        const hideDerived = !!document.getElementById('localKeyHideDerived')?.checked;
        document.querySelectorAll('#localKeyMapList .local-key-row').forEach(row => {
            const derived = row.classList.contains('local-key-derived');
            const hit = !q || row.dataset.label.includes(q);
            // A derived row stays visible when it is mapped, so a binding can
            // never be hidden from the person who made it.
            const mapped = !!row.querySelector('.local-key-chip');
            row.style.display = (hit && (!hideDerived || !derived || mapped)) ? '' : 'none';
        });
        document.querySelectorAll('#localKeyMapList .local-key-group').forEach(g => {
            const any = Array.from(g.querySelectorAll('.local-key-row')).some(r => r.style.display !== 'none');
            g.style.display = any ? '' : 'none';
        });
    }
    document.getElementById('localKeyFilter')?.addEventListener('input', applyLocalKeyFilter);
    document.getElementById('localKeyHideDerived')?.addEventListener('change', applyLocalKeyFilter);

    // Delegated, because the rows are built from the catalogue at load time —
    // a querySelectorAll at init would bind to nothing.
    document.getElementById('localKeyMapList')?.addEventListener('click', async (e) => {
        const row = e.target.closest('.local-key-row');
        if (!row) return;
        const holder = row.querySelector('.local-key-keys');
        if (e.target.classList.contains('btn-remove-key')) {
            const chip = e.target.closest('.local-key-chip');
            if (chip) chip.remove();
            if (!holder.children.length) holder.appendChild(noKeyHint());
            updateLocalKeyHints();
            return;
        }
        if (!e.target.classList.contains('btn-learn-key')) return;
        const btn = e.target;
        const device = document.getElementById('localRemoteDevice').value;
        const original = btn.textContent;
        btn.textContent = 'Press a button…';
        btn.disabled = true;
        const r = await api('/api/local-remote/learn', 'POST', { device, timeout: 10 });
        btn.textContent = original;
        btn.disabled = false;
        if (r.error) { toast(r.error, 'err'); return; }
        // Learn ADDS a key. A handset with two buttons for one job (or a top-row
        // and a numpad digit) wants both, and re-learning the same key must not
        // duplicate the chip.
        if (chipKeys(holder).includes(r.key)) {
            toast(`${r.key} is already mapped here`, 'info');
        } else {
            holder.querySelectorAll('.local-key-none').forEach(n => n.remove());
            holder.appendChild(keyChip(r.key));
            updateLocalKeyHints();
            toast(`Learned: ${r.key}`, 'ok');
        }
    });

    document.getElementById('localRemoteToggle').addEventListener('change', async (e) => {
        const r = await api('/api/local-remote', 'POST', { enabled: e.target.checked });
        if (r.error) toast(r.error, 'err'); else toast(`Local remote control ${e.target.checked ? 'on' : 'off'}`, 'info');
    });

    document.getElementById('btnSaveLocalRemote').addEventListener('click', async () => {
        const st = document.getElementById('localRemoteSettingsStatus');
        const keyMap = {};
        localKeyRows().forEach(h => {
            chipKeys(h).forEach(k => { keyMap[k] = h.dataset.action; });
        });
        const r = await api('/api/local-remote', 'POST', {
            device: document.getElementById('localRemoteDevice').value,
            key_map: keyMap,
            managed_actions: localManagedActions(),
        });
        if (r.error) { toast(r.error, 'err'); st.textContent = r.error; return; }
        st.textContent = 'Saved.';
        toast('Local remote settings saved', 'ok');
    });

    // ---- Bluetooth pairing, for a Bluetooth handset ----------------------
    // Scanning is a background job server-side (see bluetooth_remote.py), so
    // this starts one and polls while it runs rather than hanging on a 20s
    // request.
    let btPollTimer = null;

    function renderBtDevices(s) {
        const probEl = document.getElementById('btAdapterProblem');
        const problem = s.adapter && s.adapter.problem;
        if (probEl) {
            probEl.style.display = problem ? '' : 'none';
            probEl.textContent = problem || '';
        }
        const statusEl = document.getElementById('btScanStatus');
        if (statusEl) {
            if (s.scan_error) statusEl.textContent = s.scan_error;
            else if (s.scanning) statusEl.textContent = `Scanning… ${s.seconds_left}s left`;
            else statusEl.textContent = '';
        }
        const btn = document.getElementById('btnBtScan');
        if (btn) btn.disabled = !!s.scanning;
        const list = document.getElementById('btDeviceList');
        if (!list) return;
        const devs = s.devices || [];
        if (!devs.length) {
            list.innerHTML = '<div class="hint">No Bluetooth devices found yet. Put the handset into pairing mode and scan.</div>';
            return;
        }
        list.innerHTML = '';
        devs.forEach(d => {
            const row = document.createElement('div');
            row.className = 'stack-row';
            row.style.cssText = 'gap:8px;align-items:center;margin:3px 0';
            const name = document.createElement('span');
            name.style.cssText = 'flex:1 1 auto;min-width:0';
            const bits = [];
            if (d.input_like) bits.push('likely a remote');
            if (d.connected) bits.push('connected');
            else if (d.paired) bits.push('paired');
            // textContent throughout: a device name is whatever a stranger's
            // handset, phone or fridge put in its advertisement, so it never
            // goes near innerHTML.
            if (d.name) {
                name.appendChild(document.createTextNode(d.name));
            } else {
                const unnamed = document.createElement('em');
                unnamed.textContent = '(unnamed)';
                name.appendChild(unnamed);
            }
            const meta = document.createElement('span');
            meta.className = 'hint-inline';
            meta.textContent = ' ' + d.mac + (bits.length ? ' — ' + bits.join(', ') : '');
            name.appendChild(meta);
            row.appendChild(name);
            const mk = (label, path) => {
                const b = document.createElement('button');
                b.type = 'button';
                b.className = 'btn btn-ghost';
                b.textContent = label;
                b.addEventListener('click', async () => {
                    b.disabled = true;
                    const prev = b.textContent;
                    b.textContent = '…';
                    const r = await api(`/api/local-remote/bluetooth/${path}`, 'POST', { mac: d.mac });
                    b.disabled = false;
                    b.textContent = prev;
                    if (r.error) { toast(r.error, 'err'); return; }
                    if (r.warning) toast(r.warning, 'info');
                    else toast(`${label} — done`, 'ok');
                    // A freshly connected handset becomes a /dev/input node;
                    // select it straight away, which is the whole point of
                    // pairing from here rather than over ssh.
                    const c = await loadLocalRemote();
                    if (r.input_device && c) {
                        const sel = document.getElementById('localRemoteDevice');
                        sel.value = r.input_device;
                        toast(`Using ${r.input_device} — press Save to keep it`, 'info');
                    }
                    refreshBt();
                });
                return b;
            };
            if (!d.paired) row.appendChild(mk('Pair', 'pair'));
            else if (!d.connected) row.appendChild(mk('Connect', 'connect'));
            else row.appendChild(mk('Disconnect', 'disconnect'));
            if (d.paired) row.appendChild(mk('Forget', 'forget'));
            list.appendChild(row);
        });
    }

    function refreshBt() {
        return api('/api/local-remote/bluetooth').then(s => {
            if (!s || s.error) return;
            renderBtDevices(s);
            if (s.scanning && !btPollTimer) {
                btPollTimer = setInterval(() => {
                    api('/api/local-remote/bluetooth').then(s2 => {
                        if (!s2 || s2.error) return;
                        renderBtDevices(s2);
                        if (!s2.scanning) { clearInterval(btPollTimer); btPollTimer = null; loadLocalRemote(); }
                    });
                }, 2000);
            }
        });
    }

    document.getElementById('btnBtScan')?.addEventListener('click', async () => {
        const r = await api('/api/local-remote/bluetooth/scan', 'POST', { seconds: 20 });
        if (r.error) { toast(r.error, 'err'); return; }
        refreshBt();
    });
    // Only when the panel is actually opened — this shells out to bluetoothctl
    // and there is no reason to do that on every page load.
    document.getElementById('localRemoteSettingsPanel')?.addEventListener('toggle', (e) => {
        if (e.target.open) refreshBt();
    });

    // Local HDMI output — on/off toggle + a full display settings panel that
    // applies live (mpv restarts, no rebuild).
    function renderHdmiStatus(s) {
        if (!s || (s.error === undefined && s.enabled === undefined)) return;
        const tog = document.getElementById('hdmiOutputToggle');
        const hint = document.getElementById('hdmiOutputHint');
        tog.checked = !!s.enabled;
        tog.disabled = !s.supported && !s.enabled;
        let msg = '';
        if (s.reason) msg = `⚠ ${s.reason}`;
        else if (s.enabled && s.running) msg = `● On air locally${s.displays && s.displays.length ? ' → ' + s.displays.join(', ') : ''}`;
        else if (s.enabled && !s.running) msg = 'Starting…';
        else if (s.offair) msg = '○ Off air — screen black, player kept warm (instant back on air)';
        else if (s.displays && s.displays.length) msg = `Display ready: ${s.displays.join(', ')}`;
        hint.textContent = msg;
    }
    function fillSelect(id, options, current) {
        const el = document.getElementById(id);
        if (!el) return;
        el.innerHTML = options.map(o => {
            const [val, label] = Array.isArray(o) ? o : [o, o];
            return `<option value="${String(val).replace(/"/g, '&quot;')}"${val === current ? ' selected' : ''}>${label}</option>`;
        }).join('');
        // if the saved value isn't among the options, add it so it's not lost
        if (current != null && !options.some(o => (Array.isArray(o) ? o[0] : o) === current)) {
            el.insertAdjacentHTML('afterbegin', `<option value="${String(current).replace(/"/g, '&quot;')}" selected>${current} (saved)</option>`);
        }
    }
    function loadHdmiPanel() {
        return api('/api/hdmi').then(d => {
            if (!d || d.error) return;
            renderHdmiStatus(d.status);
            const s = d.settings || {};
            fillSelect('hdmiVo', d.vo_options || [], s.vo);
            fillSelect('hdmiHwdec', d.hwdec_options || [], s.hwdec);
            fillSelect('hdmiConnector',
                [['auto', 'Auto']].concat((d.connectors || []).map(c => [c.name, `${c.name} (${c.status})`])), s.connector);
            const delay = document.getElementById('hdmiAudioDelay');
            delay.value = s.audio_delay ?? 0;
            document.getElementById('hdmiDelayVal').textContent = (+delay.value).toFixed(2);
            document.getElementById('hdmiExtraArgs').value = s.extra_args || '';
            document.getElementById('hdmiLoudnorm').checked = !!s.loudnorm_enabled;
            document.getElementById('hdmiFilmSpeed').checked = !!s.film_speed;
            // "" is a real choice here (no preference), so don't ?? it away.
            document.getElementById('hdmiAudioLanguage').value =
                (s.audio_language === undefined || s.audio_language === null) ? 'eng' : s.audio_language;
        });
    }
    loadHdmiPanel();

    // ---- Lower the picture, for a viewer that loses the top edge (a Slingbox) ----
    // Never part of the display settings' Save, which restarts the player.
    (function () {
        const bar = document.getElementById('pictureLower');
        const val = document.getElementById('pictureLowerVal');
        if (!bar) return;
        let saved = 0;
        const show = p => { val.textContent = +p ? `${+p}%` : 'off'; };
        const set = p => { saved = +p || 0; bar.value = saved; show(saved); };
        const load = () => api('/api/display/picture-lower').then(d => { if (d && !d.error) set(d.percent); });
        bar.addEventListener('input', () => show(bar.value));
        bar.addEventListener('change', async () => {
            const r = await api('/api/display/picture-lower', 'POST', { percent: +bar.value });
            if (!r || r.error) {
                set(saved);
                toast((r && r.error) || 'Could not move the picture', 'err');
                return;
            }
            set(r.percent);
            toast(r.moved ? 'Picture moved' : 'Saved. It moves when the player next restarts', 'ok');
        });
        load();
    })();

    // ---- Sound output: which socket (sound_output.py) ----
    // On its own card, and never part of the display settings' Save: that used
    // to send the sound choice along with every nudge of the sync slider.
    let soundOutputBusy = false;
    function renderSoundOutput(st) {
        const now = document.getElementById('soundOutputNow');
        const box = document.getElementById('soundOutputChoices');
        const note = document.getElementById('soundOutputStatus');
        if (!now || !box) return;
        if (!st || st.error || !st.sockets) {
            now.textContent = 'Could not read the sound output' + (st && st.error ? `: ${st.error}` : '.');
            return;
        }
        const name = id => (st.sockets.find(s => s.id === id) || {}).label || id;
        const playing = st.sockets.filter(s => s.playing);
        now.textContent = playing.length
            ? `Sound is going to: ${playing.map(s => s.label).join(', ')}`
            : (st.target ? `Set to ${name(st.target)}. No sound is playing at the moment.`
                         : `Set by hand to ${st.device || 'the player default'}.`);
        const pluggedText = s => !s.available ? 'not available on composite'
            : s.plugged === true ? 'something is plugged in'
            : s.plugged === false ? 'nothing plugged in' : "can't tell if anything is plugged in";
        const opts = [{ id: 'auto', label: 'Automatic', available: true,
                        where: 'Follows the picture, even if you move the cable',
                        state: st.follows ? `now ${name(st.follows)}` : '' }]
            .concat(st.sockets.map(s => ({ ...s, state: pluggedText(s) })));
        box.innerHTML = '';
        opts.forEach(o => {
            const b = document.createElement('button');
            b.type = 'button';
            b.className = 'sound-output-choice';
            b.dataset.output = o.id;
            b.setAttribute('aria-pressed', String(o.id === st.choice));
            b.disabled = !o.available || soundOutputBusy;
            [['strong', o.label], ['span', o.where], ['em', o.state]].forEach(([tag, text]) => {
                const el = document.createElement(tag);
                el.textContent = text || '';
                b.appendChild(el);
            });
            b.addEventListener('click', () => chooseSoundOutput(o.id));
            box.appendChild(b);
        });
        note.textContent = st.warning ? `⚠ ${st.warning}`
            : st.stream_copy ? "The station's own stream gets the same sound."
            : "The station's own stream has no sound on this choice.";
    }
    async function loadSoundOutput() { renderSoundOutput(await api('/api/display/sound')); }
    async function chooseSoundOutput(output) {
        if (soundOutputBusy) return;
        soundOutputBusy = true;
        document.querySelectorAll('.sound-output-choice').forEach(b => { b.disabled = true; });
        const r = await api('/api/display/sound', 'POST', { output });
        // The player takes a second or two to open the new socket: read the
        // state again then, so the page shows where the sound really went.
        await new Promise(res => setTimeout(res, 2000));
        soundOutputBusy = false;
        await loadSoundOutput();
        if (r && r.error) {
            document.getElementById('soundOutputStatus').textContent = r.error;
            toast(r.error, 'err');
        } else {
            toast('Sound output changed', 'ok');
        }
    }
    if (document.getElementById('soundOutputCard')) {
        loadSoundOutput();
        // Plugging a cable in should show without a reload, but only while
        // somebody is looking at the card.
        setInterval(() => {
            const card = document.getElementById('soundOutputCard');
            if (!document.hidden && card.offsetParent && !soundOutputBusy) loadSoundOutput();
        }, 5000);
    }

    // ---- Picture output: HDMI or composite (video_output.py) ----
    // A Pi 4 has one or the other, chosen at boot, so every switch is "write the
    // boot files, then restart the Pi". The page only ever describes what the
    // server says BOOTED; the choice waiting for a restart is shown apart.
    const VIDEO_OUTPUT_NAMES = { hdmi: 'HDMI', composite: 'Composite (PAL)' };
    let videoOutputState = null;
    function videoOutputNotes(target) {
        if (target === 'composite') {
            return `<strong>Switching to composite:</strong><ul>
                <li>The HDMI screen goes dark. The picture comes out of the yellow plug, the sound out of the red and white plugs of the same AV cable.</li>
                <li>The TV's own remote over HDMI (CEC) stops working. A Bluetooth or USB remote on the Pi carries on.</li>
                <li>To come back, open this page from a phone or computer and switch to HDMI.</li></ul>`;
        }
        return `<strong>Switching to HDMI:</strong> the picture and sound go back to the micro-HDMI port with your saved HDMI settings, and the composite output goes dark.`;
    }
    function renderVideoOutput() {
        const st = videoOutputState, now = document.getElementById('videoOutputNow');
        const sel = document.getElementById('videoOutputSelect');
        const arm = document.getElementById('armVideoOutput');
        const btnNow = document.getElementById('btnVideoOutputReboot');
        const btnLater = document.getElementById('btnVideoOutputLater');
        const btnCancel = document.getElementById('btnVideoOutputCancel');
        const statusEl = document.getElementById('videoOutputStatus');
        const notes = document.getElementById('videoOutputNotes');
        if (!now || !sel) return;
        if (!st || st.error) {
            now.textContent = 'Could not read the picture output' + (st && st.error ? `: ${st.error}` : '.');
            [arm, btnNow, btnLater].forEach(el => { if (el) el.disabled = true; });
            return;
        }
        let html = `Now on: ${VIDEO_OUTPUT_NAMES[st.booted] || st.booted}`;
        if (st.pending) {
            html += ` <span class="is-pending">· switches to ${VIDEO_OUTPUT_NAMES[st.configured] || st.configured} at the next restart</span>`;
        }
        now.innerHTML = html;
        btnCancel.hidden = !st.pending;
        const hdmiNote = document.getElementById('videoOutputHdmiNote');
        if (hdmiNote) hdmiNote.hidden = st.booted !== 'composite';
        const helper = st.helper || {};
        let block = '';
        if (st.problem) block = st.problem;
        else if (!helper.installed) block = 'Needs a one-time setup first. Over SSH: cd ~/retro-tv-station && sudo bash docs/video-output-setup.sh';
        else if (!helper.current) block = 'The installed helper is out of date. Over SSH, run docs/video-output-setup.sh again.';
        const target = sel.value;
        const differs = target !== st.booted;
        arm.disabled = !!block || !differs;
        if (arm.disabled) arm.checked = false;
        const ready = !arm.disabled && arm.checked;
        btnNow.disabled = !ready;
        // "At the next restart" is pointless when that is already what's waiting.
        btnLater.disabled = !ready || (st.pending && st.configured === target);
        notes.hidden = !differs;
        if (differs) notes.innerHTML = videoOutputNotes(target);
        if (block) statusEl.textContent = block;
        else if (!differs) statusEl.textContent = st.pending ? '' : `Already on ${VIDEO_OUTPUT_NAMES[st.booted]}.`;
        else if (!arm.checked) statusEl.textContent = 'Tick Arm, then choose when to switch.';
    }
    async function loadVideoOutput(keepChoice) {
        videoOutputState = await api('/api/display/output');
        const sel = document.getElementById('videoOutputSelect');
        if (sel && !keepChoice && videoOutputState && !videoOutputState.error) {
            sel.value = videoOutputState.configured || videoOutputState.booted;
        }
        renderVideoOutput();
    }
    async function videoOutputBreakCheck() {
        try {
            const nb = await api('/api/next-break');
            if (nb && typeof nb.seconds_until === 'number') {
                if (nb.kind === 'now' || nb.seconds_until <= 0) return '⚠ A break is on air right now. Restarting cuts the adverts off, so better to wait.';
                if (nb.seconds_until < 150) return `⚠ A break starts in ${Math.round(nb.seconds_until)}s. Better to wait until it has finished.`;
            }
        } catch (err) { /* no break info: arm anyway */ }
        return 'Armed. "Restart now" takes the station off air for a minute or two.';
    }
    async function switchVideoOutput(output, reboot) {
        const statusEl = document.getElementById('videoOutputStatus');
        const arm = document.getElementById('armVideoOutput');
        ['btnVideoOutputReboot', 'btnVideoOutputLater', 'btnVideoOutputCancel']
            .forEach(id => { document.getElementById(id).disabled = true; });
        statusEl.textContent = reboot ? 'Saving the switch…' : 'Saving…';
        const r = await api('/api/display/output', 'POST', { output, reboot });
        arm.checked = false;
        ['btnVideoOutputCancel'].forEach(id => { document.getElementById(id).disabled = false; });
        if (r && r.error) {
            statusEl.textContent = r.error;
            toast(r.error, 'err');
            loadVideoOutput(true);
            return;
        }
        videoOutputState = r;
        renderVideoOutput();
        if (r.warning) { statusEl.textContent = r.warning; toast(r.warning, 'info'); return; }
        if (!r.rebooting) {
            statusEl.textContent = r.pending
                ? `Saved. The Pi comes up on ${VIDEO_OUTPUT_NAMES[r.configured]} the next time it restarts.`
                : `Nothing waiting: the Pi stays on ${VIDEO_OUTPUT_NAMES[r.booted]}.`;
            return;
        }
        // The Pi restarts three seconds after answering. Wait for it to come
        // back, and only call it done once it reports the NEW output.
        statusEl.textContent = `Restarting the Pi to switch to ${VIDEO_OUTPUT_NAMES[output]}. This page reconnects by itself…`;
        toast('Restarting the Pi', 'info');
        const deadline = Date.now() + 5 * 60000;
        await new Promise(res => setTimeout(res, 20000));
        while (Date.now() < deadline) {
            const st = await api('/api/display/output');
            if (st && !st.error && st.booted === output) {
                videoOutputState = st;
                renderVideoOutput();
                statusEl.textContent = `Back up on ${VIDEO_OUTPUT_NAMES[output]}.`;
                toast(`Now on ${VIDEO_OUTPUT_NAMES[output]}`, 'ok');
                refreshStatus();
                return;
            }
            await new Promise(res => setTimeout(res, 5000));
        }
        statusEl.textContent = 'The Pi has not come back on the new output after 5 minutes. Check the box.';
        toast('The Pi has not come back after 5 minutes', 'err');
        loadVideoOutput(true);
    }
    (function wireVideoOutput() {
        const sel = document.getElementById('videoOutputSelect');
        const arm = document.getElementById('armVideoOutput');
        if (!sel || !arm) return;
        sel.addEventListener('change', () => { arm.checked = false; renderVideoOutput(); });
        arm.addEventListener('change', async () => {
            renderVideoOutput();
            if (arm.checked) document.getElementById('videoOutputStatus').textContent = await videoOutputBreakCheck();
        });
        document.getElementById('btnVideoOutputReboot').addEventListener('click', () => switchVideoOutput(sel.value, true));
        document.getElementById('btnVideoOutputLater').addEventListener('click', () => switchVideoOutput(sel.value, false));
        document.getElementById('btnVideoOutputCancel').addEventListener('click', () => {
            if (!videoOutputState) return;
            sel.value = videoOutputState.booted;
            switchVideoOutput(videoOutputState.booted, false);
        });
        loadVideoOutput(false);
    })();
    document.getElementById('hdmiOutputToggle').addEventListener('change', async (e) => {
        const r = await api('/api/hdmi', 'POST', { enabled: e.target.checked });
        if (r && r.error) { toast(r.error, 'err'); return; }
        renderHdmiStatus(r);
        if (r && r.reason) toast(r.reason, 'info');
        else toast(e.target.checked ? 'On air' : 'Off air', 'info');
    });
    // Arm-then-press, instead of a confirm() dialog. The Android handset is a
    // WebView and never shows confirm(), so from the app these buttons did
    // nothing whatever — reported 2026-08-15. Two taps on the PAGE work in
    // every client, and need no new APK.
    //
    // Arming is also where the break check belongs: it is shown next to the
    // button while you decide, rather than buried in a dialog that has to be
    // dismissed before you can look at anything.
    const armButton = (boxId, btnId, statusId, check) => {
        const box = document.getElementById(boxId), btn = document.getElementById(btnId);
        if (!box || !btn) return;
        box.addEventListener('change', async () => {
            btn.disabled = !box.checked;
            const statusEl = document.getElementById(statusId);
            if (!box.checked) { if (statusEl) statusEl.textContent = ''; return; }
            if (statusEl) statusEl.textContent = check ? await check() : 'Armed — press the button to go ahead.';
        });
    };
    // Restarting mid-break cuts the adverts off air, and restarting just
    // BEFORE a junction is worse: the junction then builds its cards against a
    // box that is still starting up. That is how the 2026-08-04 ident loop
    // happened.
    armButton('armRestartService', 'btnRestartService', 'restartServiceStatus', async () => {
        try {
            const nb = await api('/api/next-break');
            if (nb && typeof nb.seconds_until === 'number') {
                if (nb.kind === 'now' || nb.seconds_until <= 0) {
                    return '⚠ A BREAK IS ON AIR RIGHT NOW — restarting cuts the adverts off. Better to wait.';
                }
                if (nb.seconds_until < 90) {
                    return `⚠ A break starts in ${Math.round(nb.seconds_until)}s — better to wait until it has finished.`;
                }
                return `Armed. Next break in ${Math.round(nb.seconds_until / 60)} min — about 20s off air, then it rejoins the same programme.`;
            }
        } catch (err) { /* status unavailable — arm anyway, just without the warning */ }
        return 'Armed — about 20s off air, then it rejoins the same programme.';
    });
    armButton('armRebootDevice', 'btnRebootDevice', 'rebootStatus',
              async () => 'Armed — the picture drops for a minute or two while the Pi restarts.');

    document.getElementById('btnRestartService').addEventListener('click', async (e) => {
        const btn = e.target, statusEl = document.getElementById('restartServiceStatus');
        btn.disabled = true; btn.textContent = 'Restarting…';
        statusEl.textContent = 'Restarting — the picture will drop for a few seconds.';
        const r = await api('/api/system/restart-service', 'POST');
        // A hard error came back BEFORE the restart began (no sudoers rule).
        if (r && r.error) {
            btn.disabled = false; btn.textContent = '↻ Restart station';
            statusEl.textContent = r.error;
            toast(r.error, 'err');
            return;
        }
        // Otherwise it is on its way. The reply may or may not arrive — systemd
        // kills the server mid-request — so neither a response nor a failure is
        // evidence either way. Wait for the station to answer again instead.
        const deadline = Date.now() + 90000;
        (async function waitForItBack() {
            while (Date.now() < deadline) {
                await new Promise(res => setTimeout(res, 3000));
                try {
                    const s = await api('/api/system-status');
                    if (s && !s.error) {
                        statusEl.textContent = 'Back on air.';
                        btn.disabled = false; btn.textContent = '↻ Restart station';
                        toast('Station restarted — back on air', 'ok');
                        refreshStatus();
                        return;
                    }
                } catch (err) { /* still down — keep waiting */ }
            }
            statusEl.textContent = 'Still not answering after 90s — check the box.';
            btn.disabled = false; btn.textContent = '↻ Restart station';
            toast('Station has not come back after 90s', 'err');
        })();
    });
    document.getElementById('btnReconnectNas').addEventListener('click', async (e) => {
        const btn = e.target, statusEl = document.getElementById('reconnectNasStatus');
        btn.disabled = true; const label = btn.textContent; btn.textContent = 'Reconnecting…';
        statusEl.textContent = '';
        const r = await api('/api/system/reconnect-nas', 'POST');
        btn.disabled = false; btn.textContent = label;
        // Report share by share. A single "NAS reconnected" was how one share
        // could come back, another stay down, and the button still say it had
        // worked — with half the library missing.
        const lines = (r.mounts || []).map(m =>
            `${m.mounted ? '✅' : '❌'} ${m.name} (${m.path})`).join('<br>');
        if (r.status === 'reconnected') {
            statusEl.innerHTML = lines || 'NAS reconnected';
            toast(`All ${r.total} NAS share(s) reconnected`, 'ok');
        } else if (r.mounts && r.mounts.length) {
            statusEl.innerHTML = lines + '<br>A reboot may be needed for the ones still down.';
            toast(`${r.reconnected} of ${r.total} share(s) back — ${r.error || 'some still down'}`, 'err');
        } else {
            statusEl.textContent = r.error || 'Still not mounted — a reboot may be needed';
            toast(r.error || 'Reconnect failed', 'err');
        }
    });
    document.getElementById('btnRebootDevice').addEventListener('click', async (e) => {
        const btn = e.target, statusEl = document.getElementById('rebootStatus');
        btn.disabled = true; btn.textContent = 'Rebooting…';
        statusEl.textContent = 'Rebooting — the picture will drop, then come back on its own.';
        const r = await api('/api/system/reboot', 'POST');
        if (r && r.error) {
            btn.disabled = false; btn.textContent = '⟲ Reboot device';
            statusEl.textContent = r.error;
            toast(r.error, 'err');
        }
        // On success there's usually no response at all (the box goes down
        // mid-request) — leave the button disabled/"Rebooting…" rather than
        // re-enabling it, since the page itself is about to lose the box.
    });

    /* ---------- Settings backup / restore ---------- */
    // config/*.json is gitignored, so an in-place `git pull` upgrade already
    // preserves it. This covers the cases nothing else does: a fresh install,
    // a move to another machine, a dead card. See settings_backup.py.
    const backupSize = (n) => n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.round(n / 1024)} KB`;

    async function refreshBackupList() {
        const el = document.getElementById('backupList');
        if (!el) return;
        const r = await api('/api/settings/backups');
        if (r.error) { el.textContent = r.error; return; }
        if (!r.backups || !r.backups.length) {
            el.innerHTML = '<em>No backups yet.</em>';
            return;
        }
        el.innerHTML = r.backups.map(b => {
            const when = new Date(b.modified * 1000).toLocaleString();
            // A pre-restore copy is taken automatically, not asked for — say so,
            // otherwise the list looks like it grew one on its own.
            const tag = b.automatic ? ' <small class="muted">(auto, pre-restore)</small>' : '';
            return `<div style="margin:3px 0">
                <code>${when}</code> · ${backupSize(b.bytes)}${tag}
                <a href="/api/settings/backup/${encodeURIComponent(b.name)}" download>download</a> ·
                <button class="btn-link btn-link-danger" data-restore="${b.name}">restore</button> ·
                <button class="btn-link" data-delbackup="${b.name}">delete</button>
            </div>`;
        }).join('');
    }

    document.getElementById('btnBackupSettings')?.addEventListener('click', async (e) => {
        const btn = e.target, statusEl = document.getElementById('backupStatus');
        btn.disabled = true; const label = btn.textContent; btn.textContent = 'Backing up…';
        const withMeta = document.getElementById('backupWithMetadata').checked;
        const r = await api('/api/settings/backup', 'POST', { with_metadata: withMeta });
        btn.disabled = false; btn.textContent = label;
        if (r.error) { statusEl.textContent = r.error; toast(r.error, 'err'); return; }
        statusEl.textContent = `Saved ${r.name} (${backupSize(r.bytes)})`;
        toast('Settings backed up', 'ok');
        refreshBackupList();
    });

    document.getElementById('backupList')?.addEventListener('click', async (e) => {
        const restoreName = e.target.dataset?.restore;
        const delName = e.target.dataset?.delbackup;
        if (restoreName) {
            if (!confirm(`Restore settings from ${restoreName}?\n\nThis REPLACES your current settings. A copy of what's being replaced is saved first. The station needs a restart afterwards.`)) return;
            const r = await api('/api/settings/restore', 'POST', { name: restoreName });
            if (r.error) { toast(r.error, 'err'); return; }
            toast(`Restored ${r.restored.length} file(s) — restart to apply`, 'ok');
            document.getElementById('backupStatus').textContent =
                `Restored ${r.restored.length} file(s). Previous settings saved as ${r.safety_copy || '(none)'}. Restart the station to apply.`;
            refreshBackupList();
        } else if (delName) {
            if (!confirm(`Delete ${delName}?`)) return;
            const r = await api(`/api/settings/backup/${encodeURIComponent(delName)}`, 'DELETE');
            if (r.error) { toast(r.error, 'err'); return; }
            refreshBackupList();
        }
    });

    document.getElementById('btnRestoreUpload')?.addEventListener('click', async (e) => {
        const input = document.getElementById('restoreFile');
        const file = input.files && input.files[0];
        if (!file) { toast('Choose a backup file first', 'err'); return; }
        if (!confirm(`Restore settings from ${file.name}?\n\nThis REPLACES your current settings. A copy of what's being replaced is saved first. The station needs a restart afterwards.`)) return;
        const btn = e.target; btn.disabled = true; const label = btn.textContent; btn.textContent = 'Restoring…';
        // Raw fetch rather than api(): this is multipart, and setting
        // Content-Type by hand would clobber the boundary.
        const fd = new FormData(); fd.append('file', file);
        let r;
        try {
            const res = await fetch('/api/settings/restore', { method: 'POST', body: fd });
            r = await res.json().catch(() => ({ error: `HTTP ${res.status}` }));
            if (!res.ok && !r.error) r = { error: `HTTP ${res.status}` };
        } catch (err) { r = { error: err.message }; }
        btn.disabled = false; btn.textContent = label;
        if (r.error) {
            document.getElementById('backupStatus').textContent = r.error;
            toast(r.error, 'err');
            return;
        }
        input.value = '';
        document.getElementById('backupStatus').textContent =
            `Restored ${r.restored.length} file(s). Previous settings saved as ${r.safety_copy || '(none)'}. Restart the station to apply.`;
        toast(`Restored ${r.restored.length} file(s) — restart to apply`, 'ok');
        refreshBackupList();
    });

    refreshBackupList();
    // live readout as the delay slider drags; apply on release
    document.getElementById('hdmiAudioDelay').addEventListener('input', (e) => {
        document.getElementById('hdmiDelayVal').textContent = (+e.target.value).toFixed(2);
    });
    async function applyHdmiSettings(extra) {
        const st = document.getElementById('hdmiSettingsStatus');
        st.textContent = 'Applying…';
        const patch = Object.assign({
            vo: document.getElementById('hdmiVo').value,
            hwdec: document.getElementById('hdmiHwdec').value,
            connector: document.getElementById('hdmiConnector').value,
            audio_delay: +document.getElementById('hdmiAudioDelay').value,
            extra_args: document.getElementById('hdmiExtraArgs').value.trim(),
            loudnorm_enabled: document.getElementById('hdmiLoudnorm').checked,
            film_speed: document.getElementById('hdmiFilmSpeed').checked,
            audio_language: document.getElementById('hdmiAudioLanguage').value,
        }, extra || {});
        const r = await api('/api/hdmi/settings', 'POST', patch);
        if (r && r.error) { st.textContent = r.error; toast(r.error, 'err'); return; }
        renderHdmiStatus(r);
        st.textContent = 'Applied — the on-screen player is restarting (~2s).';
    }
    document.getElementById('btnSaveHdmi').addEventListener('click', () => applyHdmiSettings());
    // dragging the sync slider applies on release, so you can dial it in live
    document.getElementById('hdmiAudioDelay').addEventListener('change', () => applyHdmiSettings());
    // Language applies on pick, like the sync slider — it only takes effect on
    // the NEXT clip loaded, so there is nothing to dial in and no reason to
    // make the operator find Save for it.
    document.getElementById('hdmiAudioLanguage').addEventListener('change', () => applyHdmiSettings());
    document.getElementById('dogMode').addEventListener('change', (e) => {
        const isImage = e.target.value === 'image';
        document.getElementById('dogImageField').style.display = isImage ? '' : 'none';
        document.getElementById('dogScaleField').style.display = isImage ? '' : 'none';
        document.getElementById('dogShiftFields').style.display = isImage ? '' : 'none';
    });
    // Saved by themselves when let go, so the logo can be placed by eye. The rest
    // of the logo's settings wait for their button.
    ['X', 'Y'].forEach(a => {
        const bar = document.getElementById(`dogShift${a}`);
        const both = () => ({ x: +document.getElementById('dogShiftX').value, y: +document.getElementById('dogShiftY').value });
        bar.addEventListener('input', () => showDogShift(both()));
        bar.addEventListener('change', async () => {
            const to = both();
            const r = await api('/api/graphics/config', 'POST', { dog_shift_x: to.x / 100, dog_shift_y: to.y / 100 });
            if (!r || r.error) {
                showDogShift(dogShiftSaved);
                toast((r && r.error) || 'Could not move the logo', 'err');
                return;
            }
            dogShiftSaved = to;
            toast('Logo moved. During an advert it shows when the programme returns', 'ok');
        });
    });
    document.getElementById('dogShow').addEventListener('change', syncDogTiming);
    document.getElementById('dogClear').addEventListener('input', syncDogTiming);
    document.getElementById('dogFaint').addEventListener('input', syncDogTiming);
    document.getElementById('dogScale').addEventListener('input', (e) => {
        document.getElementById('dogScaleVal').textContent = `${Math.round(+e.target.value * 100)}%`;
    });
    document.getElementById('btnBrowseDogImage')?.addEventListener('click', async () => {
        const field = document.getElementById('dogImage');
        const startDir = field.value.includes('/') ? field.value.slice(0, field.value.lastIndexOf('/')) : '';
        const picked = await pickFile(startDir, ['png', 'gif', 'webp', 'jpg', 'jpeg']);
        if (picked) field.value = picked;
    });
    // Upload a logo straight from the machine you are sitting at, rather than
    // having to get the file onto the Pi first and then browse to it. Posted to
    // the Producer's own image endpoint — same sanitising, same image check,
    // same size cap — and the path it returns is what the DOG then points at.
    // Show the logo that is actually SAVED, not the path typed in the box — the
    // question this answers is "what is on air", and a path you have half-typed
    // is not that. Cache-busted, or a replaced logo keeps showing the old one.
    window.refreshDogPreview = () => {
        const wrap = document.getElementById('dogPreviewWrap');
        const img = document.getElementById('dogPreview');
        if (!wrap || !img) return;
        img.onerror = () => {
            wrap.hidden = true;
            const h = document.getElementById('dogPreviewHint');
            if (h) h.textContent = '';
        };
        img.onload = () => {
            wrap.hidden = false;
            const h = document.getElementById('dogPreviewHint');
            if (h) h.textContent = `${img.naturalWidth}×${img.naturalHeight} — currently saved`;
        };
        img.src = `/api/graphics/dog-image?t=${Date.now()}`;
    };
    refreshDogPreview();
    document.getElementById('btnUploadDogImage')?.addEventListener('click', () =>
        document.getElementById('dogImageFile')?.click());
    document.getElementById('dogImageFile')?.addEventListener('change', async (e) => {
        const file = e.target.files && e.target.files[0];
        if (!file) return;
        const body = new FormData();
        body.append('file', file);
        try {
            // Not through api(): that sets a JSON content-type, and multipart
            // needs the browser to set its own boundary.
            const res = await fetch('/api/producer/images/upload', {
                method: 'POST', body,
                headers: editingChannel !== null ? { 'X-Channel': String(editingChannel) } : {},
            });
            const r = await res.json().catch(() => ({}));
            if (!res.ok || r.error) { toast(r.error || `Upload failed (${res.status})`, 'err'); return; }
            document.getElementById('dogImage').value = r.path || '';
            toast(r.reused ? 'That image was already uploaded — using it' : `Uploaded ${r.name}`, 'ok');
        } catch (err) {
            toast(`Upload failed: ${err.message}`, 'err');
        } finally {
            e.target.value = '';   // so the same file can be picked again
        }
    });
    document.getElementById('btnSaveDog').addEventListener('click', async () => {
        const mode = document.getElementById('dogMode').value;
        const r = await api('/api/graphics/config', 'POST', {
            dog_mode: mode,
            // kept in sync for older code paths reading the legacy fields
            dog_enabled: mode === 'image',
            show_channel_logo: mode !== 'off',
            dog_image: document.getElementById('dogImage').value.trim(),
            dog_scale: +document.getElementById('dogScale').value,
            dog_position: document.getElementById('dogPosition').value,
            dog_opacity: (100 - document.getElementById('dogClear').value) / 100,
            dog_show: document.getElementById('dogShow').value,
            dog_first_seconds: Math.max(5, +document.getElementById('dogFirstSeconds').value || 60),
            dog_faint_opacity: (100 - document.getElementById('dogFaint').value) / 100,
            dog_hide_closedown: document.getElementById('dogHideClosedown').checked,
            dog_burn_all: document.getElementById('dogBurnAll').checked,
            dog_fade_enabled: document.getElementById('dogFadeEnabled').checked,
        });
        if (r.error) { toast(r.error, 'err'); return; }
        toast('Logo settings saved. If this channel is on, they show now; during an advert, when the programme returns', 'ok');
    });

    // control desk — every action here cuts live and HOLDS (loops) until
    // another action or "Return to Schedule" is pressed; see refreshStatus()
    // for the ON HOLD banner this drives.
    function cdAfter(r) {
        toast(`On air (holding): ${r.titles.join(', ')}`, 'ok');
        refreshStatus();
    }
    async function cdAction(url, body) {
        const r = await api(url, 'POST', body || {});
        if (r.error) toast(r.error, 'err');
        else cdAfter(r);
    }
    // Quick-button grid: tap fires (or opens the assign modal in Edit mode).
    const cdGrid = document.getElementById('cdButtonGrid');
    if (cdGrid) {
        cdGrid.addEventListener('click', async (e) => {
            const btn = e.target.closest('[data-slot]');
            if (!btn) return;
            const slot = +btn.dataset.slot;
            if (document.getElementById('cdBtnEdit').checked) { openCdButtonModal(slot); return; }
            if (btn.classList.contains('empty')) return;
            btn.disabled = true;
            const r = await api(`/api/control/buttons/${slot}/fire`, 'POST', {});
            btn.disabled = false;
            if (r && r.error) toast(r.error, 'err');
            else { toast('Fired', 'ok'); refreshStatus(); }
        });
        document.getElementById('cdBtnEdit').addEventListener('change', renderControlButtons);
        loadControlButtons();
    }
    document.getElementById('btnCdReturn').addEventListener('click', async () => {
        const r = await api('/api/playback/return-to-schedule', 'POST');
        if (r.error) { toast(r.error, 'err'); return; }
        toast(`Back to schedule: ${r.now_playing.title}`, 'ok');
        refreshStatus();
    });

    // --- Control Desk position bar ("play from here") ---
    function cdFmtHMS(s) {
        s = Math.max(0, Math.floor(s || 0));
        const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
        return (h ? h + ':' + String(m).padStart(2, '0') : String(m)) + ':' + String(sec).padStart(2, '0');
    }
    function cdUpdatePosLabel() {
        const bar = document.getElementById('cdPos');
        document.getElementById('cdPosLabel').textContent = `${cdFmtHMS(+bar.value)} / ${cdFmtHMS(+bar.max)}`;
    }
    async function cdLoadPos() {
        const sel = document.getElementById('cdFile');
        const wrap = document.getElementById('cdPosWrap');
        const bar = document.getElementById('cdPos');
        const path = sel.value;
        if (!path) { wrap.style.display = 'none'; return; }
        const opt = sel.options[sel.selectedIndex];
        let dur = opt ? parseFloat(opt.dataset.dur) : 0;
        if (!dur || !isFinite(dur)) {   // no cached duration on the item — probe it
            const r = await api(`/api/media/duration?path=${encodeURIComponent(path)}`);
            dur = (r && r.duration) || 0;
        }
        if (!dur || dur < 1) { wrap.style.display = 'none'; return; }  // no length -> no scrub
        bar.max = Math.floor(dur);
        bar.value = 0;
        wrap.style.display = '';
        cdUpdatePosLabel();
    }
    document.getElementById('cdPos').addEventListener('input', cdUpdatePosLabel);
    document.getElementById('cdPosReset').addEventListener('click', () => {
        const bar = document.getElementById('cdPos'); bar.value = 0; cdUpdatePosLabel();
    });
    document.getElementById('cdFile').addEventListener('change', cdLoadPos);

    document.getElementById('cdSource').addEventListener('change', async (e) => {
        const fileSel = document.getElementById('cdFile');
        const name = e.target.value;
        fileSel.innerHTML = '<option value="">Loading…</option>';
        cutToSync();
        document.getElementById('cdPosWrap').style.display = 'none';
        if (!name) { fileSel.innerHTML = '<option value="">Choose a source first…</option>'; cutToSync(); return; }
        const r = await api(`/api/media-sources/${name}/items`);
        const items = (r && r.items) || [];
        fileSel.innerHTML = items.length
            ? items.map(it => `<option value="${it.path}" data-dur="${(it.metadata && it.metadata.duration) || ''}">${(it.metadata && it.metadata.title) || it.filename}</option>`).join('')
            : '<option value="">No files in this source</option>';
        cutToSync();
        const src = sources.find(s => s.name === name);
        const kindMap = { program: 'programme', programme: 'programme', film: 'film', advert: 'advert', adverts: 'advert', promo: 'promo', promos: 'promo', ident: 'ident', idents: 'ident', bumper: 'bumper', bumpers: 'bumper' };
        if (src && kindMap[src.type]) document.getElementById('cdKind').value = kindMap[src.type];
        if (items.length) cdLoadPos();   // set the bar up for the auto-selected first file
    });
    document.getElementById('cdFile').addEventListener('change', cutToSync);
    // On Air › Live "Cut to…": one picker for a Library file, a saved card, a
    // saved sequence or a transport action. Each goes through the endpoint its
    // own button already uses (Library queue, a card's 📡 Air, a sequence's
    // Run, a quick button's action), so nothing here is a second code path.
    document.getElementById('btnCdQueue').addEventListener('click', async () => {
        const btn = document.getElementById('btnCdQueue');
        const type = cutToType();
        let r;
        btn.disabled = true;
        try {
            if (type === 'library') {
                const path = document.getElementById('cdFile').value;
                if (!path) return;
                r = await api('/api/control/queue', 'POST', {
                    path, kind: document.getElementById('cdKind').value,
                    start_seconds: +document.getElementById('cdPos').value || 0,
                });
            } else if (type === 'producer') {
                const id = document.getElementById('cutToProducer').value;
                if (!id) return;
                r = await api(`/api/producer/${encodeURIComponent(id)}/air`, 'POST', {});
            } else if (type === 'sequence') {
                const id = document.getElementById('cutToSequence').value;
                if (!id) return;
                r = await api(`/api/control/sequences/${encodeURIComponent(id)}/run`, 'POST');
            } else {
                const action = document.getElementById('cutToAction').value;
                if (!action) return;
                r = await api('/api/control/action', 'POST', { action });
            }
        } finally {
            cutToSync();
        }
        if (!r || r.error) { toast((r && r.error) || 'That did not go to air', 'err'); return; }
        if (Array.isArray(r.titles) && r.titles.length) cdAfter(r);
        else {
            const t = r.now_playing && r.now_playing.title;
            toast(t ? `On air: ${t}` : 'Done', 'ok');
            refreshStatus();
        }
    });
    document.getElementById('cutToTypes').addEventListener('click', (e) => {
        const b = e.target.closest('[data-cut-type]');
        if (b) setCutToType(b.dataset.cutType);
    });
    ['cutToProducer', 'cutToSequence', 'cutToAction'].forEach(id =>
        document.getElementById(id).addEventListener('change', cutToSync));
    setCutToType(cutToType());

    // sequence builder
    document.getElementById('seqStepType').addEventListener('change', seqSyncFieldVisibility);
    seqSyncFieldVisibility();
    document.getElementById('seqSource').addEventListener('change', async (e) => {
        const fileSel = document.getElementById('seqFile');
        const name = e.target.value;
        fileSel.innerHTML = '<option value="">Loading…</option>';
        if (!name) { fileSel.innerHTML = '<option value="">Choose a source first…</option>'; return; }
        const r = await api(`/api/media-sources/${name}/items`);
        const items = (r && r.items) || [];
        // A different one every time this junction runs, drawn when it AIRS
        // rather than fixed now — which is what "random" has to mean for an
        // ident. First in the list because for idents and bumpers it is the
        // usual answer; picking one specific file is the special case.
        const random = `<option value="__random__">🎲 Random from ${name}</option>`;
        fileSel.innerHTML = items.length
            ? random + items.map(it => `<option value="${it.path}">${(it.metadata && it.metadata.title) || it.filename}</option>`).join('')
            : '<option value="">No files in this source</option>';
    });
    // Choosing a different card can change whether "which map" applies.
    document.getElementById('seqCard').addEventListener('change', () => {
        document.getElementById('seqMapWhenField').style.display =
            seqPickedCardIsWeatherMap() ? '' : 'none';
    });
    // "This exact one" vs "Random" decides which picker is any use, so it
    // re-runs the same visibility pass the step type does.
    //
    // Bound with `?.`: this runs inside DOMContentLoaded, so a null here would
    // throw and take every panel set up BELOW it with it — the whole web UI
    // dying while the television carried on perfectly (2026-08-12).
    document.getElementById('seqPick')?.addEventListener('change', seqSyncFieldVisibility);
    // The custom line only has a box to type in when it is the choice.
    document.getElementById('seqVoice')?.addEventListener('change', seqSyncVoiceField);
    document.getElementById('btnSeqAdd').addEventListener('click', seqAddStep);
    document.getElementById('seqList').addEventListener('click', (e) => {
        const up = e.target.dataset.seqUp, down = e.target.dataset.seqDown, del = e.target.dataset.seqDel;
        const edit = e.target.dataset.seqEdit;
        const join = e.target.closest('[data-seq-join]');
        if (join) {
            // AND / OR between two neighbouring steps: "or" plays one of them
            // (a run of "or"s is one choice among them all), drawn per junction.
            const st = sequenceSteps[+join.dataset.seqJoin]?.step;
            if (st) { if (st.or_next) delete st.or_next; else st.or_next = true; }
            renderSeqList();
            return;
        }
        if (edit !== undefined) { seqEditStep(+edit); return; }
        if (up !== undefined) {
            const i = +up;
            [sequenceSteps[i - 1], sequenceSteps[i]] = [sequenceSteps[i], sequenceSteps[i - 1]];
            seqSwapJoins(i - 1, i);
        } else if (down !== undefined) {
            const i = +down;
            [sequenceSteps[i + 1], sequenceSteps[i]] = [sequenceSteps[i], sequenceSteps[i + 1]];
            seqSwapJoins(i, i + 1);
        } else if (del !== undefined) {
            sequenceSteps.splice(+del, 1);
            // The index being edited no longer means what it did.
            if (_seqEditingIndex !== null) seqEndEdit();
        } else return;
        renderSeqList();
    });
    document.getElementById('btnSeqRun').addEventListener('click', async () => {
        if (!sequenceSteps.length) { toast('Add at least one step', 'err'); return; }
        const r = await api('/api/control/sequence', 'POST', { steps: sequenceSteps.map(s => s.step) });
        if (r.error) toast(r.error, 'err'); else cdAfter(r);
    });
    document.getElementById('btnSeqAnother').addEventListener('click', () => seqOpenStep());
    document.getElementById('btnSeqStepCancel').addEventListener('click', () => { seqEndEdit(); renderSeqList(); });
    document.getElementById('btnSeqNew').addEventListener('click', () => openSeqGuide(null));
    seqGuide = Guided.window(document.getElementById('seqGuide'), {
        save: saveSequence, dirty: () => seqGuideState() !== seqGuideWas,
        unfinished: (at) => (at === 1 && !document.getElementById('seqStepForm').hidden ? SEQ_UNFINISHED : ''),
        shown: (at) => { if (at === 1 && !sequenceSteps.length) seqOpenStep(); if (at === 3) seqSay(); },
    });
    document.getElementById('savedSeqList').addEventListener('click', async (e) => {
        const runId = e.target.dataset.savedRun, editId = e.target.dataset.savedEdit, delId = e.target.dataset.savedDel;
        if (runId) {
            const r = await api(`/api/control/sequences/${runId}/run`, 'POST');
            if (r.error) toast(r.error, 'err'); else cdAfter(r);
        } else if (editId) {
            const seq = savedSequences.find(s => s.id === editId);
            if (seq) openSeqGuide(seq);
        } else if (e.target.dataset.savedCopy) {
            const seq = savedSequences.find(s => s.id === e.target.dataset.savedCopy);
            if (seq) openSeqGuide({ ...seq, id: null, name: `${seq.name} (copy)` });
        } else if (e.target.dataset.seqFor) {
            openSeqGuide({ use_at: [e.target.dataset.seqFor], steps: [] });
        } else if (delId) {
            const seq = savedSequences.find(s => s.id === delId);
            if (!confirm(`Delete sequence "${seq ? seq.name : delId}"?${seq && seq.use_at && seq.use_at.length ? '\n\nCurrently assigned to: ' + seq.use_at.join(', ') : ''}`)) return;
            const r = await api(`/api/control/sequences/${delId}`, 'DELETE');
            if (r.error) toast(r.error, 'err'); else { toast('Deleted', 'info'); loadSavedSequences(); }
        }
    });

    // producer: palette buttons add an element (staggered near-centre), then the user drags/resizes it
    document.querySelectorAll('[data-pr-add]').forEach(btn => {
        btn.addEventListener('click', () => addPrElement(btn.dataset.prAdd));
    });

    // Drag (move): mousedown on an element (not its resize handle) starts
    // tracking with the cursor's offset from the element's top-left corner
    // preserved, so the element doesn't jump under the cursor. Resize:
    // mousedown on the corner handle tracks from the element's fixed
    // top-left instead, growing/shrinking w_frac/h_frac. Both listen on the
    // document for mousemove/up so a fast drag past the canvas edge isn't lost.
    document.getElementById('prCanvas').addEventListener('mousedown', (e) => {
        const canvas = document.getElementById('prCanvas');
        const rect = canvas.getBoundingClientRect();
        const handle = e.target.closest('[data-pr-resize]');
        if (handle) {
            const el = prElements.find(x => x.id === +handle.dataset.prResize);
            if (!el) return;
            prDrag = { id: el.id, mode: 'resize', moved: false };
            e.preventDefault(); e.stopPropagation();
            return;
        }
        const chip = e.target.closest('[data-pr-el]');
        if (!chip) return;
        const el = prElements.find(x => x.id === +chip.dataset.prEl);
        if (!el) return;
        const cursorXf = (e.clientX - rect.left) / rect.width;
        const cursorYf = (e.clientY - rect.top) / rect.height;
        prDrag = { id: el.id, mode: 'move', moved: false, offX: cursorXf - el.x_frac, offY: cursorYf - el.y_frac };
        e.preventDefault();
    });
    document.addEventListener('mousemove', (e) => {
        if (!prDrag) return;
        const canvas = document.getElementById('prCanvas');
        const rect = canvas.getBoundingClientRect();
        const el = prElements.find(x => x.id === prDrag.id);
        if (!el) return;
        prDrag.moved = true;
        const xf = (e.clientX - rect.left) / rect.width;
        const yf = (e.clientY - rect.top) / rect.height;
        if (prDrag.mode === 'resize') {
            el.w_frac = Math.max(PR_MIN_FRAC, Math.min(1 - el.x_frac, xf - el.x_frac));
            el.h_frac = Math.max(PR_MIN_FRAC, Math.min(1 - el.y_frac, yf - el.y_frac));
        } else {
            el.x_frac = Math.max(0, Math.min(1 - el.w_frac, xf - prDrag.offX));
            el.y_frac = Math.max(0, Math.min(1 - el.h_frac, yf - prDrag.offY));
        }
        renderPrCanvas();
    });
    document.addEventListener('mouseup', () => {
        if (!prDrag) return;
        selectPrElement(prDrag.id);  // also handles the "no movement = just select" click case
        if (prDrag.moved) schedulePrPreview();
        prDrag = null;
    });

    document.getElementById('prElementList').addEventListener('click', (e) => {
        const row = e.target.closest('[data-pr-row]');
        if (row) selectPrElement(+row.dataset.prRow);
    });

    // editor panel: live-update the selected element as fields change
    ['prEditText', 'prEditFontFamily', 'prEditFontSize', 'prEditColor', 'prEditAlign', 'prEditValign',
     'prEditImagePath', 'prEditFit', 'prEditFadeAmount', 'prEditFillOn', 'prEditFill', 'prEditOpacity',
     'prEditBorderOn', 'prEditBorder', 'prEditBorderWidth', 'prEditRadius',
     'prEditShape', 'prEditClockGap', 'prEditClockGapSize', 'prEditFace', 'prEditClockSeconds'].forEach(id => {
        document.getElementById(id).addEventListener('input', updateSelectedPrElement);
        document.getElementById(id).addEventListener('change', updateSelectedPrElement);
    });
    // source/fade-edge change which fields are relevant (a fixed path
    // picker vs. nothing to configure for an auto-populated source; a fade
    // width slider that only matters once an edge is picked), so re-run the
    // full field show/hide pass rather than just updating values
    document.getElementById('prEditSource').addEventListener('change', () => {
        updateSelectedPrElement();
        selectPrElement(prSelectedId);
    });
    document.getElementById('prEditWeatherDay')?.addEventListener('change', () => {
        updateSelectedPrElement();
        selectPrElement(prSelectedId);
    });
    document.getElementById('prEditFadeEdge').addEventListener('change', () => {
        updateSelectedPrElement();
        selectPrElement(prSelectedId);
    });
    document.getElementById('btnBrowsePrElImage').addEventListener('click', async () => {
        const field = document.getElementById('prEditImagePath');
        const picked = await pickFile('', ['png', 'jpg', 'jpeg', 'gif', 'webp']);
        if (picked) { field.value = picked; updateSelectedPrElement(); }
    });
    document.getElementById('btnUploadPrElImage')?.addEventListener('click', () => {
        document.getElementById('prElImageFile').click();
    });
    document.getElementById('prElImageFile')?.addEventListener('change', async (ev) => {
        const file = ev.target.files && ev.target.files[0];
        ev.target.value = '';                    // so re-picking the same file fires again
        if (!file) return;
        const btn = document.getElementById('btnUploadPrElImage');
        btn.disabled = true; btn.textContent = 'Uploading…';
        // Raw fetch rather than api(): this is multipart, and setting a JSON
        // content-type would stop the browser writing its own boundary.
        const fd = new FormData(); fd.append('file', file);
        let r;
        try {
            r = await (await fetch('/api/producer/images/upload', { method: 'POST', body: fd })).json();
        } catch (e) {
            r = { error: 'Upload failed — is the station still running?' };
        }
        btn.disabled = false; btn.textContent = '⬆ Upload';
        if (r.error) { toast(r.error, 'err'); return; }
        usePrUploadedImage(r.path);
        renderPrUploadedImages(r.images);
        toast(r.reused ? `Already uploaded — using ${r.name}` : `Uploaded ${r.name} (${r.width}×${r.height})`, 'ok');
    });

    // Clicking a previously-uploaded picture reuses it rather than making the
    // operator upload the same file twice for a second card.
    document.getElementById('prUploadedImages')?.addEventListener('click', (ev) => {
        const a = ev.target.closest('[data-pr-image]');
        if (!a) return;
        ev.preventDefault();
        usePrUploadedImage(a.dataset.prImage);
    });
    document.getElementById('btnImportPrFont').addEventListener('click', async () => {
        const picked = await pickFile('/mnt', ['ttf', 'otf']);
        if (!picked) return;
        const r = await api('/api/producer/fonts/import', 'POST', { path: picked });
        if (r.error) { toast(r.error, 'err'); return; }
        prFonts = r.fonts || [];
        const sel = document.getElementById('prEditFontFamily');
        sel.innerHTML = prFonts.map(f => `<option value="${f.path}">${f.name}</option>`).join('');
        sel.value = r.font.path;
        updateSelectedPrElement();
        toast(`Imported "${r.font.name}"`, 'ok');
    });

    // enrichment
    document.getElementById('enrEnabled').addEventListener('change', async (e) => {
        const r = await api('/api/enrichment/config', 'POST', { enabled: e.target.checked });
        if (r.error) { toast(r.error, 'err'); return; }
        toast(e.target.checked ? 'Enrichment enabled — running in the background' : 'Enrichment disabled', 'info');
        loadEnrichmentPanel();
    });
    document.getElementById('btnEnrRunNow').addEventListener('click', async (e) => {
        e.target.disabled = true;
        const r = await api('/api/enrichment/run-now', 'POST');
        e.target.disabled = false;
        if (r.error) { toast(r.error, 'err'); return; }
        toast('Running one pass…', 'ok');
        setTimeout(loadEnrichmentPanel, 1000);
    });
    document.getElementById('btnEnrClassify').addEventListener('click', async (e) => {
        const btn = e.target, st = document.getElementById('enrClassifyStatus');
        btn.disabled = true;
        const r = await api('/api/enrichment/classify', 'POST');
        if (r.error) { btn.disabled = false; st.textContent = r.error; toast(r.error, 'err'); return; }
        toast('Classifying library…', 'ok');
        const poll = async () => {
            const s = await api('/api/enrichment/classify');
            if (s.running) {
                st.textContent = `Classifying… ${s.done}/${s.total} items, ${s.tagged} newly tagged.`;
                setTimeout(poll, 1500);
            } else {
                btn.disabled = false;
                st.textContent = `Done — ${s.tagged} item(s) tagged of ${s.total}. Browse them under Library › Browse by tag.`;
                toast('Classification complete', 'ok');
                loadEnrichmentPanel();
            }
        };
        setTimeout(poll, 1000);
    });
    document.getElementById('btnEnrSave').addEventListener('click', async () => {
        const st = document.getElementById('enrSaveStatus');
        const r = await api('/api/enrichment/config', 'POST', {
            fill_thumbnails: document.getElementById('enrFillThumbnails').checked,
            fill_breaks: document.getElementById('enrFillBreaks').checked,
            fill_tags: document.getElementById('enrFillTags').checked,
            fill_rating: document.getElementById('enrFillRating').checked,
            fill_subtitles: document.getElementById('enrFillSubtitles').checked,
            item_interval_seconds: Math.max(60, +document.getElementById('enrItemIntervalMin').value * 60),
            max_cheap_items_per_tick: Math.max(1, +document.getElementById('enrMaxCheap').value),
            online_lookup_enabled: document.getElementById('enrOnlineLookup').checked,
            omdb_api_key: document.getElementById('enrOmdbKey').value.trim(),
            fetch_subtitles_online: document.getElementById('enrSubsOnline').checked,
            opensubtitles_api_key: document.getElementById('enrOpenSubsKey').value.trim(),
        });
        if (r.error) { st.textContent = r.error; toast(r.error, 'err'); return; }
        st.textContent = 'Saved.';
        toast('Enrichment settings saved', 'ok');
        loadEnrichmentPanel();
    });

    document.getElementById('btnPrRemoveElement').addEventListener('click', () => {
        prElements = prElements.filter(e => e.id !== prSelectedId);
        prSelectedId = null;
        document.getElementById('prElementEditor').style.display = 'none';
        renderPrCanvas();
        renderPrElementList();
        schedulePrPreview();
    });
    document.getElementById('btnPrDuplicate').addEventListener('click', () => {
        const el = prElements.find(e => e.id === prSelectedId);
        if (!el) return;
        const copy = Object.assign({}, el, { id: prNextId++, x_frac: Math.min(1 - el.w_frac, el.x_frac + 0.03), y_frac: Math.min(1 - el.h_frac, el.y_frac + 0.03) });
        prElements.push(copy);
        renderPrCanvas(); renderPrElementList();
        selectPrElement(copy.id);
        schedulePrPreview();
    });
    // z-order = array order (later = drawn on top); "bring forward" moves
    // an element later in the array, "send back" moves it earlier
    document.getElementById('btnPrMoveUp').addEventListener('click', () => {
        const i = prElements.findIndex(e => e.id === prSelectedId);
        if (i < 0 || i === prElements.length - 1) return;
        [prElements[i], prElements[i + 1]] = [prElements[i + 1], prElements[i]];
        renderPrCanvas(); renderPrElementList(); schedulePrPreview();
    });
    document.getElementById('btnPrMoveDown').addEventListener('click', () => {
        const i = prElements.findIndex(e => e.id === prSelectedId);
        if (i <= 0) return;
        [prElements[i], prElements[i - 1]] = [prElements[i - 1], prElements[i]];
        renderPrCanvas(); renderPrElementList(); schedulePrPreview();
    });

    // background controls
    document.getElementById('prBgType').addEventListener('change', (e) => {
        const t = e.target.value;
        prBackground.type = t;
        document.getElementById('prBgFitField').style.display = t === 'image' ? '' : 'none';
        document.getElementById('prBgImageField').style.display = t === 'image' ? '' : 'none';
        document.getElementById('prBgColor1Field').style.display = t === 'color' ? '' : 'none';
        document.getElementById('prBgColor2Field').style.display = t === 'color' ? '' : 'none';
        document.getElementById('prBgDirectionField').style.display = t === 'color' ? '' : 'none';
        document.getElementById('prBgFrameField').style.display = t !== 'transparent' ? '' : 'none';
        document.getElementById('prBgFrameColorField').style.display = (t !== 'transparent' && document.getElementById('prBgFrame').checked) ? '' : 'none';
        updatePrCanvasBg();
        schedulePrPreview();
    });
    document.getElementById('prBgFit').addEventListener('change', (e) => { prBackground.fit = e.target.value; schedulePrPreview(); });
    document.getElementById('prBgColor1').addEventListener('input', (e) => { prBackground.color1 = e.target.value; updatePrCanvasBg(); schedulePrPreview(); });
    document.getElementById('prBgColor2').addEventListener('input', (e) => { prBackground.color2 = e.target.value; updatePrCanvasBg(); schedulePrPreview(); });
    document.getElementById('prBgDirection').addEventListener('change', (e) => { prBackground.direction = e.target.value; schedulePrPreview(); });
    document.getElementById('prBgImagePath').addEventListener('input', (e) => { prBackground.image_path = e.target.value; schedulePrPreview(); });
    document.getElementById('btnBrowsePrBgImage').addEventListener('click', async () => {
        const field = document.getElementById('prBgImagePath');
        const picked = await pickFile('', ['png', 'jpg', 'jpeg', 'gif', 'webp']);
        if (picked) { field.value = picked; prBackground.image_path = picked; schedulePrPreview(); }
    });
    document.getElementById('prBgFrame').addEventListener('change', (e) => {
        prBackground.frame = e.target.checked;
        document.getElementById('prBgFrameColorField').style.display = e.target.checked ? '' : 'none';
        schedulePrPreview();
    });
    document.getElementById('prBgFrameColor').addEventListener('input', (e) => { prBackground.frame_color = e.target.value; schedulePrPreview(); });

    document.getElementById('btnPrSave').addEventListener('click', async () => {
        const st = document.getElementById('producerStatus');
        const elements = prCollectElements();
        if (!elements.length) { toast('Add at least one element', 'err'); return; }
        const name = document.getElementById('prName').value.trim();
        if (!name) { toast('Name it first', 'err'); return; }
        const body = {
            name, elements, background: prBackground, kinds: prCollectKinds(),
            options: prCollectOptions(),
            hold_seconds: +document.getElementById('prHoldSeconds').value,
        };
        st.textContent = editingTplId ? '⏳ Re-rendering…' : '⏳ Generating…';
        const r = editingTplId
            ? await api(`/api/producer/${editingTplId}`, 'PUT', body)
            : await api('/api/producer', 'POST', body);
        if (r.error) { st.textContent = '❌ ' + r.error; toast(r.error, 'err'); return; }
        st.textContent = editingTplId ? '✓ Updated' : '✓ Saved';
        toast(`"${r.template.name}" ${editingTplId ? 'updated' : 'saved'}`, 'ok');
        resetProducerForm();
        loadProducerTemplates();
        document.getElementById('producerDesigns').classList.remove('collapsed');
    });
    document.getElementById('btnPrNew').addEventListener('click', () => { resetProducerForm(); document.getElementById('producerStudio').classList.remove('collapsed'); });
    document.getElementById('producerBody').addEventListener('click', async (e) => {
        const prev = e.target.dataset.ptPreview, air = e.target.dataset.ptAir, edit = e.target.dataset.ptEdit, del = e.target.dataset.ptDel;
        if (edit !== undefined) {
            const t = producerTemplates.find(x => x.id === edit);
            if (t) loadTemplateForEdit(t);
        } else if (prev !== undefined) {
            const card = document.getElementById('producerPreviewCard');
            const video = document.getElementById('producerPreview');
            video.src = `/api/producer/${prev}/file`;
            card.style.display = '';
            video.play().catch(() => {});
            card.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
        } else if (air !== undefined) {
            const r = await api(`/api/producer/${air}/air`, 'POST', {});
            if (r.error) toast(r.error, 'err'); else cdAfter(r);
        } else if (del !== undefined) {
            const t = producerTemplates.find(x => x.id === del);
            if (!confirm(`Delete Producer template "${t ? t.name : del}"?`)) return;
            const r = await api(`/api/producer/${del}`, 'DELETE');
            if (r.error) toast(r.error, 'err'); else { toast('Deleted', 'info'); if (editingTplId === del) resetProducerForm(); loadProducerTemplates(); }
        }
    });

    // init — the day-tabs markup and `currentDay`/`rundownDay` both hardcode
    // "monday" as a static default, so without this the schedule/rundown views
    // open on Monday (and the on-air row highlight never lights up on any
    // other day) regardless of what day it actually is.
    currentDay = todayName();
    rundownDay = todayName();
    document.querySelectorAll('.day-tab[data-day]').forEach(t => t.classList.toggle('active', t.dataset.day === currentDay));
    loadSchedule();
    loadSources();
    loadNasServers();
    loadStorage();
    loadDiskOverview();
    loadCacheJanitor();
    loadSubtitles();
    loadTranscode();
    loadTtsPrime();
    loadWeatherFragments();
    loadLeaders();
    loadAudioHealth();
    loadConsoleOffair();
    loadRecurringSlots();
    loadSeriesLibrary();
    loadSavedSequences();
    refreshStatus();
    tickClock();
    setInterval(tickClock, 1000);
    setInterval(tickCountdowns, 1000);      // smooth per-programme "Up Next" countdowns between the 5s status polls
    setInterval(refreshStatus, 5000);
    // The episode review queue changes only when a scan finishes or the
    // operator acts, so a slow poll is plenty — and it keeps a background
    // detection visible without anyone watching for it.
    refreshEpisodeBadge();
    setInterval(refreshEpisodeBadge, 30000);
    setInterval(applyNowHighlight, 20000);  // keeps the "on air now" row correct as the minute rolls over, without a full re-render
    setInterval(() => {
        // Same "on air now" upkeep for the Rundown tab, plus a refresh of the
        // voice-over preview list so lines appear as soon as they're generated
        // (often ahead of air — see _log_vo/_prime_*_async). Harmless to run
        // even when the tab isn't open.
        applyRundownNowHighlight();
        loadRundownVoPreview();
    }, 20000);
    // The live reading, more often than the projection is redrawn: a break's
    // adverts are 30s each, and the highlight should move with them.
    setInterval(refreshRundownLive, 5000);
    // Browsers throttle/suspend setInterval in a hidden tab, so the countdowns
    // freeze while you're on another tab/app and only a reload restarted them.
    // Re-sync the instant the tab is shown again (fresh status + a tick), and
    // tick once more on window focus for good measure.
    document.addEventListener('visibilitychange', () => {
        if (!document.hidden) { refreshStatus(); tickCountdowns(); }
    });
    window.addEventListener('focus', tickCountdowns);
});

function renderCdSources() {
    const opts = '<option value="">Choose a source…</option>' +
        sources.map(s => `<option value="${s.name}">${s.name} (${s.type})</option>`).join('');
    const sel = document.getElementById('cdSource');
    if (sel) sel.innerHTML = opts;
    const seqSel = document.getElementById('seqSource');
    if (seqSel) seqSel.innerHTML = opts;
}

/* ---------- Control Desk: quick-button grid ---------- */
let cdButtons = [];   // GRID_SLOTS-long array from the API; empty slots are null
let cdBtnOpts = { actions: [], producers: [], sequences: [], sources: [] };
const _CD_KIND_ICON = { producer: '🎬', sequence: '📽️', library: '🎞️', action: '🎛️' };
const _CD_KIND_LABEL = { producer: 'Card', sequence: 'Sequence', library: 'Library', action: 'Action' };

async function loadControlButtons() {
    const r = await api('/api/control/buttons');
    if (!r || r.error) return;
    cdButtons = r.buttons || [];
    cdBtnOpts = { actions: r.actions || [], producers: r.producers || [], sequences: r.sequences || [], sources: r.sources || [] };
    renderControlButtons();
    renderCutToOptions();
}

/* ---------- On Air › Live: "Cut to…" picker ---------- */
// Its card, sequence and action lists come from /api/control/buttons, which is
// pinned to the channel ON AIR, so it never offers another channel's card.
const CUT_TO_TYPES = ['library', 'producer', 'sequence', 'action'];
const CUT_TO_SKIP_ACTIONS = new Set(['channel_up', 'channel_down']);  // the channel strip does those
function cutToType() {
    let t = null;
    try { t = localStorage.getItem('tvstation.cutToType'); } catch (e) { /* private mode */ }
    return CUT_TO_TYPES.includes(t) ? t : 'library';
}
function setCutToType(type) {
    if (!CUT_TO_TYPES.includes(type)) type = 'library';
    try { localStorage.setItem('tvstation.cutToType', type); } catch (e) { /* private mode */ }
    document.querySelectorAll('#cutToTypes [data-cut-type]').forEach(b => {
        const on = b.dataset.cutType === type;
        b.classList.toggle('btn-primary', on);
        b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
    document.querySelectorAll('#cutToCard [data-cut-pane]').forEach(p => { p.hidden = p.dataset.cutPane !== type; });
    cutToSync();
}
function renderCutToOptions() {
    const fill = (id, items, none) => {
        const sel = document.getElementById(id);
        if (!sel) return;
        const keep = sel.value;
        sel.innerHTML = items.length
            ? items.map(o => `<option value="${esc(o.value)}">${esc(o.label)}</option>`).join('')
            : `<option value="">${none}</option>`;
        if (keep && items.some(o => o.value === keep)) sel.value = keep;
    };
    fill('cutToProducer', cdBtnOpts.producers.map(p => ({ value: p.id, label: p.name })), 'No cards saved for this channel yet');
    fill('cutToSequence', cdBtnOpts.sequences.map(s => ({ value: s.id, label: s.name })), 'No sequences saved for this channel yet');
    fill('cutToAction', cdBtnOpts.actions.filter(a => !CUT_TO_SKIP_ACTIONS.has(a.value))
        .map(a => ({ value: a.value, label: `${a.icon || ''} ${a.label}`.trim() })), 'No actions available');
    cutToSync();
}
// Button wording and enabled state follow the chosen type and selection.
function cutToSync() {
    const btn = document.getElementById('btnCdQueue');
    if (!btn) return;
    const type = cutToType();
    const val = (id) => (document.getElementById(id) || {}).value || '';
    let label = 'Cut to selected file', ready = !!val('cdFile');
    if (type === 'producer') { label = '📡 Put card to air'; ready = !!val('cutToProducer'); }
    else if (type === 'sequence') { label = '▶ Run sequence'; ready = !!val('cutToSequence'); }
    else if (type === 'action') {
        const sel = document.getElementById('cutToAction');
        const opt = sel && sel.options[sel.selectedIndex];
        label = opt && opt.value ? `Cut to: ${opt.textContent}` : 'Cut to action';
        ready = !!val('cutToAction');
    }
    btn.textContent = label;
    btn.disabled = !ready;
}

// Resolve a stored binding to what the tile shows: {icon, label, kind}.
function cdButtonDisplay(b) {
    if (!b) return null;
    let icon = _CD_KIND_ICON[b.kind] || '▶', label = b.label || '';
    if (b.kind === 'action') {
        const a = cdBtnOpts.actions.find(x => x.value === b.ref);
        if (a && a.icon) icon = a.icon;
        if (!label) label = a ? a.label : b.ref;
    } else if (b.kind === 'producer') {
        const p = cdBtnOpts.producers.find(x => x.id === b.ref);
        if (!label) label = p ? p.name : '⚠ missing card';
    } else if (b.kind === 'sequence') {
        const s = cdBtnOpts.sequences.find(x => x.id === b.ref);
        if (!label) label = s ? s.name : '⚠ missing sequence';
    } else if (b.kind === 'library') {
        if (!label) label = (b.ref || '').split('/').pop();
    }
    return { icon, label, kind: _CD_KIND_LABEL[b.kind] || b.kind };
}

function renderControlButtons() {
    const grid = document.getElementById('cdButtonGrid');
    if (!grid) return;
    const editing = document.getElementById('cdBtnEdit')?.checked;
    grid.classList.toggle('editing', !!editing);
    grid.innerHTML = cdButtons.map((b, i) => {
        const d = cdButtonDisplay(b);
        if (!d) return `<button type="button" class="cd-btn empty" data-slot="${i}">${editing ? '+ Assign' : ''}</button>`;
        return `<button type="button" class="cd-btn" data-slot="${i}" title="${d.label}">
            <span class="cd-btn-icon">${d.icon}</span>
            <span class="cd-btn-label">${d.label}</span>
            <span class="cd-btn-kind">${d.kind}</span>
        </button>`;
    }).join('');
}

function openCdButtonModal(slot) {
    openModal('tpl-cd-button-modal', (node) => {
        const existing = cdButtons[slot] || {};
        const q = (sel) => node.querySelector(sel);
        q('[data-role=ref-action-sel]').innerHTML = cdBtnOpts.actions.map(a => `<option value="${a.value}">${a.icon} ${a.label}</option>`).join('');
        q('[data-role=ref-producer-sel]').innerHTML = cdBtnOpts.producers.map(p => `<option value="${p.id}">${p.name}</option>`).join('') || '<option value="">None saved yet</option>';
        q('[data-role=ref-sequence-sel]').innerHTML = cdBtnOpts.sequences.map(s => `<option value="${s.id}">${s.name}</option>`).join('') || '<option value="">None saved yet</option>';
        q('[data-role=ref-lib-source]').innerHTML = '<option value="">Choose a source…</option>' + cdBtnOpts.sources.map(s => `<option value="${s.name}">${s.name} (${s.type})</option>`).join('');
        const kindSel = q('[data-role=kind]');
        const showKind = (k) => ['action', 'producer', 'sequence', 'library'].forEach(x =>
            q(`[data-role=ref-${x}]`).style.display = x === k ? '' : 'none');
        kindSel.addEventListener('change', () => showKind(kindSel.value));

        const libFile = q('[data-role=ref-lib-file]');
        let libKind = existing.libkind || 'programme';
        q('[data-role=ref-lib-source]').addEventListener('change', async (e) => {
            const name = e.target.value;
            libFile.innerHTML = '<option value="">Loading…</option>';
            if (!name) { libFile.innerHTML = '<option value="">Choose a source first…</option>'; return; }
            const r = await api(`/api/media-sources/${name}/items`);
            const items = (r && r.items) || [];
            libFile.innerHTML = items.length
                ? items.map(it => `<option value="${it.path}">${(it.metadata && it.metadata.title) || it.filename}</option>`).join('')
                : '<option value="">No files in this source</option>';
            const src = cdBtnOpts.sources.find(s => s.name === name);
            const kindMap = { program: 'programme', programme: 'programme', film: 'film', films: 'film', advert: 'advert', adverts: 'advert', promo: 'promo', promos: 'promo', ident: 'ident', idents: 'ident', bumper: 'bumper', bumpers: 'bumper' };
            libKind = (src && kindMap[src.type]) || 'programme';
        });

        // prefill
        kindSel.value = existing.kind || 'action';
        showKind(kindSel.value);
        q('[data-role=label]').value = existing.label || '';
        if (existing.kind === 'action') q('[data-role=ref-action-sel]').value = existing.ref;
        if (existing.kind === 'producer') q('[data-role=ref-producer-sel]').value = existing.ref;
        if (existing.kind === 'sequence') q('[data-role=ref-sequence-sel]').value = existing.ref;
        // (library re-shows its file as the raw path label; pick a source again to change it)

        q('[data-role=clear]').addEventListener('click', async () => {
            if (!confirm('Clear this button?')) return;
            await api(`/api/control/buttons/${slot}`, 'DELETE');
            node.remove();
            toast('Slot cleared', 'info');
            loadControlButtons();
        });
        q('[data-role=form]').addEventListener('submit', async (e) => {
            e.preventDefault();
            const kind = kindSel.value;
            let ref = '', body = {};
            if (kind === 'action') ref = q('[data-role=ref-action-sel]').value;
            else if (kind === 'producer') ref = q('[data-role=ref-producer-sel]').value;
            else if (kind === 'sequence') ref = q('[data-role=ref-sequence-sel]').value;
            else if (kind === 'library') { ref = libFile.value || (existing.kind === 'library' ? existing.ref : ''); body.libkind = libKind; }
            if (!ref) { toast('Pick something to assign first', 'err'); return; }
            body = { kind, ref, label: q('[data-role=label]').value.trim(), ...body };
            const r = await api(`/api/control/buttons/${slot}`, 'PUT', body);
            if (r.error) { toast(r.error, 'err'); return; }
            node.remove();
            toast('Button assigned', 'ok');
            loadControlButtons();
        });
    });
}

/* ---------- Control Desk: sequence builder ---------- */
let sequenceSteps = [];  // [{step: {...sent to API}, label: "..."}]
let editingSeqId = null;      // non-null while editing an existing saved sequence
let producerTemplates = [];   // cache of /api/producer, used to name producer steps

const SEQ_TYPE_LABELS = {
    fade: 'Fade to black', clock: 'Clock', teletext: 'Teletext',
    testcard: 'Test card', startup_caption: 'Start-up caption', closedown: 'Closedown',
    caption: 'Caption', advert_break: 'Ad break (auto)', programme: 'Programme', film: 'Film', advert: 'Advert',
    ident: 'Ident', bumper: 'Bumper', producer: 'Producer template',
    saved: 'Saved sequence', ident_vo: 'Ident + voiceover',
    promo: 'Promo', card: 'Card', standby: 'Standby (low-power)',
    break_end_card: 'Break: End of Part N', break_resume_card: 'Break: Part N+1',
    now_next: 'Now & Next', coming_up: 'Coming up later', on_tomorrow: 'On tomorrow',
    holder: 'Holder card',
};

// The three "pieces of station furniture" steps. Each says WHAT pool it comes
// from (the type), HOW it is chosen (`pick`) and what is spoken over it
// (`voice`) — see saved_sequences.normalise_step, which owns the shape.
const SEQ_POOL_TYPES = ['ident', 'promo', 'card'];

// Step types that can carry a "Show for total" hold (blank = natural length,
// 0 = to the junction). Teletext also has its own seconds-per-page.
const SEQ_HOLD_TYPES = ['teletext', 'testcard', 'startup_caption', 'caption', 'card', 'promo', 'ident', 'bumper',
    'programme', 'film', 'advert', 'standby', 'break_end_card', 'break_resume_card', 'holder'];

// --- Sequence scheduling (Use at + Active window) ---
const SEQ_DAYS = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'];
function initSeqSchedule() {
    fillSeqMusicSources();
    const box = document.getElementById('seqDays');
    if (box && !box.children.length) {
        box.innerHTML = SEQ_DAYS.map(d =>
            `<label class="check" style="display:inline-block;margin-right:12px"><input type="checkbox" class="seq-day" value="${d}"> ${d.slice(0, 3)}</label>`).join('');
    }
}
function getSeqSchedule() {
    const use_at = [...document.querySelectorAll('.seq-useat:checked')].map(c => c.value);
    const days = [...document.querySelectorAll('.seq-day:checked')].map(c => c.value);
    const from = document.getElementById('seqActiveFrom').value;
    const to = document.getElementById('seqActiveTo').value;
    const active = {};
    if (days.length) active.days = days;
    if (from && to) { active.from = from; active.to = to; }
    const tagsEl = document.getElementById('seqBeforeTags');
    const tags = tagsEl ? tagsEl.value.split(',').map(t => t.trim().toLowerCase()).filter(Boolean) : [];
    if (tags.length) active.tags = tags;
    const src = document.getElementById('seqMusicSource');
    const vol = document.getElementById('seqMusicVol');
    const trk = document.getElementById('seqMusicTrack');
    const own = src && src.value === SEQ_OWN_MUSIC;
    const music = (src && src.value)
        ? { source: own ? '' : src.value, path: own ? src.selectedOptions[0].dataset.path : (trk && trk.value) || '',
            volume_db: vol ? +vol.value : -12, enabled: true }
        : {};
    const announce = use_at.includes('standby') ? { lines: document.getElementById('seqAnnounce').value, every: +document.getElementById('seqAnnounceEvery').value || 3 } : null;
    return { use_at, active, music, announce };
}
// An announcer now and then is only for a standby, which goes round.
function seqShowStandby() {
    document.getElementById('seqStandby').hidden = !document.querySelector('.seq-useat[value="standby"]').checked;
}
document.addEventListener('change', e => { if (e.target.matches?.('.seq-useat')) seqShowStandby(); });
document.addEventListener('click', async e => {
    if (e.target.id === 'btnSeqAnnounceUsual') {
        document.getElementById('seqAnnounce').value = ((await api('/api/standby')).lines || []).join('\n');
    } else if (e.target.id === 'btnStandbyStarter') {
        e.target.disabled = true;
        const r = await api('/api/standby/starter', 'POST', {});
        if (r.error) { e.target.disabled = false; toast(r.error, 'err'); return; }
        toast('Made: a card in the Producer, and a sequence that shows it. Change either as you like.', 'ok');
        await loadSavedSequences();
        openSeqGuide(r.sequence);
    }
});
// A ready-made station's own music: a file it came with, in no library folder.
const SEQ_OWN_MUSIC = '*own';
function setSeqSchedule(seq) {
    initSeqSchedule();
    const _v = document.getElementById('seqMusicVol');
    if (_v && !_v._wired) {
        _v._wired = true;
        _v.addEventListener('input', () => {
            const o = document.getElementById('seqMusicVolOut');
            if (o) o.textContent = `${_v.value} dB`;
        });
    }
    const ua = (seq && seq.use_at) || [];
    document.querySelectorAll('.seq-useat').forEach(c => { c.checked = ua.includes(c.value); });
    const said = (seq && seq.announce) || {};
    document.getElementById('seqAnnounce').value = (said.lines || []).join('\n');
    document.getElementById('seqAnnounceEvery').value = said.every || 3;
    seqShowStandby();
    const act = (seq && seq.active) || {};
    const days = act.days || [];
    document.querySelectorAll('.seq-day').forEach(c => { c.checked = days.includes(c.value); });
    document.getElementById('seqActiveFrom').value = act.from || '';
    document.getElementById('seqActiveTo').value = act.to || '';
    const tagsEl = document.getElementById('seqBeforeTags');
    if (tagsEl) tagsEl.value = (act.tags || []).join(', ');
    const m = (seq && seq.music) || {};
    const src = document.getElementById('seqMusicSource');
    const vol = document.getElementById('seqMusicVol');
    if (src) {
        src.querySelector(`option[value="${SEQ_OWN_MUSIC}"]`)?.remove();
        if (m.path && !m.source) {
            const o = new Option('The music it came with', SEQ_OWN_MUSIC);
            o.dataset.path = m.path;
            src.add(o, 1);
        }
        src.value = m.source || (m.path ? SEQ_OWN_MUSIC : '');
    }
    fillSeqMusicTracks(m.source || '', m.path || '');
    if (vol) {
        vol.value = m.volume_db != null ? m.volume_db : -12;
        const out = document.getElementById('seqMusicVolOut');
        if (out) out.textContent = `${vol.value} dB`;
    }
}

// Populate the music-source list once, from the same media sources everything
// else picks from.
// The tracks in the chosen source. "" means "any", which is what the bed did
// before a track could be named — a fresh random pick each time it airs.
let _seqTracksAsked = 0;
async function fillSeqMusicTracks(source, selected) {
    const sel = document.getElementById('seqMusicTrack');
    if (!sel) return;
    const mine = ++_seqTracksAsked;
    sel.innerHTML = '<option value="">Any (picked at random)</option>';
    sel.disabled = !source || source === SEQ_OWN_MUSIC;
    if (sel.disabled) { sel.innerHTML = '<option value="">–</option>'; return; }
    const r = await api(`/api/media-sources/${encodeURIComponent(source)}`);
    // Opening a sequence asks twice at once, and each track was listed twice (2 January 2027).
    if (mine !== _seqTracksAsked) return;
    for (const m of ((r && r.media) || [])) {
        if (!m.path) continue;
        const name = m.filename || m.path.split('/').pop();
        const o = document.createElement('option');
        o.value = m.path; o.textContent = name;
        if (m.path === selected) o.selected = true;
        sel.appendChild(o);
    }
    if (selected && sel.value !== selected) sel.add(new Option(`${selected.split('/').pop()} (not found in this folder)`, selected, true, true));
}

let _seqMusicFilled = false;
async function fillSeqMusicSources() {
    if (_seqMusicFilled) return;
    const sel = document.getElementById('seqMusicSource');
    if (!sel) return;
    const cfg = await api('/api/media-sources/config');
    const names = ((cfg && cfg.sources) || []).map(s => s.name).filter(Boolean);
    if (!names.length) {
        sel.innerHTML = '<option value="">No media sources — add one first</option>';
        return;   // not filled: try again next time the builder opens
    }
    sel.innerHTML = '<option value="">None</option>'
        + names.map(n => `<option value="${n}">${n}</option>`).join('');
    _seqMusicFilled = true;
    if (!sel._wired) {
        sel._wired = true;
        sel.addEventListener('change', () => fillSeqMusicTracks(sel.value, ''));
    }
}
// The custom-line box belongs to the "A line I'll write" choice only — the
// other two are the station's own line and silence, neither of which has
// anything to type.
function seqSyncVoiceField() {
    const v = (document.getElementById('seqVoice') || {}).value;
    const box = document.getElementById('seqVoiceover');
    if (box) box.style.display = v === 'custom' ? '' : 'none';
}

function seqSyncFieldVisibility() {
    const type = document.getElementById('seqStepType').value;
    const isPool = SEQ_POOL_TYPES.includes(type);
    // A step that has no `pick` of its own is treated as naming one thing,
    // which is what every non-pool step does.
    const pick = isPool ? (document.getElementById('seqPick')?.value || 'one') : 'one';
    const show = (id, on) => { document.getElementById(id).style.display = on ? '' : 'none'; };
    show('seqSecondsField', ['fade', 'clock', 'closedown', 'teletext'].includes(type));
    show('seqHoldField', SEQ_HOLD_TYPES.includes(type));
    show('seqClockSecondsField', type === 'clock');
    show('seqStandbyField', type === 'standby');
    show('seqCaptionField', type === 'caption');
    // WHAT to play and HOW to choose it are separate rows now. An ident draws
    // from a media source either way — naming one file or drawing from the
    // source when it airs — so the source picker stays up for both, and only
    // the FILE picker is particular to "this exact one".
    const isLibrary = ['programme', 'film', 'advert', 'bumper'].includes(type);
    show('seqPickField', isPool);
    show('seqSourceField', isLibrary || type === 'ident');
    show('seqWindowField', isLibrary);
    show('seqFileField', isLibrary || (type === 'ident' && pick === 'one'));
    show('seqAssetField', type === 'producer');
    show('seqCardField', ['promo', 'card'].includes(type) && pick === 'one');
    const cardLabel = document.getElementById('seqCardLabel');
    if (cardLabel) cardLabel.textContent = type === 'promo' ? 'Which promo' : 'Which card';
    // Only meaningful for a weather MAP card, so it appears only when one is
    // picked — the card dropdown's change handler re-runs this.
    show('seqMapWhenField', ['promo', 'card'].includes(type) && pick === 'one'
        && seqPickedCardIsWeatherMap());
    show('seqSavedField', type === 'saved');
    show('seqPageField', type === 'teletext');
    show('seqCountField', ['coming_up', 'on_tomorrow'].includes(type));
    // A voiceover can be spoken over ANY on-screen step — not just the cards.
    // Excludes only a nested saved sequence (its own steps carry their VO) and
    // the dynamic ad-break run. A standby step is a dead channel — no
    // voiceover over it.
    show('seqVoiceoverField', !['saved', 'advert_break', 'standby'].includes(type));
    seqSyncVoiceField();
    document.getElementById('seqSecondsLabel').textContent =
        type === 'closedown' ? 'Hold (minutes)' : (type === 'teletext' ? 'Seconds per page' : 'Duration (seconds)');
    // Teletext seconds-per-page shouldn't inherit the 0.5s fade default.
    if (type === 'teletext' && document.getElementById('seqSeconds').value === '0.5') {
        document.getElementById('seqSeconds').value = '15';
    }
    // Hand back the loader's promise. Each of these rebuilds its <select>'s
    // innerHTML when its fetch lands, which re-creates the option elements and
    // throws away any value selected before then — so a caller about to select
    // INTO one of these lists (seqEditStep) has to be able to wait for it.
    if (type === 'producer') return loadSeqAssetOptions();
    if (['promo', 'card'].includes(type) && pick === 'one') return loadSeqCardOptions(type);
    if (type === 'ident') return seqDefaultIdentSource();
    if (type === 'saved') return loadSeqSavedOptions();
    return Promise.resolve();
}

// The templates a promo or card step may NAME. Everything is nameable, this
// step's own pool first — a weather card is furniture and is never drawn at
// random, but placing one by hand is exactly how a forecast run is built, so
// hiding it here would take that away.
//
// The pool comes from the server (see api_list_producer) rather than being
// re-derived from `kinds` here: furniture is more than a tag, and a second
// copy of that rule in the browser is how this picker and the engine's random
// draw would come to disagree.
async function loadSeqCardOptions(type) {
    const sel = document.getElementById('seqCard');
    sel.innerHTML = '<option value="">Loading…</option>';
    const r = await api('/api/producer');
    const items = (r && r.templates) || [];
    producerTemplates = items;   // keep the label lookup fresh
    if (!items.length) {
        sel.innerHTML = '<option value="">No templates yet — design one in Producer</option>';
        return;
    }
    const mine = type === 'promo' ? 'promo' : 'card';
    const opts = t => `<option value="${t.id}">${t.name}</option>`;
    const group = (label, list) =>
        list.length ? `<optgroup label="${label}">${list.map(opts).join('')}</optgroup>` : '';
    sel.innerHTML =
        group(mine === 'promo' ? 'Promos' : 'Cards', items.filter(t => t.pool === mine))
        + group(mine === 'promo' ? 'Cards' : 'Promos', items.filter(t => t.pool !== mine && t.pool !== 'furniture'))
        + group('Furniture (never picked at random)', items.filter(t => t.pool === 'furniture'));
}

// An ident step starts on the source called "idents" — the one every other
// ident draw on the station uses — rather than on the blank "Choose a
// source…" every library step starts on. The list itself is filled once by
// renderCdSources; this only chooses within it.
//
// The `change` dispatch is what loads the file list, and it is safe ONLY
// because of the `sel.value` guard: seqEditStep sets the source before it runs
// the visibility pass, so editing an existing step never reaches this and
// never starts the racing async load that used to lose the selection.
function seqDefaultIdentSource() {
    const sel = document.getElementById('seqSource');
    if (!sel || sel.value) return Promise.resolve();
    if (!Array.from(sel.options).some(o => o.value === 'idents')) return Promise.resolve();
    sel.value = 'idents';
    sel.dispatchEvent(new Event('change'));
    return Promise.resolve();
}

// Is the card currently chosen in the step editor a weather MAP? Decides
// whether the "which map" dropdown is any use — asking for "tomorrow
// afternoon" on a break card would mean nothing.
function seqPickedCardIsWeatherMap() {
    const v = (document.getElementById('seqCard') || {}).value || '';
    if (!v) return false;
    const t = (producerTemplates || []).find(x => x.id === v);
    return !!t && (t.kinds || []).includes('weather_map');
}

async function loadSeqAssetOptions() {
    const sel = document.getElementById('seqAsset');
    sel.innerHTML = '<option value="">Loading…</option>';
    const r = await api('/api/producer');
    const items = (r && r.templates) || [];
    producerTemplates = items;  // keep the step-label lookup fresh
    sel.innerHTML = items.length
        ? items.map(a => `<option value="${a.id}">${a.name}</option>`).join('')
        : '<option value="">None saved yet</option>';
}

async function loadSeqSavedOptions() {
    const sel = document.getElementById('seqSaved');
    sel.innerHTML = '<option value="">Loading…</option>';
    const r = await api('/api/control/sequences');
    const items = (r && r.sequences) || [];
    sel.innerHTML = items.length
        ? items.map(s => `<option value="${s.id}">${s.name}</option>`).join('')
        : '<option value="">None saved yet</option>';
}

// Rebuild a step's list label from the step dict alone — so the same label
// shows whether a step was just added in the builder or loaded back in for
// editing. Producer/saved steps only store an id, hence the name lookups.
function seqStepLabel(step) {
    const type = step.type;
    let label = SEQ_TYPE_LABELS[type] || type;
    if (type === 'closedown') {
        label += ` (${step.minutes}m)`;
    } else if (['fade', 'clock'].includes(type)) {
        label += ` (${step.seconds}s${type === 'clock' && step.show_seconds ? ', ticking' : ''})`;
    } else if (type === 'caption') {
        const text = step.text || '';
        label += `: "${text.slice(0, 30)}${text.length > 30 ? '…' : ''}"`;
    } else if (['programme', 'film', 'advert', 'bumper'].includes(type)) {
        label += `: ${step.title || ''}${step.window ? ' (in a window)' : ''}`;
    } else if (type === 'producer') {
        const t = producerTemplates.find(p => p.id === step.asset_id);
        label += `: ${t ? t.name : (step.asset_id || '')}`;
    } else if (SEQ_POOL_TYPES.includes(type)) {
        // WHAT and HOW read as one phrase here even though they are two
        // fields — "Ident: random from idents" says more than either alone.
        if (step.pick === 'random') {
            label += type === 'ident'
                ? `: 🎲 random from ${step.source || 'idents'}`
                : `: 🎲 random ${type}`;
        } else if (type === 'ident') {
            const nm = (step.path || '').split('/').pop().replace(/\.[^.]+$/, '');
            label += `: ${nm || step.title || '(no file chosen)'}`;
        } else {
            const t = producerTemplates.find(p => p.id === step.asset_id);
            label += `: ${t ? t.name : (step.asset_id || '(none chosen)')}`;
        }
    } else if (type === 'saved') {
        const s = savedSequences.find(x => x.id === step.sequence_id);
        label += `: ${s ? s.name : (step.sequence_id || '')}`;
    } else if (type === 'teletext') {
        label += step.page ? `: page ${step.page}` : ': this channel’s own pages, in turn';
        if (step.seconds) label += ` (${step.seconds}s/page)`;
    } else if (['coming_up', 'on_tomorrow'].includes(type)) {
        label += ` (${step.count || 3} slides)`;
    } else if (type === 'standby') {
        label += `: ${step.mode === 'static' ? 'static' : 'black'}`;
    }
    // "Show for total" suffix (standby shows its mode above, then this).
    if (SEQ_HOLD_TYPES.includes(type) && step.hold != null) {
        label += step.hold === 0 ? ' · to junction' : ` · ${seqFmtHold(step.hold)}`;
    }
    if (step.possibility) label += ` · possibility`;
    // The voice, said the same way for every step type. `mute`/bare-voiceover
    // are the pre-split spelling and still arrive from an un-migrated sequence
    // that has not been re-saved yet.
    const voice = step.voice || (step.mute ? 'off'
        : step.voiceover ? 'custom'
            : ['card', 'ident_vo'].includes(type) ? 'default' : 'off');
    if (voice === 'off') label += ` 🔇`;
    else if (voice === 'custom') label += ` 🔊`;
    else label += ` 🔊 (station line)`;
    return label;
}

// Pretty-print a hold given in seconds as the largest whole-ish unit.
function seqFmtHold(secs) {
    if (secs % 3600 === 0) return `${secs / 3600}h`;
    if (secs % 60 === 0) return `${secs / 60}m`;
    return `${secs}s`;
}

// Read the "Show for total" field as seconds (value × unit). Blank => null
// (natural length); 0 stays 0 (hold to the junction).
function seqReadHold() {
    const v = document.getElementById('seqHold').value.trim();
    if (v === '') return null;
    const unit = +document.getElementById('seqHoldUnit').value || 1;
    return Math.max(0, +v) * unit;
}

function seqAddStep() {
    const type = document.getElementById('seqStepType').value;
    const step = { type };

    if (['fade', 'clock', 'closedown'].includes(type)) {
        const val = +document.getElementById('seqSeconds').value;
        if (type === 'closedown') step.minutes = val; else step.seconds = val;
        // Clock: static face by default; opt in to the ticking second hand.
        if (type === 'clock' && document.getElementById('seqClockShowSeconds').checked) step.show_seconds = true;
    } else if (type === 'caption') {
        const text = document.getElementById('seqCaptionText').value.trim();
        if (!text) { toast('Type a caption first', 'err'); return; }
        step.text = text;
    } else if (['programme', 'film', 'advert', 'bumper'].includes(type)) {
        const fileSel = document.getElementById('seqFile');
        const path = fileSel.value;
        if (!path) { toast('Choose a file first', 'err'); return; }
        if (path === '__random__') {
            // No path: the SOURCE is the instruction, and the engine draws from
            // it when the step airs (see _sequence_step_files).
            step.random = true;
            step.source = document.getElementById('seqSource').value;
            step.title = `Random ${type} from ${step.source}`;
        } else {
            step.path = path;
            step.title = fileSel.options[fileSel.selectedIndex].textContent;
        }
        if (document.getElementById('seqWindow').checked) step.window = true;
    } else if (type === 'producer') {
        const assetSel = document.getElementById('seqAsset');
        const id = assetSel.value;
        if (!id) { toast('Choose a saved template first', 'err'); return; }
        step.asset_id = id;
    } else if (SEQ_POOL_TYPES.includes(type)) {
        // WHAT to play and HOW to choose it, as two fields. The engine reads
        // them the same way — see saved_sequences.normalise_step.
        step.pick = document.getElementById('seqPick')?.value || 'one';
        if (type === 'ident') {
            step.source = document.getElementById('seqSource').value || 'idents';
            if (step.pick === 'one') {
                const fileSel = document.getElementById('seqFile');
                const path = fileSel.value;
                if (!path || path === '__random__') { toast('Choose which ident plays', 'err'); return; }
                step.path = path;
                step.title = fileSel.options[fileSel.selectedIndex].textContent;
                delete step.source;
            }
        } else if (step.pick === 'one') {
            const v = document.getElementById('seqCard').value;
            if (!v) { toast(`Choose which ${type} plays`, 'err'); return; }
            step.asset_id = v;
            // Which map this step wants. Only carried for a weather map card;
            // on anything else it would be a meaningless key in the sequence.
            const mw = document.getElementById('seqMapWhen').value;
            if (seqPickedCardIsWeatherMap() && mw && mw !== 'now') step.map_when = mw;
        }
    } else if (type === 'saved') {
        const savedSel = document.getElementById('seqSaved');
        const id = savedSel.value;
        if (!id) { toast('Choose a saved sequence first', 'err'); return; }
        step.sequence_id = id;
    } else if (type === 'teletext') {
        // Seconds-per-page applies to the night loop too (not just a specific
        // page) — capture it whether or not a page number is given.
        const page = document.getElementById('seqPage').value.trim();
        const spp = +document.getElementById('seqSeconds').value;
        if (page) step.page = +page;
        if (spp > 0) step.seconds = spp;
    } else if (['coming_up', 'on_tomorrow'].includes(type)) {
        step.count = Math.max(2, Math.min(4, +document.getElementById('seqCount').value || 3));
    } else if (type === 'standby') {
        step.mode = document.getElementById('seqStandbyMode').value;
    }
    // "Show for total": how long the step stays on screen before the sequence
    // moves on (blank = its natural length, 0 = right up to the next junction).
    // Applied at play time — a teletext step keeps CYCLING its pages for the
    // whole time; a card/ident freezes on its frame. Offered for every held
    // step type (SEQ_HOLD_TYPES).
    if (SEQ_HOLD_TYPES.includes(type)) {
        const h = seqReadHold();
        if (h !== null) step.hold = h;
    }
    // The voice, per step and stated outright: the station's own line, silence,
    // or a line the operator wrote. It used to be inferred from the step TYPE
    // with a Mute opt-out, which is how a junction's closing step ended up
    // silently discarding the line the station had generated for it.
    if (!['saved', 'advert_break'].includes(type)) {
        const voice = document.getElementById('seqVoice')?.value || 'off';
        step.voice = voice;
        const vo = document.getElementById('seqVoiceover').value.trim();
        if (voice === 'custom') {
            if (!vo) { toast('Write the line, or choose another voice option', 'err'); return; }
            step.voiceover = vo;
        }
    }
    // "Possibility": an OPTIONAL step the engine plays only if there's room at
    // the junction; unchecked = a standard step, always played.
    if (document.getElementById('seqPossibility').checked) step.possibility = true;
    if (_seqEditingIndex != null && sequenceSteps[_seqEditingIndex]) {
        if (sequenceSteps[_seqEditingIndex].step?.or_next) step.or_next = true;   // keep its and/or link
        sequenceSteps[_seqEditingIndex] = { step, label: seqStepLabel(step) };
        seqEndEdit();
    } else {
        sequenceSteps.push({ step, label: seqStepLabel(step) });
        seqEndEdit();
    }
    document.getElementById('seqClockShowSeconds').checked = false;
    document.getElementById('seqPossibility').checked = false;
    renderSeqList();
}

// Editing a step in place. Previously the only way to change one was to delete
// it and build it again from scratch, which for a long closedown meant redoing
// the lot to alter one dwell time.
let _seqEditingIndex = null;

async function seqEditStep(i) {
    const entry = sequenceSteps[i];
    if (!entry) return;
    const s = entry.step || {};
    // Setting a <select> to a value that is not among its options silently
    // does nothing — and the file, card, template and saved-sequence lists are
    // filled lazily, so editing a step of that kind quietly lost its choice.
    // If the value is not there yet, put it there.
    const set = (id, v, label) => {
        const el = document.getElementById(id);
        if (el == null || v == null) return;
        if (el.tagName === 'SELECT' && !Array.from(el.options).some(o => o.value === String(v))) {
            const o = document.createElement('option');
            o.value = String(v);
            o.textContent = label || String(v).split('/').pop();
            el.appendChild(o);
        }
        el.value = v;
    };
    const check = (id, v) => { const el = document.getElementById(id); if (el) el.checked = !!v; };

    const typeSel = document.getElementById('seqStepType');
    typeSel.value = s.type || 'fade';
    // `pick` has to be in place BEFORE the visibility pass, because which
    // picker is shown (and which list gets loaded) depends on it.
    if (SEQ_POOL_TYPES.includes(s.type)) {
        set('seqPick', s.pick || 'one');
        if (s.type === 'ident') set('seqSource', s.source || 'idents', s.source || 'idents');
    }
    // Reveal that type's own fields AND wait for whichever picker it fills.
    // This was a fire-and-forget dispatchEvent, which returns the moment the
    // loader hits its first await — so every `set()` below ran against a
    // half-built <select>, and when the fetch landed it rewrote innerHTML and
    // the selection fell back to the first option. Editing a Weather card step
    // therefore always came up as "Station ident (random)" (reported
    // 2026-08-05); the same race lost the choice for Producer-asset and
    // saved-sequence steps. seqSyncFieldVisibility is the sole `change`
    // listener on this select, so calling it directly is equivalent — minus
    // the second, racing load that dispatching would also have started.
    await seqSyncFieldVisibility();

    if (s.minutes != null) set('seqSeconds', s.minutes);
    else if (s.seconds != null) set('seqSeconds', s.seconds);
    check('seqClockShowSeconds', s.show_seconds);
    check('seqWindow', s.window);
    if (s.text != null) set('seqCaptionText', s.text);
    if (s.path != null) set('seqFile', s.path, s.title || String(s.path).split('/').pop());
    // A random step names a SOURCE and no file. Set both by hand rather than
    // dispatching a change on the source — that would kick off the async file
    // load whose late innerHTML rewrite is exactly what used to lose the
    // selection here.
    if (s.random && s.source) {
        set('seqSource', s.source, s.source);
        set('seqFile', '__random__', `🎲 Random from ${s.source}`);
    }
    if (s.page != null) set('seqPage', s.page);
    if (s.count != null) set('seqCount', s.count);
    if (s.mode != null) set('seqStandbyMode', s.mode);
    if (s.sequence_id != null) {
        const sq = (savedSequences || []).find(x => x.id === s.sequence_id);
        set('seqSaved', s.sequence_id, sq ? sq.name : s.sequence_id);
    }
    if (s.type === 'producer' && s.asset_id) set('seqAsset', s.asset_id, s.asset_id);
    if (['promo', 'card'].includes(s.type) && s.pick !== 'random') {
        const t = (producerTemplates || []).find(x => x.id === s.asset_id);
        set('seqCard', s.asset_id, t ? t.name : s.asset_id);
        // The card has to be chosen BEFORE this, because whether the "which
        // map" row is even visible depends on which card it is.
        set('seqMapWhen', s.map_when || 'now');
        document.getElementById('seqMapWhenField').style.display =
            seqPickedCardIsWeatherMap() ? '' : 'none';
    }
    // Hold is entered as a value plus a unit; show it in whichever unit keeps
    // it a round number, so 7200 comes back as "2 hours" rather than "7200".
    if (s.hold != null) {
        const unit = (s.hold && s.hold % 3600 === 0) ? 3600 : (s.hold && s.hold % 60 === 0) ? 60 : 1;
        set('seqHoldUnit', unit); set('seqHold', s.hold / unit);
    }
    // The voice, reading a pre-split step the same way seqStepLabel does.
    set('seqVoice', s.voice || (s.mute ? 'off'
        : s.voiceover ? 'custom'
            : ['card', 'ident_vo'].includes(s.type) ? 'default' : 'off'));
    set('seqVoiceover', s.voiceover || '');
    seqSyncVoiceField();
    check('seqPossibility', s.possibility);

    _seqEditingIndex = i;
    const btn = document.getElementById('btnSeqAdd');
    if (btn) btn.textContent = 'Change this step';
    renderSeqList();
    seqShowStep(`Step ${i + 1}`);
}

// The form for one step, beside the list. Open only while one is being made or changed.
function seqShowStep(title) {
    const form = document.getElementById('seqStepForm');
    document.getElementById('seqStepTitle').textContent = title;
    document.getElementById('btnSeqAnother').hidden = true;
    form.hidden = false;
    form.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
}

function seqOpenStep() {
    seqEndEdit();
    document.getElementById('seqHold').value = '';
    document.getElementById('seqCaptionText').value = '';
    document.getElementById('seqStepType').value = sequenceSteps.length ? 'card' : 'ident';
    seqSyncFieldVisibility();
    renderSeqList();
    seqShowStep(sequenceSteps.length ? 'Another step' : 'The first step');
}

function seqEndEdit() {
    _seqEditingIndex = null;
    const btn = document.getElementById('btnSeqAdd');
    if (btn) btn.textContent = 'Add this step';
    document.getElementById('seqStepForm').hidden = true;
    document.getElementById('btnSeqAnother').hidden = false;
}

// The and/or link belongs to the GAP between two rows, so moving a step keeps
// the links where they were drawn.
function seqSwapJoins(a, b) {
    const sa = sequenceSteps[a]?.step, sb = sequenceSteps[b]?.step;
    if (!sa || !sb) return;
    const ja = !!sa.or_next, jb = !!sb.or_next;
    if (jb) sa.or_next = true; else delete sa.or_next;
    if (ja) sb.or_next = true; else delete sb.or_next;
}

function renderSeqList() {
    const el = document.getElementById('seqList');
    if (!sequenceSteps.length) { el.innerHTML = '<li class="muted">Nothing yet</li>'; return; }
    const last = sequenceSteps[sequenceSteps.length - 1]?.step;
    if (last && last.or_next) delete last.or_next;   // nothing after it to choose between
    el.innerHTML = sequenceSteps.map((s, i) => `${i ? `
        <li class="seq-join${sequenceSteps[i - 1].step?.or_next ? ' is-or' : ''}">
            <button type="button" class="seq-join-btn" data-seq-join="${i - 1}"
                title="AND: both steps play. OR: one of them plays, picked for each junction. Click to switch.">${sequenceSteps[i - 1].step?.or_next ? 'or' : 'and'}</button>
        </li>` : ''}
        <li${i === _seqEditingIndex ? ' class="is-on"' : ''}>
            <span class="t">${i + 1}.</span> ${s.label.replace('· possibility', '· if there is room')}
            <span style="margin-left:auto;display:flex;gap:4px">
                <button type="button" class="btn btn-ghost btn-sm" data-seq-up="${i}" aria-label="Move step ${i + 1} up" ${i === 0 ? 'disabled' : ''}>↑</button>
                <button type="button" class="btn btn-ghost btn-sm" data-seq-down="${i}" aria-label="Move step ${i + 1} down" ${i === sequenceSteps.length - 1 ? 'disabled' : ''}>↓</button>
                <button type="button" class="btn btn-ghost btn-sm" data-seq-edit="${i}" title="Change this step" aria-label="Change step ${i + 1}">✎</button>
                <button type="button" class="btn btn-danger btn-sm" data-seq-del="${i}" aria-label="Take out step ${i + 1}">✕</button>
            </span>
        </li>`).join('');
}

let savedSequences = [];

async function loadSavedSequences() {
    const r = await api('/api/control/sequences');
    savedSequences = (r && r.sequences) || [];
    initSeqSchedule();
    renderSavedSeqList();
}

const SEQ_MOMENTS = [
    ['startup', '🌅 Start of the day', 'The station’s own caption and clock'],
    ['programme_junction', '📺 Between programmes', 'An ident'],
    ['break', '📣 In the middle of a programme', 'Adverts on their own'],
    ['closedown', '🌙 Closedown', 'The station’s own goodnight'],
    ['standby', '⏳ Standby or breakdown', 'A plain card, or a news channel’s own'],
];

function renderSavedSeqList() {
    const el = document.getElementById('savedSeqList');
    if (!el) return;
    const row = (s) => `
        <li class="seq-row"><div class="seq-what"><strong>${esc(s.name)}</strong> ${seqWhen(s)}
                <small>${s.steps.map(x => `<span>${seqShort(x)}</span>`).join(' › ')}</small></div>
            <div class="seq-do"><button type="button" class="btn btn-primary btn-sm" data-saved-edit="${s.id}">Edit</button>
                <button type="button" class="btn btn-ghost btn-sm" data-saved-run="${s.id}" title="On the television, now">▶ Play</button>
                <button type="button" class="btn btn-ghost btn-sm" data-saved-copy="${s.id}">Copy</button>
                <button type="button" class="btn btn-danger btn-sm" data-saved-del="${s.id}" aria-label="Delete ${esc(s.name)}">✕</button></div></li>`;
    const group = (title, list, empty, add) => `<section class="seq-group"><div class="panel-head"><h3>${title}</h3>${add ? `<button type="button" class="btn-link" data-seq-for="${add}">+ Add one</button>` : ''}</div>
        ${list.length ? `<ul>${list.map(row).join('')}</ul>` : `<p class="hint">${empty}</p>`}</section>`;
    const loose = savedSequences.filter(s => !(s.use_at || []).length);
    el.innerHTML = SEQ_MOMENTS.map(([id, title, own]) => group(title, savedSequences.filter(s => (s.use_at || []).includes(id)), `${own} plays, as you have made nothing for this.`.replace('Adverts on their own plays', 'Adverts play on their own'), id)).join('')
        + (savedSequences.some(s => (s.use_at || []).includes('standby')) ? '' : '<p><button type="button" class="btn btn-ghost btn-sm" id="btnStandbyStarter">⏳ Make me a standby to start from</button></p>')
        + (loose.length ? group('🗂 Played by hand, or inside another', loose) : '');
}

// A step in a few words: what it is, without how long or who speaks.
const seqShort = (step) => seqStepLabel(step).split(' · ')[0].replace(/ (🔇|🔊.*)$/u, '').replace(/ \([\d.]+s\)$/, '');

// The days, hours and programmes it is kept to, in words.
function seqWhen(seq) {
    const a = seq.active || {}, say = [];
    if (a.days && a.days.length && a.days.length < 7) say.push(a.days.map(d => d[0].toUpperCase() + d.slice(1, 3)).join(', '));
    if (a.from && a.to) say.push(`${a.from} to ${a.to}`);
    if (a.tags && a.tags.length) say.push(`before ${a.tags.map(esc).join(', ')}`);
    return `<span class="seq-when">${say.length ? say.join(' · ') : (seq.use_at || []).length ? 'Always' : ''}</span>`;
}

/* The window one is made in. Its steps carry only ids for cards and other sequences, so
   seqStepLabel finds their names again. */
const SEQ_UNFINISHED = 'Add the step you have open first, or cancel it.';
let seqGuide = null, seqGuideWas = '';
const seqGuideState = () => JSON.stringify([document.getElementById('seqName').value, sequenceSteps.map(s => s.step), getSeqSchedule()]);

async function openSeqGuide(seq) {
    editingSeqId = (seq && seq.id) || null;
    sequenceSteps = ((seq && seq.steps) || []).map(step => ({ step: { ...step }, label: seqStepLabel(step) }));
    seqEndEdit();
    renderSeqList();
    document.getElementById('seqName').value = (seq && seq.name) || '';
    await fillSeqMusicSources();
    setSeqSchedule(seq);
    const a = (seq && seq.active) || {};
    document.getElementById('seqOnly').open = !!((a.days && a.days.length) || a.from || (a.tags && a.tags.length));
    seqGuide.open(editingSeqId ? seq.name : 'New sequence', !!editingSeqId, editingSeqId ? 1 : 0);
    if (seq && seq.music && seq.music.source && seq.music.path) await fillSeqMusicTracks(seq.music.source, seq.music.path);
    seqGuideWas = seqGuideState();
}

// What it will do, before it is saved.
function seqSay() {
    const s = getSeqSchedule(), n = sequenceSteps.length, when = SEQ_MOMENTS.filter(m => s.use_at.includes(m[0])).map(m => m[1].replace(/^\S+ /, '').toLowerCase());
    document.getElementById('seqSummary').innerHTML = `<strong>${when.length ? `Plays ${when.join(', and ')}` : 'Plays only when you ask for it, or inside another'}</strong> ${seqWhen(s)}
        <br>${n ? sequenceSteps.map((x, i) => `${i + 1}. ${x.label.replace('· possibility', '· if there is room')}`).join('<br>') : 'No steps yet.'}${s.music.source || s.music.path ? `<br>🎵 ${esc(s.music.path ? s.music.path.split('/').pop() : `Something from ${s.music.source}`)} underneath` : ''}`;
}

async function saveSequence() {
    const name = document.getElementById('seqName').value.trim(), sched = getSeqSchedule();
    if (!document.getElementById('seqStepForm').hidden) return { at: 1, why: SEQ_UNFINISHED };
    if (!sequenceSteps.length) return { at: 1, why: 'Add at least one step.' };
    if (!name) return { at: 3, why: 'Give it a name.' };
    const from = document.getElementById('seqActiveFrom').value, to = document.getElementById('seqActiveTo').value;
    if (!from !== !to) return { at: 0, why: 'Give both times, or neither.' };
    const r = await api(`/api/control/sequences${editingSeqId ? `/${editingSeqId}` : ''}`, editingSeqId ? 'PUT' : 'POST', { name, steps: sequenceSteps.map(s => s.step), ...sched });
    if (r.error) return { why: r.error };
    toast(`Saved “${r.sequence.name}”`, 'ok');
    loadSavedSequences();
    return true;
}


// Notice an on-air channel change made from elsewhere (see loadChannels).
setInterval(() => { if (!document.hidden) loadChannels(); }, 15000);

// The page itself is rendered with the ON-AIR channel's name (the server has no
// idea which channel this tab is editing), and paintBrandForChannel only ran at
// the moment of picking a channel — just before the reload that wiped it. So
// after switching to Channel B the header went straight back to "Channel A". Paint it
// on every load too.
if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => { if (editingChannel !== null) paintBrandForChannel(); });
} else if (editingChannel !== null) {
    paintBrandForChannel();
}

/* ============================================================
   What's covered — a read-only view of what this channel's dayparts, rules
   and regular slots reach in the library, plus folder tags (the one thing
   editable here). Data: GET /api/coverage (built in the background — a full
   pass reads every programme sidecar over the NAS), POST
   /api/coverage/folder-tags. See coverage.py.
   ============================================================ */
let coverageData = null;
let coverageView = 'time';
let coverageTimer = null;
let coverageFilter = { text: '', status: 'all' };

const COV_DAYS = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'];
const COV_DAY_SHORT = { monday: 'Mon', tuesday: 'Tue', wednesday: 'Wed', thursday: 'Thu', friday: 'Fri', saturday: 'Sat', sunday: 'Sun' };
// The broadcast day starts at 06:00, so the grid does too.
const COV_HOURS = [...Array(24).keys()].map(h => (h + 6) % 24);
const COV_STATUS = {
    regular: { label: 'Regular slot', cls: 'cov-st-regular' },
    rules: { label: 'Rule-tagged', cls: 'cov-st-rules' },
    fill: { label: 'General fill', cls: 'cov-st-fill' },
};

function covDaysLabel(days) {
    const d = (days || []).filter(x => COV_DAYS.includes(x));
    const key = d.join(',');
    if (key === 'monday,tuesday,wednesday,thursday,friday') return 'Weekdays';
    if (key === 'saturday,sunday') return 'Weekends';
    if (d.length === 7) return 'Daily';
    return d.map(x => COV_DAY_SHORT[x]).join(', ');
}

// A stable soft colour per daypart name, so a daypart reads as one band
// down the week.
function covDaypartColour(name) {
    if (!name) return 'transparent';
    let h = 0;
    for (const ch of name) h = (h * 31 + ch.charCodeAt(0)) % 360;
    return `hsl(${h} 70% 94%)`;
}

async function loadCoverage(refresh = false) {
    clearTimeout(coverageTimer);
    const r = await api('/api/coverage' + (refresh ? '?refresh=1' : ''));
    const sum = document.getElementById('coverageSummary');
    if (!r || r.error) {
        sum.innerHTML = `<span class="cov-warn">Could not load: ${esc((r && r.error) || 'no reply')}</span>`;
        return;
    }
    if (r.report) {
        coverageData = r.report;
        renderCoverage();
    }
    renderCoverageSummary(r);
    // Keep asking while a build is underway; it lands in ~30s.
    if (r.building && document.querySelector('.panel[data-panel="coverage"]')?.classList.contains('active')) {
        coverageTimer = setTimeout(() => loadCoverage(false), 4000);
    }
}

function loadCoverageIfShown() {
    if (document.querySelector('.panel[data-panel="coverage"]')?.classList.contains('active')) {
        coverageData = null;
        document.getElementById('coverageBody').innerHTML = '';
        loadCoverage(false);
    }
}

function renderCoverageSummary(r) {
    const sum = document.getElementById('coverageSummary');
    const d = r.report;
    let status = '';
    if (r.building) status = d ? 'Refreshing in the background…' : 'Reading the library — this takes about half a minute the first time…';
    else if (r.error) status = `<span class="cov-warn">Last build failed: ${esc(r.error)}</span>`;
    else if (r.age != null) status = `Built ${r.age < 90 ? 'just now' : Math.round(r.age / 60) + ' min ago'}`;
    if (!d) { sum.innerHTML = `<span class="muted">${status}</span>`; return; }
    const t = d.totals;
    const unused = d.rules.filter(x => !x.folders.length).length;
    sum.innerHTML = `
        <div class="cov-stats">
          <div><b>${esc(d.channel.name || '')}</b><span class="muted">channel</span></div>
          <div><b>${t.folders}</b><span class="muted">show folders</span></div>
          <div><b>${t.episodes}</b><span class="muted">episodes</span></div>
          <div class="cov-st-regular"><b>${t.regular}</b><span>in regular slots</span></div>
          <div class="cov-st-rules"><b>${t.rules}</b><span>reached only by rules</span></div>
          <div class="cov-st-fill"><b>${t.fill}</b><span>general fill only</span></div>
          ${unused ? `<div class="cov-st-warn"><b>${unused}</b><span>rule${unused === 1 ? '' : 's'} covering nothing</span></div>` : ''}
        </div>
        <div class="muted" style="margin-top:6px;font-size:.8rem">${status}</div>`;
}

function renderCoverage() {
    const body = document.getElementById('coverageBody');
    if (!coverageData) { body.innerHTML = ''; return; }
    document.querySelectorAll('#coverageViews .day-tab').forEach(b =>
        b.classList.toggle('active', b.dataset.view === coverageView));
    if (coverageView === 'time') body.innerHTML = renderCoverageTime(coverageData);
    else if (coverageView === 'rules') body.innerHTML = renderCoverageRules(coverageData);
    else body.innerHTML = renderCoverageFolders(coverageData);
}

function renderCoverageTime(d) {
    const head = COV_DAYS.map(day => `<th>${COV_DAY_SHORT[day]}</th>`).join('');
    const rows = COV_HOURS.map(h => {
        const cells = COV_DAYS.map(day => {
            const c = d.by_time[day][h];
            const slots = c.slots.map(s =>
                `<div class="cov-slot" title="${esc(s.note || '')}"><span class="mono">${esc(s.time)}</span> ${
                    s.random ? '<i>any suitable film</i>' : esc(s.shows.join(' → '))}</div>`).join('');
            const restrict = c.restrict.length
                ? `<span class="cov-restrict">only ${esc(c.restrict.join(' / '))}</span>` : '';
            return `<td class="${c.watershed ? 'cov-ws' : ''}" style="background:${covDaypartColour(c.daypart)}">
                <div class="cov-dp">${esc(c.daypart || '')}${restrict}</div>${slots}</td>`;
        }).join('');
        return `<tr><th class="mono">${String(h).padStart(2, '0')}:00</th>${cells}</tr>`;
    }).join('');
    const ws = (d.other_rules || []).map(o => esc(o.description)).join(' · ');
    return `<div class="card">
        <p class="hint">Each hour shows the daypart in force (colour band), any rule limiting it to a tag ("only …"), and regular slots starting that hour. Shaded hours are after the watershed${ws ? ` (${ws})` : ''}. Hours without a slot are filled from whatever the rules allow.</p>
        <div class="cov-grid-wrap"><table class="cov-grid"><thead><tr><th></th>${head}</tr></thead><tbody>${rows}</tbody></table></div>
    </div>`;
}

function renderCoverageRules(d) {
    const ruleCards = d.rules.map(r => {
        const full = r.folders.filter(f => f.matched === f.count);
        const part = r.folders.filter(f => f.matched < f.count);
        const list = (arr, partial) => arr.map(f =>
            `<span class="lib-tag cov-jump" data-key="${esc(f.key)}" title="${esc(f.source)} / ${esc(f.folder)}">${esc(f.label)} <span class="muted">${
                partial ? `${f.matched} of ${f.count}` : f.count}</span></span>`).join('');
        return `<div class="card">
            <div class="panel-head" style="margin-bottom:6px">
                <h3 style="margin:0">${esc(r.id)}</h3>
                <span>${r.tags.map(t => `<span class="badge">${esc(t)}</span>`).join(' ')}</span>
            </div>
            <div>${esc(r.description)}</div>
            ${r.folders.length ? `
                <p class="hint" style="margin:8px 0 4px">${r.folders.length} folder${r.folders.length === 1 ? '' : 's'}, ${r.episodes} episodes.${
                    part.length ? ` <span class="cov-warn">${part.length} only partly tagged</span> — tag the folder to cover every episode.` : ''}</p>
                ${part.length ? `<div class="cov-taglist"><span class="muted cov-taglist-h">Partly:</span>${list(part, true)}</div>` : ''}
                <div class="cov-taglist">${list(full, false)}</div>`
            : `<p class="cov-warn" style="margin:8px 0 0">Covers nothing: no show in the library carries ${r.tags.length > 1 ? 'any of these tags' : 'this tag'}.</p>`}
        </div>`;
    }).join('');
    const other = (d.other_rules || []).length ? `<div class="card"><h3 style="margin-top:0">Rating rules</h3>${
        d.other_rules.map(o => `<div>${esc(o.id)}: ${esc(o.description)}</div>`).join('')}</div>` : '';
    const slotRows = d.slots.map(s => `<tr>
        <td>${esc(covDaysLabel(s.days))}</td><td class="mono">${esc(s.time || '')}</td>
        <td>${s.random ? '<i>Any suitable film</i>' : s.shows.map(x =>
            `<span class="${x.episodes ? '' : 'cov-warn'}" title="${esc(x.path)}">${esc(x.label)} <span class="muted">(${x.episodes})</span></span>`).join(' → ')}</td>
        <td class="muted">${esc(s.note || '')}${s.repeats ? ' · may repeat outside the slot' : ''}</td></tr>`).join('');
    return `${ruleCards}${other}
        <div class="card"><h3 style="margin-top:0">Regular slots (${d.slots.length})</h3>
        <p class="hint">Fixed-time shows, each running its episodes then handing on to the next show in line. Episode counts in brackets; red means the folder is empty, so the slot falls back to normal fill.</p>
        <table class="lib-table"><thead><tr><th>Days</th><th>Time</th><th>Shows, in order</th><th>Note</th></tr></thead><tbody>${slotRows}</tbody></table></div>`;
}

function renderCoverageFolders(d) {
    const q = coverageFilter.text.toLowerCase();
    const rows = d.folders.filter(f => {
        if (coverageFilter.status === 'suggest') { if (!f.suggest.length) return false; }
        else if (coverageFilter.status !== 'all' && f.status !== coverageFilter.status) return false;
        if (q && !(`${f.source} ${f.folder}`.toLowerCase().includes(q))) return false;
        return true;
    });
    const opts = [['all', 'All'], ['regular', 'Regular slot'], ['rules', 'Rule-tagged'], ['fill', 'General fill only'], ['suggest', 'Has tag suggestions']]
        .map(([v, l]) => `<option value="${v}" ${coverageFilter.status === v ? 'selected' : ''}>${l}</option>`).join('');
    const tr = rows.map(f => {
        const st = COV_STATUS[f.status];
        const slots = f.slots.map(s => `${esc(covDaysLabel(s.days))} ${esc(s.time)}`).join('<br>');
        const rules = f.rules.map(r => `<span class="${r.full ? '' : 'cov-warn'}">${esc(r.id)}${r.full ? '' : ` (${r.matched}/${f.count})`}</span>`).join('<br>');
        const own = f.folder_tags.map(t => `<span class="lib-tag cov-own">${esc(t)}</span>`).join('');
        const inh = f.inherited_tags.map(t => `<span class="lib-tag cov-inh" title="Inherited from a parent folder or the source">${esc(t)}</span>`).join('');
        const common = f.common_tags.filter(c => c.share >= 0.6 && !f.folder_tags.includes(c.tag) && !f.inherited_tags.includes(c.tag))
            .slice(0, 4).map(c => `<span class="lib-tag cov-ep" title="On ${Math.round(c.share * 100)}% of episodes">${esc(c.tag)}</span>`).join('');
        const sug = f.suggest.map(s => `<button class="tagchip cov-sug" data-key="${esc(f.key)}" data-tag="${esc(s.tag)}" title="On ${Math.round(s.share * 100)}% of episodes — add as a folder tag">+ ${esc(s.tag)}${s.rule_tag ? ' <span class="tagchip-n">rule</span>' : ''}</button>`).join('');
        const where = f.folder ? esc(f.folder) : '<i>whole source</i>';
        return `<tr id="cov-f-${esc(f.key).replace(/[^a-zA-Z0-9_-]/g, '_')}">
            <td><div><b>${esc(f.label)}</b></div><div class="muted" style="font-size:.75rem">${esc(f.source)} / ${where}</div></td>
            <td class="mono">${f.count}${f.disabled ? `<div class="muted" style="font-size:.7rem">${f.disabled} off</div>` : ''}${f.after_21 ? `<div class="muted" style="font-size:.7rem">${f.after_21} after 9pm</div>` : ''}</td>
            <td><span class="cov-pill ${st.cls}">${st.label}</span></td>
            <td style="font-size:.8rem">${slots || '<span class="muted">—</span>'}</td>
            <td style="font-size:.8rem">${rules || '<span class="muted">—</span>'}</td>
            <td class="cov-tags-cell">
                <div>${own}${inh}${own || inh ? '' : '<span class="muted" style="font-size:.75rem">no folder tags</span>'}
                    <button class="btn btn-link btn-sm cov-edit" data-key="${esc(f.key)}">edit</button></div>
                ${common ? `<div class="cov-epline"><span class="muted">episodes:</span> ${common}</div>` : ''}
                ${sug ? `<div class="cov-sugline">${sug}</div>` : ''}
            </td></tr>`;
    }).join('');
    return `<div class="card">
        <p class="hint">Every show folder this channel can air. <b>Folder tags</b> (blue) apply to every episode in the folder and to future downloads into it; grey ones are inherited from a parent folder or the source. "Episodes" shows tags most episodes already carry individually. Suggestions with a <span class="tagchip-n">rule</span> badge are tags a rule on this channel uses.</p>
        <div class="cov-filter">
            <input id="covFilterText" class="field" placeholder="Filter folders…" value="${esc(coverageFilter.text)}">
            <select id="covFilterStatus" class="field">${opts}</select>
            <span class="muted">${rows.length} of ${d.folders.length}</span>
        </div>
        <div class="cov-grid-wrap"><table class="lib-table cov-folders"><thead><tr><th>Show folder</th><th>Eps</th><th>Covered by</th><th>Regular slots</th><th>Rules</th><th>Tags</th></tr></thead>
        <tbody>${tr || '<tr><td colspan="6" class="empty">No folders match</td></tr>'}</tbody></table></div>
    </div>`;
}

function covFolder(key) { return (coverageData && coverageData.folders.find(f => f.key === key)) || null; }

async function saveFolderTags(f, tags) {
    const r = await api('/api/coverage/folder-tags', 'POST', { source: f.source, path: f.path, tags });
    if (!r || r.error) { toast((r && r.error) || 'Save failed', 'err'); return false; }
    // Show it straight away; the rule counts catch up when the background
    // rebuild lands.
    f.folder_tags = r.tags.map(t => String(t).trim()).filter(Boolean);
    f.suggest = f.suggest.filter(s => !f.folder_tags.map(t => t.toLowerCase()).includes(s.tag));
    toast(`Folder tags saved for ${f.label}`, 'ok');
    renderCoverage();
    loadCoverage(false);
    return true;
}

document.getElementById('coverageViews')?.addEventListener('click', e => {
    const v = e.target.closest('.day-tab')?.dataset.view;
    if (!v) return;
    coverageView = v;
    renderCoverage();
});
document.getElementById('btnCoverageRefresh')?.addEventListener('click', () => loadCoverage(true));
document.getElementById('coverageBody')?.addEventListener('input', e => {
    if (e.target.id === 'covFilterText') {
        coverageFilter.text = e.target.value;
        const pos = e.target.selectionStart;
        renderCoverage();
        const el = document.getElementById('covFilterText');
        el.focus(); el.setSelectionRange(pos, pos);
    }
});
document.getElementById('coverageBody')?.addEventListener('change', e => {
    if (e.target.id === 'covFilterStatus') { coverageFilter.status = e.target.value; renderCoverage(); }
});
document.getElementById('coverageBody')?.addEventListener('click', async e => {
    const sug = e.target.closest('.cov-sug');
    if (sug) {
        const f = covFolder(sug.dataset.key);
        if (f) await saveFolderTags(f, [...f.folder_tags, sug.dataset.tag]);
        return;
    }
    const ed = e.target.closest('.cov-edit');
    if (ed) {
        const f = covFolder(ed.dataset.key);
        if (!f) return;
        const cell = ed.closest('td');
        const known = (coverageData.rule_tags || []).map(t => `<option value="${esc(t)}">`).join('');
        cell.innerHTML = `<div class="cov-editrow">
            <input class="field cov-edit-input" list="covRuleTags" value="${esc(f.folder_tags.join(', '))}" placeholder="e.g. kids, morning">
            <datalist id="covRuleTags">${known}</datalist>
            <button class="btn btn-primary btn-sm cov-edit-save" data-key="${esc(f.key)}">Save</button>
            <button class="btn btn-ghost btn-sm cov-edit-cancel">Cancel</button></div>
            <div class="muted" style="font-size:.72rem;margin-top:4px">Comma-separated. Applies to every episode in ${esc(f.label)}, on every channel. Empty clears them.</div>`;
        cell.querySelector('input').focus();
        return;
    }
    const save = e.target.closest('.cov-edit-save');
    if (save) {
        const f = covFolder(save.dataset.key);
        const val = save.closest('td').querySelector('input').value;
        if (f) await saveFolderTags(f, val.split(',').map(t => t.trim()).filter(Boolean));
        return;
    }
    if (e.target.closest('.cov-edit-cancel')) { renderCoverage(); return; }
    const jump = e.target.closest('.cov-jump');
    if (jump) {
        const f = covFolder(jump.dataset.key);
        if (!f) return;
        coverageView = 'folders';
        coverageFilter = { text: f.folder || f.source, status: 'all' };
        renderCoverage();
    }
});
document.getElementById('coverageBody')?.addEventListener('keydown', e => {
    if (e.key === 'Enter' && e.target.classList.contains('cov-edit-input')) {
        e.target.closest('td').querySelector('.cov-edit-save')?.click();
    } else if (e.key === 'Escape' && e.target.classList.contains('cov-edit-input')) {
        renderCoverage();
    }
});

/* ============================================================
   2026-12 layout: channel strip, Station › Channels, Voice-over lines,
   Library's "Needs attention" strip, compact sidebar handset.
   ============================================================ */

/* ---------- Channel strip ----------------------------------------------------
   A list of the channels in the top bar. Choosing one points the PAGE at that
   channel (editChannel — never the television). The channel on air is marked
   "on the TV". While editing a channel that is not on air the strip also shows
   "Put to air…" (two presses: it retunes the TV mid-programme). Beside the list
   is the chosen channel's own on-screen logo (DOG) where it has an image one,
   drawn as a still on a dark tile — most DOGs are white-on-transparent, and a
   moving logo in the corner of a control panel all day is a distraction. */
const channelLogos = {};          // number -> image URL, or '' for none
let channelLogosLoaded = false;
let airArmedFor = null, airArmTimer = null;

async function loadChannelLogos(force = false) {
    if (channelLogosLoaded && !force) return;
    channelLogosLoaded = true;
    await Promise.all(channelList.map(async (c) => {
        try {
            // Plain fetch, not api(): api() sends X-Channel for the channel
            // being EDITED, which the server would prefer over ?channel=.
            const res = await fetch(`/api/graphics/config?channel=${c.number}`, { cache: 'no-store' });
            const g = await res.json();
            let mode = g.dog_mode;
            if (mode !== 'off' && mode !== 'text' && mode !== 'image') {
                mode = g.dog_enabled ? 'image' : (g.show_channel_logo === false ? 'off' : 'text');
            }
            channelLogos[c.number] = (mode === 'image' && g.dog_image)
                ? `/api/graphics/dog-image?channel=${c.number}&v=${encodeURIComponent(g.dog_image)}`
                : '';
        } catch (e) { channelLogos[c.number] = ''; }
    }));
    renderChannelStrip();
    if (document.querySelector('.panel[data-panel="channels"]')?.classList.contains('active')) renderChannelsPage();
}

function channelLogoTile(number) {
    const url = channelLogos[number];
    return url ? `<span class="ch-logo"><img data-still src="${esc(url)}" alt=""></span>` : '';
}

// Freeze animated logos on their first frame: draw the loaded image onto a
// canvas and swap it in. A failed load just removes the tile.
function stillLogos(root) {
    root.querySelectorAll('img[data-still]').forEach(img => {
        img.removeAttribute('data-still');
        const done = () => {
            try {
                const h = 44, w = Math.max(1, Math.round(img.naturalWidth * h / (img.naturalHeight || 1)));
                const cv = document.createElement('canvas');
                cv.width = w; cv.height = h;
                cv.getContext('2d').drawImage(img, 0, 0, w, h);
                img.replaceWith(cv);
            } catch (e) { /* leave the <img> as it is */ }
        };
        img.addEventListener('load', done, { once: true });
        img.addEventListener('error', () => img.closest('.ch-logo')?.remove(), { once: true });
        if (img.complete && img.naturalWidth) done();
    });
}

let channelStripHtml = '';
function renderChannelStrip() {
    const strip = document.getElementById('channelStrip');
    if (!strip) return;
    strip.hidden = channelList.length < 2;
    if (strip.hidden) return;
    if (!channelLogosLoaded) loadChannelLogos();
    const edit = editedChannel();
    const options = channelList.map(c => `<option value="${c.number}"${c.number === edit ? ' selected' : ''}>`
        + `${c.number} · ${esc(c.name)}${c.number === currentChannel ? ' ● on the TV' : ''}</option>`).join('');
    const armed = airArmedFor === edit;
    const html = channelLogoTile(edit)
        + `<select id="channelPick" aria-label="Channel to edit" title="Which channel this page edits. It does not change the TV. (Alt+number also works)">${options}</select>`
        + (edit === currentChannel ? '' : `<button type="button" class="ch-act${armed ? ' is-armed' : ''}" data-strip-air="${edit}">${armed
            ? 'Press again to put on the TV' : '📺 Put to air…'}</button>`)
        + '<span class="ch-wide-note">applies to all channels</span>';
    // This runs on every channel check. Rebuilding an unchanged list would shut
    // it in the hand of whoever has it open.
    if (html === channelStripHtml) return;
    channelStripHtml = html;
    strip.innerHTML = html;
    stillLogos(strip);
}

// Two presses to retune the television, the second within 6 s.
function armOrPutToAir(number) {
    if (airArmedFor === number) {
        airArmedFor = null;
        clearTimeout(airArmTimer);
        switchToChannel(number);
        return;
    }
    airArmedFor = number;
    clearTimeout(airArmTimer);
    airArmTimer = setTimeout(() => { airArmedFor = null; renderChannelStrip(); renderChannelsPage(); }, 6000);
    renderChannelStrip();
    renderChannelsPage();
}

function wireChannelStrip() {
    const onClick = (e) => {
        const air = e.target.closest('[data-strip-air]');
        if (air) { armOrPutToAir(+air.dataset.stripAir); return; }
        if (e.target.closest('[data-ch-add]')) { addChannelGuided(); return; }
        if (e.target.closest('[data-ch-copy]')) { copySettingsModal(); return; }
        if (e.target.closest('[data-ch-folders]')) { showChannelFolders(); return; }
        const sh = e.target.closest('[data-ch-share]');
        if (sh) { shareNumberModal(+sh.dataset.chShare); return; }
        const ed = e.target.closest('[data-ch-modal]');
        if (ed) { editChannelModal(+ed.dataset.chModal); return; }
        const b = e.target.closest('[data-strip-ch]');
        if (b) editChannel(+b.dataset.stripCh);
    };
    document.getElementById('channelStrip')?.addEventListener('click', onClick);
    document.getElementById('channelStrip')?.addEventListener('change', (e) => {
        if (e.target.id === 'channelPick') editChannel(+e.target.value);
    });
    document.querySelector('.panel[data-panel="channels"]')?.addEventListener('click', onClick);
    document.getElementById('btnChAdd')?.addEventListener('click', () => addChannelGuided());
    document.getElementById('btnChCopy')?.addEventListener('click', () => {
        if (channelList.length < 2) { toast('There is only one channel', 'err'); return; }
        copySettingsModal();
    });
    // Alt+number edits that channel. e.code, not e.key: Alt+3 types £ or #
    // on some layouts.
    document.addEventListener('keydown', (e) => {
        if (!e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
        const m = /^(?:Digit|Numpad)(\d)$/.exec(e.code || '');
        if (!m) return;
        const c = channelList.find(x => x.number === +m[1]);
        if (c) { e.preventDefault(); editChannel(c.number); }
    });
    // A new logo saved in Branding › On-screen logo shows on the strip straight away.
    document.getElementById('btnSaveDog')?.addEventListener('click', () => setTimeout(() => loadChannelLogos(true), 1500));
}

/* ---------- Station › Channels ---------- */
/* What is seen between two channels: one choice for the whole station. */
function showChannelChange(r) {
    const box = document.getElementById('channelChangeModes');
    if (!box || !r || r.error) return;
    box.className = 'sound-output-choices';
    box.innerHTML = r.modes.map(m => `<button type="button" class="sound-output-choice" role="radio" data-change-mode="${esc(m.id)}"
        aria-checked="${m.id === r.mode}" aria-pressed="${m.id === r.mode}"><strong>${esc(m.name)}</strong><span>${esc(m.about)}</span></button>`).join('');
    const scale = document.getElementById('channelChangeScale');
    scale.hidden = r.mode !== 'tune';
    scale.querySelector('select').innerHTML = r.scales.map(s => `<option value="${esc(s.id)}" ${s.id === r.scale ? 'selected' : ''}>${esc(s.name)}</option>`).join('');
    scale.querySelector('small').textContent = r.scales.find(s => s.id === r.scale).about;
}
async function loadChannelChange() {
    const box = document.getElementById('channelChangeModes');
    if (!box) return;
    showChannelChange(await api('/api/channel-change'));
    box.onclick = async (e) => {
        const b = e.target.closest('[data-change-mode]');
        if (!b || b.getAttribute('aria-checked') === 'true') return;
        const say = document.getElementById('channelChangeSay');
        const r = await api('/api/channel-change', 'POST', { mode: b.dataset.changeMode });
        if (r.error) { say.textContent = r.error; toast(r.error, 'err'); return; }
        showChannelChange(r);
        say.textContent = 'Saved. Change channel to see it.';
        box.querySelector('[aria-checked="true"]')?.focus();
    };
    document.querySelector('#channelChangeScale select').onchange = async (e) => {
        const say = document.getElementById('channelChangeSay'), r = await api('/api/channel-change', 'POST', { scale: e.target.value });
        if (r.error) { say.textContent = r.error; toast(r.error, 'err'); return; }
        showChannelChange(r);
        say.textContent = 'Saved. Change channel to see it.';
    };
}

/* Ready-made branding: a whole station's look, put on the channel being edited. */
let packArmed = false, packTimer = null, packPick = null, packShown = 'logo';

/* The preview screen: a film, a tune over the logo, or a still. */
function packScreen(p) {
    const box = document.createElement('div'), logo = `/static/branding/${p.id}.jpg`;
    const from = list => (p[list] || []).find(x => x.what === packShown);
    const film = from('films'), tune = from('music'), card = from('cards');
    box.className = 'pack-screen';
    box.dataset.shows = `${p.id}/${packShown}`;
    const on = document.createElement(film ? 'video' : 'img');
    on.className = 'pack-look';
    if (film) Object.assign(on, { controls: true, autoplay: true, playsInline: true, poster: logo, src: `/api/branding-packs/${p.id}/sample/${film.what}` });
    else Object.assign(on, { src: card ? `/static/branding/${p.id}/${card.what}.jpg` : logo, alt: `${p.label}: ${card ? card.title.toLowerCase() : 'the logo'}` });
    box.append(on);
    if (tune) {
        const a = document.createElement('audio');
        Object.assign(a, { controls: true, autoplay: true, src: `/api/branding-packs/${p.id}/sample/${tune.what}` });
        box.append(a);
    }
    const plays = box.querySelector('video, audio');
    if (plays) {
        plays.setAttribute('aria-label', `${p.label}: ${(film || tune).title}`);
        plays.addEventListener('error', () => {
            const note = document.createElement('p');
            note.className = 'hint';
            note.textContent = 'This browser could not play that.';
            if (!box.querySelector('p')) box.append(note);
        });
    }
    return box;
}
const packAgainTakes = b => b.own ? 'That takes a minute or two.' : 'That is done on this box, and can take an hour or more.';
async function redrawPack(channel) {
    const r = await api('/api/branding-packs/redraw', 'POST', { channel });
    if (r.error) { toast(r.error, 'err'); return; }
    toast('Drawing them again. Presentation › Branding shows how far it has got', 'ok');
    loadPacks();
}
async function loadPacks() {
    const card = document.getElementById('packCard'), box = document.getElementById('packBox');
    if (!card || !box) return;
    const r = await api('/api/branding-packs');
    if (!r || r.error || !(r.packs || []).length) { card.hidden = true; return; }
    const ch = channelList.find(c => c.number === editedChannel());
    if (!ch) return;
    card.hidden = false;
    const s = r.state || {}, p = r.packs.find(x => x.id === (packPick || r.on?.pack)) || r.packs[0], typed = document.getElementById('packName');
    const name = typed ? typed.value : '', format = !!document.getElementById('packFormat')?.checked;
    // This is drawn again while a brand is being put on: what is playing plays on.
    const was = box.querySelector('.pack-screen'), media = was && was.querySelector('video, audio');
    const playing = media && !media.paused;
    const on = r.on;
    box.innerHTML = `${on ? `<p class="hint" id="packOn"><strong>${esc(ch.name)}</strong> has ${esc(on.label)}’s branding${on.stale ? `, and its films say <strong>${esc(on.name)}</strong>.
            <button type="button" class="btn btn-ghost btn-sm" id="btnPackAgain" ${s.running ? 'disabled' : ''}>Draw them again as ${esc(ch.name)}</button> ${packAgainTakes(on)}` : '.'}</p>` : ''}
        <div class="pack-choice" role="group" aria-label="Which branding">${r.packs.map(x => `
            <button type="button" class="pack-tile" data-pack="${esc(x.id)}" aria-pressed="${x.id === p.id}">
                <img src="/static/branding/${esc(x.id)}.jpg" alt=""><img class="pack-icon" src="/static/branding/${esc(x.id)}-icon.png" alt=""><span><strong>${esc(x.label)}</strong><small>${esc(x.genre)}</small></span></button>`).join('')}</div>
        <div id="packScreen"></div>
        <div class="pack-shows" role="group" aria-label="Preview ${esc(p.label)}">${[{ what: 'logo', title: 'Logo' }, ...p.films, ...p.music, ...p.cards].map(x => `
            <button type="button" class="btn btn-sm btn-ghost" data-pack-show="${esc(x.what)}" aria-pressed="${x.what === packShown}">${esc(x.title)}</button>`).join('')}</div>
        <p><strong>${esc(p.label)}</strong>. ${esc(p.about)}</p>
        <p class="hint">Gives <strong>${esc(ch.name)}</strong> a logo, two idents, break bumpers, a start-up, a closedown, a clock, weather cards and a trailer look. What it has now stays in the lists, but is no longer used for those moments.</p>
        <div class="field"><label for="packName">Station name <span class="hint-inline">(leave empty for ${esc(p.label)}; with another name the films are drawn again, which can take an hour or more)</span></label>
            <input type="text" id="packName" maxlength="32" value="${esc(name)}"></div>
        <label class="check"><input type="checkbox" id="packFormat" ${format ? 'checked' : ''}> Give it ${esc(p.label)}’s hours, adverts and mix of programmes too</label>
        <p class="hint">Its regular programmes are kept, and the next week built follows the new shape. Undo it under Programming › Format.</p>
        <button type="button" class="btn ${packArmed ? 'btn-danger' : 'btn-primary'}" id="btnPack" ${s.running ? 'disabled' : ''}>${packArmed ? `Press again to change how ${esc(ch.name)} looks` : `Put it on ${esc(ch.name)}`}</button>
        <span class="hint" role="status">${s.running ? `${esc(s.step || 'Working')}…` : s.error ? `It did not work: ${esc(s.error)}` : s.done ? `Done: channel ${s.done.channel} ${s.done.renamed ? 'now says' : 'is now'} ${esc(s.done.name)}.` : ''}</span>`;
    const same = was && was.dataset.shows === `${p.id}/${packShown}`;
    document.getElementById('packScreen').replaceWith(same ? was : packScreen(p));
    if (same && playing) media.play().catch(() => {});
    box.querySelectorAll('[data-pack]').forEach(b => b.addEventListener('click', () => { packPick = b.dataset.pack; packShown = 'logo'; packArmed = false; loadPacks(); }));
    box.querySelectorAll('[data-pack-show]').forEach(b => b.addEventListener('click', () => { packShown = b.dataset.packShow; loadPacks(); }));
    document.getElementById('btnPackAgain')?.addEventListener('click', () => redrawPack(ch.number));
    document.getElementById('btnPack').addEventListener('click', async () => {
        if (!packArmed) { packArmed = true; loadPacks(); setTimeout(() => { if (packArmed) { packArmed = false; loadPacks(); } }, 6000); return; }
        packArmed = false;
        const wanted = document.getElementById('packFormat').checked;
        const done = await api(`/api/branding-packs/${p.id}`, 'POST', { channel: ch.number, name: document.getElementById('packName').value.trim() });
        if (!done || done.error) toast((done && done.error) || 'That did not start', 'err');
        else if (wanted) {
            const f = await api(`/api/presets/${p.format}/apply`, 'POST', { keep_regular: true });
            if (!f || f.error) toast(`Its hours could not be set: ${(f && f.error) || 'no answer'}`, 'err');
            else { document.getElementById('packFormat').checked = false; toast(`${ch.name} now has ${p.label}’s hours and adverts`, 'ok'); }
        }
        loadPacks();
    });
    clearTimeout(packTimer);
    if (s.running) packTimer = setTimeout(loadPacks, 3000);
}

/* ---------- Stations that share a number (channel_share.py) ---------- */
const SHARE_DAYS = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'];
const SHARE_READY = {
    evenings: () => ({ days: [...SHARE_DAYS], from: '18:00', to: '02:00' }),
    weekend: () => ({ from_day: 'friday', from: '17:15', to_day: 'monday', to: '06:00' }),
    breakfast: () => ({ days: [...SHARE_DAYS], from: '06:25', to: '09:20' }),
};
const shareWeeks = {};      // {number: its week as drawn}, kept so a redraw does not blink
let shareWeeksAt = 0;

/* Seven bars, one a day, coloured by whose turn it is, with the times in words. */
function shareWeekHtml(r) {
    const tint = n => r.stations.findIndex(s => s.number === n) % 5;
    const hhmm = m => `${String(Math.floor(m / 60) % 24).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`;
    const days = SHARE_DAYS.map((d, i) => {
        const from = i * 1440, to = from + 1440;
        const parts = r.week.filter(w => w.from < to && w.to > from).map(w => {
            const a = Math.max(w.from, from), b = Math.min(w.to, to);
            return `<i class="share-c${tint(w.number)}" style="width:${(b - a) / 14.4}%" title="${esc(w.name)}: ${hhmm(a - from)} to ${hhmm(b - from)}"></i>`;
        }).join('');
        return `<span class="share-day">${cap(d.slice(0, 3))}</span><span class="share-bar">${parts}</span>`;
    }).join('');
    const who = r.stations.map(s => `<li><i class="share-c${tint(s.number)}"></i><span><strong>${esc(s.name)}</strong>${r.on === s.number ? ' <span class="sub-tag is-good">its turn now</span>' : ''}
        ${s.host ? 'the rest of the time' : esc(s.say.join('; '))}
        ${s.clash ? `<br><span class="sub-tag is-warn">needs a new week</span> ${s.clash} of its programmes are at times when another station is on. Choose ${esc(s.name)} at the top of the page, then Programming › Build.` : ''}</span></li>`).join('');
    return `<div class="share-days" role="img" aria-label="Who has channel ${r.dial} over the week">${days}<span></span><span class="share-hours"><b>0:00</b><b>6:00</b><b>12:00</b><b>18:00</b><b>24:00</b></span></div><ul class="share-who">${who}</ul>`;
}

async function loadShareWeeks(now) {
    if (!now && Date.now() - shareWeeksAt < 30000) return;
    const boxes = [...document.querySelectorAll('[data-share-week]')];
    if (!boxes.length) return;
    shareWeeksAt = Date.now();
    await Promise.all(boxes.map(async b => {
        const n = b.dataset.shareWeek, r = await api(`/api/channels/${n}/share`);
        if (r.error) return;
        shareWeeks[n] = shareWeekHtml(r);
        const box = document.querySelector(`[data-share-week="${n}"]`);
        if (box) box.innerHTML = shareWeeks[n];
    }));
}

async function shareNumberModal(number) {
    const c = channelList.find(x => x.number === number);
    if (!c) return;
    const was = await api(`/api/channels/${number}/share`);
    if (was.error) { toast(was.error, 'err'); return; }
    const mine = was.stations.find(s => s.number === number && !s.host);
    openModal('tpl-share-modal', (node, close) => {
        const $ = s => node.querySelector(s), times = mine ? mine.times.map(t => ({ ...t })) : [];
        $('[data-role="title"]').textContent = `When ${c.name} is on`;
        $('[data-role="about"]').textContent = `${c.name} is on the other station's number at the times below. The rest of the week is the other station's. Each keeps its own look, programmes, adverts, announcer and teletext.`;
        $('[data-f="with"]').innerHTML = channelList.filter(x => x.number !== number && (x.dial || x.number) === x.number)
            .map(x => `<option value="${x.number}"${mine && was.dial === x.number ? ' selected' : ''}>${x.number} · ${esc(x.name)}</option>`).join('');
        $('[data-f="goodbye"]').checked = mine ? mine.goodbye : true;
        $('[data-role="stop"]').hidden = !mine;
        const say = (text, bad) => { const s = $('[data-role="say"]'); s.textContent = text; s.classList.toggle('bad', !!bad); };
        const pick = (k, i, v) => `<select data-t="${i}" data-k="${k}" aria-label="${k === 'from_day' ? 'From' : 'To'} day">${SHARE_DAYS.map(d => `<option value="${d}"${d === v ? ' selected' : ''}>${cap(d)}</option>`).join('')}</select>`;
        const clock = (k, i, v) => `<input type="time" data-t="${i}" data-k="${k}" value="${esc(v)}" aria-label="${cap(k)}" required>`;
        const draw = () => {
            $('[data-role="times"]').innerHTML = times.map((t, i) => `<div class="share-time">${t.from_day
                ? `<span class="share-end"><span>From</span>${pick('from_day', i, t.from_day)}${clock('from', i, t.from)}</span><span class="share-end"><span>to</span>${pick('to_day', i, t.to_day)}${clock('to', i, t.to)}</span>`
                : `<span class="share-ticks">${SHARE_DAYS.map(d => `<label><input type="checkbox" data-t="${i}" data-d="${d}"${t.days.includes(d) ? ' checked' : ''}>${cap(d.slice(0, 3))}</label>`).join('')}</span>${clock('from', i, t.from)}<span>to</span>${clock('to', i, t.to)}`}
                <button type="button" class="btn-link" data-share-drop="${i}" aria-label="Remove this time">✕</button></div>`).join('')
                || '<p class="hint">No times yet. Start from a ready-made one, or add your own.</p>';
        };
        draw();
        node.addEventListener('change', (e) => {
            const el = e.target, t = times[el.dataset.t];
            if (el.dataset.f === 'ready' && el.value) { times.splice(0, times.length, SHARE_READY[el.value]()); el.value = ''; draw(); return; }
            if (!t) return;
            if (el.dataset.d) t.days = SHARE_DAYS.filter(d => (d === el.dataset.d ? el.checked : t.days.includes(d)));
            else t[el.dataset.k] = el.value;
        });
        node.addEventListener('click', (e) => {
            const add = e.target.closest('[data-share-add]'), drop = e.target.closest('[data-share-drop]');
            if (add) times.push(SHARE_READY[add.dataset.shareAdd === 'run' ? 'weekend' : 'evenings']());
            if (drop) times.splice(+drop.dataset.shareDrop, 1);
            if (add || drop) draw();
        });
        const save = async (body, done) => {
            say('Saving…');
            const r = await api(`/api/channels/${number}/share`, 'POST', body);
            if (r.error) { say(r.error, true); return; }
            toast(done, 'ok');
            close('done');
            await loadChannels();
            renderChannelsPage();
            loadShareWeeks(true);
        };
        $('[data-role="stop"]').addEventListener('click', () => {
            if (confirm(`Stop sharing?\n\n${c.name} goes back to its own number, ${number}. Its programmes and settings are kept.`)) save({ with: null }, `${c.name} is on channel ${number} again`);
        });
        $('[data-role="form"]').addEventListener('submit', (e) => {
            e.preventDefault();
            const host = +$('[data-f="with"]').value;
            save({ with: host, times, goodbye: $('[data-f="goodbye"]').checked }, `${c.name} now shares channel ${host}`);
        });
    });
}

function renderChannelsPage() {
    const box = document.getElementById('channelsList');
    if (!box) return;
    if (!channelList.length) { box.innerHTML = '<p class="empty">Loading…</p>'; return; }
    const edit = editedChannel();
    const dialOf = c => c.dial || c.number;
    // A guest is listed under the station whose number it shares.
    const inOrder = [...channelList].sort((a, b) => dialOf(a) - dialOf(b) || (dialOf(a) !== a.number) - (dialOf(b) !== b.number) || a.number - b.number);
    box.innerHTML = inOrder.map(c => {
        const guest = dialOf(c) !== c.number, hosting = !guest && channelList.some(x => x !== c && dialOf(x) === c.number);
        const onAir = c.number === currentChannel, being = c.number === edit;
        const srcs = c.internet ? 'Internet TV: a live feed' : c.sources === null || c.sources === undefined
            ? 'every source' : (c.sources.length ? c.sources.join(', ') : 'no sources yet');
        const armed = airArmedFor === c.number;
        return `<div class="ch-row${being ? ' is-current' : ''}${guest ? ' is-guest' : ''}">
            ${channelLogoTile(c.number)}
            <span class="channel-no">${c.number}</span>
            <span class="ch-row-name"><strong>${esc(c.name)}</strong>
                ${onAir ? '<span class="sub-tag is-good">on air</span>' : ''}
                ${being && !onAir ? '<span class="sub-tag">editing</span>' : ''}
                ${guest ? `<span class="sub-tag">on channel ${dialOf(c)}</span>` : ''}
                <small>${esc(srcs)}</small></span>
            <span class="ch-row-actions">
                ${being ? '' : `<button type="button" class="btn btn-ghost btn-sm" data-strip-ch="${c.number}">Edit its settings</button>`}
                <button type="button" class="btn btn-ghost btn-sm" data-ch-modal="${c.number}">✎ Name &amp; number…</button>
                ${c.internet ? '' : '<button type="button" class="btn btn-ghost btn-sm" data-ch-folders>📁 What it shows…</button>'}
                ${hosting || c.internet || channelList.length < 2 ? '' : `<button type="button" class="btn btn-ghost btn-sm" data-ch-share="${c.number}">🕘 ${guest ? 'Its times…' : 'Share a number…'}</button>`}
                ${onAir || guest ? '' : `<button type="button" class="btn btn-sm ${armed ? 'btn-danger' : 'btn-ghost'}" data-strip-air="${c.number}">${armed ? 'Press again to put on the TV' : '📺 Put to air…'}</button>`}
            </span>
            ${hosting ? `<div class="share-week" data-share-week="${c.number}">${shareWeeks[c.number] || ''}</div>` : ''}
        </div>`;
    }).join('');
    stillLogos(box);
    loadShareWeeks();
    const copy = document.getElementById('btnChCopy');
    if (copy) copy.disabled = channelList.length < 2;
}

/* ---------- On Air › Voice-over lines ---------- */
const VO_KIND_LABEL = {
    ident_vo: 'Ident', coming_up_next: 'Coming up next', coming_up: 'Coming up later',
    transition: 'Back to the programme', tomorrow: 'On tomorrow', closedown: 'Closedown',
    junction_card: 'Junction card', weather_card: 'Weather card', weather_line: 'Weather forecast',
    sequence: 'Sequence step', startup: 'Start-up',
};
const voKindLabel = (k) => VO_KIND_LABEL[k] || cap(String(k || '').replace(/_/g, ' '));
let voLinesCache = [];

function loadVoLinesTab() {
    loadVoLines();
    loadVoPrime();
    loadVoReadiness();
}

async function loadVoLines() {
    const box = document.getElementById('rundownVoPreview');
    if (!box) return;
    const n = +(document.getElementById('voLinesCount')?.value || 200);
    const r = await api(`/api/analytics?events=${n}&violations=1&hours=1`);
    if (!r || r.error) { box.innerHTML = `<p class="empty">${esc((r && r.error) || 'Could not load the lines')}</p>`; return; }
    voLinesCache = (r.events || []).filter(e => e.kind === 'vo' && e.text);
    const sel = document.getElementById('voLinesKind');
    if (sel) {
        const keep = sel.value;
        const kinds = [...new Set(voLinesCache.map(e => e.title || ''))].sort();
        sel.innerHTML = '<option value="">All kinds</option>'
            + kinds.map(k => `<option value="${esc(k)}">${esc(voKindLabel(k))}</option>`).join('');
        sel.value = kinds.includes(keep) ? keep : '';
    }
    renderVoLines();
}

function renderVoLines() {
    const box = document.getElementById('rundownVoPreview');
    if (!box) return;
    const kind = document.getElementById('voLinesKind')?.value || '';
    const q = (document.getElementById('voLinesSearch')?.value || '').trim().toLowerCase();
    const rows = voLinesCache.filter(e => (!kind || e.title === kind) && (!q || e.text.toLowerCase().includes(q)));
    if (!rows.length) {
        box.innerHTML = `<p class="empty">${voLinesCache.length ? 'Nothing matches.' : 'No voice-over lines logged yet.'}</p>`;
        return;
    }
    let lastDay = '';
    box.innerHTML = rows.map(e => {
        const d = new Date(e.ts * 1000);
        const day = d.toLocaleDateString([], { weekday: 'long', day: 'numeric', month: 'short' });
        const head = day !== lastDay ? `<div class="vo-day">${esc(day)}</div>` : '';
        lastDay = day;
        return `${head}<div class="vo-row" data-vo-ts="${e.ts}" title="Find this moment in the Rundown">
            <span class="vo-time">${d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}</span>
            <span class="vo-kind">${esc(voKindLabel(e.title))}</span>
            <span class="vo-text">“${esc(e.text)}”</span></div>`;
    }).join('');
}

// Jump to the Rundown row that was on at the moment a line was logged.
function findInRundown(ts) {
    const d = new Date(ts * 1000);
    const mins = d.getHours() * 60 + d.getMinutes();
    goToTab('rundown');
    let tries = 0;
    const look = () => {
        const rows = [...document.querySelectorAll('#rundownList .rd-row[data-time]')];
        if (!rows.length && tries++ < 20) { setTimeout(look, 200); return; }
        let best = null;
        rows.forEach(r => { if (+r.dataset.time <= mins && +(r.dataset.dayOffset || 0) === 0) best = r; });
        if (!best) return;
        best.scrollIntoView({ behavior: 'smooth', block: 'center' });
        best.classList.remove('rd-row-flash'); void best.offsetWidth; best.classList.add('rd-row-flash');
    };
    setTimeout(look, 300);
}

async function loadVoPrime() {
    const el = document.getElementById('voPrimeStatus');
    if (!el) return;
    const r = await api('/api/tts-prime');
    if (!r || r.error || !r.config) { el.textContent = (r && r.error) || 'Not available.'; return; }
    const c = r.config, st = r.status || {}, plan = r.plan || {};
    const when = (iso) => iso ? new Date(iso).toLocaleString([], { weekday: 'short', hour: '2-digit', minute: '2-digit' }) : '—';
    const kinds = Object.entries(plan.by_kind || {}).map(([k, n]) => `${n} ${esc(voKindLabel(k).toLowerCase())}`).join(', ');
    el.innerHTML = `
        <p style="margin:0 0 6px"><strong>${c.enabled ? 'On' : 'Off'}</strong> · overnight window
            ${String(c.night_start_hour).padStart(2, '0')}:00–${String(c.night_end_hour).padStart(2, '0')}:00
            · ${esc(r.gate || '')}${st.running ? ' · <strong>recording now</strong>' : ''}</p>
        ${plan.for_day ? `<p style="margin:0 0 6px">Plan for <strong>${esc(cap(plan.for_day))}</strong>: ${plan.lines || 0} line(s)${kinds ? ` — ${kinds}` : ''}.</p>` : ''}
        <p style="margin:0">Last run ${esc(when(st.last_run))}${st.last_run_for ? ` for ${esc(cap(st.last_run_for))}` : ''}:
            ${st.last_synthesised || 0} made${st.last_cached ? `, ${st.last_cached} already cached` : ''}
            ${st.last_seconds ? ` in ${fmtDur(st.last_seconds)}` : ''}.
            ${st.last_error ? `<br><span style="color:var(--red)">Last error: ${esc(st.last_error)}</span>` : ''}</p>`;
}

async function loadVoReadiness() {
    const el = document.getElementById('voReadiness');
    if (!el) return;
    const r = await api('/api/tts-metrics');
    const sum = r && r.summary;
    if (!sum || !sum.by_slot) { el.textContent = (r && r.error) || 'Not available.'; return; }
    const rows = Object.entries(sum.by_slot)
        .filter(([slot]) => !slot.startsWith('plan:'))
        .map(([slot, c]) => {
            const ready = (c.hit || 0) + (c['prime-hit'] || 0);
            const spot = c.cold || 0;
            const silent = (c.drop || 0) + (c.fail || 0);
            const unprepared = (c['prime-miss'] || 0) + (c['assemble-miss'] || 0);
            return { slot, ready, spot, silent, unprepared, total: ready + spot + silent };
        })
        .sort((a, b) => b.total - a.total);
    if (!rows.length) { el.textContent = 'Nothing recorded yet.'; return; }
    el.innerHTML = `<p style="margin:0 0 8px">Last ${Math.round(sum.hours || 24)} hours.</p>
        <table class="lib-table vo-ready">
            <thead><tr><th>Kind</th><th>Ready</th><th>Made on the spot</th><th>Went out silent</th><th></th></tr></thead>
            <tbody>${rows.map(x => {
                const pct = (n) => x.total ? (100 * n / x.total) : 0;
                const bar = x.total ? `<div class="vo-bar" title="${Math.round(pct(x.ready))}% ready">
                        <span style="width:${pct(x.ready)}%" class="ok"></span><span style="width:${pct(x.spot)}%" class="wait"></span><span style="width:${pct(x.silent)}%" class="bad"></span></div>`
                    : `<span class="muted">${x.unprepared ? `${x.unprepared} not prepared in advance` : '—'}</span>`;
                return `<tr><td>${esc(voKindLabel(x.slot))}</td><td class="mono">${x.ready}</td><td class="mono">${x.spot}</td>
                    <td class="mono">${x.silent}</td><td style="min-width:140px">${bar}</td></tr>`;
            }).join('')}</tbody></table>`;
}

document.getElementById('btnVoLinesRefresh')?.addEventListener('click', loadVoLinesTab);
document.getElementById('voLinesKind')?.addEventListener('change', renderVoLines);
document.getElementById('voLinesSearch')?.addEventListener('input', renderVoLines);
document.getElementById('voLinesCount')?.addEventListener('change', loadVoLines);
document.getElementById('rundownVoPreview')?.addEventListener('click', (e) => {
    const row = e.target.closest('[data-vo-ts]');
    if (row) findInRundown(+row.dataset.voTs);
});
document.getElementById('asrunShowVo')?.addEventListener('change', () => renderPlayoutEvents(lastPlayoutEvents));

/* ---------- Library › Needs attention ---------- */
function renderNeedsAttention() {
    const el = document.getElementById('needsAttention');
    if (!el) return;
    const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;
    const items = [];
    if (attention.episodes) items.push(['episodeReviewPanel', `🎞 ${plural(attention.episodes, 'multi-episode file', 'multi-episode files')}`]);
    if (attention.leaders) items.push(['leaderReviewPanel', `🕐 ${plural(attention.leaders, 'leader', 'leaders')} to check`]);
    if (attention.inserted) items.push(['ibReviewPanel', `✂ ${plural(attention.inserted, 'cut inside a recording', 'cuts inside recordings')} to check`]);
    if (attention.convert) items.push(['convert', `⏳ ${plural(attention.convert, 'file', 'files')} held for conversion`]);
    el.hidden = !items.length;
    // A review queue with nothing in it is just clutter above the library, so
    // it only shows while it has something (or while you have it open). null
    // means "not counted yet": leave it showing rather than flash it away.
    const showIf = (id, n) => {
        const p = document.getElementById(id);
        if (p && n !== null && n !== undefined) p.hidden = !n && !p.open;
    };
    showIf('episodeReviewPanel', attention.episodesAll);
    showIf('leaderReviewPanel', attention.leaders);
    showIf('ibReviewPanel', attention.insertedAll);
    el.innerHTML = '<strong>Needs attention</strong>' + items.map(([t, l]) =>
        `<button type="button" class="btn btn-ghost btn-sm" data-attn="${t}">${l}</button>`).join('');
}

document.getElementById('needsAttention')?.addEventListener('click', (e) => {
    const b = e.target.closest('[data-attn]');
    if (!b) return;
    if (b.dataset.attn === 'convert') {
        goToTab('enrichment');
        const card = document.getElementById('btnSaveTranscode')?.closest('.card');
        if (card) { card.classList.remove('collapsed'); card.scrollIntoView({ behavior: 'smooth', block: 'start' }); }
        return;
    }
    const panel = document.getElementById(b.dataset.attn);
    if (!panel) return;
    panel.open = true;
    if (b.dataset.attn === 'episodeReviewPanel' && typeof loadEpisodeReview === 'function') loadEpisodeReview();
    panel.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
});

/* ---------- Small wiring ---------- */
// A button that stands in for another (e.g. "Save" on the Subtitles card,
// which saves through the Enrichment card's own Save).
document.addEventListener('click', (e) => {
    const b = e.target.closest('[data-click]');
    if (b) document.getElementById(b.dataset.click)?.click();
});
// Format › Broadcast day: the start-up routine and closedown teletext are
// still fields of the advert rules, so saving them submits that form.
document.getElementById('btnSaveBroadcastDay')?.addEventListener('click', () =>
    document.getElementById('advertForm')?.requestSubmit());

/* ---------- Sidebar handset: compact unless asked for in full ---------- */
(function () {
    const remote = document.getElementById('sidebarRemote');
    const btn = document.getElementById('btnHandsetMore');
    if (!remote || !btn) return;
    const KEY = 'tvstation.fullHandset';   // a preference, so localStorage
    const set = (full) => {
        remote.classList.toggle('compact', !full);
        btn.textContent = full ? 'Compact handset ▴' : 'Full handset ▾';
        btn.setAttribute('aria-expanded', String(full));
        try { localStorage.setItem(KEY, full ? '1' : '0'); } catch (e) { /* not fatal */ }
    };
    let full = false;
    try { full = localStorage.getItem(KEY) === '1'; } catch (e) { /* not fatal */ }
    set(full);
    btn.addEventListener('click', () => set(remote.classList.contains('compact')));
})();

/* ---------- Card state chips ----------
   Processing's cards open folded, so the heading alone has to say whether the
   thing is on: a folded "Online lookups" card used to read "(off by default)"
   while lookups were in fact on, with a key saved. A chip mirrors the card's
   own switch (data-state-of) and, where there is one, whether a key is filled
   in (data-key-of). Painted by each loader once the switch holds real data. */
function paintCardStates() {
    document.querySelectorAll('.card-state[data-state-of]').forEach(el => {
        const sw = document.getElementById(el.dataset.stateOf);
        if (!sw) return;
        const key = el.dataset.keyOf ? document.getElementById(el.dataset.keyOf) : null;
        let text = (el.dataset.label ? el.dataset.label + ': ' : '') + (sw.checked ? 'On' : 'Off');
        if (key) text += key.value.trim() ? ' · key saved' : ' · no key';
        el.textContent = text;
        el.classList.toggle('is-on', sw.checked);
        el.hidden = false;
    });
}
document.addEventListener('change', (e) => {
    if (e.target.id && document.querySelector(`.card-state[data-state-of="${e.target.id}"]`)) paintCardStates();
});

// Sources › "All sources": a card like every other, folded on arrival.
// Adding a source unfolds it so the new card is seen arriving.
(function () {
    const fold = document.getElementById('sourcesFold');
    if (!fold) return;
    if (fold.tagName !== 'DETAILS') {
        document.getElementById('btnAddSource')?.addEventListener('click', () => fold.classList.remove('collapsed'));
        return;
    }
    const KEY = 'tvstation.sourcesOpen';
    try { fold.open = localStorage.getItem(KEY) === '1'; } catch (e) { /* closed */ }
    fold.addEventListener('toggle', () => {
        try { localStorage.setItem(KEY, fold.open ? '1' : '0'); } catch (e) { /* not fatal */ }
    });
    // Adding a source: open the list so the new card is seen arriving.
    document.getElementById('btnAddSource')?.addEventListener('click', () => { fold.open = true; });
})();


/* ============================================================
   Library › Switched off — every disabled file, for review.
   Data: GET /api/switched-off. Editing reuses the Library's item dialog;
   switching back on is the same metadata write the Library makes.
   ============================================================ */
let switchedOffItems = [];
const soSelected = new Set();
async function loadSwitchedOff() {
    const r = await api('/api/switched-off');
    if (!r || r.error) { toast((r && r.error) || 'Could not load', 'err'); return; }
    switchedOffItems = r.items || [];
    const have = new Set(switchedOffItems.map(it => it.path));
    [...soSelected].forEach(p => { if (!have.has(p)) soSelected.delete(p); });
    renderSwitchedOff();
}
function soVisible() {
    const q = (document.getElementById('soFilter')?.value || '').toLowerCase();
    const via = document.getElementById('soVia')?.value || '';
    return switchedOffItems.filter(it => {
        if (via === 'none' ? it.disabled_via : via && it.disabled_via !== via) return false;
        return !q || `${it.title} ${it.filename} ${it.folder} ${it.source}`.toLowerCase().includes(q);
    });
}
function soEnsureChrome() {
    // Built here rather than in the page so it works before a restart reloads
    // the page template: the selection bar, and a header with a select-all box.
    const body = document.getElementById('switchedOffBody');
    const table = body?.closest('table');
    if (!table) return;
    table.classList.add('so-table');
    const head = table.querySelector('thead');
    if (head && !head.dataset.so) {
        head.dataset.so = '1';
        head.innerHTML = '<tr><th class="so-check"><input type="checkbox" id="soAll" title="Select all shown"></th><th></th><th>Title</th><th>Where</th><th>Switched off</th><th></th></tr>';
    }
    if (!document.getElementById('soBulk')) {
        const bar = document.createElement('div');
        bar.id = 'soBulk';
        bar.className = 'so-bulk';
        bar.hidden = true;
        bar.innerHTML = '<span id="soBulkCount"></span>' +
            '<button class="btn btn-ghost btn-sm" id="soBulkOn">Switch on</button>' +
            '<button class="btn btn-danger btn-sm" id="soBulkDelete">Delete…</button>' +
            '<button class="btn btn-ghost btn-sm" id="soBulkClear">Clear selection</button>';
        table.parentElement.before(bar);
    }
}
function soPaintBulk(rows) {
    const bar = document.getElementById('soBulk');
    if (!bar) return;
    bar.hidden = soSelected.size === 0;
    document.getElementById('soBulkCount').textContent = `${soSelected.size} selected`;
    const all = document.getElementById('soAll');
    if (all) {
        const shown = rows.filter(it => soSelected.has(it.path)).length;
        all.checked = rows.length > 0 && shown === rows.length;
        all.indeterminate = shown > 0 && shown < rows.length;
    }
}
function renderSwitchedOff() {
    soEnsureChrome();
    const rows = soVisible();
    document.getElementById('soCount').textContent = `${rows.length} of ${switchedOffItems.length}`;
    const viaLabel = { remote: 'from the handset', panel: 'from the panel' };
    document.getElementById('switchedOffBody').innerHTML = rows.length ? rows.map(it => {
        const when = it.disabled_at ? new Date(it.disabled_at).toLocaleString() : '<span class="muted">—</span>';
        const thumb = it.thumbnail ? `<img class="lib-row-thumb" src="/${esc(it.thumbnail)}" alt="">` : '<div class="lib-row-thumb-empty"></div>';
        const p = esc(it.path), src = esc(it.source);
        return `<tr>
            <td class="so-check"><input type="checkbox" data-so-sel="${p}" ${soSelected.has(it.path) ? 'checked' : ''}></td>
            <td>${thumb}</td>
            <td class="so-title"><span class="lib-title file-play" data-so-play="${p}" data-so-src="${src}" title="Preview in your browser (not on air)">${esc(it.title || it.filename)}</span>
                <div class="muted" style="font-size:.72rem">${esc(it.filename)}${it.exists ? '' : ' <span class="cov-warn">— file missing</span>'}</div>
                ${it.notes ? `<div class="muted" style="font-size:.72rem">${esc(it.notes)}</div>` : ''}</td>
            <td class="muted so-where">${esc(it.source)}<br>${esc(it.folder)}</td>
            <td class="so-when">${when}${it.disabled_via ? `<div class="muted">${esc(viaLabel[it.disabled_via] || it.disabled_via)}</div>` : ''}</td>
            <td class="so-actions">
                <button class="btn btn-ghost btn-sm" data-so-edit="${p}">Edit</button>
                <button class="btn btn-ghost btn-sm" data-so-on="${p}" data-so-src="${src}">Switch on</button>
                <button class="btn btn-ghost btn-sm so-del" data-so-del="${p}" data-so-src="${src}">Delete</button>
            </td>
        </tr>`;
    }).join('') : '<tr><td colspan="6" class="empty">Nothing is switched off</td></tr>';
    soPaintBulk(rows);
}
async function soSwitchOn(items) {
    let ok = 0;
    for (const it of items) {
        const r = await api(`/api/metadata/${encodeURIComponent(it.source)}`, 'POST', { path: it.path, disabled: false });
        if (r && !r.error) { ok++; soSelected.delete(it.path); }
    }
    switchedOffItems = switchedOffItems.filter(it => !items.some(x => x.path === it.path) || soSelected.has(it.path));
    toast(items.length === 1 ? (ok ? 'Switched back on' : 'Failed') : `Switched ${ok} of ${items.length} back on`, ok === items.length ? 'ok' : 'err');
    renderSwitchedOff();
}
async function soDelete(items) {
    if (!items.length) return;
    const what = items.length === 1 ? `"${items[0].filename}"` : `${items.length} files`;
    if (!confirm(`Delete ${what} permanently from disk?\n\nThis removes the file itself from the NAS, not just this list. It cannot be undone.`)) return;
    let ok = 0;
    for (const it of items) {
        const r = await api('/api/media/delete', 'POST', { source: it.source, path: it.path });
        if (r && !r.error) { ok++; soSelected.delete(it.path); switchedOffItems = switchedOffItems.filter(x => x.path !== it.path); }
    }
    toast(items.length === 1 ? (ok ? 'Deleted' : 'Delete failed') : `Deleted ${ok} of ${items.length}`, ok === items.length ? 'ok' : 'err');
    renderSwitchedOff();
}
document.getElementById('btnSwitchedOffRefresh')?.addEventListener('click', loadSwitchedOff);
document.getElementById('soFilter')?.addEventListener('input', renderSwitchedOff);
document.getElementById('soVia')?.addEventListener('change', renderSwitchedOff);
document.querySelector('.panel[data-panel="switchedoff"]')?.addEventListener('click', async (e) => {
    const selected = () => switchedOffItems.filter(it => soSelected.has(it.path));
    if (e.target.closest('#soBulkOn')) { await soSwitchOn(selected()); return; }
    if (e.target.closest('#soBulkDelete')) { await soDelete(selected()); return; }
    if (e.target.closest('#soBulkClear')) { soSelected.clear(); renderSwitchedOff(); return; }
    const play = e.target.closest('[data-so-play]');
    if (play) {
        previewFile(`/api/media/stream?source=${encodeURIComponent(play.dataset.soSrc)}&path=${encodeURIComponent(play.dataset.soPlay)}`,
                    play.textContent.trim());
        return;
    }
    const ed = e.target.closest('[data-so-edit]');
    if (ed) {
        e.preventDefault();
        const r = await api(`/api/media/find?path=${encodeURIComponent(ed.dataset.soEdit)}`);
        if (r && r.item) metadataModal(r.item); else toast(r?.error || 'Not in the Library any more', 'info');
        return;
    }
    const on = e.target.closest('[data-so-on]');
    if (on) { await soSwitchOn(switchedOffItems.filter(it => it.path === on.dataset.soOn)); return; }
    const del = e.target.closest('[data-so-del]');
    if (del) { await soDelete(switchedOffItems.filter(it => it.path === del.dataset.soDel)); }
});
document.querySelector('.panel[data-panel="switchedoff"]')?.addEventListener('change', (e) => {
    if (e.target.id === 'soAll') {
        soVisible().forEach(it => e.target.checked ? soSelected.add(it.path) : soSelected.delete(it.path));
        renderSwitchedOff();
        return;
    }
    const box = e.target.closest('[data-so-sel]');
    if (box) {
        box.checked ? soSelected.add(box.dataset.soSel) : soSelected.delete(box.dataset.soSel);
        soPaintBulk(soVisible());
    }
});


/* ============================================================
   Library › Needs attention › Adverts and clocks inside recordings; the switch
   that looks for them is on Library › Processing.
   Data: GET /api/inserted-breaks (inserted_breaks.review_rows). Each block
   shows the picture either side of both edges, plays across either edge in
   the preview window, and can be nudged, accepted or rejected; a whole folder
   can be accepted, now and for future finds.
   ============================================================ */
let ibData = null;
const ibMMSS = (t) => { t = Math.max(0, +t || 0); const m = Math.floor(t / 60), s = t - m * 60; return `${m}:${s.toFixed(1).padStart(4, '0')}`; };
const ibParse = (v) => {
    v = String(v || '').trim();
    if (!v) return null;
    const p = v.split(':').map(Number);
    if (p.some(isNaN)) return null;
    return p.length === 1 ? p[0] : p.length === 2 ? p[0] * 60 + p[1] : p[0] * 3600 + p[1] * 60 + p[2];
};
function ibFrame(row, t) {
    // Never past the last frame: a block that runs to the end of the file
    // has no "programme, after" picture to show.
    if (row.duration) t = Math.min(t, +row.duration - 0.5);
    return `/api/media/frame?source=${encodeURIComponent(row.source || '')}&path=${encodeURIComponent(row.path)}&t=${Math.max(0, t).toFixed(1)}&w=240`;
}
async function loadInsertedBreaks() {
    const r = await api('/api/inserted-breaks');
    if (!r || r.error) { const el = document.getElementById('ibList'); if (el) el.innerHTML = '<p class="empty">Could not load</p>'; return; }
    ibData = r;
    const tog = document.getElementById('ibToggle');
    if (tog) tog.checked = !!r.settings.enabled;
    const st = r.status || {};
    const bits = [`${r.scanned} file(s) checked`, `${r.checkable} could be judged`];
    if (r.not_checkable) bits.push(`${r.not_checkable} fill the frame`);
    if (r.clocks_checked) bits.push(`${r.clocks_checked} checked for VT clocks${st.clocks_left ? `, ${st.clocks_left} to go` : ''}`);
    if (st.current) bits.push(`scanning <strong>${esc(st.current)}</strong> now`);
    else if (st.left != null) bits.push(`${st.left} still to check`);
    if ((r.settings.auto_accept_folders || []).length) bits.push(`accepted automatically in: ${r.settings.auto_accept_folders.map(f => esc(f.split('/').pop())).join(', ')}`);
    document.getElementById('ibStatus').innerHTML = bits.join(' · ');
    if (typeof paintCardStates === 'function') paintCardStates();
    attention.inserted = r.rows.reduce((n, x) => n + x.pending, 0);
    attention.insertedAll = r.rows.length;
    const sum = document.getElementById('ibReviewSummary');
    if (sum) sum.textContent = attention.inserted ? `(${attention.inserted} waiting)` : '';
    renderNeedsAttention();
    renderInsertedBreaks();
}
function renderInsertedBreaks() {
    const box = document.getElementById('ibList');
    if (!box || !ibData || !document.getElementById('ibReviewPanel').open) return;     // its pictures wait until it is opened
    const all = document.getElementById('ibShow')?.value === 'all';
    const rows = ibData.rows.filter(r => all || r.pending);
    if (!rows.length) { box.innerHTML = `<p class="empty">${all ? 'Nothing found yet' : 'Nothing waiting for a decision'}</p>`; return; }
    const byFolder = new Map();
    rows.forEach(r => { if (!byFolder.has(r.folder)) byFolder.set(r.folder, []); byFolder.get(r.folder).push(r); });
    const statusPill = { proposed: 'Waiting', accepted: 'Left out', rejected: 'Kept in' };
    let html = '';
    byFolder.forEach((list, folder) => {
        const pending = list.reduce((n, r) => n + r.pending, 0);
        const auto = (ibData.settings.auto_accept_folders || []).includes(folder);
        html += `<div class="ib-folder"><div class="ib-folder-head"><strong>${esc(folder.split('/').pop())}</strong>
            <span class="muted">${list.length} file(s)${pending ? `, ${pending} block(s) waiting` : ''}${auto ? ' · accepted automatically' : ''}</span>
            ${pending ? `<button class="btn btn-ghost btn-sm" data-ib-folder="${esc(folder)}">Accept all in this folder, and future ones</button>` : ''}</div>`;
        list.forEach(r => {
            html += `<div class="ib-file"><div class="ib-file-name">${esc(r.name)}</div>`;
            r.spans.forEach((sp, i) => {
                const s = +sp.start, e = +sp.end;
                html += `<div class="ib-block is-${esc(sp.status)}" data-path="${esc(r.path)}" data-index="${i}">
                    <div class="ib-block-head"><span class="badge">${statusPill[sp.status] || esc(sp.status)}</span>
                        ${ibMMSS(s)} → ${ibMMSS(e)} <span class="muted">(${fmtDur(e - s)}${sp.kind === 'clock' ? ', VT clock' : ''}${sp.manual ? ', marked by hand' : ''})</span></div>
                    <div class="ib-frames">
                        <figure><img loading="lazy" src="${ibFrame(r, s - 1)}" alt=""><figcaption>programme, just before</figcaption></figure>
                        <figure><img loading="lazy" src="${ibFrame(r, s + 1)}" alt=""><figcaption>left out, start</figcaption></figure>
                        <figure><img loading="lazy" src="${ibFrame(r, e - 1)}" alt=""><figcaption>left out, end</figcaption></figure>
                        <figure><img loading="lazy" src="${ibFrame(r, e + 1)}" alt=""><figcaption>${r.duration && e >= +r.duration - 1 ? 'end of file' : 'programme, after'}</figcaption></figure>
                    </div>
                    <div class="ib-actions">
                        <button class="btn btn-ghost btn-sm" data-ib-play="${(s - 5).toFixed(1)}">▶ Across the start</button>
                        <button class="btn btn-ghost btn-sm" data-ib-play="${(e - 5).toFixed(1)}">▶ Across the end</button>
                        <label class="muted">From <input class="field ib-t" data-ib-start value="${ibMMSS(s)}"></label>
                        <label class="muted">to <input class="field ib-t" data-ib-end value="${ibMMSS(e)}"></label>
                        ${sp.status !== 'accepted' ? '<button class="btn btn-primary btn-sm" data-ib-decide="accept">Leave out</button>' : ''}
                        ${sp.status !== 'rejected' ? '<button class="btn btn-ghost btn-sm" data-ib-decide="reject">Keep in (not a break)</button>' : ''}
                    </div></div>`;
            });
            html += '</div>';
        });
        html += '</div>';
    });
    box.innerHTML = html;
}
document.getElementById('ibToggle')?.addEventListener('change', async (e) => {
    const r = await api('/api/inserted-breaks/config', 'POST', { enabled: e.target.checked });
    if (!r || r.error) { toast((r && r.error) || 'Failed', 'err'); return; }
    toast(e.target.checked ? 'Looking for other channels’ breaks in the background' : 'Stopped looking', 'ok');
    loadInsertedBreaks();
});
document.getElementById('ibReviewPanel')?.addEventListener('toggle', renderInsertedBreaks);
document.getElementById('btnIbRefresh')?.addEventListener('click', loadInsertedBreaks);
document.getElementById('ibShow')?.addEventListener('change', renderInsertedBreaks);
document.getElementById('ibList')?.addEventListener('click', async (e) => {
    const folder = e.target.closest('[data-ib-folder]');
    if (folder) {
        const r = await api('/api/inserted-breaks/accept-folder', 'POST', { folder: folder.dataset.ibFolder });
        if (!r || r.error) { toast((r && r.error) || 'Failed', 'err'); return; }
        toast(`${r.accepted} block(s) will be left out; later finds in this folder too`, 'ok');
        loadInsertedBreaks();
        return;
    }
    const block = e.target.closest('.ib-block');
    if (!block) return;
    const row = ibData.rows.find(r => r.path === block.dataset.path);
    const play = e.target.closest('[data-ib-play]');
    if (play && row) {
        const t = +play.dataset.ibPlay;
        previewFile(`/api/media/stream?source=${encodeURIComponent(row.source || '')}&path=${encodeURIComponent(row.path)}`,
                    row.name, { start: Math.max(0, t), end: t + 15 });
        return;
    }
    const dec = e.target.closest('[data-ib-decide]');
    if (dec) {
        const start = ibParse(block.querySelector('[data-ib-start]')?.value);
        const end = ibParse(block.querySelector('[data-ib-end]')?.value);
        const r = await api('/api/inserted-breaks/decide', 'POST', {
            path: block.dataset.path, index: +block.dataset.index, decision: dec.dataset.ibDecide, start, end });
        // Reload either way, so the list shows what was actually saved.
        if (!r || r.error) toast((r && r.error) || 'Failed', 'err');
        else toast(dec.dataset.ibDecide === 'accept' ? 'Left out from the next showing' : 'Kept in', 'ok');
        loadInsertedBreaks();
    }
});


/* ============================================================
   Login (Station › Login & security) and paired phones (Station › Remotes) — see auth.py
   ============================================================ */
async function loadSecurityCard() {
    const st = await api('/api/auth/status');
    const on = !!(st && st.enabled);
    const $id = (x) => document.getElementById(x);
    if (!$id('securityCard')) return;
    $id('authState').innerHTML = on
        ? '✅ <strong>Login is on.</strong> This panel asks for the password' + (st.authenticator ? ', or a code from your authenticator app' : '') + '; paired phones use the remote without it.'
        : 'Login is <strong>off</strong> — anyone on your home network can open this panel.';
    $id('authCurrent').hidden = !on;
    $id('authOff').hidden = !on;
    $id('authLogout').hidden = !on;
    $id('authSave').textContent = on ? 'Change password' : 'Turn login on';
    $id('totpRow').hidden = !on;
    $id('totpStart').textContent = st.authenticator ? 'Set up a different app' : 'Add an app';
    $id('totpRemove').hidden = !st.authenticator;
    $id('totpState').innerHTML = !on ? 'Set a password first, in the card above. It is the way in if the phone is lost.'
        : st.authenticator ? '✅ <strong>An app is set up.</strong> The login page asks for its code; “Use the password instead” is underneath.'
        : 'No app yet. Type your password and press <strong>Add an app</strong>.';
    const d = await api('/api/auth/devices');
    const devs = (d && d.devices) || [];
    $id('pairList').innerHTML = devs.length
        ? devs.map(x => `<div class="pair-dev">📱 <strong>${esc(x.name)}</strong>
              <span class="muted">paired ${esc(x.paired || '')} · last used ${esc(x.last_seen || '—')}</span>
              <button type="button" class="btn btn-ghost btn-sm" data-unpair="${esc(x.id)}">Remove</button></div>`).join('')
        : '<span class="muted">No phones paired yet.</span>';
}

document.getElementById('authSave')?.addEventListener('click', async () => {
    const msg = document.getElementById('authMsg');
    const pw = document.getElementById('authNew').value, pw2 = document.getElementById('authNew2').value;
    if (pw !== pw2) { msg.textContent = 'The two new passwords do not match.'; return; }
    const r = await api('/api/auth/password', 'POST',
        { password: pw, current: document.getElementById('authCurrent').value });
    if (r.error) { msg.textContent = r.error; return; }
    ['authNew', 'authNew2', 'authCurrent'].forEach(i => { document.getElementById(i).value = ''; });
    msg.textContent = 'Saved. Other browsers will be asked to log in. Keep the password somewhere safe.';
    loadSecurityCard();
});
document.getElementById('authOff')?.addEventListener('click', async () => {
    const msg = document.getElementById('authMsg');
    const cur = document.getElementById('authCurrent').value;
    if (!cur) { msg.textContent = 'Type the current password first, then press Turn login off.'; return; }
    const r = await api('/api/auth/disable', 'POST', { current: cur });
    if (r.error) { msg.textContent = r.error; return; }
    document.getElementById('authCurrent').value = '';
    msg.textContent = 'Login turned off.';
    loadSecurityCard();
});
document.getElementById('authLogout')?.addEventListener('click', async () => {
    await api('/api/auth/logout', 'POST');
    location.href = '/login';
});
document.getElementById('totpStart')?.addEventListener('click', async () => {
    const el = (x) => document.getElementById(x);
    const r = await api('/api/auth/totp/start', 'POST', { current: el('totpCurrent').value });
    el('totpMsg').textContent = r.error || '';
    if (r.error) return;
    el('totpCurrent').value = '';
    el('totpShow').hidden = false;
    el('totpShow').innerHTML = `<div class="pair-qr">${r.qr_svg}</div>
        <div><div class="hint"><strong>1.</strong> In the app, add an account and scan this square. Or choose “enter a key” and type:</div>
             <code class="totp-key">${esc(r.key.match(/.{4}/g).join(' '))}</code>
             <div class="hint"><strong>2.</strong> Type the six figures it now shows:</div>
             <div class="sec-row"><input id="totpCode" inputmode="numeric" autocomplete="one-time-code" maxlength="7" placeholder="000 000" aria-label="Code from the app">
             <button type="button" class="btn btn-primary btn-sm" id="totpConfirm">Finish</button></div></div>`;
    const finish = async () => {
        const c = await api('/api/auth/totp/confirm', 'POST', { code: el('totpCode').value });
        if (c.error) { el('totpMsg').textContent = c.error; el('totpCode').select(); return; }
        el('totpShow').hidden = true;
        el('totpShow').innerHTML = '';
        el('totpMsg').textContent = 'Done. From now on you can log in with a code from the app.';
        loadSecurityCard();
    };
    el('totpConfirm').addEventListener('click', finish);
    el('totpCode').addEventListener('keydown', (e) => { if (e.key === 'Enter') finish(); });
    el('totpCode').focus();
});
document.getElementById('totpRemove')?.addEventListener('click', async () => {
    const el = (x) => document.getElementById(x);
    const r = await api('/api/auth/totp/remove', 'POST', { current: el('totpCurrent').value });
    if (r.error) { el('totpMsg').textContent = r.error; return; }
    el('totpCurrent').value = '';
    el('totpShow').hidden = true;
    el('totpMsg').textContent = 'Removed. Only the password works now, and other browsers will be asked for it.';
    loadSecurityCard();
});
document.getElementById('pairNew')?.addEventListener('click', async () => {
    const box = document.getElementById('pairShow');
    const r = await api('/api/auth/pair/new', 'POST');
    if (r.error) { box.hidden = false; box.textContent = r.error; return; }
    box.hidden = false;
    box.innerHTML = `${r.qr_svg ? `<div class="pair-qr">${r.qr_svg}</div>` : ''}
        <div><div class="hint">On the phone, open the remote and type:</div>
             <div class="pair-code">${esc(r.code)}</div>
             <div class="hint">${r.qr_svg ? 'or scan the code with the phone’s camera. ' : ''}Works once, for the next 10 minutes.
             Or open <code>${esc(r.link)}</code> on the phone.</div></div>`;
    // The new device appears in the list once the phone has claimed the code.
    let n = 0;
    const t = setInterval(async () => {
        if (++n > 120 || document.getElementById('pairShow').hidden) return clearInterval(t);
        const d = await api('/api/auth/devices');
        const count = ((d && d.devices) || []).length;
        if (count !== document.querySelectorAll('#pairList [data-unpair]').length) {
            clearInterval(t);
            box.hidden = true;
            toast('Remote paired', 'ok');
            loadSecurityCard();
        }
    }, 5000);
});
document.getElementById('pairList')?.addEventListener('click', async (e) => {
    const b = e.target.closest('[data-unpair]');
    if (!b) return;
    if (!b.dataset.armed) { b.dataset.armed = '1'; b.textContent = 'Press again to remove'; return; }
    await api('/api/auth/devices/' + encodeURIComponent(b.dataset.unpair), 'DELETE');
    loadSecurityCard();
});
