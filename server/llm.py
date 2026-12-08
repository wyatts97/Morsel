"""The small AI. It does two jobs:

1. parse(): turn a message into structured JSON (what was eaten and roughly how many grams, a weigh-in,
   a "same as yesterday", or a question).
2. answer(): answer a question in a sentence or two, given your logged data.

It talks to any OpenAI-compatible /chat/completions endpoint (Ollama by default).
"""
import json
import logging
import re
from datetime import datetime

import httpx

from . import config

log = logging.getLogger("morsel.llm")

MEALS = ("breakfast", "lunch", "dinner", "snack")
INTENTS = ("log_food", "log_weight", "repeat_meal", "question", "other")


class LLMError(Exception):
    pass


# The system prompt and examples never change between requests, so Ollama keeps them in its prompt cache and
# only has to read the new message each time. Anything that varies (like the time) goes in the last message.
SYSTEM = """You turn messages sent to a personal food and weight tracker into JSON. Reply with compact JSON only.
Each message starts with the user's local time in brackets.

Schema:
{{
  "intent": "log_food" | "log_weight" | "repeat_meal" | "question" | "other",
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
  "weight": {{"value": 0, "unit": "lb" | "kg"}} | null,     // only for log_weight
  "repeat": {{"from_day_offset": -1, "meal": "lunch" | null}} | null   // only for repeat_meal
}}

Rules:
- Split meals into separate foods. Keep condiments and drinks as their own items when they matter.
- "search" should read like a database entry: main food first, then form/preparation, e.g.
  "egg whole cooked scrambled", "bread sourdough", "rice white cooked", "chicken breast grilled".
- Estimate grams from typical portions when no amount is given (1 large egg = 50 g, 1 slice bread = 35 g,
  1 cup cooked rice = 160 g, 1 tbsp butter = 14 g, 1 can soda = 355 g, a banana = 118 g).
- Set meal only if the user says it or it is obvious; otherwise null.
- If the user says how many calories something had, put that number in "kcal". If they give only a calorie
  amount and no food ("log 240 calories"), use one item named "Calories" with search "" and that kcal.
- If no unit is given for a weigh-in, use "{unit}".
- "same as yesterday", "my usual breakfast" and similar are repeat_meal.
- Anything asking for information ("how much protein left", "how am I doing") is a question.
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
    ("weighed in at 182.4 this morning", {
        "intent": "log_weight", "day_offset": 0, "meal": None, "weight": {"value": 182.4, "unit": "lb"}}),
    ("same lunch as yesterday", {
        "intent": "repeat_meal", "day_offset": 0, "meal": "lunch", "repeat": {"from_day_offset": -1, "meal": "lunch"}}),
    ("how much protein do i have left?", {
        "intent": "question", "day_offset": 0, "meal": None}),
]

# Fixed time for the examples, so the cached prompt prefix is identical on every request.
EXAMPLE_TIME = "Monday 2026-01-05 08:10"


async def _chat(messages: list[dict], json_mode: bool) -> str:
    payload = {"model": config.LLM_MODEL, "messages": messages, "temperature": 0.1, "stream": False}
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    payload.update(config.LLM_EXTRA_BODY)
    headers = {"Authorization": f"Bearer {config.LLM_API_KEY}"} if config.LLM_API_KEY else {}
    url = config.LLM_BASE_URL.rstrip("/") + "/chat/completions"
    try:
        async with httpx.AsyncClient(timeout=config.LLM_TIMEOUT) as client:
            r = await client.post(url, json=payload, headers=headers)
    except httpx.HTTPError as e:
        raise LLMError(f"can't reach the AI model at {config.LLM_BASE_URL} ({e.__class__.__name__})") from e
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
    if intent == "log_food" and not items:
        intent = "other"

    weight = None
    w = data.get("weight")
    if isinstance(w, dict) and _num(w.get("value")):
        weight = {"value": _num(w["value"]), "unit": w.get("unit") if w.get("unit") in ("lb", "kg") else default_unit}
    if intent == "log_weight" and not weight:
        intent = "other"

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
        "weight": weight,
        "repeat": repeat,
    }


def _compact(obj) -> str:
    return json.dumps(obj, separators=(",", ":"))


async def parse(text: str, now: datetime, default_unit: str = "lb") -> dict:
    quick = quick_parse(text)
    if quick:
        return normalize(quick, default_unit)
    if config.LLM_BASE_URL == "mock":
        return normalize(mock_parse(text, default_unit), default_unit)
    messages = [{"role": "system", "content": SYSTEM.format(unit=default_unit)}]
    for user, assistant in FEWSHOT:
        messages.append({"role": "user", "content": f"[{EXAMPLE_TIME}] {user}"})
        messages.append({"role": "assistant", "content": _compact(assistant)})
    messages.append({"role": "user", "content": f"[{now.strftime('%A %Y-%m-%d %H:%M')}] {text}"})
    return normalize(_extract_json(await _chat(messages, json_mode=True)), default_unit)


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


def quick_parse(text: str) -> dict | None:
    """'log 240 calories', '300 kcal for lunch': log the number as-is, no model and no database lookup."""
    t = re.sub(r"(\d),(\d{3})\b", r"\1\2", text.lower().strip())  # "1,200" -> "1200"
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
    return (await _chat(messages, json_mode=False)) or "Sorry, I couldn't come up with an answer."


# ---------- mock mode: rough rule-based parsing so the app can be tried without a model ----------

_WORD_NUMS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "half": 0.5, "some": 1}


def mock_parse(text: str, unit: str) -> dict:
    t = text.lower().strip()
    base = {"intent": "other", "day_offset": -1 if "yesterday" in t else 0, "meal": None,
            "items": [], "weight": None, "repeat": None}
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
