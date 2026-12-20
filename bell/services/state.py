"""Состояние времени выполнения и шина событий для панели (SSE)."""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from ..security import LoginThrottle


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class NodeState:
    """Что сервер знает о контроллере прямо сейчас (не хранится в БД целиком)."""

    building_id: int
    node_id: str
    status: dict = field(default_factory=dict)
    last_seen: float | None = None      # mono() момента последнего сообщения
    online_since: float | None = None   # mono() с которого узел считается онлайн
    online: bool = False
    last_ack: dict | None = None
    acks: list[dict] = field(default_factory=list)   # последние подтверждения команд

    def age(self, mono: Callable[[], float]) -> float | None:
        return None if self.last_seen is None else max(0.0, mono() - self.last_seen)


class RuntimeState:
    """Доступно из любых задач: API, планировщик, MQTT-клиент. Один процесс = одно состояние."""

    def __init__(self, clock: Callable[[], datetime] | None = None,
                 mono: Callable[[], float] | None = None) -> None:
        # clock/mono инъецируются в тестах, чтобы управлять временем планировщика
        self.clock = clock or utcnow
        self.mono = mono or time.time
        self.nodes: dict[str, NodeState] = {}
        self.mqtt_connected: bool = False
        self.mqtt_error: str | None = None
        self.mqtt_last_connect: datetime | None = None
        self.mqtt_reconnects: int = 0
        self.started_at: datetime = utcnow()
        self.ffmpeg_ok: bool = False
        self.ffmpeg_error: str | None = None
        self.broadcast: dict | None = None   # текущая сессия вещания (для индикатора в панели)
        self.login_throttle = LoginThrottle()
        self.media_rebuild: dict | None = None   # ход перекодирования аудиотеки

    def now(self) -> datetime:
        """Текущее время UTC (aware)."""
        value = self.clock()
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class EventBus:
    """Раздаёт события всем подключённым SSE-клиентам; медленный клиент не тормозит остальных."""

    def __init__(self, maxsize: int = 256) -> None:
        self._maxsize = maxsize
        self._subscribers: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=self._maxsize)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def publish(self, event: str, data: Any = None) -> None:
        for queue in list(self._subscribers):
            try:
                queue.put_nowait((event, data))
            except asyncio.QueueFull:
                pass
