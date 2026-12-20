"""Вход, выход, текущий пользователь, смена пароля."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import __version__
from ..context import AppContext
from ..models import LoginSession, User
from ..schemas import LoginIn, PasswordIn
from ..security import PERMISSIONS, hash_password, hash_token, needs_rehash, verify_password
from .deps import (SESSION_COOKIE, client_ip, create_session, current_user, fail, get_ctx, get_session,
                   request_is_secure, set_session_cookie, user_payload)

r = APIRouter(prefix="/api/auth", tags=["auth"])


@r.post("/login")
async def login(body: LoginIn, request: Request, response: Response,
                session: AsyncSession = Depends(get_session), ctx: AppContext = Depends(get_ctx)):
    ip = client_ip(request)
    # ключ «адрес + логин»: не блокируем весь корпус за NAT из-за одной опечатки
    key = f"{ip}|{body.username}"
    now = ctx.state.mono()
    wait = ctx.state.login_throttle.blocked(key, now)
    if wait:
        raise fail(429, "Слишком много попыток входа. Подождите минуту.", code="throttled", retry_after=wait)

    user = (await session.execute(
        select(User).where(User.username == body.username.strip()))).scalar_one_or_none()
    stored = user.password_hash if user is not None else None
    ok = await asyncio.to_thread(verify_password, body.password, stored)
    if not ok or user is None or not user.enabled or user.role is None:
        ctx.state.login_throttle.fail(key, now)
        name = body.username.strip()[:64] or "—"
        entry = await ctx.journal.add(session, category="auth", event="auth.failed", level="warning",
                                      message=f"Неудачная попытка входа «{name}» с адреса {ip}")
        await session.commit()
        ctx.journal.publish(entry)
        raise fail(401, "Неверный логин или пароль", code="invalid_credentials")

    if needs_rehash(user.password_hash):
        user.password_hash = await asyncio.to_thread(hash_password, body.password)
    hours = int(ctx.store.get("system", "session_hours"))
    token = await create_session(session, user, request, hours)
    user.last_login_at = ctx.state.now()
    entry = await ctx.journal.add(
        session, category="auth", event="auth.login", user_id=user.id,
        message=f"Вход в систему: {user.full_name or user.username} (IP {ip})")
    await session.commit()
    ctx.journal.publish(entry)
    set_session_cookie(response, token, request, hours)
    return user_payload(user)


@r.post("/logout")
async def logout(request: Request, response: Response, session: AsyncSession = Depends(get_session),
                 ctx: AppContext = Depends(get_ctx)):
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        await session.execute(delete(LoginSession).where(LoginSession.token_hash == hash_token(token)))
        await session.commit()
    response.delete_cookie(SESSION_COOKIE, path="/", secure=request_is_secure(request))
    return {"ok": True}


@r.get("/me")
async def me(user: User = Depends(current_user), ctx: AppContext = Depends(get_ctx)):
    rate = int(ctx.store.get("media", "sample_rate"))
    meta = {
        "version": __version__,
        "school_name": ctx.store.get("system", "school_name"),
        "timezone": ctx.store.get("system", "timezone"),
        "utc_offset_minutes": ctx.store.utc_offset_minutes,
        "server_time_ms": int(ctx.state.now().timestamp() * 1000),
        "audio": {"sample_rate": rate, "frame_ms": 20, "frame_bytes": rate // 50 * 2},
        "max_upload_mb": int(ctx.store.get("media", "max_upload_mb")),
        "permissions": {key: {"title": title, "section": section} for key, (title, section) in PERMISSIONS.items()},
    }
    return {**user_payload(user), "meta": meta}


@r.post("/password")
async def change_password(body: PasswordIn, request: Request, session: AsyncSession = Depends(get_session),
                          user: User = Depends(current_user), ctx: AppContext = Depends(get_ctx)):
    if not await asyncio.to_thread(verify_password, body.current_password, user.password_hash):
        raise fail(400, "Текущий пароль указан неверно", code="wrong_password")
    user.password_hash = await asyncio.to_thread(hash_password, body.new_password)
    # остальные сессии закрываются; текущая продолжает работать
    current_hash = hash_token(request.cookies.get(SESSION_COOKIE) or "")
    await session.execute(delete(LoginSession).where(
        LoginSession.user_id == user.id, LoginSession.token_hash != current_hash))
    entry = await ctx.journal.add(session, category="auth", event="auth.password", user_id=user.id,
                                  message=f"Пароль изменён: {user.full_name or user.username}")
    await session.commit()
    ctx.journal.publish(entry)
    return {"ok": True}
