/* Animated trailers: this channel's own designs (trailer_looks.py), on the Producer page.
   Needs script.js for api(), esc(), toast() and openModal(). */
window.TrailerLooks = (() => {
    'use strict';
    const own = (s) => esc(s).replace(/"/g, '&quot;');
    const list = () => document.getElementById('tlList');
    const swatch = (c) => `<span class="tl-swatch" aria-hidden="true" style="background:linear-gradient(100deg, ${c.back} 0 52%, ${c.second} 52% 74%, ${c.words} 74% 80%, ${c.accent} 80%)"></span>`;
    let all = null;

    async function load() {
        if (!list()) return;
        const r = await api('/api/trailer-looks');
        if (r.error) { list().innerHTML = `<p class="hint">${esc(r.error)}</p>`; return; }
        for (const k of ['motions', 'grounds', 'arrivals', 'colours']) r[k] = Object.fromEntries(r[k]);
        all = r;
        list().innerHTML = r.looks.map(d => `<div class="tl-row" data-id="${own(d.id)}">${swatch(d.colours)}
            <strong>${esc(d.name)}<small>${esc(r.motions[d.motion])} · ${esc(r.grounds[d.ground])}${d.used ? ' · <b>in use</b>' : ''}</small></strong>
            ${d.used ? '' : '<button type="button" class="btn btn-primary btn-sm" data-do="use">Use it</button>'}
            <button type="button" class="btn btn-ghost btn-sm" data-do="edit">Edit</button>
            <button type="button" class="btn btn-ghost btn-sm" data-do="copy">Copy</button>
            <button type="button" class="btn btn-danger btn-sm" data-do="delete">Delete</button></div>`).join('')
            || '<p class="empty">None yet. Press <strong>+ New animated trailer</strong>: there are six to start from.</p>';
    }

    // `d`: the design to begin with; without an id it is saved as a new one.
    function edit(d) {
        const fresh = !d;
        d = JSON.parse(JSON.stringify(d || { ...all.starters[0], name: '' }));
        openModal('tpl-trailer-look', (node, close) => {
            const $ = (s) => node.querySelector(s), f = (k) => $(`[data-f="${k}"]`), role = (k) => $(`[data-role="${k}"]`);
            const options = (o, v) => Object.entries(o).map(([k, label]) => `<option value="${own(k)}"${k === v ? ' selected' : ''}>${esc(label)}</option>`).join('');
            const say = (text, bad) => { role('say').textContent = text; role('say').classList.toggle('bad', !!bad); };
            const pictures = (first) => Object.fromEntries([['', first], ...all.pictures.map(p => [p.path, p.name])]);
            if (d.id) role('title').textContent = 'Animated trailer';
            f('motion').innerHTML = options(all.motions);
            f('arrival').innerHTML = options(all.arrivals);
            f('ground').innerHTML = options(all.grounds);
            f('font').innerHTML = options(Object.fromEntries(all.fonts.map(x => [x.path, x.name.replace(/-/g, ' ')])));
            role('colours').innerHTML = Object.entries(all.colours).map(([k, label]) =>
                `<div class="field"><label for="tlC_${k}">${esc(label)}</label><input type="color" id="tlC_${k}" data-c="${k}"></div>`).join('');
            role('starters').innerHTML = fresh ? `<label>Start from</label><div class="tl-starters">${all.starters.map((s, i) =>
                `<button type="button" class="btn btn-ghost btn-sm" data-start="${i}">${swatch(s.colours)}${esc(s.name)}</button>`).join('')}</div>` : '';
            const fill = () => {
                f('picture').innerHTML = options(pictures('Choose…'));
                f('logo').innerHTML = options(pictures('This channel’s own'));
                for (const k of ['name', 'motion', 'arrival', 'ground', 'word', 'font', 'picture', 'logo']) f(k).value = d[k] || '';
                f('dim').value = d.dim ?? 45;
                node.querySelectorAll('[data-c]').forEach(i => { i.value = d.colours[i.dataset.c]; });
                show();
            };
            const show = () => {
                const pic = f('ground').value === 'picture';
                role('pictureField').hidden = role('dimField').hidden = !pic;
            };
            const read = () => ({
                ...(d.id ? { id: d.id } : {}), dim: +f('dim').value,
                ...Object.fromEntries(['name', 'motion', 'arrival', 'ground', 'word', 'font', 'picture', 'logo'].map(k => [k, f(k).value.trim()])),
                colours: Object.fromEntries([...node.querySelectorAll('[data-c]')].map(i => [i.dataset.c, i.value])),
            });
            // The four stills follow what is chosen, a moment after the last change.
            let wait = null, asked = 0, film = '';
            const draw = (soon = 500) => {
                clearTimeout(wait);
                const mine = ++asked;
                film = '';
                role('film').pause();
                role('film').hidden = true;
                role('stills').hidden = !role('stills').getAttribute('src');
                role('watch').disabled = false;
                wait = setTimeout(async () => {
                    $('.tl-screen').classList.add('busy');
                    const r = await api('/api/trailer-looks/stills', 'POST', read());
                    if (!node.isConnected || mine !== asked) return;
                    $('.tl-screen').classList.remove('busy');
                    say(r.error || r.warning || '', true);
                    if (r.picture) { role('stills').src = r.picture; role('stills').hidden = false; }
                }, soon);
            };
            role('watch').addEventListener('click', async () => {
                const mine = asked, b = role('watch');
                b.disabled = true;
                say('Making a short film of it…');
                let r = await api('/api/trailer-looks/film', 'POST', read());
                for (let n = 0; !r.error && r.state !== 'ready' && r.state !== 'failed'; n++) {
                    if (!node.isConnected || mine !== asked) return;
                    if (n === 20) say('Still making it. It waits while the television picture needs the machine.');
                    await new Promise(ok => setTimeout(ok, 1500));
                    r = r.state === 'busy' ? await api('/api/trailer-looks/film', 'POST', read()) : await api(`/api/trailer-looks/film/${r.name}`);
                }
                if (!node.isConnected || mine !== asked) return;
                b.disabled = false;
                if (r.error || r.state === 'failed') { say(r.error || 'The film could not be made. The station log says why.', true); return; }
                say('');
                film = r.name;
                role('film').src = `/api/trailer-looks/film/${film}?play=1`;
                role('film').hidden = false;
                role('stills').hidden = true;
                role('film').play().catch(() => {});
            });
            node.addEventListener('input', (e) => {
                if (e.target.dataset.f === 'name' || e.target.dataset.send) return;
                show();
                draw();
            });
            role('starters').addEventListener('click', (e) => {
                const b = e.target.closest('[data-start]');
                if (!b) return;
                const s = all.starters[+b.dataset.start], named = f('name').value.trim();
                d = { ...read(), ...JSON.parse(JSON.stringify(s)), name: !named || all.starters.some(x => x.name === named) ? s.name : named };
                fill();
                draw(0);
            });
            node.querySelectorAll('[data-send]').forEach(i => i.addEventListener('change', async () => {
                if (!i.files[0]) return;
                const body = new FormData();
                body.append('file', i.files[0]);
                say('Sending the picture…');
                let r;
                try { r = await (await fetch('/api/producer/images/upload', { method: 'POST', body })).json(); } catch (e) { r = { error: 'It could not be sent.' }; }
                i.value = '';
                if (r.error) { say(r.error, true); return; }
                all.pictures = r.images;
                d = read();
                d[i.dataset.send] = r.path || r.image_path;
                fill();
                draw(0);
            }));
            role('form').addEventListener('submit', async (e) => {
                e.preventDefault();
                const r = await api('/api/trailer-looks', 'POST', read());
                if (r.error) { say(r.error, true); toast(r.error, 'err'); return; }
                close('done');
                await load();
                refreshTrailers();
                toast(d.id ? `${r.look.name} saved` : `${r.look.name} saved. Press “Use it” to put it on this channel’s trailers`, 'ok');
            });
            fill();
            draw(0);
        });
    }

    // The Trailers page lists these too.
    const refreshTrailers = () => document.dispatchEvent(new CustomEvent('trailer-looks-changed'));

    async function open() {
        list().closest('.card').classList.remove('collapsed');      // brings its section up (guided.js)
        await load();
        if (all) edit();
    }

    document.addEventListener('DOMContentLoaded', () => {
        if (!list()) return;
        const tab = (name) => document.querySelector(`.tab[data-tab="${name}"]`).click();
        document.querySelector('[data-goto-trailers]').addEventListener('click', (e) => { e.preventDefault(); tab('trailers'); });
        document.getElementById('trDesign').addEventListener('click', (e) => { e.preventDefault(); tab('producer'); open(); });
        document.getElementById('btnTlNew').addEventListener('click', () => all && edit());
        list().addEventListener('click', async (e) => {
            const b = e.target.closest('[data-do]');
            if (!b) return;
            const d = all.looks.find(x => x.id === b.closest('[data-id]').dataset.id);
            if (b.dataset.do === 'edit') edit(d);
            if (b.dataset.do === 'copy') { const { id, ...rest } = d; edit({ ...rest, name: `${d.name} copy`.slice(0, 40) }); }
            if (b.dataset.do === 'delete') {
                if (!confirm(`Delete ${d.name}?`)) return;
                const r = await api(`/api/trailer-looks/${d.id}`, 'DELETE');
                toast(r.error || `${d.name} deleted`, r.error ? 'err' : 'ok');
                await load();
                refreshTrailers();
            }
            if (b.dataset.do === 'use') {
                b.disabled = true;
                const r = await api('/api/promo-reels', 'POST', { look: d.id });
                toast(r.error || (r.settings.enabled ? `This channel’s trailers will look like ${d.name}. Those already made keep their look until they are made again`
                    : `Chosen, but this channel’s trailers are switched off: see Presentation › Trailers`), r.error ? 'err' : 'ok');
                await load();
                refreshTrailers();
            }
        });
        load();
    });
    return { open, load };
})();
