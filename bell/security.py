"""Пароли, токены и права доступа.

Для хэширования паролей используется только стандартная библиотека
(PBKDF2-HMAC-SHA256) — установка на школьный сервер не зависит от наличия
скомпилированных пакетов вроде argon2 под редкие архитектуры.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import uuid
from collections import defaultdict, deque

PBKDF2_ITERATIONS = 310_000
MIN_PASSWORD_LEN = 8

LOGIN_WINDOW = 60.0        # окно учёта неудачных входов, сек
LOGIN_MAX_FAILURES = 5

# --- ключи прав --------------------------------------------------------------

PERMISSIONS: dict[str, tuple[str, str]] = {
    # ключ: (название, раздел)
    "dashboard.view": ("Просмотр дашборда", "Дашборд"),
    "dashboard.bell": ("Ручной звонок", "Дашборд"),
    "dashboard.emergency": ("Экстренные режимы: Тишина / Тревога", "Дашборд"),
    "broadcast.use": ("Голосовое вещание и джинглы", "Вещание"),
    "calendar.view": ("Просмотр календаря", "Календарь"),
    "calendar.edit": ("Назначение шаблонов и синхронизация с контроллерами", "Календарь"),
    "templates.view": ("Просмотр шаблонов расписаний", "Шаблоны"),
    "templates.edit": ("Создание и изменение шаблонов", "Шаблоны"),
    "sounds.view": ("Просмотр аудиотеки", "Аудиотека"),
    "sounds.edit": ("Загрузка, обрезка и удаление звуков", "Аудиотека"),
    "nodes.view": ("Просмотр списка корпусов", "Корпуса"),
    "nodes.manage": ("Добавление и настройка корпусов, тест реле, перезагрузка", "Корпуса"),
    "logs.view": ("Просмотр журнала событий", "Журнал"),
    "users.manage": ("Управление пользователями и ролями", "Доступ"),
    "settings.manage": ("Настройки системы и резервные копии", "Настройки"),
}

ALL_PERMISSIONS = list(PERMISSIONS)
WILDCARD = "*"

DEFAULT_ROLES: list[dict] = [
    {
        "key": "admin",
        "name": "Администратор",
        "description": "Полный доступ ко всем разделам, в том числе к настройкам",
        "permissions": [WILDCARD],
        "system": True,
    },
    {
        "key": "duty",
        "name": "Дежурный / Директор",
        "description": "Дашборд (включая ручной звонок и экстренные режимы), календарь и голосовое вещание",
        "permissions": [
            "dashboard.view", "dashboard.bell", "dashboard.emergency",
            "broadcast.use", "calendar.view", "calendar.edit",
        ],
        "system": True,
    },
]


def has_permission(permissions: list[str] | None, key: str) -> bool:
    if not permissions:
        return False
    return WILDCARD in permissions or key in permissions


# --- пароли ------------------------------------------------------------------

def hash_password(password: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return "pbkdf2_sha256$%d$%s$%s" % (
        iterations,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(digest).decode("ascii"),
    )


def verify_password(password: str, stored: str | None) -> bool:
    if not stored:
        # фиктивная проверка, чтобы по времени ответа нельзя было отличить пустый пароль
        hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), b"bell-dummy-salt", PBKDF2_ITERATIONS)
        return False
    try:
        algorithm, iterations, salt_b64, digest_b64 = stored.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def needs_rehash(stored: str) -> bool:
    try:
        return int(stored.split("$")[1]) < PBKDF2_ITERATIONS
    except (ValueError, IndexError):
        return True


# --- токены ------------------------------------------------------------------

def new_session_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_secret(nbytes: int = 16) -> str:
    return secrets.token_hex(nbytes)


def new_session_id() -> str:
    return uuid.uuid4().hex[:12]


def new_ssrc() -> int:
    return secrets.randbits(32)


def new_audio_session() -> tuple[str, int]:
    """(идентификатор сессии, SSRC) для RTP-потока."""
    return uuid.uuid4().hex[:12], new_ssrc()


class LoginThrottle:
    """Защита от перебора паролей: N неудач на пару «адрес+логин» за минуту."""

    def __init__(self) -> None:
        self._failures: dict[str, deque] = defaultdict(deque)

    def blocked(self, key: str, now: float) -> int:
        queue = self._failures[key]
        while queue and now - queue[0] > LOGIN_WINDOW:
            queue.popleft()
        if len(queue) < LOGIN_MAX_FAILURES:
            return 0
        return max(1, int(queue[0] + LOGIN_WINDOW - now) + 1)

    def fail(self, key: str, now: float) -> None:
        self._failures[key].append(now)
