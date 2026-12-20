#!/usr/bin/env python3
"""Упаковывает встроенные звуки в C-заголовок для прошивки.

Последний рубеж защиты: если нужного файла нет во flash, контроллер подаёт
встроенный звонок. Чтобы на сервере и в прошивке звучал один и тот же файл,
массив генерируется из того же seed-файла, которым инициализируется аудиотека.

    python3 firmware/tools/embed_asset.py
"""
from __future__ import annotations

import argparse
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_OUT = ROOT / "firmware" / "src" / "embedded_sounds.h"

# (символ C, файл в bell/seed_data/sounds)
ASSETS = (
    ("BELL_FALLBACK_MP3", "default_bell.mp3"),
    ("ALARM_FALLBACK_MP3", "alarm.mp3"),
)


def render(name: str, data: bytes, per_line: int = 16) -> str:
    lines = [f"static const uint8_t {name}[] = {{"]
    for i in range(0, len(data), per_line):
        chunk = ", ".join(f"0x{b:02x}" for b in data[i:i + per_line])
        lines.append(f"    {chunk},")
    lines.append("};")
    lines.append(f"static const unsigned int {name}_LEN = {len(data)};")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    args = ap.parse_args()
    parts = [
        "// Сгенерировано tools/embed_asset.py — НЕ РЕДАКТИРОВАТЬ.",
        "// Источник: bell/seed_data/sounds/*.mp3 (лицензия CC0).",
        "// Включать ровно в один .cpp (массивы имеют внутреннее связывание).",
        "#pragma once",
        "#include <stdint.h>",
        "",
    ]
    for symbol, filename in ASSETS:
        data = (ROOT / "bell" / "seed_data" / "sounds" / filename).read_bytes()
        parts.append(f"// {filename} — {len(data)} байт")
        parts.append(render(symbol, data))
        parts.append("")
    Path(args.out).write_text("\n".join(parts), encoding="utf-8")
    print(f"записано {args.out}")


if __name__ == "__main__":
    main()
