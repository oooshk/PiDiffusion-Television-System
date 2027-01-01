/* Which playback keys a handset shows. The phone remote (/remote) and the
   control room's sidebar both draw from this, so there is one answer to "what
   can be pressed now" and one Play key, never one per kind of player.

   m is /api/control/mode. m.transport is what is playing that can be paused:
   'catchup', 'clip', 'tape' or nothing. It is asked instead of the tape-mode
   switch, so a tape still playing when the switch goes off keeps its keys. */
function transportView(m) {
    const guide = !!m.epg, shelf = !!m.tapes;
    const kind = (guide || shelf) ? null : (m.transport || null);
    const tape = kind === 'tape';
    // Catch-up's own adverts: 'locked' takes the skip keys away.
    const ads = kind === 'catchup' ? m.adverts : null;
    const v = {
        title: guide ? 'Guide: jump in time' : shelf ? 'Wind this tape'
            : ads ? 'Catch-up: adverts' : { catchup: 'Catch-up', clip: 'Clip', tape: 'Tape' }[kind] || '',
        // Skipping by minutes: catch-up and clips. On the guide the same four
        // keys move through the listings (remote_actions._GUIDE_REMAP).
        skip: guide || (kind === 'catchup' && ads !== 'locked') || kind === 'clip',
        skipLabels: guide ? ['−24 hrs', '−30 min', '+30 min', '+24 hrs']
            : ads ? ['', '', 'Next advert', 'Skip adverts']     // '' = no key
            : ['5 min', '10 sec', '30 sec', '5 min'],
        // Winding: tapes only.
        wind: tape || shelf,
        play: null,     // the ONE play/pause key: what it does now, or null
        stop: null,     // likewise
        recorder: !!m.tape_mode,
        record: !!m.tape_mode && guide,     // tapes what the guide is pointing at
    };
    if (kind) {
        v.play = (m.paused || m.winding) ? { act: 'play', icon: '▶', label: 'Play' }
            : { act: 'pause', icon: '❚❚', label: 'Pause' };
        v.stop = { act: 'stop', label: 'Stop' };
    } else if (guide && m.resume) {
        v.play = { act: 'play', icon: '▶', label: 'Carry on watching' };
    } else if (shelf && m.winding) {
        v.stop = { act: 'tape_play', label: 'Stop winding' };
    }
    return v;
}

/* p is the id prefix: '' on the phone, 'hs' in the sidebar. */
function paintTransport(m, p) {
    const el = (n) => document.getElementById(p ? p + n : n[0].toLowerCase() + n.slice(1));
    const v = transportView(m);
    el('SecTransport').hidden = !v.title;
    el('SecTransport').textContent = v.title;
    el('SkipRow').hidden = !v.skip;
    el('SkipRow').querySelectorAll('small').forEach((s, i) => {
        s.textContent = v.skipLabels[i];
        s.parentElement.hidden = !v.skipLabels[i];
    });
    el('PlayRow').hidden = !(v.wind || v.play || v.stop);
    el('KeyRew').hidden = el('KeyFf').hidden = !v.wind;
    for (const [id, k] of [['KeyPlay', v.play], ['KeyStop', v.stop]]) {
        const b = el(id);
        b.hidden = !k;
        if (!k) continue;
        b.dataset.act = k.act;
        if (k.icon) b.firstElementChild.textContent = k.icon;
        b.querySelector('small').textContent = k.label;
    }
    el('SecRecorder').hidden = el('RecorderRow').hidden = !v.recorder;
    el('KeyRecord').hidden = !v.record;
}
