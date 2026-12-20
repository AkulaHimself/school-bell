"""Системная конфигурация из переменных окружения (префикс BELL_).

Здесь только то, что нужно до подключения к базе: каталог данных, строка подключения
к БД, адрес прослушивания и стартовые параметры MQTT. Всё, что администратор меняет
в панели (брокер, NTP, потоковое вещание, кодирование звука), хранится в таблице
settings — см. services/settings.py.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

APP_NAME = "school-bell"


def load_env_file(path: Path) -> dict[str, str]:
    """Минимальный парсер .env: KEY=VALUE, комментарии «#», кавычки необязательны."""
    if not path.is_file():
        return {}
    result: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        result[key] = value
    return result


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on", "y", "да")


def _int(value: str | None, default: int) -> int:
    try:
        return int(value) if value not in (None, "") else default
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    db_url: str
    host: str
    port: int
    log_level: str
    cookie_secure: bool
    mqtt_enabled: bool
    mqtt_host: str
    mqtt_port: int
    mqtt_user: str
    mqtt_pass: str
    mqtt_base: str
    # интерфейс, через который уходят multicast-пакеты (пусто — по умолчанию ОС)
    multicast_if: str

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @classmethod
    def load(cls, env: dict[str, str] | None = None) -> "Settings":
        source = dict(os.environ if env is None else env)
        # /etc/school-bell/school-bell.env подхватывается автоматически
        for env_file in (Path("/etc/school-bell/school-bell.env"), Path.cwd() / ".env"):
            source = {**load_env_file(env_file), **source}

        def get(key: str, default: str = "") -> str:
            return source.get("BELL_" + key, default).strip()

        data_dir = Path(get("DATA_DIR", "/var/lib/school-bell")).expanduser()
        default_db = f"sqlite+aiosqlite:///{(data_dir / 'bell.db').as_posix()}"
        return cls(
            data_dir=data_dir,
            db_url=get("DB_URL", default_db) or default_db,
            host=get("HOST", "0.0.0.0"),
            port=_int(get("PORT"), 8000),
            log_level=get("LOG_LEVEL", "info").lower(),
            cookie_secure=_bool(get("COOKIE_SECURE"), False),
            mqtt_enabled=not _bool(get("MQTT_DISABLE"), False),
            mqtt_host=get("MQTT_HOST", "127.0.0.1"),
            mqtt_port=_int(get("MQTT_PORT"), 1883),
            mqtt_user=get("MQTT_USER"),
            mqtt_pass=get("MQTT_PASS"),
            mqtt_base=get("MQTT_BASE", "schoolbell") or "schoolbell",
            multicast_if=get("MULTICAST_IF"),
        )
