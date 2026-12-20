"""Корпуса: справочник, токены, идентификаторы, привязка команд."""
from conftest import Harness, node_online


async def test_create_update_delete(ready: Harness):
    status, body = await ready.api("POST", "/api/buildings", json={
        "name": "  Начальная школа ", "ip": "10.0.0.21", "description": "ул. Школьная, 1",
        "relay_enabled": True, "relay_ms": 1200, "volume": 55})
    assert status == 201
    created = body
    assert created["node_id"] == "k3" and created["name"] == "Начальная школа" and len(created["token"]) == 32
    assert created["status"]["never_seen"] is True and created["status"]["online"] is False

    status, body = await ready.api("PUT", f"/api/buildings/{created['id']}", json={
        "name": "Начальная школа", "node_id": "primary", "volume": 60})
    assert status == 200 and body["node_id"] == "primary" and body["volume"] == 60
    # retained-конфиг уходит контроллеру при каждом изменении
    configs = [p for topic, p, _retain in ready.bus.messages if topic.endswith("/config") and p]
    assert configs[-1]["node"] == "primary" and configs[-1]["volume"] == 60
    assert configs[-1]["audio_rate"] == 22050 and configs[-1]["tz_offset_min"] == 180

    status, _ = await ready.api("DELETE", f"/api/buildings/{created['id']}")
    assert status == 200
    assert (await ready.api("GET", "/api/buildings"))[1].__len__() == 2


async def test_node_id_must_be_unique_and_valid(ready: Harness):
    status, body = await ready.api("POST", "/api/buildings", json={"name": "Дубль", "node_id": "k1"})
    assert status == 409 and body["detail"]["code"] == "duplicate"
    status, body = await ready.api("POST", "/api/buildings", json={"name": "Плохой", "node_id": "Bad ID"})
    assert status == 422
    status, body = await ready.api("POST", "/api/buildings", json={"name": "Плохой IP", "ip": "10.0"})
    assert status == 422 and "IPv4" in body["detail"]["message"]


async def test_unknown_controller_is_reported(ready: Harness):
    await node_online(ready, "ghost", ip="10.0.0.99")
    status, nodes = await ready.api("GET", "/api/dashboard")
    ghost = next(n for n in nodes["nodes"] if n["node_id"] == "ghost")
    assert ghost["unknown"] is True and ghost["online"] is True
    status, logs = await ready.api("GET", "/api/logs?event=node.unknown")
    assert logs["total"] == 1 and "ghost" in logs["items"][0]["message"]


async def test_online_status_and_watchdog(ready: Harness):
    await node_online(ready, "k1", temp=48.5, fw="1.2.3")
    status, nodes = await ready.api("GET", "/api/dashboard")
    node = next(n for n in nodes["nodes"] if n["node_id"] == "k1")
    assert node["online"] and node["temp"] == 48.5 and node["fw"] == "1.2.3" and node["bundle_actual"]
    assert nodes["counts"] == {"buildings": 2, "online": 1}
    status, logs = await ready.api("GET", "/api/logs?event=node.online")
    assert logs["total"] == 1

    # телеметрия пропала больше чем на 3 интервала — контроллер считается офлайн
    ready.ctx.store.data["controller"]["status_interval"] = 5
    ready.state = None
    ready.ctx.state.nodes["k1"].last_seen -= 60
    await ready.ctx.registry.check()
    node = next(n for n in (await ready.api("GET", "/api/dashboard"))[1]["nodes"] if n["node_id"] == "k1")
    assert node["online"] is False
    assert (await ready.api("GET", "/api/logs?event=node.offline"))[1]["total"] == 1


async def test_last_will_marks_offline(ready: Harness):
    await node_online(ready, "k1")
    await ready.bus.feed("schoolbell/node/k1/status", {"online": False})
    node = next(n for n in (await ready.api("GET", "/api/dashboard"))[1]["nodes"] if n["node_id"] == "k1")
    assert node["online"] is False


async def test_commands_skip_offline_nodes(ready: Harness):
    await node_online(ready, "k1")
    status, result = await ready.api("POST", "/api/dashboard/bell", json={})
    assert status == 200
    assert [t["node_id"] for t in result["delivered"]] == ["k1"]
    assert [t["node_id"] for t in result["offline"]] == ["k2"]
    play = ready.command("play")[0]
    assert play["source"] == "manual" and play["label"] == "Ручной звонок" and play["volume"] == 80
    assert play["sound_id"] == (await ready.api("GET", "/api/sounds"))[1][0]["id"] or isinstance(play["sound_id"], int)


async def test_relay_restart_and_token(ready: Harness):
    status, building = await ready.api("POST", "/api/buildings", json={"name": "Релейный", "relay_enabled": True})
    bid = building["id"]
    await node_online(ready, "k3")
    status, body = await ready.api("POST", f"/api/buildings/{bid}/relay", json={"state": "pulse", "ms": 1500})
    assert status == 200
    assert ready.command("relay")[-1] == {"state": "pulse", "ms": 1500, "cmd_id": ready.command("relay")[-1]["cmd_id"], "type": "relay"}
    status, _ = await ready.api("POST", f"/api/buildings/{bid}/restart")
    assert status == 200 and ready.command("restart")
    status, body = await ready.api("POST", f"/api/buildings/{bid}/token")
    assert status == 200 and body["token"] != building["token"]


async def test_node_with_old_bundle_gets_sync_on_connect(ready: Harness):
    await node_online(ready, "k1", bundle=0)
    sync = ready.command("sync")
    assert len(sync) == 1 and sync[0]["version"] == ready.ctx.bundles.version


async def test_alarm_is_resent_to_reconnected_node(ready: Harness):
    await ready.api("POST", "/api/dashboard/emergency", json={"mode": "alarm", "active": True})
    ready.bus.clear()
    await node_online(ready, "k1", bundle=ready.ctx.bundles.version)
    alarms = ready.command("alarm")
    assert len(alarms) == 1 and alarms[0]["state"] == "on"
