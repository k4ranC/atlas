/* Card rendering, shared by the HUD page (app.js) and the desktop app's card and draft windows.
   AtlasCards.create(host) returns { upsert, dismiss, bindDismiss, drawMap }, where host is
     toast(msg, ms)   a short notice
     onDismiss(el)    a card is leaving / has left (the HUD recounts its badge)
   upsert(container, cardEvent, { replaying }) draws a card into container (or updates it in place)
   and returns its element, or null for a removal. */
(() => {
  const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

  // ---------------------------------------------------------------- icons (inline SVG, stroke-based)
  const P = { calendar: 'M4 5h16v15H4zM4 10h16M8 3v4M16 3v4', mail: 'M3 6h18v12H3zM3 7l9 6 9-6', weather: 'M7 17a4 4 0 1 1 1-7.9A5.5 5.5 0 0 1 18.5 11 3 3 0 0 1 18 17z',
    reminder: 'M12 3a7 7 0 0 1 7 7v3l2 3H3l2-3v-3a7 7 0 0 1 7-7zM10 20h4', doc: 'M7 3h7l4 4v14H7zM14 3v4h4M9 12h6M9 16h6', task: 'M5 12l4 4L19 6',
    whatsapp: 'M12 3a9 9 0 0 0-7.8 13.5L3 21l4.6-1.2A9 9 0 1 0 12 3z', note: 'M4 4h16v16H4zM8 9h8M8 13h5', search: 'M10 4a6 6 0 1 1 0 12 6 6 0 0 1 0-12zM15 15l5 5',
    bulb: 'M9 18h6M10 21h4M12 3a6 6 0 0 0-3 11.2V17h6v-2.8A6 6 0 0 0 12 3z', alert: 'M12 3l10 18H2zM12 10v4M12 17v1', video: 'M3 7h13v10H3zM16 10l5-3v10l-5-3',
    person: 'M12 4a4 4 0 1 1 0 8 4 4 0 0 1 0-8zM4 20a8 8 0 0 1 16 0', clock: 'M12 3a9 9 0 1 1 0 18 9 9 0 0 1 0-18zM12 8v5l3 2', pin: 'M12 21s-6-6-6-11a6 6 0 1 1 12 0c0 5-6 11-6 11zM12 10h.01',
    file: 'M6 3h9l3 3v15H6zM15 3v3h3', globe: 'M12 3a9 9 0 1 1 0 18 9 9 0 0 1 0-18zM3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18', shell: 'M4 5h16v14H4zM7 9l3 3-3 3M12 15h5' };
  const icon = (name) => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="${P[name] || P.note}"/></svg>`;

  // Which icon a tool's activity row gets, by the tool's name.
  const toolIcon = (n) => /mail|gmail|outlook|icloud_mail/.test(n) ? 'mail' : /calendar|event/.test(n) ? 'calendar' : /weather/.test(n) ? 'weather' : /remind/.test(n) ? 'reminder' :
    /whatsapp/.test(n) ? 'whatsapp' : /read_file|write_file|edit_file|find_files|search_files/.test(n) ? 'file' : /web/.test(n) ? 'globe' : /run_command/.test(n) ? 'shell' : /screen|window|click|type|press|scroll/.test(n) ? 'search' : 'task';

  function create(host = {}) {
  const toast = host.toast || (() => {});
  const calm = window.matchMedia('(prefers-reduced-motion: reduce)');

  function upsert(container, c, opts = {}) {
    let el = container.querySelector(`.card[data-id="${CSS.escape(c.id)}"]`);
    if (c.remove) { if (el) dismiss(el); return null; }
    if (el && el.classList.contains('leaving')) { el.getAnimations().forEach((a) => a.cancel()); el.classList.remove('leaving'); el.style.overflow = ''; }
    const was = el && el.dataset.seen && !opts.replaying && !calm.matches ? el.offsetHeight : 0;
    if (!el) { el = document.createElement('div'); el.dataset.id = c.id; container.prepend(el); }
    el.className = 'card' + (c.kind ? ' ' + c.kind : '');
    const facts = (c.facts || []).map((f) => { const i = String(f).indexOf(':'); return i > 0 ? [f.slice(0, i), f.slice(i + 1)] : ['', f]; });
    let h = '<button class="cardx" title="Dismiss" aria-label="Dismiss">&#10005;</button>';
    if (c.kicker || c.icon) h += `<div class="k">${icon(c.icon || 'note')}<span>${esc(c.kicker || '')}</span></div>`;
    if (c.title) h += `<div class="t">${esc(c.title)}</div>`;
    if (c.subtitle) h += `<div class="st">${esc(c.subtitle)}</div>`;
    if (c.highlight) h += `<div class="hl">${esc(c.highlight)}</div>`;
    if (c.body) h += `<div class="b">${esc(c.body)}</div>`;
    if (c.lines && c.lines.length) h += `<ul class="lines">${c.lines.map((l) => `<li>${esc(l)}</li>`).join('')}</ul>`;
    if (facts.length) h += `<dl class="facts">${facts.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v.trim())}</dd>`).join('')}</dl>`;
    if (c.items && c.items.length) h += `<ul class="items">${c.items.map((it) => `<li><span class="it">${esc(it.title)}</span>${it.meta ? `<span class="im">${esc(it.meta)}</span>` : ''}${it.sub ? `<span class="is">${esc(it.sub)}</span>` : ''}${it.status ? `<span class="ist ${/urgent|overdue|action|!/.test(String(it.status).toLowerCase()) ? 'warn' : /done|read|sent|ok/.test(String(it.status).toLowerCase()) ? 'dim' : ''}">${esc(it.status)}</span>` : ''}</li>`).join('')}</ul>`;
    if (c.footer) h += `<div class="ft">${icon(c.footer_icon || 'search')}<span>${esc(c.footer)}</span></div>`;
    el.innerHTML = h;
    if (c.map) drawMap(el, c);
    if (c.media) drawMedia(el, c);
    if (c.draft) drawDraft(el, c);
    if (c.table) drawTable(el, c);
    if (c.schedule) drawSchedule(el, c);
    if (c.actions && c.actions.length) drawActions(el, c);
    if (c.triage) drawTriage(el, c);
    if (!el.dataset.seen) {
      el.dataset.seen = '1';
      // Cards replayed on reconnect are ones he has already seen arrive: show them, don't perform them again.
      if (!opts.replaying) {
        el.style.animationDelay = (Math.min(container.querySelectorAll('.card').length, 6) * 45) + 'ms';
        el.classList.add('arrive');
      }
    } else if (was) {
      // An update grows or shrinks the same card in place, so the eye never loses it.
      const now = el.offsetHeight;
      // overflow is set on the element, not in the keyframes, where it would flip halfway and let a shrinking card spill over the next.
      if (Math.abs(now - was) > 2 && el.animate) {
        el.style.overflow = 'hidden';
        el.animate([{ height: was + 'px' }, { height: now + 'px' }], { duration: 380, easing: 'cubic-bezier(.16,1,.3,1)' })
          .onfinish = () => { if (!el.classList.contains('leaving')) el.style.overflow = ''; };
      }
      // The arrival stagger delay is inline and would otherwise hold the glow back too.
      el.style.animationDelay = '';
      el.classList.remove('arrive', 'touched'); void el.offsetWidth; el.classList.add('touched');
    }
    return el;
  }

  // A local path has to go through Atlas to reach the page; an http(s) URL is already reachable.
  function mediaSrc(src) {
    return /^https?:\/\//i.test(src || '') ? src : '/api/file?p=' + encodeURIComponent(src || '');
  }

  function drawMedia(el, c) {
    const src = mediaSrc(c.media.src);
    const isVideo = /\.(mp4|mov|m4v|webm|mkv|avi)(\?|$)/i.test(c.media.src || '');
    const box = document.createElement('div');
    box.className = 'cmedia';
    box.innerHTML = isVideo
      ? `<video src="${src}" controls preload="metadata" playsinline></video>`
      : `<img src="${src}" alt="${esc(c.highlight || c.title || '')}" loading="lazy">`;
    el.appendChild(box);
  }

  // Leaflet is loaded with defer, and a card can arrive before it: wait for it rather than
  // silently drawing nothing.
  function drawMap(el, c) {
    const box = document.createElement('div');
    box.className = 'cmap';
    el.appendChild(box);
    const go = () => {
      if (!window.L) return setTimeout(go, 150);
      try { renderMap(box, c.map); } catch (e) { console.warn('map failed', e); box.remove(); }
    };
    go();
  }

  function renderMap(box, m) {
    const pts = (m.points || []).filter((p) => typeof p.lat === 'number');
    if (!pts.length) { box.remove(); return; }
    const map = L.map(box, { zoomControl: false, attributionControl: false,
                             scrollWheelZoom: false, dragging: true });
    const dark = document.documentElement.getAttribute('data-theme') !== 'light';
    // Plain OpenStreetMap tiles: the only good basemap that still needs no account. CARTO's
    // styled tiles now stamp "API key" across anything unauthenticated, which is what was
    // showing through the route. OSM has no dark style, so dark mode is done with a filter on
    // the tile layer (see .cmap in the stylesheet) rather than by asking for different tiles.
    L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png',
      { maxZoom: 19, crossOrigin: true, attribution: '&copy; OpenStreetMap' }).addTo(map);
    box.classList.toggle('dark-tiles', dark);

    const accent = getComputedStyle(document.documentElement).getPropertyValue('--accent').trim() || '#1ee3c1';
    const line = (m.line || []).filter((p) => Array.isArray(p) && p.length === 2);
    let bounds;
    if (line.length > 1) {
      const poly = L.polyline(line, { color: accent, weight: 4, opacity: .95, lineJoin: 'round' }).addTo(map);
      bounds = poly.getBounds();
    }
    pts.forEach((p, i) => {
      L.circleMarker([p.lat, p.lon], {
        radius: 7, color: accent, weight: 3,
        fillColor: i === 0 ? accent : (dark ? '#0b1412' : '#ffffff'), fillOpacity: 1,
      }).addTo(map).bindTooltip(p.label || '', { direction: 'top' });
    });
    const all = L.latLngBounds(pts.map((p) => [p.lat, p.lon]));
    bounds = bounds ? bounds.extend(all) : all;
    // Leaflet measures its container when it is created, and the card is still animating in at
    // that point: it sized against a box of almost nothing and picked maximum zoom. Fit once now,
    // then measure and fit again once the animation has settled.
    const fit = () => {
      if (pts.length === 1 && line.length < 2) map.setView([pts[0].lat, pts[0].lon], 14);
      else map.fitBounds(bounds, { padding: [26, 26] });
    };
    fit();
    const settle = () => {
      if (!box.isConnected) return;
      if (!box.offsetWidth || !box.offsetHeight) return;   // still hidden: measuring now gives zoom 19
      map.invalidateSize({ animate: false });
      fit();
    };
    setTimeout(settle, 450);
    // A card can be created while it is not displayed at all -- on a narrow window the whole
    // Intelligence panel is a drawer that starts closed, and Leaflet measuring a display:none box
    // reads zero and jumps to maximum zoom. Watch for it actually having a size and fit then.
    if (window.ResizeObserver) {
      const ro = new ResizeObserver(() => { if (box.offsetWidth && box.offsetHeight) settle(); });
      ro.observe(box);
      box._ro = ro;
    }
    if (window.IntersectionObserver) {
      const io = new IntersectionObserver((entries) => {
        if (entries.some((e) => e.isIntersecting)) settle();
      }, { threshold: 0.05 });
      io.observe(box);
      box._io = io;
    }
    box._map = map;
  }

  // ---------------------------------------------------------------- an outbound draft
  // The whole point is that what is on screen is what gets sent, so the text area IS the message:
  // it is posted back verbatim on send rather than the server re-using what it staged.
  function drawDraft(el, c) {
    const d = c.draft;
    const box = document.createElement('div');
    box.className = 'cdraft';
    box.innerHTML = `
      <div class="dfields">
        <label>To<input class="dto" value="${esc(d.to || '')}"></label>
        ${d.kind === 'whatsapp' ? '' : `<label>Subject<input class="dsub" value="${esc(d.subject || '')}"></label>`}
      </div>
      <textarea class="dbody" rows="6" spellcheck="true">${esc(d.body || '')}</textarea>
      <div class="dbar">
        <span class="dnote">Nothing is sent until you press Send.</span>
        <button class="ddiscard">Discard</button>
        <button class="dsend">Send</button>
      </div>`;
    el.appendChild(box);

    const body = box.querySelector('.dbody');
    // Grow with the text rather than making them scroll a six-line window.
    const grow = () => { body.style.height = 'auto'; body.style.height = Math.min(body.scrollHeight, 340) + 'px'; };
    body.addEventListener('input', grow); setTimeout(grow, 30);

    const fields = () => ({
      to: box.querySelector('.dto').value.trim(),
      subject: box.querySelector('.dsub') ? box.querySelector('.dsub').value.trim() : '',
      body: body.value,
    });
    const post = async (action, btn, working, done) => {
      btn.disabled = true; const was = btn.textContent; btn.textContent = working;
      try {
        const r = await fetch('/api/outbox/' + d.id, { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ action, fields: fields() }) });
        const j = await r.json();
        if (j.ok) { toast(done); btn.textContent = '\u2713 ' + done.charAt(0) + done.slice(1).toLowerCase(); confirmPulse(btn); return true; }
        btn.textContent = (j.message || 'Failed').slice(0, 28); nudge(btn);
      } catch (e) { btn.textContent = 'Atlas is not reachable'; }
      setTimeout(() => { btn.disabled = false; btn.textContent = was; }, 2600);
      return false;
    };
    box.querySelector('.dsend').onclick = (e) => { e.stopPropagation(); post('send', e.target, 'Sending…', 'SENT'); };
    box.querySelector('.ddiscard').onclick = (e) => { e.stopPropagation(); post('discard', e.target, '…', 'DISCARDED'); };
    // Keep edits if they wander off without sending, so the text survives a re-render.
    [body, ...box.querySelectorAll('input')].forEach((f) => f.addEventListener('blur', () => {
      fetch('/api/outbox/' + d.id, { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'save', fields: fields() }) }).catch(() => {});
    }));
  }

  // A success you can feel (a quick swell in green) and a failure you can see (a small shake).
  function confirmPulse(b) { b.classList.remove('ok', 'no'); void b.offsetWidth; b.classList.add('ok'); }
  function nudge(b) { b.classList.remove('ok', 'no'); void b.offsetWidth; b.classList.add('no'); }

  // ---------------------------------------------------------------- buttons on a card
  // Anything on screen that can be ticked off should be tickable here rather than by speaking.
  function drawActions(el, c) {
    const bar = document.createElement('div');
    bar.className = 'cacts';
    bar.innerHTML = c.actions.map((x, i) =>
      `<button data-i="${i}" class="${x.style === 'danger' ? 'danger' : ''}">${esc(x.label)}</button>`).join('');
    el.appendChild(bar);
    bar.querySelectorAll('button').forEach((b) => {
      b.onclick = async (e) => {
        e.stopPropagation();
        const act = c.actions[Number(b.dataset.i)];
        // Answer the tap at once and settle up with the server afterwards; a failure takes it back.
        b.disabled = true; const was = b.textContent;
        b.textContent = '\u2713 ' + (act.done || 'Done'); confirmPulse(b);
        const undo = () => { b.textContent = 'Failed'; nudge(b); setTimeout(() => { b.disabled = false; b.classList.remove('no'); b.textContent = was; }, 2000); };
        try {
          const r = await fetch('/api/card-action', { method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ do: act.do, arg: act.arg, card: c.id }) });
          const j = await r.json();
          if (!j.ok) return undo();
          if (act.removes) setTimeout(() => dismiss(el), 500);
          else setTimeout(() => { b.disabled = false; b.classList.remove('ok'); b.textContent = was; }, 2000);
        } catch (err) { undo(); }
      };
    });
  }

  // ---------------------------------------------------------------- inbox triage
  // Every row starts on Atlas's suggestion; he changes what he likes and presses Apply once.
  // File and ignore happen on the server; replies come back as draft cards he still sends himself.
  const TRIAGE = [['reply', 'Reply'], ['file', 'File'], ['ignore', 'Ignore'], ['skip', 'Skip']];
  function drawTriage(el, c) {
    const box = document.createElement('div');
    box.className = 'ctriage';
    box.innerHTML = c.triage.map((r, i) => `<div class="trow" data-i="${i}">
        <div class="tmain"><b>${esc(r.subject || '(no subject)')}</b><span>${esc(r.from)}${r.why ? ' · ' + esc(r.why) : ''}</span></div>
        <div class="tseg">${TRIAGE.map(([k, l]) => `<button data-k="${k}" class="${k === r.suggest ? 'on' : ''}">${l}</button>`).join('')}</div>
      </div>`).join('') + `<div class="tbar"><span class="dnote">Nothing is sent. Replies become drafts for you to send.</span><button class="tapply">Apply</button></div>`;
    el.appendChild(box);
    box.querySelectorAll('.tseg button').forEach((b) => b.onclick = (e) => {
      e.stopPropagation();
      b.parentElement.querySelectorAll('button').forEach((x) => x.classList.toggle('on', x === b));
    });
    box.querySelector('.tapply').onclick = async (e) => {
      e.stopPropagation();
      const btn = e.target; btn.disabled = true; btn.textContent = 'Applying…';
      const choices = c.triage.map((r, i) => ({ ...r, action: (box.querySelector(`.trow[data-i="${i}"] .tseg .on`) || {}).dataset?.k || 'skip' }));
      try {
        const j = await (await fetch('/api/triage', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ choices }) })).json();
        btn.textContent = '\u2713 Applied'; confirmPulse(btn);
        toast(`${j.done || 0} FILED${j.replies ? ' · ' + j.replies + ' DRAFTS COMING' : ''}${j.failed && j.failed.length ? ' · ' + j.failed.length + ' FAILED' : ''}`, 3500);
      } catch (err) { btn.disabled = false; btn.textContent = 'Apply'; toast('ATLAS IS NOT REACHABLE'); }
    };
  }

  // ---------------------------------------------------------------- a table
  function drawTable(el, c) {
    const t = c.table;
    const cols = t.columns || [];
    const wrap = document.createElement('div');
    wrap.className = 'ctable';
    wrap.innerHTML = `<table><thead><tr>${cols.map((h) => `<th>${esc(h)}</th>`).join('')}</tr></thead>`
      + `<tbody>${(t.rows || []).map((r) => `<tr>${r.map((v) => `<td>${esc(String(v))}</td>`).join('')}</tr>`).join('')}</tbody></table>`;
    el.appendChild(wrap);
  }

  // ---------------------------------------------------------------- a day laid out to scale
  // A list of times tells you when things are; a column tells you where the gaps are, which is
  // the thing you actually want to see when you ask what a day looks like.
  function drawSchedule(el, c) {
    const s = c.schedule, items = (s.items || []).filter((x) => x.start);
    if (!items.length) return;
    const mins = (hhmm) => { const [h, m] = String(hhmm).split(':').map(Number); return h * 60 + (m || 0); };
    const from = Math.max(0, Math.min(...items.map((x) => mins(x.start))) - 60);
    const to = Math.min(24 * 60, Math.max(...items.map((x) => mins(x.end || x.start) + 60)));
    const span = Math.max(to - from, 60);
    const wrap = document.createElement('div');
    wrap.className = 'csched';
    const hours = [];
    for (let h = Math.ceil(from / 60); h * 60 <= to; h++) {
      hours.push(`<div class="hr" style="top:${((h * 60 - from) / span) * 100}%"><span>${String(h).padStart(2, '0')}:00</span></div>`);
    }
    wrap.innerHTML = hours.join('') + items.map((x) => {
      const top = ((mins(x.start) - from) / span) * 100;
      const h = Math.max(((mins(x.end || x.start) - mins(x.start)) / span) * 100, 5);
      return `<div class="ev" style="top:${top}%;height:${h}%" title="${esc(x.title || '')}">`
        + `<b>${esc(x.title || '')}</b><span>${esc(x.start)}${x.end ? '–' + esc(x.end) : ''}${x.where ? ' · ' + esc(x.where) : ''}</span></div>`;
    }).join('');
    el.appendChild(wrap);
  }

  // A dismissed card fades and folds away and the ones below slide up into its place, rather than vanishing.
  function dismiss(el) {
    if (!el || el.classList.contains('leaving')) return;
    el.classList.add('leaving');
    // Let go of the button that was tapped, so nothing on the board still thinks this card has focus.
    if (el.contains(document.activeElement)) document.activeElement.blur();
    const done = () => { el.remove(); if (host.onDismiss) host.onDismiss(el); };
    if (calm.matches || !el.animate) return done();
    const h = el.offsetHeight, gap = parseFloat(getComputedStyle(el.parentElement || el).rowGap) || 10;
    el.style.overflow = 'hidden';
    el.animate([
      { height: h + 'px', opacity: 1, transform: 'none', filter: 'blur(0px)', marginBottom: '0px' },
      { height: h + 'px', opacity: 0, transform: 'scale(.96)', filter: 'blur(4px)', marginBottom: '0px', offset: .45 },
      { height: '0px', opacity: 0, transform: 'scale(.96)', filter: 'blur(4px)', marginBottom: -gap + 'px', paddingTop: '0px', paddingBottom: '0px', borderWidth: '0px' },
    ], { duration: 420, easing: 'cubic-bezier(.4,0,.2,1)', fill: 'forwards' }).onfinish = done;
    if (host.onDismiss) host.onDismiss(el);
  }

  // Each card carries its own close button; dismissing one is purely local (the next server push
  // for that id would just redraw it, but nothing repeats a one-off card without a reason to).
  function bindDismiss(container) {
    container.addEventListener('click', (e) => {
    const btn = e.target.closest('.cardx');
    if (!btn) return;
    e.stopPropagation();
    dismiss(btn.closest('.card'));
  });
  }

  return { upsert, dismiss, bindDismiss, drawMap };
  }

  window.AtlasCards = { create, esc, icon, toolIcon };
})();
