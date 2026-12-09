"""Barcode scanning: cleaning up codes, looking them up (Open Food Facts first, then USDA), caching the
answers, and remembering the amount you logged. The food databases are stubbed: no network."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from conftest import client

from server import foods

PER100 = {"kcal": 80.0, "protein": 8.0, "carbs": 10.0, "fat": 0.5, "fiber": 0.0, "sugar": 9.0, "sodium": 40.0}


def product(code: str, source: str = "off", **extra) -> dict:
    return {"source": source, "id": code, "name": "Greek Yogurt Vanilla", "brand": "Chobani", "dtype": "Branded",
            "per100": PER100, "serving_g": 150.0, "serving_label": "1 container (150 g)", **extra}


@pytest.fixture
def databases(monkeypatch):
    """Stand-ins for the two databases: fill .off / .usda with code -> product; .calls records each lookup."""
    fake = SimpleNamespace(off={}, usda={}, calls=[])

    async def off(_client, code):
        fake.calls.append(("off", code))
        return fake.off.get(code)

    async def usda(_client, code):
        fake.calls.append(("usda", code))
        return fake.usda.get(code)

    monkeypatch.setattr(foods, "off_barcode", off)
    monkeypatch.setattr(foods, "usda_barcode", usda)
    return fake


def test_barcode_codes():
    # UPC-A is EAN-13 with a leading zero; a GTIN-14 with a leading zero is the same code again.
    for raw in ("012345678905", "0012345678905", "00012345678905", " 0 12345 67890 5 "):
        assert foods.barcode_codes(raw) == ["0012345678905"], raw
    assert foods.barcode_codes("012345678906") == []        # wrong check digit
    assert foods.barcode_codes("96385074") == ["96385074"]  # EAN-8
    assert foods.upce_to_upca("04252614") == "042100005264"
    assert foods.barcode_codes("04252614") == ["0042100005264"]  # UPC-E, expanded
    assert foods.barcode_codes("123") == [] and foods.barcode_codes("") == []
    assert foods.barcode_codes("0000000000000") == []  # valid check digit, but no product


def test_reading_the_databases():
    p = foods._off_product({"code": "3017620422003", "product_name_en": "Spread", "brands": "Brand,Other",
                            "serving_quantity": "15", "serving_size": "1 tbsp (15 g)",
                            "nutriments": {"energy-kcal_100g": 539, "proteins_100g": 6.3, "sodium_100g": 0.041}})
    assert p["name"] == "Spread" and p["brand"] == "Brand" and p["per100"]["sodium"] == 41.0
    assert p["serving_g"] == 15.0 and p["serving_label"] == "1 tbsp (15 g)"
    assert "serving_g" not in foods._off_product({"product_name": "X", "nutriments": {"energy-kcal_100g": 10}})

    u = foods._usda_food({"fdcId": 1, "description": "GREEK YOGURT", "dataType": "Branded", "gtinUpc": "012345678905",
                          "servingSize": 170, "servingSizeUnit": "g", "householdServingFullText": "1 container",
                          "foodNutrients": [{"nutrientId": 1008, "value": 59, "unitName": "KCAL"}]})
    assert u["name"] == "Greek Yogurt" and u["gtin"] == "012345678905"
    assert u["serving_g"] == 170 and u["serving_label"] == "1 container (170 g)"


def test_usda_match_needs_the_same_code(monkeypatch):
    async def search(_client, query, data_types):
        assert query == "012345678905" and data_types == ["Branded"]  # searched as UPC-A
        return [{"name": "No code"}, {"name": "Other", "gtin": "111"}, {"name": "This one", "gtin": "00012345678905"}]

    monkeypatch.setattr(foods, "usda_search", search)
    assert asyncio.run(foods.usda_barcode(None, "0012345678905"))["name"] == "This one"


def test_scan_then_remember_the_amount(admin, databases):
    databases.off["0012345678905"] = product("0012345678905")
    r = admin.get("/api/barcode/012345678905")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["found"] and body["code"] == "0012345678905"
    item = body["draft"]["items"][0]
    assert item["name"] == "Chobani Greek Yogurt Vanilla"
    assert item["grams"] == 150 and item["quantity"] == "1 container (150 g)" and item["serving_g"] == 150
    assert item["nutrients"]["kcal"] == 120 and not item["remembered"]
    assert item["lookup"]["barcode"] == "0012345678905"

    # Asked again: answered from the cache.
    admin.get("/api/barcode/0012345678905")
    assert databases.calls == [("off", "0012345678905")]

    # Log two servings; next time it starts at that amount.
    keep = {k: item[k] for k in ("name", "quantity", "source", "source_id", "matched_name", "per100", "lookup")}
    assert admin.post("/api/entries", json={"items": [{**keep, "grams": 300}]}).status_code == 200
    again = admin.get("/api/barcode/012345678905").json()["draft"]["items"][0]
    assert again["remembered"] and again["grams"] == 300


def test_scan_falls_back_to_usda(admin, databases):
    databases.usda["0049000028911"] = product("2345", source="usda", name="Cola", brand=None)
    item = admin.get("/api/barcode/049000028911").json()["draft"]["items"][0]
    assert item["source"] == "usda" and item["source_id"] == "2345" and item["name"] == "Cola"
    assert databases.calls == [("off", "0049000028911"), ("usda", "0049000028911")]


def test_unknown_product(admin, databases):
    r = admin.get("/api/barcode/96385074").json()
    assert r == {"found": False, "code": "96385074"}
    admin.get("/api/barcode/96385074")
    assert len(databases.calls) == 2  # the miss is cached too, for a while


def test_not_a_barcode(admin, databases):
    for code in ("123", "abc", "012345678906", "1" * 41):
        assert admin.get(f"/api/barcode/{code}").status_code == 422, code
    assert databases.calls == []
    assert client().get("/api/barcode/012345678905").status_code == 401


# ---------- the page and its files ----------

def boot_json(html: str):
    start = html.index('<script id="boot" type="application/json">') + len('<script id="boot" type="application/json">')
    return json.loads(html[start:html.index("</script>", start)])


def test_page_carries_the_first_screen(admin):
    name = "</script><img src=x onerror=alert(1)>"
    admin.post("/api/entries", json={"items": [{"name": name, "grams": 50, "source": "manual", "per100": {"kcal": 100}}]})
    r = admin.get("/")
    assert r.headers["cache-control"] == "no-store"
    boot = boot_json(r.text)
    assert boot["auth"]["user"]["username"] == "alice"
    assert name in [e["name"] for e in boot["day"]["entries"]]
    assert boot["settings"]["_server"]["model"] and isinstance(boot["recents"], list)
    assert "<img src=x" not in r.text  # escaped inside the JSON

    signed_out = client().get("/")
    assert boot_json(signed_out.text) is None and "alice" not in signed_out.text


def test_versioned_files_are_kept_for_good(admin):
    from server import app as app_module
    c = client()
    v = app_module.asset_version()
    assert c.get(f"/app.js?v={v}").headers["cache-control"] == app_module.IMMUTABLE
    assert c.get("/app.js?v=stale").headers["cache-control"] == "no-cache"
    assert c.get("/sw.js").headers["cache-control"] == "no-cache"
    assert c.get("/vendor/barcode-detector-3.2.5.js").headers["cache-control"] == app_module.IMMUTABLE
    wasm = c.get("/vendor/zxing-wasm-3.1.8/zxing_reader.wasm")
    assert wasm.headers["content-type"] == "application/wasm" and wasm.content[:4] == b"\0asm"
    assert c.get("/vendor/missing.js").headers["cache-control"] == "no-cache"
