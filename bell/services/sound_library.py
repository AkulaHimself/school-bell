"""Аудиотека (sound_library): импорт загрузок, пересборка кэш-файлов, использование звуков."""
from __future__ import annotations

import re
import shutil
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import ScheduleTemplate, Sound, TemplateEvent
from ..services.media import MediaError, MediaService

EXT_RE = re.compile(r"^[a-z0-9]{1,8}$")


class SoundLibrary:
    def __init__(self, media: MediaService) -> None:
        self.media = media

    @staticmethod
    def safe_ext(filename: str) -> str:
        ext = Path(filename or "").suffix.lower().lstrip(".")
        return ext if EXT_RE.match(ext) else "bin"

    async def import_file(self, session: AsyncSession, upload_path: Path, *, title: str, category: str,
                          original_filename: str, created_by: str = "") -> Sound:
        """Принимает уже сохранённый во временный файл запрос: проверяет и готовит все версии."""
        info = await self.media.validate_upload(upload_path)
        ext = self.safe_ext(original_filename)
        sound = Sound(
            title=title.strip()[:100] or Path(original_filename).stem[:100],
            category=category, original_filename=Path(original_filename).name[:255], original_ext=ext,
            file="", sha256="", size=0, duration=0, source_duration=info["duration_ms"],
            created_by=created_by[:100],
        )
        session.add(sound)
        await session.flush()
        try:
            original = self.media.original_path(sound.id, ext)
            shutil.move(str(upload_path), original)
            await self.media.make_master(original, self.media.master_path(sound.id))
            await self.rebuild(sound)
        except MediaError:
            self.remove_files(sound)
            session.delete(sound)
            raise
        return sound

    async def rebuild(self, sound: Sound) -> None:
        """Собирает кэш-фрагмент по текущей обрезке и настройкам кодирования.

        Имя файла содержит хэш содержимого, поэтому смена обрезки или формата
        сразу видна контроллерам как новый файл.
        """
        source = self.media.source_path(sound)
        if not source.is_file():
            raise MediaError("Исходный файл отсутствует на сервере")
        staging = self.media.tmp_dir / f"{sound.id}_build.mp3"
        meta = await self.media.make_cache(source, staging, sound.trim_start, sound.trim_end)
        final = self.media.cache_path(f"{sound.id}_{meta['sha256'][:16]}.mp3")
        if final.exists():
            staging.unlink(missing_ok=True)
        else:
            shutil.move(str(staging), final)
        old = self.media.cache_path(sound.file) if sound.file else None
        sound.file, sound.sha256, sound.size, sound.duration = final.name, meta["sha256"], meta["size"], meta["duration_ms"]
        if old is not None and old != final:
            old.unlink(missing_ok=True)

    def remove_files(self, sound: Sound) -> None:
        self.media.remove(
            self.media.original_path(sound.id, sound.original_ext),
            self.media.master_path(sound.id),
            self.media.cache_path(sound.file) if sound.file else None,
        )

    async def usage(self, session: AsyncSession, sound_id: int) -> dict:
        """Кто ссылается на звук: события шаблонов (по шаблонам) и экстренная тревога."""
        rows = (await session.execute(
            select(TemplateEvent.id, ScheduleTemplate.name, ScheduleTemplate.id)
            .join(ScheduleTemplate, ScheduleTemplate.id == TemplateEvent.template_id)
            .where(TemplateEvent.sound_id == sound_id)
        )).all()
        templates: dict[int, str] = {}
        for _event_id, name, template_id in rows:
            templates[template_id] = name
        return {"events": len(rows), "templates": sorted(templates.values())}
