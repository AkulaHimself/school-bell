"""Обработка звука ffmpeg'ом: приведение к формату контроллера, обрезка, декодирование.

Для каждого файла хранятся три версии:
  original/<id>.<ext>  — что загрузил пользователь (не меняется, источник для пересборки);
  master/<id>.mp3      — приведённый к MP3 файл целиком (предпрослушивание и обрезка);
  cache/<id>_<sha>.mp3 — итоговый фрагмент в формате контроллера (уходит на ESP32).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from pathlib import Path

from ..config import Settings
from ..services.settings_store import SettingsStore

ALLOWED_RATES = (16000, 22050, 24000, 32000, 44100, 48000)
ALLOWED_BITRATES = (32, 48, 64, 96, 128)
MIN_DURATION_MS = 300
MAX_DURATION_MS = 30 * 60 * 1000
FFMPEG_TIMEOUT = 240


class MediaError(Exception):
    """Файл не удалось обработать."""


class MediaService:
    def __init__(self, env: Settings, store: SettingsStore) -> None:
        self.env = env
        self.store = store
        self.original_dir = env.media_dir / "original"
        self.master_dir = env.media_dir / "master"
        self.cache_dir = env.media_dir / "cache"
        self.tmp_dir = env.media_dir / "tmp"

    def ensure_dirs(self) -> None:
        for path in (self.original_dir, self.master_dir, self.cache_dir, self.tmp_dir):
            path.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def safe_name(filename: str) -> str:
        """Только имя файла без каталогов и служебных символов — защита от path traversal."""
        name = Path(filename or "").name.strip().replace("\x00", "")
        return name[:120] or "sound"

    def original_path(self, sound_id: int, ext: str) -> Path:
        return self.original_dir / f"{int(sound_id)}.{(ext or 'bin').lower()}"

    def master_path(self, sound_id: int) -> Path:
        return self.master_dir / f"{int(sound_id)}.mp3"

    def source_path(self, sound) -> Path:
        """Лучший доступный источник для потока/пересборки: оригинал, иначе master."""
        original = self.original_path(sound.id, sound.original_ext)
        return original if original.is_file() else self.master_path(sound.id)

    def cache_path(self, filename: str) -> Path:
        candidate = (self.cache_dir / self.safe_name(filename)).resolve()
        if candidate.parent != self.cache_dir.resolve():
            raise MediaError("Недопустимое имя файла")
        return candidate

    # --- запуск ffmpeg ----------------------------------------------------------

    async def _run(self, args: list[str], timeout: int = FFMPEG_TIMEOUT) -> bytes:
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                stdin=asyncio.subprocess.DEVNULL)
        except (FileNotFoundError, PermissionError) as exc:
            raise MediaError("ffmpeg/ffprobe не установлены на сервере") from exc
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise MediaError("Превышено время обработки файла")
        if proc.returncode != 0:
            detail = err.decode("utf-8", errors="replace").strip().splitlines()
            raise MediaError("Файл не обработан: " + (detail[-1][:160] if detail else "ошибка ffmpeg"))
        return out

    async def check(self) -> tuple[bool, str | None]:
        for binary in ("ffmpeg", "ffprobe"):
            try:
                proc = await asyncio.create_subprocess_exec(
                    binary, "-version", stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                await asyncio.wait_for(proc.wait(), 10)
                if proc.returncode != 0:
                    return False, f"{binary} завершился с кодом {proc.returncode}"
            except (FileNotFoundError, asyncio.TimeoutError, PermissionError) as exc:
                return False, f"Не найден {binary}: {exc}"
        return True, None

    # --- операции ---------------------------------------------------------------

    async def probe(self, path: Path) -> dict:
        out = await self._run([
            "ffprobe", "-v", "error", "-show_entries", "format=duration,format_name",
            "-show_entries", "stream=codec_type,codec_name,sample_rate,channels",
            "-of", "json", str(path),
        ], timeout=30)
        try:
            info = json.loads(out or b"{}")
            streams = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
            if not streams:
                raise ValueError("no audio")
            return {
                "duration_ms": int(float(info["format"]["duration"]) * 1000),
                "format": info.get("format", {}).get("format_name", ""),
                "codec": streams[0].get("codec_name", ""),
                "sample_rate": int(streams[0].get("sample_rate", 0) or 0),
                "channels": int(streams[0].get("channels", 0) or 0),
            }
        except (ValueError, KeyError, TypeError) as exc:
            raise MediaError("В файле нет звуковой дорожки или формат не поддерживается") from exc

    async def make_master(self, src: Path, dst: Path) -> None:
        await self._run([
            "ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(src), "-vn", "-map", "a:0",
            "-codec:a", "libmp3lame", "-b:a", "128k", "-ar", "44100", str(dst),
        ])

    async def make_cache(self, src: Path, dst: Path, start_ms: int, end_ms: int | None) -> dict:
        """Фрагмент в формате контроллера: MP3, моно, <sample_rate>, CBR."""
        rate = int(self.store.get("media", "sample_rate"))
        bitrate = int(self.store.get("media", "bitrate"))
        trim = ["-ss", f"{max(0, start_ms) / 1000:.3f}"]
        if end_ms is not None:
            trim += ["-t", f"{max(0, end_ms - start_ms) / 1000:.3f}"]
        await self._run([
            "ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(src), *trim, "-vn",
            "-ac", "1", "-ar", str(rate), "-codec:a", "libmp3lame", "-b:a", f"{bitrate}k", str(dst),
        ])
        info = await self.probe(dst)
        if info["duration_ms"] < MIN_DURATION_MS // 2:
            raise MediaError("Фрагмент слишком короткий")
        data = dst.read_bytes()
        return {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "duration_ms": info["duration_ms"]}

    async def decode_pcm(self, src: Path, start_ms: int = 0, end_ms: int | None = None) -> bytes:
        """Фрагмент в сыром PCM s16le моно — для потоковой передачи."""
        rate = int(self.store.get("media", "sample_rate"))
        trim = ["-ss", f"{max(0, start_ms) / 1000:.3f}"]
        if end_ms is not None:
            trim += ["-t", f"{max(0, end_ms - start_ms) / 1000:.3f}"]
        return await self._run([
            "ffmpeg", "-nostdin", "-v", "error", "-i", str(src), *trim, "-vn",
            "-ac", "1", "-ar", str(rate), "-f", "s16le", "pipe:1",
        ])

    async def validate_upload(self, path: Path) -> dict:
        info = await self.probe(path)
        if not MIN_DURATION_MS <= info["duration_ms"] <= MAX_DURATION_MS:
            raise MediaError(
                f"Длительность файла должна быть от 0,3 с до 30 минут (сейчас {info['duration_ms'] / 1000:.1f} с)")
        return info

    def remove(self, *paths: Path | None) -> None:
        for path in paths:
            if path and path.is_file():
                path.unlink(missing_ok=True)

    def cleanup_tmp(self) -> None:
        if self.tmp_dir.is_dir():
            for item in self.tmp_dir.iterdir():
                shutil.rmtree(item, ignore_errors=True) if item.is_dir() else item.unlink(missing_ok=True)

    def disk_usage(self) -> dict:
        usage = shutil.disk_usage(self.env.data_dir)
        return {"total": usage.total, "used": usage.used, "free": usage.free}

    def dir_size(self, path: Path) -> int:
        return sum(p.stat().st_size for p in path.rglob("*") if p.is_file()) if path.is_dir() else 0
