"""Настройки, редактируемые из панели (таблица settings).

Хранятся плоскими ключами «группа.параметр». Значения по умолчанию берутся из
окружения сервера (для MQTT), остальное — константы.
"""
from __future__ import annotations

import copy
import os
import socket
import zoneinfo
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select

from ..config import Settings
from ..models import Setting, utcnow
from ..security import new_secret

SECRET_KEYS = {"mqtt.password", "controller.ota_password"}


def guess_timezone() -> str:
    """Часовой пояс системы — наследуется панелью, если администратор не задал иной."""
    candidates = [os.environ.get("TZ", "")]
    try:
        candidates.append(Path("/etc/timezone").read_text(encoding="utf-8").strip())
    except OSError:
        pass
    try:
        real = Path("/etc/localtime").resolve()
        parts = real.parts
        if "zoneinfo" in parts:
            candidates.append("/".join(parts[parts.index("zoneinfo") + 1:]))
    except OSError:
        pass
    for name in candidates:
        if name:
            try:
                zoneinfo.ZoneInfo(name)
                return name
            except zoneinfo.ZoneInfoNotFoundError:
                continue
    return "Europe/Moscow"


def defaults(env: Settings) -> dict[str, dict[str, Any]]:
    return {
        "system": {
            "timezone": guess_timezone(),
            "school_name": "Школа",
            "session_hours": 12,
            "log_retention_days": 365,
            "server_ip": "",     # адрес сервера в школьной сети; пусто — определяется автоматически
        },
        "schedule": {
            # 0 — понедельник … 6 — воскресенье; None — в этот день недели звонков нет
            "weekday_templates": [None] * 7,
            "alarm_sound_id": None,
        },
        "emergency": {
            "silence_until": None,     # ISO-время окончания режима «Тишина»
            "alarm_active": False,
            "updated_by": None,
            "updated_at": None,
        },
        "mqtt": {
            "host": env.mqtt_host,
            "port": env.mqtt_port,
            "user": env.mqtt_user,
            "password": env.mqtt_pass,
            "base_topic": env.mqtt_base,
        },
        "stream": {
            "mode": "unicast",           # unicast | multicast
            "group": "239.255.42.5",
            "port": 5004,
            "ttl": 8,
        },
        "media": {
            "sample_rate": 22050,
            "bitrate": 48,
            "cache_max_mb": 4,
            "max_upload_mb": 50,
        },
        "controller": {
            "ntp_server": "",            # пусто — NTP-сервером становится сам сервер управления
            "status_interval": 30,
            "pre_roll_ms": 250,
            "ota_password": "",
        },
        "internal": {
            "bundle_version": 1,
        },
    }


def detect_local_ip(towards: str = "") -> str:
    """Локальный адрес, с которым сервер вышел бы в сеть (пакеты при этом не отправляются)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for peer in (towards, "8.8.8.8"):
            if not peer:
                continue
            try:
                sock.connect((peer, 9))
            except OSError:
                continue
            address = sock.getsockname()[0]
            if address != "0.0.0.0":
                return address
        return socket.gethostbyname(socket.gethostname())
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


class SettingsStore:
    def __init__(self, env: Settings) -> None:
        self.env = env
        self.data: dict[str, dict[str, Any]] = defaults(env)
        self.clock: Callable[[], datetime] = utcnow      # подменяется часами приложения

    async def load(self, session) -> None:
        rows = (await session.execute(select(Setting))).scalars().all()
        for row in rows:
            group, _, name = row.key.partition(".")
            if group in self.data:
                self.data[group][name] = row.value

    def get(self, group: str, name: str | None = None) -> Any:
        if name is None:
            return self.data[group]
        return self.data[group][name]

    @property
    def tz(self) -> zoneinfo.ZoneInfo:
        try:
            return zoneinfo.ZoneInfo(self.data["system"]["timezone"])
        except zoneinfo.ZoneInfoNotFoundError:
            return zoneinfo.ZoneInfo("Europe/Moscow")

    def now(self) -> datetime:
        """Сейчас — в часовом поясе школы (aware).

        Часы берутся у RuntimeState, чтобы планировщик, календарь и экстренные
        режимы всегда видели одно и то же «сейчас» (и чтобы их можно было тестировать).
        """
        moment = self.clock()
        return (moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)).astimezone(self.tz)

    def local(self, value: datetime) -> datetime:
        return value.astimezone(self.tz)

    @property
    def utc_offset_minutes(self) -> int:
        return int(self.now().utcoffset().total_seconds() // 60)

    def server_ip(self) -> str:
        """IP сервера в школьной сети: для NTP по умолчанию и подсказок при настройке."""
        configured = str(self.data["system"].get("server_ip") or "").strip()
        return configured or detect_local_ip(str(self.data["mqtt"]["host"]))

    def silence_active(self, now: datetime | None = None) -> bool:
        until = self.data["emergency"]["silence_until"]
        if not until:
            return False
        try:
            limit = datetime.fromisoformat(until)
        except (TypeError, ValueError):
            return False
        limit = limit if limit.tzinfo else limit.replace(tzinfo=self.tz)
        return (now or utcnow()) < limit

    async def update(self, session, changes: dict[str, dict[str, Any]]) -> None:
        """Записывает изменённые параметры (changes = {группа: {параметр: значение}})."""
        for group, params in changes.items():
            if group not in self.data or group == "internal":
                continue
            for name, value in params.items():
                if name not in self.data[group]:
                    continue
                key = f"{group}.{name}"
                if key in SECRET_KEYS and value == "":
                    continue            # пустой пароль = оставить прежний
                self.data[group][name] = value
                existing = await session.get(Setting, key)
                if existing is None:
                    session.add(Setting(key=key, value=value))
                else:
                    existing.value = value

    async def bump(self, session, group: str, name: str, delta: int = 1) -> int:
        self.data[group][name] = int(self.data[group][name]) + delta
        key = f"{group}.{name}"
        existing = await session.get(Setting, key)
        if existing is None:
            session.add(Setting(key=key, value=self.data[group][name]))
        else:
            existing.value = self.data[group][name]
        return int(self.data[group][name])

    def public(self) -> dict[str, dict[str, Any]]:
        """Копия для панели: секреты не отдаются, вместо них флаг «задан»."""
        result = copy.deepcopy(self.data)
        result.pop("internal", None)
        for key in SECRET_KEYS:
            group, _, name = key.partition(".")
            value = result[group].pop(name)
            result[group][f"{name}_set"] = bool(value)
            result[group][name] = ""
        return result

    def ensure_ota_password(self) -> str:
        return str(self.data["controller"]["ota_password"] or "")

    @staticmethod
    def generate_password() -> str:
        return new_secret(6)
