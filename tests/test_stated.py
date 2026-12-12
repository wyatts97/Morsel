"""Foods logged with their calories given ("4 pieces of wheat bread 70 calories each"): the number you say is the number
logged, with no AI involved. No network: the food databases and the AI are stubbed."""
import asyncio
import time
from datetime import datetime

import pytest

from server import foods, llm, stated

REPORTED = "4 pieces of wheat bread 70 calories each, 2 slices of american cheese 60 calories each"
WHEAT = {"source": "usda", "id": "1", "name": "Bread, wheat", "brand": None, "dtype": "SR Legacy",
         "per100": {"kcal": 274.0, "protein": 10.7, "carbs": 47.5, "fat": 4.5, "fiber": 4.0, "sugar": 5.0, "sodium": 473.0}}
TOASTED = {**WHEAT, "id": "2", "name": "Bread, wheat, toasted", "per100": {**WHEAT["per100"], "kcal": 313.0}}
COFFEE = {**WHEAT, "id": "3", "name": "Coffee, brewed", "per100": {"kcal": 1.0, "protein": 0.1}}


def read(text):
    """[(name, calories), ...] and what is left for the AI; None if the AI gets the whole message."""
    r = stated.split(text)
    return r and ([(i["name"], i["kcal"]) for i in r[0]["items"]], r[1])


@pytest.fixture
def no_ai(monkeypatch):
    async def chat(*_a, **_k):
        raise AssertionError("the AI was asked")
    monkeypatch.setattr(llm.config, "LLM_BASE_URL", "http://ai.test/v1")
    monkeypatch.setattr(llm, "_chat", chat)


@pytest.fixture
def usda(monkeypatch):
    """Both databases stubbed. Set found to what USDA returns, and delay to how long it takes."""
    class Stub:
        found, delay = [WHEAT, TOASTED], 0.0

    async def search(_client, _query, _types):
        await asyncio.sleep(Stub.delay)
        return Stub.found

    async def off(_client, _query):
        return []

    monkeypatch.setattr(foods, "usda_search", search)
    monkeypatch.setattr(foods, "off_search", off)
    return Stub


# ---------- reading the message ----------

@pytest.mark.parametrize("text, items, rest", [
    (REPORTED, [("Wheat bread", 280), ("American cheese", 120)], ""),
    # As dictated: a comma before the calories, number words, or no pauses at all.
    ("Four pieces of wheat bread, 70 calories each, and two slices of cheese, 60 calories each.",
     [("Wheat bread", 280), ("Cheese", 120)], ""),
    ("4 pieces wheat bread 70 calories each 2 slices cheese 60 calories each", [("Wheat bread", 280), ("Cheese", 120)], ""),
    ("4 slices of bread\n70 calories each\n2 slices of cheese\n60 calories each", [("Bread", 280), ("Cheese", 120)], ""),
    ("4 slices bread @ 70cal ea, 2 cheese (60 cal each)", [("Bread", 280), ("Cheese", 120)], ""),
    ("4 pieces of bread at 70 calories per slice", [("Bread", 280)], ""),
    ("4 slices of bread, each 70 calories", [("Bread", 280)], ""),
    ("4 70-calorie slices of bread", [("Bread", 280)], ""),
    ("two 100 calorie yogurts", [("Yogurts", 200)], ""),
    ("Dave's Killer Bread, 2 slices, 110 calories each", [("Dave's Killer Bread", 220)], ""),
    ("1 1/2 cups of rice 200 calories per cup", [("Rice", 300)], ""),
    ("200 g chicken 165 calories per 100 g", [("Chicken", 330)], ""),
    # Without "each", the number is the total.
    ("4 slices of bread 280 calories", [("Bread", 280)], ""),
    ("protein bar, 210 calories", [("Protein bar", 210)], ""),
    ("big mac 1,080 calories", [("Big mac", 1080)], ""),
    ("240 calories of chicken", [("Chicken", 240)], ""),
    ("100 calories of chips and 200 calories of dip", [("Chips", 100), ("Dip", 200)], ""),
    ("4 slices of bread 70 calories each, 280 calories total", [("Bread", 280)], ""),
    # Names that look like something else.
    ("mac and cheese 300 calories", [("Mac and cheese", 300)], ""),
    ("2 tbsp. half and half 20 calories each", [("Half and half", 40)], ""),
    ("dr. pepper 150 calories", [("Dr. pepper", 150)], ""),
    ("7up 140 calories", [("7up", 140)], ""),
    ("breakfast burrito 450 calories", [("Breakfast burrito", 450)], ""),
    # Only what has no calories is left for the AI.
    ("protein bar 210 calories and a banana", [("Protein bar", 210)], "a banana"),
    ("a banana and 2 slices of toast 70 calories each", [("Toast", 140)], "a banana"),
    ("2 eggs 70 calories each with a glass of water", [("Eggs", 140)], "a glass of water"),
])
def test_reads(text, items, rest):
    assert read(text) == (items, rest)


@pytest.mark.parametrize("text", [
    "wheat bread", "log 240 calories", "diet coke 0 calories",
    "how many calories in 2 eggs 70 calories each?", "make that 200 calories", "the bread was 70 calories each",
    "set my goal to 2000 calories", "burned 300 calories running", "chips 200-250 calories",
    "a burger and a coke 800 calories", "chicken, rice, 600 calories",  # for one of them, or all?
    "3 cookies 160 calories per serving", "200 g chicken 70 calories each", "protein bar 210 calories 20g protein",
    "4 slices of bread 70 calories each, 300 calories total",
    "2 eggs 70 calories each for breakfast and a sandwich 400 calories for lunch",
])
def test_leaves_anything_unclear_to_the_ai(text):
    assert read(text) is None


def test_meal_and_day():
    reply, _ = stated.split("yesterday for lunch i had 2 hot dogs 150 calories each")
    assert (reply["meal"], reply["day_offset"], reply["items"][0]["name"]) == ("lunch", -1, "Hot dogs")


def test_long_odd_messages_stay_quick():
    for text in (" " * 1990 + "x 1 cal", "," * 1990 + "1 cal", "1 cal" + " " * 1990 + "x", "for a " * 330 + "1 cal",
                 "bread 1 cal each," * 110, "1 " * 900 + "cal"):
        start = time.perf_counter()
        stated.split(text)
        assert time.perf_counter() - start < 0.5, text[:20]


# ---------- the whole way to the card ----------

def parse(text):
    return asyncio.run(llm.parse(text, datetime(2026, 12, 11, 12, 0)))


def test_reported_message_needs_no_ai(no_ai):
    assert [i["kcal"] for i in parse(REPORTED)["items"]] == [280, 120]


def test_only_the_rest_goes_to_the_ai(monkeypatch):
    asked = []

    async def chat(messages, **_k):
        asked.append(messages[-1]["content"])
        return ('{"intent":"log_food","day_offset":0,"meal":null,"items":[{"name":"Banana","search":"banana raw","branded":'
                'false,"brand":null,"quantity":"1","grams":118,"estimate":{"kcal":89,"protein":1,"carbs":23,"fat":0}}]}')
    monkeypatch.setattr(llm.config, "LLM_BASE_URL", "http://ai.test/v1")
    monkeypatch.setattr(llm, "_chat", chat)
    p = parse("2 slices of bread 70 calories each and a banana for lunch")
    assert [(i["name"], i["kcal"]) for i in p["items"]] == [("Bread", 140), ("Banana", None)] and p["meal"] == "lunch"
    assert len(asked) == 1 and asked[0].endswith("] a banana")


def test_water_alongside(no_ai):
    p = parse("2 eggs 70 calories each and a glass of water")
    assert p["items"][0]["kcal"] == 140 and p["water_ml"] == pytest.approx(236.6)


def test_message_to_log_keeps_the_calories(admin, usda):
    draft = admin.post("/api/message", json={"text": REPORTED}).json()["draft"]
    bread, cheese = draft["items"]
    assert (bread["nutrients"]["kcal"], cheese["nutrients"]["kcal"]) == (280, 120)
    assert bread["quantity"] == "4 pieces × 70 kcal" and bread["matched_name"] == "Macros from Bread, wheat"
    assert bread["nutrients"]["protein"] == pytest.approx(10.7 * 280 / 274, abs=0.1)
    # Every other match on offer has the same calories too.
    assert {c["per100"]["kcal"] for i in draft["items"] for c in i["candidates"]} == {100}
    logged = admin.post("/api/entries", json={"items": draft["items"]}).json()["logged"]
    assert [e["nutrients"]["kcal"] for e in logged] == [280, 120]


def resolve(**item):
    return asyncio.run(foods.resolve_item(None, 998, {"name": "Food", "search": "food", "grams": 100, **item}))


def test_slow_database_means_calories_only(usda, monkeypatch):
    monkeypatch.setattr(foods, "MACRO_WAIT", 0.05)
    usda.delay = 5
    start = time.perf_counter()
    row = resolve(kcal=280)
    assert time.perf_counter() - start < 1
    assert row["nutrients"]["kcal"] == 280 and row["nutrients"]["protein"] == 0


def test_near_zero_calorie_match_is_not_scaled_up(usda):
    usda.found = [COFFEE]  # 120 kcal of plain coffee would be 12 litres of it
    row = resolve(kcal=120)
    assert row["nutrients"]["kcal"] == 120 and row["nutrients"]["protein"] == 0 and row["candidates"] == []


def test_remembered_match_gives_macros_not_calories(usda):
    lookup = {"name": "Rye toast", "search": "rye toast", "brand": None}
    foods.remember(998, lookup, {"name": "Rye toast", "source": "usda", "source_id": "1", "matched_name": "Bread, wheat",
                                 "per100": WHEAT["per100"], "quantity": "4 pieces", "grams": 280})
    row = resolve(name="Rye toast", search="rye toast", quantity="4 pieces", kcal=280)
    assert row["nutrients"]["kcal"] == 280 and row["matched_name"] == "Macros from Bread, wheat"


# ---------- corrections afterwards ----------

@pytest.fixture
def bread(admin, usda):
    item = admin.post("/api/message", json={"text": "4 pieces of bread 70 calories each"}).json()["draft"]["items"][0]
    return admin.post("/api/entries", json={"items": [item]}).json()["logged"][0]


def test_make_that_three(admin, bread):
    r = admin.post("/api/message", json={"text": "make that 3", "recent_ids": [bread["id"]]}).json()
    e = r["updated"][0]
    assert e["nutrients"]["kcal"] == 210 and e["quantity"] == "3 pieces × 70 kcal"
    assert "(210 kcal)" in r["reply"]


def test_a_weight_does_not_become_calories(admin, bread):
    r = admin.post("/api/message", json={"text": "make that 200 g", "recent_ids": [bread["id"]]}).json()
    assert "updated" not in r and "logged by its calories" in r["reply"]


def test_retyped_calories_drop_the_old_sum(admin, bread):
    e = admin.patch(f"/api/entries/{bread['id']}", json={"grams": 300}).json()
    assert e["nutrients"]["kcal"] == 300 and e["quantity"] == "4 pieces"
    e = admin.patch(f"/api/entries/{bread['id']}", json={"grams": 300, "meal": "lunch"}).json()
    assert e["quantity"] == "4 pieces"
