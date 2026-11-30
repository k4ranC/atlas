// The material behind every floating window, and the motion they move with.
//
//   Mac, macOS 26+   native Liquid Glass (NSGlassEffectView, through electron-liquid-glass)
//   Mac, older       vibrancy
//   Windows 11       Acrylic: a frameless, non-transparent window, so Windows rounds it, borders it and
//                    shadows it itself (a transparent window loses all three, and its alpha reads far
//                    lighter than the CSS says)
//   anything else    'none': a transparent window and the CSS pill (the stage 1 look)
//
// A window with a material IS its glass: the page draws no margin, outer shadow or rounded box of its
// own, only a tint, the bright edge and the content. Pages learn which via html[data-material].
const { nativeTheme, systemPreferences } = require('electron');
const os = require('os');

const MAC = process.platform === 'darwin';
let liquid = null;
if (MAC && Number(os.release().split('.')[0]) >= 25) {           // Darwin 25 = macOS 26
  try { liquid = require('electron-liquid-glass'); } catch (e) { console.warn('atlas: no liquid glass, using vibrancy', e.message); }
}
const winBuild = process.platform === 'win32' ? Number(os.release().split('.')[2] || 0) : 0;
const MATERIAL = process.env.ATLAS_MATERIAL || (MAC ? (liquid ? 'glass' : 'vibrancy') : winBuild >= 22621 ? 'acrylic' : 'none');
const PAD = MATERIAL === 'none' ? 16 : 0;   // the transparent margin the CSS-only look needs for its glow

function windowOptions(extra = {}) {
  const base = { frame: false, backgroundColor: '#00000000', webPreferences: { ...(extra.webPreferences || {}), additionalArguments: ['--atlas-material=' + MATERIAL] } };
  const by = {
    glass: { transparent: true, hasShadow: true, roundedCorners: true },
    vibrancy: { transparent: true, hasShadow: true, roundedCorners: true, vibrancy: 'hud', visualEffectState: 'active' },
    acrylic: { transparent: false, hasShadow: true, backgroundMaterial: 'acrylic' },
    none: { transparent: true, hasShadow: false },
  }[MATERIAL];
  return { ...extra, ...base, ...by, webPreferences: base.webPreferences };
}

// Liquid Glass is a native view laid behind the page, added once the page exists.
function apply(win, radius = 18) {
  if (MATERIAL !== 'glass' || !liquid) return;
  win.webContents.once('did-finish-load', () => {
    try { liquid.addView(win.getNativeWindowHandle(), { cornerRadius: radius }); } catch (e) { console.warn('atlas: liquid glass failed', e.message); }
  });
}

// The palette follows the clock (as the HUD's does), and the OS material follows the palette: light
// glass by day, dark at night, whatever the system itself is set to.
const PHASES = [[5, 8, 'dawn'], [8, 12, 'morning'], [12, 17, 'afternoon'], [17, 19, 'golden'], [19, 22, 'evening'], [22, 29, 'night']];
function followTheClock() {
  const h = new Date().getHours(), hh = h < 5 ? h + 24 : h;
  const phase = (PHASES.find(([a, b]) => hh >= a && hh < b) || PHASES[5])[2];
  nativeTheme.themeSource = phase === 'night' ? 'dark' : 'light';
}

// On Windows a frameless, fixed-size window reports bounds a few pixels bigger than it was given, so
// feeding getBounds() back into setBounds() grows it on every call (a resizing page made the orb
// creep across the screen). Each window's size is kept here instead; only his drags move the record.
function track(win, b) {
  win._b = { ...b };
  win.on('moved', () => { if (byHand(win)) { const g = win.getBounds(); win._b = { ...win._b, x: g.x, y: g.y }; } });
}
// macOS reports the app's own moves (a spring, a resize) as 'moved' too: only a move with none of
// those in the last moment is his, and only his are remembered.
const byHand = (win) => !win._springTo && Date.now() - (win._placedAt || 0) > 400;
const boundsOf = (win) => (win._b ? { ...win._b } : win.getBounds());
function place(win, b) { win._b = { ...b }; win._placedAt = Date.now(); win.setBounds(b); }

const calm = () => { try { return !!systemPreferences.getAnimationSettings().prefersReducedMotion; } catch { return false; } };

// Move a window's bounds on a spring: a touch under-damped, so it settles with a little give rather
// than stopping dead. Runs only while moving (about 60 steps a second, a third of a second long).
// `to` is read every step, so a page reporting a new height mid-flight retargets it.
function springTo(win, to, { stiffness = 420, damping = 34, done } = {}) {
  clearTimeout(win._springT);
  if (calm() || win.isDestroyed()) { if (!win.isDestroyed()) place(win, to); win._springTo = null; if (done) done(); return; }
  win._springTo = to;
  const cur = boundsOf(win), v = { x: 0, y: 0, width: 0, height: 0 };
  let last = Date.now();
  const step = () => {
    if (win.isDestroyed()) return;
    const now = Date.now(), dt = Math.min(0.032, (now - last) / 1000); last = now;
    let still = true;
    for (const k of ['x', 'y', 'width', 'height']) {
      v[k] += (-stiffness * (cur[k] - to[k]) - damping * v[k]) * dt;
      cur[k] += v[k] * dt;
      if (Math.abs(cur[k] - to[k]) > 0.5 || Math.abs(v[k]) > 8) still = false;
    }
    if (still) { place(win, to); win._springTo = null; if (done) done(); return; }
    place(win, { x: Math.round(cur.x), y: Math.round(cur.y), width: Math.max(40, Math.round(cur.width)), height: Math.max(24, Math.round(cur.height)) });
    win._springT = setTimeout(step, 16);
  };
  step();
}

// Out of the orb: start as a sliver at the orb's top edge, nudged towards its centre, and rise into place.
function seed(target, orb) {
  if (!orb) return { ...target, y: target.y + target.height - 24, height: 24 };
  const cx = orb.x + orb.width / 2, shift = Math.round((cx - (target.x + target.width / 2)) * 0.6);
  return { x: target.x + shift, y: orb.y, width: target.width, height: 24 };
}
function growFrom(win, target, orb) { place(win, seed(target, orb)); springTo(win, target); }
function shrinkInto(win, orb, done) { springTo(win, seed(boundsOf(win), orb), { stiffness: 520, damping: 52, done }); }

module.exports = { MATERIAL, PAD, windowOptions, apply, followTheClock, track, byHand, boundsOf, place, springTo, growFrom, shrinkInto };
