/* A channel's teletext, to read and press the buttons of, without touching what
   is on the television. Used by Presentation › Teletext and by /teletext.

   TeletextViewer(node, { channel: () => number or null }) fills `node` and
   returns { go(page), start(), stop(), reload() }. */
window.TeletextViewer = (node, opts = {}) => {
    const COLOURS = ['red', 'green', 'yellow', 'blue'], SPIN = 90, MOST = 60;
    const state = { page: 100, part: 1, parts: 1, links: {}, typed: '', reveal: false, tour: null, on: false };
    const cfg = { scan: true, hold: 10, carousel: null };
    let spin = null, fresh = null, ask = 0;

    node.classList.add('ttv');
    node.innerHTML = `
        <div class="ttv-off" role="status" hidden></div>
        <div class="ttv-screen"><img alt="Teletext page 100"><div class="ttv-scan" aria-hidden="true"></div></div>
        <div class="ttv-controls">
          <div class="ttv-keys" role="group" aria-label="Page number">${[1, 2, 3, 4, 5, 6, 7, 8, 9, 0].map(n => `<button type="button" data-n="${n}">${n}</button>`).join('')}</div>
          <div><div class="ttv-page" aria-live="polite">100</div><div class="ttv-title"></div>
            <div class="ttv-part"><button type="button" data-part="-1" aria-label="Previous part">‹</button><span>1/1</span><button type="button" data-part="1" aria-label="Next part">›</button></div></div>
          <div class="ttv-colours" role="group" aria-label="Coloured buttons">${COLOURS.map(c => `<button type="button" data-c="${c}">${c.toUpperCase()}</button>`).join('')}</div>
          <button type="button" data-reveal title="Show or hide what the page is hiding: the answers to jokes and quizzes">REVEAL</button>
        </div>`;
    const q = (s) => node.querySelector(s);
    const img = q('img'), scan = q('.ttv-scan');
    const url = (path) => {
        const ch = opts.channel ? opts.channel() : null;
        return ch === null || ch === undefined ? path : `${path}${path.includes('?') ? '&' : '?'}channel=${encodeURIComponent(ch)}`;
    };
    const get = async (path) => { const r = await fetch(url(path), { cache: 'no-store' }); return r.ok ? r.json() : null; };

    const draw = () => { img.src = url(`/api/teletext/${state.page}?subpage=${state.part}&reveal=${state.reveal ? 1 : 0}&t=${Date.now()}`); };
    const showPart = () => {
        q('.ttv-part span').textContent = `${state.part}/${state.parts}`;
        node.querySelectorAll('[data-part]').forEach(b => { b.disabled = state.parts < 2; });
    };

    async function info() {
        const mine = ++ask, page = state.page;
        let d = null;
        try { d = await get(`/api/teletext/${page}/info?subpage=${state.part}`); } catch (e) { /* the next look will do */ }
        if (mine !== ask) return;                       // gone to another page meanwhile
        state.parts = (d && d.total_subpages) || 1;
        state.links = (d && d.fastext) || { red: 100 };
        const words = (d && d.fastext_labels) || {};
        img.alt = `Teletext page ${page}: ${(d && d.title) || 'there is no such page'}`;
        q('.ttv-title').textContent = (d && d.title) || '';
        showPart();
        COLOURS.forEach(c => {
            const b = q(`[data-c="${c}"]`);
            b.disabled = !state.links[c];
            b.textContent = words[c] || (state.links[c] ? String(state.links[c]) : c.toUpperCase());
        });
    }

    function show() {
        q('.ttv-page').textContent = state.page;
        img.alt = `Teletext page ${state.page}`;
        state.links = {}; state.parts = 1;               // the last page's buttons are not this one's
        COLOURS.forEach(c => { q(`[data-c="${c}"]`).disabled = true; });
        draw(); info(); roll();
    }

    /* The carousel: a number that is not a page but a tour of some. */
    async function tourOn() {
        const t = state.tour;
        for (let i = 0; t && i < t.pages.length; i++) {
            t.at = (t.at + 1) % t.pages.length;
            if (await get(`/api/teletext/${t.pages[t.at]}/info`)) {
                if (state.tour !== t) return true;
                state.page = t.pages[t.at]; state.part = 1; show();
                return true;
            }
        }
        return false;
    }

    async function go(page) {
        state.tour = null;
        if (cfg.carousel && page === cfg.carousel[0]) {
            const [, first, last] = cfg.carousel, pages = [];
            for (let n = first; n <= last && pages.length < MOST; n++) pages.push(n);
            state.tour = { pages, at: -1 };
            if (await tourOn()) return;
            state.tour = null;
        }
        state.page = page; state.part = 1;
        show();
    }

    function turn(by) {
        state.part = (state.part - 1 + by + state.parts) % state.parts + 1;
        draw(); showPart(); roll();
    }

    /* The number at the top goes round as an old set's did, and each time it
       comes back a page in several parts turns over. */
    function roll() {
        clearInterval(spin);
        scan.hidden = !cfg.scan;
        scan.style.display = cfg.scan ? '' : 'none';
        const screenH = q('.ttv-screen').clientHeight, turnAt = Math.max(4, Math.round(cfg.hold * 1000 / SPIN));
        const classic = scan.classList.contains('classic');
        scan.style.fontSize = `${screenH * (classic ? 0.033 : 38 / 720)}px`;
        scan.style.letterSpacing = classic ? '' : `${screenH * 0.8 / 720}px`;
        scan.textContent = state.page;
        let n = 0;
        if (!state.on) return;
        spin = setInterval(() => {
            if (++n < turnAt) { scan.textContent = 100 + (state.page - 100 + n) % 800; return; }
            n = 0; scan.textContent = state.page;
            if (state.tour && state.part >= state.parts) tourOn().then(ok => { if (!ok) state.tour = null; });
            else if (state.parts > 1) turn(1);
        }, SPIN);
    }

    const type = (d) => {
        state.typed = (state.typed + d).slice(-3);
        q('.ttv-page').textContent = state.typed.padEnd(3, '-');
        if (state.typed.length < 3) return;
        const page = +state.typed;
        state.typed = '';
        if (page < 100 || page > 899) { q('.ttv-page').textContent = state.page; return; }
        go(page);
    };
    const reveal = () => { state.reveal = !state.reveal; q('[data-reveal]').classList.toggle('on', state.reveal); draw(); };

    node.addEventListener('click', (e) => {
        const b = e.target.closest('button');
        if (!b) return;
        if (b.dataset.n) type(b.dataset.n);
        else if (b.dataset.c && state.links[b.dataset.c]) go(state.links[b.dataset.c]);
        else if (b.dataset.part) turn(+b.dataset.part);
        else if ('reveal' in b.dataset) reveal();
    });
    document.addEventListener('keydown', (e) => {
        if (!state.on || e.metaKey || e.ctrlKey || e.altKey || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName) || document.querySelector('.modal-overlay, .sw-overlay')) return;
        const k = e.key.toLowerCase(), c = { r: 'red', g: 'green', y: 'yellow', b: 'blue' }[k];
        if (k >= '0' && k <= '9') type(k);
        else if (c) { if (state.links[c]) go(state.links[c]); }
        else if (e.key === 'ArrowLeft' && state.parts > 1) turn(-1);
        else if (e.key === 'ArrowRight' && state.parts > 1) turn(1);
        else if (k === 'i') go(100);
        else if (k === 'v') reveal();
    });
    window.addEventListener('resize', () => { if (state.on) roll(); });

    async function reload() {
        try {
            const c = await get('/api/teletext/config') || {};
            cfg.scan = c.page_scan !== false;
            cfg.hold = Math.max(2, +c.subpage_dwell_seconds || 10);
            cfg.carousel = c.carousel || null;
            scan.classList.toggle('classic', c.look_now === 'classic');
            const off = q('.ttv-off');
            off.hidden = c.enabled !== false;
            off.textContent = 'This channel has no teletext service, so the Text button does nothing on it.';
        } catch (e) { /* as it was */ }
        show();
    }
    function stop() { state.on = false; clearInterval(spin); clearInterval(fresh); }
    function start() { stop(); state.on = true; fresh = setInterval(draw, 4000); reload(); }   // the clock, and whatever is on now
    return { go, start, stop, reload };
};
