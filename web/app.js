'use strict';

const $ = (s, el = document) => el.querySelector(s);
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

const state = { tab: 'today', day: null, today: null, data: null, settings: null, draft: null, weights: null, busy: false };

// ---------- utils ----------
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const fmt = (n) => Math.round(n ?? 0).toLocaleString();
const fmt1 = (n) => (Math.round((n ?? 0) * 10) / 10).toLocaleString(undefined, { maximumFractionDigits: 1 });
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
const getToken = () => localStorage.getItem('morsel.token') || '';

async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  let body = opts.body;
  if (body && !(body instanceof FormData) && typeof body !== 'string') {
    headers['Content-Type'] = 'application/json';
    body = JSON.stringify(body);
  }
  const token = getToken();
  if (token) headers.Authorization = 'Bearer ' + token;
  let r;
  try {
    r = await fetch(path, { ...opts, headers, body });
  } catch {
    throw new Error("Can't reach your Morsel server.");
  }
  if (r.status === 401) {
    openTokenSheet();
    throw new Error('Enter your app token to continue.');
  }
  if (!r.ok) {
    let detail = r.statusText;
    try { detail = (await r.json()).detail; } catch {}
    if (Array.isArray(detail)) detail = detail.map((d) => d.msg).join('; ');
    throw new Error(detail || `Error ${r.status}`);
  }
  return r.json();
}

// ---------- toast ----------
let toastTimer;
function toast(text, isErr = false) {
  const t = $('#toast');
  t.textContent = text;
  t.classList.toggle('err', isErr);
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), Math.min(9000, 2500 + text.length * 45));
}
$('#toast').addEventListener('click', (e) => (e.currentTarget.hidden = true));

// ---------- tabs ----------
function setTab(tab) {
  state.tab = tab;
  document.querySelectorAll('#tabs button').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
  composer.hidden = tab !== 'today';
  document.body.classList.toggle('no-composer', tab !== 'today');
  window.scrollTo(0, 0);
  render();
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
      ${items.map((e) => `<button class="entry" data-entry="${e.id}">
          <span class="en"><div>${esc(e.name)}</div><small>${e.source === 'manual' ? 'quick add' : `${e.quantity ? esc(e.quantity) + ' · ' : ''}${fmt(e.grams)} g`}${e.source === 'estimate' ? ' · estimate' : ''}</small></span>
          <span class="ek">${fmt(e.nutrients.kcal)}</span></button>`).join('')}
    </section>`;
  }
  if (!meals) {
    meals = `<div class="card empty"><b>Nothing logged ${d.date === d.today ? 'yet' : 'this day'}</b>
      Just say what you ate, the way you'd text a friend.
      <div class="examples">
        <button data-example="2 scrambled eggs and toast with butter">“2 scrambled eggs and toast with butter”</button>
        <button data-example="chipotle chicken burrito bowl for lunch">“chipotle chicken burrito bowl for lunch”</button>
        <button data-example="weighed 182.4 this morning">“weighed 182.4 this morning”</button>
      </div></div>`;
  }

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
    ${meals}`;
}

view.addEventListener('click', (e) => {
  const nav = e.target.closest('[data-nav]');
  if (nav && state.tab === 'today') return loadDay(addDays(state.day, +nav.dataset.nav));
  const ex = e.target.closest('[data-example]');
  if (ex) { msg.value = ex.dataset.example; msg.focus(); return; }
  const en = e.target.closest('[data-entry]');
  if (en) return openEntrySheet(+en.dataset.entry);
  const wd = e.target.closest('[data-wdel]');
  if (wd) return deleteWeight(wd.dataset.wdel);
});

// ---------- talking to it ----------
function setBusy(on) {
  state.busy = on;
  composer.classList.toggle('busy', on);
  $('#send').innerHTML = on
    ? '<span class="spinner"></span>'
    : '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 12 20 4l-4 16-4-6-8-2Z"/></svg>';
}

async function send(text, opts = {}) {
  text = text.trim();
  if (!text || state.busy) return;
  setBusy(true);
  try {
    const body = { text, commit: false };
    if (state.day && state.day !== state.today) body.day = state.day;
    const r = await api('/api/message', { method: 'POST', body });
    msg.value = '';
    if (r.draft) {
      openDraft(r.draft);
      state.draft.voice = !!opts.voice;
      if (opts.voice) speak(r.reply + ' Tap log it to save.');
    } else {
      toast(r.reply);
      if (opts.voice) speak(r.reply);
      if (r.intent === 'log_weight' && r.day !== state.day) state.day = r.day;
      loadDay(state.day);
    }
  } catch (e) {
    toast(e.message, true);
    if (opts.voice) speak('Sorry, something went wrong.');
  } finally {
    setBusy(false);
  }
}

composer.addEventListener('submit', (e) => {
  e.preventDefault();
  msg.blur();
  send(msg.value);
});

// ---------- confirm card for a draft ----------
function openSheet(html) {
  sheetBody.innerHTML = html;
  sheet.hidden = false;
}
function closeSheet() {
  sheet.hidden = true;
  sheetBody.innerHTML = '';
  state.draft = null;
}
sheet.addEventListener('click', (e) => { if (e.target.closest('[data-close]')) closeSheet(); });

function openDraft(draft) {
  state.draft = structuredClone(draft);
  renderDraft();
}

function draftTotals() {
  const tot = { kcal: 0, protein: 0, carbs: 0, fat: 0 };
  for (const it of state.draft.items) {
    const n = scale(it.per100, it.grams);
    for (const k in tot) tot[k] += n[k];
  }
  return tot;
}

function renderDraft() {
  const dr = state.draft;
  const items = dr.items.map((it, i) => {
    const n = scale(it.per100, it.grams);
    const cands = it.candidates || [];
    const picker = cands.length > 1
      ? `<select data-cand="${i}" aria-label="Database match">${cands.map((c, j) =>
          `<option value="${j}" ${c.id === it.source_id && c.source === it.source ? 'selected' : ''}>${esc(c.name)}${c.brand ? ' · ' + esc(c.brand) : ''} (${fmt(c.per100.kcal)} kcal/100g)</option>`).join('')}</select>`
      : `<div class="matched">${esc(it.matched_name || '')}</div>`;
    return `<div class="ditem">
      <div class="dtop"><input class="dname" data-name="${i}" value="${esc(it.name)}" aria-label="Name"><button class="icon" data-remove="${i}" aria-label="Remove">✕</button></div>
      <div class="dmeta">
        <span class="tag ${it.source === 'estimate' ? 'warn' : ''}">${SOURCE_LABEL[it.source] || esc(it.source)}</span>
        ${it.warn ? '<span class="tag warn">double-check this match</span>' : ''}
        ${it.quantity ? `<span class="qty">“${esc(it.quantity)}”</span>` : ''}
      </div>
      ${picker}
      <div class="drow">
        <label class="grams"><input type="number" inputmode="decimal" min="1" step="1" data-grams="${i}" value="${Math.round(it.grams)}"> ${unitOf(it)}</label>
        <span class="dn" data-dn="${i}">${nutLine(n)}</span>
      </div>
    </div>`;
  }).join('');

  const tot = draftTotals();
  openSheet(`
    <h3>Log this?</h3>
    <div class="sub">${dayLabel(dr.day)} · check the amounts, then tap Log.</div>
    ${items || '<div class="empty">No items left.</div>'}
    <div class="dfoot">
      <div class="field"><select data-meal aria-label="Meal">${MEALS.map((m) => `<option value="${m}" ${m === dr.meal ? 'selected' : ''}>${MEAL_LABEL[m]}</option>`).join('')}</select></div>
      <div class="dtotal"><span class="muted">Total</span><span data-total>${nutLine(tot)}</span></div>
      <div class="row"><button class="btn" data-close>Cancel</button><button class="btn primary" data-commit ${dr.items.length ? '' : 'disabled'}>Log it</button></div>
    </div>`);
}

sheetBody.addEventListener('input', (e) => {
  const dr = state.draft;
  if (!dr) return;
  const t = e.target;
  if (t.dataset.grams != null) {
    const it = dr.items[+t.dataset.grams];
    it.grams = Math.max(0, parseFloat(t.value) || 0);
    $(`[data-dn="${t.dataset.grams}"]`, sheetBody).innerHTML = nutLine(scale(it.per100, it.grams));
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
    Object.assign(it, { source: c.source, source_id: c.id, per100: c.per100, warn: false,
      matched_name: c.name + (c.brand ? ' · ' + c.brand : '') });
    renderDraft();
  } else if (t.dataset.meal != null) {
    dr.meal = t.value;
  }
});

sheetBody.addEventListener('click', async (e) => {
  const rm = e.target.closest('[data-remove]');
  if (rm && state.draft) {
    state.draft.items.splice(+rm.dataset.remove, 1);
    return renderDraft();
  }
  const commit = e.target.closest('[data-commit]');
  if (commit && state.draft) {
    const dr = state.draft;
    if (dr.items.some((it) => !(it.grams > 0))) return toast('Every item needs an amount.', true);
    commit.disabled = true;
    try {
      const r = await api('/api/entries', { method: 'POST', body: {
        day: dr.day, meal: dr.meal,
        items: dr.items.map(({ name, quantity, grams, source, source_id, matched_name, per100 }) =>
          ({ name: name.trim() || 'Food', quantity, grams, source, source_id, matched_name, per100 })),
      } });
      closeSheet();
      toast(r.reply);
      if (dr.voice) speak(r.reply);
      state.day = dr.day;
      loadDay(dr.day);
    } catch (err) {
      commit.disabled = false;
      toast(err.message, true);
    }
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
      <div class="field"><label>${e.source === 'manual' ? 'Calories' : 'Amount (g)'}</label><input type="number" inputmode="decimal" min="1" id="eg" value="${Math.round(e.grams)}"></div>
      <div class="field"><label>Meal</label><select id="em">${MEALS.map((m) => `<option value="${m}" ${m === e.meal ? 'selected' : ''}>${MEAL_LABEL[m]}</option>`).join('')}</select></div>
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
    state.settings = await api('/api/settings');
    setupMic();
    if (state.tab === 'settings') renderSettings();
  } catch (e) {
    if (state.tab === 'settings') renderSettings();
    toast(e.message, true);
  }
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
        <button class="btn primary" style="width:100%">Save goals</button>
      </section></form>
      <h2>Server</h2>
      <section class="card muted" style="font-size:14px">
        AI model: <b style="color:var(--text)">${esc(s._server.model)}</b><br>
        Voice: ${{ ready: 'ready (Whisper)', loading: 'speech model loading…', error: '<span style="color:var(--over)">speech model failed to load — check the server log</span>', off: 'off on the server' }[s._server.voice_status] || 'off'}
        ${s._server.transcribe && !(navigator.mediaDevices && window.MediaRecorder) ? '<br><span style="color:var(--warn)">This browser can\'t record here. Open the app through your https:// address.</span>' : ''}<br>
        ${s._server.usda_demo_key ? '<span style="color:var(--warn)">Using USDA DEMO_KEY (very rate limited). Add a free key to .env.</span>' : 'USDA key: set'}
      </section>` : ''}
    <h2>This device</h2>
    <section class="card">
      <div class="field"><label for="tok">App token</label><input id="tok" type="password" value="${esc(getToken())}" autocomplete="off"></div>
      <button class="btn" id="savetok" style="width:100%">Save token</button>
      <label class="toggle"><input type="checkbox" id="speak" ${speakEnabled() ? 'checked' : ''}> Read replies aloud after I talk</label>
    </section>`;
  $('#speak').addEventListener('change', (e) => localStorage.setItem('morsel.speak', e.target.checked ? '1' : '0'));
  $('#savetok').addEventListener('click', () => {
    localStorage.setItem('morsel.token', $('#tok').value.trim());
    toast('Token saved.');
    loadSettings();
  });
  const f = $('#sform');
  if (f) f.addEventListener('submit', async (e) => {
    e.preventDefault();
    const num = (id) => { const v = parseFloat($('#' + id).value); return Number.isFinite(v) ? v : null; };
    const body = { weight_unit: $('#weight_unit').value, weight_goal: num('weight_goal') };
    for (const k of ['kcal_goal', 'protein_goal', 'carbs_goal', 'fat_goal']) { const v = num(k); if (v != null) body[k] = v; }
    try {
      state.settings = await api('/api/settings', { method: 'PUT', body });
      toast('Saved.');
      state.data = null;
    } catch (err) { toast(err.message, true); }
  });
}

function openTokenSheet() {
  if (!sheet.hidden && $('#tokin')) return;
  openSheet(`
    <h3>Connect to your server</h3>
    <div class="sub">Paste the APP_TOKEN from your server's .env file. It stays on this phone.</div>
    <div class="field"><input id="tokin" type="password" autocomplete="off" placeholder="App token"></div>
    <div class="row"><button class="btn primary" id="tokgo">Connect</button></div>`);
  $('#tokgo').addEventListener('click', () => {
    localStorage.setItem('morsel.token', $('#tokin').value.trim());
    closeSheet();
    setTab(state.tab);
  });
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
    const fd = new FormData();
    fd.append('file', blob, 'voice.' + (type.includes('webm') ? 'webm' : type.includes('ogg') ? 'ogg' : 'm4a'));
    let text = '', failed = false;
    try { text = (await api('/api/transcribe', { method: 'POST', body: fd })).text; }
    catch (e) { failed = true; toast(e.message, true); }
    micState('idle');
    if (text) { msg.value = text; send(text, { voice: true }); }
    else if (!failed) toast("Couldn't make out any words. Try again a little closer to the mic.", true);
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
  r.onresult = (e) => { msg.value = Array.from(e.results).map((x) => x[0].transcript).join(''); };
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
  msg.value = '';
  if (micBtn.dataset.mode === 'whisper') startWhisper();
  else if (SR) startBrowserRecognition();
}
micBtn.addEventListener('click', micToggle);

// ---------- start ----------
if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible' && state.tab === 'today' && sheet.hidden) loadDay(state.day);
});
setTab('today');
api('/api/settings').then((s) => { state.settings = s; setupMic(); }).catch(() => {});
