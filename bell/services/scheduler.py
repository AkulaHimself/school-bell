"""Планировщик звонков — сценарий 3.1: в контрольной точке сервер отправляет команду play.

Команда публикуется за pre_roll_ms до события, а в поле at стоит точное время старта:
контроллеры с синхронизированными часами стартуют одновременно независимо от
сетровой задержки. Контроллер подстрахует сервер: если команда не придёт за 1,5 с,
он подаст звонок сам по локальному расписанию (PROTOCOL §6.2).
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta

from ..db import Database
from ..models import EVENT_KINDS
from ..services.settings_store import SettingsStore
from ..services.state import EventBus, RuntimeState
from ..util import dt_to_iso, seconds_to_hms
from .bundles import BundleService
from .commands import CommandService
from .journal import Journal
from .plans import DayPlan, PlanEvent, local_time_of

log = logging.getLogger("bell.scheduler")


class Scheduler:
    TICK = 0.1
    # сервер перезапускался в момент звонка — опоздание до 3 с ещё исправимо
    LATE_GRACE = timedelta(seconds=3)

    def __init__(self, db: Database, store: SettingsStore, state: RuntimeState,
                 commands: CommandService, bundles: BundleService, journal: Journal,
                 events: EventBus) -> None:
        self.db = db
        self.store = store
        self.state = state
        self.commands = commands
        self.bundles = bundles
        self.journal = journal
        self.events = events
        self.registry = None            # назначается в контексте (разрывает цикл зависимостей)
        self.day: date | None = None
        self.results: dict[int, dict] = {}     # id события → исход за сегодня
        self._task: asyncio.Task | None = None
        self._stop: asyncio.Event | None = None

    async def start(self) -> None:
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="bell-scheduler")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    async def _loop(self) -> None:
        assert self._stop is not None
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception:
                log.exception("Ошибка такта планировщика")
            try:
                await asyncio.wait_for(self._stop.wait(), self.TICK)
            except asyncio.TimeoutError:
                pass

    async def tick(self) -> None:
        now = self.state.now()
        tz = self.store.tz
        local = now.astimezone(tz)
        if self.day != local.date():
            self.day = local.date()
            self.results = {}
        plan = await self.bundles.plan(self.day)
        if not plan.has_bells:
            return

        pre_roll = max(0.0, float(self.store.get("controller", "pre_roll_ms")) / 1000.0)
        now_epoch = now.timestamp()
        for event in plan.events:
            if event.id in self.results:
                continue
            when = local_time_of(self.day, event.t, tz)
            if now_epoch < when.timestamp() - pre_roll:
                continue
            late = now_epoch - when.timestamp()
            if late > self.LATE_GRACE.total_seconds():
                # время события уже прошло безвозвратно (сервер не работал) — не наверстываем
                self.results[event.id] = {"status": "missed", "ts": dt_to_iso(now, tz)}
                continue
            self.results[event.id] = {"status": "pending", "ts": dt_to_iso(now, tz)}
            await self.fire(plan, event, when, late)

    async def fire(self, plan: DayPlan, event: PlanEvent, when: datetime, late: float) -> None:
        tz = self.store.tz
        now = self.state.now()
        clock = seconds_to_hms(event.t)
        title = event.label or EVENT_KINDS.get(event.kind, event.kind)
        record = self.results[event.id]
        record.update({"status": "fired", "ts": dt_to_iso(now, tz), "late_ms": int(late * 1000)})

        if self.store.silence_active(now):
            record["status"] = "skipped"
            await self.journal.emit(
                category="bell", event="bell.skipped",
                message=f"Звонок «{title}» в {clock} пропущен — включён режим «Тишина»",
                details={"time": clock, "event_id": event.id, "template_id": plan.template_id},
            )
            return

        targets = [t for t in self.registry.enabled if event.applies_to(t.id)]
        sound_id = event.sound_id if event.sound_id is not None else (0 if not event.relay else None)
        result = await self.commands.play(
            targets, sound_id=sound_id, relay=event.relay,
            at_ms=int(when.timestamp() * 1000), source="schedule", label=title,
            ref={"date": self.day.isoformat(), "t": event.t, "eid": event.id},
        )
        record.update({
            "delivered": [t.node_id for t in result.delivered],
            "offline": [t.node_id for t in result.offline],
            "failed": result.failed,
        })
        where = f"в {len(result.delivered)} корп." if result.delivered else "ни в один корпус не отправлен"
        level = "info"
        if late > 0.05:
            level = "warning"
        if not result.delivered:
            level = "error" if targets else "warning"
        await self.journal.emit(
            category="bell", event="bell.auto", level=level,
            message=f"Звонок по расписанию «{title}» в {clock}: {where}"
                    + (f" (опоздание {int(late * 1000)} мс)" if late > 0.05 else "")
                    + (f", офлайн: {', '.join(t.name for t in result.offline)}" if result.offline else ""),
            details={"time": clock, "event_id": event.id, "template_id": plan.template_id,
                     "date": self.day.isoformat(), **result.to_dict()},
        )
        self.events.publish("bell", {"event_id": event.id, "time": clock, "label": title,
                                     "delivered": len(result.delivered), "ts": record["ts"]})
