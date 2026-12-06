// The window manager: card, draft, activity and desk windows, opened by what arrives over the websocket.
//
//   card                 -> a window per group (card.group, else mail / deadlines / route / weather by
//                           what the card is), else one per card. Updates redraw in place.
//   card with a draft    -> its own focused window with the editable fields
//   card with triage     -> its own window
//   card.remove          -> taken out of its window; a window with nothing left closes
//
// Cards already on the board when the app connects are not news and open nothing. An update to one
// of those opens a window only while a turn is running (it is part of the answer), never for a
// background refresh. Closing a window dismisses its cards here, the same as the x on a HUD card.
// Unpinned windows tidy themselves away after LINGER_MIN untouched; pinned ones stay, on top.
const { BrowserWindow, ipcMain, screen } = require('electron');
const glass = require('./glass');

const LINGER_MIN = 15;
const ACTIVE = new Set(['transcribing', 'thinking', 'working', 'speaking']);

module.exports = function windowManager({ server, preload, placed, remember, orbWindow, device, debug }) {
  const wins = new Map();      // key -> { win, kind, ids, pinned, touched, ready, queue }
  const byCard = new Map();    // card id -> key
  let known = new Set();       // card ids on the board at connect time
  let busy = false;
  // Whether he is at this machine: set by each request's `device` (the machine he typed or spoke on).
  // Answers open windows only where he asked; scheduled turns go wherever he last was.
  let here = true;

  // Which window a card belongs in. The name before ':' is the group, and positions are remembered per group.
  function keyFor(c) {
    if (c.draft) return 'draft:' + c.id;
    if (c.triage) return 'triage:' + c.id;
    if (c.group) return 'group:' + c.group;
    const id = String(c.id || '');
    if (c.map || /^navigation|route|directions/.test(id)) return 'route';
    if (c.icon === 'mail' || /mail|inbox/.test(id)) return 'mail';
    if (c.icon === 'weather' || /weather/.test(id)) return 'weather';
    if (c.icon === 'clock' || /deadline|due/.test(id)) return 'deadlines';
    return 'card:' + id;
  }
  const groupOf = (key) => key.split(':')[0];
  const TITLES = { draft: 'Draft', triage: 'Inbox', route: 'Route', mail: 'Mail', weather: 'Weather', deadlines: 'Deadlines' };

  // A floating window that comes out of the orb. Cards stack just above it, right edges aligned, each new
  // one stepped up and across; the activity window sits beside it on the left, so the two never cover each other.
  function open(key, { page, width, title, align = 'right', focus = false, spell = false }) {
    const kind = groupOf(key);
    const H = 220;
    const n = [...wins.values()].filter((e) => e.kind !== 'desk').length;
    const orb = orbWindow() && orbWindow().isVisible() ? orbWindow() : null;
    const b = placed('win:' + kind, width, H, (a, w, h) => {
      const o = orb ? orb.getBounds() : { x: a.x + a.width - w - 24, y: a.y + a.height - 24, width: w };
      if (align === 'left') return { x: o.x - w - 10, y: o.y + (o.height || 0) - h };
      return { x: o.x + o.width - w - 8 - n * 26, y: o.y - h - 4 - n * 26 };
    }, { display: orb ? screen.getDisplayMatching(orb.getBounds()) : undefined,
         step: [...wins.values()].filter((e) => e.kind === kind).length });
    const win = new BrowserWindow(glass.windowOptions({
      ...b, resizable: false, maximizable: false, minimizable: false, fullscreenable: false,
      skipTaskbar: true, show: false, title: 'Atlas · ' + title, webPreferences: { preload, spellcheck: spell },
    }));
    glass.apply(win, 18);
    glass.track(win, b);
    const e = { win, kind, key, ids: new Set(), pinned: false, touched: Date.now(), ready: false, queue: [] };
    wins.set(key, e);
    win.loadURL(server + page);
    win.once('ready-to-show', () => {
      // grow to the height the page has already reported (main.js 'resize'), not the 220 it opened at,
      // or a tall card (a route with its map) stays cut off at the bottom
      glass.growFrom(win, glass.boundsOf(win), orb && orb.isVisible() ? orb.getBounds() : null);
      if (focus) { win.show(); win.focus(); } else win.showInactive();
    });
    win.on('moved', () => { if (glass.byHand(win)) { remember('win:' + kind, win); e.touched = Date.now(); } });
    win.on('focus', () => { e.touched = Date.now(); });
    win.on('closed', () => { wins.delete(key); for (const id of e.ids) if (byCard.get(id) === key) byCard.delete(id); });
    if (debug) win.webContents.on('console-message', (m) => console.log(kind + ':', m.message));
    return e;
  }
  function openCards(key, c) {
    const kind = groupOf(key), title = c.group || TITLES[kind] || '';
    return open(key, { page: '/desktop/cards.html?' + new URLSearchParams({ key, title }), title: title || c.kicker || 'Card',
      width: (kind === 'draft' ? 432 : kind === 'triage' ? 452 : 372) + (glass.PAD ? 28 : 0), focus: kind === 'draft', spell: kind === 'draft' });
  }

  // The tools of the turn under way. Opens on the first one; told 'done' when the turn ends, it closes itself.
  function activity(t) {
    if (/^toolsearch$/i.test(t.name || '') || !here) return;   // Claude Code loading its own tools: no window for that
    let e = wins.get('activity');
    if (!e) {
      if (!t.name || (t.status && t.status !== 'running')) return;   // a late update for a window already gone
      e = open('activity', { page: '/desktop/activity.html', width: 332 + (glass.PAD ? 28 : 0), title: 'Working', align: 'left' });
    }
    send(e, 'tool', t);
  }

  // The desk: one ordinary, resizable window (the HUD page showing the desk alone), opened only when asked.
  function openDesk() {
    const ex = wins.get('desk');
    if (ex) { if (ex.win.isMinimized()) ex.win.restore(); ex.win.show(); ex.win.focus(); return; }
    const orb = orbWindow();
    const b = placed('desk', 1180, 800, (a, w, h) => ({ x: a.x + Math.round((a.width - w) / 2), y: a.y + Math.round((a.height - h) / 2) }),
      { display: orb ? screen.getDisplayMatching(orb.getBounds()) : undefined, sized: true });
    const win = new BrowserWindow({
      ...b, minWidth: 720, minHeight: 520, show: false, title: 'Atlas · Desk', backgroundColor: '#FDECD4',
      icon: require('path').join(__dirname, '..', 'ui', 'icon.png'),
      titleBarStyle: 'hidden',
      ...(process.platform === 'darwin' ? { trafficLightPosition: { x: 16, y: 13 } }
        : { titleBarOverlay: { color: '#00000000', symbolColor: '#6B5A50', height: 40 } }),
      webPreferences: { preload, spellcheck: true },
    });
    const e = { win, kind: 'desk', key: 'desk', ids: new Set(), pinned: true, touched: Date.now(), ready: true, queue: [] };
    wins.set('desk', e);
    win.loadURL(server + '/?app=desk');
    win.once('ready-to-show', () => { win.show(); win.focus(); });
    for (const ev of ['moved', 'resized']) win.on(ev, () => remember('desk', win));
    win.on('closed', () => wins.delete('desk'));
    if (debug) win.webContents.on('console-message', (m) => { if (m.level !== 'info' && m.level !== 'debug') console.log('desk:', m.message); });
  }

  function send(e, cmd, arg) {
    if (!e.ready) { e.queue.push([cmd, arg]); return; }
    e.win.webContents.send('command', cmd, arg);
  }

  function card(c) {
    const key = byCard.get(c.id);
    if (c.remove) { known.delete(c.id); if (key && wins.has(key)) send(wins.get(key), 'card', c); return; }   // gone from the board: if it comes back, that's news
    if (!here) return;   // he asked on another machine: the answer is shown there, not here
    if (!key && known.has(c.id) && !busy) return;   // a background refresh of something already on the board
    known.add(c.id);
    const k = key && wins.has(key) ? key : keyFor(c);
    const e = wins.get(k) || openCards(k, c);
    e.ids.add(c.id); byCard.set(c.id, k); e.touched = Date.now();
    send(e, 'card', c);
  }

  // ---------------------------------------------------------------- from the windows
  const entry = (wc) => [...wins.values()].find((e) => e.win.webContents === wc);
  ipcMain.on('ready', (ev) => {
    const e = entry(ev.sender); if (!e) return;
    e.ready = true;
    for (const [cmd, arg] of e.queue.splice(0)) e.win.webContents.send('command', cmd, arg);
  });
  ipcMain.on('gone', (ev, id) => { const e = entry(ev.sender); if (e) { e.ids.delete(id); if (byCard.get(id) === e.key) byCard.delete(id); } });
  ipcMain.on('pin', (ev, on) => {
    const e = entry(ev.sender); if (!e) return;
    e.pinned = !!on; e.touched = Date.now();
    e.win.setAlwaysOnTop(e.pinned, 'floating');
  });

  // Unpinned windows nobody has touched for a while have done their job.
  const tidyT = setInterval(() => {
    const cutoff = Date.now() - LINGER_MIN * 60000;
    for (const e of wins.values()) if (!e.pinned && e.kind !== 'draft' && e.kind !== 'desk' && e.kind !== 'activity' && e.touched < cutoff && !e.win.isFocused()) e.win.close();
  }, 60000);
  tidyT.unref && tidyT.unref();

  return {
    relay(ev) {
      switch (ev.type) {
        case 'snapshot':
          known = new Set((ev.cards || []).map((c) => c.id));
          busy = ACTIVE.has(ev.state);
          break;
        case 'state':
          busy = ACTIVE.has(ev.state);
          if (ev.state === 'idle' && wins.has('activity')) send(wins.get('activity'), 'done');
          break;
        case 'transcript': if (ev.device) here = ev.device === device; break;
        case 'card': card(ev); break;
        case 'tool': activity(ev); break;
      }
    },
    openDesk,
    tidy() { for (const e of wins.values()) if (!e.pinned && e.kind !== 'desk') e.win.close(); },
    closeAll() { for (const e of wins.values()) if (e.kind !== 'desk') e.win.close(); },
    // Briefly always-on-top is what makes Windows actually lift a window over another app's.
    showAll() {
      for (const e of wins.values()) {
        const w = e.win; if (w.isDestroyed()) continue;
        if (w.isMinimized()) w.restore();
        w.showInactive(); w.setAlwaysOnTop(true, 'floating'); w.moveTop();
        if (!e.pinned) w.setAlwaysOnTop(false);
      }
    },
    count: () => wins.size,
  };
};
