"""Управление доступом: пользователи и роли с матрицей прав."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..context import AppContext
from ..models import Role, User
from ..schemas import RoleIn, UserIn
from ..security import WILDCARD, hash_password
from ..util import dt_to_iso
from .deps import fail, get_ctx, get_session, require

users = APIRouter(prefix="/api/users", tags=["users"])
roles = APIRouter(prefix="/api/roles", tags=["roles"])

MANAGE = require("users.manage")


def user_dict(user: User, ctx: AppContext) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "full_name": user.full_name,
        "enabled": user.enabled,
        "role_id": user.role_id,
        "role": {"id": user.role.id, "key": user.role.key, "name": user.role.name},
        "created_at": dt_to_iso(user.created_at, ctx.store.tz),
        "last_login_at": dt_to_iso(user.last_login_at, ctx.store.tz),
    }


def role_dict(role: Role, users_count: int) -> dict:
    return {
        "id": role.id, "key": role.key, "name": role.name, "description": role.description,
        "permissions": list(role.permissions or []), "system": role.system, "users": users_count,
    }


async def role_counts(session: AsyncSession) -> dict[int, int]:
    rows = (await session.execute(select(User.role_id, func.count()).group_by(User.role_id))).all()
    return {int(role_id): int(count) for role_id, count in rows}


async def is_last_admin(session: AsyncSession, user: User) -> bool:
    """Права администратора должны остаться хоть у одной активной учётной записи."""
    others = (await session.execute(
        select(User).join(Role, Role.id == User.role_id)
        .where(User.id != user.id, User.enabled.is_(True)))).scalars().all()
    return not any(WILDCARD in (u.role.permissions or []) for u in others)


def grants_admin(role: Role) -> bool:
    return WILDCARD in (role.permissions or [])


async def audit(ctx: AppContext, session: AsyncSession, actor: User, event: str, message: str) -> None:
    entry = await ctx.journal.add(session, category="auth", event=event, user_id=actor.id, message=message)
    await session.commit()
    ctx.journal.publish(entry)


async def hash_async(password: str) -> str:
    """PBKDF2 считается ~0,2 с — уходим из цикла событий, чтобы не тормозить вещание."""
    return await asyncio.to_thread(hash_password, password)


# --- пользователи -------------------------------------------------------------

@users.get("")
async def list_users(user: User = Depends(MANAGE), session: AsyncSession = Depends(get_session),
                     ctx: AppContext = Depends(get_ctx)):
    rows = (await session.execute(select(User).order_by(User.username))).scalars().all()
    return [user_dict(u, ctx) for u in rows]


@users.post("", status_code=201)
async def create_user(body: UserIn, session: AsyncSession = Depends(get_session),
                      ctx: AppContext = Depends(get_ctx), actor: User = Depends(MANAGE)):
    if not body.password:
        raise fail(400, "Укажите пароль", code="no_password")
    if (await session.execute(select(User.id).where(User.username == body.username))).first():
        raise fail(409, "Такой логин уже занят", code="duplicate")
    role = await session.get(Role, body.role_id)
    if role is None:
        raise fail(400, "Роль не найдена", code="unknown_role")
    user = User(username=body.username, full_name=body.full_name.strip(), role_id=role.id,
                enabled=body.enabled, password_hash=await hash_async(body.password))
    session.add(user)
    await session.commit()
    await audit(ctx, session, actor, "user.create", f"Создана учётная запись «{user.username}» ({role.name})")
    return user_dict(user, ctx)


@users.put("/{user_id}")
async def update_user(user_id: int, body: UserIn, session: AsyncSession = Depends(get_session),
                      ctx: AppContext = Depends(get_ctx), actor: User = Depends(MANAGE)):
    user = await session.get(User, user_id)
    if user is None:
        raise fail(404, "Пользователь не найден", code="not_found")
    role = await session.get(Role, body.role_id)
    if role is None:
        raise fail(400, "Роль не найдена", code="unknown_role")
    taken = (await session.execute(
        select(User.id).where(User.username == body.username, User.id != user.id))).first()
    if taken:
        raise fail(409, "Такой логин уже занят", code="duplicate")
    loses_admin = grants_admin(user.role) and not (grants_admin(role) and body.enabled)
    if loses_admin and await is_last_admin(session, user):
        raise fail(409, "Нельзя снять права администратора с последнего активного администратора",
                   code="last_admin")
    user.username, user.full_name, user.enabled, user.role_id = body.username, body.full_name.strip(), body.enabled, role.id
    if body.password:
        user.password_hash = await hash_async(body.password)
    await session.commit()
    await session.refresh(user)                  # роль была загружена заранее — перечитываем для точного ответа
    await audit(ctx, session, actor, "user.update", f"Изменена учётная запись «{user.username}»")
    return user_dict(user, ctx)


@users.delete("/{user_id}")
async def delete_user(user_id: int, session: AsyncSession = Depends(get_session),
                      ctx: AppContext = Depends(get_ctx), actor: User = Depends(MANAGE)):
    if user_id == actor.id:
        raise fail(409, "Нельзя удалить свою учётную запись", code="self")
    user = await session.get(User, user_id)
    if user is None:
        raise fail(404, "Пользователь не найден", code="not_found")
    if grants_admin(user.role) and await is_last_admin(session, user):
        raise fail(409, "Нельзя удалить последнего активного администратора", code="last_admin")
    name = user.username
    await session.delete(user)
    await session.commit()
    await audit(ctx, session, actor, "user.delete", f"Удалена учётная запись «{name}»")
    return {"ok": True}


# --- роли ---------------------------------------------------------------------

@roles.get("")
async def list_roles(user: User = Depends(MANAGE), session: AsyncSession = Depends(get_session)):
    rows = (await session.execute(select(Role).order_by(Role.id))).scalars().all()
    counts = await role_counts(session)
    return [role_dict(r, counts.get(r.id, 0)) for r in rows]


@roles.post("", status_code=201)
async def create_role(body: RoleIn, session: AsyncSession = Depends(get_session),
                      ctx: AppContext = Depends(get_ctx), actor: User = Depends(MANAGE)):
    if (await session.execute(select(Role.id).where(Role.key == body.key))).first():
        raise fail(409, "Роль с таким ключом уже есть", code="duplicate")
    role = Role(key=body.key, name=body.name.strip(), description=body.description.strip(),
                permissions=body.permissions)
    session.add(role)
    await session.commit()
    await audit(ctx, session, actor, "role.create", f"Создана роль «{role.name}»")
    return role_dict(role, 0)


@roles.put("/{role_id}")
async def update_role(role_id: int, body: RoleIn, session: AsyncSession = Depends(get_session),
                      ctx: AppContext = Depends(get_ctx), actor: User = Depends(MANAGE)):
    role = await session.get(Role, role_id)
    if role is None:
        raise fail(404, "Роль не найдена", code="not_found")
    if role.key != body.key and (await session.execute(
            select(Role.id).where(Role.key == body.key, Role.id != role.id))).first():
        raise fail(409, "Роль с таким ключом уже есть", code="duplicate")
    if role.key == "admin" and body.permissions != [WILDCARD]:
        raise fail(409, "Роль «Администратор» всегда имеет все права", code="fixed_admin")
    role.name, role.description = body.name.strip(), body.description.strip()
    if role.key != "admin":
        role.permissions = body.permissions
    await session.commit()
    await audit(ctx, session, actor, "role.update", f"Изменена роль «{role.name}»")
    return role_dict(role, (await role_counts(session)).get(role.id, 0))


@roles.delete("/{role_id}")
async def delete_role(role_id: int, session: AsyncSession = Depends(get_session),
                      ctx: AppContext = Depends(get_ctx), actor: User = Depends(MANAGE)):
    role = await session.get(Role, role_id)
    if role is None:
        raise fail(404, "Роль не найдена", code="not_found")
    if role.system:
        raise fail(409, "Встроенную роль нельзя удалить", code="system_role")
    if (await role_counts(session)).get(role.id):
        raise fail(409, "Сначала переназначьте пользователей с этой ролью", code="in_use")
    name = role.name
    await session.delete(role)
    await session.commit()
    await audit(ctx, session, actor, "role.delete", f"Удалена роль «{name}»")
    return {"ok": True}
