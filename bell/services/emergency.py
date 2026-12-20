"""Экстренные режимы: «Тишина» (отключить все звонки до времени) и «Тревога».

Оба состояния хранятся в БД и переживают перезапуск сервера: выключение панели
не должно снова включать звонки во время ЕГЭ или снять тревогу.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta

from ..db import Database
from ..services.settings_store import SettingsStore
from ..services.state import EventBus, RuntimeState
from ..util import dt_to_iso, parse_iso_datetime
from .commands import CommandService
from .journal import Journal


class EmergencyService:
    def __init__(self, db: Database, store: SettingsStore, state: RuntimeState,
                 commands: CommandService, journal: Journal, events: EventBus, registry) -> None:
        self.db = db
        self.store = store
        self.state = state
        self.commands = commands
        self.journal = journal
        self.events = events
        self.registry = registry

    # --- состояние --------------------------------------------------------------

    def status(self) -> dict:
        data = self.store.get("emergency")
        until = data.get("silence_until")
        return {
            "silence_until": until,
            "silence_active": self.store.silence_active(self.state.now()),
            "alarm_active": bool(data.get("alarm_active")),
            "updated_by": data.get("updated_by"),
            "updated_at": data.get("updated_at"),
        }

    def default_silence_until(self) -> datetime:
        """До конца текущих суток по местному времени."""
        local = self.store.now()
        end = datetime.combine(local.date(), time(23, 59, 59), tzinfo=self.store.tz)
        return end if end > local else end + timedelta(days=1)

    async def _save(self, changes: dict, user_name: str | None) -> dict:
        data = self.store.get("emergency")
        data.update(changes)
        data["updated_by"] = user_name
        data["updated_at"] = dt_to_iso(self.state.now(), self.store.tz)
        async with self.db.sessions() as session:
            await self.store.update(session, {"emergency": {
                k: data[k] for k in ("silence_until", "alarm_active", "updated_by", "updated_at")
            }})
            await session.commit()
        status = self.status()
        self.events.publish("emergency", status)
        return status

    # --- тишина -----------------------------------------------------------------

    async def set_silence(self, until: datetime | str | None, user=None) -> dict:
        """until = None — снять режим; иначе включить до указанного времени."""
        user_name = getattr(user, "full_name", None) or getattr(user, "username", "система")
        was = self.store.silence_active(self.state.now())
        if until is None:
            status = await self._save({"silence_until": None}, user_name)
            if was:
                await self.journal.emit(
                    category="bell", event="emergency.silence.off", user_id=getattr(user, "id", None),
                    message=f"Режим «Тишина» отключён ({user_name}). Автоматические звонки возобновлены.",
                )
            return status
        limit = parse_iso_datetime(until, self.store.tz)
        if limit is None:
            raise ValueError("Не указано время окончания режима «Тишина»")
        if limit <= self.store.now():
            raise ValueError("Время окончания режима «Тишина» уже прошло")
        status = await self._save({"silence_until": dt_to_iso(limit, self.store.tz)}, user_name)
        await self.journal.emit(
            category="bell", event="emergency.silence.on", user_id=getattr(user, "id", None),
            message=f"Включён режим «Тишина» до {limit.strftime('%d.%m.%Y %H:%M')} ({user_name}). "
                    "Автоматические звонки отключены.",
        )
        return status

    # --- тревога ---------------------------------------------------------------

    async def set_alarm(self, active: bool, user=None) -> dict:
        user_name = getattr(user, "full_name", None) or getattr(user, "username", "система")
        user_id = getattr(user, "id", None)
        alarm_id = self.store.get("schedule", "alarm_sound_id")
        targets = self.registry.enabled
        result = await self.commands.alarm(targets, bool(active), alarm_id)
        status = await self._save({"alarm_active": bool(active)}, user_name)
        await self.journal.emit(
            category="bell", event="emergency.alarm.on" if active else "emergency.alarm.off",
            level="warning" if active else "info", user_id=user_id,
            message=("Запущен сигнал ТРЕВОГИ" if active else "Сигнал тревоги отключён")
                    + f" ({user_name}): отправлен в {len(result.delivered)} корп."
                    + (f", офлайн: {', '.join(t.name for t in result.offline)}" if result.offline else ""),
            details=result.to_dict(),
        )
        return {**status, "result": result.to_dict()}
