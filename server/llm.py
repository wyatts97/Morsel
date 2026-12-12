"""The small AI. It does two jobs:

1. parse(): turn a message into structured JSON (what was eaten and roughly how many grams, water drunk,
   a weigh-in, a "same as yesterday", or a question).
2. answer(): answer a question in a sentence or two, given your logged data.

It talks to any OpenAI-compatible /chat/completions endpoint (Ollama by default).
"""
import json
import logging
import re
from datetime import datetime

import httpx

from . import config, net, stated

log = logging.getLogger("morsel.llm")

MEALS = ("breakfast", "lunch", "dinner", "snack")
INTENTS = ("log_food", "log_water", "log_weight", "repeat_meal", "edit", "question", "other")
# Millilitres per unit of water. A glass is taken as 8 fl oz and a bottle as a standard 500 ml one.
WATER_ML = {"ml": 1.0, "l": 1000.0, "oz": 29.5735, "cup": 236.6, "glass": 236.6, "bottle": 500.0, "gallon": 3785.4}


class LLMError(Exception):
    pass


# The system prompt and examples never change between requests, so Ollama keeps them in its prompt cache and
# only has to read the new message each time. Anything that varies (like the time) goes in the last message.
SYSTEM = """You turn messages sent to a personal food, water and weight tracker into JSON. Reply with compact JSON only.
Each message starts with the user's local time in brackets, and sometimes with what they just logged in
parentheses: (just logged: name, quantity, grams; ...).

Schema:
{{
  "intent": "log_food" | "log_water" | "log_weight" | "repeat_meal" | "edit" | "question" | "other",
  "day_offset": 0,                 // 0 = today, -1 = yesterday, etc.
  "meal": "breakfast" | "lunch" | "dinner" | "snack" | null,
  "items": [                       // only for log_food
    {{
      "name": "short display name",
      "search": "generic food database search terms",
      "branded": false,            // true for a specific brand, chain restaurant or packaged product
      "brand": null,               // e.g. "Chipotle", "Chobani"
      "quantity": "what the user said, e.g. 2 large",
      "grams": 100,                // your best estimate of grams (or ml) actually eaten
      "estimate": {{"kcal": 0, "protein": 0, "carbs": 0, "fat": 0}},  // rough values PER 100 g
      "kcal": null                 // total calories, ONLY if the user says the number themselves
    }}
  ],
  "water": {{"amount": 1, "unit": "oz" | "ml" | "l" | "cup" | "glass" | "bottle"}} | null,  // plain water drunk
  "weight": {{"value": 0, "unit": "lb" | "kg"}} | null,     // only for log_weight
  "repeat": {{"from_day_offset": -1, "meal": "lunch" | null}} | null,  // only for repeat_meal
  "edit": {{                       // only for edit: a change to what was just logged
    "item": "name of the just-logged food it is about" | null,   // null = all of them
    "grams": null,                 // new total grams for that item, if the amount changes
    "quantity": null,              // the new amount in the user's words, e.g. "3"
    "meal": null,                  // new meal, if it moves
    "remove": false                // true to delete it
  }} | null
}}

Rules:
- Split meals into separate foods. Keep condiments and drinks as their own items when they matter.
- "search" should read like a database entry: main food first, then form/preparation, e.g.
  "egg whole cooked scrambled", "bread sourdough", "rice white cooked", "chicken breast grilled".
- Estimate grams from typical portions when no amount is given (1 large egg = 50 g, 1 slice bread = 35 g,
  1 cup cooked rice = 160 g, 1 tbsp butter = 14 g, 1 can soda = 355 g, a banana = 118 g).
- Set meal only if the user says it or it is obvious; otherwise null.
- Plain water (tap, bottled, sparkling) is not a food: put it in "water", never in items. A message about
  only water is log_water; food plus water is log_food with both "items" and "water". With no amount, use
  1 glass. Drinks other than water (coffee, juice, soda, tea) are food items.
- If the user says how many calories something had, put the total in "kcal": 3 cookies at 90 calories each is 270.
  "grams" is always a weight, never calories. If they give only a calorie amount and no food ("log 240
  calories"), use one item named "Calories" with search "" and that kcal.
- If no unit is given for a weigh-in, use "{unit}".
- "same as yesterday", "my usual breakfast" and similar are repeat_meal.
- Anything asking for information ("how much protein left", "how am I doing") is a question.
- A correction to what was just logged is edit: "make that 3 eggs", "actually it was 200 g", "move it to lunch",
  "remove the butter", "that was dinner". Work out new grams from the just-logged grams (2 eggs were 100 g,
  so 3 eggs = 150 g). Foods just logged in kcal instead of g: give the new kcal as "grams".
  A message naming new food is log_food even if something was just logged.
"""

FEWSHOT = [
    ("2 scrambled eggs and a slice of sourdough with butter for breakfast", {
        "intent": "log_food", "day_offset": 0, "meal": "breakfast", "items": [
            {"name": "Scrambled eggs", "search": "egg whole cooked scrambled", "branded": False, "brand": None,
             "quantity": "2", "grams": 120, "estimate": {"kcal": 149, "protein": 10, "carbs": 2, "fat": 11}},
            {"name": "Sourdough bread", "search": "bread sourdough", "branded": False, "brand": None,
             "quantity": "1 slice", "grams": 40, "estimate": {"kcal": 270, "protein": 10, "carbs": 52, "fat": 2}},
            {"name": "Butter", "search": "butter salted", "branded": False, "brand": None,
             "quantity": "a pat", "grams": 7, "estimate": {"kcal": 717, "protein": 1, "carbs": 0, "fat": 81}},
        ]}),
    ("yesterday i had a chipotle chicken burrito bowl and a diet coke", {
        "intent": "log_food", "day_offset": -1, "meal": None, "items": [
            {"name": "Chicken burrito bowl", "search": "chicken burrito bowl", "branded": True, "brand": "Chipotle",
             "quantity": "1 bowl", "grams": 500, "estimate": {"kcal": 140, "protein": 9, "carbs": 14, "fat": 5}},
            {"name": "Diet Coke", "search": "diet cola", "branded": True, "brand": "Coca-Cola",
             "quantity": "1 can", "grams": 355, "estimate": {"kcal": 0, "protein": 0, "carbs": 0, "fat": 0}},
        ]}),
    ("protein bar 210 calories and a banana", {
        "intent": "log_food", "day_offset": 0, "meal": None, "items": [
            {"name": "Protein bar", "search": "protein bar", "branded": False, "brand": None,
             "quantity": "1 bar", "grams": 60, "estimate": {"kcal": 350, "protein": 33, "carbs": 38, "fat": 12},
             "kcal": 210},
            {"name": "Banana", "search": "banana raw", "branded": False, "brand": None,
             "quantity": "1", "grams": 118, "estimate": {"kcal": 89, "protein": 1, "carbs": 23, "fat": 0}},
        ]}),
    ("add 350 calories for dinner", {
        "intent": "log_food", "day_offset": 0, "meal": "dinner", "items": [
            {"name": "Calories", "search": "", "branded": False, "brand": None, "quantity": "350 kcal",
             "grams": 100, "estimate": {"kcal": 0, "protein": 0, "carbs": 0, "fat": 0}, "kcal": 350},
        ]}),
    ("(just logged: Scrambled eggs, 2, 100 g; Sourdough bread, 1 slice, 40 g) make that 3 eggs", {
        "intent": "edit", "day_offset": 0, "meal": None,
        "edit": {"item": "Scrambled eggs", "grams": 150, "quantity": "3", "meal": None, "remove": False}}),
    ("(just logged: Chicken burrito bowl, 1 bowl, 500 g; Diet Coke, 1 can, 355 g) actually move that to dinner", {
        "intent": "edit", "day_offset": 0, "meal": None,
        "edit": {"item": None, "grams": None, "quantity": None, "meal": "dinner", "remove": False}}),
    ("(just logged: Oatmeal, 1 bowl, 240 g; Brown sugar, 1 tbsp, 12 g) remove the brown sugar", {
        "intent": "edit", "day_offset": 0, "meal": None,
        "edit": {"item": "Brown sugar", "grams": None, "quantity": None, "meal": None, "remove": True}}),
    ("(just logged: Oatmeal, 1 bowl, 240 g) and a coffee with milk", {
        "intent": "log_food", "day_offset": 0, "meal": None, "items": [
            {"name": "Coffee with milk", "search": "coffee brewed with milk", "branded": False, "brand": None,
             "quantity": "1 cup", "grams": 250, "estimate": {"kcal": 16, "protein": 1, "carbs": 1, "fat": 1}},
        ]}),
    ("drank a 24 oz bottle of water", {
        "intent": "log_water", "day_offset": 0, "meal": None, "water": {"amount": 24, "unit": "oz"}}),
    ("turkey sandwich and a glass of water for lunch", {
        "intent": "log_food", "day_offset": 0, "meal": "lunch", "water": {"amount": 1, "unit": "glass"}, "items": [
            {"name": "Turkey sandwich", "search": "sandwich turkey", "branded": False, "brand": None,
             "quantity": "1", "grams": 200, "estimate": {"kcal": 220, "protein": 14, "carbs": 24, "fat": 7}},
        ]}),
    ("weighed in at 182.4 this morning", {
        "intent": "log_weight", "day_offset": 0, "meal": None, "weight": {"value": 182.4, "unit": "lb"}}),
    ("same lunch as yesterday", {
        "intent": "repeat_meal", "day_offset": 0, "meal": "lunch", "repeat": {"from_day_offset": -1, "meal": "lunch"}}),
    ("how much protein do i have left?", {
        "intent": "question", "day_offset": 0, "meal": None}),
]

# Fixed time for the examples, so the cached prompt prefix is identical on every request.
EXAMPLE_TIME = "Monday 2026-01-05 08:10"

# The shape of parse()'s reply, as a JSON schema. Servers that support it (Ollama, LM Studio, llama.cpp, OpenAI)
# then only let the model write JSON of this shape, so a small model can't wander off into broken or half-made
# JSON. Only "intent", "day_offset" and "meal" are required; the rest appear when they apply, as in SYSTEM.
_STR = {"type": ["string", "null"]}
_NUM = {"type": ["number", "null"]}
_MEAL = {"enum": [*MEALS, None]}


def _obj(props: dict, required: list[str] | None = None, nullable: bool = False) -> dict:
    o = {"type": "object", "properties": props, "required": required if required is not None else list(props),
         "additionalProperties": False}
    return {"anyOf": [o, {"type": "null"}]} if nullable else o


PARSE_SCHEMA = _obj({
    "intent": {"enum": list(INTENTS)},
    "day_offset": {"type": "integer"},
    "meal": _MEAL,
    "items": {"type": "array", "maxItems": 20, "items": _obj({
        "name": {"type": "string"},
        "search": {"type": "string"},
        "branded": {"type": "boolean"},
        "brand": _STR,
        "quantity": _STR,
        "grams": {"type": "number"},
        "estimate": _obj({k: {"type": "number"} for k in ("kcal", "protein", "carbs", "fat")}),
        "kcal": _NUM,
    }, required=["name", "search", "branded", "brand", "quantity", "grams", "estimate"])},
    "water": _obj({"amount": {"type": "number"}, "unit": {"enum": [*WATER_ML]}}, nullable=True),
    "weight": _obj({"value": {"type": "number"}, "unit": {"enum": ["lb", "kg"]}}, nullable=True),
    "repeat": _obj({"from_day_offset": {"type": "integer"}, "meal": _MEAL}, nullable=True),
    "edit": _obj({"item": _STR, "grams": _NUM, "quantity": _STR, "meal": _MEAL, "remove": {"type": "boolean"}},
                 nullable=True),
}, required=["intent", "day_offset", "meal"])

# Longest replies allowed. A 20-food meal is about 1,200 tokens of JSON; the cap only stops a model that
# loops, which would otherwise run until LLM_TIMEOUT. LLM_EXTRA_BODY can raise it (say, for a thinking model).
PARSE_MAX_TOKENS = 1500
ANSWER_MAX_TOKENS = 400

# Set to False the first time the server turns the schema down, then plain JSON mode is used from then on.
_schema_supported = config.LLM_JSON_SCHEMA


async def _chat(messages: list[dict], schema: dict | None = None, json_mode: bool = False,
                max_tokens: int | None = None) -> str:
    global _schema_supported
    payload = {"model": config.LLM_MODEL, "messages": messages, "temperature": 0.1, "stream": False}
    if max_tokens:
        payload["max_tokens"] = max_tokens
    use_schema = bool(schema) and _schema_supported
    if use_schema:
        payload["response_format"] = {"type": "json_schema", "json_schema": {"name": "reply", "schema": schema}}
    elif schema or json_mode:
        payload["response_format"] = {"type": "json_object"}
    payload.update(config.LLM_EXTRA_BODY)
    headers = {"Authorization": f"Bearer {config.LLM_API_KEY}"} if config.LLM_API_KEY else {}
    url = config.LLM_BASE_URL.rstrip("/") + "/chat/completions"
    try:
        # Shared, so the connection to the model server stays open between messages.
        r = await net.client("llm", timeout=config.LLM_TIMEOUT).post(url, json=payload, headers=headers)
    except httpx.HTTPError as e:
        raise LLMError(f"can't reach the AI model at {config.LLM_BASE_URL} ({e.__class__.__name__})") from e
    if use_schema and r.status_code in (400, 422, 501) and re.search(r"response_format|schema", r.text, re.I):
        # An older or simpler server that doesn't take a schema: ask for plain JSON instead, now and from now on.
        log.info("The AI server didn't accept a JSON schema (%s); using plain JSON mode", r.status_code)
        _schema_supported = False
        return await _chat(messages, json_mode=True, max_tokens=max_tokens)
    if r.status_code >= 400:
        raise LLMError(f"AI model server returned {r.status_code}: {r.text[:300]}")
    try:
        content = r.json()["choices"][0]["message"].get("content") or ""
    except (KeyError, IndexError, ValueError) as e:
        raise LLMError("unexpected response from the AI model server") from e
    return re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()


def _extract_json(text: str) -> dict:
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise LLMError("the AI model didn't return JSON")
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError as e:
        raise LLMError("the AI model returned malformed JSON") from e


def _num(v, default=None):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def normalize(data: dict, default_unit: str) -> dict:
    intent = data.get("intent") if data.get("intent") in INTENTS else "other"
    meal = data.get("meal") if data.get("meal") in MEALS else None
    items = []
    for it in data.get("items") or []:
        if not isinstance(it, dict) or not (it.get("name") or it.get("search")):
            continue
        grams = _num(it.get("grams"), 100) or 100
        est = it.get("estimate") if isinstance(it.get("estimate"), dict) else {}
        items.append({
            "name": str(it.get("name") or it.get("search")).strip()[:120],
            "search": str(it.get("search") or it.get("name")).strip()[:120],
            "branded": bool(it.get("branded")),
            "brand": (str(it["brand"]).strip()[:60] or None) if it.get("brand") else None,
            "quantity": str(it.get("quantity") or "").strip()[:60] or None,
            "grams": max(1.0, min(grams, 5000.0)),
            "estimate": {k: _num(est.get(k), 0) for k in ("kcal", "protein", "carbs", "fat")},
            "kcal": kcal if (kcal := _num(it.get("kcal"))) and 0 < kcal <= 10000 else None,
        })
    water_ml = _water_ml(data.get("water"))
    # A small model sometimes lists plain water as a food anyway: count it as water instead.
    for it in [i for i in items if _PLAIN_WATER.match(i["name"].lower()) or _PLAIN_WATER.match(i["search"].lower())]:
        items.remove(it)
        water_ml = (water_ml or 0) + it["grams"]
    if intent == "log_food" and not items:
        intent = "log_water" if water_ml else "other"
    if intent == "log_water" and not water_ml:
        intent = "other"
    if intent not in ("log_food", "log_water"):
        water_ml = None

    weight = None
    w = data.get("weight")
    if isinstance(w, dict) and _num(w.get("value")):
        weight = {"value": _num(w["value"]), "unit": w.get("unit") if w.get("unit") in ("lb", "kg") else default_unit}
    if intent == "log_weight" and not weight:
        intent = "other"

    edit = None
    if intent == "edit":
        e = data.get("edit") if isinstance(data.get("edit"), dict) else {}
        g = _num(e.get("grams"))
        edit = {
            "item": str(e["item"]).strip()[:120] if e.get("item") else None,
            "grams": max(1.0, min(g, 5000.0)) if g and g > 0 else None,
            "quantity": str(e["quantity"]).strip()[:60] if e.get("quantity") else None,
            "meal": e.get("meal") if e.get("meal") in MEALS else meal,
            "remove": bool(e.get("remove")),
        }
        if not (edit["grams"] or edit["meal"] or edit["remove"]):
            intent, edit = "other", None

    repeat = None
    rp = data.get("repeat")
    if intent == "repeat_meal":
        rp = rp if isinstance(rp, dict) else {}
        repeat = {
            "from_day_offset": int(_num(rp.get("from_day_offset"), -1)),
            "meal": rp.get("meal") if rp.get("meal") in MEALS else meal,
        }

    return {
        "intent": intent,
        "day_offset": max(-30, min(0, int(_num(data.get("day_offset"), 0)))),
        "meal": meal,
        "items": items,
        "water_ml": water_ml,
        "weight": weight,
        "repeat": repeat,
        "edit": edit,
    }


_PLAIN_WATER = re.compile(r"^(?:an? )?(?:(?:glass|bottle|cup)s? of )?(?:plain |tap |bottled |sparkling |still |"
                          r"mineral |filtered |cold |ice |iced |fresh )*water$")


def _water_ml(w) -> float | None:
    if not isinstance(w, dict):
        return None
    amount = _num(w.get("amount"), 1)
    unit = str(w.get("unit") or "glass").lower().rstrip("s").replace("fl oz", "oz").replace("ounce", "oz")
    unit = {"liter": "l", "litre": "l", "milliliter": "ml", "millilitre": "ml", "glasse": "glass"}.get(unit, unit)
    ml = (amount or 0) * WATER_ML.get(unit, WATER_ML["glass"])
    return round(ml, 1) if 0 < ml <= 10000 else None


def _compact(obj) -> str:
    return json.dumps(obj, separators=(",", ":"))


def recent_line(recent: list[dict] | None) -> str:
    """What was just logged, for corrections like "make that 3 eggs"."""
    if not recent:
        return ""
    parts = [f"{e['name']}, {e.get('quantity') or '1'}, {e['grams']:g} {'kcal' if e.get('source') == 'manual' else 'g'}"
             for e in recent[:8]]
    return "(just logged: " + "; ".join(parts) + ") "


async def parse(text: str, now: datetime, default_unit: str = "lb", recent: list[dict] | None = None) -> dict:
    quick = quick_parse(text)
    if quick:
        return normalize(quick, default_unit)
    if known := stated.split(text):
        # Foods with their calories given need no AI; only what else was said ("and a banana") goes to it.
        reply, rest = known
        p = normalize(reply, default_unit)
        if not rest:
            return p
        more = await parse(rest, now, default_unit)
        if more["intent"] in ("log_food", "log_water", "other"):
            return {**p, "items": p["items"] + more["items"], "water_ml": more["water_ml"],
                    "meal": p["meal"] or more["meal"]}
    if config.LLM_BASE_URL == "mock":
        return normalize(mock_parse(text, default_unit, recent), default_unit)
    messages = [{"role": "system", "content": SYSTEM.format(unit=default_unit)}]
    for user, assistant in FEWSHOT:
        messages.append({"role": "user", "content": f"[{EXAMPLE_TIME}] {user}"})
        messages.append({"role": "assistant", "content": _compact(assistant)})
    messages.append({"role": "user", "content": f"[{now.strftime('%A %Y-%m-%d %H:%M')}] {recent_line(recent)}{text}"})
    reply = await _chat(messages, schema=PARSE_SCHEMA, max_tokens=PARSE_MAX_TOKENS)
    return normalize(_extract_json(reply), default_unit)


async def warm_up(default_unit: str = "lb") -> None:
    """Load the model and fill its prompt cache at startup, so the first real message is fast too."""
    if config.LLM_BASE_URL == "mock":
        return
    try:
        await parse("same lunch as yesterday", datetime.now(), default_unit)
        log.info("AI model warmed up")
    except Exception as e:  # not fatal: the model may still be downloading
        log.info("AI warm-up skipped: %s", e)


# ---------- instant answers that don't need the model ----------

_CAL = r"(?:calories|calorie|cals?|kcals?|kilocalories)"
# Words allowed around a bare calorie amount. Anything else ("240 calories of chicken") goes to the model.
_CAL_FILLER = {"log", "add", "record", "track", "enter", "put", "down", "quick", "please", "i", "had", "ate", "eat",
               "just", "me", "an", "a", "another", "extra", "more", "for", "to", "at", "my", "as", "in", "the",
               "of", "food", "today", "yesterday", "this", "morning", "afternoon", "evening", "tonight",
               "breakfast", "lunch", "dinner", "snack", "snacks", "about", "around", "roughly", "approximately"}


_WATER_UNIT = (r"(fl\.? ?oz|oz|ounces?|ml|millilit(?:er|re)s?|l|lit(?:er|re)s?|cups?|glass(?:es)?|bottles?|"
               r"gallons?)")
_WATER_NUM = r"(\d{1,5}(?:\.\d+)?|an?|one|two|three|four|five|six|seven|eight|nine|ten|half(?: an?)?|a couple(?: of)?)"
_WORD_AMOUNTS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
                 "eight": 8, "nine": 9, "ten": 10, "half": 0.5, "half a": 0.5, "half an": 0.5,
                 "a couple": 2, "a couple of": 2}
# Words allowed in a water-only message. Anything else ("water and a bagel") goes to the model.
_WATER_FILLER = {"log", "add", "record", "track", "drank", "drink", "drinking", "had", "have", "just", "i", "i've",
                 "ive", "another", "more", "of", "water", "please", "today", "yesterday", "this", "morning",
                 "afternoon", "evening", "tonight", "big", "large", "small", "full", "tall", "me", "my", "for",
                 "the", "some", "plain", "tap", "bottled", "sparkling", "cold", "ice", "iced", "filtered", "fl",
                 "fluid", "with", "lunch", "dinner", "breakfast", "bottle", "bottles", "glass", "glasses", "cup",
                 "cups", "jug", "mug", "tumbler", "can"}


def quick_water(t: str) -> dict | None:
    """'drank 16 oz of water', '2 glasses of water', 'a bottle of water': water only, no model needed."""
    if "water" not in t:
        return None
    m = re.search(rf"\b{_WATER_NUM}?\s*{_WATER_UNIT}\b", t)
    if m and (m.group(1) or m.group(2)):
        amount = _num(m.group(1)) if m.group(1) and m.group(1)[0].isdigit() else _WORD_AMOUNTS.get(m.group(1) or "a", 1)
        unit = m.group(2)
        rest = t[:m.start()] + " " + t[m.end():]
    else:
        amount, unit, rest = 1, "glass", t
    words = re.findall(r"[a-z']+|\d+(?:\.\d+)?", rest)
    if any(w not in _WATER_FILLER and w not in _WORD_AMOUNTS for w in words):
        return None
    return {"intent": "log_water", "day_offset": -1 if "yesterday" in words else 0, "meal": None,
            "water": {"amount": amount, "unit": unit}}


def quick_parse(text: str) -> dict | None:
    """'log 240 calories', '300 kcal for lunch': log the number as-is, no model and no database lookup.
    Water-only messages ('drank 16 oz of water') are handled here too."""
    t = re.sub(r"(\d),(\d{3})\b", r"\1\2", text.lower().strip())  # "1,200" -> "1200"
    water = quick_water(t.rstrip(".!"))
    if water:
        return water
    m = re.search(rf"\b(\d{{1,5}}(?:\.\d+)?)\s*{_CAL}\b", t)
    if not m:
        return None
    rest = re.findall(r"[a-z]+|\d+", t[:m.start()] + " " + t[m.end():])
    if any(w not in _CAL_FILLER for w in rest):
        return None
    kcal = float(m.group(1))
    if not 0 < kcal <= 10000:
        return None
    meal = next((ml for ml in MEALS if ml in rest or ml + "s" in rest), None)
    return {"intent": "log_food", "day_offset": -1 if "yesterday" in rest else 0, "meal": meal,
            "items": [{"name": "Calories", "search": "", "quantity": f"{kcal:g} kcal", "grams": 100,
                       "estimate": {}, "kcal": kcal}]}


async def answer(question: str, context: dict) -> str:
    if config.LLM_BASE_URL == "mock":
        t, g = context["today"]["totals"], context["goals"]
        return (f"Today: {t['kcal']:.0f} of {g['kcal']:.0f} kcal, {t['protein']:.0f} of {g['protein']:.0f} g protein. "
                "(Mock mode: connect a real model for proper answers.)")
    messages = [
        {"role": "system", "content": (
            "You are the assistant inside a personal calorie and weight tracker. Answer the user's question "
            "in one to three short sentences of plain text, no markdown, using only the data below. "
            "Round numbers sensibly. Be direct and encouraging, never preachy.\n\nDATA:\n"
            + _compact(context))},
        {"role": "user", "content": question},
    ]
    return (await _chat(messages, max_tokens=ANSWER_MAX_TOKENS)) or "Sorry, I couldn't come up with an answer."


# ---------- mock mode: rough rule-based parsing so the app can be tried without a model ----------

_WORD_NUMS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "half": 0.5, "some": 1}


def mock_parse(text: str, unit: str, recent: list[dict] | None = None) -> dict:
    t = text.lower().strip()
    base = {"intent": "other", "day_offset": -1 if "yesterday" in t else 0, "meal": None,
            "items": [], "weight": None, "repeat": None}
    if recent:
        edit = {"item": None, "grams": None, "meal": None, "remove": False}
        m = re.match(r"^(?:actually )?(?:move|put) (?:it|that|them|those) (?:to|in|into) (\w+)", t)
        if m and m.group(1).rstrip("s") in MEALS:
            return {**base, "intent": "edit", "edit": {**edit, "meal": m.group(1).rstrip("s")}}
        m = re.match(r"^(?:remove|delete) (?:the )?(.+)$", t)
        if m:
            return {**base, "intent": "edit", "edit": {**edit, "item": m.group(1), "remove": True}}
        m = re.match(r"^(?:actually )?make (?:that|it) (\d+(?:\.\d+)?)\s*(g|grams)?\s*(.*)$", t)
        if m:
            target = next((e for e in recent if m.group(3) and m.group(3)[:4] in e["name"].lower()), recent[0])
            n = float(m.group(1))
            old_n = _num((target.get("quantity") or "1").split()[0], 1) or 1
            grams = n if m.group(2) else target["grams"] * n / old_n
            return {**base, "intent": "edit", "edit": {**edit, "item": target["name"], "grams": grams,
                                                       "quantity": None if m.group(2) else m.group(1)}}
    for m in MEALS:
        if m in t:
            base["meal"] = m
    w = re.search(r"\b(?:weigh(?:ed)?(?: in)?(?: at)?|weight(?: is)?)\D{0,10}(\d{2,3}(?:\.\d)?)\s*(kg|kgs|kilos|lb|lbs|pounds)?", t)
    if w:
        u = "kg" if (w.group(2) or "").startswith("k") else ("lb" if w.group(2) else unit)
        return {**base, "intent": "log_weight", "weight": {"value": float(w.group(1)), "unit": u}}
    if t.endswith("?") or re.match(r"^(how|what|am i|did i|when|why|should)\b", t):
        return {**base, "intent": "question"}
    if "same" in t or "usual" in t:
        return {**base, "intent": "repeat_meal", "day_offset": 0,
                "repeat": {"from_day_offset": -1, "meal": base["meal"]}}
    t = re.sub(r"\b(i|had|ate|have|for|breakfast|lunch|dinner|snack|yesterday|today|just|this morning)\b", " ", t)
    items = []
    for part in re.split(r",|\band\b|\bwith\b|&|\+", t):
        part = part.strip(" .")
        if not part:
            continue
        m = re.match(r"^(\d+(?:\.\d+)?|a|an|one|two|three|four|five|half|some)\s+(.*)$", part)
        qty = 1.0
        if m:
            qty = float(m.group(1)) if m.group(1)[0].isdigit() else _WORD_NUMS[m.group(1)]
            part = m.group(2)
        part = re.sub(r"^(slices?|cups?|pieces?|bowls?|cans?|glass(?:es)?|of)\s+", "", part).strip()
        part = re.sub(r"^of\s+", "", part)
        if part:
            items.append({"name": part.capitalize(), "search": part, "quantity": f"{qty:g}",
                          "grams": 100 * qty, "branded": False, "brand": None, "estimate": {}})
    if items:
        return {**base, "intent": "log_food", "items": items}
    return base
