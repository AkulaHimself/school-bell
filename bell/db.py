"""Подключение к базе данных и начальные миграции.

Прототип работает на SQLite (WAL), продакшен может использовать PostgreSQL —
достаточно указать BELL_DB_URL=postgresql+asyncpg://...
"""
from __future__ import annotations

import logging
from typing import Callable

from sqlalchemy import event, inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from .config import Settings
from .models import Base

log = logging.getLogger("bell.db")

SCHEMA_VERSION = 1


class Database:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.is_sqlite = settings.db_url.startswith("sqlite")
        kwargs: dict = {}
        if not self.is_sqlite:
            # PostgreSQL рвёт простаивающие соединения — переподключаемся при необходимости
            kwargs["pool_pre_ping"] = True
        self.engine: AsyncEngine = create_async_engine(settings.db_url, **kwargs)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

        if self.is_sqlite:

            @event.listens_for(self.engine.sync_engine, "connect")
            def _sqlite_pragmas(dbapi_conn, _record) -> None:
                cursor = dbapi_conn.cursor()
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=30000")
                cursor.close()

    async def init(self) -> None:
        """Создаёт недостающие таблицы и докатывает миграции до актуальной версии."""
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.run_sync(self._migrate)

    @staticmethod
    def _migrate(conn) -> None:
        """Последовательные миграции для уже существующих установок.

        create_all не меняет существующие таблицы, поэтому любые ALTER TABLE
        добавляются сюда. Каждая миграция обязана быть идемпотентной.
        """
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS schema_info (id INTEGER PRIMARY KEY, version INTEGER NOT NULL)"
        ))
        current = conn.execute(text("SELECT version FROM schema_info WHERE id = 1")).scalar()
        if current is None:
            conn.execute(text("INSERT INTO schema_info (id, version) VALUES (1, :v)"),
                         {"v": SCHEMA_VERSION})
            return
        for version in range(int(current) + 1, SCHEMA_VERSION + 1):
            migration = _MIGRATIONS.get(version)
            if migration:
                migration(conn)
            conn.execute(text("UPDATE schema_info SET version = :v WHERE id = 1"), {"v": version})

    async def close(self) -> None:
        await self.engine.dispose()


def add_column(conn, table: str, column: str, ddl_type: str, default=None) -> None:
    """Добавляет колонку, если её ещё нет (для миграций)."""
    if column not in {c["name"] for c in inspect(conn).get_columns(table)}:
        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}"))
        if default is not None:
            conn.execute(text(f"UPDATE {table} SET {column} = :d"), {"d": default})


# номер версии схемы → функция миграции; заполняется при развитии проекта
_MIGRATIONS: dict[int, Callable] = {}
