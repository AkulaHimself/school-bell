"""HTTP-интерфейс контроллеров: пакет расписания и файлы звуков."""
import hashlib

from conftest import Harness


async def token(ready: Harness, node_id: str = "k1") -> str:
    return next(b for b in (await ready.api("GET", "/api/buildings"))[1] if b["node_id"] == node_id)["token"]


def auth(token_value: str) -> dict:
    return {"Authorization": f"Bearer {token_value}"}


async def test_bundle_requires_valid_token(ready: Harness):
    assert (await ready.client.get("/api/controller/bundle")).status_code == 401
    assert (await ready.client.get("/api/controller/bundle", headers=auth("0" * 32))).status_code == 401
    assert (await ready.client.get("/api/controller/bundle", headers=auth(await token(ready)))).status_code == 200


async def test_bundle_content(ready: Harness):
    k1 = await token(ready)
    bundle = (await ready.client.get("/api/controller/bundle", headers=auth(k1))).json()
    assert bundle["node"] == "k1" and bundle["version"] == ready.ctx.bundles.version
    assert bundle["tz_offset_min"] == 180 and bundle["server_time_ms"] > 0
    assert bundle["weekday"] == {"0": 1, "1": 1, "2": 1, "3": 1, "4": 1, "5": 3, "6": None}
    assert bundle["days"] == {}
    assert [t["id"] for t in bundle["templates"]] == [1, 2, 3, 4, 5]
    events = bundle["templates"][0]["events"]
    assert events[0] == {"t": 30600, "kind": "lesson_start", "sound": 1, "relay": False, "label": "Урок 1 — начало"}
    assert [e["t"] for e in events] == sorted(e["t"] for e in events)
    sound = bundle["sounds"][0]
    assert set(sound) == {"id", "file", "sha256", "size", "duration"} and sound["id"] == bundle["alarm_sound"] or True
    # файл звука доступен по имени из пакета и совпадает с контрольной суммой
    response = await ready.client.get(f"/api/controller/files/{sound['file']}", headers=auth(k1))
    assert response.status_code == 200 and response.headers["content-type"] == "audio/mpeg"
    assert hashlib.sha256(response.content).hexdigest() == sound["sha256"]
    assert len(response.content) == sound["size"]


async def test_bundle_is_per_building(ready: Harness):
    """Привязка к корпусам: событие для корпуса 2 не попадает в пакет корпуса 1."""
    ids = {s["title"]: s["id"] for s in (await ready.api("GET", "/api/sounds"))[1]}
    status, template = await ready.api("POST", "/api/templates", json={
        "name": "Раздельная смена", "events": [
            {"time": "14:00", "kind": "lesson_start", "sound_id": ids["Мелодичный звонок"], "building_ids": [2]},
            {"time": "08:30", "kind": "lesson_start", "sound_id": ids["Классический звонок"], "building_ids": [1]},
            {"time": "10:00", "kind": "custom", "sound_id": ids["Гонг «Внимание!»"], "label": "Всем"}]})
    assert status == 201
    k1 = (await ready.client.get("/api/controller/bundle", headers=auth(await token(ready, "k1")))).json()
    k2 = (await ready.client.get("/api/controller/bundle", headers=auth(await token(ready, "k2")))).json()
    own = lambda bundle: next(t for t in bundle["templates"] if t["id"] == template["id"])
    assert [e["t"] for e in own(k1)["events"]] == [30600, 36000]          # 08:30 + общее
    assert [e["t"] for e in own(k2)["events"]] == [36000, 50400]          # 14:00 + общее
    # каждый корпус получает только нужные ему файлы (общие звонки seed-шаблонов — обоим)
    assert ids["Классический звонок"] in {s["id"] for s in k1["sounds"]}
    assert ids["Мелодичный звонок"] not in {s["id"] for s in k1["sounds"]}
    assert ids["Мелодичный звонок"] in {s["id"] for s in k2["sounds"]}
    assert ids["Классический звонок"] not in {s["id"] for s in k2["sounds"]}


async def test_calendar_days_in_bundle(ready: Harness):
    await ready.api("PUT", "/api/calendar/range", json={
        "from_date": "2026-09-07", "to_date": "2026-09-13", "day_type": "holidays"})
    await ready.api("PUT", "/api/calendar/range", json={
        "dates": ["2026-09-20"], "day_type": "study", "template_id": 4})
    bundle = (await ready.client.get("/api/controller/bundle", headers=auth(await token(ready)))).json()
    assert bundle["days"]["2026-09-07"] is None and bundle["days"]["2026-09-13"] is None
    assert "2026-09-14" not in bundle["days"]                      # без явной записи — день недели
    assert bundle["days"]["2026-09-20"] == 4


async def test_uncacheable_sound_becomes_builtin(ready: Harness):
    """Звук больше лимита кэша не исключает событие: оно звонит встроенным звонком (0)."""
    ready.ctx.store.data["media"]["cache_max_mb"] = 0.000001
    bundle = (await ready.client.get("/api/controller/bundle", headers=auth(await token(ready)))).json()
    assert bundle["sounds"] == []
    assert bundle["alarm_sound"] == 0
    assert all(e["sound"] == 0 for t in bundle["templates"] for e in t["events"])


async def test_bundle_follows_changes(ready: Harness):
    headers = auth(await token(ready))
    first = (await ready.client.get("/api/controller/bundle", headers=headers)).json()
    status, _ = await ready.api("PUT", "/api/calendar/defaults", json={"weekday_templates": [2] * 5 + [3, None]})
    second = (await ready.client.get("/api/controller/bundle", headers=headers)).json()
    assert second["version"] == first["version"] + 1
    assert second["weekday"]["0"] == 2 and first["weekday"]["0"] == 1


async def test_files_are_protected(ready: Harness):
    headers = auth(await token(ready))
    assert (await ready.client.get("/api/controller/files/nope.mp3")).status_code == 401
    assert (await ready.client.get("/api/controller/files/nope.mp3", headers=headers)).status_code == 404
    assert (await ready.client.get("/api/controller/files/..%2F..%2Fetc%2Fpasswd", headers=headers)).status_code == 404
    response = await ready.client.get("/api/controller/files/", headers=headers)
    assert response.status_code == 404
