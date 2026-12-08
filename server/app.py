"""Morsel API + static web app."""
import asyncio
import hashlib
import json
import logging
import mimetypes
import secrets
import time
from datetime import date, timedelta
from typing import Awaitable, Callable, Literal, Optional

from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import config, db, foods, llm, timeutil, voice

# Windows' registry sometimes maps .js to text/plain, which browsers refuse to run as a module/service worker.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("application/manifest+json", ".webmanifest")

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("morsel")

WEB_DIR = config.ROOT / "web"
MEAL_ORDER = ("breakfast", "lunch", "dinner", "snack")
Meal = Literal["breakfast", "lunch", "dinner", "snack"]

MIN_TOKEN_LEN = 20

# Behind a Cloudflare Tunnel the server is on the public internet, so a strong token is required.
if len(config.APP_TOKEN) < MIN_TOKEN_LEN and not config.ALLOW_INSECURE:
    raise SystemExit(
        f"APP_TOKEN must be at least {MIN_TOKEN_LEN} characters. Generate one with:\n"
        '  python -c "import secrets; print(secrets.token_urlsafe(32))"\n'
        "(For local testing only, ALLOW_INSECURE=1 skips this check.)"
    )
if not config.APP_TOKEN:
    log.warning("APP_TOKEN is not set: the API is open to anyone who can reach this server.")

app = FastAPI(title="Morsel", docs_url="/api/docs", openapi_url="/api/openapi.json")
db.init()
voice.preload()


@app.on_event("startup")
async def warm_up_ai():
    # Loads the AI model and caches its instructions now, rather than on your first message.
    asyncio.get_running_loop().create_task(llm.warm_up(db.get_settings()["weight_unit"]))


@app.middleware("http")
async def cache_headers(request, call_next):
    """Stop Cloudflare's edge (and Safari) from serving stale app files or caching API data."""
    response = await call_next(request)
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    else:
        response.headers.setdefault("Cache-Control", "no-cache")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    return response


def auth(authorization: Optional[str] = Header(None), x_token: Optional[str] = Header(None)) -> None:
    if not config.APP_TOKEN:
        return
    supplied = x_token
    if authorization and authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()
    if not supplied or not secrets.compare_digest(supplied, config.APP_TOKEN):
        raise HTTPException(401, "Missing or wrong token")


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


class SettingsIn(BaseModel):
    kcal_goal: Optional[float] = Field(None, gt=0, lt=20000)
    protein_goal: Optional[float] = Field(None, ge=0, lt=2000)
    carbs_goal: Optional[float] = Field(None, ge=0, lt=2000)
    fat_goal: Optional[float] = Field(None, ge=0, lt=2000)
    weight_unit: Optional[Literal["lb", "kg"]] = None
    weight_goal: Optional[float] = Field(None, ge=0, lt=1500)
    app_icon: Optional[Literal["light", "dark"]] = None
    water_goal: Optional[float] = Field(None, gt=0, lt=20000)  # ml
    water_unit: Optional[Literal["oz", "ml"]] = None


# ---------- helpers ----------

def goals(s: dict) -> dict:
    return {"kcal": s["kcal_goal"], "protein": s["protein_goal"], "carbs": s["carbs_goal"], "fat": s["fat_goal"]}


def water_payload(day: str, s: dict) -> dict:
    entries = db.water_for(day)
    return {"total_ml": round(sum(w["ml"] for w in entries), 1), "goal_ml": s["water_goal"], "unit": s["water_unit"],
            "entries": entries}


def water_line(day: str, s: dict) -> str:
    """' 48 of 64 oz today.' after logging water."""
    total, unit = db.water_total(day), s["water_unit"]
    when = "today" if day == timeutil.today().isoformat() else "that day"
    done = " Goal reached!" if total >= s["water_goal"] else ""
    return f" {db.water_amount(total, unit).split()[0]} of {db.water_amount(s['water_goal'], unit)} {when}.{done}"


def day_payload(day: str) -> dict:
    s = db.get_settings()
    entries = db.entries_for(day)
    kg = db.weight_on(day)
    return {
        "date": day,
        "today": timeutil.today().isoformat(),
        "entries": entries,
        "totals": db.sum_nutrients(entries),
        "goals": goals(s),
        "weight": db.from_kg(kg, s["weight_unit"]) if kg else None,
        "weight_unit": s["weight_unit"],
        "activity": db.activity_on(day),
        "water": water_payload(day, s),
    }


def left_today_line(day: str) -> str:
    if day != timeutil.today().isoformat():
        return ""
    s = db.get_settings()
    t = db.sum_nutrients(db.entries_for(day))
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


def question_context(today: str) -> dict:
    s = db.get_settings()
    unit = s["weight_unit"]
    start = (date.fromisoformat(today) - timedelta(days=13)).isoformat()
    entries = db.entries_for(today)
    series = db.weights((date.fromisoformat(today) - timedelta(days=60)).isoformat())
    change = db.weight_change(series)
    return {
        "date": today,
        "goals": goals(s),
        "today": {
            "totals": db.sum_nutrients(entries),
            "foods": [{"meal": e["meal"], "name": e["name"], "kcal": e["nutrients"]["kcal"],
                       "protein": e["nutrients"]["protein"]} for e in entries],
        },
        "last_14_days": db.daily_totals(start, today),
        "weight_unit": unit,
        "weight_goal": s["weight_goal"],
        "recent_weights": [{"day": w["day"], "weight": db.from_kg(w["kg"], unit)} for w in series[-20:]],
        "weight_change_7d": db.from_kg(change, unit) if change is not None else None,
        "activity_today": db.activity_on(today),
        "water_unit": s["water_unit"],
        "water_today_ml": db.water_total(today),
        "water_goal_ml": s["water_goal"],
        "water_last_14_days_ml": db.daily_water(start, today),
    }


# ---------- the main endpoint: talk to it ----------

Emit = Callable[..., Awaitable[None]]


async def _no_progress(stage: str, **info) -> None:
    pass


def default_meal_for(day: str) -> str:
    now = timeutil.now()
    return timeutil.default_meal(now) if day == now.date().isoformat() else "snack"


async def handle_message(body: MessageIn, emit: Emit = _no_progress) -> dict:
    """Understand one message and act on it. `emit` reports progress to the app as it goes."""
    now = timeutil.now()
    s = db.get_settings()
    recent = db.get_entries(body.recent_ids) if body.recent_ids else db.last_batch()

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
        db.set_weight(day, db.to_kg(w["value"], w["unit"]))
        series = db.weights()
        change = db.weight_change(series)
        unit = s["weight_unit"]
        trend = ""
        if change is not None:
            c = db.from_kg(change, unit)
            trend = f" {'Up' if c > 0 else 'Down'} {abs(c):.1f} {unit} from a week ago." if abs(c) >= 0.1 else " Same as a week ago."
        return {**result, "reply": f"Logged weight: {db.from_kg(db.to_kg(w['value'], w['unit']), unit)} {unit}.{trend}"}

    if p.get("water_ml"):
        # Water is logged straight away, even next to food that still waits on a confirm card.
        w = db.add_water(day, p["water_ml"])
        result["water"] = {**w, "total_ml": db.water_total(day), "goal_ml": s["water_goal"], "unit": s["water_unit"]}
        water_reply = f"Logged {db.water_amount(w['ml'], s['water_unit'])} of water." + water_line(day, s)
        if p["intent"] == "log_water":
            return {**result, "reply": water_reply}
        result["water_reply"] = water_reply

    if p["intent"] == "log_food":
        await emit("lookup", foods=[i["name"] for i in p["items"]])
        started = time.perf_counter()
        items = await foods.resolve_items(p["items"])
        log.info("Looked up %d food(s) in %.1f s", len(items), time.perf_counter() - started)
        if body.commit:
            logged = db.add_entries(day, meal, items)
            reply = describe_logged(meal, logged) + left_today_line(day)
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
        src = db.entries_for(src_day, rp["meal"])
        if not src:
            what = rp["meal"] or "food"
            return {**result, "reply": f"I couldn't find any {what} logged on {src_day}."}
        target_meal = p["meal"] or rp["meal"] or src[0]["meal"]
        items = [{"name": e["name"], "quantity": e["quantity"], "grams": e["grams"], "source": e["source"],
                  "source_id": e["source_id"], "matched_name": e["matched_name"], "per100": e["per100"],
                  "nutrients": e["nutrients"], "estimated": e["source"] == "estimate", "warn": False,
                  "candidates": []} for e in src]
        if body.commit:
            logged = db.add_entries(day, target_meal, items)
            return {**result, "logged": logged, "reply": describe_logged(target_meal, logged) + left_today_line(day)}
        return {**result, "draft": {"day": day, "meal": target_meal, "items": items}, "reply": draft_reply(items)}

    if p["intent"] == "edit":
        return {**result, **apply_edit(p["edit"], recent)}

    if p["intent"] == "question":
        await emit("answering")
        try:
            reply = await llm.answer(body.text, question_context(now.date().isoformat()))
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


def apply_edit(edit: dict, recent: list[dict]) -> dict:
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
            db.delete_entry(e["id"])
        return {"removed": [e["id"] for e in targets],
                "reply": f"Removed {', '.join(e['name'] for e in targets)}." + left_today_line(targets[0]["day"])}
    fields = {k: v for k, v in (("grams", edit["grams"]), ("meal", edit["meal"])) if v}
    if edit["grams"]:
        # Keep the label in step with the new amount ("3"), or drop it when only grams were given.
        fields["quantity"] = edit.get("quantity") or ""
    updated = [db.update_entry(e["id"], fields) for e in targets]
    parts = []
    for e in updated:
        bits = []
        if "grams" in fields:
            bits.append(f"{e['grams']:g} g, {e['nutrients']['kcal']:,.0f} kcal")
        if "meal" in fields:
            bits.append(f"moved to {e['meal']}")
        parts.append(f"{e['name']} ({'; '.join(bits)})")
    return {"updated": updated, "reply": "Updated " + ", ".join(parts) + "." + left_today_line(updated[0]["day"])}


@app.post("/api/message", dependencies=[Depends(auth)])
async def message(body: MessageIn):
    return await handle_message(body)


@app.post("/api/message/stream", dependencies=[Depends(auth)])
async def message_stream(body: MessageIn):
    """Same as /api/message, as server-sent events: progress steps, then {"result": ...} or {"error": ...}.
    The app uses this to show what Morsel is doing while you wait."""
    queue: asyncio.Queue = asyncio.Queue()

    async def emit(stage: str, **info) -> None:
        await queue.put({"stage": stage, **info})

    async def run() -> None:
        try:
            await queue.put({"result": await handle_message(body, emit)})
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

@app.post("/api/entries", dependencies=[Depends(auth)])
def add_entries(body: EntriesIn):
    day = (body.day or timeutil.today()).isoformat()
    meal = body.meal or default_meal_for(day)
    items = [i.model_dump(exclude={"lookup"}) for i in body.items]
    logged = db.add_entries(day, meal, items)
    for i, item in zip(body.items, items):
        if i.lookup:
            foods.remember(i.lookup.model_dump(), item)
    return {"logged": logged, "reply": describe_logged(meal, logged) + left_today_line(day)}


@app.get("/api/recent", dependencies=[Depends(auth)])
def recent(limit: int = Query(8, ge=1, le=20)):
    """Foods you logged lately, for one-tap re-logging."""
    return {"items": db.recent_foods(limit)}


@app.patch("/api/entries/{entry_id}", dependencies=[Depends(auth)])
def patch_entry(entry_id: int, body: EntryPatch):
    fields = body.model_dump(exclude_none=True)
    if "day" in fields:
        fields["day"] = fields["day"].isoformat()
    e = db.update_entry(entry_id, fields)
    if not e:
        raise HTTPException(404, "Entry not found")
    return e


@app.delete("/api/entries/{entry_id}", dependencies=[Depends(auth)])
def delete_entry(entry_id: int):
    if not db.delete_entry(entry_id):
        raise HTTPException(404, "Entry not found")
    return {"ok": True}


@app.get("/api/day", dependencies=[Depends(auth)])
def get_day(date_: Optional[date] = Query(None, alias="date")):
    return day_payload((date_ or timeutil.today()).isoformat())


@app.get("/api/search", dependencies=[Depends(auth)])
async def search(q: str = Query(min_length=2, max_length=120)):
    return {"results": await foods.search(q)}


# ---------- weight, health sync, summary for the widget ----------

@app.post("/api/weight", dependencies=[Depends(auth)])
def add_weight(body: WeightIn):
    s = db.get_settings()
    unit = body.unit or s["weight_unit"]
    day = (body.day or timeutil.today()).isoformat()
    db.set_weight(day, db.to_kg(body.value, unit))
    return {"ok": True, "day": day}


@app.delete("/api/weight/{day}", dependencies=[Depends(auth)])
def delete_weight(day: date):
    if not db.delete_weight(day.isoformat()):
        raise HTTPException(404, "No weight on that day")
    return {"ok": True}


@app.get("/api/weights", dependencies=[Depends(auth)])
def get_weights(days: int = Query(120, ge=7, le=3650)):
    s = db.get_settings()
    unit = s["weight_unit"]
    since = (timeutil.today() - timedelta(days=days)).isoformat()
    series = db.weights(since)
    change = db.weight_change(series)
    return {
        "unit": unit,
        "goal": s["weight_goal"],
        "items": [{"day": w["day"], "value": db.from_kg(w["kg"], unit)} for w in series],
        "change_7d": db.from_kg(change, unit) if change is not None else None,
    }


@app.post("/api/water", dependencies=[Depends(auth)])
def add_water(body: WaterIn):
    s = db.get_settings()
    day = (body.day or timeutil.today()).isoformat()
    ml = body.ml or (body.amount or 1) * llm.WATER_ML[body.unit or "glass"]
    if not 0 < ml <= 10000:
        raise HTTPException(422, "Water amount must be between 0 and 10 litres")
    w = db.add_water(day, ml)
    return {"logged": w, "reply": f"Logged {db.water_amount(ml, s['water_unit'])} of water." + water_line(day, s),
            **water_payload(day, s)}


@app.delete("/api/water/{water_id}", dependencies=[Depends(auth)])
def delete_water(water_id: int):
    w = db.get_water(water_id)
    if not w or not db.delete_water(water_id):
        raise HTTPException(404, "Water entry not found")
    return {"ok": True, **water_payload(w["day"], db.get_settings())}


@app.post("/api/health", dependencies=[Depends(auth)])
def health_sync(body: HealthIn):
    day = (body.day or timeutil.today()).isoformat()
    s = db.get_settings()
    saved = []
    if body.weight:
        db.set_weight(day, db.to_kg(body.weight, body.weight_unit or s["weight_unit"]), source="health")
        saved.append("weight")
    if body.steps is not None or body.active_kcal is not None:
        db.set_activity(day, int(body.steps) if body.steps is not None else None, body.active_kcal)
        saved.append("activity")
    return {"ok": True, "day": day, "saved": saved}


@app.get("/api/summary", dependencies=[Depends(auth)])
def summary():
    """Small payload for the home-screen widget."""
    s = db.get_settings()
    unit = s["weight_unit"]
    today = timeutil.today().isoformat()
    entries = db.entries_for(today)
    t = db.sum_nutrients(entries)
    series = db.weights((timeutil.today() - timedelta(days=30)).isoformat())
    change = db.weight_change(series)
    act = db.activity_on(today) or {}
    return {
        "date": today,
        "kcal": {"eaten": round(t["kcal"]), "goal": round(s["kcal_goal"]), "left": round(s["kcal_goal"] - t["kcal"])},
        "protein": {"eaten": round(t["protein"]), "goal": round(s["protein_goal"])},
        "carbs": {"eaten": round(t["carbs"]), "goal": round(s["carbs_goal"])},
        "fat": {"eaten": round(t["fat"]), "goal": round(s["fat_goal"])},
        "entries": len(entries),
        "steps": act.get("steps"),
        "water": {"ml": round(db.water_total(today)), "goal_ml": round(s["water_goal"]), "unit": s["water_unit"]},
        "weight": {
            "unit": unit,
            "latest": db.from_kg(series[-1]["kg"], unit) if series else None,
            "day": series[-1]["day"] if series else None,
            "change_7d": db.from_kg(change, unit) if change is not None else None,
            "series": [db.from_kg(w["kg"], unit) for w in series],
        },
    }


# ---------- settings ----------

@app.get("/api/settings", dependencies=[Depends(auth)])
def get_settings():
    return {**db.get_settings(), "_server": server_info()}


@app.put("/api/settings", dependencies=[Depends(auth)])
def put_settings(body: SettingsIn):
    values = body.model_dump(exclude_unset=True)
    return {**db.save_settings(values), "_server": server_info()}


def server_info() -> dict:
    return {
        "model": "mock (no AI)" if config.LLM_BASE_URL == "mock" else config.LLM_MODEL,
        "transcribe": voice.enabled(),
        "voice_status": voice.status(),
        "usda_demo_key": config.USDA_API_KEY == "DEMO_KEY",
    }


# ---------- voice: speech-to-text for the web app's mic ----------

@app.post("/api/transcribe", dependencies=[Depends(auth)])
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


def asset_version() -> str:
    """Changes whenever app.js or style.css changes."""
    h = hashlib.sha1()
    for name in ("app.js", "style.css"):
        h.update((WEB_DIR / name).read_bytes())
    return h.hexdigest()[:10]


@app.get("/", include_in_schema=False)
@app.get("/index.html", include_in_schema=False)
def index():
    # The page links to /style.css?v=<hash> and /app.js?v=<hash>, so after an update the phone always loads
    # the matching files instead of an old copy it kept (iOS home-screen apps hold on to CSS stubbornly).
    icon = db.get_settings().get("app_icon", "light")
    html = ((WEB_DIR / "index.html").read_text(encoding="utf-8").replace("__V__", asset_version())
            .replace("__ICON_SUFFIX__", "-dark" if icon == "dark" else "").replace("__ICON__", icon))
    return HTMLResponse(html)


@app.get("/manifest.webmanifest", include_in_schema=False)
def manifest():
    # Android and desktop installs take their icon from here, so it follows the App icon setting too.
    data = json.loads((WEB_DIR / "manifest.webmanifest").read_text(encoding="utf-8"))
    if db.get_settings().get("app_icon") == "dark":
        for icon in data.get("icons", []):
            icon["src"] = icon["src"].replace("/icon-", "/icon-dark-")
    return Response(json.dumps(data), media_type="application/manifest+json")


app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
