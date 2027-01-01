/* The controls for how an announcer sounds (voice_style.py): a manner to start
   from, then pitch, jumpiness and echo. Used by Presentation › Announcer and by
   the add-a-channel page. */
window.VoiceStyle = (() => {
    const BARS = [
        { k: 'pitch', label: 'Pitch', min: -8, max: 8, step: 0.5, say: (v) => (v ? `${Math.abs(v)} ${v > 0 ? 'higher' : 'lower'}` : 'as it is') },
        { k: 'jumpy', label: 'Jumpiness', min: 0, max: 10, step: 1, say: (v) => (v ? `${v} of 10` : 'none') },
        { k: 'echo', label: 'Echo', min: 0, max: 10, step: 1, say: (v) => (v ? `${v} of 10` : 'none') },
    ];
    const val = (style, k) => Number((style || {})[k]) || 0;
    const same = (a, b) => BARS.every(({ k }) => val(a, k) === val(b, k));

    /* Fill `node`; `changed(style)` is called with the new one each time. */
    function draw(node, manners, style, changed) {
        const list = manners || [];
        node.classList.add('vstyle');
        node.innerHTML = `<label>Manner <select>${list.map((m, i) => `<option value="${i}">${m.label}</option>`).join('')}<option value="own">My own mix</option></select></label>`
            + BARS.map(b => `<label>${b.label} <output></output><input type="range" data-k="${b.k}" min="${b.min}" max="${b.max}" step="${b.step}"></label>`).join('');
        const sel = node.querySelector('select'), bars = [...node.querySelectorAll('input')];
        let now = { ...(style || {}) };
        const show = () => {
            bars.forEach((el, i) => { el.value = val(now, el.dataset.k); el.previousElementSibling.textContent = BARS[i].say(val(now, el.dataset.k)); });
            const at = list.findIndex(m => same(m.style, now));
            sel.value = at < 0 ? 'own' : String(at);
        };
        sel.addEventListener('change', () => {
            if (sel.value === 'own') return;                 // the bars are how to change it
            now = { ...list[+sel.value].style };
            show(); changed(now);
        });
        bars.forEach(el => el.addEventListener('input', () => { now = { ...now, [el.dataset.k]: +el.value }; show(); changed(now); }));
        show();
    }
    return { draw };
})();
