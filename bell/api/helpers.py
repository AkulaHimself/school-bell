"""Вспомогательные функции, общие для нескольких маршрутов."""
from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..context import AppContext
from ..models import Sound
from .deps import fail


async def default_sound_id(session: AsyncSession) -> int:
    """Звонок по умолчанию для ручного звонка; 0 = встроенный звонок прошивки."""
    sound = (await session.execute(
        select(Sound.id).where(Sound.is_system.is_(True), Sound.title == "Стандартный звонок"))).scalar_one_or_none()
    if sound is None:
        sound = (await session.execute(
            select(Sound.id).where(Sound.category == "bell").order_by(Sound.id))).scalars().first()
    return int(sound or 0)


def runtime_by_node(ctx: AppContext) -> dict[str, dict]:
    """Снимок состояния контроллеров по node_id (без неизвестных)."""
    return {n["node_id"]: n for n in ctx.registry.snapshot() if not n.get("unknown")}


async def resolve_targets(ctx: AppContext, building_ids: list[int] | None) -> tuple[list, list[int]]:
    """Корпусы для команды: все включённые либо перечисленные; неизвестные id → 404."""
    targets, unknown = ctx.targets(building_ids)
    if unknown:
        raise fail(404, f"Корпусы не найдены: {', '.join(map(str, unknown))}", code="not_found")
    return targets, unknown
