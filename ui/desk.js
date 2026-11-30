/* The desk: the dashboard Atlas sits in front of.
 *
 * Kept apart from app.js deliberately. app.js owns the conversation -- the socket, the orb, the
 * cards, the voice -- and has earned its stability; this owns a read-only view that polls one
 * endpoint and draws it. If the desk breaks, Atlas still works, and vice versa.
 *
 * Everything here is filled from data Atlas already holds. Nothing on this page is typed in.
 */
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  // Some stored titles carry HTML entities from wherever they were copied in ("&amp;" for "&").
  // textContent prints them literally, so they are decoded once, on the way to the screen.
  const DEC = document.createElement('textarea');
  const txt = s => { DEC.innerHTML = String(s == null ? '' : s); return DEC.value; };

  const DESK = { data: null, month: new Date(), dlView: 'all', timer: null };
  const REFRESH_MS = 90000;      // the calendar read goes out to three providers; this is not free

  // Guard every section separately: one bad payload should cost its own panel, not the page.
  function safely(name, fn) { try { fn(); } catch (e) { console.warn('desk/' + name, e); } }

  // ------------------------------------------------------------------ fetch
  // The page is often open while Atlas restarts, so the first fetch can easily land in the gap.
  // Waiting the full refresh interval after that leaves the desk saying "Loading..." for a minute
  // and a half, which reads as broken. So a failure backs off quickly instead.
  let retry = 0;
  async function refresh(fresh) {
    try {
      const r = await fetch('/api/desk' + (fresh === true ? '?fresh=1' : ''));
      if (!r.ok) throw new Error(r.status);
      DESK.data = await r.json();
      retry = 0;
      paint();
    } catch (e) {
      retry = Math.min(retry + 1, 5);
      setTimeout(refresh, 800 * retry);
    }
  }

  function paint() {
    const d = DESK.data;
    if (!d) return;
    safely('day', () => {
      $('deskday').textContent = d.day || '';
      const t = (d.courses || []).find(c => (c.semester || '').toLowerCase().includes('1'));
      $('deskterm').textContent = t ? t.semester : 'Semester 1';
      const credits = (d.courses || []).reduce((n, c) => n + (parseInt(c.credits, 10) || 0), 0);
      $('pcredits').textContent = credits ? credits + ' credits' : '—';
      const where = document.getElementById('presence');
      $('deskwhere').textContent = (where && where.textContent.trim()) || '—';
    });
    safely('glance', () => drawGlance(d));
    safely('home', () => window.AtlasHome && window.AtlasHome.paint(d));
    safely('courses', () => drawCourses(d.courses || []));
    safely('upnext', () => drawUpNext(d));
    safely('tasks', () => drawTasks(d.tasks || []));
    safely('deadlines', () => drawDeadlines(d.deadlines || []));
    safely('notes', () => drawNotes(d.notes || []));
    safely('month', () => drawMonth(d.events || [], d.events_error));
    safely('habits', () => drawHabits(d.habits || []));
    safely('priorities', () => drawPriorities(d));
    safely('updates', () => drawUpdates((d.plan || {}).updates || []));
    safely('grades', () => drawGrades((d.plan || {}).grades || {}));
    safely('topics', () => drawTopics((d.plan || {}).topics || []));
    safely('schedule', () => drawSchedule(d));
    safely('goals', () => drawGoals(d.plan || {}));
    safely('ideas', () => drawIdeas((d.plan || {}).ideas || []));
    safely('trips', () => drawTrips((d.plan || {}).trips || []));
    safely('people', () => drawPeople(d.people || []));
    safely('ventures', () => drawVentures(d.ventures || []));
    safely('movr', () => drawMonthOverview(d));
    safely('study', () => drawStudy(d.study || {}));
  }

  // ------------------------------------------------------------------ the day at a glance
  function drawGlance(d) {
    const now = new Date();
    const todayStr = now.toDateString();

    // Next up, as a countdown: "in 2h 10m" today, a weekday and time once it is a day or more away.
    const ahead = (d.events || [])
      .filter(e => new Date(e.start) >= now)
      .sort((a, b) => a.start.localeCompare(b.start));
    const next = ahead[0];
    if (next) {
      const t = new Date(next.start), mins = Math.round((t - now) / 60000);
      $('gnext').textContent = next.all_day ? 'all day'
        : mins < 60 ? `in ${mins}m`
        : mins < 1440 ? `in ${Math.floor(mins / 60)}h${mins % 60 ? ' ' + (mins % 60) + 'm' : ''}`
        : t.toLocaleDateString([], { weekday: 'short' }) + ' ' + t.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }).toLowerCase();
      $('gnext').className = mins < 60 ? 'warn' : '';
      $('gnextlab').textContent = txt(next.title).slice(0, 34) || 'next up';
    } else {
      $('gnext').textContent = '—';
      $('gnext').className = 'dimv';
      $('gnextlab').textContent = 'nothing next';
    }

    // The deadline that is closest, by name. Overdue wins, because it is the one he should not scroll past.
    const dl = (d.deadlines || []).filter(x => !x.done && x.due_iso)
      .sort((a, b) => new Date(a.due_iso) - new Date(b.due_iso))[0];
    if (dl) {
      $('gdue').textContent = dl.when || '—';
      $('gdue').className = urgency(dl.when) === 'bad' ? 'bad' : urgency(dl.when) ? 'warn' : '';
      $('gduelab').textContent = (dl.title || 'deadline').slice(0, 34);
    } else {
      $('gdue').textContent = '—';
      $('gdue').className = 'dimv';
      $('gduelab').textContent = 'no deadlines';
    }

    // Events still to come today (the ones already over no longer matter).
    $('gtoday').textContent = String(ahead.filter(e => new Date(e.start).toDateString() === todayStr).length);

    loadInbox();   // fills the unread-mail number in the strip as well as the Leeds inbox list
  }

  // ------------------------------------------------------------------ courses
  function drawCourses(list) {
    const box = $('courses');
    box.textContent = '';
    if (!list.length) { box.append(el('p', 'dim', 'No modules yet. Tell Atlas what you are taking.')); return; }
    for (const c of list) {
      const card = el('article', 'course');
      card.style.setProperty('--c', c.colour || '#1ee3c1');
      const top = el('div', 'ctop');
      top.append(el('span', 'ccode', c.code || ''));
      if (c.semester) top.append(el('span', 'cpill', c.semester));
      if (c.credits) top.append(el('span', 'cpill ghost', c.credits + ' cr'));
      card.append(top);
      card.append(el('h3', null, c.short || c.name));
      if (c.short && c.name !== c.short) card.append(el('p', 'cfull', c.name));

      // A progress bar only where there is work to measure. A module stuck at 0% all term is
      // noise; "no coursework set yet" is information.
      const prog = el('div', 'cprog');
      if (c.progress == null) {
        prog.append(el('span', 'dim', 'no coursework set yet'));
      } else {
        const meter = el('div', 'meter');
        const fill = el('i');
        fill.style.width = Math.max(2, c.progress) + '%';
        meter.append(fill);
        prog.append(meter, el('b', null, c.progress + '%'));
        const marks = c.marks_total ? `${c.marks_done}/${c.marks_total}% of marks · ` : '';
        const tbc = c.undated ? ` · ${c.undated} undated` : '';
        prog.append(el('span', 'dim', `${marks}${c.finished}/${c.pieces} done${tbc}`));
      }
      card.append(prog);

      if (c.next) {
        const nx = el('div', 'cnext');
        nx.append(el('span', 'nlabel', 'next'));
        nx.append(el('span', 'ntitle', txt(c.next.title)));
        nx.append(el('span', 'nwhen ' + urgency(c.next.when), c.next.when || ''));
        card.append(nx);
      }
      if (c.left_off) {
        const lo = el('div', 'cnext');
        lo.append(el('span', 'nlabel', 'left off'));
        lo.append(el('span', 'ntitle', txt(c.left_off.what) + (c.left_off.next ? ' → ' + txt(c.left_off.next) : '')));
        lo.append(el('span', 'nwhen', c.left_off.ago || ''));
        lo.title = [c.left_off.where, c.left_off.machine].filter(Boolean).join(' on ');
        card.append(lo);
      }
      if (c.room) card.append(el('p', 'croom', c.room));
      box.append(card);
    }
  }

  function urgency(when) {
    const w = (when || '').toLowerCase();
    if (w.includes('overdue')) return 'bad';
    if (w.includes('hour') || w.includes('today') || w.includes('tomorrow')) return 'warn';
    const m = w.match(/(\d+)\s*day/);
    return (m && +m[1] <= 7) ? 'soon' : '';
  }

  // ------------------------------------------------------------------ up next
  function drawUpNext(d) {
    const box = $('upnext');
    box.textContent = '';
    const now = new Date();
    const soon = (d.events || [])
      .filter(e => new Date(e.start) >= now)
      .sort((a, b) => a.start.localeCompare(b.start))
      .slice(0, 4);
    if (!soon.length) { box.append(el('p', 'dim', 'Nothing in the diary.')); return; }
    for (const e of soon) {
      const row = el('div', 'unrow');
      const when = new Date(e.start);
      const today = when.toDateString() === now.toDateString();
      row.append(el('b', null, e.all_day ? 'all day'
        : when.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }).toLowerCase()));
      const t = el('span', 'untitle', txt(e.title));
      row.append(t);
      row.append(el('span', 'dim', today ? 'today' : when.toLocaleDateString([], { weekday: 'short' })));
      box.append(row);
    }
  }

  // ------------------------------------------------------------------ tasks
  function drawTasks(list) {
    const box = $('tasks');
    box.textContent = '';
    if (!list.length) { box.append(el('p', 'dim', 'Nothing outstanding this week.')); return; }
    for (const t of list) {
      const row = el('label', 'task');
      const cb = el('input');
      cb.type = 'checkbox';
      cb.addEventListener('change', () => doTask(t, row, cb));
      row.append(cb, el('span', 'ttext', txt(t.text)));
      row.append(el('span', 'tkind ' + (t.kind || ''), t.kind || ''));
      if (t.when) row.append(el('span', 'dim', t.when));
      box.append(row);
    }
  }

  async function doTask(t, row, cb) {
    if (!cb.checked) return;
    row.classList.add('done');
    const [kind, arg] = String(t.id || '').split(':');
    const act = { habit: 'habit_done', rem: 'cancel_reminder' }[kind];
    if (!act || !arg) return;
    try {
      await fetch('/api/card-action', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ do: act, arg }) });
      setTimeout(refresh, 600);
    } catch (e) { row.classList.remove('done'); cb.checked = false; }
  }

  // "2026-10-23T14:00" -> "23 Oct 14:00"; anything that is not an ISO date passes through.
  function dayMonth(s) {
    const m = /^\d{4}-(\d\d)-(\d\d)(?:[T ](\d\d:\d\d))?/.exec(s || '');
    if (!m) return s || '';
    const mon = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][+m[1] - 1];
    return +m[2] + ' ' + mon + (m[3] ? ' ' + m[3] : '');
  }

  // ------------------------------------------------------------------ assignments
  function drawDeadlines(all) {
    const box = $('deadlines');
    box.textContent = '';
    let list = all.slice();
    if (DESK.dlView === 'soon') {
      list = list.filter(d => { const u = urgency(d.when); return u === 'bad' || u === 'warn' || u === 'soon'; });
    }
    if (DESK.dlView === 'module') list.sort((a, b) => (a.module || '').localeCompare(b.module || ''));
    list.sort((a, b) => (a.done ? 1 : 0) - (b.done ? 1 : 0));        // finished work sinks; sort is stable
    if (!list.length) { box.append(el('p', 'dim', 'Nothing due. Deadlines you give Atlas land here.')); return; }
    const nDone = all.filter(d => d.done).length;
    box.append(el('p', 'dim', `${nDone} of ${all.length} done`));

    const head = el('div', 'drow dhead');
    ['', 'Assignment', 'Module', 'Type', 'Due', 'When'].forEach(h => head.append(el('span', null, h)));
    box.append(head);

    for (const d of list.slice(0, 24)) {
      const row = el('div', 'drow' + (d.done ? ' done' : ''));
      const cb = el('input');
      cb.type = 'checkbox'; cb.checked = !!d.done; cb.title = d.done ? 'Done (click to undo)' : 'Mark as done';
      cb.addEventListener('change', async () => {
        const want = cb.checked;
        try {
          await fetch('/api/card-action', { method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ do: want ? 'deadline_done' : 'deadline_undone', arg: d.id }) });
          setTimeout(refresh, 400);
        } catch (e) { cb.checked = !want; }
      });
      row.append(cb);
      row.append(el('span', 'dtitle', txt(d.title)));
      const mod = el('span');
      mod.append(el('span', 'badge-m', shortModule(d.module)));
      row.append(mod);
      const kind = el('span');
      kind.append(el('span', 'pill k-' + (d.kind || 'coursework'), d.kind || 'coursework'));
      row.append(kind);
      row.append(el('span', 'dim', dayMonth(d.due)));
      const when = el('span');
      when.append(el('span', 'when ' + urgency(d.when), d.when || ''));
      row.append(when);
      box.append(row);
    }
  }

  function shortModule(name) {
    const c = ((DESK.data || {}).courses || []).find(x =>
      (x.name || '').toLowerCase() === String(name || '').toLowerCase());
    return c ? (c.short || c.code) : (name || '—');
  }

  // ------------------------------------------------------------------ notes
  function drawNotes(list) {
    const box = $('notes');
    box.textContent = '';
    if (!list.length) { box.append(el('p', 'dim', 'No notes yet. Say "note for Algorithms: ..." and they appear here.')); return; }
    for (const n of list.slice(0, 10)) {
      const row = el('div', 'note');
      row.append(el('span', 'badge-m', shortModule(n.module)));
      row.append(el('span', 'ntext', txt(n.text)));
      row.append(el('span', 'dim', (n.at || '').slice(0, 10)));
      box.append(row);
    }
  }

  // ------------------------------------------------------------------ month
  function drawMonth(events, failed) {
    const box = $('month');
    box.textContent = '';
    const m = DESK.month;
    $('mlabel').textContent = m.toLocaleDateString([], { month: 'long', year: 'numeric' });
    if (failed) { box.append(el('p', 'dim', 'The calendars did not answer. Atlas will try again shortly.')); return; }

    const first = new Date(m.getFullYear(), m.getMonth(), 1);
    const start = new Date(first);
    start.setDate(1 - ((first.getDay() + 6) % 7));            // weeks start on Monday
    const byDay = {};
    for (const e of events) {
      const k = String(e.start).slice(0, 10);
      (byDay[k] = byDay[k] || []).push(e);
    }
    const grid = el('div', 'mgrid');
    ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'].forEach(d => grid.append(el('span', 'mdow', d)));
    const today = new Date().toDateString();
    for (let i = 0; i < 42; i++) {
      const day = new Date(start);
      day.setDate(start.getDate() + i);
      const cell = el('div', 'mcell');
      if (day.getMonth() !== m.getMonth()) cell.classList.add('out');
      if (day.toDateString() === today) cell.classList.add('today');
      cell.append(el('span', 'mnum', String(day.getDate())));
      const key = `${day.getFullYear()}-${String(day.getMonth() + 1).padStart(2, '0')}-${String(day.getDate()).padStart(2, '0')}`;
      for (const e of (byDay[key] || []).slice(0, 3)) {
        const chip = el('span', 'mchip', txt(e.title));
        chip.title = `${e.title}${e.where ? ' · ' + e.where : ''}`;
        chip.style.setProperty('--c', colourFor(e));
        cell.append(chip);
      }
      const extra = (byDay[key] || []).length - 3;
      if (extra > 0) cell.append(el('span', 'mmore', `+${extra} more`));
      grid.append(cell);
    }
    box.append(grid);
  }

  function colourFor(e) {
    const hay = ((e.title || '') + ' ' + (e.calendar || '')).toLowerCase();
    const c = ((DESK.data || {}).courses || []).find(x =>
      hay.includes(String(x.code || '').toLowerCase()) ||
      (x.short && hay.includes(String(x.short).toLowerCase())));
    if (c) return c.colour;
    if (e.muted) return 'var(--muted)';          // a calendar he told Atlas to ignore stays grey
    // Anything else gets a colour of its own, the same one every time for the same calendar.
    const key = String(e.calendar || e.title || '');
    let h = 0; for (let i = 0; i < key.length; i++) h = (h * 31 + key.charCodeAt(i)) >>> 0;
    return PALETTE[h % PALETTE.length];
  }
  const PALETTE = ['#22c9ff', '#ffb547', '#c792ea', '#ff7a90', '#5ee08a', '#ff9f5a', '#4fd1c5'];

  // ------------------------------------------------------------------ study timer
  // The field names here are study.status()'s own: active / minutes_left / ends / today_minutes.
  // An earlier guess at them (running / seconds_left) left the card cheerfully reporting "no study
  // block running" while one was, which is the kind of wrong that is worse than blank.
  function drawStudy(s) {
    const st = s.now || {};
    const arc = $('tarc'), circ = 2 * Math.PI * 52;
    arc.style.strokeDasharray = String(circ);
    if (DESK.timer) { clearInterval(DESK.timer); DESK.timer = null; }
    $('tstop').hidden = !st.active;

    if (!st.active) {
      $('tclock').textContent = '25:00';
      const mins = Math.round(st.today_minutes || 0);
      $('tlabel').textContent = mins ? `${mins} min studied today` : 'No study block running';
      arc.style.strokeDashoffset = String(circ);
      return;
    }

    $('tlabel').textContent = st.module || 'Studying';
    // minutes_left is whole minutes, so the seconds are counted locally from when it was read --
    // otherwise the clock would sit still for a minute at a time.
    const leftAt = Number(st.minutes_left || 0) * 60;
    const total = Math.max(leftAt, Number(st.focus_minutes_so_far || 0) * 60 + leftAt, 60);
    const read = Date.now();
    const tick = () => {
      const left = Math.max(0, leftAt - Math.floor((Date.now() - read) / 1000));
      $('tclock').textContent = `${String(Math.floor(left / 60)).padStart(2, '0')}:${String(left % 60).padStart(2, '0')}`;
      arc.style.strokeDashoffset = String(circ * (1 - left / total));
      if (left <= 0) { clearInterval(DESK.timer); DESK.timer = null; refresh(); }
    };
    tick();
    DESK.timer = setInterval(tick, 1000);
  }

  async function study(minutes, stop) {
    try {
      await fetch('/api/desk/study', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(stop ? { stop: true } : { minutes }) });
      refresh();
    } catch (e) { /* the button simply does nothing if Atlas is down */ }
  }

  // ------------------------------------------------------------------ the planner pages
  // Everything below reads the same /api/desk payload; writes go to /api/planner and then reload.
  async function plan(body) {
    try {
      await fetch('/api/planner', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    } catch (e) { /* Atlas is down; the next refresh shows the truth */ }
    refresh(true);
  }
  function rows(box, list, empty, build) {
    box.textContent = '';
    if (!list.length) { box.append(el('p', 'dim', empty)); return; }
    list.forEach(x => box.append(build(x)));
  }
  function mrow(main, sub, right, rightCls) {
    const r = el('div', 'mrow');
    const l = el('div', 'mmain');
    l.append(el('b', null, txt(main)));
    if (sub) l.append(el('span', 'dim', txt(sub)));
    r.append(l);
    if (right != null && right !== '') r.append(el('span', 'mright ' + (rightCls || ''), String(right)));
    return r;
  }
  function removeBtn(id) {
    const b = el('button', 'xbtn', '×'); b.title = 'Remove';
    b.addEventListener('click', () => plan({ do: 'remove', id }));
    return b;
  }
  function bar(pct) {
    const m = el('div', 'meter'); const f = el('i');
    f.style.width = Math.max(2, Math.min(100, pct)) + '%'; m.append(f); return m;
  }

  function drawHabits(list) {
    rows($('habits'), list, 'No habits yet. Say "add a habit: exercise".', h => {
      const r = mrow(h.text, h.name, h.streak ? `${h.streak} day${h.streak > 1 ? 's' : ''}` : 'no streak',
        h.done_today ? 'good' : '');
      if (!h.done_today) {
        const b = el('button', 'pill', 'Done');
        b.addEventListener('click', async () => {
          await fetch('/api/card-action', { method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ do: 'habit_done', arg: h.name }) });
          refresh(true);
        });
        r.append(b);
      }
      return r;
    });
  }

  // What to do this week, in the order it matters: overdue first, then anything due inside seven
  // days, then habits not done today, then the shakiest topics.
  function drawPriorities(d) {
    const out = [];
    for (const x of (d.deadlines || [])) {
      if (x.done || !x.due_iso) continue;
      const days = (new Date(x.due_iso) - new Date()) / 86400000;
      if (days < 0) out.push({ t: x.title, s: shortModule(x.module), r: x.when, c: 'bad', k: days });
      else if (days <= 7) out.push({ t: x.title, s: shortModule(x.module), r: x.when, c: 'soon', k: days });
    }
    out.sort((a, b) => a.k - b.k);
    for (const h of (d.habits || [])) if (!h.done_today) out.push({ t: h.text, s: 'habit', r: 'today', c: '', k: 99 });
    const topics = ((d.plan || {}).topics || []).filter(t => !t.done && (t.value || 3) <= 2);
    topics.slice(0, 2).forEach(t => out.push({ t: 'Revise: ' + t.title, s: shortModule(t.module), r: 'confidence ' + t.value, c: 'soon', k: 98 }));
    rows($('priorities'), out.slice(0, 10), 'Nothing pressing this week.', x => mrow(x.t, x.s, x.r, x.c));
  }

  function drawUpdates(list) {
    rows($('updates'), list, 'Nothing new from your courses. Module checks land here.', u => {
      const r = mrow(u.title, [shortModule(u.module), u.note].filter(Boolean).join(' · '), dayMonth((u.date || u.added || '').slice(0, 10)).replace(/ \d\d:\d\d$/, ''));
      r.append(removeBtn(u.id));
      return r;
    });
  }

  let inboxAt = 0;
  async function loadInbox() {
    if (Date.now() - inboxAt < 120000) return;
    inboxAt = Date.now();
    const box = $('inbox');
    try {
      const j = await (await fetch('/api/study/inbox')).json();
      if (j.error && !(j.rows || []).length) { box.textContent = ''; box.append(el('p', 'dim', 'The school inbox did not answer. Outlook may be closed.')); inboxAt = 0; return; }
      const unread = (j.rows || []).filter(m => m.unread).length;
      $('gstudy').textContent = String(unread);
      $('gstudy').className = unread ? 'warn' : 'dimv';
      rows(box, j.rows || [], 'No mail from the last two weeks.', m => {
        const name = String(m.from || '').split('<')[0].trim();
        return mrow(m.subject || '(no subject)', name + (m.preview ? ' · ' + m.preview.slice(0, 90) : ''),
          (m.received || '').slice(5, 10), m.unread ? 'soon' : '');
      });
    } catch (e) { inboxAt = 0; }
  }

  function drawGrades(g) {
    const box = $('grades');
    box.textContent = '';
    const mods = g.modules || [];
    if (!mods.length) { box.append(el('p', 'dim', 'No marks yet. Add one below, or say "I got 68 on the HPC test, worth 10%".')); return; }
    box.append(mrow('Degree average', 'weighted by module credits', g.degree != null ? g.degree + '%' : '—', 'big'));
    mods.forEach(m => {
      box.append(mrow(shortModule(m.module), `${m.marks.length} marked · ${m.marked_weight}% of the module counted`,
        m.average != null ? m.average + '%' : '—'));
      m.marks.forEach(k => {
        const sr = mrow('· ' + k.title, `weight ${k.weight}%`, k.mark + '%');
        sr.classList.add('sub'); sr.append(removeBtn(k.id)); box.append(sr);
      });
    });
  }

  const CONF = ['', 'lost', 'shaky', 'ok', 'good', 'could teach it'];
  function drawTopics(list) {
    rows($('topics'), list.filter(t => !t.done), 'No topics yet. Add the ones you are unsure of.', t => {
      const r = el('div', 'mrow');
      const l = el('div', 'mmain');
      l.append(el('b', null, txt(t.title)), el('span', 'dim', shortModule(t.module)));
      r.append(l);
      const sel = el('select', 'conf');
      for (let i = 1; i <= 5; i++) {
        const o = el('option', null, `${i} ${CONF[i]}`); o.value = i; if (i === Number(t.value)) o.selected = true; sel.append(o);
      }
      sel.addEventListener('change', () => plan({ do: 'update', id: t.id, value: Number(sel.value) }));
      r.append(sel, removeBtn(t.id));
      return r;
    });
  }

  // Lectures from the diary, this week, with the notes already filed against each module.
  function drawSchedule(d) {
    const mon = new Date(); mon.setHours(0, 0, 0, 0); mon.setDate(mon.getDate() - ((mon.getDay() + 6) % 7));
    const end = new Date(mon); end.setDate(end.getDate() + 7);
    const evs = (d.events || []).filter(e => !e.muted && new Date(e.start) >= mon && new Date(e.start) < end)
      .sort((a, b) => a.start.localeCompare(b.start));
    const notes = d.notes || [];
    rows($('schedule'), evs, 'Nothing on the timetable this week.', e => {
      const t = new Date(e.start);
      const when = t.toLocaleDateString([], { weekday: 'short' }) + (e.all_day ? '' : ' ' +
        t.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }).toLowerCase());
      const hay = ((e.title || '') + ' ' + (e.calendar || '')).toLowerCase();
      const c = (d.courses || []).find(x => hay.includes(String(x.code || '').toLowerCase()) ||
        (x.short && hay.includes(String(x.short).toLowerCase())));
      const mine = c ? notes.filter(n => {
        const m = String(n.module || '').toLowerCase();
        return m.includes(String(c.code).toLowerCase()) || m === String(c.short || '').toLowerCase();
      }) : [];
      const r = mrow(e.title, [when, e.where].filter(Boolean).join(' · '),
        mine.length ? `${mine.length} note${mine.length > 1 ? 's' : ''}` : '');
      if (mine.length) r.title = txt(mine[0].text).slice(0, 240);
      if (c) r.style.setProperty('--c', c.colour);
      return r;
    });
  }

  function drawGoals(p) {
    const box = $('goals');
    const projects = p.projects || [], goals = p.goals || [];
    const sel = $('goalparent');
    if (sel) {
      const keep = sel.value;
      sel.textContent = '';
      const none = el('option', null, 'No project'); none.value = ''; sel.append(none);
      projects.forEach(pr => { const o = el('option', null, pr.title); o.value = pr.id; sel.append(o); });
      sel.value = keep;
    }
    box.textContent = '';
    if (!projects.length && !goals.length) { box.append(el('p', 'dim', 'No projects or goals yet.')); return; }
    const goalRow = g => {
      const r = el('div', 'mrow sub');
      const l = el('div', 'mmain');
      l.append(el('b', null, txt(g.title)), bar(Number(g.value) || 0));
      r.append(l, el('span', 'mright', Math.round(Number(g.value) || 0) + '%'));
      const dn = el('input'); dn.type = 'range'; dn.min = 0; dn.max = 100; dn.value = Number(g.value) || 0;
      dn.addEventListener('change', () => plan({ do: 'update', id: g.id, value: Number(dn.value) }));
      r.append(dn, removeBtn(g.id));
      return r;
    };
    projects.forEach(pr => {
      const mine = goals.filter(g => g.parent === pr.id);
      const avg = mine.length ? Math.round(mine.reduce((n, g) => n + (Number(g.value) || 0), 0) / mine.length) : null;
      const r = mrow(pr.title, pr.area || 'project', avg != null ? avg + '%' : `${mine.length} goals`);
      r.append(removeBtn(pr.id));
      box.append(r);
      mine.forEach(g => box.append(goalRow(g)));
    });
    const loose = goals.filter(g => !projects.some(pr => pr.id === g.parent));
    if (loose.length) { box.append(mrow('Unfiled goals', '', '')); loose.forEach(g => box.append(goalRow(g))); }
  }

  function drawIdeas(list) {
    rows($('ideas'), list.slice().reverse(), 'Empty. Say "idea: ..." or use quick capture.', i => {
      const r = mrow(i.note || i.title, dayMonth((i.added || '').slice(0, 10)), null);
      const ok = el('button', 'pill', 'Done');
      ok.addEventListener('click', () => plan({ do: 'update', id: i.id, done: true }));
      r.append(ok, removeBtn(i.id));
      return r;
    });
  }

  function drawTrips(list) {
    rows($('trips'), list, 'No trips planned.', t => {
      const r = mrow(t.title, [dayMonth(t.date), t.note].filter(Boolean).join(' · '), null);
      const a = el('a', 'pill', 'Map');
      a.href = 'https://www.google.com/maps/search/' + encodeURIComponent(t.title); a.target = '_blank'; a.rel = 'noreferrer';
      r.append(a, removeBtn(t.id));
      return r;
    });
  }

  function drawPeople(list) {
    rows($('people'), list, 'Nobody watched yet. Say "keep in touch with Rahul every two weeks".', p => {
      const late = p.cadence_days && p.days_since != null && p.days_since > p.cadence_days;
      const bits = [p.cadence_days ? `every ${p.cadence_days} days` : '', p.open_follow_ups ? `${p.open_follow_ups} to ask` : '']
        .filter(Boolean).join(' · ');
      return mrow(p.name, bits, p.days_since != null ? (p.days_since === 0 ? 'today' : p.days_since + ' days ago') : 'never',
        late ? 'bad' : '');
    });
  }

  const STAGES = ['spec', 'build', 'preview', 'test', 'publish'];
  function drawVentures(list) {
    const box = $('ventures');
    box.textContent = '';
    if (!list.length) { box.append(el('p', 'dim', 'No ventures yet. Tell Atlas an idea and it lands here.')); return; }
    list.forEach(v => {
      const card = el('div', 'vcard');
      const top = el('div', 'vtop');
      top.append(el('b', null, txt(v.name)), el('span', 'tag ' + (v.status === 'live' ? 'paid' : ''), v.status));
      card.append(top);
      if (v.summary) card.append(el('p', 'dim', txt(v.summary)));
      const steps = el('div', 'vsteps');
      const at = STAGES.indexOf(v.stage);
      STAGES.forEach((s, i) => steps.append(el('span', 'vstep' + (i < at ? ' done' : i === at ? ' now' : ''), s)));
      card.append(steps);
      const m = v.metrics || {};
      card.append(el('p', 'dim', `Asked ${m.asked || 0} · tried it ${m.tried || 0} · trial ${m.trial || 0} · would pay ${m.would_pay || 0}`));
      if (v.next_action) card.append(mrow('Next', v.next_action, null));
      const acts = el('div', 'vacts');
      if (v.url) {
        const a = el('a', 'pill', 'Open live page'); a.href = v.url; a.target = '_blank'; a.rel = 'noreferrer'; acts.append(a);
      } else if (v.folder) {
        const b = el('button', 'pill', 'Publish');
        b.addEventListener('click', async () => {
          if (!confirm('Publish this to a public GitHub Pages site? Anyone with the link can see it.')) return;
          b.textContent = 'Publishing…'; b.disabled = true;
          try {
            const r = await fetch('/api/ventures', { method: 'POST', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ do: 'publish', id: v.id }) });
            const j = await r.json();
            if (!j.ok) alert('Could not publish: ' + (j.error || 'unknown'));
          } catch (e) { alert('Could not reach Atlas.'); }
          refresh(true);
        });
        acts.append(b);
      }
      card.append(acts);
      box.append(card);
    });
  }

  // ---- agent team: polled while anything is running, since each agent finishes at its own time
  const AGENT_TAG = { done: 'paid', failed: 'bad' };
  const teamOpen = new Set(), teamSeen = new Set();   // which runs are expanded; survives the 3-second redraw
  const ago = (t) => { const m = Math.round((Date.now() / 1000 - t) / 60); return m < 1 ? 'just now' : m < 60 ? m + ' min ago' : m < 1440 ? Math.round(m / 60) + ' h ago' : Math.round(m / 1440) + ' d ago'; };
  function drawTeam(runs) {
    const box = $('team');
    box.textContent = '';
    if (!runs.length) { box.append(el('p', 'dim', 'No team runs yet. Type a goal above, or ask Atlas to get the team on something.')); return; }
    runs.forEach((r, i) => {
      if (!teamSeen.has(r.id)) { teamSeen.add(r.id); if (i === 0) teamOpen.add(r.id); }   // the newest run opens itself once
      const d = el('details', 'trun ' + r.status);
      d.open = teamOpen.has(r.id);
      d.addEventListener('toggle', () => { if (d.open) teamOpen.add(r.id); else teamOpen.delete(r.id); });
      const sum = el('summary');
      const dots = el('span', 'tdots');
      (r.agents || []).forEach(a => dots.append(el('i', 'tdot ' + a.status)));
      sum.append(el('b', 'tgoal', txt(r.goal)), dots, el('span', 'tag ' + (AGENT_TAG[r.status] || ''), r.status), el('span', 'dim tago', ago(r.started)));
      d.append(sum);
      const body = el('div', 'tbody');
      if (r.result) body.append(el('p', 'tresult', txt(r.result)));
      (r.agents || []).forEach(a => {
        const row = el('details', 'tagent ' + a.status);
        const s2 = el('summary'); s2.append(el('b', null, txt(a.role)), el('span', 'dim', txt(a.task)), el('span', 'mright', a.status));
        row.append(s2);
        if (a.output) row.append(el('p', 'dim', txt(a.output)));
        body.append(row);
      });
      d.append(body);
      box.append(d);
    });
  }
  async function loadTeam() {
    try { const runs = await (await fetch('/api/team')).json(); drawTeam(runs); return runs.some(r => r.status === 'running'); }
    catch (e) { return false; }
  }
  let teamTimer = 0;
  function pollTeam() { clearTimeout(teamTimer); loadTeam().then(busy => { if (busy) teamTimer = setTimeout(pollTeam, 3000); }); }
  document.addEventListener('click', (e) => {
    if (e.target.matches('[data-dtab="team"]')) pollTeam();
    if (e.target.id !== 'teamgo') return;
    const g = $('teamgoal').value.trim(); if (!g) return;
    $('teamgoal').value = '';
    fetch('/api/team', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ goal: g }) }).then(pollTeam);
  });

  function drawMonthOverview(d) {
    const m = DESK.month, box = $('movr');
    box.textContent = '';
    const same = x => { const t = new Date(x); return t.getFullYear() === m.getFullYear() && t.getMonth() === m.getMonth(); };
    const evs = (d.events || []).filter(e => !e.muted && same(e.start)).length;
    const dls = (d.deadlines || []).filter(x => x.due_iso && same(x.due_iso));
    const open = dls.filter(x => !x.done).length;
    const goals = (d.plan || {}).goals || [];
    const gp = goals.length ? Math.round(goals.reduce((n, g) => n + (Number(g.value) || 0), 0) / goals.length) + '%' : '—';
    const best = Math.max(0, ...(d.habits || []).map(h => h.streak || 0));
    [['Events', evs], ['Deadlines open', open], ['Deadlines done', dls.length - open], ['Goal progress', gp],
     ['Best streak', best + 'd']].forEach(([k, v]) => {
      const c = el('div', 'mstat'); c.append(el('b', null, String(v)), el('span', 'dim', k)); box.append(c);
    });
  }

  // ------------------------------------------------------------------ whiteboard
  function whiteboard() {
    const cv = $('wb');
    if (!cv) return;
    const cx = cv.getContext('2d');
    let colour = '#e6f4f1', down = false, last = null;
    const KEY = 'atlas.whiteboard';
    const saved = localStorage.getItem(KEY);
    if (saved) { const img = new Image(); img.onload = () => cx.drawImage(img, 0, 0); img.src = saved; }
    const pos = e => {
      const r = cv.getBoundingClientRect();
      return { x: (e.clientX - r.left) * cv.width / r.width, y: (e.clientY - r.top) * cv.height / r.height };
    };
    cv.addEventListener('pointerdown', e => { down = true; last = pos(e); cv.setPointerCapture(e.pointerId); });
    cv.addEventListener('pointermove', e => {
      if (!down) return;
      const p = pos(e);
      cx.lineCap = 'round'; cx.lineJoin = 'round';
      cx.globalCompositeOperation = colour === 'erase' ? 'destination-out' : 'source-over';
      cx.strokeStyle = colour === 'erase' ? '#000' : colour;
      cx.lineWidth = colour === 'erase' ? 28 : 3;
      cx.beginPath(); cx.moveTo(last.x, last.y); cx.lineTo(p.x, p.y); cx.stroke();
      last = p;
    });
    const up = () => {
      if (!down) return;
      down = false;
      try { localStorage.setItem(KEY, cv.toDataURL()); } catch (e) { /* too big to keep */ }
    };
    cv.addEventListener('pointerup', up);
    cv.addEventListener('pointercancel', up);
    document.querySelectorAll('[data-wb]').forEach(b => b.addEventListener('click', () => {
      colour = b.dataset.wb;
      document.querySelectorAll('[data-wb]').forEach(x => x.classList.toggle('on', x === b));
    }));
    $('wbclear').addEventListener('click', () => { cx.clearRect(0, 0, cv.width, cv.height); localStorage.removeItem(KEY); });
    $('wbsave').addEventListener('click', () => {
      const a = document.createElement('a'); a.href = cv.toDataURL('image/png'); a.download = 'whiteboard.png'; a.click();
    });
  }

  // ------------------------------------------------------------------ wiring
  // The Actions panel does not create anything by itself: it puts the sentence in the box with the
  // cursor after it, so what happens next goes through Atlas like everything else does.
  const PREFILL = {
    lecture: 'Note for ',
    task: 'Remind me to ',
    assignment: 'Add a deadline: ',
    note: 'Note for ',
    study: 'Start a study block on ',
  };

  function boot() {
    safely('acts', () => {
      document.querySelectorAll('.act').forEach(b => b.addEventListener('click', () => {
        const k = b.dataset.act;
        if (k === 'study') { study(25, false); return; }
        const box = $('input');
        if (!box) return;
        box.value = PREFILL[k] || '';
        box.focus();
        box.setSelectionRange(box.value.length, box.value.length);
      }));
    });
    safely('study', () => {
      document.querySelectorAll('[data-study]').forEach(b =>
        b.addEventListener('click', () => study(Number(b.dataset.study), false)));
      $('tstop').addEventListener('click', () => study(0, true));
    });
    safely('dltabs', () => {
      document.querySelectorAll('[data-dl]').forEach(b => b.addEventListener('click', () => {
        document.querySelectorAll('[data-dl]').forEach(x => x.classList.toggle('on', x === b));
        DESK.dlView = b.dataset.dl;
        drawDeadlines((DESK.data || {}).deadlines || []);
      }));
    });
    safely('month', () => {
      $('mprev').addEventListener('click', () => { DESK.month.setMonth(DESK.month.getMonth() - 1); paint(); });
      $('mnext').addEventListener('click', () => { DESK.month.setMonth(DESK.month.getMonth() + 1); paint(); });
    });
    safely('rail', () => {
      const rail = () => document.body.classList.toggle('rail');
      $('railbtn').addEventListener('click', rail);
      $('railclose').addEventListener('click', () => document.body.classList.remove('rail'));
      // Clicking anywhere outside the panel (and not on its toggle) closes it.
      document.addEventListener('click', e => {
        if (!e.target.closest('#panel, #railbtn')) document.body.classList.remove('rail');
      });
    });
    safely('tabs', () => {
      const show = name => {
        document.querySelectorAll('#desk [data-tab]').forEach(n => { n.hidden = n.dataset.tab !== name; });
        document.querySelectorAll('.dtab').forEach(b => b.classList.toggle('on', b.dataset.dtab === name));
        try { localStorage.setItem('atlas.deskTab', name); } catch (e) { /* private mode */ }
        if (name === 'study') loadInbox();
      };
      document.querySelectorAll('.dtab').forEach(b => b.addEventListener('click', () => show(b.dataset.dtab)));
      show(localStorage.getItem('atlas.deskTab') || 'today');
    });
    safely('forms', () => {
      document.querySelectorAll('form.mini').forEach(f => f.addEventListener('submit', e => {
        e.preventDefault();
        const v = Object.fromEntries(new FormData(f).entries());
        if (!String(v.title || '').trim()) return;
        plan({ do: 'add', kind: f.dataset.form, ...v,
               value: v.value === '' || v.value == null ? undefined : Number(v.value),
               weight: v.weight ? Number(v.weight) : 0 });
        f.reset();
      }));
      $('capform').addEventListener('submit', async e => {
        e.preventDefault();
        const text = $('capin').value.trim();
        if (!text) return;
        const kind = $('capkind').value;
        if (kind === 'note') {
          // lecture notes are filed by module through Atlas, so hand it over in words
          const box = $('input'); if (box) { box.value = 'Note for ' + text; box.focus(); }
        } else {
          await plan({ do: 'add', kind, title: text, note: kind === 'idea' ? text : '', value: kind === 'goal' ? 0 : undefined });
        }
        $('capin').value = '';
      });
    });
    safely('whiteboard', whiteboard);
    safely('refreshbtns', addRefreshButtons);
    refresh();
    setInterval(refresh, REFRESH_MS);
  }

  // A reload button on every panel of the desk. They all read the same endpoint, so each one reloads the
  // lot, skipping the calendar cache, and spins until the new data has landed.
  function addRefreshButtons() {
    const make = () => {
      const b = el('button', 'rfbtn', '↻');
      b.type = 'button'; b.title = 'Reload';
      b.addEventListener('click', async e => {
        e.stopPropagation();
        document.querySelectorAll('.rfbtn').forEach(x => x.classList.add('spin'));
        await refresh(true);
        setTimeout(() => document.querySelectorAll('.rfbtn').forEach(x => x.classList.remove('spin')), 600);
      });
      return b;
    };
    document.querySelectorAll('#desk .block').forEach(block => {
      const head = block.querySelector('.bhead');
      if (block.querySelector('.rfbtn') || (head && head.textContent.trim() === 'Actions')) return;
      if (head) head.appendChild(make());
      else { block.classList.add('rfhost'); block.appendChild(make()); }     // the study timer has no header
    });
  }

  // The rail opens itself when a card lands, so an answer is never hidden behind a button he did
  // not know to press. But only for a card that arrives while he is watching: the socket replays
  // the cards already on the board when the page loads, and opening over the desk every time he
  // opens Atlas would make the dashboard something he has to dismiss to see.
  safely('observe', () => {
    const cards = $('cards');
    if (!cards) return;
    const settled = Date.now() + 2500;
    new MutationObserver(() => {
      const n = cards.querySelectorAll('.card').length;
      $('railcount').textContent = String(n); $('railcount').toggleAttribute('data-zero', !n);
      if (n && Date.now() > settled) document.body.classList.add('rail');
    }).observe(cards, { childList: true });
  });

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();

  window.AtlasDesk = { refresh: () => refresh(true) };
})();
