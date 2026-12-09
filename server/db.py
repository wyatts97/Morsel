"""SQLite storage. Weights are stored in kg; nutrition is stored per 100 g plus the grams eaten.

Every function that reads or writes someone's data takes their user id (`uid`) first, and every query filters
on it, so one account can never see or change another's entries, even by guessing an id.
"""
import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

from . import config

NUTRIENTS = ("kcal", "protein", "carbs", "fat", "fiber", "sugar", "sodium")
LB = 0.45359237
CACHE_DAYS = 30

# Data saved before accounts existed belongs to user 0 until the first account is created and claims it.
UNCLAIMED = 0
USER_TABLES = ("entries", "weights", "activity", "water", "settings", "food_prefs")

DEFAULT_SETTINGS = {
    "kcal_goal": 2200,
    "protein_goal": 150,
    "carbs_goal": 220,
    "fat_goal": 70,
    "weight_unit": "lb",
    "weight_goal": None,
    "app_icon": "light",  # the home-screen icon: "light" (Matcha), "dark", "oat", "lavender" or "apricot"
    "theme": "matcha",    # the app's colours: "matcha", "oat", "lavender" or "apricot"
    "appearance": "auto", # "auto" follows the phone's light/dark setting; or always "light" / "dark"
    "water_goal": 1893,   # ml a day (64 fl oz)
    "water_unit": "oz",   # how water is shown: "oz" or "ml"
}

# Each migration runs once, in order; PRAGMA user_version records how many have run.
# The first is the schema from before accounts, so older databases and new ones take the same path.
MIGRATIONS = [
    """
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
    """,
    # Accounts. Existing rows get user_id 0 (unclaimed) and move to the first account when it is created.
    """
    CREATE TABLE users (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      username TEXT NOT NULL UNIQUE COLLATE NOCASE,
      password_hash TEXT NOT NULL,
      is_admin INTEGER NOT NULL DEFAULT 0,
      created_at TEXT NOT NULL DEFAULT (datetime('now')),
      last_seen_at TEXT
    );
    CREATE TABLE sessions (
      id_hash TEXT PRIMARY KEY,
      user_id INTEGER NOT NULL,
      created_at TEXT NOT NULL DEFAULT (datetime('now')),
      seen_at TEXT NOT NULL DEFAULT (datetime('now')),
      expires_at TEXT NOT NULL,
      user_agent TEXT
    );
    CREATE INDEX idx_sessions_user ON sessions(user_id);
    CREATE TABLE api_tokens (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      user_id INTEGER NOT NULL,
      name TEXT NOT NULL,
      token_hash TEXT NOT NULL UNIQUE,
      hint TEXT NOT NULL,
      created_at TEXT NOT NULL DEFAULT (datetime('now')),
      last_used_at TEXT
    );
    CREATE INDEX idx_tokens_user ON api_tokens(user_id);
    CREATE TABLE invites (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      code_hash TEXT NOT NULL UNIQUE,
      created_by INTEGER NOT NULL,
      created_at TEXT NOT NULL DEFAULT (datetime('now')),
      expires_at TEXT NOT NULL,
      used_by INTEGER,
      used_at TEXT
    );

    ALTER TABLE entries ADD COLUMN user_id INTEGER NOT NULL DEFAULT 0;
    CREATE INDEX idx_entries_user_day ON entries(user_id, day);
    ALTER TABLE water ADD COLUMN user_id INTEGER NOT NULL DEFAULT 0;
    CREATE INDEX idx_water_user_day ON water(user_id, day);

    CREATE TABLE weights_new (
      user_id INTEGER NOT NULL DEFAULT 0,
      day TEXT NOT NULL,
      kg REAL NOT NULL,
      source TEXT,
      updated_at TEXT NOT NULL DEFAULT (datetime('now')),
      PRIMARY KEY (user_id, day)
    );
    INSERT INTO weights_new (user_id, day, kg, source, updated_at) SELECT 0, day, kg, source, updated_at FROM weights;
    DROP TABLE weights;
    ALTER TABLE weights_new RENAME TO weights;

    CREATE TABLE activity_new (
      user_id INTEGER NOT NULL DEFAULT 0,
      day TEXT NOT NULL,
      steps INTEGER,
      active_kcal REAL,
      updated_at TEXT NOT NULL DEFAULT (datetime('now')),
      PRIMARY KEY (user_id, day)
    );
    INSERT INTO activity_new (user_id, day, steps, active_kcal, updated_at)
      SELECT 0, day, steps, active_kcal, updated_at FROM activity;
    DROP TABLE activity;
    ALTER TABLE activity_new RENAME TO activity;

    CREATE TABLE settings_new (
      user_id INTEGER NOT NULL DEFAULT 0,
      key TEXT NOT NULL,
      value TEXT NOT NULL,
      PRIMARY KEY (user_id, key)
    );
    INSERT INTO settings_new (user_id, key, value) SELECT 0, key, value FROM settings;
    DROP TABLE settings;
    ALTER TABLE settings_new RENAME TO settings;

    CREATE TABLE food_prefs_new (
      user_id INTEGER NOT NULL DEFAULT 0,
      key TEXT NOT NULL,
      data TEXT NOT NULL,
      updated_at TEXT NOT NULL DEFAULT (datetime('now')),
      PRIMARY KEY (user_id, key)
    );
    INSERT INTO food_prefs_new (user_id, key, data, updated_at) SELECT 0, key, data, updated_at FROM food_prefs;
    DROP TABLE food_prefs;
    ALTER TABLE food_prefs_new RENAME TO food_prefs;
    """,
]


_local = threading.local()


def _connect() -> sqlite3.Connection:
    c = sqlite3.connect(config.DB_PATH, timeout=10)
    c.row_factory = sqlite3.Row
    # With WAL, NORMAL only skips a disk flush per commit: a power cut can lose the last moment, never corrupt
    # the database. It makes every write noticeably faster, most of all on an SD card or a slow disk.
    c.execute("PRAGMA synchronous=NORMAL")
    return c


@contextmanager
def conn():
    """This thread's connection, opened once and kept: opening one per query costs more than most queries do.

    The outermost `with conn()` on a thread commits when it ends (or rolls back on an error), so a block that
    calls other functions here stays one transaction.
    """
    c = getattr(_local, "conn", None)
    if c is None:
        c = _local.conn = _connect()
    depth = getattr(_local, "depth", 0)
    _local.depth = depth + 1
    try:
        yield c
        if depth == 0:
            c.commit()
    except BaseException:
        if depth == 0:
            c.rollback()
        raise
    finally:
        _local.depth = depth


def init() -> None:
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    # A connection of its own, closed before the migrations change the schema.
    c = sqlite3.connect(config.DB_PATH, timeout=10)
    try:
        c.execute("PRAGMA journal_mode=WAL")
        version = c.execute("PRAGMA user_version").fetchone()[0]
    finally:
        c.close()
    for n, sql in enumerate(MIGRATIONS[version:], start=version + 1):
        # One transaction per migration, so a failure leaves the database as it was.
        c = sqlite3.connect(config.DB_PATH, timeout=10, isolation_level=None)
        try:
            c.executescript(f"BEGIN;\n{sql}\nPRAGMA user_version = {n};\nCOMMIT;")
        except Exception:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
        finally:
            c.close()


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
    d.pop("user_id", None)
    d["per100"] = json.loads(d["per100"])
    d["nutrients"] = scale(d["per100"], d["grams"])
    return d


def add_entries(uid: int, day: str, meal: str, items: list[dict]) -> list[dict]:
    ids = []
    with conn() as c:
        for it in items:
            cur = c.execute(
                "INSERT INTO entries (user_id, day, meal, name, quantity, grams, source, source_id, matched_name, per100)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (uid, day, meal, it["name"], it.get("quantity"), float(it["grams"]), it.get("source"),
                 it.get("source_id"), it.get("matched_name"), json.dumps(it["per100"])),
            )
            ids.append(cur.lastrowid)
        rows = c.execute(f"SELECT * FROM entries WHERE user_id=? AND id IN ({','.join('?' * len(ids))})",
                         (uid, *ids)).fetchall()
    return [_entry(r) for r in rows]


def entries_for(uid: int, day: str, meal: str | None = None) -> list[dict]:
    with conn() as c:
        if meal:
            rows = c.execute("SELECT * FROM entries WHERE user_id=? AND day=? AND meal=? ORDER BY id",
                             (uid, day, meal)).fetchall()
        else:
            rows = c.execute("SELECT * FROM entries WHERE user_id=? AND day=? ORDER BY id", (uid, day)).fetchall()
    return [_entry(r) for r in rows]


def get_entry(uid: int, entry_id: int) -> dict | None:
    with conn() as c:
        row = c.execute("SELECT * FROM entries WHERE user_id=? AND id=?", (uid, entry_id)).fetchone()
    return _entry(row) if row else None


def update_entry(uid: int, entry_id: int, fields: dict) -> dict | None:
    allowed = {k: v for k, v in fields.items() if k in ("grams", "meal", "name", "day", "quantity") and v is not None}
    if allowed:
        sets = ", ".join(f"{k}=?" for k in allowed)
        with conn() as c:
            c.execute(f"UPDATE entries SET {sets} WHERE user_id=? AND id=?", (*allowed.values(), uid, entry_id))
    return get_entry(uid, entry_id)


def get_entries(uid: int, ids: list[int]) -> list[dict]:
    if not ids:
        return []
    with conn() as c:
        rows = c.execute(f"SELECT * FROM entries WHERE user_id=? AND id IN ({','.join('?' * len(ids))}) ORDER BY id",
                         (uid, *ids)).fetchall()
    return [_entry(r) for r in rows]


def last_batch(uid: int, max_age_hours: float = 3) -> list[dict]:
    """The entries from the most recent log (saved together), if it was in the last few hours."""
    with conn() as c:
        row = c.execute("SELECT created_at FROM entries WHERE user_id=? AND created_at >= datetime('now', ?)"
                        " ORDER BY id DESC LIMIT 1", (uid, f"-{max_age_hours} hours")).fetchone()
        if not row:
            return []
        rows = c.execute("SELECT * FROM entries WHERE user_id=? AND created_at=? ORDER BY id",
                         (uid, row["created_at"])).fetchall()
    return [_entry(r) for r in rows]


def recent_foods(uid: int, limit: int = 8, days: int = 30) -> list[dict]:
    """Your most recently logged foods, one per name, newest first."""
    with conn() as c:
        rows = c.execute(
            "SELECT * FROM entries WHERE id IN (SELECT MAX(id) FROM entries"
            " WHERE user_id=? AND created_at >= datetime('now', ?) GROUP BY lower(name)) ORDER BY id DESC LIMIT ?",
            (uid, f"-{days} days", limit)).fetchall()
    return [_entry(r) for r in rows]


def delete_entry(uid: int, entry_id: int) -> bool:
    with conn() as c:
        return c.execute("DELETE FROM entries WHERE user_id=? AND id=?", (uid, entry_id)).rowcount > 0


def daily_totals(uid: int, start: str, end: str) -> list[dict]:
    """Totals per day between two ISO dates, inclusive, for days that have entries."""
    with conn() as c:
        rows = c.execute("SELECT * FROM entries WHERE user_id=? AND day BETWEEN ? AND ? ORDER BY day",
                         (uid, start, end)).fetchall()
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


def set_weight(uid: int, day: str, kg: float, source: str = "manual") -> None:
    with conn() as c:
        c.execute(
            "INSERT INTO weights (user_id, day, kg, source) VALUES (?,?,?,?)"
            " ON CONFLICT(user_id, day) DO UPDATE SET kg=excluded.kg, source=excluded.source, updated_at=datetime('now')",
            (uid, day, kg, source),
        )


def delete_weight(uid: int, day: str) -> bool:
    with conn() as c:
        return c.execute("DELETE FROM weights WHERE user_id=? AND day=?", (uid, day)).rowcount > 0


def weights(uid: int, since: str | None = None) -> list[dict]:
    with conn() as c:
        rows = c.execute("SELECT day, kg FROM weights WHERE user_id=? AND day>=? ORDER BY day",
                         (uid, since or "")).fetchall()
    return [dict(r) for r in rows]


def weight_on(uid: int, day: str) -> float | None:
    with conn() as c:
        row = c.execute("SELECT kg FROM weights WHERE user_id=? AND day=?", (uid, day)).fetchone()
    return row["kg"] if row else None


def set_activity(uid: int, day: str, steps: int | None, active_kcal: float | None) -> None:
    with conn() as c:
        c.execute(
            "INSERT INTO activity (user_id, day, steps, active_kcal) VALUES (?,?,?,?)"
            " ON CONFLICT(user_id, day) DO UPDATE SET steps=COALESCE(excluded.steps, steps),"
            " active_kcal=COALESCE(excluded.active_kcal, active_kcal), updated_at=datetime('now')",
            (uid, day, steps, active_kcal),
        )


def activity_on(uid: int, day: str) -> dict | None:
    with conn() as c:
        row = c.execute("SELECT steps, active_kcal FROM activity WHERE user_id=? AND day=?", (uid, day)).fetchone()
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


def _water(row: sqlite3.Row) -> dict:
    d = dict(row)
    d.pop("user_id", None)
    return d


def add_water(uid: int, day: str, ml: float) -> dict:
    with conn() as c:
        cur = c.execute("INSERT INTO water (user_id, day, ml) VALUES (?,?,?)", (uid, day, float(ml)))
        row = c.execute("SELECT * FROM water WHERE id=?", (cur.lastrowid,)).fetchone()
    return _water(row)


def water_for(uid: int, day: str) -> list[dict]:
    with conn() as c:
        rows = c.execute("SELECT * FROM water WHERE user_id=? AND day=? ORDER BY id", (uid, day)).fetchall()
    return [_water(r) for r in rows]


def water_total(uid: int, day: str) -> float:
    with conn() as c:
        row = c.execute("SELECT COALESCE(SUM(ml), 0) AS ml FROM water WHERE user_id=? AND day=?", (uid, day)).fetchone()
    return round(row["ml"], 1)


def get_water(uid: int, water_id: int) -> dict | None:
    with conn() as c:
        row = c.execute("SELECT * FROM water WHERE user_id=? AND id=?", (uid, water_id)).fetchone()
    return _water(row) if row else None


def delete_water(uid: int, water_id: int) -> bool:
    with conn() as c:
        return c.execute("DELETE FROM water WHERE user_id=? AND id=?", (uid, water_id)).rowcount > 0


def daily_water(uid: int, start: str, end: str) -> list[dict]:
    with conn() as c:
        rows = c.execute("SELECT day, SUM(ml) AS ml FROM water WHERE user_id=? AND day BETWEEN ? AND ?"
                         " GROUP BY day ORDER BY day", (uid, start, end)).fetchall()
    return [{"day": r["day"], "ml": round(r["ml"], 1)} for r in rows]


def water_amount(ml: float, unit: str) -> str:
    """'16 oz' or '500 ml', for replies."""
    if unit == "oz":
        return f"{ml / FL_OZ:,.0f} oz"
    return f"{ml:,.0f} ml"


# ---------- settings ----------

def get_settings(uid: int) -> dict:
    with conn() as c:
        rows = c.execute("SELECT key, value FROM settings WHERE user_id=?", (uid,)).fetchall()
    s = dict(DEFAULT_SETTINGS)
    for r in rows:
        s[r["key"]] = json.loads(r["value"])
    return s


def save_settings(uid: int, values: dict) -> dict:
    with conn() as c:
        for k, v in values.items():
            if k in DEFAULT_SETTINGS:
                c.execute(
                    "INSERT INTO settings (user_id, key, value) VALUES (?,?,?)"
                    " ON CONFLICT(user_id, key) DO UPDATE SET value=excluded.value",
                    (uid, k, json.dumps(v)),
                )
    return get_settings(uid)


# ---------- remembered matches: the database food you picked last time for a given food ----------

def pref_get(uid: int, key: str) -> dict | None:
    with conn() as c:
        row = c.execute("SELECT data FROM food_prefs WHERE user_id=? AND key=?", (uid, key)).fetchone()
    return json.loads(row["data"]) if row else None


def pref_put(uid: int, key: str, data: dict) -> None:
    with conn() as c:
        c.execute(
            "INSERT INTO food_prefs (user_id, key, data) VALUES (?,?,?)"
            " ON CONFLICT(user_id, key) DO UPDATE SET data=excluded.data, updated_at=datetime('now')",
            (uid, key, json.dumps(data)),
        )


# ---------- food lookup cache (shared: it holds public nutrition data, nothing about anyone) ----------

def cache_get(key: str, max_age_days: float = CACHE_DAYS):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).strftime("%Y-%m-%d %H:%M:%S")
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


def prune_cache() -> int:
    """Drop lookups too old to be used any more (cache_get ignores them), so the table doesn't grow forever."""
    with conn() as c:
        return c.execute("DELETE FROM food_cache WHERE fetched_at < datetime('now', ?)",
                         (f"-{CACHE_DAYS} days",)).rowcount


# ---------- accounts ----------
# Secrets (session ids, API tokens, invite codes) are stored only as SHA-256 hashes.

def _user(row: sqlite3.Row | None) -> dict | None:
    if not row:
        return None
    d = dict(row)
    d.pop("password_hash", None)
    d["is_admin"] = bool(d["is_admin"])
    return d


def user_count() -> int:
    with conn() as c:
        return c.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def create_user(username: str, password_hash: str, is_admin: bool = False, first: bool = False) -> dict | None:
    """Create an account. With first=True it is only created if there are no accounts yet, and it takes over
    any data saved before accounts existed. Returns None if the name is taken (or, with first, if too late)."""
    with conn() as c:
        if first and c.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
            return None
        try:
            cur = c.execute("INSERT INTO users (username, password_hash, is_admin) VALUES (?,?,?)",
                            (username, password_hash, int(is_admin)))
        except sqlite3.IntegrityError:
            return None
        uid = cur.lastrowid
        if first:
            for t in USER_TABLES:
                c.execute(f"UPDATE {t} SET user_id=? WHERE user_id=?", (uid, UNCLAIMED))
        return _user(c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone())


def get_user(uid: int) -> dict | None:
    with conn() as c:
        return _user(c.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone())


def user_login_row(username: str) -> tuple[dict, str] | None:
    """The account and its password hash, for checking a sign-in."""
    with conn() as c:
        row = c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    return (_user(row), row["password_hash"]) if row else None


def password_hash_of(uid: int) -> str | None:
    with conn() as c:
        row = c.execute("SELECT password_hash FROM users WHERE id=?", (uid,)).fetchone()
    return row["password_hash"] if row else None


def set_password(uid: int, password_hash: str) -> bool:
    with conn() as c:
        return c.execute("UPDATE users SET password_hash=? WHERE id=?", (password_hash, uid)).rowcount > 0


def first_admin() -> dict | None:
    with conn() as c:
        return _user(c.execute("SELECT * FROM users WHERE is_admin=1 ORDER BY id LIMIT 1").fetchone())


def list_users() -> list[dict]:
    with conn() as c:
        rows = c.execute("SELECT * FROM users ORDER BY id").fetchall()
    return [_user(r) for r in rows]


def touch_user(uid: int) -> None:
    with conn() as c:
        c.execute("UPDATE users SET last_seen_at=datetime('now') WHERE id=?", (uid,))


def delete_user(uid: int) -> bool:
    """Remove an account and everything saved under it."""
    with conn() as c:
        for t in USER_TABLES + ("sessions", "api_tokens"):
            c.execute(f"DELETE FROM {t} WHERE user_id=?", (uid,))
        c.execute("DELETE FROM invites WHERE created_by=? AND used_by IS NULL", (uid,))
        return c.execute("DELETE FROM users WHERE id=?", (uid,)).rowcount > 0


# sessions (the web app's sign-in cookie)

def create_session(uid: int, id_hash: str, expires_at: str, user_agent: str | None) -> None:
    with conn() as c:
        c.execute("INSERT INTO sessions (id_hash, user_id, expires_at, user_agent) VALUES (?,?,?,?)",
                  (id_hash, uid, expires_at, (user_agent or "")[:200]))


def session_user(id_hash: str) -> tuple[dict, dict] | None:
    """(session, user) for a live session, or None."""
    with conn() as c:
        s = c.execute("SELECT * FROM sessions WHERE id_hash=? AND expires_at > datetime('now')", (id_hash,)).fetchone()
        if not s:
            return None
        u = c.execute("SELECT * FROM users WHERE id=?", (s["user_id"],)).fetchone()
    return (dict(s), _user(u)) if u else None


def extend_session(id_hash: str, expires_at: str) -> None:
    with conn() as c:
        c.execute("UPDATE sessions SET seen_at=datetime('now'), expires_at=? WHERE id_hash=?", (expires_at, id_hash))


def delete_session(id_hash: str) -> None:
    with conn() as c:
        c.execute("DELETE FROM sessions WHERE id_hash=?", (id_hash,))


def delete_sessions(uid: int, keep: str | None = None) -> int:
    """Sign an account out everywhere, except the session `keep` if given."""
    with conn() as c:
        return c.execute("DELETE FROM sessions WHERE user_id=? AND id_hash IS NOT ?", (uid, keep)).rowcount


def prune_sessions() -> None:
    with conn() as c:
        c.execute("DELETE FROM sessions WHERE expires_at <= datetime('now')")


# API tokens (widget, Siri shortcut, Health sync)

def create_token(uid: int, name: str, token_hash: str, hint: str) -> dict:
    with conn() as c:
        cur = c.execute("INSERT INTO api_tokens (user_id, name, token_hash, hint) VALUES (?,?,?,?)",
                        (uid, name, token_hash, hint))
        row = c.execute("SELECT id, name, hint, created_at, last_used_at FROM api_tokens WHERE id=?",
                        (cur.lastrowid,)).fetchone()
    return dict(row)


def token_user(token_hash: str) -> dict | None:
    with conn() as c:
        row = c.execute("SELECT id, user_id, last_used_at FROM api_tokens WHERE token_hash=?", (token_hash,)).fetchone()
        if not row:
            return None
        # Note when it was last used, at most once a minute so a busy widget doesn't write on every call.
        c.execute("UPDATE api_tokens SET last_used_at=datetime('now') WHERE id=?"
                  " AND (last_used_at IS NULL OR last_used_at < datetime('now', '-1 minute'))", (row["id"],))
        return _user(c.execute("SELECT * FROM users WHERE id=?", (row["user_id"],)).fetchone())


def list_tokens(uid: int) -> list[dict]:
    with conn() as c:
        rows = c.execute("SELECT id, name, hint, created_at, last_used_at FROM api_tokens WHERE user_id=?"
                         " ORDER BY id DESC", (uid,)).fetchall()
    return [dict(r) for r in rows]


def delete_token(uid: int, token_id: int) -> bool:
    with conn() as c:
        return c.execute("DELETE FROM api_tokens WHERE user_id=? AND id=?", (uid, token_id)).rowcount > 0


# invites

def create_invite(created_by: int, code_hash: str, expires_at: str) -> dict:
    with conn() as c:
        cur = c.execute("INSERT INTO invites (code_hash, created_by, expires_at) VALUES (?,?,?)",
                        (code_hash, created_by, expires_at))
        row = c.execute("SELECT id, created_at, expires_at FROM invites WHERE id=?", (cur.lastrowid,)).fetchone()
    return dict(row)


def list_invites() -> list[dict]:
    """Invites that can still be used."""
    with conn() as c:
        rows = c.execute(
            "SELECT i.id, i.created_at, i.expires_at, u.username AS created_by FROM invites i"
            " LEFT JOIN users u ON u.id = i.created_by"
            " WHERE i.used_by IS NULL AND i.expires_at > datetime('now') ORDER BY i.id DESC").fetchall()
    return [dict(r) for r in rows]


def delete_invite(invite_id: int) -> bool:
    with conn() as c:
        return c.execute("DELETE FROM invites WHERE id=? AND used_by IS NULL", (invite_id,)).rowcount > 0


def register_with_invite(code_hash: str, username: str, password_hash: str) -> tuple[dict | None, str]:
    """Use an invite and create the account in one transaction. Returns (user, "") or (None, reason)."""
    with conn() as c:
        inv = c.execute("SELECT id FROM invites WHERE code_hash=? AND used_by IS NULL AND expires_at > datetime('now')",
                        (code_hash,)).fetchone()
        if not inv:
            return None, "invite"
        try:
            cur = c.execute("INSERT INTO users (username, password_hash) VALUES (?,?)", (username, password_hash))
        except sqlite3.IntegrityError:
            return None, "taken"
        c.execute("UPDATE invites SET used_by=?, used_at=datetime('now') WHERE id=?", (cur.lastrowid, inv["id"]))
        return _user(c.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()), ""
