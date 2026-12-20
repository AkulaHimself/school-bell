"""Дашборд: сводка состояния, ручной звонок, экстренные режимы."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from ..context import AppContext
from ..models import EVENT_KINDS, Sound, User
from ..schemas import EmergencyIn, ManualBellIn
from ..util import dt_to_iso, seconds_to_hms
from .deps import fail, get_ctx, get_session, require
from .helpers import default_sound_id, resolve_targets

r = APIRouter(prefix="/api/dashboard", tags=["dashboard"])

BELL = require("dashboard.bell")
EMERGENCY = require("dashboard.emergency")


@r.get("")
async def summary(user: User = Depends(require("dashboard.view")), session: AsyncSession = Depends(get_session),
                  ctx: AppContext = Depends(get_ctx)):
    """Всё для главного экрана одним запросом; изменения приходят по SSE (см. /api/events)."""
    now = ctx.store.now()
    today = now.date()
    plan = await ctx.bundles.plan(today)
    results = ctx.scheduler.results if ctx.scheduler.day == today else {}
    events = []
    for event in plan.events:
        item = event.to_dict()
        done = results.get(event.id)
        item["status"] = done["status"] if done else "pending"
        item["result"] = done or None
        events.append(item)

    nodes = ctx.registry.snapshot()
    upcoming = await ctx.bundles.next_event(now)
    next_event = None
    if upcoming is not None:
        next_plan, next_item, when = upcoming
        next_event = {
            "date": next_plan.date.isoformat(),
            "today": next_plan.date == today,
            "time": seconds_to_hms(next_item.t),
            "at": dt_to_iso(when, ctx.store.tz),
            "in_seconds": (when - now).total_seconds(),
            "label": next_item.label or EVENT_KINDS.get(next_item.kind, next_item.kind),
            "kind": next_item.kind,
            "template": next_plan.template_name,
            "day_type": next_plan.day_type,
            "building_ids": sorted(next_item.building_ids),
        }
    counts = {
        "buildings": len([n for n in nodes if not n.get("unknown")]),
        "online": len([n for n in nodes if n.get("online") and not n.get("unknown")]),
    }
    return {
        "now": dt_to_iso(now, ctx.store.tz),
        "server_time_ms": int(ctx.state.now().timestamp() * 1000),
        "timezone": ctx.store.get("system", "timezone"),
        "emergency": ctx.emergency.status(),
        "today": {**plan.to_dict(with_events=False), "events": events, "events_count": len(events)},
        "next": next_event,
        "nodes": nodes,
        "counts": counts,
        "broadcast": ctx.broadcast.status(),
        "mqtt_connected": ctx.bus.connected,
        "mqtt_error": ctx.state.mqtt_error,
        "bundle_version": ctx.bundles.version,
        "last_sync": ctx.bundles.last_sync,
        "sound_kinds": EVENT_KINDS,
    }


@r.post("/bell")
async def manual_bell(body: ManualBellIn, session: AsyncSession = Depends(get_session),
                      ctx: AppContext = Depends(get_ctx), user: User = Depends(BELL)):
    """Ручной звонок: во все корпуса или в выбранные."""
    targets, _unknown = await resolve_targets(ctx, body.building_ids)
    if not targets:
        raise fail(400, "Не выбран ни один корпус", code="no_targets")
    sound_id = body.sound_id
    if sound_id is not None and not await session.get(Sound, sound_id):
        raise fail(400, "Выбранный звук недоступен", code="unknown_sound")
    if sound_id is None:
        sound_id = await default_sound_id(session)
    if ctx.store.silence_active(ctx.state.now()) and not body.force:
        until = ctx.store.get("emergency", "silence_until")
        raise fail(409, "Включён режим «Тишина» — звонки отключены. Подтвердите принудительную подачу, "
                        "если звонок действительно нужен.", code="silence", silence_until=until)
    result = await ctx.commands.play(targets, sound_id=sound_id, relay=body.relay, source="manual",
                                     label="Ручной звонок")
    entry = await ctx.journal.add(
        session, category="bell", event="bell.manual", user_id=user.id,
        level="info" if result.delivered else "warning",
        message=f"Ручной звонок ({user.full_name or user.username}): "
                + ("отправлен в " + ", ".join(t.name for t in result.delivered) if result.delivered
                   else "не отправлен ни в один корпус")
                + ("; принудительно, при режиме «Тишина»" if body.force and ctx.store.silence_active() else "")
                + (f"; офлайн: {', '.join(t.name for t in result.offline)}" if result.offline else ""),
        details=result.to_dict())
    await session.commit()
    ctx.journal.publish(entry)
    return result.to_dict()


@r.post("/emergency")
async def emergency(body: EmergencyIn, session: AsyncSession = Depends(get_session),
                    ctx: AppContext = Depends(get_ctx), user: User = Depends(EMERGENCY)):
    """«Тишина» (отключить все звонки до времени) или «Тревога» (сигнал во все корпуса)."""
    try:
        if body.mode == "silence":
            until = None
            if body.active:
                until = body.until or ctx.emergency.default_silence_until()
            return await ctx.emergency.set_silence(until, user)
        return await ctx.emergency.set_alarm(body.active, user)
    except ValueError as exc:
        raise fail(400, str(exc), code="bad_request") from exc
