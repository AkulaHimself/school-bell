"""Демонстрационный стенд: брокер MQTT, сервер панели и симуляторы корпусов в одном процессе.

    python -m tools.simulator.demo                       # http://localhost:8080
    python -m tools.simulator.demo --port 9000 --buildings 5 --offline 1

Позволяет посмотреть панель и проверить связку «сервер → контроллеры» без железа.
Вход: admin, пароль по умолчанию «demo-demo» (меняется ключом --password).
Данные складываются в каталог --data-dir (по умолчанию во временный) и переиспользуются
при повторном запуске — удалить каталог, чтобы начать с чистого листа.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import socket
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

import uvicorn
from amqtt.broker import Broker
from httpx import ASGITransport, AsyncClient

from bell.config import Settings
from bell.main import create_app
from tools.simulator.controller import Controller

ROOT = Path(__file__).resolve().parent.parent.parent


def free_port(kind=socket.SOCK_STREAM) -> int:
    with socket.socket(socket.AF_INET, kind) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Демонстрационный стенд панели «Школьный звонок»")
    parser.add_argument("--host", default="127.0.0.1", help="адрес панели; 0.0.0.0 — открыть доступ по сети")
    parser.add_argument("--port", type=int, default=8080, help="порт панели")
    parser.add_argument("--buildings", type=int, default=5, help="сколько корпусов создать при первой настройке")
    parser.add_argument("--offline", type=int, default=0, help="сколько последних корпусов не включать (будут офлайн)")
    parser.add_argument("--password", default="demo-demo", help="пароль администратора при первой настройке")
    parser.add_argument("--data-dir", default=None, help="каталог данных (по умолчанию — временный)")
    parser.add_argument("--quiet", action="store_true", help="не печатать события симуляторов")
    return parser.parse_args(argv)


async def seed(client: AsyncClient, args: argparse.Namespace) -> list[dict]:
    """Первичная настройка (один раз) и демо-данные для журнала и календаря."""
    meta = (await client.get("/api/meta")).json()
    if meta["needs_setup"]:
        print("Первичная настройка: создаём администратора и корпуса")
        await client.post("/api/setup", json={
            "username": "admin", "password": args.password, "full_name": "Администратор школы",
            "school_name": "Школа № 1", "buildings_count": args.buildings})
    response = await client.post("/api/auth/login", json={"username": "admin", "password": args.password})
    if response.status_code != 200:
        raise SystemExit("Не удалось войти: каталог данных уже настроен с другим паролем. "
                         "Укажите --password или удалите --data-dir.")
    buildings = (await client.get("/api/buildings")).json()
    today = date.today()
    calendar = (await client.get(f"/api/calendar?from={today}&to={today + timedelta(days=365)}")).json()
    if not calendar["days"]:
        # каникулы на следующей неделе и один праздничный день — чтобы календарь не был пустым
        monday = today + timedelta(days=(7 - today.weekday()) % 7 or 7)
        await client.put("/api/calendar/range", json={
            "from_date": monday.isoformat(), "to_date": (monday + timedelta(days=6)).isoformat(),
            "day_type": "holidays"})
        await client.put("/api/calendar/range", json={
            "dates": [(today + timedelta(days=3)).isoformat()], "day_type": "holiday", "note": "День школы"})
    return buildings


async def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    data_dir = Path(args.data_dir or tempfile.mkdtemp(prefix="school-bell-demo-"))
    data_dir.mkdir(parents=True, exist_ok=True)
    broker_port = free_port()
    broker = Broker({
        "listeners": {"default": {"type": "tcp", "bind": f"127.0.0.1:{broker_port}"}},
        "sys_interval": 0, "topic-check": {"enabled": False}, "auth": {"allow-anonymous": True},
    })
    await broker.start()
    env = Settings.load({"BELL_DATA_DIR": str(data_dir), "BELL_MQTT_HOST": "127.0.0.1",
                         "BELL_MQTT_PORT": str(broker_port), "BELL_HOST": args.host, "BELL_PORT": str(args.port)})
    app = create_app(env)
    server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port, log_level="warning"))
    serve = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.1)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://demo") as client:
        buildings = await seed(client, args)
        live = buildings[:len(buildings) - args.offline] if args.offline else buildings
        # сервер шлёт RTP на один порт всем корпусам; симуляторы слушают каждый свой —
        # поэтому голос в стенде принимает только первый корпус
        ports = {building["node_id"]: free_port(socket.SOCK_DGRAM) for building in live}
        if live:
            await client.put("/api/settings", json={"stream": {"port": ports[live[0]["node_id"]]}})
        sims = []
        for index, building in enumerate(live):
            sim = Controller(
                node=building["node_id"], token=building["token"], server="http://demo", mqtt_host="127.0.0.1",
                mqtt_port=broker_port, ip="127.0.0.1", port=ports[building["node_id"]], quiet=args.quiet,
                http_transport=transport, boot=index + 1, clock_offset_ms=(index - len(live) // 2) * 35)
            asyncio.create_task(sim.run(), name=f"sim-{building['node_id']}")
            sims.append(sim)
        ctx = app.state.ctx
        for _ in range(100):
            if all(ctx.registry.state.nodes.get(s.node) and ctx.registry.state.nodes[s.node].online for s in sims):
                break
            await asyncio.sleep(0.2)
        # пара событий в журнале, чтобы было на что смотреть
        await client.post("/api/dashboard/bell", json={})
        await client.post("/api/dashboard/emergency", json={"mode": "silence", "active": True})
        await client.post("/api/dashboard/emergency", json={"mode": "silence", "active": False})

    shown = "localhost" if args.host in ("127.0.0.1", "0.0.0.0") else args.host
    print(f"Панель: http://{shown}:{args.port}   вход: admin / {args.password}")
    print(f"Корпусов в сети: {len(sims)}, офлайн: {len(buildings) - len(sims)}. Данные: {data_dir}")
    print("Остановить: Ctrl+C")
    try:
        await serve
    finally:
        with contextlib.suppress(asyncio.CancelledError):
            await broker.shutdown()


if __name__ == "__main__":
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
