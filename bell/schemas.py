"""Схемы запросов (валидация ввода). Ответы маршруты собирают словарями."""
from __future__ import annotations

import re
import zoneinfo
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from .security import MIN_PASSWORD_LEN
from .util import HEX_COLOR_RE, parse_time, seconds_to_hms, valid_ipv4, valid_multicast_group, valid_node_id

USERNAME_RE = re.compile(r"^[a-zA-Z0-9._@-]{3,64}$")
ROLE_KEY_RE = re.compile(r"^[a-z0-9_]{2,32}$")
TOPIC_RE = re.compile(r"^[A-Za-z0-9_\-/]{1,64}$")


def _stripped(value: str | None) -> str | None:
    value = (value or "").strip()
    return value or None


def _check_timezone(name: str) -> str:
    try:
        zoneinfo.ZoneInfo(name)
    except zoneinfo.ZoneInfoNotFoundError as exc:
        raise ValueError(f"Неизвестный часовой пояс: {name}") from exc
    return name


# --- первый запуск и вход ------------------------------------------------------

class SetupIn(BaseModel):
    username: str
    password: str = Field(min_length=MIN_PASSWORD_LEN, max_length=128)
    full_name: str = Field(default="Администратор", max_length=100)
    school_name: str = Field(default="Школа", max_length=120)
    timezone: str = Field(default="Europe/Moscow")
    buildings_count: int = Field(default=5, ge=0, le=200)
    ip_start: str | None = None

    @field_validator("username")
    @classmethod
    def _username(cls, value: str) -> str:
        value = value.strip()
        if not USERNAME_RE.match(value):
            raise ValueError("Логин: 3–64 символа, латиница, цифры, . _ @ -")
        return value

    @field_validator("timezone")
    @classmethod
    def _tz(cls, value: str) -> str:
        return _check_timezone(value.strip())

    @field_validator("ip_start")
    @classmethod
    def _ip(cls, value: str | None) -> str | None:
        value = _stripped(value)
        if value is not None and not valid_ipv4(value):
            raise ValueError("Неверный IPv4-адрес")
        return value


class LoginIn(BaseModel):
    username: str = Field(max_length=64)
    password: str = Field(max_length=256)


class PasswordIn(BaseModel):
    current_password: str = Field(max_length=256)
    new_password: str = Field(min_length=MIN_PASSWORD_LEN, max_length=128)


# --- корпуса -------------------------------------------------------------------

class BuildingIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    node_id: str | None = Field(default=None, max_length=32)
    ip: str | None = None
    description: str = Field(default="", max_length=255)
    sort_order: int = 0
    enabled: bool = True
    audio_enabled: bool = True
    relay_enabled: bool = False
    relay_ms: int = Field(default=800, ge=100, le=30000)
    volume: int = Field(default=80, ge=0, le=100)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Укажите название корпуса")
        return value

    @field_validator("node_id")
    @classmethod
    def _node(cls, value: str | None) -> str | None:
        value = _stripped(value)
        if value is None:
            return None
        value = value.lower()
        if not valid_node_id(value):
            raise ValueError("Идентификатор: 1–32 символа, латиница в нижнем регистре, цифры, _ и -")
        return value

    @field_validator("ip")
    @classmethod
    def _ip(cls, value: str | None) -> str | None:
        value = _stripped(value)
        if value is not None and not valid_ipv4(value):
            raise ValueError("Неверный IPv4-адрес")
        return value


class BuildingOrderIn(BaseModel):
    ids: list[int]


class RelayIn(BaseModel):
    state: Literal["on", "off", "pulse"] = "pulse"
    ms: int = Field(default=1000, ge=100, le=10000)


# --- шаблоны -------------------------------------------------------------------

class TemplateEventIn(BaseModel):
    id: int | None = None
    time: str = Field(max_length=8)
    kind: Literal["lesson_start", "lesson_end", "break", "custom"] = "lesson_start"
    sound_id: int | None = None
    relay: bool = False
    label: str = Field(default="", max_length=100)
    building_ids: list[int] = Field(default_factory=list)

    @field_validator("time")
    @classmethod
    def _time(cls, value: str) -> str:
        return seconds_to_hms(parse_time(value.strip()))

    @field_validator("building_ids")
    @classmethod
    def _buildings(cls, value: list[int]) -> list[int]:
        return sorted(set(value))

    @model_validator(mode="after")
    def _has_output(self) -> "TemplateEventIn":
        if self.sound_id is None and not self.relay:
            raise ValueError(f"Событие в {self.time}: нужен звук, реле или то и другое")
        return self


class TemplateIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=255)
    color: str = "#4f6bed"
    events: list[TemplateEventIn] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Укажите название шаблона")
        return value

    @field_validator("color")
    @classmethod
    def _color(cls, value: str | None) -> str | None:
        value = _stripped(value)
        value = value or "#4f6bed"
        if not HEX_COLOR_RE.match(value):
            raise ValueError("Цвет в формате #RRGGBB")
        return value.lower()


# --- календарь -----------------------------------------------------------------

class _DateRange(BaseModel):
    from_date: date | None = None       # не нужны, если задан явный список dates
    to_date: date | None = None
    weekdays: list[int] | None = None      # 0 — понедельник … 6 — воскресенье
    dates: list[date] | None = None        # отдельные даты вместо диапазона

    @field_validator("weekdays")
    @classmethod
    def _weekdays(cls, value: list[int] | None) -> list[int] | None:
        if value and any(not 0 <= d <= 6 for d in value):
            raise ValueError("День недели: число от 0 (пн) до 6 (вс)")
        return sorted(set(value)) if value else None

    @model_validator(mode="after")
    def _range(self) -> "_DateRange":
        if self.dates:
            return self
        if self.from_date is None or self.to_date is None:
            raise ValueError("Нужен диапазон дат или список дат")
        if self.to_date < self.from_date:
            raise ValueError("Конец диапазона раньше начала")
        if (self.to_date - self.from_date).days > 731:
            raise ValueError("Диапазон больше двух лет")
        return self


class CalendarRangeIn(_DateRange):
    day_type: Literal["study", "holidays", "holiday"]
    template_id: int | None = None
    note: str | None = Field(default=None, max_length=255)

    @model_validator(mode="after")
    def _template(self) -> "CalendarRangeIn":
        if self.day_type == "study" and self.template_id is None:
            raise ValueError("Для учебного дня нужен шаблон")
        if self.day_type != "study":
            self.template_id = None
        return self


class CalendarClearIn(_DateRange):
    pass


class WeekdayTemplatesIn(BaseModel):
    weekday_templates: list[int | None]

    @field_validator("weekday_templates")
    @classmethod
    def _seven(cls, value: list[int | None]) -> list[int | None]:
        if len(value) != 7:
            raise ValueError("Нужен список из 7 дней, начиная с понедельника")
        return value


# --- аудиотека -----------------------------------------------------------------

class SoundMetaIn(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    category: Literal["bell", "jingle", "music", "alarm"]
    trim_start_ms: int = Field(default=0, ge=0)
    trim_end_ms: int | None = None

    @model_validator(mode="after")
    def _trim(self) -> "SoundMetaIn":
        if self.trim_end_ms is not None and self.trim_end_ms <= self.trim_start_ms + 300:
            raise ValueError("Фрагмент должен быть длиннее 0,3 с")
        return self


# --- дашборд и вещание ---------------------------------------------------------

class ManualBellIn(BaseModel):
    building_ids: list[int] | None = None    # None — все корпуса
    sound_id: int | None = None
    relay: bool | None = None
    force: bool = False                      # подать даже в режиме «Тишина»


class EmergencyIn(BaseModel):
    mode: Literal["silence", "alarm"]
    active: bool
    until: datetime | None = None            # для «Тишины»; None — до конца дня


class JingleIn(BaseModel):
    sound_id: int
    building_ids: list[int] | None = None


# --- доступ --------------------------------------------------------------------

class UserIn(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str | None = Field(default=None, min_length=MIN_PASSWORD_LEN, max_length=128)
    full_name: str = Field(default="", max_length=100)
    role_id: int
    enabled: bool = True

    @field_validator("username")
    @classmethod
    def _username(cls, value: str) -> str:
        value = value.strip()
        if not USERNAME_RE.match(value):
            raise ValueError("Логин: 3–64 символа, латиница, цифры, . _ @ -")
        return value


class RoleIn(BaseModel):
    key: str
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=255)
    permissions: list[str] = Field(default_factory=list)

    @field_validator("key")
    @classmethod
    def _key(cls, value: str) -> str:
        value = value.strip().lower()
        if not ROLE_KEY_RE.match(value):
            raise ValueError("Ключ роли: 2–32 символа, латиница в нижнем регистре, цифры и _")
        return value

    @field_validator("permissions")
    @classmethod
    def _permissions(cls, value: list[str]) -> list[str]:
        from .security import PERMISSIONS, WILDCARD
        unknown = [v for v in value if v != WILDCARD and v not in PERMISSIONS]
        if unknown:
            raise ValueError(f"Неизвестные права: {', '.join(unknown)}")
        return list(dict.fromkeys(value))


# --- настройки -----------------------------------------------------------------

# --- настройки -----------------------------------------------------------------
# Все поля групп необязательны: панель присылает только изменённые параметры.
# Для секретов различаются «не присылали» и null (очистить): см. model_dump(exclude_unset=True).


class SystemSettingsIn(BaseModel):
    timezone: str | None = None
    school_name: str | None = Field(default=None, min_length=1, max_length=120)
    session_hours: int | None = Field(default=None, ge=1, le=720)
    log_retention_days: int | None = Field(default=None, ge=0, le=3650)
    server_ip: str | None = None

    @field_validator("timezone")
    @classmethod
    def _tz(cls, value: str | None) -> str | None:
        return None if value is None else _check_timezone(value.strip())

    @field_validator("server_ip")
    @classmethod
    def _ip(cls, value: str | None) -> str:
        value = _stripped(value)
        if value is not None and not valid_ipv4(value):
            raise ValueError("Неверный IPv4-адрес")
        return value or ""


class ScheduleSettingsIn(BaseModel):
    weekday_templates: list[int | None] | None = None
    alarm_sound_id: int | None = None

    @field_validator("weekday_templates")
    @classmethod
    def _seven(cls, value: list[int | None] | None) -> list[int | None] | None:
        if value is not None and len(value) != 7:
            raise ValueError("Нужен список из 7 дней, начиная с понедельника")
        return value


class MqttSettingsIn(BaseModel):
    host: str | None = Field(default=None, min_length=1, max_length=255)
    port: int | None = Field(default=None, ge=1, le=65535)
    user: str | None = Field(default=None, max_length=100)
    password: str | None = Field(default=None, max_length=200)      # "" — оставить прежний
    base_topic: str | None = Field(default=None, max_length=64)

    @field_validator("host")
    @classmethod
    def _host(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None

    @field_validator("base_topic")
    @classmethod
    def _topic(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip().strip("/")
        if not TOPIC_RE.match(value):
            raise ValueError("Базовый топик: латиница, цифры, _ - / (без # и +)")
        return value


class StreamSettingsIn(BaseModel):
    mode: Literal["unicast", "multicast"] | None = None
    group: str | None = None
    port: int | None = Field(default=None, ge=1024, le=65535)
    ttl: int | None = Field(default=None, ge=1, le=255)

    @field_validator("group")
    @classmethod
    def _group(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not valid_multicast_group(value):
            raise ValueError("Нужен адрес группы 224.0.0.0–239.255.255.254, не служебной")
        return value


class MediaSettingsIn(BaseModel):
    sample_rate: Literal[16000, 22050, 24000, 32000, 44100, 48000] | None = None
    bitrate: Literal[32, 48, 64, 96, 128] | None = None
    cache_max_mb: float | None = Field(default=None, ge=0.25, le=512)
    max_upload_mb: int | None = Field(default=None, ge=1, le=500)


class ControllerSettingsIn(BaseModel):
    ntp_server: str | None = Field(default=None, max_length=255)
    status_interval: int | None = Field(default=None, ge=5, le=600)
    pre_roll_ms: int | None = Field(default=None, ge=100, le=2000)
    ota_password: str | None = Field(default=None, max_length=100)   # "" — оставить прежний


class SettingsIn(BaseModel):
    system: SystemSettingsIn | None = None
    schedule: ScheduleSettingsIn | None = None
    mqtt: MqttSettingsIn | None = None
    stream: StreamSettingsIn | None = None
    media: MediaSettingsIn | None = None
    controller: ControllerSettingsIn | None = None
