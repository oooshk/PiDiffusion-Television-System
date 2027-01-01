/* Station › Remotes › Push buttons: switches wired to the Pi's pins (gpio_buttons.py).
   Needs script.js for api(), esc() and toast(). */
document.addEventListener('DOMContentLoaded', () => {
    'use strict';
    const box = document.getElementById('gpioButtons'), on = document.getElementById('gpioToggle');
    if (!box || !on) return;
    let d = null, rows = [], timer = null, busy = false;
    const copy = (x) => JSON.parse(JSON.stringify(x));
    const same = () => d && JSON.stringify(rows) === JSON.stringify(d.buttons);
    const pinName = (p) => `Pin ${p.at} (GPIO ${p.pin})${p.used ? ', in use' : ''}`;

    function draw() {
        on.checked = d.enabled;
        on.disabled = !d.here;
        if (!d.here) { box.innerHTML = '<p class="hint">This computer has no Raspberry Pi pins, so there is nothing to wire a button to. Use a keyboard or a USB remote instead.</p>'; return; }
        const what = (v) => `<option value="">Choose…</option>` + d.catalogue.map(g => `<optgroup label="${esc(g.group)}">${g.actions.filter(a => !(a.auto_from || []).length || a.action === v).map(a => `<option value="${esc(a.action)}"${a.action === v ? ' selected' : ''}>${esc(a.label)}</option>`).join('')}</optgroup>`).join('');
        const where = (v) => `<option value="">Choose…</option>` + d.pins.map(p => `<option value="${p.pin}"${p.pin === v ? ' selected' : ''}${p.used && p.pin !== v ? ' disabled' : ''}>${pinName(p)}</option>`).join('');
        box.innerHTML = `<p class="hint">For a television you are building. Each button goes between its pin and a <strong>ground</strong>, and needs nothing else. Pins 29, 31, 33, 35 and 37 are side by side, with a ground at 39. <a href="/help/11-viewers-remotes#push-buttons-wired-to-the-pi" target="_blank">How to wire them</a></p>
            <p class="hint" id="gpioTrouble" role="status"></p>
            <div class="gpio-rows">${rows.map((b, i) => `<div class="gpio-row"><select data-what="${i}" aria-label="What button ${i + 1} does">${what(b.action)}</select><select data-where="${i}" aria-label="The pin button ${i + 1} is on">${where(b.pin)}</select><button type="button" class="btn btn-ghost btn-sm" data-find="${i}">Find it</button><button type="button" class="btn btn-ghost btn-sm" data-out="${i}" aria-label="Take out button ${i + 1}">✕</button></div>`).join('')}</div>
            <div class="gpio-foot"><button type="button" class="btn btn-ghost btn-sm" id="gpioAdd">+ Add a button</button><button type="button" class="btn btn-ghost btn-sm" id="gpioUsual">The usual five</button><button type="button" class="btn btn-primary btn-sm" id="gpioSave"${same() ? ' disabled' : ''}>Save</button></div>
            <p class="hint">Don’t know which pin one is on? Press <strong>Find it</strong>, then the button itself. Volume goes on changing while its button is held.</p>
            <p class="hint">Last pressed: <span id="gpioLast">none yet</span></p>`;
        said();
        box.querySelectorAll('[data-what]').forEach(s => s.addEventListener('change', () => { rows[+s.dataset.what].action = s.value; changed(); }));
        box.querySelectorAll('[data-where]').forEach(s => s.addEventListener('change', () => { rows[+s.dataset.where].pin = s.value === '' ? null : +s.value; changed(); }));
        box.querySelectorAll('[data-out]').forEach(b => b.addEventListener('click', () => { rows.splice(+b.dataset.out, 1); draw(); }));
        box.querySelectorAll('[data-find]').forEach(b => b.addEventListener('click', () => find(b)));
        document.getElementById('gpioAdd').addEventListener('click', () => { rows.push({ action: '', pin: null }); draw(); });
        document.getElementById('gpioUsual').addEventListener('click', () => { rows = copy(d.usual); draw(); });
        document.getElementById('gpioSave').addEventListener('click', () => save({ buttons: rows }, 'Buttons saved'));
    }
    const changed = () => { document.getElementById('gpioSave').disabled = same(); };
    function said() {
        const t = document.getElementById('gpioTrouble'), l = document.getElementById('gpioLast');
        if (t) { t.textContent = [d.trouble, ...d.problems.map(p => p.text)].filter(Boolean).join(' '); t.hidden = !t.textContent; }
        if (l && d.last) l.textContent = `${d.last.label}, on pin ${d.last.at}, ${d.last.ago < 3 ? 'just now' : d.last.ago < 90 ? `${Math.round(d.last.ago)} seconds ago` : `${Math.round(d.last.ago / 60)} minutes ago`}`;
    }
    async function find(b) {
        const i = +b.dataset.find;
        busy = true; box.querySelectorAll('button').forEach(x => { x.disabled = true; }); b.textContent = 'Press it now…';
        const r = await api('/api/buttons/find', 'POST', {});
        busy = false;
        if (r.error) toast(r.error, 'err');
        else if (rows.some((o, j) => j !== i && o.pin === r.pin)) toast(`That one is on pin ${r.at}, which another button here has already`, 'err');
        else { rows[i].pin = r.pin; toast(`It is on pin ${r.at}`, 'ok'); }
        draw();
    }
    async function save(what, done) {
        const r = await api('/api/buttons', 'POST', what);
        if (r.error) { toast(r.error, 'err'); on.checked = d.enabled; return; }
        d = r; if (what.buttons) rows = copy(d.buttons);
        draw(); toast(done, 'ok'); setTimeout(look, 700);       // it takes the pins a moment later: say so if it can't
    }
    async function look() {
        if (busy) return;
        const r = await api('/api/buttons');
        if (!r || r.error || busy) return;
        const first = !d, mine = d && !same();
        d = r; if (!mine) rows = copy(d.buttons);
        if (first) draw(); else said();
    }
    on.addEventListener('change', () => save({ enabled: on.checked }, on.checked ? 'The buttons are on' : 'The buttons are off'));
    look();
    // What was pressed last, while somebody is looking at it.
    timer = setInterval(() => { if (d && d.here && d.enabled && box.offsetParent && !document.hidden) look(); }, 1500);
});
