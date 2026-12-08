"""Accounts: one person can never see or change another's data, and sign-in works as described in auth.py."""
from conftest import APP, client

from server import db

EGG = {"name": "Egg", "quantity": "1", "grams": 50, "source": "manual", "per100": {"kcal": 143, "protein": 12.6}}


def log_things(c):
    entry = c.post("/api/entries", json={"meal": "breakfast", "items": [EGG]}).json()["logged"][0]
    water = c.post("/api/water", json={"ml": 500}).json()["logged"]
    assert c.post("/api/weight", json={"value": 180, "unit": "lb"}).status_code == 200
    assert c.put("/api/settings", json={"kcal_goal": 1800}).status_code == 200
    return entry, water


def test_signed_out_requests_are_refused():
    c = client()
    for path in ("/api/day", "/api/summary", "/api/settings", "/api/recent", "/api/weights", "/api/account"):
        assert c.get(path).status_code == 401, path
    assert c.post("/api/water", json={"ml": 250}).status_code == 401


def test_setup_only_once(admin):
    r = client().post("/api/auth/setup", json={"username": "mallory", "password": "mallory-pass", "code": "x"})
    assert r.status_code == 409


def test_status(admin):
    s = admin.get("/api/auth/status").json()
    assert s["user"]["username"] == "alice" and s["user"]["is_admin"] and not s["needs_setup"]
    assert client().get("/api/auth/status").json()["user"] is None


def test_people_cannot_reach_each_others_data(admin, bob):
    a_entry, a_water = log_things(admin)

    # Bob's views of his own data don't include Alice's.
    day = bob.get("/api/day").json()
    assert day["entries"] == [] and day["water"]["total_ml"] == 0 and day["weight"] is None
    assert day["goals"]["kcal"] == db.DEFAULT_SETTINGS["kcal_goal"]
    assert bob.get("/api/recent").json()["items"] == []
    assert bob.get("/api/weights").json()["items"] == []
    summary = bob.get("/api/summary").json()
    assert summary["kcal"]["eaten"] == 0 and summary["water"]["ml"] == 0 and summary["weight"]["latest"] is None

    # Bob can't change or delete Alice's things, even with their ids.
    assert bob.patch(f"/api/entries/{a_entry['id']}", json={"grams": 500}).status_code == 404
    assert bob.delete(f"/api/entries/{a_entry['id']}").status_code == 404
    assert bob.delete(f"/api/water/{a_water['id']}").status_code == 404
    assert bob.delete(f"/api/weight/{day['date']}").status_code == 404
    # "make that 3 eggs" with Alice's entry id doesn't reach her entry either.
    r = bob.post("/api/message", json={"text": "make that 3 eggs", "recent_ids": [a_entry["id"]]})
    assert r.status_code == 200

    # Alice's data is untouched.
    mine = admin.get("/api/day").json()
    assert [e["grams"] for e in mine["entries"]] == [50]
    assert mine["water"]["total_ml"] == 500 and mine["weight"] == 180 and mine["goals"]["kcal"] == 1800


def test_writes_need_the_app_header(admin):
    bare = client()
    bare.cookies = admin.cookies
    r = bare.post("/api/water", json={"ml": 100}, headers={"X-Requested-With": ""})
    assert r.status_code == 403
    assert bare.get("/api/day", headers={"X-Requested-With": ""}).status_code == 200  # reading is fine


def test_tokens_belong_to_one_person(admin, bob):
    t = bob.post("/api/account/tokens", json={"name": "iPhone widget"}).json()
    assert t["token"].startswith("msl_") and "token" not in bob.get("/api/account").json()["tokens"][0]
    widget = client()
    widget.headers.pop("X-Requested-With")
    h = {"Authorization": f"Bearer {t['token']}"}
    assert widget.get("/api/summary", headers=h).json()["kcal"]["goal"] == db.DEFAULT_SETTINGS["kcal_goal"]
    # A token works without the app header (Shortcuts can't send cookies anyway).
    assert widget.post("/api/water", json={"ml": 250}, headers=h).status_code == 200
    assert bob.get("/api/day").json()["water"]["total_ml"] == 250
    # Alice can't revoke Bob's token; Bob can.
    assert admin.delete(f"/api/account/tokens/{t['id']}").status_code == 404
    assert bob.delete(f"/api/account/tokens/{t['id']}").status_code == 200
    assert widget.get("/api/summary", headers=h).status_code == 401


def test_old_app_token_is_the_first_admin(admin):
    r = client().get("/api/summary", headers={"Authorization": "Bearer legacy-app-token-0123456789"})
    assert r.status_code == 200 and r.json()["kcal"]["goal"] == 1800  # Alice's goal


def test_invites_work_once(admin):
    code = admin.post("/api/admin/invites").json()["code"]
    ok = client().post("/api/auth/register", json={"username": "carol", "password": "carol-password", "invite": code})
    assert ok.status_code == 200
    again = client().post("/api/auth/register", json={"username": "dave", "password": "dave-password", "invite": code})
    assert again.status_code == 400
    none = client().post("/api/auth/register", json={"username": "erin", "password": "erin-password"})
    assert none.status_code == 403


def test_only_admins_manage_people(bob):
    assert bob.get("/api/admin/users").status_code == 403
    assert bob.post("/api/admin/invites").status_code == 403


def test_sign_in_out_and_password_change(bob):
    c = client()
    assert c.post("/api/auth/login", json={"username": "bob", "password": "wrong-password"}).status_code == 401
    assert c.post("/api/auth/login", json={"username": "BOB", "password": "bob-password"}).status_code == 200
    assert c.get("/api/day").status_code == 200

    r = bob.post("/api/account/password", json={"current": "bob-password", "new": "bob-new-password"})
    assert r.status_code == 200
    assert c.get("/api/day").status_code == 401   # the other session was signed out
    assert bob.get("/api/day").status_code == 200  # this one stays signed in

    assert bob.post("/api/auth/logout").status_code == 200
    assert bob.get("/api/day").status_code == 401
    assert bob.post("/api/auth/login", json={"username": "bob", "password": "bob-new-password"}).status_code == 200


def test_admin_removes_a_person_and_their_data(admin):
    code = admin.post("/api/admin/invites").json()["code"]
    frank = client()
    frank.post("/api/auth/register", json={"username": "frank", "password": "frank-password", "invite": code})
    frank.post("/api/water", json={"ml": 300})
    fid = next(u["id"] for u in admin.get("/api/admin/users").json()["users"] if u["username"] == "frank")
    assert admin.delete(f"/api/admin/users/{fid}").status_code == 200
    assert frank.get("/api/day").status_code == 401
    with db.conn() as c:
        assert c.execute("SELECT COUNT(*) FROM water WHERE user_id=?", (fid,)).fetchone()[0] == 0


def test_usernames_and_passwords_are_checked(admin):
    code = admin.post("/api/admin/invites").json()["code"]
    c = client()
    bad_name = c.post("/api/auth/register", json={"username": "no spaces", "password": "long-enough", "invite": code})
    assert bad_name.status_code == 422
    short = c.post("/api/auth/register", json={"username": "gina", "password": "short", "invite": code})
    assert short.status_code == 422
    taken = c.post("/api/auth/register", json={"username": "Alice", "password": "long-enough", "invite": code})
    assert taken.status_code == 409


def test_sign_in_needs_the_app_header():
    c = client()
    c.headers.pop("X-Requested-With")
    assert c.post("/api/auth/login", json={"username": "alice", "password": "alice-password"}).status_code == 403
    assert APP["X-Requested-With"] == "morsel"
