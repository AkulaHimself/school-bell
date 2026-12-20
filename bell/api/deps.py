"""Общие зависимости API: контекст, сессия БД, аутентификация, права."""
from __future__ import annotations

from datetime import timedelta

from fastapi import Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession

from ..context import AppContext
from ..models import LoginSession, User, utcnow
from ..security import (ALL_PERMISSIONS, WILDCARD, hash_token,
                        new_session_token)

SESSION_COOKIE = "bell_session"


def fail(status: int, message: str, code: str = "error", **extra) -> HTTPException:
    """Все ошибки API в едином виде: {"detail": {"code", "message", ...}}."""
    return HTTPException(status_code=status, detail={"code": code, "message": message, **extra})


async def get_ctx(request: Request) -> AppContext:
    return request.app.state.ctx


async def get_session(request: Request):
    async with request.app.state.ctx.db.sessions() as session:
        yield session


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else ""


def request_is_secure(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    return proto.split(",")[0].strip() == "https"


def effective_permissions(role) -> list[str]:
    permissions = list(role.permissions or [])
    return list(ALL_PERMISSIONS) if WILDCARD in permissions else permissions


def user_payload(user: User) -> dict:
    permissions = effective_permissions(user.role)
    return {
        "id": user.id,
        "username": user.username,
        "full_name": user.full_name,
        "enabled": user.enabled,
        "role": {"id": user.role.id, "key": user.role.key, "name": user.role.name},
        "permissions": permissions,
    }


async def create_session(session: AsyncSession, user: User, request: Request, hours: int) -> str:
    token = new_session_token()
    session.add(LoginSession(
        token_hash=hash_token(token), user_id=user.id, expires_at=utcnow() + timedelta(hours=hours),
        ip=client_ip(request)[:45], user_agent=(request.headers.get("user-agent") or "")[:255],
    ))
    return token


def set_session_cookie(response: Response, token: str, request: Request, hours: int) -> None:
    response.set_cookie(
        key=SESSION_COOKIE, value=token, max_age=hours * 3600, httponly=True, samesite="strict",
        secure=request_is_secure(request), path="/",
    )


async def current_user(request: Request, session: AsyncSession = Depends(get_session)) -> User:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise fail(401, "Требуется вход в систему", code="unauthorized")
    row = await session.get(LoginSession, hash_token(token))
    now = utcnow()
    if row is None or row.expires_at <= now:
        raise fail(401, "Сессия истекла, войдите снова", code="unauthorized")
    user = await session.get(User, row.user_id)
    if user is None or not user.enabled or user.role is None:
        raise fail(401, "Учётная запись недоступна", code="unauthorized")
    # скользящий срок: продлеваем, когда осталось меньше четверти
    lifetime = timedelta(hours=int(request.app.state.ctx.store.get("system", "session_hours")))
    if row.expires_at - now < lifetime / 4:
        row.expires_at = now + lifetime
        await session.commit()
    return user


def require(*permissions: str):
    """Dependency: пользователь с правами на все перечисленные действия."""

    async def dependency(user: User = Depends(current_user)) -> User:
        from ..security import has_permission
        granted = effective_permissions(user.role)
        for key in permissions:
            if not has_permission(granted, key):
                raise fail(403, "Недостаточно прав для этого действия", code="forbidden", permission=key)
        return user
    return dependency


async def controller_target(request: Request):
    """Корпус по токену из заголовка Authorization: Bearer (HTTP контроллеров)."""
    ctx = await get_ctx(request)
    header = request.headers.get("authorization") or ""
    scheme, _, token = header.partition(" ")
    target = ctx.registry.by_token(token.strip()) if scheme.lower() == "bearer" else None
    if target is None:
        raise fail(401, "Неверный токен контроллера", code="unauthorized")
    return target


def require_any(*permissions: str):
    """Dependency: достаточно любого из перечисленных прав."""

    async def dependency(user: User = Depends(current_user)) -> User:
        from ..security import has_permission
        granted = effective_permissions(user.role)
        if not any(has_permission(granted, key) for key in permissions):
            raise fail(403, "Недостаточно прав для этого действия", code="forbidden")
        return user
    return dependency
