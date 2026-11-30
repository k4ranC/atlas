/* A desktop-app card or draft window: the window manager (desktop/windows.js) sends it cards, and it
   draws them with the HUD's own renderer (cards.js). When its last card goes, the window goes. */
(() => {
  const $ = (id) => document.getElementById(id);
  const app = window.atlasApp;
  const q = new URLSearchParams(location.search);
  const box = $('cards');
  $('wintitle').textContent = q.get('title') || 'Atlas';

  // The palette follows the clock, like the HUD's (home.js keeps the same table; the HUD pins its own
  // theme in settings, which lives in that page's storage, not here).
  const PHASES = [[5, 8, 'dawn'], [8, 12, 'morning'], [12, 17, 'afternoon'], [17, 19, 'golden'], [19, 22, 'evening'], [22, 29, 'night']];
  function phase() {
    const h = new Date().getHours(), hh = h < 5 ? h + 24 : h;
    const p = (PHASES.find(([a, b]) => hh >= a && hh < b) || PHASES[5])[2];
    document.documentElement.dataset.phase = p;
    document.documentElement.setAttribute('data-theme', p === 'night' ? 'dark' : 'light');
  }
  phase(); setInterval(phase, 60000);

  function toast(msg, ms = 2200) {
    const t = $('toast'); t.textContent = msg; t.classList.add('show');
    clearTimeout(toast.t); toast.t = setTimeout(() => t.classList.remove('show'), ms);
  }

  // The window is as tall as its cards: report the height whenever it changes.
  const frame = $('frame');
  new ResizeObserver(() => app.resize(frame.offsetHeight + 2 * parseFloat(getComputedStyle(document.body).paddingTop))).observe(frame);

  let closing = false;
  function empty() {
    if (closing || box.querySelector('.card:not(.leaving)')) return;
    closing = true; setTimeout(() => { if (closing) app.hide(); }, 450);   // let the last card fold away (cards.js: 420ms); a new one cancels
  }
  const CARDS = window.AtlasCards.create({
    toast,
    onDismiss(el) { if (el && !el.isConnected) app.gone(el.dataset.id); empty(); },
  });
  CARDS.bindDismiss(box);
  // A card's own buttons can remove it (a sent draft, a done reminder): those removals arrive as
  // events too, so this window only has to draw what it is told.
  app.onCommand((cmd, c) => {
    if (cmd !== 'card') return;
    if (c.remove) {
      // The last card going takes the window with it: the window shrinking into the orb is the animation,
      // rather than the card folding away and leaving an empty pane behind first.
      const left = [...box.querySelectorAll('.card:not(.leaving)')];
      if (left.length === 1 && left[0].dataset.id === c.id) { closing = true; app.gone(c.id); app.hide(); return; }
      CARDS.upsert(box, c); return;
    }
    closing = false;
    CARDS.upsert(box, c);
    const t = box.querySelector('.card .k span');
    if (!q.get('title') && t) $('wintitle').textContent = t.textContent;
    if (c.draft) setTimeout(() => { const f = box.querySelector('.dbody'); if (f) f.focus(); }, 80);
  });

  $('winclose').addEventListener('click', () => app.hide());
  $('pin').addEventListener('click', (e) => {
    const on = e.currentTarget.getAttribute('aria-pressed') !== 'true';
    e.currentTarget.setAttribute('aria-pressed', String(on));
    app.pin(on);
  });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape' && !e.target.closest('textarea, input')) app.hide(); });
  app.ready();
})();
