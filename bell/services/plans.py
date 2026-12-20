"""Планы дней: какой шаблон действует в какую дату и какие события он несёт.

Используется планировщиком, дашбордом, календарём и сборкой пакетов для контроллеров —
поэтому правило разрешения даты записано ровно один раз и здесь.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from sqlalchemy import select

from ..models import CalendarDay, ScheduleTemplate
from ..services.settings_store import SettingsStore
from ..util import parse_date, seconds_to_hms

# study — звонки по шаблону; holidays / holiday — явная запись без звонков;
# none — записи в календаре нет и шаблон дня недели не назначен
STUDY = "study"
NO_BELLS_TYPES = ("holidays", "holiday", "none")


@dataclass(frozen=True)
class PlanEvent:
    id: int
    template_id: int
    t: int                                  # секунды с локальной полуночи
    kind: str
    label: str
    sound_id: int | None
    relay: bool
    building_ids: frozenset[int]            # пусто — все корпуса

    def applies_to(self, building_id: int) -> bool:
        return not self.building_ids or building_id in self.building_ids

    def to_dict(self) -> dict:
        return {
            "id": self.id, "template_id": self.template_id, "t": self.t,
            "time": seconds_to_hms(self.t), "kind": self.kind, "label": self.label,
            "sound_id": self.sound_id, "relay": self.relay,
            "building_ids": sorted(self.building_ids),
        }


@dataclass(frozen=True)
class DayPlan:
    date: date
    explicit: bool                          # есть явная запись календаря
    day_type: str
    template_id: int | None
    template_name: str | None
    template_color: str | None
    note: str
    events: tuple[PlanEvent, ...]

    @property
    def has_bells(self) -> bool:
        return self.day_type == STUDY and bool(self.events)

    def events_for(self, building_id: int | None = None) -> list[PlanEvent]:
        """События дня; для конкретного корпуса — только относящиеся к нему."""
        if building_id is None:
            return list(self.events)
        return [e for e in self.events if e.applies_to(building_id)]

    def to_dict(self, with_events: bool = True) -> dict:
        data = {
            "date": self.date.isoformat(),
            "explicit": self.explicit,
            "day_type": self.day_type,
            "template_id": self.template_id,
            "template_name": self.template_name,
            "template_color": self.template_color,
            "note": self.note,
            "has_bells": self.has_bells,
        }
        if with_events:
            data["events"] = [e.to_dict() for e in self.events]
        return data


def _no_bells(day: date, explicit: bool, day_type: str, note: str,
              template_id: int | None = None) -> DayPlan:
    return DayPlan(day, explicit, day_type, template_id, None, None, note, ())


def _plan_from_template(day: date, explicit: bool, note: str, template: ScheduleTemplate) -> DayPlan:
    events = tuple(
        PlanEvent(
            id=e.id, template_id=template.id, t=e.time_sec, kind=e.kind,
            label=e.label or "", sound_id=e.sound_id, relay=bool(e.relay),
            building_ids=frozenset(b.id for b in e.buildings),
        )
        for e in sorted(template.events, key=lambda e: (e.time_sec, e.id or 0))
    )
    return DayPlan(day, explicit, STUDY, template.id, template.name, template.color, note, events)


async def load_plan(session, day: date | str, store: SettingsStore) -> DayPlan:
    """Разрешает план дня: явная запись календаря → шаблон дня недели → без звонков."""
    day = parse_date(day)
    row = await session.get(CalendarDay, day.isoformat())
    if row is not None:
        if row.day_type == STUDY:
            template = await session.get(ScheduleTemplate, row.template_id) if row.template_id else None
            if template is not None:
                return _plan_from_template(day, True, row.note or "", template)
            return _no_bells(day, True, "none", row.note or "", row.template_id)
        return _no_bells(day, True, row.day_type, row.note or "")

    template_id = store.get("schedule", "weekday_templates")[day.weekday()]
    if not template_id:
        return _no_bells(day, False, "none", "")
    template = await session.get(ScheduleTemplate, int(template_id))
    if template is None:
        return _no_bells(day, False, "none", "")
    return _plan_from_template(day, False, "", template)


def local_time_of(day: date, t: int, tz) -> datetime:
    """Локальное время события: арифметика «по стенке», поэтому верна и в переходы часов."""
    return datetime(day.year, day.month, day.day, tzinfo=tz) + timedelta(seconds=t)


async def template_usage(session, template_id: int, store: SettingsStore) -> dict:
    """Где используется шаблон — явные дни календаря и дни недели по умолчанию."""
    dates = (await session.execute(
        select(CalendarDay.date).where(CalendarDay.template_id == template_id).order_by(CalendarDay.date)
    )).scalars().all()
    weekdays = [i for i, tid in enumerate(store.get("schedule", "weekday_templates")) if tid == template_id]
    return {"dates": list(dates), "weekdays": weekdays}
