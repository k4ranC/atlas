// The only bridge between a window's page and the app. Pages never get Node.
const { contextBridge, ipcRenderer } = require('electron');

// Which OS material sits behind this window (glass.js): the page drops its own frame and margin for it.
const material = (process.argv.find((a) => a.startsWith('--atlas-material=')) || '').split('=')[1] || '';
if (material && material !== 'none') {
  const mark = () => document.documentElement && document.documentElement.setAttribute('data-material', material);
  mark(); document.addEventListener('readystatechange', mark, { once: true });
}

contextBridge.exposeInMainWorld('atlasApp', {
  platform: process.platform,
  material,
  relay: (ev) => ipcRenderer.send('relay', ev),               // orb -> window manager: one websocket event
  online: (yes) => ipcRenderer.send('online', !!yes),
  voice: (on) => ipcRenderer.send('voice', !!on),               // whether Atlas speaks aloud on this machine, for the tray
  resize: (h) => ipcRenderer.send('resize', Math.round(h)),   // this window's content height
  hide: () => ipcRenderer.send('hide'),
  ready: () => ipcRenderer.send('ready'),                     // a window's page is ready for its cards
  gone: (id) => ipcRenderer.send('gone', id),                 // a card left this window
  pin: (on) => ipcRenderer.send('pin', !!on),
  closeAll: () => ipcRenderer.send('close-all'),              // the orb's button: every pop-out, pinned or not
  showAll: () => ipcRenderer.send('show-all'),                // a click on the pill: every pop-out comes to the front
  openHud: () => ipcRenderer.send('open-hud'),
  openDesk: () => ipcRenderer.send('open-desk'),
  onCommand: (fn) => ipcRenderer.on('command', (_e, cmd, arg) => fn(cmd, arg)),
});
