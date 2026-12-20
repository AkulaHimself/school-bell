"""Учёт контроллеров: кто в сети, телеметрия, подтверждения команд, журналы с устройств."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone

from sqlalchemy import select

from ..db import Database
from ..models import Building, LogEntry
from ..util import dt_to_iso
from .commands import CommandService, Target
from .journal import Journal
from .settings_store import SettingsStore
from .state import EventBus, NodeState, RuntimeState

log = logging.getLogger("bell.nodes")

WATCHDOG_INTERVAL = 5.0
UNKNOWN_WARN_INTERVAL = 3600.0
MAX_LOG_BATCH = 200


class NodeRegistry:
    def __init__(self, db: Database, state: RuntimeState, store: SettingsStore,
                 journal: Journal, events: EventBus, commands: CommandService) -> None:
        self.db = db
        self.state = state
        self.store = store
        self.journal = journal
        self.events = events
        self.commands = commands
        self.buildings: dict[str, Target] = {}      # node_id → снимок корпуса
        self._tokens: dict[str, str] = {}           # токен HTTP → node_id
        self._unknown_warned: dict[str, float] = {}
        self._task: asyncio.Task | None = None
        self._stop: asyncio.Event | None = None

    # --- время ------------------------------------------------------------------

    def epoch_of(self, mono_value: float | None) -> float | None:
        """Переводит отметку mono() в Unix-время (секунды)."""
        if mono_value is None:
            return None
        return self.state.now().timestamp() - self.state.mono() + mono_value

    def timeout(self) -> float:
        """Сколько ждать телеметрии, прежде чем считать контроллер офлайн."""
        return 3.0 * float(self.store.get("controller", "status_interval")) + 10.0

    # --- справочник корпусов ----------------------------------------------------

    async def reload(self, session) -> None:
        rows = (await session.execute(
            select(Building).order_by(Building.sort_order, Building.id))).scalars().all()
        self.buildings = {b.node_id: Target.of(b) for b in rows}
        self._tokens = {b.token: b.node_id for b in rows}
        # только что зарегистрированный контроллер немедленно привязывается к корпусу
        for node_id, node in self.state.nodes.items():
            target = self.buildings.get(node_id)
            if target is not None:
                node.building_id = target.id
                self._unknown_warned.pop(node_id, None)

    def target(self, node_id: str) -> Target | None:
        return self.buildings.get(node_id)

    def target_by_id(self, building_id: int) -> Target | None:
        for target in self.buildings.values():
            if target.id == building_id:
                return target
        return None

    def by_token(self, token: str | None) -> Target | None:
        node_id = self._tokens.get(token or "")
        return self.buildings.get(node_id) if node_id else None

    @property
    def all(self) -> list[Target]:
        return list(self.buildings.values())

    @property
    def enabled(self) -> list[Target]:
        return [t for t in self.buildings.values() if t.enabled]

    def is_online(self, node_id: str) -> bool:
        node = self.state.nodes.get(node_id)
        return bool(node and node.online)

    # --- обработка сообщений MQTT -----------------------------------------------

    async def handle(self, topic: str, payload: bytes) -> None:
        parts = topic.strip("/").split("/")
        if len(parts) != 4 or parts[1] != "node":
            return
        _base, _kind_dir, node_id, kind = parts
        try:
            data = json.loads(payload or b"{}")
        except ValueError:
            log.warning("Неразборный JSON от %s в %s", node_id, topic)
            return
        if not isinstance(data, dict):
            return
        if kind == "status":
            await self.on_status(node_id, data)
        elif kind == "log":
            await self.on_log(node_id, data)
        elif kind == "ack":
            self.on_ack(node_id, data)

    def node(self, node_id: str) -> NodeState:
        node = self.state.nodes.get(node_id)
        if node is None:
            target = self.buildings.get(node_id)
            node = NodeState(building_id=target.id if target else None, node_id=node_id)
            self.state.nodes[node_id] = node
        return node

    async def on_status(self, node_id: str, data: dict) -> None:
        node = self.node(node_id)
        target = self.buildings.get(node_id)
        node.last_seen = self.state.mono()
        node.status = dict(data)

        if target is None:
            await self._warn_unknown(node)
        else:
            online = bool(data.get("online"))
            if online and not node.online:
                node.online = True
                node.online_since = node.last_seen
                await self._came_online(node, target, data)
            elif not online and node.online:
                await self._went_offline(node, target, "брокер передал Last Will")
            node.status["online"] = node.online
            await self._persist(target, data)
        self.events.publish("node", self.node_dict(node))

    async def _warn_unknown(self, node: NodeState) -> None:
        """Контроллер вышел в эфир, но такого корпуса нет — показываем в панели и в журнале."""
        node.online = bool(node.status.get("online"))
        if node.online and not node.online_since:
            node.online_since = node.last_seen
        if not node.online:
            return
        now = self.state.mono()
        if now - self._unknown_warned.get(node.node_id, 0.0) < UNKNOWN_WARN_INTERVAL:
            return
        self._unknown_warned[node.node_id] = now
        ip = node.status.get("ip")
        await self.journal.emit(
            category="node", event="node.unknown", level="warning",
            message=f"Обнаружен незарегистрированный контроллер «{node.node_id}»"
                    + (f", IP {ip}" if ip else "") + ". Добавьте его в разделе «Корпуса».",
        )

    async def _persist(self, target: Target, data: dict) -> None:
        try:
            async with self.db.sessions() as session:
                building = await session.get(Building, target.id)
                if building is not None:
                    building.last_seen = self.state.now()
                    building.last_status = {k: v for k, v in data.items() if k != "cache_ids"}
                await session.commit()
        except Exception:
            log.exception("Не удалось сохранить статус %s", target.node_id)

    async def _came_online(self, node: NodeState, target: Target, data: dict) -> None:
        version = int(self.store.get("internal", "bundle_version"))
        ip = data.get("ip")
        fw = data.get("fw")
        await self.journal.emit(
            category="node", event="node.online", building_id=target.id,
            message=f"Контроллер «{target.name}» в сети, IP {ip or 'неизвестен'}"
                    + (f", прошивка {fw}" if fw else ""),
            details={"boot": data.get("boot"), "bundle": data.get("bundle"), "node_id": target.node_id},
        )
        # после переподключения контроллер мог пропустить команды: навёрстываем
        if self.store.get("emergency", "alarm_active"):
            await self.commands.alarm([target], True, self.store.get("schedule", "alarm_sound_id"))
        if data.get("bundle") != version:
            await self.commands.sync([target], version)

    async def _went_offline(self, node: NodeState, target: Target | None, reason: str) -> None:
        node.online = False
        node.online_since = None
        if target is None:
            return
        await self.journal.emit(
            category="node", event="node.offline", level="warning", building_id=target.id,
            message=f"Потеряна связь с корпусом «{target.name}»: {reason}. "
                    "Контроллер продолжает звонить по локальному расписанию.",
        )
        self.events.publish("node", self.node_dict(node))

    async def on_log(self, node_id: str, data: dict) -> None:
        """Журнал с контроллера; события до момента подключения помечаются как автономные."""
        events = data.get("events")
        if not isinstance(events, list):
            return
        node = self.node(node_id)
        target = self.buildings.get(node_id)
        online_epoch = self.epoch_of(node.online_since)
        entries: list[LogEntry] = []
        async with self.db.sessions() as session:
            for item in events[:MAX_LOG_BATCH]:
                if not isinstance(item, dict):
                    continue
                try:
                    ts = datetime.fromtimestamp(float(item.get("ts")) / 1000.0, tz=timezone.utc)
                except (TypeError, ValueError):
                    ts = self.state.now()
                offline = online_epoch is not None and ts.timestamp() < online_epoch
                message = str(item.get("msg") or item.get("ev") or "")[:500]
                name = f"«{target.name}»: " if target else f"[{node_id}] "
                entries.append(await self.journal.add(
                    session, category="controller", event=str(item.get("ev") or "event")[:40],
                    level="error" if item.get("ok") is False else "info",
                    message=name + message,
                    building_id=target.id if target else None,
                    details=item.get("data") if isinstance(item.get("data"), dict) else None,
                    source="controller", offline=offline, ts=ts,
                ))
            await session.commit()
        self.journal.publish(*entries)

    def on_ack(self, node_id: str, data: dict) -> None:
        node = self.node(node_id)
        node.last_ack = dict(data)
        record = {"node_id": node_id, "ts": dt_to_iso(self.state.now(), self.store.tz), **data}
        node.acks = (node.acks + [record])[-10:]
        self.events.publish("ack", record)

    # --- представление для панели -----------------------------------------------

    def node_dict(self, node: NodeState) -> dict:
        target = self.buildings.get(node.node_id)
        status = node.status or {}
        age = node.age(self.state.mono)
        last_seen_epoch = self.epoch_of(node.last_seen)
        bundle = status.get("bundle")
        return {
            "building_id": target.id if target else None,
            "node_id": node.node_id,
            "name": target.name if target else node.node_id,
            "unknown": target is None,
            "enabled": target.enabled if target else True,
            "online": bool(node.online),
            "last_seen": dt_to_iso(
                datetime.fromtimestamp(last_seen_epoch, tz=timezone.utc), self.store.tz
            ) if last_seen_epoch else None,
            "last_seen_ago": age,
            "ip": status.get("ip") or (target.ip if target else None),
            "configured_ip": target.ip if target else None,
            "audio_enabled": target.audio_enabled if target else None,
            "relay_enabled": target.relay_enabled if target else None,
            "fw": status.get("fw"),
            "uptime": status.get("uptime"),
            "heap": status.get("heap"),
            "temp": status.get("temp"),
            "rtc": status.get("rtc"),
            "rtc_offset_ms": status.get("rtc_offset_ms"),
            "time_synced": status.get("time_synced"),
            "link": status.get("link"),
            "relay": bool(status.get("relay")),
            "playing": status.get("playing") or "idle",
            "bundle": bundle,
            "bundle_actual": bundle == int(self.store.get("internal", "bundle_version")),
            "volume": status.get("volume"),
            "cache_ids": status.get("cache_ids") or [],
            "cache_free": status.get("cache_free"),
            "offline_mode": bool(status.get("offline")),
            "boot": status.get("boot"),
            "last_ack": node.last_ack,
        }

    def snapshot(self) -> list[dict]:
        """Все корпуса (в порядке справочника) плюс неизвестные контроллеры в конце."""
        result = []
        for target in self.buildings.values():
            node = self.state.nodes.get(target.node_id)
            if node is None:
                result.append({
                    "building_id": target.id, "node_id": target.node_id, "name": target.name,
                    "unknown": False, "enabled": target.enabled, "online": False, "never_seen": True,
                    "last_seen": None, "last_seen_ago": None, "ip": target.ip, "configured_ip": target.ip,
                    "audio_enabled": target.audio_enabled, "relay_enabled": target.relay_enabled,
                    "bundle": None, "bundle_actual": False, "cache_ids": [], "playing": "idle",
                    "relay": False,
                })
            else:
                result.append(self.node_dict(node))
        known = set(self.buildings)
        result.extend(self.node_dict(n) for node_id, n in self.state.nodes.items() if node_id not in known)
        return result

    # --- фоновая проверка -------------------------------------------------------

    async def start(self) -> None:
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="node-watchdog")

    async def stop(self) -> None:
        if self._stop:
            self._stop.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        assert self._stop is not None
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), WATCHDOG_INTERVAL)
            except asyncio.TimeoutError:
                pass
            await self.check()

    async def check(self) -> None:
        """Last Will не придёт, если молчит сам брокер или контроллер завис — страхуемся таймаутом."""
        timeout = self.timeout()
        for node in list(self.state.nodes.values()):
            age = node.age(self.state.mono)
            if node.online and age is not None and age > timeout:
                await self._went_offline(node, self.buildings.get(node.node_id),
                                         f"нет телеметрии {int(timeout)} с")
                self.events.publish("node", self.node_dict(node))

    def forget(self, node_id: str) -> None:
        self.state.nodes.pop(node_id, None)
        self._unknown_warned.pop(node_id, None)
