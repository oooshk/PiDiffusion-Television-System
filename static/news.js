/* Programming › the tab with a news channel's name: a rolling news channel. Its stories, where they come from, who
   reads them, its weather, its special reports and stories of one's own (newsroom/web.py).
   Needs script.js for api(), esc(), toast() and editingChannel, and teletext.js's place finder. */
window.NewsPanel = (() => {
    'use strict';
    const PANES = [['stories', 'Today’s news'], ['sources', 'Sources'], ['readers', 'Newsreaders'], ['weather', 'Weather'], ['reports', 'Special reports'], ['own', 'Your stories'], ['settings', 'Settings']];
    const KEEP = ['enabled', 'refresh_minutes', 'headlines', 'breaks', 'break_seconds', 'voices', 'together', 'presenters', 'clips', 'rate', 'writer', 'writing', 'strip', 'clock', 'late', 'fresh', 'always', 'share', 'sections', 'skip', 'weather', 'reports'];
    const HOME = 'HOME NEWS';               // desk.sections(): what it says until a country is named
    let root = null, pane = 'stories', showing = false, timer = null, d = null, draft = null, openId = null;
    const $ = (s) => root.querySelector(s);
    const all = (s) => [...root.querySelectorAll(s)];
    const copy = (x) => JSON.parse(JSON.stringify(x));
    const own = (s) => esc(s).replace(/'/g, '&#39;');
    const field = (label, control, more = '') => `<div class="field ${more}"><label>${label}${control}</label></div>`;
    const opt = (v, text, on) => `<option value="${own(v)}"${on ? ' selected' : ''}>${esc(text)}</option>`;
    const tick = (id, text, on) => `<label class="check"><input type="checkbox" id="${id}"${on ? ' checked' : ''}> ${text}</label>`;
    const url = (u) => (editingChannel === null ? u : `${u}${u.includes('?') ? '&' : '?'}channel=${editingChannel}`);
    const ago = (at) => { const m = Math.round((Date.now() / 1000 - at) / 60); return !at ? 'not yet' : m < 1 ? 'just now' : m < 60 ? `${m} minute${m === 1 ? '' : 's'} ago` : m < 2880 ? `${Math.round(m / 60)} hour${Math.round(m / 60) === 1 ? '' : 's'} ago` : `${Math.round(m / 1440)} days ago`; };
    const lines = (s) => s.split('\n').map(x => x.trim()).filter(Boolean);

    function frame() {
        const panel = document.getElementById('newsPanel');
        root = document.createElement('div');
        root.id = 'newsRoot';
        root.innerHTML = `<div class="card" data-no-collapse>
            <div class="day-tabs" role="tablist" aria-label="News">${PANES.map(([id, name]) => `<button type="button" class="day-tab" role="tab" data-nw="${id}">${name}</button>`).join('')}</div>
            <div class="tt-save" id="nwSaveBar" hidden><span>Not saved yet.</span>
              <button type="button" class="btn btn-ghost btn-sm" id="nwUndo">Put it back</button><button type="button" class="btn btn-primary btn-sm" id="nwSave">Save</button></div>
            <div id="nwBody"></div></div>`;
        panel.append(root);
        root.querySelector('.day-tabs').addEventListener('click', (e) => { if (e.target.dataset.nw) go(e.target.dataset.nw); });
        $('#nwUndo').addEventListener('click', () => { begin(); go(pane); });
        $('#nwSave').addEventListener('click', save);
    }
    const begin = () => { draft = copy(Object.fromEntries(KEEP.map(k => [k, d.settings[k]]))); };
    const changes = () => Object.fromEntries(KEEP.filter(k => JSON.stringify(draft[k]) !== JSON.stringify(d.settings[k])).map(k => [k, draft[k]]));
    const changed = () => { $('#nwSaveBar').hidden = !Object.keys(changes()).length; };
    async function save() {
        const b = $('#nwSave'), was = d.settings.enabled;
        b.disabled = true;
        const r = await api('/api/news', 'POST', changes());
        b.disabled = false;
        if (r.error) { toast(r.error, 'err'); return; }
        d = r; begin(); go(pane);
        if (d.settings.enabled !== was) loadChannels();         // its tab comes or goes
        toast(d.settings.enabled !== was ? `Saved. Press Build the week (Programming › Build) to ${was ? 'bring back ordinary programmes' : 'put the news on'}` : 'Saved', 'ok');
    }

    async function go(to) {
        pane = to;
        all('.day-tab').forEach(t => { t.classList.toggle('active', t.dataset.nw === pane); t.setAttribute('aria-selected', t.dataset.nw === pane); });
        const box = document.createElement('div');
        box.id = 'nwBody';
        $('#nwBody').replaceWith(box);
        if (!d) { box.innerHTML = '<p class="hint">Loading…</p>'; const r = await api('/api/news'); if (!box.isConnected) return; if (r.error) { box.innerHTML = `<p class="bad">${esc(r.error)}</p>`; return; } d = r; begin(); }
        changed();
        SHOW[pane](box);
    }
    // While it is being looked at, the list of stories follows the newsroom.
    async function follow() {
        if (!showing || pane !== 'stories' || document.hidden || !d) return;
        const r = await api('/api/news');
        if (r.error || !showing || pane !== 'stories') return;
        const mine = copy(draft), before = JSON.stringify([d.stories, d.work, d.slots]);
        const dirty = Object.keys(changes()).length;
        d = r; if (!dirty) begin(); else draft = mine;
        if (JSON.stringify([d.stories, d.work, d.slots]) !== before) list();
    }

    // --- today's news -------------------------------------------------------
    function stories(box) {
        box.innerHTML = '<div id="nwNow"></div><div id="nwList"></div>';
        list();
    }
    const KINDS = { titles: 'Titles', heads: 'Headlines', hit: '', card: '', brief: 'News in brief', weather: 'Weather', count: 'Countdown', story: '' };
    function list() {
        const at = $('#nwNow'), out = $('#nwList');
        if (!at) return;
        if (!d.settings.enabled) {
            at.innerHTML = `<p>A news channel gathers the news from the feeds you choose, reads it out over pictures, and puts on a fresh half hour every half hour, day and night.</p>
              <p class="hint">This channel is not one yet. Turning it on makes news its whole day: its other programmes are left out the next time its week is built.</p>
              <button type="button" class="btn btn-primary" id="nwTurnOn">Make this a news channel</button>`;
            $('#nwTurnOn').addEventListener('click', () => { draft.enabled = true; save(); });
            out.innerHTML = '';
            return;
        }
        const run = d.stories.filter(s => s.running), done = run.filter(s => s.filmed).length;
        at.innerHTML = `<div class="nw-state"><p><strong>${run.length} stories, ${done} with a newsreader.</strong> Gathered ${ago(d.gathered)}.${d.work.asking ? ' <span class="hint-inline">Asking the feeds…</span>' : d.work.doing ? ` <span class="hint-inline">${esc(d.work.doing)}…</span>` : ''}</p>
            <button type="button" class="btn btn-ghost btn-sm" id="nwAsk">Ask the feeds now</button></div>
            ${d.work.error ? `<p class="bad">${esc(d.work.error)}</p>` : ''}
            ${d.week ? '' : '<p class="bad">The news is not in this channel’s week yet. Press Build the week under Programming › Build.</p>'}
            ${d.slots.length ? `<div class="nw-slots">${d.slots.map(s => `<details><summary><strong>${esc(s.at)}</strong> ${s.ready ? 'ready' : d.on_air || d.settings.always ? 'made shortly before it starts' : 'the latest there is'}</summary>${s.ready ? `<ol>${s.rows.filter(r => r.kind !== 'hit').map(r => `<li><span>${Math.floor(r.at / 60)}:${String(Math.floor(r.at % 60)).padStart(2, '0')}</span> ${esc(KINDS[r.kind] || r.title)}</li>`).join('')}</ol>` : ''}</details>`).join('')}</div>` : ''}
            ${d.carried.length ? `<p class="hint">Also on ${d.carried.map(c => `${esc(c.channel)} at ${esc(c.at)} (${esc(c.title)}, ${c.minutes} minutes)`).join('; ')}.</p>` : ''}
            <p class="hint">A story with no newsreader yet is shown as a page with music. Put one at the top to lead with it, or leave it out.${d.on_air || d.settings.always ? '' : ' While another channel is being watched, a new half hour is made every three hours.'}</p>`;
        $('#nwAsk').addEventListener('click', async (e) => { e.target.disabled = true; const r = await api('/api/news/refresh', 'POST', {}); toast(r.error || 'Asking them now. New stories appear here in a few seconds', r.error ? 'err' : 'ok'); });
        const groups = [];
        d.stories.forEach(s => { let g = groups.find(x => x.id === s.section); if (!g) groups.push(g = { id: s.section, title: s.section_title, on: [], off: [] }); (s.running ? g.on : g.off).push(s); });
        out.innerHTML = groups.map(g => `<h3>${esc(g.title)}</h3><ul class="tt-sections">${g.on.map(row).join('')}</ul>${g.off.length ? `<details class="tt-sets"><summary>${g.off.length} not running</summary><ul class="tt-sections">${g.off.map(row).join('')}</ul></details>` : ''}`).join('') || '<p class="hint">No stories yet. They are gathered within a few minutes of turning the news on.</p>';
        out.querySelectorAll('[data-open]').forEach(b => b.addEventListener('click', () => { openId = openId === b.dataset.open ? null : b.dataset.open; list(); }));
        out.querySelectorAll('[data-do]').forEach(b => b.addEventListener('click', async () => {
            const s = d.stories.find(x => x.id === b.dataset.id), what = b.dataset.do;
            const r = await api(`/api/news/story/${s.id}`, 'POST', { [what]: !s[what] });
            if (r.error) { toast(r.error, 'err'); return; }
            const mine = Object.keys(changes()).length ? copy(draft) : null;
            d = r; if (mine) draft = mine; else begin(); list();
        }));
    }
    function row(s) {
        const open = openId === s.id, say = s.script;
        return `<li class="${s.hidden ? 'off' : ''}"><div class="tt-line"><span>${s.top ? '<strong>Top</strong> · ' : ''}<button type="button" class="btn-link nw-name" data-open="${s.id}" aria-expanded="${open}">${esc(say ? say.head : s.title)}</button> <small>${esc(s.source || (s.own ? 'Yours' : ''))}${s.filmed ? '' : s.running ? ' · no newsreader yet' : ''}</small></span>
            <span class="tt-acts"><button type="button" class="btn btn-ghost btn-sm" data-do="top" data-id="${s.id}" aria-pressed="${s.top}">${s.top ? 'Not at the top' : 'To the top'}</button>${s.own ? '' : `<button type="button" class="btn btn-ghost btn-sm" data-do="hidden" data-id="${s.id}">${s.hidden ? 'Put back' : 'Leave out'}</button>`}</span></div>
            ${open ? `<div class="tt-edit nw-open"><img src="${url(`/api/news/story/${s.id}/still.jpg`)}" alt="The story as it looks"><div>${say ? `<p>${esc(say.read)}</p><p class="hint">${say.by === 'writer' ? 'Written by the station’s writer and checked against the source.' : say.by === 'you' ? 'Your own words.' : 'The source’s own summary.'}</p>` : `<p>${esc(s.text)}</p>`}${s.link ? `<a href="${own(s.link)}" target="_blank" rel="noopener noreferrer">Read it at ${esc(s.source || 'its source')}</a>` : ''}</div></div>` : ''}</li>`;
    }

    // --- sources ------------------------------------------------------------
    function sources(box) {
        box.innerHTML = `<p class="hint">The news runs through these in order, and the first is where most of the headlines come from. A feed is the address of a site’s RSS headlines.</p>
            <h3>How much of each</h3><div class="nw-much" id="nwMuch"></div>
            <h3>Where it comes from</h3><ul class="tt-sections" id="nwSecs"></ul>
            <div class="path-row"><input id="nwNew" maxlength="20" placeholder="A new section, such as LOCAL NEWS" aria-label="Name of a new section"><button type="button" class="btn btn-ghost" id="nwAdd">Add it</button></div>
            <h3>Words to leave out</h3>${field('A story with any of these in it is not used. One to a line.', `<textarea id="nwSkip" rows="5">${esc(draft.skip.join('\n'))}</textarea>`)}`;
        $('#nwSkip').addEventListener('input', (e) => { draft.skip = lines(e.target.value); changed(); });
        $('#nwAdd').addEventListener('click', () => {
            const t = $('#nwNew').value.trim().toUpperCase(); if (!t) return;
            const id = t.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') || 'section';
            if (draft.sections.some(s => s.id === id)) { toast('There is a section of that name', 'err'); return; }
            draft.sections.push({ id, title: t, feeds: [], stories: 4, amount: 3, skip: [], on: true }); openId = id; $('#nwNew').value = ''; secs(); changed();
        });
        secs();
    }
    const MUCH = ['None', 'A little: one report each half hour', 'Less than the rest', 'Its fair share', 'More than the rest'];
    function much() {
        const box = $('#nwMuch');
        box.innerHTML = draft.sections.map((s, i) => { const v = s.on ? s.amount || 3 : 0; return `<label><span>${esc(s.title)}</span><input type="range" min="0" max="4" step="1" value="${v}" data-much="${i}" aria-valuetext="${MUCH[v]}"><small>${MUCH[v]}</small></label>`; }).join('');
        box.querySelectorAll('[data-much]').forEach(r => {
            r.addEventListener('input', () => { r.nextElementSibling.textContent = MUCH[+r.value]; r.setAttribute('aria-valuetext', MUCH[+r.value]); });
            r.addEventListener('change', () => { const s = draft.sections[+r.dataset.much], v = +r.value; s.on = v > 0; if (v) s.amount = v; secs(false); changed(); });
        });
    }
    function secs(sliders = true) {
        if (sliders) much();
        const list = draft.sections, out = $('#nwSecs');
        out.innerHTML = list.map((s, i) => `<li class="${s.on ? '' : 'off'}"><div class="tt-line"><input type="checkbox" data-son="${i}" aria-label="Use ${own(s.title)}"${s.on ? ' checked' : ''}><span><strong>${esc(s.title)}</strong> <small>${s.stories} stor${s.stories === 1 ? 'y' : 'ies'} · ${s.feeds.map(f => esc(f.name)).join(', ') || 'no feeds yet'}</small></span>
            <span class="tt-acts"><button type="button" class="btn btn-ghost btn-sm" data-sup="${i}" aria-label="Move up"${i ? '' : ' disabled'}>↑</button><button type="button" class="btn btn-ghost btn-sm" data-sop="${i}" aria-expanded="${openId === s.id}">${openId === s.id ? 'Close' : 'Change'}</button><button type="button" class="btn btn-ghost btn-sm" data-sout="${i}" aria-label="Take out">✕</button></span></div>
            ${openId === s.id ? `<div class="tt-edit"><div class="gen-form">${field('Name', `<input data-k="title" maxlength="20" value="${own(s.title)}">`)}${field('Stories at a time', `<input data-k="stories" type="number" min="1" max="12" value="${s.stories}">`)}</div>
              ${s.feeds.map((f, j) => `<div class="path-row"><input data-fn="${j}" value="${own(f.name)}" aria-label="Name of the feed" maxlength="40"><input class="tt-url" data-fu="${j}" value="${own(f.url)}" aria-label="Its address"><button type="button" class="btn btn-ghost btn-sm" data-ftry="${j}">Try it</button><button type="button" class="btn btn-ghost btn-sm" data-fout="${j}" aria-label="Take out">✕</button></div>`).join('')}
              <p class="hint" id="nwTried" role="status"></p>
              <div class="path-row"><select id="nwSug" aria-label="A feed to add">${opt('', 'An address of my own')}${d.suggest.map((f, j) => opt(j, f.name)).join('')}</select><button type="button" class="btn btn-ghost" id="nwFeed">Add a feed</button></div></div>` : ''}</li>`).join('');
        const on = (sel, fn, ev = 'click') => out.querySelectorAll(sel).forEach(b => b.addEventListener(ev, fn));
        on('[data-son]', (e) => { list[+e.target.dataset.son].on = e.target.checked; secs(); changed(); }, 'change');
        on('[data-sup]', (e) => { const i = +e.target.dataset.sup; list.splice(i - 1, 0, list.splice(i, 1)[0]); secs(); changed(); });
        on('[data-sop]', (e) => { const s = list[+e.target.dataset.sop]; openId = openId === s.id ? null : s.id; secs(); });
        on('[data-sout]', (e) => { list.splice(+e.target.dataset.sout, 1); secs(); changed(); });
        const s = list.find(x => x.id === openId);
        if (!s) return;
        on('[data-k]', (e) => { const k = e.target.dataset.k; s[k] = k === 'stories' ? Math.min(12, Math.max(1, +e.target.value || 1)) : e.target.value.toUpperCase(); changed(); }, 'input');
        on('[data-fn]', (e) => { s.feeds[+e.target.dataset.fn].name = e.target.value; changed(); }, 'input');
        on('[data-fu]', (e) => { s.feeds[+e.target.dataset.fu].url = e.target.value.trim(); changed(); }, 'input');
        on('[data-fout]', (e) => { s.feeds.splice(+e.target.dataset.fout, 1); secs(); changed(); });
        on('[data-ftry]', async (e) => { const f = s.feeds[+e.target.dataset.ftry], to = $('#nwTried'); to.textContent = 'Asking…'; const r = await api('/api/teletext/feed-check', 'POST', { url: f.url }); to.textContent = r.error || `${r.count} headlines. The first: ${r.titles[0]}`; });
        $('#nwFeed').addEventListener('click', () => { const v = $('#nwSug').value; s.feeds.push(v === '' ? { name: '', url: 'https://' } : { name: d.suggest[+v].name, url: d.suggest[+v].url }); secs(); changed(); });
    }

    // --- newsreaders --------------------------------------------------------
    function readers(box) {
        const name = (id) => (d.voices.find(v => v.id === id) || { label: id || 'The announcer' }).label;
        const pick = (i) => `<select data-voice="${i}">${opt('', i ? 'Nobody' : 'Automatic')}${d.voices.map(v => opt(v.id, `${v.label}${v.quick ? ' (quick)' : ''}`, draft.voices[i] === v.id)).join('')}</select>`;
        box.innerHTML = `<p class="hint">Reading now: ${d.reading.map(r => esc(name(r))).join(' and ')}.</p>
            <div role="radiogroup" aria-label="How they present">
            <label class="check"><input type="radio" name="nwHow" value="1"${draft.together ? ' checked' : ''}> <span>Co-presenters <span class="hint-inline">They swap with every headline and every story, and the second does the weather</span></span></label>
            <label class="check"><input type="radio" name="nwHow" value=""${draft.together ? '' : ' checked'}> <span>A section each <span class="hint-inline">The first also reads the headlines and the weather</span></span></label></div>
            <p class="hint">Whether they are seen, at a news desk, or only heard is under <strong>Settings</strong>.</p>
            ${tick('nwClips', 'Library pictures under the headlines', draft.clips)}
            <p class="hint">Short films of a subject, such as Parliament or a stormy sea, when a headline is about it. They are labelled, because they are not of the story itself. They come from the folders in <code>media/news-library</code>.</p>
            <div class="gen-form">${field('First newsreader', pick(0))}${field('Second', pick(1))}${field('Third', pick(2))}
            ${field('Speed', `<input type="range" id="nwRate" min="0.8" max="1.4" step="0.05" value="${draft.rate}"><small id="nwRateSay"></small>`)}</div>
            <p class="hint">A voice marked quick records faster than it speaks, so a story is on the air sooner. The others sound better but take the Pi several times as long as they speak.</p>
            <h3>The words</h3>${tick('nwWriter', 'Have the station’s writer put each story into its own words', draft.writer)}
            <p class="hint">${d.writer ? 'What it writes is checked: if there is a name or a figure in it that is not in the source, the source’s own summary is read instead.' : 'This channel has no script writer set up, so the source’s own summary is read.'}
                <a href="#" data-goto-ai>AI settings and models</a></p>
            ${field('Your instructions for the writer', `<textarea id="nwWriting" rows="4" maxlength="1000" placeholder="For example: explain the background in every story. Keep sport light-hearted.">${esc(draft.writing || '')}</textarea>`)}
            <p class="hint">Added to what it is always told: to tell the full story, to add nothing that is not in the source, and to leave out the colons, dashes and brackets the voices trip over. Change this and the stories are written and read again.</p>`;
        const say = () => { $('#nwRateSay').textContent = `${Math.round(draft.rate * 100)}%`; };
        all('[data-voice]').forEach(s => s.addEventListener('change', () => { draft.voices = all('[data-voice]').map(x => x.value).filter(Boolean); changed(); }));
        all('[name="nwHow"]').forEach(x => x.addEventListener('change', () => { draft.together = !!x.value; changed(); }));
        $('#nwClips').addEventListener('change', (e) => { draft.clips = e.target.checked; changed(); });
        $('#nwRate').addEventListener('input', (e) => { draft.rate = +e.target.value; say(); changed(); });
        $('#nwWriting').addEventListener('input', (e) => { draft.writing = e.target.value; changed(); });
        $('#nwWriter').addEventListener('change', (e) => { draft.writer = e.target.checked; changed(); });
        say();
    }

    // --- weather ------------------------------------------------------------
    function weather(box) {
        const w = draft.weather;
        box.innerHTML = `${tick('nwWx', 'A weather forecast in every half hour', w.on)}
            <div id="nwWxOn"><h3>Towns</h3><p class="hint">Up to twelve. Towns spread over Britain and Northern Ireland are shown on a map; any others in a table. The forecast is from Open-Meteo.</p>
            <ul class="tt-sections" id="nwTowns"></ul>
            <div class="path-row"><input id="nwTown" placeholder="A town to add" aria-label="A town to add"><button type="button" class="btn btn-ghost" id="nwLook">Look it up</button></div><div id="nwFound" class="nw-found" role="status"></div></div>`;
        const draw = () => { $('#nwWxOn').hidden = !w.on; $('#nwTowns').innerHTML = w.towns.map((t, i) => `<li><div class="tt-line"><span>${esc(t.name)}</span><span class="tt-acts"><button type="button" class="btn btn-ghost btn-sm" data-tout="${i}" aria-label="Take out ${own(t.name)}">✕</button></span></div></li>`).join(''); };
        $('#nwWx').addEventListener('change', (e) => { w.on = e.target.checked; draw(); changed(); });
        $('#nwTowns').addEventListener('click', (e) => { if (e.target.dataset.tout) { w.towns.splice(+e.target.dataset.tout, 1); draw(); changed(); } });
        TeletextPanel.places($('#nwTown'), $('#nwLook'), $('#nwFound'), (p) => {
            if (w.towns.length >= 12) { toast('Twelve is the most there is room for', 'err'); return; }
            w.towns.push({ name: p.name.toLowerCase().replace(/(^|[\s-])\S/g, c => c.toUpperCase()), lat: p.lat, lon: p.lon }); $('#nwTown').value = ''; draw(); changed(); });
        draw();
    }

    // --- special reports ----------------------------------------------------
    function reports(box) {
        const r = draft.reports, file = (p) => p.split('/').pop();
        box.innerHTML = `${tick('nwRep', 'Special reports between the news', r.on)}
            <div id="nwRepOn"><p class="hint">Documentaries, old news programmes, anything of yours. They take turns, and what is left of the last half hour is a short bulletin. A change here is in the week when it is next built.</p>
            <div class="gen-form">${field('How often', `<select id="nwEvery">${[1, 2, 3, 4, 6, 8, 12].map(h => opt(h, h === 1 ? 'Every hour' : `Every ${h} hours`, h === r.every_hours)).join('')}</select>`)}${field('At', `<select id="nwMin">${opt(0, 'On the hour', r.minute === 0)}${opt(30, 'Half past', r.minute === 30)}</select>`)}</div>
            <h3>Their own folder</h3><p class="hint">Everything in this folder takes its turn by itself. To add a report, put a film in it.</p>
            <div class="path-row"><input id="nwFolder" value="${own(r.folder || '')}" placeholder="No folder chosen" aria-label="Folder of special reports"><button type="button" class="btn btn-ghost" id="nwPick">Choose…</button></div><div class="hint" id="nwIn" role="status"></div>
            <h3>Chosen one at a time</h3>
            <ul class="tt-sections" id="nwReps"></ul>
            <p class="hint">Or find one in the library:</p><div class="path-row"><input id="nwFind" placeholder="Search the library" aria-label="Search the library"><button type="button" class="btn btn-ghost" id="nwGo">Search</button></div><div id="nwHits" role="status"></div></div>`;
        const draw = () => {
            $('#nwRepOn').hidden = !r.on;
            $('#nwReps').innerHTML = r.items.map((x, i) => `<li><div class="tt-line nw-rep"><input data-rt="${i}" value="${own(x.title)}" maxlength="80" aria-label="Title"><label class="nw-until">Until <input type="date" data-ru="${i}" value="${own(x.until || '')}"></label>
                <span class="tt-acts"><button type="button" class="btn btn-ghost btn-sm" data-rup="${i}" aria-label="Move up"${i ? '' : ' disabled'}>↑</button><button type="button" class="btn btn-ghost btn-sm" data-rout="${i}" aria-label="Take out">✕</button></span></div><small class="hint">${esc(file(x.path))}</small></li>`).join('') || '<li class="hint">None chosen.</li>';
        };
        $('#nwRep').addEventListener('change', (e) => { r.on = e.target.checked; draw(); changed(); });
        const inside = async () => {
            const out = $('#nwIn'), where = (r.folder || '').trim(); if (!where) { out.textContent = ''; return; }
            out.textContent = 'Looking…';
            const got = await api(`/api/news/reports-folder?path=${encodeURIComponent(where)}`);
            if (!$('#nwIn') || where !== (r.folder || '').trim()) return;
            out.textContent = got.error || (got.count ? `${got.count} ${got.count === 1 ? 'film' : 'films'}: ${got.titles.slice(0, 6).join(', ')}${got.count > 6 ? '…' : ''}` : 'There is nothing in it yet.');
        };
        $('#nwFolder').addEventListener('change', (e) => { r.folder = e.target.value.trim(); changed(); inside(); });
        $('#nwPick').addEventListener('click', async () => { const to = await pickFolder(r.folder || ''); if (to) { r.folder = to; $('#nwFolder').value = to; changed(); inside(); } });
        inside();
        $('#nwEvery').addEventListener('change', (e) => { r.every_hours = +e.target.value; changed(); });
        $('#nwMin').addEventListener('change', (e) => { r.minute = +e.target.value; changed(); });
        $('#nwReps').addEventListener('click', (e) => { const x = e.target.dataset; if (x.rup) r.items.splice(+x.rup - 1, 0, r.items.splice(+x.rup, 1)[0]); else if (x.rout) r.items.splice(+x.rout, 1); else return; draw(); changed(); });
        $('#nwReps').addEventListener('input', (e) => { const x = e.target.dataset; if (x.rt) r.items[+x.rt].title = e.target.value; else if (x.ru) r.items[+x.ru].until = e.target.value; else return; changed(); });
        const find = async () => {
            const q = $('#nwFind').value.trim(), out = $('#nwHits'); if (q.length < 2) return;
            out.textContent = 'Searching…';
            const got = await api(`/api/library/search?q=${encodeURIComponent(q)}&types=program,film&limit=30`);
            if (got.error || !got.items.length) { out.textContent = got.error || 'Nothing of that name.'; return; }
            out.innerHTML = got.items.map((x, i) => `<button type="button" class="sd-result" data-hit="${i}"><b>${esc((x.metadata && x.metadata.title) || x.title || file(x.path))}</b><span>${esc(x.source || '')}${x.duration ? ` · ${Math.round(x.duration / 60)} min` : ''}</span></button>`).join('');
            out.querySelectorAll('[data-hit]').forEach(b => b.addEventListener('click', () => { const x = got.items[+b.dataset.hit]; r.items.push({ path: x.path, title: (x.metadata && x.metadata.title) || x.title || file(x.path), until: '' }); b.disabled = true; draw(); changed(); }));
        };
        $('#nwGo').addEventListener('click', find);
        $('#nwFind').addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); find(); } });
        draw();
    }

    // --- stories of one's own -----------------------------------------------
    let mine = null;
    function ownStories(box) {
        const blank = { id: '', section: draft.sections[0].id, title: '', text: '', picture: '', until: '' };
        mine = mine || blank;
        box.innerHTML = `<p class="hint">Written by you and read as it stands: a birthday, the village fête, what’s on tonight. It goes ahead of the rest of its section.</p>
            <ul class="tt-sections">${d.settings.own.map(o => `<li><div class="tt-line"><span><strong>${esc(o.title)}</strong> <small>${o.until ? `until ${esc(o.until)}` : 'until you take it out'}</small></span><span class="tt-acts"><button type="button" class="btn btn-ghost btn-sm" data-oed="${own(o.id)}">Change</button><button type="button" class="btn btn-ghost btn-sm" data-oout="${own(o.id)}">Take out</button></span></div></li>`).join('')}</ul>
            <div class="tt-edit"><h3>${mine.id ? 'Change it' : 'A new story'}</h3><div class="gen-form">${field('Headline', `<input id="ownT" maxlength="90" value="${own(mine.title)}">`)}${field('Section', `<select id="ownS">${d.settings.sections.map(s => opt(s.id, s.title, s.id === mine.section)).join('')}</select>`)}${field('Until <span class="hint-inline">(optional)</span>', `<input id="ownU" type="date" value="${own(mine.until || '')}">`)}</div>
            ${field('What the newsreader says', `<textarea id="ownX" rows="5" maxlength="900">${esc(mine.text)}</textarea>`)}
            ${field('Picture <span class="hint-inline">(optional)</span>', '<input id="ownP" type="file" accept="image/*">')}<p class="hint" id="ownPS">${mine.picture ? 'It has a picture.' : ''}</p>
            <div class="stack-row"><button type="button" class="btn btn-primary" id="ownGo">${mine.id ? 'Save it' : 'Add it to the news'}</button>${mine.id ? '<button type="button" class="btn btn-ghost" id="ownNo">Leave it as it was</button>' : ''}</div></div>`;
        const again = (r) => { if (r.error) { toast(r.error, 'err'); return false; } const keep = Object.keys(changes()).length ? copy(draft) : null; d = r; if (keep) draft = keep; else begin(); mine = null; go('own'); return true; };
        all('[data-oed]').forEach(b => b.addEventListener('click', () => { mine = copy(d.settings.own.find(o => o.id === b.dataset.oed)); go('own'); }));
        all('[data-oout]').forEach(b => b.addEventListener('click', async () => { if (confirm('Take this story out of the news?')) again(await api(`/api/news/own/${encodeURIComponent(b.dataset.oout)}`, 'DELETE')); }));
        $('#ownNo')?.addEventListener('click', () => { mine = null; go('own'); });
        [['ownT', 'title'], ['ownX', 'text'], ['ownS', 'section'], ['ownU', 'until']].forEach(([id, k]) => $(`#${id}`).addEventListener('input', (e) => { mine[k] = e.target.value; }));
        $('#ownP').addEventListener('change', async (e) => {
            const f = e.target.files[0], to = $('#ownPS'); if (!f) return;
            const body = new FormData(); body.append('file', f); to.textContent = 'Sending…';
            const r = await fetch(url('/api/news/picture'), { method: 'POST', body, headers: editingChannel === null ? {} : { 'X-Channel': String(editingChannel) } }).then(x => x.json()).catch(() => ({ error: 'It could not be sent.' }));
            to.textContent = r.error || 'It has a picture.'; if (r.picture) mine.picture = r.picture;
        });
        $('#ownGo').addEventListener('click', async () => { if (again(await api('/api/news/own', 'POST', mine))) toast('It will be in the next half hour that is made', 'ok'); });
    }

    // --- settings -----------------------------------------------------------
    function settings(box) {
        const desk = (on, name, img, text) => `<label class="nw-kind"><img src="/static/branding/${img}.jpg" alt="" width="320" height="180"><span><input type="radio" name="stDesk" value="${on ? 1 : ''}"${draft.presenters === on ? ' checked' : ''}> <strong>${name}</strong></span><small>${text}</small></label>`;
        const home = draft.sections.find(x => x.id === 'home');
        const s = draft, num = (id, k, lo, hi) => `<input type="number" id="${id}" data-num="${k}" min="${lo}" max="${hi}" value="${s[k]}">`;
        box.innerHTML = `<label class="switch-row tt-switch"><span><strong>This is a news channel</strong><small>Its whole day is news. Build the week again after changing this.</small></span><span class="switch"><input type="checkbox" id="stOnN"${s.enabled ? ' checked' : ''}><span class="slider"></span></span></label>
            <h3 id="stDeskName">How the news is presented</h3><div class="nw-kinds" role="radiogroup" aria-labelledby="stDeskName">
            ${desk(true, 'News desk', 'news-desk', 'Newsreaders are seen at a desk. They open the headlines and introduce each story.')}
            ${desk(false, 'Billboard', 'news-billboard', 'Only the facts and the pictures. The newsreaders are heard and never seen.')}</div>
            <p class="hint">If you change this, the stories are drawn again one at a time, so the half hours can be a mixture for a few hours.</p>
            <div class="gen-form tt-gap">${field('Ask the feeds every … minutes', num('stRef', 'refresh_minutes', 10, 240))}${field('Headlines at the top', num('stHead', 'headlines', 2, 6))}
            ${field('Advert breaks in a half hour', num('stBr', 'breaks', 0, 3))}${field('Length of each, in seconds', num('stBs', 'break_seconds', 30, 240))}
            ${home ? field('The country this news is about', `<input id="stCountry" maxlength="20" value="${own(home.title === HOME ? '' : home.title)}" placeholder="${HOME}">`) : ''}</div>
            ${home ? `<p class="hint">The country is shown on the card before the home news and on each of its stories. Leave it empty for “${HOME}”. Where the stories come from is under Sources, and the towns on the map are under Weather.</p>` : ''}
            ${tick('stStrip', 'The latest headlines along the bottom of the screen', s.strip)}
            ${tick('stClock', 'The right time in the corner', s.clock)}
            <div class="gen-form tt-gap">${field('When there is new news', `<select id="stFresh">${opt('hour', 'On the hour, and the same again at half past', s.fresh !== 'half')}${opt('half', 'Every half hour', s.fresh === 'half')}</select>`)}
            ${field('If the next half hour isn’t ready', `<select id="stLate">${opt('repeat', 'Repeat the last one until it is', s.late === 'repeat')}${opt('once', 'Repeat the last one once, then the stand-by cards', s.late === 'once')}${opt('cards', 'Show the stand-by cards', s.late === 'cards')}</select>`)}</div>
            ${tick('stAlways', 'Keep making the news when another channel is being watched', s.always)}
            <p class="hint">Without that, the stories are kept up to date every three hours while you watch something else. New news on the hour gives the Pi twice as long to read each story in full. It saves the Pi a good deal of work.</p>
            ${d.sports ? `<h3>Sharing</h3>${tick('stShare', `Share reports of sport with ${esc(d.sports)}`, s.share)}
            <p class="hint">A story on both channels is read and drawn once, in the colours of both. Without it each channel makes its own. Any that ${esc(d.sports)} has already stay until they are too old to show.</p>` : ''}
            ${d.news ? `<h3>Sharing</h3><p class="hint">${d.sister ? `This channel uses ${esc(d.news)}’s reports of sport when it has the same story.` : `${esc(d.news)} does not share its reports of sport, so this channel makes all its own.`} The switch is on ${esc(d.news)}’s own tab, under Settings.</p>` : ''}
            <h3>On your other channels</h3><p class="hint">Another channel can show this news at a time of its own, under a name of its own, such as “ITV National News and Weather, provided by ${esc((d.name || 'this channel'))}”. Choose that channel at the top of the page, then Programming › Days › Add Recurring Slot, and match by “News from a news channel”.</p>
            <h3>Starting again</h3><p class="hint">Throws out every story, report, recording and picture ${esc(d.name || 'this channel')} has, and gathers the news afresh. Your settings, your own stories and your special reports are kept. The stand-by cards are shown straight away, until the new news is ready. The reports take an hour or two to build up again.</p>
            <button type="button" class="btn btn-sm" id="stClear">Clear out all the ${d.settings.look === 'pdsn' ? 'sport' : 'news'}</button>`;
        $('#stClear').addEventListener('click', async (e) => {
            if (!confirm(`Clear out everything ${d.name || 'this channel'} has made, and start again? The stand-by cards are shown until the new news is ready. This can't be undone.`)) return;
            e.target.disabled = true;
            const r = await api('/api/news/clear', 'POST', { sure: true });
            e.target.disabled = false;
            toast(r.error || 'Cleared out. The feeds are being asked now, and the reports are made one at a time', r.error ? 'err' : 'ok');
        });
        $('#stOnN').addEventListener('change', (e) => { s.enabled = e.target.checked; changed(); });
        all('[name="stDesk"]').forEach(x => x.addEventListener('change', () => { s.presenters = !!x.value; changed(); }));
        $('#stCountry')?.addEventListener('input', (e) => { home.title = e.target.value.trim().toUpperCase() || HOME; changed(); });
        $('#stStrip').addEventListener('change', (e) => { s.strip = e.target.checked; changed(); });
        $('#stClock').addEventListener('change', (e) => { s.clock = e.target.checked; changed(); });
        $('#stFresh').addEventListener('change', (e) => { s.fresh = e.target.value; changed(); });
        $('#stLate').addEventListener('change', (e) => { s.late = e.target.value; changed(); });
        $('#stShare')?.addEventListener('change', (e) => { s.share = e.target.checked; changed(); });
        $('#stAlways').addEventListener('change', (e) => { s.always = e.target.checked; changed(); });
        all('[data-num]').forEach(i => i.addEventListener('input', () => { if (i.value !== '') { s[i.dataset.num] = Math.min(+i.max, Math.max(+i.min, +i.value)); changed(); } }));
    }

    const SHOW = { stories, sources, readers, weather, reports, own: ownStories, settings };
    function open() { showing = true; if (!root) frame(); if (!d || !Object.keys(changes()).length) d = null; go(pane); clearInterval(timer); timer = setInterval(follow, 8000); }
    function close() { showing = false; clearInterval(timer); }
    // Another channel was chosen to work on: nothing here is about it.
    window.loadNews = forget;
    function forget() { d = draft = mine = openId = null; if (showing) go(pane); }
    window.addEventListener('beforeunload', (e) => { if (d && draft && Object.keys(changes()).length) e.preventDefault(); });
    return { open, close };
})();
