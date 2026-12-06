// Atlas desktop: a tray / menu-bar client of the Atlas server. The brain stays on the Windows laptop;
// this is one more screen for it, beside the web page and the phone, and never a replacement for them.
const { app, BrowserWindow, Tray, Menu, globalShortcut, ipcMain, screen, nativeImage, shell, session, net } = require('electron');
const path = require('path');
const fs = require('fs');
const { pathToFileURL } = require('url');
const glass = require('./glass');

const MAC = process.platform === 'darwin';
if (!app.requestSingleInstanceLock()) app.exit(0);

// ---------------------------------------------------------------- settings (per machine, outside the repo)
const SETTINGS = path.join(app.getPath('userData'), 'settings.json');
let settings = {};
try { settings = JSON.parse(fs.readFileSync(SETTINGS, 'utf8')); } catch { /* first run */ }
let saveT = 0;
function save() { clearTimeout(saveT); saveT = setTimeout(() => { try { fs.writeFileSync(SETTINGS, JSON.stringify(settings, null, 2)); } catch (e) { console.warn('settings', e); } }, 400); }

// Where the brain answers. The laptop is localhost to itself; any other machine must use the laptop's
// https (Tailscale serve) address, or the microphone and notifications are refused.
const SERVER = (process.env.ATLAS_SERVER || settings.server || (MAC ? '' : 'http://localhost:8765')).replace(/\/$/, '');
// Free on each OS: Ctrl+Alt+J/K/. belong to atlas/hotkeys.py, and on the Mac Ctrl+Option+Space switches input source.
const SHORTCUT = settings.shortcut || (MAC ? 'Command+Shift+Space' : 'Control+Alt+Enter');
const DESK_SHORTCUT = settings.deskShortcut || (MAC ? 'Command+Shift+Option+Space' : 'Control+Alt+Shift+Enter');   // the same, plus one more key

// ---------------------------------------------------------------- window placement, remembered per display
function displayFor(win) { return screen.getDisplayMatching(win.getBounds()); }
function remember(name, win) {
  const b = win.getBounds(), d = displayFor(win);
  settings.pos = settings.pos || {};
  settings.pos[name + '@' + d.id] = { x: b.x - d.workArea.x, y: b.y - d.workArea.y, w: b.width, h: b.height };   // relative, so a moved display still works
  settings.lastDisplay = settings.lastDisplay || {};
  settings.lastDisplay[name] = d.id;
  save();
}
// Where a window goes: where he last put that kind of window on that display, else fallback(workArea).
// display: the one to use when nothing is remembered (the orb's); step: how many like it are already
// open, so a second one is stepped off the first rather than hidden exactly behind it.
function placed(name, w, h, fallback, { display, step = 0, sized = false } = {}) {
  const all = screen.getAllDisplays();
  const d = all.find((x) => x.id === (settings.lastDisplay || {})[name]) || display || screen.getPrimaryDisplay();
  const p = (settings.pos || {})[name + '@' + d.id];
  const a = d.workArea;
  if (sized && p && p.w) { w = Math.min(p.w, a.width); h = Math.min(p.h, a.height); }   // a window he resizes keeps its size
  let x, y;
  if (p) { x = a.x + p.x - step * 26; y = a.y + p.y - step * 26; } else ({ x, y } = fallback(a, w, h));
  // never off-screen: a display that has gone (Sidecar unplugged) or a smaller one
  x = Math.min(Math.max(x, a.x), a.x + a.width - w);
  y = Math.min(Math.max(y, a.y), a.y + a.height - h);
  return { x, y, width: w, height: h };
}

// ---------------------------------------------------------------- the orb: always there, holds the one websocket
// The pill, plus (CSS-only look) room for its glow, which would otherwise be clipped into a visible box.
const ORB_W = 372 + 2 * glass.PAD, ORB_H = 72 + 2 * glass.PAD;
let orb = null, tray = null, online = false;

function makeOrb() {
  const b = placed('orb', ORB_W, ORB_H, (a, w, h) => ({ x: a.x + Math.round((a.width - w) / 2), y: a.y + a.height - h - 24 }));
  orb = new BrowserWindow(glass.windowOptions({
    ...b, resizable: false, maximizable: false, minimizable: false, fullscreenable: false,
    alwaysOnTop: true, skipTaskbar: true, show: false, title: 'Atlas',
    webPreferences: { preload: path.join(__dirname, 'preload.js'), spellcheck: false },
  }));
  glass.apply(orb, 22);
  glass.track(orb, b);
  orb.setAlwaysOnTop(true, 'floating');
  if (MAC) orb.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
  // Bundled, not served: when the laptop is asleep there is no server to load a page from.
  orb.loadFile(path.join(__dirname, 'orb', 'orb.html'), { query: { server: SERVER, shortcut: SHORTCUT } });
  orb.once('ready-to-show', () => { if (!settings.orbHidden) orb.showInactive(); });
  orb.on('moved', () => { if (glass.byHand(orb)) remember('orb', orb); });
  if (process.env.ATLAS_DEBUG) {
    orb.webContents.on('console-message', (e) => console.log('orb:', e.message));
    setTimeout(() => console.log('orb window', JSON.stringify(orb.getBounds()), 'visible=' + orb.isVisible()), 4000);
  }
  orb.on('close', (e) => { if (!app.quitting) { e.preventDefault(); hideOrb(); } });
}
function showOrb(focus) {
  if (!orb) return;
  settings.orbHidden = false; save();
  if (focus) { orb.show(); orb.focus(); orb.webContents.send('command', 'focus'); } else orb.showInactive();
}
function hideOrb() { if (orb) { orb.hide(); settings.orbHidden = true; save(); } }
function toggleOrb() { if (orb && orb.isVisible() && orb.isFocused()) hideOrb(); else showOrb(true); }

// The page reports its height; the pill grows from its bottom edge when it sits low on the screen
// (where it usually lives), from its top edge otherwise.
ipcMain.on('resize', (e, h) => {
  const win = BrowserWindow.fromWebContents(e.sender);
  if (!win) return;
  const b = glass.boundsOf(win), a = displayFor(win).workArea;
  h = Math.max(48, Math.min(h, Math.round(a.height * 0.7)));
  if (win._springTo) { const t = win._springTo; if (t.height > 24) { t.y += t.height - h; t.height = h; } return; }
  if (h === b.height) return;
  const low = b.y + b.height / 2 > a.y + a.height / 2;
  const y = low ? b.y + b.height - h : b.y;
  glass.place(win, { x: b.x, y: Math.max(a.y, Math.min(y, a.y + a.height - h)), width: b.width, height: h });
});
// Done with: back into the orb, then gone.
ipcMain.on('hide', (e) => {
  const win = BrowserWindow.fromWebContents(e.sender);
  if (!win || win.isDestroyed()) return;
  if (win === orb) return hideOrb();
  glass.shrinkInto(win, orb && orb.isVisible() ? orb.getBounds() : null, () => { if (!win.isDestroyed()) win.close(); });
});
ipcMain.on('open-hud', () => { if (SERVER) shell.openExternal(SERVER); });
ipcMain.on('close-all', () => { if (WM) WM.closeAll(); });
ipcMain.on('show-all', () => { if (WM) WM.showAll(); });
ipcMain.on('open-desk', () => { if (WM && SERVER && online) WM.openDesk(); });
ipcMain.on('online', (_e, yes) => { online = yes; paintTray(); });
let speakHere = true;   // the orb owns this; the tray only mirrors it
ipcMain.on('voice', (_e, on) => { speakHere = on; paintTray(); });
// Websocket events from the orb, routed to card, draft, activity and desk windows (windows.js).
let WM = null;
// The laptop's mic and voice switches, mirrored here so the tray can show and flip them.
const atlasState = { mic: null, muted: null };
ipcMain.on('relay', (_e, ev) => {
  if (ev.type === 'snapshot') { atlasState.mic = ev.mic ? !!ev.mic.listening : null; atlasState.muted = ev.voice ? !!ev.voice.muted : null; paintTray(); }
  else if (ev.type === 'mic') { atlasState.mic = !!ev.listening; paintTray(); }
  else if (ev.type === 'voice') { atlasState.muted = !!ev.muted; paintTray(); }
  if (WM && SERVER) WM.relay(ev);
});
const toAtlas = (obj) => { if (orb) orb.webContents.send('command', 'send', obj); };

// ---------------------------------------------------------------- tray / menu bar
function trayImage() {
  // The Mac's menu bar wants a template glyph it can tint; the Windows tray a coloured icon.
  const img = nativeImage.createFromPath(path.join(__dirname, 'icons', MAC ? 'trayTemplate.png' : 'tray.png'));
  if (MAC) img.setTemplateImage(true);
  return img.isEmpty() ? nativeImage.createFromPath(path.join(__dirname, '..', 'ui', 'icon.png')).resize({ width: 16, height: 16 }) : img;
}
function paintTray() {
  if (!tray) return;
  tray.setToolTip('Atlas · ' + (online ? 'connected' : SERVER ? "laptop's asleep" : 'no laptop address set'));
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: 'Show Atlas', accelerator: SHORTCUT, click: () => showOrb(true) },
    { label: 'Hide Atlas', click: hideOrb },
    { label: 'Open the desk', accelerator: DESK_SHORTCUT, enabled: online, click: () => WM && WM.openDesk() },
    { label: 'Bring windows forward', click: () => WM && WM.showAll() },
    { label: 'Tidy away unpinned windows', click: () => WM && WM.tidy() },
    { type: 'separator' },
    ...(LOCAL ? [] : [{ label: 'Speak replies on this ' + (MAC ? 'Mac' : 'computer'), type: 'checkbox', checked: speakHere,
      click: (i) => orb && orb.webContents.send('command', 'voice', i.checked) }]),
    { label: 'Open the full HUD in the browser', enabled: !!SERVER, click: () => shell.openExternal(SERVER) },
    // Atlas's own switches. On the laptop these replace its separate tray icon (desktop.python_tray: false).
    ...(online && atlasState.mic !== null ? [{ type: 'separator' },
      { label: 'Laptop microphone', type: 'checkbox', checked: atlasState.mic, click: (i) => toAtlas({ type: 'mic', listening: i.checked }) },
      { label: "Atlas' voice", type: 'checkbox', checked: !atlasState.muted, click: (i) => toAtlas({ type: 'voice', muted: !i.checked }) }] : []),
    { label: online ? 'Connected to ' + SERVER.replace(/^https?:\/\//, '') : SERVER ? "Laptop's asleep · reconnecting" : 'No laptop address set', enabled: false },
    { type: 'separator' },
    { label: 'Start at login', type: 'checkbox', enabled: app.isPackaged, checked: app.isPackaged && app.getLoginItemSettings().openAtLogin,
      click: (i) => app.setLoginItemSettings({ openAtLogin: i.checked }) },
    { label: 'Quit the Atlas app', click: () => { app.quitting = true; app.quit(); } },
    ...(LOCAL && online ? [{ label: 'Quit Atlas itself (the assistant)', click: quitAtlas }] : []),
  ]));
}

// ---------------------------------------------------------------- dev: try a branch's ui/ against the live brain
// ATLAS_UI_DIR=path/to/ui serves that checkout's files in place of the server's, so changes can be
// tested on both machines before they are merged into what the running Atlas serves.
function devUi() {
  const dir = process.env.ATLAS_UI_DIR;
  if (!dir || !SERVER) return;
  const origin = new URL(SERVER).origin;
  for (const scheme of ['http', 'https']) {
    session.defaultSession.protocol.handle(scheme, (req) => {
      const u = new URL(req.url);
      if (u.origin === origin) {
        const f = path.join(dir, u.pathname === '/' ? 'index.html' : decodeURIComponent(u.pathname));
        if (f.startsWith(path.resolve(dir)) && fs.existsSync(f) && fs.statSync(f).isFile()) return net.fetch(pathToFileURL(f).href);
      }
      return net.fetch(req, { bypassCustomProtocolHandlers: true });
    });
  }
}

// Stop the assistant on this machine, as its own tray's Quit did. Only the laptop can ask (server.py checks).
const LOCAL = /^http:\/\/(localhost|127\.0\.0\.1)(:|$)/.test(SERVER);
function quitAtlas() { net.fetch(SERVER + '/api/internal/quit', { method: 'POST' }).catch(() => {}); }

// The built app runs this checkout's code (build.js): when a git pull changes it, start again on the new code.
function restartOnUpdate() {
  if (!app.isPackaged) return;
  let t = 0;
  const again = () => { clearTimeout(t); t = setTimeout(() => { app.relaunch(); app.quitting = true; app.exit(0); }, 3000); };
  for (const dir of [__dirname, path.join(__dirname, 'orb')]) {
    try { fs.watch(dir, (_ev, f) => { if (/\.(js|html|css)$/.test(f || '')) again(); }); } catch (e) { console.warn('atlas: cannot watch ' + dir, e.message); }
  }
}

app.whenReady().then(() => {
  if (!MAC) app.setAppUserModelId('com.atlas.desktop');
  // The first time the built app runs, it starts at login from then on; the tray turns that off.
  // (Not on a test run of a branch, ATLAS_UI_DIR, whose build will not be the one he keeps.)
  if (app.isPackaged && !settings.loginSet && !process.env.ATLAS_UI_DIR) { app.setLoginItemSettings({ openAtLogin: true }); settings.loginSet = true; save(); }
  restartOnUpdate();
  glass.followTheClock(); setInterval(glass.followTheClock, 60000);
  if (MAC && app.dock) app.dock.hide();   // a menu-bar app, not a dock app
  devUi();
  // Mic for talking from this machine; notifications. Everything else a page asks for is refused.
  session.defaultSession.setPermissionRequestHandler((_wc, perm, cb) => cb(['media', 'notifications', 'clipboard-sanitized-write'].includes(perm)));
  tray = new Tray(trayImage());
  if (!MAC) tray.on('click', toggleOrb);   // on the Mac a menu-bar click opens the menu, as everywhere else there
  paintTray();
  makeOrb();
  WM = require('./windows')({ server: SERVER, preload: path.join(__dirname, 'preload.js'), placed, remember,
    orbWindow: () => orb, device: MAC ? 'MacBook' : 'Windows laptop', debug: !!process.env.ATLAS_DEBUG });
  if (!globalShortcut.register(SHORTCUT, toggleOrb)) console.warn('atlas: shortcut ' + SHORTCUT + ' is taken by another app');
  if (!globalShortcut.register(DESK_SHORTCUT, () => WM && online && WM.openDesk())) console.warn('atlas: shortcut ' + DESK_SHORTCUT + ' is taken by another app');
  if (process.env.ATLAS_DEBUG_HUD) {   // dev: the full web HUD at a given width, its console in stdout, a screenshot to ATLAS_DEBUG_SHOT
    const [w, h] = process.env.ATLAS_DEBUG_HUD.split('x').map(Number);
    const hud = new BrowserWindow({ width: w || 1280, height: h || 860, show: true });
    hud.webContents.on('console-message', (e) => { if (e.level !== 'info' && e.level !== 'debug') console.log('hud ' + e.level + ':', e.message); });
    hud.loadURL(SERVER);
    if (process.env.ATLAS_DEBUG_SHOT) setTimeout(async () => fs.writeFileSync(process.env.ATLAS_DEBUG_SHOT, (await hud.webContents.capturePage()).toPNG()), 6000);
  }
  screen.on('display-removed', () => { if (orb) glass.place(orb, placed('orb', ORB_W, glass.boundsOf(orb).height, (a, w, h) => ({ x: a.x + Math.round((a.width - w) / 2), y: a.y + a.height - h - 24 }))); });
});
app.on('second-instance', () => showOrb(true));
app.on('before-quit', () => { app.quitting = true; });
app.on('will-quit', () => globalShortcut.unregisterAll());
app.on('window-all-closed', () => { /* stay in the tray */ });
