/* Schedule-rebuild indicator + review pop-up, for EVERY page of the web UI.
 *
 * Operator, 2026-11-16: "can we have some sort of rebuild indicator so the user
 * knows its running" ... "can we not have it run in the background and then
 * popup no matter if i navigate away".
 *
 * Weekly rebuilds now run on the Pi as jobs (rebuild_jobs.py), not inside a
 * page's request. This file polls /api/rebuild-jobs, shows a badge (bottom-left)
 * for each one running, and the moment a week is built it pops the review up on
 * whatever page is open -- Accept saves it to the channel it was built for,
 * Discard throws it away, Later leaves a "ready - review" badge. Self-contained
 * (own styles, own modal) so it needs nothing from script.js and works on the
 * teletext editor, help and remote pages too. */
(function () {
    'use strict';
    if (window.RebuildWatch) return;

    const POLL_RUNNING = 3000, POLL_IDLE = 15000, POLL_HIDDEN = 30000;
    const DAYS = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'];
    let jobs = [], timer = null, inflight = false, modal = null;

    const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) =>
        ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    const cap = (s) => s ? s.charAt(0).toUpperCase() + s.slice(1) : '';
    const mmss = (secs) => { secs = Math.max(0, Math.round(secs || 0));
        return `${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, '0')}`; };
    const store = {
        get(k) { try { return sessionStorage.getItem(k); } catch (e) { return null; } },
        set(k, v) { try { sessionStorage.setItem(k, v); } catch (e) { /* private mode */ } },
    };

    function injectStyles() {
        if (document.getElementById('rbw-styles')) return;
        const css = `
#rbw-badges{position:fixed;left:16px;bottom:16px;z-index:9000;display:flex;flex-direction:column;gap:8px;max-width:min(440px,calc(100vw - 32px));font:14px/1.35 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
.rbw-badge{display:flex;align-items:center;gap:10px;padding:9px 12px;border-radius:10px;background:#1b2230;color:#e8edf5;border:1px solid #33405a;box-shadow:0 6px 20px rgba(0,0,0,.35)}
.rbw-badge.ready{border-color:#3fa36b;cursor:pointer}
.rbw-badge.ready:hover{background:#21302a}
.rbw-badge.err{border-color:#c0503f}
.rbw-badge .rbw-txt{flex:1;min-width:0}
.rbw-badge .rbw-sub{display:block;font-size:12px;color:#9fb0c8}
.rbw-badge button{background:none;border:0;color:#9fb0c8;font-size:16px;cursor:pointer;padding:0 2px}
.rbw-spin{width:14px;height:14px;border-radius:50%;border:2px solid #4a6fa5;border-top-color:#9cc4ff;animation:rbw-rot .9s linear infinite;flex:none}
@keyframes rbw-rot{to{transform:rotate(360deg)}}
.rbw-bar{height:4px;background:#2b364b;border-radius:2px;margin-top:5px;overflow:hidden}
.rbw-bar i{display:block;height:100%;background:#6fa8ff;transition:width .6s}
#rbw-modal{position:fixed;inset:0;z-index:9500;background:rgba(5,8,14,.72);display:flex;align-items:center;justify-content:center;font:14px/1.4 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
#rbw-modal .rbw-box{background:#151b26;color:#e8edf5;border:1px solid #33405a;border-radius:12px;width:min(900px,calc(100vw - 24px));max-height:calc(100vh - 32px);display:flex;flex-direction:column;box-shadow:0 20px 60px rgba(0,0,0,.6)}
#rbw-modal header{padding:14px 18px;border-bottom:1px solid #2b364b}
#rbw-modal header h2{margin:0;font-size:18px}
#rbw-modal header p{margin:4px 0 0;color:#9fb0c8;font-size:13px}
#rbw-modal .rbw-body{padding:10px 18px;overflow:auto}
#rbw-modal .rbw-tabs{display:flex;flex-wrap:wrap;gap:6px;margin:4px 0 10px}
#rbw-modal .rbw-tabs button{background:#222b3b;color:#cdd8e8;border:1px solid #33405a;border-radius:6px;padding:4px 10px;cursor:pointer}
#rbw-modal .rbw-tabs button.on{background:#2f4a78;border-color:#6fa8ff;color:#fff}
#rbw-modal table{width:100%;border-collapse:collapse;font-size:13px}
#rbw-modal td{padding:4px 6px;border-bottom:1px solid #222b3b;vertical-align:top}
#rbw-modal td.t{width:56px;color:#9cc4ff;font-variant-numeric:tabular-nums}
#rbw-modal td.k{width:90px;color:#9fb0c8}
#rbw-modal .rbw-note{background:#2a2617;border:1px solid #6b5a2a;color:#f0dfa8;border-radius:6px;padding:6px 10px;margin:6px 0;font-size:13px}
#rbw-modal .rbw-error{background:#3a1d1a;border:1px solid #c0503f;color:#ffd0c8;border-radius:6px;padding:6px 10px;margin:6px 0}
#rbw-modal footer{display:flex;gap:8px;align-items:center;padding:12px 18px;border-top:1px solid #2b364b}
#rbw-modal footer .grow{flex:1;color:#9fb0c8;font-size:12px}
#rbw-modal footer button{border-radius:7px;padding:8px 14px;border:1px solid #33405a;background:#222b3b;color:#e8edf5;cursor:pointer;font-size:14px}
#rbw-modal footer button.primary{background:#2f7d55;border-color:#3fa36b}
#rbw-modal footer button.danger{background:#7a2d24;border-color:#c0503f}
#rbw-modal footer button:disabled{opacity:.5;cursor:default}`;
        const st = document.createElement('style');
        st.id = 'rbw-styles';
        st.textContent = css;
        document.head.appendChild(st);
    }

    function container() {
        let c = document.getElementById('rbw-badges');
        if (!c) {
            c = document.createElement('div');
            c.id = 'rbw-badges';
            c.setAttribute('aria-live', 'polite');
            document.body.appendChild(c);
        }
        return c;
    }

    async function req(url, method = 'GET') {
        const res = await fetch(url, { method, cache: 'no-store',
            headers: { 'Content-Type': 'application/json' } });
        const json = await res.json().catch(() => ({}));
        if (!res.ok) return { error: json.error || `HTTP ${res.status}`, ...json };
        return json;
    }

    const label = (j) => esc(j.channel_name || `Channel ${j.channel}`);

    function badgeFor(j) {
        const hiddenKey = `rbw-hide-${j.id}-${j.status}`;
        if (store.get(hiddenKey)) return null;
        const el = document.createElement('div');
        el.className = 'rbw-badge';
        let html = '', closable = false;
        if (j.status === 'running' && j.kind === 'week') {
            const pct = Math.round(100 * (j.done_days || 0) / (j.total_days || 7));
            html = `<span class="rbw-spin"></span><span class="rbw-txt">Rebuilding <b>${label(j)}</b> week` +
                `<span class="rbw-sub">${esc(cap(j.current_day) || 'starting')} (${Math.min((j.done_days || 0) + 1, j.total_days || 7)}/${j.total_days || 7})` +
                ` · ${mmss(j.elapsed)} · you can carry on, it will pop up when ready</span>` +
                `<span class="rbw-bar"><i style="width:${pct}%"></i></span></span>`;
        } else if (j.status === 'running') {
            const what = j.kind === 'nightly' ? 'Nightly refresh of' : `Regenerating ${esc(cap(j.current_day || ''))} on`;
            html = `<span class="rbw-spin"></span><span class="rbw-txt">${what} <b>${label(j)}</b>` +
                `<span class="rbw-sub">${mmss(j.elapsed)}</span></span>`;
        } else if (j.status === 'saving') {
            html = `<span class="rbw-spin"></span><span class="rbw-txt">Saving <b>${label(j)}</b> week…</span>`;
        } else if (j.status === 'done' && j.needs_review) {
            el.classList.add('ready');
            el.title = 'Review and save the new week';
            el.addEventListener('click', (e) => { if (!e.target.closest('button')) openReview(j.id); });
            html = `<span>✅</span><span class="rbw-txt"><b>${label(j)}</b> week ready — not saved yet` +
                `<span class="rbw-sub">Click to review &amp; save · built in ${mmss(j.elapsed)}</span></span>`;
        } else if (j.status === 'error') {
            el.classList.add('err'); closable = true;
            html = `<span>⚠️</span><span class="rbw-txt"><b>${label(j)}</b> rebuild failed` +
                `<span class="rbw-sub">${esc(j.error || 'see the log')}</span></span>`;
        } else if (j.status === 'saved') {
            closable = true;
            html = `<span>💾</span><span class="rbw-txt"><b>${label(j)}</b> week saved</span>`;
        } else if (j.status === 'discarded') {
            closable = true;
            html = `<span>🗑️</span><span class="rbw-txt"><b>${label(j)}</b> week discarded — schedule unchanged</span>`;
        } else if (j.status === 'done') {
            closable = true;
            const what = j.kind === 'nightly' ? `nightly refresh done${j.message ? ' (' + esc(j.message) + ')' : ''}`
                : `${esc(cap(j.days && j.days[0]))} regenerated`;
            html = `<span>✅</span><span class="rbw-txt"><b>${label(j)}</b> ${what}</span>`;
        } else {
            return null;
        }
        el.innerHTML = html;
        if (closable) {
            const x = document.createElement('button');
            x.type = 'button'; x.title = 'Dismiss'; x.textContent = '✕';
            x.addEventListener('click', async () => {
                store.set(hiddenKey, '1'); el.remove();
                if (j.status === 'error') req(`/api/rebuild-jobs/${j.id}/dismiss`, 'POST');
            });
            el.appendChild(x);
        }
        return el;
    }

    function render() {
        const c = container();
        c.innerHTML = '';
        for (const j of jobs) {
            const b = badgeFor(j);
            if (b) c.appendChild(b);
        }
    }

    function schedulePoll() {
        clearTimeout(timer);
        const busy = jobs.some((j) => j.status === 'running' || j.status === 'saving');
        timer = setTimeout(poll, document.hidden ? POLL_HIDDEN : (busy ? POLL_RUNNING : POLL_IDLE));
    }

    async function poll() {
        if (inflight) return;
        inflight = true;
        try {
            const r = await req('/api/rebuild-jobs');
            if (!r.error) {
                jobs = r.jobs || [];
                render();
                syncModal();
                autoPopup();
            }
        } catch (e) { /* the Pi restarting — try again next tick */ }
        finally { inflight = false; schedulePoll(); }
    }

    function autoPopup() {
        if (modal) return;
        const ready = jobs.find((j) => j.status === 'done' && j.needs_review && !store.get(`rbw-shown-${j.id}`));
        if (ready) {
            store.set(`rbw-shown-${ready.id}`, '1');
            openReview(ready.id);
        }
    }

    // Another tab saved or discarded the week this modal is showing.
    function syncModal() {
        if (!modal || modal.busy) return;
        const j = jobs.find((x) => x.id === modal.id);
        if (!j || !(j.status === 'done' && j.needs_review)) {
            const what = !j ? 'is no longer available' : j.status === 'saved' ? 'has been saved (in another window)'
                : j.status === 'discarded' ? 'was discarded (in another window)' : 'is no longer waiting for review';
            modal.setNote(`This week ${what}.`, true);
            modal.disable();
        }
    }

    function closeModal() {
        if (!modal) return;
        modal.node.remove();
        document.removeEventListener('keydown', modal.onKey);
        modal = null;
    }

    async function openReview(id) {
        if (modal && modal.id === id) return;
        closeModal();
        injectStyles();
        const node = document.createElement('div');
        node.id = 'rbw-modal';
        node.innerHTML = `<div class="rbw-box" role="dialog" aria-modal="true">
            <header><h2>Loading the new week…</h2><p></p></header>
            <div class="rbw-body"><div class="rbw-msg"></div><div class="rbw-tabs"></div><div class="rbw-day"></div></div>
            <footer><span class="grow"></span>
              <button type="button" data-a="discard" class="danger">Discard</button>
              <button type="button" data-a="later">Later</button>
              <button type="button" data-a="accept" class="primary">✓ Accept &amp; Save</button></footer></div>`;
        document.body.appendChild(node);
        const $ = (s) => node.querySelector(s);
        const onKey = (e) => { if (e.key === 'Escape' && modal && !modal.busy) closeModal(); };
        document.addEventListener('keydown', onKey);
        modal = {
            id, node, onKey, busy: false,
            setNote(text, isErr) {
                const m = $('.rbw-msg');
                m.innerHTML = text ? `<div class="${isErr ? 'rbw-error' : 'rbw-note'}">${esc(text)}</div>` : '';
            },
            disable() { node.querySelectorAll('[data-a="accept"],[data-a="discard"]').forEach((b) => { b.disabled = true; });
                $('[data-a="later"]').textContent = 'Close'; },
        };
        node.addEventListener('click', (e) => { if (e.target === node && !modal.busy) closeModal(); });
        $('[data-a="later"]').addEventListener('click', () => closeModal());

        const j = await req(`/api/rebuild-jobs/${id}`);
        if (!modal || modal.id !== id) return;
        if (j.error || !j.result) {
            $('header h2').textContent = 'New week';
            modal.setNote(j.error || 'This week is no longer available.', true);
            modal.disable();
            return;
        }
        const sched = (j.result && j.result.schedule) || {};
        const built = new Date((j.finished || j.now) * 1000);
        $('header h2').innerHTML = `New week for <b>${label(j)}</b>`;
        $('header p').textContent = `Built in ${mmss(j.elapsed)} at ${built.toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' })} — not saved yet. Accept to replace this channel's whole week.`;
        if (j.result.message && !/^\s*(ok|valid)/i.test(j.result.message)) modal.setNote(j.result.message, false);

        const tabs = $('.rbw-tabs'), dayBox = $('.rbw-day');
        const showDay = (d) => {
            tabs.querySelectorAll('button').forEach((b) => b.classList.toggle('on', b.dataset.d === d));
            const rows = (sched[d] || []).map((p) =>
                `<tr><td class="t">${esc(p.time)}</td><td class="k">${esc(p.type)}</td><td>${esc(p.title || '')}</td></tr>`).join('');
            dayBox.innerHTML = rows ? `<table>${rows}</table>` : '<p>Nothing scheduled.</p>';
        };
        DAYS.forEach((d) => {
            const b = document.createElement('button');
            b.type = 'button'; b.dataset.d = d;
            b.textContent = `${cap(d).slice(0, 3)} (${(sched[d] || []).length})`;
            b.addEventListener('click', () => showDay(d));
            tabs.appendChild(b);
        });
        showDay(DAYS[(new Date().getDay() + 6) % 7]);

        const btnAccept = $('[data-a="accept"]'), btnDiscard = $('[data-a="discard"]');
        btnAccept.addEventListener('click', async () => {
            modal.busy = true; btnAccept.disabled = btnDiscard.disabled = true;
            btnAccept.textContent = 'Saving…';
            const r = await req(`/api/rebuild-jobs/${id}/accept`, 'POST');
            modal.busy = false;
            if (r.error) {
                modal.setNote(r.error, true);
                btnAccept.textContent = '✓ Accept & Save';
                btnAccept.disabled = btnDiscard.disabled = false;
                if (r.job && r.job.status !== 'done') modal.disable();
                return;
            }
            closeModal();
            window.dispatchEvent(new CustomEvent('rebuild-saved', { detail: { channel: j.channel, job: id } }));
            poll();
        });
        let armed = false;
        btnDiscard.addEventListener('click', async () => {
            if (!armed) { armed = true; btnDiscard.textContent = 'Really discard?';
                setTimeout(() => { armed = false; if (btnDiscard.isConnected) btnDiscard.textContent = 'Discard'; }, 4000);
                return; }
            modal.busy = true; btnAccept.disabled = btnDiscard.disabled = true;
            await req(`/api/rebuild-jobs/${id}/dismiss`, 'POST');
            modal.busy = false;
            closeModal();
            poll();
        });
    }

    function start() {
        injectStyles();
        container();
        document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
        poll();
    }

    window.RebuildWatch = { refresh: poll, open: openReview };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
    else start();
})();
