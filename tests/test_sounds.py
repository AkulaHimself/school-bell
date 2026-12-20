"""Аудиотека: загрузка, конвертация, обрезка, защита от удаления, диапазонные запросы."""
import asyncio

from conftest import Harness, node_online


async def make_wav(seconds: float = 3.0, rate: int = 44100) -> bytes:
    """Генерирует WAV синусоидой через ffmpeg — как будто пользователь загрузил файл."""
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
        "-ac", "1", "-ar", str(rate), "-f", "wav", "pipe:1",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await proc.communicate()
    assert proc.returncode == 0, err
    return out


async def upload(ready: Harness, data: bytes, name: str = "fanfare.wav", **form):
    return await ready.api("POST", "/api/sounds", files={"file": (name, data, "audio/wav")}, data=form)


async def test_upload_converts_to_controller_format(ready: Harness):
    status, sound = await upload(ready, await make_wav(3.0), title="Фанфары", category="music")
    assert status == 201, sound
    assert sound["title"] == "Фанфары" and sound["category"] == "music"
    assert abs(sound["duration"] - 3000) < 120 and abs(sound["source_duration"] - 3000) < 120
    assert sound["trim_start"] == 0 and sound["trim_end"] is None
    assert sound["size"] > 1000 and len(sound["sha256"]) == 64 and sound["is_system"] is False
    assert sound["cache"] == {"cached_on": [], "missing_on": []}       # ни один контроллер ещё не в сети
    assert sound["cacheable"] is True
    ctx = ready.ctx
    cache = ctx.media.cache_path(sound["file"])
    assert cache.is_file() and cache.stat().st_size == sound["size"]
    assert ctx.media.original_path(sound["id"], "wav").is_file()
    assert ctx.media.master_path(sound["id"]).is_file()
    info = await ctx.media.probe(cache)
    assert info["sample_rate"] == 22050 and info["channels"] == 1       # формат контроллера
    assert f"{sound['id']}_{sound['sha256'][:16]}.mp3" == sound["file"]


async def test_default_title_from_filename(ready: Harness):
    status, sound = await upload(ready, await make_wav(1.0))
    assert status == 201 and sound["title"] == "fanfare"


async def test_rejects_non_audio_and_empty(ready: Harness):
    status, body = await upload(ready, b"this is not audio at all", name="note.txt")
    assert status == 400 and body["detail"]["code"] == "bad_audio"
    status, body = await upload(ready, b"", name="empty.mp3")
    assert status == 400 and body["detail"]["code"] == "empty"
    status, body = await upload(ready, await make_wav(1.0), category="weird")
    assert status == 400 and body["detail"]["code"] == "bad_category"


async def test_upload_size_limit(ready: Harness):
    await ready.api("PUT", "/api/settings", json={"media": {"max_upload_mb": 1}})
    status, body = await upload(ready, await make_wav(30))             # ≈2,6 МБ WAV
    assert status == 413 and body["detail"]["code"] == "too_large"


async def test_trim_rebuilds_fragment(ready: Harness):
    _, before = await upload(ready, await make_wav(5.0), title="Песня")
    await node_online(ready, "k1")
    status, after = await ready.api("PUT", f"/api/sounds/{before['id']}", json={
        "title": "Песня (припев)", "category": "bell", "trim_start_ms": 1500, "trim_end_ms": 4500})
    assert status == 200, after
    assert abs(after["duration"] - 3000) < 150 and after["source_duration"] == before["source_duration"]
    assert after["sha256"] != before["sha256"] and after["file"] != before["file"]
    assert not ready.ctx.media.cache_path(before["file"]).exists()      # старый файл убран
    assert ready.ctx.media.cache_path(after["file"]).is_file()
    assert after["title"] == "Песня (припев)" and after["category"] == "bell"
    # пересборка отражается в журнале и в версии пакета
    assert (await ready.api("GET", "/api/logs?event=sound.update"))[1]["total"] == 1
    assert ready.command("sync")[-1]["version"] == ready.ctx.bundles.version


async def test_trim_validation(ready: Harness):
    _, sound = await upload(ready, await make_wav(2.0))
    status, body = await ready.api("PUT", f"/api/sounds/{sound['id']}", json={
        "title": "x", "category": "bell", "trim_start_ms": 1900, "trim_end_ms": 5000})
    assert status == 400 and body["detail"]["code"] == "bad_trim"
    status, body = await ready.api("PUT", f"/api/sounds/{sound['id']}", json={
        "title": "x", "category": "bell", "trim_start_ms": 100, "trim_end_ms": 300})
    assert status == 422                                                 # короче 0,3 с


async def test_range_requests(ready: Harness):
    _, sound = await upload(ready, await make_wav(2.0))
    path = f"/api/sounds/{sound['id']}/audio"
    response = await ready.client.get(path)
    assert response.status_code == 200 and len(response.content) == sound["size"]
    assert response.headers["etag"] == f'"{sound["sha256"][:32]}"'
    assert response.headers["accept-ranges"] == "bytes"
    response = await ready.client.get(path, headers={"Range": "bytes=100-199"})
    assert response.status_code == 206 and len(response.content) == 100
    assert response.headers["content-range"] == f"bytes 100-199/{sound['size']}"
    response = await ready.client.get(path, headers={"Range": "bytes=99999999-"})
    assert response.status_code == 416
    response = await ready.client.get(f"/api/sounds/{sound['id']}/source")
    assert response.status_code == 200 and len(response.content) > sound["size"]


async def test_usage_protects_from_deletion(ready: Harness):
    _, sound = await upload(ready, await make_wav(2.0), title="Особый звонок")
    status, template = await ready.api("POST", "/api/templates", json={
        "name": "С звуком", "events": [{"time": "10:00", "kind": "custom", "sound_id": sound["id"], "label": "Тест"}]})
    assert status == 201
    status, body = await ready.api("DELETE", f"/api/sounds/{sound['id']}")
    assert status == 409 and body["detail"]["code"] == "in_use"
    assert body["detail"]["events"] == 1 and body["detail"]["templates"] == ["С звуком"]
    status, _ = await ready.api("DELETE", f"/api/sounds/{sound['id']}?force=true")
    assert status == 200
    _, stored = await ready.api("GET", f"/api/templates/{template['id']}")
    fallback = next(s for s in (await ready.api("GET", "/api/sounds"))[1] if s["title"] == "Стандартный звонок")
    assert stored["events"][0]["sound_id"] == fallback["id"]           # событие не осталось без звука
    assert not ready.ctx.media.cache_path(sound["file"]).exists()


async def test_system_sound_is_protected(ready: Harness):
    sounds = (await ready.api("GET", "/api/sounds"))[1]
    system = next(s for s in sounds if s["is_system"])
    status, body = await ready.api("DELETE", f"/api/sounds/{system['id']}")
    assert status == 409 and body["detail"]["code"] == "system_sound"


async def test_cache_status_follows_controllers(ready: Harness):
    sounds = (await ready.api("GET", "/api/sounds"))[1]
    bell = next(s for s in sounds if s["title"] == "Стандартный звонок")
    await node_online(ready, "k1", cache_ids=[bell["id"]])
    await node_online(ready, "k2", cache_ids=[])
    _, updated = await ready.api("GET", f"/api/sounds/{bell['id']}")
    assert updated["cache"] == {"cached_on": ["Корпус 1"], "missing_on": ["Корпус 2"]}


async def test_jingle_category_is_streamable(ready: Harness):
    _, sound = await upload(ready, await make_wav(2.0), title="Начало линейки", category="jingle")
    presets = (await ready.api("GET", "/api/broadcast/presets"))[1]
    assert any(p["id"] == sound["id"] and p["category"] == "jingle" for p in presets)
