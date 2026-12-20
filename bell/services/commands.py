"""Формирование и отправка команд контроллерам (см. docs/PROTOCOL.md §5)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from ..models import Building
from ..security import new_session_id
from ..services.settings_store import SettingsStore
from .bus import Bus, BusUnavailable
from .state import EventBus, RuntimeState


@dataclass(frozen=True)
class Target:
    """Снимок корпуса, достаточный для отправки команд (без обращения к БД)."""

    id: int
    node_id: str
    name: str
    ip: str | None
    enabled: bool
    audio_enabled: bool
    relay_enabled: bool
    relay_ms: int
    volume: int

    @classmethod
    def of(cls, building: Building) -> "Target":
        return cls(
            id=building.id, node_id=building.node_id, name=building.name, ip=building.ip,
            enabled=building.enabled, audio_enabled=building.audio_enabled,
            relay_enabled=building.relay_enabled, relay_ms=building.relay_ms, volume=building.volume,
        )


@dataclass
class SendResult:
    command: str
    delivered: list[Target] = field(default_factory=list)
    offline: list[Target] = field(default_factory=list)
    skipped: list[dict] = field(default_factory=list)
    failed: list[dict] = field(default_factory=list)
    error: str | None = None

    @property
    def ok(self) -> bool:
        return bool(self.delivered)

    def to_dict(self) -> dict:
        return {
            "command": self.command,
            "delivered": [{"id": t.id, "node_id": t.node_id, "name": t.name} for t in self.delivered],
            "offline": [{"id": t.id, "node_id": t.node_id, "name": t.name} for t in self.offline],
            "skipped": self.skipped,
            "failed": self.failed,
            "error": self.error,
        }


def _ref(target: Target) -> dict:
    return {"id": target.id, "node_id": target.node_id, "name": target.name}


class CommandService:
    def __init__(self, bus: Bus, state: RuntimeState, store: SettingsStore, events: EventBus) -> None:
        self.bus = bus
        self.state = state
        self.store = store
        self.events = events

    # --- выбор адресатов --------------------------------------------------------

    def is_online(self, target: Target) -> bool:
        node = self.state.nodes.get(target.node_id)
        return bool(node and node.online)

    def online_version(self, target: Target) -> int | None:
        node = self.state.nodes.get(target.node_id)
        return node.status.get("bundle") if node and node.status else None

    async def send(self, targets: list[Target], command: str,
                   build: Callable[[Target], dict | None] | None = None) -> SendResult:
        """Публикует команду в топик каждого корпуса.

        Офлайн-корпусам команды не отправляются: QoS 1 в чистой сессии всё равно не
        доставит их, а копить «звонки» до reconnect'а опасно. Такие корпуса попадают
        в результат с пометкой offline.
        """
        result = SendResult(command)
        if targets and not self.bus.connected:
            result.failed = [{**_ref(t), "error": "Нет соединения с MQTT-брокером"} for t in targets]
            result.error = "Нет соединения с MQTT-брокером"
            self._notify(result)
            return result
        base = str(self.store.get("mqtt", "base_topic")).strip("/")
        for target in targets:
            if not self.is_online(target):
                result.offline.append(target)
                continue
            payload = build(target) if build else {}
            if payload is None:
                result.skipped.append({**_ref(target), "reason": "нет подходящего выхода"})
                continue
            payload.setdefault("cmd_id", new_session_id())
            payload["type"] = command
            try:
                await self.bus.publish(f"{base}/cmd/{target.node_id}/{command}", payload)
            except BusUnavailable as exc:
                # брокер отвалился посреди рассылки — остальные тоже не уйдут
                result.failed = [{**_ref(t), "error": str(exc)} for t in targets[targets.index(target):]]
                result.error = str(exc)
                break
            result.delivered.append(target)
        self._notify(result)
        return result

    def _notify(self, result: SendResult) -> None:
        self.events.publish("command", result.to_dict())

    # --- команды ----------------------------------------------------------------

    async def play(self, targets: list[Target], *, sound_id: int | None = None,
                   at_ms: int | None = None, relay: bool | None = None, relay_ms: int | None = None,
                   source: str = "manual", label: str = "", ref: dict | None = None) -> SendResult:
        at_ms = at_ms if at_ms is not None else int(self.state.now().timestamp() * 1000)

        def build(t: Target) -> dict | None:
            payload: dict[str, Any] = {"at": at_ms, "source": source, "label": label[:100]}
            if sound_id is not None and t.audio_enabled:
                payload["sound_id"] = int(sound_id)
                payload["volume"] = t.volume
            use_relay = t.relay_enabled if relay is None else (relay and t.relay_enabled)
            if use_relay:
                payload["relay"] = True
                payload["relay_ms"] = int(relay_ms or t.relay_ms)
            if "sound_id" not in payload and not payload.get("relay"):
                return None
            if ref:
                payload["ref"] = ref
            return payload

        return await self.send(targets, "play", build)

    async def stop(self, targets: list[Target]) -> SendResult:
        return await self.send(targets, "stop")

    async def alarm(self, targets: list[Target], active: bool, sound_id: int | None) -> SendResult:
        def build(_t: Target) -> dict:
            payload: dict[str, Any] = {"state": "on" if active else "off"}
            if active and sound_id is not None:
                payload["sound_id"] = int(sound_id)
            return payload
        return await self.send(targets, "alarm", build)

    async def relay(self, targets: list[Target], state: str, ms: int = 1000) -> SendResult:
        def build(t: Target) -> dict | None:
            if not t.relay_enabled:
                return None
            return {"state": state, "ms": int(ms or t.relay_ms)}
        return await self.send(targets, "relay", build)

    async def restart(self, targets: list[Target]) -> SendResult:
        return await self.send(targets, "restart")

    async def sync(self, targets: list[Target], version: int, force: bool = False) -> SendResult:
        return await self.send(targets, "sync", lambda _t: {"version": int(version), "force": bool(force)})

    async def audio_on(self, targets: list[Target], session: str, rate: int, ssrc: int) -> SendResult:
        stream = self.store.get("stream")
        mode = stream["mode"]
        port = int(stream["port"])

        def build(_t: Target) -> dict:
            payload: dict[str, Any] = {
                "state": "on", "session": session, "mode": mode, "port": port, "rate": int(rate), "ssrc": ssrc,
            }
            if mode == "multicast":
                payload["group"] = stream["group"]
            return payload
        return await self.send(targets, "audio", build)

    async def audio_off(self, targets: list[Target], session: str) -> SendResult:
        return await self.send(targets, "audio", lambda _t: {"state": "off", "session": session})

    def config_payload(self, target: Target) -> dict:
        controller = self.store.get("controller")
        return {
            "node": target.node_id,
            "name": target.name,
            "server_time_ms": int(self.state.now().timestamp() * 1000),
            "ntp": controller["ntp_server"] or self.store.server_ip(),
            "tz_offset_min": self.store.utc_offset_minutes,
            "bundle_version": int(self.store.get("internal", "bundle_version")),
            "audio_port": int(self.store.get("stream", "port")),
            "audio_mode": self.store.get("stream", "mode"),
            "audio_rate": int(self.store.get("media", "sample_rate")),
            "volume": target.volume,
            "relay_enabled": target.relay_enabled,
            "relay_ms": target.relay_ms,
            "status_interval": int(controller["status_interval"]),
            "pre_roll_ms": int(controller["pre_roll_ms"]),
            "ota_password": controller["ota_password"] or "",
        }

    async def config(self, targets: list[Target], retained: bool = True) -> SendResult:
        """config публикуется retained — переподключившийся контроллер получает её сразу."""
        if targets and not self.bus.connected:
            return SendResult("config", failed=[{**_ref(t), "error": "Нет соединения с MQTT-брокером"} for t in targets])
        base = str(self.store.get("mqtt", "base_topic")).strip("/")
        result = SendResult("config")
        for target in targets:
            payload = self.config_payload(target)
            payload["type"] = "config"
            try:
                await self.bus.publish(f"{base}/cmd/{target.node_id}/config", payload, retain=retained)
                result.delivered.append(target)
            except BusUnavailable as exc:
                result.failed.append({**_ref(target), "error": str(exc)})
        return result
