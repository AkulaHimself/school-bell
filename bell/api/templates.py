"""Конструктор расписаний: шаблоны дней и сетки звонков (templates_schedule)."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from ..context import AppContext
from ..models import Building, CalendarDay, ScheduleTemplate, Sound, TemplateEvent, User, event_buildings
from ..schemas import TemplateEventIn, TemplateIn
from ..services.plans import template_usage
from ..util import parse_time, seconds_to_hms
from .deps import current_user, fail, get_ctx, get_session, require

r = APIRouter(prefix="/api/templates", tags=["templates"])

EDIT = require("templates.edit")
NO_USAGE = {"dates": 0, "weekdays": []}

# шаблон загружается целиком: события + привязки к корпусам
FULL_TEMPLATE = selectinload(ScheduleTemplate.events).selectinload(TemplateEvent.buildings)


def event_dict(event: TemplateEvent) -> dict:
    return {
        "id": event.id,
        "time": seconds_to_hms(event.time_sec),
        "t": event.time_sec,
        "kind": event.kind,
        "sound_id": event.sound_id,
        "relay": event.relay,
        "label": event.label,
        "building_ids": sorted(b.id for b in event.buildings),
    }


def template_dict(template: ScheduleTemplate, usage: dict) -> dict:
    events = sorted(template.events, key=lambda e: (e.time_sec, e.id or 0))
    return {
        "id": template.id,
        "name": template.name,
        "description": template.description,
        "color": template.color,
        "is_system": template.is_system,
        "events": [event_dict(e) for e in events],
        "usage": usage,
    }


def _new_event(item: TemplateEventIn) -> TemplateEvent:
    return TemplateEvent(time_sec=parse_time(item.time), kind=item.kind,
                         sound_id=item.sound_id, relay=item.relay, label=item.label.strip())


async def usage_map(session: AsyncSession, ctx: AppContext) -> dict[int, dict]:
    """Сколько дат и какие дни недели ссылаются на каждый шаблон."""
    rows = (await session.execute(
        select(CalendarDay.template_id, func.count()).group_by(CalendarDay.template_id))).all()
    result: dict[int, dict] = {int(tid): {"dates": int(count), "weekdays": []}
                               for tid, count in rows if tid is not None}
    for index, template_id in enumerate(ctx.store.get("schedule", "weekday_templates")):
        if template_id:
            result.setdefault(int(template_id), {"dates": 0, "weekdays": []})["weekdays"].append(index)
    return result


async def validate_events(session: AsyncSession, events: list[TemplateEventIn]) -> None:
    sound_ids = {e.sound_id for e in events if e.sound_id}
    if sound_ids:
        found = set((await session.execute(select(Sound.id).where(Sound.id.in_(sound_ids)))).scalars())
        if sound_ids - found:
            raise fail(400, "Один из выбранных звуков удалён. Обновите страницу и выберите звук заново.",
                       code="unknown_sound")
    building_ids = {i for e in events for i in e.building_ids}
    if building_ids:
        found = set((await session.execute(select(Building.id).where(Building.id.in_(building_ids)))).scalars())
        if building_ids - found:
            raise fail(400, "Один из корпусов удалён. Обновите страницу и выберите корпуса заново.",
                       code="unknown_building")


async def load_template(session: AsyncSession, template_id: int) -> ScheduleTemplate:
    """Перечитывает шаблон вместе с событиями и привязками.

    После commit'а в памяти остаются устаревшие привязки, а ленивая загрузка в
    async-сессии недоступна — поэтому всё загружается явно.
    """
    template = (await session.execute(
        select(ScheduleTemplate).where(ScheduleTemplate.id == template_id).options(FULL_TEMPLATE)
        .execution_options(populate_existing=True)      # перезаписать устаревшее состояние в памяти
    )).scalar_one_or_none()
    if template is None:
        raise fail(404, "Шаблон не найден", code="not_found")
    return template


async def assign_buildings(session: AsyncSession, pairs: list[tuple[TemplateEvent, TemplateEventIn]]) -> None:
    """Привязка событий к корпусам; пустой список = все корпуса.

    Строки пишутся напрямую в таблицу связи: присваивание коллекции в async-сессии
    потребовало бы ленивой загрузки прежнего значения.
    """
    ids = [event.id for event, _ in pairs]
    if not ids:
        return
    await session.execute(delete(event_buildings).where(event_buildings.c.event_id.in_(ids)))
    rows = [{"event_id": event.id, "building_id": building_id}
            for event, item in pairs for building_id in item.building_ids]
    if rows:
        await session.execute(insert(event_buildings), rows)


async def log_change(ctx: AppContext, session: AsyncSession, user: User, event: str, message: str) -> None:
    entry = await ctx.journal.add(session, category="system", event=event, user_id=user.id, message=message)
    await session.commit()
    ctx.journal.publish(entry)


@r.get("")
async def list_templates(user: User = Depends(current_user), session: AsyncSession = Depends(get_session),
                         ctx: AppContext = Depends(get_ctx)):
    """Доступно всем вошедшим: названия нужны календарю и дашборду."""
    templates = (await session.execute(select(ScheduleTemplate).order_by(ScheduleTemplate.id))).scalars().all()
    usage = await usage_map(session, ctx)
    return [template_dict(t, usage.get(t.id, NO_USAGE)) for t in templates]


@r.post("", status_code=201)
async def create_template(body: TemplateIn, session: AsyncSession = Depends(get_session),
                          ctx: AppContext = Depends(get_ctx), user: User = Depends(EDIT)):
    await validate_events(session, body.events)
    template = ScheduleTemplate(name=body.name, description=body.description, color=body.color)
    template.events = [_new_event(item) for item in body.events]
    session.add(template)
    await session.flush()                          # события получают id
    await assign_buildings(session, list(zip(template.events, body.events)))
    await session.commit()
    await ctx.bundles.changed("создан шаблон")
    await log_change(ctx, session, user, "template.create", f"Создан шаблон расписания «{template.name}»")
    return template_dict(await load_template(session, template.id), NO_USAGE)


@r.get("/{template_id}")
async def get_template(template_id: int, session: AsyncSession = Depends(get_session),
                       ctx: AppContext = Depends(get_ctx), user: User = Depends(current_user)):
    template = await load_template(session, template_id)
    return template_dict(template, (await usage_map(session, ctx)).get(template.id, NO_USAGE))


@r.put("/{template_id}")
async def update_template(template_id: int, body: TemplateIn, session: AsyncSession = Depends(get_session),
                          ctx: AppContext = Depends(get_ctx), user: User = Depends(EDIT)):
    """Заменяет шаблон целиком. События с сохранённым id обновляются на месте,
    поэтому уже прозвеневшие за сегодня звонки не повторяются."""
    template = await load_template(session, template_id)
    await validate_events(session, body.events)
    template.name, template.description, template.color = body.name, body.description, body.color

    existing = {e.id: e for e in template.events}
    pairs: list[tuple[TemplateEvent, TemplateEventIn]] = []
    kept: set[int] = set()
    for item in body.events:
        event = existing.get(item.id) if item.id is not None else None
        if event is None:
            event = TemplateEvent(template_id=template.id, time_sec=0, kind=item.kind)
            session.add(event)
        else:
            kept.add(event.id)
        event.time_sec = parse_time(item.time)
        event.kind = item.kind
        event.sound_id = item.sound_id
        event.relay = item.relay
        event.label = item.label.strip()
        pairs.append((event, item))
    for event in existing.values():
        if event.id not in kept:
            await session.delete(event)
    await session.flush()                          # новые события получают id
    await assign_buildings(session, pairs)
    await session.commit()
    await ctx.bundles.changed("изменён шаблон")
    await log_change(ctx, session, user, "template.update", f"Изменён шаблон расписания «{template.name}»")
    template = await load_template(session, template_id)
    return template_dict(template, (await usage_map(session, ctx)).get(template.id, NO_USAGE))


@r.delete("/{template_id}")
async def delete_template(template_id: int, session: AsyncSession = Depends(get_session),
                          ctx: AppContext = Depends(get_ctx), user: User = Depends(EDIT),
                          force: bool = Query(default=False)):
    template = await load_template(session, template_id)
    usage = await template_usage(session, template.id, ctx.store)
    if (usage["dates"] or usage["weekdays"]) and not force:
        raise fail(409, "Шаблон ещё используется: на него ссылаются дни календаря или дни недели. "
                        "Подтвердите удаление, чтобы снять эти ссылки.", code="in_use", **usage)
    if usage["dates"]:
        # дни возвращаются к расписанию дня недели по умолчанию
        await session.execute(delete(CalendarDay).where(CalendarDay.template_id == template.id))
    if usage["weekdays"]:
        weekday = list(ctx.store.get("schedule", "weekday_templates"))
        for index in usage["weekdays"]:
            weekday[index] = None
        await ctx.store.update(session, {"schedule": {"weekday_templates": weekday}})
    name = template.name
    await session.delete(template)
    await session.commit()
    await ctx.bundles.changed("удалён шаблон")
    await log_change(ctx, session, user, "template.delete", f"Удалён шаблон расписания «{name}»")
    return {"ok": True}


@r.post("/{template_id}/duplicate", status_code=201)
async def duplicate_template(template_id: int, session: AsyncSession = Depends(get_session),
                             ctx: AppContext = Depends(get_ctx), user: User = Depends(EDIT)):
    source = await load_template(session, template_id)
    originals = sorted(source.events, key=lambda e: (e.time_sec, e.id or 0))
    copy = ScheduleTemplate(name=(source.name + " (копия)")[:100], description=source.description,
                            color=source.color)
    copy.events = [TemplateEvent(time_sec=e.time_sec, kind=e.kind, sound_id=e.sound_id,
                                 relay=e.relay, label=e.label) for e in originals]
    session.add(copy)
    await session.flush()
    pairs = [(clone, TemplateEventIn(time=seconds_to_hms(e.time_sec), kind=e.kind, sound_id=e.sound_id,
                                     relay=e.relay, label=e.label,
                                     building_ids=[b.id for b in e.buildings]))
             for clone, e in zip(copy.events, originals)]
    await assign_buildings(session, pairs)
    await session.commit()
    await ctx.bundles.changed("создан шаблон")
    return template_dict(await load_template(session, copy.id), NO_USAGE)
