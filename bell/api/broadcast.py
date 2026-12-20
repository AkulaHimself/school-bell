"""Голосовое вещание (сценарий 3.3) и быстрые пресеты — джинглы.

Браузер → WebSocket (PCM, кадры по 20 мс) → сервер → RTP/UDP → контроллеры.
"""
from __future__ import annotations

import json
import logging
from typing import AsyncIterator
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..context import AppContext
from ..models import LoginSession, Sound, User, utcnow
from ..schemas import JingleIn
from ..security import has_permission, hash_token
from ..services.audio import BroadcastBusy, MAX_STREAM_BYTES
from .deps import (SESSION_COOKIE, effective_permissions, fail, get_ctx, get_session, require)
from .helpers import resolve_targets

log = logging.getLogger("bell.broadcast")

r = APIRouter(prefix="/api/broadcast", tags=["broadcast"])

USE = require("broadcast.use")


def _user_info(user: User) -> dict:
    return {"id": user.id, "username": user.username, "name": user.full_name or user.username}


@r.get("/status")
async def status(user: User = Depends(USE), ctx: AppContext = Depends(get_ctx)):
    return {**ctx.broadcast.status(), "sample_rate": int(ctx.store.get("media", "sample_rate"))}


@r.get("/presets")
async def presets(user: User = Depends(USE), session: AsyncSession = Depends(get_session),
                  ctx: AppContext = Depends(get_ctx)):
    """Джинглы — первыми в списке, затем остальные звуки (их тоже можно запустить в эфир)."""
    sounds = (await session.execute(select(Sound).order_by(Sound.category, Sound.id))).scalars().all()
    limit = MAX_STREAM_BYTES // 2 * 1000
    items = [{
        "id": s.id, "title": s.title, "category": s.category, "duration": s.duration,
        "trim_start": s.trim_start, "cache": ctx.sound_cache_status(s.id),
        "too_long": s.duration > limit,
    } for s in sounds]
    order = {"jingle": 0, "bell": 1, "music": 2, "alarm": 3}
    items.sort(key=lambda i: order.get(i["category"], 9))
    return items


@r.post("/jingle")
async def play_jingle(body: JingleIn, session: AsyncSession = Depends(get_session),
                      ctx: AppContext = Depends(get_ctx), user: User = Depends(USE)):
    """Запустить готовый фрагмент в выбранные корпуса потоковым воспроизведением."""
    targets, _unknown = await resolve_targets(ctx, body.building_ids)
    targets = [t for t in targets if t.enabled]
    sound = await session.get(Sound, body.sound_id)
    if sound is None:
        raise fail(404, "Звук не найден", code="not_found")
    try:
        return await ctx.broadcast.play_jingle(_user_info(user), sound, targets)
    except BroadcastBusy as exc:
        raise fail(409, str(exc), code="busy") from exc
    except FileNotFoundError as exc:
        raise fail(404, str(exc), code="file_missing") from exc


@r.post("/stop")
async def stop(user: User = Depends(USE), ctx: AppContext = Depends(get_ctx)):
    """Остановить джингл в эфире."""
    return {"stopped": await ctx.broadcast.stop_jingle()}


# --- WebSocket микрофона ------------------------------------------------------

async def _ws_user(ws: WebSocket, ctx: AppContext) -> User | None:
    token = ws.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    async with ctx.db.sessions() as session:
        row = await session.get(LoginSession, hash_token(token))
        if row is None or row.expires_at <= utcnow():
            return None
        user = await session.get(User, row.user_id)
        if user is None or not user.enabled or user.role is None:
            return None
        return user


async def _inbound(ws: WebSocket) -> AsyncIterator[tuple[str, bytes | str]]:
    """Кадры микрофона от браузера.

    По спецификации ASGI сообщения клиента имеют тип websocket.receive и ключи
    bytes/text; websocket.send с ключом data — старый вариант (для совместимости
    с прежними версиями ASGI-серверов).
    """
    while True:
        message = await ws.receive()
        kind = message["type"]
        if kind == "websocket.disconnect":
            return
        if kind not in ("websocket.receive", "websocket.send"):
            continue
        data = message.get("bytes", message.get("data"))
        if isinstance(data, bytes):
            yield ("bytes", data)
        elif isinstance(data, str):
            yield ("text", data)
        elif isinstance(message.get("text"), str):
            yield ("text", message["text"])


def _say(ws: WebSocket):
    async def say(payload: dict) -> None:
        try:
            await ws.send_text(json.dumps(payload, ensure_ascii=False))
        except Exception:
            pass      # клиент уже ушёл — это обработает receive()
    return say


@r.websocket("/ws")
async def microphone(ws: WebSocket, targets: str = "", chime: int | None = None):
    """?targets=1,2,3 (пусто — все корпуса) и chime=<id звука> — гонг перед включением микрофона."""
    ctx: AppContext = ws.app.state.ctx
    origin = ws.headers.get("origin")
    if origin and urlsplit(origin).netloc != ws.headers.get("host"):
        await ws.close(code=1008)       # чужой сайт не может говорить в школьную сеть
        return
    user = await _ws_user(ws, ctx)
    if user is None:
        await ws.close(code=4401)
        return
    if not has_permission(effective_permissions(user.role), "broadcast.use"):
        await ws.close(code=4403)
        return
    await ws.accept()

    live = None
    try:
        ids = [int(x) for x in targets.split(",") if x.strip().strip("all")] if targets.strip() else None
        selected, unknown = ctx.targets(ids)
        if unknown:
            raise ValueError("Среди выбранных корпусов есть удалённые — обновите страницу")
        selected = [t for t in selected if t.enabled]
        chime_data = None
        async with ctx.db.sessions() as session:
            if chime is not None:
                sound = await session.get(Sound, chime)
                if sound is not None:
                    source = ctx.media.source_path(sound)
                    if source.is_file():
                        chime_data = (await ctx.media.decode_pcm(source, sound.trim_start, sound.trim_end),
                                      sound.title)
        live = await ctx.broadcast.start_live(_user_info(user), selected, chime_data)
        frame_bytes = live.rate // 50 * 2
        await _say(ws)({"type": "ready", "session": live.session, "rate": live.rate,
                        "frame_ms": 20, "frame_bytes": frame_bytes, "targets": live.names})
        await ctx.broadcast.pump_live(live, _inbound(ws), _say(ws))
    except (WebSocketDisconnect, RuntimeError):
        pass
    except ValueError as exc:
        await _say(ws)({"type": "error", "message": str(exc)})
        await ws.close(code=4000)
    except Exception:
        log.exception("Ошибка сеанса вещания")
        await ws.close(code=1011)
    finally:
        if live is not None:
            await ctx.broadcast.end_live(live)
