/* ATLAS HUD client: websocket events, orb rendering, Intelligence cards, Event Inspector, mic capture, remote audio. */
(() => {
  const $ = (id) => document.getElementById(id);
  // Everything optional is wired through this. The page used to be one long script where a single
  // missing element threw and stopped execution before the websocket was ever opened, so a small
  // UI slip showed up as "SYSTEM OFFLINE" with every button dead.
  function safely(what, fn) {
    try { fn(); } catch (e) { console.warn('atlas: ' + what + ' failed to set up', e); }
  }
  function on(id, event, fn) {
    const el = $(id);
    if (el) el.addEventListener(event, fn);
    else console.warn('atlas: no #' + id + ' to bind ' + event);
    return el;
  }
  const isLocal = ['localhost', '127.0.0.1'].includes(location.hostname);
  const IN_APP = new URLSearchParams(location.search).has('app');   // a desktop-app window: its orb speaks and listens, this page must not
  const els = { orb: $('orb'), status: $('statustext'), headline: $('headline'), sub: $('sub'), transcript: $('transcript'),
    answer: $('answer'), log: $('log'), cards: $('cards'), tools: $('tools'), toolcount: $('toolcount'), cardcount: $('cardcount'), input: $('input'), mic: $('mic'),
    send: $('send'), stop: $('stop'), wake: $('wakebtn'), sys: $('sys'), sysdot: $('sysdot'), clock: $('clock'), toast: $('toast'), ptime: $('ptime'),
    inspector: $('inspector'), insptoggle: $('insptoggle'), inspclear: $('inspclear') };

  // ---------------------------------------------------------------- state
  const S = { state: 'idle', level: 0, target: 0, ws: null, audioCtx: null, playing: false, queue: [], capturing: false,
    micOn: null, answer: '', toolsById: new Map(), model: '', turnStart: 0, turnT: null, turns: [] };   // micOn: the server's truth, set by the snapshot
  const phone = window.matchMedia('(max-width: 900px)'), panel = $('panel');
  // Canvas can't use CSS variables, so the orb's colours are read out of the stylesheet whenever
  // the theme changes. ORB.a is the accent as "r,g,b"; ORB.hi is the brighter waveform colour.
  // k scales every alpha in the orb. Glow works by adding light, which is why the whole thing
  // is tuned for a black background; the same values over white barely tint it. Light mode
  // multiplies them up. Dark keeps k = 1, so it renders exactly as it always has.
  const ORB = { a: '30,227,193', hi: '200,255,245', k: 1 };

  const STATUS = { idle: 'Ready', listening: 'Listening', transcribing: 'Transcribing', thinking: 'Thinking',
    working: 'Working', speaking: 'Speaking', offline: 'Offline' };

  function toast(msg, ms = 2200) { els.toast.textContent = msg; els.toast.classList.add('show'); clearTimeout(toast.t); toast.t = setTimeout(() => els.toast.classList.remove('show'), ms); }
  // A hard text swap reads as a flicker; a short blur out and back in reads as the same word changing.
  const calm = window.matchMedia('(prefers-reduced-motion: reduce)');
  function swap(el, text) {
    if (!el) return; text = String(text == null ? '' : text);
    clearTimeout(el._swT);
    if (el._swTo === undefined && el.textContent === text) return;
    if (calm.matches || document.hidden) { el.textContent = text; el.classList.remove('swapping'); el._swTo = undefined; return; }
    el._swTo = text; el.classList.add('swapping');
    el._swT = setTimeout(() => { el.textContent = el._swTo; el._swTo = undefined; el.classList.remove('swapping'); }, 140);
  }
  function setState(s) { S.state = s; swap(els.status, STATUS[s] || s.toUpperCase()); document.body.dataset.state = s;
    // The turn clock follows the state however it arrived (event, snapshot or dropped socket), so a missed
    // "idle" on a backgrounded phone can no longer leave it counting.
    if (s === 'transcribing' || s === 'thinking' || s === 'working') startClock();
    else if (s === 'idle' || s === 'offline') stopClock();
    clearTimeout(setState.idleT);
    // On a phone the reply is read off the screen, so it stays up much longer before clearing.
    if (s === 'idle') {
      const secs = Number(PREFS.get('clear_after', phone.matches ? '300' : '30'));
      if (secs > 0) setState.idleT = setTimeout(() => { if (S.state === 'idle') clearStage(); }, secs * 1000);
    } }
  function clearStage() {
    stopClock();
    swap(els.headline, "What's on your mind?");
    els.sub.textContent = 'Ready when you are.';
    els.transcript.textContent = ''; els.answer.textContent = ''; S.answer = '';
  }

  // ---------------------------------------------------------------- scrollback log
  // Off by default: the single-turn view above is the clean default. When toggled on, every
  // turn this session stays on screen instead of being overwritten by the next one.
  function logScroll() { if (els.log) els.log.scrollTop = els.log.scrollHeight; }
  function logPush(q) {
    S.open = true;   // a question is awaiting its reply; replies arriving with none open are background turns
    if (!els.log || !q) return;
    const el = document.createElement('div');
    el.className = 'logturn';
    const qd = document.createElement('div'); qd.className = 'logq'; qd.textContent = q;
    const ad = document.createElement('div'); ad.className = 'loga';
    el.append(qd, ad);
    els.log.appendChild(el);
    S.turns.push({ q, a: '', el: ad });
    logScroll();
  }
  function logUpdate(text) {
    const t = S.turns[S.turns.length - 1];
    if (!t) return;
    t.a = text; t.el.textContent = text;
    logScroll();
  }
  function setLog(open) {
    document.body.classList.toggle('log-on', open);
    const b = $('logbtn'); if (b) b.classList.toggle('on', open);
    try { localStorage.setItem('atlas.log', open ? '1' : '0'); } catch (e) {}
  }
  on('logbtn', 'click', () => setLog(!document.body.classList.contains('log-on')));
  setLog(localStorage.getItem('atlas.log') !== '0');   // the history is the conversation now; off shows only the last turn
  setInterval(() => { const d = new Date(); els.clock.textContent = d.toTimeString().slice(0, 5); }, 1000);
  els.ptime.textContent = new Date().toLocaleDateString(undefined, { weekday: 'short', day: 'numeric', month: 'short' });
  const { esc, icon, toolIcon } = window.AtlasCards;   // shared with the desktop app's windows (ui/cards.js)

  // ---------------------------------------------------------------- icons (inline SVG, stroke-based)

  // ---------------------------------------------------------------- websocket
  function connect() {
    const ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/ws');
    ws.binaryType = 'arraybuffer';
    ws.onopen = () => { els.sys.textContent = 'Online'; try { refreshSettings(); } catch (e) {} els.sysdot.classList.add('on'); };
    ws.onclose = () => { els.sys.textContent = 'Reconnecting'; try { refreshSettings(); } catch (e) {} els.sysdot.classList.remove('on'); setState('offline'); setTimeout(connect, 1500); };
    ws.onmessage = (m) => { try { handle(JSON.parse(m.data)); } catch (e) { console.warn(e); } };
    S.ws = ws;
  }
  // which machine this is (named as voice.js names it): only the one he asked from opens the answer's windows
  const DEVICE = /iPhone|Android/.test(navigator.userAgent) ? 'phone' : /Macintosh/.test(navigator.userAgent) && !navigator.maxTouchPoints ? 'MacBook' : /Windows/.test(navigator.userAgent) ? 'Windows laptop' : 'phone';
  function send(obj) { if (S.ws && S.ws.readyState === 1) S.ws.send(JSON.stringify(obj)); }
  // A phone suspends the page and its socket silently; on return, drop the old socket so the fresh
  // snapshot replaces whatever state it missed.
  document.addEventListener('visibilitychange', () => { if (!document.hidden && S.ws) { try { S.ws.close(); } catch (e) {} } });

  function handle(ev) {
    switch (ev.type) {
      case 'snapshot':
        setState(ev.state); swap(els.headline, ev.headline); document.querySelectorAll('#cards .card').forEach((c) => c.remove());
        S.replaying = true; ev.cards.forEach(card); S.replaying = false;
        S.toolsById.clear(); els.tools.innerHTML = ''; ev.tools.forEach(tool); if (ev.presence) handle({ type: 'presence', ...ev.presence }); if (ev.model) handle({ type: 'model', ...ev.model }); S.status = {}; (ev.status || []).forEach((x) => { S.status[x.id] = x; }); renderStatus();
        if (ev.recent && els.log && !els.log.childElementCount) { ev.recent.forEach((t) => { logPush(t.q); logUpdate(t.a); }); S.open = false; setTimeout(logScroll, 80); }
        if (ev.mic) setMic(REMOTE ? myMic() : ev.mic.listening);
        if (window.AtlasDesk) AtlasDesk.refresh();   // a fresh socket usually means Atlas restarted: the desk is stale
        paintVoice(REMOTE ? !myVoice() : !!(ev.voice && ev.voice.muted)); break;
      case 'mic': if (REMOTE) break; setMic(ev.listening); { const sm = $('set-mic'); if (sm) sm.checked = !!ev.listening; } break;
      case 'voice': paintVoice(REMOTE ? !myVoice() : ev.muted); break;
      case 'state': setState(ev.state); if (ev.state === 'listening') { els.transcript.textContent = ''; }
        if (ev.state === 'transcribing' || ev.state === 'thinking' || ev.state === 'working') startClock();
        else if (ev.state === 'idle' || ev.state === 'offline') stopClock(); break;
      case 'headline': swap(els.headline, ev.text); if (ev.sub) { stopClock(); els.sub.textContent = ev.sub; } break;
      case 'attachments_used': ATT.length = 0; renderAttached(); break;
      case 'transcript': { const q = (ev.speaker ? ev.speaker + ': ' : '') + ev.text; els.transcript.textContent = q; S.answer = ''; els.answer.textContent = ''; logPush(q); break; }
      case 'assistant_delta':
        // Scheduler turns reply with no question of yours; keep them in the log and off the stage so they don't wipe your last answer.
        if (!S.open) { S.bg = true; S.bgAnswer = ''; logPush('Background check'); }
        if (S.bg) { S.bgAnswer += ev.text; logUpdate(S.bgAnswer); break; }
        S.answer += ev.text; els.answer.textContent = S.answer; els.answer.scrollTop = 1e6; logUpdate(S.answer); break;
      case 'assistant_done':
        if (!S.open && ev.text) { S.bg = true; S.bgAnswer = ''; logPush('Background check'); }
        if (S.bg) { if (ev.text) S.bgAnswer = ev.text; logUpdate(S.bgAnswer); S.bg = false; S.open = false; break; }
        if (S.convo) S.convoPending = true; if (ev.text) { S.answer = ev.text; els.answer.textContent = ev.text; } logUpdate(S.answer); S.open = false; stopClock(); setState(S.state); break;
      case 'tools_clear': break;   // the inspector keeps history; the user clears it
      case 'tool': tool(ev); break;
      case 'card': card(ev); break;
      case 'level': if (ev.who === 'atlas' || (ev.who === 'mic' && !S.capturing)) S.target = ev.v; break;
      case 'audio': if (!isLocal && !IN_APP && myVoice() && !S.capturing) enqueueAudio(ev); break;   // not while he's talking: a cut-in leaves sentences in flight
      case 'toast': toast(ev.text); break;
      case 'listen': if (REMOTE && !IN_APP && S.micOn) { stopWake(); const go = () => (S.playing || S.queue.length) ? setTimeout(go, 200) : setTimeout(() => startCapture({ auto: true }), 300); setTimeout(go, 400); } break;   // a question was asked: reopen this device's mic once its speech has played
      case 'alarm': setAlarm(ev.ringing, ev.text); break;
      case 'chime': if (!isLocal && !IN_APP) chime(); break;
      case 'presence': { const el = $('presence'); if (el) {
        const loc = ev.location || 'Away', age = ev.fix_age_min;
        const ago = (m) => m < 90 ? m + 'M' : m < 48 * 60 ? Math.round(m / 60) + 'H' : Math.round(m / 1440) + 'D';
        el.textContent = loc + (loc === 'Away' ? (age == null ? ' · no fix' : ' · fix ' + ago(age).toLowerCase() + ' old') : '');
        el.title = (age == null ? 'Your phone has not sent a location yet.' : 'Last location from your phone: ' + ago(age).toLowerCase() + ' ago.')
          + ' Delivery: ' + ev.delivery + (ev.laptop_active ? '' : ' (laptop idle)'); } break; }
      case 'status': if (ev.remove) delete S.status[ev.id]; else S.status[ev.id] = ev; renderStatus(); break;
      case 'model': { S.model = ev.model; const el = $('model'); if (el) { el.textContent = (ev.model || 'auto') + (ev.mode && ev.mode !== 'auto' ? ' · pinned' : ''); el.title = ev.reason || ''; } break; }
    }
  }

  // ---------------------------------------------------------------- Intelligence cards
  // Rendering lives in ui/cards.js, shared with the desktop app's card windows; this keeps the HUD's own bookkeeping.
  const CARDS = window.AtlasCards.create({ toast, onDismiss: () => countCards() });
  const { drawMap } = CARDS;
  function card(c) {
    S.cardData = S.cardData || new Map();
    if (c.id) S.cardData.set(c.id, c);
    const el = CARDS.upsert(els.cards, c, { replaying: S.replaying });
    if (!el) return;
    if (phone.matches && panel.classList.contains('collapsed')) panel.classList.add('fresh');
    if (S.onCard && !S.replaying) S.onCard();
    countCards();
  }
  // The line under the headline. It used to repeat the request, which the transcript already shows,
  // so instead it reports what is happening: which model has the turn, and how long it has been going.
  function paintClock() { if (!S.turnStart) return;
    els.sub.textContent = (S.model ? S.model + ' · ' : '') + ((Date.now() - S.turnStart) / 1000).toFixed(1) + 's'; }
  function startClock() { if (S.turnStart) return; S.turnStart = Date.now(); clearInterval(S.turnT); S.turnT = setInterval(paintClock, 100); paintClock(); }
  function stopClock() { clearInterval(S.turnT); S.turnT = null; paintClock(); S.turnStart = 0; }

  function countCards() {
    const ag = $('agenda');
    if (ag && !ag.hidden) return;              // the badge is showing the Up Next total
    const n = document.querySelectorAll('#cards .card:not(.leaving)').length;
    els.cardcount.textContent = String(n).padStart(2, '0');
  }
  CARDS.bindDismiss(els.cards);

  // ---------------------------------------------------------------- Event Inspector
  function tool(t) {
    let el = S.toolsById.get(t.id);
    if (!el) { if (!t.name) return; el = document.createElement('div'); el.className = 'tool'; S.toolsById.set(t.id, el); els.tools.appendChild(el);
      el.innerHTML = `<span class="tm">${new Date().toTimeString().slice(0, 5)}</span><span class="n"></span><span class="st"></span><span class="s"></span>`; }
    if (t.name) el.querySelector('.n').innerHTML = `${icon(toolIcon(t.name)).replace('<svg', '<svg style="width:12px;height:12px;vertical-align:-2px;margin-right:6px;color:var(--accent)"')}${esc(t.name)}`;
    if (t.summary !== undefined) { el.querySelector('.s').textContent = t.summary; el.querySelector('.s').title = t.summary; }
    el.className = 'tool ' + t.status; el.querySelector('.st').textContent = t.status === 'running' ? 'Running' : t.status === 'done' ? 'Reviewed' : 'Failed';
    els.toolcount.textContent = S.toolsById.size; els.tools.scrollTop = 1e6;
  }
  function setInspector(open) { els.inspector.classList.toggle('open', open); els.inspector.classList.toggle('closed', !open); localStorage.setItem('atlas.inspector', open ? '1' : '0'); document.body.dataset.insp = open ? 'on' : 'off'; }
  els.insptoggle.onclick = () => setInspector(!els.inspector.classList.contains('open'));
  els.inspclear.onclick = () => { S.toolsById.clear(); els.tools.innerHTML = ''; els.toolcount.textContent = '0'; };
  setInspector(localStorage.getItem('atlas.inspector') === '1');

  // Phone: the Intelligence panel is a drawer, closed until opened, so the reply text has the room.
  // Draggable dividers (laptop layout): the Intelligence panel's width, and the Event Inspector's height.
  const stage = $('stage'), vsplit = $('vsplit'), hsplit = $('hsplit');
  const keep = (k, v) => { try { v == null ? localStorage.removeItem(k) : localStorage.setItem(k, String(Math.round(v))); } catch (e) {} };
  const kept = (k) => { try { return parseFloat(localStorage.getItem(k)); } catch (e) { return NaN; } };
  const clamp = (v, lo, hi) => Math.min(Math.max(v, lo), Math.max(lo, hi));
  const splits = {
    w: { el: vsplit, key: 'atlas.panelw', axis: 'x', step: 24,
      apply: (px) => { px = clamp(px, 280, stage.clientWidth - 360); stage.style.setProperty('--panelw', px + 'px'); return px; },
      read: () => panel.getBoundingClientRect().width,
      at: (e) => stage.getBoundingClientRect().right - parseFloat(getComputedStyle(stage).paddingRight) - e.clientX - 7,
      grow: (dir) => -dir },
    h: { el: hsplit, key: 'atlas.insph', axis: 'y', step: 24,
      apply: (px) => { px = clamp(px, 120, panel.clientHeight - 200); els.inspector.style.setProperty('--insph', px + 'px'); return px; },
      read: () => els.inspector.getBoundingClientRect().height,
      at: (e) => panel.getBoundingClientRect().bottom - parseFloat(getComputedStyle(panel).paddingBottom) - e.clientY,
      grow: (dir) => -dir },
  };
  Object.values(splits).forEach((sp) => {
    const saved = kept(sp.key); if (saved) sp.apply(saved);
    let last = null;
    sp.el.addEventListener('pointerdown', (e) => {
      if (phone.matches) return;
      e.preventDefault(); sp.el.setPointerCapture(e.pointerId);
      sp.el.classList.add('active'); document.body.classList.add('resizing-' + sp.axis);
    });
    sp.el.addEventListener('pointermove', (e) => { if (sp.el.hasPointerCapture(e.pointerId)) last = sp.apply(sp.at(e)); });
    const done = (e) => {
      if (!sp.el.hasPointerCapture(e.pointerId)) return;
      sp.el.releasePointerCapture(e.pointerId); sp.el.classList.remove('active'); document.body.classList.remove('resizing-' + sp.axis);
      if (last != null) keep(sp.key, last); last = null;
    };
    sp.el.addEventListener('pointerup', done); sp.el.addEventListener('pointercancel', done);
    sp.el.addEventListener('dblclick', () => {           // back to the default size
      (sp.axis === 'x' ? stage : els.inspector).style.removeProperty(sp.axis === 'x' ? '--panelw' : '--insph'); keep(sp.key, null);
    });
    sp.el.addEventListener('keydown', (e) => {           // arrow keys nudge it
      const dir = { ArrowLeft: -1, ArrowUp: -1, ArrowRight: 1, ArrowDown: 1 }[e.key];
      if (!dir || (sp.axis === 'x') !== (e.key === 'ArrowLeft' || e.key === 'ArrowRight')) return;
      e.preventDefault(); keep(sp.key, sp.apply(sp.read() + sp.grow(dir) * sp.step));
    });
  });
  window.addEventListener('resize', () => Object.values(splits).forEach((sp) => { const v = kept(sp.key); if (v) sp.apply(v); }));

  // Weather, habits, connections and recent changes sit in the top bar, not in the Intelligence panel: that panel
  // only fills from what you ask for. Chips show the headline; clicking any of them (or the system dot) opens the detail.
  const sheet = $('sheet'), SHEET_ORDER = ['health', 'weather', 'habits', 'changes'];
  S.status = S.status || {};
  function renderStatus() {
    const box = $('chips');
    if (box) {
      box.innerHTML = ['weather', 'habits'].filter((k) => S.status[k] && S.status[k].chip)
        .map((k) => `<span class="sep"></span><button class="chip${S.status[k].alert ? ' alert' : ''}" data-sheet="1">${esc(S.status[k].chip)}</button>`).join('');
    }
    const h = S.status.health, dot = $('sysdot'), issue = $('issue');
    if (dot) dot.classList.toggle('warn', !!(h && h.alert));
    if (issue) issue.textContent = h && h.alert && h.chip ? '· ' + h.chip : '';
    if (!sheet.hidden) paintSheet();
  }
  function paintSheet() {
    const rows = SHEET_ORDER.map((k) => S.status[k]).filter(Boolean);
    const body = rows.length
      ? rows.map((x) => `<h4 class="${x.alert ? 'alert' : ''}">${esc(x.title)}</h4><ul>${(x.lines || []).map((l) => `<li>${esc(l)}</li>`).join('')}</ul>`).join('')
      : '<div class="none">Nothing to report yet.</div>';
    sheet.innerHTML = `<button id="sheetrefresh" title="Refresh">&#8635;</button>` + body;
  }
  function toggleSheet(open) { sheet.hidden = open === undefined ? !sheet.hidden : !open; if (!sheet.hidden) paintSheet(); }
  $('syschip').addEventListener('click', (e) => { e.stopPropagation(); toggleSheet(); });
  $('chips').addEventListener('click', (e) => { if (e.target.closest('[data-sheet]')) { e.stopPropagation(); toggleSheet(); } });
  document.addEventListener('click', (e) => { if (!sheet.hidden && !sheet.contains(e.target)) toggleSheet(false); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !sheet.hidden) toggleSheet(false); });
  // One button refreshes weather, habits, connections and recent changes on demand rather than
  // waiting for the next tick (up to ten minutes for weather). The result arrives the normal way,
  // as 'status' events over the socket, so this just kicks the refresh off and spins until it lands.
  sheet.addEventListener('click', (e) => {
    const btn = e.target.closest('#sheetrefresh');
    if (!btn) return;
    e.stopPropagation();
    btn.classList.add('spin');
    fetch('/api/status/refresh', { method: 'POST' })
      .catch(() => toast('REFRESH FAILED'))
      .finally(() => setTimeout(() => { const b = $('sheetrefresh'); if (b) b.classList.remove('spin'); }, 600));
  });

  function setPanel(open) { panel.classList.toggle('collapsed', !open); if (open) panel.classList.remove('fresh'); localStorage.setItem('atlas.panel', open ? '1' : '0'); }
  panel.querySelector('.ptitle').addEventListener('click', (e) => {
    if (e.target.closest('.ptab')) return;            // that's a tab, not the collapse handle
    if (phone.matches) setPanel(panel.classList.contains('collapsed'));
  });
  setPanel(localStorage.getItem('atlas.panel') === '1');

  // ---------------------------------------------------------------- Up Next tab
  // The board only holds what the current turn put there. This is the standing view: deadlines,
  // the next few days of diary, reminders still to fire, habits and anything he meant to ask.
  safely('up next tab', () => {
    const view = { cards: $('cards'), agenda: $('agenda') };
    const name = $('ptname'), note = $('pnote');
    let loaded = 0;

    function show(tab) {
      try { localStorage.setItem('atlas.ptab', tab); } catch (e) { /* private window */ }
      document.querySelectorAll('.ptab').forEach((b) => b.classList.toggle('on', b.dataset.tab === tab));
      view.cards.hidden = tab !== 'cards';
      view.agenda.hidden = tab !== 'agenda';
      name.textContent = tab === 'agenda' ? 'Up next' : 'Board';
      if (tab === 'agenda') { note.textContent = 'deadlines, diary and reminders'; load(); }
      else { note.textContent = 'live context'; countCards(); }
    }

    function load(force) {
      if (!force && Date.now() - loaded < 60000) return;
      if (!view.agenda.innerHTML) view.agenda.innerHTML = '<div id="aempty">Gathering…</div>';
      fetch('/api/agenda').then((r) => r.json()).then((d) => { loaded = Date.now(); paint(d); })
        .catch(() => { view.agenda.innerHTML = '<div id="aempty">Could not reach Atlas just now.</div>'; });
    }

    function paint(d) {
      els.cardcount.textContent = String(Math.min(d.count, 99)).padStart(2, '0');
      note.textContent = d.count ? d.count + ' things ahead · ' + d.generated : 'all clear · ' + d.generated;
      view.agenda.innerHTML = d.groups.map((g) => `<section class="ag">
        <div class="agh">${icon(g.icon)}<span>${esc(g.label)}</span><span class="agn">${g.items.length}</span></div>
        ${g.items.length
          ? `<ul class="agl">${g.items.map((it) => `<li${it.urgent ? ' class="warn"' : ''}>
               <span class="it">${esc(it.title)}</span>
               ${it.meta ? `<span class="im">${esc(it.meta)}</span>` : ''}
               ${it.sub ? `<span class="is">${esc(it.sub)}</span>` : ''}
               ${it.status ? `<span class="ist${it.urgent ? ' warn' : ''}">${esc(it.status)}</span>` : ''}</li>`).join('')}</ul>`
          : `<div class="ago">${esc(g.empty)}</div>`}
      </section>`).join('') + '<button id="arefresh" class="link">refresh</button>';
      $('arefresh').addEventListener('click', () => load(true));
    }

    document.querySelectorAll('.ptab').forEach((b) => b.addEventListener('click', () => show(b.dataset.tab)));
    show(localStorage.getItem('atlas.ptab') === 'agenda' ? 'agenda' : 'cards');
    // A new card belongs on the board, so jump back there rather than leaving it unseen.
    S.onCard = () => { if (!view.agenda.hidden) show('cards'); };
  });

  // ---------------------------------------------------------------- ambient motion
  // A slow parallax on the background wash, driven by the pointer. Written to CSS variables and
  // applied with transform only, so it composites on the GPU and never triggers layout.
  safely('ambient', () => {
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
    let tx = 0, ty = 0, cxp = 0, cyp = 0, raf = 0;
    addEventListener('pointermove', (e) => {
      tx = (e.clientX / innerWidth - 0.5) * 2;
      ty = (e.clientY / innerHeight - 0.5) * 2;
      if (!raf) raf = requestAnimationFrame(glide);
    }, { passive: true });
    function glide() {
      cxp += (tx - cxp) * 0.045;            // heavy easing: the wash drifts, it does not follow
      cyp += (ty - cyp) * 0.045;
      document.documentElement.style.setProperty('--px', (cxp * 26).toFixed(2) + 'px');
      document.documentElement.style.setProperty('--py', (cyp * 26).toFixed(2) + 'px');
      raf = (Math.abs(tx - cxp) > 0.002 || Math.abs(ty - cyp) > 0.002) ? requestAnimationFrame(glide) : 0;
    }
  });

  // ---------------------------------------------------------------- Claude allowance
  // Polled rather than pushed: it changes slowly and only when a turn completes, so a request a
  // minute is plenty and costs nothing when the panel is closed.

  // ---------------------------------------------------------------- settings
  // Everything here is per-browser and stored locally, so the panel keeps working with the
  // server down: the theme, the effects and the Inspector are pure client state. The switches
  // that need Atlas (microphone, voice) disable themselves when the socket is closed rather
  // than silently doing nothing.
  const PREFS = {
    get(k, d) { try { const v = localStorage.getItem('atlas.' + k); return v === null ? d : v; } catch (e) { return d; } },
    set(k, v) { try { localStorage.setItem('atlas.' + k, v); } catch (e) { /* private window */ } },
  };

  // The look follows the clock (home.js). Night is the one dark phase: the orb and the map tiles
  // take their cue from data-theme, which is set here whenever the phase changes.
  function syncPhase() {
    document.documentElement.setAttribute('data-theme', document.documentElement.dataset.phase === 'night' ? 'dark' : 'light');
    readOrbColours();
    document.querySelectorAll('#cards .card').forEach((el) => {
      const box = el.querySelector('.cmap');
      if (box && box._map) { const c = S.cardData && S.cardData.get(el.dataset.id); box._map.remove(); box.remove(); if (c) drawMap(el, c); }
    });
  }
  function setTheme(choice) { PREFS.set('theme', choice); if (window.AtlasHome) AtlasHome.setPhase(choice); }
  addEventListener('atlas:phase', syncPhase);
  syncPhase();

  // The grid and scanlines are off by default now; this only turns them back on for anyone who
  // wants the full console look. Driven by an attribute so the CSS owns the detail.
  function applyFx(want) { document.documentElement.setAttribute('data-fx', want ? 'on' : 'off'); }
  applyFx(PREFS.get('fx', '0') === '1');

  function refreshSettings() {
    const online = S.ws && S.ws.readyState === 1;
    const conn = $('set-conn');
    if (conn) { conn.textContent = online ? 'Connected' : 'Offline'; conn.style.color = online ? 'var(--accent)' : 'var(--off)'; }
    const m = $('set-model'); if (m) m.textContent = S.model ? S.model.toUpperCase() : '\u2014';
    const pr = $('set-presence'), pEl = $('presence'); if (pr && pEl) pr.textContent = pEl.textContent || '\u2014';
    for (const id of ['set-mic', 'set-voice']) {
      const el = $(id);
      if (el) { el.disabled = !online; el.title = online ? '' : 'Atlas is not running'; }
    }
    if (online) {
      fetch('/api/status').then((r) => r.json()).then((j) => {
        const w = $('set-whisper'); if (w) w.textContent = (j.whisper || '\u2014').toUpperCase();
      }).catch(() => {});
    }
  }

  const REMOTE = !['localhost', '127.0.0.1', '[::1]', ''].includes(location.hostname);
  const myMic = () => PREFS.get('mic', '1') === '1';
  const myVoice = () => PREFS.get('voice', '1') === '1';

  safely('settings panel', () => {
    const panelEl = $('settings');
    const open = (yes) => { if (panelEl) panelEl.hidden = !yes; if (yes) refreshSettings(); };
    on('gear', 'click', () => open(panelEl && panelEl.hidden));
    on('sclose', 'click', () => open(false));
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && panelEl && !panelEl.hidden) open(false); });

    const theme = $('set-theme');
    if (theme) { theme.value = PREFS.get('theme', 'auto'); theme.onchange = () => setTheme(theme.value); }

    const fx = $('set-fx');
    if (fx) { fx.checked = PREFS.get('fx', '0') === '1'; fx.onchange = () => { PREFS.set('fx', fx.checked ? '1' : '0'); applyFx(fx.checked); }; }

    const insp = $('set-insp');
    if (insp) { insp.checked = PREFS.get('inspector', '0') === '1'; insp.onchange = () => setInspector(insp.checked); }

    const clr = $('set-clear');
    if (clr) { clr.value = PREFS.get('clear_after', phone.matches ? '300' : '30'); clr.onchange = () => PREFS.set('clear_after', clr.value); }

    const micBox = $('set-mic');
    if (micBox) { if (REMOTE) micBox.checked = myMic(); micBox.onchange = () => (REMOTE ? setMyMic(micBox.checked) : send({ type: 'mic', listening: micBox.checked })); }
    const voiceBox = $('set-voice');
    if (voiceBox) {
      if (REMOTE) voiceBox.checked = myVoice();
      voiceBox.onchange = () => (REMOTE ? setMyVoice(voiceBox.checked)
                                        : send({ type: 'voice', muted: !voiceBox.checked }));
    }

    on('set-test', 'click', async () => {
      const b = $('set-test'); b.disabled = true; b.textContent = 'Sending\u2026';
      try {
        const r = await fetch('/api/internal/notify', { method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ text: 'Test from your Atlas settings.', title: 'Atlas' }) });
        b.textContent = (await r.text()).startsWith('pushed') ? 'Sent to your phone' : 'Phone push is not set up';
      } catch (e) { b.textContent = 'Atlas is not reachable'; }
      setTimeout(() => { b.disabled = false; b.textContent = 'Send a test notification to my phone'; }, 2600);
    });

    on('set-restart', 'click', async () => {
      const b = $('set-restart');
      if (b.dataset.armed !== '1') { b.dataset.armed = '1'; b.textContent = 'Click again to confirm'; setTimeout(() => { b.dataset.armed = '0'; b.textContent = 'Restart Atlas'; }, 4000); return; }
      b.dataset.armed = '0'; b.textContent = 'Restarting\u2026';
      try { await fetch('/api/internal/restart', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ reason: 'asked from settings' }) }); } catch (e) { /* it is going down */ }
      setTimeout(() => { b.textContent = 'Restart Atlas'; }, 5000);
    });
  });

  // ---------------------------------------------------------------- attachments
  // A photo, video or document handed over for context. Uploading only stages it; it is sent
  // with the next thing you say or type, so "what's wrong with this?" and the file arrive together.
  const ATT = [];
  const DOC_ICON = { pdf: 'PDF', doc: 'DOC', docx: 'DOC', txt: 'TXT', md: 'MD', csv: 'CSV', xls: 'XLS', xlsx: 'XLS', ppt: 'PPT', pptx: 'PPT' };
  function docLabel(name) {
    const ext = (name.split('.').pop() || '').toLowerCase();
    return DOC_ICON[ext] || 'DOC';
  }
  function renderAttached() {
    const box = $('attached');
    if (!ATT.length) { box.hidden = true; box.innerHTML = ''; return; }
    box.hidden = false;
    box.innerHTML = ATT.map((a, i) =>
      `<div class="at">${a.kind === 'image' ? `<img src="${a.thumb}" alt="">` : a.kind === 'video' ? '<div class="vid">▶</div>' : `<div class="vid doc">${docLabel(a.name)}</div>`}` +
      `<span><b>${esc(a.name)}</b></span><span class="x" data-i="${i}">✕</span></div>`).join('');
    box.querySelectorAll('.x').forEach((el) => {
      el.onclick = () => { ATT.splice(Number(el.dataset.i), 1); renderAttached(); send({ type: 'detach', index: Number(el.dataset.i) }); };
    });
  }
  async function upload(files) {
    for (const f of Array.from(files).slice(0, 4)) {
      const kind = f.type.startsWith('video') ? 'video' : f.type.startsWith('image') ? 'image' : 'document';
      const fd = new FormData();
      fd.append('file', f, f.name);
      toast(`SENDING ${f.name.slice(0, 28).toUpperCase()}…`);
      try {
        const r = await fetch('/api/attach', { method: 'POST', body: fd });
        const j = await r.json();
        if (!r.ok || j.error) { toast((j.error || 'upload failed').toUpperCase()); continue; }
        ATT.push({ name: f.name, kind, thumb: kind === 'image' ? URL.createObjectURL(f) : '', path: j.path });
        renderAttached();
        toast(kind === 'video' ? 'VIDEO ATTACHED' : kind === 'document' ? 'FILE ATTACHED' : 'IMAGE ATTACHED');
      } catch (e) { toast('UPLOAD FAILED'); }
    }
  }
  on('attach', 'click', () => { const f = $('filepick'); if (f) f.click(); });
  on('filepick', 'change', (e) => { upload(e.target.files); e.target.value = ''; });

  // Drag and drop anywhere on the page. dragleave fires constantly as the pointer crosses child
  // elements, so the overlay is driven by a counter rather than by the events alone.
  let dragDepth = 0;
  window.addEventListener('dragenter', (e) => { e.preventDefault(); if (++dragDepth === 1) $('drop').classList.add('on'); });
  window.addEventListener('dragover', (e) => e.preventDefault());
  window.addEventListener('dragleave', () => { if (--dragDepth <= 0) { dragDepth = 0; $('drop').classList.remove('on'); } });
  window.addEventListener('drop', (e) => {
    e.preventDefault(); dragDepth = 0; $('drop').classList.remove('on');
    if (e.dataTransfer && e.dataTransfer.files.length) upload(e.dataTransfer.files);
  });
  // Paste a screenshot straight in.
  window.addEventListener('paste', (e) => {
    const files = Array.from(e.clipboardData?.files || []);
    if (files.length) upload(files);
  });

  // ---------------------------------------------------------------- audio playback + mic capture (ui/voice.js)
  const { ensureAudio, enqueueAudio, stopAudio, chime, startCapture, stopCapture, releaseMic } = window.AtlasVoice(S, {
    send, setState, toast, afterCapture: () => startWake(),
    onCapture: (on) => { els.mic.classList.toggle('on', on); if (on) els.transcript.textContent = ''; },
  });
  let holdTimer = 0, held = false;
  els.mic.addEventListener('pointerdown', (e) => { e.preventDefault(); held = false; holdTimer = setTimeout(() => { held = true; startCapture({ manual: true }); }, 250); });
  els.mic.addEventListener('pointerup', (e) => { e.preventDefault(); clearTimeout(holdTimer); if (held) stopCapture(); else (S.capturing ? stopCapture() : startCapture({ auto: true, manual: true })); });
  // The orb said "click to talk" and did nothing; now it does, which matters most on a phone.
  on('orbwrap', 'click', (e) => { e.stopPropagation(); S.capturing ? stopCapture() : startCapture({ auto: true, manual: true }); });
  els.mic.addEventListener('pointerleave', () => { if (held && S.capturing) stopCapture(); });

  // ---------------------------------------------------------------- text input, stop
  // The question is not logged here: the server echoes it as a 'transcript' to every page, this one included.
  function sendText() { const t = els.input.value.trim(); if (!t) return; els.input.value = ''; els.transcript.textContent = t; S.answer = ''; els.answer.textContent = ''; send({ type: 'text', text: t, device: DEVICE }); }
  // Tap the centre to dismiss the last exchange immediately (when Atlas isn't mid-answer).
  document.getElementById('core').addEventListener('click', (e) => {
    if (e.target.closest('#orbwrap') || phone.matches) return;   // on a phone a tap is usually a scroll, and would wipe the reply
    if ((els.transcript.textContent || els.answer.textContent) && !['thinking', 'working', 'speaking', 'transcribing'].includes(S.state)) clearStage();
  });
  els.send.onclick = sendText; els.input.addEventListener('keydown', (e) => { if (e.key === 'Enter') sendText(); });
  // A ringing alarm gets its own bar with a big dismiss button, which is what you actually
  // want on a phone at 7am. Saying anything to Atlas stops it too.
  function setAlarm(ringing, text) {
    const bar = document.getElementById('alarmbar');
    if (!bar) return;
    if (ringing) { document.getElementById('alarmtext').textContent = text || 'Alarm'; bar.hidden = false; }
    else { bar.hidden = true; }
  }
  document.getElementById('alarmstop').onclick = () => { send({ type: 'text', text: "I'm up" }); setAlarm(false); };

  function interrupt() { send({ type: 'stop' }); S.queue = []; try { S.stopSrc && S.stopSrc.stop(); } catch (e) {} S.playing = false; toast('INTERRUPT SENT'); }
  els.stop.onclick = interrupt; els.stop.title = 'Interrupt Atlas (Esc)';
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') { e.preventDefault(); interrupt(); } });

  // ---------------------------------------------------------------- the microphone switch
  // One control for both listeners: the laptop's always-on wake word (the server closes that
  // device outright when this is off) and this tab's own "hey atlas" recogniser.
  let rec = null, wakeBlocked = false;
  // Any device that is not the laptop itself (the MacBook, the phone) keeps its own mic switch, saved on that
  // device. It never changes the laptop's microphone, and the laptop's switch never changes it.
  // (REMOTE, myMic and myVoice are defined above the settings panel, which needs them while it sets up.)
  // Speaking aloud is per-device too. The laptop talks through its own speakers; every other
  // device is sent the audio and plays it itself, so whether it does is that device's business.
  // Muting the phone in bed should not stop the laptop answering in the other room.
  function setMyVoice(on) {
    PREFS.set('voice', on ? '1' : '0');
    if (!on) { S.queue.length = 0; stopAudio(); }
    paintVoice(!on);
  }
  function paintVoice(muted) {
    const sv = $('set-voice'); if (sv) sv.checked = !muted;
    const b = $('voicebtn');
    if (b) {
      b.classList.toggle('on', muted);
      b.title = muted ? "Unmute Atlas' voice" : "Mute Atlas' voice (text only)";
    }
  }
  function setMyMic(on) { PREFS.set('mic', on ? '1' : '0'); setMic(on); const sm = $('set-mic'); if (sm) sm.checked = !!on; }
  function setMic(on) {
    S.micOn = !!on;
    els.wake.classList.toggle('on', S.micOn);
    document.body.dataset.mic = S.micOn ? 'on' : 'off';
    els.wake.title = S.micOn ? 'Microphone on \u00b7 click to stop listening' : 'Microphone OFF \u00b7 click to listen for "Hey Atlas"';
    els.mic.title = S.micOn ? 'Hold to talk, or tap to toggle' : 'Microphone off \u00b7 turn it on to talk';
    els.input.placeholder = S.micOn ? 'Listening \u00b7 speak naturally, or type here\u2026' : (phone.matches ? 'Type here, or tap the mic to talk' : 'Mic off \u00b7 type here, or tap Hey Atlas to listen');
    if (S.micOn) startWake(); else { stopWake(); releaseMic(); }
  }
  function startWake() {
    if (IN_APP) return;
    if (!S.micOn || S.capturing || rec || wakeBlocked) return;
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition; if (!SR) return;   // the laptop listener still covers it
    const born = performance.now(), wl = (m) => send({ type: 'client_log', text: 'wake ' + m + ' +' + Math.round(performance.now() - born) + 'ms' });
    rec = new SR(); rec.continuous = true; rec.interimResults = true; rec.lang = 'en-GB';
    rec.onresult = (e) => { for (let i = e.resultIndex; i < e.results.length; i++) { const t = e.results[i][0].transcript.toLowerCase();
      // While he is being spoken to, the recogniser hears Atlas through the speakers too, so the phrase is rarely at
      // the start of the transcript: look for an explicit "hey Atlas" anywhere, and cut the speech short when found.
      const talking = S.state === 'speaking' || S.playing;
      const hit = talking ? /(?:hey|hi|hello|ok|okay|hay)\s+atlas\b/.test(t) : /^\s*(?:(?:hey|hi|hello|ok|okay|hay|a)\s+)?atlas\b/.test(t);
      const cutIn = talking && S.convo && !hit ? ownWords(t) : '';
      if (cutIn) { S.queue = []; stopAudio(); S.playing = false; stopWake(); startCapture({ auto: true, prefix: cutIn }); return; }
      if (hit) {
        if (talking) { send({ type: 'stop' }); S.queue = []; stopAudio(); S.playing = false; }
        stopWake(); chime(); startCapture({ auto: true, wake: true }); return; } } };
    rec.onstart = () => wl('start'); rec.onaudiostart = () => wl('audio'); rec.onspeechstart = () => wl('speech');
    rec.onend = () => { wl('end state=' + S.state + ' cap=' + S.capturing + ' hidden=' + document.hidden); rec = null; if (S.micOn && !S.capturing) setTimeout(startWake, 400); };
    rec.onerror = (e) => { wl('error ' + e.error);
      if (e.error === 'not-allowed') { wakeBlocked = true; toast('TAB MIC BLOCKED \u00b7 TAP TO RETRY'); } };
    try { rec.start(); } catch (e) { rec = null; }
  }
  // Chrome silently drops the recogniser after sleep, a network blip or a tab switch; without this it stays dead until a reload.
  setInterval(() => { if (S.micOn && !rec && !S.capturing && !document.hidden) startWake(); }, 4000);
  // Safari refuses a restart that wasn't started by a tap; the next tap anywhere is that gesture, so don't stay blocked until a reload.
  document.addEventListener('pointerdown', () => { if (wakeBlocked) { wakeBlocked = false; startWake(); } }, true);
  // Voice mode. The recogniser also hears my own voice through the speakers, so a cut-in is only his
  // when it holds three or more words that are not in what I am saying; returns his words from the first of those.
  function ownWords(t) {
    const mine = new Set((S.answer || '').toLowerCase().match(/[a-z']+/g) || []), w = t.match(/[a-z']+/g) || [];
    const fresh = w.filter((x) => !mine.has(x));
    if (fresh.length < 3 || fresh.length < w.length / 2) return '';
    return w.slice(w.indexOf(fresh[0])).join(' ');
  }
  const convoBtn = $('convobtn');
  function setConvo(on) {
    S.convo = on; S.convoPending = on; convoBtn.classList.toggle('on', on);
    toast(on ? 'VOICE MODE · JUST TALK, CUT IN ANY TIME' : 'VOICE MODE OFF');
    if (on && !S.micOn) { if (REMOTE) setMyMic(true); else send({ type: 'mic', listening: true }); }
  }
  convoBtn.onclick = () => setConvo(!S.convo);
  // Reopen the mic once a reply has finished playing; settle for ~0.75 s so a late sentence isn't talked over.
  let settled = 0;
  setInterval(() => {
    const busy = S.capturing || S.starting || S.playing || S.queue.length || ['speaking', 'thinking', 'working', 'transcribing', 'listening'].includes(S.state);
    settled = S.convo && S.convoPending && S.micOn && !busy ? settled + 1 : 0;
    if (settled >= 3) { settled = 0; stopWake(); startCapture({ auto: true }); }
  }, 250);
  function stopWake() { send({ type: 'client_log', text: 'wake stopWake called, rec=' + !!rec + ' ' + (new Error().stack || '').split('\n').slice(1, 3).join('|') }); if (rec) { const r = rec; rec = null; r.onend = null; r.onresult = null; try { r.stop(); } catch (e) {} } }
  els.wake.onclick = () => { stopWake(); if (REMOTE) setMyMic(!S.micOn); else send({ type: 'mic', listening: !S.micOn }); };   // on the laptop the server echoes back and setMic applies it
  document.getElementById('voicebtn').onclick = () => {
    const muted = $('voicebtn').classList.contains('on');
    if (REMOTE) setMyVoice(muted); else send({ type: 'voice', muted: !muted });
  };

  // ---------------------------------------------------------------- orb
  const ctx = els.orb.getContext('2d');
  // The canvas was a fixed 520px stretched by CSS, which is soft on any HiDPI screen. Size it to
  // the real device pixels and scale the context, so one canvas unit stays one CSS pixel and every
  // coordinate below keeps working unchanged.
  let W = 520, H = 520;
  function sizeCanvas() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2.5);
    const r = els.orb.getBoundingClientRect();
    const cssW = Math.max(r.width || 420, 60), cssH = Math.max(r.height || 420, 60);
    els.orb.width = Math.round(cssW * dpr);
    els.orb.height = Math.round(cssH * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    // The orb was drawn for a 520-unit box; keep that frame whatever size it is on screen.
    const k = cssW / 520;
    ctx.scale(k, k);
    W = 520; H = 520 * (cssH / cssW);
  }
  sizeCanvas();
  addEventListener('resize', sizeCanvas);
  if (window.ResizeObserver) new ResizeObserver(sizeCanvas).observe(els.orb);
  function readOrbColours() {
    const css = getComputedStyle(document.documentElement);
    const rgb = (v) => {
      const m = (v || '').trim().match(/^#?([0-9a-f]{6})$/i);
      if (m) { const n = parseInt(m[1], 16); return `${n >> 16 & 255},${n >> 8 & 255},${n & 255}`; }
      const r = (v || '').match(/(\d+)\s*,\s*(\d+)\s*,\s*(\d+)/);
      return r ? `${r[1]},${r[2]},${r[3]}` : null;
    };
    ORB.a = rgb(css.getPropertyValue('--accent')) || ORB.a;
    const light = document.documentElement.getAttribute('data-theme') === 'light';
    // On white, a near-white waveform disappears, so it takes the accent instead of the highlight.
    ORB.hi = light ? ORB.a : '200,255,245';
    ORB.k = light ? 2.6 : 1;
  }
  readOrbColours();
  const cx = 260, cy = 260;
  const particles = Array.from({ length: 70 }, () => ({ a: Math.random() * Math.PI * 2, r: 150 + Math.random() * 90, s: (0.2 + Math.random() * 0.6) * (Math.random() < .5 ? 1 : -1), sz: 0.6 + Math.random() * 1.4 }));
  let t = 0, wavePhase = 0;
  const SPEED = { idle: 0.004, listening: 0.010, transcribing: 0.016, thinking: 0.022, working: 0.026, speaking: 0.012, offline: 0.002 };
  const GLOW = { idle: .35, listening: .8, transcribing: .7, thinking: .9, working: .9, speaking: 1, offline: .15 };
  let lastFrame = 0;
  function draw(now) {
    requestAnimationFrame(draw);
    // Advance by elapsed time, not by frame. Tying motion to frames means the orb runs fast on a
    // 120Hz panel and stutters whenever a frame is dropped; this keeps one speed everywhere.
    const dt = lastFrame ? Math.min((now - lastFrame) / 16.667, 3) : 1;
    lastFrame = now || 0;
    const st = S.state in SPEED ? S.state : 'idle';
    t += SPEED[st] * dt;
    S.level += (S.target - S.level) * (1 - Math.pow(0.75, dt));
    if (S.state !== 'speaking' && S.state !== 'listening' && !S.capturing) S.target *= Math.pow(0.9, dt);
    const glow = GLOW[st] * (0.85 + 0.15 * Math.sin(t * 3)) + S.level * 0.4;
    ctx.clearRect(0, 0, W, H);
    const g = ctx.createRadialGradient(cx, cy, 20, cx, cy, 250);
    g.addColorStop(0, `rgba(${ORB.a},${0.22 * glow * ORB.k})`); g.addColorStop(0.45, `rgba(${ORB.a},${0.05 * glow * ORB.k})`); g.addColorStop(1, 'rgba(0,0,0,0)');
    ctx.fillStyle = g; ctx.fillRect(0, 0, W, H);
    for (const p of particles) { p.a += p.s * SPEED[st] * 1.5; const x = cx + Math.cos(p.a) * p.r, y = cy + Math.sin(p.a) * p.r * 0.98; ctx.fillStyle = `rgba(${ORB.a},${(0.15 + 0.5 * glow * Math.random()) * ORB.k})`; ctx.beginPath(); ctx.arc(x, y, p.sz, 0, 7); ctx.fill(); }
    ctx.save(); ctx.translate(cx, cy); ctx.rotate(t * 0.6);
    for (let i = 0; i < 120; i++) { const a = (i / 120) * Math.PI * 2; const long = i % 10 === 0; ctx.strokeStyle = `rgba(${ORB.a},${(long ? 0.7 * glow : 0.28 * glow) * ORB.k})`; ctx.lineWidth = long ? 1.5 : 1;
      ctx.beginPath(); ctx.moveTo(Math.cos(a) * 228, Math.sin(a) * 228); ctx.lineTo(Math.cos(a) * (long ? 214 : 221), Math.sin(a) * (long ? 214 : 221)); ctx.stroke(); }
    ctx.restore();
    ctx.save(); ctx.translate(cx, cy);
    for (let k = 0; k < 3; k++) { const r = 196 - k * 18, dir = k % 2 ? -1 : 1, segs = 4 + k * 2; ctx.rotate(dir * t * (0.8 + k * 0.3)); ctx.lineWidth = k === 0 ? 3 : 1.5; ctx.strokeStyle = `rgba(${ORB.a},${(0.55 - k * 0.12) * glow * ORB.k})`;
      for (let s = 0; s < segs; s++) { const a0 = (s / segs) * Math.PI * 2, a1 = a0 + (Math.PI * 2 / segs) * (0.55 + 0.25 * Math.sin(t * 2 + s)); ctx.beginPath(); ctx.arc(0, 0, r, a0, a1); ctx.stroke(); } }
    ctx.restore();
    ctx.beginPath(); ctx.arc(cx, cy, 128 + S.level * 10, 0, 7); ctx.strokeStyle = `rgba(${ORB.a},${0.9 * glow * ORB.k})`; ctx.lineWidth = 2; ctx.shadowBlur = 24 * glow; ctx.shadowColor = `rgba(${ORB.a},.9)`; ctx.stroke(); ctx.shadowBlur = 0;
    const cg = ctx.createRadialGradient(cx, cy, 0, cx, cy, 128); cg.addColorStop(0, `rgba(${ORB.a},${(0.12 * glow + S.level * 0.25) * ORB.k})`); cg.addColorStop(1, 'rgba(0,0,0,0)'); ctx.fillStyle = cg; ctx.beginPath(); ctx.arc(cx, cy, 128, 0, 7); ctx.fill();
    wavePhase += (0.18 + S.level * 0.4) * dt; const amp = (st === 'idle' || st === 'offline' ? 4 : 10) + S.level * 60;
    ctx.beginPath(); for (let x = -100; x <= 100; x += 2) { const env = Math.exp(-(x * x) / 4500); const y = Math.sin(x * 0.11 + wavePhase) * amp * env + Math.sin(x * 0.23 - wavePhase * 1.3) * amp * 0.4 * env; x === -100 ? ctx.moveTo(cx + x, cy + y) : ctx.lineTo(cx + x, cy + y); }
    ctx.strokeStyle = `rgba(${ORB.hi},${0.9 * glow * ORB.k})`; ctx.lineWidth = 1.6; ctx.shadowBlur = 12; ctx.shadowColor = `rgba(${ORB.a},1)`; ctx.stroke(); ctx.shadowBlur = 0;
    if (st === 'thinking' || st === 'working' || st === 'transcribing') { ctx.save(); ctx.translate(cx, cy); ctx.rotate(t * 6); const sg = ctx.createConicGradient ? ctx.createConicGradient(0, 0, 0) : null; if (sg) { const sw = ORB.k > 1 ? ORB.a : '34,201,255'; sg.addColorStop(0, `rgba(${sw},0)`); sg.addColorStop(0.85, `rgba(${sw},0)`); sg.addColorStop(1, `rgba(${sw},${0.7 * ORB.k})`); ctx.strokeStyle = sg; ctx.lineWidth = 4; ctx.beginPath(); ctx.arc(0, 0, 150, 0, 7); ctx.stroke(); } ctx.restore(); }
  }
  safely('orb', () => requestAnimationFrame(draw));
  setState('offline');
  connect();          // opened last in the file, but nothing above it can now stop it running
})();
