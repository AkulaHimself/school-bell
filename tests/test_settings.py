"""Настройки системы: частичное обновление, секреты, побочные эффекты, диагностика."""
from conftest import PASSWORD, Harness, wait_for


async def get_settings(ready: Harness) -> dict:
    return (await ready.api("GET", "/api/settings"))[1]


async def test_partial_update_keeps_other_values(ready: Harness):
    before = await get_settings(ready)
    status, after = await ready.api("PUT", "/api/settings", json={"system": {"school_name": "Лицей №5"}})
    assert status == 200, after
    assert after["system"]["school_name"] == "Лицей №5"
    for key in ("timezone", "session_hours", "log_retention_days"):
        assert after["system"][key] == before["system"][key]
    assert after["mqtt"] == before["mqtt"] and after["stream"] == before["stream"]
    status, body = await ready.api("PUT", "/api/settings", json={})
    assert status == 400 and body["detail"]["code"] == "empty"
    assert (await ready.api("GET", "/api/logs?event=settings.update"))[1]["items"][0]["message"].endswith("system.school_name")


async def test_secrets_are_never_returned(ready: Harness):
    settings = await get_settings(ready)
    assert settings["mqtt"]["password"] == "" and "pass" not in settings["mqtt"]
    assert "ota_password" in settings["controller"]
    await ready.api("PUT", "/api/settings", json={"mqtt": {"password": "broker-secret"}})
    settings = await get_settings(ready)
    assert settings["mqtt"]["password_set"] is True and settings["mqtt"]["password"] == ""
    # пустая строка = оставить прежний, null = очистить
    await ready.api("PUT", "/api/settings", json={"mqtt": {"password": ""}})
    assert ready.ctx.store.get("mqtt", "password") == "broker-secret"
    await ready.api("PUT", "/api/settings", json={"mqtt": {"password": None}})
    assert ready.ctx.store.get("mqtt", "password") is None
    assert (await get_settings(ready))["mqtt"]["password_set"] is False
    await ready.api("PUT", "/api/settings", json={"controller": {"ota_password": "ota-pass"}})
    assert ready.ctx.store.get("controller", "ota_password") == "ota-pass"
    await ready.api("PUT", "/api/settings", json={"controller": {"ota_password": None}})
    assert ready.ctx.store.get("controller", "ota_password") is None


async def test_controller_settings_republish_config(ready: Harness):
    ready.bus.clear()
    status, _ = await ready.api("PUT", "/api/settings", json={
        "controller": {"status_interval": 15, "pre_roll_ms": 400, "ntp_server": "10.1.1.5"}})
    assert status == 200
    configs = [p for topic, p, _retain in ready.bus.messages if topic.endswith("/config") and p]
    assert len(configs) == 2                                   # по одному на корпус, retained
    assert all(c["status_interval"] == 15 and c["pre_roll_ms"] == 400 and c["ntp"] == "10.1.1.5" for c in configs)
    assert ready.ctx.registry.timeout() == 3 * 15 + 10          # таймаут офлайна следует за интервалом
    settings = await get_settings(ready)
    assert settings["controller"]["ntp_effective"] == "10.1.1.5"
    status, body = await ready.api("PUT", "/api/settings", json={"controller": {"pre_roll_ms": 10}})
    assert status == 422                                         # меньше такта планировщика нельзя


async def test_stream_settings_are_validated(ready: Harness):
    status, body = await ready.api("PUT", "/api/settings", json={"stream": {"mode": "multicast", "group": "10.0.0.5"}})
    assert status == 422                                         # не multicast-адрес
    status, body = await ready.api("PUT", "/api/settings", json={"stream": {"mode": "multicast", "group": "239.255.42.5", "ttl": 3}})
    assert status == 200 and ready.ctx.store.get("stream", "mode") == "multicast"
    status, body = await ready.api("PUT", "/api/settings", json={"mqtt": {"base_topic": "bell/with/#"}})
    assert status == 422
    status, body = await ready.api("PUT", "/api/settings", json={"mqtt": {"base_topic": "/campus/bells/", "port": 8883}})
    assert status == 200 and ready.ctx.store.get("mqtt", "base_topic") == "campus/bells"


async def test_schedule_and_timezone_affect_bundle(ready: Harness):
    version = ready.ctx.bundles.version
    melody = next(s for s in (await ready.api("GET", "/api/sounds"))[1] if s["title"] == "Мелодичный звонок")
    status, _ = await ready.api("PUT", "/api/settings", json={"schedule": {"alarm_sound_id": melody["id"]}})
    assert status == 200 and ready.ctx.bundles.version == version + 1
    status, _ = await ready.api("PUT", "/api/settings", json={"system": {"timezone": "Asia/Tokyo"}})
    assert status == 200
    assert ready.ctx.store.now().utcoffset().total_seconds() == 9 * 3600
    assert ready.ctx.store.utc_offset_minutes == 540           # уходит в config и в пакет
    assert ready.ctx.bundles.version == version + 2
    status, body = await ready.api("PUT", "/api/settings", json={"system": {"timezone": "Mars/Olympus"}})
    assert status == 422 and "часовой пояс" in body["detail"]["message"]


async def test_media_format_change_recodes_library(ready: Harness):
    before = (await ready.api("GET", "/api/sounds"))[1]
    assert all(s["size"] > 0 for s in before)
    version = ready.ctx.bundles.version
    status, body = await ready.api("PUT", "/api/settings", json={"media": {"sample_rate": 16000, "bitrate": 64}})
    assert status == 200
    progress = await wait_for(lambda: (p := ready.ctx.state.media_rebuild) and not p["running"] and p, timeout=30)
    assert progress["total"] == progress["done"] == len(before)
    after = (await ready.api("GET", "/api/sounds"))[1]
    assert all(a["sha256"] != b["sha256"] for a, b in zip(after, before))      # все файлы пересобраны
    bell = next(s for s in after if s["title"] == "Стандартный звонок")
    info = await ready.ctx.media.probe(ready.ctx.media.cache_path(bell["file"]))
    assert info["sample_rate"] == 16000
    assert ready.ctx.bundles.version == version + 1                              # после перекодирования
    assert (await ready.api("GET", "/api/logs?event=media.rebuild"))[1]["total"] == 1
    me = (await ready.api("GET", "/api/auth/me"))[1]
    assert me["meta"]["audio"]["frame_bytes"] == 640                              # 16000 / 50 × 2


async def test_settings_need_admin_right(ready: Harness):
    duty = next(r for r in (await ready.api("GET", "/api/roles"))[1] if r["key"] == "duty")
    await ready.api("POST", "/api/users", json={
        "username": "dutyuser", "password": PASSWORD, "role_id": duty["id"]})
    await ready.api("POST", "/api/auth/logout")
    await ready.api("POST", "/api/auth/login", json={"username": "dutyuser", "password": PASSWORD})
    assert (await ready.api("GET", "/api/settings"))[0] == 403
    assert (await ready.api("PUT", "/api/settings", json={"system": {"school_name": "x"}}))[0] == 403
    assert (await ready.api("GET", "/api/system/status"))[0] == 403
    assert (await ready.api("POST", "/api/system/sync"))[0] == 200            # кнопка на странице календаря


async def test_system_status_backup_sync(ready: Harness):
    status, state = await ready.api("GET", "/api/system/status")
    assert status == 200
    assert state["version"] and state["ffmpeg"]["ok"] is True
    assert state["db"]["kind"] == "sqlite" and state["db"]["size"] > 0
    assert state["mqtt"]["enabled"] is False                                   # в тестах брокер подменён
    assert state["counts"]["buildings"] == 2 and state["counts"]["sounds"] == 6
    assert state["bundle_version"] == ready.ctx.bundles.version
    assert {"original", "master", "cache"} <= set(state["media"])
    response = await ready.client.get("/api/system/backup")
    assert response.status_code == 200
    assert response.content.startswith(b"SQLite format 3\x00")
    assert "school-bell-" in response.headers["content-disposition"]
    status, result = await ready.api("POST", "/api/system/sync")
    assert status == 200 and result["version"] == ready.ctx.bundles.version
    assert result["offline"] and result["delivered"] == []                     # контроллеры офлайн
    assert (await ready.api("GET", "/api/logs?event=schedule.sync"))[1]["total"] == 1
