/* The light, and the glance.
 *
 * Loaded before app.js. Owns two things the other scripts do not: which part of the day the page is
 * painted for (a warm palette that follows the clock, or one he has pinned in settings), and the
 * "right now" hero at the top of the desk, drawn from the same /api/desk payload desk.js already
 * fetches (it hands the data over through AtlasHome.paint).
 */
(() => {
  'use strict';
  const $ = (id) => document.getElementById(id);
  const root = document.documentElement;
  // Hour ranges, warm all the way round: night is deep plum, never black.
  const PHASES = [[5, 8, 'dawn'], [8, 12, 'morning'], [12, 17, 'afternoon'], [17, 19, 'golden'], [19, 22, 'evening'], [22, 29, 'night']];
  const phaseAt = (h) => (PHASES.find(([a, b]) => h >= a && h < b) || PHASES[5])[2];
  let pinned = 'auto';
  try { pinned = localStorage.getItem('atlas.theme') || 'auto'; } catch (e) { /* private window */ }
  const forced = new URLSearchParams(location.search).get('phase');   // ?phase=night to preview one

  function apply() {
    const h = new Date().getHours() + (h => h < 5 ? 24 : 0)(new Date().getHours());
    const phase = forced || (pinned !== 'auto' ? pinned : phaseAt(h));
    if (root.dataset.phase !== phase) {
      root.dataset.phase = phase;
      const meta = document.querySelector('meta[name=theme-color]');
      if (meta) setTimeout(() => { meta.content = getComputedStyle(root).getPropertyValue('--sky1').trim() || meta.content; }, 50);
    }
    dispatchEvent(new CustomEvent('atlas:phase', { detail: { phase, dark: phase === 'night' } }));
    greet();
  }
  function setPhase(choice) { pinned = choice || 'auto'; apply(); }

  // ---------------------------------------------------------------- greeting
  let name = '';
  function greet() {
    const el = $('greet'); if (!el) return;
    const h = new Date().getHours();
    const word = h < 5 ? 'Still up' : h < 12 ? 'Good morning' : h < 17 ? 'Good afternoon' : h < 22 ? 'Good evening' : 'Late one';
    el.textContent = word + (name ? ', ' + name : '') + (h < 5 || h >= 22 ? '?' : '');
  }
  fetch('/api/status').then((r) => r.json()).then((j) => { name = j.name || ''; greet(); }).catch(() => {});

  // ---------------------------------------------------------------- the hero and today's timeline
  const DEC = document.createElement('textarea');
  const txt = (s) => { DEC.innerHTML = String(s == null ? '' : s); return DEC.value; };
  const hm = (d) => d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }).toLowerCase().replace(':00', '');
  const PALETTE = ['#2a7f8f', '#d9772b', '#8e5fa8', '#c94f3c', '#3f8f5a', '#d9603a', '#2f6fb0'];
  let courses = [];
  function colourFor(e) {
    const hay = ((e.title || '') + ' ' + (e.calendar || '')).toLowerCase();
    const c = courses.find((x) => hay.includes(String(x.code || '').toLowerCase()) || (x.short && hay.includes(String(x.short).toLowerCase())));
    if (c) return c.colour;
    const key = String(e.calendar || e.title || '');
    let h = 0; for (let i = 0; i < key.length; i++) h = (h * 31 + key.charCodeAt(i)) >>> 0;
    return PALETTE[h % PALETTE.length];
  }

  function paint(d) {
    courses = d.courses || [];
    const now = new Date();
    const today = now.toDateString();
    const evs = (d.events || []).filter((e) => !e.muted && e.start).map((e) => ({ ...e, s: new Date(e.start), e: e.end ? new Date(e.end) : null }))
      .sort((a, b) => a.s - b.s);
    const ahead = evs.filter((e) => e.s >= now || (e.e && e.e > now));
    const next = ahead[0];
    const title = $('nowtitle'), sub = $('nowsub');
    if (next) {
      const live = next.s <= now;
      const mins = Math.round((next.s - now) / 60000);
      const when = live ? 'now' : mins < 60 ? `in ${mins} min` : mins < 1440 ? `in ${Math.floor(mins / 60)}h${mins % 60 ? ' ' + (mins % 60) + 'm' : ''}`
        : next.s.toDateString() === new Date(now.getTime() + 86400000).toDateString() ? 'tomorrow ' + hm(next.s) : next.s.toLocaleDateString([], { weekday: 'long' }) + ' ' + hm(next.s);
      title.textContent = (live ? 'Now: ' : 'Next: ') + txt(next.title);
      sub.textContent = [next.all_day ? 'all day' : when, next.where].filter(Boolean).join(' · ');
    } else {
      title.textContent = 'Nothing in the diary';
      sub.textContent = 'A clear run. Pick something from the priorities, or start a study block.';
    }
    drawTimeline(evs.filter((e) => e.s.toDateString() === today), now);
  }

  function drawTimeline(evs, now) {
    const box = $('timeline'); if (!box) return;
    box.textContent = '';
    const mins = (d) => d.getHours() * 60 + d.getMinutes();
    const nowM = mins(now);
    // Show from an hour before the first thing (or 7am) to an hour after the last (or 10pm), and always include now.
    const timed = evs.filter((e) => !e.all_day);
    let from = Math.min(7 * 60, ...timed.map((e) => mins(e.s) - 60), nowM - 30);
    let to = Math.max(22 * 60, ...timed.map((e) => mins(e.e || new Date(e.s.getTime() + 3600000)) + 60), nowM + 60);
    from = Math.max(0, Math.floor(from / 60) * 60); to = Math.min(24 * 60, Math.ceil(to / 60) * 60);
    const span = Math.max(to - from, 60);
    const pct = (m) => ((m - from) / span) * 100;
    for (let h = from / 60; h <= to / 60; h += (span > 12 * 60 ? 3 : 2)) {
      const t = document.createElement('i'); t.className = 'tick'; t.style.left = pct(h * 60) + '%';
      t.textContent = h === 0 ? '12am' : h < 12 ? h + 'am' : h === 12 ? '12pm' : (h - 12) + 'pm';
      box.append(t);
    }
    const lanes = [];   // overlapping events stack, so a clash is visible rather than hidden
    timed.forEach((e) => {
      const a = mins(e.s), b = Math.max(a + 20, mins(e.e || new Date(e.s.getTime() + 3600000)));
      let lane = lanes.findIndex((end) => end <= a); if (lane < 0) { lane = lanes.length; lanes.push(0); }
      lanes[lane] = b;
      const el = document.createElement('div');
      el.className = 'tev' + (b <= nowM ? ' past' : a <= nowM ? ' live' : '');
      el.style.left = pct(a) + '%'; el.style.width = Math.max(pct(b) - pct(a), 2.5) + '%'; el.style.top = (lane * 30) + 'px';
      el.style.setProperty('--c', colourFor(e));
      el.title = `${txt(e.title)} · ${hm(e.s)}${e.e ? '–' + hm(e.e) : ''}${e.where ? ' · ' + e.where : ''}`;
      el.innerHTML = `<b>${txt(e.title).replace(/[&<>]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[c]))}</b><span>${hm(e.s)}</span>`;
      box.append(el);
    });
    box.style.setProperty('--lanes', Math.max(lanes.length, 1));
    const allDay = evs.filter((e) => e.all_day);
    if (allDay.length) { const ad = document.createElement('div'); ad.className = 'tallday'; ad.textContent = allDay.map((e) => txt(e.title)).join(' · '); box.append(ad); }
    if (nowM >= from && nowM <= to) { const n = document.createElement('i'); n.className = 'tnow'; n.style.left = pct(nowM) + '%'; box.append(n); }
    const tn = $('tlnow'); if (tn) tn.textContent = timed.length ? `${timed.filter((e) => mins(e.s) >= nowM).length} still to come` : 'nothing timed today';
    if (!evs.length) { const p = document.createElement('p'); p.className = 'dim tempty'; p.textContent = 'Nothing in the diary today.'; box.append(p); }
  }

  // Cards and blocks ease in once, in order. A second paint should not replay the entrance.
  function entrance() {
    document.querySelectorAll('#desk .block, #desk .hero, #desk .dtabs').forEach((el, i) => {
      if (!el.style.getPropertyValue('--i')) el.style.setProperty('--i', String(Math.min(i, 12)));
      el.classList.add('in');
      el.addEventListener('animationend', () => el.classList.add('settled'), { once: true });
    });
    // If the animation never runs (a background tab pauses it), nothing stays invisible.
    setTimeout(() => document.querySelectorAll('#desk .in').forEach((el) => el.classList.add('settled')), 2500);
  }

  // ---------------------------------------------------------------- panes
  // Desk, chat and board are three panes he switches on and off: any mix on a laptop (half chat,
  // half board; the desk and the chat; all three), one at a time on a phone. Kept per browser.
  const PANES = ['desk', 'chat', 'board'];
  const phone = matchMedia('(max-width: 900px)');
  let on = [];
  // The desktop app's desk window (?app=desk) is the desk alone, and its choice is kept apart from the browser's.
  const APP = new URLSearchParams(location.search).get('app');
  if (APP) document.body.classList.add('app-' + APP);
  const KEY = APP ? 'atlas.panes.app' : phone.matches ? 'atlas.panes.phone' : 'atlas.panes';   // a phone's choice must not become the laptop's
  try { on = JSON.parse(localStorage.getItem(KEY) || 'null') || []; } catch (e) { /* private window */ }
  on = on.filter((p) => PANES.includes(p));
  if (!on.length) on = phone.matches ? ['desk'] : PANES.slice();
  if (phone.matches && on.length > 1) on = [on[0]];
  if (APP === 'desk') on = ['desk'];
  function setPanes(list) {
    on = list;
    PANES.forEach((p) => document.body.classList.toggle('pane-' + p, on.includes(p)));
    document.querySelectorAll('.pane').forEach((b) => { b.classList.toggle('on', on.includes(b.dataset.pane)); if (on.includes(b.dataset.pane)) b.classList.remove('fresh'); });
    try { localStorage.setItem(KEY, JSON.stringify(on)); } catch (e) { /* private window */ }
  }
  document.addEventListener('click', (e) => {
    const b = e.target.closest('.pane'); if (!b) return;
    e.stopPropagation();
    const p = b.dataset.pane;
    if (phone.matches) return setPanes([p]);
    const next = on.includes(p) ? on.filter((x) => x !== p) : PANES.filter((x) => on.includes(x) || x === p);
    if (next.length) setPanes(next);                    // the last pane stays: a blank page helps nobody
  }, true);
  const railclose = $('railclose'); if (railclose) railclose.onclick = () => setPanes(phone.matches ? ['desk'] : on.filter((x) => x !== 'board'));
  // A card landing while the board is off makes the Board chip pulse rather than forcing the pane open.
  const settled = Date.now() + 2500;                    // cards replayed on load are not news
  new MutationObserver(() => { if (Date.now() > settled && !on.includes('board')) document.querySelector('.pane[data-pane=board]')?.classList.add('fresh'); })
    .observe($('cards'), { childList: true });
  setPanes(on);

  apply();
  setInterval(apply, 60000);
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', entrance); else entrance();
  window.AtlasHome = { paint, setPhase, phase: () => root.dataset.phase };
})();
