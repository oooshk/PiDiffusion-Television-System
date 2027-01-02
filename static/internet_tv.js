/* A channel that shows a live feed (internet_tv.py): the form for its address, used by the
   new channel window (setup.js) and by the channel's own tab under Programming.
   Needs script.js for api(), esc(), toast() and editedChannel(). */
window.InternetTV = (() => {
    'use strict';
    const own = (s) => esc(s).replace(/"/g, '&quot;');

    // Draws the form in `box`. `have` is what it has now; `channel` is its number once it has one.
    // Returns read(), which gives the settings or says what is wrong and gives null.
    function form(box, have = {}, channel = null) {
        box.innerHTML = `
            <div class="itv-form">
              <label>Address of the feed
                <input type="text" id="itvUrl" value="${own(have.url || '')}" placeholder="e.g. https://example.com/live/channel.m3u8" autocomplete="off" autocapitalize="off" spellcheck="false" aria-describedby="itvUrlHelp"></label>
              <p class="hint" id="itvUrlHelp">It starts with http, https, rtsp, rtmp, srt, udp or rtp, and is the feed itself, often ending in .m3u8. The address of a web page with a player on it will not work.</p>
              <div class="itv-try"><button type="button" class="btn btn-ghost btn-sm" id="itvTry">Test this address</button>
                <span id="itvSay" role="status"></span></div>
              <img id="itvShot" alt="A picture from the feed" hidden>
              <label>What the guide says
                <input type="text" id="itvTitle" value="${own(have.title || 'Internet TV')}" maxlength="60"></label>
              <label class="check"><input type="checkbox" id="itvLogo"${have.logo ? ' checked' : ''}> Show this channel’s logo in the corner</label>
            </div>
            <p class="hint">Only use feeds you are allowed to. In the UK, watching live television needs a TV Licence, over the internet too.</p>`;
        const $ = (id) => box.querySelector('#' + id);
        const say = (text, bad) => { $('itvSay').textContent = text; $('itvSay').classList.toggle('bad', !!bad); };
        $('itvUrl').addEventListener('input', () => { say(''); $('itvShot').hidden = true; });
        $('itvTry').addEventListener('click', async () => {
            const url = $('itvUrl').value.trim(), b = $('itvTry');
            b.disabled = true;
            $('itvShot').hidden = true;
            say('Trying it. This can take half a minute…');
            const r = await api('/api/internet-tv/test', 'POST', { url, channel });
            if (!b.isConnected) return;
            b.disabled = false;
            if ($('itvUrl').value.trim() !== url) { say(''); return; }      // changed meanwhile
            say(r.error || [r.say, r.warning].filter(Boolean).join(' '), !!r.error || !r.ok);
            if (r.picture) { $('itvShot').src = r.picture; $('itvShot').hidden = false; }
        });
        return () => {
            const url = $('itvUrl').value.trim();
            if (!url) { say('Give it the feed’s address.', true); $('itvUrl').focus(); return null; }
            return { url, title: $('itvTitle').value.trim(), logo: $('itvLogo').checked };
        };
    }

    // The channel's own tab.
    async function open() {
        const panel = document.getElementById('internetPanel'), number = editedChannel();
        const c = channelList.find(x => x.number === number);
        panel.innerHTML = '<div class="card" data-no-collapse><h2></h2><p class="hint">Loading…</p></div>';
        const card = panel.querySelector('.card');
        card.querySelector('h2').textContent = c ? c.name : 'Internet TV';
        const have = await api(`/api/channels/${number}/internet`);
        if (!card.isConnected) return;
        if (have.error) { card.querySelector('.hint').textContent = have.error; return; }
        card.querySelector('.hint').outerHTML = `<p class="hint">This channel shows a live feed all the time. It has no schedule, adverts, announcer or teletext, so the pages for those are put away while you are on it. Its name and number are under Station › Channels, and its logo under Presentation › Branding.</p><div></div>
            <button type="button" class="btn btn-primary" id="itvSave">Save</button>`;
        const read = form(card.querySelector('div'), have, number);
        card.querySelector('#itvSave').addEventListener('click', async (e) => {
            const want = read();
            if (!want) return;
            e.target.disabled = true;
            const r = await api(`/api/channels/${number}/internet`, 'POST', want);
            e.target.disabled = false;
            toast(r.error || (number === currentChannel ? 'Saved. The television changes to it in a few seconds' : 'Saved'), r.error ? 'err' : 'ok');
        });
    }
    return { form, open };
})();
