"""Корпуса: справочник (число не ограничено), параметры контроллера, токен, диагностика."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..context import AppContext
from ..models import Building, User
from ..schemas import BuildingIn, BuildingOrderIn, RelayIn
from ..seed import next_node_id
from ..security import new_secret
from ..services.commands import Target
from ..util import dt_to_iso
from .deps import current_user, fail, get_ctx, get_session, require
from .helpers import default_sound_id, runtime_by_node

r = APIRouter(prefix="/api/buildings", tags=["buildings"])

MANAGE = require("nodes.manage")


def building_dict(building: Building, ctx: AppContext, runtime: dict | None = None) -> dict:
    data = {
        "id": building.id,
        "name": building.name,
        "node_id": building.node_id,
        "ip": building.ip,
        "description": building.description,
        "sort_order": building.sort_order,
        "enabled": building.enabled,
        "audio_enabled": building.audio_enabled,
        "relay_enabled": building.relay_enabled,
        "relay_ms": building.relay_ms,
        "volume": building.volume,
        "token": building.token,
        "created_at": dt_to_iso(building.created_at, ctx.store.tz),
        "last_seen": dt_to_iso(building.last_seen, ctx.store.tz),
    }
    if runtime is not None:
        data["status"] = runtime
    return data


async def load_building(session: AsyncSession, building_id: int) -> Building:
    building = await session.get(Building, building_id)
    if building is None:
        raise fail(404, "Корпус не найден", code="not_found")
    return building


def _one(building: Building, ctx: AppContext) -> Target | None:
    return ctx.registry.target(building.node_id)


@r.get("")
async def list_buildings(user: User = Depends(current_user), session: AsyncSession = Depends(get_session),
                         ctx: AppContext = Depends(get_ctx)):
    """Доступен всем вошедшим: список нужен для выбора корпусов в звонке и вещании."""
    buildings = (await session.execute(
        select(Building).order_by(Building.sort_order, Building.id))).scalars().all()
    runtime = runtime_by_node(ctx)
    return [building_dict(b, ctx, runtime.get(b.node_id)) for b in buildings]


@r.post("", status_code=201)
async def create_building(body: BuildingIn, session: AsyncSession = Depends(get_session),
                          ctx: AppContext = Depends(get_ctx), user: User = Depends(MANAGE)):
    used = set((await session.execute(select(Building.node_id))).scalars())
    node_id = body.node_id or next_node_id(used)
    if node_id in used:
        raise fail(409, f"Идентификатор «{node_id}» уже используется другим корпусом", code="duplicate")
    building = Building(**body.model_dump(exclude={"node_id"}), node_id=node_id, token=new_secret(16))
    session.add(building)
    await session.commit()
    await ctx.registry.reload(session)
    await ctx.commands.config([Target.of(building)])
    await ctx.bundles.changed("добавлен корпус")
    entry = await ctx.journal.add(session, category="node", event="building.create", user_id=user.id,
                                  message=f"Добавлен корпус «{building.name}» ({building.node_id})")
    await session.commit()
    ctx.journal.publish(entry)
    return building_dict(building, ctx, runtime_by_node(ctx).get(building.node_id))


@r.get("/{building_id}")
async def get_building(building_id: int, session: AsyncSession = Depends(get_session),
                       ctx: AppContext = Depends(get_ctx), user: User = Depends(current_user)):
    building = await load_building(session, building_id)
    runtime = next((n for n in ctx.registry.snapshot() if n["node_id"] == building.node_id), None)
    return building_dict(building, ctx, runtime)


@r.put("/{building_id}")
async def update_building(building_id: int, body: BuildingIn, session: AsyncSession = Depends(get_session),
                          ctx: AppContext = Depends(get_ctx), user: User = Depends(MANAGE)):
    building = await load_building(session, building_id)
    old_node = building.node_id
    node_id = body.node_id or building.node_id
    taken = (await session.execute(
        select(Building.id).where(Building.node_id == node_id, Building.id != building.id))).scalar_one_or_none()
    if taken is not None:
        raise fail(409, f"Идентификатор «{node_id}» уже используется другим корпусом", code="duplicate")
    for field, value in body.model_dump().items():
        if field != "node_id":
            setattr(building, field, value)
    building.node_id = node_id
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise fail(409, "Конфликт идентификатора корпуса", code="duplicate") from exc
    if old_node != node_id:
        # контроллеру придётся прописать новый идентификатор — прежнее состояние неактуально
        ctx.registry.forget(old_node)
    await ctx.registry.reload(session)
    await ctx.commands.config([Target.of(building)])
    await ctx.bundles.changed("изменён корпус")
    entry = await ctx.journal.add(session, category="node", event="building.update", user_id=user.id,
                                  building_id=building.id,
                                  message=f"Изменены настройки корпуса «{building.name}»")
    await session.commit()
    ctx.journal.publish(entry)
    return building_dict(building, ctx)


@r.delete("/{building_id}")
async def delete_building(building_id: int, session: AsyncSession = Depends(get_session),
                          ctx: AppContext = Depends(get_ctx), user: User = Depends(MANAGE)):
    building = await load_building(session, building_id)
    name, node_id = building.name, building.node_id
    await session.delete(building)
    await session.commit()
    ctx.registry.forget(node_id)
    await ctx.registry.reload(session)
    if ctx.bus.connected:
        # снимаем retained-конфиг, чтобы перепрошитый контроллер не получил чужие настройки
        try:
            await ctx.bus.publish(ctx.bus.topic("cmd", node_id, "config"), "", retain=True)
        except Exception:
            pass
    await ctx.bundles.changed("удалён корпус")
    entry = await ctx.journal.add(session, category="node", event="building.delete", user_id=user.id,
                                  message=f"Корпус «{name}» ({node_id}) удалён")
    await session.commit()
    ctx.journal.publish(entry)
    return {"ok": True}


@r.post("/order")
async def reorder(body: BuildingOrderIn, session: AsyncSession = Depends(get_session),
                  ctx: AppContext = Depends(get_ctx), user: User = Depends(MANAGE)):
    for index, building_id in enumerate(body.ids):
        building = await session.get(Building, building_id)
        if building is not None:
            building.sort_order = index
    await session.commit()
    await ctx.registry.reload(session)
    return {"ok": True}


@r.post("/{building_id}/token")
async def regenerate_token(building_id: int, session: AsyncSession = Depends(get_session),
                           ctx: AppContext = Depends(get_ctx), user: User = Depends(MANAGE)):
    """Новый токен: старый сразу перестаёт работать — укажите новый в контроллере."""
    building = await load_building(session, building_id)
    building.token = new_secret(16)
    await session.commit()
    await ctx.registry.reload(session)
    entry = await ctx.journal.add(session, category="node", event="building.token", user_id=user.id,
                                  building_id=building.id, level="warning",
                                  message=f"Перевыпущен токен контроллера «{building.name}»")
    await session.commit()
    ctx.journal.publish(entry)
    return building_dict(building, ctx)


@r.post("/{building_id}/test")
async def test_bell(building_id: int, session: AsyncSession = Depends(get_session),
                    ctx: AppContext = Depends(get_ctx), user: User = Depends(MANAGE)):
    """Пробный звонок в один корпус (без проверки «Тишины» — это явное действие администратора)."""
    building = await load_building(session, building_id)
    target = _one(building, ctx)
    if target is None:
        raise fail(404, "Корпус не найден в справочнике", code="not_found")
    sound_id = await default_sound_id(session)
    result = await ctx.commands.play([target], sound_id=sound_id, source="manual",
                                     label=f"Пробный звонок: {building.name}")
    entry = await ctx.journal.add(
        session, category="bell", event="bell.test", user_id=user.id, building_id=building.id,
        level="info" if result.delivered else "warning",
        message=f"Пробный звонок в корпус «{building.name}»: " + ("отправлен" if result.delivered else "контроллер офлайн"),
        details=result.to_dict())
    await session.commit()
    ctx.journal.publish(entry)
    return result.to_dict()


@r.post("/{building_id}/relay")
async def test_relay(building_id: int, body: RelayIn, session: AsyncSession = Depends(get_session),
                     ctx: AppContext = Depends(get_ctx), user: User = Depends(MANAGE)):
    building = await load_building(session, building_id)
    target = _one(building, ctx)
    if target is None or not target.relay_enabled:
        raise fail(409, "У корпуса реле не включено в настройках", code="no_relay")
    result = await ctx.commands.relay([target], body.state, body.ms)
    entry = await ctx.journal.add(
        session, category="node", event="relay.test", user_id=user.id, building_id=building.id,
        message=f"Тест реле «{building.name}»: {body.state}" + (f" {body.ms} мс" if body.state == "pulse" else ""),
        details=result.to_dict())
    await session.commit()
    ctx.journal.publish(entry)
    return result.to_dict()


@r.post("/{building_id}/restart")
async def restart(building_id: int, session: AsyncSession = Depends(get_session),
                  ctx: AppContext = Depends(get_ctx), user: User = Depends(MANAGE)):
    building = await load_building(session, building_id)
    target = _one(building, ctx)
    if target is None:
        raise fail(404, "Корпус не найден в справочнике", code="not_found")
    result = await ctx.commands.restart([target])
    entry = await ctx.journal.add(session, category="node", event="node.restart", user_id=user.id,
                                  building_id=building.id, level="warning",
                                  message=f"Перезагрузка контроллера «{building.name}»")
    await session.commit()
    ctx.journal.publish(entry)
    return result.to_dict()


@r.post("/{building_id}/sync")
async def sync_one(building_id: int, session: AsyncSession = Depends(get_session),
                   ctx: AppContext = Depends(get_ctx), user: User = Depends(MANAGE)):
    building = await load_building(session, building_id)
    target = _one(building, ctx)
    if target is None:
        raise fail(404, "Корпус не найден в справочнике", code="not_found")
    return (await ctx.commands.sync([target], ctx.bundles.version)).to_dict()
