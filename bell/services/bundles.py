"""Пакеты расписаний (bundle) для контроллеров, их версия и синхронизация.

Любое изменение, влияющее на то, что должно прозвенеть (шаблоны, привязки, календарь,
звуки, параметры корпуса), проходит через changed(): версия растёт, кэш планов
сбрасывается, всем онлайн-контроллерам уходит команда sync.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from sqlalchemy import select

from ..db import Database
from ..models import CalendarDay, ScheduleTemplate, Sound
from ..services.settings_store import SettingsStore
from ..services.state import EventBus, RuntimeState
from ..util import dt_to_iso, parse_date
from .commands import CommandService, SendResult, Target
from .journal import Journal
from .plans import DayPlan, local_time_of, load_plan

log = logging.getLogger("bell.bundle")

HORIZON_DAYS = 400          # насколько вперёд контроллер получает явный календарь
LOOKBACK_DAYS = 1


class BundleService:
    def __init__(self, db: Database, store: SettingsStore, state: RuntimeState,
                 events: EventBus, commands: CommandService, registry, journal: Journal) -> None:
        self.db = db
        self.store = store
        self.state = state
        self.events = events
        self.commands = commands
        self.registry = registry
        self.journal = journal
        self._plans: dict[date, DayPlan] = {}
        self.last_sync: dict | None = None

    # --- версия -----------------------------------------------------------------

    @property
    def version(self) -> int:
        return int(self.store.get("internal", "bundle_version"))

    def clear_cache(self) -> None:
        self._plans.clear()

    async def changed(self, reason: str = "", *, sync: bool = True) -> int:
        """Вызывать ПОСЛЕ коммита изменений в расписании/звуках/корпусах."""
        async with self.db.sessions() as session:
            version = await self.store.bump(session, "internal", "bundle_version")
            await session.commit()
        self._plans.clear()
        self.events.publish("bundle", {"version": version, "reason": reason})
        if sync:
            await self.sync_all()
        return version

    async def sync_all(self, force: bool = False) -> dict:
        """«Отправить расписание на контроллеры»: команда sync всем корпусам."""
        version = self.version
        result = await self.commands.sync(self.registry.all, version, force=force)
        await self._log_sync(result, version, force)
        self.last_sync = {
            **result.to_dict(),
            "version": version,
            "force": force,
            "ts": dt_to_iso(self.state.now(), self.store.tz),
        }
        return self.last_sync

    async def _log_sync(self, result: SendResult, version: int, force: bool) -> None:
        parts = [f"отправлено {len(result.delivered)}"]
        if result.offline:
            parts.append(f"офлайн {len(result.offline)}")
        if result.failed:
            parts.append(f"ошибка {len(result.failed)}")
        await self.journal.emit(
            category="node", event="schedule.sync",
            message=f"Расписание v{version} отправлено на контроллеры: {', '.join(parts)}",
            level="warning" if (result.failed or result.error) else "info",
            details={"version": version, "force": force, **result.to_dict()},
        )

    # --- планы (кэш) ------------------------------------------------------------

    async def plan(self, day: date | str) -> DayPlan:
        day = parse_date(day)
        cached = self._plans.get(day)
        if cached is not None:
            return cached
        async with self.db.sessions() as session:
            plan = await load_plan(session, day, self.store)
        self._plans[day] = plan
        return plan

    async def next_event(self, now_local: datetime | None = None):
        """Ближайшее будущее событие: (план дня, событие, локальное время) или None."""
        now_local = now_local or self.store.now()
        today = now_local.date()
        for offset in range(HORIZON_DAYS + 1):
            day = today + timedelta(days=offset)
            plan = await self.plan(day)
            if not plan.has_bells:
                continue
            for event in plan.events:
                when = local_time_of(day, event.t, now_local.tzinfo)
                if when > now_local:
                    return plan, event, when
        return None

    # --- сборка пакета для контроллера ------------------------------------------

    async def build(self, session, target: Target) -> dict:
        """Пакет расписания конкретного корпуса (docs/PROTOCOL.md §8)."""
        templates = (await session.execute(
            select(ScheduleTemplate).order_by(ScheduleTemplate.id))).scalars().all()
        used_sounds: set[int] = set()
        out_templates = []
        for template in templates:
            events = []
            for e in template.events:
                if e.buildings and target.id not in {b.id for b in e.buildings}:
                    continue
                # звук не задан: без реле звенит встроенный звонок (как и планировщик в сети), с реле — только реле
                sound = e.sound_id if e.sound_id is not None else (None if e.relay else 0)
                events.append({"t": e.time_sec, "kind": e.kind, "sound": sound,
                               "relay": bool(e.relay), "label": e.label or ""})
                if e.sound_id:
                    used_sounds.add(e.sound_id)
            if events:
                events.sort(key=lambda item: item["t"])
                out_templates.append({"id": template.id, "name": template.name, "events": events})

        alarm_sound_id = self.store.get("schedule", "alarm_sound_id")
        if alarm_sound_id:
            used_sounds.add(int(alarm_sound_id))
        limit = int(float(self.store.get("media", "cache_max_mb")) * 1024 * 1024)
        sounds = (await session.execute(
            select(Sound).where(Sound.id.in_(used_sounds)).order_by(Sound.id))).scalars().all() if used_sounds else []
        sound_list = [
            {"id": s.id, "file": s.file, "sha256": s.sha256, "size": s.size,
             "duration": round(s.duration / 1000.0, 3)}
            for s in sounds if s.size <= limit
        ]
        cached_ids = {s["id"] for s in sound_list}
        # звук не влез в кэш контроллера — событие остаётся, но прозвучит встроенный звонок (0)
        for template in out_templates:
            for event in template["events"]:
                if event["sound"] is not None and event["sound"] not in cached_ids:
                    event["sound"] = 0

        today = self.store.now().date()
        first = (today - timedelta(days=LOOKBACK_DAYS)).isoformat()
        last = (today + timedelta(days=HORIZON_DAYS)).isoformat()
        rows = (await session.execute(
            select(CalendarDay).where(CalendarDay.date >= first, CalendarDay.date <= last))).scalars().all()
        days = {}
        for row in rows:
            days[row.date] = int(row.template_id) if (row.day_type == "study" and row.template_id) else None
        weekday = {str(i): (int(tid) if tid else None)
                   for i, tid in enumerate(self.store.get("schedule", "weekday_templates"))}

        now = self.state.now()
        return {
            "version": self.version,
            "generated_at": dt_to_iso(now, self.store.tz),
            "server_time_ms": int(now.timestamp() * 1000),
            "node": target.node_id,
            "tz_offset_min": self.store.utc_offset_minutes,
            "sounds": sound_list,
            "templates": out_templates,
            "days": days,
            "weekday": weekday,
            "alarm_sound": int(alarm_sound_id) if alarm_sound_id and int(alarm_sound_id) in cached_ids else 0,
        }
