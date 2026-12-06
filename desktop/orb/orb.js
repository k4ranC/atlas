/* The orb: Atlas's state and live reply, a text box, push-to-talk. It holds the app's one websocket
   and hands every event to the window manager in main.js. Bundled with the app, so it can say the
   laptop is asleep when there is no server to load anything from. */
(() => {
  const $ = (id) => document.getElementById(id);
  const q = new URLSearchParams(location.search);
  const SERVER = q.get('server') || '';
  const app = window.atlasApp || { relay() {}, online() {}, resize() {}, hide() {}, openHud() {}, openDesk() {}, onCommand() {}, platform: '' };
  const LOCAL = /^https?:\/\/(localhost|127\.0\.0\.1|\[::1\])(:|\/|$)/.test(SERVER);   // the laptop itself speaks and listens on its own
  const STATUS = { idle: 'Ready', listening: 'Listening', transcribing: 'Transcribing', thinking: 'Thinking',
    working: 'Working', speaking: 'Speaking', offline: "Laptop's asleep" };
  const PREFS = { get(k, d) { try { const v = localStorage.getItem('atlas.' + k); return v === null ? d : v; } catch (e) { return d; } },
                  set(k, v) { try { localStorage.setItem('atlas.' + k, v); } catch (e) {} } };

  // The same fields app.js keeps, because ui/voice.js works on this object directly.
  const S = { ws: null, state: 'offline', audioCtx: null, queue: [], playing: false, capturing: false, starting: false,
    micOn: PREFS.get('mic', '1') === '1', target: 0, convo: false, open: false, answer: '' };
  let V = null, retry = 1500, clearT = 0;

  const els = { status: $('status'), said: $('said'), reply: $('reply'), input: $('input') };
  const HINT = 'Click the orb to talk · ' + (q.get('shortcut') || '').replace('Command', '⌘').replace('Control', 'Ctrl').replace(/\+/g, ' ');

  // ---------------------------------------------------------------- size: the window follows the pill
  const pill = $('pill');
  new ResizeObserver(() => app.resize(pill.offsetHeight + 2 * parseFloat(getComputedStyle(document.body).paddingTop))).observe(pill);

  // ---------------------------------------------------------------- state and the orb's light
  function setState(s) {
    S.state = s; document.body.dataset.state = s;
    els.status.textContent = s === 'offline' && !SERVER ? 'No laptop address set' : STATUS[s] || s;
    els.said.dataset.hint = s !== 'offline' ? HINT : SERVER ? "I'll reconnect by myself when it wakes" : 'Add "server" to the app\'s settings.json';
    clearTimeout(clearT);
    if (s === 'idle') clearT = setTimeout(() => { if (S.state === 'idle') clearReply(); }, Number(PREFS.get('clear_after', '30')) * 1000);
    kick();
  }
  function clearReply() { S.answer = ''; els.reply.textContent = ''; els.said.textContent = ''; document.body.classList.remove('has-reply'); }
  function showReply(t) { els.reply.textContent = t; document.body.classList.toggle('has-reply', !!t); els.reply.scrollTop = 1e6; }

  // The light follows the voice level only while someone is talking; idle, nothing runs at all.
  const calm = matchMedia('(prefers-reduced-motion: reduce)');
  let lv = 0, raf = 0;
  function kick() { if (!raf && !calm.matches) raf = requestAnimationFrame(frame); }
  function frame() {
    lv += (S.target - lv) * 0.25;
    document.documentElement.style.setProperty('--lv', lv.toFixed(3));
    const live = S.capturing || S.playing || S.target > 0.002 || lv > 0.004;
    raf = live ? requestAnimationFrame(frame) : 0;
    if (!live) document.documentElement.style.setProperty('--lv', '0');
  }

  // ---------------------------------------------------------------- websocket
  function connect() {
    if (!SERVER) { setState('offline'); return; }
    let ws;
    try { ws = new WebSocket(SERVER.replace(/^http/, 'ws') + '/ws'); } catch (e) { return later(); }
    ws.binaryType = 'arraybuffer';
    ws.onopen = () => { retry = 1500; app.online(true); loadVoice(); };
    ws.onclose = () => { if (S.ws === ws) { S.ws = null; app.online(false); setState('offline'); later(); } };
    ws.onmessage = (m) => { let ev; try { ev = JSON.parse(m.data); } catch (e) { return; } handle(ev); };
    S.ws = ws;
  }
  // Calm, growing retries: a sleeping laptop is normal, not an emergency.
  function later() { setTimeout(connect, retry); retry = Math.min(retry * 1.6, 30000); }
  // which machine this is, named as voice.js names it, so only this one opens the answer's windows
  const DEVICE = /iPhone|Android/.test(navigator.userAgent) ? 'phone' : /Macintosh/.test(navigator.userAgent) && !navigator.maxTouchPoints ? 'MacBook' : /Windows/.test(navigator.userAgent) ? 'Windows laptop' : 'phone';
  function send(obj) { if (S.ws && S.ws.readyState === 1) S.ws.send(JSON.stringify(obj)); }

  // voice.js comes from the server, so the orb talks exactly the way the web page does.
  function loadVoice() {
    if (V || document.getElementById('voicejs')) return;
    const s = document.createElement('script');
    s.id = 'voicejs'; s.src = SERVER + '/voice.js?v=' + Date.now();
    s.onload = () => {
      V = window.AtlasVoice(S, { send, setState, toast,
        afterCapture() {},   // no "hey atlas" here: Electron has no speech recogniser; the laptop's own mic keeps its wake word
        onCapture(on) { $('orb').classList.toggle('on', on); if (on) { els.said.textContent = ''; showReply(''); } kick(); } });
    };
    s.onerror = () => { s.remove(); };
    document.head.appendChild(s);
  }
  function toast(t) { els.said.textContent = t; }

  function handle(ev) {
    if (ev.type !== 'audio' && ev.type !== 'level') app.relay(ev);
    switch (ev.type) {
      case 'snapshot': setState(ev.state || 'idle'); if (LOCAL && ev.voice) paintVoice(!!ev.voice.muted); break;
      case 'voice': if (LOCAL) paintVoice(!!ev.muted); break;
      case 'state': setState(ev.state); break;
      case 'transcript': S.open = true; S.answer = ''; showReply(''); els.said.textContent = (ev.speaker ? ev.speaker + ': ' : '') + ev.text; break;
      // Background checks reply with no question asked here; they belong to the HUD's log, not the orb.
      case 'assistant_delta': if (!S.open) break; S.answer += ev.text; showReply(S.answer); break;
      case 'assistant_done': if (!S.open) break; if (ev.text) S.answer = ev.text; showReply(S.answer); S.open = false; break;
      case 'level': if (ev.who === 'atlas' || (ev.who === 'mic' && !S.capturing)) { S.target = ev.v; kick(); } break;
      case 'audio': if (!LOCAL && V && PREFS.get('voice', '1') === '1' && !S.capturing) { V.enqueueAudio(ev); kick(); } break;
      case 'chime': if (!LOCAL && V) V.chime(); break;
      case 'listen': if (!LOCAL && V && S.micOn) { const go = () => (S.playing || S.queue.length) ? setTimeout(go, 200) : setTimeout(() => V.startCapture({ auto: true }), 300); setTimeout(go, 400); } break;
      case 'toast': toast(ev.text); break;
      case 'alarm': $('alarm').hidden = !ev.ringing; $('alarmtext').textContent = ev.text || 'Alarm'; break;
    }
  }

  // ---------------------------------------------------------------- controls
  function talk() {
    if (!V) { toast(S.ws ? 'Talking needs the laptop updated' : "Laptop's asleep"); return; }
    S.capturing ? V.stopCapture() : V.startCapture({ auto: true, manual: true });
  }
  $('orb').addEventListener('click', talk);
  $('ask').addEventListener('submit', (e) => {
    e.preventDefault();
    const t = els.input.value.trim(); if (!t) return;
    if (!S.ws || S.ws.readyState !== 1) { toast("Laptop's asleep: that didn't send"); return; }
    els.input.value = ''; send({ type: 'text', text: t, device: DEVICE });
  });
  $('close').addEventListener('click', () => app.hide());
  // Speaking aloud: the laptop mutes its own speakers on the server; any other machine just stops playing here.
  function paintVoice(muted) {
    document.body.classList.toggle('quiet', muted);
    $('voice').title = muted ? "Let Atlas speak aloud" : "Mute Atlas' voice (text only)";
    app.voice && app.voice(!muted);
  }
  function setVoice(on) {
    if (LOCAL) { send({ type: 'voice', muted: !on }); return; }
    PREFS.set('voice', on ? '1' : '0');
    if (!on) { S.queue.length = 0; if (V) V.stopAudio(); }
    paintVoice(!on);
  }
  $('voice').addEventListener('click', () => setVoice(document.body.classList.contains('quiet')));
  if (!LOCAL) paintVoice(PREFS.get('voice', '1') !== '1');
  $('clearwin').addEventListener('click', () => app.closeAll && app.closeAll());
  $('hud').addEventListener('click', () => (S.ws ? app.openDesk() : toast("Laptop's asleep")));
  $('alarmstop').addEventListener('click', () => { send({ type: 'text', text: "I'm up" }); $('alarm').hidden = true; });
  document.addEventListener('pointerdown', () => { try { V && V.ensureAudio(); } catch (e) {} });
  pill.addEventListener('pointerdown', () => app.showAll && app.showAll());
  document.addEventListener('keydown', (e) => {
    if (e.key !== 'Escape') return;
    if (['thinking', 'working', 'speaking'].includes(S.state)) { send({ type: 'stop' }); S.queue = []; if (V) V.stopAudio(); }
    else app.hide();
  });
  // The text box shows while the window has focus, and folds away when it doesn't.
  window.addEventListener('focus', () => document.body.classList.add('focused'));
  window.addEventListener('blur', () => { if (!els.input.value) document.body.classList.remove('focused'); });
  app.onCommand((cmd, arg) => {
    if (cmd === 'focus') { document.body.classList.add('focused'); els.input.focus(); }
    if (cmd === 'talk') talk();
    if (cmd === 'send') send(arg);   // the tray's switches, over this window's websocket
    if (cmd === 'voice') setVoice(!!arg);
  });

  connect();   // the page starts as "Connecting"; only a failed attempt says the laptop is asleep
})();
