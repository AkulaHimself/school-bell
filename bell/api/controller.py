"""HTTP-интерфейс контроллеров: пакет расписания и файлы звуков.

Аутентификация — индивидуальный токен корпуса в заголовке Authorization: Bearer.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from ..context import AppContext
from ..services.commands import Target
from .deps import controller_target, fail, get_ctx, get_session

r = APIRouter(prefix="/api/controller", tags=["controller"])


@r.get("/bundle")
async def bundle(target: Target = Depends(controller_target), session: AsyncSession = Depends(get_session),
                 ctx: AppContext = Depends(get_ctx)):
    """Пакет расписания этого корпуса: события уже отфильтрованы по привязкам."""
    data = await ctx.bundles.build(session, target)
    return JSONResponse(content=data, headers={"Cache-Control": "no-store"})


@r.get("/files/{filename}")
async def sound_file(filename: str, target: Target = Depends(controller_target), ctx: AppContext = Depends(get_ctx)):
    try:
        path = ctx.media.cache_path(filename)
    except Exception:
        raise fail(404, "Файл не найден", code="not_found")
    if not path.is_file():
        raise fail(404, "Файл не найден", code="not_found")
    return FileResponse(path, media_type="audio/mpeg", headers={"Cache-Control": "no-cache"})
