"""Запуск из командной строки: python -m bell <команда>.

    python -m bell                      — запустить сервер (команда serve по умолчанию)
    python -m bell init …               — первичная настройка без браузера
    python -m bell create-admin …       — добавить администратора
    python -m bell check                — диагностика окружения
"""
from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import socket
import sys

from sqlalchemy import select

from . import __version__
from .config import Settings
from .context import AppContext
from .models import User
from .seed import create_admin, create_buildings
from .services.media import MediaService

MIN_PASSWORD = 8


def _password(value: str | None) -> str:
    if value:
        return value
    first = getpass.getpass(f"Пароль администратора (минимум {MIN_PASSWORD} символов): ")
    if len(first) < MIN_PASSWORD:
        sys.exit(f"Пароль короче {MIN_PASSWORD} символов.")
    if first != getpass.getpass("Повторите пароль: "):
        sys.exit("Пароли не совпадают.")
    return first


async def _init(env: Settings, args) -> None:
    ctx = AppContext.build(env)
    await ctx.initialize()
    async with ctx.db.sessions() as session:
        if (await session.execute(select(User.id).limit(1))).first():
            sys.exit("Система уже настроена: пользователи существуют. Используйте create-admin.")
        password = _password(args.password)
        await create_admin(session, args.admin, password, args.full_name)
        created = await create_buildings(session, args.buildings, args.ip_start)
        await ctx.store.update(session, {"system": {
            "school_name": args.school,
            "timezone": args.timezone or ctx.store.get("system", "timezone"),
        }})
        await session.commit()
    print(f"Готово. Администратор «{args.admin}», корпусов: {len(created)}.")
    await ctx.db.close()


async def _create_admin(env: Settings, args) -> None:
    ctx = AppContext.build(env)
    await ctx.initialize()
    async with ctx.db.sessions() as session:
        if (await session.execute(select(User.id).where(User.username == args.admin))).first():
            sys.exit("Такой логин уже существует.")
        await create_admin(session, args.admin, _password(args.password), args.full_name)
        await session.commit()
    print(f"Администратор «{args.admin}» создан.")
    await ctx.db.close()


async def _check(env: Settings) -> int:
    problems = 0

    def report(ok: bool, title: str, detail: str = "") -> None:
        nonlocal problems
        print(f"[{'OK' if ok else '!!'}] {title}" + (f" — {detail}" if detail else ""))
        problems += 0 if ok else 1

    print(f"school-bell {__version__}, Python {sys.version.split()[0]}")
    report(sys.version_info >= (3, 10), "Версия Python (нужна 3.10 или новее)")

    try:
        env.data_dir.mkdir(parents=True, exist_ok=True)
        probe = env.data_dir / ".write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        report(True, "Каталог данных", str(env.data_dir))
    except OSError as exc:
        report(False, "Каталог данных", f"{env.data_dir}: {exc}")

    ok, error = await MediaService(env, None).check()
    report(ok, "ffmpeg / ffprobe", error or "")

    if env.mqtt_enabled:
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(env.mqtt_host, env.mqtt_port), 5)
            writer.close()
            report(True, "MQTT-брокер", f"{env.mqtt_host}:{env.mqtt_port}")
        except (OSError, asyncio.TimeoutError) as exc:
            report(False, "MQTT-брокер", f"{env.mqtt_host}:{env.mqtt_port} — {exc}. "
                                        "Сервер всё равно запустится и будет переподключаться сам.")

    ctx = AppContext.build(env)
    try:
        await ctx.db.init()
        report(True, "База данных", env.db_url)
    except Exception as exc:
        report(False, "База данных", str(exc))
    await ctx.db.close()

    try:
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1" if env.host == "0.0.0.0" else env.host, env.port))
        report(True, "Порт панели", f"{env.host}:{env.port}")
    except OSError as exc:
        report(False, "Порт панели", f"{env.host}:{env.port} — {exc}")

    print("Проверка завершена." + ("" if not problems else f" Проблем: {problems}."))
    return problems


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="school-bell", description="Сервер школьной системы звонков")
    parser.add_argument("--data-dir", help="каталог данных (BELL_DATA_DIR)")
    sub = parser.add_subparsers(dest="command")

    serve = sub.add_parser("serve", help="запустить веб-панель (по умолчанию)")
    serve.add_argument("--host", default=None)
    serve.add_argument("--port", type=int, default=None)
    serve.add_argument("--log-level", default=None)

    init = sub.add_parser("init", help="первичная настройка без браузера")
    init.add_argument("--admin", default="admin")
    init.add_argument("--password", default=None, help="не задан — будет запрошен")
    init.add_argument("--full-name", default="Администратор")
    init.add_argument("--buildings", type=int, default=5, help="сколько корпусов создать")
    init.add_argument("--ip-start", default=None, help="первый IP, например 10.0.0.11")
    init.add_argument("--school", default="Школа")
    init.add_argument("--timezone", default=None, help="IANA, например Europe/Moscow")

    admin = sub.add_parser("create-admin", help="добавить администратора")
    admin.add_argument("--admin", default="admin")
    admin.add_argument("--password", default=None, help="не задан — будет запрошен")
    admin.add_argument("--full-name", default="Администратор")

    sub.add_parser("check", help="диагностика окружения")
    sub.add_parser("version", help="версия")
    return parser


def main(argv: list[str] | None = None) -> None:
    args = _build_parser().parse_args(argv)
    if args.data_dir:
        os.environ["BELL_DATA_DIR"] = args.data_dir
    env = Settings.load()
    command = args.command or "serve"

    if command == "version":
        print(__version__)
    elif command == "check":
        sys.exit(1 if asyncio.run(_check(env)) else 0)
    elif command == "init":
        asyncio.run(_init(env, args))
    elif command == "create-admin":
        asyncio.run(_create_admin(env, args))
    else:
        import uvicorn
        from .main import create_app
        uvicorn.run(create_app(env), host=args.host or env.host, port=args.port or env.port,
                    log_level=args.log_level or env.log_level, access_log=False)


if __name__ == "__main__":
    main()
