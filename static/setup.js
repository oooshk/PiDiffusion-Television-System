/* ============================================================
   Setup wizard — first run, Add channel, and "Run setup again".
   Progress: setup_state.py.

   Every step saves through the station's ordinary settings APIs (the same
   ones the tabs use), so nothing here is a second copy of a setting: the
   wizard is a guided route through them. Needs script.js loaded first for
   esc(), toast() and pickFolder().
   ============================================================ */
(() => {
    'use strict';

    const KINDS = [
        { type: 'film', label: 'Films', icon: '🎬', why: 'Feature films for the evening and weekend afternoons.' },
        { type: 'program', label: 'Programmes', icon: '📺', why: 'Series, soaps, comedies, children’s — the bulk of the day.' },
        { type: 'advert', label: 'Adverts', icon: '📣', why: 'Fills the breaks. Without any, programmes run straight on.' },
        { type: 'ident', label: 'Station idents', icon: '✨', why: 'The short clip before each programme. Optional — a clock and caption card stand in.' },
        { type: 'bumper', label: 'Break bumpers', icon: '⏸', why: 'The “end of part one” stings. Optional.' },
    ];
    const TYPE_ALIASES = { films: 'film', programs: 'program', programme: 'program', programmes: 'program',
                           adverts: 'advert', idents: 'ident', bumpers: 'bumper' };
    const PLACEHOLDER = '/path/to/your';

    const W = { mode: 'first', ch: null, steps: [], at: 0, node: null, state: null,
                name: '', presets: null };

    // --- plumbing -------------------------------------------------------
    async function req(url, method = 'GET', body = null) {
        const opt = { method, cache: 'no-store', headers: { 'Content-Type': 'application/json' } };
        if (W.ch !== null) opt.headers['X-Channel'] = String(W.ch);
        if (body !== null) opt.body = JSON.stringify(body);
        try {
            const r = await fetch(url, opt);
            const j = await r.json().catch(() => ({}));
            if (r.status === 401 && j.login) { location.href = '/login'; return { error: j.error }; }
            return r.ok ? j : { error: j.error || `HTTP ${r.status}` };
        } catch (e) { return { error: 'The station did not answer' }; }
    }
    const $ = (sel) => W.node.querySelector(sel);
    const h = (s) => (typeof esc === 'function' ? esc(s) : String(s ?? ''));
    const say = (msg, bad) => { const m = $('#swMsg'); m.textContent = msg || ''; m.classList.toggle('bad', !!bad); };
    // Points somewhere of the owner's own: not the example, nor the test programme or advert.
    const isReal = (s) => !!s.path && !String(s.path).startsWith(PLACEHOLDER) && !s.stand_in;
    const typeOf = (s) => TYPE_ALIASES[(s.type || '').toLowerCase()] || (s.type || '').toLowerCase();

    // --- the ready-made stations (branding/packs.py) ----------------------
    // Tiles to choose one from, with its ident to watch. `none`: what to call not
    // having one. `then` is told of every choice.
    async function packChoice(box, none, then) {
        W.packs = W.packs || (await req('/api/branding-packs')).packs || [];
        const draw = () => {
            const p = W.packs.find(x => x.id === W.pack);
            box.innerHTML = `
              <div class="pack-choice" role="group" aria-label="Ready-made stations">
                <button type="button" class="pack-tile" data-sw-pack="" aria-pressed="${!p}"><div class="pack-none" aria-hidden="true">✎</div><span><strong>${h(none)}</strong><small>Your own name, logo and hours</small></span></button>
                ${W.packs.map(x => `<button type="button" class="pack-tile" data-sw-pack="${h(x.id)}" aria-pressed="${x.id === W.pack}">
                  <img src="/static/branding/${h(x.id)}.jpg" alt=""><img class="pack-icon" src="/static/branding/${h(x.id)}-icon.png" alt=""><span><strong>${h(x.label)}</strong><small>${h(x.genre)}</small></span></button>`).join('')}</div>
              ${p ? `<div class="sw-pack-show"><video controls playsinline preload="none" poster="/static/branding/${h(p.id)}.jpg" src="/api/branding-packs/${h(p.id)}/sample/ident" aria-label="${h(p.label)}’s ident"></video>
                <p>${h(p.about)}</p></div>` : ''}`;
            box.querySelectorAll('[data-sw-pack]').forEach(b => b.addEventListener('click', () => {
                W.pack = b.dataset.swPack;
                draw();
                box.querySelector(`[data-sw-pack="${W.pack}"]`).focus();
                if (then) then(W.packs.find(x => x.id === W.pack));
            }));
        };
        draw();
    }

    // Puts the chosen one on the channel, once. It carries on by itself.
    async function putPackOn() {
        const p = (W.packs || []).find(x => x.id === W.pack);
        if (!p) return true;
        const name = (W.name || '').trim().toUpperCase() === p.label.toUpperCase() ? '' : (W.name || '');
        const what = `${W.ch}|${p.id}|${name}`;
        if (W.packOn === what) return true;
        const r = await req(`/api/branding-packs/${p.id}`, 'POST', { channel: (await req('/api/branding-packs')).channel, name });
        if (r.error) { say(`${p.label} could not be put on: ${r.error}`, true); return false; }
        W.packOn = what;
        // One with an announcer of its own has them from now, whether or not the next page is looked at.
        const a = W.mode !== 'review' && p.announcer, now = a ? await req('/api/voiceover/config') : {};
        if (a && now.provider === 'kokoro' && !(now.voice_styles || {})[a.voice]) {
            await req('/api/voiceover/config', 'POST', { voice: a.voice, speaking_rate: a.speaking_rate, voice_styles: { ...(now.voice_styles || {}), [a.voice]: a.style } });
        }
        return true;
    }

    // How far along it is, for as long as this step is showing.
    async function followPack() {
        const s = (await req('/api/branding-packs')).state || {}, to = $('#swPackMsg');
        if (!to) return;
        to.textContent = s.running ? `${s.step || 'Working'}… You can carry on meanwhile.` : s.error ? `It did not work: ${s.error}. Try again under Presentation › Branding.` : 'On and ready.';
        const gfx = s.running ? {} : await req('/api/graphics/config'), corner = $('#swCorner');
        if (corner && gfx.dog_image) corner.innerHTML = `<img src="/api/graphics/dog-image?channel=${W.ch}&v=${encodeURIComponent(gfx.dog_image)}" alt="">
            <div><strong>Its logo, in the corner of the picture</strong> <p class="sw-hint">On already. Change it, move it or turn it off under Presentation › Branding.</p></div>`;
        if (s.running) setTimeout(followPack, 2000);
    }

    // --- the steps ------------------------------------------------------
    const STEPS = {
        welcome: {
            title: 'Welcome', icon: '👋',
            async render(box) {
                box.innerHTML = `
                <h2>Welcome to your own television station</h2>
                <p>This puts a scheduled TV channel on the television, with idents, adverts, an announcer, a clock,
                   teletext and a closedown, made from <strong>your own</strong> films and programmes.</p>
                <p>The next few pages set it up. It takes about ten minutes.</p>
                <ul class="sw-list">
                  <li>You can start from a ready-made station, or make your own.</li>
                  <li>No films to hand? Test programmes and adverts play until you add some.</li>
                  <li>Anything can be skipped, and changed later.</li></ul>
                <div class="sw-note">⚠️ <strong>Content is your responsibility.</strong> The station plays the files you
                   point it at, and comes with no films, programmes or adverts. Only use what you have the rights to.</div>`;
            },
            async save() { return true; },
        },

        station: {
            title: W => (W.mode === 'channel' ? 'Your channel' : 'Your station'), icon: '📡',
            async render(box) {
                const [chs, gfx, pre] = await Promise.all([req('/api/channels'), req('/api/graphics/config'),
                                                           W.presets || req('/api/presets')]);
                W.presets = pre;
                const list = (chs && chs.channels) || [];
                const cur = list.find(c => c.number === W.ch) || {};
                const isNew = W.mode === 'channel', fresh = isNew && W.ch === null;
                let nextNum = Math.max(0, ...list.map(c => c.number || 0).filter(n => n < 99)) + 1;
                while (list.some(c => c.number === nextNum)) nextNum = nextNum % 99 + 1;
                const presets = (pre && pre.presets) || [];
                // Until it is named, a new station goes by the software's name: not one to keep.
                const unnamed = fresh || (W.mode === 'first' && gfx.channel_name === 'PiDiffusion');
                const was = { name: unnamed ? '' : (cur.name || gfx.channel_name || ''), short: unnamed ? '' : (gfx.channel_short || '') };
                W.loaded = was;
                box.innerHTML = `
                <h2>${isNew ? 'A new channel' : W.mode === 'review' ? 'Your station' : 'Choose your station'}</h2>
                ${fresh ? `<fieldset class="sw-what"><legend>What is it?</legend>
                  <label><input type="radio" name="swWhat" value="station" checked> <strong>A station</strong><small>Made from your own films and programmes, or making its own news</small></label>
                  <label><input type="radio" name="swWhat" value="internet"> <strong>Internet TV</strong><small>A live channel from an address on the internet or your network</small></label></fieldset>` : ''}
                ${W.mode === 'review' ? '' : `
                <p class="sw-hint">Each has a logo, idents with their own music, break bumpers, a start-up and a closedown, and its own hours, adverts and mix of programmes. Or choose <strong>My own</strong>. All of it can be changed later.</p>
                <div id="swPacks"></div>`}
                <div class="sw-grid">
                  <label>Name <input id="swName" value="${h(was.name)}" placeholder="e.g. Example Television" maxlength="40"></label>
                  <label>Short name <small>(on screen in the corner, 2–5 letters)</small>
                    <input id="swShort" value="${h(was.short)}" placeholder="e.g. ETV" maxlength="6"></label>
                  <label>Channel number <input id="swNum" type="text" inputmode="numeric" maxlength="2" autocomplete="off" value="${fresh ? nextNum : (cur.number ?? 1)}">
                    <small id="swNumSay">1 to 99. Gaps are fine: 1, 2, 3, 7, 9.</small></label>
                  ${fresh && list.length ? `<label>Copy settings from
                    <select id="swClone"><option value="">Nothing: a blank channel</option>
                      ${list.map(c => `<option value="${c.number}">A copy of ${h(c.name)}’s setup (not its schedule)</option>`).join('')}
                    </select></label>` : ''}
                </div>
                <div id="swFeed" hidden></div>
                <div id="swAgain"></div>
                <p class="sw-hint" id="swPackName" role="status"></p>
                <div id="swFormat"><h3>Its hours and adverts</h3>
                <p class="sw-hint">Sets the broadcast hours, the shape of the day and how many adverts there are. All of it can be changed under Programming › Format.</p>
                <label class="sw-style"><select id="swPreset" aria-label="Style">
                  ${W.mode === 'review' ? '<option value="">Keep the current settings</option>' : ''}
                  ${presetOptions(presets)}
                  ${W.mode === 'review' ? '' : '<option value="">None: I will set it up myself</option>'}
                </select></label>
                <p class="sw-hint" id="swPresetAbout"></p></div>`;
                W.feed = null;
                W.node.querySelectorAll('[name="swWhat"]').forEach(x => x.addEventListener('change', () => {
                    const live = x.value === 'internet';
                    if (live && !$('#swFeed').firstChild) W.readFeed = InternetTV.form($('#swFeed'));
                    W.feed = live ? W.readFeed : null;
                    $('#swFeed').hidden = !live;
                    for (const id of ['#swPacks', '#swFormat', '#swPackName', '#swAgain']) $(id).hidden = live;
                    for (const el of [$('#swPacks').previousElementSibling, $('#swClone')?.closest('label'), $('#swShort').closest('label')]) if (el) el.hidden = live;
                    W.node.querySelectorAll('[data-sw-step]').forEach((li, n) => { li.hidden = live && n > 0; });
                    $('#swNext').textContent = live ? 'Add it' : 'Next';
                    say('');
                }));
                const pick = $('#swPreset'), about = () => {
                    $('#swPresetAbout').textContent = (presets.find(p => p.id === pick.value) || {}).description || '';
                };
                const usual = presets.some(p => p.id === 'commercial-1980s') ? 'commercial-1980s' : '';
                if (W.mode !== 'review') pick.value = W.preset ?? usual;
                pick.onchange = about; about();
                if (!$('#swPacks')) return;
                const nm = $('#swName'), sh = $('#swShort');
                const naming = () => {
                    const p = (W.packs || []).find(x => x.id === W.pack), own = nm.value.trim();
                    $('#swPackName').textContent = !p || !own || own.toUpperCase() === p.label.toUpperCase() ? ''
                        : `With a name of your own, ${p.label}’s films are drawn again to say ${own}. That can take an hour or more, and carries on in the background.`;
                };
                // The name and the hours follow the choice, unless they have been changed by hand.
                const chosen = (p) => {
                    const given = (W.packs || []).flatMap(x => [x.label, x.short]);
                    if (!nm.value.trim() || given.includes(nm.value.trim())) nm.value = p ? p.label : '';
                    if (!sh.value.trim() || given.includes(sh.value.trim())) sh.value = p ? p.short : '';
                    if (pick.value === usual || (W.packs || []).some(x => x.format === pick.value)) pick.value = p ? p.format : usual;
                    about(); naming(); say(''); W.again?.();
                };
                const first = W.mode === 'first' && unnamed && W.pack === undefined;
                if (first) W.pack = 'channel_coast';                    // one to go straight on with
                await packChoice($('#swPacks'), 'My own', chosen);
                if (first) chosen(W.packs.find(p => p.id === W.pack));
                // One of this name was removed, and what it had is still here.
                const old = fresh ? (await req('/api/channels/left-behind')).channels || [] : [];
                const again = () => {
                    const was = old.find(o => o.name.trim().toLowerCase() === nm.value.trim().toLowerCase()), box = $('#swAgain');
                    if (!box || box.dataset.id === (was ? was.id : '')) return;
                    box.dataset.id = was ? was.id : '';
                    box.innerHTML = was ? `<label class="check"><input type="checkbox" id="swBring"> Bring back the ${h(was.name)} that was removed, as it was${was.programmes ? `, with its ${was.programmes} programmes` : ''}</label>
                        <p class="sw-hint">Leave it unticked to start again from nothing. The old one’s settings are kept either way.</p>` : '';
                };
                nm.addEventListener('input', () => { naming(); again(); }); naming(); again();
                W.again = again;
                W.number = channelNumberBox($('#swNum'), list.filter(c => fresh || c.number !== cur.number),
                    (text, bad) => { $('#swNumSay').textContent = text; $('#swNumSay').classList.toggle('bad', bad); });
            },
            async save() {
                const name = $('#swName').value.trim();
                const short = $('#swShort').value.trim();
                if (!name) { say('Give the station a name.', true); return false; }
                const num = $('#swNum').value === String(W.ch) ? W.ch : W.number();
                if (num === null) { say('That channel number will not do.', true); $('#swNum').focus(); return false; }
                if (W.feed) return addFeed(name, num);
                const bring = !!$('#swBring')?.checked;
                if (W.mode === 'channel' && W.ch === null) {
                    const clone = $('#swClone')?.value;
                    const r = await req('/api/channels', 'POST',
                        { name, number: num, clone_from: clone ? parseInt(clone, 10) : null, bring_back: bring });
                    if (r.error) { say(r.error, true); return false; }
                    W.ch = r.channel.number;
                    if (bring) { W.name = name; W.preset = W.pack = ''; return true; }      // it has all of that already
                } else {
                    const r = await req(`/api/channels/${W.ch}`, 'POST', { name, number: num });
                    if (r.error) { say(r.error, true); return false; }
                    W.ch = (r.channel && r.channel.number) || num;
                }
                W.name = name;
                if (name !== W.loaded.name || short !== W.loaded.short) {
                    await req('/api/graphics/config', 'POST',
                        { channel_name: name, channel_short: short || name.split(/\s+/).map(w => w[0]).join('').slice(0, 4).toUpperCase() });
                }
                const preset = $('#swPreset').value;
                W.preset = preset;
                if (preset) {
                    const r = await req(`/api/presets/${encodeURIComponent(preset)}/apply`, 'POST', { keep_regular: W.mode === 'review' });
                    if (r.error) { say(`Saved the name, but the style could not be applied: ${r.error}`, true); return false; }
                }
                if (W.mode === 'review') return true;
                if (!(await putPackOn())) return false;
                // Something on from the first minute, whatever happens to the rest of this.
                if (W.mode === 'channel') await req(`/api/channels/${W.ch}/first-week`, 'POST', {});
                return true;
            },
        },

        media: {
            title: 'Your media', icon: '🗂',
            async render(box) {
                if (W.mode === 'channel') return renderChannelSources(box);
                const [cfg, nas] = await Promise.all([req('/api/media-sources/config'), req('/api/nas-servers')]);
                const srcs = (cfg && cfg.sources) || [];
                box.innerHTML = `
                <h2>Where is your media?</h2>
                <p class="sw-hint">Point each kind at a folder — on this box, a USB drive, or a network drive.
                   A folder can hold subfolders (one per series is ideal). You can add more folders of each kind later under Library › Sources.</p>
                <div class="sw-best"><strong>Nothing ready yet? Just press Next.</strong> Test programmes and adverts play until you add your own.</div>
                <details class="sw-nas" ${((nas && nas.servers) || []).length ? '' : ''}>
                  <summary>🖧 My media is on a network drive (NAS)</summary>
                  <div class="sw-nas-list">${((nas && nas.servers) || []).map(s =>
                      `<div>✓ <strong>${h(s.name)}</strong> — //${h(s.host)}/${h(s.share)} at <code>${h(s.mount_point)}</code> ${s.mounted ? '' : '<span class="bad">(not connected)</span>'}</div>`).join('')}</div>
                  <div class="sw-grid">
                    <label>A name for it <input id="swNasName" placeholder="e.g. Living room NAS"></label>
                    <label>Address <input id="swNasHost" placeholder="e.g. 192.168.1.20 or nas.local"></label>
                    <label>Shared folder <input id="swNasShare" placeholder="e.g. media"></label>
                    <label>Log in as <select id="swNasAuth"><option value="guest">Guest (no password)</option><option value="credentials">A user name and password</option></select></label>
                    <label class="sw-cred" hidden>User name <input id="swNasUser" autocomplete="off"></label>
                    <label class="sw-cred" hidden>Password <input id="swNasPass" type="password" autocomplete="new-password"></label>
                  </div>
                  <button type="button" class="btn btn-ghost btn-sm" id="swNasAdd">Connect it</button>
                  <span class="sw-hint" id="swNasMsg"></span>
                </details>
                <div class="sw-kinds">${KINDS.map(k => {
                    const mine = srcs.filter(s => typeOf(s) === k.type && isReal(s));
                    return `<div class="sw-kind" data-kind="${k.type}">
                      <div class="sw-kind-head">${k.icon} <strong>${k.label}</strong> <small>${h(k.why)}</small></div>
                      <div class="sw-kind-list">${mine.map(s => `<div>📁 <code>${h(s.path)}</code> <small>${s.file_count != null ? `${s.file_count} files` : ''}</small></div>`).join('')
                          || '<div class="sw-none">Not set yet</div>'}</div>
                      <button type="button" class="btn btn-ghost btn-sm" data-sw-pick="${k.type}">${mine.length ? '+ Another folder' : 'Choose a folder…'}</button>
                      <span class="sw-pick-msg"></span>
                    </div>`; }).join('')}</div>`;
                $('#swNasAuth').addEventListener('change', (e) =>
                    W.node.querySelectorAll('.sw-cred').forEach(x => { x.hidden = e.target.value !== 'credentials'; }));
                $('#swNasAdd').addEventListener('click', addNas);
                W.node.querySelectorAll('[data-sw-pick]').forEach(b => b.addEventListener('click', () => pickKind(b)));
            },
            async save() {
                if (W.mode === 'channel') return saveChannelSources();
                const cfg = await req('/api/media-sources/config');
                const have = ((cfg && cfg.sources) || []).filter(isReal);
                W.none = !have.some(s => ['film', 'program'].includes(typeOf(s)));
                return true;
            },
        },

        look: {
            title: 'Look and sound', icon: '🎙',
            async render(box) {
                const [gfx, vo, voices] = await Promise.all([req('/api/graphics/config'), req('/api/voiceover/config'),
                                                             req('/api/voiceover/voices')]);
                W.name = W.name || gfx.channel_name || 'the station';
                // Only the engines that run on this box: the cloud ones need
                // paid keys and are set up under Presentation › Announcer.
                const V = (voices && voices.voices) || {};
                const provs = ['kokoro', 'piper'].filter(k => Array.isArray(V[k]) && V[k].length);
                const prov = provs.includes(vo.provider) ? vo.provider : (provs[0] || 'kokoro');
                const voiceOpts = (p) => (V[p] || []).map(v => {
                    const id = typeof v === 'string' ? v : (v.id || v.name);
                    const label = typeof v === 'string' ? v : (v.label || v.name || v.id);
                    return `<option value="${h(id)}" ${id === vo.voice ? 'selected' : ''}>${h(label)}</option>`;
                }).join('');
                // One is on already, or on its way: it brings its own logo.
                const on = W.packOn && (W.packs || []).find(p => p.id === W.pack);
                if (!on) W.pack = '';
                box.innerHTML = `
                <h2>How it looks and sounds</h2>
                ${on ? `<div class="sw-logo"><img src="/static/branding/${h(on.id)}.jpg" alt="">
                  <div><strong>${h(on.label)}’s look</strong> <p class="sw-hint" id="swPackMsg" role="status"></p></div></div>
                <div class="sw-logo" id="swCorner"></div>` : `
                ${W.mode !== 'review' ? '' : `<h3>A ready-made look?</h3>
                <p class="sw-hint">Made-up stations that come with this software: a logo, idents with their own music, break bumpers, a start-up and a closedown.</p>
                <div id="swPacks"></div>`}
                <div id="swOwnLogo">
                <h3>Your logo, for the corner of the picture</h3>
                <p class="sw-hint">A PNG with a transparent background looks best. Leave it empty and <strong>${h(gfx.channel_short || 'the short name')}</strong> is shown in the corner instead.</p>
                <div class="sw-logo">
                  ${gfx.dog_image ? `<img src="/api/graphics/dog-image?channel=${W.ch}&v=${encodeURIComponent(gfx.dog_image)}" alt="">` : '<div class="sw-none">No logo yet</div>'}
                  <input type="file" id="swLogo" aria-label="Logo" accept="image/png,image/gif,image/webp,image/jpeg">
                </div></div>`}
                <h3>The announcer</h3>
                <p class="sw-hint">The voice that says what’s coming up. Generated on this box — no internet needed.</p>
                <div class="sw-grid">
                  <label>Engine <select id="swProv">${(provs.length ? provs : [prov]).map(p => `<option value="${h(p)}" ${p === prov ? 'selected' : ''}>${p === 'kokoro' ? 'Kokoro (natural)' : p === 'piper' ? 'Piper (fast)' : h(p)}</option>`).join('')}</select></label>
                  <label>Voice <select id="swVoice">${voiceOpts(prov)}</select></label>
                  <label>Speed <input id="swRate" type="range" min="0.8" max="1.2" step="0.05" value="${vo.speaking_rate || 1}"></label>
                </div>
                <div id="swStyle"></div>
                ${provs.length ? '' : '<p class="bad">No voice is installed yet, so nothing will be spoken. Help › Quick start says how to add one.</p>'}
                <button type="button" class="btn btn-ghost btn-sm" id="swHear">▶ Hear it</button>
                <span class="sw-hint" id="swHearMsg"></span>
                <audio id="swAudio" controls hidden></audio>`;
                if (on) followPack();
                else if ($('#swPacks')) await packChoice($('#swPacks'), 'As it is', (p) => { $('#swOwnLogo').hidden = !!p; });
                W.styles = { ...(vo.voice_styles || {}) };
                const drawStyle = () => { const who = $('#swVoice').value;
                    VoiceStyle.draw($('#swStyle'), (voices || {}).manners, W.styles[who], (s) => { W.styles[who] = s; }); };
                drawStyle();
                $('#swProv').addEventListener('change', (e) => { $('#swVoice').innerHTML = voiceOpts(e.target.value); drawStyle(); });
                $('#swVoice').addEventListener('change', drawStyle);
                const hear = async (now) => {
                    $('#swHearMsg').textContent = 'Making the line… it can take a minute.';
                    const r = await req('/api/voiceover/test', 'POST', { text: `Now on ${W.name}, it’s the late film.`,
                        provider: $('#swProv').value, voice: $('#swVoice').value, speaking_rate: $('#swRate').value, style: W.styles[$('#swVoice').value], now });
                    if (!$('#swHearMsg')) return;               // gone on to another step
                    if (r.error) { $('#swHearMsg').textContent = r.error; return; }
                    if (r.status === 'held') {
                        $('#swHearMsg').innerHTML = `${h(r.why)} <button type="button" class="btn-link" id="swHearNow">Make it anyway</button>`;
                        $('#swHearNow').addEventListener('click', () => hear(true));
                        return;
                    }
                    $('#swHearMsg').textContent = '';
                    const a = $('#swAudio'); a.hidden = false; a.src = r.audio_url;
                    a.play().catch(() => { if ($('#swHearMsg')) $('#swHearMsg').textContent = 'Ready: press play.'; });
                };
                $('#swHear').addEventListener('click', () => hear(false));
            },
            async save() {
                if (W.pack && !(await putPackOn())) return false;
                const f = W.pack ? null : $('#swLogo')?.files[0];
                if (f) {
                    const fd = new FormData(); fd.append('file', f);
                    const r = await fetch('/api/producer/images/upload', { method: 'POST', body: fd,
                        headers: W.ch !== null ? { 'X-Channel': String(W.ch) } : {} });
                    const j = await r.json().catch(() => ({}));
                    if (!r.ok) { say(j.error || 'The logo could not be uploaded', true); return false; }
                    await req('/api/graphics/config', 'POST', { dog_image: j.path, dog_mode: 'image', dog_enabled: true });
                }
                const r = await req('/api/voiceover/config', 'POST',
                    { provider: $('#swProv').value, voice: $('#swVoice').value, speaking_rate: parseFloat($('#swRate').value), voice_styles: W.styles });
                if (r.error) { say(r.error, true); return false; }
                return true;
            },
        },

        text: {
            title: 'Teletext', icon: '📃', optional: true,
            async render(box) {
                const t = await req('/api/teletext/service');
                if (t.error) throw new Error(t.error);
                // Not asked about before: what goes with the station that was picked, else with its hours.
                if (!W.text || W.textFor !== `${W.ch}|${W.pack}|${W.preset}`) {
                    const p = (W.packs || []).find(x => x.id === W.pack), f = (((W.presets || {}).presets || []).find(x => x.id === W.preset) || {}).teletext || {};
                    const was = W.mode === 'review' || W.preset === undefined || (!p && !f.set);
                    W.textFor = `${W.ch}|${W.pack}|${W.preset}`;
                    W.text = was ? { on: t.enabled, look: t.look, set: '', out: [], name: t.header_text }
                        : { on: !!p || f.enabled !== false, look: (p ? p.text.look : f.look) || t.look, set: p ? p.text.set : f.set, out: [],
                            name: p && (W.name || '').trim().toUpperCase() === p.label.toUpperCase() ? p.text.name : '' };
                }
                const T = W.text;
                T.touched = T.on !== t.enabled || T.set !== '';
                box.innerHTML = `
                <h2>Does it have a teletext service?</h2>
                <p class="sw-hint">Pages of text behind the Text button: what is on, the listings, and whatever else suits the station. It costs nothing to run.</p>
                <div class="sw-presets">
                  <label class="sw-preset"><input type="radio" name="swText" value="1"${T.on ? ' checked' : ''}><span><strong>Yes</strong></span></label>
                  <label class="sw-preset"><input type="radio" name="swText" value=""${T.on ? '' : ' checked'}><span><strong>No teletext</strong><small>It can be added later under Presentation › Teletext.</small></span></label>
                </div>
                <div id="swTextMore">
                  <h3>Its design</h3><div class="pack-choice" id="swLooks" role="group" aria-label="Designs">${t.looks.map(l => `<button type="button" class="pack-tile" data-sw-look="${l.id}"><img alt="" loading="lazy"><span><strong>${h(l.label)}</strong></span></button>`).join('')}</div>
                  <div class="sw-grid"><label>Name of the service <input id="swTextName" maxlength="20" value="${h(T.name)}" placeholder="${h(t.name)}"></label>
                    <label>What is in it <select id="swTextSet">${T.set ? '' : '<option value="">As it is now</option>'}${t.sets.map(s => `<option value="${s.id}"${s.id === T.set ? ' selected' : ''}>${h(s.label)}</option>`).join('')}</select></label></div>
                  <p class="sw-hint" id="swTextAbout"></p>
                  <div class="check-row" id="swTextParts"></div>
                  <div id="swTextPlace"><p>Weather for <strong id="swPlaceNow">${h((t.weather_location || {}).name)}</strong></p>
                    <div class="path-row"><input id="swPlace" placeholder="Another town or city, anywhere" aria-label="Look for a place"><button type="button" class="btn btn-ghost" id="swPlaceFind">Find</button></div><div id="swPlaceFound" role="status"></div></div>
                </div>`;
                const parts = () => (t.sets.find(s => s.id === T.set) || { sections: t.sections }).sections;
                W.textParts = () => parts().filter(s => !T.out.includes(s.id));
                const looks = () => box.querySelectorAll('[data-sw-look]').forEach(b => {
                    b.setAttribute('aria-pressed', b.dataset.swLook === T.look);
                    const q = new URLSearchParams({ look: b.dataset.swLook, header_text: T.name || '', channel: W.ch, ...(T.set ? { set: T.set } : {}) });
                    b.querySelector('img').src = `/api/teletext/service/try?${q}`;
                });
                const draw = () => {
                    $('#swTextMore').hidden = !T.on;
                    $('#swTextAbout').textContent = (t.sets.find(s => s.id === T.set) || {}).about || '';
                    $('#swTextParts').innerHTML = parts().filter(s => s.on).map(s => `<label class="check"><input type="checkbox" data-sw-part="${h(s.id)}"${T.out.includes(s.id) ? '' : ' checked'}> ${h(s.title || s.kind)}</label>`).join('');
                    $('#swTextParts').querySelectorAll('input').forEach(c => c.addEventListener('change', () => {
                        T.out = c.checked ? T.out.filter(x => x !== c.dataset.swPart) : [...T.out, c.dataset.swPart]; T.touched = true; place(); }));
                    place();
                };
                const place = () => { $('#swTextPlace').hidden = !W.textParts().some(s => s.kind === 'weather' && s.on); };
                box.querySelectorAll('[name="swText"]').forEach(r => r.addEventListener('change', () => { T.on = !!r.value; T.touched = true; draw(); }));
                box.querySelectorAll('[data-sw-look]').forEach(b => b.addEventListener('click', () => {
                    T.look = b.dataset.swLook; T.touched = true;
                    box.querySelectorAll('[data-sw-look]').forEach(o => o.setAttribute('aria-pressed', o === b)); }));
                $('#swTextName').addEventListener('change', (e) => { T.name = e.target.value.trim(); T.touched = true; looks(); });
                $('#swTextSet').addEventListener('change', (e) => { T.set = e.target.value; T.out = []; T.touched = true; draw(); looks(); });
                TeletextPanel.places($('#swPlace'), $('#swPlaceFind'), $('#swPlaceFound'), (p) => { T.place = p; T.touched = true; $('#swPlaceNow').textContent = p.name; });
                draw(); looks();
            },
            async save() {
                const T = W.text;
                if (!T.touched) return true;
                const r = await req('/api/teletext/service', 'POST', !T.on ? { enabled: false } : {
                    enabled: true, look: T.look, header_text: T.name || '', ...(T.set || T.out.length ? { sections: W.textParts() } : {}), ...(T.set ? { set: T.set } : {}),
                    ...(T.place ? { weather_location: T.place } : {}) });
                if (r.error) { say(r.error, true); return false; }
                T.set = ''; T.out = []; T.touched = false;
                return true;
            },
        },

        output: {
            title: 'The TV', icon: '🖥',
            async render(box) {
                const st = await req('/api/hdmi');
                const s = (st && st.settings) || {};
                W.hdmiBefore = { extra_args: s.extra_args || '', audio_device: s.audio_device || '' };
                W.soundBefore = null;
                const mode = ((s.extra_args || '').match(/--drm-mode=(\S+)/) || [])[1] || '';
                const modes = [['', 'Whatever the TV prefers'], ['1920x1080@50', '1080p, 50 Hz (best for UK / PAL material)'],
                               ['1920x1080@60', '1080p, 60 Hz'], ['1280x720@50', '720p, 50 Hz'], ['1280x720@60', '720p, 60 Hz']];
                if (mode && !modes.some(m => m[0] === mode)) modes.push([mode, mode]);
                const devs = (st && st.audio_devices) || [];
                box.innerHTML = `
                <h2>The TV this box is plugged into</h2>
                <p class="sw-hint">${st && st.status && st.status.mpv_installed === false
                    ? '<span class="bad">The player (mpv) is not installed. Run <code>bash install.sh</code> in the station’s folder, and it is put in.</span>'
                    : 'Most old material was made for 50 Hz; matching it gives the smoothest motion.'}</p>
                <div class="sw-grid">
                  <label>Picture <select id="swMode">${modes.map(m => `<option value="${h(m[0])}" ${m[0] === mode ? 'selected' : ''}>${h(m[1])}</option>`).join('')}</select></label>
                  <label>Sound <select id="swAudioDev">${devs.map(d => `<option value="${h(d.id)}" ${d.selected ? 'selected' : ''}>${h(d.label || d.id)}${d.connected === false ? ' (nothing plugged in)' : ''}</option>`).join('')
                      || `<option value="${h(s.audio_device || '')}">${h(s.audio_device || 'Default')}</option>`}</select></label>
                </div>
                <p><button type="button" class="btn btn-ghost btn-sm" id="swTestcard">Show the test card</button>
                   <button type="button" class="btn btn-ghost btn-sm" id="swReturn">Back to programmes</button></p>
                <p class="sw-hint">Can you see it and hear the tone on the TV? If not, try another picture setting. Saving restarts the picture for a few seconds.</p>`;
                W.soundBefore = $('#swAudioDev').value;
                $('#swTestcard').addEventListener('click', () => req('/api/control/action', 'POST', { action: 'testcard' }));
                $('#swReturn').addEventListener('click', () => req('/api/control/action', 'POST', { action: 'return' }));
            },
            async save() {
                const mode = $('#swMode').value;
                let args = (W.hdmiBefore.extra_args || '').replace(/\s*--drm-mode=\S+/, '').trim();
                if (mode) args = `--drm-mode=${mode}${args ? ' ' + args : ''}`;
                const patch = {};
                if (args !== W.hdmiBefore.extra_args) patch.extra_args = args;
                const dev = $('#swAudioDev').value;
                if (dev !== W.soundBefore) patch.audio_device = dev;
                if (Object.keys(patch).length) {
                    const r = await req('/api/hdmi/settings', 'POST', patch);
                    if (r.error) { say(r.error, true); return false; }
                }
                return true;
            },
        },

        extras: {
            title: 'Extras', icon: '➕', optional: true,
            async render(box) {
                const [en, tt, vo] = await Promise.all([req('/api/enrichment'), req('/api/teletext/config'), req('/api/voiceover/config')]);
                const c = (en && en.config) || {};
                const loc = tt.weather_location || {};
                const presets = tt.location_presets || [];
                const sg = vo.script_generation || {}, here = !!vo.local_writer?.on;
                box.innerHTML = `
                <h2>Extras — all optional</h2>
                <p class="sw-hint">Each one adds something; leave any blank to do without it.</p>
                <div class="sw-extra"><strong>🎞 Film and programme details</strong>
                  <small>Plot, year, rating and genre for the guide and the schedule's choices. Needs a free key from omdbapi.com.</small>
                  <input id="swOmdb" value="${h(c.omdb_api_key || '')}" placeholder="OMDb key" autocomplete="off"></div>
                <div class="sw-extra"><strong>💬 Subtitles</strong>
                  <small>Finds subtitles for anything without them. Needs a free key from opensubtitles.com.</small>
                  <input id="swSubs" value="${h(c.opensubtitles_api_key || '')}" placeholder="OpenSubtitles key" autocomplete="off"></div>
                <div class="sw-extra"><strong>☁️ Weather</strong>
                  <small>For the weather cards and teletext. Free, no key needed.</small>
                  <select id="swWx"><option value="">${h(loc.name || 'Choose a place')}</option>
                    ${presets.map((p, i) => `<option value="${i}">${h(p.name)}</option>`).join('')}
                    <option value="custom">Somewhere else…</option></select>
                  <span id="swWxCustom" hidden><input id="swWxName" placeholder="Place name"> <input id="swWxLat" placeholder="Latitude" size="8"> <input id="swWxLon" placeholder="Longitude" size="8"></span></div>
                <div class="sw-extra"><strong>🤖 Smarter announcements</strong>
                  <small>${here ? 'The AI model on this machine writes fresh lines. To use one on another computer instead, give its address.' : 'An AI model, such as Ollama on another computer, writes fresh lines. Leave blank to use the built-in phrases. A powerful machine can run its own: <strong>Presentation › Announcer › AI on this machine</strong>.'}</small>
                  <input id="swLlm" value="${h(sg.enabled && sg.prefer !== 'local' ? (sg.base_url || '') : '')}" placeholder="e.g. http://192.168.1.30:11434"></div>`;
                W.wxPresets = presets;
                $('#swWx').addEventListener('change', (e) => { $('#swWxCustom').hidden = e.target.value !== 'custom'; });
            },
            async save() {
                const r1 = await req('/api/enrichment/config', 'POST', {
                    omdb_api_key: $('#swOmdb').value.trim(), opensubtitles_api_key: $('#swSubs').value.trim(),
                    ...($('#swOmdb').value.trim() ? { online_lookup_enabled: true } : {}) });
                if (r1.error) { say(r1.error, true); return false; }
                const wx = $('#swWx').value;
                let loc = null;
                if (wx === 'custom') {
                    const lat = parseFloat($('#swWxLat').value), lon = parseFloat($('#swWxLon').value);
                    if ($('#swWxName').value.trim() && isFinite(lat) && isFinite(lon)) loc = { name: $('#swWxName').value.trim(), lat, lon };
                    else if ($('#swWxName').value.trim()) { say('Give the latitude and longitude too (any map site shows them).', true); return false; }
                } else if (wx !== '') loc = W.wxPresets[parseInt(wx, 10)];
                if (loc) {
                    const r2 = await req('/api/teletext/config', 'POST', { weather_location: loc });
                    if (r2.error) { say(r2.error, true); return false; }
                }
                const llm = $('#swLlm').value.trim();
                const vo = await req('/api/voiceover/config');
                const sg = Object.assign({}, vo.script_generation || {}, llm ? { enabled: true, base_url: llm, ...(vo.script_generation?.prefer === 'local' ? { prefer: 'main' } : {}) }
                    : vo.local_writer?.on ? {} : { enabled: false });
                await req('/api/voiceover/config', 'POST', { script_generation: sg });
                return true;
            },
        },

        security: {
            title: 'Password', icon: '🔒', optional: true,
            async render(box) {
                const st = await req('/api/auth/status');
                W.authOn = !!(st && st.enabled);
                box.innerHTML = `
                <h2>Lock the control panel? <small>(optional)</small></h2>
                <p class="sw-hint">Without a password, anyone on your home network can open this panel and change the station.
                   With one, the panel asks for it, and phone remotes are paired once with a code instead.
                   The TV’s own remote and this box itself never need it.</p>
                ${W.authOn ? '<p>✅ A password is already set. Change it any time under Station › Login &amp; security.</p>' : `
                <div class="sw-grid">
                  <label>Password <input id="swPw" type="password" autocomplete="new-password" placeholder="6 or more characters"></label>
                  <label>Again <input id="swPw2" type="password" autocomplete="new-password"></label>
                </div>
                <p class="sw-hint">Forgotten passwords are reset on the box itself: <code>venv/bin/python3 scripts/reset_password.py</code></p>`}`;
            },
            async save() {
                if (W.authOn) return true;
                const pw = $('#swPw').value;
                if (!pw) return 'skipped';
                if (pw !== $('#swPw2').value) { say('The two passwords do not match.', true); return false; }
                const r = await req('/api/auth/password', 'POST', { password: pw });
                if (r.error) { say(r.error, true); return false; }
                return true;
            },
        },

        week: {
            title: 'First week', icon: '🗓',
            async render(box) {
                const mine = W.ch === null ? {} : await req(`/api/channels/${W.ch}/first-week`);
                if (mine.new || mine.running || (W.mode === 'channel' && !mine.error)) return firstWeek(box, mine);
                const toDo = await stillToDo();
                box.innerHTML = `
                <h2>Build the first week</h2>
                <p>The station now fills a week of schedule from your library, in the style you chose.
                   It takes a minute or two; when it is ready it appears for you to look over, and <strong>Accept</strong> puts it on air.</p>
                <button type="button" class="btn btn-primary" id="swBuild">Build the week</button>
                <span class="sw-hint" id="swBuildMsg"></span>
                ${toDo || '<p>✅ Everything the station needs is in place.</p>'}
                <p class="sw-hint">After this, the tabs along the top hold every setting — the schedule, junctions, breaks, the announcer and more. <strong>Help</strong> explains each one.</p>`;
                $('#swBuild').addEventListener('click', async () => {
                    $('#swBuild').disabled = true;
                    $('#swBuildMsg').textContent = 'Building…';
                    const r = await req('/api/schedule/generate', 'POST', {});
                    $('#swBuildMsg').textContent = r.error ? r.error
                        : 'Started — it will pop up for review when ready. You can finish here meanwhile.';
                    $('#swBuild').disabled = !r.error;
                });
                goThere(box);
            },
            async save() { return true; },
        },
    };

    async function stillToDo() {
        const missing = ((await req('/api/setup')).checklist || []).filter(c => !c.ok);
        return missing.length ? `<h3>Still to do</h3><ul class="sw-missing">${missing.map(m =>
            `<li>${m.optional ? '○' : '⚠️'} <strong>${h(m.text)}</strong> — ${h(m.why)}
               <button type="button" class="btn-link" data-sw-goto="${h(m.step)}">Go there</button></li>`).join('')}</ul>` : '';
    }
    function goThere(box) {
        box.querySelectorAll('[data-sw-goto]').forEach(b => b.addEventListener('click', () => {
            const i = W.steps.indexOf(b.dataset.swGoto);
            if (i >= 0) show(i);
        }));
    }

    // --- the first week ----
    // A channel with nothing of its own: it is filled and put on the air here, with
    // nothing to press. All of it carries on if the page is left.
    async function firstWeek(box, st) {
        const url = `/api/channels/${W.ch}/first-week`, name = W.name || 'The channel';
        box.innerHTML = `<h2>Putting ${h(name)} on the air</h2><ul class="sw-air" id="swAir" role="status"></ul><div id="swOnAir"></div>`;
        const has = !st.new && !st.running;                       // brought back, or done a moment ago
        let asked = has;
        const line = (mark, text) => `<li>${mark} ${text}</li>`;
        const cap = (d) => (d ? d[0].toUpperCase() + d.slice(1) : '');
        while ($('#swAir') && W.node.contains(box) && box.querySelector('#swAir')) {
            if (st.error && st.running === undefined) { $('#swAir').innerHTML = line('⚠️', h(st.error)); return; }
            if (!st.running && !asked) {                         // whatever was put on when it was added, now the real thing
                asked = true;
                st = await req(url, 'POST', { build: true });
                continue;
            }
            const building = st.step === 'building', done = !st.running;
            $('#swAir').innerHTML = !(st.programmes || st.stand_ins) && done ? line('⚠️', `It did not work${st.error ? `: ${h(st.error)}` : ''}`) : has ? line('✅', `It has a week already: ${st.programmes} programmes over ${st.days} days. To build another, press Programming › Build.`) : line(st.stand_ins || building || done ? '✅' : '⏳', 'Test programmes and adverts, so there is something on straight away')
                + (building ? line('⏳', `Building the week${makesNews(W.pack) ? '' : ' from your library'}${st.current_day ? `: ${cap(st.current_day)}, day ${(st.done_days || 0) + 1} of 7` : ''}. This can take a few minutes, and carries on if you finish now.`)
                    : !done ? line('⏳', makesNews(W.pack) ? 'Then a week of its own news' : 'Then a week from your library')
                    : st.error ? line('⚠️', `The week could not be built: ${h(st.error)}. The test programmes stay on. Try again under Programming › Build.`)
                    : st.programmes ? line('✅', `A week ${makesNews(W.pack) ? 'of its own news' : 'from your library'}: ${st.programmes} programmes over ${st.days} days${st.stand_ins ? `, with a test programme in ${st.stand_ins === 1 ? 'one gap' : `${st.stand_ins} gaps`} there was nothing for` : ''}`)
                    : W.none ? line('○', 'You have no films or programmes yet, so the test ones play. When you have some, add the folder under <strong>Library › Sources</strong>, then press <strong>Programming › Build</strong>.')
                    : line('○', 'Nothing in the library was chosen for it, or nothing suits its hours, so it shows the test programmes. Choose folders under Library › Sources, then press Programming › Build.'));
            if (done) break;
            await new Promise(r => setTimeout(r, 1500));
            if (!W.node || !box.querySelector('#swAir')) return;   // gone on, or closed
            const next = await req(url);
            if (!next.error || next.running !== undefined) st = next;
        }
        if (!W.node || !box.querySelector('#swOnAir')) return;
        const n = st.now || {}, on = st.programmes || st.stand_ins;
        $('#swOnAir').innerHTML = !on ? `<h2>${h(name)} is not on the air yet</h2>
            <p>${/'ffmpeg'/.test(st.error || '') ? 'FFmpeg, which makes its pictures, is missing. On the station itself, run <code>bash install.sh</code> to put it in, then come back to this page.'
                : 'Put right what is said above, then come back to this page. Your answers are kept.'}</p>` : `<h2>✅ ${h(name)} is ready</h2>
            <p>${n.off ? `It is off the air just now, and opens at <strong>${h(n.opens)}</strong> ${n.day === 'today' ? 'today' : 'tomorrow'}.`
                : n.title ? `On now: <strong>${h(n.title)}</strong>, since ${h(n.since)}.` : ''}</p>
            <button type="button" class="btn btn-primary" id="swTune">📺 Put it on the TV now</button>
            <span class="sw-hint" id="swTuneMsg" role="status">The week is under Programming › Schedule, to change as you like.</span>
            ${W.mode === 'channel' ? '' : await stillToDo()}`;
        goThere(box);
        $('#swTune')?.addEventListener('click', async () => {
            const r = await req('/api/channels/switch', 'POST', { number: W.ch, rejoin: true });
            $('#swTuneMsg').textContent = r.error || 'It is on its way to the TV.';
        });
    }

    // --- media helpers ----------------------------------------------------
    // Internet TV: the one page is all there is to it.
    async function addFeed(name, number) {
        const internet = W.feed();
        if (!internet) return false;
        const r = await req('/api/channels', 'POST', { name, number, sources: [], internet });
        if (r.error) { say(r.error, true); return false; }
        W.ch = r.channel.number;
        W.steps = ['station'];
        return true;
    }

    async function pickKind(btn) {
        const kind = btn.dataset.swPick;
        const msg = btn.parentElement.querySelector('.sw-pick-msg');
        if (typeof pickFolder !== 'function') { msg.textContent = 'The folder picker did not load — reload the page.'; return; }
        const path = await pickFolder('/mnt');
        if (!path) return;
        msg.textContent = 'Looking…';
        const v = await req('/api/media-sources/validate-path', 'POST', { path });
        if (v.error && !v.valid) { msg.textContent = v.error; return; }
        if (!v.valid) { msg.textContent = v.error || 'That folder cannot be read.'; return; }
        const cfg = await req('/api/media-sources/config');
        const srcs = (cfg && cfg.sources) || [];
        const label = KINDS.find(k => k.type === kind).label;
        // A fresh install's example entry for this kind is reused rather than
        // left pointing at /path/to/your/… beside the real one.
        const example = srcs.find(s => typeOf(s) === kind && String(s.path || '').startsWith(PLACEHOLDER));
        let r;
        if (example) {
            r = await req(`/api/media-sources/${encodeURIComponent(example.name)}`, 'PUT', { ...example, path, enabled: true });
        } else {
            let name = label, n = 2;
            while (srcs.some(s => s.name === name)) name = `${label} ${n++}`;
            r = await req('/api/media-sources', 'POST', { name, path, type: kind, recursive: true, enabled: true });
        }
        if (r.error) { msg.textContent = r.error; return; }
        msg.textContent = v.file_count ? `✓ ${v.file_count} video files found` : '✓ Added (no video files in it yet)';
        if (typeof loadSources === 'function') loadSources();
        await STEPS.media.render($('#swBody'));
    }

    async function addNas() {
        const m = $('#swNasMsg');
        m.textContent = 'Connecting…';
        const r = await req('/api/nas-servers', 'POST', {
            name: $('#swNasName').value.trim(), host: $('#swNasHost').value.trim(), share: $('#swNasShare').value.trim(),
            auth: $('#swNasAuth').value, username: $('#swNasUser').value.trim(), password: $('#swNasPass').value });
        if (r.error) { m.textContent = r.error; return; }
        m.textContent = `✓ Connected at ${r.server && r.server.mount_point}. Now choose folders inside it below.`;
    }

    const makesNews = (pack) => ['pdnn', 'pdsn'].includes(pack);       // these fill their own day

    // What a new channel may show: W.lib is {source name: {on, only}}, where `only` is
    // null for all of the source or a list of its folders ('' is the files in none).
    async function renderChannelSources(box) {
        box.innerHTML = '<p class="sw-hint">Reading the library…</p>';
        const [cfg, line, pre] = await Promise.all([req('/api/media-sources/config'), req('/api/channels/lineup'), req('/api/presets')]);
        const no = String(W.ch), others = (line.channels || []).filter(c => String(c.number) !== no);
        const real = new Set(((cfg && cfg.sources) || []).filter(s => s.path && !String(s.path).startsWith(PLACEHOLDER)).map(s => s.name));
        const srcs = (line.sources || []).filter(s => real.has(s.name));
        const uses = (s, c) => ((s.channels || {})[String(c.number)] || {}).in_lineup;
        W.libSources = srcs;
        if (!W.lib || W.libFor !== no) { W.libFor = no; W.libOpen = {}; W.lib = {}; }
        for (const s of srcs.filter(s => !W.lib[s.name])) {         // all of them, or what was added to the library since
            const st = (s.channels || {})[no] || {}, kind = typeOf(s);
            const only = st.whole ? null : [...(st.folders || [])];
            // Its own new folder of adverts is empty: the loose ones too, or it has none.
            if (kind === 'advert' && only && s.root_count && !only.includes('')) only.push('');
            // Another station's idents and bumpers are not for this one.
            const theirs = ['ident', 'bumper'].includes(kind) && st.whole && others.some(c => !uses(s, c));
            W.lib[s.name] = { on: !!st.in_lineup && !theirs, only };
        }
        const mine = (line.channels || []).find(c => String(c.number) === no) || {}, name = mine.name || 'this channel';
        W.libOwn = mine.id || ''; W.libName = name;
        const kinds = ((pre.presets || []).find(p => p.id === W.preset && p.brand) || {}).kinds || [];
        const best = !kinds.length ? [] : srcs.filter(s => typeOf(s) === 'program').flatMap(s => {
            const hit = s.folders.filter(f => (f.tags || []).some(t => kinds.includes(t))).map(f => f.rel);
            return hit.filter(r => !hit.some(o => r.startsWith(o + '/'))).map(rel => ({ s, rel }));
        });
        box.innerHTML = `
            <h2>What may ${h(name)} show?</h2>
            <p class="sw-hint">${makesNews(W.pack) ? `${h(name)} makes its own programmes, so only the <strong>adverts</strong> matter here. Films and programmes can be left as they are: it has them only for special reports you choose yourself.`
                : srcs.length ? 'Tick the parts of the library this channel may use. <strong>Choose folders</strong> narrows one down to some of its folders. With nothing ticked it shows test programmes and adverts until you choose some.'
                : 'There is nothing in the library yet. Add your folders under Library › Sources afterwards; this channel will use all of them.'}</p>
            ${best.length ? `<div class="sw-best"><p><strong>These look right for ${h(name)}</strong><br>${best.slice(0, 12).map(b => h(b.rel.replace(/\//g, ' › '))).join('<br>')}${best.length > 12 ? `<br>and ${best.length - 12} more` : ''}</p>
                <button type="button" class="btn btn-ghost btn-sm" id="swBest">Use only these for programmes</button></div>` : ''}
            ${srcs.some(s => s.folders.length) ? '<label class="sw-find">Find a folder <input type="search" id="swFind" placeholder="e.g. cartoons" autocomplete="off"></label>' : ''}
            <div class="sw-sources" id="swSources"></div>`;
        $('#swBest')?.addEventListener('click', () => {
            for (const s of srcs.filter(s => typeOf(s) === 'program')) {
                const only = best.filter(b => b.s === s).map(b => b.rel);
                W.lib[s.name] = { on: !!only.length, only: only.length ? only : null };
                if (only.length) W.libOpen[s.name] = true;
            }
            drawSources();
        });
        $('#swFind')?.addEventListener('input', drawSources);
        drawSources();
    }

    function drawSources() {
        const box = $('#swSources'), want = ($('#swFind')?.value || '').trim().toLowerCase();
        const files = (s, rel) => s.folders.reduce((n, f) => n + (f.rel === rel || f.rel.startsWith(rel + '/') ? f.count : 0), 0);
        const plural = (n, one) => `${n} ${one}${n === 1 ? '' : 's'}`;
        const row = (s, rel, depth, label) => {
            const me = W.lib[s.name], only = me.on && me.only;
            const via = only && rel && only.some(o => o && rel.startsWith(o + '/'));
            const kids = rel ? s.folders.filter(f => f.rel.startsWith(rel + '/')) : [];
            const open = W.libOpen[s.name + '|' + rel];
            const below = only && !via && !only.includes(rel) && !open ? kids.filter(k => only.includes(k.rel)).length : 0;
            return `<div class="sw-folder" style="--in:${depth}">
                ${kids.length && !want ? `<button type="button" class="btn btn-ghost btn-sm" data-sw-open="${h(s.name + '|' + rel)}" aria-expanded="${!!open}" aria-label="Folders inside ${h(rel)}">${open ? '▾' : '▸'}</button>` : '<span class="sw-gap"></span>'}
                <label class="check"><input type="checkbox" data-sw-folder="${h(rel)}" data-sw-of="${h(s.name)}" ${via || (only && only.includes(rel)) ? 'checked' : ''} ${via ? 'disabled' : ''}>
                ${label} <small>${plural(rel ? files(s, rel) : s.root_count, 'file')}${below ? ` · ${below} ticked inside` : ''}</small></label></div>`;
        };
        const key = (f) => f.rel.replace(/\//g, '\u0001');
        const inside = (s) => {
            const all = [...s.folders].sort((a, b) => (key(a) < key(b) ? -1 : 1));
            if (want) {
                const hit = all.filter(f => f.rel.split('/').pop().toLowerCase().includes(want));
                return hit.slice(0, 40).map(f => row(s, f.rel, 0, h(f.rel.replace(/\//g, ' › ')))).join('')
                    + (hit.length > 40 ? `<p class="sw-hint">and ${hit.length - 40} more: type a little more of the name.</p>` : '');
            }
            return (s.root_count ? row(s, '', 0, '<em>the loose files, in no folder</em>') : '')
                + all.filter(f => f.rel.split('/').every((_, i, p) => !i || W.libOpen[s.name + '|' + p.slice(0, i).join('/')]))
                    .map(f => row(s, f.rel, f.rel.split('/').length - 1, h(f.rel.split('/').pop()))).join('');
        };
        const source = (s) => {
            const me = W.lib[s.name], some = me.on && me.only, last = (r) => r.split('/').pop(),
                called = (r) => (r === W.libOwn ? `${W.libName}’s own` : !r ? 'the loose files'
                    : me.only.filter(o => last(o) === last(r)).length > 1 ? r.replace(/\//g, ' › ') : last(r)), open = want || W.libOpen[s.name], list = open && s.folders.length ? inside(s) : '';
            if (want && !list) return '';
            return `<div class="sw-source"><label class="check"><input type="checkbox" data-sw-src="${h(s.name)}" ${me.on ? 'checked' : ''}> ${h(s.name)}
                <small>${!me.on ? 'not used' : some ? `only ${me.only.map(called).slice(0, 4).map(h).join(', ')}${me.only.length > 4 ? ` and ${me.only.length - 4} more` : ''}` : `all of it, ${plural(s.file_count, 'file')}`}</small></label>
                ${s.folders.length && !want ? `<button type="button" class="btn btn-ghost btn-sm" data-sw-open="${h(s.name)}" aria-expanded="${!!open}">${open ? 'Close' : 'Choose folders'}</button>` : ''}
                ${some && !want ? `<button type="button" class="btn-link" data-sw-all="${h(s.name)}">Use all of it</button>` : ''}
                ${list ? `<div class="sw-folders">${list}</div>` : ''}</div>`;
        };
        const group = (title, mine, note) => { const t = mine.map(source).join(''); return t ? `<div><strong>${title}</strong>${note && !want ? `<p class="sw-hint">${note}</p>` : ''}${t}</div>` : ''; };
        const own = (k) => (!W.pack || !['ident', 'bumper'].includes(k.type) ? '' : k.type === 'ident'
            ? `${h(W.libName)} has idents of its own, made for you. There is nothing to choose here.`
            : `${h(W.libName)} has break bumpers of its own, made for you. There is nothing to choose here.`);
        box.innerHTML = KINDS.map(k => group(`${k.icon} ${k.label}`, W.libSources.filter(s => typeOf(s) === k.type), own(k))).join('')
            + group('Other', W.libSources.filter(s => !KINDS.some(k => k.type === typeOf(s))))
            || (want ? '<p class="sw-hint">No folder is called that.</p>' : '');
        const again = (sel) => { drawSources(); box.querySelector(sel)?.focus(); };
        const at = (attr, v) => `[${attr}="${CSS.escape(v)}"]`;
        box.querySelectorAll('[data-sw-open]').forEach(b => b.addEventListener('click', () => {
            W.libOpen[b.dataset.swOpen] = !W.libOpen[b.dataset.swOpen]; again(at('data-sw-open', b.dataset.swOpen)); }));
        box.querySelectorAll('[data-sw-all]').forEach(b => b.addEventListener('click', () => {
            W.lib[b.dataset.swAll] = { on: true, only: null }; again(at('data-sw-src', b.dataset.swAll)); }));
        box.querySelectorAll('[data-sw-src]').forEach(c => c.addEventListener('change', () => {
            const me = W.lib[c.dataset.swSrc]; me.on = c.checked;
            if (me.on && me.only && !me.only.length) me.only = null;
            again(at('data-sw-src', c.dataset.swSrc)); }));
        box.querySelectorAll('[data-sw-folder]').forEach(c => c.addEventListener('change', () => {
            const me = W.lib[c.dataset.swOf], rel = c.dataset.swFolder;
            const had = me.on && me.only ? me.only : [];
            // A folder takes in everything inside it.
            me.only = c.checked ? [...had.filter(o => !rel || !o.startsWith(rel + '/')), rel] : had.filter(o => o !== rel);
            me.on = me.only.length > 0;
            again(at('data-sw-of', c.dataset.swOf) + at('data-sw-folder', rel)); }));
    }

    async function saveChannelSources() {
        if (!(W.libSources || []).length) return true;                  // nothing in the library yet
        const on = W.libSources.filter(s => W.lib[s.name].on);
        const folders = Object.fromEntries(on.filter(s => W.lib[s.name].only).map(s => [s.name, [...W.lib[s.name].only].sort()]));
        const r = await req(`/api/channels/${W.ch}`, 'POST', { sources: on.map(s => s.name), folders });
        if (r.error) { say(r.error, true); return false; }
        return true;
    }

    // --- the frame --------------------------------------------------------
    function stepTitle(id) { const t = STEPS[id].title; return typeof t === 'function' ? t(W) : t; }

    function build() {
        W.node?.remove();
        const node = document.createElement('div');
        node.id = 'setupWiz';
        node.className = 'sw-overlay';
        node.innerHTML = `
          <div class="sw-frame" role="dialog" aria-modal="true" aria-label="Setup">
            <nav class="sw-nav"><div class="sw-brand">📺 ${W.mode === 'channel' ? 'New channel' : 'Setup'}</div>
              <ol>${W.steps.map((id, i) => `<li data-sw-step="${i}">${STEPS[id].icon} ${h(stepTitle(id))}</li>`).join('')}</ol>
              <button type="button" class="btn-link" id="swLater">${W.mode === 'channel' ? 'Cancel' : 'Finish later'}</button></nav>
            <section class="sw-main"><div id="swBody" class="sw-body"></div>
              <footer class="sw-foot"><span id="swMsg" class="sw-msg"></span>
                <button type="button" class="btn btn-ghost" id="swBack">Back</button>
                <button type="button" class="btn btn-ghost" id="swSkip" hidden>Skip</button>
                <button type="button" class="btn btn-primary" id="swNext">Next</button></footer></section>
          </div>`;
        document.body.appendChild(node);
        W.node = node;
        $('#swBack').addEventListener('click', () => show(W.at - 1));
        $('#swNext').addEventListener('click', next);
        $('#swSkip').addEventListener('click', () => advance('skipped'));
        $('#swLater').addEventListener('click', close);
        node.querySelectorAll('[data-sw-step]').forEach(li => li.addEventListener('click', () => {
            const i = parseInt(li.dataset.swStep, 10);
            if (i <= W.furthest) show(i);
        }));
    }

    async function show(i) {
        W.at = Math.max(0, Math.min(i, W.steps.length - 1));
        W.furthest = Math.max(W.furthest || 0, W.at);
        const id = W.steps[W.at];
        W.node.querySelectorAll('[data-sw-step]').forEach((li, n) => {
            li.classList.toggle('on', n === W.at);
            // What is remembered is the box's own setup: a new channel's steps are done once they are behind it.
            li.classList.toggle('done', W.mode === 'channel' ? n < W.furthest : !!(W.state && W.state.steps && W.state.steps[W.steps[n]]));
            li.classList.toggle('reach', n <= W.furthest);
        });
        say('');
        $('#swBack').hidden = W.at === 0;
        $('#swSkip').hidden = !STEPS[id].optional;
        $('#swNext').textContent = W.at === W.steps.length - 1 ? 'Finish' : 'Next';
        $('#swNext').disabled = false;
        const box = $('#swBody');
        box.innerHTML = '<p class="sw-hint">Loading…</p>';
        try { await STEPS[id].render(box); } catch (e) { box.innerHTML = `<p class="bad">This step could not load: ${h(e.message)}</p>`; }
        box.scrollTop = 0;
    }

    async function next() {
        const id = W.steps[W.at];
        $('#swNext').disabled = true;
        say('Saving…');
        let ok;
        try { ok = await STEPS[id].save(); } catch (e) { if (W.node) say(e.message, true); ok = false; }
        if (!W.node) return;                                    // closed while it worked
        $('#swNext').disabled = false;
        if (!ok) return;
        if (ok !== true) say('');
        await advance(ok === 'skipped' ? 'skipped' : 'done');
    }

    async function advance(how) {
        const id = W.steps[W.at];
        if (W.mode !== 'channel') W.state = await req('/api/setup/step', 'POST', { step: id, how });
        if (W.at >= W.steps.length - 1) return finish();
        show(W.at + 1);
    }

    async function finish() {
        if (W.mode !== 'channel') await req('/api/setup/finish', 'POST');
        const ch = W.ch;
        if (W.mode === 'channel' && ch !== null) {
            try { localStorage.setItem('tvstation.editingChannel', String(ch)); } catch (e) { /* not fatal */ }
        }
        close();
        if (typeof toast === 'function') toast(W.mode === 'channel' ? 'Channel set up' : 'Setup finished — welcome to your station', 'ok');
        // The tabs were drawn before any of this; a reload shows the new
        // names, sources and channel everywhere at once.
        setTimeout(() => location.reload(), 900);
        return ch;
    }

    function close() {
        W.node?.remove();
        W.node = null;
        if (W.mode === 'first') {
            try { sessionStorage.setItem('tvstation.setupLater', '1'); } catch (e) { /* not fatal */ }
            showBanner();
        }
    }

    async function currentChannel() {
        const chs = await req('/api/channels');
        const list = (chs && chs.channels) || [];
        const n = (typeof editingChannel !== 'undefined' && editingChannel !== null) ? editingChannel : chs.current;
        return (list.find(c => c.number === n) || list.find(c => c.default) || list[0] || {}).number ?? null;
    }

    // mode: 'first' (fresh install), 'review' (Run setup again), 'channel' (Add channel)
    async function openSetupWizard(opts = {}) {
        // Nothing carried over from the channel before: its style, pack, name or folders.
        for (const k of ['pack', 'packOn', 'preset', 'lib', 'libFor', 'libSources', 'again', 'number', 'feed', 'readFeed', 'loaded', 'text', 'textFor']) delete W[k];
        W.name = '';
        W.mode = opts.mode || 'first';
        W.furthest = 0;
        W.state = await req('/api/setup');
        W.ch = W.mode === 'channel' ? null : await currentChannel();
        W.steps = W.mode === 'channel'
            ? ['station', 'media', 'look', 'text', 'week']
            : (W.state.order || []).map(s => s.id).filter(id => STEPS[id]);
        build();
        let start = 0;
        if (W.mode === 'first' && W.state.steps) {
            start = W.steps.findIndex(id => !W.state.steps[id]);
            if (start < 0) start = W.steps.length - 1;
            W.furthest = start;
        }
        if (W.mode === 'review') W.furthest = W.steps.length - 1;
        show(start);
    }
    window.openSetupWizard = openSetupWizard;

    function showBanner() {
        if (document.getElementById('setupBanner')) return;
        const b = document.createElement('div');
        b.id = 'setupBanner';
        b.className = 'sw-banner';
        b.innerHTML = '📺 Setup isn’t finished yet. <button type="button" class="btn btn-primary btn-sm">Carry on with setup</button>';
        b.querySelector('button').addEventListener('click', () => { b.remove(); openSetupWizard({ mode: 'first' }); });
        document.body.prepend(b);
    }

    document.addEventListener('DOMContentLoaded', async () => {
        if (location.pathname !== '/') return;
        const st = await req('/api/setup');
        if (!st || st.error || st.complete) return;
        let later = false;
        try { later = sessionStorage.getItem('tvstation.setupLater') === '1'; } catch (e) { /* not fatal */ }
        if (later) showBanner(); else openSetupWizard({ mode: 'first' });
    });
})();
