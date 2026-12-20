"""Планировщик звонков: точное время старта, «Тишина», опоздания, привязка к корпусам."""
from datetime import datetime, timezone

from conftest import Harness, node_online

# часы тестов стоят на 07:00 МСК вторника 1 сентября 2026; первый звонок — 08:30
FIRST_BELL_MS = int(datetime(2026, 9, 1, 5, 30, tzinfo=timezone.utc).timestamp() * 1000)
SECOND_BELL_MS = int(datetime(2026, 9, 1, 6, 15, tzinfo=timezone.utc).timestamp() * 1000)   # 09:15


async def first_events(ready: Harness) -> list[dict]:
    templates = (await ready.api("GET", "/api/templates"))[1]
    return next(t for t in templates if t["name"] == "Обычный день")["events"]


async def test_fires_before_the_bell_with_exact_start(ready: Harness):
    await node_online(ready, "k1")
    ready.bus.clear()
    event = (await first_events(ready))[0]
    ready.clock.advance(5400 - 0.2)                  # за 200 мс до звонка (pre_roll = 250 мс)
    await ready.ctx.scheduler.tick()
    plays = ready.command("play")
    assert len(plays) == 1
    play = plays[0]
    assert play["at"] == FIRST_BELL_MS               # контроллер стартует ровно в 08:30:00.000
    assert play["ref"] == {"date": "2026-09-01", "t": 30600, "eid": event["id"]}
    assert play["source"] == "schedule" and play["label"] == "Урок 1 — начало"
    assert play["volume"] == 80 and "relay" not in play
    await ready.ctx.scheduler.tick()                 # повторный такт ничего не шлёт
    assert len(ready.command("play")) == 1
    status, logs = await ready.api("GET", "/api/logs?event=bell.auto")
    assert logs["total"] == 1 and "08:30:00" in logs["items"][0]["message"]


async def test_too_early_sends_nothing(ready: Harness):
    await node_online(ready, "k1")
    ready.clock.advance(5399)
    await ready.ctx.scheduler.tick()
    assert ready.command("play") == []


async def test_silence_skips_bells(ready: Harness):
    await node_online(ready, "k1")
    status, body = await ready.api("POST", "/api/dashboard/emergency",
                                   json={"mode": "silence", "active": True})
    assert status == 200 and body["silence_active"]
    ready.bus.clear()
    ready.clock.advance(5400)
    await ready.ctx.scheduler.tick()
    assert ready.command("play") == []               # режим «Тишина» — звонков нет
    assert (await ready.api("GET", "/api/logs?event=bell.skipped"))[1]["total"] == 1
    status, dashboard = await ready.api("GET", "/api/dashboard")
    assert dashboard["today"]["events"][0]["status"] == "skipped"
    # ручной звонок заблокирован, пока не подтверждён принудительно
    status, body = await ready.api("POST", "/api/dashboard/bell", json={})
    assert status == 409 and body["detail"]["code"] == "silence"
    status, body = await ready.api("POST", "/api/dashboard/bell", json={"force": True})
    assert status == 200 and len(body["delivered"]) == 1
    # режим доживает до перезапуска: хранится в настройках
    assert ready.ctx.store.silence_active(ready.ctx.state.now()) is True


async def test_events_long_past_are_not_rung(ready: Harness):
    """Сервер простоял: звонок, время которого ушло больше чем на 3 с, не наверстывается."""
    await node_online(ready, "k1")
    ready.clock.advance(5400 + 10)
    await ready.ctx.scheduler.tick()
    assert ready.command("play") == []
    assert ready.ctx.scheduler.results[(await first_events(ready))[0]["id"]]["status"] == "missed"
    ready.clock.advance(0.3)                         # следующий (09:15) ещё впереди — на 44 мин 50 с
    await ready.ctx.scheduler.tick()
    assert ready.command("play") == []


async def test_binding_limits_targets(ready: Harness):
    await node_online(ready, "k1")
    await node_online(ready, "k2")
    await ready.api("PUT", "/api/calendar/range", json={
        "from_date": "2026-09-01", "to_date": "2026-09-01", "day_type": "study", "template_id": 2})
    status, template = await ready.api("PUT", "/api/templates/2", json={
        "name": "Сокращённый день — 35 минут",
        "events": [{"id": e["id"], "time": e["time"], "kind": e["kind"], "sound_id": e["sound_id"],
                    "relay": e["relay"], "label": e["label"], "building_ids": [2]}
                   for e in (await first_events(ready))]})
    assert status == 200, template
    ready.bus.clear()
    ready.clock.advance(5400)
    await ready.ctx.scheduler.tick()
    plays = ready.command("play")
    assert len(plays) == 1
    topic = ready.bus.published("/play")[0][0]
    assert topic.endswith("/cmd/k2/play")            # только корпус 2


async def test_holiday_day_is_silent(ready: Harness):
    await node_online(ready, "k1")
    await ready.api("PUT", "/api/calendar/range", json={
        "from_date": "2026-09-01", "to_date": "2026-09-01", "day_type": "holidays"})
    ready.bus.clear()
    ready.clock.advance(5400)
    await ready.ctx.scheduler.tick()
    assert ready.command("play") == []
    status, dashboard = await ready.api("GET", "/api/dashboard")
    assert dashboard["today"]["day_type"] == "holidays" and dashboard["today"]["events"] == []
    assert dashboard["next"]["today"] is False                       # ближайший звонок — завтра
    assert dashboard["next"]["time"] == "08:30:00"


async def test_next_event_on_dashboard(ready: Harness):
    status, dashboard = await ready.api("GET", "/api/dashboard")
    assert dashboard["next"]["today"] is True
    assert dashboard["next"]["time"] == "08:30:00" and dashboard["next"]["label"] == "Урок 1 — начало"
    assert 5399 < dashboard["next"]["in_seconds"] <= 5400
    assert dashboard["today"]["template_name"] == "Обычный день"
    assert [e["status"] for e in dashboard["today"]["events"]] == ["pending"] * 14


async def test_alarm_reaches_all_buildings_and_stops(ready: Harness):
    await node_online(ready, "k1")
    await node_online(ready, "k2")
    status, body = await ready.api("POST", "/api/dashboard/emergency", json={"mode": "alarm", "active": True})
    assert status == 200 and body["alarm_active"] and len(body["result"]["delivered"]) == 2
    alarms = ready.command("alarm")
    assert all(a["state"] == "on" for a in alarms) and all("sound_id" in a for a in alarms)
    ready.clock.advance(5400)
    await ready.ctx.scheduler.tick()
    assert len(ready.command("play")) == 2            # тревога не отменяет расписание
    status, body = await ready.api("POST", "/api/dashboard/emergency", json={"mode": "alarm", "active": False})
    assert body["alarm_active"] is False and ready.command("alarm")[-1]["state"] == "off"


async def test_silence_until_time(ready: Harness):
    status, body = await ready.api("POST", "/api/dashboard/emergency", json={
        "mode": "silence", "active": True, "until": "2026-09-01T07:30:00+03:00"})
    assert status == 200
    ready.clock.advance(2700)                         # 07:30 — режим истёк сам собой
    assert ready.ctx.store.silence_active(ready.ctx.state.now()) is False
    status, body = await ready.api("POST", "/api/dashboard/emergency", json={
        "mode": "silence", "active": True, "until": "2026-09-01T07:00:00+03:00"})
    assert status == 400 and "прошло" in body["detail"]["message"]
