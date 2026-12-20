"""Журнал событий: звонки, вещание, связь с корпусами, отчёты контроллеров, входы."""
from __future__ import annotations

import csv
import io
from datetime import date, datetime, time, timedelta

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response
from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..context import AppContext
from ..models import LOG_CATEGORIES, LOG_LEVELS, LogEntry, User
from ..util import dt_to_iso
from .deps import get_ctx, get_session, require

r = APIRouter(prefix="/api/logs", tags=["logs"])

VIEW = require("logs.view")
MANAGE = require("settings.manage")
EXPORT_LIMIT = 50000


def apply_filters(stmt, tz, date_from: date | None, date_to: date | None, category, level, building_id,
                  source, q, event):
    """Даты в фильтре — по местному времени школы, в базе — UTC."""
    if date_from:
        stmt = stmt.where(LogEntry.ts >= datetime.combine(date_from, time.min, tzinfo=tz))
    if date_to:
        stmt = stmt.where(LogEntry.ts < datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=tz))
    if category:
        stmt = stmt.where(LogEntry.category == category)
    if level:
        stmt = stmt.where(LogEntry.level == level)
    if building_id:
        stmt = stmt.where(LogEntry.building_id == building_id)
    if source:
        stmt = stmt.where(LogEntry.source == source)
    if event:
        stmt = stmt.where(LogEntry.event == event)
    if q:
        pattern = f"%{q.strip()[:100]}%"
        stmt = stmt.where(or_(LogEntry.message.ilike(pattern), LogEntry.event.ilike(pattern)))
    return stmt


def building_names(ctx: AppContext) -> dict[int, str]:
    return {n["building_id"]: n["name"] for n in ctx.registry.snapshot() if n.get("building_id")}


@r.get("")
async def list_logs(
        date_from: date | None = Query(default=None, alias="from"),
        date_to: date | None = Query(default=None, alias="to"),
        category: str | None = Query(default=None),
        level: str | None = Query(default=None),
        building_id: int | None = Query(default=None),
        source: str | None = Query(default=None),
        q: str | None = Query(default=None, max_length=100),
        event: str | None = Query(default=None),
        page: int = Query(default=1, ge=1), page_size: int = Query(default=50, ge=10, le=500),
        user: User = Depends(VIEW), session: AsyncSession = Depends(get_session),
        ctx: AppContext = Depends(get_ctx)):
    base = apply_filters(select(LogEntry), ctx.store.tz, date_from, date_to, category, level, building_id,
                         source, q, event)
    total = int((await session.execute(select(func.count()).select_from(base.subquery()))).scalar_one())
    rows = (await session.execute(
        base.order_by(LogEntry.ts.desc(), LogEntry.id.desc())
        .offset((page - 1) * page_size).limit(page_size))).scalars().all()
    names = building_names(ctx)
    items = []
    for row in rows:
        item = ctx.journal.to_dict(row)
        item["building_name"] = names.get(row.building_id)
        items.append(item)
    return {"items": items, "total": total, "page": page, "page_size": page_size,
            "pages": max(1, -(-total // page_size))}


@r.get("/export")
async def export_logs(
        date_from: date | None = Query(default=None, alias="from"),
        date_to: date | None = Query(default=None, alias="to"),
        category: str | None = Query(default=None),
        level: str | None = Query(default=None),
        building_id: int | None = Query(default=None),
        source: str | None = Query(default=None),
        q: str | None = Query(default=None, max_length=100),
        event: str | None = Query(default=None),
        user: User = Depends(VIEW), session: AsyncSession = Depends(get_session),
        ctx: AppContext = Depends(get_ctx)):
    """Выгрузка в CSV: разделитель «;», UTF-8 с BOM — открывается в Excel."""
    base = apply_filters(select(LogEntry), ctx.store.tz, date_from, date_to, category, level,
                         building_id, source, q, event)
    rows = (await session.execute(
        base.order_by(LogEntry.ts, LogEntry.id).limit(EXPORT_LIMIT))).scalars().all()
    names = building_names(ctx)
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    writer.writerow(["Дата и время", "Категория", "Важность", "Событие", "Сообщение", "Корпус", "Источник",
                     "Автономно"])
    for row in rows:
        writer.writerow([
            dt_to_iso(row.ts, ctx.store.tz), row.category, row.level, row.event, row.message,
            names.get(row.building_id) or "", row.source, "да" if row.offline else "",
        ])
    stamp = ctx.store.now().strftime("%Y-%m-%d_%H%M")
    return Response(
        content=b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8"), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="school-bell-log-{stamp}.csv"'},
    )


@r.get("/facets")
async def facets(user: User = Depends(VIEW), ctx: AppContext = Depends(get_ctx)):
    return {
        "categories": LOG_CATEGORIES,
        "levels": LOG_LEVELS,
        "buildings": [{"id": t.id, "name": t.name} for t in ctx.registry.all],
    }


@r.delete("")
async def clear_logs(session: AsyncSession = Depends(get_session), ctx: AppContext = Depends(get_ctx),
                     user: User = Depends(MANAGE)):
    await session.execute(delete(LogEntry))
    entry = await ctx.journal.add(session, category="system", event="logs.clear", user_id=user.id,
                                  level="warning", message="Журнал событий очищен")
    await session.commit()
    ctx.journal.publish(entry)
    return {"ok": True}
