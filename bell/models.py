"""Модель данных.

Сущности соответствуют постановке задачи (п. 5.2): buildings, templates_schedule,
calendar, sound_library — и дополнены пользователями, ролями, журналом и настройками.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, List, Optional

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Index, Integer, JSON, String, Table
from sqlalchemy.types import TypeDecorator
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# --- справочники -------------------------------------------------------------

EVENT_KINDS: dict[str, str] = {
    "lesson_start": "Начало урока",
    "lesson_end": "Конец урока",
    "break": "Перемена",
    "custom": "Своё событие",
}
SOUND_CATEGORIES: dict[str, str] = {
    "bell": "Звонки",
    "jingle": "Джинглы для вещания",
    "music": "Музыка",
    "alarm": "Тревога",
}
DAY_TYPES: dict[str, str] = {
    "study": "Учебный день",
    "holidays": "Каникулы",
    "holiday": "Праздничный / выходной день",
}
LOG_CATEGORIES: dict[str, str] = {
    "bell": "Звонки",
    "broadcast": "Вещание",
    "node": "Корпуса и контроллеры",
    "controller": "Журнал контроллеров",
    "auth": "Вход и доступ",
    "system": "Система",
}
LOG_LEVELS = ("info", "warning", "error")


class UTCDateTime(TypeDecorator):
    """Время всегда хранится и возвращается в UTC (aware datetime)."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        value = value.astimezone(timezone.utc)
        return value.replace(tzinfo=None) if dialect.name == "sqlite" else value

    def process_result_value(self, value, dialect):
        if value is None or value.tzinfo is not None:
            return value
        return value.replace(tzinfo=timezone.utc)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


# --- корпуса -----------------------------------------------------------------

class Building(Base):
    __tablename__ = "buildings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    node_id: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    ip: Mapped[Optional[str]] = mapped_column(String(45))
    description: Mapped[str] = mapped_column(String(255), default="")
    sort_order: Mapped[int] = mapped_column(Integer, default=0)

    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    audio_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    relay_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    relay_ms: Mapped[int] = mapped_column(Integer, default=800)
    volume: Mapped[int] = mapped_column(Integer, default=80)

    token: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)
    # последний статус, полученный по MQTT (сохраняется, чтобы пережить перезапуск сервера)
    last_seen: Mapped[Optional[datetime]] = mapped_column(UTCDateTime)
    last_status: Mapped[Optional[dict]] = mapped_column(JSON)


# --- доступ ------------------------------------------------------------------

class Role(Base):
    __tablename__ = "roles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(32), unique=True)
    name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(String(255), default="")
    # список ключей прав; ["*"] — все права
    permissions: Mapped[List[str]] = mapped_column(JSON, default=list)
    system: Mapped[bool] = mapped_column(Boolean, default=False)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(100), default="")
    password_hash: Mapped[str] = mapped_column(String(255))
    role_id: Mapped[int] = mapped_column(ForeignKey("roles.id", ondelete="RESTRICT"))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime)

    role: Mapped["Role"] = relationship(lazy="joined")


class LoginSession(Base):
    """Серверная сессия: в БД хранится только хэш токена из cookie."""

    __tablename__ = "sessions"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    ip: Mapped[str] = mapped_column(String(45), default="")
    user_agent: Mapped[str] = mapped_column(String(255), default="")


# --- шаблоны расписаний ------------------------------------------------------

event_buildings = Table(
    "template_event_buildings",
    Base.metadata,
    Column("event_id", ForeignKey("template_events.id", ondelete="CASCADE"), primary_key=True),
    Column("building_id", ForeignKey("buildings.id", ondelete="CASCADE"), primary_key=True),
)


class ScheduleTemplate(Base):
    __tablename__ = "templates_schedule"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    description: Mapped[str] = mapped_column(String(255), default="")
    color: Mapped[str] = mapped_column(String(9), default="#4f6bed")
    is_system: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)

    events: Mapped[List["TemplateEvent"]] = relationship(
        back_populates="template",
        cascade="all, delete-orphan",
        order_by="TemplateEvent.time_sec",
        lazy="selectin",
    )


class TemplateEvent(Base):
    __tablename__ = "template_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    template_id: Mapped[int] = mapped_column(ForeignKey("templates_schedule.id", ondelete="CASCADE"), index=True)
    time_sec: Mapped[int] = mapped_column(Integer)          # секунды с локальной полуночи, 0…86399
    kind: Mapped[str] = mapped_column(String(20), default="lesson_start")
    sound_id: Mapped[Optional[int]] = mapped_column(ForeignKey("sound_library.id", ondelete="SET NULL"))
    relay: Mapped[bool] = mapped_column(Boolean, default=False)
    label: Mapped[str] = mapped_column(String(100), default="")

    template: Mapped["ScheduleTemplate"] = relationship(back_populates="events")
    # пустой список = все корпуса
    buildings: Mapped[List["Building"]] = relationship(secondary=event_buildings, lazy="selectin")


# --- календарь учебного года -------------------------------------------------

class CalendarDay(Base):
    """Явная запись календаря. Если записи на дату нет, действует расписание дня недели."""

    __tablename__ = "calendar"

    date: Mapped[str] = mapped_column(String(10), primary_key=True)   # YYYY-MM-DD
    day_type: Mapped[str] = mapped_column(String(20), default="study")
    template_id: Mapped[Optional[int]] = mapped_column(ForeignKey("templates_schedule.id", ondelete="SET NULL"))
    note: Mapped[str] = mapped_column(String(255), default="")
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, onupdate=utcnow)


# --- аудиотека ---------------------------------------------------------------

class Sound(Base):
    __tablename__ = "sound_library"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(100))
    category: Mapped[str] = mapped_column(String(20), default="bell")
    original_filename: Mapped[str] = mapped_column(String(255), default="")
    original_ext: Mapped[str] = mapped_column(String(8), default="")
    # производный файл «как звучит» (обрезанный), именно он кэшируется на контроллерах
    file: Mapped[str] = mapped_column(String(255))
    sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(Integer)
    duration: Mapped[float] = mapped_column(Integer)            # итоговая длительность, мс
    source_duration: Mapped[float] = mapped_column(Integer)     # длительность исходника, мс
    trim_start: Mapped[int] = mapped_column(Integer, default=0)     # мс
    trim_end: Mapped[Optional[int]] = mapped_column(Integer)        # мс; NULL — до конца
    is_system: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[Optional[str]] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    @property
    def fragment_duration_ms(self) -> int:
        end = self.trim_end if self.trim_end is not None else int(self.source_duration)
        return max(0, end - self.trim_start)


# --- журнал ------------------------------------------------------------------

class LogEntry(Base):
    __tablename__ = "logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ts: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow, index=True)
    category: Mapped[str] = mapped_column(String(20), index=True)
    level: Mapped[str] = mapped_column(String(10), default="info")
    event: Mapped[str] = mapped_column(String(40))
    message: Mapped[str] = mapped_column(String(500))
    building_id: Mapped[Optional[int]] = mapped_column(ForeignKey("buildings.id", ondelete="SET NULL"), index=True)
    user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    # источник «server» — записало само приложение, «controller» — пришло от контроллера
    source: Mapped[str] = mapped_column(String(10), default="server")
    offline: Mapped[bool] = mapped_column(Boolean, default=False)
    details: Mapped[Optional[dict]] = mapped_column(JSON)


Index("ix_logs_ts_category", LogEntry.ts, LogEntry.category)


# --- настройки ---------------------------------------------------------------

class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)
