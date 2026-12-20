"""Интеграция: настоящий брокер MQTT + настоящий MQTT-клиент сервера + симулятор контроллера.

Проверяет путь, который в эксплуатации замыкает ESP32: телеметрия → статус в панели,
пакет расписания по HTTP, команды play / alarm, RTP-поток, Last Will, автономный режим.
Последний тест — «как в эксплуатации»: uvicorn, брокер и симулятор отдельным процессом.
"""
import asyncio
import json
import signal
import socket
import sys
import wave
from pathlib import Path

import aiomqtt
import httpx
import uvicorn
from amqtt.broker import Broker
from httpx import ASGITransport, AsyncClient

from bell.config import Settings
from bell.main import create_app
from conftest import ADMIN, PASSWORD, ASGIWebSocket, Clock, Harness, cookie_of, wait_for
from tools.simulator.controller import Controller

FRAME = b"\x01\x00" * 441          # 20 мс PCM s16le моно 22050 Гц
ROOT = Path(__file__).resolve().parent.parent


def free_port(kind=socket.SOCK_STREAM) -> int:
    with socket.socket(socket.AF_INET, kind) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def start_broker(port: int | None = None) -> tuple[Broker, int]:
    port = port or free_port()
    instance = Broker({
        "listeners": {"default": {"type": "tcp", "bind": f"127.0.0.1:{port}"}},
        "sys_interval": 0,
        "topic-check": {"enabled": False},
        "auth": {"allow-anonymous": True},
    })
    await instance.start()
    return instance, port


async def read_retained(broker_port: int, topic: str) -> dict:
    """Читает сообщение топика как сторонний клиент брокера."""
    async with aiomqtt.Client("127.0.0.1", broker_port) as client:
        await client.subscribe(topic)
        async for message in client.messages:                  # retained приходит первым
            return json.loads(message.payload)
    raise AssertionError("брокер не вернул сообщение")


def env_for(tmp_path, broker_port: int, **extra) -> Settings:
    return Settings.load({"BELL_DATA_DIR": str(tmp_path / "data"), "BELL_MQTT_HOST": "127.0.0.1",
                          "BELL_MQTT_PORT": str(broker_port), **extra})


async def test_retained_heartbeat_and_graceful_shutdown(tmp_path):
    broker, port = await start_broker()
    try:
        app = create_app(env_for(tmp_path, port))
        async with app.router.lifespan_context(app):
            ctx = app.state.ctx
            assert await wait_for(lambda: ctx.bus.connected, timeout=10), "сервер не подключился к брокеру"
            data = await read_retained(port, "schoolbell/heartbeat")
            assert data["online"] is True and data["version"] == ctx.bundles.version
        # при корректной остановке Last Will брокера не срабатывает — сервер объявляет об этом сам
        assert (await read_retained(port, "schoolbell/heartbeat"))["online"] is False
    finally:
        await broker.shutdown()


async def test_panel_works_while_broker_is_down_and_reconnects(tmp_path):
    port = free_port()                                    # здесь пока никто не слушает
    app = create_app(env_for(tmp_path, port))
    broker = None
    try:
        async with app.router.lifespan_context(app):
            ctx = app.state.ctx
            await asyncio.sleep(1.5)
            assert ctx.bus.connected is False and ctx.state.mqtt_error
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                assert (await client.get("/api/meta")).status_code == 200    # панель жива без брокера
                assert (await client.post("/api/setup", json={**ADMIN, "buildings_count": 1})).status_code == 201
                await client.post("/api/auth/login", json={"username": "admin", "password": PASSWORD})
                result = (await client.post("/api/dashboard/bell", json={})).json()
                assert result["delivered"] == [] and result["failed"]         # без брокера команды не уходят
            broker, _same_port = await start_broker(port)      # брокер появился
            assert await wait_for(lambda: ctx.bus.connected, timeout=45)     # переподключился сам
            data = await read_retained(port, "schoolbell/heartbeat")
            assert data["online"] is True
    finally:
        if broker is not None:
            await broker.shutdown()


async def test_roundtrip_with_simulator(tmp_path):
    broker, port = await start_broker()
    sim = None
    try:
        clock = Clock()
        app = create_app(env_for(tmp_path, port), clock=clock)
        transport = ASGITransport(app=app)
        async with app.router.lifespan_context(app):
            ctx = app.state.ctx
            assert await wait_for(lambda: ctx.bus.connected, timeout=10), ctx.state.mqtt_error
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                h = Harness(app, ctx, None, clock, client)

                async def journal_total(**params) -> int:
                    query = "&".join(f"{key}={value}" for key, value in params.items())
                    return (await h.api("GET", f"/api/logs?{query}"))[1]["total"]

                await h.api("POST", "/api/setup", json={**ADMIN, "buildings_count": 1, "ip_start": "127.0.0.1"})
                await h.api("POST", "/api/auth/login", json={"username": "admin", "password": PASSWORD})
                token = (await h.api("GET", "/api/buildings"))[1][0]["token"]
                udp_port = free_port(socket.SOCK_DGRAM)
                assert (await h.api("PUT", "/api/settings", json={"stream": {"port": udp_port}}))[0] == 200
                sim = Controller(node="k1", token=token, server="http://test", mqtt_host="127.0.0.1",
                                 mqtt_port=port, ip="127.0.0.1", port=udp_port,
                                 quiet=True, http_transport=transport)
                task = asyncio.create_task(sim.run())

                def k1():
                    return ctx.state.nodes.get("k1")

                await wait_for(lambda: k1() and k1().online, timeout=10)   # телеметрия дошла по MQTT
                node = k1()
                assert node.status["ip"] == "127.0.0.1"
                # пакет расписания скачан по HTTP, звуки легли «во flash»
                await wait_for(lambda: sim.bundle_version == ctx.bundles.version and len(sim.cache) == 3)
                assert sim.bundle["node"] == "k1"
                await wait_for(lambda: ctx.registry.node_dict(node)["bundle_actual"])

                # ручной звонок: команда дошла, подтверждение вернулось
                await h.api("POST", "/api/dashboard/bell", json={})
                await wait_for(lambda: node.last_ack and node.last_ack["type"] == "play")
                assert node.last_ack["ok"] is True

                # звонок по расписанию: команда приходит заранее, старт — точно в at
                clock.advance(5400 - 0.2)
                await ctx.scheduler.tick()
                await wait_for(lambda: "2026-09-01:30600" in sim.rung)
                await wait_for(lambda: 100 < node.last_ack["delta_ms"] < 300)

                # живой голос: WebSocket → RTP → контроллер
                await wait_for(lambda: sim.playing == "idle")
                ws = await ASGIWebSocket(app, "/api/broadcast/ws?targets=1", cookie_of(client)).connect()
                assert (await ws.receive_json())["type"] == "ready"
                assert (await ws.receive_json())["stage"] == "live"
                for _ in range(30):
                    await ws.send(FRAME)
                await ws.close()
                await wait_for(lambda: len(sim.sessions) == 1)
                assert sim.sessions[0]["packets"] == 30 and sim.sessions[0]["lost"] == 0
                assert abs(sim.sessions[0]["seconds"] - 0.6) < 0.03

                # джингл: сервер сам декодирует файл и отправляет потоком
                sound = next(s for s in (await h.api("GET", "/api/sounds"))[1] if s["title"] == "Короткий звонок")
                await h.api("POST", "/api/broadcast/jingle", json={"sound_id": sound["id"]})
                await wait_for(lambda: len(sim.sessions) == 2, timeout=8)
                assert abs(sim.sessions[1]["seconds"] - 1.6) < 0.1
                await wait_for(lambda: journal_total(event="broadcast.jingle") == 1)

                # тревога включается и снимается
                await h.api("POST", "/api/dashboard/emergency", json={"mode": "alarm", "active": True})
                await wait_for(lambda: sim.alarm)
                await h.api("POST", "/api/dashboard/emergency", json={"mode": "alarm", "active": False})
                await wait_for(lambda: not sim.alarm)

                # журнал контроллера попадает в общий журнал сервера
                async def controller_logs() -> bool:
                    return await journal_total(category="controller") >= 3

                await wait_for(controller_logs)

                # Last Will контроллера: брокер объявил его отключённым — панель видит «офлайн»
                async with aiomqtt.Client("127.0.0.1", port) as intruder:
                    await intruder.publish("schoolbell/node/k1/status", '{"online": false}', qos=1, retain=True)
                await wait_for(lambda: not node.online)
                await wait_for(lambda: node.online, timeout=15)     # очередной статус вернул его в сеть
        # сервер остановился корректно — симулятор сразу уходит в автономию
        await wait_for(lambda: sim.offline, timeout=8)
        task.cancel()
    finally:
        await broker.shutdown()


async def drain(stream, buffer: list[str]) -> None:
    while True:
        line = await stream.readline()
        if not line:
            return
        buffer.append(line.decode("utf-8", errors="replace").rstrip())


async def test_full_stack_over_real_sockets(tmp_path):
    """Настоящий uvicorn, настоящий брокер, симулятор отдельным процессом, настоящий WebSocket."""
    import websockets

    broker, broker_port = await start_broker()
    server_port = free_port()
    app = create_app(env_for(tmp_path, broker_port, BELL_HOST="127.0.0.1", BELL_PORT=str(server_port)))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=server_port, log_level="warning",
                                           loop="asyncio", lifespan="on"))
    serve = asyncio.create_task(server.serve())
    assert await wait_for(lambda: server.started, timeout=40)     # первый старт готовит встроенные звуки
    proc, reader = None, None
    output: list[str] = []
    try:
        base = f"http://127.0.0.1:{server_port}"
        async with httpx.AsyncClient(base_url=base) as client:
            assert (await client.post("/api/setup", json={
                **ADMIN, "buildings_count": 1, "ip_start": "127.0.0.1"})).status_code == 201
            assert (await client.post("/api/auth/login",
                                      json={"username": "admin", "password": PASSWORD})).status_code == 200
            token = (await client.get("/api/buildings")).json()[0]["token"]
            udp_port = free_port(socket.SOCK_DGRAM)
            assert (await client.put("/api/settings", json={"stream": {"port": udp_port}})).status_code == 200
            wav_path = tmp_path / "voice.wav"
            proc = await asyncio.create_subprocess_exec(
                sys.executable, str(ROOT / "tools" / "simulator" / "controller.py"),
                "--node", "k1", "--token", token, "--server", base, "--mqtt", f"127.0.0.1:{broker_port}",
                "--ip", "127.0.0.1", "--port", str(udp_port), "--wav", str(wav_path),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, cwd=str(ROOT))
            reader = asyncio.create_task(drain(proc.stdout, output))

            async def online() -> bool:
                dashboard = (await client.get("/api/dashboard")).json()
                return dashboard["nodes"][0]["online"]

            await wait_for(online, timeout=10)

            # голос «из браузера»: настоящий WebSocket с cookie сессии
            cookie = client.cookies.get("bell_session")
            async with websockets.connect(f"ws://127.0.0.1:{server_port}/api/broadcast/ws?targets=1",
                                          additional_headers={"Cookie": f"bell_session={cookie}"}) as ws:
                assert json.loads(await ws.recv())["type"] == "ready"
                assert json.loads(await ws.recv())["stage"] == "live"
                for _ in range(50):
                    await ws.send(FRAME)
                await asyncio.sleep(0.4)
            # микрофон закрыт — сессия вещания завершается (сервер даёт хвосту прозвучать)
            async def live_is_over() -> bool:
                return (await client.get("/api/broadcast/status")).json()["live"] is None

            await wait_for(live_is_over, timeout=5)

            # джингл через REST
            sounds = (await client.get("/api/sounds")).json()
            jingle = next(s for s in sounds if s["title"] == "Короткий звонок")
            assert (await client.post("/api/broadcast/jingle", json={"sound_id": jingle["id"]})).status_code == 200
            await asyncio.sleep(2.6)

            proc.send_signal(signal.SIGTERM)                       # корректное завершение допишет WAV
            await asyncio.wait_for(proc.wait(), 10)
            assert proc.returncode == 0, "\n".join(output)[-2000:]
        text = "\n".join(output)
        assert "offline.enter" not in text                          # сервер всё это время был жив
        assert text.count("сессия") >= 2                            # голос и джингл приняты
        with wave.open(str(wav_path)) as recorded:
            assert recorded.getframerate() == 22050 and recorded.getnchannels() == 1
            # 50 кадров голоса + ≈80 кадров джингла (1,6 с) по 441 отсчёту
            assert 125 * 441 <= recorded.getnframes() <= 135 * 441, recorded.getnframes()
    finally:
        if proc is not None and proc.returncode is None:
            proc.kill()
        if reader is not None:
            reader.cancel()
        server.should_exit = True
        await asyncio.wait_for(serve, 15)
        await broker.shutdown()
