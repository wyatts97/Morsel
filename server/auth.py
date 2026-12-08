"""Accounts: password hashing, sign-in sessions, personal API tokens, invites, and the request check.

How a request proves who it is:
- The web app signs in with a username and password and gets a session cookie (HttpOnly, SameSite=Lax).
  Requests that change something must also send the header "X-Requested-With: morsel", which a page on
  another site can't add, so a cookie alone can't be used to act on someone's behalf.
- The widget, Siri shortcut and Health sync send "Authorization: Bearer <token>", with a token made in
  Settings. The token decides whose data it is; there is no separate username.
- APP_TOKEN (from before accounts) still works as a token for the first admin account, so an existing
  widget or shortcut keeps working after an upgrade.
"""
import base64
import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import Depends, HTTPException, Request, Response

from . import config, db

log = logging.getLogger("morsel.auth")

COOKIE = "morsel_session"
SESSION_DAYS = 365           # browsers cap cookies at 400 days; used sessions are extended (sliding)
SESSION_REFRESH = timedelta(days=1)
INVITE_DAYS = 7
CSRF_HEADER = "x-requested-with"
TOKEN_PREFIX = "msl_"

USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{1,31}$")
MIN_PASSWORD = 8
MAX_PASSWORD = 256


# ---------- passwords (scrypt, from Python's standard library) ----------

_N, _R, _P = 2 ** 14, 8, 1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    b64 = lambda b: base64.b64encode(b).decode()
    return f"scrypt${_N}${_R}${_P}${b64(salt)}${b64(key)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, key = stored.split("$")
        if algo != "scrypt":
            return False
        want = base64.b64decode(key)
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(want))
        return hmac.compare_digest(got, want)
    except (ValueError, TypeError):
        return False


# Checked against when the username doesn't exist, so a wrong name takes as long as a wrong password.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


def check_username(name: str) -> str:
    name = (name or "").strip()
    if not USERNAME_RE.match(name):
        raise HTTPException(422, "Usernames are 2 to 32 letters, numbers, dots, dashes or underscores.")
    return name


def check_password(password: str) -> str:
    if not MIN_PASSWORD <= len(password or "") <= MAX_PASSWORD:
        raise HTTPException(422, f"Passwords need at least {MIN_PASSWORD} characters.")
    return password


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _sql_time(dt: datetime) -> str:
    """The format SQLite's datetime('now') uses, in UTC, so the two compare correctly."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------- sign-in rate limit ----------
# A few wrong passwords are fine; many in a row from one address, or against one account, wait a while.

_FAIL_WINDOW = 15 * 60
_MAX_PER_IP = 20
_MAX_PER_USER = 8
_fails: dict[str, deque] = defaultdict(deque)
_fails_lock = threading.Lock()


def client_ip(request: Request) -> str:
    # Behind a Cloudflare Tunnel every request comes from cloudflared; Cloudflare passes the real address on.
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")


def _recent(key: str) -> deque:
    q = _fails[key]
    cutoff = time.monotonic() - _FAIL_WINDOW
    while q and q[0] < cutoff:
        q.popleft()
    return q


def check_rate(request: Request, username: str) -> None:
    with _fails_lock:
        if len(_recent("ip:" + client_ip(request))) >= _MAX_PER_IP or \
                len(_recent("user:" + username.lower())) >= _MAX_PER_USER:
            raise HTTPException(429, "Too many sign-in attempts. Wait a few minutes and try again.")


def note_failure(request: Request, username: str) -> None:
    now = time.monotonic()
    with _fails_lock:
        _recent("ip:" + client_ip(request)).append(now)
        _recent("user:" + username.lower()).append(now)


def clear_failures(username: str) -> None:
    with _fails_lock:
        _fails.pop("user:" + username.lower(), None)


def authenticate(request: Request, username: str, password: str) -> dict:
    check_rate(request, username)
    found = db.user_login_row(username)
    ok = verify_password(password, found[1] if found else _DUMMY_HASH)
    if not found or not ok:
        note_failure(request, username)
        raise HTTPException(401, "Wrong username or password.")
    clear_failures(username)
    return found[0]


# ---------- sessions ----------

def _secure(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "").startswith("https")


def start_session(request: Request, response: Response, user: dict) -> None:
    sid = secrets.token_urlsafe(32)
    db.create_session(user["id"], sha(sid), _sql_time(_utcnow() + timedelta(days=SESSION_DAYS)),
                      request.headers.get("user-agent"))
    _set_cookie(request, response, sid)
    db.touch_user(user["id"])


def _set_cookie(request: Request, response: Response, sid: str) -> None:
    response.set_cookie(COOKIE, sid, max_age=SESSION_DAYS * 86400, httponly=True, samesite="lax",
                        secure=_secure(request), path="/")


def end_session(request: Request, response: Response) -> None:
    sid = request.cookies.get(COOKIE)
    if sid:
        db.delete_session(sha(sid))
    response.delete_cookie(COOKIE, path="/")


def session_id_hash(request: Request) -> Optional[str]:
    sid = request.cookies.get(COOKIE)
    return sha(sid) if sid else None


def cookie_user(request: Request) -> Optional[dict]:
    """The signed-in user from the session cookie, without any other checks (for the page itself)."""
    h = session_id_hash(request)
    found = db.session_user(h) if h else None
    return found[1] if found else None


# ---------- tokens ----------

def new_token() -> tuple[str, str, str]:
    """(token, its hash, a short hint to recognise it by)."""
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    return token, sha(token), token[:len(TOKEN_PREFIX) + 4] + "…"


def _bearer(request: Request) -> Optional[str]:
    h = request.headers.get("authorization") or ""
    if h.lower().startswith("bearer "):
        return h[7:].strip() or None
    return request.headers.get("x-token") or None


def token_user(token: str) -> Optional[dict]:
    if config.APP_TOKEN and hmac.compare_digest(token.encode(), config.APP_TOKEN.encode()):
        return db.first_admin()
    return db.token_user(sha(token))


# ---------- the check every API endpoint runs ----------

def current_user(request: Request, response: Response) -> dict:
    token = _bearer(request)
    if token:
        user = token_user(token)
        if not user:
            if not db.user_count():
                raise HTTPException(401, "Morsel needs its first account. Open the app to set it up.")
            raise HTTPException(401, "Wrong or revoked token. Make a new one in Morsel's Settings.")
        return user

    h = session_id_hash(request)
    found = db.session_user(h) if h else None
    if not found:
        raise HTTPException(401, "Please sign in.")
    session, user = found
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get(CSRF_HEADER) != "morsel":
        raise HTTPException(403, "Missing the X-Requested-With: morsel header.")
    # Keep a session that's in use from expiring: push the date out at most once a day.
    seen = datetime.strptime(session["seen_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    if _utcnow() - seen > SESSION_REFRESH:
        db.extend_session(h, _sql_time(_utcnow() + timedelta(days=SESSION_DAYS)))
        db.touch_user(user["id"])
        _set_cookie(request, response, request.cookies[COOKIE])
    return user


def admin_user(user: dict = Depends(current_user)) -> dict:
    if not user["is_admin"]:
        raise HTTPException(403, "Only an admin can do that.")
    return user


# ---------- first-run setup ----------
# A new server is reachable before anyone has an account, so creating the first (admin) account needs a
# setup code printed in the server log, or the old APP_TOKEN. Whoever can read the log owns the server.

_setup_code: Optional[str] = None


def setup_code() -> Optional[str]:
    """Make and log the setup code if there are no accounts yet."""
    global _setup_code
    if db.user_count():
        _setup_code = None
        return None
    if not _setup_code:
        _setup_code = "-".join(secrets.token_hex(2).upper() for _ in range(3))
        log.warning("No accounts yet. Open Morsel and create the first account with setup code: %s", _setup_code)
    return _setup_code


def check_setup_code(code: str) -> bool:
    code = (code or "").strip()
    if config.APP_TOKEN and hmac.compare_digest(code.encode(), config.APP_TOKEN.encode()):
        return True
    want = setup_code()
    return bool(want and hmac.compare_digest(code.upper().encode(), want.encode()))


# ---------- invites ----------

def new_invite(user: dict) -> tuple[str, dict]:
    code = secrets.token_urlsafe(18)
    inv = db.create_invite(user["id"], sha(code), _sql_time(_utcnow() + timedelta(days=INVITE_DAYS)))
    return code, inv
