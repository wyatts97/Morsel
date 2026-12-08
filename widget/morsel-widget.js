// Morsel home-screen widget for Scriptable (https://scriptable.app).
// Easiest: in Morsel, open Settings › Widget & shortcuts › iPhone widget. It gives you this script with the
// settings below already filled in. To fill them in by hand, make a token in the same place.
// Paste the script into a new Scriptable script, then add a Scriptable widget to your home screen
// (small, medium, or lock screen) and pick this script.

const SERVER = "https://morsel.yourdomain.com"; // your Morsel address, no trailing slash
const TOKEN = "paste-a-token-from-Morsel-Settings"; // decides whose food log the widget shows
const TAP = "log"; // "log" = run the "Log Food" Siri shortcut when tapped, "open" = open the Morsel web app
const SHORTCUT_NAME = "Log Food";
// Only if Cloudflare Access protects the hostname: your service token's headers.
const EXTRA_HEADERS = {
  // "CF-Access-Client-Id": "xxxx.access",
  // "CF-Access-Client-Secret": "xxxx",
};

// ---------------------------------------------------------------------------

const COLORS = {
  bg: new Color("#0e110f"),
  track: new Color("#262c27"),
  text: Color.white(),
  dim: new Color("#8d978f"),
  accent: new Color("#b6f36a"),
  over: new Color("#ff8a65"),
  protein: new Color("#74c3ff"),
  carbs: new Color("#ffd166"),
  fat: new Color("#ff9bb8"),
  water: new Color("#5fd0e6"),
};
const CACHE_FILE = "morsel-widget-cache.json";
const family = config.widgetFamily || "medium";
const lockScreen = family.startsWith("accessory");

async function fetchSummary() {
  const req = new Request(SERVER + "/api/summary?t=" + Date.now()); // never a cached copy
  req.headers = { ...EXTRA_HEADERS, Authorization: "Bearer " + TOKEN, "Cache-Control": "no-cache" };
  req.timeoutInterval = 15;
  const body = await req.loadString();
  const status = req.response.statusCode;
  let data;
  try { data = JSON.parse(body); } catch (_) {
    // Usually Cloudflare answering with a challenge or login page instead of passing the request on.
    throw new Error(`got a web page, not data (HTTP ${status}). Check Cloudflare Bot Fight Mode / Access.`);
  }
  if (status === 401) throw new Error(data.detail || "wrong token: make a new widget script in Morsel's Settings");
  if (status !== 200) throw new Error(data.detail || "HTTP " + status);
  return data;
}

async function loadSummary() {
  const fm = FileManager.local();
  const cachePath = fm.joinPath(fm.documentsDirectory(), CACHE_FILE);
  try {
    const data = await fetchSummary();
    data._fetched = Date.now();
    fm.writeString(cachePath, JSON.stringify(data));
    return { data, stale: false };
  } catch (e) {
    console.error("Morsel widget: " + e.message);
    // Offline or server asleep: show the last good data, with the reason it couldn't update.
    if (fm.fileExists(cachePath)) return { data: JSON.parse(fm.readString(cachePath)), stale: true, error: e };
    throw e;
  }
}

function timeOf(ms) {
  if (!ms) return "earlier";
  const df = new DateFormatter();
  df.useShortTimeStyle();
  df.useNoDateStyle();
  return df.string(new Date(ms));
}

function ringImage(pct, size, lineWidth, color, label, sublabel, mono) {
  const dc = new DrawContext();
  dc.size = new Size(size, size);
  dc.opaque = false;
  dc.respectScreenScale = true;
  const c = size / 2;
  const r = (size - lineWidth) / 2;

  dc.setLineWidth(lineWidth);
  dc.setStrokeColor(mono ? new Color("#ffffff", 0.25) : COLORS.track);
  dc.strokeEllipse(new Rect(lineWidth / 2, lineWidth / 2, size - lineWidth, size - lineWidth));

  const p = Math.max(0, Math.min(1, pct));
  if (p > 0) {
    const steps = Math.max(2, Math.round(180 * p));
    const pts = [];
    for (let i = 0; i <= steps; i++) {
      const a = -Math.PI / 2 + 2 * Math.PI * p * (i / steps);
      pts.push(new Point(c + r * Math.cos(a), c + r * Math.sin(a)));
    }
    const path = new Path();
    path.addLines(pts);
    dc.addPath(path);
    dc.setStrokeColor(mono ? Color.white() : color);
    dc.strokePath();
  }

  dc.setTextAlignedCenter();
  dc.setTextColor(mono ? Color.white() : COLORS.text);
  const big = size * 0.22;
  dc.setFont(Font.boldRoundedSystemFont(big));
  dc.drawTextInRect(label, new Rect(0, c - big * 0.78, size, big * 1.3));
  if (sublabel) {
    const small = size * 0.1;
    dc.setFont(Font.mediumSystemFont(small));
    dc.setTextColor(mono ? new Color("#ffffff", 0.7) : COLORS.dim);
    dc.drawTextInRect(sublabel, new Rect(0, c + big * 0.45, size, small * 1.4));
  }
  return dc.getImage();
}

function barImage(pct, width, height, color) {
  const dc = new DrawContext();
  dc.size = new Size(width, height);
  dc.opaque = false;
  dc.respectScreenScale = true;
  const track = new Path();
  track.addRoundedRect(new Rect(0, 0, width, height), height / 2, height / 2);
  dc.addPath(track);
  dc.setFillColor(COLORS.track);
  dc.fillPath();
  const w = Math.max(height, width * Math.max(0, Math.min(1, pct)));
  if (pct > 0) {
    const fill = new Path();
    fill.addRoundedRect(new Rect(0, 0, w, height), height / 2, height / 2);
    dc.addPath(fill);
    dc.setFillColor(color);
    dc.fillPath();
  }
  return dc.getImage();
}

const fmt = (n) => Math.round(n).toLocaleString();

function macroRow(stack, label, m, color) {
  const row = stack.addStack();
  row.layoutHorizontally();
  const l = row.addText(label);
  l.font = Font.mediumSystemFont(11);
  l.textColor = COLORS.dim;
  row.addSpacer();
  const v = row.addText(`${fmt(m.eaten)}/${fmt(m.goal)}g`);
  v.font = Font.mediumMonospacedSystemFont(11);
  v.textColor = COLORS.text;
  stack.addSpacer(3);
  const img = stack.addImage(barImage(m.eaten / (m.goal || 1), 150, 6, color));
  img.imageSize = new Size(150, 6);
}

function weightLine(w) {
  if (!w || w.latest == null) return null;
  let s = `${w.latest} ${w.unit}`;
  if (w.change_7d != null && Math.abs(w.change_7d) >= 0.1) s += `  ${w.change_7d > 0 ? "▲" : "▼"}${Math.abs(w.change_7d).toFixed(1)}`;
  return s;
}

// "32 / 64 oz" (or ml), or null for a server too old to report water.
function waterLine(wt) {
  if (!wt) return null;
  const conv = (ml) => fmt(wt.unit === "ml" ? ml : ml / 29.5735);
  return `${conv(wt.ml)} / ${conv(wt.goal_ml)} ${wt.unit === "ml" ? "ml" : "oz"} water`;
}

function build(data, stale, error) {
  const k = data.kcal;
  const over = k.left < 0;
  const pct = k.eaten / (k.goal || 1);
  const label = fmt(Math.abs(k.left));
  const sub = over ? "over" : "left";
  const w = new ListWidget();

  if (family === "accessoryCircular") {
    w.addAccessoryWidgetBackground = true;
    const img = w.addImage(ringImage(pct, 60, 6, COLORS.accent, label, sub, true));
    img.centerAlignImage();
    return w;
  }
  if (family === "accessoryRectangular") {
    const t1 = w.addText(`${label} kcal ${sub}`);
    t1.font = Font.boldSystemFont(15);
    const t2 = w.addText(`P ${fmt(data.protein.eaten)}  C ${fmt(data.carbs.eaten)}  F ${fmt(data.fat.eaten)}`);
    t2.font = Font.mediumSystemFont(12);
    const third = [waterLine(data.water), weightLine(data.weight)].filter(Boolean).join("  ·  ");
    if (third) { const t3 = w.addText(third); t3.font = Font.systemFont(12); t3.textOpacity = 0.8; t3.lineLimit = 1; t3.minimumScaleFactor = 0.8; }
    return w;
  }

  w.backgroundColor = COLORS.bg;
  const color = over ? COLORS.over : COLORS.accent;

  if (family === "small") {
    w.setPadding(12, 12, 12, 12);
    const img = w.addImage(ringImage(pct, 110, 11, color, label, `kcal ${sub}`));
    img.centerAlignImage();
    w.addSpacer(6);
    const p = w.addText(`${fmt(data.protein.eaten)} / ${fmt(data.protein.goal)}g protein`);
    p.font = Font.mediumSystemFont(11);
    p.textColor = COLORS.protein;
    p.centerAlignText();
    const wtl = waterLine(data.water);
    if (wtl) {
      const wt = w.addText(wtl);
      wt.font = Font.mediumSystemFont(11);
      wt.textColor = COLORS.water;
      wt.centerAlignText();
    }
  } else {
    w.setPadding(14, 16, 14, 16);
    const row = w.addStack();
    row.layoutHorizontally();
    row.centerAlignContent();
    const img = row.addImage(ringImage(pct, 120, 12, color, label, `kcal ${sub}`));
    img.imageSize = new Size(120, 120);
    row.addSpacer(16);
    const right = row.addStack();
    right.layoutVertically();
    macroRow(right, "Protein", data.protein, COLORS.protein);
    right.addSpacer(7);
    macroRow(right, "Carbs", data.carbs, COLORS.carbs);
    right.addSpacer(7);
    macroRow(right, "Fat", data.fat, COLORS.fat);
    const wtl = waterLine(data.water);
    if (wtl) {
      right.addSpacer(7);
      const t = right.addText(wtl);
      t.font = Font.mediumSystemFont(12);
      t.textColor = COLORS.water;
    }
    const wl = weightLine(data.weight);
    if (wl) {
      right.addSpacer(5);
      const t = right.addText("⚖︎ " + wl);
      t.font = Font.mediumSystemFont(12);
      t.textColor = COLORS.text;
    }
  }

  // Always say how fresh the numbers are; if this update failed, say why.
  w.addSpacer(4);
  const s = w.addText(stale
    ? `Not updated since ${timeOf(data._fetched)}: ${error ? error.message : "offline"}`
    : `Updated ${timeOf(data._fetched)}`);
  s.font = Font.systemFont(9);
  s.textColor = stale ? COLORS.over : COLORS.dim;
  s.lineLimit = 2;
  s.centerAlignText();
  return w;
}

function errorWidget(message) {
  const w = new ListWidget();
  w.backgroundColor = COLORS.bg;
  const t = w.addText("Morsel");
  t.font = Font.boldSystemFont(14);
  t.textColor = COLORS.accent;
  const m = w.addText(message);
  m.font = Font.systemFont(11);
  m.textColor = COLORS.dim;
  return w;
}

let widget;
try {
  const { data, stale, error } = await loadSummary();
  widget = build(data, stale, error);
} catch (e) {
  widget = errorWidget(String(e.message || e));
}

widget.url = TAP === "log"
  ? "shortcuts://run-shortcut?name=" + encodeURIComponent(SHORTCUT_NAME)
  : SERVER;
widget.refreshAfterDate = new Date(Date.now() + 15 * 60 * 1000);

if (config.runsInWidget) {
  Script.setWidget(widget);
} else {
  await widget.presentMedium();
}
Script.complete();
