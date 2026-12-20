"""Вход, выход, права, мастер первичной настройки."""
from conftest import ADMIN, PASSWORD, Harness, cookie_of


async def test_setup_wizard_runs_once(harness: Harness):
    status, meta = await harness.api("GET", "/api/meta")
    assert status == 200 and meta["needs_setup"] is True
    status, _ = await harness.api("POST", "/api/setup", json={**ADMIN, "buildings_count": 7})
    assert status == 201
    status, _ = await harness.api("POST", "/api/auth/login",
                                  json={"username": ADMIN["username"], "password": PASSWORD})
    assert status == 200
    status, buildings = await harness.api("GET", "/api/buildings")
    assert [b["node_id"] for b in buildings] == [f"k{i}" for i in range(1, 8)]   # число не зашито
    status, meta = await harness.api("GET", "/api/meta")
    assert meta["needs_setup"] is False and meta["school_name"] == ADMIN["school_name"]
    status, _ = await harness.api("POST", "/api/setup", json=ADMIN)
    assert status == 409


async def test_login_logout_and_me(ready: Harness):
    status, me = await ready.api("GET", "/api/auth/me")
    assert status == 200 and me["username"] == "admin"
    assert me["role"]["key"] == "admin" and "settings.manage" in me["permissions"]
    assert me["meta"]["audio"]["frame_bytes"] == 882        # 22050 Гц / 50 × 2 байта
    assert cookie_of(ready.client) is not None
    status, _ = await ready.api("POST", "/api/auth/logout")
    assert status == 200
    status, _ = await ready.api("GET", "/api/auth/me")
    assert status == 401


async def test_wrong_password_and_throttle(harness: Harness):
    await harness.api("POST", "/api/setup", json=ADMIN)
    for _ in range(5):
        status, body = await harness.api("POST", "/api/auth/login", json={"username": "admin", "password": "nope"})
        assert status == 401 and body["detail"]["code"] == "invalid_credentials"
    status, body = await harness.api("POST", "/api/auth/login", json={"username": "admin", "password": PASSWORD})
    assert status == 429 and body["detail"]["code"] == "throttled"
    # другой логин с того же адреса не блокируется
    status, _ = await harness.api("POST", "/api/auth/login", json={"username": "nobody", "password": "x"})
    assert status == 401


async def test_requires_authentication(harness: Harness):
    await harness.api("POST", "/api/setup", json=ADMIN)
    for path in ("/api/dashboard", "/api/buildings", "/api/templates", "/api/sounds", "/api/settings",
                 "/api/logs", "/api/users", "/api/system/status"):
        status, _ = await harness.api("GET", path)
        assert status == 401, path


async def test_role_limits_sections(ready: Harness):
    duty_role = next(r for r in (await ready.api("GET", "/api/roles"))[1] if r["key"] == "duty")
    status, _ = await ready.api("POST", "/api/users", json={
        "username": "director", "password": PASSWORD, "full_name": "Директор", "role_id": duty_role["id"]})
    assert status == 201
    await ready.api("POST", "/api/auth/logout")
    status, _ = await ready.api("POST", "/api/auth/login", json={"username": "director", "password": PASSWORD})
    assert status == 200
    assert (await ready.api("GET", "/api/dashboard"))[0] == 200            # дашборд доступен
    assert (await ready.api("GET", "/api/calendar?from=2026-09-01&to=2026-09-30"))[0] == 200
    status, body = await ready.api("POST", "/api/dashboard/bell", json={"building_ids": [1]})
    assert status == 200, body
    status, body = await ready.api("GET", "/api/settings")
    assert status == 403 and body["detail"]["code"] == "forbidden"
    assert (await ready.api("POST", "/api/buildings", json={"name": "X"}))[0] == 403
    assert (await ready.api("POST", "/api/templates", json={"name": "X", "events": []}))[0] == 403
    assert (await ready.api("GET", "/api/logs"))[0] == 403


async def test_password_change(ready: Harness):
    status, _ = await ready.api("POST", "/api/auth/password",
                                json={"current_password": "wrong", "new_password": "another-pass-1"})
    assert status == 400
    status, _ = await ready.api("POST", "/api/auth/password",
                                json={"current_password": PASSWORD, "new_password": "another-pass-1"})
    assert status == 200
    status, _ = await ready.api("POST", "/api/auth/login", json={"username": "admin", "password": PASSWORD})
    assert status == 401
    status, _ = await ready.api("POST", "/api/auth/login", json={"username": "admin", "password": "another-pass-1"})
    assert status == 200


async def test_cross_origin_mutation_rejected(ready: Harness):
    status, _ = await ready.api("POST", "/api/dashboard/bell", json={}, headers={"Origin": "http://evil.example"})
    assert status == 403
    status, _ = await ready.api("POST", "/api/dashboard/bell", json={})
    assert status == 200
