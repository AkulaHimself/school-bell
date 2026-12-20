"""Транспорт команд контроллерам.

Bus — общий интерфейс; MqttBus работает с брокером (переподключается сам и не мешает
панели работать, когда брокер недоступен), FakeBus — подмена в тестах и демо-режиме.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any, Awaitable, Callable

from .settings_store import SettingsStore
from .state import EventBus, RuntimeState, utcnow

log = logging.getLogger("bell.mqtt")

HEARTBEAT_INTERVAL = 10.0
PUBLISH_TIMEOUT = 5.0


class BusUnavailable(Exception):
    """Брокер недоступен — команда не отправлена."""


class Bus:
    connected: bool = False

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def restart(self) -> None: ...

    async def publish(self, topic: str, payload: Any, retain: bool = False, qos: int = 1) -> None:
        raise NotImplementedError


def topic_of(base: str, *parts: str) -> str:
    return "/".join([str(base).strip("/"), *parts])


class FakeBus(Bus):
    """Запоминает исходящие команды; feed() имитирует входящее сообщение от контроллера."""

    def __init__(self, handler: Callable[[str, bytes], Awaitable[None]] | None = None) -> None:
        self.handler = handler
        self.connected = True
        self.messages: list[tuple[str, Any, bool]] = []
        self.on_publish: Callable[[str, Any], None] | None = None

    async def start(self) -> None:
        self.connected = True

    async def stop(self) -> None:
        self.connected = False

    async def restart(self) -> None:
        pass

    def topic(self, *parts: str) -> str:
        return topic_of("schoolbell", *parts)

    async def publish(self, topic: str, payload: Any, retain: bool = False, qos: int = 1) -> None:
        if not self.connected:
            raise BusUnavailable("шина отключена")
        self.messages.append((topic, payload, retain))
        if self.on_publish:
            self.on_publish(topic, payload)

    async def feed(self, topic: str, payload: Any) -> None:
        """Вызывает обработчик так, как это сделал бы MQTT-клиент."""
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        if self.handler:
            await self.handler(topic, raw)

    def clear(self) -> None:
        self.messages.clear()

    def published(self, suffix: str = "") -> list[tuple[str, Any]]:
        """Исходящие сообщения, топик которых заканчивается на suffix."""
        return [(topic, payload) for topic, payload, _ in self.messages if topic.endswith(suffix)]


class MqttBus(Bus):
    def __init__(self, store: SettingsStore, state: RuntimeState, events: EventBus,
                 handler: Callable[[str, bytes], Awaitable[None]],
                 on_connect: Callable[[], Awaitable[None]] | None = None) -> None:
        self.store = store
        self.state = state
        self.events = events
        self.handler = handler
        self.on_connect = on_connect
        self.client = None
        self.connected = False
        self._task: asyncio.Task | None = None
        self._heartbeat_task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()

    @property
    def cfg(self) -> dict:
        return self.store.get("mqtt")

    def topic(self, *parts: str) -> str:
        return topic_of(self.cfg["base_topic"], *parts)

    async def start(self) -> None:
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="mqtt-client")
        self._heartbeat_task = asyncio.create_task(self._heartbeat(), name="mqtt-heartbeat")

    async def stop(self) -> None:
        self._stop.set()
        if self.connected:
            # при корректном завершении Last Will брокера не срабатывает — говорим сами,
            # чтобы контроллеры сразу перешли в автономный режим
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.publish(self.topic("heartbeat"), {"online": False}, retain=True), 2.0)
        for task in (self._task, self._heartbeat_task):
            if task:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self.connected = False
        self.state.mqtt_connected = False

    async def restart(self) -> None:
        """Переподключиться с новыми настройками (вызывается после их сохранения)."""
        self._wake.set()

    async def publish(self, topic: str, payload: Any, retain: bool = False, qos: int = 1) -> None:
        client = self.client
        if client is None or not self.connected:
            raise BusUnavailable("нет соединения с MQTT-брокером")
        raw = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False, default=str)
        try:
            # QoS 1 ждёт PUBACK — ограничиваем ожидание, чтобы панель не зависала
            await asyncio.wait_for(client.publish(topic, payload=raw, qos=qos, retain=retain), PUBLISH_TIMEOUT)
        except asyncio.TimeoutError as exc:
            raise BusUnavailable("брокер не подтвердил публикацию") from exc

    # --- внутреннее -------------------------------------------------------------

    def _set_offline(self, error: str | None = None) -> None:
        self.connected = False
        self.client = None
        self.state.mqtt_connected = False
        self.state.mqtt_error = error
        self.events.publish("mqtt", {"connected": False, "error": error})

    async def _run(self) -> None:
        delay = 1.0
        while not self._stop.is_set():
            cfg = self.cfg
            try:
                async with self._connect(cfg) as client:
                    self.client = client
                    for suffix in ("node/+/status", "node/+/log", "node/+/ack"):
                        await client.subscribe(self.topic(suffix), qos=1)
                    self.connected = True
                    self.state.mqtt_connected = True
                    self.state.mqtt_error = None
                    self.state.mqtt_last_connect = utcnow()
                    self.state.mqtt_reconnects += 1
                    self.events.publish("mqtt", {"connected": True, "error": None})
                    log.info("MQTT: соединение с %s:%s установлено", cfg["host"], cfg["port"])
                    if self.on_connect:
                        await self.on_connect()
                    delay = 1.0
                    # В aiomqtt 2.x client.messages — свойство (асинхронный итератор), не метод.
                    # Закрывать его не нужно: после break незавершённых чтений не остаётся.
                    async for message in client.messages:
                        await self._dispatch(message.topic.value, message.payload)
                        if self._wake.is_set():
                            break                 # настройки изменились — переподключаемся
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # aiomqtt.MqttError, OSError, ошибки обработчика
                self._set_offline(f"{type(exc).__name__}: {exc}"[:200])
                log.warning("MQTT: соединение потеряно — %s", exc)
            else:
                self._set_offline(None)
            finally:
                self.client = None
                self.connected = False
                self.state.mqtt_connected = False

            if self._stop.is_set():
                break
            if self._wake.is_set():
                self._wake.clear()
                continue            # настройки изменились — переподключаемся сразу
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30.0)

    def _connect(self, cfg: dict):
        import aiomqtt

        username = cfg.get("user") or None
        return aiomqtt.Client(
            hostname=str(cfg["host"]),
            port=int(cfg["port"]),
            username=username,
            password=(cfg.get("password") or None) if username else None,
            identifier="school-bell-server",
            keepalive=30,
            will=aiomqtt.Will(self.topic("heartbeat"), payload='{"online": false}', qos=1, retain=True),
        )

    async def _dispatch(self, topic: str, payload: bytes) -> None:
        try:
            await self.handler(topic, payload)
        except Exception:
            log.exception("MQTT: ошибка обработки сообщения %s", topic)

    async def _heartbeat(self) -> None:
        """Сердцебиение сервера: контроллеры считают его мёртвым без сообщений дольше 30 с."""
        while not self._stop.is_set():
            if self.connected:
                payload = {
                    "online": True,
                    "ts": int(self.state.now().timestamp() * 1000),
                    "version": int(self.store.get("internal", "bundle_version")),
                }
                try:
                    await self.publish(self.topic("heartbeat"), payload, retain=True)
                except BusUnavailable:
                    pass
            try:
                await asyncio.wait_for(self._stop.wait(), HEARTBEAT_INTERVAL)
            except asyncio.TimeoutError:
                pass
