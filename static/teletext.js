/* Presentation › Teletext: a channel's text service, all in one place. What it
   is made of (teletext_sections.py), the design it wears (teletext_looks.py),
   pages written by hand, and the viewer. Needs script.js for api(), esc(),
   toast() and editingChannel, and teletext_viewer.js. */
window.TeletextPanel = (() => {
    'use strict';
    const BUTTONS = ['red', 'green', 'yellow', 'blue'];
    const INKS = { red: '#f44', green: '#4f4', yellow: '#ff4', blue: '#44f', magenta: '#f4f', cyan: '#4ff', white: '#fff' };
    const PANES = [['viewer', 'Read it'], ['service', 'What’s in it'], ['design', 'Design'], ['pages', 'Your pages'], ['templates', 'Headings'],
                   ['graphics', 'Pictures'], ['quiz', 'Quiz'], ['map', 'Weather map'], ['settings', 'Settings']];
    let root = null, pane = 'viewer', viewer = null, showing = false;
    let svc = null, draft = null;               // the service as saved, and as it is being changed
    const $ = (s) => root.querySelector(s);
    const all = (s) => [...root.querySelectorAll(s)];
    const copy = (x) => JSON.parse(JSON.stringify(x));
    // Once things have settled, and not if the screen it is for has been left.
    const later = (fn, ms, box = null) => { let t; return () => { clearTimeout(t); t = setTimeout(() => { if (!box || box.isConnected) fn(); }, ms); }; };
    const opt = (v, text, on) => `<option value="${esc(v)}"${on ? ' selected' : ''}>${esc(text)}</option>`;
    const own = (s) => esc(s).replace(/'/g, '&#39;');
    const field = (label, control, more = '') => `<div class="field ${more}"><label>${label}${control}</label></div>`;

    // --- pictures of pages that are not saved -------------------------------
    // One at a time to each picture, and only the last one asked for is shown.
    const asks = new WeakMap();
    async function picture(img, url, body) {
        if (!img) return;
        const mine = (asks.get(img) || 0) + 1;
        asks.set(img, mine);
        const headers = { 'Content-Type': 'application/json' };
        if (editingChannel !== null) headers['X-Channel'] = String(editingChannel);
        try {
            const r = await fetch(url, { method: 'POST', headers, body: JSON.stringify(body) });
            if (asks.get(img) !== mine) return;
            const note = img.nextElementSibling;
            if (!r.ok) { const j = await r.json().catch(() => ({})); if (note?.classList.contains('tt-wrong')) note.textContent = j.error || ''; return; }
            const blob = await r.blob();
            if (asks.get(img) !== mine) return;
            if (note?.classList.contains('tt-wrong')) note.textContent = '';
            if (img.dataset.blob) URL.revokeObjectURL(img.dataset.blob);
            img.src = img.dataset.blob = URL.createObjectURL(blob);
        } catch (e) { /* the next change asks again */ }
    }
    const screen = (id, alt) => `<div class="tt-shot"><img id="${id}" alt="${alt}"><p class="tt-wrong bad" role="status"></p></div>`;
    async function send(url, method, body, done) {
        const r = await api(url, method, body);
        toast(r.error || done, r.error ? 'err' : 'ok');
        return r.error ? null : r;
    }

    // --- the frame ----------------------------------------------------------
    function frame() {
        const panel = document.getElementById('ttPanel');
        root = document.createElement('div');
        root.id = 'ttRoot';
        root.innerHTML = `<div class="card" data-no-collapse>
            <div class="day-tabs" role="tablist" aria-label="Teletext">${PANES.map(([id, name]) => `<button type="button" class="day-tab" role="tab" data-tt="${id}">${name}</button>`).join('')}</div>
            <div class="tt-save" id="ttSaveBar" hidden><span>Not saved yet.</span>
              <button type="button" class="btn btn-ghost btn-sm" id="ttUndo">Put it back</button><button type="button" class="btn btn-primary btn-sm" id="ttSave">Save</button></div>
            <div id="ttBody"></div></div>`;
        panel.append(root);
        root.querySelector('.day-tabs').addEventListener('click', (e) => { if (e.target.dataset.tt) go(e.target.dataset.tt); });
        $('#ttUndo').addEventListener('click', () => { draft = start(); go(pane); });
        $('#ttSave').addEventListener('click', save);
    }

    async function go(to) {
        pane = to;
        if (viewer) { viewer.stop(); viewer = null; }
        all('.day-tab').forEach(t => { t.classList.toggle('active', t.dataset.tt === pane); t.setAttribute('aria-selected', t.dataset.tt === pane); });
        const box = document.createElement('div');       // a fresh one: whatever was still loading goes nowhere
        box.id = 'ttBody';
        $('#ttBody').replaceWith(box);
        box.innerHTML = '<p class="hint">Loading…</p>';
        if (!svc) { await load(); if (!box.isConnected) return; }
        if (svc.error) { box.innerHTML = `<p class="bad">${esc(svc.error)}</p>`; svc = null; return; }
        unsaved();
        await SHOW[pane](box);
    }

    // --- the service: loading, changing, saving -----------------------------
    const KEEP = ['enabled', 'header_text', 'strapline', 'look', 'sections', 'buttons', 'own_contents', 'weather_location'];
    const start = () => copy(Object.fromEntries(KEEP.map(k => [k, svc[k]])));
    async function load() {
        svc = await api('/api/teletext/service');
        if (!svc.error) draft = start();
    }
    function changes() {
        const out = {};
        KEEP.forEach(k => { if (JSON.stringify(draft[k]) !== JSON.stringify(svc[k])) out[k] = draft[k]; });
        if (draft.set && 'sections' in out) out.set = draft.set;
        return out;
    }
    const unsaved = () => { $('#ttSaveBar').hidden = !Object.keys(changes()).length; };
    async function save() {
        const b = $('#ttSave');
        b.disabled = true;
        const r = await send('/api/teletext/service', 'POST', changes(), 'Teletext saved');
        b.disabled = false;
        if (!r) return;
        svc = r; draft = start();
        go(pane);
    }
    const kindOf = (s) => svc.kinds.find(k => k.id === s.kind);
    const called = (s) => (s.title || kindOf(s).label);

    let shotPage = 100;
    const shot = later(() => picture($('#ttShot'), '/api/teletext/service/try', { ...changes(), page: shotPage }), 350);
    function changed() { unsaved(); shot(); }

    // --- what's in it -------------------------------------------------------
    let openId = null;
    function service(box) {
        box.innerHTML = `
        <label class="switch-row tt-switch"><span><strong>Teletext on this channel</strong><small>Off: the Text button says NO TEXT, and nothing overnight uses it.</small></span>
          <span class="switch"><input type="checkbox" id="ttOn"${draft.enabled ? ' checked' : ''}><span class="slider"></span></span></label>
        <div class="tt-two" id="ttService"${draft.enabled ? '' : ' hidden'}><div>
          <div class="gen-form">
            ${field('Name of the service', `<input id="ttName" maxlength="20" value="${own(draft.header_text)}" placeholder="${own(svc.name)}">`)}
            ${field('Line under it', `<input id="ttStrap" maxlength="70" value="${own(draft.strapline)}" placeholder="Optional">`)}
          </div>
          <h3>Sections</h3>
          <p class="hint">In the order they stand on the contents page. Take out whatever does not suit this channel.</p>
          <ul class="tt-sections" id="ttSections"></ul>
          <div class="path-row"><select id="ttAddKind" aria-label="Section to add">${svc.kinds.map(k => opt(k.id, k.label)).join('')}</select><button type="button" class="btn btn-ghost" id="ttAdd">Add it</button></div>
          <p class="hint" id="ttAddAbout"></p>
          <details class="tt-sets"><summary>Start again from a ready-made list</summary><div class="tt-set-list">${svc.sets.map(s => `<button type="button" class="btn btn-ghost" data-set="${s.id}"><strong>${esc(s.label)}</strong><small>${esc(s.about)}</small></button>`).join('')}</div></details>
          <h3>Coloured buttons</h3>
          <label class="check"><input type="checkbox" id="ttAuto"${(draft.buttons || []).some(Boolean) ? '' : ' checked'}> Contents, then the sections that follow the one being read</label>
          <div class="gen-form" id="ttFour"></div>
          ${svc.has_own_contents ? `<h3>Page 100</h3><label class="check"><input type="checkbox" id="ttOwn"${draft.own_contents ? ' checked' : ''}> Show the one written under Your pages, in place of the one made from this list</label>` : ''}
        </div><div class="tt-side">${screen('ttShot', 'The page as it would be')}<p class="hint" id="ttShotSay"></p></div></div>`;
        $('#ttOn').addEventListener('change', (e) => { draft.enabled = e.target.checked; $('#ttService').hidden = !draft.enabled; changed(); });
        $('#ttName').addEventListener('input', (e) => { draft.header_text = e.target.value.trim(); changed(); });
        $('#ttStrap').addEventListener('input', (e) => { draft.strapline = e.target.value.trim(); changed(); });
        $('#ttOwn')?.addEventListener('change', (e) => { draft.own_contents = e.target.checked; look(100); changed(); });
        const about = () => { $('#ttAddAbout').textContent = svc.kinds.find(k => k.id === $('#ttAddKind').value).about; };
        $('#ttAddKind').addEventListener('change', about); about();
        $('#ttAdd').addEventListener('click', add);
        all('[data-set]').forEach(b => b.addEventListener('click', () => {
            draft.sections = copy(svc.sets.find(s => s.id === b.dataset.set).sections); draft.set = b.dataset.set;
            openId = null; $('.tt-sets').open = false; sections(); four(); look(100); changed();
        }));
        $('#ttAuto').addEventListener('change', (e) => { draft.buttons = e.target.checked ? [] : [100, ...draft.sections.filter(s => s.on).map(s => s.page)].slice(0, 4); four(); changed(); });
        sections(); four(); look(shotPage); shot();
    }
    function look(page) { shotPage = page; const s = draft.sections.find(x => x.page === page); const to = $('#ttShotSay'); if (to) to.textContent = page === 100 ? 'Page 100, the contents' : `Page ${page}${s ? `, ${called(s)}` : ''}`; }

    function four() {
        const on = (draft.buttons || []).some(Boolean);
        $('#ttFour').hidden = !on;
        const pages = [[0, 'Nothing'], [100, '100 Contents'], ...draft.sections.filter(s => s.on).map(s => [s.page, `${s.page} ${called(s)}`])];
        $('#ttFour').innerHTML = BUTTONS.map((c, i) => { const v = (draft.buttons || [])[i] || 0;
            return field(c, `<select data-four="${i}">${(pages.some(p => p[0] === v) ? pages : [...pages, [v, String(v)]]).map(p => opt(p[0], p[1], p[0] === v)).join('')}</select>`); }).join('');
        all('[data-four]').forEach(x => x.addEventListener('change', () => { const b = [0, 1, 2, 3].map(i => (draft.buttons || [])[i] || 0); b[+x.dataset.four] = +x.value; draft.buttons = b; changed(); }));
    }

    function sections() {
        const list = draft.sections, box = $('#ttSections');
        box.innerHTML = list.map((s, i) => `<li class="${s.on ? '' : 'off'}" data-id="${esc(s.id)}">
            <div class="tt-line"><span class="tt-num" style="background:${INKS[s.colour]}">${s.page}</span>
              <button type="button" class="btn-link tt-open" data-do="open" aria-expanded="${s.id === openId}">${esc(called(s))}</button><small>${esc(kindOf(s).label)}</small>
              <span class="tt-acts"><button type="button" class="btn btn-ghost btn-sm" data-do="up" aria-label="Move ${own(called(s))} up"${i ? '' : ' disabled'}>↑</button>
                <button type="button" class="btn btn-ghost btn-sm" data-do="down" aria-label="Move ${own(called(s))} down"${i < list.length - 1 ? '' : ' disabled'}>↓</button>
                <button type="button" class="btn btn-ghost btn-sm" data-do="out" aria-label="Take out ${own(called(s))}">✕</button></span></div>
            ${s.id === openId ? `<div class="tt-edit">${edit(s)}</div>` : ''}</li>`).join('') || '<li class="hint">Nothing in it yet.</li>';
        box.onclick = (e) => {
            const b = e.target.closest('[data-do]'); if (!b) return;
            const id = b.closest('li').dataset.id, i = draft.sections.findIndex(s => s.id === id), s = draft.sections[i], act = b.dataset.do;
            if (act === 'open') { openId = openId === id ? null : id; if (openId) { look(s.page); shot(); } }
            else if (act === 'up' || act === 'down') { draft.sections.splice(i, 1); draft.sections.splice(i + (act === 'up' ? -1 : 1), 0, s); }
            else if (act === 'out') { draft.sections.splice(i, 1); if (shotPage === s.page) look(100); }
            else return;
            if (act !== 'open') { four(); changed(); }
            sections();
            box.querySelector(`[data-id="${CSS.escape(id)}"] [data-do="${act}"]:not(:disabled)`)?.focus();
        };
        if (openId && list.some(s => s.id === openId)) wire(list.find(s => s.id === openId), box.querySelector('.tt-edit'));
    }

    // The lowest page number of its usual hundred that has room, or any that has.
    function room(kind) {
        const k = svc.kinds.find(x => x.id === kind), used = draft.sections.map(s => [s.page, s.page + kindOf(s).span - 1]);
        const free = (p) => p >= 101 && p + k.span - 1 <= 899 && !used.some(([a, b]) => p <= b && a <= p + k.span - 1);
        const step = k.span >= 100 ? 100 : k.span > 1 ? 50 : 10;
        const tries = [k.page];
        for (let p = k.page + step; p <= 899; p += step) tries.push(p);
        for (let p = 200; p <= 899; p += step) tries.push(p);
        return tries.find(free);
    }
    function add() {
        const k = svc.kinds.find(x => x.id === $('#ttAddKind').value);
        if (!k.many && draft.sections.some(s => s.kind === k.id)) { toast(`There is one already: “${called(draft.sections.find(s => s.kind === k.id))}”`, 'err'); return; }
        const page = room(k.id);
        if (!page) { toast('There are no page numbers left for it. Move or take out another section first.', 'err'); return; }
        let id = `${k.id}-${Date.now().toString(36)}`;
        draft.sections.push({ id, kind: k.id, page, title: k.title, colour: k.colour, on: true, listed: true,
            ...(k.id === 'feed' ? { feeds: [], stories: 12, skip: [] } : k.id === 'highlights' ? { what: 'films', words: [] } : k.id === 'daily' ? { items: [] }
                : k.id === 'about' ? { text: [] } : k.id === 'weather' ? { map: true } : {}) });
        openId = id; sections(); four(); look(page); changed();
        $('.tt-edit').scrollIntoView({ block: 'nearest' }); $('.tt-edit input').focus();
    }

    const words = (w) => esc((w || []).join(', '));
    function edit(s) {
        const k = kindOf(s), span = k.span;
        let more = '';
        if (s.kind === 'feed') more = `
            <div class="field span2"><label>Where the headlines come from</label><div id="ttFeeds">${s.feeds.map((f, i) => `<div class="path-row"><input data-feed="${i}" data-f="name" maxlength="20" value="${own(f.name)}" aria-label="Name"><input class="tt-url" data-feed="${i}" data-f="url" value="${own(f.url)}" aria-label="Address"><button type="button" class="btn btn-ghost btn-sm" data-test="${i}">Test</button><button type="button" class="btn btn-ghost btn-sm" data-unfeed="${i}" aria-label="Take out ${own(f.name)}">✕</button></div>`).join('')}</div>
              <select id="ttAddFeed" aria-label="Add a feed"><option value="">Add a feed…</option>${svc.feeds.map((f, i) => opt(i, f.name)).join('')}${opt('own', 'Another address (RSS)…')}</select><p class="hint" id="ttFeedSay" role="status"></p></div>
            ${field('Stories, at most', `<input type="number" data-k="stories" min="1" max="49" value="${s.stories}">`)}
            ${field('Leave out stories that mention', `<input data-list="skip" value="${words(s.skip)}" placeholder="e.g. war, murder">`)}`;
        if (s.kind === 'highlights') more = `
            ${field('What to pick out', `<select data-k="what">${[['films', 'Every film'], ['evenings', 'Programmes from 6 in the evening'], ['words', 'Titles with these words']].map(([v, t]) => opt(v, t, v === s.what)).join('')}</select>`)}
            ${s.what === 'words' ? field('Words', `<input data-list="words" value="${words(s.words)}" placeholder="e.g. football, cup, match">`) : ''}`;
        if (s.kind === 'daily') more = field('One to a line. For a joke, put its answer after a |', `<textarea id="ttItems" rows="7" placeholder="Why was six afraid of seven? | Because seven, eight, nine.">${esc(s.items.map(([t, a]) => (a ? `${t} | ${a}` : t)).join('\n'))}</textarea>`, 'span2');
        if (s.kind === 'about') more = field('Anything else to say', `<textarea id="ttText" rows="4" maxlength="1000">${esc(s.text.join('\n'))}</textarea>`, 'span2');
        if (s.kind === 'weather') more = `<div class="field span2"><label>The place</label><p class="tt-place">${esc((draft.weather_location || {}).name || '')}</p>
              <div class="path-row"><input id="ttPlace" placeholder="Town or city, anywhere" aria-label="Look for a place"><button type="button" class="btn btn-ghost" id="ttFind">Find</button></div><div id="ttFound" role="status"></div>
              <p class="hint">The spoken forecast and the weather cards use this place too.</p></div>
            <label class="check span2"><input type="checkbox" data-k="map"${s.map ? ' checked' : ''}> A second part with the map (see Weather map)</label>`;
        if (s.kind === 'page') more = '<p class="hint span2">Write the page itself under Your pages, with the same number.</p>';
        if (s.kind === 'quiz') more = '<p class="hint span2">Its questions are under Quiz.</p>';
        return `<p class="hint">${esc(k.about)}</p><div class="gen-form">
            ${field('Title', `<input data-k="title" maxlength="30" value="${own(s.title)}">`)}
            ${field(span > 1 ? `Page <span class="hint-inline">(it uses ${span}, from this one)</span>` : 'Page', `<input type="number" data-k="page" min="101" max="899" step="${span >= 100 ? 100 : 1}" value="${s.page}">`)}
            <div class="field span2"><label>Colour</label><div class="tt-inks" role="group" aria-label="Colour">${svc.colours.map(c => `<button type="button" data-ink="${c}" title="${c}" aria-label="${c}" aria-pressed="${c === s.colour}" style="background:${INKS[c]}"></button>`).join('')}</div></div>
            ${more}
            <label class="check"><input type="checkbox" data-k="on"${s.on ? ' checked' : ''}> In use</label>
            <label class="check"><input type="checkbox" data-k="listed"${s.listed ? ' checked' : ''}> On the contents page</label></div>`;
    }
    function wire(s, box) {
        const again = () => { sections(); four(); changed(); };
        box.querySelectorAll('[data-k]').forEach(x => x.addEventListener(x.type === 'text' ? 'input' : 'change', () => {
            const k = x.dataset.k;
            if (x.type === 'number') { const n = parseInt(x.value, 10); if (!Number.isFinite(n)) return; s[k] = n; if (k === 'page') look(n); }
            else s[k] = x.type === 'checkbox' ? x.checked : x.value;
            if (k === 'title' || k === 'page' || k === 'on') { heading(s); four(); }
            if (k === 'what') { again(); return; }
            changed();
        }));
        box.querySelectorAll('[data-list]').forEach(x => x.addEventListener('input', () => { s[x.dataset.list] = x.value.split(',').map(w => w.trim()).filter(Boolean); changed(); }));
        box.querySelectorAll('[data-ink]').forEach(b => b.addEventListener('click', () => { s.colour = b.dataset.ink; again(); $(`[data-ink="${s.colour}"]`).focus(); }));
        box.querySelector('#ttItems')?.addEventListener('input', (e) => { s.items = e.target.value.split('\n').map(l => l.split('|').map(t => t.trim())).filter(l => l[0]).map(l => [l[0], l[1] || '']); changed(); });
        box.querySelector('#ttText')?.addEventListener('input', (e) => { s.text = e.target.value.split('\n'); changed(); });
        box.querySelectorAll('[data-feed]').forEach(x => x.addEventListener('input', () => { s.feeds[+x.dataset.feed][x.dataset.f] = x.value.trim(); changed(); }));
        box.querySelectorAll('[data-unfeed]').forEach(b => b.addEventListener('click', () => { s.feeds.splice(+b.dataset.unfeed, 1); again(); }));
        box.querySelectorAll('[data-test]').forEach(b => b.addEventListener('click', async () => {
            const say = $('#ttFeedSay'); say.textContent = 'Asking…';
            const r = await api('/api/teletext/feed-check', 'POST', { url: s.feeds[+b.dataset.test].url });
            say.textContent = r.error || `It works: ${r.count} stories. The first is “${r.titles[0]}”.`;
        }));
        box.querySelector('#ttAddFeed')?.addEventListener('change', (e) => {
            s.feeds.push(e.target.value === 'own' ? { name: '', url: '' } : { ...svc.feeds[+e.target.value] });
            again();
            const last = all('#ttFeeds .path-row').pop(); last?.querySelector('input').focus();
        });
        const find = box.querySelector('#ttFind');
        if (find) placeFinder(box.querySelector('#ttPlace'), find, box.querySelector('#ttFound'), (p) => { draft.weather_location = p; again(); });
    }
    function heading(s) {
        const li = $(`#ttSections [data-id="${CSS.escape(s.id)}"]`);
        li.classList.toggle('off', !s.on);
        li.querySelector('.tt-num').textContent = s.page;
        li.querySelector('.tt-open').textContent = called(s);
    }

    // A town looked up by name. `then` is given {name, lat, lon}.
    function placeFinder(input, button, out, then) {
        const look = async () => {
            out.textContent = 'Looking…';
            const r = await api(`/api/teletext/places?q=${encodeURIComponent(input.value)}`);
            if (r.error || !r.places.length) { out.textContent = r.error || 'No place of that name was found.'; return; }
            out.innerHTML = r.places.map((p, i) => `<button type="button" class="btn btn-ghost btn-sm" data-place="${i}">${esc(p.where)}</button>`).join(' ');
            out.querySelectorAll('[data-place]').forEach(b => b.addEventListener('click', () => { const p = r.places[+b.dataset.place]; out.textContent = ''; then({ name: p.name, lat: p.lat, lon: p.lon }); }));
        };
        button.addEventListener('click', look);
        input.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); look(); } });
    }

    // --- design --------------------------------------------------------------
    function design(box) {
        box.innerHTML = `<p class="hint">How every page looks. These are pictures of this channel’s own contents page.</p>
          <div class="pack-choice tt-looks" role="group" aria-label="Designs">${svc.looks.map(l => `<button type="button" class="pack-tile" data-look="${l.id}" aria-pressed="${l.id === draft.look}"><img alt=""><span><strong>${esc(l.label)}</strong><small>${esc(l.about)}</small></span></button>`).join('')}</div>
          <h3>Other pages in it</h3><div class="tt-more">${['a', 'b'].map(x => screen(`ttMore-${x}`, 'Another page in this design')).join('')}</div>`;
        const more = () => {
            const kinds = ['listings', 'highlights', 'daily', 'about'], on = draft.sections.filter(s => s.on && kinds.includes(s.kind)).slice(0, 2);
            ['a', 'b'].forEach((x, i) => { const img = $(`#ttMore-${x}`); img.parentElement.hidden = !on[i]; if (on[i]) picture(img, '/api/teletext/service/try', { ...changes(), look: draft.look, page: on[i].page }); });
        };
        all('[data-look]').forEach(b => b.addEventListener('click', () => {
            draft.look = b.dataset.look; draft.own_contents = false;
            all('[data-look]').forEach(o => o.setAttribute('aria-pressed', o === b));
            unsaved(); more();
        }));
        more();
        (async () => { for (const b of all('[data-look]')) { if (!b.isConnected) return; await picture(b.querySelector('img'), '/api/teletext/service/try', { ...changes(), look: b.dataset.look, own_contents: false }); } })();
    }

    // --- the coloured buttons of a page or a heading --------------------------
    const colourFields = (p) => `<div class="tt-buttons">${BUTTONS.map(c => `<div><span class="tt-dot" style="background:${INKS[c]}"></span><input type="number" min="100" max="899" data-${p}="${c}" aria-label="${c}: page" placeholder="Page"><input maxlength="19" data-${p}w="${c}" aria-label="${c}: words" placeholder="Words"></div>`).join('')}</div>`;
    const readColours = (p) => {
        const fastext = {}, fastext_labels = {};
        BUTTONS.forEach(c => { const n = parseInt($(`[data-${p}="${c}"]`).value, 10), w = $(`[data-${p}w="${c}"]`).value.trim(); if (n) fastext[c] = n; if (w) fastext_labels[c] = w; });
        return { fastext, fastext_labels };
    };
    const writeColours = (p, x) => BUTTONS.forEach(c => { $(`[data-${p}="${c}"]`).value = (x.fastext || {})[c] ?? ''; $(`[data-${p}w="${c}"]`).value = (x.fastext_labels || {})[c] || ''; });

    // --- marks in the text ----------------------------------------------------
    const MARKS = [...Object.keys(INKS).map(c => [c, c, INKS[c]]), ['ds', 'Big'], ['dh', 'Tall'], ['blink', 'Flash'], ['steady', 'Stop flashing'],
                   ['bg:blue', 'On blue', INKS.blue], ['bg:red', 'On red', INKS.red], ['bg:black', 'On black'], ['conceal', 'Hide'], ['reveal', 'Stop hiding']];
    const marks = () => `<div class="tt-marks" role="group" aria-label="Put in at the cursor">${MARKS.map(([m, t, c]) => `<button type="button" data-mark="${m}"${c ? ` style="background:${c};color:${m.endsWith('blue') ? '#fff' : '#000'}"` : ''}>${t}</button>`).join('')}</div>`;
    function putIn(ta, text) { ta.setRangeText(text, ta.selectionStart, ta.selectionEnd, 'end'); ta.focus(); ta.dispatchEvent(new Event('input')); }
    function asText(row) {
        if (typeof row === 'string') return row;
        if (row.graphic) return `{graphic:${row.graphic}${row.col ? `:${row.col}` : ''}}`;
        let out = row.double_width ? '{ds}' : row.double_height ? '{dh}' : '', ink = null, bg = null, flash = false;
        for (const s of row.spans || []) {
            const c = s.color || 'white', b = s.bg || null;
            if (c !== ink) { out += `{${c}}`; ink = c; }
            if (b !== bg) { out += `{bg:${b || 'black'}}`; bg = b; }
            if (!!s.blink !== flash) { flash = !!s.blink; out += flash ? '{blink}' : '{steady}'; }
            out += s.conceal ? `{conceal}${s.text || ''}{reveal}` : s.text || '';
        }
        return out;
    }
    const GRAPHIC = /^\{graphic:([a-z0-9_-]+)(?::(\d+))?\}$/i;
    const asRow = (line) => { const m = GRAPHIC.exec(line.trim()); return m ? { graphic: m[1], col: m[2] ? +m[2] : 0 } : line; };

    // --- your pages -----------------------------------------------------------
    async function pages(box) {
        const [list, tpl, gfx] = await Promise.all([api('/api/teletext/pages'), api('/api/teletext/templates'), api('/api/teletext/graphics')]);
        if (!box.isConnected) return;
        let parts = [''], part = 0, number = null;
        const mine = list.pages || [], pics = gfx.graphics || [];
        box.innerHTML = `<div class="tt-three"><div class="tt-list"><button type="button" class="btn btn-primary btn-sm" id="pgNew">New page</button>
            <ul>${mine.map(p => `<li><button type="button" class="btn-link" data-page="${p.page}"><b>${p.page}</b> ${esc(p.title || '')}</button></li>`).join('') || '<li class="hint">None written yet.</li>'}</ul>
            <details><summary>Numbers already in use</summary><p class="hint">${(list.reserved || []).map(r => `${r.from}${r.to !== r.from ? ` to ${r.to}` : ''}: ${esc(r.what)}`).join('<br>')}</p></details></div>
          <div><div class="gen-form">
              ${field('Page number', '<input type="number" id="pgNum" min="100" max="899">')}
              ${field('Title', '<input id="pgTitle" maxlength="38">')}
              ${field('Heading', `<select id="pgTpl">${opt('own-look', 'The service’s own design')}${opt('', 'None: the whole page is mine')}${(tpl.templates || []).map(t => opt(t.name, t.name)).join('')}</select>`)}
              ${field('Colour', `<select id="pgInk">${svc.colours.map(c => opt(c, c)).join('')}</select>`)}
            </div>
            <label class="check tt-gap"><input type="checkbox" id="pgListed"> On the contents page</label>
            <div class="tt-parts" id="pgParts"></div>
            ${marks()}
            <label class="tt-gap">The page <textarea class="tt-rows" id="pgRows" rows="18" spellcheck="false" wrap="off"></textarea></label>
            ${pics.length ? `<div class="path-row tt-gap"><select id="pgPic" aria-label="Picture">${pics.map(g => opt(g.name, g.name)).join('')}</select><button type="button" class="btn btn-ghost" id="pgPutPic">Put the picture in</button></div>` : ''}
            <p class="hint">Each line is a line of the page, 80 letters across. A colour lasts until the next one: <code>{yellow}Hello {white}there</code>. Leave the line under a Big or Tall one empty. {station} is the channel’s name.</p>
            <details><summary>Coloured buttons for this page</summary><p class="hint">Leave them empty for the same as the rest of the service.</p>${colourFields('pg')}</details>
            <div class="stack-row"><button type="button" class="btn btn-primary" id="pgSave">Save page</button><button type="button" class="btn btn-ghost" id="pgDelete">Delete it</button></div></div>
          <div class="tt-side">${screen('pgShot', 'This page')}<label class="check"><input type="checkbox" id="pgReveal" checked> Show what is hidden</label></div></div>`;
        const rows = $('#pgRows');
        const body = () => ({ title: $('#pgTitle').value, template: $('#pgTpl').value, colour: $('#pgInk').value, ...readColours('pg') });
        const drawNow = () => picture($('#pgShot'), '/api/teletext/preview', { ...body(), page: +$('#pgNum').value || 110, rows: rows.value.split('\n').map(asRow), subpage: part + 1, total_subpages: parts.length, reveal: $('#pgReveal').checked });
        const draw = later(drawNow, 300, box);
        const tabs = () => {
            $('#pgParts').innerHTML = `${parts.map((_, i) => `<button type="button" class="day-tab${i === part ? ' active' : ''}" data-part="${i}">Part ${i + 1}</button>`).join('')}<button type="button" class="day-tab" data-part="add">Add a part</button>${parts.length > 1 ? '<button type="button" class="day-tab" data-part="out">Take this one out</button>' : ''}`;
        };
        const at = (i) => { part = i; rows.value = parts[i]; tabs(); drawNow(); };
        $('#pgParts').addEventListener('click', (e) => {
            const p = e.target.dataset.part; if (p === undefined) return;
            if (p === 'add') { parts.push(''); at(parts.length - 1); }
            else if (p === 'out') { parts.splice(part, 1); at(Math.max(0, part - 1)); }
            else at(+p);
        });
        const listing = (n) => svc.sections.find(s => s.kind === 'page' && s.page === n);
        const fill = (n, p) => {
            number = n;
            $('#pgNum').value = n || svcRoom(mine); $('#pgTitle').value = p.title || ''; $('#pgInk').value = p.colour || listing(n)?.colour || 'blue';
            const t = $('#pgTpl'), name = p.template || '';
            if (![...t.options].some(o => o.value === name)) t.insertAdjacentHTML('beforeend', opt(name, `${name} (missing)`));
            t.value = name;
            writeColours('pg', p);
            $('#pgListed').checked = n ? !!listing(n) : true; $('#pgListed').closest('label').hidden = n === 100;
            $('#pgDelete').hidden = !n;
            parts = (p.subpages || []).map(s => (s.rows || []).map(asText).join('\n')); if (!parts.length) parts = [''];
            all('[data-page]').forEach(b => b.setAttribute('aria-current', +b.dataset.page === n));
            at(0);
        };
        const open = async (n) => { const p = await api(`/api/teletext/pages/${n}`); if (p.error) toast(p.error, 'err'); else if (box.isConnected) fill(n, p); };
        const fresh = () => fill(null, { template: 'own-look', title: 'NEW PAGE', subpages: [{ rows: ['{ds}{yellow} Hello', '', '', ' Write your page here.'] }] });
        rows.addEventListener('input', () => { parts[part] = rows.value; draw(); });
        ['pgNum', 'pgTitle', 'pgTpl', 'pgInk', 'pgReveal'].forEach(id => $(`#${id}`).addEventListener('input', draw));
        all('.tt-buttons input').forEach(x => x.addEventListener('input', draw));
        all('[data-mark]').forEach(b => b.addEventListener('click', () => putIn(rows, `{${b.dataset.mark}}`)));
        all('[data-page]').forEach(b => b.addEventListener('click', () => open(+b.dataset.page)));
        $('#pgNew').addEventListener('click', fresh);
        $('#pgPutPic')?.addEventListener('click', () => {      // on a line of its own, with as many empty ones under it as it is high
            const g = pics.find(x => x.name === $('#pgPic').value), lines = rows.value.split('\n'), row = rows.value.slice(0, rows.selectionStart).split('\n').length;
            lines.splice(row - (lines[row - 1] ? 0 : 1), 0, `{graphic:${g.name}}`, ...Array(Math.max(0, g.rows - 1)).fill(''));
            rows.value = lines.join('\n'); rows.dispatchEvent(new Event('input'));
        });
        $('#pgSave').addEventListener('click', async () => {
            const n = parseInt($('#pgNum').value, 10);
            if (!n) { toast('Give the page a number', 'err'); return; }
            if (n !== number && mine.some(p => p.page === n) && !confirm(`Page ${n} is written already. Write this over it?`)) return;
            if (!(await send(`/api/teletext/pages/${n}`, 'POST', { ...body(), subpages: parts.map(t => ({ rows: t.split('\n').map(asRow) })) }, `Page ${n} saved`))) return;
            await putOnContents(n, n !== 100 && $('#pgListed').checked);
            picked = n; svc.has_own_contents = svc.has_own_contents || n === 100;
            if (pane === 'pages') go('pages');
        });
        $('#pgDelete').addEventListener('click', async () => {
            if (!confirm(`Delete page ${number}? It cannot be brought back.`)) return;
            if (!(await send(`/api/teletext/pages/${number}`, 'DELETE', null, `Page ${number} deleted`))) return;
            await putOnContents(number, false);
            if (number === 100) { svc.has_own_contents = svc.own_contents = draft.own_contents = false; }
            picked = null;
            if (pane === 'pages') go('pages');
        });
        if (picked && mine.some(p => p.page === picked)) open(picked); else fresh();
    }
    let picked = null;
    const svcRoom = (mine) => { for (let n = 110; n < 900; n++) if (!mine.some(p => p.page === n) && !svc.sections.some(s => n >= s.page && n < s.page + kindOf(s).span)) return n; return ''; };
    // Lists a written page among the sections, or takes it off the list, in what is saved and in what is not.
    async function putOnContents(n, yes) {
        const has = (l) => l.some(s => s.kind === 'page' && s.page === n), to = (l) => (yes ? (has(l) ? l : [...l, { id: `page-${n}`, kind: 'page', page: n, title: '', colour: $('#pgInk').value, on: true, listed: true }]) : l.filter(s => !(s.kind === 'page' && s.page === n)));
        const title = $('#pgTitle').value.trim().slice(0, 30), ink = $('#pgInk').value;
        const name = (l) => to(copy(l)).map(s => (s.kind === 'page' && s.page === n ? { ...s, title, colour: ink } : s));
        const next = name(svc.sections);
        if (JSON.stringify(next) === JSON.stringify(svc.sections)) return;
        const r = await api('/api/teletext/service', 'POST', { sections: next });
        if (r.error) { toast(r.error, 'err'); return; }
        const kept = changes();
        svc = r;
        const old = draft;
        draft = start();
        Object.keys(kept).forEach(k => { draft[k] = k === 'sections' ? name(old.sections) : old[k]; });
    }

    // --- headings of your own ---------------------------------------------------
    let heading1 = null;
    async function templates(box) {
        const list = (await api('/api/teletext/templates')).templates || [];
        if (!box.isConnected) return;
        box.innerHTML = `<p class="hint">Pages you write can use the service’s own design. Or make a heading and a foot of your own here, and choose it on any page.</p>
          <div class="tt-three"><div class="tt-list"><button type="button" class="btn btn-primary btn-sm" id="tpNew">New heading</button><ul>${list.map(t => `<li><button type="button" class="btn-link" data-tpl="${esc(t.name)}">${esc(t.name)}</button></li>`).join('')}</ul></div>
          <div><div class="gen-form">${field('Name', '<input id="tpName" maxlength="32" placeholder="small letters, digits, - and _">')}${field('What it is for', '<input id="tpAbout">')}</div>
            <label class="tt-gap">Top of the page <textarea class="tt-rows" id="tpTop" rows="4" spellcheck="false" wrap="off"></textarea></label>
            <label class="tt-gap">Bottom of the page <textarea class="tt-rows" id="tpFoot" rows="3" spellcheck="false" wrap="off"></textarea></label>
            <p class="hint">{title}, {page}, {date} and {station} are filled in for each page. Colours are written as on a page.</p>
            <details><summary>Coloured buttons</summary>${colourFields('tp')}</details>
            <div class="stack-row"><button type="button" class="btn btn-primary" id="tpSave">Save heading</button><button type="button" class="btn btn-ghost" id="tpDelete">Delete it</button></div></div>
          <div class="tt-side">${screen('tpShot', 'The heading and foot on a page')}</div></div>`;
        const lines = (id) => ($(id).value ? $(id).value.split('\n') : []);
        const draw = later(() => {
            const fill = (l) => l.replaceAll('{title}', 'YOUR TITLE').replaceAll('{page}', '110').replaceAll('{date}', new Date().toDateString());
            const top = lines('#tpTop'), foot = lines('#tpFoot'), room = 22 - top.length - foot.length;
            const body = ['', ' The page you write goes here,', ' between the top and the bottom.'].slice(0, Math.max(0, room));
            picture($('#tpShot'), '/api/teletext/preview', { page: 110, title: 'YOUR TITLE', rows: [...top.map(fill), ...body, ...Array(Math.max(0, room - body.length)).fill(''), ...foot.map(fill)], ...readColours('tp') });
        }, 300, box);
        const fill = (t) => { heading1 = t.name || null; $('#tpName').value = t.name || ''; $('#tpAbout').value = t.description || ''; $('#tpTop').value = (t.header || []).join('\n'); $('#tpFoot').value = (t.footer || []).join('\n'); writeColours('tp', t); $('#tpDelete').hidden = !t.name; draw(); };
        const fresh = () => fill({ header: ['{ds}{yellow} {title}', '', ''], footer: ['{cyan} {station}'] });
        all('input, textarea', box).forEach(x => x.addEventListener('input', draw));
        all('[data-tpl]').forEach(b => b.addEventListener('click', () => fill(list.find(t => t.name === b.dataset.tpl))));
        $('#tpNew').addEventListener('click', fresh);
        $('#tpSave').addEventListener('click', async () => {
            const name = $('#tpName').value.trim();
            if (!name) { toast('Give it a name', 'err'); return; }
            if (await send(`/api/teletext/templates/${encodeURIComponent(name)}`, 'POST', { description: $('#tpAbout').value, header: lines('#tpTop'), footer: lines('#tpFoot'), ...readColours('tp') }, 'Heading saved')) { heading1 = name; if (pane === 'templates') go('templates'); }
        });
        $('#tpDelete').addEventListener('click', async () => {
            if (!confirm(`Delete the heading “${heading1}”? Pages that use it lose their heading.`)) return;
            if (await send(`/api/teletext/templates/${encodeURIComponent(heading1)}`, 'DELETE', null, 'Deleted')) { heading1 = null; if (pane === 'templates') go('templates'); }
        });
        const was = list.find(t => t.name === heading1) || list[0];
        if (was) fill(was); else fresh();
    }

    // --- the quiz ---------------------------------------------------------------
    async function quiz(box) {
        const z = await api('/api/teletext/quiz');
        if (!box.isConnected) return;
        const s = svc.sections.find(x => x.kind === 'quiz');
        z.questions = (z.questions || []).map(q => ({ question: q.question, answers: [0, 1, 2, 3].map(i => (q.answers || [])[i] || ''), correct: q.correct || 0 }));
        box.innerHTML = `<p class="hint">Each answer is on a coloured button. The right one goes on to the next question, and a wrong one to a page that says so.${s ? '' : ' <strong>This channel has no quiz in its service: add one under What’s in it.</strong>'}</p>
          <label>What the first page says <textarea class="tt-rows" id="qzIntro" rows="4">${esc((z.intro || []).join('\n'))}</textarea></label>
          <ol class="tt-questions" id="qzList"></ol>
          <div class="stack-row"><button type="button" class="btn btn-ghost" id="qzAdd">Add a question</button><button type="button" class="btn btn-primary" id="qzSave">Save quiz</button></div>`;
        const draw = () => {
            $('#qzList').innerHTML = z.questions.map((q, i) => `<li><div class="path-row"><input data-q="${i}" value="${own(q.question)}" aria-label="Question ${i + 1}" placeholder="The question"><button type="button" class="btn btn-ghost btn-sm" data-unq="${i}" aria-label="Take out question ${i + 1}">✕</button></div>
              <div class="tt-answers">${BUTTONS.map((c, a) => `<div><input type="radio" name="qz${i}" data-right="${i}" value="${a}" aria-label="${c} is the right answer"${q.correct === a ? ' checked' : ''}><span class="tt-dot" style="background:${INKS[c]}"></span><input data-a="${i}" data-at="${a}" value="${own(q.answers[a])}" aria-label="${c} answer"></div>`).join('')}</div></li>`).join('');
        };
        const list = $('#qzList');
        list.addEventListener('input', (e) => { const d = e.target.dataset;
            if (d.q) z.questions[+d.q].question = e.target.value; else if (d.a) z.questions[+d.a].answers[+d.at] = e.target.value; else if (d.right) z.questions[+d.right].correct = +e.target.value; });
        list.addEventListener('click', (e) => { if (e.target.dataset.unq) { z.questions.splice(+e.target.dataset.unq, 1); draw(); } });
        $('#qzAdd').addEventListener('click', () => { z.questions.push({ question: '', answers: ['', '', '', ''], correct: 0 }); draw(); list.lastElementChild.querySelector('input').focus(); });
        $('#qzSave').addEventListener('click', () => send('/api/teletext/quiz', 'POST', { title: z.title, intro: $('#qzIntro').value.split('\n'), questions: z.questions }, 'Quiz saved'));
        draw();
    }

    // --- a grid to paint on (pictures, and the map) -------------------------------
    // `paint(row, col, first)` is told of every square gone over with the mouse or a finger.
    function grid(node, rows, cols, ink, paint, done) {
        node.style.setProperty('--cols', cols);
        node.innerHTML = '<i></i>'.repeat(rows * cols);
        const cells = node.children;
        const redraw = (r, c) => { cells[r * cols + c].style.background = ink(r, c); };
        for (let r = 0; r < rows; r++) for (let c = 0; c < cols; c++) redraw(r, c);
        let on = false;
        const at = (e, first) => {
            const box = node.getBoundingClientRect(), c = Math.floor((e.clientX - box.left) / box.width * cols), r = Math.floor((e.clientY - box.top) / box.height * rows);
            if (r < 0 || c < 0 || r >= rows || c >= cols) return;
            paint(r, c, first); redraw(r, c);
        };
        node.onpointerdown = (e) => { e.preventDefault(); node.setPointerCapture(e.pointerId); on = true; at(e, true); };
        node.onpointermove = (e) => { if (on) at(e, false); };
        node.onpointerup = node.onpointercancel = () => { if (on) { on = false; done(); } };
    }

    // --- pictures -----------------------------------------------------------------
    let pic = null;
    async function graphics(box) {
        const list = (await api('/api/teletext/graphics')).graphics || [];
        if (!box.isConnected) return;
        let cols = 20, rows = 6, px = [], ink = 'yellow';
        const blank = (c, r, from = []) => Array.from({ length: r * 3 }, (_, y) => Array.from({ length: c * 2 }, (_, x) => (from[y] || [])[x] || null));
        box.innerHTML = `<div class="tt-three"><div class="tt-list"><button type="button" class="btn btn-primary btn-sm" id="gxNew">New picture</button><ul>${list.map(g => `<li><button type="button" class="btn-link" data-gfx="${esc(g.name)}">${esc(g.name)}</button></li>`).join('') || '<li class="hint">None yet.</li>'}</ul></div>
          <div><div class="gen-form">${field('Name', '<input id="gxName" maxlength="32" placeholder="small letters, digits, - and _">')}${field('What it is', '<input id="gxAbout">')}
              ${field('Letters across', '<input type="number" id="gxCols" min="1" max="80">')}${field('Lines high', '<input type="number" id="gxRows" min="1" max="20">')}</div>
            <div class="tt-inks tt-gap" role="group" aria-label="Colour">${[...svc.colours, ''].map(c => `<button type="button" data-paint="${c}" title="${c || 'rub out'}" aria-label="${c || 'rub out'}" style="background:${c ? INKS[c] : '#000'}">${c ? '' : '✕'}</button>`).join('')}</div>
            <div class="tt-grid tt-gap" id="gxGrid"></div>
            <details class="tt-gap"><summary>Make it from a photo</summary><div class="path-row tt-gap"><input type="file" id="gxFile" accept="image/*" aria-label="Photo"><button type="button" class="btn btn-ghost" id="gxPhoto">Turn it into blocks</button></div><label class="check"><input type="checkbox" id="gxDots" checked> Mix dots for more shades</label></details>
            <div class="stack-row"><button type="button" class="btn btn-primary" id="gxSave">Save picture</button><button type="button" class="btn btn-ghost" id="gxDelete">Delete it</button></div></div>
          <div class="tt-side">${screen('gxShot', 'The picture')}<p class="hint">Put it on a page under Your pages.</p></div></div>`;
        const draw = later(() => picture($('#gxShot'), '/api/teletext/graphics/preview', { cols, rows, pixels: px }), 250, box);
        const paintable = () => { grid($('#gxGrid'), rows * 3, cols * 2, (r, c) => (px[r][c] ? INKS[px[r][c]] : '#111'), (r, c) => { px[r][c] = ink || null; }, draw); draw(); };
        const fill = (name, g) => { pic = name; $('#gxName').value = name || ''; $('#gxAbout').value = g.description || ''; cols = g.cols; rows = g.rows; px = g.pixels || blank(cols, rows); $('#gxCols').value = cols; $('#gxRows').value = rows; $('#gxDelete').hidden = !name; paintable(); };
        const open = async (name) => { const g = await api(`/api/teletext/graphics/${encodeURIComponent(name)}`); if (g.error) toast(g.error, 'err'); else if (box.isConnected) fill(name, g); };
        const inks = () => all('[data-paint]').forEach(b => b.setAttribute('aria-pressed', b.dataset.paint === ink));
        all('[data-paint]').forEach(b => b.addEventListener('click', () => { ink = b.dataset.paint; inks(); })); inks();
        all('[data-gfx]').forEach(b => b.addEventListener('click', () => open(b.dataset.gfx)));
        $('#gxNew').addEventListener('click', () => fill(null, { cols: 20, rows: 6 }));
        ['gxCols', 'gxRows'].forEach(id => $(`#${id}`).addEventListener('change', () => { cols = Math.min(80, Math.max(1, +$('#gxCols').value || cols)); rows = Math.min(20, Math.max(1, +$('#gxRows').value || rows)); $('#gxCols').value = cols; $('#gxRows').value = rows; px = blank(cols, rows, px); paintable(); }));
        $('#gxPhoto').addEventListener('click', async () => {
            const f = $('#gxFile').files[0]; if (!f) { toast('Choose a photo first', 'err'); return; }
            const fd = new FormData(); fd.append('image', f); fd.append('cols', cols); fd.append('rows', rows); fd.append('dither', $('#gxDots').checked ? '1' : '0');
            const r = await fetch('/api/teletext/graphics/digitise', { method: 'POST', body: fd }).catch(() => null), j = r ? await r.json().catch(() => ({})) : {};
            if (!r || !r.ok) { toast(j.error || 'That photo could not be used', 'err'); return; }
            px = j.pixels; paintable();
        });
        $('#gxSave').addEventListener('click', async () => {
            const name = $('#gxName').value.trim(); if (!name) { toast('Give it a name', 'err'); return; }
            if (await send(`/api/teletext/graphics/${encodeURIComponent(name)}`, 'POST', { description: $('#gxAbout').value, cols, rows, pixels: px }, 'Picture saved')) { pic = name; if (pane === 'graphics') go('graphics'); }
        });
        $('#gxDelete').addEventListener('click', async () => {
            if (!confirm(`Delete the picture “${pic}”?`)) return;
            if (await send(`/api/teletext/graphics/${encodeURIComponent(pic)}`, 'DELETE', null, 'Deleted')) { pic = null; if (pane === 'graphics') go('graphics'); }
        });
        if (pic && list.some(g => g.name === pic)) open(pic); else fill(null, { cols: 20, rows: 6 });
    }

    // --- the weather map ------------------------------------------------------------
    async function map(box) {
        const ROWS = 17, COLS = 32, m = (await api('/api/teletext/config')).weather_map || {};
        if (!box.isConnected) return;
        let land, towns, placing = null, painting = true;
        box.innerHTML = `<div class="tt-two"><div><p class="hint">The second part of the weather page. Paint the land: it can be any part of the world.</p>
            <div class="tt-map tt-gap"><div class="tt-grid" id="mpGrid"></div><div id="mpPins"></div></div>
            <div class="gen-form tt-gap">${field('Title', `<input id="mpTitle" maxlength="24" value="${own(m.title || '')}" placeholder="UK TEMPERATURES">`)}${field('What the announcer calls it', `<input id="mpRegion" maxlength="40" value="${own(m.region || '')}" placeholder="the region">`)}</div>
            <h3>Towns</h3><ul class="tt-sections" id="mpTowns"></ul>
            <div class="path-row tt-gap"><input id="mpFind" placeholder="Town or city" aria-label="Look for a town"><button type="button" class="btn btn-ghost" id="mpLook">Find</button></div><div id="mpFound" role="status"></div>
            <div class="stack-row"><button type="button" class="btn btn-primary" id="mpSave">Save map</button><button type="button" class="btn btn-ghost" id="mpReset">The usual UK map</button></div></div>
          <div class="tt-side">${screen('mpShot', 'The weather map')}</div></div>`;
        const outline = () => land.map(r => r.map(v => (v ? 'X' : '.')).join(''));
        const draw = later(() => picture($('#mpShot'), '/api/teletext/weather-map/preview', { outline: outline(), cities: towns, title: $('#mpTitle').value.trim() }), 300, box);
        const pins = () => {
            $('#mpPins').innerHTML = towns.map((t, i) => `<b style="left:${(t.col + .5) / COLS * 100}%;top:${(t.row + .5) / ROWS * 100}%"${i === placing ? ' class="on"' : ''}>${esc(t.name[0])}</b>`).join('');
            $('#mpTowns').innerHTML = towns.map((t, i) => `<li><div class="tt-line"><span>${esc(t.name)}</span><span class="tt-acts"><button type="button" class="btn btn-ghost btn-sm" data-put="${i}">${i === placing ? 'Now press the map' : 'Move'}</button><button type="button" class="btn btn-ghost btn-sm" data-untown="${i}" aria-label="Take out ${own(t.name)}">✕</button></span></div></li>`).join('');
        };
        const fill = (d) => {
            land = Array.from({ length: ROWS }, (_, r) => Array.from({ length: COLS }, (_, c) => ((d.outline || [])[r] || '')[c] === 'X'));
            towns = copy(d.cities || []); placing = null;
            grid($('#mpGrid'), ROWS, COLS, (r, c) => (land[r][c] ? '#3a9a3a' : '#113'), (r, c, first) => {
                if (placing !== null) { if (first) { towns[placing].row = r; towns[placing].col = c; } return; }
                if (first) painting = !land[r][c];
                land[r][c] = painting;
            }, () => { if (placing !== null) { placing = null; pins(); } draw(); });
            pins(); draw();
        };
        $('#mpTowns').addEventListener('click', (e) => { const d = e.target.dataset;
            if (d.put) { placing = placing === +d.put ? null : +d.put; pins(); } else if (d.untown) { towns.splice(+d.untown, 1); placing = null; pins(); draw(); } });
        placeFinder($('#mpFind'), $('#mpLook'), $('#mpFound'), (p) => { towns.push({ ...p, row: 8, col: 16 }); placing = towns.length - 1; $('#mpFind').value = ''; pins(); draw(); });
        $('#mpTitle').addEventListener('input', draw);
        $('#mpReset').addEventListener('click', async () => { fill(await api('/api/teletext/weather-map/default')); $('#mpTitle').value = $('#mpRegion').value = ''; });
        $('#mpSave').addEventListener('click', () => send('/api/teletext/config', 'POST', { weather_map: { outline: outline(), cities: towns, title: $('#mpTitle').value.trim(), region: $('#mpRegion').value.trim() } }, 'Map saved'));
        fill(m);
    }

    // --- settings ---------------------------------------------------------------------
    async function settings(box) {
        const [c, night] = await Promise.all([api('/api/teletext/config'), api('/api/teletext/night-pages/candidates')]);
        if (!box.isConnected) return;
        const can = night.pages || [], label = (p, s) => (can.find(x => x.page === p)?.label || String(p)) + (s > 1 ? `, part ${s}` : '');
        let order = (c.night_pages || []).map(p => [p[0], p[1] || 1]);
        const tour = c.carousel_page === 'auto' ? 'auto' : c.carousel_page ? 'own' : 'off';
        box.innerHTML = `
          <h3>Reading</h3><div class="gen-form">${field('Seconds on each part of a page', `<input type="number" id="stHold" min="2" max="120" value="${+c.subpage_dwell_seconds || 10}">`)}
            <label class="check"><input type="checkbox" id="stScan"${c.page_scan !== false ? ' checked' : ''}> The page number goes round while a page is found</label></div>
          <h3>Overnight</h3><p class="hint">The pages that take turns after closedown. Headlines bring their stories with them. Whether teletext is shown then is under Programming › Format › Broadcast day.</p>
          <label class="check"><input type="checkbox" id="stAuto"${order.length ? '' : ' checked'}> Everything in the service but the quiz</label>
          <div id="stNight"><ul class="tt-sections" id="stList"></ul><div class="path-row"><select id="stAdd" aria-label="Page to add">${can.map(p => opt(p.page, p.label)).join('')}</select><button type="button" class="btn btn-ghost" id="stPut">Add it</button></div></div>
          <div class="gen-form tt-gap">${field('Music under it', `<select id="stMusic">${c.default_music ? opt('', 'The usual teletext music', !c.music_source) + opt('-', 'None', c.music_source === '-') : opt('', 'None')}${(c.music_sources || []).map(s => opt(s, s, s === c.music_source)).join('')}</select>`)}
            ${field('Its loudness, in dB', `<input type="number" id="stLoud" min="-40" max="6" value="${c.music_volume_db ?? -6}">`)}</div>
          <p class="hint" id="stMusicNote" role="status" hidden></p>
          <h3>Special page numbers</h3><div class="gen-form">
            ${field('Turns subtitles on and off <span class="hint-inline">(empty for none)</span>', `<input id="stSubs" inputmode="numeric" maxlength="3" value="${own(c.subtitles_page ?? '')}" placeholder="888 in Britain">`)}
            ${field('Goes round the headlines by itself', `<select id="stTour">${opt('auto', `Automatic${tour === 'auto' && c.carousel ? `: page ${c.carousel[0]}` : ''}`, tour === 'auto')}${opt('own', 'A page I choose', tour === 'own')}${opt('off', 'None', tour === 'off')}</select>`)}</div>
          <div class="tt-trio" id="stTourOwn">${field('Its page', `<input type="number" id="stTourPage" min="100" max="899" value="${tour === 'own' ? own(c.carousel_page) : 399}">`)}${field('First page it shows', `<input type="number" id="stTourA" min="100" max="899" value="${c.carousel_first_page ?? 301}">`)}${field('Last page it shows', `<input type="number" id="stTourB" min="100" max="899" value="${c.carousel_last_page ?? 349}">`)}</div>
          <div class="stack-row"><button type="button" class="btn btn-primary" id="stSave">Save settings</button></div>`;
        // A folder the channel takes no programmes from can still be used here. Said, so that it is no surprise.
        const only = () => ((c.music_not_ours || []).includes($('#stMusic').value) ? `“${$('#stMusic').value}” is not one of ${channelList.find(x => x.number === (editingChannel ?? currentChannel))?.name || 'this channel'}’s own folders. It will be used for this music and nothing else.` : '');
        const note = () => { $('#stMusicNote').textContent = only(); $('#stMusicNote').hidden = !only(); };
        $('#stMusic').addEventListener('change', note);
        note();
        const draw = () => { $('#stNight').hidden = $('#stAuto').checked; $('#stTourOwn').hidden = $('#stTour').value !== 'own';
            $('#stList').innerHTML = order.map(([p, s], i) => `<li><div class="tt-line"><span>${esc(label(p, s))}</span><span class="tt-acts"><button type="button" class="btn btn-ghost btn-sm" data-nup="${i}" aria-label="Move up"${i ? '' : ' disabled'}>↑</button><button type="button" class="btn btn-ghost btn-sm" data-nout="${i}" aria-label="Take out">✕</button></span></div></li>`).join(''); };
        $('#stAuto').addEventListener('change', () => { if (!$('#stAuto').checked && !order.length) order = (night.usual || []).map(p => [p, 1]); draw(); });
        $('#stTour').addEventListener('change', draw);
        $('#stPut').addEventListener('click', () => { order.push([+$('#stAdd').value, 1]); draw(); });
        $('#stList').addEventListener('click', (e) => { const d = e.target.dataset;
            if (d.nup) order.splice(+d.nup - 1, 0, order.splice(+d.nup, 1)[0]); else if (d.nout) order.splice(+d.nout, 1); else return; draw(); });
        $('#stSave').addEventListener('click', async () => {
            const kind = $('#stTour').value, subs = $('#stSubs').value.trim();
            if (subs && !/^[1-8]\d\d$/.test(subs)) { toast('The subtitles page is three digits, or empty', 'err'); return; }
            if (await send('/api/teletext/config', 'POST', { subpage_dwell_seconds: Math.min(120, Math.max(2, +$('#stHold').value || 10)), page_scan: $('#stScan').checked, night_pages: $('#stAuto').checked ? [] : order,
                music_source: $('#stMusic').value, music_volume_db: Number.isFinite(parseFloat($('#stLoud').value)) ? parseFloat($('#stLoud').value) : -6, subtitles_page: subs, carousel_page: kind === 'auto' ? 'auto' : kind === 'own' ? $('#stTourPage').value : '',
                ...(kind === 'own' ? { carousel_first_page: +$('#stTourA').value, carousel_last_page: +$('#stTourB').value } : {}) }, only() ? `Settings saved. ${only()}` : 'Settings saved') && pane === 'settings') go('settings');
        });
        draw();
    }

    function read(box) {
        box.innerHTML = '<div id="ttViewer"></div><p class="hint">This is not what is on the television: press Text on a remote for that. Keys: digits for a page, R G Y B for the buttons, arrows for its parts. <a href="/teletext" target="_blank" rel="noopener">Open in a window of its own</a></p>';
        viewer = TeletextViewer($('#ttViewer'), { channel: () => editingChannel });
        if (showing) viewer.start();
    }

    const SHOW = { viewer: read, service, design, pages, templates, graphics, quiz, map, settings };
    async function open() { showing = true; if (!root) frame(); await go(pane); }
    function close() { showing = false; if (viewer) { viewer.stop(); viewer = null; } }
    // Another channel was chosen to work on: nothing here is about it.
    window.loadTeletext = () => { svc = draft = null; openId = picked = pic = null; shotPage = 100; if (showing) go(pane); };
    window.addEventListener('beforeunload', (e) => { if (svc && draft && Object.keys(changes()).length) e.preventDefault(); });
    // A link here from elsewhere: /#teletext
    const linked = () => { if (location.hash === '#teletext') setTimeout(() => goToTab('teletext')); };
    document.addEventListener('DOMContentLoaded', linked);
    window.addEventListener('hashchange', linked);
    return { open, close, places: placeFinder };
})();
