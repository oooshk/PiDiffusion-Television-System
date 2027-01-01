/* Presentation › Announcer: the AI writer on this machine and its models (local_writer.py).
   Needs script.js for api(), esc(), toast() and goToTab(). */
window.LocalWriter = (() => {
    'use strict';
    let d = null, timer = null, found = null;
    const box = () => document.getElementById('localWriterBox');
    const own = (s) => esc(s).replace(/'/g, '&#39;');
    const gb = (n) => (n >= 1e9 ? `${(n / 1e9).toFixed(1)} GB` : `${Math.round(n / 1e6)} MB`);
    const button = (what, model, text, kind = 'btn-ghost') => `<button type="button" class="btn ${kind} btn-sm" data-lw="${what}"${model ? ` data-model="${own(model)}"` : ''}>${text}</button>`;
    const HOW = { ready: '✅ Ready', starting: '⏳ Starting…', failed: '⚠️', off: 'Off' };

    function draw() {
        const job = d.job, busy = job && !job.done, a = d.advice;
        const typed = document.getElementById('lwUrl')?.value || '';
        const row = (name, about, buttons) => `<li class="lw-row"><div><strong>${name}</strong><small>${about}</small></div><div class="lw-do">${buttons}</div></li>`;
        box().innerHTML = `<p class="hint lw-advice" data-level="${a.level}"><strong>${esc(a.here)}.</strong> ${esc(a.text)}</p>`
            + (a.level === 'never' ? '' : `
            ${d.models.length ? `<label class="switch-row"><span>Write on this machine <span class="hint-inline">(${d.on ? `${HOW[d.run.state]} ${esc(d.run.why)}` : 'its models stay here, and use nothing'})</span></span>
                <span class="switch"><input type="checkbox" id="lwOn"${d.on ? ' checked' : ''}><span class="slider"></span></span></label>` : ''}
            ${busy ? `<div class="lw-job" role="status"><span>${esc(job.what)}: ${gb(job.got || 0)} of ${gb(job.size || 0)}</span>
                <progress max="${job.size || 1}" value="${job.got || 0}"></progress>${button('stop', '', 'Stop')}</div>`
              : job && job.error ? `<p class="hint" role="alert">⚠️ ${esc(job.error)}</p>` : ''}
            ${d.models.length ? `<h3 class="subhead">Models here</h3><ul class="lw-list">${d.models.map(m => row(esc(m.name), `${gb(m.size)}${m.id === d.model ? ' · in use' : ''}`,
                (m.id === d.model ? '' : button('use', m.id, 'Use this one')) + button('remove', m.id, 'Remove'))).join('')}</ul>` : ''}
            <h3 class="subhead">${d.models.length ? 'Other models' : 'Choose one to start with'}</h3>
            <ul class="lw-list">${d.offer.map(m => row(esc(m.name) + (m.id === 'Qwen3.5-2B-Q4_K_M' ? ' <small>(recommended)</small>' : ''), `${esc(m.about)} A ${gb(m.size)} download, and about ${m.needs_gb} GB of memory while it writes.`,
                busy ? '' : button('get', m.id, 'Download'))).join('')}</ul>
            <details class="adv"${found || typed ? ' open' : ''}><summary>Another model, from Hugging Face</summary>
                <p class="hint">Any model that is a single <code>.gguf</code> file. Look for <em>Q4_K_M</em> and a size well under this machine's memory, from a maker you trust.
                    <a href="https://huggingface.co/models?library=gguf&amp;pipeline_tag=text-generation&amp;sort=trending" target="_blank" rel="noopener">Browse them ↗</a></p>
                <div class="path-row"><input type="text" id="lwUrl" aria-label="The model's address" value="${own(typed)}" placeholder="https://huggingface.co/…/resolve/main/….gguf">${button('look', '', 'Look')}</div>
                ${found ? `<p class="hint">${esc(found.name)}, ${gb(found.size)}. ${busy ? '' : button('get-url', '', 'Download it', 'btn-primary')}</p>` : ''}</details>
            <p class="hint">${gb(d.free)} free on the disk. The program that runs them is llama.cpp, ${d.installed ? 'which is here' : 'fetched with the first model (about 25 MB)'}. It answers this machine only.</p>
            ${d.on ? `<div class="path-row"><button type="button" class="btn btn-ghost btn-sm" data-llm-try="local">Try it</button></div>
                <p class="hint">Which writer a channel asks first, and its instructions, are in the next section.</p>` : ''}`);
    }

    async function load() {
        const r = await api('/api/local-writer');
        if (r.error || !box()) return;
        d = r;
        draw();
        clearTimeout(timer);
        if ((d.job && !d.job.done) || (d.on && d.run.state === 'starting')) timer = setTimeout(load, 2000);
    }

    async function act(what, body, then) {
        const r = await api(`/api/local-writer/${what}`, 'POST', body || {});
        if (r.error) { toast(r.error, 'err'); if (d) draw(); return null; }
        if (then) then(r);
        await load();
        return r;
    }

    const unwise = () => d.advice.level !== 'no' || confirm(`${d.advice.text}\n\nPut one on this machine all the same?`);

    document.addEventListener('click', async (e) => {
        if (e.target.closest('[data-goto-ai]')) { e.preventDefault(); show(); return; }
        const b = e.target.closest('[data-lw]');
        if (!b) return;
        const what = b.dataset.lw, model = b.dataset.model, name = d.models.find(m => m.id === model)?.name || model;
        if (what === 'look') {
            b.disabled = true;
            const r = await api('/api/local-writer/look', 'POST', { url: document.getElementById('lwUrl').value });
            found = r.error ? null : r;
            if (r.error) toast(r.error, 'err');
            draw();
        } else if (what === 'get') {
            if (unwise()) act('get', { model });
        } else if (what === 'get-url') {
            if (unwise()) act('get', { url: found.url }, () => { found = null; document.getElementById('lwUrl').value = ''; });
        } else if (what === 'remove') {
            if (confirm(`Remove ${name} from this machine? It can be downloaded again.`)) act('remove', { model }, () => toast(`${name} removed`, 'ok'));
        } else {
            act(what, { model });
        }
    });
    document.addEventListener('change', (e) => {
        if (e.target.id !== 'lwOn') return;
        act(e.target.checked ? 'on' : 'off', {}, (r) => toast(r.on ? 'The writer on this machine is on. Channels that had none use it' : 'The writer on this machine is off', 'ok'))
            .then(() => window.reloadVoiceover && window.reloadVoiceover());
    });

    function show() {
        goToTab('announcer');
        ['localWriterCard', 'aiScriptsCard'].forEach(id => document.getElementById(id)?.classList.remove('collapsed'));
        document.getElementById('localWriterCard')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
    return { open: load, close: () => clearTimeout(timer), show };
})();
