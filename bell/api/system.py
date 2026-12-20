"""Системные маршруты: мастер настройки, параметры, диагностика, резервная копия,
принудительная синхронизация расписаний и поток событий для панели (SSE)."""
from __future__ import annotations

import asyncio
import json
import logging
import platform
import sqlite3
from pathlib import Path

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from .. import __version__
from ..context import AppContext
from ..models import Building, LogEntry, ScheduleTemplate, Sound, User, utcnow
from ..schemas import SettingsIn, SetupIn
from ..seed import create_admin, create_buildings
from ..services.bus import MqttBus
from ..util import dt_to_iso, fmt_bytes
from .deps import fail, get_ctx, get_session, require, require_any

log = logging.getLogger("bell.system")

r = APIRouter(prefix="/api", tags=["system"])

MANAGE = require("settings.manage")
SYNC = require_any("calendar.edit", "nodes.manage")
# права, при наличии любого из которых пользователь получает поток событий
LIVE_PAGES = ("dashboard.view", "nodes.view", "logs.view", "calendar.view", "templates.view",
              "sounds.view", "broadcast.use", "settings.manage", "users.manage")
SECRET_FIELDS = ("password", "ota_password")
FORMAT_KEYS = ("sample_rate", "bitrate")     # их смена требует перекодировать аудиотеку


async def user_count(ctx: AppContext) -> int:
    async with ctx.db.sessions() as session:
        return int((await session.execute(select(func.count()).select_from(User))).scalar_one() or 0)


# --- мастер первичной настройки ------------------------------------------------

@r.get("/meta")
async def meta(ctx: AppContext = Depends(get_ctx)):
    """Публичные сведения для экрана входа и решение «показывать ли мастер настройки»."""
    return {
        "version": __version__,
        "needs_setup": await user_count(ctx) == 0,
        "school_name": ctx.store.get("system", "school_name"),
        "timezone": ctx.store.get("system", "timezone"),
    }


@r.post("/setup", status_code=201)
async def setup(body: SetupIn, session: AsyncSession = Depends(get_session), ctx: AppContext = Depends(get_ctx)):
    """Работает один раз — пока в системе нет ни одного пользователя."""
    if (await session.execute(select(User.id).limit(1))).first():
        raise fail(409, "Система уже настроена", code="already_setup")
    await create_admin(session, body.username, body.password, body.full_name)
    created = await create_buildings(session, body.buildings_count, body.ip_start)
    await ctx.store.update(session, {"system": {"school_name": body.school_name.strip(),
                                                "timezone": body.timezone}})
    await session.commit()
    await ctx.store.load(session)
    await ctx.registry.reload(session)
    await ctx.commands.config(ctx.registry.all)
    entry = await ctx.journal.add(
        session, category="system", event="system.setup",
        message=f"Первичная настройка: «{body.school_name}», администратор {body.username}, "
                f"корпусов: {len(created)}")
    await session.commit()
    ctx.journal.publish(entry)
    return {"ok": True, "buildings": len(created), "username": body.username}


# --- настройки -----------------------------------------------------------------

def settings_payload(ctx: AppContext) -> dict:
    data = ctx.store.public()
    detected = ctx.store.server_ip()
    data["system"]["server_ip_detected"] = detected
    data["controller"]["ntp_effective"] = data["controller"]["ntp_server"] or detected
    data["_options"] = {"sample_rates": [16000, 22050, 24000, 32000, 44100, 48000],
                        "bitrates": [32, 48, 64, 96, 128]}
    return data


@r.get("/settings")
async def get_settings(user: User = Depends(MANAGE), ctx: AppContext = Depends(get_ctx)):
    return settings_payload(ctx)


async def rebuild_all_sounds(ctx: AppContext) -> None:
    """Перекодирует аудиотеку после смены частоты или битрейта (в фоне, с прогрессом)."""
    progress = {"total": 0, "done": 0, "running": True}
    ctx.state.media_rebuild = progress
    try:
        async with ctx.db.sessions() as session:
            sounds = (await session.execute(select(Sound))).scalars().all()
            progress["total"] = len(sounds)
            for sound in sounds:
                await ctx.sound_library.rebuild(sound)
                progress["done"] += 1
            await session.commit()
        await ctx.bundles.changed("перекодирована аудиотека")
        await ctx.journal.emit(category="system", event="media.rebuild",
                               message=f"Аудиотека перекодирована в новый формат: {progress['done']} файлов")
    except Exception:
        log.exception("Ошибка перекодирования аудиотеки")
        await ctx.journal.emit(category="system", event="media.rebuild", level="error",
                               message="Ошибка перекодирования аудиотеки — подробности в журнале сервера")
    finally:
        progress["running"] = False


@r.put("/settings")
async def update_settings(body: SettingsIn, session: AsyncSession = Depends(get_session),
                          ctx: AppContext = Depends(get_ctx), user: User = Depends(MANAGE)):
    """Передаются только изменённые поля. Секреты: "" — оставить прежний, null — очистить."""
    changes = {group: getattr(body, group).model_dump(exclude_unset=True)
               for group in body.model_dump(exclude_unset=True)}
    if not any(changes.values()):
        raise fail(400, "Нет изменений", code="empty")

    format_changed = any(key in FORMAT_KEYS and value != ctx.store.get("media", key)
                         for key, value in changes.get("media", {}).items())
    names = [f"{group}.{key}" for group, params in changes.items()
             for key in params if key not in SECRET_FIELDS]
    await ctx.store.update(session, changes)
    await session.commit()

    if "mqtt" in changes:
        await ctx.bus.restart()
    if {"controller", "stream"} & changes.keys():
        await ctx.commands.config(ctx.registry.all)
    if format_changed and ctx.state.ffmpeg_ok:
        asyncio.create_task(rebuild_all_sounds(ctx), name="bell-media-rebuild")   # отдельно вызовет changed()
    elif {"schedule", "system", "media"} & changes.keys():
        await ctx.bundles.changed("изменены настройки")

    entry = await ctx.journal.add(
        session, category="system", event="settings.update", user_id=user.id,
        message="Изменены настройки: " + (", ".join(names) if names else "пароли доступа"))
    await session.commit()
    ctx.journal.publish(entry)
    return settings_payload(ctx)


# --- диагностика и обслуживание -----------------------------------------------

@r.get("/system/status")
async def system_status(user: User = Depends(MANAGE), session: AsyncSession = Depends(get_session),
                        ctx: AppContext = Depends(get_ctx)):
    db_path = (Path(ctx.env.data_dir) / "bell.db") if ctx.db.is_sqlite else None
    db_size = db_path.stat().st_size if db_path and db_path.exists() else None
    counts = {}
    for name, model in (("buildings", Building), ("templates", ScheduleTemplate), ("sounds", Sound),
                        ("users", User), ("logs", LogEntry)):
        counts[name] = int((await session.execute(select(func.count()).select_from(model))).scalar_one() or 0)
    mqtt = ctx.store.get("mqtt")
    return {
        "version": __version__,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "started_at": dt_to_iso(ctx.state.started_at, ctx.store.tz),
        "uptime_s": int((utcnow() - ctx.state.started_at).total_seconds()),
        "ffmpeg": {"ok": ctx.state.ffmpeg_ok, "error": ctx.state.ffmpeg_error},
        "mqtt": {
            "enabled": isinstance(ctx.bus, MqttBus), "connected": ctx.bus.connected,
            "error": ctx.state.mqtt_error, "host": mqtt["host"], "port": mqtt["port"],
            "base_topic": mqtt["base_topic"],
            "last_connect": dt_to_iso(ctx.state.mqtt_last_connect, ctx.store.tz),
            "reconnects": ctx.state.mqtt_reconnects,
        },
        "db": {"kind": "sqlite" if ctx.db.is_sqlite else "postgresql", "size": db_size,
               "size_text": fmt_bytes(db_size), "path": str(db_path) if db_path else None},
        "media": {name: {"bytes": size, "text": fmt_bytes(size)} for name, size in (
            ("original", ctx.media.dir_size(ctx.media.original_dir)),
            ("master", ctx.media.dir_size(ctx.media.master_dir)),
            ("cache", ctx.media.dir_size(ctx.media.cache_dir)),
        )},
        "disk": {**ctx.media.disk_usage(), "free_text": fmt_bytes(ctx.media.disk_usage()["free"])},
        "counts": counts,
        "bundle_version": ctx.bundles.version,
        "last_sync": ctx.bundles.last_sync,
        "scheduler": {"day": ctx.scheduler.day.isoformat() if ctx.scheduler.day else None},
        "sse_clients": ctx.events.subscriber_count,
        "server_ip": ctx.store.server_ip(),
        "stream": ctx.store.get("stream"),
        "media_rebuild": ctx.state.media_rebuild,
    }


@r.get("/system/backup")
async def backup(ctx: AppContext = Depends(get_ctx), user: User = Depends(MANAGE)):
    """Снимок базы данных: для SQLite — консистентная копия через online backup."""
    if not ctx.db.is_sqlite:
        raise fail(409, "Резервное копирование через панель доступно только для SQLite", code="unsupported")
    source = Path(ctx.env.data_dir) / "bell.db"
    if not source.is_file():
        raise fail(404, "База данных не найдена", code="not_found")
    ctx.media.ensure_dirs()
    stamp = ctx.store.now().strftime("%Y%m%d-%H%M%S")
    target = ctx.media.tmp_dir / f"backup-{stamp}.db"

    def _copy() -> None:
        src = sqlite3.connect(source)
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()

    await asyncio.to_thread(_copy)
    await ctx.journal.emit(category="system", event="backup.download", user_id=user.id,
                           message="Скачана резервная копия базы данных")
    return FileResponse(target, filename=f"school-bell-{stamp}.db",
                        background=BackgroundTask(target.unlink, missing_ok=True))


@r.post("/system/sync")
async def sync_all(force: bool = Query(default=False), ctx: AppContext = Depends(get_ctx),
                   user: User = Depends(SYNC)):
    """«Отправить расписание на контроллеры»: обновляет локальный кэш во flash-памяти ESP32."""
    return await ctx.bundles.sync_all(force=force)


# --- поток событий для панели --------------------------------------------------

@r.get("/events")
async def events(request: Request, ctx: AppContext = Depends(get_ctx),
                 user: User = Depends(require_any(*LIVE_PAGES))):
    """SSE: статусы корпусов, журнал, экстренные режимы, вещание, версия расписания."""
    queue = ctx.events.subscribe()

    async def stream():
        yield "retry: 3000\n\n"
        hello = json.dumps({"server_time_ms": int(ctx.state.now().timestamp() * 1000)})
        yield f"event: hello\ndata: {hello}\n\n"
        try:
            while not await request.is_disconnected():
                try:
                    event, data = await asyncio.wait_for(queue.get(), 20.0)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"      # чтобы прокси не закрыли соединение
                    continue
                payload = json.dumps(data, ensure_ascii=False, default=str)
                yield f"event: {event}\ndata: {payload}\n\n"
        finally:
            ctx.events.unsubscribe(queue)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
