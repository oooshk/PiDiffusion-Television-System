import logging
import logging.handlers
import json
from flask import Flask, render_template, jsonify, request, send_file, send_from_directory, abort, Response, session, redirect
from pathlib import Path
import threading
import time
from datetime import datetime, timedelta
import os

from scheduler import ScheduleManager
from media_scanner import MediaScanner
from metadata_store import MetadataStore
from continuity_tts import ContinuityTTS
import voiceover_config
from graphics import GraphicsGenerator
from schedule_generator import TVScheduleGenerator
import auto_schedule
import enrichment
import station_identity
import hdmi_output
import cec_remote
import bluetooth_remote
import gpio_buttons
import local_remote
import producer
import saved_sequences
import control_buttons
import teletext
import nas_servers
import storage_offload
import cache_janitor
import advert_subtitles
import subtitle_queue
import transcode_queue
import audio_health
import sound_output
import video_output
import rebuild_jobs

# Setup logging
log_dir = Path('logs')
log_dir.mkdir(exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.handlers.RotatingFileHandler('logs/tvstation.log', maxBytes=10485760, backupCount=5),
        # NB: no StreamHandler. The systemd unit already appends this process's
        # stderr to the same logs/tvstation.log, so a StreamHandler(→stderr)
        # made every log line land in the file TWICE (confirmed live — the log
        # was exactly doubled). The RotatingFileHandler owns the file; raw
        # subprocess output and uncaught tracebacks still reach it once via
        # systemd's stderr append, so nothing is lost.
    ]
)

logger = logging.getLogger(__name__)

# Initialize Flask app
app = Flask(__name__)
app.config['JSON_SORT_KEYS'] = False
import auth  # noqa: E402 — optional login; see auth.py
app.secret_key = auth.secret_key()
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['PERMANENT_SESSION_LIFETIME'] = 30 * 24 * 3600

# Network stream switch (/api/stream). The stream runs in its own service,
# stream_engine.py / tvstream.service; this only flips its setting. Guarded so
# a missing or broken stream_control.py can never stop the station booting.
try:
    from stream_control import stream_bp
    app.register_blueprint(stream_bp)
except Exception:  # noqa: BLE001
    logger.exception("Network stream controls not loaded")

# Remote viewer (/viewer): a live feed of the user's choosing, with the remote
# beside it. Guarded the same way as the stream.
try:
    from remote_viewer import viewer_bp
    app.register_blueprint(viewer_bp)
except Exception:  # noqa: BLE001
    logger.exception("Remote viewer not loaded")

# The rolling news channel's page (newsroom/).
from newsroom.web import news_bp  # noqa: E402
app.register_blueprint(news_bp)

# Initialize core components
CONFIG_DIR = Path('config')


def _bootstrap_configs():
    """First-run seeding: for every committed config/<name>.example.json, if the
    live config/<name>.json is missing, copy the example across. A fresh clone
    then boots with sensible, editable defaults instead of crashing on absent
    config, and the real (user-specific) config files stay out of git."""
    for example in sorted(CONFIG_DIR.glob('*.example.json')):
        live = CONFIG_DIR / example.name.replace('.example.json', '.json')
        if not live.exists():
            try:
                live.write_text(example.read_text())
                logger.info("Seeded %s from example template", live.name)
            except Exception:  # noqa: BLE001
                logger.exception("Could not seed %s", live.name)
    # The fixed-width font the cards and captions are drawn in. Not everybody has a
    # Courier to give it, and without one they have no words: a free one stands in.
    mono, free = Path('fonts/Courier-Bold.ttf'), Path('fonts/ShareTechMono-Regular.ttf')
    if not mono.exists() and free.exists():
        try:
            mono.write_bytes(free.read_bytes())
            logger.info("No fixed-width font of your own: %s stands in", free.name)
        except OSError:
            logger.exception("Could not put a font in place")


_bootstrap_configs()

scheduler = ScheduleManager(CONFIG_DIR / 'schedule.json')
metadata_store = MetadataStore()
media_scanner = MediaScanner(CONFIG_DIR / 'media_sources.json', metadata_store=metadata_store)
continuity_tts = ContinuityTTS(tts_provider='mock')  # Use mock for testing
graphics = GraphicsGenerator(CONFIG_DIR / 'graphics_config.json')


def _retarget_channel_configs():
    """Point the shared singletons at the channel that was last on air.

    A set comes back on the channel you left it on, and so does this. Both are
    re-pointed IN PLACE rather than rebuilt, because DirectPlayout is handed
    these same objects — replacing them would leave playout and the web layer
    reading different channels, which is precisely the bug this pairs with in
    direct_playout._apply_channel.

    Only the schedule and branding move for now; everything else still resolves
    to the shared config (see channels.config_path's fallback), which is what
    makes an unconfigured station a no-op.

    Called at boot AND after every switch, and it compares before assigning, so
    it is equally correct tuning away from the default channel and back to it —
    an early "is this the default?" return would have re-pointed on the way out
    and never on the way home."""
    try:
        import channels
        sched = Path(channels.config_path('schedule.json'))
        if Path(scheduler.schedule_path) != sched:
            scheduler.schedule_path = sched
            scheduler.schedule = scheduler._load_schedule()
        gfx = Path(channels.config_path('graphics_config.json'))
        if Path(graphics.config_path) != gfx:
            graphics.config_path = gfx
            graphics.graphics_config = graphics._load_config(str(gfx))
        logger.info("Channel %s config in use — schedule: %s",
                    channels.current_number(), sched)
    except Exception:  # noqa: BLE001 — never let channel config stop the app booting
        logger.exception("Could not apply the current channel's config at startup")


_retarget_channel_configs()
schedule_generator = TVScheduleGenerator(media_scanner)

# The live playout engine: direct file playback straight to the TV via mpv
# (config/playout.json {"mode":"direct"}). Set at startup in direct mode; None
# means "web control panel only, no live output" (a headless dev box). This is
# now the ONLY engine — the old HLS PlayoutController was removed.
direct_player = None


def _station_is_busy() -> bool:
    """True while playout is building a junction's clips — the window where
    the holder is on screen and every spare core belongs to getting a picture
    up. Background jobs check this before STARTING work (see
    subtitle_queue._wait_while_busy). `_fill_rendering_since` is the same flag
    the playback watchdog uses to know an idle mpv is legitimate, so there is
    one answer to "is the station mid-junction", not two."""
    return bool(direct_player is not None
                and getattr(direct_player, "_fill_rendering_since", None) is not None)


def _nobody_watching() -> bool:
    """Off the air, well into the closedown, or (for a station that never closes) the
    small hours. For work that can wait, and that a film on the screen would suffer for."""
    return bool(direct_player is None or direct_player.is_offair() or direct_player.well_closed_down()
                or 3 <= datetime.now().hour < 5)


# Break-detection jobs: keyed by (source, path). Decoding a whole file for
# black/silence analysis takes real minutes, so it runs in a background
# thread and the UI polls for completion rather than blocking a request.
break_detect_jobs = {}
break_detect_lock = threading.Lock()

# General yt-dlp downloader jobs (paste a URL/playlist, download to staging,
# then sort) now live in download_queue.py — several can be queued, they run one
# at a time, and any of them can be cancelled. The old single-job dict that used
# to live here is gone; /api/downloads/fetch (GET) still reports the running or
# most-recent job in that same shape, from download_queue.current_job().

# Storage-offload migrations (move a local runtime-storage category to/from
# the NAS, see storage_offload.py). Only one runs at a time; the UI polls this.
storage_job = {'status': 'idle', 'category': None, 'target': None, 'error': None}
storage_lock = threading.Lock()


# ==================== Routes ====================

# Endpoints that act on WHAT IS BROADCASTING, and so must ignore the browser's
# editing channel entirely.
#
# The Control Desk is the gallery: every button on it puts something on the
# television NOW. If it honoured the editing channel, an operator with Channel
# 4's schedule open in a tab would fire an ident and get channel 4's branding
# out over Channel A's transmission — a fault you would only catch by watching the
# screen at the moment it happened.
#
# The split is by surface, not by file: /api/control/teletext puts a page to
# air (on air), while /api/teletext/pages EDITS one (per channel). Likewise
# /api/channels/switch and /api/hdmi are about the transmitter itself.
_ON_AIR_ENDPOINTS = (
    '/api/control/',
    '/api/channels/switch',
    '/api/hdmi',
    '/api/cec',
    '/api/local-remote',
    '/api/playback/on-air-file',
    # Status surfaces: these answer "what is the transmitter doing", which is
    # the same answer whatever tab asked. They read the shared scheduler today,
    # so pinning them here is belt and braces — but it is the belt that stops a
    # later change to _editing_scheduler quietly making the header bar and the
    # break countdown describe a channel nobody is watching.
    '/api/system-status',
    '/api/next-programs',
    '/api/next-break',
    '/api/schedule/next-break-preview',
    # The on-screen remote. Every button on it drives the transmission, the
    # same as the Control Desk it shares its actions with.
    '/api/remote/',
)

# Endpoints that live under /api/control/ but are an EDITOR, not the
# transmission — the saved-sequence LIBRARY. They are here because the prefix
# above would otherwise pin them to the channel on air, which meant the
# sequence editor showed (and saved over) the on-air channel's sequences
# whichever station the browser had open: every channel shared the first one's,
# and a save on Channel B overwrote Channel A. Reported 2026-08-12.
#
# Putting one TO AIR is a different thing and stays pinned — see the /run
# exclusion where this is used.
_EDITING_ENDPOINTS = (
    '/api/control/sequences',
)


def _logged_in() -> bool:
    return session.get('auth_epoch') == auth.session_epoch() and session.get('auth_epoch') is not None


@app.before_request
def _require_login():
    """The optional login (auth.py). Nothing happens unless a password is set.

    Registered before every other hook, so a request that is turned away never
    reaches channel scoping or anything else."""
    if not auth.enabled():
        return None
    if request.remote_addr in ('127.0.0.1', '::1'):
        return None                       # the Pi itself: stream engine, CEC, USB remote
    if auth.trusted(request.remote_addr):
        return None                       # allow_ips in config/auth.json: Home Assistant
    path = request.path or '/'
    if auth.is_open(path) or (path == '/remote' and request.method == 'GET'):
        return None
    if _logged_in():
        return None
    if ((auth.device_may(path) or auth.viewer_may(path))
            and auth.device_for(request.cookies.get(auth.DEVICE_COOKIE))):
        return None
    if auth.device_may(path) and auth.remote_key_ok(request.args.get('k')
                                                    or request.headers.get('X-Station-Key')):
        return None                       # the remote embedded in an HA dashboard (?k=)
    if auth.house_may(path, request.method) and auth.house_key_ok(request.headers.get('X-Station-Key')):
        return None                       # Home Assistant, by its own key
    if path.startswith('/api/'):
        return jsonify({'error': 'Log in first', 'login': True,
                        'pair': auth.device_may(path) or auth.viewer_may(path)}), 401
    return redirect('/login?next=' + requests_quote(request.full_path.rstrip('?')))


def requests_quote(s: str) -> str:
    from urllib.parse import quote
    return quote(s, safe='/?=&')


@app.route('/login', methods=['GET'])
def login_page():
    cfg = graphics.get_config()
    return render_template('login.html', totp=auth.totp_on(),
                           channel_name=cfg.get('channel_name') or 'Retro TV Station')


@app.route('/api/setup', methods=['GET'])
def api_setup_state():
    """The setup wizard's progress and the what's-missing checklist."""
    import setup_state
    return jsonify({**setup_state.state(), 'checklist': setup_state.checklist()})


@app.route('/api/setup/step', methods=['POST'])
def api_setup_step():
    import setup_state
    data = request.json or {}
    try:
        return jsonify(setup_state.mark(data.get('step', ''), data.get('how', 'done')))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400


@app.route('/api/setup/finish', methods=['POST'])
def api_setup_finish():
    import setup_state
    return jsonify(setup_state.finish())


@app.route('/api/setup/reopen', methods=['POST'])
def api_setup_reopen():
    import setup_state
    return jsonify(setup_state.reopen())


@app.route('/api/auth/status', methods=['GET'])
def api_auth_status():
    on = auth.enabled()
    return jsonify({'enabled': on, 'authenticator': auth.totp_on(), 'logged_in': (not on) or _logged_in()
                    or request.remote_addr in ('127.0.0.1', '::1'),
                    'paired': bool(auth.device_for(request.cookies.get(auth.DEVICE_COOKIE)))
                              or auth.remote_key_ok(request.args.get('k'))})


@app.route('/api/auth/login', methods=['POST'])
def api_auth_login():
    addr = request.remote_addr or '?'
    wait = auth.blocked(addr)
    if wait:
        return jsonify({'error': f'Too many tries — wait {wait}s'}), 429
    data = request.json or {}
    if 'code' in data:                      # from an authenticator app
        if auth.totp_resting():
            return jsonify({'error': 'Too many wrong codes today. Use the password'}), 429
        if not auth.check_totp(data['code']):
            auth.note_failure(addr)
            return jsonify({'error': 'That code is not right. Each one works once: wait for the next'}), 401
    elif auth.check_password(data.get('password', '')):
        auth.totp_forgive()
    else:
        auth.note_failure(addr)
        return jsonify({'error': 'Wrong password'}), 401
    auth.clear_failures(addr)
    session.permanent = True
    session['auth_epoch'] = auth.session_epoch()
    nxt = data.get('next') or '/'
    return jsonify({'status': 'ok', 'next': nxt if nxt.startswith('/') and not nxt.startswith('//') else '/'})


@app.route('/api/auth/logout', methods=['POST'])
def api_auth_logout():
    session.pop('auth_epoch', None)
    return jsonify({'status': 'ok'})


@app.route('/api/auth/password', methods=['POST'])
def api_auth_password():
    """Turn the login on, or change the password. Body: {password, current?}.
    Changing it needs the current one; every other login then ends."""
    data = request.json or {}
    if auth.enabled() and not auth.check_password(data.get('current', '')):
        return jsonify({'error': 'The current password is wrong'}), 403
    err = auth.set_password(data.get('password', ''))
    if err:
        return jsonify({'error': err}), 400
    session.permanent = True
    session['auth_epoch'] = auth.session_epoch()   # this browser stays in
    return jsonify({'status': 'ok', 'enabled': True})


@app.route('/api/auth/disable', methods=['POST'])
def api_auth_disable():
    if auth.enabled() and not auth.check_password((request.json or {}).get('current', '')):
        return jsonify({'error': 'The current password is wrong'}), 403
    auth.disable()
    return jsonify({'status': 'ok', 'enabled': False})


def _password_needed():
    """An answer to send back unless the body's `current` is the password."""
    if not auth.enabled():
        return jsonify({'error': 'Set a password first. It is the way in if the phone is lost'}), 400
    addr = request.remote_addr or '?'
    wait = auth.blocked(addr)
    if wait:
        return jsonify({'error': f'Too many tries — wait {wait}s'}), 429
    if not auth.check_password((request.json or {}).get('current', '')):
        auth.note_failure(addr)
        return jsonify({'error': 'The current password is wrong'}), 403
    auth.clear_failures(addr)
    return None


@app.route('/api/auth/totp/start', methods=['POST'])
def api_auth_totp_start():
    """A key for an authenticator app, as a QR code and as text. Body: {current}."""
    no = _password_needed()
    if no:
        return no
    import qr
    new = auth.totp_start()
    resp = jsonify({'key': new['key'], 'qr_svg': qr.svg(new['link'])})
    resp.headers['Cache-Control'] = 'no-store'
    return resp


@app.route('/api/auth/totp/confirm', methods=['POST'])
def api_auth_totp_confirm():
    addr = request.remote_addr or '?'
    wait = auth.blocked(addr)
    if wait:
        return jsonify({'error': f'Too many tries — wait {wait}s'}), 429
    if not auth.totp_confirm((request.json or {}).get('code', '')):
        auth.note_failure(addr)
        return jsonify({'error': 'That code does not match. Check the time on the phone and on this box, '
                                 'and try the next one'}), 400
    auth.clear_failures(addr)
    return jsonify({'status': 'ok'})


@app.route('/api/auth/totp/remove', methods=['POST'])
def api_auth_totp_remove():
    no = _password_needed()
    if no:
        return no
    auth.totp_remove()
    session.permanent = True
    session['auth_epoch'] = auth.session_epoch()   # this browser stays in
    return jsonify({'status': 'ok'})


@app.route('/api/auth/pair/new', methods=['POST'])
def api_auth_pair_new():
    """A pairing code for a phone remote, with the link a phone camera can
    open and its QR code."""
    r = auth.new_pairing_code()
    host = request.host
    r['link'] = f"http://{host}/remote?pair={r['code']}"
    try:
        import qr
        r['qr_svg'] = qr.svg(r['link'])
    except ValueError:                      # a very long host name
        r['qr_svg'] = None
    return jsonify(r)


@app.route('/api/auth/pair/claim', methods=['POST'])
def api_auth_pair_claim():
    addr = request.remote_addr or '?'
    wait = auth.blocked(addr)
    if wait:
        return jsonify({'error': f'Too many tries — wait {wait}s'}), 429
    data = request.json or {}
    token = auth.claim(data.get('code', ''), data.get('name', '') or request.user_agent.string[:40])
    if not token:
        auth.note_failure(addr)
        return jsonify({'error': 'That code is wrong or has expired — get a new one from the control panel'}), 400
    auth.clear_failures(addr)
    resp = jsonify({'status': 'paired'})
    resp.set_cookie(auth.DEVICE_COOKIE, token, max_age=5 * 365 * 24 * 3600,
                    httponly=True, samesite='Lax')
    return resp


@app.route('/api/auth/devices', methods=['GET'])
def api_auth_devices():
    return jsonify({'devices': auth.devices()})


@app.route('/api/auth/devices/<dev_id>', methods=['DELETE'])
def api_auth_device_revoke(dev_id):
    if not auth.revoke(dev_id):
        return jsonify({'error': 'No such device'}), 404
    return jsonify({'status': 'removed'})


@app.before_request
def _scope_request_to_channel():
    """Scope this request to the channel the BROWSER is editing.

    The channel on air and the channel being edited are two different things.
    Selecting a station in the UI must not retune the television — you should be
    able to build Channel B's schedule while Channel A keeps broadcasting. The browser
    sends which one it is looking at; playout is untouched by it, because playout
    passes its own channel number explicitly.

    Set on EVERY request, including back to None, or a worker thread would carry
    one browser's choice into the next request it happened to serve."""
    try:
        import channels
        path = request.path or ''
        # An on-air surface is always about the channel on air, whatever tab the
        # request came from — see _ON_AIR_ENDPOINTS. Enforced here rather than by
        # asking every caller not to send the header, so a future page that
        # sends it by default cannot put the wrong channel's furniture to air.
        # ...unless it is one of the editors that happens to sit under the same
        # prefix. Running one is still transmission, so /run keeps the pin.
        editing = (path.startswith(_EDITING_ENDPOINTS)
                   and not path.endswith('/run'))
        if not editing and (path.startswith(_ON_AIR_ENDPOINTS) or path.endswith('/air')):
            channels.set_editing(None)
            return
        raw = request.headers.get('X-Channel') or request.args.get('channel')
        channels.set_editing(int(raw) if raw not in (None, '') else None)
    except Exception:  # noqa: BLE001 — a bad header just means "the one on air"
        try:
            import channels
            channels.set_editing(None)
        except Exception:  # noqa: BLE001
            pass


def _editing_scheduler(for_write: bool = False):
    """A ScheduleManager for the channel this request is editing.

    The shared singleton is pointed at whatever is ON AIR and is the same object
    playout holds — so it must not be re-pointed just because someone opened
    another channel's schedule in a browser. When the two differ, this hands back
    a separate, short-lived manager instead.

    `for_write` applies the reads-fall-back / writes-fork rule (see
    channels.config_write_path). A channel with no schedule of its own READS the
    shared one; saving must fork a copy rather than overwrite the station it was
    inheriting from. The manager therefore LOADS from the read path — so a first
    edit forks the whole inherited schedule, not just the one row that changed —
    and SAVES to the channel's own."""
    import channels
    from scheduler import ScheduleManager
    want = channels.editing_number()
    read_path = Path(channels.config_path('schedule.json', want))
    write_path = (Path(channels.config_write_path('schedule.json', want))
                  if for_write else read_path)
    on_air = want == channels.current_number()
    if on_air and read_path == write_path:
        return scheduler
    m = ScheduleManager(str(read_path))
    m.schedule_path = write_path
    if on_air:
        # The on-air channel's schedule has just forked to a new file. The
        # singleton playout holds is still pointed at the one it inherited, so
        # it would keep airing the pre-fork schedule until the next restart.
        scheduler.schedule_path = write_path
    return m


@app.route('/')
def index():
    """Serve main web UI."""
    from playout.clock_faces import FACES
    cfg = graphics.get_config()
    return render_template(
        'schedule_editor.html',
        clock_faces=[(k, f.label) for k, f in FACES.items()],
        channel_name=cfg.get('channel_name') or 'Example Television',
        channel_short=cfg.get('channel_short') or 'ETV',
    )


# ==================== API Endpoints ====================

def _epg_visible(programs):
    """Drop `epg_hidden` entries — a pre-resolved advert run that fills what
    would otherwise be an unlisted inter-programme gap (see
    schedule_generator._pad_to_nice_start). direct_playout.py reads the
    schedule directly (scheduler.get_day_schedule) and plays these; this
    filter is only for surfaces that DISPLAY the schedule to a person, so
    a listed row still reads as programmes only, matching the pre-existing
    "adverts shouldn't appear as their own row" preference (2026-07-18)."""
    return [p for p in (programs or []) if not p.get('epg_hidden')]


@app.route('/api/schedule', methods=['GET'])
def api_get_schedule():
    """Get current weekly schedule (for the channel this tab is editing).
    A weekday whose next occurrence has a one-off schedule (dated_schedules)
    shows that instead — the panel edits what it shows."""
    sched = _editing_scheduler()
    return jsonify({day: _epg_visible(sched.get_day_schedule(day))
                    for day in sched.schedule.keys()})


@app.route('/api/schedule/<day>', methods=['GET'])
def api_get_day_schedule(day):
    """Get schedule for specific day."""
    schedule = _epg_visible(_editing_scheduler().get_day_schedule(day))
    return jsonify({'day': day, 'programs': schedule})


@app.route('/api/dated-schedules', methods=['GET'])
def api_dated_schedules():
    """One-off dated schedules for the channel being edited, and which
    weekdays they are standing in for this week (for the panel's banner)."""
    import dated_schedules
    sched = _editing_scheduler()
    data = dated_schedules.load(sched._dated_path())
    active = {}
    for day in sched.schedule.keys():
        hit = sched.dated_for(day)
        if hit:
            active[day] = {'date': hit[0].isoformat(), 'label': hit[1].get('label') or ''}
    return jsonify({'dates': {d: {'label': v.get('label') or '', 'slots': len(v.get('programs') or [])}
                              for d, v in sorted(data['dates'].items())},
                    'active': active})


@app.route('/api/special-days', methods=['GET'])
def api_special_days():
    """Saved special days for the channel being edited — each a running order
    and a date rule, recalled every year (special_days.py) — with when each
    next falls and whether that date already has its one-off schedule."""
    import dated_schedules
    import special_days
    sched = _editing_scheduler()
    dpath = dated_schedules.path_beside(sched.schedule_path)
    out = []
    for day_id, e in special_days.load(special_days.path_beside(sched.schedule_path))['days'].items():
        try:
            nd = special_days.next_date(e['rule'])
            nxt, on_air = nd.isoformat(), bool(dated_schedules.get(dpath, nd))
        except Exception:  # noqa: BLE001
            nxt, on_air = None, False
        out.append({'id': day_id, 'name': e.get('name'), 'rule': e.get('rule'),
                    'rule_text': special_days.describe(e.get('rule') or {}),
                    'items': e.get('items') or [], 'auto': bool(e.get('auto')),
                    'next_date': nxt, 'on_air': on_air,
                    'missing': [it['media'] for it in e.get('items') or []
                                if not os.path.exists(it['media'])]})
    out.sort(key=lambda d: d['next_date'] or '9999')
    return jsonify({'days': out, 'lead_days': special_days.AUTO_LEAD_DAYS})


@app.route('/api/special-days', methods=['POST'])
def api_special_day_save():
    """Create or update a saved special day. Body: {id?, name, rule, items, auto}."""
    import special_days
    data = request.json or {}
    try:
        day_id = special_days.upsert(
            special_days.path_beside(_editing_scheduler(for_write=True).schedule_path),
            data.get('id'), data.get('name') or '', data.get('rule') or {},
            data.get('items') or [], bool(data.get('auto')))
    except (ValueError, KeyError, TypeError) as e:
        return jsonify({'error': f'Bad date rule: {e}'}), 400
    return jsonify({'status': 'saved', 'id': day_id})


@app.route('/api/special-days/<day_id>', methods=['DELETE'])
def api_special_day_delete(day_id):
    """Forget a saved special day. A one-off schedule already put on air for
    a date stays until removed from the Schedule tab's banner."""
    import special_days
    ok = special_days.delete(
        special_days.path_beside(_editing_scheduler(for_write=True).schedule_path), day_id)
    return jsonify({'status': 'deleted' if ok else 'none'})


@app.route('/api/special-days/lay-out', methods=['POST'])
def api_special_day_lay_out():
    """Lay a running order out for a date WITHOUT saving it — the builder's
    preview — or, with save=true, put it on air as that date's one-off
    schedule (replacing any there). Body: {name, rule | date, items, save}."""
    import channels
    import dated_builder
    import dated_schedules
    import special_days
    data = request.json or {}
    try:
        if data.get('date'):
            on = datetime.strptime(data['date'], '%Y-%m-%d').date()
        else:
            on = special_days.next_date(special_days.validate_rule(data.get('rule') or {}))
    except (ValueError, KeyError, TypeError) as e:
        return jsonify({'error': f'Bad date: {e}'}), 400
    entry = {'items': special_days.clean_items(data.get('items') or [])}
    if not entry['items']:
        return jsonify({'error': 'Add some programmes first'}), 400
    sched = _editing_scheduler(for_write=bool(data.get('save')))
    with channels.scoped(channels.editing_number()):
        try:
            slots = special_days.build_for(schedule_generator, sched, entry, on)
        except dated_builder.RunningOrderError as e:
            return jsonify({'error': str(e), 'date': on.isoformat()}), 400
    dpath = dated_schedules.path_beside(sched.schedule_path)
    existed = bool(dated_schedules.get(dpath, on))
    if data.get('save'):
        dated_schedules.put(dpath, on, slots, data.get('name') or '')
    return jsonify({'status': 'saved' if data.get('save') else 'preview', 'date': on.isoformat(),
                    'replaces': existed, 'programs': _epg_visible(slots)})


@app.route('/api/dated-schedules/<date_str>', methods=['DELETE'])
def api_dated_schedule_delete(date_str):
    """Drop a one-off date: that day goes back to the regular weekday."""
    import dated_schedules
    try:
        on = datetime.strptime(date_str, '%Y-%m-%d').date()
    except ValueError:
        return jsonify({'error': 'Date must be YYYY-MM-DD'}), 400
    ok = dated_schedules.remove(_editing_scheduler(for_write=True)._dated_path(), on)
    return jsonify({'status': 'removed' if ok else 'none'})


@app.route('/api/dated-schedules/<date_str>/build', methods=['POST'])
def api_dated_schedule_build(date_str):
    """Lay out and save a one-off day from a running order (see dated_builder).
    Body: {label, items: [{media, title, type, at?, no_breaks?}], dry_run?}"""
    import channels
    import dated_builder
    import dated_schedules
    try:
        on = datetime.strptime(date_str, '%Y-%m-%d').date()
    except ValueError:
        return jsonify({'error': 'Date must be YYYY-MM-DD'}), 400
    data = request.json or {}
    items = data.get('items') or []
    missing = [it.get('media') for it in items if not os.path.exists(it.get('media') or '')]
    if missing:
        return jsonify({'error': 'Files not found', 'missing': missing}), 400
    sched = _editing_scheduler(for_write=True)
    with channels.scoped(channels.editing_number()):
        try:
            slots = dated_builder.build(schedule_generator, on, items,
                                        next_open=dated_builder.next_open_for(sched, on))
        except dated_builder.RunningOrderError as e:
            return jsonify({'error': str(e)}), 400
    if not data.get('dry_run'):
        dated_schedules.put(sched._dated_path(), on, slots, data.get('label') or '')
    return jsonify({'status': 'built' if not data.get('dry_run') else 'dry_run',
                    'date': on.isoformat(), 'programs': slots})


@app.route('/api/rundown/gap-fills', methods=['GET'])
def api_rundown_gap_fills():
    """What actually aired in the gaps between two times (?from=&to=, epoch
    seconds), for the Rundown. It used to pull the whole analytics report for
    this — 1,500 events, each with a sidecar read over the NAS, ~4s and 600KB
    on every Rundown load — to keep a handful of rows."""
    import playout_log
    start = request.args.get('from', type=float)
    end = request.args.get('to', type=float)
    if start is None or end is None:
        return jsonify({'error': 'from and to are required'}), 400
    return jsonify({'events': playout_log.events_between(start, end, 'gap fill')})


@app.route('/api/rundown/live', methods=['GET'])
def api_rundown_live():
    """Where the station ACTUALLY is, for the Rundown's "on now" highlight:
    what is on screen, when it started, how far into its file, and the box's
    own clock (the browser's may differ)."""
    now = datetime.now()
    out = {'server_secs': now.hour * 3600 + now.minute * 60 + now.second + now.microsecond / 1e6,
           'server_epoch': time.time()}
    if direct_player is not None:
        out.update(direct_player.live_position())
    return jsonify(out)


@app.route('/api/schedule/<day>/rundown', methods=['GET'])
def api_get_day_rundown(day):
    """A projected element-by-element timeline of the day: each programme, the
    junction sequence before it, and its mid-programme breaks — with predicted
    airtimes/durations and advert counts. Powers the Rundown tab so the operator
    can see what the channel is scheduled to do (junctions/adverts/inserts), not
    just the programme grid."""
    # Disabled slots (Edit Programme -> Disable) never air — direct_playout
    # skips them entirely and lets the normal gap-fill cover the time instead,
    # so the rundown does the same rather than showing a programme that
    # won't actually play.
    slots = [s for s in (_editing_scheduler().get_day_schedule(day) or [])
             if not s.get('disabled')]
    try:
        items = schedule_generator.build_day_rundown(slots)
    except Exception as e:  # noqa: BLE001
        logger.exception("Rundown build failed for %s", day)
        return jsonify({'error': f'Rundown build failed: {e}'}), 500
    return jsonify({'day': day, 'items': items})


@app.route('/api/schedule/next-break-preview', methods=['GET'])
def api_next_break_preview():
    """Read-only PREVIEW of which specific adverts would likely fill the
    VERY NEXT upcoming ad break, for the Rundown tab. Simulated from a copy
    of the live advert rotation (direct_playout.preview_next_break_adverts)
    — never touches real playout state. Deliberately only offered for the
    next break, not the whole day: the real rotation keeps moving underneath
    anything further out, so a prediction for later breaks would just be
    misleading, not useful."""
    target_seconds = float(request.args.get('target_seconds', 150))
    if not direct_player:
        return jsonify({'items': []})
    try:
        items = direct_player.preview_next_break_adverts(target_seconds)
    except Exception as e:  # noqa: BLE001
        logger.exception("Next-break advert preview failed")
        return jsonify({'error': str(e)}), 500
    return jsonify({'items': items})


@app.route('/api/schedule/<day>', methods=['POST'])
def api_update_day_schedule(day):
    """Update schedule for specific day."""
    data = request.json
    # ?weekly=1 (a generated week being accepted) writes the regular week even
    # when this weekday's next occurrence has a one-off schedule.
    weekly = request.args.get('weekly') in ('1', 'true')
    if _editing_scheduler(for_write=True).update_day_schedule(day, data.get('programs', []),
                                                              weekly=weekly):
        return jsonify({'status': 'updated', 'day': day})
    return jsonify({'error': 'Failed to update schedule'}), 400


@app.route('/api/schedule', methods=['POST'])
def api_add_program():
    """Add program to schedule."""
    data = request.json
    day = data.get('day')
    program = data.get('program')

    if not day or not program:
        return jsonify({'error': 'Missing day or program'}), 400

    if _editing_scheduler(for_write=True).add_program(day, program):
        return jsonify({'status': 'added', 'day': day, 'program': program})
    return jsonify({'error': 'Failed to add program'}), 400


@app.route('/api/schedule/<day>/<time>', methods=['DELETE'])
def api_remove_program(day, time):
    """Remove program from schedule."""
    if _editing_scheduler(for_write=True).remove_program(day, time):
        return jsonify({'status': 'removed', 'day': day, 'time': time})
    return jsonify({'error': 'Program not found'}), 404


@app.route('/api/next-programs', methods=['GET'])
def api_next_programs():
    """The next N programmes that will actually air.

    From the engine's running order where there is one. scheduler's own
    get_next_programs reads the CALENDAR day, which is the wrong night between
    midnight and the morning: it answers with today's after-midnight tail, which
    does not air until tomorrow. Kept as the fallback for the web-only dev mode,
    where there is no engine and the calendar day is the best available answer."""
    count = request.args.get('count', 3, type=int)
    programs = direct_player.up_next(count) if direct_player is not None else []
    if not programs:
        programs = scheduler.get_next_programs(count)
    return jsonify({'programs': programs})


_PROG_TYPES_FOR_BREAK = ('programs', 'program', 'programme', 'films', 'film')


@app.route('/api/next-break', methods=['GET'])
def api_next_break():
    """Predicted time of the next commercial break, for the Control Desk
    sidebar countdown — a schedule-time estimate (same basis as the "Up
    Next" countdown and the Rundown tab), not a live query of the engine's
    actual playback position. Three sources, whichever comes first:
      - a mid-programme break point still ahead in the CURRENT slot's
        break_plan, if it has one (exact — this is literally where
        direct_playout will cut to adverts) — the slot-fill case;
      - otherwise, for a natural-length slot with no plan (the common case
        for films), direct_player.predict_break_offsets mirrors the SAME
        real_points/breaks_for_duration/choose_break_times the engine
        itself uses to splice breaks into that file;
      - otherwise the ad run inside the junction leading into the NEXT
        programme, estimated as (next start time - the junction sequence's
        total estimated length) — the ad_break step sits near the front of
        a typical sequence (fade + a brief bumper precede it), so this is a
        reasonable approximation of when adverts actually start, not just
        when the next programme does."""
    now_dt = datetime.now()
    now_secs = (now_dt.hour * 60 + now_dt.minute) * 60 + now_dt.second

    # The BROADCAST running order, through the engine's own resolver — the same
    # thing run() follows. This used to read the CALENDAR day and sort it by
    # time of day, which is the broadcast-day bug in its sixth home: in the
    # small hours what is on air belongs to YESTERDAY's broadcast day, while
    # today's array holds an after-midnight tail that does not air until
    # tomorrow. Reported on air 2026-08-12 at 00:55 — the sidebar said the next
    # ad break was 1:20:00 away with the real one minutes off, because it was
    # reading Wednesday's schedule while Tuesday's tail was on screen.
    slots, cur_idx = [], -1
    if direct_player is not None:
        try:
            slots, cur_idx = direct_player._todays_slots_now_idx()
        except Exception:  # noqa: BLE001
            logger.debug("Running order unavailable for the break estimate", exc_info=True)
            slots = []
    if not slots:
        # No engine (web-only dev mode): the calendar day is the best there is.
        day = datetime.now().strftime('%A').lower()
        slots = sorted([s for s in (scheduler.get_day_schedule(day) or []) if not s.get('disabled')],
                       key=lambda s: schedule_generator._time_to_minutes(s.get('time', '00:00')))
        cur_idx = -1
        for i, s in enumerate(slots):
            if schedule_generator._time_to_minutes(s.get('time', '00:00')) * 60 <= now_secs:
                cur_idx = i
    if not slots:
        return jsonify({'seconds_until': None})
    if cur_idx < 0:
        # Before the first slot of the running order has started. There is no
        # current programme to find a mid-programme break in, but the junction
        # into that first slot is still a real answer.
        cur_idx = 0

    cur = slots[cur_idx]
    cur_start = schedule_generator._time_to_minutes(cur.get('time', '00:00')) * 60
    if cur_start > now_secs:
        # This slot started BEFORE midnight and we are in its tail, so its
        # offsets are measured from yesterday.
        cur_start -= 86400
    bp = cur.get('break_plan')
    if bp:
        offsets = sorted(float(b.get('at', 0)) for b in bp)
    elif (direct_player and cur.get('type') in _PROG_TYPES_FOR_BREAK and not cur.get('no_breaks')):
        media = cur.get('media') or cur.get('path')
        offsets = direct_player.predict_break_offsets(media, media) if media else []
    else:
        offsets = []
    # An estimated break time that's already passed isn't "coming up" — if
    # it's recent enough to plausibly be the break actually running right now
    # (adverts are capped at 6 min, see scheduling_gapfill's cap, + slack for
    # the junction either side of it), say so explicitly via kind='now'
    # rather than clamping to 0 and leaving the UI showing a countdown frozen
    # at 00:00 until the next slot boundary happens to clear it (the "next ad
    # break" sidebar sometimes showing a stuck 0000 was exactly this).
    _ON_NOW_WINDOW_SECONDS = 480
    most_recent_past = None
    for at in offsets:
        break_secs = cur_start + at
        if break_secs > now_secs:
            return jsonify({'seconds_until': break_secs - now_secs, 'kind': 'mid-programme'})
        most_recent_past = break_secs
    if most_recent_past is not None and now_secs - most_recent_past < _ON_NOW_WINDOW_SECONDS:
        # Once inside the break there's no scheduled "resume" slot to point
        # at (we're still mid-programme, not moving to a new one) — estimate
        # off the configured break length instead, so the UI can switch from
        # "counting down to the break" to "counting down to the programme
        # coming back", which is what's actually useful once you're in it.
        from playout.advert_planner import load_advert_rules
        break_len = float(load_advert_rules().get('break_target_seconds', 360))
        resume_secs_until = max(0.0, (most_recent_past + break_len) - now_secs)
        return jsonify({'seconds_until': 0, 'kind': 'now', 'resume_seconds_until': resume_secs_until})

    nxt = slots[cur_idx + 1] if cur_idx + 1 < len(slots) else None
    if nxt and nxt.get('type') in _PROG_TYPES_FOR_BREAK and not nxt.get('no_breaks'):
        nxt_start_min = schedule_generator._time_to_minutes(nxt.get('time', '00:00'))
        nxt_start = nxt_start_min * 60
        if nxt_start <= now_secs:
            nxt_start += 86400   # wrapped past midnight
        break_at = nxt_start - schedule_generator._junction_sequence_seconds(nxt_start_min)
        secs_until = break_at - now_secs
        if secs_until <= 0:
            # In this branch "resume" means the next programme's own start —
            # known exactly, unlike the mid-programme estimate above.
            return jsonify({'seconds_until': 0, 'kind': 'now', 'resume_seconds_until': max(0.0, nxt_start - now_secs)})
        return jsonify({'seconds_until': secs_until, 'kind': 'junction'})

    return jsonify({'seconds_until': None})


@app.route('/api/media-sources', methods=['GET'])
def api_get_media_sources():
    """Get all media sources and their content."""
    all_media = media_scanner.scan_all()
    return jsonify(all_media)


@app.route('/api/media-sources/rescan', methods=['POST'])
def api_rescan_media():
    """Force a fresh scan of all sources (bypasses the disk cache)."""
    media_scanner.media_cache.clear()
    all_media = media_scanner.scan_all(force=True)
    counts = {name: len(items) for name, items in all_media.items()}
    # Newly-added idents/bumpers/adverts may have no audio track; build their
    # silenced remuxes now, in the background, so the first junction to reach
    # one isn't the thing that builds it. See prewarm_silent_audio.
    if direct_player is not None:
        direct_player.prewarm_silent_audio()
    return jsonify({'status': 'rescanned', 'counts': counts})


def _look_for_arrivals(folder):
    """Something has been downloaded into `folder`: look again at the source it
    is in (the innermost, where one holds another), so it can be scheduled."""
    import metadata_store as _ms
    found = _ms.find_source_for_path(media_scanner.sources, str(Path(folder) / 'x'))
    if not found:
        return                                  # staging, or somewhere the library does not go
    name = found[0]
    media_scanner.scan_source(name, force=True)
    if direct_player is not None:
        direct_player.prewarm_silent_audio(source_name=name)


@app.route('/api/media-sources/<source_name>/rescan', methods=['POST'])
def api_rescan_one_source(source_name):
    """Force a fresh scan of just ONE source — much quicker than rescanning
    everything when you've only added files to a single folder."""
    if source_name not in media_scanner.sources:
        return jsonify({'error': f'Source not found: {source_name}'}), 404
    media_scanner.media_cache.pop(source_name, None)
    items = media_scanner.scan_source(source_name, force=True)
    if direct_player is not None:
        direct_player.prewarm_silent_audio(source_name=source_name)
    return jsonify({'status': 'rescanned', 'source': source_name, 'count': len(items)})


@app.route('/api/media-sources/config', methods=['GET'])
def api_get_media_source_configs():
    """Get source configurations (path/type/flags) plus a file count each.

    EVERY source, always — this is the box's own configuration and the Media
    Sources tab has to be able to edit a source whatever channel is being
    looked at. Each carries `in_lineup` for the channel being edited, so the
    LIBRARY can show only what that channel programmes without this endpoint
    having to lie to the settings panel about what exists."""
    import channels
    import default_station
    out = []
    for name, cfg in media_scanner.sources.items():
        item = dict(cfg)
        item['file_count'] = media_scanner.get_source_media_count(name)
        item['in_lineup'] = channels.allows_source(name)
        item['stand_in'] = default_station.is_stand_in(cfg)
        item['lineup_folders'] = list(channels.folders_for().get(name) or [])
        out.append(item)
    return jsonify({'sources': out})


@app.route('/api/media-sources/<source_name>', methods=['GET'])
def api_get_source_media(source_name):
    """Get media from specific source."""
    media = media_scanner.scan_source(source_name)
    return jsonify({'source': source_name, 'media': media})


# Sidecar fields the browser never reads, left out of item LISTINGS. The full
# break-detection output alone was 11.7 MB of the 18 MB of sidecars in `films`,
# shipped every time that source was opened in the Library. Listings only: the
# per-file GET and every server-side reader still get the whole sidecar, and
# edits are merged into the sidecar (metadata_store.update), so a field left
# out here is never lost by saving an item.
_LISTING_SKIP_META = ('break_points_detail',)


def _for_listing(items):
    out = []
    for it in items or []:
        meta = it.get('metadata')
        if isinstance(meta, dict) and any(k in meta for k in _LISTING_SKIP_META):
            it = {**it, 'metadata': {k: v for k, v in meta.items() if k not in _LISTING_SKIP_META}}
        out.append(it)
    return out


@app.route('/api/media-sources/<source_name>/items', methods=['GET'])
def api_get_source_items_with_metadata(source_name):
    """Files in a source joined with their metadata sidecar (rating, tags,
    watershed, etc). Powers the directory-browser table. Creates sidecars with
    defaults for any file that doesn't have one yet.

    Narrowed to the folders THIS CHANNEL programmes from — a channel that takes
    two folders of a source has no use for the other four hundred files in it,
    and showing them made the library look identical on every station. `?all=1`
    for the whole source, which is what library MAINTENANCE wants: enrichment,
    subtitles, thumbnails and downloads have always worked across everything
    whatever is on air (see channels.sources_for) and none of them come through
    here."""
    import channels
    if source_name not in media_scanner.sources:
        return jsonify({'error': f'Source not found: {source_name}'}), 404
    items = media_scanner.get_items_with_metadata(source_name)
    total = len(items or [])
    show_all = request.args.get('all') in ('1', 'true', 'yes')
    if not show_all:
        items = channels.filter_items(items, media_scanner.sources)
    return jsonify({'source': source_name, 'items': _for_listing(items),
                    'total_in_source': total,
                    'hidden_off_lineup': total - len(items or []),
                    'showing_all': show_all,
                    'in_lineup': channels.allows_source(source_name)})


@app.route('/api/tags', methods=['GET'])
def api_tags():
    """Aggregate tags across EVERY source with per-tag item counts — powers the
    Library tag browser. Canonical categories (tag_taxonomy) are always listed,
    even at count 0, so the taxonomy is discoverable; bespoke tags follow,
    busiest first. Tags are canonicalised on read too, so a library enriched
    before normalization still aggregates cleanly."""
    import tag_taxonomy
    from collections import defaultdict
    counts: dict = defaultdict(int)
    srcs: dict = defaultdict(set)
    total = tagged = 0
    for name in media_scanner.sources:
        try:
            items = media_scanner.get_items_with_metadata(name)
        except Exception:  # noqa: BLE001
            continue
        for it in items:
            total += 1
            tags = tag_taxonomy.normalize_tags((it.get('metadata') or {}).get('tags') or [])
            if tags:
                tagged += 1
            for t in tags:
                counts[t] += 1
                srcs[t].add(name)
    canon = tag_taxonomy.canonical_categories()
    canon_set = set(canon)
    out = [{'tag': t, 'count': counts.get(t, 0), 'canonical': True,
            'sources': sorted(srcs.get(t, []))} for t in canon]
    out += [{'tag': t, 'count': counts[t], 'canonical': False, 'sources': sorted(srcs[t])}
            for t in sorted(counts, key=lambda k: (-counts[k], k)) if t not in canon_set]
    return jsonify({'tags': out, 'categories': canon,
                    'total_items': total, 'total_tagged': tagged})


@app.route('/api/library/by-tag', methods=['GET'])
def api_library_by_tag():
    """Every item across all sources carrying `tag` (canonicalised match) — the
    cross-source 'show me all comedy' listing."""
    import tag_taxonomy
    want = tag_taxonomy.normalize(request.args.get('tag', ''))
    if not want:
        return jsonify({'error': 'missing tag'}), 400
    items = []
    for name in media_scanner.sources:
        try:
            for it in media_scanner.get_items_with_metadata(name):
                tags = tag_taxonomy.normalize_tags((it.get('metadata') or {}).get('tags') or [])
                if want in tags:
                    items.append({**it, 'source': name})
        except Exception:  # noqa: BLE001
            continue
    items.sort(key=lambda it: ((it.get('metadata') or {}).get('title') or it.get('filename') or '').lower())
    return jsonify({'tag': want, 'count': len(items), 'items': _for_listing(items)})


# Sidecar index for the cross-source search, cached briefly. Rebuilding it per
# keystroke cost ~1.5s of local reads on top of the scan; a search box needs to
# answer faster than that. Short TTL so an edit shows up in the next search
# rather than needing a restart.
_LIB_INDEX = {'at': 0.0, 'index': None}
_LIB_INDEX_TTL = 60.0


def _library_search_index():
    import json as _json
    if _LIB_INDEX['index'] is not None and time.time() - _LIB_INDEX['at'] < _LIB_INDEX_TTL:
        return _LIB_INDEX['index']
    index = {}
    for name in media_scanner.sources:
        base = Path('metadata') / name
        if not base.exists():
            continue
        for sc in base.rglob('*.json'):
            try:
                rel = str(sc.relative_to(base))
                if rel.endswith('.json'):
                    rel = rel[:-5]
                index[(name, rel)] = _json.loads(sc.read_text())
            except Exception:  # noqa: BLE001 — a bad sidecar isn't the search's problem
                continue
    _LIB_INDEX.update(at=time.time(), index=index)
    return index


@app.route('/api/library/search', methods=['GET'])
def api_library_search():
    """Every item across ALL sources matching `q` — the Library's search box
    when it isn't confined to the open source tab.

    Matches the same three fields the in-tab filter does (title, filename,
    tags) so widening the search never returns fewer results for a term than
    the tab already showed. Every space-separated word must match somewhere in
    the item, which is what makes "tom jerry 1945" useful across a library
    where the word order in filenames is anyone's guess.

    Capped: a term like "a" matches most of a 2,000-file library, and shipping
    all of it helps nobody. The count returned is the true total so the UI can
    say how much it is not showing."""
    import json as _json
    import os as _os
    import tag_taxonomy
    q = (request.args.get('q') or '').strip().lower()
    if not q:
        return jsonify({'error': 'missing q'}), 400
    words = [w for w in q.split() if w]
    limit = min(request.args.get('limit', 500, type=int) or 500, 2000)
    # ?types=program,film — only those kinds (the Special day editor wants
    # programmes and films; "christmas" otherwise fills the cap with adverts).
    types = {t for t in (request.args.get('types') or '').split(',') if t}

    # Sidecars are indexed by ONE local walk per source, keyed by the path they
    # sit at under metadata/<source>/. Two slower routes were measured first and
    # both are wrong here:
    #   get_items_with_metadata() goes through ensure_for_list, which CREATES a
    #   sidecar for every item lacking one — a search must never write to the
    #   library, and that meant ~2000 writes and a request that never returned;
    #   metadata_store.load() per item calls Path(...).resolve() on a media
    #   path, which is a network round trip on a CIFS share: 90 seconds for
    #   2024 items.
    # Walking the local metadata tree and matching on a relpath (pure string,
    # no I/O) does the same job in about 1.5s.
    index = _library_search_index()

    items = []
    for name, source in media_scanner.sources.items():
        try:
            root = source['path']
            for it in media_scanner.scan_source(name):
                if types and it.get('type') not in types:
                    continue
                meta = index.get((name, _os.path.relpath(it['path'], root))) or {}
                hay = ' '.join([
                    str(meta.get('title') or ''),
                    str(it.get('filename') or ''),
                    # The folder a file sits in is how a lot of libraries are
                    # organised — "corrie", "Childrens" — and searching for it
                    # found nothing when only the filename was matched.
                    _os.path.basename(_os.path.dirname(it.get('path') or '')),
                    str(meta.get('series') or ''),
                    ' '.join(tag_taxonomy.normalize_tags(meta.get('tags') or [])),
                ]).lower()
                if all(w in hay for w in words):
                    items.append({**it, 'metadata': meta, 'source': name})
        except Exception:  # noqa: BLE001 — one unreadable source isn't the rest
            continue
    items.sort(key=lambda it: ((it.get('metadata') or {}).get('title') or it.get('filename') or '').lower())
    total = len(items)
    return jsonify({'q': q, 'count': total, 'shown': min(total, limit),
                    'truncated': total > limit, 'items': _for_listing(items[:limit])})


@app.route('/api/metadata/<source_name>', methods=['GET'])
def api_get_item_metadata(source_name):
    """Get metadata for a single file: ?path=<absolute file path>."""
    path = request.args.get('path', '')
    source = media_scanner.sources.get(source_name)
    if not source or not path:
        return jsonify({'error': 'Unknown source or missing path'}), 400
    meta = metadata_store.load(source_name, source['path'], path)
    if meta is None:
        return jsonify({'error': 'No metadata for that file (scan it first)'}), 404
    return jsonify(meta)


@app.route('/api/metadata/<source_name>', methods=['POST'])
def api_update_item_metadata(source_name):
    """Update metadata for a single file. Body: {path, ...fields to merge}."""
    data = request.json or {}
    path = data.pop('path', None)
    source = media_scanner.sources.get(source_name)
    if not source or not path:
        return jsonify({'error': 'Unknown source or missing path'}), 400
    if 'disabled' in data:
        # When and from where, for the Switched off review list. Switching
        # back on clears both.
        if data.get('disabled'):
            data.setdefault('disabled_at', datetime.now().isoformat(timespec='seconds'))
            data.setdefault('disabled_via', 'panel')
        else:
            data['disabled_at'] = None
            data['disabled_via'] = None
    updated = metadata_store.update(source_name, source['path'], path, data)
    if 'disabled' in data:   # a title/tag edit can't change the disabled set
        media_scanner.invalidate_disabled(source_name)
    return jsonify(updated)


@app.route('/api/media/details', methods=['GET'])
def api_media_details():
    """The Edit window's header facts, audio tracks and airing history for one
    file. Query: {source, path}."""
    source = media_scanner.sources.get(request.args.get('source'))
    path = request.args.get('path')
    if not source or not path or not _item_under_source(source, path):
        return jsonify({'error': 'Unknown source or path'}), 400
    import media_details
    out = {'probe': media_details.probe(path)}
    try:
        out['history'] = media_details.history(path)
    except Exception as e:  # noqa: BLE001
        logger.warning("Media history failed for %s: %s", path, e)
        out['history'] = {'aired': [], 'upcoming': []}
    return jsonify(out)


def _item_under_source(source, path):
    """Resolve+validate that `path` really sits inside the source's folder
    (guards the delete/move file ops against path traversal). Returns the
    real path or None."""
    import os
    root = os.path.realpath(source['path'])
    target = os.path.realpath(path)
    if target == root or target.startswith(root + os.sep):
        return target
    return None


@app.route('/api/media/delete', methods=['POST'])
def api_media_delete():
    """Delete a media file (and its metadata sidecar) from the library. Body:
    {source, path}. The path must sit inside the named source's folder."""
    import os
    data = request.json or {}
    source_name, path = data.get('source'), data.get('path')
    source = media_scanner.sources.get(source_name)
    if not source or not path:
        return jsonify({'error': 'Unknown source or missing path'}), 400
    target = _item_under_source(source, path)
    if not target:
        return jsonify({'error': 'Path is not inside that source'}), 400
    if not os.path.isfile(target):
        return jsonify({'error': 'File not found'}), 404
    try:
        os.remove(target)
        metadata_store.delete(source_name, source['path'], path)
        try:   # a deleted file must leave the VT clock review queue at once
            import break_detection
            break_detection.invalidate_leader_queue()
        except Exception:  # noqa: BLE001
            pass
        media_scanner.scan_source(source_name, force=True)
        media_scanner.invalidate_disabled(source_name)
        return jsonify({'status': 'deleted'})
    except Exception as e:  # noqa: BLE001
        logger.error("Delete failed for %s: %s", path, e)
        return jsonify({'error': str(e)}), 500


@app.route('/api/media/move', methods=['POST'])
def api_media_move():
    """Move a media file, carrying its metadata. Body: {source, path,
    target_source} to move into another CONFIGURED source's folder (as
    before), or {source, path, target_path} to move to ANY folder (e.g. one
    picked via the Browse… folder picker, or a brand-new one created with
    /api/browse-directories/mkdir) — not just the fixed source list. If
    target_path happens to fall inside an existing source's tree, the move is
    still attributed to that source (metadata carries over, it gets
    rescanned) exactly as if picked from the dropdown; otherwise the file is
    moved there directly and its old metadata sidecar is dropped (nothing
    scans an unregistered folder, so there'd be nowhere to carry it to)."""
    import os, shutil
    data = request.json or {}
    source_name, path = data.get('source'), data.get('path')
    tgt_name = data.get('target_source')
    target_path = data.get('target_path')
    source = media_scanner.sources.get(source_name)
    if not source or not path:
        return jsonify({'error': 'Unknown source or missing path'}), 400
    target = _item_under_source(source, path)
    if not target:
        return jsonify({'error': 'Path is not inside that source'}), 400
    if not os.path.isfile(target):
        return jsonify({'error': 'File not found'}), 404

    if target_path:
        dest_dir = os.path.realpath(target_path)
        tgt_name = None
        for name, s in media_scanner.sources.items():
            try:
                s_root = os.path.realpath(s['path'])
                if os.path.commonpath([dest_dir, s_root]) == s_root:
                    tgt_name = name
                    break
            except ValueError:
                continue
    else:
        tgt = media_scanner.sources.get(tgt_name)
        if not tgt:
            return jsonify({'error': 'Unknown target source'}), 400
        if tgt_name == source_name:
            return jsonify({'error': 'Already in that source'}), 400
        dest_dir = os.path.realpath(tgt['path'])

    dest = os.path.join(dest_dir, os.path.basename(target))
    if os.path.exists(dest):
        return jsonify({'error': 'A file with that name already exists in the target'}), 409
    try:
        os.makedirs(dest_dir, exist_ok=True)
        shutil.move(target, dest)
        # Carry the metadata (tags/rating/etc.) across when the destination is
        # a known source, then drop the old sidecar either way.
        old_meta = metadata_store.load(source_name, source['path'], path)
        if old_meta and tgt_name:
            tgt = media_scanner.sources[tgt_name]
            metadata_store.update(tgt_name, tgt['path'], dest, old_meta)
        metadata_store.delete(source_name, source['path'], path)
        media_scanner.scan_source(source_name, force=True)
        media_scanner.invalidate_disabled(source_name)
        if tgt_name:
            media_scanner.scan_source(tgt_name, force=True)
            media_scanner.invalidate_disabled(tgt_name)
        return jsonify({'status': 'moved', 'dest': dest, 'target_source': tgt_name})
    except Exception as e:  # noqa: BLE001
        logger.error("Move failed for %s: %s", path, e)
        return jsonify({'error': str(e)}), 500


@app.route('/api/media/bulk-tag', methods=['POST'])
def api_media_bulk_tag():
    """Tag (or untag) every episode of a series at once — e.g. tag all of a
    kids' show 'children' so a daypart/recurring-slot rule can restrict it to a
    timeslot. Body: {source, series, tags: [...] | "a, b", mode: 'add'|'remove'}.
    Matches items whose series (sidecar field, else parsed from the filename)
    equals `series` case-insensitively."""
    from series_info import parse_episode_info
    data = request.json or {}
    source_name = data.get('source')
    series = (data.get('series') or '').strip()
    mode = data.get('mode', 'add')
    tags = data.get('tags') or []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(',') if t.strip()]
    source = media_scanner.sources.get(source_name)
    if not source or not series or not tags:
        return jsonify({'error': 'Need source, series and at least one tag'}), 400

    want = series.lower()
    tags_l = {t.lower() for t in tags}
    items = media_scanner.get_items_with_metadata(source_name)
    updated = 0
    for it in items:
        meta = it.get('metadata') or {}
        s = meta.get('series')
        if not s:
            info = parse_episode_info(it.get('filename', ''), it.get('path')) or {}
            s = info.get('series')
        if not s or s.strip().lower() != want:
            continue
        existing = list(meta.get('tags') or [])
        if mode == 'remove':
            new_tags = [t for t in existing if t.lower() not in tags_l]
        else:
            new_tags = existing + [t for t in tags if t.lower() not in {e.lower() for e in existing}]
        if new_tags != existing:
            metadata_store.update(source_name, source['path'], it['path'], {'tags': new_tags})
            updated += 1
    media_scanner.invalidate_disabled(source_name)
    return jsonify({'status': 'ok', 'series': series, 'mode': mode, 'tags': tags, 'updated': updated})


@app.route('/api/media/backfill-series', methods=['POST'])
def api_backfill_series():
    """Re-run series/season/episode detection (series_info.parse_episode_info)
    for every item in `source` whose sidecar doesn't have a series yet —
    fixes sidecars that were created before detection existed, or before a
    filename pattern it now handles was supported (metadata sidecars are
    never auto-overwritten, so a stale null sticks forever otherwise). Never
    touches an item that already has a series set. Body: {source}."""
    from series_info import parse_episode_info
    data = request.json or {}
    source_name = data.get('source')
    source = media_scanner.sources.get(source_name)
    if not source:
        return jsonify({'error': 'Unknown source'}), 400
    items = media_scanner.get_items_with_metadata(source_name)
    updated = 0
    for it in items:
        meta = it.get('metadata') or {}
        if meta.get('series'):
            continue
        info = parse_episode_info(it.get('filename', ''), it.get('path'))
        if not info or not info.get('series'):
            continue
        metadata_store.update(source_name, source['path'], it['path'], {
            'series': info.get('series'),
            'season': info.get('season'),
            'episode': info.get('episode'),
        })
        updated += 1
    media_scanner.invalidate_disabled(source_name)
    return jsonify({'status': 'ok', 'checked': len(items), 'updated': updated})


@app.route('/api/media/suggest-splits', methods=['POST'])
def api_media_suggest_splits():
    """Candidate split points for a combined file (black+silence boundaries).
    Body: {source, path}. Returns {duration, points:[seconds]}."""
    import media_editor
    data = request.json or {}
    source = media_scanner.sources.get(data.get('source'))
    path = data.get('path')
    if not source or not path:
        return jsonify({'error': 'Unknown source or missing path'}), 400
    if not _item_under_source(source, path):
        return jsonify({'error': 'Path is not inside that source'}), 400
    return jsonify(media_editor.suggest_split_points(path))


@app.route('/api/media/find', methods=['GET'])
def api_media_find():
    """Locate a library item by its absolute path, across every source —
    so the Rundown can open an entry's Library details without already
    knowing which source it came from (its advert lists are just paths).
    Query: path. Returns {source, item} or 404."""
    path = request.args.get('path')
    if not path:
        return jsonify({'error': 'missing path'}), 400
    for name, source in media_scanner.sources.items():
        if not _item_under_source(source, path):
            continue
        for item in media_scanner.get_items_with_metadata(name):
            if item.get('path') == path:
                out = dict(item)
                out['source'] = name
                return jsonify({'source': name, 'item': out})
    return jsonify({'error': 'not in any media source'}), 404


@app.route('/api/media/frame', methods=['GET'])
def api_media_frame():
    """One JPEG frame `t` seconds into a library file, for the split/trim
    timeline's filmstrip. Query: source, path, t, w. Cached on disk by
    media_editor.frame_at, so scrolling/zooming the timeline re-serves hits
    rather than re-running ffmpeg."""
    import media_editor
    source = media_scanner.sources.get(request.args.get('source'))
    path = request.args.get('path')
    if not source or not path:
        return jsonify({'error': 'Unknown source or missing path'}), 400
    if not _item_under_source(source, path):
        return jsonify({'error': 'Path is not inside that source'}), 400
    try:
        t = float(request.args.get('t') or 0)
        w = int(request.args.get('w') or 160)
    except (TypeError, ValueError):
        return jsonify({'error': 't and w must be numbers'}), 400
    frame = media_editor.frame_at(path, t, w)
    if not frame:
        return jsonify({'error': 'Could not extract a frame there'}), 404
    # Cached by (size, mtime, t, w), so the bytes for a given URL never change.
    resp = send_file(str(frame), mimetype='image/jpeg')
    resp.headers['Cache-Control'] = 'public, max-age=86400'
    return resp


@app.route('/api/media/split', methods=['POST'])
def api_media_split():
    """Split a file into consecutive segments at the given cut times. Body:
    {source, path, times:[seconds,...]}. New files land beside the original,
    which is left in place unless `delete_original`. Done in the background."""
    data = request.json or {}
    source_name = data.get('source')
    source = media_scanner.sources.get(source_name)
    path = data.get('path')
    times = data.get('times') or []
    if not source or not path:
        return jsonify({'error': 'Unknown source or missing path'}), 400
    if not _item_under_source(source, path):
        return jsonify({'error': 'Path is not inside that source'}), 400
    if not any(isinstance(t, (int, float)) and t > 0 for t in times):
        return jsonify({'error': 'Set at least one split point'}), 400
    return _start_cut('split', source_name, path, times=times, delete_original=bool(data.get('delete_original')))


def _start_cut(kind, source_name, path, after=lambda result: None, **options):
    """Queue a split or trim and answer at once: 202 and the job. The page follows
    it at /api/media/edit-jobs, and need not stay open."""
    import media_editor

    def finished(result):
        after(result)
        media_scanner.scan_source(source_name, force=True)
    try:
        return jsonify({'status': 'started', 'job': media_editor.start(kind, path, finished, **options)}), 202
    except ValueError as e:
        return jsonify({'error': str(e)}), 409


@app.route('/api/media/edit-jobs', methods=['GET'])
def api_media_edit_jobs():
    """Splits and trims waiting, running and lately finished."""
    import media_editor
    return jsonify({'jobs': media_editor.jobs()})


@app.route('/api/media/trim', methods=['POST'])
def api_media_trim():
    """Keep only the [start, end] span of a file, as a trimmed copy beside the
    original or, with `replace_original`, in its place. Body: {source, path, start,
    end}. Done in the background."""
    data = request.json or {}
    source_name = data.get('source')
    source = media_scanner.sources.get(source_name)
    path = data.get('path')
    if not source or not path:
        return jsonify({'error': 'Unknown source or missing path'}), 400
    if not _item_under_source(source, path):
        return jsonify({'error': 'Path is not inside that source'}), 400
    start, end = data.get('start') or 0, data.get('end')
    try:
        start, end = float(start), None if end in (None, '') else float(end)
    except (TypeError, ValueError):
        return jsonify({'error': 'Start and end must be numbers of seconds'}), 400
    if start <= 0 and end is None:
        return jsonify({'error': 'That keeps the whole file. Set where it should start or end first'}), 400

    def after(result):
        # Say plainly what happens next, because it is not what "replace" reads
        # like: the showing on screen finishes from the file it already has
        # open, and the trimmed version starts being used from the next one.
        if result.get('replaced') and _file_is_on_air(path):
            result['on_air'] = True
            result['note'] = ("That file is on air. The showing in progress finishes from the "
                              "old copy and the trimmed version airs from its next showing. If "
                              "the programme has an ad break left, it ends at that break rather "
                              "than resuming into content that has moved.")
    return _start_cut('trim', source_name, path, after, start=start, end=end,
                      delete_original=bool(data.get('delete_original')), replace_original=bool(data.get('replace_original')))


def _file_is_on_air(path: str) -> bool:
    """Is `path` the file transmission is playing, or about to reload?

    Two answers, because a programme is not always the thing on SCREEN: during
    a mid-programme ad break mpv is showing a spot, and the programme's own
    file is what it reloads when the break ends. Both count as in use.

    Never raises and never blocks — this only decides how a message is worded,
    and it runs on a web request while playout owns the picture."""
    try:
        target = os.path.abspath(path)
        engine = direct_player
        if engine is None:
            return False
        if getattr(engine.mpv, 'last_file', None) == target:
            return True
        slots, idx = engine._todays_slots_now_idx()
        slot = engine._current_programme_slot(slots, idx) if idx >= 0 else None
        current = (slot or {}).get('media') or (slot or {}).get('path')
        return bool(current) and os.path.abspath(current) == target
    except Exception:  # noqa: BLE001 — a wording detail, never a reason to fail a trim
        logger.debug("Could not tell whether %r is on air", path, exc_info=True)
        return False


@app.route('/api/metadata/<source_name>/thumbnail', methods=['POST'])
def api_generate_thumbnail(source_name):
    """Generate (or regenerate) a thumbnail for one file. Body: {path}."""
    data = request.json or {}
    path = data.get('path')
    force = bool(data.get('force'))
    source = media_scanner.sources.get(source_name)
    if not source or not path:
        return jsonify({'error': 'Unknown source or missing path'}), 400
    rel = metadata_store.ensure_thumbnail(source_name, source['path'], path, force=force)
    if not rel:
        return jsonify({'error': 'Thumbnail generation failed'}), 500
    return jsonify({'thumbnail': rel})


# ==================== Multi-episode files ====================
# One recording holding several episodes. See episode_markers for the model
# and why the windows are stored rather than the file being split.

# One detection at a time, station-wide: the scan decodes a whole file, and
# running several against the same NAS would take the throughput the live
# picture needs. The queue is the operator's, not a work queue.
_episode_scan = {"running": None}


@app.route('/api/episodes/pending', methods=['GET'])
def api_episodes_pending():
    """Files waiting for a scan or a review, and the counts for the badge.
    Reads the sidecar mirror, so it answers with the shares unplugged.

    `?windows=1` includes each proposal's episode windows — asked for by the
    review panel, not by the badge poll that runs every few seconds."""
    import episode_markers
    windows = request.args.get('windows') in ('1', 'true', 'yes')
    return jsonify({'pending': episode_markers.pending_reviews(include_windows=windows),
                    'counts': episode_markers.pending_count(),
                    'scanning': _episode_scan.get("running")})


@app.route('/api/episodes/mark', methods=['POST'])
def api_episodes_mark():
    """Flag a file as multi-episode. Body: {source, path, expected_minutes}."""
    data = request.json or {}
    source = media_scanner.sources.get(data.get('source'))
    path, mins = data.get('path'), data.get('expected_minutes')
    if not source or not path:
        return jsonify({'error': 'Unknown source or missing path'}), 400
    try:
        mins = float(mins)
        if mins <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify({'error': 'An approximate episode length in minutes is required'}), 400
    block = metadata_store.mark_multi_episode(data['source'], source['path'], path, mins)
    return jsonify({'status': 'marked', 'multi_episode': block})


@app.route('/api/episodes/detect', methods=['POST'])
def api_episodes_detect():
    """Scan one marked file for its joins and save a PROPOSAL for review.

    Runs in the background: a full decode takes minutes, and holding the
    request open for it would time out the browser and tell the operator
    nothing. Progress is reported through /api/episodes/pending."""
    import threading
    data = request.json or {}
    source = media_scanner.sources.get(data.get('source'))
    path = data.get('path')
    if not source or not path:
        return jsonify({'error': 'Unknown source or missing path'}), 400
    if _episode_scan.get("running"):
        return jsonify({'error': f'Already scanning {Path(_episode_scan["running"]).name} — '
                                 'one at a time, so this cannot take the CPU the picture needs'}), 409
    meta = metadata_store.load(data['source'], source['path'], path) or {}
    mins = ((meta.get('multi_episode') or {}).get('expected_minutes')
            or data.get('expected_minutes'))
    if not mins:
        return jsonify({'error': 'Mark it as multi-episode first, with an episode length'}), 400

    def _work():
        import duration_cache
        import episode_markers
        from break_detection import detect_breaks, detect_crossfades
        try:
            duration = duration_cache.get_duration(path, raw=True) or 0.0
            cfg = enrichment.load_config() if hasattr(enrichment, 'load_config') else {}
            candidates = detect_breaks(
                path,
                timeout=max(1800, int(duration * 2)) if duration else 1800,
                threads=cfg.get('break_scan_threads'),
                nice=cfg.get('break_scan_nice'),
            )
            # Episodes joined by a crossfade leave no black or silence at all;
            # a second, tiny-picture pass finds those joins (break_detection).
            xfades = detect_crossfades(
                path,
                timeout=max(1800, int(duration * 2)) if duration else 1800,
                threads=cfg.get('break_scan_threads'),
                nice=cfg.get('break_scan_nice'),
            ) or []
            candidates = sorted((candidates or []) + xfades, key=lambda c: c['time'])
            episodes = episode_markers.propose_episodes(
                duration, float(mins), candidates or [],
                title_stem=(meta.get('title') or Path(path).stem))
            if episodes:
                metadata_store.save_episode_proposal(
                    data['source'], source['path'], path, episodes)
                episode_markers.invalidate()
                logger.info("Episode detection on %s: %d episode(s) proposed from %d candidate "
                            "break(s) — awaiting review", Path(path).name, len(episodes),
                            len(candidates or []))
            else:
                logger.warning("Episode detection on %s produced nothing to propose",
                               Path(path).name)
        except Exception:  # noqa: BLE001
            logger.exception("Episode detection failed for %s", path)
        finally:
            _episode_scan["running"] = None

    _episode_scan["running"] = path
    threading.Thread(target=_work, daemon=True, name="episode-detect").start()
    return jsonify({'status': 'scanning'})


@app.route('/api/episodes/confirm', methods=['POST'])
def api_episodes_confirm():
    """Approve the windows, optionally with the operator's edits.
    Body: {source, path, episodes?}. Refuses an invalid set."""
    data = request.json or {}
    source = media_scanner.sources.get(data.get('source'))
    path = data.get('path')
    if not source or not path:
        return jsonify({'error': 'Unknown source or missing path'}), 400
    import duration_cache
    problems = metadata_store.confirm_episodes(
        data['source'], source['path'], path, data.get('episodes'),
        duration=duration_cache.get_duration(path, raw=True))
    if problems:
        return jsonify({'error': 'Not confirmed', 'problems': problems}), 400
    return jsonify({'status': 'confirmed'})


@app.route('/api/episodes/clear', methods=['POST'])
def api_episodes_clear():
    """Back to an ordinary single file."""
    data = request.json or {}
    source = media_scanner.sources.get(data.get('source'))
    path = data.get('path')
    if not source or not path:
        return jsonify({'error': 'Unknown source or missing path'}), 400
    metadata_store.clear_multi_episode(data['source'], source['path'], path)
    return jsonify({'status': 'cleared'})


# --- technical leaders: the VT clock on the front of an off-air recording ----
# Detection is a SUGGESTION and nothing below ever trims on its own say-so.
# break_detection.detect_leader cannot tell a VT clock from a film's silent
# distributor card — the two produce the same black+silence signature, and only
# the picture tells them apart — so every one of these goes past a human with
# the frames in front of them. A wrong trim makes a programme silently start
# late for ever, with nothing on screen to say why.

# One leader scan at a time, station-wide. It is only seconds of ffmpeg, but
# this is the box driving the live picture and a row of buttons is a row of
# chances to start ten at once.
_leader_scan_lock = threading.Lock()


def _leader_target():
    """(source_name, source_root, path) from a request, or a 400."""
    data = request.json if request.method == 'POST' else request.args
    data = data or {}
    source_name = data.get('source')
    source = media_scanner.sources.get(source_name)
    path = data.get('path')
    if not source or not path:
        return None, (jsonify({'error': 'Unknown source or missing path'}), 400)
    return (source_name, source['path'], path), None


# ---- Inserted breaks: another channel's adverts left inside a recording ----
# See inserted_breaks.py. Found by a background scan, accepted here, and from
# then on never played: the station's own break goes where they were.
def _ib_source_of(path):
    from metadata_store import find_source_for_path
    found = find_source_for_path(media_scanner.sources, path)
    return found[0] if found else None


@app.route('/api/inserted-breaks', methods=['GET'])
def api_inserted_breaks():
    import inserted_breaks
    return jsonify(inserted_breaks.review_rows())


@app.route('/api/inserted-breaks/config', methods=['POST'])
def api_inserted_breaks_config():
    import inserted_breaks
    cfg = inserted_breaks.save_settings(request.json or {})
    inserted_breaks.wake()
    return jsonify({'settings': cfg})


@app.route('/api/inserted-breaks/decide', methods=['POST'])
def api_inserted_breaks_decide():
    """Body: {path, index, decision: accept|reject|reset, start?, end?}."""
    import inserted_breaks
    d = request.json or {}
    if not d.get('path'):
        return jsonify({'error': 'Missing path'}), 400
    rec = inserted_breaks.decide(d['path'], int(d.get('index', -1)), d.get('decision') or 'reset',
                                 d.get('start'), d.get('end'))
    if rec.get('error') and not rec.get('spans'):
        return jsonify(rec), 400
    return jsonify({'record': rec})


@app.route('/api/inserted-breaks/add', methods=['POST'])
def api_inserted_breaks_add():
    """Mark a block by hand. Body: {path, start, end}."""
    import inserted_breaks
    d = request.json or {}
    path = d.get('path')
    if not path or d.get('start') is None or d.get('end') is None:
        return jsonify({'error': 'Need path, start and end'}), 400
    rec = inserted_breaks.add_block(path, _ib_source_of(path), float(d['start']), float(d['end']))
    if rec.get('error') and not rec.get('spans'):
        return jsonify(rec), 400
    return jsonify({'record': rec})


@app.route('/api/inserted-breaks/accept-folder', methods=['POST'])
def api_inserted_breaks_accept_folder():
    """Accept every proposed block in a folder; with remember (default), accept
    future finds there too. Body: {folder, remember?}."""
    import inserted_breaks
    d = request.json or {}
    if not d.get('folder'):
        return jsonify({'error': 'Missing folder'}), 400
    n = inserted_breaks.accept_folder(d['folder'], remember=d.get('remember', True) is not False)
    return jsonify({'accepted': n, 'settings': inserted_breaks.settings()})


@app.route('/api/inserted-breaks/scan', methods=['POST'])
def api_inserted_breaks_scan():
    """Scan one file now, in the background. Body: {path}."""
    import inserted_breaks
    path = (request.json or {}).get('path')
    if not path or not os.path.exists(path):
        return jsonify({'error': 'File not found'}), 404
    threading.Thread(target=lambda: inserted_breaks.run_once(
        transcode_queue._library_paths, source_of=_ib_source_of, only=path, force=True),
        daemon=True, name='inserted-breaks-one').start()
    return jsonify({'status': 'started'})


@app.route('/api/inserted-breaks/for-file', methods=['GET'])
def api_inserted_breaks_for_file():
    import inserted_breaks
    path = request.args.get('path') or ''
    return jsonify({'record': inserted_breaks.record(path)})


@app.route('/api/leaders', methods=['GET'])
def api_leaders():
    """The facility switch, and every file with a detected-but-unreviewed
    leader. Reads the sidecar mirror, so it answers with the shares down."""
    import break_detection
    cfg = break_detection.load_leader_config()
    roots = {name: (src or {}).get('path') for name, src in (media_scanner.sources or {}).items()}
    pending = break_detection.pending_leaders(roots=roots)
    return jsonify({'config': cfg, 'pending': pending, 'count': len(pending)})


@app.route('/api/leaders/config', methods=['POST'])
def api_leaders_config():
    """Update the leader-trimming switch. Body: {enabled}."""
    import break_detection
    cfg = break_detection.save_leader_config(request.json or {})
    # Whether a file "needs a leader scan" is a gap that only exists while this
    # is on, so the counts change without any item changing — same reasoning as
    # enrichment.save_config's own fill_* invalidation.
    try:
        enrichment._invalidate_gap_cache()
    except Exception:  # noqa: BLE001
        pass
    logger.info("Leader trimming switched %s", 'ON' if cfg['enabled'] else 'OFF')
    return jsonify({'status': 'updated', 'config': cfg})


@app.route('/api/leaders/for-file', methods=['GET'])
def api_leaders_for_file():
    """What is known about one file's leader. Query: {source, path}."""
    import break_detection
    target, err = _leader_target()
    if err:
        return err
    source_name, source_root, path = target
    meta = metadata_store.load(source_name, source_root, path) or {}
    return jsonify({
        'enabled': break_detection.leader_trimming_enabled(),
        'scan_done': bool(meta.get('leader_scan_done')),
        'confirmed': bool(meta.get('leader_confirmed')),
        'rejected': bool(meta.get('leader_rejected')),
        'end': meta.get('leader_end'),
        'detail': meta.get('leader_detail'),
        'scanning': _leader_scan_lock.locked(),
    })


@app.route('/api/leaders/detect', methods=['POST'])
def api_leaders_detect():
    """Look for a leader on one file, now. Body: {source, path}.

    Synchronous, unlike the whole-file break scan: only the HEAD is decoded
    (~7 seconds measured over the share), so there is nothing for a poll loop
    to watch and an answer in the same request is the simpler, honest thing."""
    import break_detection
    target, err = _leader_target()
    if err:
        return err
    source_name, source_root, path = target
    if not _leader_scan_lock.acquire(blocking=False):
        return jsonify({'error': 'Another leader scan is running — one at a time, so this '
                                 'cannot take the CPU the picture needs'}), 409
    try:
        cfg = enrichment.load_config()
        found = break_detection.detect_leader(
            path, threads=cfg.get('break_scan_threads'), nice=cfg.get('break_scan_nice'))
    except Exception as e:  # noqa: BLE001
        logger.exception("Leader detection failed for %s", path)
        return jsonify({'error': f'Leader scan failed: {e}'}), 500
    finally:
        _leader_scan_lock.release()
    # A fresh scan re-opens the question, so a previous "not a leader" verdict
    # on an older detection must not keep the answer hidden.
    metadata_store.update(source_name, source_root, path, {'leader_rejected': False})
    metadata_store.save_leader_scan(source_name, source_root, path, found)
    return jsonify({'found': bool(found), 'detail': found,
                    'end': (found or {}).get('end')})


@app.route('/api/leaders/frames', methods=['POST'])
def api_leaders_frames():
    """The two frames that decide it: the picture being TRIMMED, and the first
    picture KEPT. Body: {source, path, force?}.

    Not "either side of the boundary" — the boundary is the end of the black,
    so the frame before it is black. See thumbnails.generate_leader_frames."""
    import thumbnails
    target, err = _leader_target()
    if err:
        return err
    source_name, source_root, path = target
    meta = metadata_store.load(source_name, source_root, path) or {}
    detail = meta.get('leader_detail') or {}
    end = detail.get('end') or meta.get('leader_end')
    if not end:
        return jsonify({'error': 'No leader has been detected on this file yet'}), 400
    base = thumbnails.thumbnail_path(source_name, source_root, path)
    frames = thumbnails.generate_leader_frames(
        path, base, float(detail.get('leader_seconds') or end), float(end),
        force=bool((request.json or {}).get('force')))
    if not frames:
        return jsonify({'error': 'Could not grab those frames from the file'}), 500
    return jsonify({'frames': frames, 'end': end,
                    'leader_seconds': detail.get('leader_seconds'),
                    'confidence': detail.get('confidence')})


@app.route('/api/leaders/confirm', methods=['POST'])
def api_leaders_confirm():
    """Accept or reject one detected leader. Body: {source, path, confirmed,
    end?}. Accepting is the ONLY thing that makes playout trim anything."""
    import thumbnails
    target, err = _leader_target()
    if err:
        return err
    source_name, source_root, path = target
    data = request.json or {}
    base = thumbnails.thumbnail_path(source_name, source_root, path)
    if data.get('confirmed'):
        end = data.get('end')
        problem = metadata_store.confirm_leader(source_name, source_root, path,
                                                None if end in (None, '') else float(end))
        if problem:
            return jsonify({'error': problem}), 400
        meta = metadata_store.load(source_name, source_root, path) or {}
        logger.info("Leader CONFIRMED on %s — %.2fs will be trimmed from its head "
                    "from its next showing", Path(path).name, meta.get('leader_end') or 0.0)
        thumbnails.clear_leader_frames(base)
        return jsonify({'status': 'confirmed', 'end': meta.get('leader_end')})
    metadata_store.reject_leader(source_name, source_root, path)
    thumbnails.clear_leader_frames(base)
    logger.info("Leader REJECTED on %s — it airs whole", Path(path).name)
    return jsonify({'status': 'rejected'})


@app.route('/api/metadata/<source_name>/thumbnail/candidates', methods=['POST'])
def api_thumbnail_candidates(source_name):
    """Frames on offer for one file, for the Library's chooser strip.
    Body: {path, force}. Generating is all this does — choosing is the PUT
    below, so opening the strip and closing it again changes nothing."""
    data = request.json or {}
    path = data.get('path')
    source = media_scanner.sources.get(source_name)
    if not source or not path:
        return jsonify({'error': 'Unknown source or missing path'}), 400
    cands = metadata_store.thumbnail_candidates(source_name, source['path'], path,
                                                force=bool(data.get('force')))
    if not cands:
        return jsonify({'error': 'Could not read any frames from this file'}), 500
    entry = metadata_store.load(source_name, source['path'], path) or {}
    return jsonify({
        'candidates': [{'fraction': f, 'percent': int(round(f * 100)), 'thumbnail': p}
                       for f, p in cands],
        'chosen_fraction': entry.get('chosen_thumbnail_fraction'),
    })


@app.route('/api/metadata/<source_name>/thumbnail/choose', methods=['POST'])
def api_choose_thumbnail(source_name):
    """Commit one offered frame as the file's thumbnail. Body: {path, fraction}."""
    data = request.json or {}
    path = data.get('path')
    source = media_scanner.sources.get(source_name)
    if not source or not path:
        return jsonify({'error': 'Unknown source or missing path'}), 400
    try:
        fraction = float(data.get('fraction'))
    except (TypeError, ValueError):
        return jsonify({'error': 'A frame position is required'}), 400
    if not 0.0 <= fraction <= 0.95:
        return jsonify({'error': 'Frame position out of range'}), 400
    rel = metadata_store.choose_thumbnail(source_name, source['path'], path, fraction)
    if not rel:
        return jsonify({'error': 'Could not grab that frame'}), 500
    return jsonify({'thumbnail': rel, 'chosen_fraction': fraction})


@app.route('/thumbnails/<path:relpath>', methods=['GET'])
def api_serve_thumbnail(relpath):
    """Serve a generated thumbnail image."""
    from thumbnails import THUMBNAIL_ROOT
    full = (THUMBNAIL_ROOT / relpath)
    if not full.exists():
        abort(404)
    return send_from_directory(THUMBNAIL_ROOT.resolve(), relpath, mimetype='image/jpeg')


@app.route('/api/metadata/<source_name>/detect-breaks', methods=['POST'])
def api_detect_breaks_start(source_name):
    """Start a background ad-break scan for one file (blueprint 4.2). Decodes
    the whole file — real minutes for a full-length programme — so this
    returns immediately; poll the GET endpoint for the result."""
    data = request.json or {}
    path = data.get('path')
    source = media_scanner.sources.get(source_name)
    if not source or not path:
        return jsonify({'error': 'Unknown source or missing path'}), 400

    key = (source_name, path)
    with break_detect_lock:
        existing = break_detect_jobs.get(key)
        if existing and existing['status'] == 'running':
            return jsonify({'status': 'running'})
        break_detect_jobs[key] = {'status': 'running', 'result': None, 'error': None}

    def run():
        from break_detection import detect_breaks
        try:
            result = detect_breaks(path)
        except Exception as e:  # noqa: BLE001
            logger.exception(f"Break detection crashed for {path}")
            with break_detect_lock:
                break_detect_jobs[key] = {'status': 'error', 'error': str(e), 'result': None}
            return
        if result is None:
            with break_detect_lock:
                break_detect_jobs[key] = {'status': 'error', 'error': 'Scan failed or timed out', 'result': None}
            return
        high_confidence = [c['time'] for c in result if c['confidence'] >= 0.8]
        metadata_store.update(source_name, source['path'], path, {
            'break_points': high_confidence,
            'break_points_detail': result,
        })
        with break_detect_lock:
            break_detect_jobs[key] = {'status': 'done', 'result': result, 'error': None}

    threading.Thread(target=run, daemon=True).start()
    return jsonify({'status': 'started'})


@app.route('/api/metadata/<source_name>/detect-breaks', methods=['GET'])
def api_detect_breaks_status(source_name):
    """Poll the status of a break-detection job: ?path=<file path>."""
    path = request.args.get('path', '')
    with break_detect_lock:
        job = break_detect_jobs.get((source_name, path), {'status': 'none', 'result': None, 'error': None})
    return jsonify(job)


@app.route('/api/media-sources', methods=['POST'])
def api_add_media_source():
    """Add new media source."""
    import default_station
    data = request.json
    took = default_station.step_aside(media_scanner, data or {})
    if took:
        return jsonify({'status': 'added', 'source': took})
    if media_scanner.add_source(data):
        # Refresh media cache
        media_scanner.update_sources()
        return jsonify({'status': 'added', 'source': data.get('name')})
    return jsonify({'error': 'Failed to add source'}), 400


@app.route('/api/media-sources/<source_name>', methods=['PUT'])
def api_update_media_source(source_name):
    """Update media source configuration."""
    data = request.json
    if media_scanner.update_source(source_name, data):
        return jsonify({'status': 'updated', 'source': source_name})
    return jsonify({'error': 'Source not found'}), 404


@app.route('/api/coverage', methods=['GET'])
def api_coverage():
    """What the rules, dayparts and regular slots cover, for the channel this
    tab is editing — see coverage.py. ?refresh=1 skips the one-minute cache."""
    import channels
    import coverage
    try:
        return jsonify(coverage.get_or_start(media_scanner, channels.editing_number(),
                                             force=request.args.get('refresh') == '1'))
    except Exception as e:  # noqa: BLE001
        logger.exception("Coverage report failed")
        return jsonify({'error': f'Coverage report failed: {e}'}), 500


@app.route('/api/coverage/folder-tags', methods=['POST'])
def api_coverage_folder_tags():
    """Set one show folder's tags: {source, path, tags: [...]}. Every episode in
    the folder (and future downloads into it) inherits them; an empty list
    clears them. Shared by every channel, like the library itself."""
    import coverage
    data = request.json or {}
    tags = data.get('tags') or []
    if isinstance(tags, str):
        tags = [t for t in tags.split(',')]
    if not media_scanner.set_folder_tags(data.get('source') or '', data.get('path') or '', tags):
        return jsonify({'error': 'Unknown source, or that folder is not inside it'}), 400
    coverage.invalidate()
    return jsonify({'status': 'saved', 'path': data.get('path'), 'tags': tags})


@app.route('/api/media-sources/<source_name>', methods=['DELETE'])
def api_delete_media_source(source_name):
    """Delete media source."""
    if media_scanner.remove_source(source_name):
        return jsonify({'status': 'deleted', 'source': source_name})
    return jsonify({'error': 'Source not found'}), 404


@app.route('/api/media-sources/validate-path', methods=['POST'])
def api_validate_path():
    """Validate directory path exists and contains media."""
    data = request.json
    path = data.get('path', '')

    valid, error_msg, file_count = media_scanner.validate_source_path(path)

    return jsonify({
        'valid': valid,
        'error': error_msg,
        'file_count': file_count,
        'path': path
    })


@app.route('/api/browse-directories', methods=['GET'])
def api_browse_directories():
    """List subdirectories of a path to power the folder-picker UI. Pass
    `exts` (comma-separated, no dot — e.g. 'png,gif,webp') to also list
    matching files in the current folder, for pickers that need a specific
    file rather than just a folder."""
    req_path = request.args.get('path', '') or str(Path.home())
    p = Path(req_path)
    exts = {e.strip().lower().lstrip('.') for e in request.args.get('exts', '').split(',') if e.strip()}

    if not p.exists() or not p.is_dir():
        p = Path('/')

    shortcuts = [
        {'name': '🏠 Home', 'path': str(Path.home())},
        {'name': '📁 /media', 'path': '/media'},
        {'name': '📁 /mnt', 'path': '/mnt'},
        {'name': '💾 / (root)', 'path': '/'},
    ]

    try:
        dirs = []
        files = []
        for child in sorted(p.iterdir(), key=lambda c: c.name.lower()):
            try:
                if child.is_dir() and not child.name.startswith('.'):
                    dirs.append({'name': child.name, 'path': str(child)})
                elif exts and child.is_file() and child.suffix.lower().lstrip('.') in exts:
                    files.append({'name': child.name, 'path': str(child)})
            except (PermissionError, OSError):
                continue
        parent = str(p.parent) if p != p.parent else None
        return jsonify({
            'path': str(p),
            'parent': parent,
            'dirs': dirs,
            'files': files,
            'shortcuts': shortcuts,
            'error': None,
        })
    except PermissionError:
        return jsonify({
            'path': str(p), 'parent': str(p.parent), 'dirs': [], 'files': [],
            'shortcuts': shortcuts, 'error': f'Permission denied: {p}',
        })
    except Exception as e:
        logger.error(f"browse-directories error: {e}")
        return jsonify({
            'path': str(p), 'parent': None, 'dirs': [], 'files': [],
            'shortcuts': shortcuts, 'error': str(e),
        })


@app.route('/api/advert-rules', methods=['GET'])
def api_get_advert_rules():
    """Get the advert-break ruleset."""
    from playout.advert_planner import load_advert_rules
    return jsonify(load_advert_rules())


@app.route('/api/gap-fill', methods=['GET', 'POST'])
def api_gap_fill():
    """What this channel puts out when there is time to fill (gap_fill.py). {with, paths}."""
    import channels
    import gap_fill
    number = channels.editing_number()
    if request.method == 'POST':
        try:
            now = gap_fill.save(request.get_json(silent=True) or {}, number)
        except (ValueError, TypeError, AttributeError) as e:
            return jsonify({'error': str(e) or 'That could not be understood.'}), 400
    else:
        now = gap_fill.load(number)
    return jsonify({'channel': number, **now})


def _trailers_view():
    """The page's whole picture of this channel's promo trailers."""
    import channels
    import promo_reels
    from playout.promo_looks import MIX, PLAIN, every, family
    looks = every()
    number = channels.editing_number()
    try:
        reels = promo_reels.overview(direct_player, number) if direct_player is not None else []
    except Exception:  # noqa: BLE001 - the settings still show
        logger.exception("Could not list the promo trailers")
        reels = []
    return {'channel': number, 'settings': promo_reels.settings(), 'reels': reels, 'making': promo_reels.making(),
            'making_here': promo_reels.making_for() == number, 'held': promo_reels.held(),
            'limits': {k: v[1:] for k, v in promo_reels.LIMITS.items()},
            'looks': [[k, v['label']] for k, v in looks.items()] + [[MIX, 'Mix them up: a different one each time']],
            'mix': {k: (family(k) if k != PLAIN else []) for k in looks},
            'voices': [[v['id'], v['label']] for v in promo_reels.voices()]}


@app.route('/api/promo-reels', methods=['GET'])
def api_promo_reels():
    """The evening's promo trailers (promo_reels.py) for the channel being
    edited: its settings, and those booked today and tomorrow."""
    return jsonify(_trailers_view())


@app.route('/api/promo-reels', methods=['POST'])
def api_save_promo_reels():
    """Save the trailer settings and put the coming week, already built, in line
    with them. Body: any of {enabled, look, mix, voice, per_evening, programmes, seconds, start, end}."""
    import copy
    import channels
    import dated_schedules
    import promo_reels
    try:
        change = promo_reels.as_rules(request.json or {})
    except ValueError as e:
        return jsonify({'error': f'Not saved: {e}.'}), 400
    path = channels.config_write_path('advert_rules.json')
    rules = promo_reels.rules()
    rules.update(change)
    tmp = path.with_name(path.name + '.part')
    tmp.write_text(json.dumps(rules, indent=2))
    os.replace(tmp, path)
    now = datetime.now()
    sched = _editing_scheduler(for_write=True)
    done = {'added': 0, 'removed': 0, 'changed': 0, 'no_room': 0}
    with channels.scoped(channels.editing_number()):
        for n in range(7):
            on = (now + timedelta(days=n)).date()
            day = on.strftime('%A').lower()
            hit = sched.dated_for(day, on=on)
            if n == 6 and not hit and sched.last_night():
                continue        # last night's list, still on air; made afresh when it is over
            slots = copy.deepcopy(sched.get_day_schedule(day, on=on))
            # The junction under way, or about to be, is left as it is.
            did = promo_reels.rebook(slots, rules, schedule_generator,
                                     after=now.hour * 60 + now.minute + 15 if n == 0 else -1)
            for k, v in did.items():
                done[k] += len(v)
            if not (did['added'] or did['removed'] or did['changed']):
                continue
            if hit:
                dated_schedules.put(sched._dated_path(), on, slots, hit[1].get('label') or '')
            elif not sched.update_day_schedule(day, slots, weekly=True):
                return jsonify({'error': f'The settings are saved, but {day.title()} could not be updated.'}), 500
    logger.info("Promo trailers for channel %s: %s; coming week: %s",
                channels.editing_number(), promo_reels.settings(rules), done)
    return jsonify({**_trailers_view(), 'did': done})


@app.route('/api/promo-reels/make', methods=['POST'])
def api_make_promo_reels():
    """Make this channel's missing trailers for today and tomorrow now, in the
    background, rather than overnight."""
    import channels
    import promo_reels
    if direct_player is None:
        return jsonify({'error': 'No live playout (direct mode is off)'}), 503
    if not promo_reels.make_now(direct_player, channels.editing_number(), _station_is_busy):
        return jsonify({'error': 'Trailers are being made already'}), 409
    return jsonify({'status': 'started'})


@app.route('/api/promo-reels/clip/<int:number>/<name>', methods=['GET'])
def api_promo_reel_clip(number, name):
    """A finished trailer, to watch on the page. Does not put it to air."""
    import promo_reels
    p = promo_reels.clip_file(number, name)
    if p is None:
        abort(404)
    return send_file(str(p), mimetype='video/mp4', conditional=True)


@app.route('/api/trailer-looks', methods=['GET'])
def api_trailer_looks():
    """This channel's own animated trailer designs (trailer_looks.py), and what one is made of."""
    import promo_reels
    import trailer_looks as tl
    now = promo_reels.settings()
    used = now['mix'] if now['look'] == 'mix' else [now['look']]
    return jsonify({'looks': [{**d, 'used': d['id'] in used} for d in tl.designs()], 'starters': tl.STARTERS,
                    # As pairs: an object's keys would be put in order of the alphabet.
                    **{k: list(v.items()) for k, v in (('motions', tl.MOTIONS), ('grounds', tl.GROUNDS),
                                                       ('arrivals', tl.ARRIVALS), ('colours', tl.COLOURS))},
                    'fonts': producer.list_available_fonts(), 'pictures': producer.list_uploaded_images(),
                    'logo': bool(promo_reels._logo()), 'trailers_on': now['enabled']})


def _trailer_design(body):
    """(the design sent, this channel's logo). ValueError, in words."""
    import promo_reels
    import trailer_looks as tl
    d = tl.tidy({'name': 'Untitled', **{k: v for k, v in body.items() if v not in ('', None)}})
    return d, d['logo'] or promo_reels._logo()


@app.route('/api/trailer-looks', methods=['POST'])
def api_save_trailer_look():
    """Keep a design. Body: the design, with its id to change one that is there."""
    import trailer_looks as tl
    body = request.get_json(silent=True) or {}
    try:
        return jsonify({'look': tl.save(body, body.get('id') or None)})
    except ValueError as e:
        return jsonify({'error': f'Not saved: {e}.'}), 400


@app.route('/api/trailer-looks/<look>', methods=['DELETE'])
def api_delete_trailer_look(look):
    import trailer_looks as tl
    try:
        tl.delete(look)
    except ValueError as e:
        return jsonify({'error': f'Not deleted: {e}.'}), 400
    return jsonify({'deleted': look})


@app.route('/api/trailer-looks/stills', methods=['POST'])
def api_trailer_look_stills():
    """Four moments of a design, saved or not: {picture: a data address, warning}."""
    import base64
    import trailer_looks as tl
    try:
        d, logo = _trailer_design(request.get_json(silent=True) or {})
        f = tl.sheet(d, logo)
        return jsonify({'picture': 'data:image/jpeg;base64,' + base64.b64encode(f.read_bytes()).decode(),
                        'warning': tl.hard_to_read(d) if logo else 'This channel has no logo yet. Its trailers stay plain until '
                                                                   'it has one: see Presentation › Branding, or send one here.'})
    except ValueError as e:
        return jsonify({'error': f'{str(e)[:1].upper()}{str(e)[1:]}.'}), 400
    except Exception:  # noqa: BLE001
        logger.exception("A trailer design could not be drawn")
        return jsonify({'error': 'It could not be drawn. The station log says why.'}), 500


@app.route('/api/trailer-looks/film', methods=['POST'])
def api_trailer_look_film():
    """Make a short film of a design, in the background: {name, state}."""
    import promo_reels
    import trailer_looks as tl
    try:
        name, state = tl.start_film(*_trailer_design(request.get_json(silent=True) or {}), promo_reels._run)
    except ValueError as e:
        return jsonify({'error': f'{str(e)[:1].upper()}{str(e)[1:]}.'}), 400
    return jsonify({'name': name, 'state': state})


@app.route('/api/trailer-looks/film/<name>', methods=['GET'])
def api_trailer_look_film_state(name):
    """How it is getting on; with ?play=1, the film."""
    import trailer_looks as tl
    if not request.args.get('play'):
        return jsonify({'name': name, 'state': tl.film_state(name)})
    f = tl.film_file(name)
    if f is None:
        abort(404)
    return send_file(str(f.resolve()), mimetype='video/mp4', conditional=True)


@app.route('/api/advert-presets', methods=['GET'])
def api_advert_presets():
    """Ready-made advert profiles (1980s commercial TV, modern UK, US network, ...). The
    UI fills its form from one; nothing is applied until the operator saves."""
    from playout.advert_planner import ADVERT_PRESETS
    return jsonify({'presets': ADVERT_PRESETS})


@app.route('/api/advert-rules', methods=['POST'])
def api_save_advert_rules():
    """Update the advert-break ruleset (applies on next Start Playback)."""
    import channels
    from playout.advert_planner import load_advert_rules
    rules = load_advert_rules()
    rules.update(request.json or {})
    try:
        # The SAME file load_advert_rules just read. Writing to the shared
        # config while reads resolve per channel would have saved channel 2's
        # edits over channel 1's rules — a read/write mismatch that quietly
        # destroys settings rather than merely failing.
        with open(channels.config_write_path('advert_rules.json'), 'w') as f:
            json.dump(rules, f, indent=2)
        return jsonify({'status': 'saved', 'rules': rules})
    except Exception as e:
        logger.error(f"Failed to save advert rules: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/dayparts', methods=['GET'])
def api_get_dayparts():
    """Get the daypart definitions (blueprint 3.4)."""
    import rules_engine
    return jsonify({'dayparts': rules_engine.load_dayparts()})


@app.route('/api/dayparts', methods=['POST'])
def api_save_dayparts():
    """Replace the daypart list. Body: {dayparts: [...]}."""
    import channels
    data = request.json or {}
    dayparts = data.get('dayparts')
    if not isinstance(dayparts, list):
        return jsonify({'error': 'Expected {"dayparts": [...]}'}), 400
    try:
        with open(channels.config_write_path('dayparts.json'), 'w') as f:
            json.dump({'dayparts': dayparts}, f, indent=2)
        return jsonify({'status': 'saved', 'dayparts': dayparts})
    except Exception as e:
        logger.error(f"Failed to save dayparts: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/presets', methods=['GET'])
def api_list_presets():
    """The shipped era presets, as summaries for the quick-set dropdown."""
    import station_presets
    return jsonify({'presets': station_presets.list_presets(), 'last': station_presets.last_applied()})


@app.route('/api/presets/undo', methods=['POST'])
def api_undo_preset():
    """Put back what the last preset replaced on this channel."""
    import station_presets
    result = station_presets.undo()
    _look_if_on_air()
    return jsonify(result), (200 if result.get('ok') else 400)


def _look_if_on_air():
    """A preset can change the picture look: show it if this is the channel on."""
    import channels
    if direct_player is not None and (channels.get() or {}).get('number') == channels.current_number():
        direct_player.mpv.look_apply()
        direct_player.logo_changed()       # it wears the look too


def _logo_if_on_air():
    """The logo's settings were saved: show them if this is the channel on."""
    import channels
    if direct_player is not None and (channels.get() or {}).get('number') == channels.current_number():
        direct_player.logo_changed()


@app.route('/api/presets/<preset_id>/preview', methods=['GET'])
def api_preview_preset(preset_id):
    """What selecting this preset would change, WITHOUT changing anything.

    Includes the tag-coverage report: a preset is only as good as the tags in
    the library it lands on, and "kids, Saturday morning" yields empty slots if
    nothing is tagged `kids`. Better to see that here than at 6am on Saturday.
    """
    import station_presets
    result = station_presets.preview(preset_id)
    return jsonify(result), (200 if result.get('ok') else 404)


@app.route('/api/presets/<preset_id>/apply', methods=['POST'])
def api_apply_preset(preset_id):
    """Write a preset into the live config. Body, both optional:
    {sections: [...], keep_regular: true} (leave the regular programmes alone).

    Every file it touches is copied to <name>.prepreset-<timestamp> first, and
    /api/presets/undo puts them back.
    """
    import station_presets
    data = request.json or {}
    sections = data.get('sections')
    if sections is not None and not isinstance(sections, list):
        return jsonify({'error': 'Expected {"sections": [...]} or {}'}), 400
    result = station_presets.apply(preset_id, sections=sections, keep_regular=bool(data.get('keep_regular')))
    _look_if_on_air()
    if not result.get('ok'):
        return jsonify(result), 400
    logger.info("Applied station preset %r (%d file(s) rewritten)",
                preset_id, len(result.get('written', [])))
    return jsonify(result)


@app.route('/api/theme', methods=['GET', 'POST'])
def api_theme():
    """What this channel is about, if anything: see channel_theme.py."""
    import channel_theme
    if request.method == 'POST':
        sent = request.get_json(silent=True)
        if not isinstance(sent, dict):
            return jsonify({'error': 'No theme was sent'}), 400
        if sent.get('on') and not (sent.get('shows') or sent.get('own_folder')):
            return jsonify({'error': 'Tick at least one programme first'}), 400
        theme = channel_theme.save(sent)
    else:
        theme = channel_theme.load()
    return jsonify({'theme': theme, 'job': channel_theme.job()})


@app.route('/api/theme/suggest', methods=['POST'])
def api_theme_suggest():
    """The library set against a typed theme. Changes nothing."""
    import channel_theme
    text = str((request.get_json(silent=True) or {}).get('text') or '')[:80]
    result = channel_theme.suggest(media_scanner, text)
    return jsonify(result), (400 if result.get('error') else 200)


@app.route('/api/theme/<what>', methods=['GET', 'POST'])
def api_theme_helper(what):
    """`job` says how a helper is getting on, and `resting` which regular programmes the theme rests; `years`, `kinds` and `stop` need POST."""
    import channel_theme
    import channels
    if what == 'job':
        return jsonify(channel_theme.job())
    if what == 'resting':           # goes through the library, so not part of the page's first load
        return jsonify({'resting': channel_theme.regulars_off(channel_theme.load(), media_scanner)})
    if request.method != 'POST' or what not in ('years', 'kinds', 'stop'):
        return jsonify({'error': 'Not found'}), 404
    number = channels.editing_number()
    if what == 'years':
        r = channel_theme.find_years(media_scanner, number)
    elif what == 'kinds':
        r = channel_theme.check_kinds(media_scanner, str((request.get_json(silent=True) or {}).get('text') or '')[:80], number)
    else:
        r = channel_theme.stop()
    return jsonify(r), (409 if r.get('error') else 200)


@app.route('/api/seasons', methods=['GET'])
def api_get_seasons():
    """Get the seasonal content definitions — the calendar-year sibling of
    dayparts (Christmas/Easter/Summer/... date ranges where tagged content
    is prioritized). See seasons.py."""
    import seasons
    return jsonify({'seasons': seasons.load_seasons()})


@app.route('/api/seasons', methods=['POST'])
def api_save_seasons():
    """Replace the season list. Body: {seasons: [...]}."""
    import seasons
    data = request.json or {}
    seasons_list = data.get('seasons')
    if not isinstance(seasons_list, list):
        return jsonify({'error': 'Expected {"seasons": [...]}'}), 400
    try:
        seasons.save_seasons(seasons_list)
        return jsonify({'status': 'saved', 'seasons': seasons_list})
    except Exception as e:
        logger.error(f"Failed to save seasons: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/rules', methods=['GET'])
def api_get_rules():
    """Get the declarative rule list (blueprint 3.3)."""
    import rules_engine
    return jsonify({'rules': rules_engine.load_rules()})


@app.route('/api/rules', methods=['POST'])
def api_save_rules():
    """Replace the rule list. Body: {rules: [...]}."""
    import channels
    data = request.json or {}
    rules = data.get('rules')
    if not isinstance(rules, list):
        return jsonify({'error': 'Expected {"rules": [...]}'}), 400
    try:
        with open(channels.config_write_path('rules.json'), 'w') as f:
            json.dump({'rules': rules}, f, indent=2)
        return jsonify({'status': 'saved', 'rules': rules})
    except Exception as e:
        logger.error(f"Failed to save rules: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/recurring-slots', methods=['GET'])
def api_get_recurring_slots():
    """Get the fixed weekly time-anchors (e.g. a soap 3x/week at 19:00)."""
    from schedule_generator import load_recurring_slots
    import channels
    from newsroom import carry
    return jsonify({'slots': load_recurring_slots(), 'news': carry.sources(channels.editing_number())})


@app.route('/api/recurring-slots', methods=['POST'])
def api_save_recurring_slots():
    """Replace the recurring-slots list. Body: {slots: [...]}. Applies on
    next schedule generation, not retroactively to an already-saved schedule."""
    import channels
    data = request.json or {}
    slots = data.get('slots')
    if not isinstance(slots, list):
        return jsonify({'error': 'Expected {"slots": [...]}'}), 400
    try:
        with open(channels.config_write_path('recurring_slots.json'), 'w') as f:
            json.dump({'slots': slots}, f, indent=2)
        return jsonify({'status': 'saved', 'slots': slots})
    except Exception as e:
        logger.error(f"Failed to save recurring slots: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/series', methods=['GET'])
def api_get_series_library():
    """The per-series record: what the library holds for each series, and the
    cadence the operator has set for it (series_library.py).

    Read-only and cheap — it reads the stored record, NOT the media library.
    Rescanning is a separate, explicit POST because it walks every source over
    the network and can take seconds.

    Narrowed to the series THIS CHANNEL can actually schedule: a channel
    programming two folders of one source has two series, not the box's
    eighty-seven, and listing the rest invited cadences on shows it can never
    air. `?all=1` shows the whole box — the escape hatch for "where has my
    series gone", and what the answer to that question should point at."""
    import series_library
    lib = series_library.load_library()
    show_all = request.args.get('all') in ('1', 'true', 'yes')
    reachable = None if show_all else series_library.reachable_keys_cached(media_scanner)
    rows = []
    hidden = 0
    for key, rec in lib['series'].items():
        if reachable is not None and key not in reachable:
            # A series with a cadence set on THIS channel stays visible even if
            # the line-up no longer reaches it — otherwise the setting is
            # unreachable in the UI and silently keeps applying at build time.
            if not (rec.get('schedule') or rec.get('total_airings')):
                hidden += 1
                continue
        rows.append({**rec, 'key': key})
    rows.sort(key=lambda r: (r.get('name') or r['key']).lower())
    return jsonify({'series': rows, 'updated_at': lib.get('updated_at'),
                    'hidden_off_lineup': hidden, 'showing_all': show_all})


@app.route('/api/series/scan', methods=['POST'])
def api_scan_series_library():
    """Rebuild the scanned facts from the media library.

    Operator-triggered only. It reads every enabled source through the
    metadata sidecars, so it touches the NAS; nothing on the playout or
    asset-build path may ever call it. Cadences, last-aired and airing counts
    are preserved across a rescan (see series_library.scan)."""
    import series_library
    try:
        lib = series_library.scan(media_scanner, force=bool((request.json or {}).get('force')))
        series_library.forget_reachable()   # new files can change what a channel reaches
        return jsonify({'status': 'scanned', 'count': len(lib['series']),
                        'updated_at': lib.get('updated_at')})
    except Exception as e:  # noqa: BLE001
        logger.error(f"Series scan failed: {e}", exc_info=True)
        return jsonify({'error': str(e)}), 500


@app.route('/api/series/schedule', methods=['POST'])
def api_set_series_cadence():
    """Set one series' cadence. Body: {series: "Chernobyl", schedule: {...}}
    where schedule is {episodes_per_week, days, time, source, duration_minutes}
    — an empty/absent schedule clears it. Applies on next Generate, not
    retroactively to a schedule already built."""
    data = request.json or {}
    name = str(data.get('series') or '').strip()
    if not name:
        return jsonify({'error': 'Expected {"series": "<name>", "schedule": {...}}'}), 400
    import series_library
    try:
        saved = series_library.set_cadence(name, data.get('schedule'))
        return jsonify({'status': 'saved', 'series': name, 'schedule': saved})
    except Exception as e:  # noqa: BLE001
        logger.error(f"Failed to save series cadence: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/analytics', methods=['GET'])
def api_analytics():
    """Playout log + advert-minutes-per-hour + rule violations (blueprint 4.8).
    Query params: events (recent-event count, default 50), hours (advert-minutes
    window, default 24), violations (recent-violation count, default 50)."""
    import playout_log
    import rules_engine
    events_limit = request.args.get('events', 50, type=int)
    hours_back = request.args.get('hours', 24, type=int)
    violations_limit = request.args.get('violations', 50, type=int)
    events = playout_log.read_recent_events(events_limit)
    # Whether each logged library file is switched off now, so the as-run
    # log's button can say what it will do. One sidecar read per distinct file.
    off: dict = {}
    for e in events:
        p = e.get('path')
        if not p or p in off:
            continue
        off[p] = None
        for name, source in media_scanner.sources.items():
            if _item_under_source(source, p):
                try:
                    m = media_scanner.metadata_store.load(name, source.get('path') or '', p) or {}
                    off[p] = bool(m.get('disabled'))
                except Exception:  # noqa: BLE001 — a label is not worth a 500
                    pass
                break
    for e in events:
        if e.get('path') and off.get(e['path']) is not None:
            e['disabled'] = off[e['path']]
    return jsonify({
        'events': events,
        'advert_minutes_by_hour': playout_log.advert_minutes_by_hour(hours_back),
        'violations': rules_engine.read_recent_violations(violations_limit),
        'enrichment_actions': enrichment.read_recent_actions(events_limit),
    })


def _get_teletext_page(page_num: int, subpage: int = 1):
    """A page of the channel being looked at, or None if it has none of that
    number. What is on now comes from playout for the channel on the
    television, and from its own schedule for any other."""
    import channels
    live = None
    if direct_player is not None and channels.editing_number() == channels.current_number():
        live = direct_player.on_and_next()
    return teletext.resolve_page(page_num, subpage, scheduler=_editing_scheduler(), live=live)


def _teletext_page_image(page_num, subpage, reveal):
    """A page as a picture: (bytes, type). One there is no such thing as is
    still a picture that says so, because it goes in an <img>: anything else
    there is the browser's torn-picture sign. Ask /info whether a page exists."""
    import teletext_config
    import teletext_looks
    import teletext_sections
    data = _get_teletext_page(page_num, subpage)
    if not data:
        cfg = teletext_config.load_teletext_config()
        on = teletext_config.enabled(cfg)
        fx, words = teletext_sections.links(page_num, cfg) if on else ({}, {})
        body = (['', {'spans': [{'text': ' There is no page of that number.', 'color': 'white'}], 'double_height': True}, '', '', ' Page 100 has the list of what there is.'] if on
                else ['', {'spans': [{'text': ' This channel has no teletext service.', 'color': 'white'}], 'double_height': True}])
        data = {'title': 'NOT FOUND' if on else 'NO TEXT', 'total_subpages': 1, 'fastext': fx, 'fastext_labels': words}
        data['rows'] = teletext_looks.page(teletext_looks.of(cfg), data['title'], page_num, 'blue', body)
        subpage = 1
    return teletext.page_to_image_bytes(page_num, data['title'], data['rows'], subpage=subpage, total_subpages=data['total_subpages'],
                                        fastext=data['fastext'], fastext_labels=data.get('fastext_labels'), reveal=reveal)


@app.route('/api/teletext/<int:page_num>', methods=['GET'])
def api_teletext_page(page_num):
    """Render one teletext page/subpage as a PNG image (blueprint 3.7/4.7).
    `reveal=0` hides any {conceal}...{reveal} spoiler text (quiz answers etc,
    default shown) — the web viewer's own Reveal button/key, same feature the
    remote-control Control Desk already had."""
    subpage = request.args.get('subpage', 1, type=int)
    reveal = request.args.get('reveal', '1') not in ('0', 'false', 'no')
    body, mime = _teletext_page_image(page_num, subpage, reveal)
    return Response(body, mimetype=mime, headers={'Cache-Control': 'no-store'})


@app.route('/api/teletext/<int:page_num>/info', methods=['GET'])
def api_teletext_page_info(page_num):
    """Page metadata (title, subpage count, fastext colour links) without
    rendering an image — used by the viewer to build its navigation."""
    subpage = request.args.get('subpage', 1, type=int)
    data = _get_teletext_page(page_num, subpage)
    if not data:
        return jsonify({'error': 'Page not found'}), 404
    # Expand {station} here too: this is the one path that hands a page title
    # to a client without rendering it, so the viewer's navigation would
    # otherwise show the raw token where the page itself shows the name.
    return jsonify({'title': teletext.expand_station(data['title']),
                    'total_subpages': data['total_subpages'],
                    'fastext': data['fastext'],
                    # So the viewer's own colour buttons can say INDEX/NEWS the
                    # same way the rendered bar does, instead of RED/GREEN.
                    'fastext_labels': data.get('fastext_labels') or {}})


@app.route('/teletext')
def teletext_viewer():
    return render_template('teletext.html')


@app.route('/api/teletext/letters.ttf')
def api_teletext_letters():
    """The letters the pages are drawn in, for the number that goes round in the viewer."""
    return send_file(Path(teletext.DOTS_PATH).resolve(), mimetype='font/ttf', max_age=86400)


@app.route('/teletext/editor')
def teletext_editor():
    """Where the editor was before it moved into the control panel."""
    return redirect('/#teletext')


# ==================== The teletext service ====================
# What each channel's service is made of and how it looks: teletext_sections.py
# and teletext_looks.py. The control panel's Presentation › Teletext, and the
# teletext step of setting up a channel.

_SERVICE_KEYS = ('enabled', 'header_text', 'strapline', 'look', 'sections', 'buttons', 'own_contents', 'weather_location')


def _bad_place(place):
    if not isinstance(place, dict) or not str(place.get('name') or '').strip():
        return 'The place for the weather needs a name.'
    lat, lon = place.get('lat'), place.get('lon')
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (lat, lon)) or not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return 'The place for the weather needs a latitude and a longitude.'
    return None


def _service_changes(data):
    """(what to change, None), or (None, what is wrong with it)."""
    import teletext_looks
    import teletext_sections
    if not isinstance(data, dict):
        return None, 'Expected the settings of the service.'
    new = {k: data[k] for k in _SERVICE_KEYS if k in data}
    if data.get('set'):
        if data['set'] not in teletext_sections.SETS:
            return None, 'There is no such set of pages.'
        new['set'] = data['set']            # its quiz comes with it, for a channel with no questions of its own
        new.setdefault('sections', teletext_sections.ready_made(data['set']))
    if 'enabled' in new:
        new['enabled'] = bool(new['enabled'])
    if 'look' in new and new['look'] not in teletext_looks.LOOKS:
        return None, 'There is no such design.'
    if 'look' in new and 'own_contents' not in new:
        new['own_contents'] = False         # choosing a design is asking to see it
    if 'sections' in new:
        wrong = teletext_sections.problem(new['sections'])
        if wrong:
            return None, wrong
        new['sections'] = teletext_sections.clean(new['sections'])
    for key, most in (('header_text', 20), ('strapline', 70)):
        if key in new:
            new[key] = str(new[key] or '').strip()[:most]
    if 'buttons' in new:
        try:
            new['buttons'] = [int(p) if p else 0 for p in new['buttons'] or []][:4]
        except (TypeError, ValueError):
            return None, 'The coloured buttons take page numbers.'
        if any(p and not 100 <= p <= 899 for p in new['buttons']):
            return None, 'The coloured buttons take page numbers from 100 to 899.'
    if 'weather_location' in new and _bad_place(new['weather_location']):
        return None, _bad_place(new['weather_location'])
    if 'own_contents' in new:
        new['own_contents'] = bool(new['own_contents'])
    return new, None


def _own_contents_note():
    """Which page 100 is showing: 'made' from the sections, or one 'written' by hand."""
    import teletext_config
    import teletext_service
    return 'written' if teletext_service.own_contents(teletext_config.load_teletext_config()) else 'made'


@app.route('/api/teletext/service', methods=['GET', 'POST'])
def api_teletext_service():
    """The service of the channel being edited, and everything it could have."""
    import teletext_config
    import teletext_looks
    import teletext_sections
    import teletext_service
    if request.method == 'POST':
        new, wrong = _service_changes(request.json or {})
        if wrong:
            return jsonify({'error': wrong}), 400
        teletext_config.save_teletext_config(new)
    cfg = teletext_config.load_teletext_config()
    return jsonify({
        'enabled': teletext_config.enabled(cfg), 'header_text': str(cfg.get('header_text') or '').strip(), 'name': teletext_service.service_name(cfg),
        'strapline': cfg.get('strapline') or '', 'look': teletext_looks.of(cfg), 'sections': teletext_sections.of(cfg),
        'buttons': cfg.get('buttons') or [], 'own_contents': teletext_service.own_contents(cfg),
        'has_own_contents': teletext.load_static_page(100) is not None, 'weather_location': cfg.get('weather_location'),
        'places': teletext_config.UK_LOCATION_PRESETS, 'colours': list(teletext_sections.COLOURS), 'feeds': teletext_sections.FEEDS,
        'looks': [{'id': k, 'label': v['label'], 'about': v['about']} for k, v in teletext_looks.LOOKS.items()],
        'kinds': [{'id': k, **{x: v[x] for x in ('label', 'about', 'title', 'page', 'span', 'colour', 'many')}} for k, v in teletext_sections.KINDS.items()],
        'sets': [{'id': k, 'label': v['label'], 'about': v['about'], 'sections': teletext_sections.ready_made(k)} for k, v in teletext_sections.SETS.items()]})


@app.route('/api/teletext/service/try', methods=['GET', 'POST'])
def api_teletext_service_try():
    """A page as it would be with some of the settings changed. Saves nothing."""
    import teletext_config
    data = dict(request.json or {}) if request.method == 'POST' else {k: v for k, v in request.args.items() if k in ('look', 'set', 'header_text', 'page', 'subpage')}
    page, part = int(data.pop('page', None) or 100), int(data.pop('subpage', None) or 1)
    new, wrong = _service_changes(data)
    if wrong:
        return jsonify({'error': wrong}), 400
    with teletext_config.trying({**new, 'enabled': True}):
        body, mime = _teletext_page_image(page, part, False)
    return Response(body, mimetype=mime, headers={'Cache-Control': 'no-store'})


@app.route('/api/teletext/feed-check', methods=['POST'])
def api_teletext_feed_check():
    """What an RSS address answers with, before it is put in the service."""
    import re
    import teletext_feeds
    url = str((request.json or {}).get('url') or '').strip()
    if not re.match(r'https?://[^/\s]+', url, re.I):
        return jsonify({'error': 'The address must begin with http:// or https://.'}), 400
    got = teletext_feeds._fetch_one_feed({'name': 'check', 'url': url})
    if not got:
        return jsonify({'error': 'Nothing came back that could be read as headlines.'}), 400
    return jsonify({'count': len(got), 'titles': [i['title'] for i in got[:5]]})


@app.route('/api/teletext/places', methods=['GET'])
def api_teletext_places():
    """Towns of a name, anywhere, for the weather: Open-Meteo's own list."""
    import requests
    name = (request.args.get('q') or '').strip()[:60]
    if len(name) < 2:
        return jsonify({'places': []})
    try:
        r = requests.get('https://geocoding-api.open-meteo.com/v1/search', params={'name': name, 'count': 8, 'format': 'json'}, timeout=6)
        r.raise_for_status()
        found = r.json().get('results') or []
    except Exception:  # noqa: BLE001
        return jsonify({'error': 'The list of places is not answering. Try again shortly.'}), 502
    return jsonify({'places': [{'name': str(p.get('name', ''))[:16].upper(), 'lat': round(p['latitude'], 4), 'lon': round(p['longitude'], 4),
                                'where': ', '.join(x for x in (p.get('name'), p.get('admin1'), p.get('country')) if x)} for p in found]})


# ==================== In-app handbook ====================
# docs/help/*.md rendered in the UI, so the documentation is somewhere the
# operator actually is rather than only in the repo. The files stay plain
# markdown so they read fine on GitHub too.

HELP_DIR = Path('docs/help')

# Which group heading each doc sits under in the sidebar. Order here is the
# order shown; anything on disk but not listed is appended, so a new file
# cannot silently vanish from the nav.
_HELP_GROUPS = {
    '00-quick-start': 'Start here',
    '02-media-library': 'Building the channel',
    '05-junctions-continuity': 'Making it television',
    '09-live-control': 'Running it',
    '14-faq': 'Looking something up',
    '16-news-channel': 'Going further',
}

# Guides that live beside what they describe rather than in docs/help, but
# which the handbook links to. Served under /help too, so those links work here
# as well as on GitHub. Not in the sidebar.
_HELP_EXTRA = {
    'streaming': Path('docs/STREAMING.md'),
    'android-remote': Path('android/README.md'),
    'fire-tv': Path('android/firetv/README.md'),
}

# Chapters that have been renamed: an old bookmark still lands somewhere useful.
_HELP_MOVED = {
    '03-schedule': '04-schedule', '04-playout': '10-channels-output',
    '09-control-remotes': '09-live-control', '10-storage-maintenance': '13-maintenance',
    '11-faq': '14-faq',
}


def _help_links(html, base):
    """Point the relative links and pictures of a guide in folder `base` at
    where this app serves them. The files keep links that work on GitHub."""
    import posixpath
    import re
    extra = {p.as_posix(): slug for slug, p in _HELP_EXTRA.items()}

    def fix(m):
        attr, target, anchor = m.groups()
        full = posixpath.normpath(posixpath.join(base.as_posix(), target))
        if full.startswith('static/'):
            return f'{attr}="/{full}{anchor}"'
        if full in extra:
            return f'{attr}="/help/{extra[full]}{anchor}"'
        if posixpath.dirname(full) == HELP_DIR.as_posix() and full.endswith('.md'):
            return f'{attr}="/help/{posixpath.basename(full)[:-3]}{anchor}"'
        return m.group(0)

    return re.sub(r'(href|src)="(?![a-z][a-z0-9+.-]*:|/|#)([^"#]+)((?:#[^"]*)?)"', fix, html)


def _help_docs():
    """Every help doc as {slug, title, group}, index first."""
    import re
    out = []
    if not HELP_DIR.is_dir():
        return out
    files = sorted(HELP_DIR.glob('*.md'), key=lambda p: (p.stem != 'index', p.stem))
    for p in files:
        title = p.stem
        for line in p.read_text(encoding='utf-8').splitlines():
            if line.startswith('# '):
                title = line[2:].strip()
                break
        # Drop the leading number from the nav label — the order already says it.
        label = re.sub(r'^\d+\.\s*', '', title)
        out.append({'slug': p.stem, 'title': label, 'group': _HELP_GROUPS.get(p.stem)})
    return out


@app.route('/help')
@app.route('/help/<doc>')
def help_page(doc='index'):
    """Render one handbook page. `doc` comes off the URL, so it is matched
    against the files actually present rather than joined onto a path — a
    slug like '../../etc/passwd' must not reach the filesystem."""
    import markdown
    if doc in _HELP_MOVED:
        return redirect(f'/help/{_HELP_MOVED[doc]}')
    docs = _help_docs()
    if any(d['slug'] == doc for d in docs):
        path = HELP_DIR / f'{doc}.md'
    elif doc in _HELP_EXTRA and _HELP_EXTRA[doc].is_file():
        path = _HELP_EXTRA[doc]
    else:
        return render_template('help.html', title='Not found', docs=docs, current=None,
                               content='<h1>No such page</h1>'
                                       '<p>Pick one from the list on the left.</p>'), 404
    text = path.read_text(encoding='utf-8')
    html = markdown.markdown(text,
                             extensions=[f'markdown.extensions.{x}' for x in
                                         ('tables', 'fenced_code', 'toc', 'sane_lists')])
    html = _help_links(html, path.parent)
    # Wide tables scroll inside their own box rather than stretching the page.
    html = html.replace('<table>', '<div class="tablewrap"><table>').replace('</table>', '</table></div>')
    title = next((d['title'] for d in docs if d['slug'] == doc),
                 text.lstrip('# ').partition('\n')[0].strip())
    return render_template('help.html', title=title, docs=docs, current=doc, content=html)


# The colour-link bar is split into four equal quarters and each label is
# rendered as " {label}" padded/truncated to the quarter width, so one leading
# space is always spent. Derived from the renderer rather than written out, so
# a change to the page geometry can't leave this silently wrong.
FASTEXT_LABEL_MAX = (teletext.COLS // 4) - 1


def _validate_fastext_labels(labels):
    """Optional per-colour text shown INSTEAD of the page number on the
    fastext bar — "INDEX", "NEWS", "SPORT" rather than 100/200/300. Returns an
    error string, or None. Absent/empty is valid and means "show the number",
    which is what every existing page does."""
    if labels is None:
        return None
    if not isinstance(labels, dict):
        return 'fastext_labels must be an object'
    for color, text in labels.items():
        if color not in ('red', 'green', 'yellow', 'blue'):
            return 'fastext_labels must map red/green/yellow/blue to labels'
        if not isinstance(text, str):
            return 'each fastext label must be text'
        if len(text) > FASTEXT_LABEL_MAX:
            return (f'fastext label "{text}" is longer than {FASTEXT_LABEL_MAX} '
                    f'characters and would be cut off')
    return None


def _clean_fastext_labels(labels):
    """Only the colours that actually carry a label. An empty box means "go
    back to showing the page number", so it must not be stored as ""."""
    if not isinstance(labels, dict):
        return {}
    return {c: labels[c].strip() for c in ('red', 'green', 'yellow', 'blue')
            if isinstance(labels.get(c), str) and labels[c].strip()}


def _validate_page_payload(data):
    """Validate an editor page payload {title, template, fastext, subpages}.
    Returns an error string, or None if valid."""
    if not isinstance(data, dict):
        return 'Expected a page object'
    if not isinstance(data.get('title', ''), str):
        return 'title must be a string'
    template = data.get('template') or ''
    if template and template != teletext.OWN_LOOK and teletext.load_template(template) is None:
        return f'Unknown template "{template}"'
    fastext = data.get('fastext') or {}
    if not isinstance(fastext, dict):
        return 'fastext must be an object'
    for color, target in fastext.items():
        if color not in ('red', 'green', 'yellow', 'blue') or not isinstance(target, int):
            return 'fastext must map red/green/yellow/blue to page numbers'
    err = _validate_fastext_labels(data.get('fastext_labels'))
    if err:
        return err
    subpages = data.get('subpages')
    if not isinstance(subpages, list) or not subpages:
        return 'subpages must be a non-empty list'
    for i, sp in enumerate(subpages, start=1):
        rows = (sp or {}).get('rows')
        if not isinstance(rows, list) or not all(isinstance(r, (str, dict)) for r in rows):
            return f'Subpage {i}: rows must be a list of strings'
    return None


@app.route('/api/teletext/pages', methods=['GET'])
def api_teletext_pages():
    """All hand-authored pages plus the reserved dynamic ranges — the
    editor's page list."""
    pages = []
    made = _own_contents_note()
    for num in teletext.list_static_pages():
        raw = teletext.load_static_page(num) or {}
        pages.append({'page': num, 'title': raw.get('title', ''),
                      'template': raw.get('template'), 'subpages': len(raw.get('subpages') or [])})
    reserved = [{'from': lo, 'to': hi, 'what': what} for lo, hi, what in teletext.reserved_pages()]
    return jsonify({'pages': pages, 'reserved': reserved, 'contents': made})


@app.route('/api/teletext/pages/<int:page_num>', methods=['GET', 'POST', 'DELETE'])
def api_teletext_page_edit(page_num):
    """Raw JSON of one hand-authored page, for the editor (GET returns the
    stored source, unlike /api/teletext/<page>/info which is the rendered
    view). POST saves, DELETE removes."""
    path = teletext.pages_dir() / f'{page_num}.json'

    if request.method == 'GET':
        raw = teletext.load_static_page(page_num)
        if raw is None:
            return jsonify({'error': 'Page not found'}), 404
        return jsonify(raw)

    if not (100 <= page_num <= 899):
        return jsonify({'error': 'Page number must be 100-899'}), 400
    if teletext.is_reserved_page(page_num):
        return jsonify({'error': f'Page {page_num} is reserved for a live/dynamic page'}), 400

    if request.method == 'DELETE':
        if not path.exists():
            return jsonify({'error': 'Page not found'}), 404
        (teletext.pages_write_dir() / path.name).unlink()
        return jsonify({'status': 'deleted', 'page': page_num})

    data = request.json or {}
    err = _validate_page_payload(data)
    if err:
        return jsonify({'error': err}), 400
    import teletext_sections
    page = {'page': page_num, 'title': data.get('title', f'PAGE {page_num}')}
    if data.get('template'):
        page['template'] = data['template']
    if data.get('colour') in teletext_sections.COLOURS:
        page['colour'] = data['colour']
    if data.get('fastext'):
        page['fastext'] = data['fastext']
    labels = _clean_fastext_labels(data.get('fastext_labels'))
    if labels:
        page['fastext_labels'] = labels
    page['subpages'] = [{'subpage': i + 1, 'rows': (sp or {}).get('rows', [])}
                        for i, sp in enumerate(data['subpages'])]
    # Writes fork to this channel's own pages — see teletext.pages_write_dir.
    # `path` above is the READ location, which for an inheriting channel is the
    # shared set, so saving through it would edit the original station's page.
    write_dir = teletext.pages_write_dir()
    write_dir.mkdir(parents=True, exist_ok=True)
    with open(write_dir / f'{page_num}.json', 'w') as f:
        json.dump(page, f, indent=2)
    return jsonify({'status': 'saved', 'page': page_num})


@app.route('/api/teletext/preview', methods=['POST'])
def api_teletext_preview():
    """Render an unsaved editor draft to a PNG — same pipeline as a saved
    page (template applied, markup parsed) so the preview is exact."""
    data = request.json or {}
    page_num = int(data.get('page') or 100)
    title = data.get('title') or f'PAGE {page_num}'
    import teletext_config
    import teletext_service
    part, parts = int(data.get('subpage') or 1), int(data.get('total_subpages') or 1)
    page = teletext_service.dress(page_num, title, data.get('rows') or [], data, teletext_config.load_teletext_config(), part, parts)
    body, mime = teletext.page_to_image_bytes(page_num, title, page['rows'], subpage=part, total_subpages=parts,
                                              fastext=page['fastext'], fastext_labels=page['fastext_labels'],
                                              reveal=data.get('reveal', True))
    return Response(body, mimetype=mime, headers={'Cache-Control': 'no-store'})


@app.route('/api/teletext/templates', methods=['GET'])
def api_teletext_templates():
    templates = []
    for name in teletext.list_templates():
        tpl = teletext.load_template(name) or {}
        templates.append({'name': name, 'description': tpl.get('description', ''),
                          'header': tpl.get('header', []), 'footer': tpl.get('footer', []),
                          'fastext': tpl.get('fastext', {}), 'fastext_labels': tpl.get('fastext_labels', {})})
    return jsonify({'templates': templates})


@app.route('/api/teletext/templates/<name>', methods=['POST', 'DELETE'])
def api_teletext_template_edit(name):
    import re as _re
    if not _re.fullmatch(r'[a-z0-9_-]{1,32}', name):
        return jsonify({'error': 'Template name must be lowercase letters, digits, - or _'}), 400
    path = teletext.TEMPLATES_DIR / f'{name}.json'

    if request.method == 'DELETE':
        if not path.exists():
            return jsonify({'error': 'Template not found'}), 404
        path.unlink()
        return jsonify({'status': 'deleted', 'name': name})

    data = request.json or {}
    for key in ('header', 'footer'):
        lines = data.get(key, [])
        if not isinstance(lines, list) or not all(isinstance(l, str) for l in lines):
            return jsonify({'error': f'{key} must be a list of strings'}), 400
        if len(lines) > 20:
            return jsonify({'error': f'{key} too long (max 20 rows)'}), 400
    err = _validate_fastext_labels(data.get('fastext_labels'))
    if err:
        return jsonify({'error': err}), 400
    tpl = {'description': str(data.get('description', '')),
           'header': data.get('header', []), 'footer': data.get('footer', []),
           'fastext': data.get('fastext') or {},
           # A template's labels apply to every page using it unless that page
           # sets its own — see teletext.load_static_page's fallback.
           'fastext_labels': _clean_fastext_labels(data.get('fastext_labels'))}
    teletext.TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
    with open(path, 'w') as f:
        json.dump(tpl, f, indent=2)
    return jsonify({'status': 'saved', 'name': name})


@app.route('/api/teletext/graphics', methods=['GET'])
def api_teletext_graphics():
    """Named, reusable mosaic-graphic assets (see teletext.py's "mosaic
    graphics" section) — the Graphics tab's asset list, and the Pages tab's
    "insert graphic" picker."""
    graphics = []
    for name in teletext.list_graphics():
        g = teletext.load_graphic(name) or {}
        graphics.append({'name': name, 'description': g.get('description', ''),
                         'cols': g.get('cols'), 'rows': g.get('rows')})
    return jsonify({'graphics': graphics})


@app.route('/api/teletext/graphics/<name>', methods=['GET', 'POST', 'DELETE'])
def api_teletext_graphic_edit(name):
    import re as _re
    if not _re.fullmatch(r'[a-z0-9_-]{1,32}', name):
        return jsonify({'error': 'Graphic name must be lowercase letters, digits, - or _'}), 400
    path = teletext.GRAPHICS_DIR / f'{name}.json'

    if request.method == 'GET':
        g = teletext.load_graphic(name)
        if g is None:
            return jsonify({'error': 'Graphic not found'}), 404
        return jsonify(g)

    if request.method == 'DELETE':
        if not path.exists():
            return jsonify({'error': 'Graphic not found'}), 404
        path.unlink()
        return jsonify({'status': 'deleted', 'name': name})

    data = request.json or {}
    err = teletext.validate_graphic(data)
    if err:
        return jsonify({'error': err}), 400
    g = {'description': str(data.get('description', '')),
         'cols': data['cols'], 'rows': data['rows'], 'pixels': data['pixels']}
    teletext.GRAPHICS_DIR.mkdir(parents=True, exist_ok=True)
    with open(path, 'w') as f:
        json.dump(g, f, indent=2)
    return jsonify({'status': 'saved', 'name': name})


@app.route('/api/teletext/graphics/preview', methods=['POST'])
def api_teletext_graphic_preview():
    """Render an unsaved graphic draft standalone (just the picture itself,
    not embedded in a page) — the Graphics tab's live preview."""
    data = request.json or {}
    err = teletext.validate_graphic(data)
    if err:
        return jsonify({'error': err}), 400
    import io
    from PIL import Image, ImageDraw
    img = Image.new('RGB', (data['cols'] * teletext.CELL_W, data['rows'] * teletext.CELL_H),
                    teletext.PALETTE['black'])
    draw = ImageDraw.Draw(img)
    teletext._draw_mosaic(draw, 0, 0, data)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return Response(buf.getvalue(), mimetype='image/png', headers={'Cache-Control': 'no-store'})


@app.route('/api/teletext/graphics/digitise', methods=['POST'])
def api_teletext_graphic_digitise():
    """Turn an uploaded photo into a starting-point mosaic pixel grid at the
    Graphics tab's current canvas size — real teletext services called this
    "digitising" a picture. Returns a draft {cols, rows, pixels} for the user
    to review/hand-tweak before saving, same as everywhere else in the
    editor; nothing is saved here."""
    file = request.files.get('image')
    if not file:
        return jsonify({'error': 'No image uploaded'}), 400
    cols = request.form.get('cols', 10, type=int)
    rows = request.form.get('rows', 6, type=int)
    dither = request.form.get('dither', '1') not in ('0', 'false', 'no')
    if not (1 <= cols <= teletext.MAX_GRAPHIC_COLS) or not (1 <= rows <= teletext.MAX_GRAPHIC_ROWS):
        return jsonify({'error': 'cols/rows out of range'}), 400
    from PIL import Image
    try:
        img = Image.open(file.stream)
        img.load()
    except Exception:  # noqa: BLE001
        return jsonify({'error': 'Could not read that image'}), 400
    pixels = teletext.digitise_image(img, cols, rows, dither=dither)
    return jsonify({'cols': cols, 'rows': rows, 'pixels': pixels})


@app.route('/api/teletext/quiz', methods=['GET', 'POST'])
def api_teletext_quiz():
    """This channel's quiz questions — GET the current ones, POST a
    replacement."""
    import teletext_quiz
    if request.method == 'GET':
        return jsonify(teletext_quiz.load_quiz())
    data = request.json or {}
    err = teletext_quiz.validate_quiz(data)
    if err:
        return jsonify({'error': err}), 400
    teletext_quiz.save_quiz({'title': data.get('title') or 'QUIZ',
                             'intro': data.get('intro', []),
                             'questions': data['questions']})
    return jsonify({'status': 'saved', 'questions': len(data['questions'])})


@app.route('/api/teletext/config', methods=['GET'])
def api_get_teletext_config():
    """Teletext settings: the status-bar header text, which pages the
    overnight closedown loop cycles through, news RSS feeds, the weather
    page's location(s), and an optional backing-music source."""
    import teletext_config
    import teletext_looks
    cfg = teletext_config.load_teletext_config()
    # Served normalised (always a 3-digit string, or "" for none) rather than
    # raw, so the Control Desk keypad and remote_actions can't end up
    # disagreeing about the same setting — a hand-edited `150` is a JSON
    # number, and a browser comparing it against typed digits would miss.
    cfg['subtitles_page'] = teletext_config.subtitles_page(cfg)
    cfg['carousel'] = teletext_config.news_carousel(cfg)        # [its page, first, last], or null
    cfg['look_now'] = teletext_looks.of(cfg)
    cfg['location_presets'] = teletext_config.UK_LOCATION_PRESETS
    # Any configured media source can hold music — there's no dedicated
    # "music" source type, just whichever folder the user points one at.
    cfg['music_sources'] = list(media_scanner.sources.keys())
    cfg['default_music'] = bool(teletext_config.our_music())
    # Any of them will do for the music, and the page says so when it is not one this channel draws from.
    import channels
    own = channels.sources_for()
    cfg['music_not_ours'] = [] if own is None else [s for s in cfg['music_sources'] if s not in own]
    return jsonify(cfg)


def _validate_weather_map(weather_map):
    import teletext_config
    if not isinstance(weather_map, dict):
        return 'weather_map must be an object'
    outline = weather_map.get('outline')
    if not isinstance(outline, list) or len(outline) != teletext_config.MAP_ROWS:
        return f'weather_map.outline must be {teletext_config.MAP_ROWS} rows'
    if not all(isinstance(r, str) for r in outline):
        return 'weather_map.outline rows must be strings'
    cities = weather_map.get('cities')
    if not isinstance(cities, list):
        return 'weather_map.cities must be a list'
    for i, c in enumerate(cities, start=1):
        if not isinstance(c, dict) or not (c.get('name') or '').strip():
            return f'weather_map.cities[{i}]: needs a name'
        if not all(isinstance(c.get(k), (int, float)) for k in ('lat', 'lon', 'row', 'col')):
            return f'weather_map.cities[{i}]: needs numeric lat/lon/row/col'
    return None


@app.route('/api/teletext/config', methods=['POST'])
def api_save_teletext_config():
    import teletext_config
    data = request.json or {}
    patch = {k: data[k] for k in (
        'header_text', 'night_pages', 'news_feeds', 'max_news_stories',
        'weather_location', 'weather_map', 'music_source', 'music_volume_db',
        'page_scan', 'subpage_dwell_seconds', 'subtitles_page',
        'carousel_page', 'carousel_first_page', 'carousel_last_page',
    ) if k in data}
    if any(not (isinstance(p, list) and p and isinstance(p[0], int)) for p in patch.get('night_pages') or []):
        return jsonify({'error': 'The overnight pages must be page numbers.'}), 400
    if 'weather_location' in patch:
        err = _bad_place(patch['weather_location'])
        if err:
            return jsonify({'error': err}), 400
    if 'weather_map' in patch:
        err = _validate_weather_map(patch['weather_map'])
        if err:
            return jsonify({'error': err}), 400
    cfg = teletext_config.save_teletext_config(patch)
    return jsonify({'status': 'saved', 'config': cfg})


@app.route('/api/teletext/weather-map/default', methods=['GET'])
def api_teletext_weather_map_default():
    """The factory UK outline/cities — the Weather Map editor's "Reset to
    default" action."""
    import teletext_config
    return jsonify(teletext_config.default_weather_map())


@app.route('/api/teletext/weather-map/preview', methods=['POST'])
def api_teletext_weather_map_preview():
    """Render an unsaved Weather Map draft {outline, cities} as a PNG, same
    as /api/teletext/preview but for the map editor's own live-fetch path
    (teletext_feeds.preview_weather_map_rows)."""
    import teletext_feeds
    data = request.json or {}
    err = _validate_weather_map(data)
    if err:
        return jsonify({'error': err}), 400
    import teletext_config
    import teletext_looks
    rows = teletext_feeds.preview_weather_map_rows(data.get('outline') or [], data.get('cities') or [])
    title = teletext_feeds.map_title(data.get('title'))
    rows = teletext_looks.page(teletext_looks.of(), title, 400, 'blue', rows)
    body, mime = teletext.page_to_image_bytes(400, title, rows)
    return Response(body, mimetype=mime, headers={'Cache-Control': 'no-store'})


@app.route('/api/teletext/night-pages/candidates', methods=['GET'])
def api_teletext_night_page_candidates():
    """The pages that could go round overnight: this channel's sections and the
    pages written for it. Not the quiz, which needs somebody to play it. A page
    of headlines brings its stories along (teletext_video._expand_night_specs)."""
    import teletext_config
    import teletext_sections
    pages = [{'page': 100, 'subpage': 1, 'label': '100 Contents'}]
    for sec in teletext_sections.showing():
        if sec['kind'] != 'quiz':
            name = teletext.nice(teletext.expand_station(sec['title']))
            pages.append({'page': sec['page'], 'subpage': 1, 'label': f"{sec['page']} {name}" + (' and its stories' if sec['kind'] == 'feed' else '')})
    have = {p['page'] for p in pages}
    pages += [{'page': n, 'subpage': 1, 'label': f"{n} {(teletext.load_static_page(n) or {}).get('title') or 'your own page'}"}
              for n in teletext.list_static_pages() if n not in have]
    return jsonify({'pages': pages, 'usual': [p for p, _ in teletext_config.night_pages({**teletext_config.load_teletext_config(), 'night_pages': []})]})


def _label_wished(folder):
    """A title on the wish list is being filed: tag its folder with its type."""
    import wish_list
    try:
        wish_list.label_folder(folder, media_scanner)
    except Exception:  # noqa: BLE001 — a missing tag must not cost the download
        logger.exception("Could not tag %s", folder)


def _wish_list_now(w=None):
    """This channel's wish list with everything the page shows beside it."""
    import channels
    import shutil
    import wish_list
    number = channels.editing_number()
    w = w or wish_list.load(number)
    sources = media_scanner.sources
    have = wish_list.owned(w, media_scanner, number)
    folder = wish_list.base(w, sources)
    out = {'titles': [{**t, **have[t['id']], 'dest': str(wish_list.folder_for(t, w, sources) or '')}
                      for t in w['titles']],
           'folder': str(folder or ''), 'ready': False, 'free': None, 'also_on': [],
           'channel': (channels.get(number) or {}).get('name') or 'this channel',
           'offer': wish_list.offer(sources, number), 'starters': wish_list.starters()}
    # Asked of the source first: a drive that has stalled would hang the page.
    if folder and media_scanner._source_readable(w['source'], str(sources[w['source']]['path'])):
        out['ready'] = folder.is_dir()
        out['also_on'] = wish_list.also_on(w, sources, number)
        try:
            out['free'] = shutil.disk_usage(sources[w['source']]['path']).free
        except OSError:
            pass
    return jsonify(out)


@app.route('/api/wish-list', methods=['GET'])
def api_wish_list():
    """What this channel would like to have, and what of it is in the library
    already: see wish_list.py."""
    return _wish_list_now()


@app.route('/api/wish-list/<what>', methods=['POST'])
def api_wish_list_change(what):
    """`title` adds or changes one, `remove` takes one off (its files stay),
    `starter` adds a ready-made list, `folder` makes the channel's own folder."""
    import channels
    import wish_list
    data = request.get_json(silent=True)
    data = data if isinstance(data, dict) else {}
    number = channels.editing_number()
    try:
        if what == 'title':
            r = wish_list.put(data, number)
        elif what == 'remove':
            r = wish_list.drop(str(data.get('id') or ''), number)
        elif what == 'starter':
            r = wish_list.add_starter(str(data.get('id') or ''), number)
        elif what == 'folder':
            r = wish_list.set_up(str(data.get('source') or ''), data.get('folder'), media_scanner.sources, number)
        else:
            return jsonify({'error': 'Not found'}), 404
    except (OSError, ValueError):
        logger.exception("The wish list could not be changed")
        return jsonify({'error': 'The list could not be read or saved, so nothing was changed'}), 500
    return (jsonify(r), 400) if r.get('error') else _wish_list_now(r)


@app.route('/api/downloads/playlist', methods=['GET'])
def api_downloads_playlist():
    """What is in the YouTube playlist at ?url=, so it can be seen before any of
    it is downloaded: {title, total, videos: [{url, title, duration, have}]}."""
    from urllib.parse import urlsplit
    import library_index
    import youtube_archive
    import youtube_download
    url = (request.args.get('url') or '').strip()
    try:
        parts = urlsplit(url)
        host = (parts.hostname or '').lower()
    except ValueError:
        parts, host = None, ''
    if not parts or parts.scheme != 'https' or not (host == 'youtube.com' or host.endswith('.youtube.com')):
        return jsonify({'error': 'That is not a YouTube playlist'}), 400
    try:
        got = youtube_archive.list_playlist(url)
    except Exception as e:  # noqa: BLE001
        logger.exception("Could not list playlist %s", url)
        return jsonify({'error': f'YouTube would not list it: {e}'}), 502
    import download_queue
    asked = download_queue.asked_for()
    try:
        idx = library_index.get(media_scanner, youtube_download.STAGING_DIR)
    except Exception:  # noqa: BLE001 — a failed check must not cost the list
        logger.exception("Duplicate check failed")
        idx = None
    videos = [{'url': f"https://www.youtube.com/watch?v={e['id']}", 'title': e.get('title') or e['id'],
               'channel': e.get('channel') or e.get('uploader'), 'duration': e.get('duration'),
               'duration_str': _fmt_duration(e.get('duration')), 'is_playlist': False,
               'have': (idx.match(e['id'], e.get('title')) if idx else None) or asked.get(e['id'])}
              for e in got['entries']]
    return jsonify({'title': got['title'], 'total': got['total'], 'videos': videos})


@app.route('/api/downloads/fetch', methods=['POST'])
def api_downloads_fetch():
    """Queue a download of a single video or playlist URL. Body: {url, dest?}.
    Downloads still run one at a time, but submitting another no longer fails —
    it joins the queue (see download_queue.py)."""
    import download_queue
    data = request.json or {}
    url = (data.get('url') or '').strip()
    dest = (data.get('dest') or '').strip()  # empty = staging folder (sort later)
    if not url:
        return jsonify({'error': 'url is required'}), 400
    if not (url.startswith('http://') or url.startswith('https://')):
        return jsonify({'error': 'url must start with http:// or https://'}), 400
    job = download_queue.enqueue('url', url=url, dest=dest)
    _label_wished(dest)
    return jsonify({'status': 'queued', 'job': job})


@app.route('/api/downloads/fetch', methods=['GET'])
def api_downloads_status():
    """Poll the running (or most recently finished) download job. Kept in the
    original single-job shape so the existing progress display keeps working;
    /api/downloads/queue is the whole list."""
    import download_queue
    job = download_queue.current_job()
    if job is None:
        return jsonify({'status': 'idle', 'url': None, 'progress': None,
                        'summary': None, 'error': None})
    return jsonify(job)


@app.route('/api/downloads/queue', methods=['GET'])
def api_downloads_queue():
    """The whole download queue: waiting and running jobs in the order they'll
    run, then finished ones newest-first."""
    import download_queue
    import youtube_login
    return jsonify({'jobs': download_queue.list_jobs(), 'hold': download_queue.hold(),
                    'login': youtube_login.public()})


@app.route('/api/downloads/youtube-login', methods=['GET', 'POST', 'DELETE'])
def api_downloads_youtube_login():
    """Whether there is a YouTube login for downloads; put one in ({cookies}), or take it
    away. What is in it is never sent back. See youtube_login.py."""
    import download_queue
    import youtube_login
    if request.method == 'POST':
        try:
            youtube_login.save((request.get_json(silent=True) or {}).get('cookies'))
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        except OSError:
            logger.exception("Could not save the YouTube login")
            return jsonify({'error': 'It could not be saved'}), 500
        # It may well be let in now: no need to wait out the last refusal.
        return jsonify({**youtube_login.public(), 'trying': download_queue.go_now()})
    if request.method == 'DELETE':
        youtube_login.remove()
    return jsonify(youtube_login.public())


@app.route('/api/downloads/queue/go', methods=['POST'])
def api_downloads_queue_go():
    """Try YouTube again now, instead of when the wait after a refusal is over."""
    import download_queue
    if not download_queue.go_now():
        return jsonify({'error': 'Nothing is being held back'}), 409
    return jsonify({'status': 'trying'})


@app.route('/api/downloads/queue/<int:job_id>', methods=['DELETE'])
def api_downloads_queue_cancel(job_id):
    """Cancel a download. A waiting job is dropped; a running one is abandoned
    at its next progress callback, keeping whatever it had already finished."""
    import download_queue
    try:
        job = download_queue.cancel(job_id)
    except KeyError as e:
        return jsonify({'error': str(e)}), 404
    except ValueError as e:
        return jsonify({'error': str(e)}), 409
    return jsonify({'status': 'cancelling' if job['status'] == 'running' else 'cancelled',
                    'job': job})


@app.route('/api/downloads/queue/<int:job_id>/items/<int:index>', methods=['DELETE'])
def api_downloads_queue_skip_item(job_id, index):
    """Skip one video in a multi-video download; the rest carry on."""
    import download_queue
    try:
        job = download_queue.skip_item(job_id, index)
    except KeyError as e:
        return jsonify({'error': str(e)}), 404
    except ValueError as e:
        return jsonify({'error': str(e)}), 409
    return jsonify({'status': job['items'][index]['status'], 'job': job})


@app.route('/api/downloads/queue/<int:job_id>/retry', methods=['POST'])
@app.route('/api/downloads/queue/<int:job_id>/items/<int:index>/retry', methods=['POST'])
def api_downloads_queue_retry(job_id, index=None):
    """Try a failed video again, or every failed one in a download."""
    import download_queue
    try:
        job = download_queue.retry(job_id, index)
    except KeyError as e:
        return jsonify({'error': str(e)}), 404
    except ValueError as e:
        return jsonify({'error': str(e)}), 409
    return jsonify({'status': 'queued', 'job': job})


@app.route('/api/downloads/queue/finished', methods=['DELETE'])
def api_downloads_queue_clear():
    """Clear finished/cancelled jobs out of the list."""
    import download_queue
    return jsonify({'status': 'cleared', 'removed': download_queue.clear_finished()})


def _fmt_duration(seconds):
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return None
    m, s = divmod(total, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


@app.route('/api/downloads/search', methods=['GET'])
def api_downloads_search():
    """Search YouTube for personal-use candidates to pick from (tick +
    Download Selected in the UI) — reuses the same yt-dlp search already
    built for the old period-archive agent.

    Query params: q, max (default 15), kind ("videos"|"playlists"|"both"), and
    min_secs/max_secs to keep only clips of a given length. The length filter
    applies to VIDEOS only: YouTube gives no duration for a playlist in a search
    listing, so filtering playlists by length would mean opening every one of
    them. Playlists are therefore always kept when they've been asked for."""
    q = (request.args.get('q') or '').strip()
    if not q:
        return jsonify({'results': []})
    try:
        max_results = min(max(int(request.args.get('max', 15) or 15), 1), 30)
    except ValueError:
        max_results = 15
    kind = request.args.get('kind') or 'videos'
    if kind not in ('videos', 'playlists', 'both'):
        kind = 'videos'

    def _secs(name):
        raw = request.args.get(name)
        if raw in (None, ''):
            return None
        try:
            v = int(float(raw))
        except ValueError:
            return None
        return v if v > 0 else None
    min_secs, max_secs = _secs('min_secs'), _secs('max_secs')

    import youtube_archive
    # Length filtering happens on results YouTube has already chosen, so asking
    # for exactly `max_results` and then discarding most of them leaves an
    # almost-empty table — searching "1980s uk tv advert" for clips under 90s
    # matched none of the first 8, which were all hour-long compilations. Ask
    # for more when a filter is on, then trim back to what was requested.
    fetch = max_results if not (min_secs or max_secs) else min(max_results * 4, 60)
    try:
        entries = youtube_archive.search_youtube(q, max_results=fetch, kind=kind)
    except Exception as e:  # noqa: BLE001
        logger.exception("YouTube search failed for %r", q)
        return jsonify({'error': str(e)}), 500
    results = []
    for e in entries:
        if not e or not e.get('id'):
            continue
        is_playlist = bool(e.get('is_playlist'))
        duration = e.get('duration')
        if not is_playlist and (min_secs or max_secs):
            # A video with no duration at all (rare, but live/premiere entries
            # do it) can't be judged, so it's dropped rather than smuggled
            # through a filter the user explicitly asked for.
            if duration is None:
                continue
            if min_secs and duration < min_secs:
                continue
            if max_secs and duration > max_secs:
                continue
        thumbs = e.get('thumbnails') or []
        url = e.get('url') or (f"https://www.youtube.com/playlist?list={e['id']}" if is_playlist
                               else f"https://www.youtube.com/watch?v={e['id']}")
        results.append({
            'id': e['id'],
            'title': e.get('title') or e['id'],
            'url': url,
            'is_playlist': is_playlist,
            'duration': duration,
            'duration_str': _fmt_duration(duration) if not is_playlist else '',
            'channel': e.get('channel') or e.get('uploader'),
            'thumbnail': e.get('thumbnail') or (thumbs[-1].get('url') if thumbs else None),
        })
    if kind == 'both':
        # search_youtube returns all the videos and then all the playlists, so
        # simply truncating to max_results showed videos only. Interleave, so
        # asking for both actually gets you both.
        vids = [r for r in results if not r['is_playlist']]
        lists = [r for r in results if r['is_playlist']]
        mixed = []
        for i in range(max(len(vids), len(lists))):
            if i < len(vids):
                mixed.append(vids[i])
            if i < len(lists):
                mixed.append(lists[i])
        results = mixed
    results = results[:max_results]
    # Flag anything the station already has — the same video, or what looks
    # like another upload of it — before it gets downloaded twice.
    try:
        import library_index
        import youtube_download
        import download_queue
        asked = download_queue.asked_for()
        idx = library_index.get(media_scanner, youtube_download.STAGING_DIR)
        for r in results:
            if not r['is_playlist']:
                r['have'] = idx.match(r['id'], r['title']) or asked.get(r['id'])
    except Exception:  # noqa: BLE001 — a failed check must not cost the search
        logger.exception("Duplicate check failed")
    return jsonify({'results': results})


@app.route('/api/downloads/check', methods=['GET'])
def api_downloads_check():
    """Is the video at ?url= (a YouTube link) already in the library or
    staging? {have: {kind, path, name} | null}. By id only — a bare link has
    no title to compare until it is fetched."""
    import library_index
    import youtube_download
    vid = library_index.video_id_from_url(request.args.get('url') or '')
    if not vid:
        return jsonify({'have': None, 'id': None})
    idx = library_index.get(media_scanner, youtube_download.STAGING_DIR)
    return jsonify({'have': idx.match(vid, None), 'id': vid})


@app.route('/api/downloads/fetch-many', methods=['POST'])
def api_downloads_fetch_many():
    """Queue a download of several individually-picked video URLs (ticked from
    search results) into the staging folder/dest — the same queue as
    /api/downloads/fetch, just seeded with a list instead of one video/playlist
    URL. Body: {urls: [...], dest}."""
    import download_queue
    data = request.json or {}
    urls = [u.strip() for u in (data.get('urls') or []) if isinstance(u, str) and u.strip()]
    dest = (data.get('dest') or '').strip()
    if not urls:
        return jsonify({'error': 'No URLs selected'}), 400
    titles = data.get('titles') if isinstance(data.get('titles'), list) else None
    job = download_queue.enqueue('urls', urls=urls, dest=dest, titles=titles,
                                 label=f'{len(urls)} selected video(s)')
    _label_wished(dest)
    return jsonify({'status': 'queued', 'job': job})


def _library_video_ids() -> set:
    """YouTube ids of every finished file in the library — so a partial file
    in staging whose video has since been filed reads as a leftover, not as
    something still to download."""
    import youtube_download
    names = []
    for name in list(media_scanner.sources):
        try:
            names.extend(it.get('filename') or '' for it in media_scanner.scan_source(name))
        except Exception:  # noqa: BLE001 — one unreadable source isn't the rest
            continue
    return youtube_download.finished_ids_in(names)


@app.route('/api/downloads/staged', methods=['GET'])
def api_downloads_staged():
    """List media files sitting in the staging folder awaiting sorting, and
    the pieces of unfinished downloads — split into still-unfinished
    (`incomplete`) and leftovers of videos that have since finished
    (`leftovers`)."""
    import youtube_download
    pieces = youtube_download.list_incomplete(_library_video_ids())
    return jsonify({'files': youtube_download.list_staged(),
                    'incomplete': [p for p in pieces if not p['finished']],
                    'leftovers': [p for p in pieces if p['finished']]})


@app.route('/api/downloads/staged/incomplete', methods=['DELETE'])
def api_downloads_clear_incomplete():
    """Delete unfinished-download pieces nothing is writing. ?which=leftovers
    deletes only those of videos that have since finished."""
    import youtube_download
    return jsonify(youtube_download.clear_incomplete(
        finished_only=request.args.get('which') == 'leftovers',
        finished_ids=_library_video_ids()))


@app.route('/api/downloads/staged/file', methods=['GET'])
def api_downloads_staged_file():
    """Stream one staged file for the preview panel. Query: filename.

    PREVIEW ONLY — this serves bytes to the operator's browser and touches
    nothing on air. `conditional=True` is what makes it seekable: the browser
    asks for byte ranges as you scrub, rather than pulling a whole clip off the
    NAS before showing the first frame.

    _safe_staged_path resolves strictly inside the staging folder and rejects
    anything with a directory part, so a crafted `filename` can't reach a file
    elsewhere on the box."""
    import mimetypes
    import youtube_download
    try:
        target = youtube_download._safe_staged_path(request.args.get('filename', ''))
    except ValueError:
        abort(400)
    if not target.is_file():
        abort(404)
    mime = mimetypes.guess_type(target.name)[0] or 'application/octet-stream'
    return send_file(str(target), mimetype=mime, conditional=True)


@app.route('/api/graphics/dog-image', methods=['GET'])
def api_graphics_dog_image():
    """This channel's CURRENT on-screen logo, as an image, so the settings page
    can show what it actually looks like instead of a file path.

    Takes NO path from the caller — it reads the one this channel has
    configured — so there is nothing here to point at somebody else's files.
    Channel-scoped for free: graphics.get_config() resolves per call now, so
    the picture follows the station selected in the UI.
    """
    raw = str((graphics.get_config() or {}).get('dog_image') or '').strip()
    if not raw:
        abort(404)
    p = Path(raw)
    if not p.is_absolute():
        p = Path(__file__).resolve().parent / p
    try:
        p = p.resolve()
    except OSError:
        abort(404)
    if not p.is_file():
        abort(404)
    import mimetypes
    mime = mimetypes.guess_type(p.name)[0] or 'application/octet-stream'
    return send_file(str(p), mimetype=mime, conditional=True)


@app.route('/api/media/stream', methods=['GET'])
def api_media_stream():
    """Stream a library file for the preview panel. Query: source, path.

    PREVIEW ONLY, as with the staged-file route above — playing something here
    does not put it to air. Restricted to files that genuinely sit inside the
    named media source (_item_under_source resolves symlinks and compares real
    paths), so this can't be turned into a read-anything endpoint."""
    import mimetypes
    source = media_scanner.sources.get(request.args.get('source'))
    path = request.args.get('path')
    if not source or not path:
        return jsonify({'error': 'Unknown source or missing path'}), 400
    real = _item_under_source(source, path)
    if not real:
        return jsonify({'error': 'Path is not inside that source'}), 400
    p = Path(real)
    if not p.is_file():
        abort(404)
    mime = mimetypes.guess_type(p.name)[0] or 'application/octet-stream'
    return send_file(str(p), mimetype=mime, conditional=True)


_excerpt_lock = threading.Lock()
_excerpt_procs: list = []


@app.route('/api/media/excerpt', methods=['GET'])
def api_media_excerpt():
    """A few seconds of a library file as browser-playable MP4, made as it is
    sent. Query: source, path, start, end (seconds; at most 3 minutes).

    For auditioning a moment (a VT clock's cut, an episode boundary) in a file
    the browser can't open itself — an .mkv, an .avi: the Chernobyl episodes
    in the VT clock queue fetched and never played (2026-12-13). Small (360p),
    fragmented so it starts playing at once, and the encoder is killed when the
    browser lets go. PREVIEW ONLY, same source restriction as the stream route."""
    import subprocess as _sp
    source = media_scanner.sources.get(request.args.get('source'))
    path = request.args.get('path')
    if not source or not path:
        return jsonify({'error': 'Unknown source or missing path'}), 400
    real = _item_under_source(source, path)
    if not real or not Path(real).is_file():
        return jsonify({'error': 'Path is not inside that source'}), 400
    try:
        start = max(0.0, float(request.args.get('start') or 0))
        end = float(request.args.get('end') or (start + 15))
    except ValueError:
        return jsonify({'error': 'start and end must be seconds'}), 400
    dur = min(max(1.0, end - start), 180.0)
    cmd = ['nice', '-n', '10', 'ffmpeg', '-hide_banner', '-loglevel', 'error',
           '-ss', f'{start:.3f}', '-i', real, '-t', f'{dur:.3f}',
           '-map', '0:v:0', '-map', '0:a:0?', '-sn',
           '-vf', 'scale=-2:360', '-c:v', 'libx264', '-preset', 'ultrafast',
           '-tune', 'zerolatency', '-crf', '26', '-pix_fmt', 'yuv420p', '-g', '25',
           '-c:a', 'aac', '-b:a', '96k', '-ac', '2', '-threads', '2',
           '-movflags', 'frag_keyframe+empty_moov+default_base_moof', '-f', 'mp4', 'pipe:1']
    proc = _sp.Popen(cmd, stdout=_sp.PIPE, stderr=_sp.DEVNULL)
    with _excerpt_lock:
        # One audition at a time: a browser re-requesting (or the next card's
        # Play) supersedes the last, rather than stacking encoders on the Pi.
        for old in _excerpt_procs:
            if old.poll() is None:
                old.kill()
        _excerpt_procs[:] = [proc]

    def _send():
        try:
            while True:
                chunk = proc.stdout.read(64 * 1024)
                if not chunk:
                    break
                yield chunk
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()
    return Response(_send(), mimetype='video/mp4', headers={'Cache-Control': 'no-store'})


def _refresh_listing_for(folder):
    """Rescan, in the background, the library source a folder belongs to.

    The saved library listing now lasts a day (media_scanner.SCAN_TTL_SECONDS)
    instead of half an hour, so anything filed into the library from the
    download staging area has to announce itself — otherwise a programme moved
    in this afternoon would not be schedulable until tomorrow."""
    import metadata_store as _ms
    found = _ms.find_source_for_path(media_scanner.sources, str(Path(folder) / 'x'))
    if not found:
        return

    def work(name=found[0]):
        try:
            media_scanner.scan_source(name, force=True)
        except Exception:  # noqa: BLE001
            logger.exception("Refreshing %s after a move failed", name)
    threading.Thread(target=work, daemon=True, name="listing-refresh").start()


@app.route('/api/downloads/move', methods=['POST'])
def api_downloads_move():
    """Move a staged file into a destination folder. Body: {filename, dest}."""
    import youtube_download
    data = request.json or {}
    filename = data.get('filename', '')
    dest = data.get('dest', '')
    try:
        target = youtube_download.move_staged(filename, dest)
    except (ValueError, FileNotFoundError, NotADirectoryError, OSError) as e:
        return jsonify({'error': str(e)}), 400
    _label_wished(dest)
    _refresh_listing_for(Path(target).parent)
    return jsonify({'status': 'moved', 'path': str(target)})


@app.route('/api/downloads/delete', methods=['POST'])
def api_downloads_delete():
    """Delete a staged file. Body: {filename}."""
    import youtube_download
    data = request.json or {}
    try:
        youtube_download.delete_staged(data.get('filename', ''))
    except (ValueError, OSError) as e:
        return jsonify({'error': str(e)}), 400
    return jsonify({'status': 'deleted'})


@app.route('/api/downloads/move-many', methods=['POST'])
def api_downloads_move_many():
    """Bulk-move staged files. Body: {filenames: [...], dest} — dest can be
    any folder (an existing media source's path, or any other directory the
    Browse picker resolved, e.g. under a mounted NAS), not just the source
    dropdown list."""
    import youtube_download
    data = request.json or {}
    filenames = data.get('filenames') or []
    dest = data.get('dest', '')
    if not filenames:
        return jsonify({'error': 'no files selected'}), 400
    if not dest.strip():
        return jsonify({'error': 'destination folder is required'}), 400
    result = youtube_download.move_staged_many(filenames, dest)
    if result.get('moved'):
        _label_wished(dest)
        _refresh_listing_for(dest)
    return jsonify({'status': 'done', **result})


@app.route('/api/downloads/delete-many', methods=['POST'])
def api_downloads_delete_many():
    """Bulk-delete staged files. Body: {filenames: [...]}."""
    import youtube_download
    data = request.json or {}
    filenames = data.get('filenames') or []
    if not filenames:
        return jsonify({'error': 'no files selected'}), 400
    result = youtube_download.delete_staged_many(filenames)
    return jsonify({'status': 'done', **result})


@app.route('/api/browse-directories/mkdir', methods=['POST'])
def api_browse_directories_mkdir():
    """Create a new subfolder (optionally nested, e.g. "Promos/2026") under an
    existing directory. Powers the folder-picker's "+ New folder" button so
    Media Sources / download destinations aren't limited to folders that
    already exist on disk. Body: {parent, name}."""
    data = request.json or {}
    parent = (data.get('parent') or '').strip()
    name = (data.get('name') or '').strip().strip('/')
    if not parent or not name:
        return jsonify({'error': 'parent and name are required'}), 400
    parent_path = Path(parent)
    if not parent_path.is_dir():
        return jsonify({'error': 'parent folder does not exist'}), 400
    parent_resolved = parent_path.resolve()
    target = (parent_path / name).resolve()
    if target == parent_resolved or parent_resolved not in target.parents:
        return jsonify({'error': 'invalid folder name'}), 400
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return jsonify({'error': str(e)}), 400
    return jsonify({'status': 'created', 'path': str(target)})


@app.route('/api/network-mounts', methods=['GET'])
def api_network_mounts():
    """List currently mounted network shares (CIFS/SMB/NFS) for the folder picker."""
    net_types = {'cifs', 'smbfs', 'smb3', 'nfs', 'nfs4', 'fuse.sshfs', 'fuse.rclone'}
    mounts = []
    try:
        with open('/proc/mounts', 'r') as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3:
                    device, mountpoint, fstype = parts[0], parts[1], parts[2]
                    if fstype in net_types:
                        mounts.append({
                            'name': f"🌐 {Path(mountpoint).name or mountpoint}",
                            'path': mountpoint.replace('\\040', ' '),
                            'device': device,
                            'fstype': fstype,
                        })
    except Exception as e:
        logger.error(f"network-mounts error: {e}")
    return jsonify({'mounts': mounts})


@app.route('/api/schedule/generate', methods=['POST'])
def api_generate_schedule():
    """Start a weekly rebuild of the channel this request is editing, IN THE
    BACKGROUND, and return at once (202, with the job).

    It used to build the whole week inside this request -- minutes on the Pi --
    and hand the result back only to the page that asked, unsaved until that
    page accepted it. Leave the page and the week was lost (2026-11-16). Now
    rebuild_jobs runs it, every page shows it running, and whichever page is
    open when it finishes offers it for review (static/rebuild_watch.js;
    accept/discard via /api/rebuild-jobs/<id>/...)."""
    try:
        build = _week_builder(dict(request.json or {}))
    except _CannotBuild as e:
        return jsonify({'error': str(e), **e.more}), 400
    except Exception as e:
        logger.error(f"Schedule generation error: {e}", exc_info=True)
        return jsonify({'error': f'Generation failed: {str(e)}'}), 500
    import channels
    try:
        job = rebuild_jobs.start_week(channels.editing_number(), build)
    except rebuild_jobs.AlreadyRunning as e:
        return jsonify({'error': f"{e.job['channel_name']} is already being rebuilt — "
                                 f"it will pop up for review when it's ready",
                        'job': e.job}), 409
    return jsonify({'status': 'started', 'job': job}), 202


class _CannotBuild(Exception):
    """Why a week cannot be built, in words for the page; `.more` goes with it."""
    def __init__(self, why, **more):
        super().__init__(why)
        self.more = more


def _week_builder(data: dict):
    """build(progress) for rebuild_jobs.start_week, for the channel being edited.
    Everything read from the request or that channel's config is settled HERE; only
    the slow part is left to the job's thread, which is scoped to the same channel."""
    # What was not said is as this channel's Format has it: the setup wizard says nothing.
    own = auto_schedule.load_auto_generate_config()
    if not {'film_ratio', 'program_ratio'} & set(data):
        data.update({k: own[k] for k in ('film_ratio', 'program_ratio') if k in own})
    if not {'start_hour', 'end_hour', 'per_day_hours'} & set(data):
        data.update({k: own[k] for k in ('start_hour', 'end_hour', 'per_day_hours') if k in own})
    for k in ('genre_distribution', 'film_genre_distribution'):
        if k not in data and k in own:
            data[k] = own[k]

    # Get settings or use defaults
    start_hour = data.get('start_hour', 7)
    end_hour = data.get('end_hour', 24)
    film_ratio = data.get('film_ratio', 0.5)
    program_ratio = data.get('program_ratio', 0.5)
    # Per-day broadcast windows ({"saturday": {"start": 6, "end": 24}, ...});
    # days omitted fall back to start_hour/end_hour above.
    per_day_hours = auto_schedule.per_day_hours_tuples(
        {'per_day_hours': data.get('per_day_hours')})
    copy_ready_only = bool(data.get('copy_ready_only', False))

    # Validate ratios sum to ~1.0
    total = film_ratio + program_ratio
    if total < 0.9 or total > 1.1:
        raise _CannotBuild(f'Ratios must sum to 1.0 (got {total})')

    # Check media availability
    availability = schedule_generator.check_media_availability()

    from newsroom import desk as news_desk
    import channels
    import internet_tv
    if internet_tv.on():
        raise _CannotBuild('An Internet TV channel has no week to build: it shows its feed all the time')
    if not any(availability.values()) and not news_desk.on(channels.editing_number()):
        raise _CannotBuild('No media sources configured', availability=availability)

    # Configure generator. Idents aren't part of the mix — one already
    # plays automatically at every break/junction (advert_planner.py).
    distribution = {
        'films': film_ratio,
        'programs': program_ratio,
    }
    avoid_repeat_days = _avoid_repeat_days(data)
    genre_distribution = data.get('genre_distribution') or {}
    film_genre_distribution = data.get('film_genre_distribution') or {}

    def build(progress):
        generator = TVScheduleGenerator(
            media_scanner,
            content_distribution=distribution,
            hours=(start_hour, end_hour),
            per_day_hours=per_day_hours,
            copy_ready_only=copy_ready_only,
            avoid_repeat_days=avoid_repeat_days,
            genre_distribution=genre_distribution,
            film_genre_distribution=film_genre_distribution,
        )
        schedule = generator.generate_weekly_schedule(progress=progress)
        is_valid, validation_msg = generator.validate_schedule(schedule)
        if not is_valid:
            logger.warning(f"Generated schedule has issues: {validation_msg}")
        requirements = generator.estimate_required_media(schedule)
        return {
            'schedule': schedule,
            'availability': availability,
            'requirements': requirements,
            'message': validation_msg,
        }
    return build


@app.route('/api/channels/<int:number>/first-week', methods=['GET', 'POST'])
def api_first_week(number):
    """A new channel's first week (first_week.py). GET: how far along, and what is on.
    POST puts the generic Programme and Advert on it; with {"build": true} a week from
    the library then takes their place. A channel with programmes of its own is left alone."""
    import channels
    import first_week
    from newsroom import desk
    if not channels.exists(number):
        return jsonify({'error': f'No channel {number}'}), 404
    if request.method == 'GET':
        return jsonify(first_week.state(number))
    import internet_tv
    if internet_tv.on(number):
        return jsonify({'error': 'An Internet TV channel has no week to build'}), 409
    if not first_week.is_new(number):
        return jsonify({'error': 'This channel has a week of its own already'}), 409
    build, why_not = None, ''

    def save(day, slots):
        return _editing_scheduler(for_write=True).update_day_schedule(day, slots, weekly=True)
    with channels.scoped(number):
        if (request.json or {}).get('build') or desk.on(number):    # the news needs no library
            try:
                build = _week_builder({})
            except _CannotBuild as e:
                why_not = str(e)
    first_week.start(number, save, build, why_not)              # at it already: the page follows along
    return jsonify(first_week.state(number)), 202


@app.route('/api/rebuild-jobs', methods=['GET'])
def api_rebuild_jobs():
    """Every schedule rebuild running, waiting for review, or just finished --
    across ALL channels, whichever one this tab is editing. Polled by
    static/rebuild_watch.js on every page."""
    return jsonify({'jobs': rebuild_jobs.list_jobs()})


@app.route('/api/rebuild-jobs/<job_id>', methods=['GET'])
def api_rebuild_job(job_id):
    """One job, including the built week (for the review pop-up)."""
    job = rebuild_jobs.get(job_id, with_result=True)
    if not job:
        return jsonify({'error': 'No such rebuild'}), 404
    return jsonify(job)


@app.route('/api/rebuild-jobs/<job_id>/accept', methods=['POST'])
def api_rebuild_job_accept(job_id):
    """Save a built week to the channel it was built FOR -- not whichever
    channel the tab that accepts it happens to be editing. Day by day, through
    the same call the schedule editor's own save uses."""
    job = rebuild_jobs.claim_for_save(job_id)
    if not job:
        cur = rebuild_jobs.get(job_id, with_result=False)
        return jsonify({'error': 'That week has already been saved or discarded'
                        if cur else 'No such rebuild', 'job': cur}), 409
    import channels
    schedule = (job.get('result') or {}).get('schedule') or {}
    saved, failed = [], []
    with channels.scoped(job['channel']):
        for day in rebuild_jobs.WEEKDAYS:
            programs = schedule.get(day)
            if programs is None:
                continue
            try:
                # The regular week: a rebuild never overwrites a one-off date.
                if _editing_scheduler(for_write=True).update_day_schedule(day, programs, weekly=True):
                    saved.append(day)
                else:
                    failed.append(day)
            except Exception:  # noqa: BLE001
                logger.exception("Rebuild job %s: saving %s failed", job_id, day)
                failed.append(day)
    if failed:
        rebuild_jobs.release_claim(job_id)
        return jsonify({'error': f"Could not save {', '.join(d.title() for d in failed)} "
                                 f"— the week is still waiting, try again", 'failed': failed}), 500
    rebuild_jobs.finish_review(job_id, 'saved')
    logger.info("Rebuild job %s: %s week accepted and saved (%d days)",
                job_id, job['channel_name'], len(saved))
    return jsonify({'status': 'saved', 'channel': job['channel'], 'days': saved})


@app.route('/api/rebuild-jobs/<job_id>/dismiss', methods=['POST'])
def api_rebuild_job_dismiss(job_id):
    """Discard a week waiting for review, or clear a finished/failed notice."""
    job = rebuild_jobs.dismiss(job_id)
    if not job:
        return jsonify({'error': 'No such rebuild'}), 404
    return jsonify({'status': 'dismissed', 'job': job})


@app.route('/api/schedule/generate/<day>', methods=['POST'])
def api_generate_day_schedule(day):
    """Generate schedule for a specific day."""
    if day not in ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']:
        return jsonify({'error': f'Invalid day: {day}'}), 400

    data = request.json or {}

    start_hour = data.get('start_hour', 7)
    end_hour = data.get('end_hour', 24)
    film_ratio = data.get('film_ratio', 0.5)
    program_ratio = data.get('program_ratio', 0.5)
    per_day_hours = auto_schedule.per_day_hours_tuples(
        {'per_day_hours': data.get('per_day_hours')})
    copy_ready_only = bool(data.get('copy_ready_only', False))

    try:
        distribution = {
            'films': film_ratio,
            'programs': program_ratio,
        }
        generator = TVScheduleGenerator(
            media_scanner,
            content_distribution=distribution,
            hours=(start_hour, end_hour),
            per_day_hours=per_day_hours,
            copy_ready_only=copy_ready_only,
            avoid_repeat_days=_avoid_repeat_days(data),
            genre_distribution=data.get('genre_distribution') or {},
            film_genre_distribution=data.get('film_genre_distribution') or {},
        )

        # Don't schedule anything before the preceding day's own real overrun
        # finishes (its last programme, or its own trailing closedown) — else
        # this day's own early hours can list something direct_playout.run()
        # will just silently skip because yesterday is still legitimately
        # airing then. See generate_day_schedule's min_start_min.
        days_order = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']
        prev_day = days_order[(days_order.index(day) - 1) % 7]
        prev_slots = scheduler.get_day_schedule(prev_day) or []
        min_start = generator._overrun_into_next_day(prev_slots)
        # Count the rest of the saved week against each series' weekly cadence
        # — see auto_schedule.regenerate_day and
        # schedule_generator.seed_week_from_schedule.
        generator.seed_week_from_schedule(
            {d: scheduler.get_day_schedule(d) or [] for d in days_order}, exclude_day=day)
        programs = generator.generate_day_schedule(day, min_start_min=min_start)

        return jsonify({
            'status': 'generated',
            'day': day,
            'programs': programs
        })

    except Exception as e:
        logger.error(f"Day schedule generation error: {e}")
        return jsonify({'error': f'Generation failed: {str(e)}'}), 500


def _avoid_repeat_days(data):
    """How far back the generator should avoid reusing a title. Taken from the
    request when the form sent it, else from the saved Auto-Generate setting,
    so a manual build and the nightly one behave the same."""
    try:
        if data and data.get('avoid_repeat_days') is not None:
            return float(data['avoid_repeat_days'])
    except (TypeError, ValueError):
        pass
    try:
        return float(auto_schedule.load_auto_generate_config().get('avoid_repeat_days', 14))
    except Exception:  # noqa: BLE001
        return 14.0


@app.route('/api/auto-generate/config', methods=['GET'])
def api_get_auto_generate_config():
    """Nightly schedule-refresh settings (see auto_schedule.py)."""
    return jsonify(auto_schedule.load_auto_generate_config())


@app.route('/api/auto-generate/config', methods=['POST'])
def api_update_auto_generate_config():
    """Update nightly schedule-refresh settings. Body: {enabled?, run_hour?, ...}."""
    data = request.json or {}
    cfg = auto_schedule.save_auto_generate_config(data)
    return jsonify({'status': 'updated', 'config': cfg})


@app.route('/api/auto-generate/run/<day>', methods=['POST'])
def api_auto_generate_run_day(day):
    """Regenerate ONE weekday now, using the saved Auto-Generate settings, and
    save it live (in-memory + schedule.json) — the manual equivalent of the
    nightly refresh, for a chosen day."""
    day = (day or "").lower()
    if day not in ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']:
        return jsonify({'error': f'Invalid day: {day}'}), 400
    cfg = auto_schedule.load_auto_generate_config()
    # The EDITING channel's schedule, not the shared singleton. `scheduler` is
    # pointed at whatever is ON AIR and is the same object playout holds, so
    # generating a day for another channel through it wrote the result over the
    # on-air station's schedule — reported 2026-08-12: asking for Channel B's
    # Monday replaced Channel A's Monday with 16 slots of Yes Minister, and channel
    # 4's own file stayed empty at 0. Recovered from config/history.
    #
    # for_write=True applies the reads-fall-back / writes-fork rule: a channel
    # with no schedule of its own READS the shared one, and saving forks a copy
    # rather than overwriting the station it was inheriting from. Same call the
    # manual schedule editor already uses.
    import channels
    sched = _editing_scheduler(for_write=True)
    # Registered so the rebuild indicator shows it running (rebuild_jobs).
    with rebuild_jobs.track('day', channels.editing_number(), [day]) as t:
        done = auto_schedule.regenerate_day(media_scanner, sched, cfg, day)
        t.ok = bool(done)
        if not done:
            t.message = f'Could not regenerate {day}'
    if not done:
        return jsonify({'error': f'Could not regenerate {day} — check the logs (no media, or save failed)'}), 500
    return jsonify({'status': 'regenerated', 'day': day,
                    'channel': channels.editing_number(),
                    'slots': len(sched.get_day_schedule(day) or [])})


@app.route('/api/enrichment', methods=['GET'])
def api_enrichment_status():
    """Library enrichment: settings, current run status, and how many items
    are still missing each category (thumbnail/breaks/tags/rating)."""
    return jsonify({
        'config': enrichment.load_config(),
        'status': enrichment.load_status(),
        'gaps': enrichment.count_gaps(media_scanner),
    })


@app.route('/api/enrichment/config', methods=['POST'])
def api_enrichment_config():
    """Update enrichment settings. Body: {enabled?, online_lookup_enabled?,
    omdb_api_key?, fill_thumbnails?/fill_breaks?/fill_tags?/fill_rating?,
    item_interval_seconds?, max_cheap_items_per_tick?, excluded_sources?}."""
    data = request.json or {}
    cfg = enrichment.save_config(data)
    return jsonify({'status': 'updated', 'config': cfg})


@app.route('/api/enrichment/run-now', methods=['POST'])
def api_enrichment_run_now():
    """Run one enrichment tick immediately instead of waiting for the next
    scheduled wake — same pacing/caps/busy-backoff as the background loop,
    just triggered on demand. Works even if the continuous loop is off
    ("run once" vs "keep running" are separate questions)."""
    def run():
        try:
            enrichment.run_one_tick(media_scanner, metadata_store, force=True)
        except Exception:  # noqa: BLE001
            logger.exception("Enrichment run-now crashed")
    threading.Thread(target=run, daemon=True).start()
    return jsonify({'status': 'started'})


@app.route('/api/enrichment/enrich-one', methods=['POST'])
def api_enrichment_enrich_one():
    """Look up ONE item's information right now, for the Library editor's
    button. Body: {source, path, force?}.

    Synchronous on purpose, unlike run-now: the operator is waiting on this
    one file and wants the fields to fill in front of them, so there is
    nothing to poll. Break detection is off in this path (see
    enrichment.enrich_now), which is what keeps it seconds rather than hours.
    Returns which fields actually changed, so the UI can say "nothing new"
    rather than implying success at a form that did not move."""
    data = request.json or {}
    source_name = data.get('source')
    path = data.get('path')
    source = media_scanner.sources.get(source_name)
    if not source or not path:
        return jsonify({'error': 'Unknown source or missing path'}), 400
    if not _item_under_source(source, path):
        return jsonify({'error': 'Path is not inside that source'}), 400
    result = enrichment.enrich_now(media_scanner, metadata_store, source_name, path,
                                   force=bool(data.get('force', True)))
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@app.route('/api/enrichment/search', methods=['POST'])
def api_enrichment_search():
    """Candidate titles for a typed query, for the Library editor's manual
    search. Body: {query}. Returns {results:[...]} — looks nothing up against
    a file and writes nothing; choosing is a separate call."""
    data = request.json or {}
    return jsonify(enrichment.search_titles(data.get('query') or ''))


@app.route('/api/enrichment/apply', methods=['POST'])
def api_enrichment_apply():
    """Write a CHOSEN OMDb entry's fields onto one item.
    Body: {source, path, imdb_id}."""
    data = request.json or {}
    source_name, path, imdb_id = data.get('source'), data.get('path'), data.get('imdb_id')
    source = media_scanner.sources.get(source_name)
    if not source or not path or not imdb_id:
        return jsonify({'error': 'Need source, path and imdb_id'}), 400
    if not _item_under_source(source, path):
        return jsonify({'error': 'Path is not inside that source'}), 400
    result = enrichment.apply_omdb_choice(media_scanner, metadata_store,
                                          source_name, path, imdb_id)
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@app.route('/api/subtitles', methods=['GET'])
def api_subtitles_status():
    """Subtitle generation: settings, what it is transcribing now, whether a
    transcriber is installed at all, and what is next in the queue."""
    return jsonify({**subtitle_queue.status(), 'adverts': advert_subtitles.status()})


@app.route('/api/subtitles/config', methods=['POST'])
def api_subtitles_config():
    """Update subtitle settings. Body: {enabled?, days_ahead?, threads?,
    nice?, check_interval_minutes?, realtime_factor?}."""
    cfg = subtitle_queue.save_config(request.json or {})
    return jsonify({'status': 'updated', 'config': cfg})


@app.route('/api/subtitles/run-now', methods=['POST'])
def api_subtitles_run_now():
    """Transcribe the most urgent queued programme now, without waiting for
    the next pass — and without needing the continuous worker switched on, so
    "do this one" and "keep doing them" stay separate questions."""
    def run():
        try:
            subtitle_queue.run_once(busy_when=_station_is_busy)
        except Exception:  # noqa: BLE001
            logger.exception("Subtitle run-now crashed")
    threading.Thread(target=run, daemon=True).start()
    return jsonify({'status': 'started'})


# --- local transcode: make unplayable formats playable ----------------------
@app.route('/api/transcode', methods=['GET'])
def api_transcode_status():
    """Local transcode: settings, what it is converting now, how much of the
    library is still to be checked, and whether it is allowed to run yet."""
    return jsonify(transcode_queue.status())


@app.route('/api/transcode/config', methods=['POST'])
def api_transcode_config():
    """Update transcode settings. Body: {enabled?, max_bit_depth?,
    convert_hevc?, night_start_hour?, night_end_hour?, max_load?,
    run_when_idle?, slow_by_day?, threads?, threads_closed?, nice?, crf?, preset?, max_height?,
    keep_originals?, check_interval_minutes?, probe_budget?}."""
    cfg = transcode_queue.save_config(request.json or {})
    return jsonify({'status': 'updated', 'config': cfg})


@app.route('/api/audio-health', methods=['GET'])
def api_audio_health():
    """What the station can see of its own sound: stream state, the recent
    stalls/dropouts/restarts, and whether it is set to recover by itself."""
    return jsonify(audio_health.status())


@app.route('/api/audio-health/config', methods=['POST'])
def api_audio_health_config():
    """Update audio-health settings. Body: {enabled?, action?,
    max_drops_per_sec?, sustain_samples?, sample_seconds?, cooldown_seconds?}."""
    cfg = audio_health.save_config(request.json or {})
    return jsonify({'status': 'updated', 'config': cfg})


@app.route('/api/tts-prime', methods=['GET'])
def api_tts_prime_status():
    """Overnight continuity priming: settings, what the last pass did, and
    what the stored plan covers."""
    import tts_prime_queue
    return jsonify(tts_prime_queue.status())


@app.route('/api/tts-prime/config', methods=['POST'])
def api_tts_prime_config():
    """Update overnight priming settings. Body: {enabled?, night_start_hour?,
    night_end_hour?, max_load?, run_when_idle?, lines_budget?,
    stop_before_window_end_minutes?, lift_core_cap?, check_interval_minutes?}."""
    import tts_prime_queue
    cfg = tts_prime_queue.save_config(request.json or {})
    return jsonify({'status': 'updated', 'config': cfg})


@app.route('/api/weather-fragments', methods=['GET'])
def api_weather_fragments_status():
    """The announcer's weather vocabulary: settings, how much of it is
    recorded per voice, and what the last pass did."""
    import weather_fragments
    return jsonify(weather_fragments.status())


@app.route('/api/weather-fragments/config', methods=['POST'])
def api_weather_fragments_config():
    """Update it. Body: {enabled?, night_start_hour?, night_end_hour?,
    night_only?, max_load?, pass_budget_minutes?, voices?, ...}."""
    import weather_fragments
    cfg = weather_fragments.save_config(request.json or {})
    return jsonify({'status': 'updated', 'config': cfg})


@app.route('/api/weather-fragments/run-now', methods=['POST'])
def api_weather_fragments_run_now():
    """Record whatever of the vocabulary is still missing, starting now.

    Skips the overnight/load gate but never the junction yield and never
    background priority — see weather_fragments.run_once. Resumable, so this
    can be stopped by switching the facility off and will pick up where it
    left off.

    `rebuild` re-harvests the inventory first, which is what to do after
    rewording a forecast or changing the weather map's towns: the recordings
    are keyed by what they say, so new wording simply shows up as missing."""
    import weather_fragments
    rebuild = bool((request.json or {}).get('rebuild'))

    def run():
        try:
            if rebuild:
                weather_fragments.rebuild()
            weather_fragments.run_once(direct_player, busy_when=_station_is_busy,
                                       force=True)
        except Exception:  # noqa: BLE001
            logger.exception("Weather fragment run-now crashed")
    threading.Thread(target=run, daemon=True, name="weather-fragments-now").start()
    return jsonify({'status': 'started'})


@app.route('/api/tts-prime/run-now', methods=['POST'])
def api_tts_prime_run_now():
    """Build tomorrow's continuity now, ignoring the overnight/load gate but
    never the junction yield — and never the core-cap lift, which stays
    closedown-only however this pass was started."""
    import tts_prime_queue

    def run():
        try:
            tts_prime_queue.run_once(direct_player, busy_when=_station_is_busy, force=True)
        except Exception:  # noqa: BLE001
            logger.exception("TTS prime run-now crashed")
    threading.Thread(target=run, daemon=True, name="tts-prime-now").start()
    return jsonify({'status': 'started'})


@app.route('/api/tts-metrics', methods=['GET'])
def api_tts_metrics():
    """Where the continuity synthesiser's time went.

    Cold Kokoro synthesis is the scarcest resource on this box (45-90s a line,
    strictly one at a time), and until now the only record of it was a line in
    the server log per generation — no way to say which KIND of line cost what,
    or how much of it was never aired. `?hours=` windows both reports."""
    try:
        import tts_metrics
        hours = float(request.args.get('hours') or 24)
    except (TypeError, ValueError):
        hours = 24.0
    return jsonify({'summary': tts_metrics.summary(hours),
                    'waste': tts_metrics.waste_report(hours)})


@app.route('/api/transcode/run-now', methods=['POST'])
def api_transcode_run_now():
    """Convert the next queued file now, ignoring the load/overnight gate but
    never the junction yield — "do this one" and "keep doing them" stay
    separate questions, same as the subtitle queue."""
    def run():
        try:
            transcode_queue.run_once(busy_when=_station_is_busy, force=True)
        except Exception:  # noqa: BLE001
            logger.exception("Transcode run-now crashed")
    threading.Thread(target=run, daemon=True).start()
    return jsonify({'status': 'started'})


# --- channels: several stations from one Pi --------------------------------
# The library, the caches and the box settings are shared; a channel is a
# number, a name, a subset of the sources it may schedule from, and its own
# config where it differs. See channels.py.

@app.route('/api/switched-off', methods=['GET'])
def api_switched_off():
    """Every library file that is switched off, across all sources, for the
    Library's Switched off review list: newest first where the time is known
    (switched off from the handset or the as-run log since 2026-12-11), then
    the rest by name."""
    import os
    from title_utils import clean_title
    rows = []
    for name, source in media_scanner.sources.items():
        root = source.get('path') or ''
        try:
            paths = sorted(media_scanner.disabled_paths(name))
        except Exception:  # noqa: BLE001
            continue
        for p in paths:
            try:
                m = metadata_store.load(name, root, p) or {}
            except Exception:  # noqa: BLE001
                m = {}
            if not m.get('disabled'):
                continue
            rows.append({
                'source': name, 'source_type': source.get('type') or '',
                'path': p, 'filename': os.path.basename(p),
                'folder': os.path.relpath(os.path.dirname(p), root) if root else os.path.dirname(p),
                'title': m.get('title') or clean_title(os.path.splitext(os.path.basename(p))[0]),
                'duration': m.get('duration'), 'thumbnail': m.get('thumbnail'),
                'disabled_at': m.get('disabled_at'), 'disabled_via': m.get('disabled_via'),
                'notes': m.get('notes') or '', 'exists': os.path.exists(p),
            })
    by_name = lambda r: (r['source'].lower(), r['folder'].lower(), r['filename'].lower())  # noqa: E731
    dated = sorted((r for r in rows if r['disabled_at']), key=lambda r: r['disabled_at'], reverse=True)
    undated = sorted((r for r in rows if not r['disabled_at']), key=by_name)
    return jsonify({'items': dated + undated})


@app.route('/api/control/switch-off', methods=['POST'])
def api_control_switch_off():
    """The handset's SWITCH OFF button, pressed twice to switch off whatever
    library file is on screen so it is never picked again (see
    DirectPlayout.switch_off_press). Recorded on the file as switched off
    from the remote, with the time, for the Switched off review list."""
    if direct_player is None:
        return jsonify({'error': 'No live playout'}), 400
    press = direct_player.switch_off_press()
    if press.get('status') != 'confirm':
        return jsonify(press)
    from metadata_store import find_source_for_path
    import playout_log
    path, title = press['path'], press['title']
    found = find_source_for_path(media_scanner.sources, path)
    ok = False
    if found:
        name, root = found
        try:
            metadata_store.update(name, root, path, {
                'disabled': True, 'disabled_via': 'remote',
                'disabled_at': datetime.now().isoformat(timespec='seconds')})
            media_scanner.invalidate_disabled(name)
            ok = True
        except Exception:  # noqa: BLE001
            logger.exception("Switch-off button: could not switch off %s", path)
    direct_player.switch_off_done(title, ok)
    if ok:
        logger.info("Switch-off button: switched off %s", path)
        playout_log.log_event('switch off', title, 0.0, path=path, context='remote')
    return jsonify({'status': 'switched_off' if ok else 'failed', 'path': path, 'title': title})


@app.route('/api/control/info', methods=['POST'])
def api_control_info():
    """The INFO banner — what is on, how far through, and what it is about.

    A toggle: pressing it again takes the banner down rather than making the
    viewer wait it out. On-air surface, so it is pinned to the channel
    broadcasting, like every other /api/control/ route."""
    if direct_player is None:
        return jsonify({'error': 'No live playout'}), 400
    result = direct_player.show_info()
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@app.route('/api/control/volume', methods=['POST'])
def api_control_volume():
    """Change the TV output level. Body: {delta: ±n} or {mute: true} to toggle.

    On-air surface, so it is pinned to the channel broadcasting (see
    _ON_AIR_ENDPOINTS) — there is one output and one volume."""
    if direct_player is None:
        return jsonify({'error': 'No live playout'}), 400
    data = request.json or {}
    if data.get('mute'):
        return jsonify(direct_player.toggle_mute())
    try:
        delta = int(data.get('delta', 0))
    except (TypeError, ValueError):
        return jsonify({'error': 'delta must be a number'}), 400
    return jsonify(direct_player.adjust_volume(delta))


@app.route('/api/guide/config', methods=['GET', 'POST'])
def api_guide_config():
    """On-screen guide + catch-up settings. Box-wide: the guide is a grid of
    every channel, so a per-channel setting has no sensible meaning."""
    import guide_config
    if request.method == 'POST':
        cfg = guide_config.save(request.json or {})
    else:
        cfg = guide_config.load()
    # How far back there is actually anything to catch up on, so the settings
    # page can say so rather than implying a week that does not exist yet.
    try:
        import channels, schedule_history
        have = sorted({d for c in channels.list_channels()
                       for d in schedule_history.available_dates(c['number'])})
        cfg = {**cfg, 'history_from': have[0].isoformat() if have else None,
               'history_days_held': len(have)}
    except Exception:  # noqa: BLE001
        pass
    try:   # the font families in fonts/, for the guide's font picker
        from playout import epg
        cfg = {**cfg, 'font_families': sorted(epg.font_families())}
    except Exception:  # noqa: BLE001
        cfg = {**cfg, 'font_families': []}
    return jsonify(cfg)


@app.route('/api/control/seek', methods=['POST'])
def api_control_seek():
    """Skip through a held clip — catch-up playback. Body: {delta: seconds}.
    Ignored during scheduled playout; see DirectPlayout.seek_relative."""
    if direct_player is None:
        return jsonify({'error': 'No live playout'}), 400
    try:
        delta = float((request.json or {}).get('delta') or 0)
    except (TypeError, ValueError):
        return jsonify({'error': 'delta must be a number'}), 400
    return jsonify(direct_player.seek_relative(delta))


@app.route('/api/control/epg', methods=['POST'])
def api_control_epg():
    """The on-screen programme guide. Body: {} toggles it; {delta_page} and
    {delta_scroll} move around it while it is up."""
    if direct_player is None:
        return jsonify({'error': 'No live playout'}), 400
    data = request.json or {}
    if not data:
        return jsonify(direct_player.toggle_epg())
    if data.get('info'):
        return jsonify(direct_player.epg_info())
    if data.get('select'):
        return jsonify(direct_player.epg_select())
    return jsonify(direct_player.show_epg(
        page=data.get('page'), scroll_minutes=data.get('scroll_minutes'),
        delta_page=int(data.get('delta_page') or 0),
        delta_scroll=int(data.get('delta_scroll') or 0),
        delta_row=int(data.get('delta_row') or 0),
        delta_col=int(data.get('delta_col') or 0)))


@app.route('/api/control/reminder', methods=['GET', 'POST'])
def api_control_reminder():
    """Programme reminders. GET lists them; POST {switch: true} or
    {cancel: true} answers the "starting now" pop-up."""
    import reminders
    if request.method == 'GET':
        return jsonify({'reminders': reminders.all_reminders()})
    if direct_player is None:
        return jsonify({'error': 'No live playout'}), 400
    data = request.json or {}
    return jsonify(direct_player.reminder_answer(bool(data.get('switch'))))


@app.route('/api/control/record', methods=['POST'])
def api_control_record():
    """RECORD. On the guide it sets (or cancels) a timer for whatever the
    cursor is on — the red button. Everywhere else there is nothing selected to
    record, so it says so rather than guessing at the programme on air."""
    if direct_player is None:
        return jsonify({'error': 'No live playout'}), 400
    return jsonify(direct_player.epg_record())


@app.route('/api/control/tapes', methods=['POST'])
def api_control_tapes():
    """The tape shelf. Body: {} toggles it; {delta_row} moves the cursor;
    {select} plays the tape under it; {wipe} erases it."""
    if direct_player is None:
        return jsonify({'error': 'No live playout'}), 400
    data = request.json or {}
    if not data:
        return jsonify(direct_player.toggle_tapes())
    if data.get('select'):
        return jsonify(direct_player.tapes_select())
    if data.get('wipe'):
        return jsonify(direct_player.tapes_wipe())
    return jsonify(direct_player.show_tapes(index=data.get('index'),
                                            delta=int(data.get('delta_row') or 0)))


@app.route('/api/control/shuttle', methods=['POST'])
def api_control_shuttle():
    """Wind a tape. Body: {direction: 1|-1|0} — fast forward, rewind, play.
    Only while a tape is on screen; see DirectPlayout.tape_shuttle."""
    if direct_player is None:
        return jsonify({'error': 'No live playout'}), 400
    try:
        direction = int((request.json or {}).get('direction') or 0)
    except (TypeError, ValueError):
        return jsonify({'error': 'direction must be 1, -1 or 0'}), 400
    return jsonify(direct_player.tape_shuttle(direction))


@app.route('/api/control/tape', methods=['POST'])
def api_control_tape():
    """The deck's own keys. Body: {action: "pause"|"stop"}. Both are no-ops
    unless a tape is actually playing — see DirectPlayout.tape_pause/tape_stop."""
    if direct_player is None:
        return jsonify({'error': 'No live playout'}), 400
    action = str((request.json or {}).get('action') or '').strip().lower()
    if action == 'pause':
        return jsonify(direct_player.tape_pause())
    if action == 'stop':
        return jsonify(direct_player.tape_stop())
    return jsonify({'error': 'action must be "pause" or "stop"'}), 400


@app.route('/api/control/transport', methods=['POST'])
def api_control_transport():
    """PLAY / PAUSE / STOP for whatever is HELD — catch-up, or a Control Desk
    clip. Body: {action: "play"|"pause"|"stop"}.

    A no-op on live television, deliberately: see
    DirectPlayout.hold_transport. When a TAPE is threaded it hands over to the
    deck's own keys, so one button never means two things."""
    if direct_player is None:
        return jsonify({'error': 'No live playout'}), 400
    action = str((request.json or {}).get('action') or '').strip().lower()
    if action not in ('play', 'pause', 'stop'):
        return jsonify({'error': 'action must be "play", "pause" or "stop"'}), 400
    return jsonify(direct_player.hold_transport(action))


@app.route('/api/control/tape-speed', methods=['POST'])
def api_control_tape_speed():
    """The deck's speed switch. Body: {} cycles SP->LP->EP, or {"speed":"LP"}
    sets one. It is the DECK's speed, so it applies to the next timer set —
    which is how the machine worked: you set the switch, then you set the
    timer."""
    if direct_player is None:
        return jsonify({'error': 'No live playout'}), 400
    speed = (request.json or {}).get('speed')
    return jsonify(direct_player.tape_speed_cycle(speed))


@app.route('/api/control/plus', methods=['POST'])
def api_control_plus():
    """Keying a Plus+ code in on the television.
    Body: {"action": "start"|"digit"|"cancel", "digit": "5"}."""
    if direct_player is None:
        return jsonify({'error': 'No live playout'}), 400
    data = request.json or {}
    action = str(data.get('action') or 'start').strip().lower()
    if action == 'digit':
        return jsonify(direct_player.plus_entry_digit(data.get('digit')))
    if action == 'cancel':
        return jsonify(direct_player.plus_entry_cancel())
    return jsonify(direct_player.plus_entry_start())


@app.route('/api/vcr/config', methods=['GET', 'POST'])
def api_vcr_config():
    """Tape mode's settings, box-wide. It is one switch for the whole station:
    either this is a house with a video recorder in it or it is not."""
    import vcr
    cfg = vcr.save_config(request.json or {}) if request.method == 'POST' \
        else vcr.load_config()
    return jsonify(cfg)


@app.route('/api/vcr/status', methods=['GET'])
def api_vcr_status():
    """Everything the control room needs about the recorder in one call: the
    switch, what is recording now, every timer and the shelf."""
    import vcr
    return jsonify(vcr.status())


@app.route('/api/vcr/timers', methods=['GET', 'POST'])
def api_vcr_timers():
    """The timer list, and setting one. A timer is channel + start + end +
    speed — that IS a video recorder timer, and the channel is not optional.

    Also accepts {code} on its own: a Plus+ code identifies all four, which is
    the entire reason those codes existed."""
    import vcr
    if request.method == 'GET':
        return jsonify({'timers': vcr.timers(), 'recording': vcr.recording_now()})
    data = request.json or {}
    code = str(data.get('code') or '').strip()
    if code:
        found = vcr.resolve_code(code)
        if not found:
            return jsonify({'error': f'No programme has the code {code}'}), 400
        r = vcr.set_timer_for_programme(found['channel'], found['start'], found['end'],
                                        title=found['title'], speed=data.get('speed'))
        if r.get('error'):
            return jsonify(r), 400
        return jsonify({**r, 'resolved': {**found, 'start': found['start'].isoformat(),
                                          'end': found['end'].isoformat()}})
    r = vcr.set_timer(data.get('channel'), data.get('start'), data.get('end'),
                      speed=data.get('speed'), title=data.get('title'))
    return jsonify(r), (400 if r.get('error') else 200)


@app.route('/api/vcr/timers/<timer_id>', methods=['DELETE'])
def api_vcr_timer_delete(timer_id):
    import vcr
    r = vcr.cancel_timer(timer_id)
    return jsonify(r), (404 if r.get('error') else 200)


@app.route('/api/vcr/code/<code>', methods=['GET'])
def api_vcr_code(code):
    """What a Plus+ code refers to, without setting anything — so the UI can
    show the programme before committing the timer."""
    import vcr
    found = vcr.resolve_code(code)
    if not found:
        return jsonify({'error': f'No programme has the code {code}'}), 404
    return jsonify({**found, 'start': found['start'].isoformat(),
                    'end': found['end'].isoformat()})


@app.route('/api/vcr/tapes', methods=['GET'])
def api_vcr_tapes():
    import vcr
    return jsonify({'tapes': vcr.tapes()})


@app.route('/api/vcr/tapes/<tape_id>', methods=['DELETE'])
def api_vcr_tape_delete(tape_id):
    """Wipe a tape. The source file it referenced is untouched — a recording
    was never a second copy."""
    import vcr
    r = vcr.delete_tape(tape_id)
    return jsonify(r), (404 if r.get('error') else 200)


@app.route('/api/vcr/tapes/<tape_id>/play', methods=['POST'])
def api_vcr_tape_play(tape_id):
    """Put a tape on air from the control room — the same thing OK on the shelf
    does."""
    if direct_player is None:
        return jsonify({'error': 'No live playout'}), 400
    try:
        segment = int((request.json or {}).get('segment') or 0)
    except (TypeError, ValueError):
        segment = 0
    r = direct_player.play_tape(tape_id, segment=segment)
    return jsonify(r), (400 if r.get('error') else 200)


@app.route('/api/control/standby', methods=['POST'])
def api_control_standby():
    """Toggle On Air / Off Air — the remote's standby key.

    A toggle, not a set: /api/hdmi takes {enabled} and a standby key mapped to
    that could only ever turn the station off. Off Air holds on black with mpv
    still driving the display, and now survives a restart (see
    DirectPlayout.set_offair)."""
    if direct_player is None:
        return jsonify({'error': 'No live playout'}), 400
    going_off = not direct_player.is_offair()
    if going_off:
        direct_player.set_offair(True)
    elif direct_player.is_running():
        direct_player.set_offair(False)
    else:
        direct_player.start()
    return jsonify({'offair': direct_player.is_offair()})


@app.route('/api/control/mode', methods=['GET'])
def api_control_mode():
    """What the remote needs to know to label and route itself: whether
    teletext is on screen (which decides whether the number keys mean a PAGE
    or a CHANNEL), the output level, and what is on air."""
    if direct_player is None:
        return jsonify({'teletext': False, 'epg': False, 'tapes': False,
                        'tape_playing': None, 'volume': None,
                        'mute': False, 'channel': None, 'offair': False, 'now': None})
    st = direct_player.volume_state()
    now = (direct_player.status() or {}).get('programme_context') or {}
    tape_speed = None
    try:
        import vcr
        tape_mode = vcr.enabled()
        if tape_mode:
            tape_speed = vcr.load_config().get('default_speed')
    except Exception:  # noqa: BLE001 — a remote key must still work
        tape_mode = False
    # The OTHER half of the same switch. A handset should offer the system this
    # station actually has: the deck when tape mode is on, catch-up when it is
    # on, and neither when neither is. Tape mode supersedes catch-up, so it is
    # reported as off whenever the deck is in.
    try:
        import guide_config
        catchup = bool(guide_config.catchup_enabled()) and not tape_mode
    except Exception:  # noqa: BLE001
        catchup = not tape_mode
    return jsonify({'teletext': direct_player.teletext_on(),
                    # Whether this station HAS a video recorder, so the handset
                    # can stop offering keys that would do nothing.
                    'tape_mode': tape_mode,
                    # ...and whether it has catch-up instead. Never both.
                    'catchup': catchup,
                    # The deck's speed switch, so the handset can label its own
                    # key with what the next timer will record at.
                    'tape_speed': tape_speed,
                    # A Plus+ code is being keyed in, which is what makes the
                    # number keys mean a CODE rather than a channel or a page.
                    'plus_entry': direct_player.plus_entry_on(),
                    # Whether the GUIDE is up — while it is, the arrow keys
                    # navigate it instead of retuning the television.
                    'epg': direct_player.epg_on(),
                    # A reminder pop-up is asking Switch or Cancel: OK and
                    # Back answer it, ahead of anything else on screen.
                    'reminder': direct_player.reminder_prompt_on(),
                    # The tape SHELF is up — the arrows move down it rather
                    # than around the guide, and OK plays a tape.
                    'tapes': direct_player.tapes_on(),
                    # A tape is PLAYING, which is what makes the wind keys mean
                    # anything. Distinct from the shelf being on screen.
                    'tape_playing': getattr(direct_player, '_tape_playing', None),
                    # ...and whether it is sitting on a frozen frame, so the
                    # handset's Pause key lights rather than lying about it.
                    # The engine's own flag, NOT an mpv round trip: this poll
                    # runs every few seconds from every open remote and tab, and
                    # asking the player would put that traffic on the same lock
                    # playout drives the picture through (see mpv.loadfile).
                    'tape_paused': bool(getattr(direct_player, '_tape_playing', None)
                                        and getattr(direct_player, '_tape_paused', False)),
                    # Where the tape is standing. The CACHED reading the tape
                    # loop already keeps as it polls, for the same reason as
                    # tape_paused above — a counter is not worth an IPC round
                    # trip per open tab per poll.
                    'tape_counter': (getattr(direct_player, '_tape_counter', None)
                                     if getattr(direct_player, '_tape_playing', None)
                                     else None),
                    # Something is HELD — catch-up or a Control Desk clip. The
                    # only state in which skipping is allowed.
                    'held': direct_player._hold_files is not None,
                    # What the playback keys act on, and how it stands:
                    # transport, paused, winding, resume.
                    **direct_player.transport_state(),
                    # What the guide's cursor is on, so the phone can show it
                    # and so a mismatch between the screen and the engine is
                    # visible rather than something you infer from a wrong
                    # programme starting.
                    'selected': ((getattr(direct_player, '_epg_state', None) or {})
                                 .get('focused') or {}).get('title')
                                if direct_player.epg_on() else None,
                    'volume': st.get('volume'), 'mute': st.get('mute'),
                    'channel': direct_player._channel_number,
                    'offair': direct_player.is_offair(),
                    'now': now.get('title')})


@app.route('/api/remote/<action>', methods=['POST'])
def api_remote_action(action):
    """Fire a remote-control action BY NAME.

    Deliberately the same `remote_actions` names the HDMI-CEC and local
    (Bluetooth/USB/IR) remotes decode their key presses down to, rather than a
    parallel set of endpoints for the on-screen remote. One place defines what
    a button does, so the phone remote and the physical one on order cannot
    drift apart — and whatever gets mapped to a key tomorrow is already
    reachable here today."""
    import remote_actions
    # Volume and mute straight to the engine: this route is already in the
    # station's own process, so going round through remote_actions' second
    # HTTP request (and its thread) only added latency to the keys people
    # press most and fastest. Same step size as the physical remote's.
    if direct_player is not None and action in ('volume_up', 'volume_down', 'mute_toggle'):
        if action == 'mute_toggle':
            return jsonify(direct_player.toggle_mute())
        spec = remote_actions.ACTIONS.get(action) or (None, None, {})
        return jsonify(direct_player.adjust_volume(int((spec[2] or {}).get('delta', 5 if action == 'volume_up' else -5))))
    if not remote_actions.dispatch(action, source='web remote'):
        return jsonify({'error': f'Unknown remote action: {action}'}), 400
    return jsonify({'status': 'ok', 'action': action})


@app.route('/api/epg/search', methods=['POST'])
def api_epg_search():
    """Guide search: {"q": "part of a title"} — puts the guide's cursor on the
    next programme whose title contains it. See DirectPlayout.epg_search."""
    q = (request.json or {}).get('q') or ''
    if not direct_player:
        return jsonify({'error': 'Playout is not running'}), 503
    return jsonify(direct_player.epg_search(q))


@app.route('/api/epg/typing', methods=['POST'])
def api_epg_typing():
    """Show the search being typed on a handset keyboard, on the TV."""
    text = ((request.json or {}).get('text') or '')[:40]
    if direct_player:
        try:
            direct_player._search_box(f"Find:  {text}_" if text else "", 6.0,
                                      "Enter  search now   \u00b7   Backspace  delete   \u00b7   Esc  cancel"
                                      if text else "")
        except Exception:  # noqa: BLE001
            pass
    return jsonify({'status': 'ok'})


@app.route('/remote')
def remote_page():
    """The remote on its own address, sized for a phone.

    A separate page rather than a panel in the control room: the point is to
    sit on the sofa with it already open, and everything else in the UI is a
    desk tool that gets in the way of that."""
    return render_template('remote.html')


@app.route('/remote.webmanifest')
def remote_manifest():
    """The web-app manifest that turns /remote into an installed app.

    Added to the home screen, this is what makes Android launch the handset
    chromeless — its own icon, its own entry in the task switcher, no URL bar
    and no tab strip — instead of a bookmark that opens a browser. Nothing
    about it is offline: the remote is useless away from the station anyway,
    it is the ADDRESS this removes, not the network.

    Unbranded on purpose: the label under the icon is just "Remote", not the
    station's name or call sign. This is the handset you pick up off the arm
    of the sofa — a real one has no station on it, and the channel it happens
    to be tuned to is on the television, not on the keys.

    Note it deliberately declares no service worker. Those only run on a
    secure origin, and the station answers on plain http:// over the house
    network, so one would be dead code — see docs/ for the HTTPS route if the
    richer install prompt is ever wanted."""
    return app.response_class(
        json.dumps({
            # `id` pins the app's identity — without it Chrome keys the
            # installed app on start_url, and a change there would orphan the
            # icon already on the operator's home screen.
            'id': '/remote',
            'name': 'Remote',
            'short_name': 'Remote',
            'description': 'Handset for the station: channels, guide, '
                           'teletext, volume and the tape deck.',
            'start_url': '/remote',
            # The whole station, not just /remote: following a link out of the
            # handset should stay in the app rather than spawning a browser.
            'scope': '/',
            'display': 'standalone',
            # The handset is laid out as one 380px column and has no landscape
            # form — letting it rotate only makes the keys smaller.
            'orientation': 'portrait',
            # Both match remote.html's --bg, so the splash and the status bar
            # are the same black as the case and there is no flash on launch.
            'background_color': '#101014',
            'theme_color': '#101014',
            'icons': [
                {'src': '/static/icons/remote-192.png', 'sizes': '192x192',
                 'type': 'image/png', 'purpose': 'any'},
                {'src': '/static/icons/remote-512.png', 'sizes': '512x512',
                 'type': 'image/png', 'purpose': 'any'},
                # Separate art, pulled into the centre 80%: launchers that
                # crop to a circle or squircle would otherwise take the
                # corners off the handset.
                {'src': '/static/icons/remote-maskable-512.png',
                 'sizes': '512x512', 'type': 'image/png',
                 'purpose': 'maskable'},
            ],
        }),
        mimetype='application/manifest+json')


@app.route('/api/channels', methods=['GET'])
def api_channels():
    """Every channel in number order, and which one is on air."""
    import channels
    # `default` marks the channel running on the shared config — the original
    # station. It can be renamed and renumbered but not removed (see
    # channels.remove), so the UI hides its delete button rather than offering
    # an action that will only ever be refused.
    import channel_share
    import internet_tv
    from newsroom import desk
    listed = [{**c, 'default': channels.is_default(c['number']), 'dial': channel_share.host(c['number']), 'news': desk.on(c['number']), 'internet': internet_tv.on(c['number'])}
              for c in channels.list_channels()]
    out = {'channels': listed, 'current': channels.current_number()}
    out['tuning'] = bool(getattr(direct_player, '_tuning', False))     # its picture is not up yet
    # The engine is the authority on what is ACTUALLY on air — the registry
    # only records what was last asked for, and the two differ for the moment
    # a switch is in flight.
    if direct_player is not None:
        try:
            out['current'] = direct_player._channel_number
        except Exception:  # noqa: BLE001
            pass
    return jsonify(out)


@app.route('/api/channels/folders', methods=['GET'])
def api_channel_folders():
    """Directories that actually contain media, per source, for the channel
    picker. Derived from the scan rather than walked fresh: a channel edit
    should not set a NAS crawl going, and a folder with nothing schedulable in
    it is not worth offering.

    Relative to the source root and forward-slashed, matching how channels.py
    stores them. Sorted, and capped — a source with thousands of series folders
    would otherwise make the dialog unusable.

    Uses scan_source, NOT get_items_with_metadata: only paths are wanted here,
    and the latter joins every item to its metadata sidecar. Measured on this
    library, that difference was 17s versus well under one — and 17s is a
    dialog that looks hung."""
    out = {}
    for name in media_scanner.sources:
        root = (media_scanner.sources.get(name) or {}).get('path')
        if not root:
            continue
        root = os.path.realpath(root)
        dirs = set()
        try:
            for item in media_scanner.scan_source(name) or []:
                p = item.get('path')
                if not p:
                    continue
                # String work only — NO realpath per item. That is a stat per
                # file, and on a NAS-backed library of a few thousand it was
                # most of a six-second response. The root is resolved once
                # above; scanned paths already sit under it.
                d = os.path.dirname(p)
                if d == root or d == (media_scanner.sources.get(name) or {}).get('path'):
                    continue                     # files loose in the source root
                rel = os.path.relpath(d, root).replace('\\', '/').strip('/')
                if rel.startswith('..'):
                    continue                     # outside the root after all
                if rel and rel != '.':
                    dirs.add(rel)
                    # Offer the parents too, so a channel can take a whole
                    # branch ("Programmes/Kids") without ticking every leaf.
                    while '/' in rel:
                        rel = rel.rsplit('/', 1)[0]
                        dirs.add(rel)
        except Exception:  # noqa: BLE001 — a source that won't enumerate just offers none
            logger.debug("Could not list folders for %s", name, exc_info=True)
        out[name] = sorted(dirs)[:400]
    return jsonify({'folders': out})


@app.route('/api/channels/config-status', methods=['GET'])
def api_channel_config_status():
    """Which config this channel OWNS versus inherits from the shared station.

    Worth surfacing because inheritance is otherwise invisible: a channel reads
    the shared file until something writes one, so an operator editing "the
    Producer cards" cannot tell whether they are about to fork a copy or are
    already looking at one."""
    import channels
    n = request.args.get('number', type=int)
    return jsonify({'number': n if n is not None else channels.current_number(),
                    'config': channels.config_status(n)})


@app.route('/api/channels/config/<path:filename>', methods=['POST'])
def api_channel_config_split(filename):
    """Fork this channel's own copy of `filename`, or revert to the shared one.
    Body: {action: "fork"|"revert", number?}."""
    import channels
    data = request.json or {}
    n = data.get('number')
    action = (data.get('action') or '').lower()
    if action == 'fork':
        result = channels.fork(filename, n)
    elif action == 'revert':
        result = channels.revert(filename, n)
    else:
        return jsonify({'error': 'action must be "fork" or "revert"'}), 400
    if 'error' in result:
        return jsonify(result), 400
    # The running player and the web singletons may now be reading a different
    # file than a moment ago.
    _retarget_channel_configs()
    return jsonify(result)


@app.route('/api/channels/copy-settings', methods=['GET'])
def api_channel_copy_compare():
    """What could be copied from one channel to another, and where they differ."""
    import channel_copy
    r = channel_copy.compare(request.args.get('from', type=int), request.args.get('to', type=int))
    return jsonify(r), (400 if 'error' in r else 200)


@app.route('/api/channels/copy-settings', methods=['POST'])
def api_channel_copy_settings():
    """Copy chosen settings: {from, to, areas: [{file, keys, replace?}]}, or put
    one copy back: {undo: stamp, to}."""
    import channels
    import channel_copy
    data = request.json or {}
    if data.get('undo'):
        r = channel_copy.undo(data.get('to'), data['undo'])
    else:
        r = channel_copy.copy(data.get('from'), data.get('to'), data.get('areas') or [])
    if 'error' in r:
        return jsonify(r), 400
    _retarget_channel_configs()
    # That only notices a different FILE; here the same one has new contents.
    if 'graphics_config.json' in r.get('files', []) and data.get('to') == channels.current_number():
        try:
            graphics.graphics_config = graphics._load_config(str(graphics.config_path))
        except Exception:  # noqa: BLE001
            logger.exception("Could not reload graphics after a settings copy")
    return jsonify(r)


@app.route('/api/branding-packs', methods=['GET'])
def api_branding_packs():
    """The ready-made branding that comes with the station (branding/packs.py),
    and how far along the one being put on is."""
    import channels
    from branding import packs
    number = channels.editing_number()
    return jsonify({'packs': packs.available(), 'state': packs.state(), 'channel': number, 'on': packs.on(number)})


@app.route('/api/branding-packs/redraw', methods=['POST'])
def api_redraw_branding_pack():
    """Draw the brand a channel has again, with the name the channel has now.
    Body: {channel}."""
    import channels
    from branding import packs
    number = (request.json or {}).get('channel')
    if not isinstance(number, int) or not channels.exists(number):
        return jsonify({'error': 'Say which channel'}), 400
    have = packs.on(number)
    if not have:
        return jsonify({'error': 'This channel has no ready-made branding'}), 404
    if not packs.start(have['pack'], number, after=_list_idents_again, again=True):
        return jsonify({'error': 'Branding is being put on a channel already'}), 409
    return jsonify({'status': 'started'})


@app.route('/api/branding-packs/<pack_id>/sample/<what>', methods=['GET'])
def api_branding_pack_sample(pack_id, what):
    """One of a pack's own films or tunes, to watch before choosing it."""
    from branding import packs
    try:
        f = packs.sample(pack_id, what)
    except ValueError as e:
        return jsonify({'error': str(e)}), 404
    return send_file(f, mimetype='video/mp4' if f.suffix == '.mp4' else 'audio/mp4', conditional=True, max_age=0)


def _list_idents_again():
    """A pack files new idents and bumpers and puts the old ones by; the library's
    saved list would go on naming those for a day."""
    for name, s in list(media_scanner.sources.items()):
        if str(s.get('type') or '').rstrip('s') in ('ident', 'bumper'):
            try:
                media_scanner.scan_source(name, force=True)
            except Exception:  # noqa: BLE001 - the pack is on all the same
                logger.exception("Refreshing %s after a branding pack failed", name)


@app.route('/api/branding-packs/<pack_id>', methods=['POST'])
def api_apply_branding_pack(pack_id):
    """Put a pack on the channel being edited. Body: {channel, name?, kind?}.
    `channel` must be that channel's number: it replaces how a station looks, so
    the page says which one it means rather than leaving it to a header."""
    import channels
    from branding import packs
    data = request.json or {}
    if data.get('channel') != channels.editing_number() or not channels.exists(channels.editing_number()):
        return jsonify({'error': 'Say which channel to put it on'}), 400
    try:
        if not packs.start(pack_id, data['channel'], str(data.get('name') or ''), data.get('kind'),
                           after=_list_idents_again):
            return jsonify({'error': 'Branding is being put on a channel already'}), 409
    except ValueError as e:
        return jsonify({'error': str(e)}), 404
    return jsonify({'status': 'started'})


@app.route('/api/channel-change', methods=['GET', 'POST'])
def api_channel_change():
    """What is seen between two channels, for the whole station: see
    channel_change.py. Read at every change, so a save needs no restart."""
    import channel_change
    if request.method == 'POST':
        sent = request.get_json(silent=True) or {}
        sent = {**channel_change.load(), **sent}
        if channel_change.tidy(sent) != {k: sent.get(k) for k in ('mode', 'scale')}:
            return jsonify({'error': 'Choose one of the ways listed.'}), 400
        now = channel_change.save(sent)
        if now['mode'] == 'tune':
            threading.Thread(target=channel_change.snow_file, daemon=True).start()   # ready for the first press
    else:
        now = channel_change.load()
    return jsonify(dict(now, modes=channel_change.MODES, scales=channel_change.SCALES))


@app.route('/api/channels/switch', methods=['POST'])
def api_channels_switch():
    """Tune to a channel. Body: {number} for a direct pick, or {delta} for
    channel up/down (+1/-1), which wraps and skips gaps like a real tuner.
    {number, rejoin: true} tunes in afresh if it is the one on already."""
    import channels
    data = request.json or {}
    if direct_player is None:
        return jsonify({'error': 'The player is not running'}), 409
    if data.get('delta') is not None:
        try:
            result = direct_player.channel_step(int(data['delta']))
        except (TypeError, ValueError):
            return jsonify({'error': 'delta must be a whole number'}), 400
    elif data.get('number') is not None:
        try:
            result = direct_player.switch_channel(int(data['number']))
            if result.get('status') == 'unchanged' and data.get('rejoin'):
                result = {**result, **direct_player.rejoin()}
        except (TypeError, ValueError):
            return jsonify({'error': 'number must be a whole number'}), 400
    else:
        return jsonify({'error': 'Give a channel number or a delta'}), 400
    if 'error' in result:
        return jsonify(result), 400
    # playout re-points the ScheduleManager itself (it holds the same object);
    # branding lives on app.py's graphics singleton, so it is moved here.
    _retarget_channel_configs()
    return jsonify(result)


@app.route('/api/channels', methods=['POST'])
def api_channels_add():
    """Add a channel. Body: {name, number?, sources?, folders?, clone_from?, bring_back?}.
    `sources` is a list of media-source names it may schedule from; omit or
    null for all of them. `folders` narrows to directories WITHIN them.
    `clone_from` is an existing channel number whose SETUP the new channel
    starts from — everything except its schedule, its name and its logos (see
    channels._seed_fresh_config); omit it for a fresh install."""
    import channels
    import internet_tv
    data = request.json or {}
    feed = data.get('internet')         # a live feed in place of programmes: see internet_tv.py
    if feed is not None:
        try:
            internet_tv.checked(feed)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
    # `folders` was being dropped here while the dialog has always sent it, so
    # every folder ticked while ADDING a channel was silently discarded and the
    # channel came up with the whole source.
    result = channels.add(data.get('name'), number=data.get('number'),
                          sources=data.get('sources', None),
                          folders=data.get('folders') or None,
                          clone_from=data.get('clone_from'), bring_back=data.get('bring_back') is True)
    if 'error' in result:
        return jsonify(result), 400
    if feed is not None:
        try:
            return jsonify({**result, 'internet': internet_tv.save(result['channel']['number'], feed)})
        except (OSError, ValueError) as e:
            channels.remove(result['channel']['number'])
            return jsonify({'error': f'The channel could not be kept: {e}'}), 400

    # Build the new channel's test card NOW, off the request and off playout.
    # It is a real-time encode (measured 4m57s at the old 300s length, ~30s
    # now), and the thread that would otherwise pay for it is the run loop, the
    # first time anyone tunes to a channel that has nothing scheduled — which
    # is exactly what a brand new channel is.
    def _prebuild_card(name):
        try:
            from playout.testcard import ensure_testcard
            ensure_testcard(Path('cache/normalized'), channel_name=name, allow_custom=False)
        except Exception:  # noqa: BLE001 — it will be built on demand instead
            logger.debug("Could not pre-build the test card for %r", name, exc_info=True)
    threading.Thread(target=_prebuild_card, args=(result['channel']['name'],),
                     daemon=True, name='new-channel-testcard').start()
    import local_writer
    local_writer.adopt(result['channel']['number'])     # the writer on this machine, if it has one
    return jsonify(result)


@app.route('/api/channels/<int:number>', methods=['POST'])
def api_channels_update(number):
    """Rename, renumber, or change a channel's source subset.
    Body: any of {name, number, sources}."""
    import channels
    was = (channels.get(number) or {}).get('name')
    result = channels.update(number, request.json or {})
    if 'error' in result:
        return jsonify(result), 400
    now = result['channel']
    if was and now['name'] != was:
        # Cards, teletext, the guide and the announcer say the name in the graphics
        # settings: it follows, unless it had been given one of its own.
        channels.name_follows(now['number'], was)
        _retarget_channel_configs()
        from branding import packs
        have = packs.on(now['number'])
        result = {**result, 'branding': have if have and have['stale'] else None}
    # A renumber has to reach the running player too, or it keeps announcing
    # the old number and the next up/down steps from a channel that is gone.
    if direct_player is not None and direct_player._channel_number == number:
        try:
            direct_player._channel_number = result['channel']['number']
        except Exception:  # noqa: BLE001
            pass
    return jsonify(result)


@app.route('/api/channels/<int:number>/internet', methods=['GET', 'POST'])
def api_channel_internet(number):
    """An Internet TV channel's feed: {url, title, logo}. See internet_tv.py. A login in the
    address is never sent back; sent as it was shown, the one that is kept stays."""
    import channels
    import internet_tv
    if not channels.exists(number):
        return jsonify({'error': f'No channel {number}'}), 404
    if not internet_tv.on(number):
        return jsonify({'error': 'This is not an Internet TV channel. Add a channel for the feed.'}), 409
    if request.method == 'GET':
        return jsonify(internet_tv.public(number))
    try:
        return jsonify(internet_tv.save(number, request.get_json(silent=True)))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400


_feed_test = threading.Lock()


@app.route('/api/internet-tv/test', methods=['POST'])
def api_internet_tv_test():
    """Try a feed's address before it is kept. Body: {url, channel?}."""
    import internet_tv
    sent = request.get_json(silent=True) or {}
    number = sent.get('channel')
    if not _feed_test.acquire(blocking=False):
        return jsonify({'error': 'An address is being tried already. Wait for that one.'}), 409
    try:
        return jsonify(internet_tv.test(sent, number if isinstance(number, int) else None))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    finally:
        _feed_test.release()


@app.route('/api/channels/<int:number>/share', methods=['GET'])
def api_channel_share(number):
    """Who has this channel's number when: see channel_share.py."""
    import channel_share
    import channels
    if not channels.exists(number):
        return jsonify({'error': f'No channel {number}'}), 404
    return jsonify(channel_share.about(number))


@app.route('/api/channels/<int:number>/share', methods=['POST'])
def api_channel_share_set(number):
    """Give this station part of another's week. Body: {with: <number>, times: [...],
    goodbye}, or {with: null} for a number of its own again."""
    import channel_share
    import channels
    import default_station
    body = request.get_json(silent=True) or {}
    was = channel_share.host(number) if channels.exists(number) else number
    result = channel_share.put(number, body if body.get('with') else None)
    if 'error' in result:
        return jsonify(result), 400
    # The "Programme" and "Advert" week of a station with nothing in it is laid out
    # again at once. A real one is the operator's, and is only said to need it.
    for n in {number, was, channel_share.host(number)}:
        try:
            if default_station.lay_out_again(n) and direct_player is not None and direct_player._channel_number == n:
                direct_player._scheduler.schedule = direct_player._scheduler._load_schedule()
        except Exception:  # noqa: BLE001
            logger.exception("Could not lay out channel %s's week again", n)
    return jsonify({**channel_share.about(number), 'saved': True})


def _folder_kinds(source: dict, rel: str) -> list:
    """What kind of thing a folder holds, by its name ("Childrens" is kids) and by
    the tags it has been given."""
    from tag_taxonomy import GENRES, normalize
    here = os.path.join(source.get('path') or '', rel)
    given = [t for e in (source.get('folder_tags') or []) if isinstance(e, dict)
             and str(e.get('path') or '').rstrip('/') == here for t in (e.get('tags') or [])]
    return sorted({normalize(t) for t in (rel.rsplit('/', 1)[-1], *given) if t} & GENRES)


@app.route('/api/channels/lineup', methods=['GET'])
def api_channel_lineup_grid():
    """Every source and folder against every channel — the whole line-up in one
    request, so the grid does not fan out into one call per source.

    Folder lists come from the same scan-derived walk the channel dialog uses
    (see api_channel_folders): directories that actually CONTAIN media, plus
    their parents so a whole branch can be taken in one tick. Anything a channel
    has already picked is included even if the scan cannot see it, or a
    selection would be invisible and the next save would drop it."""
    import channels
    from collections import defaultdict
    folders_by_source = api_channel_folders().get_json().get('folders', {})
    counts: dict = defaultdict(int)
    for name in media_scanner.sources:
        root = os.path.realpath((media_scanner.sources.get(name) or {}).get('path') or '')
        for item in media_scanner.scan_source(name) or []:
            p = item.get('path')
            if not p:
                continue
            d = os.path.dirname(p)
            rel = os.path.relpath(d, root).replace('\\', '/').strip('/') if root else ''
            rel = '' if rel in ('.', '..') or rel.startswith('..') else rel
            counts[(name, rel)] += 1
    chans = channels.list_channels()
    out = []
    for name, cfg in media_scanner.sources.items():
        picked_any = {c['number']: list((c.get('folders') or {}).get(name) or [])
                      for c in chans}
        listed = sorted(set(folders_by_source.get(name, []))
                        | {f for v in picked_any.values() for f in v if f})
        out.append({
            'name': name,
            'type': cfg.get('type'),
            'enabled': cfg.get('enabled', True),
            'file_count': media_scanner.get_source_media_count(name),
            'root_count': counts.get((name, ''), 0),
            'channels': {str(c['number']): {
                'in_lineup': channels.allows_source(name, c['number']),
                'folders': picked_any[c['number']],
                'whole': name not in (c.get('folders') or {}),
            } for c in chans},
            'folders': [{'rel': f, 'count': counts.get((name, f), 0), 'tags': _folder_kinds(cfg, f)} for f in listed],
        })
    return jsonify({'sources': out,
                    'channels': [{'number': c['number'], 'name': c['name'], 'id': c['id']} for c in chans],
                    'current': channels.current_number()})


@app.route('/api/channels/<int:number>/lineup/source', methods=['POST'])
def api_channel_lineup_source(number):
    """Add or remove a WHOLE source for one channel. Body: {source, add}.

    The source names are handed to channels.set_lineup_source because that
    module knows nothing about media_sources.json, and removing a source from a
    channel that currently uses ALL of them needs the full list to materialise
    first — see its docstring."""
    import channels
    body = request.get_json(silent=True) or {}
    result = channels.set_lineup_source(
        number,
        source=body.get('source') or '',
        add=bool(body.get('add', True)),
        known_sources=list(media_scanner.sources.keys()))
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@app.route('/api/channels/<int:number>/lineup', methods=['POST'])
def api_channel_lineup(number):
    """Add one folder of one source to a channel's line-up, or take it out.

    Body: {source, folder, add}. `folder` "" means the source ROOT — the files
    loose at the top of it, and nothing in anybody's subdirectory.

    Additive on the server (channels.set_lineup_folder), so the Library can
    offer a single click without having to send the channel's whole folder map
    back and risk clobbering another tab's edit."""
    import channels
    body = request.get_json(silent=True) or {}
    result = channels.set_lineup_folder(
        number,
        source=body.get('source') or '',
        folder=body.get('folder') or '',
        add=bool(body.get('add', True)))
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@app.route('/api/channels/left-behind', methods=['GET'])
def api_channels_left_behind():
    """Removed channels whose schedule and settings are still here to bring back."""
    import channels
    return jsonify({'channels': channels.left_behind()})


@app.route('/api/channels/<int:number>', methods=['DELETE'])
def api_channels_delete(number):
    """Remove a channel. Its config directory is left on disk — a mis-click
    should not destroy a schedule someone built."""
    import channels
    result = channels.remove(number)
    if 'error' in result:
        return jsonify(result), 400
    # Deleting the channel on air leaves the player pointed at nothing; move it
    # to whatever the registry fell back to.
    if direct_player is not None and direct_player._channel_number == number:
        try:
            direct_player.switch_channel(result['current'])
        except Exception:  # noqa: BLE001
            logger.exception("Could not retune after deleting channel %s", number)
    return jsonify(result)


# --- per-file subtitle sourcing (Library → Edit) ---------------------------
# The automatic fetch (subtitle_fetch.ensure_subtitles) only ever installs a
# subtitle it is confident about, and stops with "no (trustworthy) match"
# otherwise. These four endpoints are the manual way round that: see what the
# file has, search, pick, or throw a wrong one away. All of them take
# {source, path} and check the path really sits inside that source, exactly
# like the other per-file operations above — they write next to the media.

def _subtitle_target():
    """(resolved path, error response) for a {source, path} subtitle call."""
    data = request.json if request.method == 'POST' else request.args
    data = data or {}
    source_name, path = data.get('source'), data.get('path')
    source = media_scanner.sources.get(source_name)
    if not source or not path:
        return None, (jsonify({'error': 'Unknown source or missing path'}), 400)
    if not _item_under_source(source, path):
        return None, (jsonify({'error': 'Path is not inside that source'}), 400)
    return path, None


def _opensubtitles_key():
    try:
        import enrichment
        return (enrichment.load_config().get('opensubtitles_api_key') or '').strip()
    except Exception:  # noqa: BLE001
        return ''


@app.route('/api/subtitles/for-file', methods=['GET'])
def api_subtitles_for_file():
    """What subtitle this file would use right now, and its saved sync offset.
    Query: {source, path}."""
    import subtitle_fetch
    path, err = _subtitle_target()
    if err:
        return err
    out = subtitle_fetch.describe(path)
    out['have_api_key'] = bool(_opensubtitles_key())
    try:
        import subtitle_sync
        out['autosync'] = subtitle_sync.status(path)
    except Exception:  # noqa: BLE001
        out['autosync'] = None
    return jsonify(out)


def _subtitle_source_of(path):
    """(source name, root) for a library path, as the metadata store wants."""
    from metadata_store import find_source_for_path
    return find_source_for_path(media_scanner.sources, path) or (None, None)


@app.route('/api/subtitles/autosync', methods=['GET', 'POST'])
def api_subtitles_autosync():
    """Re-time this file's .srt against its own soundtrack (ffsubsync), in the
    background. GET reports progress; POST {source, path} starts it."""
    import subtitle_sync
    path, err = _subtitle_target()
    if err:
        return err
    if request.method == 'GET':
        return jsonify(subtitle_sync.status(path))
    src, root = _subtitle_source_of(path)
    return jsonify(subtitle_sync.start(path, src, root, manual=True))


@app.route('/api/subtitles/autosync/restore', methods=['POST'])
def api_subtitles_autosync_restore():
    """Undo an auto-sync: the original .srt, and its saved delay, back."""
    import subtitle_sync
    path, err = _subtitle_target()
    if err:
        return err
    src, root = _subtitle_source_of(path)
    return jsonify(subtitle_sync.restore(path, src, root))


def _on_air_library_file():
    """(path, source, root, title) of the library file on screen, or Nones."""
    if direct_player is None:
        return None, None, None, None
    path = direct_player.mpv.last_file or ''
    if not path:
        return None, None, None, None
    src, root = _subtitle_source_of(path)
    if not src:
        return None, None, None, None
    title = ((direct_player.status() or {}).get('programme_context') or {}).get('title')
    return path, src, root, title or os.path.splitext(os.path.basename(path))[0]


@app.route('/api/subtitles/autosync-now', methods=['GET', 'POST'])
def api_subtitles_autosync_now():
    """The Live section's auto-sync: for whatever is on screen. GET reports;
    POST {action: 'sync'|'restore'}."""
    import subtitle_sync
    path, src, root, title = _on_air_library_file()
    if not path:
        return jsonify({'file': None, 'available': subtitle_sync.available(),
                        'reason': 'Nothing from the library is on screen right now'})
    if request.method == 'POST':
        action = (request.json or {}).get('action') or 'sync'
        r = (subtitle_sync.restore(path, src, root) if action == 'restore'
             else subtitle_sync.start(path, src, root, manual=True))
        if r.get('error'):
            return jsonify(r)
    return jsonify({**subtitle_sync.status(path), 'file': path, 'title': title})


@app.route('/api/subtitles/style', methods=['GET', 'POST'])
def api_subtitles_style():
    """How subtitles look. POST saves and applies it to the screen at once."""
    import subtitle_style
    cfg = subtitle_style.save(request.json or {}) if request.method == 'POST' else subtitle_style.load()
    if request.method == 'POST' and direct_player is not None:
        direct_player.apply_subtitle_style()
    try:
        from playout import epg
        fonts = sorted(epg.font_families())
    except Exception:  # noqa: BLE001
        fonts = []
    return jsonify({**cfg, 'fonts': fonts})


@app.route('/api/subtitles/autosync-config', methods=['GET', 'POST'])
def api_subtitles_autosync_config():
    """{auto_upcoming, days_ahead}: sync programmes due soon, automatically."""
    import subtitle_sync
    if request.method == 'POST':
        return jsonify(subtitle_sync.save_config(request.json or {}))
    return jsonify(subtitle_sync.load_config())


def _subtitle_sync_quiet(clear=600.0):
    """Why the subtitle sync should not START yet, or None. It runs for
    minutes at the lowest priority; starting it `clear` seconds clear of a
    junction keeps the break's own clip building uncontested."""
    if _station_is_busy():
        return "the station is building a junction"
    try:
        with app.test_request_context():
            d = api_next_break().get_json() or {}
        s = d.get('seconds_until')
        if s is not None and 0 <= float(s) < clear:
            return f"a break is due in {int(float(s)) // 60} min"
    except Exception:  # noqa: BLE001
        pass
    return None


def _subtitle_sync_changed(video, srt):
    if direct_player is not None:
        direct_player.subtitle_file_changed(video, srt)


@app.route('/api/subtitles/search', methods=['POST'])
def api_subtitles_search():
    """Search OpenSubtitles for this file, returning EVERY candidate rather
    than the one the automatic pass would take. Body: {source, path, query?,
    season?, episode?, year?}."""
    import subtitle_fetch
    path, err = _subtitle_target()
    if err:
        return err
    data = request.json or {}

    def _int(k):
        v = data.get(k)
        try:
            return int(v) if v not in (None, '') else None
        except (TypeError, ValueError):
            return None

    return jsonify(subtitle_fetch.search_candidates(
        path, _opensubtitles_key(), query=(data.get('query') or '').strip() or None,
        season=_int('season'), episode=_int('episode'),
        year=(str(data.get('year')).strip() or None) if data.get('year') else None))


@app.route('/api/subtitles/choose', methods=['POST'])
def api_subtitles_choose():
    """Install a chosen search result as this file's subtitle. Body:
    {source, path, file_id}."""
    import subtitle_fetch
    path, err = _subtitle_target()
    if err:
        return err
    file_id = (request.json or {}).get('file_id')
    if not file_id:
        return jsonify({'error': 'No subtitle chosen'}), 400
    result = subtitle_fetch.save_choice(path, file_id, _opensubtitles_key())
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@app.route('/api/subtitles/remove', methods=['POST'])
def api_subtitles_remove():
    """Delete this file's current subtitle sidecar — the "that one's wrong"
    button. Body: {source, path}."""
    import subtitle_fetch
    path, err = _subtitle_target()
    if err:
        return err
    result = subtitle_fetch.remove_sidecar(path)
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@app.route('/api/enrichment/classify', methods=['POST'])
def api_enrichment_classify():
    """Kick off a one-shot OFFLINE classification of the whole library — runs
    local_classifier over every item, merging canonical tags (no OMDb, no
    network). Returns immediately; poll the GET for progress."""
    if enrichment.classify_status().get('running'):
        return jsonify({'error': 'Classification already running'}), 409
    threading.Thread(target=enrichment.run_bulk_classify,
                     args=(media_scanner, metadata_store), daemon=True).start()
    return jsonify({'status': 'started'})


@app.route('/api/enrichment/classify', methods=['GET'])
def api_enrichment_classify_status():
    return jsonify(enrichment.classify_status())


@app.route('/api/playback/on-air-file', methods=['GET'])
def api_playback_on_air_file():
    """The file the player ACTUALLY has loaded, resolved to its library item.

    Reports the ENGINE's answer, not the schedule's. The two legitimately
    differ — a programme starts early once its closing ident has aired,
    junction idents and adverts are on screen without being schedule rows at
    all, and a Control Desk hold replaces both — so for "edit what I am looking
    at" only the engine's answer is any use.

    Deliberately NOT folded into /api/system-status. Reading it takes the mpv
    IPC lock, and system-status is polled every few seconds by every open tab;
    putting that on the heartbeat path would have web traffic contending for
    the socket playout drives the picture through, for an answer almost no poll
    needs. On demand also means it is true at the moment it is asked rather
    than up to one poll stale, which is the whole point of the question.

    {file, item, source} — `item`/`source` are null when what is on screen
    isn't a library file (a generated ident, a card, a test pattern)."""
    if direct_player is None:
        return jsonify({'error': 'The player is not running'}), 409
    try:
        path = direct_player.mpv.get('path')
    except Exception:  # noqa: BLE001 — never let a stalled socket 500 the UI
        return jsonify({'error': 'Could not ask the player what it is playing'}), 503
    if not path:
        return jsonify({'file': None, 'item': None, 'source': None})
    # Same resolution as /api/media/find: a path alone doesn't say which
    # source owns it, and generated interstitials belong to none of them.
    for name, source in media_scanner.sources.items():
        if not _item_under_source(source, path):
            continue
        for item in media_scanner.get_items_with_metadata(name):
            if item.get('path') == path:
                out = dict(item)
                out['source'] = name
                return jsonify({'file': path, 'item': out, 'source': name})
    return jsonify({'file': path, 'item': None, 'source': None})


@app.route('/api/playback/return-to-schedule', methods=['POST'])
def api_return_to_schedule():
    """Drop whatever Control Desk override is on screen (clock/test card/
    break/queued item/voice-over card) and reveal wherever the day's actual
    schedule has gotten to in the meantime."""
    engine = direct_player
    result = engine.return_to_schedule()
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


# ==================== Control Desk (manual live overrides, test use) ====================
# Every action here holds the live stream on whatever it puts up — looping
# indefinitely — until either another Control Desk action replaces it, or
# /api/playback/return-to-schedule explicitly resumes the day's schedule.

@app.route('/api/control/subtitles', methods=['GET'])
def api_control_subtitles_status():
    """Current on/off state, for the Control Desk's manual switch to reflect
    reality on load (rather than always starting the checkbox unchecked
    regardless of what a remote button already set)."""
    engine = direct_player
    if engine is None:
        return jsonify({'enabled': False})
    return jsonify({'enabled': engine.mpv._sid != 'no'})


@app.route('/api/control/subtitles', methods=['POST'])
def api_control_subtitles():
    """Toggle the current programme's embedded subtitle track. Body:
    {enabled: bool} — omitted body flips whatever's currently set (the CEC
    remote's Subtitle button has no separate on/off state to send, just a
    press)."""
    engine = direct_player
    if engine is None:
        return jsonify({'error': 'No live playout (direct mode is off)'}), 503
    data = request.json or {}
    enabled = data.get('enabled')
    if enabled is None:
        enabled = engine.mpv._sid == 'no'
    result = engine.set_subtitles(bool(enabled))
    return jsonify(result)


@app.route('/api/control/subtitle-delay', methods=['GET'])
def api_subtitle_delay_status():
    """Current subtitle sync nudge (seconds), for the Control Desk slider to
    reflect reality on load."""
    engine = direct_player
    if engine is None:
        return jsonify({'delay': 0.0})
    return jsonify({'delay': engine.mpv._sub_delay})


@app.route('/api/control/subtitle-delay', methods=['POST'])
def api_control_subtitle_delay():
    """Nudge subtitle timing +/- N seconds (mpv's sub-delay) — for when a
    fetched .srt is synced to a slightly different cut than the actual file.
    Body: {delay: float}."""
    engine = direct_player
    if engine is None:
        return jsonify({'error': 'No live playout (direct mode is off)'}), 503
    data = request.json or {}
    try:
        delay = float(data.get('delay', 0))
    except (TypeError, ValueError):
        return jsonify({'error': 'delay must be a number'}), 400
    result = engine.set_subtitle_delay(delay)
    return jsonify(result)


@app.route('/api/control/now-next', methods=['POST'])
def api_control_now_next():
    """Control Desk keypad action: flash the aston band right now with
    what's on and what's next, rather than waiting for the automatic
    near-the-end trigger."""
    engine = direct_player
    if engine is None:
        return jsonify({'error': 'No live playout (direct mode is off)'}), 503
    result = engine.show_now_next_aston()
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@app.route('/api/control/teletext', methods=['POST'])
def api_control_teletext():
    """Cut to a teletext page and hold on it. Body: {page, subpage} — a
    specific page number always shows it; NO page (the remote's Text/TTX
    button, which has no separate on/off) toggles teletext on (page 100) or
    off (back to schedule), matching how a real teletext remote's Text
    button behaves."""
    engine = direct_player
    if engine is None:
        return jsonify({'error': 'No live playout (direct mode is off)'}), 503
    data = request.json or {}
    if data.get('page') is None:
        result = engine.toggle_teletext()
    else:
        result = engine.show_teletext(int(data['page']), int(data.get('subpage') or 1))
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@app.route('/api/control/teletext/entry', methods=['POST'])
def api_control_teletext_entry():
    """The page number as keyed in so far, shown top left over the page.
    Body: {digits: "2"} — empty clears it."""
    if direct_player is None:
        return jsonify({'error': 'No live playout'}), 503
    return jsonify(direct_player.teletext_entry((request.json or {}).get('digits') or ''))


@app.route('/api/control/teletext/fastext', methods=['POST'])
def api_control_teletext_fastext():
    """A colour-button press while teletext is showing — follows the
    current page's red/green/yellow/blue fastext link (e.g. the
    quiz's answer choices). Body: {colour: "red"|"green"|"yellow"|"blue"}."""
    engine = direct_player
    if engine is None:
        return jsonify({'error': 'No live playout (direct mode is off)'}), 503
    colour = ((request.json or {}).get('colour') or '').strip().lower()
    if colour not in ('red', 'green', 'yellow', 'blue'):
        return jsonify({'error': 'colour must be red/green/yellow/blue'}), 400
    result = engine.teletext_fastext(colour)
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@app.route('/api/control/teletext/reveal', methods=['POST'])
def api_control_teletext_reveal():
    """The Reveal button — shows/hides concealed text (quiz answers,
    spoilers) on whatever teletext page is currently showing."""
    engine = direct_player
    if engine is None:
        return jsonify({'error': 'No live playout (direct mode is off)'}), 503
    result = engine.teletext_reveal()
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@app.route('/api/control/teletext/subpage', methods=['POST'])
def api_control_teletext_subpage():
    """Manually flip to the next/previous subpage of a multi-part page
    (Listings/News/Weather also auto-rotate on their own timer — see
    DirectPlayout.show_teletext). Body: {delta: 1 or -1}."""
    engine = direct_player
    if engine is None:
        return jsonify({'error': 'No live playout (direct mode is off)'}), 503
    delta = int((request.json or {}).get('delta') or 1)
    result = engine.teletext_subpage(delta)
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@app.route('/api/control/sequence', methods=['POST'])
def api_control_sequence():
    """Build an ordered list of Control Desk steps and cut to the result —
    see SEQUENCE_STEP_TYPES (
    direct_playout.DirectPlayout) for the step
    "type" values and their extra fields. A single-step body is the
    "instant switch to X" case; several steps is a built run.
    Body: {steps: [{type, ...}, ...]}."""
    data = request.json or {}
    steps = data.get('steps') or []
    if not isinstance(steps, list) or not steps:
        return jsonify({'error': 'No steps provided'}), 400
    engine = direct_player
    result = engine.run_sequence(steps, music=data.get('music'))
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@app.route('/api/control/queue', methods=['POST'])
def api_control_queue():
    """Cut to a specific Library file (programme, film, or advert) and hold
    on it. Optional `start_seconds` plays it from that position (the position
    bar)."""
    data = request.json or {}
    path = data.get('path')
    kind = data.get('kind', 'programme')
    title = data.get('title')
    if not path:
        return jsonify({'error': 'Missing path'}), 400
    try:
        start_seconds = max(0.0, float(data.get('start_seconds') or 0))
    except (TypeError, ValueError):
        start_seconds = 0.0
    engine = direct_player
    result = engine.queue_item(path, kind, title=title, start_seconds=start_seconds)
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@app.route('/api/media/duration', methods=['GET'])
def api_media_duration():
    """A media file's duration in seconds — powers the Control Desk position
    bar's range. ?path=<file path>. Cached (duration_cache), so repeat lookups
    are cheap."""
    path = request.args.get('path')
    if not path:
        return jsonify({'error': 'Missing path'}), 400
    if not os.path.exists(path):
        return jsonify({'error': 'File not found'}), 404
    import duration_cache
    secs = duration_cache.get_duration(path, raw=True)      # the player's own positions
    return jsonify({'path': path, 'duration': secs or 0})


# ==================== Saved sequences (name a built sequence, reuse it) ====================

@app.route('/api/control/sequences', methods=['GET'])
def api_list_saved_sequences():
    return jsonify({'sequences': saved_sequences.list_sequences()})


@app.route('/api/control/sequences', methods=['POST'])
def api_save_sequence():
    """Save the sequence builder's current step list under a name, so it can
    be re-run later without rebuilding it by hand, or nested inside another
    sequence as a single "saved" step. Body: {name, steps, use_at?, active?} —
    use_at/active make it a self-scheduling intermission (see sequence_for_moment)."""
    data = request.json or {}
    try:
        entry = saved_sequences.save_sequence(data.get('name'), data.get('steps') or [],
                                              use_at=data.get('use_at'), active=data.get('active'),
                                              music=data.get('music'), announce=data.get('announce'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    return jsonify({'status': 'saved', 'sequence': entry})


@app.route('/api/control/sequences/<seq_id>', methods=['PUT'])
def api_update_saved_sequence(seq_id):
    """Overwrite an existing saved sequence in place (keeps its id) — the "edit"
    half of the builder. Body: {name, steps, use_at?, active?}."""
    data = request.json or {}
    try:
        entry = saved_sequences.update_sequence(seq_id, data.get('name'), data.get('steps') or [],
                                                use_at=data.get('use_at'), active=data.get('active'),
                                                music=data.get('music'), announce=data.get('announce'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    if not entry:
        return jsonify({'error': 'Not found'}), 404
    return jsonify({'status': 'updated', 'sequence': entry})


@app.route('/api/control/sequences/<seq_id>', methods=['DELETE'])
def api_delete_saved_sequence(seq_id):
    if not saved_sequences.delete_sequence(seq_id):
        return jsonify({'error': 'Not found'}), 404
    return jsonify({'status': 'deleted'})


@app.route('/api/standby', methods=['GET'])
def api_standby():
    """How this channel's standby junction is getting on, and what its announcer says if nobody has said."""
    import channels
    import standby
    number = (channels.get() or {}).get('number')
    return jsonify({'wanted': standby.wanted(number), 'made': standby.ready(number) is not None, 'lines': standby.LINES})


@app.route('/api/standby/starter', methods=['POST'])
def api_standby_starter():
    """Make this channel a card and a sequence to start from."""
    import channels
    import standby
    return jsonify({'sequence': standby.starter((channels.get() or {}).get('number'))})


@app.route('/api/control/sequences/<seq_id>/run', methods=['POST'])
def api_run_saved_sequence(seq_id):
    """Build a saved sequence's steps fresh and cut to it, held — the "run
    on demand" half of save/load (see api_save_sequence for saving one)."""
    entry = saved_sequences.get_sequence(seq_id)
    if not entry:
        return jsonify({'error': 'Not found'}), 404
    engine = direct_player
    if 'standby' in (entry.get('use_at') or []):
        result = engine.show_standby()          # as it is made, with its countdown and its announcer
    else:
        result = engine.run_sequence(entry['steps'], music=entry.get('music'))
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


# ==================== Control Desk quick-button grid ====================

def _fire_control_button(entry: dict) -> dict:
    """Dispatch one quick-button tap to the SAME live operation the rest of
    the Control Desk uses, by kind. Returns the engine result (or an error)."""
    engine = direct_player
    kind, ref = entry.get('kind'), entry.get('ref')
    if kind == 'producer':
        tpl = next((t for t in producer.list_producer_templates() if t['id'] == ref), None)
        if not tpl:
            return {'error': 'Producer template no longer exists'}
        # Fresh, not the still baked at save time — see producer_card_file.
        return engine.queue_item(engine.producer_card_file(ref) or tpl['file_path'],
                                 'promo', title=tpl['name'])
    if kind == 'sequence':
        seq = saved_sequences.get_sequence(ref)
        if not seq:
            return {'error': 'Saved sequence no longer exists'}
        return engine.run_sequence(seq['steps'], music=seq.get('music'))
    if kind == 'library':
        if not os.path.exists(ref):
            return {'error': 'File no longer exists'}
        return engine.queue_item(ref, entry.get('libkind') or 'programme', title=entry.get('label'))
    if kind == 'action':
        if ref == 'clock':
            return engine.show_clock()
        if ref == 'testcard':
            return engine.show_testcard()
        if ref == 'break':
            return engine.force_break()
        if ref == 'return':
            return engine.return_to_schedule()
        if ref == 'fade':
            return engine.run_sequence([{'type': 'fade', 'seconds': 2}])
        if ref == 'closedown':
            return engine.run_sequence([{'type': 'closedown', 'minutes': 5}])
        if ref == 'scramble':
            return engine.scramble_now()
        if ref == 'standby':
            return engine.show_standby()
        if ref in ('channel_up', 'channel_down'):
            return engine.channel_step(1 if ref == 'channel_up' else -1)
        return {'error': f'Unknown action: {ref}'}
    return {'error': f'Unknown button kind: {kind}'}


@app.route('/api/control/buttons', methods=['GET'])
def api_control_buttons():
    """The quick-button grid + the option lists the assign modal needs
    (Producer cards, saved sequences, transport actions, media sources)."""
    return jsonify({
        'buttons': control_buttons.get_buttons(),
        'cols': control_buttons.GRID_COLS,
        'rows': control_buttons.GRID_ROWS,
        'actions': [{'value': k, 'label': v['label'], 'icon': v['icon']}
                    for k, v in control_buttons.ACTIONS.items()],
        'producers': [{'id': t['id'], 'name': t['name']} for t in producer.list_producer_templates()],
        'sequences': [{'id': s['id'], 'name': s['name']} for s in saved_sequences.list_sequences()],
        'sources': [{'name': name, 'type': cfg.get('type', 'programme')}
                    for name, cfg in media_scanner.sources.items()],
    })


@app.route('/api/control/buttons/<int:slot>', methods=['PUT'])
def api_set_control_button(slot):
    """Assign one grid slot. Body: {kind, ref, label?, color?, libkind?}."""
    entry = control_buttons.set_button(slot, request.json or {})
    if entry is None:
        return jsonify({'error': 'Invalid slot or button definition'}), 400
    return jsonify({'status': 'saved', 'slot': slot, 'button': entry})


@app.route('/api/control/buttons/<int:slot>', methods=['DELETE'])
def api_clear_control_button(slot):
    if not control_buttons.clear_button(slot):
        return jsonify({'error': 'Invalid slot'}), 400
    return jsonify({'status': 'cleared', 'slot': slot})


@app.route('/api/control/buttons/<int:slot>/fire', methods=['POST'])
def api_fire_control_button(slot):
    """One-tap: run whatever's bound to this slot."""
    entry = control_buttons.get_button(slot)
    if not entry:
        return jsonify({'error': 'That button is not assigned'}), 404
    result = _fire_control_button(entry)
    if isinstance(result, dict) and 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@app.route('/api/control/action', methods=['POST'])
def api_control_action():
    """Fire one transport action (clock, test card, break, return, fade,
    closedown) without binding it to a quick button first: the On Air › Live
    "Cut to…" picker. Body: {action}. Same dispatch as a quick-button tap, so
    the two can never behave differently. Pinned to the channel on air (it is
    under /api/control/, see _ON_AIR_ENDPOINTS)."""
    ref = (request.json or {}).get('action')
    if ref not in control_buttons.ACTIONS:
        return jsonify({'error': f'Unknown action: {ref}'}), 400
    result = _fire_control_button({'kind': 'action', 'ref': ref})
    if isinstance(result, dict) and 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@app.route('/api/producer', methods=['GET'])
def api_list_producer():
    """List saved producer (composed-element) templates.

    Each carries its `pool` ("promo" / "card" / "furniture"), so the Sequence
    Builder's promo and card pickers split the list the same way the engine's
    random draw does. Worked out HERE rather than from `kinds` in the browser:
    the rule is not just a tag (an untagged clock card is furniture too — see
    producer.template_pool), and a second copy of it in JavaScript is how the
    two would come to disagree."""
    templates = producer.list_producer_templates()
    for t in templates:
        t['pool'] = producer.template_pool(t)
    return jsonify({'templates': templates})


@app.route('/api/producer', methods=['POST'])
def api_create_producer():
    """Render and save a new producer template. Body: {name, elements,
    background?, hold_seconds?, kinds?}. Each element: {type: "text"|
    "image"|"logo"|"rect"|"clock", x_frac, y_frac, w_frac, h_frac,
    ...type-specific fields}. `background`: {type: "house"|"color"|
    "image", ...}. `kinds`: subset of producer.CARD_KINDS — opts this
    template into the matching automatic playout junction(s)."""
    data = request.json or {}
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'Missing name'}), 400
    elements = data.get('elements') or []
    entry = producer.create_producer_template(
        name=name, elements=elements, background=data.get('background'),
        hold_seconds=float(data.get('hold_seconds', 5.0)), kinds=data.get('kinds'))
    if not entry:
        return jsonify({'error': 'Could not create that template — check the server log'}), 500
    entry = producer.set_template_options(entry['id'], data.get('options')) or entry
    return jsonify({'status': 'created', 'template': entry})


@app.route('/api/producer/<template_id>', methods=['PUT'])
def api_update_producer(template_id):
    """Re-render an existing template in place (same id, so its junction
    designation and Control Desk references survive) — the "edit" half of the
    design studio. Same body as create: {name, elements, background?,
    hold_seconds?, kinds?}."""
    data = request.json or {}
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'Missing name'}), 400
    entry = producer.update_producer_template(
        template_id, name=name, elements=data.get('elements') or [],
        background=data.get('background'),
        hold_seconds=float(data.get('hold_seconds', 5.0)), kinds=data.get('kinds'))
    if entry is None:
        return jsonify({'error': 'Not found, or could not render — check the server log'}), 404
    entry = producer.set_template_options(template_id, data.get('options')) or entry
    return jsonify({'status': 'updated', 'template': entry})


@app.route('/api/producer/kinds', methods=['GET'])
def api_producer_kinds():
    """The card "kinds" a template can be designated for, with friendly
    labels, to power the editor's "use automatically for" checkboxes."""
    return jsonify({'kinds': [{'value': k, 'label': producer.CARD_KIND_LABELS[k]} for k in producer.CARD_KINDS]})


@app.route('/api/producer/tokens', methods=['GET'])
def api_producer_tokens():
    """Every {token} a card's text can use, with what it resolves to and an
    example — the reference list shown in the Producer editor.

    Also which tokens actually FILL for each card type. A token the card isn't
    given is left on screen as the literal "{time}", and the editor's preview
    fills every token from samples, so without this the editor cannot tell the
    designer that the card they are looking at will go out with a raw
    placeholder across it."""
    ref = producer.token_reference()
    return jsonify({'tokens': producer.TOKENS,
                    'by_kind': ref['kinds'],
                    'universal': ref['universal']})


@app.route('/api/producer/fonts/import', methods=['POST'])
def api_producer_import_font():
    """Copy a .ttf/.otf file from anywhere on disk (e.g. the NAS) into
    fonts/ so it's permanently available in the font picker. Body: {path}."""
    data = request.json or {}
    path = (data.get('path') or '').strip()
    if not path:
        return jsonify({'error': 'path is required'}), 400
    result = producer.import_font(path)
    if not result:
        return jsonify({'error': 'Not a valid .ttf/.otf file, or the copy failed — check the server log'}), 400
    return jsonify({'status': 'imported', 'font': result, 'fonts': producer.list_available_fonts()})


@app.route('/api/producer/images', methods=['GET'])
def api_producer_images():
    """Images uploaded through the designer, newest first — so a picture can
    be reused on another card without uploading it again."""
    return jsonify({'images': producer.list_uploaded_images(),
                    'dir': str(producer.UPLOAD_DIR),
                    'max_mb': producer.UPLOAD_MAX_BYTES // 1024 ** 2})


@app.route('/api/producer/images/upload', methods=['POST'])
def api_producer_image_upload():
    """Upload an image from the browser into graphics/uploaded/ and return the
    path to put in a card's image_path. Multipart, field `file`.

    Untrusted input reaching the filesystem, so the name is sanitised rather
    than trusted (see producer._safe_upload_name) and the bytes are opened as
    an image before anything is written. Read with a hard cap rather than
    straight to disk: without one, a large upload is a memory or disk problem
    before any of the checks below get a look in."""
    upload = request.files.get('file')
    if upload is None:
        return jsonify({'error': 'No file uploaded'}), 400
    cap = producer.UPLOAD_MAX_BYTES
    data = upload.stream.read(cap + 1)
    if len(data) > cap:
        return jsonify({'error': f'That image is over the {cap // 1024 ** 2} MB limit'}), 413
    try:
        saved = producer.save_uploaded_image(data, upload.filename or '')
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception:  # noqa: BLE001
        logger.exception("Producer image upload failed")
        return jsonify({'error': 'Upload failed — see the server log'}), 500
    return jsonify({'status': 'uploaded', **saved,
                    'images': producer.list_uploaded_images()})


@app.route('/api/producer/preview', methods=['POST'])
def api_producer_preview():
    """Render the current (unsaved) editor state to a PNG for a true
    WYSIWYG preview — same renderer as the final clip, just skipping the
    ffmpeg encode. Body: {background?, elements}."""
    data = request.json or {}
    try:
        png_bytes = producer.render_preview_png(data.get('background'), data.get('elements') or [])
    except Exception as e:  # noqa: BLE001
        logger.error(f"Producer preview render failed: {e}")
        return jsonify({'error': str(e)}), 500
    return Response(png_bytes, mimetype='image/png')


@app.route('/api/producer/fonts', methods=['GET'])
def api_producer_fonts():
    """Font files available in fonts/ for the text-element font picker."""
    return jsonify({'fonts': producer.list_available_fonts()})


@app.route('/api/producer/<template_id>', methods=['DELETE'])
def api_delete_producer(template_id):
    if producer.delete_producer_template(template_id):
        return jsonify({'status': 'deleted'})
    return jsonify({'error': 'Not found'}), 404


@app.route('/api/producer/<template_id>/thumbnail', methods=['GET'])
def api_producer_thumbnail(template_id):
    """Serve a saved producer template's rendered still frame."""
    entry = next((t for t in producer.list_producer_templates() if t['id'] == template_id), None)
    if not entry or not entry.get('thumbnail'):
        abort(404)
    p = Path(entry['thumbnail'])
    if not p.exists():
        abort(404)
    return send_from_directory(p.parent.resolve(), p.name, mimetype='image/png')


@app.route('/api/producer/<template_id>/file', methods=['GET'])
def api_producer_file(template_id):
    """Serve a saved producer template's clip for in-browser preview."""
    entry = next((t for t in producer.list_producer_templates() if t['id'] == template_id), None)
    if not entry:
        abort(404)
    p = Path(entry['file_path'])
    if not p.exists():
        abort(404)
    return send_from_directory(p.parent.resolve(), p.name, mimetype='video/mp4')


@app.route('/api/producer/<template_id>/air', methods=['POST'])
def api_air_producer(template_id):
    """Cut to a saved producer template live and hold on it (Control Desk).

    Rendered FRESH (producer_card_file), not replayed from the clip baked at
    save time — that one is a single still, so an animated card went to air as
    a photograph of itself.

    This endpoint is pinned to the channel ON AIR (see _scope_request_to_channel
    — every path ending /air is), so a card belonging to another channel is not
    found here. That is right, but it used to say "Not found", which reads as
    "your card has been deleted"."""
    entry = next((t for t in producer.list_producer_templates() if t['id'] == template_id), None)
    if not entry:
        import channels
        on_air = channels.current_number()
        return jsonify({'error': f'That card belongs to another channel. '
                                 f'Channel {on_air} is on air, and a card can '
                                 f'only go to air on its own channel — put its '
                                 f'channel to air first.'}), 404
    engine = direct_player
    path = engine.producer_card_file(template_id) or entry.get('file_path')
    result = engine.queue_item(path, 'promo', title=entry['name'])
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


@app.route('/api/control/showreel', methods=['POST'])
def api_showreel():
    """Play everything made for the channel on air — every Producer card and
    every saved sequence, once, then back to the schedule.

    On-air scoped like every other /api/control/ route, so it reviews the
    station that is actually transmitting."""
    body = request.get_json(silent=True) or {}
    result = direct_player.build_showreel(
        cards=bool(body.get('cards', True)),
        sequences=bool(body.get('sequences', True)))
    if 'error' in result:
        return jsonify(result), 400
    return jsonify(result)


def _vo_preview_name(text: str, graphic: str) -> str:
    import hashlib
    return hashlib.md5(f"{graphic}|{text}".encode()).hexdigest() + '.mp4'


@app.route('/api/voiceover/test', methods=['POST'])
def api_voiceover_test():
    """Synthesize a one-off test line with the given provider/voice/
    speaking_rate — including values not yet saved — so the Voice-over
    settings panel can audition a combination before committing to it. Body:
    {text, provider, voice, speaking_rate, style (voice_style.py), now}. Uses its own cache dir, separate
    from cache/tts (the real continuity cache real playout reads from), so
    test synthesis can never collide with or pollute it. Note: neither TTS
    engine wired up here (kokoro_onnx / piper) exposes a pitch parameter —
    speaking rate is the one real, working tuning knob, which is why that's
    what this tests rather than a pitch control that wouldn't actually do
    anything."""
    from continuity_tts import PRIORITY_ASKED, ContinuityTTS, synthesis_priority
    data = request.json or {}
    text = (data.get('text') or '').strip() or "Now on Example Television, it's the late film."
    provider = data.get('provider') or 'kokoro'
    voice = data.get('voice') or None
    try:
        rate = float(data.get('speaking_rate')) if data.get('speaking_rate') not in (None, '') else None
    except (TypeError, ValueError):
        rate = None
    test_cache_dir = Path('cache/tts_test')
    test_cache_dir.mkdir(parents=True, exist_ok=True)
    tts = ContinuityTTS(cache_dir=str(test_cache_dir), tts_provider=provider, voice=voice, speaking_rate=rate,
                        style=data.get('style'))
    # Making a line can make a big film jump, so announcements wait for its next
    # break. Someone listening for this one is told, and may have it now.
    import picture_guard
    if not data.get('now') and not tts.is_made(text) and picture_guard.no_room() == picture_guard.BIG:
        return jsonify({'status': 'held', 'why': 'A big film is on, and making speech can make its picture jump.'})
    try:
        with synthesis_priority(PRIORITY_ASKED):
            wav_path = tts.generate_from_text(text)
    except Exception as e:  # noqa: BLE001
        logger.exception("Voice test synthesis failed")
        return jsonify({'error': str(e)}), 500
    if not wav_path:
        return jsonify({'error': 'Synthesis failed — check the provider/voice settings'}), 500
    return jsonify({'status': 'ok', 'audio_url': f'/api/voiceover/test-file/{wav_path.name}'})


@app.route('/api/voiceover/test-file/<path:relpath>', methods=['GET'])
def api_voiceover_test_file(relpath):
    """Serve a test-voice clip generated by /api/voiceover/test."""
    full = Path('cache/tts_test') / relpath
    if not full.is_file():
        abort(404)
    return send_from_directory(full.parent.resolve(), full.name, mimetype='audio/wav')


@app.route('/api/graphics/config', methods=['GET'])
def api_get_graphics_config():
    """Get graphics configuration."""
    return jsonify(graphics.get_config())


@app.route('/api/graphics/config', methods=['POST'])
def api_update_graphics_config():
    """Update graphics configuration."""
    data = request.json
    graphics.update_config(data)
    if any(str(k).startswith(('dog_', 'show_channel_logo')) for k in data):
        _logo_if_on_air()
    return jsonify({'status': 'updated', 'config': graphics.get_config()})


@app.route('/api/hdmi', methods=['GET'])
def api_hdmi_status():
    """Local HDMI output state + editable settings + available connectors/audio
    devices for the display settings panel. See hdmi_output.py."""
    st = hdmi_output.status()
    if direct_player is not None:
        # In direct mode the direct player IS the HDMI output. "Off air" keeps
        # the player running (holding on black) but reports as not-enabled so
        # the On Air/Off Air switch shows Off.
        on_air = direct_player.is_running() and not direct_player.is_offair()
        st['enabled'] = on_air
        st['running'] = on_air
        st['offair'] = direct_player.is_offair()
        st['reason'] = None
        st['direct'] = True
    return jsonify({
        'status': st,
        'settings': hdmi_output.get_settings(),
        'connectors': hdmi_output.list_connectors(),
        'audio_devices': hdmi_output.list_audio_devices(),
        # option lists for the dropdowns (value, label)
        'vo_options': [
            ['gpu', 'GPU (hardware scaling — recommended for Pi)'],
            ['drm', 'Software (drm — high CPU when upscaling)'],
        ],
        'hwdec_options': [
            ['no', 'Software decode (reliable — recommended on Pi)'],
            ['v4l2m2m-copy', 'Hardware decode (Pi — can lock up on 1080p)'],
            ['auto', 'Auto'],
        ],
    })


@app.route('/api/hdmi', methods=['POST'])
def api_hdmi_toggle():
    """Turn the Pi's own HDMI output on/off. In direct mode this starts/stops
    the direct player (which is the TV output)."""
    enabled = bool((request.json or {}).get('enabled', False))
    if direct_player is not None:
        # On air: if the player is already running (the normal case), just lift
        # the off-air blackout — instant. Only cold-start it if it isn't running
        # at all. Off air: blank to black without tearing mpv down.
        if enabled:
            # set_offair(False) ALWAYS, even when the engine is stopped. It is
            # what clears the stored Off Air flag and takes the display back
            # from the console, and it starts the loop itself when that is what
            # is needed. Branching on is_running() here was wrong once the
            # console handover began stopping the loop: the engine was not
            # running, so this took the bare start() path, the flag was never
            # cleared, and the station came back up and immediately blacked
            # itself out again.
            direct_player.set_offair(False)
            if not direct_player.is_running():
                direct_player.start()
        else:
            direct_player.set_offair(True)
        st = hdmi_output.status()
        on_air = direct_player.is_running() and not direct_player.is_offair()
        st.update(enabled=on_air, running=on_air, offair=direct_player.is_offair(),
                  reason=None, direct=True)
        return jsonify(st)
    return jsonify(hdmi_output.set_enabled(enabled))


@app.route('/api/display/console-offair', methods=['GET', 'POST'])
def api_console_offair():
    """Whether switching the HDMI output off hands the screen back to the Pi's
    console (with the Pidiffusion caption) or holds on black.

    Stored in playout.json beside the Off Air flag, because it is the same
    decision: what the television shows when the station is not transmitting.
    """
    path = CONFIG_DIR / 'playout.json'
    try:
        cfg = json.loads(path.read_text())
    except Exception:  # noqa: BLE001
        cfg = {}
    if request.method == 'POST':
        cfg['console_when_offair'] = bool((request.json or {}).get('enabled', False))
        try:
            path.write_text(json.dumps(cfg, indent=2))
        except Exception as e:  # noqa: BLE001
            return jsonify({'error': str(e)}), 500
    return jsonify({'enabled': bool(cfg.get('console_when_offair', False))})


@app.route('/api/display/output', methods=['GET'])
def api_display_output():
    """HDMI or composite: what the Pi booted into, what the boot files will come
    up on next time, and whether the root helper that writes them is installed.
    See video_output.py."""
    return jsonify(video_output.status())


@app.route('/api/display/output', methods=['POST'])
def api_display_output_set():
    """Switch the picture between HDMI and composite. Body: {output, reboot}.

    Composite turns every HDMI port off on a Pi 4, and the choice is made at
    boot, so this rewrites the boot files (through the root-owned helper) and,
    with reboot: true, restarts the Pi three seconds later so the answer can
    reach the browser first. Choosing the output that is already running just
    cancels a switch that was waiting for a reboot."""
    import subprocess
    data = request.json or {}
    output = data.get('output')
    if output not in video_output.OUTPUTS:
        return jsonify({'error': f'output must be one of {", ".join(video_output.OUTPUTS)}'}), 400
    helper = video_output.helper_state()
    if not helper['installed']:
        return jsonify({'error': 'Not set up yet: run docs/video-output-setup.sh once '
                                 '(sudo bash docs/video-output-setup.sh)'}), 501
    if not helper['current']:
        return jsonify({'error': 'The installed helper is out of date: run '
                                 'docs/video-output-setup.sh again'}), 409
    try:
        r = subprocess.run(['sudo', '-n', video_output.HELPER_PATH, 'apply', output],
                           capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return jsonify({'error': 'The helper did not finish in 30s; nothing was rebooted'}), 500
    try:
        done = json.loads(r.stdout or '{}')
    except ValueError:
        done = {}
    if r.returncode != 0 or done.get('error'):
        return jsonify({'error': done.get('error') or (r.stderr or r.stdout or 'helper failed').strip()}), 500
    st = video_output.status()
    st['changed'] = done.get('changed', [])
    st['rebooting'] = False
    if data.get('reboot') and st.get('pending'):
        if not os.path.exists(_REBOOT_SCRIPT):
            st['warning'] = ('Saved for the next boot, but this box has no reboot helper: '
                             'restart the Pi yourself')
        else:
            logger.warning("Video output: switching to %s, rebooting in 3s", output)

            def _reboot():
                try:
                    subprocess.run(['sudo', '-n', _REBOOT_SCRIPT],
                                   capture_output=True, text=True, timeout=10)
                except Exception:  # noqa: BLE001
                    logger.exception("Video output: reboot failed")
            threading.Timer(3.0, _reboot).start()
            st['rebooting'] = True
    return jsonify(st)


@app.route('/api/display/sound', methods=['GET'])
def api_display_sound():
    """Which socket the sound leaves by, what is plugged into each, and where it
    is really going right now. See sound_output.py."""
    return jsonify(hdmi_output.sound_status())


@app.route('/api/display/sound', methods=['POST'])
def api_display_sound_set():
    """Send the sound to another socket. Body: {output: auto|hdmi0|hdmi1|jack}.
    Moves it while the programme plays; the player is only restarted if it
    would not take the change."""
    choice = (request.json or {}).get('output')
    if choice not in sound_output.CHOICES:
        return jsonify({'error': f'output must be one of {", ".join(sound_output.CHOICES)}'}), 400
    if choice != sound_output.AUTO:
        sock = next(s for s in hdmi_output.sound_status()['sockets'] if s['id'] == choice)
        if not sock['available']:
            return jsonify({'error': f"{sock['label']} is not available on this box right now"}), 409
    device = hdmi_output.save_sound(choice)
    logger.info("Sound output: %s chosen, using %s", choice, device or 'the player default')
    if direct_player is not None and direct_player.is_running():
        if not direct_player.set_sound_device(device):
            logger.warning("Sound output: the player would not switch live, restarting it")
            direct_player.restart_player()
    return jsonify(hdmi_output.sound_status())


@app.route('/api/display/picture-lower', methods=['GET', 'POST'])
def api_display_picture_lower():
    """How far down the screen the picture starts, for a viewer that loses the
    top edge (a Slingbox). Body: {percent: 0-5}. Moves while the programme plays."""
    most = hdmi_output.PICTURE_LOWER_MOST
    if request.method == 'GET':
        return jsonify({'percent': hdmi_output.picture_lower(), 'most': most})
    asked = (request.get_json(silent=True) or {}).get('percent')
    if isinstance(asked, bool) or not isinstance(asked, (int, float)) or not 0 <= asked <= most:
        return jsonify({'error': f'percent must be a number from 0 to {most:g}'}), 400
    kept = hdmi_output.save_picture_lower(asked)
    logger.info("Picture starts %s%% down the screen", kept)
    moved = True
    if direct_player is not None and direct_player.is_running():
        moved = direct_player.set_picture_lower(kept)
    return jsonify({'percent': kept, 'most': most, 'moved': moved})


@app.route('/api/hdmi/settings', methods=['POST'])
def api_hdmi_settings():
    """Apply display settings live (video output, decode, connector, audio
    device, A/V delay, extra mpv flags). Restarts the on-screen mpv only."""
    result = hdmi_output.apply_settings(request.json or {})
    # In direct mode, re-launch the direct player's mpv so the new display
    # settings (vo/hwdec/connector/audio/delay/extra) take effect.
    if direct_player is not None:
        direct_player.restart_player()
        result.update(direct=True, running=direct_player.is_running())
    return jsonify(result)


@app.route('/api/cec', methods=['GET'])
def api_cec_status():
    """HDMI-CEC remote control state — see cec_remote.py. Lets the TV's own
    remote drive playout actions (Subtitle button, EPG/Text button, etc.)
    over the same HDMI cable, no extra hardware."""
    return jsonify(cec_remote.status())


@app.route('/api/cec', methods=['POST'])
def api_cec_settings():
    """Enable/disable the CEC listener and/or edit its key->action mapping.
    Body: {enabled: bool, device: str, key_map: {ui-cmd-name: action}}.
    Takes effect within ~30s (the listener re-reads its config on its own
    retry loop) without needing a service restart."""
    return jsonify(cec_remote.save_config(request.json or {}))


@app.route('/api/local-remote', methods=['GET'])
def api_local_remote_status():
    """Local remote control state — see local_remote.py. A Bluetooth/USB
    remote, an IR receiver (via lirc/ir-keytable), or a keyboard plugged
    straight into the Pi, driving the same actions as the CEC path — the
    fallback for TVs whose CEC doesn't forward remote key presses (see
    cec_remote.py's docstring)."""
    return jsonify(local_remote.status())


@app.route('/api/local-remote', methods=['POST'])
def api_local_remote_settings():
    """Enable/disable the local-remote listener and/or edit its key->action
    mapping. Body: {enabled: bool, device: str, key_map: {KEY_NAME: action}}."""
    return jsonify(local_remote.save_config(request.json or {}))


@app.route('/api/local-remote/learn', methods=['POST'])
def api_local_remote_learn():
    """Block briefly for the next key press on the given (or auto-picked)
    device and return its Linux key name — the settings panel's "press the
    button now" flow, so the user never has to know/guess key names
    themselves. Body: {device: str, timeout: float}."""
    data = request.json or {}
    device = (data.get('device') or '').strip() or None
    timeout = float(data.get('timeout') or 10.0)
    key = local_remote.learn_next_key(device, timeout=timeout)
    if key is None:
        return jsonify({'error': 'No key press seen — try again and press firmly within the window'}), 408
    return jsonify({'key': key})


@app.route('/api/buttons', methods=['GET', 'POST'])
def api_gpio_buttons():
    """Push buttons wired to the Pi's pins: see gpio_buttons.py.
    POST {enabled?: bool, buttons?: [{action, pin}]}."""
    if request.method == 'POST':
        try:
            gpio_buttons.save(request.get_json(silent=True) or {})
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
    return jsonify(gpio_buttons.status())


@app.route('/api/buttons/find', methods=['POST'])
def api_gpio_buttons_find():
    """Wait for a button to be pressed, and say which pin it is on. It does nothing else."""
    try:
        pin = gpio_buttons.find(10)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    if pin is None:
        return jsonify({'error': 'No button was pressed. Check that it goes between a pin and a ground.'}), 408
    return jsonify({'pin': pin, 'at': gpio_buttons.PINS[pin]})


# ---- Bluetooth pairing for the local remote ------------------------------
# The settings panel's device dropdown only ever listed input devices that
# were ALREADY paired and connected, so a Bluetooth handset had to be paired
# over ssh with bluetoothctl by hand — no use when the remote is what you
# meant to drive the station with. See bluetooth_remote.py.

@app.route('/api/local-remote/bluetooth', methods=['GET'])
def api_local_remote_bluetooth():
    """Adapter state, current scan state, and every device bluez knows about.
    Also the panel's only route to WHY pairing is impossible (a soft-blocked
    radio, no adapter, bluetoothd down) rather than just an empty list."""
    return jsonify(bluetooth_remote.status())


@app.route('/api/local-remote/bluetooth/scan', methods=['POST'])
def api_local_remote_bluetooth_scan():
    """Start a background discovery run. Returns at once — discovery is 15-30s
    of wall clock and this is an on-air endpoint, so the UI polls the GET above
    for results while it runs rather than holding a Flask worker.
    Body: {seconds: int}."""
    data = request.json or {}
    res = bluetooth_remote.start_scan(int(data.get('seconds') or 20))
    return (jsonify(res), 409) if res.get('error') else jsonify(res)


@app.route('/api/local-remote/bluetooth/pair', methods=['POST'])
def api_local_remote_bluetooth_pair():
    """Pair + trust + connect a handset, and report the /dev/input node it
    became so the panel can select it straight away. Body: {mac: str}."""
    res = bluetooth_remote.pair((request.json or {}).get('mac') or '')
    return (jsonify(res), 400) if res.get('error') else jsonify(res)


@app.route('/api/local-remote/bluetooth/connect', methods=['POST'])
def api_local_remote_bluetooth_connect():
    """Reconnect an already-paired handset. Body: {mac: str}."""
    res = bluetooth_remote.connect((request.json or {}).get('mac') or '')
    return (jsonify(res), 400) if res.get('error') else jsonify(res)


@app.route('/api/local-remote/bluetooth/disconnect', methods=['POST'])
def api_local_remote_bluetooth_disconnect():
    """Drop the connection but keep the bond. Body: {mac: str}."""
    res = bluetooth_remote.disconnect((request.json or {}).get('mac') or '')
    return (jsonify(res), 400) if res.get('error') else jsonify(res)


@app.route('/api/local-remote/bluetooth/forget', methods=['POST'])
def api_local_remote_bluetooth_forget():
    """Remove the bond entirely — the handset must be put back into pairing
    mode to be added again. Body: {mac: str}."""
    res = bluetooth_remote.forget((request.json or {}).get('mac') or '')
    return (jsonify(res), 400) if res.get('error') else jsonify(res)


# ==================== System actions (NAS reconnect / reboot) ====================
# The `pi` user has NO general sudo access on this box (confirmed 2026-07-22 —
# `sudo -n` always needs a password). Both actions below genuinely need root
# (systemctl on a system unit; reboot), so they only work once a one-time
# setup has installed two root-owned wrapper scripts at fixed paths plus a
# narrowly-scoped sudoers NOPASSWD rule for exactly those two paths (nothing
# broader) — see docs/system-actions-setup.sh for the one-time commands.
# Until that's done these endpoints fail cleanly with a clear message instead
# of hanging on a password prompt that will never come.
_RECONNECT_NAS_SCRIPT = "/usr/local/bin/tvstation-reconnect-nas.sh"
_REBOOT_SCRIPT = "/usr/local/bin/tvstation-reboot.sh"


@app.route('/api/system/reconnect-nas', methods=['POST'])
def api_reconnect_nas():
    """Reset + restart the NAS network-mount unit. A network blip can leave
    systemd's automount permanently "failed" (mount-start-limit-hit) even once
    the NAS is reachable again — confirmed live 2026-07-22: the automount hit
    its retry limit during a brief outage and never recovered on its own, even
    hours after the network came back, leaving direct_playout crash-looping
    with no media reachable. This clears the failed state and re-triggers it.

    Runs every installed reconnect wrapper and reports every share the station
    knows about, so "reconnect the NAS" means all of them.

    Known limit: a share added through the UI (slots 2-4) is mounted by the
    generic helper, which only knows `mount` and `unmount` — it has no
    reconnect action, and such a share has no wrapper of its own. Those are
    still CHECKED and reported here, so a failure is visible rather than
    silent, but clearing a failed automount for one needs either its own
    wrapper or a reconnect action added to the helper."""
    import subprocess
    import system_paths

    # EVERY reconnect wrapper for a share still in use, not just the first. This station has two shares
    # — the media library and the one holding its own storage — each with its
    # own installed wrapper, and only the library's was ever run. So a button
    # labelled "Reconnect NAS drive" left the other share failed, which is how
    # a library can be half-missing with the repair button reporting success.
    scripts = [s for s, _state in system_paths.nas_reconnect_wrappers()]
    if not scripts:
        return jsonify({'error': 'Not set up yet — run the one-time setup script '
                                 '(docs/system-actions-setup.sh) once via SSH first'}), 501

    errors = []
    for script in scripts:
        try:
            r = subprocess.run(["sudo", "-n", script],
                               capture_output=True, text=True, timeout=30)
            if r.returncode != 0:
                errors.append(f"{os.path.basename(script)}: "
                              f"{(r.stderr or '').strip()[-200:] or 'failed'}")
        except subprocess.TimeoutExpired:
            errors.append(f"{os.path.basename(script)}: timed out")
        except Exception as e:  # noqa: BLE001 — one bad wrapper must not skip the rest
            errors.append(f"{os.path.basename(script)}: {e}")

    # Verify by MOUNT POINT rather than by "the script ran". Checks every share
    # the station knows about, so the answer covers what was actually asked.
    points = {}
    try:
        import system_paths
        points[str(system_paths.library_nas_mount())] = 'media library'
    except Exception:  # noqa: BLE001
        pass
    try:
        import nas_servers
        for s in (nas_servers.load_servers() or []):
            if s.get('mount_point'):
                points.setdefault(str(s['mount_point']), s.get('name') or s['mount_point'])
    except Exception:  # noqa: BLE001
        logger.debug("Could not read the NAS server registry", exc_info=True)

    mounts = []
    for path, name in sorted(points.items()):
        try:
            ok = os.path.ismount(path) and bool(os.listdir(path))
        except Exception:  # noqa: BLE001
            ok = False
        mounts.append({'name': name, 'path': path, 'mounted': ok})

    up = [m for m in mounts if m['mounted']]
    down = [m for m in mounts if not m['mounted']]
    result = {'mounts': mounts, 'reconnected': len(up), 'total': len(mounts)}
    if errors:
        result['errors'] = errors
    if down:
        result['status'] = 'partial' if up else 'failed'
        result['error'] = ('Still unreachable: '
                           + ', '.join(f"{m['name']} ({m['path']})" for m in down))
        return jsonify(result), 500
    result['status'] = 'reconnected'
    return jsonify(result)


@app.route('/api/system/restart-service', methods=['POST'])
def api_restart_service():
    """Restart the station service — the small hammer, next to reboot's large one.

    Almost everything that needs "turning it off and on again" needs only this:
    the Python modules and the Jinja templates both load once at startup, so a
    setting that says "needs a restart" means THIS, not a reboot. Around twenty
    seconds, and the picture rejoins the same programme mid-slot, against a
    minute or two for the whole Pi.

    It restarts by EXITING, and letting the unit's `Restart=always` bring it
    back. That is not a trick, it is the only thing that reliably works from in
    here. Calling `systemctl restart` on our own unit was tried first and
    silently did nothing (2026-08-04): the child issuing it lives in the unit's
    own cgroup, so systemd's stop kills it mid-restart. The identical command
    run from an SSH shell — outside that cgroup — restarts the service every
    time, which is what made the cause obvious. `--no-block` would survive it,
    but the NOPASSWD sudoers rule names the command exactly and would no longer
    match.

    Exiting instead needs no sudo at all, so unlike reconnect-nas and reboot it
    works on a fresh install with no one-time setup done."""
    import signal
    import threading

    def _stop_shortly():
        # Long enough for the reply above to reach the browser. The UI polls
        # for the station to answer again, so a second either way is invisible.
        time.sleep(1.0)
        # Persist what the probes learned this run — the caches flush every 20
        # entries, so without this the last few are lost on every restart, and
        # a restart is exactly when they are about to be wanted.
        for mod in ("codec_cache", "duration_cache"):
            try:
                __import__(mod).flush()
            except Exception:  # noqa: BLE001
                logger.exception("Could not flush %s before restarting", mod)
        # SIGTERM ourselves, which is precisely what `systemctl restart` does
        # to us — same shutdown path, same code, nothing special-cased.
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=_stop_shortly, daemon=True, name="restart-request").start()
    logger.info("Service restart requested from the web UI — stopping in 1s, "
                "systemd restarts us after RestartSec")
    return jsonify({'status': 'restarting'})


@app.route('/api/system/reboot', methods=['POST'])
def api_reboot_device():
    """Reboot the Pi. Requires the same one-time sudoers setup as
    reconnect-nas (see docs/system-actions-setup.sh). The HTTP response may
    never reach the browser — the box goes down almost immediately after
    systemctl reboot returns, which is expected."""
    import subprocess
    if not os.path.exists(_REBOOT_SCRIPT):
        return jsonify({'error': 'Not set up yet — run the one-time setup script '
                                 '(docs/system-actions-setup.sh) once via SSH first'}), 501
    try:
        subprocess.run(["sudo", "-n", _REBOOT_SCRIPT], capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired:
        pass  # the reboot itself may already be underway by the time this fires
    return jsonify({'status': 'rebooting'})


# ==================== Settings backup / restore ====================
# The settings ARE config/*.json, and those are gitignored, so `git pull`
# upgrades already leave them alone. What they don't survive is a fresh clone,
# a move to another box, or a dead card. See settings_backup.py — which also
# explains why restore treats every archive as hostile.

@app.route('/api/settings/backups', methods=['GET'])
def api_settings_backups():
    import settings_backup
    return jsonify({'backups': settings_backup.listing()})


@app.route('/api/settings/backup', methods=['POST'])
def api_settings_backup_create():
    """Write an archive of the current settings. Body: {with_metadata: bool} —
    the library metadata (tags, ratings, watersheds) is slow to recreate by
    hand but much larger, so it's opt-in."""
    import settings_backup
    data = request.json or {}
    try:
        path = settings_backup.create(with_metadata=bool(data.get('with_metadata')))
    except Exception as e:  # noqa: BLE001
        logger.exception("Settings backup failed")
        return jsonify({'error': str(e)}), 500
    return jsonify({'status': 'ok', 'name': path.name, 'bytes': path.stat().st_size})


@app.route('/api/settings/backup/<name>', methods=['GET'])
def api_settings_backup_download(name):
    """Download one archive. `name` comes straight off the URL, so it is
    resolved rather than joined — see settings_backup.resolve."""
    import settings_backup
    try:
        path = settings_backup.resolve(name)
    except ValueError as e:
        return jsonify({'error': str(e)}), 404
    return send_file(path, as_attachment=True, download_name=path.name)


@app.route('/api/settings/backup/<name>', methods=['DELETE'])
def api_settings_backup_delete(name):
    import settings_backup
    try:
        settings_backup.resolve(name).unlink()
    except ValueError as e:
        return jsonify({'error': str(e)}), 404
    except OSError as e:
        return jsonify({'error': str(e)}), 500
    return jsonify({'status': 'deleted', 'name': name})


@app.route('/api/settings/restore', methods=['POST'])
def api_settings_restore():
    """Replace the live settings, either from an archive already in backups/
    ({name: ...}) or from one uploaded in the `file` field.

    An uploaded archive is untrusted input reaching a tar extractor, which is
    exactly the shape of a path-traversal bug — settings_backup.restore
    refuses anything outside config/*.json and metadata/, and refuses links
    and devices outright. It also takes its own safety copy first, so this is
    reversible."""
    import tempfile
    import settings_backup
    upload = request.files.get('file')
    tmp = None
    try:
        if upload is not None:
            tmp = Path(tempfile.mkdtemp()) / 'upload.tar.gz'
            upload.save(tmp)
            archive = tmp
        else:
            name = (request.json or {}).get('name') if request.is_json else request.form.get('name')
            if not name:
                return jsonify({'error': 'Give a backup name, or upload a file'}), 400
            archive = settings_backup.resolve(name)
        result = settings_backup.restore(archive)
    except ValueError as e:          # rejected archive, or unknown name
        return jsonify({'error': str(e)}), 400
    except Exception as e:  # noqa: BLE001
        logger.exception("Settings restore failed")
        return jsonify({'error': str(e)}), 500
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    result['status'] = 'ok'
    result['restart_required'] = True
    return jsonify(result)


@app.route('/api/nas-servers', methods=['GET'])
def api_nas_servers():
    """List configured network storage servers (config/nas_servers.json) with
    live mounted status, for the Media Sources panel's "NAS Servers" list and
    to pre-fill the Add Source modal's path field."""
    return jsonify({'servers': nas_servers.load_servers()})


@app.route('/api/nas-servers', methods=['POST'])
def api_nas_servers_add():
    """Mount + register a new NAS server (slots 2-4 — slot 1 is the existing
    main one). Body: {name, host, share, auth: "guest"|"credentials",
    username?, password?}. Needs the one-time docs/system-actions-setup-nas-
    generic.sh to have been run once via SSH; fails with a clear message
    (not a hang) if it hasn't."""
    data = request.json or {}
    try:
        entry = nas_servers.add_server(
            name=data.get('name'), host=data.get('host'), share=data.get('share'),
            auth=data.get('auth'), username=data.get('username'), password=data.get('password'))
    except RuntimeError as e:
        return jsonify({'error': str(e)}), 400
    return jsonify({'status': 'added', 'server': entry})


@app.route('/api/nas-servers/<name>', methods=['DELETE'])
def api_nas_servers_remove(name):
    """Remove a NAS server. Unmounts it properly (fstab line, automount unit,
    credentials file) when this app is what mounted it — slots 2-4; anything set
    up outside the app (slot 1, or `managed: false` fstab entries) is only
    deregistered from the panel, with its mount left alone. Refused while a
    storage category still lives on it, which would strand those files."""
    try:
        result = nas_servers.remove_server(name)
    except RuntimeError as e:
        return jsonify({'error': str(e)}), 400
    return jsonify({'status': 'removed', **result})


@app.route('/api/storage/servers', methods=['GET'])
def api_storage_servers():
    """Which NAS servers a storage category could be moved to right now (mounted
    ones only) — populates the "which NAS?" picker beside the Remote choice."""
    return jsonify({'servers': storage_offload.available_servers()})


@app.route('/api/storage/status', methods=['GET'])
def api_storage_status():
    """Status + size of each local runtime-storage category (downloads,
    program profiles, period archive, render cache, graphics) — local
    vs offloaded to the NAS. See storage_offload.py."""
    return jsonify({'categories': storage_offload.all_status()})


@app.route('/api/storage/disk-overview', methods=['GET'])
def api_storage_disk_overview():
    """Total/used/free space for the Pi's own disk and every mounted NAS
    server — read-only, no privileged access needed."""
    return jsonify({'disks': storage_offload.disk_overview()})


@app.route('/api/cache-janitor/status', methods=['GET'])
def api_cache_janitor_status():
    """Current cache/normalized size vs the configured cap, plus config."""
    return jsonify(cache_janitor.status())


@app.route('/api/cache-janitor/config', methods=['POST'])
def api_cache_janitor_config():
    """Update the cap (GB), minimum age before eviction (hours), enabled
    flag, and check interval. See cache_janitor.py for why entries younger
    than min_age_hours are never evicted regardless of the cap."""
    cfg = cache_janitor.save_config(request.json or {})
    return jsonify({'status': 'updated', 'config': cfg})


@app.route('/api/cache-janitor/run-now', methods=['POST'])
def api_cache_janitor_run_now():
    """Run one eviction pass immediately (respects the same cap/min-age as
    the background loop — this isn't a 'wipe it all' button)."""
    result = cache_janitor.run_once()
    return jsonify(result)


@app.route('/api/storage/<category>/migrate', methods=['POST'])
def api_storage_migrate(category):
    """Move one storage category to/from the NAS. Body: {target: "local"|
    "remote", confirm_risk: bool, server?}. `confirm_risk` is required for
    categories marked risky (cache/graphics — read live during air, see
    storage_offload.CATEGORIES); the UI shows a warning dialog before setting it.
    `server` names WHICH NAS "remote" means (a registered server's name or mount
    point); omitted, it's the Pi's own runtime NAS as before. Only one migration
    runs at a time, same single-job pattern as the downloader."""
    if category not in storage_offload.CATEGORIES:
        return jsonify({'error': 'unknown storage category'}), 404
    data = request.json or {}
    target = data.get('target')
    confirm_risk = bool(data.get('confirm_risk'))
    server = data.get('server') or None
    if target not in ('local', 'remote'):
        return jsonify({'error': "target must be 'local' or 'remote'"}), 400

    with storage_lock:
        if storage_job['status'] == 'running':
            return jsonify({'error': 'a storage migration is already in progress'}), 409
        storage_job.update({'status': 'running', 'category': category, 'target': target,
                            'server': server, 'error': None})

    def run():
        try:
            storage_offload.migrate(category, target, confirm_risk=confirm_risk, server=server)
        except Exception as e:  # noqa: BLE001
            logger.exception(f"Storage migration failed for {category} -> {target}")
            with storage_lock:
                storage_job.update({'status': 'error', 'error': str(e)})
            return
        with storage_lock:
            storage_job.update({'status': 'done', 'error': None})

    threading.Thread(target=run, daemon=True).start()
    return jsonify({'status': 'started'})


@app.route('/api/storage/job', methods=['GET'])
def api_storage_job():
    """Poll the current/last storage migration job."""
    with storage_lock:
        return jsonify(dict(storage_job))


@app.route('/api/picture-look', methods=['GET', 'POST'])
def api_picture_look():
    """The kind of set this channel is seen on: see picture_look.py. A save goes
    straight to the screen if the channel is the one on air."""
    import channels
    import picture_look
    if request.method == 'POST':
        sent = request.get_json(silent=True)
        if not isinstance(sent, dict):
            return jsonify({'error': 'No settings were sent'}), 400
        now = picture_look.save(sent)
        _look_if_on_air()
    else:
        now = picture_look.load()
    return jsonify({'settings': now, 'looks': [dict(picture_look.of_look(x['id']), name=x['name'], about=x['about'])
                                               for x in picture_look.LOOKS],
                    'lines': list(picture_look.LINES), 'sliders': list(picture_look.SLIDERS)})


@app.route('/api/scrambler', methods=['GET', 'POST'])
def api_scrambler():
    """When, and how, this channel is scrambled: see scrambler.py."""
    import scrambler
    if request.method == 'POST':
        sent = request.get_json(silent=True)
        if not isinstance(sent, dict):
            return jsonify({'error': 'No settings were sent'}), 400
        now = scrambler.save({**scrambler.load(), **sent})
    else:
        now = scrambler.load()
    return jsonify({'settings': now, 'change': scrambler.CHANGE, 'air': scrambler.AIR, 'sound': scrambler.SOUND,
                    'line': scrambler.LINE, 'seconds': [scrambler.SHORTEST, scrambler.LONGEST], 'shader': scrambler.SHADER.read_text()})


@app.route('/api/control/scramble', methods=['POST'])
def api_control_scramble():
    """Scramble what is on for a few seconds, or clear it if it is scrambled now."""
    if direct_player is None:
        return jsonify({'error': 'No live playout'}), 400
    result = direct_player.scramble_now()
    return jsonify(result), 400 if 'error' in result else 200


@app.route('/api/picture-look/shader', methods=['POST'])
def api_picture_look_shader():
    """The shader for settings that are only being tried, for the page's preview."""
    import picture_look
    s = picture_look.tidy(request.get_json(silent=True))
    return jsonify({'shader': picture_look.shader(s), 'mono': picture_look.is_mono(s)})


@app.route('/api/voiceover/config', methods=['GET'])
def api_get_voiceover_config():
    """Get voice-over configuration (voice choice, overlay settings). Also
    includes the LLM script generator's built-in default system prompt
    (not the active one — script_generation.system_prompt is — just the
    fallback text) so the UI can pre-fill an empty box and offer a reset."""
    from playout.llm_script import DEFAULT_SYSTEM_PROMPT
    cfg = voiceover_config.load_voiceover_config()
    cfg['default_system_prompt'] = DEFAULT_SYSTEM_PROMPT
    import script_writers
    cfg['second_writer'] = script_writers.public()      # shared by every channel; never its key
    cfg['same_writing'] = voiceover_config.same_for_all()
    import local_writer
    here = local_writer.config()
    cfg['local_writer'] = {'on': here['on'], 'name': 'This machine'}
    cfg['main_key_set'] = bool(script_writers.main_key((cfg.get('script_generation') or {}).get('base_url') or ''))
    # What a line actually costs to synthesise on THIS machine, learned as
    # lines are made. The "longest wait" setting is meaningless without it —
    # set below this figure and unprepared lines are never attempted at all,
    # which is a surprising thing to discover from the sofa rather than the UI.
    try:
        import continuity_tts
        cfg['synthesis_cost_estimate'] = round(continuity_tts.synthesis_cost_estimate(), 1)
    except Exception:  # noqa: BLE001 — a hint is not worth a 500
        logger.debug("Could not read the synthesis cost estimate", exc_info=True)
    return jsonify(cfg)


@app.route('/api/voiceover/config', methods=['POST'])
def api_update_voiceover_config():
    """Update voice-over configuration."""
    cfg = voiceover_config.save_voiceover_config(request.json or {})
    return jsonify({'status': 'updated', 'config': cfg})


@app.route('/api/script-writers/same', methods=['POST'])
def api_same_script_writing():
    """Give every channel the same AI writing settings, or each its own again. Body: {on}."""
    voiceover_config.share_writing(bool((request.json or {}).get('on')))
    return jsonify({'status': 'updated', 'same_writing': voiceover_config.same_for_all()})


@app.route('/api/script-writers/second', methods=['POST'])
def api_save_second_writer():
    """Set the station's second script server (script_writers.py), for every
    channel. Body: {name, base_url, model, api, key}. A blank key keeps the one
    stored; a blank address forgets the server. The key is never sent back."""
    import script_writers
    try:
        return jsonify({'status': 'updated', 'second_writer': script_writers.save(request.json or {})})
    except ValueError as e:
        return jsonify({'error': f'Not saved: {e}.'}), 400


@app.route('/api/script-writers/main-key', methods=['POST'])
def api_save_main_writer_key():
    """Keep a key for the first script server, if it wants one. Body: {base_url,
    key, forget?}. A blank key changes nothing. The key is never sent back."""
    import script_writers
    data = request.json or {}
    try:
        return jsonify({'status': 'updated', 'key_set': script_writers.save_main_key(
            str(data.get('base_url') or ''), data.get('key'), bool(data.get('forget')))})
    except ValueError as e:
        return jsonify({'error': f'Not saved: {e}.'}), 400


@app.route('/api/local-writer', methods=['GET'])
def api_local_writer():
    """The AI writer on this machine (local_writer.py): what is here, what could be, and how it is."""
    import local_writer
    return jsonify(local_writer.state())


@app.route('/api/local-writer/<what>', methods=['POST'])
def api_local_writer_do(what):
    """look {url}, get {model} or {url}, stop, use {model}, remove {model}, on, off."""
    import local_writer as w
    d = request.get_json(silent=True) or {}
    model, url = str(d.get('model') or ''), str(d.get('url') or '')
    does = {'look': lambda: w.look_up(url), 'get': lambda: w.get(model, url), 'stop': w.stop_fetching, 'use': lambda: w.use(model),
            'remove': lambda: w.remove(model), 'on': lambda: w.turn(True), 'off': lambda: w.turn(False)}.get(what)
    if not does:
        return jsonify({'error': 'There is no such thing to do.'}), 404
    try:
        return jsonify(does())
    except ValueError as e:
        why = str(e)
        return jsonify({'error': why[:1].upper() + why[1:] + '.'}), 400


@app.route('/api/script-writers/try', methods=['POST'])
def api_try_script_writer():
    """One sample line from one server, as saved, about a programme on this
    channel today. Body: {which: main|second|local}. Nothing is kept or aired."""
    import random
    from playout import llm_script
    from promo_reels import _PROGRAMMES
    slots = _editing_scheduler().get_day_schedule(datetime.now().strftime('%A').lower())
    shows = [s for s in slots or [] if s.get('title') and s.get('media') and not s.get('disabled')
             and s.get('type') in _PROGRAMMES]
    if not shows:
        return jsonify({'error': 'There is no programme on this channel today to write about.'}), 409
    s = random.choice(shows)
    which = (request.json or {}).get('which')
    which = which if which in ('second', 'local') else 'main'
    return jsonify({**llm_script.sample(which, {'title': s['title'], 'time_str': s.get('time'), 'path': s['media']}),
                    'title': s['title'], 'time': s.get('time')})


@app.route('/api/voiceover/voices', methods=['GET'])
def api_list_voiceover_voices():
    """List available TTS voices per provider."""
    import voice_style
    return jsonify({'voices': voiceover_config.list_available_voices(), 'manners': voice_style.MANNERS})


# Media sources that cannot be read, refreshed by a background watcher. See
# _start_source_watch for why this is not simply asked on the request path.
_dead_sources: list = []


def _start_source_watch(interval_seconds: int = 30) -> None:
    """Keep a current list of unreadable media sources for the dashboard.

    In the background for two reasons. /api/system-status is polled every few
    seconds by every open tab, so this must cost nothing there — and a STALLED
    mount makes the check itself slow, which on the request path would hang the
    web UI for everyone at once, exactly when it is most needed. The interval
    is deliberately shorter than MediaScanner._READABLE_TTL_SECONDS so the
    request path always finds a warm answer and never stats a share itself.

    This is the alarm that was missing between 2026-11-04 and 11-10: both
    library sources were unreadable for six days and nothing anywhere said so.
    """
    global _dead_sources

    def run():
        global _dead_sources
        was = []
        first = True
        while True:
            try:
                dead = media_scanner.unavailable_sources(refresh=True)
                names = [d['name'] for d in dead]
                if first:
                    # Say so once at startup, even when everything is fine.
                    # The fault this watches for is invisible by nature, so
                    # "the alarm is armed" is worth one line in the log —
                    # otherwise the only way to know it works is to lose the
                    # library again.
                    logger.info("Source watch armed: %d enabled source(s), %s",
                                sum(1 for s in media_scanner.sources.values()
                                    if s.get('enabled', True)),
                                f"{len(dead)} unreadable" if dead else "all readable")
                    first = False
                if names != was:
                    if dead:
                        logger.error(
                            "MEDIA SOURCE UNREADABLE: %s. Nothing can be scheduled or "
                            "played from %s — check the NAS mounts. The dashboard is "
                            "showing this too.",
                            ", ".join(f"{d['name']} ({d['path']})" for d in dead),
                            "them" if len(dead) > 1 else "it")
                    else:
                        logger.warning("All media sources are readable again.")
                    was = names
                _dead_sources = dead
            except Exception:  # noqa: BLE001 — a watcher must never die
                logger.debug("Source watch failed", exc_info=True)
            time.sleep(interval_seconds)

    threading.Thread(target=run, daemon=True, name="source-watch").start()


@app.route('/api/system-status', methods=['GET'])
def api_system_status():
    """Get overall system status. In direct-playback mode this reflects the
    direct player (what's actually on the TV), not the idle HLS controller."""
    if direct_player is not None:
        s = direct_player.status()
        now = s.get('now_playing') or {}
        cp = {'title': now.get('title'), 'type': now.get('type'),
              'source': now.get('type')} if now.get('title') else None
        # The programme this slot belongs to, distinct from `current_program`
        # above (which reflects whatever's LITERALLY on screen this second —
        # an ident, a break card, a hold — and legitimately changes during a
        # break). Lets the sidebar keep the programme name up throughout its
        # own breaks instead of it flipping to "Mid Programme Break".
        pc = s.get('programme_context')
        return jsonify({
            'stream': {'running': s.get('running'), 'playlist_ready': s.get('running'),
                       'config': {'resolution': '1920x1080', 'framerate': 50}},
            'playback_running': s.get('running'),
            'building': False,
            'error': None,
            'day': datetime.now().strftime('%A').lower(),
            'current_program': cp,
            # The file actually on screen, so the Rundown can highlight what is
            # PLAYING rather than what the wall clock says should be. Costs
            # nothing here — the engine records it at loadfile time.
            'on_air_file': s.get('file'),
            'programme_context': pc,
            # From the ENGINE's running order, not the calendar day. Empty here
            # made the sidebar fall back to /api/next-programs, which reads the
            # calendar day and so listed the wrong night overnight.
            'up_next': direct_player.up_next(4),
            'held': s.get('held', False),
            'graphics_config': graphics.get_config(),
            'mode': 'direct',
            # Unreadable media sources, for the dashboard's alert banner.
            'dead_sources': _dead_sources,
        })
    # A control panel without a TV player: what should be on, by the clock.
    current_program = scheduler.get_current_program()
    if current_program and 'end_time_minutes' in current_program:
        now_dt = datetime.now()
        remaining_min = current_program['end_time_minutes'] - (now_dt.hour * 60 + now_dt.minute)
        current_program = {**current_program,
                           'seconds_remaining': max(0, remaining_min * 60 - now_dt.second)}
    return jsonify({
        'stream': {'running': False, 'playlist_ready': False, 'config': {'resolution': '1280x720', 'framerate': 25}},
        'playback_running': False,
        'building': False,
        'error': None,
        'day': None,
        'current_program': current_program,
        'up_next': [],
        'held': False,
        'graphics_config': graphics.get_config(),
        'mode': 'web',
        'dead_sources': _dead_sources,
    })


# ==================== Error Handlers ====================

@app.errorhandler(404)
def not_found(error):
    return jsonify({'error': 'Not found'}), 404


@app.errorhandler(500)
def server_error(error):
    logger.error(f"Server error: {error}")
    return jsonify({'error': 'Internal server error'}), 500



# ==================== Slow status panels: serve last answer, refresh behind ====================
# These GETs each walk the NAS (folder sizes, the whole library, the subtitle
# queue) and took 8-70s. The browser only runs ~6 requests per host at once, so
# a few of them on page load held up EVERYTHING behind them — switching channel
# or opening the UI "hung" for up to a minute (measured 2026-12-09). Now each
# answers from its last result straight away and refreshes in the background.
# A non-GET under the same prefix (saving that panel's settings, running it)
# drops the cached answer, so the next read after a change is always fresh.
_SWR_PATHS = {                      # GET path -> prefix whose writes invalidate it
    '/api/storage/status': '/api/storage',
    '/api/storage/disk-overview': '/api/storage',
    '/api/cache-janitor/status': '/api/cache-janitor',
    '/api/subtitles': '/api/subtitles',
    '/api/transcode': '/api/transcode',
    '/api/leaders': '/api/leaders',
    '/api/episodes/pending': '/api/episodes',
}
# The same whichever channel is asking: how big things are on the disk.
_SWR_ONE_FOR_ALL = {'/api/storage/status', '/api/storage/disk-overview', '/api/cache-janitor/status'}
_SWR_FRESH_SECS = 30.0
_SWR_REST = 10                      # one that took a minute is good for ten
_swr_cache: dict = {}               # key -> (time, body bytes, status, mimetype)
_swr_took: dict = {}                # key -> seconds the last one took
_swr_making: dict = {}              # key -> the lock of whoever is making it
_swr_busy: set = set()
_swr_lock = threading.Lock()


def _swr_key(path, query, channel):
    return (path, query or '', '' if path in _SWR_ONE_FOR_ALL else channel or '')


def _swr_compute(path, query, channel):
    """Run the real view in its own request context and keep what it returned. Anyone who
    asks for the same meanwhile waits for that one. Each used to start another: after a
    restart every page load added two counts of the whole disk to those still going, and
    with nine at once the picture stood still for a minute (2 January 2027)."""
    key, asked = _swr_key(path, query, channel), time.time()
    with _swr_lock:
        making = _swr_making.setdefault(key, threading.Lock())
    with making:
        with _swr_lock:
            entry = _swr_cache.get(key)
        if entry is not None and entry[0] >= asked:
            return entry
        began = time.time()
        entry = _swr_make(path, query, channel)
        _swr_took[key] = entry[0] - began
        return entry


def _swr_make(path, query, channel):
    headers = {'X-Channel': channel} if channel else {}
    with app.test_request_context(path, query_string=query, headers=headers):
        _scope_request_to_channel()
        resp = app.make_response(_swr_originals[path]())   # the REAL view, not the cached wrapper
        entry = (time.time(), resp.get_data(), resp.status_code, resp.mimetype)
    if 200 <= entry[2] < 300:
        with _swr_lock:
            _swr_cache[_swr_key(path, query, channel)] = entry
    return entry


def _swr_refresh_bg(path, query, channel):
    key = _swr_key(path, query, channel)
    with _swr_lock:
        if key in _swr_busy:
            return
        _swr_busy.add(key)

    def run():
        try:
            _swr_compute(path, query, channel)
        except Exception:  # noqa: BLE001
            logger.debug("Background refresh of %s failed", path, exc_info=True)
        finally:
            with _swr_lock:
                _swr_busy.discard(key)
    threading.Thread(target=run, daemon=True, name=f"swr{path}").start()


def _swr_wrap(path, view):
    def wrapped(*a, **kw):
        if request.method != 'GET':
            return view(*a, **kw)
        query = request.query_string.decode('utf-8', 'replace')
        channel = request.headers.get('X-Channel') or request.args.get('channel') or ''
        with _swr_lock:
            hit = _swr_cache.get(_swr_key(path, query, channel))
        if hit is None:
            entry = _swr_compute(path, query, channel)   # first ever ask: wait for it
            return app.response_class(entry[1], status=entry[2], mimetype=entry[3])
        if time.time() - hit[0] > max(_SWR_FRESH_SECS, _SWR_REST * _swr_took.get(_swr_key(path, query, channel), 0)):
            _swr_refresh_bg(path, query, channel)
        return app.response_class(hit[1], status=hit[2], mimetype=hit[3])
    wrapped.__name__ = getattr(view, '__name__', 'swr_view')
    return wrapped


_swr_endpoints: dict = {}
_swr_originals: dict = {}
for _rule in app.url_map.iter_rules():
    if _rule.rule in _SWR_PATHS and 'GET' in (_rule.methods or ()):
        _swr_endpoints[_rule.rule] = _rule.endpoint
for _path, _ep in _swr_endpoints.items():
    _swr_originals[_path] = app.view_functions[_ep]
    app.view_functions[_ep] = _swr_wrap(_path, _swr_originals[_path])


@app.after_request
def _swr_invalidate(resp):
    if request.method not in ('GET', 'HEAD', 'OPTIONS'):
        p = request.path or ''
        with _swr_lock:
            for key in [k for k in _swr_cache if p.startswith(_SWR_PATHS.get(k[0], '\0'))]:
                _swr_cache.pop(key, None)
    return resp


def _swr_warm():
    """Fill the cache at start-up for the on-air view and every channel, so
    even the first page load after a restart doesn't wait on the NAS."""
    try:
        import channels
        chans = [''] + [str(c['number']) for c in channels.list_channels()]
    except Exception:  # noqa: BLE001
        chans = ['']
    for path in _swr_endpoints:
        for ch in chans[:1] if path in _SWR_ONE_FOR_ALL else chans:
            try:
                _swr_compute(path, '', ch)
            except Exception:  # noqa: BLE001
                logger.debug("Warm-up of %s failed", path, exc_info=True)


if __name__ == '__main__':
    logger.info("=== %s Retro TV Station ===", station_identity.name())
    # Arm the stack dumps before anything else can hang: the faults worth
    # catching (a thread pegged at 100%, playout waiting on something that
    # never comes) are exactly the ones where you cannot get a debugger
    # attached afterwards. See stack_dump.py for why py-spy can't serve this
    # process. `kill -USR1 <pid>` from anywhere on the box.
    import stack_dump
    stack_dump.install()
    logger.info("Starting server on port 80...")
    # DIRECT file playback (FieldStation42-style: play the scheduled source
    # files straight to a locally-attached TV via mpv, NO transcoding) is the
    # only playout that's steady on a Pi 4 — see direct_playout.py and the
    # project's HLS→direct pivot. The old HLS-transcode network stream was
    # removed: it competed with the live TV for the Pi's limited CPU and was
    # unreliable. config/playout.json {"mode":"direct"} enables the TV output;
    # any other value, such as "web", runs the web UI only (a control panel with no
    # live playout — e.g. a dev box with no display), which is why start-up
    # here doesn't fail when there's no TV to drive.
    # A new installation has no such file. It plays to the TV if the player is
    # there, as the setup wizard promises; {"mode": "web"} is a panel without one.
    playout_mode = 'direct' if hdmi_output.mpv_installed() else 'web'
    try:
        playout_mode = (json.loads((CONFIG_DIR / 'playout.json').read_text())
                        .get('mode') or playout_mode).strip().lower()
    except Exception:  # noqa: BLE001
        pass

    if playout_mode == 'direct':
        logger.info("Playout mode: DIRECT file playback to the local TV")
        from direct_playout import DirectPlayout
        direct_player = DirectPlayout(scanner=media_scanner, scheduler=scheduler)
        direct_player.start()
    else:
        logger.info("Playout mode: %s — no live playout (web control panel only; "
                    "the HLS network stream has been removed)", playout_mode)

    # Nightly schedule refresh — just regenerates schedule.json. Every channel
    # in turn, each against ITS OWN schedule: _editing_scheduler is the same
    # call the manual editor and the regenerate-a-day route make, and handing
    # the loop the shared singleton instead is precisely how generating one
    # channel's day came to overwrite another's (07b6656).
    auto_schedule.start_auto_generate_loop(
        media_scanner, scheduler,
        scheduler_for=lambda: _editing_scheduler(for_write=True))
    # Watch the media sources so a dead mount reaches the dashboard (and the
    # log) in seconds rather than going unnoticed for days, as one once did.
    _start_source_watch()
    # Library enrichment (thumbnails/breaks/tags/rating) — off by default in
    # its own config; this just starts the (idle-until-enabled) ticker.
    enrichment.start_enrichment_loop(media_scanner, metadata_store)
    # Render-cache size cap (cache/normalized) — off by default in its own
    # config; evicts the oldest entries once the cache exceeds a configured
    # size. See cache_janitor.py for why this is a size cap, not true LRU.
    cache_janitor.start_background_loop(nobody_watching=_nobody_watching)
    # Subtitle generation for programmes that have none — off by default in its
    # own config. The queue is drawn from the SCHEDULE (what airs in the next
    # few days), so this stays proportional to what someone might watch rather
    # than transcribing a library that would take weeks. See subtitle_queue.py.
    import local_writer
    local_writer.start()            # only if there is one: see Presentation › Announcer
    subtitle_queue.start_worker(busy_when=_station_is_busy)
    advert_subtitles.start_worker(busy_when=_station_is_busy)
    # Auto-sync of subtitles to the soundtrack (Library editor button): told
    # when to hold off, and how to apply a result to what is on screen.
    import subtitle_sync
    subtitle_sync.quiet_check = _subtitle_sync_quiet
    subtitle_sync.on_changed = _subtitle_sync_changed
    subtitle_sync.source_of = lambda p: _subtitle_source_of(p)
    subtitle_sync.start_auto_worker()
    transcode_queue.start_worker(busy_when=_station_is_busy)
    # Finds other channels' adverts left inside recordings (off until switched
    # on in Library > Processing). See inserted_breaks.py.
    import inserted_breaks
    inserted_breaks.start_worker(transcode_queue._library_paths, busy_when=_station_is_busy,
                                 source_of=_ib_source_of,
                                 quiet_when=lambda: direct_player is not None and direct_player.well_closed_down())
    # Finds programmes uploaded inside a box, so playout can zoom them to fill
    # the screen. See picture_box.py.
    import picture_box
    picture_box.start_worker(
        library=transcode_queue._library_paths, busy_when=_station_is_busy,
        on_found=lambda p, c: direct_player is not None and direct_player.picture_shape_found(p, c))
    threading.Thread(target=_swr_warm, daemon=True, name='swr-warm').start()
    # Downloads that were waiting when the station stopped. See download_queue.py.
    import download_queue
    download_queue.on_arrival = _look_for_arrivals
    download_queue.resume()
    # Overnight continuity priming — off by default in its own config. Walks
    # tomorrow's schedule during closedown and synthesises the lines it will
    # need, so the junctions next day are cache hits instead of 45-90s cold
    # Kokoro builds on the critical path. See tts_prime_queue.py.
    import film_speed
    film_speed.start_worker(library=transcode_queue._library_paths, busy_when=_station_is_busy)
    import tts_prime_queue
    tts_prime_queue.start_worker(player=lambda: direct_player,
                                 busy_when=_station_is_busy)
    # The evening's promo reels: clips, voice and line-up, made in the same
    # overnight window once the lines above are done. See promo_reels.py.
    import picture_guard
    picture_guard.player = lambda: direct_player
    picture_guard.start_watching()
    import promo_reels
    promo_reels.start_worker(player=lambda: direct_player, busy_when=_station_is_busy)
    # The announcer's weather vocabulary — also off by default in its own
    # config. Records a bounded library of phrase fragments once, after which a
    # forecast is assembled from them at air time instead of synthesised. The
    # one kind of line tts_prime_queue above CANNOT help with, because a
    # forecast recorded overnight is yesterday's forecast. See
    # weather_fragments.py.
    import weather_fragments
    weather_fragments.start_worker(player=lambda: direct_player,
                                   busy_when=_station_is_busy)
    # A rolling news channel's stories and half hours. See newsroom/.
    from newsroom import studio as news_studio
    news_studio.start_worker(player=lambda: direct_player, busy_when=_station_is_busy)
    audio_health.start_worker(player=direct_player)
    # HDMI-CEC remote listener — off by default in its own config; this just
    # starts the (idle-until-enabled) ticker, same pattern as enrichment
    # above. Needs CAP_NET_ADMIN for cec-ctl's monitor mode, granted via
    # AmbientCapabilities in tvstation.service (see the port-80 comment
    # below for the same mechanism).
    cec_remote.start()
    # Local remote listener (Bluetooth/USB remote, IR-via-lirc, or a plain
    # keyboard) — the fallback control path for TVs whose CEC doesn't forward
    # remote key presses (see cec_remote.py). Off by default; no special
    # capability needed, the `pi` user is already in the `input` group.
    local_remote.start()
    gpio_buttons.start()        # push buttons on the front of a home-made set; off until they are set up
    # Port 80 needs CAP_NET_BIND_SERVICE (this process runs as an unprivileged
    # user) — granted via AmbientCapabilities in tvstation.service, not here.
    # STATION_PORT is for a computer where something else has port 80 (install.sh --port).
    app.run(host='0.0.0.0', port=int(os.environ.get('STATION_PORT') or 80), debug=False, threaded=True)
