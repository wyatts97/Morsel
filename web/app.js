'use strict';

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));
const view = $('#view');
const sheet = $('#sheet');
const sheetBody = $('.sheet-body', sheet);
const msg = $('#msg');
const composer = $('#composer');
const micBtn = $('#mic');

const MEALS = ['breakfast', 'lunch', 'dinner', 'snack'];
const MEAL_LABEL = { breakfast: 'Breakfast', lunch: 'Lunch', dinner: 'Dinner', snack: 'Snacks' };
const SOURCE_LABEL = { usda: 'USDA', off: 'Open Food Facts', estimate: 'AI estimate', manual: 'Your number' };
// Calories you gave yourself are stored at 1 kcal per gram, so their amount field is in kcal.
const unitOf = (it) => (it.source === 'manual' ? 'kcal' : 'g');
// For foods logged by your own calories: "4 pieces × 70 kcal". Empty for a bare "240 kcal", which says nothing new.
const statedQty = (it) => (/^[\d.]+ kcal$/.test(it.quantity || '') ? '' : it.quantity || '');

const state = { tab: 'today', day: null, today: null, data: null, settings: null, draft: null, draftMsg: null,
  weights: null, busy: false, recents: [], user: null, auth: null, account: null, admin: null };

// ---------- utils ----------
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const fmt = (n) => Math.round(n ?? 0).toLocaleString();
const fmt1 = (n) => (Math.round((n ?? 0) * 10) / 10).toLocaleString(undefined, { maximumFractionDigits: 1 });
// Water is stored in ml and shown in fl oz or ml, as set in Settings.
const FL_OZ = 29.5735;
const waterUnit = () => state.data?.water?.unit || state.settings?.water_unit || 'oz';
function fmtWater(ml, unit = waterUnit(), withUnit = true) {
  if (unit === 'oz') return `${fmt(ml / FL_OZ)}${withUnit ? ' oz' : ''}`;
  return `${fmt(ml)}${withUnit ? ' ml' : ''}`;
}
const WATER_STEPS = { oz: [8, 16, 24].map((n) => n * FL_OZ), ml: [250, 500, 750] };
const scale = (per100, g) => {
  const o = {};
  for (const k of ['kcal', 'protein', 'carbs', 'fat']) o[k] = ((per100 && per100[k]) || 0) * g / 100;
  return o;
};
function addDays(iso, n) {
  const d = new Date(iso + 'T12:00:00');
  d.setDate(d.getDate() + n);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}
function dayLabel(iso) {
  if (iso === state.today) return 'Today';
  if (state.today && iso === addDays(state.today, -1)) return 'Yesterday';
  return new Date(iso + 'T12:00:00').toLocaleDateString(undefined, { weekday: 'long' });
}
const longDate = (iso) => new Date(iso + 'T12:00:00').toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
const nutLine = (n) => `<b>${fmt(n.kcal)}</b> kcal · <span class="p">${fmt(n.protein)}p</span> <span class="c">${fmt(n.carbs)}c</span> <span class="f">${fmt(n.fat)}f</span>`;

// ---------- API ----------
// The app is signed in with a session cookie. The X-Requested-With header tells the server the request comes
// from the app itself, which a page on another site can't fake.

// fetch with the sign-in and error handling; returns the Response.
async function request(path, opts = {}) {
  const headers = { 'X-Requested-With': 'morsel', ...(opts.headers || {}) };
  let body = opts.body;
  if (body && !(body instanceof FormData) && typeof body !== 'string') {
    headers['Content-Type'] = 'application/json';
    body = JSON.stringify(body);
  }
  let r;
  try {
    r = await fetch(path, { ...opts, headers, body, credentials: 'same-origin' });
  } catch {
    throw new Error("Can't reach your Morsel server.");
  }
  if (r.status === 401 && !path.startsWith('/api/auth/') && !path.startsWith('/api/account/password')) {
    showAuth('login', { expired: true }); // signed out elsewhere, or the session ran out
    throw new Error('Please sign in.');
  }
  if (!r.ok) {
    let detail = r.statusText;
    try { detail = (await r.json()).detail; } catch {}
    if (Array.isArray(detail)) detail = detail.map((d) => d.msg).join('; ');
    throw new Error(detail || `Error ${r.status}`);
  }
  return r;
}

async function api(path, opts = {}) {
  return (await request(path, opts)).json();
}

// Sends a message and reports Morsel's progress ("reading", "lookup", "answering") as it happens.
async function streamMessage(body, onStage) {
  let r;
  try {
    r = await request('/api/message/stream', { method: 'POST', body, headers: { Accept: 'text/event-stream' } });
  } catch (e) {
    if (/not found/i.test(e.message)) return api('/api/message', { method: 'POST', body }); // older server
    throw e;
  }
  const handle = (chunk) => {
    for (const line of chunk.split('\n')) {
      if (!line.startsWith('data: ')) continue;
      const ev = JSON.parse(line.slice(6));
      if (ev.error) throw new Error(ev.error);
      if (ev.result) return ev.result;
      if (ev.stage) onStage(ev);
    }
  };
  if (!r.body?.getReader) { // no streaming support: read it all at once
    for (const chunk of (await r.text()).split('\n\n')) { const res = handle(chunk); if (res) return res; }
    throw new Error('The server stopped responding.');
  }
  const reader = r.body.getReader();
  const dec = new TextDecoder();
  let buf = '';
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf('\n\n')) >= 0) {
      const res = handle(buf.slice(0, i));
      buf = buf.slice(i + 2);
      if (res) { reader.cancel().catch(() => {}); return res; }
    }
  }
  throw new Error('The server stopped responding.');
}

// ---------- toast ----------
let toastTimer, toastAction = null;
function toast(text, isErr = false, action = null) {
  if (isErr && document.body.classList.contains('signed-out')) return; // the sign-in page says what's wrong
  const t = $('#toast');
  t.innerHTML = `<span>${esc(text)}</span>${action ? `<button class="toast-act">${esc(action.label)}</button>` : ''}`;
  toastAction = action;
  t.classList.toggle('err', isErr);
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), action ? 6000 : Math.min(9000, 2500 + text.length * 45));
}
$('#toast').addEventListener('click', (e) => {
  e.currentTarget.hidden = true;
  if (e.target.closest('.toast-act') && toastAction) toastAction.run();
  toastAction = null;
});

// ---------- tabs ----------
// load: false when the data is already fresh (at start-up, it comes written into the page).
function setTab(tab, { load = true } = {}) {
  state.tab = tab;
  document.querySelectorAll('#tabs button').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
  composer.hidden = tab !== 'today';
  if (tab !== 'today') closeScanner();
  renderRecents();
  view.scrollTop = 0;
  render();
  if (!load) return;
  if (tab === 'today') loadDay(state.day);
  if (tab === 'weight') loadWeights();
  if (tab === 'settings') loadSettings();
}
$('#tabs').addEventListener('click', (e) => {
  const b = e.target.closest('button[data-tab]');
  if (b) setTab(b.dataset.tab);
});

function render() {
  if (state.tab === 'today') renderToday();
  else if (state.tab === 'weight') renderWeight();
  else renderSettings();
}

// ---------- today ----------
async function loadDay(day) {
  try {
    const d = await api('/api/day' + (day ? `?date=${day}` : ''));
    state.data = d;
    state.day = d.date;
    state.today = d.today;
    if (state.tab === 'today') renderToday();
  } catch (e) {
    if (!state.data) view.innerHTML = `<div class="card empty"><b>Not connected</b>${esc(e.message)}</div>`;
    toast(e.message, true);
  }
}

function renderToday() {
  const d = state.data;
  if (!d) { view.innerHTML = '<div class="empty">Loading…</div>'; return; }
  const g = d.goals, t = d.totals;
  const left = g.kcal - t.kcal;
  const pct = Math.min(t.kcal / (g.kcal || 1), 1);
  const C = 2 * Math.PI * 52;
  const bar = (label, cls, eaten, goal) => `
    <div class="macro"><div class="mrow"><span>${label}</span><span class="num">${fmt(eaten)} / ${fmt(goal)} g</span></div>
    <div class="bar"><i style="width:${Math.min(100, (eaten / (goal || 1)) * 100)}%;background:var(--${cls})"></i></div></div>`;

  const chips = [`<span class="chip">Eaten <b>${fmt(t.kcal)}</b> of ${fmt(g.kcal)}</span>`];
  if (d.weight) chips.push(`<span class="chip">Weight <b>${fmt1(d.weight)}</b> ${esc(d.weight_unit)}</span>`);
  if (d.activity?.steps) chips.push(`<span class="chip">Steps <b>${fmt(d.activity.steps)}</b></span>`);

  let meals = '';
  for (const m of MEALS) {
    const items = d.entries.filter((e) => e.meal === m);
    if (!items.length) continue;
    const kcal = items.reduce((s, e) => s + e.nutrients.kcal, 0);
    meals += `<section class="card meal" style="padding:4px 0">
      <div class="meal-head"><span>${MEAL_LABEL[m]}</span><span class="num">${fmt(kcal)} kcal</span></div>
      ${items.map((e) => `<div class="swipe"><button class="swipe-del" data-swdel="${e.id}" tabindex="-1">Delete</button>
        <button class="entry" data-entry="${e.id}">
          <span class="en"><div>${esc(e.name)}</div><small>${e.source === 'manual' ? esc(statedQty(e)) || 'quick add' : `${e.quantity ? esc(e.quantity) + ' · ' : ''}${fmt(e.grams)} g`}${e.source === 'estimate' ? ' · estimate' : ''}</small></span>
          <span class="ek">${fmt(e.nutrients.kcal)}</span></button></div>`).join('')}
    </section>`;
  }
  if (!meals && !chat.msgs.length) {
    meals = `<div class="card empty"><b>Nothing logged ${d.date === d.today ? 'yet' : 'this day'}</b>
      Just say what you ate, the way you'd text a friend.
      <div class="examples">
        <button data-example="2 scrambled eggs and toast with butter">“2 scrambled eggs and toast with butter”</button>
        <button data-example="chipotle chicken burrito bowl for lunch">“chipotle chicken burrito bowl for lunch”</button>
        <button data-example="weighed 182.4 this morning">“weighed 182.4 this morning”</button>
      </div>
      <p class="scan-tip">Something in a package? Tap the barcode button by the message box to scan it.</p></div>`;
  }

  const wt = d.water || { total_ml: 0, goal_ml: 1893, unit: 'oz', entries: [] };
  const wPct = Math.min(100, (wt.total_ml / (wt.goal_ml || 1)) * 100);
  const water = `<section class="card water" aria-label="Water">
      <div class="water-head">
        <span class="water-title"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5s-6 6.6-6 11a6 6 0 0 0 12 0c0-4.4-6-11-6-11Z"/></svg>Water</span>
        <span class="num"><b>${fmtWater(wt.total_ml, wt.unit, false)}</b> / ${fmtWater(wt.goal_ml, wt.unit)}${wt.total_ml >= wt.goal_ml ? ' <span class="water-done">✓</span>' : ''}</span>
      </div>
      <div class="bar"><i style="width:${wPct}%;background:var(--water)"></i></div>
      <div class="water-actions">
        <button type="button" class="water-minus" data-water-undo ${wt.entries.length ? '' : 'disabled'} aria-label="Remove the last water you logged">−</button>
        ${WATER_STEPS[wt.unit === 'ml' ? 'ml' : 'oz'].map((ml) => `<button type="button" data-water-add="${ml}">+${fmtWater(ml, wt.unit)}</button>`).join('')}
      </div>
    </section>`;

  const atBottom = view.scrollHeight - view.scrollTop - view.clientHeight < 80;
  view.innerHTML = `
    <div class="daynav">
      <button data-nav="-1" aria-label="Previous day">‹</button>
      <div class="title"><h1>${dayLabel(d.date)}</h1><small>${longDate(d.date)}</small></div>
      <button data-nav="1" aria-label="Next day" ${d.date >= d.today ? 'disabled' : ''}>›</button>
    </div>
    <section class="card summary">
      <div class="ring-wrap">
        <svg class="ring" viewBox="0 0 120 120" aria-hidden="true">
          <circle class="track" cx="60" cy="60" r="52"/>
          <circle class="prog ${left < 0 ? 'over' : ''}" cx="60" cy="60" r="52" stroke-dasharray="${C}" stroke-dashoffset="${C * (1 - pct)}"/>
        </svg>
        <div class="ring-label"><b class="num">${fmt(Math.abs(left))}</b><span>${left < 0 ? 'kcal over' : 'kcal left'}</span></div>
      </div>
      <div class="macros">
        ${bar('Protein', 'protein', t.protein, g.protein)}
        ${bar('Carbs', 'carbs', t.carbs, g.carbs)}
        ${bar('Fat', 'fat', t.fat, g.fat)}
      </div>
    </section>
    <div class="chips">${chips.join('')}</div>
    ${water}
    ${meals}
    <section id="chat" class="chat" aria-live="polite"></section>`;
  renderChat(false, false);
  if (atBottom && chat.msgs.length) view.scrollTop = view.scrollHeight;
}

view.addEventListener('click', (e) => {
  const nav = e.target.closest('[data-nav]');
  if (nav && state.tab === 'today') return loadDay(addDays(state.day, +nav.dataset.nav));
  const ex = e.target.closest('[data-example]');
  if (ex) { setMsg(ex.dataset.example); msg.focus(); return; }
  const sd = e.target.closest('[data-swdel]');
  if (sd) return deleteEntry(+sd.dataset.swdel);
  const en = e.target.closest('[data-entry]');
  if (en) {
    if (swipe.suppressClick) return;
    if (en.closest('.swipe.open')) return closeSwipes();
    return openEntrySheet(+en.dataset.entry);
  }
  const act = e.target.closest('[data-act]');
  if (act) return chatAction(act.dataset.act, act.closest('[data-msg]').dataset.msg);
  const wd = e.target.closest('[data-wdel]');
  if (wd) return deleteWeight(wd.dataset.wdel);
  const wa = e.target.closest('[data-water-add]');
  if (wa) return addWater(+wa.dataset.waterAdd, wa);
  if (e.target.closest('[data-water-undo]')) {
    const last = state.data?.water?.entries?.at(-1);
    if (last) return removeWater(last.id, true);
  }
});

// ---------- water ----------
function setWater(r) {
  if (state.data && r.total_ml != null) {
    state.data.water = { total_ml: r.total_ml, goal_ml: r.goal_ml, unit: r.unit, entries: r.entries };
    if (state.tab === 'today') renderToday();
  }
}
async function addWater(ml, btn) {
  if (btn) btn.disabled = true;
  try {
    const body = { ml };
    if (state.day && state.day !== state.today) body.day = state.day;
    const r = await api('/api/water', { method: 'POST', body });
    setWater(r);
    toast(`Added ${fmtWater(ml, r.unit)} of water.`, false, { label: 'Undo', run: () => removeWater(r.logged.id) });
  } catch (err) { toast(err.message, true); }
  finally { if (btn) btn.disabled = false; }
}
async function removeWater(id, announce = false) {
  try {
    const r = await api(`/api/water/${id}`, { method: 'DELETE' });
    setWater(r);
    if (announce) toast('Removed the last water you logged.');
  } catch (err) { toast(err.message, true); }
}

// ---------- chat ----------
// Today's conversation sits under your meals: what you said, Morsel's progress while it works, and its
// replies, including the foods it found with Log it / Edit buttons. Kept on this phone until midnight.
// Each account keeps its own chat on this device, so people sharing a phone or iPad don't see each other's.
const chatKey = () => 'morsel.chat.' + (state.user?.username || '').toLowerCase();
function localDay() {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
}
let chat = { date: localDay(), msgs: [] };
function loadChat() {
  try {
    const c = JSON.parse(localStorage.getItem(chatKey()));
    if (c && c.date === localDay() && Array.isArray(c.msgs)) { chat = c; return; }
  } catch {}
  chat = { date: localDay(), msgs: [] };
}
let msgSeq = Date.now();

function saveChat() {
  if (chat.date !== localDay()) { chat.date = localDay(); chat.msgs = chat.msgs.filter((m) => m.kind === 'thinking'); } // new day, new chat
  chat.msgs = chat.msgs.slice(-40);
  const keep = chat.msgs.filter((m) => m.kind !== 'thinking');
  if (state.user) try { localStorage.setItem(chatKey(), JSON.stringify({ date: chat.date, msgs: keep })); } catch {}
}

function addMsg(m, before = null) {
  m.id = String(++msgSeq);
  const i = before ? chat.msgs.indexOf(before) : -1;
  if (i >= 0) chat.msgs.splice(i, 0, m); else chat.msgs.push(m);
  saveChat();
  renderChat(true);
  return m;
}
function updateMsg(m, fields) {
  Object.assign(m, fields);
  saveChat();
  renderChat(true);
}
const findMsg = (id) => chat.msgs.find((m) => m.id === id);

// Only bubbles that changed are touched, so the rest of the chat never flickers. A bubble fades in when it is
// new or becomes something else (thinking -> an answer), not when its text changes or the whole page is redrawn.
function renderChat(scroll = false, fadeIn = true) {
  const el = $('#chat');
  if (!el) return;
  const old = new Map([...el.children].map((b) => [b.dataset.msg, b]));
  const ids = new Set(chat.msgs.map((m) => m.id));
  for (const [id, b] of old) if (!ids.has(id)) b.remove();
  let prev = null;
  for (const m of chat.msgs) {
    const html = bubbleHtml(m);
    let b = old.get(m.id);
    if (!b || b.shown.html !== html) {
      const same = b?.shown.kind === m.kind;
      if (same && m.kind === 'thinking') {
        $('.status', b).innerHTML = thinkingText(m); // the dots keep bouncing
      } else {
        const t = document.createElement('template');
        t.innerHTML = html;
        const next = t.content.firstElementChild;
        if (!same && fadeIn) next.classList.add('appear');
        if (b) b.replaceWith(next); else if (prev) prev.after(next); else el.prepend(next);
        b = next;
      }
      b.shown = { html, kind: m.kind };
    }
    prev = b;
  }
  if (scroll) requestAnimationFrame(() => view.scrollTo({ top: view.scrollHeight, behavior: 'smooth' }));
}

const STAGE = {
  hearing: () => 'is listening back…',
  reading: () => 'is reading your message…',
  lookup: (m) => `is looking up ${listNames(m.foods || [])}…`,
  barcode: () => 'is looking up that barcode…',
  answering: () => 'is checking your numbers…',
};
function listNames(names) {
  const n = names.map((x) => x.toLowerCase());
  if (!n.length) return 'your food';
  if (n.length > 3) return `${n.length} foods`;
  return n.length === 1 ? n[0] : n.slice(0, -1).join(', ') + ' and ' + n[n.length - 1];
}

const thinkingText = (m) =>
  `<b>Morsel</b> ${Date.now() - m.since > 9000 ? 'is still working on it…' : esc(STAGE[m.stage](m))}`;

function bubbleHtml(m) {
  if (m.kind === 'thinking') {
    return `<div class="bubble bot thinking" data-msg="${m.id}"><span class="dots"><i></i><i></i><i></i></span>
      <span class="status">${thinkingText(m)}</span></div>`;
  }
  if (m.kind === 'draft') return draftCardHtml(m);
  if (m.kind === 'receipt') {
    const undo = m.undoUntil > Date.now();
    return `<div class="bubble bot receipt" data-msg="${m.id}"><span class="tick">✓</span>
      <span>${esc(m.text)}</span>${undo ? '<button class="link" data-act="undo">Undo</button>' : ''}</div>`;
  }
  return `<div class="bubble ${m.who === 'me' ? 'me' : 'bot'}${m.err ? ' err' : ''}" data-msg="${m.id}">${esc(m.text)}</div>`;
}

function draftCardHtml(m) {
  const dr = m.draft;
  const tot = { kcal: 0, protein: 0, carbs: 0, fat: 0 };
  const rows = dr.items.map((it) => {
    const n = scale(it.per100, it.grams);
    for (const k in tot) tot[k] += n[k];
    const tag = it.remembered ? '<span class="tag ok">your usual</span>'
      : it.source === 'estimate' ? '<span class="tag warn">AI estimate</span>'
      : it.warn ? '<span class="tag warn">check this</span>' : '';
    const amount = it.source === 'manual' ? (statedQty(it) ? esc(statedQty(it)) + ' · ' : '') + 'your calories' : `${it.quantity ? esc(it.quantity) + ' · ' : ''}${fmt(it.grams)} g`;
    return `<div class="dc-row"><span class="dc-name">${esc(it.name)} ${tag}<small>${amount}${it.source !== 'manual' && it.matched_name ? ' · ' + esc(it.matched_name) : ''}</small></span>
      <span class="num">${fmt(n.kcal)}</span></div>`;
  }).join('');
  const when = dr.day === state.today ? MEAL_LABEL[dr.meal] : `${MEAL_LABEL[dr.meal]}, ${dayLabel(dr.day).toLowerCase()}`;
  return `<div class="bubble bot dcard" data-msg="${m.id}">
    <div class="dc-head"><span>Here's what I found</span><span class="muted">${esc(when)}</span></div>
    ${rows}
    <div class="dc-total"><span>${nutLine(tot)}</span></div>
    <div class="dc-actions"><button class="icon" data-act="discard" aria-label="Discard">✕</button>
      <button class="btn" data-act="edit">Edit</button><button class="btn primary" data-act="log">Log it</button></div>
  </div>`;
}

// The thinking bubble's "still working" note appears after a while without a server event.
setInterval(() => { if (chat.msgs.some((m) => m.kind === 'thinking' && Date.now() - m.since > 9000)) renderChat(); }, 1000);

function setBusy(on) {
  state.busy = on;
  composer.classList.toggle('busy', on);
}

function thinking(stage, before = null) {
  return addMsg({ who: 'bot', kind: 'thinking', stage, since: Date.now() }, before);
}

// Entries Morsel just logged, so "make that 3 eggs" knows what "that" is.
function recentIds() {
  for (let i = chat.msgs.length - 1; i >= 0; i--) {
    const m = chat.msgs[i];
    if (m.kind === 'receipt' && !m.undone) return m.entries;
  }
  return [];
}

async function send(text, opts = {}) {
  text = text.trim();
  if (!text || state.busy) { if (opts.thinking) dropMsg(opts.thinking); return; }
  setBusy(true);
  setMsg('');
  const th = opts.thinking || thinking('reading');
  addMsg({ who: 'me', kind: 'text', text }, th);
  updateMsg(th, { stage: 'reading', since: Date.now() });
  try {
    const body = { text, commit: false, recent_ids: recentIds() };
    if (state.day && state.day !== state.today) body.day = state.day;
    const r = await streamMessage(body, (ev) => updateMsg(th, { ...ev, since: Date.now() }));
    if (r.water && !r.draft) {
      showWaterReceipt(r.water, th);
      if (opts.voice) speak(r.reply);
      loadDay(state.day);
    } else if (r.draft) {
      if (r.water) showWaterReceipt(r.water);
      updateMsg(th, { kind: 'draft', draft: r.draft, voice: !!opts.voice });
      if (opts.voice) speak(r.reply + ' Tap log it to save.');
    } else {
      updateMsg(th, { kind: 'text', text: r.reply });
      if (opts.voice) speak(r.reply);
      if (r.intent === 'log_weight' && r.day !== state.day) state.day = r.day;
      if (r.updated || r.removed) loadRecents();
      loadDay(state.day);
    }
  } catch (e) {
    updateMsg(th, { kind: 'text', text: e.message, err: true });
    if (!msg.value) setMsg(text); // put it back so you can fix it and resend
    if (opts.voice) speak('Sorry, something went wrong.');
  } finally {
    setBusy(false);
  }
}

function dropMsg(m) {
  chat.msgs = chat.msgs.filter((x) => x !== m);
  saveChat();
  renderChat();
}

async function chatAction(act, id) {
  const m = findMsg(id);
  if (!m) return;
  if (act === 'edit') return openDraft(m);
  if (act === 'discard') return updateMsg(m, { kind: 'text', text: 'Discarded.', draft: null });
  if (act === 'log') return commitDraft(m);
  if (act === 'undo') return undoReceipt(m);
}

async function commitDraft(m) {
  const dr = m.draft;
  if (!dr.items.length) return toast('Nothing left to log.', true);
  if (dr.items.some((it) => !(it.grams > 0))) return toast('Every item needs an amount.', true);
  $$(`[data-msg="${m.id}"] [data-act]`).forEach((b) => (b.disabled = true));
  try {
    const r = await api('/api/entries', { method: 'POST', body: {
      day: dr.day, meal: dr.meal,
      items: dr.items.map(({ name, quantity, grams, source, source_id, matched_name, per100, lookup }) =>
        ({ name: name.trim() || 'Food', quantity, grams, source, source_id, matched_name, per100, lookup })),
    } });
    if (state.draftMsg === m) closeSheet();
    showReceipt(r, m);
    if (m.voice) speak(r.reply);
    state.day = dr.day;
    loadDay(dr.day);
  } catch (err) {
    $$(`[data-msg="${m.id}"] [data-act]`).forEach((b) => (b.disabled = false));
    toast(err.message, true);
  }
}

const UNDO_MS = 15000;
function showReceipt(r, m = null) {
  const kcal = r.logged.reduce((s, e) => s + e.nutrients.kcal, 0);
  const meal = r.logged[0].meal;
  const day = r.logged[0].day;
  const fields = {
    kind: 'receipt', draft: null, entries: r.logged.map((e) => e.id), undoUntil: Date.now() + UNDO_MS,
    text: `Logged ${meal}${day !== state.today ? ` (${dayLabel(day).toLowerCase()})` : ''}: ${r.logged.map((e) => e.name).join(', ')} · ${fmt(kcal)} kcal`,
  };
  if (m) updateMsg(m, fields); else m = addMsg({ who: 'bot', ...fields });
  setTimeout(() => renderChat(), UNDO_MS + 100); // hide the Undo button
  loadRecents();
}

function showWaterReceipt(w, m = null) {
  const fields = {
    kind: 'receipt', draft: null, entries: [], water: [w.id], undoUntil: Date.now() + UNDO_MS,
    text: `Logged ${fmtWater(w.ml, w.unit)} of water${w.day !== state.today ? ` (${dayLabel(w.day).toLowerCase()})` : ''} · ${fmtWater(w.total_ml, w.unit, false)} of ${fmtWater(w.goal_ml, w.unit)}`,
  };
  if (m) updateMsg(m, fields); else addMsg({ who: 'bot', ...fields });
  setTimeout(() => renderChat(), UNDO_MS + 100);
}

async function undoReceipt(m) {
  try {
    await Promise.all([
      ...(m.entries || []).map((id) => request(`/api/entries/${id}`, { method: 'DELETE' }).catch(() => {})),
      ...(m.water || []).map((id) => request(`/api/water/${id}`, { method: 'DELETE' }).catch(() => {})),
    ]);
    // Water receipts end with a running total that is stale once undone.
    const text = m.water?.length ? m.text.replace(/ · [^·]* of [^·]*$/, '') : m.text;
    updateMsg(m, { kind: 'text', undone: true, text: 'Undone. ' + text.replace(/^Logged/, 'Removed') });
    loadDay(state.day);
    loadRecents();
  } catch (e) { toast(e.message, true); }
}

// The message box grows to fit its text, so you can read back a whole dictation before it's sent.
function autosize() {
  msg.style.height = 'auto';
  // An empty box is sized to its placeholder, so hints like "Listening…" show in full.
  const empty = !msg.value;
  if (empty) msg.value = msg.placeholder;
  const h = msg.scrollHeight;
  if (empty) msg.value = '';
  msg.style.height = h + 2 + 'px';
  msg.style.overflowY = h + 2 > parseFloat(getComputedStyle(msg).maxHeight) ? 'auto' : 'hidden';
}
function setMsg(text) {
  msg.value = text;
  autosize();
}
msg.addEventListener('input', autosize);
// Enter sends, like the old one-line box; Shift+Enter still adds a line break.
msg.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    composer.requestSubmit();
  }
});

composer.addEventListener('submit', (e) => {
  e.preventDefault();
  send(msg.value);
});

// ---------- recent foods: one tap logs it again ----------
const recentsEl = $('#recents');
async function loadRecents() {
  try {
    state.recents = (await api('/api/recent?limit=12')).items;
    renderRecents();
  } catch {}
}
function renderRecents() {
  const items = state.recents || [];
  recentsEl.hidden = state.tab !== 'today' || !items.length;
  recentsEl.innerHTML = items.map((e, i) =>
    `<button type="button" data-recent="${i}">${esc(e.name)} <small>${fmt(e.nutrients.kcal)}</small></button>`).join('');
}
recentsEl.addEventListener('click', async (e) => {
  const b = e.target.closest('[data-recent]');
  if (!b || state.busy) return;
  const it = state.recents[+b.dataset.recent];
  b.disabled = true;
  try {
    const body = { items: [{ name: it.name, quantity: it.quantity, grams: it.grams, source: it.source,
      source_id: it.source_id, matched_name: it.matched_name, per100: it.per100 }] };
    if (state.day && state.day !== state.today) body.day = state.day;
    const r = await api('/api/entries', { method: 'POST', body });
    showReceipt(r);
    loadDay(state.day);
  } catch (err) { toast(err.message, true); }
  finally { b.disabled = false; }
});

// ---------- swipe an entry left to delete it ----------
const swipe = { el: null, x: 0, y: 0, base: 0, dx: 0, active: false, suppressClick: false };
const SWIPE_OPEN = -88;
function closeSwipes(except = null) {
  document.querySelectorAll('.swipe.open').forEach((s) => {
    if (s === except) return;
    s.classList.remove('open');
    $('.entry', s).style.transform = '';
  });
}
view.addEventListener('pointerdown', (e) => {
  const en = e.target.closest('.swipe .entry');
  swipe.suppressClick = false;
  if (!en || e.pointerType === 'mouse' && e.button !== 0) return;
  Object.assign(swipe, { el: en, x: e.clientX, y: e.clientY, dx: 0, active: false,
    base: en.closest('.swipe').classList.contains('open') ? SWIPE_OPEN : 0 });
});
view.addEventListener('pointermove', (e) => {
  if (!swipe.el) return;
  const dx = e.clientX - swipe.x, dy = e.clientY - swipe.y;
  if (!swipe.active) {
    if (Math.abs(dy) > 10 && Math.abs(dy) > Math.abs(dx)) { swipe.el = null; return; }
    if (Math.abs(dx) < 10) return;
    swipe.active = true;
    closeSwipes(swipe.el.closest('.swipe'));
    swipe.el.closest('.swipe').classList.add('swiping');
    swipe.el.style.transition = 'none';
    try { swipe.el.setPointerCapture(e.pointerId); } catch {}
  }
  swipe.dx = dx;
  swipe.el.style.transform = `translateX(${Math.min(0, Math.max(SWIPE_OPEN * 1.6, swipe.base + dx))}px)`;
});
function endSwipe() {
  const en = swipe.el;
  swipe.el = null;
  if (!en || !swipe.active) return;
  swipe.suppressClick = true;
  setTimeout(() => (swipe.suppressClick = false), 50);
  en.style.transition = '';
  en.closest('.swipe').classList.remove('swiping');
  const open = swipe.base + swipe.dx < SWIPE_OPEN / 2;
  en.closest('.swipe').classList.toggle('open', open);
  en.style.transform = open ? `translateX(${SWIPE_OPEN}px)` : '';
}
view.addEventListener('pointerup', endSwipe);
view.addEventListener('pointercancel', endSwipe);

async function deleteEntry(id) {
  const e = state.data.entries.find((x) => x.id === id);
  if (!e) return;
  try {
    await request(`/api/entries/${id}`, { method: 'DELETE' });
    loadDay(state.day);
    loadRecents();
    toast(`Deleted ${e.name}.`, false, { label: 'Undo', run: () => restoreEntry(e) });
  } catch (err) { toast(err.message, true); }
}
async function restoreEntry(e) {
  try {
    await api('/api/entries', { method: 'POST', body: { day: e.day, meal: e.meal, items: [{
      name: e.name, quantity: e.quantity, grams: e.grams, source: e.source, source_id: e.source_id,
      matched_name: e.matched_name, per100: e.per100 }] } });
    loadDay(state.day);
    loadRecents();
  } catch (err) { toast(err.message, true); }
}

// ---------- edit a draft in full (names, other matches, amounts, meal) ----------
function openSheet(html) {
  const wasOpen = !sheet.hidden;
  sheetBody.innerHTML = html;
  $('h3', sheetBody)?.setAttribute('id', 'sheet-title'); // the dialog's name for screen readers
  sheet.hidden = false;
  if (!wasOpen) { holdPage(true); sheetBody.focus({ preventScroll: true }); }
}
function closeSheet() {
  const wasOpen = !sheet.hidden;
  sheet.hidden = true;
  sheetBody.innerHTML = '';
  if (wasOpen) holdPage(false);
  const m = state.draftMsg;
  state.draft = null;
  state.draftMsg = null;
  if (m) { saveChat(); renderChat(); } // keep edits made in the sheet on the chat card
}
sheet.addEventListener('click', (e) => { if (e.target.closest('[data-close]')) closeSheet(); });

// While the sheet or the scanner is open, the page behind it is inert: Tab and screen readers stay inside.
// Closing puts focus back on what opened it, so keyboard and VoiceOver users keep their place. (Not into a
// text box: on a phone that would pop the keyboard up.)
let modalOpener = null;
function holdPage(on) {
  for (const el of [view, $('#dock')]) el.inert = on;
  if (on) { modalOpener = document.activeElement; return; }
  const o = modalOpener;
  modalOpener = null;
  if (o?.isConnected && o !== document.body && !o.matches('input, textarea, select')) o.focus({ preventScroll: true });
}

function openDraft(m) {
  state.draftMsg = m;
  state.draft = m.draft; // edited in place, so the chat card shows the changes
  renderDraft();
}

const servingsOf = (it) => Math.round((it.grams / it.serving_g) * 100) / 100;

function draftTotals() {
  const tot = { kcal: 0, protein: 0, carbs: 0, fat: 0 };
  for (const it of state.draft.items) {
    const n = scale(it.per100, it.grams);
    for (const k in tot) tot[k] += n[k];
  }
  return tot;
}

// Plain-text macros, for telling matches apart when the calories are yours and only these differ.
const macros = (n) => `${fmt(n.protein)}p ${fmt(n.carbs)}c ${fmt(n.fat)}f`;

function renderDraft() {
  const dr = state.draft;
  const items = dr.items.map((it, i) => {
    const n = scale(it.per100, it.grams);
    const cands = it.candidates || [];
    const picker = cands.length > 1
      ? `<select data-cand="${i}" aria-label="Database match">${cands.map((c, j) =>
          `<option value="${j}" ${c.id === it.source_id && c.source === it.source ? 'selected' : ''}>${esc(c.name)}${c.brand ? ' · ' + esc(c.brand) : ''} (${c.source === 'manual' ? macros(scale(c.per100, it.grams)) : `${fmt(c.per100.kcal)} kcal/100g`})</option>`).join('')}</select>`
      : `<div class="matched">${esc(it.matched_name || '')}</div>`;
    return `<div class="ditem">
      <div class="dtop"><input class="dname" data-name="${i}" value="${esc(it.name)}" aria-label="Name"><button class="icon" data-remove="${i}" aria-label="Remove">✕</button></div>
      <div class="dmeta">
        <span class="tag ${it.source === 'estimate' ? 'warn' : ''}">${SOURCE_LABEL[it.source] || esc(it.source)}</span>
        ${it.remembered ? '<span class="tag ok">your usual</span>' : ''}
        ${it.warn ? '<span class="tag warn">double-check this match</span>' : ''}
        ${(it.source === 'manual' ? statedQty(it) : it.quantity) ? `<span class="qty">“${esc(it.quantity)}”</span>` : ''}
      </div>
      ${picker}
      <div class="drow">
        <label class="grams"><input type="number" inputmode="decimal" min="1" step="1" data-grams="${i}" value="${Math.round(it.grams)}" aria-label="Amount in ${unitOf(it) === 'g' ? 'grams' : 'kcal'}"> ${unitOf(it)}</label>
        ${it.serving_g ? `<label class="grams serv"><input type="number" inputmode="decimal" min="0" step="0.5" data-serv="${i}" value="${servingsOf(it)}" aria-label="Servings"> serv.</label>` : ''}
        <span class="dn" data-dn="${i}">${nutLine(n)}</span>
      </div>
    </div>`;
  }).join('');

  const tot = draftTotals();
  openSheet(`
    <h3>Log this?</h3>
    <div class="sub">${dayLabel(dr.day)} · ${dr.items.some((it) => it.source !== 'manual') ? 'pick a different match or fix an amount. Morsel remembers your choice next time.' : 'these are your calories. The match only fills in protein, carbs and fat.'}</div>
    ${items || '<div class="empty">No items left.</div>'}
    <div class="dfoot">
      <div class="field"><select data-meal aria-label="Meal">${MEALS.map((m) => `<option value="${m}" ${m === dr.meal ? 'selected' : ''}>${MEAL_LABEL[m]}</option>`).join('')}</select></div>
      <div class="dtotal"><span class="muted">Total</span><span data-total>${nutLine(tot)}</span></div>
      <div class="row"><button class="btn" data-close>Done</button><button class="btn primary" data-commit ${dr.items.length ? '' : 'disabled'}>Log it</button></div>
    </div>`);
}

sheetBody.addEventListener('input', (e) => {
  const dr = state.draft;
  if (!dr) return;
  const t = e.target;
  if (t.dataset.grams != null || t.dataset.serv != null) {
    // Scanned foods can be set in grams or in servings from the label; each box follows the other.
    const i = t.dataset.grams ?? t.dataset.serv;
    const it = dr.items[+i];
    const value = Math.max(0, parseFloat(t.value) || 0);
    if (t.dataset.serv != null) {
      it.grams = value * it.serving_g;
      $(`[data-grams="${i}"]`, sheetBody).value = Math.round(it.grams);
    } else {
      it.grams = value;
      // Your own calories, retyped: "4 pieces × 70 kcal" no longer adds up, so keep only "4 pieces".
      if (it.source === 'manual' && it.quantity) it.quantity = it.quantity.replace(/(?: ×| at) [\d.]+ kcal.*$/, '');
      const serv = $(`[data-serv="${i}"]`, sheetBody);
      if (serv) serv.value = servingsOf(it);
    }
    $(`[data-dn="${i}"]`, sheetBody).innerHTML = nutLine(scale(it.per100, it.grams));
    $('[data-total]', sheetBody).innerHTML = nutLine(draftTotals());
  } else if (t.dataset.name != null) {
    dr.items[+t.dataset.name].name = t.value;
  }
});

sheetBody.addEventListener('change', (e) => {
  const dr = state.draft;
  if (!dr) return;
  const t = e.target;
  if (t.dataset.cand != null) {
    const it = dr.items[+t.dataset.cand];
    const c = it.candidates[+t.value];
    Object.assign(it, { source: c.source, source_id: c.id, per100: c.per100, warn: false, remembered: false,
      matched_name: (c.source === 'manual' ? 'Macros from ' : '') + c.name + (c.brand ? ' · ' + c.brand : '') });
    renderDraft();
  } else if (t.dataset.meal != null) {
    dr.meal = t.value;
  }
});

sheetBody.addEventListener('click', (e) => {
  const rm = e.target.closest('[data-remove]');
  if (rm && state.draft) {
    state.draft.items.splice(+rm.dataset.remove, 1);
    return renderDraft();
  }
  const commit = e.target.closest('[data-commit]');
  if (commit && state.draftMsg) {
    commit.disabled = true;
    commitDraft(state.draftMsg).finally(() => { commit.disabled = false; });
  }
});

// ---------- edit a logged entry ----------
function openEntrySheet(id) {
  const e = state.data.entries.find((x) => x.id === id);
  if (!e) return;
  const n = e.nutrients;
  openSheet(`
    <h3>${esc(e.name)}</h3>
    <div class="sub">${esc(e.matched_name || '')}${e.source ? ' · ' + (SOURCE_LABEL[e.source] || esc(e.source)) : ''}</div>
    <div class="grid2">
      <div class="field"><label for="eg">${e.source === 'manual' ? 'Calories' : 'Amount (g)'}</label><input type="number" inputmode="decimal" min="1" id="eg" value="${Math.round(e.grams)}"></div>
      <div class="field"><label for="em">Meal</label><select id="em">${MEALS.map((m) => `<option value="${m}" ${m === e.meal ? 'selected' : ''}>${MEAL_LABEL[m]}</option>`).join('')}</select></div>
    </div>
    <div class="dtotal"><span class="muted">Nutrition</span><span id="en">${nutLine(n)}</span></div>
    <div class="row"><button class="btn danger" id="edel">Delete</button><button class="btn primary" id="esave">Save</button></div>`);
  $('#eg').addEventListener('input', (ev) => {
    $('#en').innerHTML = nutLine(scale(e.per100, parseFloat(ev.target.value) || 0));
  });
  $('#esave').addEventListener('click', async () => {
    const grams = parseFloat($('#eg').value);
    if (!(grams > 0)) return toast('Enter an amount.', true);
    try {
      await api(`/api/entries/${id}`, { method: 'PATCH', body: { grams, meal: $('#em').value } });
      closeSheet();
      loadDay(state.day);
    } catch (err) { toast(err.message, true); }
  });
  $('#edel').addEventListener('click', async () => {
    if (!confirm(`Delete ${e.name}?`)) return;
    try {
      await api(`/api/entries/${id}`, { method: 'DELETE' });
      closeSheet();
      loadDay(state.day);
    } catch (err) { toast(err.message, true); }
  });
}

// ---------- weight ----------
async function loadWeights() {
  try {
    state.weights = await api('/api/weights?days=120');
    if (state.tab === 'weight') renderWeight();
  } catch (e) { toast(e.message, true); }
}

function movingAvg(items, days = 7) {
  return items.map((w, i) => {
    const end = new Date(w.day + 'T12:00:00');
    const win = items.slice(0, i + 1).filter((x) => (end - new Date(x.day + 'T12:00:00')) / 864e5 < days);
    return { day: w.day, value: win.reduce((s, x) => s + x.value, 0) / win.length };
  });
}

function chartSvg(items, goal) {
  if (items.length < 2) return '<div class="muted" style="padding:24px 0;text-align:center">Log a few weigh-ins to see your trend.</div>';
  const W = 340, H = 180, P = { l: 34, r: 8, t: 10, b: 20 };
  const t0 = new Date(items[0].day + 'T12:00:00').getTime();
  const t1 = new Date(items[items.length - 1].day + 'T12:00:00').getTime();
  const vals = items.map((w) => w.value).concat(goal ? [goal] : []);
  let lo = Math.min(...vals), hi = Math.max(...vals);
  const pad = Math.max(1, (hi - lo) * 0.15);
  lo -= pad; hi += pad;
  const x = (day) => P.l + ((new Date(day + 'T12:00:00').getTime() - t0) / Math.max(1, t1 - t0)) * (W - P.l - P.r);
  const y = (v) => P.t + (1 - (v - lo) / (hi - lo)) * (H - P.t - P.b);
  const avg = movingAvg(items);
  const ticks = [lo + pad, (lo + hi) / 2, hi - pad];
  return `<svg class="chart" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" role="img" aria-label="Weight trend">
    ${ticks.map((v) => `<text x="0" y="${y(v) + 3}">${fmt1(v)}</text>`).join('')}
    ${goal ? `<line class="goal" x1="${P.l}" x2="${W - P.r}" y1="${y(goal)}" y2="${y(goal)}"/>` : ''}
    ${items.map((w) => `<circle class="pt" cx="${x(w.day)}" cy="${y(w.value)}" r="2.5"/>`).join('')}
    <polyline class="avg" points="${avg.map((a) => `${x(a.day)},${y(a.value)}`).join(' ')}"/>
    <text x="${P.l}" y="${H - 4}">${longDate(items[0].day)}</text>
    <text x="${W - P.r}" y="${H - 4}" text-anchor="end">${longDate(items[items.length - 1].day)}</text>
  </svg>`;
}

function renderWeight() {
  const w = state.weights;
  if (!w) { view.innerHTML = '<div class="empty">Loading…</div>'; return; }
  const last = w.items[w.items.length - 1];
  const change = w.change_7d;
  view.innerHTML = `
    <div class="daynav"><div class="title" style="text-align:left"><h1>Weight</h1><small>Dots are weigh-ins; the line is the 7-day average.</small></div></div>
    <section class="card">
      <div class="wbig"><b class="num">${last ? fmt1(last.value) : '—'}</b><span class="muted">${esc(w.unit)}</span></div>
      <div class="muted">${change == null ? (last ? 'Latest: ' + longDate(last.day) : 'No weigh-ins yet') :
        `${change > 0 ? '▲' : change < 0 ? '▼' : '•'} ${fmt1(Math.abs(change))} ${esc(w.unit)} vs a week ago`}${w.goal ? ` · goal ${fmt1(w.goal)}` : ''}</div>
      ${chartSvg(w.items, w.goal)}
      <form class="addw" id="addw">
        <input type="number" inputmode="decimal" step="0.1" id="wval" placeholder="Today's weight (${esc(w.unit)})" aria-label="Weight">
        <button class="btn primary">Add</button>
      </form>
    </section>
    <h2>History</h2>
    <section class="card wlist" style="padding:0">
      ${w.items.slice().reverse().slice(0, 30).map((x) => `<div class="entry">
        <span class="en"><div>${fmt1(x.value)} ${esc(w.unit)}</div><small>${longDate(x.day)}</small></span>
        <button class="icon" data-wdel="${x.day}" aria-label="Delete">✕</button></div>`).join('') || '<div class="empty">Nothing yet.</div>'}
    </section>`;
  $('#addw').addEventListener('submit', async (e) => {
    e.preventDefault();
    const value = parseFloat($('#wval').value);
    if (!(value > 0)) return;
    try {
      await api('/api/weight', { method: 'POST', body: { value } });
      loadWeights();
    } catch (err) { toast(err.message, true); }
  });
}

async function deleteWeight(day) {
  if (!confirm(`Delete the weigh-in from ${longDate(day)}?`)) return;
  try {
    await api(`/api/weight/${day}`, { method: 'DELETE' });
    loadWeights();
  } catch (e) { toast(e.message, true); }
}

// ---------- settings ----------
async function loadSettings() {
  try {
    const [settings, account, admin] = await Promise.all([
      api('/api/settings'),
      api('/api/account'),
      state.user?.is_admin ? api('/api/admin/users') : Promise.resolve(null),
    ]);
    Object.assign(state, { settings, account, admin });
    setupMic();
    if (state.tab === 'settings') renderSettings();
  } catch (e) {
    if (state.tab === 'settings') renderSettings();
    toast(e.message, true);
  }
}

// Where phones reach this server: PUBLIC_URL from .env, else the address this page was opened at.
const publicUrl = () => (state.settings?._server?.public_url || location.origin).replace(/\/+$/, '');
// Server times are UTC, "YYYY-MM-DD HH:MM:SS".
function when(sqlTime) {
  if (!sqlTime) return '';
  const d = new Date(sqlTime.replace(' ', 'T') + 'Z');
  const sameDay = (a, b) => a.toDateString() === b.toDateString();
  if (sameDay(d, new Date())) return 'today';
  if (sameDay(d, new Date(Date.now() - 86400000))) return 'yesterday';
  const old = Date.now() - d > 300 * 86400000;
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: old ? 'numeric' : undefined });
}

function renderSettings() {
  const s = state.settings;
  const field = (id, label, val, extra = '') =>
    `<div class="field"><label for="${id}">${label}</label><input id="${id}" type="number" inputmode="decimal" value="${val ?? ''}" ${extra}></div>`;
  view.innerHTML = `
    <div class="daynav"><div class="title" style="text-align:left"><h1>Settings</h1></div></div>
    ${s ? `<form id="sform">
      <h2>Daily goals</h2>
      <section class="card">
        ${field('kcal_goal', 'Calories', s.kcal_goal)}
        <div class="grid2">${field('protein_goal', 'Protein (g)', s.protein_goal)}${field('carbs_goal', 'Carbs (g)', s.carbs_goal)}</div>
        <div class="grid2">${field('fat_goal', 'Fat (g)', s.fat_goal)}${field('weight_goal', 'Goal weight', s.weight_goal, 'step="0.1"')}</div>
        <div class="field"><label for="weight_unit">Weight unit</label><select id="weight_unit">
          <option value="lb" ${s.weight_unit === 'lb' ? 'selected' : ''}>Pounds (lb)</option>
          <option value="kg" ${s.weight_unit === 'kg' ? 'selected' : ''}>Kilograms (kg)</option></select></div>
        <div class="grid2">
          ${field('water_goal', 'Water goal', Math.round(s.water_unit === 'ml' ? s.water_goal : s.water_goal / FL_OZ), 'step="1" min="1"')}
          <div class="field"><label for="water_unit">Water unit</label><select id="water_unit">
            <option value="oz" ${s.water_unit !== 'ml' ? 'selected' : ''}>Fluid ounces (oz)</option>
            <option value="ml" ${s.water_unit === 'ml' ? 'selected' : ''}>Millilitres (ml)</option></select></div>
        </div>
        <button class="btn primary" style="width:100%">Save goals</button>
      </section></form>
      ${accountSection()}
      ${connectSection()}
      ${devicesSection()}
      ${peopleSection()}
      <h2>Theme</h2>
      <section class="card">
        <div class="themepick" role="radiogroup" aria-label="Theme">
          ${Object.entries(THEMES).map(([v, t]) => `
            <label class="tpick"><input type="radio" name="theme" value="${v}" ${s.theme === v ? 'checked' : ''}>
              <span class="swatch" style="--l:${t.light[0]};--la:${t.light[1]};--d:${t.dark[0]};--da:${t.dark[1]}"></span>${t.label}</label>`).join('')}
        </div>
        <div class="seg" role="radiogroup" aria-label="Appearance">
          ${[['auto', 'Auto'], ['light', 'Light'], ['dark', 'Dark']].map(([v, label]) => `
            <label><input type="radio" name="appearance" value="${v}" ${s.appearance === v ? 'checked' : ''}>${label}</label>`).join('')}
        </div>
        <p class="steps-intro" style="margin-top:10px">Auto follows your phone's light or dark setting.</p>
      </section>
      <h2>App icon</h2>
      <section class="card">
        <div class="iconpick" role="radiogroup" aria-label="App icon">
          ${ICONS.map(([v, label]) => `
            <label class="ipick"><input type="radio" name="appicon" value="${v}" ${(s.app_icon || 'light') === v ? 'checked' : ''}>
              <img src="/icon${iconSuffix(v)}-192.png" alt="" width="56" height="56">${label}</label>`).join('')}
        </div>
        <p class="steps-intro">Your phone keeps the icon it was installed with. To switch it:</p>
        <ol class="steps">
          <li><b>iPhone:</b> press and hold Morsel on your home screen, then Remove App › Delete from Home Screen.</li>
          <li>Open your Morsel address in Safari and pull down to reload, so it picks up the new icon.</li>
          <li>Tap Share › Add to Home Screen › Add.</li>
          <li>Open Morsel and sign in again. Your food and weight history lives on your server, so nothing is lost.</li>
        </ol>
        <p class="steps-intro"><b>Android:</b> uninstall Morsel, open it in Chrome, then choose Install app from the ⋮ menu.</p>
      </section>
      <h2>Server</h2>
      <section class="card muted" style="font-size:14px">
        AI model: <b style="color:var(--text)">${esc(s._server.model)}</b><br>
        Voice: ${{ ready: 'ready (Whisper)', loading: 'speech model loading…', error: '<span style="color:var(--over)">speech model failed to load — check the server log</span>', off: 'off on the server' }[s._server.voice_status] || 'off'}
        ${s._server.transcribe && !(navigator.mediaDevices && window.MediaRecorder) ? '<br><span style="color:var(--warn)">This browser can\'t record here. Open the app through your https:// address.</span>' : ''}<br>
        ${s._server.usda_demo_key ? '<span style="color:var(--warn)">Using USDA DEMO_KEY (very rate limited). Add a free key to .env.</span>' : 'USDA key: set'}
      </section>` : ''}
    <h2>This device</h2>
    <section class="card">
      <label class="toggle" style="margin-top:0"><input type="checkbox" id="speak" ${speakEnabled() ? 'checked' : ''}> Read replies aloud after I talk</label>
    </section>`;
  $('#speak').addEventListener('change', (e) => localStorage.setItem('morsel.speak', e.target.checked ? '1' : '0'));
  const setIcon = async (icon) => {
    try {
      state.settings = await api('/api/settings', { method: 'PUT', body: { app_icon: icon } });
      applyLook(state.settings);
      toast(`App icon set to ${iconLabel(icon)}. Reinstall Morsel to see it on your home screen.`);
    } catch (err) { toast(err.message, true); }
    if (state.tab === 'settings') renderSettings(); // the toast's button can be tapped from another tab
  };
  view.querySelectorAll('input[name=appicon]').forEach((r) => r.addEventListener('change', () => setIcon(r.value)));
  // A new theme or appearance shows at once and is saved behind it; if saving fails, it goes back.
  view.querySelectorAll('input[name=theme], input[name=appearance]').forEach((r) => r.addEventListener('change', async () => {
    const before = state.settings;
    const change = { [r.name]: r.value };
    applyLook({ ...before, ...change });
    try {
      state.settings = await api('/api/settings', { method: 'PUT', body: change });
    } catch (err) { applyLook(before); toast(err.message, true); renderSettings(); return; }
    const t = THEMES[state.settings.theme];
    if (r.name === 'theme' && t.icon !== state.settings.app_icon) {
      toast(`Theme set to ${t.label}.`, false, { label: `Use ${t.label} icon`, run: () => setIcon(t.icon) });
    }
  }));
  // Switching the water unit converts the goal shown, so 64 oz becomes 1893 ml rather than 64 ml.
  const wu = $('#water_unit');
  if (wu) wu.addEventListener('change', () => {
    const g = parseFloat($('#water_goal').value);
    if (Number.isFinite(g)) $('#water_goal').value = Math.round(wu.value === 'ml' ? g * FL_OZ : g / FL_OZ);
  });
  const f = $('#sform');
  if (f) f.addEventListener('submit', async (e) => {
    e.preventDefault();
    const num = (id) => { const v = parseFloat($('#' + id).value); return Number.isFinite(v) ? v : null; };
    const body = { weight_unit: $('#weight_unit').value, weight_goal: num('weight_goal'), water_unit: $('#water_unit').value };
    const wg = num('water_goal');
    if (wg > 0) body.water_goal = Math.round(body.water_unit === 'ml' ? wg : wg * FL_OZ);
    for (const k of ['kcal_goal', 'protein_goal', 'carbs_goal', 'fat_goal']) { const v = num(k); if (v != null) body[k] = v; }
    try {
      state.settings = await api('/api/settings', { method: 'PUT', body });
      toast('Saved.');
      state.data = null;
    } catch (err) { toast(err.message, true); }
  });
  if (s) bindAccountSections();
}

// ---------- settings: your account ----------
function accountSection() {
  const u = state.user;
  if (!u) return '';
  return `
    <h2>Account</h2>
    <section class="card">
      <div class="acct">
        <span class="avatar" aria-hidden="true">${esc(u.username[0])}</span>
        <span class="who"><b>${esc(u.username)}</b>${u.is_admin ? '<span class="badge">Admin</span>' : ''}
          <small>Signed in on this device</small></span>
      </div>
      <details class="disclose" id="pwbox"><summary>Change password</summary><div class="inner">
        <form id="pwform" autocomplete="on">
          <input type="text" name="username" autocomplete="username" value="${esc(u.username)}" hidden>
          <div class="field"><label for="pw_cur">Current password</label><input id="pw_cur" type="password" autocomplete="current-password" required></div>
          <div class="field"><label for="pw_new">New password</label><input id="pw_new" type="password" autocomplete="new-password" minlength="8" required></div>
          <button class="btn primary full">Change password</button>
          <p class="form-err" id="pw_err" role="alert"></p>
        </form>
        <p class="note">Other phones and computers signed in to your account will need to sign in again.</p>
      </div></details>
      <div class="btnrow"><button class="btn" id="signout">Sign out</button><button class="btn" id="signout_all">Sign out everywhere</button></div>
    </section>`;
}

// ---------- settings: widget and shortcuts, filled in for you ----------
function connectSection() {
  const url = esc(publicUrl());
  return `
    <h2>Widget &amp; shortcuts</h2>
    <section class="card setup">
      <details class="disclose" id="wbox"><summary>iPhone widget <small>Scriptable</small></summary><div class="inner">
        <p class="note">Makes the widget script with your address and a new token already filled in. Copy it into the free Scriptable app.</p>
        <div class="field"><label for="w_server">Morsel address</label><input id="w_server" type="url" inputmode="url" autocapitalize="none" value="${url}"></div>
        <div class="grid2">
          <div class="field"><label for="w_tap">When tapped</label><select id="w_tap">
            <option value="log">Run a shortcut</option><option value="open">Open Morsel</option></select></div>
          <div class="field"><label for="w_sc">Shortcut name</label><input id="w_sc" value="Log Food"></div>
        </div>
        <details class="disclose minor"><summary>Cloudflare Access (only if you use it)</summary><div class="inner">
          <div class="field"><label for="w_cfid">CF-Access-Client-Id</label><input id="w_cfid" autocapitalize="none" autocomplete="off"></div>
          <div class="field"><label for="w_cfsec">CF-Access-Client-Secret</label><input id="w_cfsec" type="password" autocomplete="off"></div>
        </div></details>
        <button class="btn primary full" id="w_make">Create widget script</button>
        <div id="w_out"></div>
      </div></details>
      <details class="disclose" id="sbox"><summary>Siri, Action button &amp; Health <small>Shortcuts</small></summary><div class="inner">
        <p class="note">Makes a token for the iOS Shortcuts app, and shows what to put in each shortcut's <b>Get Contents of URL</b> step.</p>
        <div class="field"><label for="s_server">Morsel address</label><input id="s_server" type="url" inputmode="url" autocapitalize="none" value="${url}"></div>
        <button class="btn primary full" id="s_make">Create shortcut token</button>
        <div id="s_out"></div>
      </div></details>
    </section>`;
}

function devicesSection() {
  const tokens = state.account?.tokens || [];
  return `
    <h2>Connected devices</h2>
    <section class="card list" id="devices" style="padding:0">
      ${tokens.map((t) => `<div class="entry">
        <span class="en"><div>${esc(t.name)}</div>
          <small>${esc(t.hint)} · made ${when(t.created_at)} · ${t.last_used_at ? 'used ' + when(t.last_used_at) : 'not used yet'}</small></span>
        <button class="icon" data-revoke="${t.id}" data-name="${esc(t.name)}" aria-label="Revoke ${esc(t.name)}">✕</button></div>`).join('')
      || '<div class="empty" style="padding:20px">No tokens yet. The widget and shortcut setups above each make one.</div>'}
    </section>`;
}

// ---------- settings: people (admins only) ----------
function peopleSection() {
  const a = state.admin;
  if (!a) return '';
  const me = state.user.id;
  return `
    <h2>People</h2>
    <section class="card list" style="padding:0">
      ${a.users.map((u) => `<div class="entry">
        <span class="en"><div>${esc(u.username)}${u.is_admin ? '<span class="badge">Admin</span>' : ''}${u.id === me ? ' <span class="muted" style="font-size:13px">(you)</span>' : ''}</div>
          <small>Joined ${when(u.created_at)} · ${u.last_seen_at ? 'last seen ' + when(u.last_seen_at) : 'never signed in'}</small></span>
        ${u.id === me ? '' : `<button class="icon" data-person="${u.id}" aria-label="Manage ${esc(u.username)}">⋯</button>`}</div>`).join('')}
    </section>
    <section class="card" style="margin-top:12px">
      ${a.registration === 'closed' ? '<p class="note" style="margin:0">New accounts are turned off (REGISTRATION=closed in .env).</p>' : `
        <p class="note">${a.registration === 'open'
          ? 'Anyone who can reach this server can make an account (REGISTRATION=open). You can also send an invite link.'
          : 'New people need an invite link. Each one works once, for 7 days.'}</p>
        <button class="btn primary full" id="invite">Create invite link</button>
        <div id="inv_out"></div>
        ${a.invites.length ? `<p class="kv">Unused invites</p>
          <div class="list">${a.invites.map((i) => `<div class="entry" style="padding:8px 2px">
            <span class="en"><div style="font-size:14px">Made ${when(i.created_at)} by ${esc(i.created_by || '?')}</div><small>Expires ${when(i.expires_at)}</small></span>
            <button class="icon" data-uninvite="${i.id}" aria-label="Cancel invite">✕</button></div>`).join('')}</div>` : ''}`}
    </section>`;
}

function bindAccountSections() {
  $('#signout')?.addEventListener('click', () => signOut(false));
  $('#signout_all')?.addEventListener('click', () => {
    if (confirm('Sign out on every phone and computer, including this one? Widgets and shortcuts keep working.')) signOut(true);
  });
  $('#pwform')?.addEventListener('submit', async (e) => {
    e.preventDefault();
    const err = $('#pw_err');
    err.textContent = '';
    try {
      await api('/api/account/password', { method: 'POST', body: { current: $('#pw_cur').value, new: $('#pw_new').value } });
      e.target.reset();
      $('#pwbox').open = false;
      toast('Password changed.');
    } catch (ex) { err.textContent = ex.message; }
  });
  $('#w_make')?.addEventListener('click', makeWidgetScript);
  $('#s_make')?.addEventListener('click', makeShortcutToken);
  $('#invite')?.addEventListener('click', makeInvite);
}

// One listener for the buttons in Settings' lists and outputs, which are redrawn as things change.
view.addEventListener('click', async (e) => {
  if (state.tab !== 'settings') return;
  const copy = e.target.closest('[data-copy]');
  if (copy) {
    const el = $(copy.dataset.copy);
    const ok = await copyText(el.value ?? el.textContent);
    toast(ok ? 'Copied.' : "Couldn't copy. Select the text and copy it yourself.", !ok);
    return;
  }
  const share = e.target.closest('[data-share]');
  if (share) {
    try { await navigator.share({ title: 'Join me on Morsel', url: $(share.dataset.share).value }); } catch {}
    return;
  }
  const rv = e.target.closest('[data-revoke]');
  if (rv) {
    if (!confirm(`Revoke “${rv.dataset.name}”? Anything using it stops working until you give it a new token.`)) return;
    try { await api(`/api/account/tokens/${rv.dataset.revoke}`, { method: 'DELETE' }); toast('Token revoked.'); loadAccountQuietly(); }
    catch (ex) { toast(ex.message, true); }
    return;
  }
  const ui = e.target.closest('[data-uninvite]');
  if (ui) {
    try { await api(`/api/admin/invites/${ui.dataset.uninvite}`, { method: 'DELETE' }); toast('Invite cancelled.'); loadSettings(); }
    catch (ex) { toast(ex.message, true); }
    return;
  }
  const p = e.target.closest('[data-person]');
  if (p) openPerson(state.admin.users.find((u) => u.id === +p.dataset.person));
});

// navigator.clipboard needs https (or localhost); fall back to the older copy command elsewhere.
async function copyText(text) {
  try { await navigator.clipboard.writeText(text); return true; } catch {}
  const ta = document.createElement('textarea');
  ta.value = text;
  ta.setAttribute('readonly', '');
  ta.style.cssText = 'position:fixed;top:0;left:0;opacity:0';
  document.body.append(ta);
  ta.select();
  ta.setSelectionRange(0, text.length);
  let ok = false;
  try { ok = document.execCommand('copy'); } catch {}
  ta.remove();
  return ok;
}

function cleanServer(id) {
  const v = $(id).value.trim().replace(/\/+$/, '');
  if (!/^https?:\/\/[^\s/]+/i.test(v)) throw new Error('Enter the full address, starting with https://');
  return v;
}

// Fills in the settings at the top of the widget script, leaving its comments in place.
function fillWidget(src, o) {
  const set = (name, val) => {
    src = src.replace(new RegExp(`^(const ${name} = )"[^"\\n]*"`, 'm'), (_, head) => head + JSON.stringify(val));
  };
  set('SERVER', o.server);
  set('TOKEN', o.token);
  set('TAP', o.tap);
  set('SHORTCUT_NAME', o.shortcut);
  if (o.cfId && o.cfSecret) {
    const headers = JSON.stringify({ 'CF-Access-Client-Id': o.cfId, 'CF-Access-Client-Secret': o.cfSecret }, null, 2);
    src = src.replace(/^const EXTRA_HEADERS = \{[\s\S]*?^\};/m, () => `const EXTRA_HEADERS = ${headers};`);
  }
  return src;
}

async function makeWidgetScript(e) {
  const btn = e.currentTarget;
  try {
    const server = cleanServer('#w_server');
    btn.disabled = true;
    const [template, t] = await Promise.all([
      request('/widget/morsel-widget.js').then((r) => r.text()),
      api('/api/account/tokens', { method: 'POST', body: { name: 'iPhone widget' } }),
    ]);
    const script = fillWidget(template, {
      server, token: t.token, tap: $('#w_tap').value, shortcut: $('#w_sc').value.trim() || 'Log Food',
      cfId: $('#w_cfid').value.trim(), cfSecret: $('#w_cfsec').value.trim(),
    });
    $('#w_out').innerHTML = `
      <p class="kv" style="margin-top:14px"><b>Your widget script</b></p>
      <p class="note">It contains a new token, <b>iPhone widget</b>, that can read and log to your Morsel, so don't share it.
        It's only shown now; if you lose it, make another.</p>
      <textarea class="code" id="w_code" readonly spellcheck="false">${esc(script)}</textarea>
      <button class="btn primary full" data-copy="#w_code">Copy script</button>
      <ol class="steps">
        <li>Install <b>Scriptable</b> from the App Store and open it.</li>
        <li>Tap <b>+</b>, paste the script, and name it <b>Morsel</b>.</li>
        <li>On your home screen, add a <b>Scriptable</b> widget (small or medium), tap it while editing, and pick the Morsel script. Lock-screen widgets work the same way.</li>
      </ol>`;
    loadAccountQuietly();
  } catch (ex) { toast(ex.message, true); }
  btn.disabled = false;
}

async function makeShortcutToken(e) {
  const btn = e.currentTarget;
  try {
    const server = cleanServer('#s_server');
    btn.disabled = true;
    const t = await api('/api/account/tokens', { method: 'POST', body: { name: 'Shortcuts' } });
    const row = (id, label, value) => `<p class="kv">${label}</p>
      <div class="copyrow"><input id="${id}" readonly value="${esc(value)}"><button class="btn" data-copy="#${id}">Copy</button></div>`;
    $('#s_out').innerHTML = `
      <p class="note" style="margin-top:14px">This token, <b>Shortcuts</b>, can read and log to your Morsel. It's only shown now.</p>
      ${row('s_auth', 'Header <b>Authorization</b> (Method POST, Request Body JSON)', 'Bearer ' + t.token)}
      ${row('s_msg', '<b>Log Food</b> (Siri, Action button): URL', server + '/api/message')}
      <p class="note">JSON body: <b>text</b> = Dictated Text, <b>commit</b> = true (Boolean). Then <b>Show Result</b> with the <b>reply</b> value.</p>
      ${row('s_health', '<b>Health sync</b> (daily automation): URL', server + '/api/health')}
      <p class="note">JSON body: <b>weight</b>, <b>steps</b>, <b>active_kcal</b> (Numbers from Find Health Samples). Leave out any you don't track.</p>`;
    loadAccountQuietly();
  } catch (ex) { toast(ex.message, true); }
  btn.disabled = false;
}

async function makeInvite(e) {
  const btn = e.currentTarget;
  btn.disabled = true;
  try {
    const inv = await api('/api/admin/invites', { method: 'POST' });
    const link = `${publicUrl()}/?invite=${encodeURIComponent(inv.code)}`;
    $('#inv_out').innerHTML = `
      <div class="copyrow" style="margin-top:12px"><input id="inv_link" readonly value="${esc(link)}">
        <button class="btn" data-copy="#inv_link">Copy</button>
        ${navigator.share ? '<button class="btn" data-share="#inv_link">Share</button>' : ''}</div>
      <p class="note">Send this to the person you're inviting. It works once, for 7 days.</p>`;
  } catch (ex) { toast(ex.message, true); }
  btn.disabled = false;
}

// Refresh the token list without redrawing the page, which would lose a script or token being shown.
async function loadAccountQuietly() {
  try {
    state.account = await api('/api/account');
    const tmp = document.createElement('div');
    tmp.innerHTML = devicesSection();
    $('#devices')?.replaceWith(tmp.querySelector('#devices'));
  } catch {}
}

function openPerson(u) {
  if (!u) return;
  openSheet(`
    <h3>${esc(u.username)}</h3>
    <div class="sub">Joined ${when(u.created_at)}${u.is_admin ? ' · admin' : ''}</div>
    <form id="resetpw">
      <div class="field"><label for="rp_new">New password</label>
        <input id="rp_new" type="password" autocomplete="new-password" minlength="8" required></div>
      <button class="btn primary full">Set new password</button>
      <p class="note" style="margin-top:8px">They'll be signed out everywhere and can sign in with the new password.</p>
    </form>
    <button class="btn danger full" id="rmuser" style="margin-top:8px">Remove ${esc(u.username)}</button>`);
  $('#resetpw').addEventListener('submit', async (e) => {
    e.preventDefault();
    try {
      await api(`/api/admin/users/${u.id}/password`, { method: 'POST', body: { password: $('#rp_new').value } });
      closeSheet();
      toast(`New password set for ${u.username}.`);
    } catch (ex) { toast(ex.message, true); }
  });
  $('#rmuser').addEventListener('click', async () => {
    if (!confirm(`Remove ${u.username} and all their food, water and weight history? This can't be undone.`)) return;
    try {
      await api(`/api/admin/users/${u.id}`, { method: 'DELETE' });
      closeSheet();
      toast(`Removed ${u.username}.`);
      loadSettings();
    } catch (ex) { toast(ex.message, true); }
  });
}

// ---------- theme and app icon ----------
// Swatch colours: each theme's page colour and accent, [light] and [dark]. The full palettes are in
// style.css; these also colour the status bar (as THEME_BG does in app.py).
const THEMES = {
  matcha: { label: 'Matcha', icon: 'light', light: ['#f3f5f1', '#437f17'], dark: ['#0e110f', '#b6f36a'] },
  oat: { label: 'Oat', icon: 'oat', light: ['#f6f0e4', '#9a5f2e'], dark: ['#1a1612', '#e3b77f'] },
  lavender: { label: 'Lavender', icon: 'lavender', light: ['#f5f3fb', '#6e4fd0'], dark: ['#13111a', '#c4b0ff'] },
  apricot: { label: 'Apricot', icon: 'apricot', light: ['#fbf4ee', '#c4541a'], dark: ['#17110d', '#ffa66b'] },
};
const ICONS = [['light', 'Matcha'], ['dark', 'Dark'], ['oat', 'Oat'], ['lavender', 'Lavender'], ['apricot', 'Apricot']];
const iconSuffix = (icon) => (icon && icon !== 'light' ? `-${icon}` : '');
const iconLabel = (icon) => (ICONS.find(([v]) => v === icon) || ICONS[0])[1];

// Show a theme, appearance and icon now. The server writes all of this into the page from your saved
// settings, so this is only for changes made here, and the offline copy of the page (see boot).
function applyLook(s) {
  const theme = THEMES[s?.theme] ? s.theme : 'matcha';
  const mode = ['light', 'dark'].includes(s?.appearance) ? s.appearance : 'auto';
  const icon = ICONS.some(([v]) => v === s?.app_icon) ? s.app_icon : 'light';
  const root = document.documentElement;
  root.dataset.theme = theme;
  root.dataset.mode = mode;
  // The status bar colour: one fixed colour, or one for each phone setting on Auto.
  document.querySelectorAll('meta[name=theme-color]').forEach((m) => m.remove());
  const t = THEMES[theme];
  const metas = mode === 'auto' ? [[t.light[0], 'light'], [t.dark[0], 'dark']] : [[t[mode][0]]];
  for (const [color, scheme] of metas) {
    const m = document.createElement('meta');
    m.name = 'theme-color';
    m.content = color;
    if (scheme) m.media = `(prefers-color-scheme: ${scheme})`;
    document.head.prepend(m);
  }
  // Home-screen icon links, so Add to Home Screen picks up a new icon without a reload.
  $('link[rel=apple-touch-icon]').href = `/apple-touch-icon${iconSuffix(icon)}.png`;
  $('link[rel=manifest]').href = `/manifest.webmanifest?icon=${icon}&theme=${theme}&mode=${mode}`;
  localStorage.setItem('morsel.look', JSON.stringify({ theme, appearance: mode, app_icon: icon }));
}

// ---------- sign in, sign up, first-run setup ----------
const authView = $('#auth');

function showAuth(mode, opts = {}) {
  if (document.body.classList.contains('signed-out') && authView.dataset.mode === mode) return;
  document.body.classList.add('signed-out');
  closeSheet();
  authView.dataset.mode = mode;
  const reg = state.auth?.registration || 'invite';
  const invite = opts.invite || authView.dataset.invite || '';
  authView.dataset.invite = invite;
  const sub = {
    setup: 'Welcome! Create the first account. It can invite other people, and anything logged before accounts becomes yours.',
    login: opts.expired ? 'You were signed out. Sign in to carry on.' : 'Sign in to your food log.',
    register: invite ? "You've been invited. Pick a username and password." : 'Create your account.',
  }[mode];
  const button = { setup: 'Create account', login: 'Sign in', register: 'Create account' }[mode];
  const canRegister = mode === 'login' && reg !== 'closed' && (reg === 'open' || invite);
  authView.innerHTML = `
    <div class="auth">
      <div class="auth-head">
        <img src="/icon-192.png" alt="" width="76" height="76">
        <h1>Morsel</h1>
        <p>${esc(sub)}</p>
      </div>
      <form class="card" id="authform" autocomplete="on" novalidate>
        ${mode === 'setup' ? `
          <div class="field"><label for="a_code">Setup code</label>
            <input id="a_code" autocomplete="one-time-code" autocapitalize="characters" spellcheck="false" required></div>
          <p class="hint">Printed in the server log when Morsel starts (<code>docker compose logs morsel</code>). Your old APP_TOKEN works too.</p>` : ''}
        <div class="field"><label for="a_user">Username</label>
          <input id="a_user" name="username" autocomplete="username" autocapitalize="none" autocorrect="off" spellcheck="false" required></div>
        <div class="field"><label for="a_pass">Password</label>
          <input id="a_pass" name="password" type="password" autocomplete="${mode === 'login' ? 'current-password' : 'new-password'}" required></div>
        ${mode !== 'login' ? '<p class="hint">At least 8 characters.</p>' : ''}
        <button class="btn primary" id="a_go">${button}</button>
        <p class="form-err" id="a_err" role="alert"></p>
      </form>
      <p class="auth-switch">${canRegister ? 'New here? <button class="link" data-auth="register">Create an account</button>' : ''}
        ${mode === 'register' ? 'Already have an account? <button class="link" data-auth="login">Sign in</button>' : ''}
        ${mode === 'login' && !canRegister ? 'Need an account? Ask the person who runs this server for an invite link.' : ''}</p>
    </div>`;
  $('#authform').addEventListener('submit', (e) => { e.preventDefault(); submitAuth(mode); });
  setTimeout(() => $(mode === 'setup' ? '#a_code' : '#a_user')?.focus(), 50);
}

authView.addEventListener('click', (e) => {
  const b = e.target.closest('[data-auth]');
  if (b) showAuth(b.dataset.auth);
});

async function submitAuth(mode) {
  const err = $('#a_err');
  const go = $('#a_go');
  err.textContent = '';
  const body = { username: $('#a_user').value.trim(), password: $('#a_pass').value };
  if (!body.username || !body.password) { err.textContent = 'Enter a username and password.'; return; }
  if (mode === 'setup') body.code = $('#a_code').value.trim();
  if (mode === 'register' && authView.dataset.invite) body.invite = authView.dataset.invite;
  go.disabled = true;
  try {
    await api(`/api/auth/${mode}`, { method: 'POST', body });
    // A fresh page load starts clean for this account: its chat, settings and home-screen icon.
    location.replace('/');
  } catch (ex) {
    err.textContent = ex.message;
    go.disabled = false;
  }
}

async function signOut(everywhere) {
  try { await api('/api/auth/logout' + (everywhere ? '?everywhere=true' : ''), { method: 'POST' }); } catch {}
  location.replace('/');
}

// ---------- voice ----------
// Tap the mic and talk. Recording stops by itself after you pause, the audio goes to Whisper on your
// server, and the text is sent like a typed message. Replies to voice messages are read aloud.
const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
const PLACEHOLDER = msg.placeholder;
const voice = { rec: null, recognizer: null, ctx: null, timer: null, cancelled: false };

const speakEnabled = () => localStorage.getItem('morsel.speak') !== '0';

function speak(text) {
  if (!speakEnabled() || !window.speechSynthesis || !text) return;
  speechSynthesis.cancel();
  const u = new SpeechSynthesisUtterance(text.replace(/\bkcal\b/g, 'calories').replace(/(\d)\s?g\b/g, '$1 grams'));
  u.rate = 1.05;
  speechSynthesis.speak(u);
}

// iOS only lets a page speak after a tap has started speech once, so prime it from the mic tap.
function unlockSpeech() {
  if (!window.speechSynthesis || voice.unlocked) return;
  const u = new SpeechSynthesisUtterance(' ');
  u.volume = 0;
  speechSynthesis.speak(u);
  voice.unlocked = true;
}

function setupMic() {
  const server = !!state.settings?._server?.transcribe;
  const canRecord = !!(navigator.mediaDevices?.getUserMedia && window.MediaRecorder);
  micBtn.dataset.mode = server && canRecord ? 'whisper' : SR ? 'browser' : '';
  micBtn.hidden = !micBtn.dataset.mode;
}

function micState(mode) {
  micBtn.classList.toggle('rec', mode === 'listening');
  msg.placeholder = mode === 'listening' ? 'Listening… tap the mic when done'
    : mode === 'transcribing' ? 'Transcribing…' : PLACEHOLDER;
  autosize();
  msg.disabled = mode === 'listening' || mode === 'transcribing';
}

function pickMime() {
  for (const t of ['audio/mp4', 'audio/webm;codecs=opus', 'audio/webm']) {
    if (window.MediaRecorder?.isTypeSupported?.(t)) return t;
  }
  return '';
}

// Watches the mic level: stops after ~1.5 s of quiet once you've started talking,
// gives up if nothing is said for 7 s, and caps a recording at 45 s.
function watchSilence(stream, onStop) {
  const Ctx = window.AudioContext || window.webkitAudioContext;
  if (!Ctx) return;
  const ctx = new Ctx();
  voice.ctx = ctx;
  const analyser = ctx.createAnalyser();
  analyser.fftSize = 1024;
  ctx.createMediaStreamSource(stream).connect(analyser);
  const buf = new Float32Array(analyser.fftSize);
  const started = performance.now();
  let heard = false, lastLoud = started, floor = 0.01;
  voice.timer = setInterval(() => {
    analyser.getFloatTimeDomainData(buf);
    let sum = 0;
    for (const v of buf) sum += v * v;
    const rms = Math.sqrt(sum / buf.length);
    const now = performance.now();
    if (!heard && now - started < 600) floor = Math.max(floor, rms * 1.5); // learn background noise
    if (rms > Math.max(0.02, floor * 2)) { heard = true; lastLoud = now; }
    if (heard && now - lastLoud > 1500) onStop(false);
    else if (!heard && now - started > 7000) onStop(true);
    else if (now - started > 45000) onStop(false);
  }, 100);
}

function stopWatching() {
  clearInterval(voice.timer);
  voice.timer = null;
  if (voice.ctx) { voice.ctx.close().catch(() => {}); voice.ctx = null; }
}

async function startWhisper() {
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true } });
  } catch (e) {
    return toast(e.name === 'NotAllowedError'
      ? 'Microphone access was blocked. Allow it in Settings → Safari → Microphone (or for this site).'
      : "Couldn't open the microphone.", true);
  }
  const mime = pickMime();
  const rec = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
  const chunks = [];
  voice.rec = rec;
  voice.cancelled = false;
  rec.ondataavailable = (e) => e.data.size && chunks.push(e.data);
  rec.onstop = async () => {
    stopWatching();
    stream.getTracks().forEach((t) => t.stop());
    voice.rec = null;
    if (voice.cancelled) { micState('idle'); return toast("Didn't hear anything. Tap the mic and try again."); }
    const type = rec.mimeType || mime || 'audio/mp4';
    const blob = new Blob(chunks, { type });
    if (blob.size < 1000) { micState('idle'); return; }
    micState('transcribing');
    const th = thinking('hearing');
    const fd = new FormData();
    fd.append('file', blob, 'voice.' + (type.includes('webm') ? 'webm' : type.includes('ogg') ? 'ogg' : 'm4a'));
    let text = '', error = '';
    try { text = (await api('/api/transcribe', { method: 'POST', body: fd })).text; }
    catch (e) { error = e.message; }
    micState('idle');
    if (text) send(text, { voice: true, thinking: th });
    else updateMsg(th, { kind: 'text', err: true,
      text: error || "I couldn't make out any words. Try again a little closer to the mic." });
  };
  rec.start(250);
  micState('listening');
  watchSilence(stream, (nothingSaid) => {
    if (voice.rec && voice.rec.state === 'recording') { voice.cancelled = nothingSaid; voice.rec.stop(); }
  });
}

function startBrowserRecognition() {
  const r = new SR();
  voice.recognizer = r;
  r.lang = 'en-US';
  r.interimResults = true;
  r.onresult = (e) => { setMsg(Array.from(e.results).map((x) => x[0].transcript).join('')); };
  r.onerror = (e) => { if (e.error !== 'no-speech' && e.error !== 'aborted') toast('Voice input failed: ' + e.error, true); };
  r.onend = () => {
    voice.recognizer = null;
    micState('idle');
    if (msg.value.trim()) send(msg.value, { voice: true });
  };
  micState('listening');
  msg.disabled = false;
  r.start();
}

function micToggle() {
  if (state.busy) return;
  unlockSpeech();
  if (window.speechSynthesis) speechSynthesis.cancel();
  if (voice.rec) { voice.rec.stop(); return; }           // tap again = done talking
  if (voice.recognizer) { voice.recognizer.stop(); return; }
  setMsg('');
  if (micBtn.dataset.mode === 'whisper') startWhisper();
  else if (SR) startBrowserRecognition();
}
micBtn.addEventListener('click', micToggle);

// ---------- barcode scanner ----------
// Tap the barcode button and point the camera at a package. The product is looked up on your server (Open Food
// Facts, then USDA) and comes back as a card to confirm, like a typed message. Browsers with a built-in barcode
// reader (Chrome on Android) use it; the rest (iPhone, iPad) load the reader in /vendor the first time.
const SCANNER_LIB = { script: '/vendor/barcode-detector-3.2.5.js', wasm: '/vendor/zxing-wasm-3.1.8/zxing_reader.wasm' };
const SCAN_FORMATS = ['ean_13', 'ean_8', 'upc_a', 'upc_e'];
const scanBtn = $('#scan');
const scanner = { el: null, stream: null, detector: null, running: false, last: '', hits: 0, torch: false };
let detectorReady = null;

function getDetector() {
  detectorReady ||= (async () => {
    if ('BarcodeDetector' in window) {
      try {
        const have = await BarcodeDetector.getSupportedFormats();
        const formats = SCAN_FORMATS.filter((f) => have.includes(f));
        if (formats.includes('ean_13')) return new BarcodeDetector({ formats });
      } catch {}
    }
    await new Promise((resolve, reject) => {
      const s = document.createElement('script');
      s.src = SCANNER_LIB.script;
      s.onload = resolve;
      s.onerror = () => reject(new Error("Couldn't load the barcode reader."));
      document.head.appendChild(s);
    });
    const lib = window.BarcodeDetectionAPI;
    // Served from this server, not a CDN. fireImmediately starts the download while the camera warms up.
    Promise.resolve(lib.prepareZXingModule({
      overrides: { locateFile: (path, prefix) => (path.endsWith('.wasm') ? SCANNER_LIB.wasm : prefix + path) },
      fireImmediately: true,
    })).catch(() => {});
    return new lib.BarcodeDetector({ formats: SCAN_FORMATS });
  })().catch((e) => { detectorReady = null; throw e; });
  return detectorReady;
}

const TORCH_ICON = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M7 2h10v4l-3 4v11a1 1 0 0 1-1 1h-2a1 1 0 0 1-1-1V10L7 6V2Zm4 10v3h2v-3h-2Z"/></svg>';

function openScanner() {
  if (scanner.el || state.busy) return;
  const el = document.createElement('div');
  el.className = 'scanner';
  el.setAttribute('role', 'dialog');
  el.setAttribute('aria-modal', 'true');
  el.setAttribute('aria-label', 'Scan a barcode');
  el.innerHTML = `
    <video playsinline muted autoplay aria-hidden="true"></video>
    <div class="scan-frame" aria-hidden="true"><i></i></div>
    <div class="scan-top">
      <button type="button" class="scan-round" data-scan="close" aria-label="Close the scanner">✕</button>
      <button type="button" class="scan-round" data-scan="torch" aria-label="Flashlight" aria-pressed="false" hidden>${TORCH_ICON}</button>
    </div>
    <div class="scan-bottom">
      <p class="scan-hint" role="status">Starting the camera…</p>
      <form class="scan-manual" novalidate>
        <input inputmode="numeric" maxlength="20" autocomplete="off" placeholder="Or type the numbers" aria-label="Barcode numbers">
        <button class="btn primary">Look up</button>
      </form>
      <label class="btn scan-photo">Take a photo instead<input type="file" accept="image/*" capture="environment" hidden></label>
    </div>`;
  document.body.appendChild(el);
  scanner.el = el;
  holdPage(true);
  el.addEventListener('click', (e) => {
    const b = e.target.closest('[data-scan]');
    if (b?.dataset.scan === 'close') closeScanner();
    else if (b?.dataset.scan === 'torch') toggleTorch(b);
  });
  $('form', el).addEventListener('submit', (e) => {
    e.preventDefault();
    const code = $('input', e.currentTarget).value.replace(/\D/g, '');
    if (code.length < 8 || code.length > 14) return scanHint('Barcodes have 8, 12 or 13 digits. Check the numbers and try again.');
    closeScanner();
    lookupBarcode(code);
  });
  const photo = $('input[type=file]', el);
  photo.addEventListener('click', () => { scanner.picking = true; }); // the camera app may hide this page meanwhile
  photo.addEventListener('change', (e) => { scanner.picking = false; if (e.target.files[0]) scanPhoto(e.target.files[0]); });
  photo.addEventListener('cancel', () => { scanner.picking = false; });
  $('[data-scan="close"]', el).focus();
  startCamera();
}

function scanHint(text) {
  const h = scanner.el && $('.scan-hint', scanner.el);
  if (h) h.textContent = text;
}

async function startCamera() {
  const detector = getDetector(); // load the reader while the camera starts
  detector.catch(() => {});
  if (!navigator.mediaDevices?.getUserMedia) return scanHint("The camera isn't available here. Take a photo or type the numbers.");
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({
      audio: false, video: { facingMode: { ideal: 'environment' }, width: { ideal: 1280 }, height: { ideal: 720 } } });
  } catch (e) {
    return scanHint(e.name === 'NotAllowedError'
      ? 'Camera access is off for Morsel. Allow it in your browser settings, or take a photo instead.'
      : "Couldn't open the camera. Take a photo or type the numbers.");
  }
  if (!scanner.el) { stream.getTracks().forEach((t) => t.stop()); return; } // closed while asking
  scanner.stream = stream;
  const video = $('video', scanner.el);
  video.srcObject = stream;
  video.play().catch(() => {});
  const track = stream.getVideoTracks()[0];
  if (track?.getCapabilities?.().torch) $('[data-scan="torch"]', scanner.el).hidden = false;
  try { scanner.detector = await detector; } catch (e) { return scanHint(`${e.message} Type the numbers instead.`); }
  if (!scanner.el) return;
  scanHint('Point the camera at the barcode');
  scanLoop(video);
}

// Reads a few frames a second. A code counts once it is read twice in a row, so a blurry misread is ignored.
async function scanLoop(video) {
  scanner.running = true;
  while (scanner.running) {
    if (video.readyState >= 2 && !document.hidden) {
      try {
        const code = (await scanner.detector.detect(video)).map((b) => b.rawValue).find((v) => /^\d{8,14}$/.test(v));
        if (code) {
          scanner.hits = code === scanner.last ? scanner.hits + 1 : 1;
          scanner.last = code;
          if (scanner.hits >= 2) return scanned(code);
        }
      } catch {}
    }
    await new Promise((r) => setTimeout(r, 120));
  }
}

async function scanPhoto(file) {
  scanHint('Reading the photo…');
  try {
    const detector = scanner.detector || await getDetector();
    const found = await detector.detect(await createImageBitmap(file));
    const code = found.map((b) => b.rawValue).find((v) => /^\d{8,14}$/.test(v));
    if (code) return scanned(code);
    scanHint('No barcode in that photo. Try again closer, with the barcode flat and in focus.');
  } catch {
    scanHint("Couldn't read that photo. Type the numbers instead.");
  }
}

async function toggleTorch(btn) {
  const track = scanner.stream?.getVideoTracks()[0];
  if (!track) return;
  try {
    await track.applyConstraints({ advanced: [{ torch: !scanner.torch }] });
    scanner.torch = !scanner.torch;
    btn.setAttribute('aria-pressed', String(scanner.torch));
  } catch {}
}

function scanned(code) {
  navigator.vibrate?.(30);
  closeScanner();
  lookupBarcode(code);
}

function closeScanner() {
  if (!scanner.el) return;
  scanner.running = false;
  scanner.stream?.getTracks().forEach((t) => t.stop());
  scanner.el.remove();
  holdPage(false);
  Object.assign(scanner, { el: null, stream: null, last: '', hits: 0, torch: false, picking: false });
}

async function lookupBarcode(code) {
  if (state.busy) return;
  setBusy(true);
  const th = thinking('barcode');
  addMsg({ who: 'me', kind: 'text', text: `Scanned barcode ${code}` }, th);
  try {
    const q = state.day && state.day !== state.today ? `?day=${state.day}` : '';
    const r = await api(`/api/barcode/${encodeURIComponent(code)}${q}`);
    if (r.found) {
      updateMsg(th, { kind: 'draft', draft: r.draft });
    } else {
      updateMsg(th, { kind: 'text', text: `I couldn't find barcode ${r.code} in Open Food Facts or USDA. Tell me what it is instead, like “a chocolate chip Clif bar”.` });
      msg.focus();
    }
  } catch (e) {
    updateMsg(th, { kind: 'text', text: e.message, err: true });
  } finally {
    setBusy(false);
  }
}

scanBtn.addEventListener('click', openScanner);
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  if (scanner.el) closeScanner();
  else if (!sheet.hidden) closeSheet();
});
// Don't keep the camera on in the background (taking a photo for the scanner hides the page too: keep it open).
document.addEventListener('visibilitychange', () => { if (document.hidden && !scanner.picking) closeScanner(); });

// ---------- start ----------
// Fallback for iOS 26 home-screen apps that still get a short window (see the display-mode rule in style.css,
// which normally gets the full screen back). A short window already ends above the home indicator, so the
// dock only needs whatever part of the inset still overlaps it; with the full screen this is the whole inset.
function fitScreen() {
  const standalone = navigator.standalone || matchMedia('(display-mode: standalone)').matches;
  if (!standalone || !/iPhone|iPad|iPod/.test(navigator.userAgent)) return; // the CSS default is right
  const landscape = matchMedia('(orientation: landscape)').matches;
  const screenH = landscape ? Math.min(screen.width, screen.height) : Math.max(screen.width, screen.height);
  const missing = Math.max(0, screenH - window.innerHeight);
  document.documentElement.style.setProperty('--safe-b', `max(0px, min(env(safe-area-inset-bottom, 0px), 34px) - ${missing}px)`);
}
fitScreen();
window.addEventListener('resize', fitScreen);

// The dock (recent foods, message box, tab bar) floats over the page. Pad the page by the height it covers,
// so the last meal or message can always scroll clear of it, even as the message box grows.
const dock = $('#dock');
function fitDock() {
  document.documentElement.style.setProperty('--dock-h', `${document.body.clientHeight - dock.offsetTop}px`);
}
fitDock();
new ResizeObserver(fitDock).observe(dock);
window.addEventListener('resize', fitDock);
window.addEventListener('orientationchange', () => setTimeout(fitScreen, 300));

if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible' && state.user && state.tab === 'today' && sheet.hidden) loadDay(state.day);
});

async function boot() {
  // From before accounts: the app token and the shared chat aren't used any more.
  localStorage.removeItem('morsel.token');
  localStorage.removeItem('morsel.chat');
  const invite = new URLSearchParams(location.search).get('invite');
  if (invite) history.replaceState(null, '', location.pathname);
  // Signed in, the server writes your first screen's data into the page (see boot_data in app.py), so it
  // draws at once. Signed out, or from the offline copy of the page, there is none and we ask for it.
  let preset = null;
  try { preset = JSON.parse($('#boot')?.textContent || 'null'); } catch {}
  if (preset?.settings) localStorage.setItem('morsel.look', JSON.stringify(
    { theme: preset.settings.theme, appearance: preset.settings.appearance, app_icon: preset.settings.app_icon }));
  try {
    state.auth = preset?.auth || await api('/api/auth/status');
  } catch (e) {
    // The offline copy of the page is the signed-out one, in Matcha: use the look this phone last had.
    try { const look = JSON.parse(localStorage.getItem('morsel.look')); if (look) applyLook(look); } catch {}
    view.innerHTML = `<div class="card empty"><b>Not connected</b>${esc(e.message)}</div>`;
    return;
  }
  const { user, needs_setup: needsSetup } = state.auth;
  if (!user) return showAuth(needsSetup ? 'setup' : invite ? 'register' : 'login', { invite });
  if (invite) toast(`You're already signed in as ${user.username}. Sign out first to use the invite.`);
  state.user = user;
  loadChat();
  if (preset?.day) {
    Object.assign(state, { data: preset.day, day: preset.day.date, today: preset.day.today,
      settings: preset.settings, recents: preset.recents || [] });
    setupMic();
    setTab('today', { load: false });
    return;
  }
  setTab('today');
  loadRecents();
  api('/api/settings').then((s) => { state.settings = s; setupMic(); }).catch(() => {});
}
boot();
