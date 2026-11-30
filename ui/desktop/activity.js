/* The activity window: one row per tool Atlas runs this turn, live. The window manager opens it on
   the turn's first tool and sends 'done' when the turn ends; it then closes itself unless pinned. */
(() => {
  const $ = (id) => document.getElementById(id);
  const app = window.atlasApp;
  const { icon, toolIcon } = window.AtlasCards;
  const list = $('acts'), rows = new Map();
  let start = 0, tick = 0, pinned = false, closeT = 0, finished = false;

  const PHASES = [[5, 8, 'dawn'], [8, 12, 'morning'], [12, 17, 'afternoon'], [17, 19, 'golden'], [19, 22, 'evening'], [22, 29, 'night']];
  const h = new Date().getHours(), hh = h < 5 ? h + 24 : h;
  document.documentElement.dataset.phase = (PHASES.find(([a, b]) => hh >= a && hh < b) || PHASES[5])[2];

  const frame = $('frame');
  new ResizeObserver(() => app.resize(frame.offsetHeight + 2 * parseFloat(getComputedStyle(document.body).paddingTop))).observe(frame);

  // Tool names arrive as mcp__atlas__gmail_search: show the readable part.
  const pretty = (n) => String(n || '').replace(/^mcp__[^_]+__/, '').replace(/_/g, ' ');
  function clock() { $('clock').textContent = start ? ((Date.now() - start) / 1000).toFixed(0) + 's' : ''; }

  function tool(t) {
    if (/^toolsearch$/i.test(t.name || '')) return;   // Claude Code loading its own tools: not something Atlas is doing
    if (finished) { list.innerHTML = ''; rows.clear(); start = 0; finished = false; }   // a new turn before this one folded away
    if (!start) { start = Date.now(); tick = setInterval(clock, 1000); }
    clearTimeout(closeT); $('wintitle').textContent = 'Working';
    let li = rows.get(t.id);
    if (!li) {
      if (!t.name) return;
      li = document.createElement('li'); li.className = 'arrive';
      li.innerHTML = `${icon(toolIcon(t.name))}<span class="n"></span><span class="st"></span><span class="s"></span>`;
      rows.set(t.id, li); list.appendChild(li);
    }
    if (t.name) li.querySelector('.n').textContent = pretty(t.name);
    if (t.summary !== undefined) { const s = li.querySelector('.s'); s.textContent = t.summary; s.title = t.summary; }
    li.classList.remove('running', 'done', 'error'); li.classList.add(t.status || 'running');
    li.querySelector('.st').textContent = t.status === 'done' ? 'Done' : t.status === 'error' ? 'Failed' : 'Running';
    list.scrollTop = 1e6;
  }
  // The turn is over: say so, then fold away (the window manager animates it back into the orb).
  function done() {
    clearInterval(tick); clock(); finished = true; $('wintitle').textContent = 'Done';
    if (!pinned) closeT = setTimeout(() => app.hide(), 2500);
  }
  app.onCommand((cmd, arg) => { if (cmd === 'tool') tool(arg); else if (cmd === 'done') done(); });
  $('winclose').addEventListener('click', () => app.hide());
  $('pin').addEventListener('click', (e) => {
    pinned = e.currentTarget.getAttribute('aria-pressed') !== 'true';
    e.currentTarget.setAttribute('aria-pressed', String(pinned)); app.pin(pinned);
    if (pinned) clearTimeout(closeT);
  });
  app.ready();
})();
