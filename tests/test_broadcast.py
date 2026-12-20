"""Голосовое вещание: WebSocket микрофона → RTP/UDP, джинглы, права доступа."""
import asyncio
import struct

from conftest import ASGIWebSocket, Harness, cookie_of, free_udp_port, node_online, wait_for

FRAME = b"\x01\x00" * 441          # 20 мс PCM s16le моно 22050 Гц


class Collector(asyncio.DatagramProtocol):
    def __init__(self) -> None:
        self.packets: list[bytes] = []

    def datagram_received(self, data: bytes, addr) -> None:
        self.packets.append(data)


async def udp_listener(port: int):
    transport, protocol = await asyncio.get_running_loop().create_datagram_endpoint(
        Collector, local_addr=("127.0.0.1", port))
    return transport, protocol


def rtp(packet: bytes) -> tuple[int, int, int, int]:
    """(версия+PT, номер, метка времени, SSRC)."""
    first, _pt, seq, ts, ssrc = struct.unpack("!BBHII", packet[:12])
    return first, seq, ts, ssrc


async def test_live_voice_stream(ready: Harness):
    port = free_udp_port()
    status, _ = await ready.api("PUT", "/api/settings", json={"stream": {"port": port}})
    assert status == 200
    await node_online(ready, "k1", ip="127.0.0.1")
    await node_online(ready, "k2", ip="127.0.0.1")
    transport, listener = await udp_listener(port)
    ready.bus.clear()

    ws = await ASGIWebSocket(ready.app, "/api/broadcast/ws?targets=1", cookie_of(ready.client)).connect()
    hello = await ws.receive_json()
    assert hello["type"] == "ready" and hello["rate"] == 22050 and hello["frame_bytes"] == 882
    assert hello["targets"] == ["Корпус 1"]
    stage = await ws.receive_json()
    assert stage == {"type": "stage", "stage": "live", "rate": 22050, "frame_ms": 20}
    assert len(ready.command("audio")) == 1           # только выбранный корпус
    on = ready.command("audio")[0]
    assert on["state"] == "on" and on["mode"] == "unicast" and on["port"] == port and on["rate"] == 22050

    for _ in range(12):
        await ws.send(FRAME)
    assert await wait_for(lambda: len(listener.packets) >= 12)
    first, seq, ts, ssrc = rtp(listener.packets[0])
    assert first == 0x80 and ssrc == on["ssrc"] and len(listener.packets[0]) == 12 + 882
    assert [rtp(p)[1] for p in listener.packets[:12]] == [(seq + i) & 0xFFFF for i in range(12)]
    assert [rtp(p)[2] for p in listener.packets[:12]] == [ts + 441 * i for i in range(12)]
    assert listener.packets[0][12:] == FRAME

    status, live = await ready.api("GET", "/api/broadcast/status")
    assert live["live"]["targets"] == ["Корпус 1"]
    await ws.close()
    assert await wait_for(lambda: ready.command("audio")[-1]["state"] == "off")
    assert (await ready.api("GET", "/api/logs?event=broadcast.stop"))[1]["total"] == 1
    transport.close()


async def test_chime_before_microphone(ready: Harness):
    port = free_udp_port()
    await ready.api("PUT", "/api/settings", json={"stream": {"port": port}})
    await node_online(ready, "k1", ip="127.0.0.1")
    transport, listener = await udp_listener(port)
    sound = next(s for s in (await ready.api("GET", "/api/sounds"))[1] if s["title"] == "Короткий звонок")
    ws = await ASGIWebSocket(ready.app, f"/api/broadcast/ws?targets=1&chime={sound['id']}",
                             cookie_of(ready.client)).connect()
    assert (await ws.receive_json())["type"] == "ready"
    stage = await ws.receive_json()
    assert stage["stage"] == "chime" and stage["title"] == "Короткий звонок"
    assert 1500 <= stage["duration_ms"] <= 1700
    # кадры, пришедшие во время гонга, не перебивают его: они уйдут в эфир после
    for _ in range(5):
        await ws.send(FRAME)
    stage = await ws.receive_json(timeout=5)
    assert stage["stage"] == "live"
    # гонг ≈ 80 кадров, затем ровно 5 кадров голоса
    assert await wait_for(lambda: len(listener.packets) >= 85)
    assert len(listener.packets) == 85
    ssrcs = {rtp(p)[3] for p in listener.packets}
    assert len(ssrcs) == 1                            # гонг и голос — одна сессия
    await ws.close()
    transport.close()


async def test_jingle_stream(ready: Harness):
    port = free_udp_port()
    await ready.api("PUT", "/api/settings", json={"stream": {"port": port}})
    await node_online(ready, "k1", ip="127.0.0.1")
    transport, listener = await udp_listener(port)
    sound = next(s for s in (await ready.api("GET", "/api/sounds"))[1] if s["title"] == "Короткий звонок")
    status, body = await ready.api("POST", "/api/broadcast/jingle", json={"sound_id": sound["id"]})
    assert status == 200 and body["targets"] == ["Корпус 1"]
    assert await wait_for(lambda: ready.command("audio")[-1]["state"] == "off", timeout=6)
    # 1600 мс / 20 мс = 80 кадров; неполный остаток отбрасывается
    assert 79 <= len(listener.packets) <= 80
    assert (await ready.api("GET", "/api/logs?event=broadcast.jingle"))[1]["total"] == 1
    status, body = await ready.api("POST", "/api/broadcast/jingle", json={"sound_id": 9999})
    assert status == 404
    transport.close()


async def test_jingle_stops_early(ready: Harness):
    port = free_udp_port()
    await ready.api("PUT", "/api/settings", json={"stream": {"port": port}})
    await node_online(ready, "k1", ip="127.0.0.1")
    transport, listener = await udp_listener(port)
    sound = next(s for s in (await ready.api("GET", "/api/sounds"))[1] if s["title"] == "Гонг «Внимание!»")
    await ready.api("POST", "/api/broadcast/jingle", json={"sound_id": sound["id"]})
    assert await wait_for(lambda: len(listener.packets) >= 10)
    status, body = await ready.api("POST", "/api/broadcast/stop")
    assert status == 200 and body["stopped"] is True
    assert await wait_for(lambda: ready.command("audio")[-1]["state"] == "off")
    assert len(listener.packets) < 120               # 3,2 с = 160 кадров — остановлено раньше
    transport.close()


async def test_websocket_requires_login_and_permission(ready: Harness):
    try:
        await ASGIWebSocket(ready.app, "/api/broadcast/ws?targets=1").connect()
        assert False, "без входа соединение должно закрываться"
    except ConnectionError as exc:
        assert "4401" in str(exc)
    status, role = await ready.api("POST", "/api/roles", json={
        "key": "viewer", "name": "Наблюдатель", "permissions": ["dashboard.view"]})
    assert status == 201
    status, _ = await ready.api("POST", "/api/users", json={
        "username": "viewer", "password": "password123", "role_id": role["id"]})
    assert status == 201
    await ready.api("POST", "/api/auth/logout")
    await ready.api("POST", "/api/auth/login", json={"username": "viewer", "password": "password123"})
    try:
        await ASGIWebSocket(ready.app, "/api/broadcast/ws?targets=1", cookie_of(ready.client)).connect()
        assert False, "без права вещания соединение должно закрываться"
    except ConnectionError as exc:
        assert "4403" in str(exc)


async def test_presets_list(ready: Harness):
    status, presets = await ready.api("GET", "/api/broadcast/presets")
    assert status == 200 and presets[0]["category"] == "jingle"      # джинглы — первыми
    assert all("too_long" in p and "duration" in p for p in presets)
