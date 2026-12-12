"""Nutrition lookup: USDA FoodData Central for generic foods, Open Food Facts for branded ones.

All values are normalized to per-100 g: kcal, protein/carbs/fat/fiber/sugar in grams, sodium in mg.
The AI only estimates *how much* was eaten; the numbers come from these databases. If nothing matches,
the AI's own rough estimate is used and the item is flagged as an estimate.

Calories you give yourself are never recalculated: a database match then only fills in protein, carbs and fat.
"""
import asyncio
import logging
import re

import httpx

from . import config, db, net
from .db import NUTRIENTS

log = logging.getLogger("morsel.foods")

USER_AGENT = "Morsel/0.1 (self-hosted personal food tracker)"
USDA_URL = "https://api.nal.usda.gov/fdc/v1/foods/search"
OFF_SEARCH_URL = "https://search.openfoodfacts.org/search"
OFF_URL = "https://world.openfoodfacts.org/cgi/search.pl"  # legacy fallback
OFF_PRODUCT_URL = "https://world.openfoodfacts.org/api/v2/product/{code}"


def http() -> httpx.AsyncClient:
    """One client for every nutrition lookup, so its connections stay open between messages."""
    return net.client("foods", timeout=15, headers={"User-Agent": USER_AGENT})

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
    out = [food for f in r.json().get("foods", []) if (food := _usda_food(f))]
    db.cache_put(key, out)
    return out


def _usda_food(f: dict) -> dict | None:
    """One FoodData Central search result, per 100 g. Branded foods also carry their UPC and serving size."""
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
        return None
    for k in NUTRIENTS:
        per.setdefault(k, 0.0)
    food = {
        "source": "usda", "id": str(f.get("fdcId")), "name": _tidy(f.get("description", "")),
        "brand": _tidy(f.get("brandName") or f.get("brandOwner") or "") or None,
        "dtype": f.get("dataType"), "per100": per,
    }
    if f.get("gtinUpc"):
        food["gtin"] = str(f["gtinUpc"])
    size, unit = _num(f.get("servingSize")), (f.get("servingSizeUnit") or "").lower()
    if size and unit in ("g", "grm", "ml", "mlt"):
        # Drinks are given in ml; at about 1 g per ml that is close enough for an amount to start from.
        short = "ml" if unit.startswith("m") else "g"
        household = (f.get("householdServingFullText") or "").strip()
        food["serving_g"] = size
        food["serving_label"] = f"{household} ({size:g} {short})" if household else f"1 serving ({size:g} {short})"
    return food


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
    out = [food for p in products if (food := _off_product(p))]
    db.cache_put(key, out)
    return out


def _off_product(p: dict) -> dict | None:
    """One Open Food Facts product, per 100 g, with its serving size when the label gives one."""
    n = p.get("nutriments") or {}
    name = (p.get("product_name") or p.get("product_name_en") or "").strip()
    kcal = _num(n.get("energy-kcal_100g"))
    if kcal is None and _num(n.get("energy_100g")) is not None:
        kcal = _num(n.get("energy_100g")) / 4.184
    if kcal is None or not name:
        return None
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
    food = {"source": "off", "id": str(p.get("code")), "name": name, "brand": brand, "dtype": "Branded", "per100": per}
    serving = _num(p.get("serving_quantity"))
    if serving and 0 < serving <= 5000:
        label = (p.get("serving_size") or "").strip()
        food["serving_g"] = serving
        food["serving_label"] = label if label and any(ch.isdigit() for ch in label) else f"1 serving ({serving:g} g)"
    return food


async def _safe(coro, label: str) -> list[dict]:
    try:
        return await coro
    except Exception as e:  # network errors, rate limits, bad JSON: fall through to the next source
        log.warning("%s lookup failed: %s", label, e)
        return []


# An item that is only a calorie number, with no food to look up ("log 240 calories").
CALORIE_ONLY = {"calory", "calorie", "kcal", "cal", "quick", "add", "extra", "unknown", "misc"}


# Below this many kcal per 100 g (black coffee, broth) a match says nothing about where the calories came from.
MIN_MACRO_KCAL = 10
# How long a food with known calories waits for its protein, carbs and fat before doing without them.
MACRO_WAIT = 2.0


def _per_100_kcal(match: dict) -> dict | None:
    """A database match as a source of macros only: its nutrients per 100 kcal, for use in manual_item()."""
    kcal = match["per100"].get("kcal") or 0
    if kcal < MIN_MACRO_KCAL:
        return None
    per = {k: round(float(match["per100"].get(k) or 0) * 100 / kcal, 3) for k in NUTRIENTS}
    return {"source": "manual", "id": match["id"], "name": match["name"], "brand": match.get("brand"),
            "per100": {**per, "kcal": 100.0}}


def manual_item(item: dict, kcal: float, matches: list[dict] | None = None) -> dict:
    """Log the user's own calorie number. Stored as 1 kcal per gram, so the amount field *is* the calories.

    `matches` (best first) can fill in protein, carbs and fat. Switching between them never changes the calories.
    """
    candidates = [c for m in matches or [] if (c := _per_100_kcal(m))]
    best = candidates[0] if candidates else None
    per100 = best["per100"] if best else {**{k: 0.0 for k in NUTRIENTS}, "kcal": 100.0}
    brand = f" · {best['brand']}" if best and best.get("brand") else ""
    return {
        "name": item.get("name") or "Calories",
        "quantity": item.get("quantity") or f"{kcal:g} kcal",
        "grams": round(kcal, 1),
        "source": "manual",
        "source_id": best["id"] if best else None,
        "matched_name": f"Macros from {best['name']}{brand}" if best else "Calories you entered",
        "per100": per100,
        "nutrients": db.scale(per100, kcal),
        "estimated": False,
        "warn": False,
        "candidates": candidates,
    }


# ---------- remembered matches ----------
# When you log a food, the database match you kept (and the amount, for the same quantity) is remembered under
# the food's name and search words. Next time the same food comes up it is used straight away, with no lookup.

def pref_keys(lookup: dict) -> list[str]:
    brand = lookup.get("brand") or ""
    keys = [barcode_pref_key(lookup["barcode"])] if lookup.get("barcode") else []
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


async def _find(client: httpx.AsyncClient, item: dict, query: str, scoring_query: str) -> list[dict]:
    """The best database matches for a food, best first."""
    cands: list[dict] = []
    if item.get("branded"):
        # Ask both branded sources at once instead of waiting on one before trying the other. The generic
        # search runs alongside too, so a brand neither knows (a local restaurant, say) costs no second wait.
        # Not with USDA's shared DEMO_KEY, whose small hourly allowance that extra request would eat into.
        lookups = [_safe(off_search(client, scoring_query), "Open Food Facts"),
                   _safe(usda_search(client, scoring_query, ["Branded"]), "USDA branded")]
        if config.USDA_API_KEY != "DEMO_KEY":
            lookups.append(_safe(usda_search(client, query, GENERIC_TYPES), "USDA"))
        cands = next((found for found in await asyncio.gather(*lookups) if found), [])
    if not cands:  # cached by now if it ran above, so no second request
        cands = await _safe(usda_search(client, query, GENERIC_TYPES), "USDA")
    if not cands:
        cands = await _safe(off_search(client, query), "Open Food Facts")
    return sorted(cands, key=lambda c: -_score(scoring_query, c))[:6]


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
    pref = next((p for k in pref_keys(lookup) if (p := db.pref_get(uid, k))), None)

    # The user said how many calories it was: that number is final. A match only supplies protein, carbs and fat,
    # and isn't worth a long wait.
    if user_kcal:
        if pref:
            return manual_item(item, user_kcal, _pref_matches(item, pref, query, scoring_query))
        try:
            ranked = await asyncio.wait_for(_find(client, item, query, scoring_query), MACRO_WAIT)
        except asyncio.TimeoutError:
            log.info("No macros for %r within %g s; logging its calories only", query, MACRO_WAIT)
            ranked = []
        return manual_item(item, user_kcal, ranked)

    if pref:
        return _from_pref(item, lookup, pref, query, scoring_query)

    ranked = await _find(client, item, query, scoring_query)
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


def _pref_matches(item: dict, pref: dict, query: str, scoring_query: str) -> list[dict]:
    """The remembered match, then other options from earlier lookups."""
    match = pref["match"]
    others = [c for c in _cached_candidates(query, scoring_query, bool(item.get("branded")))
              if (c["source"], c["id"]) != (match["source"], match["id"])]
    return [match] + sorted(others, key=lambda c: -_score(scoring_query, c))[:5]


def _from_pref(item: dict, lookup: dict, pref: dict, query: str, scoring_query: str) -> dict:
    ranked = _pref_matches(item, pref, query, scoring_query)
    match = ranked[0]
    per100 = match["per100"]
    grams = float(item.get("grams") or 100)
    if pref.get("grams") and _same_quantity(pref.get("quantity"), item.get("quantity")):
        grams = float(pref["grams"])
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
    client = http()
    return list(await asyncio.gather(*(resolve_item(client, uid, it) for it in items)))


async def search(query: str) -> list[dict]:
    """Free-text search across both databases (used when you swap a match by hand)."""
    client = http()
    usda, off = await asyncio.gather(
        _safe(usda_search(client, query, GENERIC_TYPES), "USDA"),
        _safe(off_search(client, query), "Open Food Facts"),
    )
    ranked = sorted(usda + off, key=lambda c: -_score(query, c))[:15]
    return [{k: c[k] for k in ("source", "id", "name", "brand", "per100")} for c in ranked]


# ---------- barcodes ----------
# A scanned code is looked up in Open Food Facts first (it has most packaged foods, worldwide), then in USDA's
# branded foods (good for US store brands). The product's serving size from its label is the starting amount.

BARCODE_MISS_DAYS = 2  # a code nobody knew yet is asked again after this, in case it has been added since


def _check_digit_ok(code: str) -> bool:
    """GTIN check digit (EAN-8, UPC-A, EAN-13, GTIN-14): weights 3,1,3,1... from the right, before the last digit."""
    body, check = code[:-1], int(code[-1])
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - total % 10) % 10 == check


def upce_to_upca(code: str) -> str | None:
    """Expand an 8-digit UPC-E (the short code on small US packages) to its 12-digit UPC-A."""
    if len(code) != 8 or code[0] not in "01":
        return None
    ns, d, check = code[0], code[1:7], code[7]
    last = d[5]
    if last in "012":
        body = f"{d[0]}{d[1]}{last}0000{d[2]}{d[3]}{d[4]}"
    elif last == "3":
        body = f"{d[0]}{d[1]}{d[2]}00000{d[3]}{d[4]}"
    elif last == "4":
        body = f"{d[0]}{d[1]}{d[2]}{d[3]}00000{d[4]}"
    else:
        body = f"{d[0]}{d[1]}{d[2]}{d[3]}{d[4]}0000{last}"
    upca = ns + body + check
    return upca if _check_digit_ok(upca) else None


def barcode_codes(raw: str) -> list[str]:
    """The codes to look a scanned barcode up by, best first; empty if it isn't a valid product barcode.

    UPC-A (12 digits) is EAN-13 with a leading 0, so both are looked up as 13 digits. An 8-digit code is
    either EAN-8 or UPC-E; whichever reading has a valid check digit is tried.
    """
    code = re.sub(r"\D", "", raw or "")
    if not code.strip("0"):  # all zeros passes the check digit, but is no product
        return []
    if len(code) == 14 and code.startswith("0"):
        code = code[1:]
    if len(code) == 12:
        code = "0" + code
    if len(code) == 13:
        return [code] if _check_digit_ok(code) else []
    if len(code) == 8:
        out = [code] if _check_digit_ok(code) else []
        upca = upce_to_upca(code)
        if upca:
            out.append("0" + upca)
        return out
    return []


def barcode_pref_key(code: str) -> str:
    return f"pref|barcode|{code}"


async def off_barcode(client: httpx.AsyncClient, code: str) -> dict | None:
    r = await client.get(OFF_PRODUCT_URL.format(code=code), timeout=8, params={
        "fields": "code,product_name,product_name_en,brands,nutriments,serving_size,serving_quantity"})
    if r.status_code == 404:
        return None
    r.raise_for_status()
    data = r.json()
    if data.get("status") != 1 or not data.get("product"):
        return None
    product = {**data["product"], "code": data["product"].get("code") or code}
    return _off_product(product)


async def usda_barcode(client: httpx.AsyncClient, code: str) -> dict | None:
    # FoodData Central's search also matches the UPC. Its codes are 12, 13 or 14 digits, so compare them
    # without leading zeros.
    want = code.lstrip("0")
    query = code[1:] if len(code) == 13 and code.startswith("0") else code  # US codes are stored as UPC-A
    for food in await usda_search(client, query, ["Branded"]):
        if food.get("gtin") and food["gtin"].lstrip("0") == want:
            return food
    return None


async def barcode_product(code: str) -> dict | None:
    """The product with this (normalized) barcode, or None if neither database has it. Cached, misses too."""
    key = f"barcode|{code}"
    cached = db.cache_get(key)
    if cached is not None and (cached.get("product") or db.cache_get(key, max_age_days=BARCODE_MISS_DAYS)):
        return cached.get("product")
    client = http()
    product = await _safe_one(off_barcode(client, code), "Open Food Facts barcode")
    if product is None:
        product = await _safe_one(usda_barcode(client, code), "USDA barcode")
    db.cache_put(key, {"product": product})
    return product


async def _safe_one(coro, label: str):
    try:
        return await coro
    except Exception as e:  # network errors, rate limits, bad JSON: try the next source
        log.warning("%s lookup failed: %s", label, e)
        return None


async def resolve_barcode(uid: int, raw: str) -> tuple[str, dict | None]:
    """(the code, a draft row like resolve_item's) for a scanned barcode; the row is None if no one knows it.

    Raises ValueError if it isn't a product barcode.
    """
    codes = barcode_codes(raw)
    if not codes:
        raise ValueError("not a product barcode")
    product = None
    for code in codes:
        product = await barcode_product(code)
        if product:
            break
    else:
        code = codes[0]
    if not product:
        return code, None

    name, brand = product["name"], product.get("brand")
    if brand and brand.lower() not in name.lower() and len(brand) + len(name) < 60:
        name = f"{brand} {name}"
    serving_g = product.get("serving_g")
    grams, quantity = (serving_g, product.get("serving_label")) if serving_g else (100.0, None)
    lookup = {"name": name, "search": product["name"], "brand": brand, "barcode": code}

    # The amount you logged last time you scanned it.
    pref = db.pref_get(uid, barcode_pref_key(code))
    remembered = bool(pref and pref["match"]["id"] == product["id"] and pref.get("grams"))
    if remembered:
        grams, quantity = float(pref["grams"]), pref.get("quantity") or quantity
    per100 = product["per100"]
    match = {k: product.get(k) for k in ("source", "id", "name", "brand", "per100")}
    return code, {
        "name": name,
        "quantity": quantity,
        "grams": round(grams, 1),
        "source": product["source"],
        "source_id": product["id"],
        "matched_name": product["name"] + (f" · {brand}" if brand else ""),
        "per100": per100,
        "nutrients": db.scale(per100, grams),
        "estimated": False,
        "warn": False,
        "candidates": [match],
        "lookup": lookup,
        "remembered": remembered,
        "serving_g": serving_g,
    }
