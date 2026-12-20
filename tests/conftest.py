"""Общие приспособления тестов: приложение с фейковым брокером и управляемыми часами."""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from bell.config import Settings
from bell.main import create_app
from bell.services.bus import FakeBus

PASSWORD = "password123"
ADMIN = {"username": "admin", "password": PASSWORD, "full_name": "Администратор Тестовый",
         "school_name": "Тестовая школа", "buildings_count": 2, "ip_start": "10.0.0.11"}


class Clock:
    """Часы планировщика: реальное время не идёт, тесты двигают его сами."""

    def __init__(self, start: datetime | None = None) -> None:
        # вторник 1 сентября 2026, 07:00 по Москве — до первого звонка (08:30)
        self.now = start or datetime(2026, 9, 1, 4, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@dataclass
class Harness:
    app: object
    ctx: object
    bus: FakeBus
    clock: Clock
    client: AsyncClient
    extra: dict = field(default_factory=dict)

    async def api(self, method: str, path: str, **kwargs):
        """Запрос от имени вошедшего пользователя; возвращает (статус, тело)."""
        if "json" in kwargs and method.lower() == "delete":
            # httpx не принимает тело в .delete() — шлём через request()
            response = await self.client.request("DELETE", path, json=kwargs["json"])
        else:
            response = await getattr(self.client, method.lower())(path, **kwargs)
        try:
            body = response.json()
        except ValueError:
            body = response.text
        return response.status_code, body

    def command(self, suffix: str) -> list[dict]:
        """Последние отправленные команды с заданным типом."""
        return [payload for _topic, payload in self.bus.published(f"/{suffix}")]


def free_udp_port() -> int:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
async def harness(tmp_path):
    env = Settings.load({"BELL_DATA_DIR": str(tmp_path / "data"), "BELL_MQTT_DISABLE": "1"})
    clock = Clock()
    bus = FakeBus()
    app = create_app(env, bus=bus, clock=clock)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            h = Harness(app, app.state.ctx, bus, clock, client)
            h.extra["env"] = env
            h.extra["transport"] = transport      # для вторых клиентов (другие пользователи)
            yield h


@pytest.fixture
async def ready(harness):
    """Система после мастера настройки, с вошедшим администратором."""
    status, _ = await harness.api("POST", "/api/setup", json=ADMIN)
    assert status == 201
    status, _ = await harness.api("POST", "/api/auth/login",
                                  json={"username": ADMIN["username"], "password": PASSWORD})
    assert status == 200
    harness.bus.clear()
    return harness


async def wait_for(predicate, timeout: float = 3.0, step: float = 0.02):
    """Ждёт выполнения условия (фоновые задачи: планировщик, RTP, MQTT); условие может быть корутиной."""
    import inspect
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if inspect.isawaitable(value):
            value = await value
        if value:
            return value
        if time.monotonic() >= deadline:
            return predicate()
        await asyncio.sleep(step)


async def node_online(harness, node_id: str = "k1", ip: str = "10.0.0.11", bundle: int | None = None, **extra) -> dict:
    """Контроллер выходит в эфир: статус через MQTT так, как его прислал бы брокер."""
    status = {"online": True, "node": node_id, "ip": ip, "fw": "1.0.0", "boot": 1, "uptime": 100,
              "heap": 200000, "temp": 40, "rtc": True, "time_synced": True, "relay": False,
              "playing": "idle", "bundle": harness.ctx.bundles.version, "volume": 80,
              "cache_ids": [], "cache_free": 1000, "offline": False}
    status.update(extra)
    if bundle is not None:
        status["bundle"] = bundle
    await harness.bus.feed(f"schoolbell/node/{node_id}/status", status)
    return status


class ASGIWebSocket:
    """Минимальный клиент WebSocket поверх ASGI-приложения (без сети)."""

    def __init__(self, app, path: str, cookie: str | None = None) -> None:
        self.app, self.path, self.cookie = app, path, cookie
        self._incoming: asyncio.Queue = asyncio.Queue()
        self._outgoing: asyncio.Queue = asyncio.Queue()
        self.accepted = asyncio.Event()
        self.closed = False
        self._task = None

    async def connect(self) -> "ASGIWebSocket":
        headers = [(b"host", b"test")]
        if self.cookie:
            headers.append((b"cookie", f"bell_session={self.cookie}".encode()))
        scope = {"type": "websocket", "path": self.path.split("?")[0],
                 "query_string": self.path.partition("?")[2].encode(), "headers": headers,
                 "client": ("127.0.0.1", 50000), "subprotocols": [], "asgi": {"version": "3.0"}}
        # рукопожатие ASGI: клиент первым отправляет websocket.connect
        self._incoming.put_nowait({"type": "websocket.connect"})
        self._task = asyncio.create_task(self.app(scope, self._incoming.get, self._outgoing.put))
        message = await asyncio.wait_for(self._outgoing.get(), 5)
        if message["type"] == "websocket.close":
            self.closed = True
            raise ConnectionError(f"websocket closed: {message}")
        self.accepted.set()
        return self

    async def send(self, data) -> None:
        """Клиент → сервер: по спецификации ASGI тип сообщения — websocket.receive."""
        if isinstance(data, (bytes, bytearray)):
            await self._incoming.put({"type": "websocket.receive", "bytes": bytes(data)})
        else:
            await self._incoming.put({"type": "websocket.receive", "text": str(data)})

    async def receive(self, timeout: float = 5.0) -> dict:
        message = await asyncio.wait_for(self._outgoing.get(), timeout)
        if message["type"] == "websocket.close":
            self.closed = True
        return message

    async def receive_json(self, timeout: float = 5.0) -> dict:
        message = await self.receive(timeout)
        assert message["type"] == "websocket.send", message
        return json.loads(message["text"])

    async def close(self) -> None:
        if not self.closed:
            await self._incoming.put({"type": "websocket.disconnect", "code": 1000})
            await asyncio.wait_for(self._task, 5)


def cookie_of(client: AsyncClient, name: str = "bell_session") -> str | None:
    for key, value in client.cookies.items():
        if key == name:
            return value
    return None
