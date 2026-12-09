"""The speed work: kept database connections, food lookups run side by side, the AI reply cap and JSON schema
(with its fallback), compression, and cache cleanup. No network: the food databases and the AI are stubbed."""
import asyncio
import threading

import pytest
from conftest import client

from server import config, db, foods, llm


# ---------- database ----------

def test_one_connection_per_thread():
    with db.conn() as a:
        pass
    with db.conn() as b:
        assert a is b
        assert b.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
    other = []
    t = threading.Thread(target=lambda: other.append(db.conn().__enter__()))
    t.start()
    t.join()
    assert other[0] is not a


def test_nested_blocks_are_one_transaction():
    key = "test|nested"
    with pytest.raises(RuntimeError):
        with db.conn():
            db.cache_put(key, {"x": 1})  # its own `with conn()` inside ours: not committed on its own
            raise RuntimeError
    assert db.cache_get(key) is None
    db.cache_put(key, {"x": 2})
    assert db.cache_get(key) == {"x": 2}


def test_old_lookups_are_cleared():
    db.cache_put("test|old", [1])
    db.cache_put("test|new", [2])
    with db.conn() as c:
        c.execute("UPDATE food_cache SET fetched_at=datetime('now', '-40 days') WHERE key='test|old'")
    assert db.prune_cache() >= 1
    assert db.cache_get("test|old", max_age_days=1000) is None and db.cache_get("test|new") == [2]


# ---------- food lookups side by side ----------

FOOD = {"source": "usda", "id": "1", "name": "Burrito bowl", "brand": None, "dtype": "Survey (FNDDS)",
        "per100": {"kcal": 150.0}}


@pytest.fixture
def slow_databases(monkeypatch):
    """Each search takes 0.2 s and knows no brand; the generic search finds the food."""
    calls = []

    async def usda(_client, query, data_types):
        calls.append(("usda", tuple(data_types)))
        await asyncio.sleep(0.2)
        return [] if data_types == ["Branded"] else [FOOD]

    async def off(_client, query):
        calls.append(("off",))
        await asyncio.sleep(0.2)
        return []

    monkeypatch.setattr(foods, "usda_search", usda)
    monkeypatch.setattr(foods, "off_search", off)
    return calls


def resolve_branded():
    item = {"name": "Burrito bowl", "search": "burrito bowl", "branded": True, "brand": "Local Taqueria",
            "grams": 400, "estimate": {}}

    async def run():
        loop = asyncio.get_running_loop()
        start = loop.time()
        row = await foods.resolve_item(None, 999, item)
        return row, loop.time() - start
    return asyncio.run(run())


def test_unknown_brand_costs_one_wait(monkeypatch, slow_databases):
    monkeypatch.setattr(config, "USDA_API_KEY", "a-real-key")
    row, took = resolve_branded()
    assert row["matched_name"] == "Burrito bowl"
    assert took < 0.35, took  # all three searches at once: one 0.2 s wait, not two
    assert len(slow_databases) == 3


def test_demo_key_saves_its_requests(monkeypatch, slow_databases):
    monkeypatch.setattr(config, "USDA_API_KEY", "DEMO_KEY")
    row, took = resolve_branded()
    assert row["matched_name"] == "Burrito bowl"
    assert took >= 0.35  # the generic search waits until the brand isn't found
    assert slow_databases[2] == ("usda", tuple(foods.GENERIC_TYPES))


# ---------- the AI ----------

class FakeResponse:
    def __init__(self, status: int, content: str = "", text: str = ""):
        self.status_code, self.text, self._content = status, text, content

    def json(self):
        return {"choices": [{"message": {"content": self._content}}]}


class FakeAI:
    """Records each request; replies 400 to a schema when told to, like a server without structured outputs."""
    def __init__(self, refuses_schema: bool):
        self.refuses_schema, self.payloads = refuses_schema, []

    async def post(self, url, json, headers):
        self.payloads.append(json)
        if self.refuses_schema and json.get("response_format", {}).get("type") == "json_schema":
            return FakeResponse(400, text='{"error": "unknown response_format type json_schema"}')
        return FakeResponse(200, '{"intent":"log_food","day_offset":0,"meal":null,"items":[{"name":"Rice",'
                                 '"search":"rice white cooked","branded":false,"brand":null,"quantity":"1 cup",'
                                 '"grams":160,"estimate":{"kcal":130,"protein":3,"carbs":28,"fat":0}}]}')


@pytest.fixture
def ai(monkeypatch):
    def make(refuses_schema=False):
        fake = FakeAI(refuses_schema)
        monkeypatch.setattr(config, "LLM_BASE_URL", "http://ai.test/v1")
        monkeypatch.setattr(llm.net, "client", lambda name, **kw: fake)
        monkeypatch.setattr(llm, "_schema_supported", True)
        return fake
    return make


def parse(text="a cup of rice"):
    from datetime import datetime
    return asyncio.run(llm.parse(text, datetime(2026, 12, 9, 12, 0)))


def test_parse_sends_the_schema_and_a_cap(ai):
    fake = ai()
    p = parse()
    assert p["intent"] == "log_food" and p["items"][0]["grams"] == 160
    sent = fake.payloads[0]
    assert sent["max_tokens"] == llm.PARSE_MAX_TOKENS
    assert sent["response_format"]["type"] == "json_schema"
    assert sent["response_format"]["json_schema"]["schema"] is llm.PARSE_SCHEMA


def test_schema_refused_falls_back_to_json_mode(ai):
    fake = ai(refuses_schema=True)
    assert parse()["intent"] == "log_food"
    assert [p["response_format"]["type"] for p in fake.payloads] == ["json_schema", "json_object"]
    parse("two cups of rice")  # remembered: no second try with the schema
    assert fake.payloads[-1]["response_format"]["type"] == "json_object" and len(fake.payloads) == 3


def test_schema_can_be_turned_off(ai, monkeypatch):
    fake = ai()
    monkeypatch.setattr(llm, "_schema_supported", False)
    parse()
    assert fake.payloads[0]["response_format"] == {"type": "json_object"}


def test_examples_fit_the_schema():
    """The examples the model learns from must be replies the schema allows."""
    def check(value, schema, path):
        if "anyOf" in schema:
            errors = [e for s in schema["anyOf"] if (e := check(value, s, path))]
            return errors[0] if len(errors) == len(schema["anyOf"]) else None
        if "enum" in schema:
            return None if value in schema["enum"] else f"{path}: {value!r} not in {schema['enum']}"
        types = schema.get("type")
        types = types if isinstance(types, list) else [types]
        py = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None),
              "integer": int, "number": (int, float)}
        if not any(isinstance(value, py[t]) and not (t in ("integer", "number") and isinstance(value, bool))
                   for t in types):
            return f"{path}: {value!r} is not {types}"
        if isinstance(value, dict):
            for k in schema.get("required", []):
                if k not in value:
                    return f"{path}: missing {k}"
            for k, v in value.items():
                if k not in schema["properties"]:
                    return f"{path}: unexpected {k}"
                if err := check(v, schema["properties"][k], f"{path}.{k}"):
                    return err
        if isinstance(value, list):
            for i, v in enumerate(value):
                if err := check(v, schema["items"], f"{path}[{i}]"):
                    return err
        return None

    for text, reply in llm.FEWSHOT:
        assert check(reply, llm.PARSE_SCHEMA, text) is None, check(reply, llm.PARSE_SCHEMA, text)


# ---------- compression ----------

def test_files_are_compressed_but_progress_is_not(admin):
    from server import app as app_module
    r = client().get(f"/app.js?v={app_module.asset_version()}", headers={"Accept-Encoding": "gzip"})
    assert r.headers.get("content-encoding") == "gzip"
    r = admin.post("/api/message/stream", json={"text": "16 oz of water"}, headers={"Accept-Encoding": "gzip"})
    assert r.status_code == 200 and "content-encoding" not in r.headers and '"result"' in r.text
