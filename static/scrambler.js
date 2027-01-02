// Presentation > Branding > Scrambled channel: see scrambler.py. The preview is the player's own effect.
(function () {
    const el = id => document.getElementById(id), CHOICES = ['change', 'air', 'sound'], TICKS = ['card', 'everything', 'closedown'], LINES = ['line1', 'line2'];
    let shader = '', seen = null;
    const asked = () => Object.fromEntries([...CHOICES, ...LINES].map(k => [k, el('scr_' + k).value]).concat(TICKS.map(k => [k, el('scr_' + k).checked]), [['seconds', el('scr_seconds').value || null]]));
    function show() {
        const s = asked(), box = el('scrCard'), lines = [s.line1, s.line2].map(t => t.trim()).filter(Boolean);
        LINES.forEach(k => { el('scr_' + k).disabled = !s.card; });
        box.hidden = !s.card || !lines.length;
        box.replaceChildren(...lines.map(t => Object.assign(document.createElement('div'), { textContent: t.toUpperCase() })));
        el('scrSay').textContent = seen ? drawPictureLook(el('scrCanvas'), seen, shader, false) : '';
    }
    function fill(r) {
        CHOICES.forEach(k => {
            el('scr_' + k).replaceChildren(...r[k].map(c => new Option(c.name, c.id)));
            el('scr_' + k).value = r.settings[k];
        });
        TICKS.forEach(k => { el('scr_' + k).checked = r.settings[k]; });
        LINES.forEach(k => { el('scr_' + k).value = r.settings[k]; el('scr_' + k).maxLength = r.line; });
        el('scr_seconds').value = r.settings.seconds;
        [el('scr_seconds').min, el('scr_seconds').max] = r.seconds;
        shader = r.shader;
        show();
    }
    async function start() {
        if (!el('scramblerCard')) return;
        const r = await api('/api/scrambler');
        if (r.error) { el('scrSay').textContent = r.error; return; }
        seen = lookStill();
        fill(r);
        [...CHOICES, ...TICKS, ...LINES].forEach(k => { el('scr_' + k).oninput = show; });
        el('btnScrSave').onclick = async () => {
            const got = await api('/api/scrambler', 'POST', asked());
            if (got.error) { toast(got.error, 'err'); return; }
            fill(got);
            const s = got.settings;
            toast(s.change === 'never' && s.air === 'never' ? 'Saved. This channel is never scrambled unless you press the button' : 'Saved for this channel', 'ok');
        };
        el('btnScrNow').onclick = async () => {
            const got = await api('/api/control/scramble', 'POST', {});
            toast(got.error || got.say || (got.status === 'clear' ? 'Clear' : 'Scrambled, for a few seconds: whatever channel is on the TV, as it was last saved'), got.error ? 'err' : 'ok');
        };
    }
    document.addEventListener('DOMContentLoaded', start);
}());
