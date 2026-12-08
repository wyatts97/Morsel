"""SQLite storage. Weights are stored in kg; nutrition is stored per 100 g plus the grams eaten."""
import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

from . import config

NUTRIENTS = ("kcal", "protein", "carbs", "fat", "fiber", "sugar", "sodium")
LB = 0.45359237
CACHE_DAYS = 30

DEFAULT_SETTINGS = {
    "kcal_goal": 2200,
    "protein_goal": 150,
    "carbs_goal": 220,
    "fat_goal": 70,
    "weight_unit": "lb",
    "weight_goal": None,
    "app_icon": "light",  # the home-screen icon: "light" (forest green) or "dark"
    "water_goal": 1893,   # ml a day (64 fl oz)
    "water_unit": "oz",   # how water is shown: "oz" or "ml"
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  day TEXT NOT NULL,
  meal TEXT NOT NULL,
  name TEXT NOT NULL,
  quantity TEXT,
  grams REAL NOT NULL,
  source TEXT,
  source_id TEXT,
  matched_name TEXT,
  per100 TEXT NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_entries_day ON entries(day);
CREATE TABLE IF NOT EXISTS weights (
  day TEXT PRIMARY KEY,
  kg REAL NOT NULL,
  source TEXT,
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS activity (
  day TEXT PRIMARY KEY,
  steps INTEGER,
  active_kcal REAL,
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS water (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  day TEXT NOT NULL,
  ml REAL NOT NULL,
  created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_water_day ON water(day);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS food_prefs (
  key TEXT PRIMARY KEY,
  data TEXT NOT NULL,
  updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS food_cache (
  key TEXT PRIMARY KEY,
  data TEXT NOT NULL,
  fetched_at TEXT NOT NULL DEFAULT (datetime('now'))
);
"""


@contextmanager
def conn():
    c = sqlite3.connect(config.DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    try:
        yield c
        c.commit()
    finally:
        c.close()


def init() -> None:
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with conn() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)


# ---------- nutrition helpers ----------

def scale(per100: dict, grams: float) -> dict:
    return {k: round(float(per100.get(k) or 0) * grams / 100, 1) for k in NUTRIENTS}


def sum_nutrients(rows: list[dict]) -> dict:
    out = {k: 0.0 for k in NUTRIENTS}
    for r in rows:
        for k in NUTRIENTS:
            out[k] += r["nutrients"].get(k, 0)
    return {k: round(v, 1) for k, v in out.items()}


# ---------- entries ----------

def _entry(row: sqlite3.Row) -> dict:
    d = dict(row)
    d["per100"] = json.loads(d["per100"])
    d["nutrients"] = scale(d["per100"], d["grams"])
    return d


def add_entries(day: str, meal: str, items: list[dict]) -> list[dict]:
    ids = []
    with conn() as c:
        for it in items:
            cur = c.execute(
                "INSERT INTO entries (day, meal, name, quantity, grams, source, source_id, matched_name, per100)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (day, meal, it["name"], it.get("quantity"), float(it["grams"]), it.get("source"),
                 it.get("source_id"), it.get("matched_name"), json.dumps(it["per100"])),
            )
            ids.append(cur.lastrowid)
        rows = c.execute(f"SELECT * FROM entries WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
    return [_entry(r) for r in rows]


def entries_for(day: str, meal: str | None = None) -> list[dict]:
    with conn() as c:
        if meal:
            rows = c.execute("SELECT * FROM entries WHERE day=? AND meal=? ORDER BY id", (day, meal)).fetchall()
        else:
            rows = c.execute("SELECT * FROM entries WHERE day=? ORDER BY id", (day,)).fetchall()
    return [_entry(r) for r in rows]


def get_entry(entry_id: int) -> dict | None:
    with conn() as c:
        row = c.execute("SELECT * FROM entries WHERE id=?", (entry_id,)).fetchone()
    return _entry(row) if row else None


def update_entry(entry_id: int, fields: dict) -> dict | None:
    allowed = {k: v for k, v in fields.items() if k in ("grams", "meal", "name", "day", "quantity") and v is not None}
    if allowed:
        sets = ", ".join(f"{k}=?" for k in allowed)
        with conn() as c:
            c.execute(f"UPDATE entries SET {sets} WHERE id=?", (*allowed.values(), entry_id))
    return get_entry(entry_id)


def get_entries(ids: list[int]) -> list[dict]:
    if not ids:
        return []
    with conn() as c:
        rows = c.execute(f"SELECT * FROM entries WHERE id IN ({','.join('?' * len(ids))}) ORDER BY id", ids).fetchall()
    return [_entry(r) for r in rows]


def last_batch(max_age_hours: float = 3) -> list[dict]:
    """The entries from the most recent log (saved together), if it was in the last few hours."""
    with conn() as c:
        row = c.execute("SELECT created_at FROM entries WHERE created_at >= datetime('now', ?)"
                        " ORDER BY id DESC LIMIT 1", (f"-{max_age_hours} hours",)).fetchone()
        if not row:
            return []
        rows = c.execute("SELECT * FROM entries WHERE created_at=? ORDER BY id", (row["created_at"],)).fetchall()
    return [_entry(r) for r in rows]


def recent_foods(limit: int = 8, days: int = 30) -> list[dict]:
    """Your most recently logged foods, one per name, newest first."""
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM entries WHERE id IN (SELECT MAX(id) FROM entries"
            " WHERE created_at >= datetime('now', ?) GROUP BY lower(name)) ORDER BY id DESC LIMIT ?",
            (f"-{days} days", limit)).fetchall()
    return [_entry(r) for r in rows]


def delete_entry(entry_id: int) -> bool:
    with conn() as c:
        return c.execute("DELETE FROM entries WHERE id=?", (entry_id,)).rowcount > 0


def daily_totals(start: str, end: str) -> list[dict]:
    """Totals per day between two ISO dates, inclusive, for days that have entries."""
    with conn() as c:
        rows = c.execute("SELECT * FROM entries WHERE day BETWEEN ? AND ? ORDER BY day", (start, end)).fetchall()
    by_day: dict[str, list] = {}
    for r in rows:
        e = _entry(r)
        by_day.setdefault(e["day"], []).append(e)
    return [{"day": d, **sum_nutrients(es)} for d, es in by_day.items()]


# ---------- weight & activity ----------

def to_kg(value: float, unit: str) -> float:
    return value * LB if unit == "lb" else value


def from_kg(kg: float, unit: str) -> float:
    return round(kg / LB if unit == "lb" else kg, 1)


def set_weight(day: str, kg: float, source: str = "manual") -> None:
    with conn() as c:
        c.execute(
            "INSERT INTO weights (day, kg, source) VALUES (?,?,?)"
            " ON CONFLICT(day) DO UPDATE SET kg=excluded.kg, source=excluded.source, updated_at=datetime('now')",
            (day, kg, source),
        )


def delete_weight(day: str) -> bool:
    with conn() as c:
        return c.execute("DELETE FROM weights WHERE day=?", (day,)).rowcount > 0


def weights(since: str | None = None) -> list[dict]:
    with conn() as c:
        if since:
            rows = c.execute("SELECT day, kg FROM weights WHERE day>=? ORDER BY day", (since,)).fetchall()
        else:
            rows = c.execute("SELECT day, kg FROM weights ORDER BY day").fetchall()
    return [dict(r) for r in rows]


def weight_on(day: str) -> float | None:
    with conn() as c:
        row = c.execute("SELECT kg FROM weights WHERE day=?", (day,)).fetchone()
    return row["kg"] if row else None


def set_activity(day: str, steps: int | None, active_kcal: float | None) -> None:
    with conn() as c:
        c.execute(
            "INSERT INTO activity (day, steps, active_kcal) VALUES (?,?,?)"
            " ON CONFLICT(day) DO UPDATE SET steps=COALESCE(excluded.steps, steps),"
            " active_kcal=COALESCE(excluded.active_kcal, active_kcal), updated_at=datetime('now')",
            (day, steps, active_kcal),
        )


def activity_on(day: str) -> dict | None:
    with conn() as c:
        row = c.execute("SELECT steps, active_kcal FROM activity WHERE day=?", (day,)).fetchone()
    return dict(row) if row else None


def weight_change(series: list[dict], days: int = 7) -> float | None:
    """Latest weight minus the latest weight recorded at least `days` before it (kg)."""
    if len(series) < 2:
        return None
    last = series[-1]
    cutoff = (date.fromisoformat(last["day"]) - timedelta(days=days)).isoformat()
    earlier = [w for w in series if w["day"] <= cutoff]
    if not earlier:
        return None
    return last["kg"] - earlier[-1]["kg"]


# ---------- water (stored in ml) ----------

FL_OZ = 29.5735


def add_water(day: str, ml: float) -> dict:
    with conn() as c:
        cur = c.execute("INSERT INTO water (day, ml) VALUES (?,?)", (day, float(ml)))
        row = c.execute("SELECT * FROM water WHERE id=?", (cur.lastrowid,)).fetchone()
    return dict(row)


def water_for(day: str) -> list[dict]:
    with conn() as c:
        rows = c.execute("SELECT * FROM water WHERE day=? ORDER BY id", (day,)).fetchall()
    return [dict(r) for r in rows]


def water_total(day: str) -> float:
    with conn() as c:
        row = c.execute("SELECT COALESCE(SUM(ml), 0) AS ml FROM water WHERE day=?", (day,)).fetchone()
    return round(row["ml"], 1)


def get_water(water_id: int) -> dict | None:
    with conn() as c:
        row = c.execute("SELECT * FROM water WHERE id=?", (water_id,)).fetchone()
    return dict(row) if row else None


def delete_water(water_id: int) -> bool:
    with conn() as c:
        return c.execute("DELETE FROM water WHERE id=?", (water_id,)).rowcount > 0


def daily_water(start: str, end: str) -> list[dict]:
    with conn() as c:
        rows = c.execute("SELECT day, SUM(ml) AS ml FROM water WHERE day BETWEEN ? AND ? GROUP BY day ORDER BY day",
                         (start, end)).fetchall()
    return [{"day": r["day"], "ml": round(r["ml"], 1)} for r in rows]


def water_amount(ml: float, unit: str) -> str:
    """'16 oz' or '500 ml', for replies."""
    if unit == "oz":
        return f"{ml / FL_OZ:,.0f} oz"
    return f"{ml:,.0f} ml"


# ---------- settings ----------

def get_settings() -> dict:
    with conn() as c:
        rows = c.execute("SELECT key, value FROM settings").fetchall()
    s = dict(DEFAULT_SETTINGS)
    for r in rows:
        s[r["key"]] = json.loads(r["value"])
    return s


def save_settings(values: dict) -> dict:
    with conn() as c:
        for k, v in values.items():
            if k in DEFAULT_SETTINGS:
                c.execute(
                    "INSERT INTO settings (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (k, json.dumps(v)),
                )
    return get_settings()


# ---------- remembered matches: the database food you picked last time for a given food ----------

def pref_get(key: str) -> dict | None:
    with conn() as c:
        row = c.execute("SELECT data FROM food_prefs WHERE key=?", (key,)).fetchone()
    return json.loads(row["data"]) if row else None


def pref_put(key: str, data: dict) -> None:
    with conn() as c:
        c.execute(
            "INSERT INTO food_prefs (key, data) VALUES (?,?)"
            " ON CONFLICT(key) DO UPDATE SET data=excluded.data, updated_at=datetime('now')",
            (key, json.dumps(data)),
        )


# ---------- food lookup cache ----------

def cache_get(key: str):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=CACHE_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    with conn() as c:
        row = c.execute("SELECT data FROM food_cache WHERE key=? AND fetched_at>=?", (key, cutoff)).fetchone()
    return json.loads(row["data"]) if row else None


def cache_put(key: str, data) -> None:
    with conn() as c:
        c.execute(
            "INSERT INTO food_cache (key, data) VALUES (?,?)"
            " ON CONFLICT(key) DO UPDATE SET data=excluded.data, fetched_at=datetime('now')",
            (key, json.dumps(data)),
        )
