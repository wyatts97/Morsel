"""Nutrition lookup: USDA FoodData Central for generic foods, Open Food Facts for branded ones.

All values are normalized to per-100 g: kcal, protein/carbs/fat/fiber/sugar in grams, sodium in mg.
The AI only estimates *how much* was eaten; the numbers come from these databases. If nothing matches,
the AI's own rough estimate is used and the item is flagged as an estimate.
"""
import asyncio
import logging
import re

import httpx

from . import config, db
from .db import NUTRIENTS

log = logging.getLogger("morsel.foods")

USER_AGENT = "Morsel/0.1 (self-hosted personal food tracker)"
USDA_URL = "https://api.nal.usda.gov/fdc/v1/foods/search"
OFF_SEARCH_URL = "https://search.openfoodfacts.org/search"
OFF_URL = "https://world.openfoodfacts.org/cgi/search.pl"  # legacy fallback

GENERIC_TYPES = ["Foundation", "SR Legacy", "Survey (FNDDS)"]

# FoodData Central nutrient ids -> our keys. 1008 is "Energy (kcal)"; Foundation foods
# sometimes only carry the Atwater energy values (2047/2048).
USDA_NUTRIENTS = {
    1008: "kcal", 2047: "kcal", 2048: "kcal",
    1003: "protein", 1005: "carbs", 1004: "fat",
    1079: "fiber", 2000: "sugar", 1063: "sugar", 1093: "sodium",
}
PREFERRED_IDS = {1008, 2000}

STOPWORDS = {"of", "with", "and", "the", "a", "an", "in", "or", "ns", "nfs", "as", "to", "usda", "commodity",
             "food", "includes", "prepared", "ready"}


def _tokens(text: str) -> list[str]:
    out = []
    for t in re.findall(r"[a-z0-9]+", (text or "").lower()):
        if t in STOPWORDS:
            continue
        if len(t) > 4 and t.endswith("oes"):
            t = t[:-2]
        elif len(t) > 4 and t.endswith("ies"):
            t = t[:-3] + "y"
        elif len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
            t = t[:-1]
        if len(t) > 5 and t.endswith("ed"):
            t = t[:-2]
        out.append(t)
    return out


# Words that describe the plain, default form of a food. They shouldn't count against a match,
# so "Eggs, Grade A, Large, egg whole" beats "Egg, Benedict" for "eggs".
NEUTRAL = {"whole", "raw", "cook", "fresh", "plain", "regular", "large", "medium", "grade", "salt", "stick",
           "boil", "commercially", "enrich", "unenrich", "prepar", "made", "home", "unsalt", "drain", "solid"}


def _score(query: str, cand: dict) -> float:
    q = set(_tokens(query))
    name = _tokens(f"{cand.get('brand') or ''} {cand['name']}")
    if not q or not name:
        return -1
    hit = len(q & set(name)) / len(q)
    extra = len(set(name) - q - NEUTRAL)
    first_word_bonus = 1.0 if name and name[0] in q else 0
    type_bonus = {"SR Legacy": 0.6, "Foundation": 0.5, "Survey (FNDDS)": 0.4}.get(cand.get("dtype"), 0)
    return hit * 10 - extra * 0.5 + first_word_bonus + type_bonus


def _num(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _tidy(name: str) -> str:
    name = (name or "").strip()
    return name.title() if name.isupper() else name


async def usda_search(client: httpx.AsyncClient, query: str, data_types: list[str]) -> list[dict]:
    key = f"usda|{','.join(data_types)}|{query.lower()}"
    cached = db.cache_get(key)
    if cached is not None:
        return cached
    r = await client.post(USDA_URL, params={"api_key": config.USDA_API_KEY},
                          json={"query": query, "dataType": data_types, "pageSize": 15})
    r.raise_for_status()
    out = []
    for f in r.json().get("foods", []):
        per: dict[str, float] = {}
        for n in f.get("foodNutrients", []):
            nid, val = n.get("nutrientId"), _num(n.get("value"))
            k = USDA_NUTRIENTS.get(nid)
            if not k or val is None:
                continue
            if k == "kcal" and (n.get("unitName") or "").upper() != "KCAL":
                continue
            if k not in per or nid in PREFERRED_IDS:
                per[k] = val
        if "kcal" not in per:
            continue
        for k in NUTRIENTS:
            per.setdefault(k, 0.0)
        out.append({
            "source": "usda", "id": str(f.get("fdcId")), "name": _tidy(f.get("description", "")),
            "brand": _tidy(f.get("brandName") or f.get("brandOwner") or "") or None,
            "dtype": f.get("dataType"), "per100": per,
        })
    db.cache_put(key, out)
    return out


async def off_search(client: httpx.AsyncClient, query: str) -> list[dict]:
    key = f"off|{query.lower()}"
    cached = db.cache_get(key)
    if cached is not None:
        return cached
    fields = "code,product_name,brands,nutriments"
    try:
        r = await client.get(OFF_SEARCH_URL, headers={"User-Agent": USER_AGENT}, timeout=8,
                             params={"q": query, "page_size": 15, "fields": fields})
        r.raise_for_status()
        products = r.json().get("hits", [])
    except (httpx.HTTPError, ValueError) as e:
        log.info("Open Food Facts search service failed (%s); trying the legacy endpoint", e)
        r = await client.get(OFF_URL, headers={"User-Agent": USER_AGENT}, timeout=10, params={
            "search_terms": query, "search_simple": 1, "action": "process", "json": 1, "page_size": 15,
            "fields": fields,
        })
        r.raise_for_status()
        products = r.json().get("products", [])
    out = []
    for p in products:
        n = p.get("nutriments") or {}
        kcal = _num(n.get("energy-kcal_100g"))
        if kcal is None and _num(n.get("energy_100g")) is not None:
            kcal = _num(n.get("energy_100g")) / 4.184
        if kcal is None or not p.get("product_name"):
            continue
        sodium = _num(n.get("sodium_100g"))
        per = {
            "kcal": round(kcal, 1),
            "protein": _num(n.get("proteins_100g")) or 0.0,
            "carbs": _num(n.get("carbohydrates_100g")) or 0.0,
            "fat": _num(n.get("fat_100g")) or 0.0,
            "fiber": _num(n.get("fiber_100g")) or 0.0,
            "sugar": _num(n.get("sugars_100g")) or 0.0,
            "sodium": round(sodium * 1000, 1) if sodium is not None else 0.0,
        }
        brands = p.get("brands") or ""
        brand = (brands[0] if isinstance(brands, list) and brands else str(brands).split(",")[0]).strip()
        brand = re.sub(r"^[a-z]{2}:", "", brand) or None  # search service returns tags like "xx:Chobani"
        out.append({"source": "off", "id": str(p.get("code")), "name": p["product_name"].strip(),
                    "brand": brand, "dtype": "Branded", "per100": per})
    db.cache_put(key, out)
    return out


async def _safe(coro, label: str) -> list[dict]:
    try:
        return await coro
    except Exception as e:  # network errors, rate limits, bad JSON: fall through to the next source
        log.warning("%s lookup failed: %s", label, e)
        return []


# An item that is only a calorie number, with no food to look up ("log 240 calories").
CALORIE_ONLY = {"calory", "calorie", "kcal", "cal", "quick", "add", "extra", "unknown", "misc"}


def manual_item(item: dict, kcal: float) -> dict:
    """Log the user's own calorie number. Stored as 1 kcal per gram, so the amount field *is* the calories."""
    per100 = {k: 0.0 for k in NUTRIENTS}
    per100["kcal"] = 100.0
    return {
        "name": item.get("name") or "Calories",
        "quantity": item.get("quantity") or f"{kcal:g} kcal",
        "grams": round(kcal, 1),
        "source": "manual",
        "source_id": None,
        "matched_name": "Calories you entered",
        "per100": per100,
        "nutrients": db.scale(per100, kcal),
        "estimated": False,
        "warn": False,
        "candidates": [],
    }


# ---------- remembered matches ----------
# When you log a food, the database match you kept (and the amount, for the same quantity) is remembered under
# the food's name and search words. Next time the same food comes up it is used straight away, with no lookup.

def pref_keys(lookup: dict) -> list[str]:
    brand = lookup.get("brand") or ""
    keys = []
    for text in (f"{brand} {lookup.get('name') or ''}", f"{brand} {lookup.get('search') or ''}"):
        toks = sorted(set(_tokens(text)))
        key = "pref|" + " ".join(toks)
        if toks and key not in keys:
            keys.append(key)
    return keys


def _same_quantity(a, b) -> bool:
    norm = lambda q: " ".join(str(q or "").lower().split())
    return norm(a) == norm(b)


def remember(uid: int, lookup: dict, item: dict) -> None:
    """Called when items are logged: remember the match kept for this food."""
    if item.get("source") not in ("usda", "off") or not item.get("source_id"):
        return
    data = {
        "match": {"source": item["source"], "id": item["source_id"], "name": item.get("matched_name") or item["name"],
                  "brand": None, "per100": item["per100"]},
        "quantity": item.get("quantity"),
        "grams": item.get("grams"),
    }
    for key in pref_keys(lookup):
        db.pref_put(uid, key, data)


def _cached_candidates(query: str, scoring_query: str, branded: bool) -> list[dict]:
    """Earlier lookup results for this food, from the local cache only (no network)."""
    keys = [f"usda|{','.join(GENERIC_TYPES)}|{query.lower()}", f"off|{query.lower()}"]
    if branded:
        keys = [f"off|{scoring_query.lower()}", f"usda|Branded|{scoring_query.lower()}"] + keys
    out = []
    for k in keys:
        out += db.cache_get(k) or []
    return out


async def resolve_item(client: httpx.AsyncClient, uid: int, item: dict) -> dict:
    """Turn one parsed item into a draft row with per-100 g nutrition and alternative matches."""
    query = (item.get("search") or "").strip()
    brand = (item.get("brand") or "").strip()
    user_kcal = _num(item.get("kcal"))

    # A bare calorie amount: log exactly that number, no lookup.
    if user_kcal and set(_tokens(f"{query} {item.get('name') or ''}")) <= CALORIE_ONLY:
        return manual_item(item, user_kcal)

    query = query or (item.get("name") or "").strip()
    scoring_query = f"{brand} {query}".strip()
    lookup = {"name": item.get("name"), "search": query, "brand": brand or None}
    cands: list[dict] = []

    pref = next((p for k in pref_keys(lookup) if (p := db.pref_get(uid, k))), None)
    if pref:
        return _from_pref(item, lookup, pref, query, scoring_query, user_kcal)

    if item.get("branded"):
        # Ask both branded sources at once instead of waiting on one before trying the other.
        off, usda_branded = await asyncio.gather(
            _safe(off_search(client, scoring_query), "Open Food Facts"),
            _safe(usda_search(client, scoring_query, ["Branded"]), "USDA branded"),
        )
        cands = off or usda_branded
    if not cands:
        cands = await _safe(usda_search(client, query, GENERIC_TYPES), "USDA")
    if not cands:
        cands = await _safe(off_search(client, query), "Open Food Facts")

    ranked = sorted(cands, key=lambda c: -_score(scoring_query, c))[:6]
    estimate = item.get("estimate") or {}
    grams = float(item.get("grams") or 100)

    if ranked:
        best = ranked[0]
        per100 = best["per100"]
        source, source_id, matched = best["source"], best["id"], best["name"] + (f" · {best['brand']}" if best.get("brand") else "")
        est_kcal = _num(estimate.get("kcal"))
        # Flag matches that disagree wildly with what the AI expected, so the confirm card can say "check this".
        warn = bool(est_kcal and per100.get("kcal") and not (0.4 <= per100["kcal"] / est_kcal <= 2.5))
        estimated = False
    else:
        per100 = {k: _num(estimate.get(k)) or 0.0 for k in NUTRIENTS}
        source, source_id, matched = "estimate", None, "AI estimate (no database match)"
        warn = not per100.get("kcal")
        estimated = True

    # The user said how many calories it was: keep the matched food for its protein/carbs/fat,
    # and set the amount so the calories come out at their number.
    if user_kcal:
        if not per100.get("kcal"):
            return manual_item(item, user_kcal)
        grams = max(1.0, min(user_kcal * 100 / per100["kcal"], 5000.0))
        warn = False

    return {
        "name": item.get("name") or query,
        "quantity": item.get("quantity"),
        "grams": round(grams, 1),
        "source": source,
        "source_id": source_id,
        "matched_name": matched,
        "per100": per100,
        "nutrients": db.scale(per100, grams),
        "estimated": estimated,
        "warn": warn,
        "candidates": [{k: c[k] for k in ("source", "id", "name", "brand", "per100")} for c in ranked],
        "lookup": lookup,
        "remembered": False,
    }


def _from_pref(item: dict, lookup: dict, pref: dict, query: str, scoring_query: str, user_kcal) -> dict:
    match = pref["match"]
    others = [c for c in _cached_candidates(query, scoring_query, bool(item.get("branded")))
              if (c["source"], c["id"]) != (match["source"], match["id"])]
    ranked = [match] + sorted(others, key=lambda c: -_score(scoring_query, c))[:5]
    per100 = match["per100"]
    grams = float(item.get("grams") or 100)
    if pref.get("grams") and _same_quantity(pref.get("quantity"), item.get("quantity")):
        grams = float(pref["grams"])
    if user_kcal and per100.get("kcal"):
        grams = max(1.0, min(user_kcal * 100 / per100["kcal"], 5000.0))
    return {
        "name": item.get("name") or query,
        "quantity": item.get("quantity"),
        "grams": round(grams, 1),
        "source": match["source"],
        "source_id": match["id"],
        "matched_name": match["name"],
        "per100": per100,
        "nutrients": db.scale(per100, grams),
        "estimated": False,
        "warn": False,
        "candidates": [{k: c.get(k) for k in ("source", "id", "name", "brand", "per100")} for c in ranked],
        "lookup": lookup,
        "remembered": True,
    }


async def resolve_items(uid: int, items: list[dict]) -> list[dict]:
    async with httpx.AsyncClient(timeout=12) as client:
        return list(await asyncio.gather(*(resolve_item(client, uid, it) for it in items)))


async def search(query: str) -> list[dict]:
    """Free-text search across both databases (used when you swap a match by hand)."""
    async with httpx.AsyncClient(timeout=20) as client:
        usda, off = await asyncio.gather(
            _safe(usda_search(client, query, GENERIC_TYPES), "USDA"),
            _safe(off_search(client, query), "Open Food Facts"),
        )
    ranked = sorted(usda + off, key=lambda c: -_score(query, c))[:15]
    return [{k: c[k] for k in ("source", "id", "name", "brand", "per100")} for c in ranked]
