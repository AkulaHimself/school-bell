"""Конструктор расписаний: шаблоны, события, привязка к корпусам."""
from conftest import Harness, node_online


def event(time="08:30", kind="lesson_start", sound=1, **kw):
    return {"time": time, "kind": kind, "sound_id": sound, "label": "", "building_ids": [], **kw}


async def sounds(ready: Harness) -> dict[str, int]:
    return {s["title"]: s["id"] for s in (await ready.api("GET", "/api/sounds"))[1]}


async def test_seed_templates(ready: Harness):
    status, templates = await ready.api("GET", "/api/templates")
    names = [t["name"] for t in templates]
    assert "Обычный день" in names and "Сокращённый день — 35 минут" in names
    usual = next(t for t in templates if t["name"] == "Обычный день")
    assert len(usual["events"]) == 14 and usual["events"][0]["time"] == "08:30:00"
    assert usual["events"][0]["label"] == "Урок 1 — начало"
    assert usual["events"][1]["time"] == "09:15:00" and usual["events"][1]["kind"] == "lesson_end"
    assert usual["usage"]["weekdays"] == [0, 1, 2, 3, 4]


async def test_create_with_building_binding(ready: Harness):
    ids = await sounds(ready)
    status, body = await ready.api("POST", "/api/templates", json={
        "name": "Начальная школа", "description": "35 минут", "color": "#2E9E6B",
        "events": [event("08:30", sound=ids["Стандартный звонок"], building_ids=[1]),
                   event("09:05", "lesson_end", ids["Короткий звонок"], building_ids=[1]),
                   event("08:30", "lesson_start", ids["Мелодичный звонок"], building_ids=[2])]})
    assert status == 201, body
    assert body["color"] == "#2e9e6b"
    assert [e["building_ids"] for e in body["events"]] == [[1], [2], [1]]
    assert all(e["id"] for e in body["events"])


async def test_update_keeps_event_ids(ready: Harness):
    status, created = await ready.api("POST", "/api/templates", json={
        "name": "Свой", "events": [event("09:00"), event("09:45", "lesson_end")]})
    first_id = created["events"][0]["id"]
    status, body = await ready.api("PUT", f"/api/templates/{created['id']}", json={
        "name": "Свой (изменён)", "color": "#112233",
        "events": [{"id": first_id, **event("09:10")}, event("10:00", "break", relay=True, sound=None)]})
    assert status == 200, body
    assert body["name"] == "Свой (изменён)" and body["color"] == "#112233"
    kept = next(e for e in body["events"] if e["id"] == first_id)
    assert kept["time"] == "09:10:00"
    assert len(body["events"]) == 2                      # 09:45 удалено
    assert body["events"][1]["relay"] is True and body["events"][1]["sound_id"] is None


async def test_validation(ready: Harness):
    status, body = await ready.api("POST", "/api/templates", json={
        "name": "Пустое", "events": [event(sound=None)]})
    assert status == 422 and "нужен звук" in body["detail"]["message"]
    status, body = await ready.api("POST", "/api/templates", json={"name": "Время", "events": [event("25:00")]})
    assert status == 422
    status, body = await ready.api("POST", "/api/templates", json={"name": "Звук", "events": [event(sound=9999)]})
    assert status == 400 and body["detail"]["code"] == "unknown_sound"
    status, body = await ready.api("POST", "/api/templates", json={"name": "Цвет", "color": "red", "events": []})
    assert status == 422


async def test_delete_protection_and_force(ready: Harness):
    ids = await sounds(ready)
    status, created = await ready.api("POST", "/api/templates", json={
        "name": "Для календаря", "events": [event(sound=ids["Стандартный звонок"])]})
    await ready.api("PUT", "/api/calendar/range", json={
        "from_date": "2026-09-10", "to_date": "2026-09-11", "day_type": "study", "template_id": created["id"]})
    status, body = await ready.api("DELETE", f"/api/templates/{created['id']}")
    assert status == 409 and body["detail"]["code"] == "in_use" and body["detail"]["dates"] == ["2026-09-10", "2026-09-11"]
    status, _ = await ready.api("DELETE", f"/api/templates/{created['id']}?force=true")
    assert status == 200
    status, calendar = await ready.api("GET", "/api/calendar?from=2026-09-01&to=2026-09-30")
    assert "2026-09-10" not in calendar["days"]


async def test_duplicate_copies_bindings(ready: Harness):
    ids = await sounds(ready)
    _, created = await ready.api("POST", "/api/templates", json={
        "name": "Оригинал", "events": [event(sound=ids["Стандартный звонок"], building_ids=[1])]})
    status, copy = await ready.api("POST", f"/api/templates/{created['id']}/duplicate", json={})
    assert status == 201 and copy["name"] == "Оригинал (копия)"
    assert copy["events"][0]["building_ids"] == [1] and copy["events"][0]["id"] != created["events"][0]["id"]


async def test_every_change_bumps_bundle_version(ready: Harness):
    await node_online(ready, "k1")
    ready.bus.clear()
    before = ready.ctx.bundles.version
    await ready.api("POST", "/api/templates", json={"name": "Ещё", "events": [event()]})
    assert ready.ctx.bundles.version == before + 1
    assert ready.command("sync")[-1]["version"] == before + 1
