"""Morsel API + static web app."""
import asyncio
import hashlib
import json
import logging
import mimetypes
import re
import time
from datetime import date, timedelta
from typing import Awaitable, Callable, Literal, Optional

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import auth, config, db, foods, llm, net, timeutil, voice

# Windows' registry sometimes maps .js to text/plain, which browsers refuse to run as a module/service worker.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("application/manifest+json", ".webmanifest")
mimetypes.add_type("application/wasm", ".wasm")  # the barcode reader; browsers compile it while it downloads

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("morsel")

WEB_DIR = config.ROOT / "web"
MEAL_ORDER = ("breakfast", "lunch", "dinner", "snack")
Meal = Literal["breakfast", "lunch", "dinner", "snack"]

MIN_TOKEN_LEN = 20

# APP_TOKEN is optional now (accounts protect the app), but if it's set it opens the first admin account,
# so it has to be strong. Behind a Cloudflare Tunnel the server is on the public internet.
if config.APP_TOKEN and len(config.APP_TOKEN) < MIN_TOKEN_LEN and not config.ALLOW_INSECURE:
    raise SystemExit(
        f"APP_TOKEN must be at least {MIN_TOKEN_LEN} characters, or left empty. Generate one with:\n"
        '  python -c "import secrets; print(secrets.token_urlsafe(32))"\n'
        "(For local testing only, ALLOW_INSECURE=1 skips this check.)"
    )

class Compress:
    """Gzip for app.js, the barcode reader and larger API replies (a third of the size or less on the wire).
    Progress updates are never compressed: a compressor holds text back until it has enough, and they have to
    arrive as they happen. (Newer Starlette knows this by itself; older versions don't.)"""

    def __init__(self, app):
        self.app = app
        self.gzip = GZipMiddleware(app, minimum_size=1000)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"] == "/api/message/stream":
            return await self.app(scope, receive, send)
        return await self.gzip(scope, receive, send)


app = FastAPI(title="Morsel", docs_url="/api/docs", openapi_url="/api/openapi.json")
app.add_middleware(Compress)
db.init()
db.prune_sessions()
if pruned := db.prune_cache():
    log.info("Cleared %d old food lookups from the cache", pruned)
auth.setup_code()  # logs the setup code if no account exists yet
voice.preload()


@app.on_event("startup")
async def warm_up_ai():
    # Loads the AI model and caches its instructions now, rather than on your first message.
    asyncio.get_running_loop().create_task(llm.warm_up(db.DEFAULT_SETTINGS["weight_unit"]))


@app.on_event("shutdown")
async def close_connections():
    await net.close_all()


# Files whose address changes whenever they do, so phones can keep them for good without asking again.
IMMUTABLE = "public, max-age=31536000, immutable"


@app.middleware("http")
async def cache_headers(request, call_next):
    """Stop Cloudflare's edge (and Safari) from serving stale app files or caching API data."""
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    elif response.status_code == 200 and (
            path.startswith("/vendor/")  # named with their version
            or path in ("/app.js", "/style.css") and request.query_params.get("v") == asset_version()):
        response.headers["Cache-Control"] = IMMUTABLE
    else:
        response.headers.setdefault("Cache-Control", "no-cache")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    return response


User = dict  # the signed-in account: {"id", "username", "is_admin", ...}
CurrentUser = Depends(auth.current_user)
AdminUser = Depends(auth.admin_user)


# ---------- models ----------

class MessageIn(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    commit: bool = False          # True = log straight away (Siri shortcut); False = return a draft to confirm
    day: Optional[date] = None    # the day the app is showing; "today" in the message means this day
    # Entries the app just logged, so "make that 3 eggs" knows what "that" is. Empty = the server's last log.
    recent_ids: list[int] = Field(default_factory=list, max_length=50)


class Lookup(BaseModel):
    """What the AI parsed for an item, so the match you keep can be remembered for next time."""
    name: Optional[str] = Field(None, max_length=120)
    search: Optional[str] = Field(None, max_length=120)
    brand: Optional[str] = Field(None, max_length=60)
    barcode: Optional[str] = Field(None, pattern=r"^\d{8,14}$")  # scanned: remember the amount for this product


class ItemIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    quantity: Optional[str] = None
    grams: float = Field(gt=0, le=5000)
    source: Optional[str] = None
    source_id: Optional[str] = None
    matched_name: Optional[str] = None
    per100: dict[str, float]
    lookup: Optional[Lookup] = None


class EntriesIn(BaseModel):
    day: Optional[date] = None    # default today
    meal: Optional[Meal] = None   # default: the meal for this time of day (today) or snack
    items: list[ItemIn] = Field(min_length=1)


class EntryPatch(BaseModel):
    grams: Optional[float] = Field(None, gt=0, le=5000)
    meal: Optional[Meal] = None
    name: Optional[str] = Field(None, min_length=1, max_length=120)
    day: Optional[date] = None


class WeightIn(BaseModel):
    value: float = Field(gt=0, lt=1500)
    unit: Optional[Literal["lb", "kg"]] = None
    day: Optional[date] = None


class WaterIn(BaseModel):
    """Give ml, or an amount with a unit (16 oz, 2 glasses, 1 bottle)."""
    ml: Optional[float] = Field(None, gt=0, le=10000)
    amount: Optional[float] = Field(None, gt=0, le=10000)
    unit: Optional[Literal["ml", "l", "oz", "cup", "glass", "bottle"]] = None
    day: Optional[date] = None


class HealthIn(BaseModel):
    """What an iOS Shortcuts automation sends from Apple Health."""
    day: Optional[date] = None
    weight: Optional[float] = Field(None, gt=0, lt=1500)
    weight_unit: Optional[Literal["lb", "kg"]] = None
    steps: Optional[float] = Field(None, ge=0)
    active_kcal: Optional[float] = Field(None, ge=0)


APP_ICONS = ("light", "dark", "oat", "lavender", "apricot")


class SettingsIn(BaseModel):
    kcal_goal: Optional[float] = Field(None, gt=0, lt=20000)
    protein_goal: Optional[float] = Field(None, ge=0, lt=2000)
    carbs_goal: Optional[float] = Field(None, ge=0, lt=2000)
    fat_goal: Optional[float] = Field(None, ge=0, lt=2000)
    weight_unit: Optional[Literal["lb", "kg"]] = None
    weight_goal: Optional[float] = Field(None, ge=0, lt=1500)
    app_icon: Optional[Literal["light", "dark", "oat", "lavender", "apricot"]] = None
    theme: Optional[Literal["matcha", "oat", "lavender", "apricot"]] = None
    appearance: Optional[Literal["auto", "light", "dark"]] = None
    water_goal: Optional[float] = Field(None, gt=0, lt=20000)  # ml
    water_unit: Optional[Literal["oz", "ml"]] = None


# ---------- helpers ----------

def goals(s: dict) -> dict:
    return {"kcal": s["kcal_goal"], "protein": s["protein_goal"], "carbs": s["carbs_goal"], "fat": s["fat_goal"]}


def water_payload(uid: int, day: str, s: dict) -> dict:
    entries = db.water_for(uid, day)
    return {"total_ml": round(sum(w["ml"] for w in entries), 1), "goal_ml": s["water_goal"], "unit": s["water_unit"],
            "entries": entries}


def water_line(uid: int, day: str, s: dict) -> str:
    """' 48 of 64 oz today.' after logging water."""
    total, unit = db.water_total(uid, day), s["water_unit"]
    when = "today" if day == timeutil.today().isoformat() else "that day"
    done = " Goal reached!" if total >= s["water_goal"] else ""
    return f" {db.water_amount(total, unit).split()[0]} of {db.water_amount(s['water_goal'], unit)} {when}.{done}"


def day_payload(uid: int, day: str) -> dict:
    s = db.get_settings(uid)
    entries = db.entries_for(uid, day)
    kg = db.weight_on(uid, day)
    return {
        "date": day,
        "today": timeutil.today().isoformat(),
        "entries": entries,
        "totals": db.sum_nutrients(entries),
        "goals": goals(s),
        "weight": db.from_kg(kg, s["weight_unit"]) if kg else None,
        "weight_unit": s["weight_unit"],
        "activity": db.activity_on(uid, day),
        "water": water_payload(uid, day, s),
    }


def left_today_line(uid: int, day: str) -> str:
    if day != timeutil.today().isoformat():
        return ""
    s = db.get_settings(uid)
    t = db.sum_nutrients(db.entries_for(uid, day))
    left = s["kcal_goal"] - t["kcal"]
    return f" {left:,.0f} kcal left today." if left >= 0 else f" {-left:,.0f} kcal over today."


def draft_reply(items: list[dict]) -> str:
    kcal = sum(i["nutrients"]["kcal"] for i in items)
    names = ", ".join(i["name"] for i in items)
    return f"{names}: about {kcal:,.0f} kcal."


def describe_logged(meal: str, entries: list[dict]) -> str:
    kcal = sum(e["nutrients"]["kcal"] for e in entries)
    protein = sum(e["nutrients"]["protein"] for e in entries)
    names = ", ".join(e["name"] for e in entries)
    return f"Logged {meal}: {names} ({kcal:,.0f} kcal, {protein:,.0f} g protein)."


def question_context(uid: int, today: str) -> dict:
    s = db.get_settings(uid)
    unit = s["weight_unit"]
    start = (date.fromisoformat(today) - timedelta(days=13)).isoformat()
    entries = db.entries_for(uid, today)
    series = db.weights(uid, (date.fromisoformat(today) - timedelta(days=60)).isoformat())
    change = db.weight_change(series)
    return {
        "date": today,
        "goals": goals(s),
        "today": {
            "totals": db.sum_nutrients(entries),
            "foods": [{"meal": e["meal"], "name": e["name"], "kcal": e["nutrients"]["kcal"],
                       "protein": e["nutrients"]["protein"]} for e in entries],
        },
        "last_14_days": db.daily_totals(uid, start, today),
        "weight_unit": unit,
        "weight_goal": s["weight_goal"],
        "recent_weights": [{"day": w["day"], "weight": db.from_kg(w["kg"], unit)} for w in series[-20:]],
        "weight_change_7d": db.from_kg(change, unit) if change is not None else None,
        "activity_today": db.activity_on(uid, today),
        "water_unit": s["water_unit"],
        "water_today_ml": db.water_total(uid, today),
        "water_goal_ml": s["water_goal"],
        "water_last_14_days_ml": db.daily_water(uid, start, today),
    }


# ---------- the main endpoint: talk to it ----------

Emit = Callable[..., Awaitable[None]]


async def _no_progress(stage: str, **info) -> None:
    pass


def default_meal_for(day: str) -> str:
    now = timeutil.now()
    return timeutil.default_meal(now) if day == now.date().isoformat() else "snack"


async def handle_message(uid: int, body: MessageIn, emit: Emit = _no_progress) -> dict:
    """Understand one message and act on it. `emit` reports progress to the app as it goes."""
    now = timeutil.now()
    s = db.get_settings(uid)
    recent = db.get_entries(uid, body.recent_ids) if body.recent_ids else db.last_batch(uid)

    await emit("reading")
    started = time.perf_counter()
    try:
        p = await llm.parse(body.text, now, s["weight_unit"], recent)
    except llm.LLMError as e:
        raise HTTPException(502, f"AI unavailable: {e}")
    log.info("Understood message in %.1f s (%s)", time.perf_counter() - started, p["intent"])

    base_day = body.day or now.date()
    day = (base_day + timedelta(days=p["day_offset"])).isoformat()
    meal = p["meal"] or default_meal_for(day)
    result = {"intent": p["intent"], "day": day}

    if p["intent"] == "log_weight":
        w = p["weight"]
        db.set_weight(uid, day, db.to_kg(w["value"], w["unit"]))
        series = db.weights(uid)
        change = db.weight_change(series)
        unit = s["weight_unit"]
        trend = ""
        if change is not None:
            c = db.from_kg(change, unit)
            trend = f" {'Up' if c > 0 else 'Down'} {abs(c):.1f} {unit} from a week ago." if abs(c) >= 0.1 else " Same as a week ago."
        return {**result, "reply": f"Logged weight: {db.from_kg(db.to_kg(w['value'], w['unit']), unit)} {unit}.{trend}"}

    if p.get("water_ml"):
        # Water is logged straight away, even next to food that still waits on a confirm card.
        w = db.add_water(uid, day, p["water_ml"])
        result["water"] = {**w, "total_ml": db.water_total(uid, day), "goal_ml": s["water_goal"], "unit": s["water_unit"]}
        water_reply = f"Logged {db.water_amount(w['ml'], s['water_unit'])} of water." + water_line(uid, day, s)
        if p["intent"] == "log_water":
            return {**result, "reply": water_reply}
        result["water_reply"] = water_reply

    if p["intent"] == "log_food":
        await emit("lookup", foods=[i["name"] for i in p["items"]])
        started = time.perf_counter()
        items = await foods.resolve_items(uid, p["items"])
        log.info("Looked up %d food(s) in %.1f s", len(items), time.perf_counter() - started)
        if body.commit:
            logged = db.add_entries(uid, day, meal, items)
            reply = describe_logged(meal, logged) + left_today_line(uid, day)
            if result.get("water_reply"):
                reply += " " + result.pop("water_reply")
            return {**result, "logged": logged, "reply": reply}
        return {**result, "draft": {"day": day, "meal": meal, "items": items}, "reply": draft_reply(items)}

    if p["intent"] == "repeat_meal":
        rp = p["repeat"]
        # Copying a meal onto itself is never what was meant: "same lunch as yesterday" goes to today.
        if p["day_offset"] == rp["from_day_offset"] and p["meal"] in (None, rp["meal"]):
            if rp["from_day_offset"] == 0:
                rp["from_day_offset"] = -1
            else:
                day = base_day.isoformat()
                result["day"] = day
        src_day = (base_day + timedelta(days=rp["from_day_offset"])).isoformat()
        src = db.entries_for(uid, src_day, rp["meal"])
        if not src:
            what = rp["meal"] or "food"
            return {**result, "reply": f"I couldn't find any {what} logged on {src_day}."}
        target_meal = p["meal"] or rp["meal"] or src[0]["meal"]
        items = [{"name": e["name"], "quantity": e["quantity"], "grams": e["grams"], "source": e["source"],
                  "source_id": e["source_id"], "matched_name": e["matched_name"], "per100": e["per100"],
                  "nutrients": e["nutrients"], "estimated": e["source"] == "estimate", "warn": False,
                  "candidates": []} for e in src]
        if body.commit:
            logged = db.add_entries(uid, day, target_meal, items)
            return {**result, "logged": logged, "reply": describe_logged(target_meal, logged) + left_today_line(uid, day)}
        return {**result, "draft": {"day": day, "meal": target_meal, "items": items}, "reply": draft_reply(items)}

    if p["intent"] == "edit":
        return {**result, **apply_edit(uid, p["edit"], recent, body.text)}

    if p["intent"] == "question":
        await emit("answering")
        try:
            reply = await llm.answer(body.text, question_context(uid, now.date().isoformat()))
        except llm.LLMError as e:
            raise HTTPException(502, f"AI unavailable: {e}")
        return {**result, "reply": reply}

    return {**result, "reply": "I can log food (\"two eggs and toast\"), water (\"16 oz of water\"), "
                               "your weight (\"weighed 182 today\"), "
                               "repeat a meal (\"same lunch as yesterday\"), fix what you just logged "
                               "(\"make that 3 eggs\") or answer questions about your day."}


def _pick(recent: list[dict], name: str | None) -> list[dict]:
    """Which of the just-logged entries an edit is about."""
    if not name:
        return recent
    want = set(foods._tokens(name))
    scored = [(len(want & set(foods._tokens(f"{e['name']} {e.get('matched_name') or ''}"))), e) for e in recent]
    best = max((n for n, _ in scored), default=0)
    if best:
        return [e for n, e in scored if n == best][:1]
    return recent if len(recent) == 1 else []


# How a food logged as "4 pieces at 70 calories each" is labelled (see stated.py).
COUNT_TIMES_KCAL = re.compile(r"^([\d.]+)(.*) × ([\d.]+) kcal$")


def recount(entry: dict, quantity: str | None) -> tuple[float, str] | None:
    """(new calories, new label) when the count changes on a food logged as "4 pieces × 70 kcal"."""
    was = COUNT_TIMES_KCAL.match(entry.get("quantity") or "") if entry["source"] == "manual" else None
    now = re.match(r"^\s*(\d+(?:\.\d+)?)\s*(?!k?cal|g\b|gram|oz|ounce|ml)[a-z ]*$", quantity or "", re.I)
    if not was or not now or not 0 < (kcal := float(now.group(1)) * float(was.group(3))) <= 5000:
        return None
    return kcal, f"{float(now.group(1)):g}{was.group(2)} × {was.group(3)} kcal"


def apply_edit(uid: int, edit: dict, recent: list[dict], text: str = "") -> dict:
    if not recent:
        return {"reply": "There's nothing logged in the last few hours to change. Tap an entry to edit it."}
    targets = _pick(recent, edit["item"])
    if not targets:
        names = ", ".join(e["name"] for e in recent)
        return {"reply": f"I couldn't tell which one you meant. You just logged: {names}."}
    if edit["grams"] and len(targets) > 1:
        names = " or ".join(e["name"] for e in targets)
        return {"reply": f"Which one should change, {names}?"}
    if edit["remove"]:
        for e in targets:
            db.delete_entry(uid, e["id"])
        return {"removed": [e["id"] for e in targets],
                "reply": f"Removed {', '.join(e['name'] for e in targets)}." + left_today_line(uid, targets[0]["day"])}
    fields = {k: v for k, v in (("grams", edit["grams"]), ("meal", edit["meal"])) if v}
    if edit["grams"]:
        # Keep the label in step with the new amount ("3"), or drop it when only grams were given.
        fields["quantity"] = edit.get("quantity") or ""
        if targets[0]["source"] == "manual":
            # Logged by its calories, so there is no weight to change.
            if re.search(r"\d\s*(?:g|grams?|oz|ounces?|lbs?|pounds?|kg|ml)\b", text, re.I):
                return {"reply": f"{targets[0]['name']} was logged by its calories, so a weight doesn't change it. "
                                 "Tap the entry to set new calories."}
            if new := recount(targets[0], edit.get("quantity")):
                fields["grams"], fields["quantity"] = new
    updated = [db.update_entry(uid, e["id"], fields) for e in targets]
    parts = []
    for e in updated:
        bits = []
        if "grams" in fields:
            grams = "" if e["source"] == "manual" else f"{e['grams']:g} g, "
            bits.append(f"{grams}{e['nutrients']['kcal']:,.0f} kcal")
        if "meal" in fields:
            bits.append(f"moved to {e['meal']}")
        parts.append(f"{e['name']} ({'; '.join(bits)})")
    return {"updated": updated, "reply": "Updated " + ", ".join(parts) + "." + left_today_line(uid, updated[0]["day"])}


@app.post("/api/message")
async def message(body: MessageIn, user: User = CurrentUser):
    return await handle_message(user["id"], body)


@app.post("/api/message/stream")
async def message_stream(body: MessageIn, user: User = CurrentUser):
    """Same as /api/message, as server-sent events: progress steps, then {"result": ...} or {"error": ...}.
    The app uses this to show what Morsel is doing while you wait."""
    queue: asyncio.Queue = asyncio.Queue()

    async def emit(stage: str, **info) -> None:
        await queue.put({"stage": stage, **info})

    async def run() -> None:
        try:
            await queue.put({"result": await handle_message(user["id"], body, emit)})
        except HTTPException as e:
            await queue.put({"error": e.detail})
        except Exception:
            log.exception("Message failed")
            await queue.put({"error": "Something went wrong on the server."})
        finally:
            await queue.put(None)

    task = asyncio.create_task(run())

    async def events():
        yield ": start\n\n"
        while (item := await queue.get()) is not None:
            yield f"data: {json.dumps(item)}\n\n"
        await task

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


# ---------- entries ----------

@app.post("/api/entries")
def add_entries(body: EntriesIn, user: User = CurrentUser):
    uid = user["id"]
    day = (body.day or timeutil.today()).isoformat()
    meal = body.meal or default_meal_for(day)
    items = [i.model_dump(exclude={"lookup"}) for i in body.items]
    logged = db.add_entries(uid, day, meal, items)
    for i, item in zip(body.items, items):
        if i.lookup:
            foods.remember(uid, i.lookup.model_dump(), item)
    return {"logged": logged, "reply": describe_logged(meal, logged) + left_today_line(uid, day)}


@app.get("/api/recent")
def recent(limit: int = Query(8, ge=1, le=20), user: User = CurrentUser):
    """Foods you logged lately, for one-tap re-logging."""
    return {"items": db.recent_foods(user["id"], limit)}


@app.patch("/api/entries/{entry_id}")
def patch_entry(entry_id: int, body: EntryPatch, user: User = CurrentUser):
    fields = body.model_dump(exclude_none=True)
    if "day" in fields:
        fields["day"] = fields["day"].isoformat()
    old = db.get_entry(user["id"], entry_id) if "grams" in fields else None
    if old and old["source"] == "manual" and abs(old["grams"] - fields["grams"]) >= 1:
        # "4 pieces × 70 kcal" no longer adds up to the calories just typed in: keep only "4 pieces".
        fields["quantity"] = re.sub(r"(?: ×| at) [\d.]+ kcal.*$", "", old["quantity"] or "")
    e = db.update_entry(user["id"], entry_id, fields)
    if not e:
        raise HTTPException(404, "Entry not found")
    return e


@app.delete("/api/entries/{entry_id}")
def delete_entry(entry_id: int, user: User = CurrentUser):
    if not db.delete_entry(user["id"], entry_id):
        raise HTTPException(404, "Entry not found")
    return {"ok": True}


@app.get("/api/day")
def get_day(date_: Optional[date] = Query(None, alias="date"), user: User = CurrentUser):
    return day_payload(user["id"], (date_ or timeutil.today()).isoformat())


@app.get("/api/search", dependencies=[CurrentUser])
async def search(q: str = Query(min_length=2, max_length=120)):
    return {"results": await foods.search(q)}


@app.get("/api/barcode/{code}")
async def barcode(code: str, day: Optional[date] = None, user: User = CurrentUser):
    """Look up a scanned barcode. Like a message, it returns a draft to confirm (nothing is logged yet),
    or found: false if neither food database knows the product."""
    try:
        if len(code) > 40:
            raise ValueError
        code, item = await foods.resolve_barcode(user["id"], code)
    except ValueError:
        raise HTTPException(422, "That doesn't look like a product barcode. Check the numbers and try again.")
    if not item:
        return {"found": False, "code": code}
    d = (day or timeutil.today()).isoformat()
    return {"found": True, "code": code, "draft": {"day": d, "meal": default_meal_for(d), "items": [item]},
            "reply": draft_reply([item])}


# ---------- weight, health sync, summary for the widget ----------

@app.post("/api/weight")
def add_weight(body: WeightIn, user: User = CurrentUser):
    s = db.get_settings(user["id"])
    unit = body.unit or s["weight_unit"]
    day = (body.day or timeutil.today()).isoformat()
    db.set_weight(user["id"], day, db.to_kg(body.value, unit))
    return {"ok": True, "day": day}


@app.delete("/api/weight/{day}")
def delete_weight(day: date, user: User = CurrentUser):
    if not db.delete_weight(user["id"], day.isoformat()):
        raise HTTPException(404, "No weight on that day")
    return {"ok": True}


@app.get("/api/weights")
def get_weights(days: int = Query(120, ge=7, le=3650), user: User = CurrentUser):
    s = db.get_settings(user["id"])
    unit = s["weight_unit"]
    since = (timeutil.today() - timedelta(days=days)).isoformat()
    series = db.weights(user["id"], since)
    change = db.weight_change(series)
    return {
        "unit": unit,
        "goal": s["weight_goal"],
        "items": [{"day": w["day"], "value": db.from_kg(w["kg"], unit)} for w in series],
        "change_7d": db.from_kg(change, unit) if change is not None else None,
    }


@app.post("/api/water")
def add_water(body: WaterIn, user: User = CurrentUser):
    uid = user["id"]
    s = db.get_settings(uid)
    day = (body.day or timeutil.today()).isoformat()
    ml = body.ml or (body.amount or 1) * llm.WATER_ML[body.unit or "glass"]
    if not 0 < ml <= 10000:
        raise HTTPException(422, "Water amount must be between 0 and 10 litres")
    w = db.add_water(uid, day, ml)
    return {"logged": w, "reply": f"Logged {db.water_amount(ml, s['water_unit'])} of water." + water_line(uid, day, s),
            **water_payload(uid, day, s)}


@app.delete("/api/water/{water_id}")
def delete_water(water_id: int, user: User = CurrentUser):
    uid = user["id"]
    w = db.get_water(uid, water_id)
    if not w or not db.delete_water(uid, water_id):
        raise HTTPException(404, "Water entry not found")
    return {"ok": True, **water_payload(uid, w["day"], db.get_settings(uid))}


@app.post("/api/health")
def health_sync(body: HealthIn, user: User = CurrentUser):
    uid = user["id"]
    day = (body.day or timeutil.today()).isoformat()
    s = db.get_settings(uid)
    saved = []
    if body.weight:
        db.set_weight(uid, day, db.to_kg(body.weight, body.weight_unit or s["weight_unit"]), source="health")
        saved.append("weight")
    if body.steps is not None or body.active_kcal is not None:
        db.set_activity(uid, day, int(body.steps) if body.steps is not None else None, body.active_kcal)
        saved.append("activity")
    return {"ok": True, "day": day, "saved": saved}


@app.get("/api/summary")
def summary(user: User = CurrentUser):
    """Small payload for the home-screen widget."""
    uid = user["id"]
    s = db.get_settings(uid)
    unit = s["weight_unit"]
    today = timeutil.today().isoformat()
    entries = db.entries_for(uid, today)
    t = db.sum_nutrients(entries)
    series = db.weights(uid, (timeutil.today() - timedelta(days=30)).isoformat())
    change = db.weight_change(series)
    act = db.activity_on(uid, today) or {}
    return {
        "date": today,
        "kcal": {"eaten": round(t["kcal"]), "goal": round(s["kcal_goal"]), "left": round(s["kcal_goal"] - t["kcal"])},
        "protein": {"eaten": round(t["protein"]), "goal": round(s["protein_goal"])},
        "carbs": {"eaten": round(t["carbs"]), "goal": round(s["carbs_goal"])},
        "fat": {"eaten": round(t["fat"]), "goal": round(s["fat_goal"])},
        "entries": len(entries),
        "steps": act.get("steps"),
        "water": {"ml": round(db.water_total(uid, today)), "goal_ml": round(s["water_goal"]), "unit": s["water_unit"]},
        "weight": {
            "unit": unit,
            "latest": db.from_kg(series[-1]["kg"], unit) if series else None,
            "day": series[-1]["day"] if series else None,
            "change_7d": db.from_kg(change, unit) if change is not None else None,
            "series": [db.from_kg(w["kg"], unit) for w in series],
        },
    }


# ---------- settings ----------

@app.get("/api/settings")
def get_settings(user: User = CurrentUser):
    return {**db.get_settings(user["id"]), "_server": server_info()}


@app.put("/api/settings")
def put_settings(body: SettingsIn, user: User = CurrentUser):
    values = body.model_dump(exclude_unset=True)
    return {**db.save_settings(user["id"], values), "_server": server_info()}


def server_info() -> dict:
    return {
        "model": "mock (no AI)" if config.LLM_BASE_URL == "mock" else config.LLM_MODEL,
        "transcribe": voice.enabled(),
        "voice_status": voice.status(),
        "usda_demo_key": config.USDA_API_KEY == "DEMO_KEY",
        "public_url": config.PUBLIC_URL,
        "registration": config.REGISTRATION,
    }


# ---------- accounts: sign in, sign up, first-run setup ----------

class Credentials(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=auth.MAX_PASSWORD)


class SetupIn(Credentials):
    code: str = Field(min_length=1, max_length=256)  # from the server log, or the old APP_TOKEN


class RegisterIn(Credentials):
    invite: Optional[str] = Field(None, max_length=128)


class PasswordChange(BaseModel):
    current: str = Field(min_length=1, max_length=auth.MAX_PASSWORD)
    new: str = Field(min_length=1, max_length=auth.MAX_PASSWORD)


class PasswordReset(BaseModel):
    password: str = Field(min_length=1, max_length=auth.MAX_PASSWORD)


class TokenIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)


def user_out(u: dict) -> dict:
    return {"id": u["id"], "username": u["username"], "is_admin": u["is_admin"]}


def from_app(request: Request) -> None:
    """Sign-in requests must come from the app itself (see auth.py), not a form on another site."""
    if request.headers.get(auth.CSRF_HEADER) != "morsel":
        raise HTTPException(403, "Missing the X-Requested-With: morsel header.")


@app.get("/api/auth/status")
def auth_status(request: Request):
    """Who is signed in (if anyone), and whether the server still needs its first account."""
    user = auth.cookie_user(request)
    return {"user": user_out(user) if user else None, "needs_setup": db.user_count() == 0,
            "registration": config.REGISTRATION}


@app.post("/api/auth/setup")
def first_setup(body: SetupIn, request: Request, response: Response):
    """Create the first account, which is the admin and takes over any data from before accounts."""
    from_app(request)
    if db.user_count():
        raise HTTPException(409, "Morsel is already set up. Sign in instead.")
    auth.check_rate(request, "#setup")
    if not auth.check_setup_code(body.code):
        auth.note_failure(request, "#setup")
        raise HTTPException(401, "Wrong setup code. It's in the server log, or use your old APP_TOKEN.")
    username = auth.check_username(body.username)
    user = db.create_user(username, auth.hash_password(auth.check_password(body.password)), is_admin=True, first=True)
    if not user:
        raise HTTPException(409, "Morsel is already set up. Sign in instead.")
    auth.setup_code()  # forgets the code now that an account exists
    log.info("Created the first account: %s", username)
    auth.start_session(request, response, user)
    return {"user": user_out(user)}


@app.post("/api/auth/login")
def login(body: Credentials, request: Request, response: Response):
    from_app(request)
    user = auth.authenticate(request, body.username.strip(), body.password)
    auth.start_session(request, response, user)
    return {"user": user_out(user)}


@app.post("/api/auth/logout")
def logout(request: Request, response: Response, everywhere: bool = False):
    """Sign this device out; with ?everywhere=true, every device signed in to this account."""
    from_app(request)
    user = auth.cookie_user(request)
    if user and everywhere:
        db.delete_sessions(user["id"])
    auth.end_session(request, response)
    return {"ok": True}


@app.post("/api/auth/register")
def register(body: RegisterIn, request: Request, response: Response):
    from_app(request)
    if not db.user_count():
        raise HTTPException(409, "Create the first account with the setup code.")
    if config.REGISTRATION == "closed":
        raise HTTPException(403, "This server isn't taking new accounts.")
    username = auth.check_username(body.username)
    password = auth.check_password(body.password)
    auth.check_rate(request, username)
    if body.invite:
        user, why = db.register_with_invite(auth.sha(body.invite.strip()), username, auth.hash_password(password))
        if why == "invite":
            auth.note_failure(request, username)
            raise HTTPException(400, "This invite link has expired or was already used. Ask for a new one.")
    elif config.REGISTRATION == "open":
        user, why = db.create_user(username, auth.hash_password(password)), ""
        why = "" if user else "taken"
    else:
        raise HTTPException(403, "New accounts need an invite link. Ask the person who runs this server.")
    if why == "taken" or not user:
        raise HTTPException(409, "That username is taken.")
    log.info("New account: %s", username)
    auth.start_session(request, response, user)
    return {"user": user_out(user)}


# ---------- your account: password and tokens for the widget and shortcuts ----------

@app.get("/api/account")
def account(user: User = CurrentUser):
    return {"user": user_out(user), "tokens": db.list_tokens(user["id"])}


@app.post("/api/account/password")
def change_password(body: PasswordChange, request: Request, user: User = CurrentUser):
    stored = db.password_hash_of(user["id"])
    if not stored or not auth.verify_password(body.current, stored):
        raise HTTPException(400, "Your current password is wrong.")
    db.set_password(user["id"], auth.hash_password(auth.check_password(body.new)))
    # Other devices have to sign in again with the new password; this one stays signed in.
    db.delete_sessions(user["id"], keep=auth.session_id_hash(request))
    return {"ok": True}


@app.post("/api/account/tokens")
def create_token(body: TokenIn, user: User = CurrentUser):
    """A token for the widget, Siri shortcut or Health sync. It is shown once, here."""
    token, token_hash, hint = auth.new_token()
    meta = db.create_token(user["id"], body.name.strip(), token_hash, hint)
    return {**meta, "token": token}


@app.delete("/api/account/tokens/{token_id}")
def revoke_token(token_id: int, user: User = CurrentUser):
    if not db.delete_token(user["id"], token_id):
        raise HTTPException(404, "Token not found")
    return {"ok": True}


# ---------- admin: people, invites, password resets ----------

@app.get("/api/admin/users")
def admin_users(user: User = AdminUser):
    return {"users": db.list_users(), "invites": db.list_invites(), "registration": config.REGISTRATION}


@app.post("/api/admin/invites")
def admin_invite(user: User = AdminUser):
    """A one-time invite code, good for a week. The app turns it into a link: <address>/?invite=<code>."""
    if config.REGISTRATION == "closed":
        raise HTTPException(409, "New accounts are turned off (REGISTRATION=closed in .env).")
    code, inv = auth.new_invite(user)
    return {**inv, "code": code}


@app.delete("/api/admin/invites/{invite_id}")
def admin_cancel_invite(invite_id: int, user: User = AdminUser):
    if not db.delete_invite(invite_id):
        raise HTTPException(404, "Invite not found")
    return {"ok": True}


@app.post("/api/admin/users/{user_id}/password")
def admin_reset_password(user_id: int, body: PasswordReset, user: User = AdminUser):
    if not db.set_password(user_id, auth.hash_password(auth.check_password(body.password))):
        raise HTTPException(404, "No such account")
    if user_id != user["id"]:
        db.delete_sessions(user_id)
    return {"ok": True}


@app.delete("/api/admin/users/{user_id}")
def admin_delete_user(user_id: int, user: User = AdminUser):
    if user_id == user["id"]:
        raise HTTPException(400, "You can't remove your own account.")
    if not db.delete_user(user_id):
        raise HTTPException(404, "No such account")
    return {"ok": True}


# ---------- voice: speech-to-text for the web app's mic ----------

@app.post("/api/transcribe", dependencies=[CurrentUser])
def transcribe(file: UploadFile = File(...)):
    if not voice.enabled():
        raise HTTPException(404, "Voice is turned off on the server (WHISPER_MODEL=off)")
    data = file.file.read(int(config.MAX_AUDIO_MB * 1024 * 1024) + 1)
    if len(data) > config.MAX_AUDIO_MB * 1024 * 1024:
        raise HTTPException(413, "Recording too long")
    if not data:
        raise HTTPException(400, "Empty recording")
    try:
        text = voice.transcribe(data)
    except RuntimeError as e:
        raise HTTPException(503, f"Voice unavailable: {e}")
    except Exception as e:  # undecodable audio etc.
        log.warning("Transcription failed: %s", e)
        raise HTTPException(422, "Couldn't understand that recording")
    return {"text": text}


@app.get("/api/ping")
def ping():
    return {"ok": True}


_asset_version: tuple = (None, "")


def asset_version() -> str:
    """Changes whenever app.js or style.css changes. Only hashed again when a file's size or time changes."""
    global _asset_version
    files = [WEB_DIR / name for name in ("app.js", "style.css")]
    stamp = tuple((s.st_mtime_ns, s.st_size) for s in (f.stat() for f in files))
    if _asset_version[0] != stamp:
        h = hashlib.sha1()
        for f in files:
            h.update(f.read_bytes())
        _asset_version = (stamp, h.hexdigest()[:10])
    return _asset_version[1]


# Each theme's page colour (dark, light), for the browser's status bar and the install manifest. They match
# --bg-rgb for the theme in style.css (tests/test_themes.py checks that).
THEME_BG = {
    "matcha": ("#0e110f", "#f3f5f1"),
    "oat": ("#1a1612", "#f6f0e4"),
    "lavender": ("#13111a", "#f5f3fb"),
    "apricot": ("#17110d", "#fbf4ee"),
}


def icon_suffix(icon: str) -> str:
    """The file-name part of an app icon: "light" (Matcha) is the plain icon-192.png, others icon-oat-192.png."""
    return f"-{icon}" if icon in APP_ICONS and icon != "light" else ""


def theme_meta(theme: str, appearance: str) -> str:
    """<meta name="theme-color"> tags for the page: one fixed colour, or one per phone setting on Auto."""
    dark, light = THEME_BG.get(theme, THEME_BG["matcha"])
    if appearance in ("light", "dark"):
        return f'<meta name="theme-color" content="{light if appearance == "light" else dark}">'
    return (f'<meta name="theme-color" content="{light}" media="(prefers-color-scheme: light)">\n'
            f'  <meta name="theme-color" content="{dark}" media="(prefers-color-scheme: dark)">')


def boot_data(user: dict) -> dict:
    """Everything the app needs to show its first screen, written into the page so it can draw straight away
    instead of asking for it piece by piece (each a round trip through the tunnel)."""
    uid = user["id"]
    return {
        "auth": {"user": user_out(user), "needs_setup": False, "registration": config.REGISTRATION},
        "day": day_payload(uid, timeutil.today().isoformat()),
        "settings": {**db.get_settings(uid), "_server": server_info()},
        "recents": db.recent_foods(uid, 12),
    }


@app.get("/", include_in_schema=False)
@app.get("/index.html", include_in_schema=False)
def index(request: Request):
    # The page links to /style.css?v=<hash> and /app.js?v=<hash>, so after an update the phone always loads
    # the matching files instead of an old copy it kept (iOS home-screen apps hold on to CSS stubbornly).
    cookies = Response()
    try:
        user = auth.current_user(request, cookies)  # like any request, keeps a session that's in use from expiring
    except HTTPException:
        user = None
    # Signed out, there is nothing to put in: the app asks /api/auth/status itself. That is also what the
    # service worker's offline copy of the page gets, so offline it says "not connected", not "sign in".
    data = boot_data(user) if user else None
    s = data["settings"] if data else db.DEFAULT_SETTINGS
    icon = s["app_icon"] if s["app_icon"] in APP_ICONS else "light"
    theme = s["theme"] if s["theme"] in THEME_BG else "matcha"
    appearance = s["appearance"] if s["appearance"] in ("light", "dark") else "auto"
    # "<" is escaped so nothing in the data (a food's name, say) can end the <script> it sits in.
    boot = json.dumps(data, separators=(",", ":")).replace("<", "\\u003c")
    # The theme goes on <html> here rather than from app.js, so the first frame is already in your colours.
    html = ((WEB_DIR / "index.html").read_text(encoding="utf-8").replace("__V__", asset_version())
            .replace("__THEME__", theme).replace("__MODE__", appearance)
            .replace("__THEME_META__", theme_meta(theme, appearance))
            .replace("__ICON_SUFFIX__", icon_suffix(icon)).replace("__ICON__", icon)
            .replace("__BOOT__", boot))  # last, so the other placeholders are never looked for in your data
    # The page holds your data now, so it is never stored on the way (the service worker doesn't keep it either).
    response = HTMLResponse(html, headers={"Cache-Control": "no-store"})
    response.raw_headers += [h for h in cookies.raw_headers if h[0] == b"set-cookie"]
    return response


@app.get("/widget/morsel-widget.js", include_in_schema=False)
def widget_script():
    # The Scriptable widget, unfilled. Settings fetches it and fills in the address and a token for you.
    return FileResponse(config.ROOT / "widget" / "morsel-widget.js", media_type="text/javascript")


@app.get("/manifest.webmanifest", include_in_schema=False)
def manifest(icon: str = "light", theme: str = "matcha", mode: str = "auto"):
    # Android and desktop installs take their icon and splash colour from here. Browsers fetch the manifest
    # without cookies, so the page passes the signed-in person's settings along as ?icon=&theme=&mode=.
    data = json.loads((WEB_DIR / "manifest.webmanifest").read_text(encoding="utf-8"))
    suffix = icon_suffix(icon)
    for i in data.get("icons", []):
        i["src"] = i["src"].replace("/icon-", f"/icon{suffix}-")
    dark, light = THEME_BG.get(theme, THEME_BG["matcha"])
    data["background_color"] = data["theme_color"] = light if mode == "light" else dark
    return Response(json.dumps(data), media_type="application/manifest+json")


app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
