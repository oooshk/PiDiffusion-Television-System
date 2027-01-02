/* The look the setup wizard has, for the rest of the panel (2 January 2027).

   Guided.window(node, {...})  a window with its steps down the side, as for a sequence.
   Guided.sections(panel)      a page of several cards shows them one at a time, with a menu of them
                               beside it. A card is brought up as it always was, by taking `collapsed`
                               off it, so nothing else in the panel need know.
   Loaded after script.js and before DOMContentLoaded. */
window.Guided = (() => {
    'use strict';

    // ---------------------------------------------------------------- a window of steps
    function guidedWindow(node, { save, dirty, shown, unfinished }) {
        document.body.append(node);                         // above everything, whichever page it was written in
        const panes = [...node.querySelectorAll('[data-pane]')], list = node.querySelector('.sw-nav ol');
        const button = (name) => node.querySelector(`[data-guide="${name}"]`), message = node.querySelector('.sw-msg');
        let at = 0, back = null;
        list.innerHTML = panes.map((p, i) => `<li class="reach"><button type="button" data-at="${i}">${p.dataset.icon} ${p.dataset.pane}</button></li>`).join('');

        const say = (text, bad) => { message.textContent = text || ''; message.classList.toggle('bad', !!bad); };
        function show(i) {
            at = Math.max(0, Math.min(i, panes.length - 1));
            panes.forEach((p, n) => { p.hidden = n !== at; });
            [...list.children].forEach((li, n) => {
                li.classList.toggle('on', n === at);
                li.firstElementChild.toggleAttribute('aria-current', n === at);
            });
            const last = at === panes.length - 1;
            button('back').hidden = at === 0;
            button('next').textContent = last ? 'Save' : 'Next';
            button('save').hidden = last || !node.dataset.editing;      // one that exists can be saved from anywhere
            node.querySelector('.sw-body').scrollTop = 0;
            say('');
            if (shown) shown(at);
        }
        function close(sure) {
            if (!sure && dirty() && !confirm('Close without saving what you changed?')) return;
            node.hidden = true;
            if (back && back.isConnected) back.focus();
        }
        async function keep(b) {
            b.disabled = true;
            say('Saving…');
            const r = await save();                          // true, or {at, why}
            b.disabled = false;
            if (r === true) { close(true); return; }
            show(r.at ?? at);
            say(r.why, true);
        }
        node.addEventListener('click', (e) => {
            const b = e.target.closest('[data-guide], [data-at]');
            if (!b) { if (e.target === node) close(); return; }
            const on = b.dataset.at ? +b.dataset.at : b.dataset.guide === 'next' ? at + 1 : at;
            const why = on > at && at < panes.length - 1 && unfinished && unfinished(at);
            if (why) say(why, true);
            else if (b.dataset.at) show(on);
            else if (b.dataset.guide === 'close') close();
            else if (b.dataset.guide === 'back') show(at - 1);
            else if (b.dataset.guide === 'save' || at === panes.length - 1) keep(b);
            else show(at + 1);
        });
        node.addEventListener('keydown', (e) => {
            if (e.key === 'Escape') { e.stopPropagation(); close(); }
            if (e.key !== 'Tab') return;                     // stay in the window
            const all = [...node.querySelectorAll('button, input, select, textarea, summary, a[href]')].filter(x => !x.disabled && x.offsetParent);
            const edge = e.shiftKey ? all[0] : all[all.length - 1];
            if (document.activeElement === edge) { e.preventDefault(); (e.shiftKey ? all[all.length - 1] : all[0]).focus(); }
        });
        return {
            open(title, editing, pane = 0) {
                back = document.activeElement;
                node.querySelector('.sw-brand').textContent = title;
                node.dataset.editing = editing ? '1' : '';
                node.hidden = false;
                show(pane);
                list.children[at].firstElementChild.focus({ preventScroll: true });
            },
            close, show, say,
        };
    }

    // ---------------------------------------------------------------- a page of sections
    const ICONS = {
        'Quick Buttons': '🎛', 'Cut to…': '✂️', 'Subtitles': '💬', 'Said on air': '🗣', 'Prepared for tomorrow': '🌙', 'Ready in time?': '⏱',
        'Station preset': '📺', 'Theme': '🎯', 'Broadcast day': '🕘', 'Dayparts': '🌤', 'Rules': '📋',
        'Recurring Programmes': '🔁', 'Series Scheduling': '🎞', 'Seasonal content': '🎄', 'Special days': '🎉',
        'Voice-over': '🎙', 'Presenter shift rota': '👥', 'Prepared in advance': '🌙', 'AI on this machine': '🤖', 'AI-written scripts': '✍️',
        'Ready-made branding': '🎨', 'Identity': '🪪', 'On-screen logo': '🔖', '“Coming up next” banner': '➡️', 'Picture look': '📺', 'Scrambled channel': '📡', 'Listings times': '🕐',
        'Your designs': '🗂', 'Design studio': '🖌', 'Animated trailers': '🎞', 'All sources': '📁', 'What each channel draws from': '📺', 'Network drives': '🖧',
        'Downloader': '⬇️', 'Wish list': '⭐', 'Search YouTube': '🔍', 'Staged downloads': '📥', 'Channels': '📺', 'Changing channel': '🔀', 'Copy settings between channels': '📋',
        'Picture output: HDMI or composite': '🔌', 'Sound output': '🔊', 'HDMI display': '🖥', 'Playout safety': '🛟', 'Guide & catch-up': '📖', 'Tape mode': '📼',
        'Phone remote': '📱', 'Paired phones': '🔗', 'HDMI-CEC': '📺', 'Local remote': '🎮', 'Push buttons': '🔘', 'System': '⚙️', 'Settings backup & restore': '💾', 'Storage': '🗄',
        'Password': '🔒', 'Authenticator app': '🔑', 'Review everything made for this channel': '👀',
        'Recent playout events': '📜', 'Advert minutes per hour': '📊', 'Rule violations': '⚠️', 'Enrichment': '✨', 'Still missing': '❔', 'Classify library now': '🏷',
        'Playable formats': '🎥', 'Leader trimming': '✂️', 'Adverts and clocks inside recordings': '🕰', 'Online lookups': '🌐', 'Recent enrichment actions': '📜',
    };
    const KEPT = 'tvstation.section.';

    function name(card) {
        const h = card.querySelector(':scope > h2, :scope > .panel-head h2, :scope > .panel-head h3');
        if (!h) return '';
        const copy = h.cloneNode(true);
        copy.querySelectorAll('small, .collapsy-caret, .hint-inline, .card-state, .muted, button').forEach(x => x.remove());
        return copy.textContent.replace(/^[^\p{L}“]+/u, '').replace(/\s*\(.*\)\s*$/, '').trim();
    }

    function sections(panel) {
        const cards = () => [...panel.querySelectorAll(':scope > .card')].filter(c => c.style.display !== 'none' && !c.hidden && name(c));
        if (panel.dataset.sections) return;
        if (cards().length < 2) {                    // the page is the section: always open
            panel.dataset.single = '1';
            panel.sectionsOpen = () => cards().forEach(c => c.classList.remove('collapsed'));
            panel.sectionsOpen();
            return;
        }
        panel.dataset.sections = '1';
        const nav = document.createElement('nav');
        nav.className = 'secs';
        nav.setAttribute('aria-label', 'On this page');
        panel.prepend(nav);
        let now = null, drawn = '', quiet = false;

        function pick(card, kept = true) {
            quiet = true;
            now = card;
            cards().forEach(c => c.classList.toggle('collapsed', c !== card));
            quiet = false;
            watch.takeRecords();
            if (kept) try { sessionStorage.setItem(KEPT + panel.dataset.panel, name(card)); } catch (e) { /* private window */ }
            draw();
        }
        function draw() {
            const all = cards(), html = all.map((c, i) => {
                const n = name(c);
                return `<button type="button" data-sec="${i}"${c === now ? ' aria-current="true"' : ''}>${ICONS[n] ? `<span aria-hidden="true">${ICONS[n]}</span> ` : ''}${esc(n)}</button>`;
            }).join('');
            if (html !== drawn) { drawn = html; nav.innerHTML = html; }
        }
        nav.addEventListener('click', (e) => {
            const b = e.target.closest('[data-sec]');
            if (!b) return;
            const i = +b.dataset.sec;
            pick(cards()[i]);
            nav.children[i].focus({ preventScroll: true });
            if (nav.getBoundingClientRect().top < 0) panel.scrollIntoView({ block: 'start' });
        });
        const watch = new MutationObserver((seen) => {
            if (quiet) return;
            const all = cards();
            // Something elsewhere has opened one: that is the one to show.
            const opened = seen.map(m => m.target).find(c => c !== now && c.parentElement === panel && all.includes(c) && !c.classList.contains('collapsed'));
            if (opened) pick(opened);
            else if (!all.includes(now)) pick(all[0], false);
            else draw();
        });
        panel.sectionsOpen = () => {
            let was = '';
            try { was = sessionStorage.getItem(KEPT + panel.dataset.panel) || ''; } catch (e) { /* private window */ }
            pick(cards().find(c => name(c) === was) || cards()[0], false);
        };
        panel.sectionsOpen();
        watch.observe(panel, { childList: true });
        const each = () => panel.querySelectorAll(':scope > .card').forEach(c => { if (!c.dataset.secsWatched) { c.dataset.secsWatched = '1'; watch.observe(c, { attributes: true, attributeFilter: ['class', 'style', 'hidden'] }); } });
        each();
        new MutationObserver(each).observe(panel, { childList: true });
    }
    return { window: guidedWindow, sections };
})();

document.addEventListener('DOMContentLoaded', () => document.querySelectorAll('.panel').forEach(Guided.sections));
