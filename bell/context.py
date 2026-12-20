"""Сборка приложения: связывает базу данных, службы и транспорт в один контекст.

Один процесс — один контекст: планировщик, MQTT-клиент и API живут в одном
цикле событий и делят общее состояние (state) и шину событий (events).
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from collections.abc import Callable

from sqlalchemy import delete

from .config import Settings
from .db import Database
from .models import LoginSession
from .seed import apply_weekday_defaults, seed_roles, seed_sounds, seed_templates
from .services.audio import BroadcastService, RtpStreamer
from .services.bus import Bus, FakeBus, MqttBus
from .services.bundles import BundleService
from .services.commands import CommandService, Target
from .services.emergency import EmergencyService
from .services.journal import Journal
from .services.media import MediaService
from .services.nodes import NodeRegistry
from .services.scheduler import Scheduler
from .services.settings_store import SettingsStore
from .services.sound_library import SoundLibrary
from .services.state import EventBus, RuntimeState

log = logging.getLogger("bell.app")

HOUSEKEEPING_INTERVAL = 3600.0


@dataclass
class AppContext:
    env: Settings
    db: Database
    events: EventBus
    state: RuntimeState
    store: SettingsStore
    journal: Journal
    bus: Bus
    commands: CommandService
    registry: NodeRegistry
    bundles: BundleService
    scheduler: Scheduler
    emergency: EmergencyService
    media: MediaService
    streamer: RtpStreamer
    broadcast: BroadcastService
    sound_library: SoundLibrary

    def __post_init__(self) -> None:
        self._housekeeping: asyncio.Task | None = None

    # --- создание ----------------------------------------------------------------

    @classmethod
    def build(cls, env: Settings, *, bus: Bus | None = None,
              clock: Callable[[], datetime] | None = None) -> "AppContext":
        db = Database(env)
        events = EventBus()
        state = RuntimeState(clock=clock)
        store = SettingsStore(env)
        store.clock = state.clock
        journal = Journal(db, events, state, store)
        commands = CommandService(FakeBus(), state, store, events)      # транспорт привязывается ниже
        registry = NodeRegistry(db, state, store, journal, events, commands)
        bundles = BundleService(db, store, state, events, commands, registry, journal)
        scheduler = Scheduler(db, store, state, commands, bundles, journal, events)
        scheduler.registry = registry
        emergency = EmergencyService(db, store, state, commands, journal, events, registry)
        media = MediaService(env, store)
        sound_library = SoundLibrary(media)
        streamer = RtpStreamer(env, store)
        broadcast = BroadcastService(env, store, state, commands, journal, events, media, streamer)

        transport = bus
        if transport is None:
            if env.mqtt_enabled:
                transport = MqttBus(store, state, events, registry.handle)
            else:
                transport = FakeBus(registry.handle)
        commands.bus = transport
        if isinstance(transport, FakeBus) and transport.handler is None:
            transport.handler = registry.handle      # тесты и демо подменяют брокер

        context = cls(env, db, events, state, store, journal, transport, commands, registry, bundles,
                      scheduler, emergency, media, streamer, broadcast, sound_library)
        if isinstance(transport, MqttBus):
            transport.on_connect = context._on_mqtt_connect
        return context

    async def _on_mqtt_connect(self) -> None:
        """После соединения с брокером восстанавливаем retained-состояние."""
        await self.bus.publish(self.bus.topic("heartbeat"), {
            "online": True, "ts": int(self.state.now().timestamp() * 1000), "version": self.bundles.version,
        }, retain=True)
        await self.commands.config(self.registry.all)

    # --- запуск ------------------------------------------------------------------

    async def initialize(self) -> None:
        self.env.data_dir.mkdir(parents=True, exist_ok=True)
        self.media.ensure_dirs()
        await self.db.init()
        async with self.db.sessions() as session:
            await self.store.load(session)
            await seed_roles(session)
            sound_ids = await seed_sounds(session, self.media)
            template_ids = await seed_templates(session, sound_ids)
            changed = apply_weekday_defaults(self.store, template_ids)
            if not self.store.get("schedule", "alarm_sound_id") and "Сигнал тревоги" in sound_ids:
                self.store.data["schedule"]["alarm_sound_id"] = sound_ids["Сигнал тревоги"]
                changed = True
            if changed:
                await self.store.update(session, {"schedule": self.store.get("schedule")})
            await session.commit()
            await self.registry.reload(session)
        ok, error = await self.media.check()
        self.state.ffmpeg_ok = ok
        self.state.ffmpeg_error = error
        if not ok:
            log.warning("ffmpeg недоступен: %s", error)

    async def start(self) -> None:
        self.scheduler.registry = self.registry
        await self.bus.start()
        await self.registry.start()
        await self.scheduler.start()
        self._housekeeping = asyncio.create_task(self._housekeeping_loop(), name="bell-housekeeping")

    async def stop(self) -> None:
        tasks = [self.scheduler.stop(), self.registry.stop(), self.bus.stop(), self.streamer.close()]
        for task in tasks:
            try:
                await task
            except Exception:
                log.exception("Ошибка при остановке службы")
        if self._housekeeping:
            self._housekeeping.cancel()
        await self.db.close()

    async def _housekeeping_loop(self) -> None:
        while True:
            await asyncio.sleep(HOUSEKEEPING_INTERVAL)
            try:
                await self.journal.cleanup(int(self.store.get("system", "log_retention_days")))
                async with self.db.sessions() as session:
                    await session.execute(delete(LoginSession).where(LoginSession.expires_at < self.state.now()))
                    await session.commit()
            except Exception:
                log.exception("Ошибка плановой уборки")

    # --- утилиты -----------------------------------------------------------------

    def targets(self, building_ids: list[int] | None) -> tuple[list[Target], list[int]]:
        """Корпусы по id (None — все включённые) и список неизвестных id."""
        if building_ids is None:
            return self.registry.enabled, []
        by_id = {t.id: t for t in self.registry.all}
        found = [by_id[i] for i in building_ids if i in by_id]
        return found, [i for i in building_ids if i not in by_id]

    def sound_cache_status(self, sound_id: int) -> dict:
        """Какие контроллеры уже имеют файл во flash, а каким он ещё нужен."""
        cached, missing = [], []
        for target in self.registry.enabled:
            node = self.state.nodes.get(target.node_id)
            if node is None or not node.online:
                continue
            (cached if sound_id in (node.status.get("cache_ids") or []) else missing).append(target.name)
        return {"cached_on": cached, "missing_on": missing}
