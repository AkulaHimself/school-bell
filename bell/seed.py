"""Первичное заполнение базы: роли, встроенные звуки, типовые шаблоны расписаний.

Идемпотентно: при каждом запуске добавляется только то, чего ещё нет, поэтому
обновление версии не трогает данные администратора.
"""
from __future__ import annotations

import logging
import shutil
from pathlib import Path

from sqlalchemy import func, select

from .models import Building, Role, ScheduleTemplate, Sound, TemplateEvent, User
from .security import DEFAULT_ROLES, hash_password, new_secret
from .services.media import MediaService, MediaError
from .services.settings_store import SettingsStore
from .util import parse_time, seconds_to_hms

log = logging.getLogger("bell.seed")

SEED_DIR = Path(__file__).resolve().parent / "seed_data" / "sounds"

# (файл, название, категория) — файлы генерирует tools/gen_sounds.py
SEED_SOUNDS = (
    ("default_bell.mp3", "Стандартный звонок", "bell"),
    ("short_bell.mp3", "Короткий звонок", "bell"),
    ("melody_bell.mp3", "Мелодичный звонок", "bell"),
    ("classic_bell.mp3", "Классический звонок", "bell"),
    ("alarm.mp3", "Сигнал тревоги", "alarm"),
    ("gong_attention.mp3", "Гонг «Внимание!»", "jingle"),
)

SEED_TEMPLATES = (
    {"name": "Обычный день", "description": "7 уроков по 45 минут", "color": "#4f6bed",
     "first": "08:30:00", "count": 7, "lesson_min": 45, "breaks": (10, 20, 15, 15, 10, 10)},
    {"name": "Сокращённый день — 35 минут", "description": "7 уроков по 35 минут", "color": "#2e9e6b",
     "first": "08:30:00", "count": 7, "lesson_min": 35, "breaks": (10, 10, 20, 10, 15, 10)},
    {"name": "Суббота", "description": "5 уроков по 45 минут", "color": "#c77d2e",
     "first": "08:30:00", "count": 5, "lesson_min": 45, "breaks": (10, 20, 15, 15)},
    {"name": "Первая смена", "description": "6 уроков по 45 минут, начало в 8:00", "color": "#8a5cc7",
     "first": "08:00:00", "count": 6, "lesson_min": 45, "breaks": (10, 15, 20, 15, 10)},
    {"name": "Вторая смена", "description": "6 уроков по 45 минут, начало в 14:00", "color": "#b5497b",
     "first": "14:00:00", "count": 6, "lesson_min": 45, "breaks": (10, 15, 10, 20, 10)},
)


def build_lessons(first: str, count: int, lesson_min: int, breaks: tuple[int, ...]) -> list[tuple[str, str, str]]:
    """Сетка «начало урока / конец урока»: (время, тип, подпись)."""
    moment = parse_time(first)
    rows: list[tuple[str, str, str]] = []
    for index in range(count):
        rows.append((seconds_to_hms(moment), "lesson_start", f"Урок {index + 1} — начало"))
        end = moment + lesson_min * 60
        rows.append((seconds_to_hms(end), "lesson_end", f"Урок {index + 1} — конец"))
        pause = breaks[index] if index < len(breaks) else 10
        moment = end + pause * 60
    return rows


async def seed_roles(session) -> None:
    existing = set((await session.execute(select(Role.key))).scalars())
    for role in DEFAULT_ROLES:
        if role["key"] not in existing:
            session.add(Role(**role))
    await session.flush()


async def seed_sounds(session, media: MediaService) -> dict[str, int]:
    """Встроенные звуки; возвращает {название: id}."""
    rows = (await session.execute(
        select(Sound.id, Sound.title).where(Sound.is_system.is_(True)))).all()
    ids: dict[str, int] = {title: sound_id for sound_id, title in rows}
    for filename, title, category in SEED_SOUNDS:
        if title in ids:
            continue
        source = SEED_DIR / filename
        if not source.is_file():
            log.warning("Нет встроенного файла %s", source)
            continue
        sound = Sound(title=title, category=category, original_filename=filename, original_ext="mp3",
                      file="", sha256="", size=0, duration=0, source_duration=0, is_system=True)
        session.add(sound)
        try:
            await session.flush()
            original = media.original_path(sound.id, "mp3")
            shutil.copyfile(source, original)
            info = await media.probe(original)
            await media.make_master(original, media.master_path(sound.id))
            cache_name = f"{sound.id}_seed.mp3"
            meta = await media.make_cache(original, media.cache_path(cache_name), 0, None)
            sound.source_duration = info["duration_ms"]
            sound.file = cache_name
            sound.sha256 = meta["sha256"]
            sound.size = meta["size"]
            sound.duration = meta["duration_ms"]
            ids[title] = sound.id
        except MediaError:
            # без ffmpeg сервер остаётся работоспособным — проблема видна в «Настройках»
            log.exception("Не удалось подготовить встроенный звук %s", filename)
            session.delete(sound)
    await session.flush()
    return ids


async def seed_templates(session, sound_ids: dict[str, int]) -> dict[str, int]:
    rows = (await session.execute(
        select(ScheduleTemplate.name, ScheduleTemplate.id).where(ScheduleTemplate.is_system.is_(True)))).all()
    result: dict[str, int] = dict(rows)
    start_sound = sound_ids.get("Стандартный звонок")
    end_sound = sound_ids.get("Короткий звонок")
    for spec in SEED_TEMPLATES:
        if spec["name"] in result:
            continue
        template = ScheduleTemplate(name=spec["name"], description=spec["description"],
                                    color=spec["color"], is_system=True)
        session.add(template)
        await session.flush()
        for clock, kind, label in build_lessons(spec["first"], spec["count"], spec["lesson_min"], spec["breaks"]):
            session.add(TemplateEvent(
                template_id=template.id, time_sec=parse_time(clock), kind=kind, label=label,
                sound_id=start_sound if kind == "lesson_start" else end_sound))
        result[spec["name"]] = template.id
    await session.flush()
    return result


def apply_weekday_defaults(store: SettingsStore, template_ids: dict[str, int]) -> bool:
    """Понедельник–пятница → «Обычный день», суббота → «Суббота», воскресенье — без звонков."""
    if any(store.get("schedule", "weekday_templates")):
        return False
    weekday = [template_ids.get("Обычный день")] * 5 + [template_ids.get("Суббота"), None]
    store.data["schedule"]["weekday_templates"] = weekday
    return True


def next_node_id(used: set[str]) -> str:
    """Первый свободный идентификатор вида k1, k2, …"""
    index = 1
    while f"k{index}" in used:
        index += 1
    return f"k{index}"


def _ip_from(start: str | None, offset: int) -> str | None:
    """Стартовый адрес + смещение (перенос в последний октет и дальше)."""
    try:
        octets = [int(part) for part in (start or "").split(".")]
    except ValueError:
        return None
    if len(octets) != 4 or any(not 0 <= o <= 255 for o in octets):
        return None
    value = (octets[2] * 256 + octets[3]) + offset
    octets[2], octets[3] = divmod(min(value, 256 * 256 - 1), 256)
    return ".".join(str(o) for o in octets)


async def create_buildings(session, count: int, ip_start: str | None = None) -> list[Building]:
    """Добавляет корпуса «Корпус N+1 …» — сколько укажет администратор."""
    used = set((await session.execute(select(Building.node_id))).scalars())
    existing = int((await session.execute(select(func.count()).select_from(Building))).scalar() or 0)
    created: list[Building] = []
    for offset in range(count):
        node_id = next_node_id(used)
        used.add(node_id)
        building = Building(
            name=f"Корпус {existing + offset + 1}", node_id=node_id,
            ip=_ip_from(ip_start, existing + offset) if ip_start else None,
            sort_order=existing + offset, token=new_secret(16),
        )
        session.add(building)
        created.append(building)
    await session.flush()
    return created


async def create_admin(session, username: str, password: str, full_name: str = "Администратор") -> User:
    role = (await session.execute(select(Role).where(Role.key == "admin"))).scalar_one()
    user = User(username=username, full_name=full_name, password_hash=hash_password(password), role_id=role.id)
    session.add(user)
    await session.flush()
    return user
