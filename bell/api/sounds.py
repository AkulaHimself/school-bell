"""Аудиотека: загрузка, обрезка, предпрослушивание, статус кэширования (sound_library)."""
from __future__ import annotations

import secrets
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..context import AppContext
from ..models import SOUND_CATEGORIES, Sound, TemplateEvent, User
from ..schemas import SoundMetaIn
from ..services.media import MediaError
from ..util import dt_to_iso
from .deps import current_user, fail, get_ctx, get_session, require
from .files import serve_file
from .helpers import default_sound_id

r = APIRouter(prefix="/api/sounds", tags=["sounds"])

EDIT = require("sounds.edit")
MP3 = "audio/mpeg"


def sound_dict(sound: Sound, ctx: AppContext) -> dict:
    return {
        "id": sound.id,
        "title": sound.title,
        "category": sound.category,
        "original_filename": sound.original_filename,
        "duration": sound.duration,
        "source_duration": sound.source_duration,
        "trim_start": sound.trim_start,
        "trim_end": sound.trim_end,
        "size": sound.size,
        "sha256": sound.sha256,
        "file": sound.file,
        "is_system": sound.is_system,
        "created_by": sound.created_by,
        "created_at": dt_to_iso(sound.created_at, ctx.store.tz),
        "cache": ctx.sound_cache_status(sound.id),
        "cacheable": sound.size <= int(float(ctx.store.get("media", "cache_max_mb")) * 1024 * 1024),
        "urls": {"audio": f"/api/sounds/{sound.id}/audio", "source": f"/api/sounds/{sound.id}/source"},
    }


async def load_sound(session: AsyncSession, sound_id: int) -> Sound:
    sound = await session.get(Sound, sound_id)
    if sound is None:
        raise fail(404, "Звук не найден", code="not_found")
    return sound


def _file(ctx: AppContext, sound: Sound, kind: str) -> Path:
    path = ctx.media.cache_path(sound.file) if kind == "audio" else ctx.media.master_path(sound.id)
    if not path.is_file():
        raise fail(404, "Файл отсутствует на сервере", code="file_missing")
    return path


@r.get("")
async def list_sounds(user: User = Depends(current_user), session: AsyncSession = Depends(get_session),
                      ctx: AppContext = Depends(get_ctx)):
    """Доступно всем вошедшим: джинглы нужны для вещания, названия — конструктору."""
    sounds = (await session.execute(select(Sound).order_by(Sound.category, Sound.id))).scalars().all()
    return [sound_dict(s, ctx) for s in sounds]


@r.post("", status_code=201)
async def upload(request: Request, file: UploadFile = File(...), title: str = Form(default=""),
                 category: str = Form(default="bell"), session: AsyncSession = Depends(get_session),
                 ctx: AppContext = Depends(get_ctx), user: User = Depends(EDIT)):
    if category not in SOUND_CATEGORIES:
        raise fail(400, "Неизвестная категория звука", code="bad_category")
    if not ctx.state.ffmpeg_ok:
        raise fail(503, "На сервере не настроена обработка звука (ffmpeg). Обратитесь к администратору.",
                   code="no_ffmpeg")
    ctx.media.ensure_dirs()
    temp = ctx.media.tmp_dir / f"upload_{secrets.token_hex(8)}"
    limit = int(ctx.store.get("media", "max_upload_mb")) * 1024 * 1024
    size = 0
    try:
        with temp.open("wb") as out:
            while chunk := await file.read(256 * 1024):
                size += len(chunk)
                if size > limit:
                    raise fail(413, f"Файл больше {limit // (1024 * 1024)} МБ", code="too_large")
                out.write(chunk)
        if size == 0:
            raise fail(400, "Пустой файл", code="empty")
        try:
            sound = await ctx.sound_library.import_file(
                session, temp, title=title, category=category,
                original_filename=file.filename or "sound", created_by=user.full_name or user.username)
        except MediaError as exc:
            raise fail(400, str(exc), code="bad_audio") from exc
        await session.commit()
    finally:
        temp.unlink(missing_ok=True)
    entry = await ctx.journal.add(session, category="system", event="sound.upload", user_id=user.id,
                                  message=f"В аудиотеку добавлен звук «{sound.title}»")
    await session.commit()
    ctx.journal.publish(entry)
    return sound_dict(sound, ctx)


@r.get("/{sound_id}")
async def get_sound(sound_id: int, session: AsyncSession = Depends(get_session),
                    ctx: AppContext = Depends(get_ctx), user: User = Depends(current_user)):
    return sound_dict(await load_sound(session, sound_id), ctx)


@r.put("/{sound_id}")
async def update_sound(sound_id: int, body: SoundMetaIn, session: AsyncSession = Depends(get_session),
                       ctx: AppContext = Depends(get_ctx), user: User = Depends(EDIT)):
    """Название, категория и границы фрагмента; при смене границ файл пересобирается."""
    sound = await load_sound(session, sound_id)
    retrim = (body.trim_start_ms != sound.trim_start or body.trim_end_ms != sound.trim_end)
    if retrim:
        end = body.trim_end_ms if body.trim_end_ms is not None else sound.source_duration
        if body.trim_start_ms >= sound.source_duration or end > sound.source_duration + 50:
            raise fail(400, "Границы фрагмента выходят за пределы файла", code="bad_trim")
        if not ctx.state.ffmpeg_ok:
            raise fail(503, "На сервере не настроена обработка звука (ffmpeg).", code="no_ffmpeg")
    sound.title, sound.category = body.title.strip(), body.category
    if retrim:
        sound.trim_start, sound.trim_end = body.trim_start_ms, body.trim_end_ms
        try:
            await ctx.sound_library.rebuild(sound)
        except MediaError as exc:
            raise fail(400, str(exc), code="bad_audio") from exc
    await session.commit()
    if retrim:
        await ctx.bundles.changed("изменён фрагмент звука")
    entry = await ctx.journal.add(session, category="system", event="sound.update", user_id=user.id,
                                  message=f"Изменён звук «{sound.title}»" + (" (обрезка)" if retrim else ""))
    await session.commit()
    ctx.journal.publish(entry)
    return sound_dict(sound, ctx)


@r.delete("/{sound_id}")
async def delete_sound(sound_id: int, session: AsyncSession = Depends(get_session),
                       ctx: AppContext = Depends(get_ctx), user: User = Depends(EDIT),
                       force: bool = Query(default=False)):
    sound = await load_sound(session, sound_id)
    if sound.is_system and not force:
        raise fail(409, "Встроенный звук можно удалить только с подтверждением", code="system_sound")
    usage = await ctx.sound_library.usage(session, sound.id)
    is_alarm = ctx.store.get("schedule", "alarm_sound_id") == sound.id
    if (usage["events"] or is_alarm) and not force:
        raise fail(409, "Звук используется: события шаблонов или сигнал тревоги. "
                        "Подтвердите удаление — события получат звонок по умолчанию.", code="in_use",
                   **usage, alarm=is_alarm)
    replacement = await default_sound_id(session)
    if replacement == sound.id:
        other = (await session.execute(
            select(Sound.id).where(Sound.id != sound.id, Sound.category == "bell").order_by(Sound.id)
        )).scalars().first()
        replacement = int(other) if other else None
    if usage["events"]:
        await session.execute(update(TemplateEvent).where(TemplateEvent.sound_id == sound.id)
                              .values(sound_id=replacement))
    if is_alarm:
        await ctx.store.update(session, {"schedule": {"alarm_sound_id": replacement}})
    ctx.sound_library.remove_files(sound)
    title = sound.title
    await session.delete(sound)
    await session.commit()
    await ctx.bundles.changed("удалён звук")
    entry = await ctx.journal.add(session, category="system", event="sound.delete", user_id=user.id,
                                  message=f"Из аудиотеки удалён звук «{title}»")
    await session.commit()
    ctx.journal.publish(entry)
    return {"ok": True}


@r.get("/{sound_id}/audio")
async def get_audio(sound_id: int, request: Request, session: AsyncSession = Depends(get_session),
                    ctx: AppContext = Depends(get_ctx), user: User = Depends(current_user)):
    """Итоговый фрагмент в формате контроллера — именно он уйдёт на ESP32."""
    sound = await load_sound(session, sound_id)
    return serve_file(request, _file(ctx, sound, "audio"), MP3, etag=sound.sha256[:32])


@r.get("/{sound_id}/source")
async def get_source(sound_id: int, request: Request, session: AsyncSession = Depends(get_session),
                     ctx: AppContext = Depends(get_ctx), user: User = Depends(current_user)):
    """Файл целиком — для предпрослушивания и инструмента обрезки."""
    sound = await load_sound(session, sound_id)
    return serve_file(request, _file(ctx, sound, "source"), MP3, etag=f"{sound.id}-{sound.source_duration}")
