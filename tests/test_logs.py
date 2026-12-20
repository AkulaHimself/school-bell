"""Журнал событий: фильтры, выгрузка, очистка."""
from conftest import ADMIN, PASSWORD, Harness, node_online


async def seed_events(ready: Harness) -> None:
    await node_online(ready, "k1")
    await node_online(ready, "ghost", ip="10.0.0.99")
    await ready.bus.feed("schoolbell/node/k1/log", {"events": [
        {"ts": 1788253800000, "ev": "bell.play", "msg": "«Урок 1»", "ok": True},
        {"ts": 1788253801000, "ev": "error", "msg": "I2S underrun", "ok": False}]})
    await ready.bus.feed("schoolbell/node/k1/ack", {"cmd_id": "abc", "type": "play", "ok": True, "delta_ms": 12})
    for _ in range(14):
        await ready.api("POST", "/api/dashboard/bell", json={})
    await ready.api("POST", "/api/dashboard/emergency", json={"mode": "alarm", "active": True})


async def test_filters(ready: Harness):
    await seed_events(ready)
    status, logs = await ready.api("GET", "/api/logs?category=bell")
    assert {i["event"] for i in logs["items"]} >= {"bell.manual", "emergency.alarm.on"}
    status, logs = await ready.api("GET", "/api/logs?category=controller")
    assert logs["total"] == 2
    assert {i["level"] for i in logs["items"]} == {"info", "error"}          # ok=false → error
    assert all(i["source"] == "controller" and i["building_name"] == "Корпус 1" for i in logs["items"])
    status, logs = await ready.api("GET", "/api/logs?q=незарегистрированный")
    assert logs["total"] == 1 and logs["items"][0]["event"] == "node.unknown"
    status, logs = await ready.api("GET", "/api/logs?level=warning")
    assert logs["items"] and all(i["level"] == "warning" for i in logs["items"])
    status, logs = await ready.api("GET", "/api/logs?building_id=1")
    assert logs["items"] and all(i["building_id"] == 1 for i in logs["items"])
    status, logs = await ready.api("GET", "/api/logs?event=node.online")
    assert logs["total"] == 1
    status, logs = await ready.api("GET", "/api/logs?event=bell.manual")
    assert logs["total"] == 14


async def test_date_filter_uses_school_timezone(ready: Harness):
    await seed_events(ready)
    # часы теста: 1 сентября 2026, 07:00 МСК (04:00 UTC) — по местному времени это 1 сентября
    status, logs = await ready.api("GET", "/api/logs?from=2026-09-01&to=2026-09-01")
    assert logs["total"] > 0
    status, logs = await ready.api("GET", "/api/logs?from=2026-09-02&to=2026-09-30")
    assert logs["total"] == 0
    status, logs = await ready.api("GET", "/api/logs?from=2026-08-31&to=2026-08-31")
    assert logs["total"] == 0                                     # UTC-дата не подменяет местную


async def test_pagination(ready: Harness):
    await seed_events(ready)
    status, page = await ready.api("GET", "/api/logs?page=1&page_size=10")
    total = page["total"]
    assert total >= 15 and len(page["items"]) == 10 and page["pages"] == -(-total // 10)
    status, last = await ready.api("GET", f"/api/logs?page={page['pages']}&page_size=10")
    assert len(last["items"]) == total - (page["pages"] - 1) * 10
    ids = {i["id"] for i in page["items"]}
    assert not ids & {i["id"] for i in last["items"]}             # страницы не пересекаются


async def test_export_csv(ready: Harness):
    await seed_events(ready)
    response = await ready.client.get("/api/logs/export?category=bell")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "school-bell-log-" in response.headers["content-disposition"]
    assert response.content.startswith(b"\xef\xbb\xbf")              # BOM для Excel
    lines = response.content.decode("utf-8-sig").splitlines()
    assert lines[0].split(";")[:4] == ["Дата и время", "Категория", "Важность", "Событие"]
    assert any("bell.manual" in line for line in lines)


async def test_facets(ready: Harness):
    await seed_events(ready)
    status, facets = await ready.api("GET", "/api/logs/facets")
    assert "bell" in facets["categories"] and "error" in facets["levels"]
    assert [b["node_id"] if "node_id" in b else b["name"] for b in facets["buildings"]] == ["Корпус 1", "Корпус 2"]


async def test_clear_requires_settings_right(ready: Harness):
    await seed_events(ready)
    roles = (await ready.api("GET", "/api/roles"))[1]
    duty = next(r for r in roles if r["key"] == "duty")
    duty["permissions"] = [*duty["permissions"], "logs.view"]
    assert (await ready.api("PUT", f"/api/roles/{duty['id']}", json=duty))[0] == 200
    assert (await ready.api("POST", "/api/users", json={
        "username": "watcher", "password": PASSWORD, "role_id": duty["id"]}))[0] == 201
    await ready.api("POST", "/api/auth/logout")
    await ready.api("POST", "/api/auth/login", json={"username": "watcher", "password": PASSWORD})
    assert (await ready.api("GET", "/api/logs"))[0] == 200
    status, body = await ready.api("DELETE", "/api/logs")
    assert status == 403
    await ready.api("POST", "/api/auth/logout")
    await ready.api("POST", "/api/auth/login", json={"username": ADMIN["username"], "password": PASSWORD})
    status, _ = await ready.api("DELETE", "/api/logs")
    assert status == 200
    assert (await ready.api("GET", "/api/logs"))[1]["total"] == 1          # осталась запись об очистке
