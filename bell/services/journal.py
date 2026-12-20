"""Журнал событий (таблица logs) и рассылка записей панели в реальном времени."""
from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import delete

from ..models import LogEntry, utcnow
from ..services.settings_store import SettingsStore
from ..services.state import EventBus, RuntimeState
from ..util import dt_to_iso


class Journal:
    def __init__(self, db, events: EventBus, state: RuntimeState, store: SettingsStore) -> None:
        self.db = db
        self.events = events
        self.state = state
        self.store = store

    async def add(self, session, *, category: str, event: str, message: str, level: str = "info",
                  building_id: int | None = None, user_id: int | None = None,
                  details: dict | None = None, source: str = "server",
                  offline: bool = False, ts: datetime | None = None) -> LogEntry:
        """Добавляет запись в уже открытую сессию (коммит делает вызывающий)."""
        entry = LogEntry(
            ts=ts or self.state.now(),
            category=category,
            level=level,
            event=event,
            message=message[:500],
            building_id=building_id,
            user_id=user_id,
            details=details,
            source=source,
            offline=offline,
        )
        session.add(entry)
        await session.flush()
        return entry

    async def emit(self, **kwargs) -> LogEntry:
        """Запись из фоновой задачи: своя сессия, коммит, затем событие для панели."""
        async with self.db.sessions() as session:
            entry = await self.add(session, **kwargs)
            await session.commit()
        self.events.publish("log", self.to_dict(entry))
        return entry

    def publish(self, *entries: LogEntry) -> None:
        """Рассылает записи после коммита (у них уже есть id)."""
        for entry in entries:
            self.events.publish("log", self.to_dict(entry))

    def to_dict(self, entry: LogEntry) -> dict:
        tz = self.store.tz
        return {
            "id": entry.id,
            "ts": dt_to_iso(entry.ts, tz),
            "ts_utc": dt_to_iso(entry.ts, utcnow().tzinfo),
            "category": entry.category,
            "level": entry.level,
            "event": entry.event,
            "message": entry.message,
            "building_id": entry.building_id,
            "user_id": entry.user_id,
            "details": entry.details,
            "source": entry.source,
            "offline": entry.offline,
        }

    async def cleanup(self, retention_days: int) -> int:
        """Удаляет журнал старше retention_days (0 — не удалять никогда)."""
        if retention_days <= 0:
            return 0
        cutoff = self.state.now() - timedelta(days=retention_days)
        async with self.db.sessions() as session:
            result = await session.execute(delete(LogEntry).where(LogEntry.ts < cutoff))
            await session.commit()
        return int(result.rowcount or 0)
