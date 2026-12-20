"""Календарь учебного года: назначение шаблонов по датам и дням недели (calendar)."""
from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, Query
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..context import AppContext
from ..models import DAY_TYPES, Building, CalendarDay, ScheduleTemplate, User
from ..schemas import CalendarClearIn, CalendarRangeIn, WeekdayTemplatesIn
from ..services.plans import STUDY
from ..util import date_range
from .deps import current_user, fail, get_ctx, get_session, require

r = APIRouter(prefix="/api/calendar", tags=["calendar"])

EDIT = require("calendar.edit")
MAX_RANGE_DAYS = 731


def _dates(body) -> list[date]:
    """Даты операции: либо явный список, либо диапазон с фильтром по дням недели."""
    if body.dates:
        return sorted(set(body.dates))
    if body.from_date is None or body.to_date is None:
        return []
    days = list(date_range(body.from_date, body.to_date))
    if body.weekdays:
        days = [d for d in days if d.weekday() in body.weekdays]
    return days


async def _template_ids(session: AsyncSession) -> set[int]:
    return set((await session.execute(select(ScheduleTemplate.id))).scalars())


@r.get("")
async def get_calendar(user: User = Depends(current_user), session: AsyncSession = Depends(get_session),
                       ctx: AppContext = Depends(get_ctx),
                       start: date = Query(alias="from"), end: date = Query(alias="to")):
    """Явные записи за период + всё нужное, чтобы раскрасить месяц: шаблоны и дни недели."""
    if end < start or (end - start).days > MAX_RANGE_DAYS:
        raise fail(400, "Неверный период", code="bad_range")
    rows = (await session.execute(select(CalendarDay).where(
        CalendarDay.date >= start.isoformat(), CalendarDay.date <= end.isoformat()))).scalars().all()
    templates = (await session.execute(select(ScheduleTemplate).order_by(ScheduleTemplate.id))).scalars().all()
    return {
        "days": {row.date: {"day_type": row.day_type, "template_id": row.template_id, "note": row.note}
                 for row in rows},
        "templates": [{"id": t.id, "name": t.name, "color": t.color} for t in templates],
        "weekday_templates": ctx.store.get("schedule", "weekday_templates"),
        "day_types": DAY_TYPES,
    }


@r.get("/day/{day}")
async def day_plan(day: date, user: User = Depends(current_user), session: AsyncSession = Depends(get_session),
                   ctx: AppContext = Depends(get_ctx)):
    """Как прозвенит конкретный день с учётом явной записи и расписания дня недели."""
    plan = await ctx.bundles.plan(day)
    buildings = (await session.execute(select(Building).order_by(Building.sort_order, Building.id))).scalars().all()
    names = {b.id: b.name for b in buildings}
    events = []
    for event in plan.events:
        item = event.to_dict()
        item["building_names"] = [names.get(i, f"#{i}") for i in item["building_ids"]]
        events.append(item)
    results = ctx.scheduler.results if ctx.scheduler.day == day else {}
    return {
        **plan.to_dict(with_events=False),
        "events": events,
        "results": results,
        "buildings": [{"id": b.id, "name": b.name} for b in buildings],
        "used_by_weekday": ctx.store.get("schedule", "weekday_templates")[day.weekday()],
    }


@r.put("/range")
async def set_range(body: CalendarRangeIn, session: AsyncSession = Depends(get_session),
                    ctx: AppContext = Depends(get_ctx), user: User = Depends(EDIT)):
    """Массовое назначение: учебный день по шаблону, каникулы или праздничный день."""
    if body.day_type == STUDY and body.template_id not in await _template_ids(session):
        raise fail(400, "Шаблон не найден", code="unknown_template")
    dates = _dates(body)
    if not dates:
        raise fail(400, "Не выбрана ни одна дата", code="empty")
    existing = {row.date: row for row in (await session.execute(select(CalendarDay).where(
        CalendarDay.date.in_([d.isoformat() for d in dates])))).scalars().all()}
    for day in dates:
        key = day.isoformat()
        row = existing.get(key)
        if row is None:
            row = CalendarDay(date=key, note="")
            session.add(row)
        row.day_type = body.day_type
        row.template_id = body.template_id if body.day_type == STUDY else None
        if body.note is not None:
            row.note = body.note.strip()[:255]
    await session.commit()
    await ctx.bundles.changed("изменён календарь")
    label = DAY_TYPES[body.day_type]
    span = f"{dates[0].strftime('%d.%m.%Y')} — {dates[-1].strftime('%d.%m.%Y')}" if len(dates) > 1 \
        else dates[0].strftime('%d.%m.%Y')
    entry = await ctx.journal.add(
        session, category="system", event="calendar.assign", user_id=user.id,
        message=f"Календарь: «{label}» на {len(dates)} дн. ({span})", details={"day_type": body.day_type})
    await session.commit()
    ctx.journal.publish(entry)
    return {"ok": True, "updated": len(dates)}


@r.delete("/range")
async def clear_range(body: CalendarClearIn, session: AsyncSession = Depends(get_session),
                      ctx: AppContext = Depends(get_ctx), user: User = Depends(EDIT)):
    """Снять явные записи — дни возвращаются к расписанию своих дней недели."""
    dates = _dates(body)
    if not dates:
        raise fail(400, "Не выбрана ни одна дата", code="empty")
    result = await session.execute(delete(CalendarDay).where(
        CalendarDay.date.in_([d.isoformat() for d in dates])))
    await session.commit()
    await ctx.bundles.changed("очищен календарь")
    entry = await ctx.journal.add(
        session, category="system", event="calendar.clear", user_id=user.id,
        message=f"Календарь: сняты настройки с {int(result.rowcount or 0)} дн.")
    await session.commit()
    ctx.journal.publish(entry)
    return {"ok": True, "removed": int(result.rowcount or 0)}


@r.put("/defaults")
async def set_defaults(body: WeekdayTemplatesIn, session: AsyncSession = Depends(get_session),
                       ctx: AppContext = Depends(get_ctx), user: User = Depends(EDIT)):
    """Шаблоны дней недели: действуют для любой даты без явной записи в календаре."""
    known = await _template_ids(session)
    unknown = [i for i in body.weekday_templates if i is not None and i not in known]
    if unknown:
        raise fail(400, "Шаблон не найден", code="unknown_template")
    await ctx.store.update(session, {"schedule": {"weekday_templates": body.weekday_templates}})
    await session.commit()
    await ctx.bundles.changed("дни недели по умолчанию")
    entry = await ctx.journal.add(session, category="system", event="calendar.defaults", user_id=user.id,
                                  message="Календарь: изменены шаблоны дней недели")
    await session.commit()
    ctx.journal.publish(entry)
    return {"weekday_templates": body.weekday_templates}
