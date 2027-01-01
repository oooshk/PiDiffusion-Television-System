/* Network stream switch, in the sidebar's Control card under On Air / Off Air.
 *
 * Kept in its own file so script.js is untouched: it builds its own row, talks
 * only to /api/stream (stream_control.py), and does nothing at all if the
 * Control card isn't on the page. The stream runs in its own service, so this
 * switch saves the setting and the engine follows it within a second.
 */
(function () {
    'use strict';

    const POLL_MS = 5000;       // normal
    const FAST_POLL_MS = 1000;  // just after a switch, until it settles
    let timer = null, fastUntil = 0, busy = false;

    function say(msg, type) {
        if (typeof window.toast === 'function') window.toast(msg, type || 'info');
    }

    async function call(method, body) {
        try {
            const opt = { method, cache: 'no-store', headers: { 'Content-Type': 'application/json' } };
            if (body) opt.body = JSON.stringify(body);
            const res = await fetch('/api/stream', opt);
            const json = await res.json().catch(() => ({}));
            // apiError, not error: a healthy status carries its own "error"
            // field (the encoder's last complaint), which must still render.
            if (!res.ok) return { apiError: json.error || `HTTP ${res.status}` };
            return json;
        } catch (e) {
            return { apiError: e.message };
        }
    }

    function build() {
        const anchor = document.getElementById('hdmiOutputHint');
        if (!anchor || document.getElementById('streamToggle')) return false;
        anchor.insertAdjacentHTML('afterend', `
            <label class="switch-row" id="streamRow">
                <span>Network stream <span class="hint-inline">(other TVs &amp; phones)</span></span>
                <span class="switch"><input type="checkbox" id="streamToggle"><span class="slider"></span></span>
            </label>
            <div id="streamHint" class="hint" style="margin:-4px 0 6px"></div>`);
        document.getElementById('streamToggle').addEventListener('change', onToggle);
        return true;
    }

    function esc(s) {
        return String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
    }

    function render(s) {
        const tog = document.getElementById('streamToggle');
        const hint = document.getElementById('streamHint');
        if (!tog || !hint || !s || s.apiError) return;
        if (!busy) tog.checked = !!s.enabled;

        const host = window.location.hostname;
        const base = `http://${host}:${s.port || 8060}`;
        const url = base + (s.path || '/stream.m3u8');
        const source = { test: 'test bars', kms: 'screen capture', hdmi_capture: 'HDMI capture' }[s.capture] || s.capture;
        let line = '';
        switch (s.state) {
            case 'no_service':
                line = s.enabled
                    ? '⚠ Switched on, but the stream service isn\'t running (sudo systemctl start tvstream)'
                    : 'Stream service not running';
                break;
            case 'off':
                line = '○ Off';
                break;
            case 'stopping':
                line = 'Stopping…';
                break;
            case 'starting':
                line = `Starting (${esc(source)})…`;
                break;
            case 'retrying':
                line = `⚠ ${esc(s.error || 'The encoder stopped')} (retrying)`;
                break;
            case 'stalled':
                line = `⚠ Live but stuck: ${esc(s.error || 'no new video')}`;
                break;
            case 'live': {
                const bits = [`● Live, ${esc(source)}`];
                if (s.fps !== '' && s.fps != null) {
                    const fps = +s.fps, target = +s.fps_target || 25;
                    bits.push(`${Math.round(fps)}/${target} fps`
                        + (fps < target * 0.9 ? ' ⚠ falling behind' : ''));
                }
                if (s.encoder === 'software') bits.push('software encoder');
                if (s.audio === 'silent') bits.push('no sound');
                bits.push(s.viewers === 1 ? '1 watching' : `${s.viewers || 0} watching`);
                line = bits.join(' · ');
                break;
            }
            default:
                line = esc(s.state || '');
        }
        let html = line;
        if (s.enabled && s.service) {
            html += `<br><a href="${esc(base)}/" target="_blank" rel="noopener">Watch ↗</a>`
                  + ` · <code style="user-select:all">${esc(url)}</code>`;
        }
        hint.innerHTML = html;
    }

    async function refresh() {
        if (document.hidden) return;
        render(await call('GET'));
    }

    function schedule() {
        clearTimeout(timer);
        timer = setTimeout(async () => {
            await refresh();
            schedule();
        }, Date.now() < fastUntil ? FAST_POLL_MS : POLL_MS);
    }

    async function onToggle(e) {
        const want = e.target.checked;
        busy = true;
        e.target.disabled = true;
        const r = await call('POST', { enabled: want });
        e.target.disabled = false;
        busy = false;
        if (!r || r.apiError) {
            e.target.checked = !want;
            say((r && r.apiError) || 'Could not reach the station', 'err');
            return;
        }
        render(r);
        say(want ? 'Network stream on' : 'Network stream off', 'info');
        fastUntil = Date.now() + 20000;
        schedule();
    }

    function init() {
        if (!build()) return;
        refresh();
        schedule();
        document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); });
    }

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
    else init();
})();
