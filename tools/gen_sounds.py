#!/usr/bin/env python3
"""Генератор встроенных звуков системы (лицензия CC0 — можно свободно использовать).

Синтезирует простые «колокольные» сигналы чистым Python (без numpy), сохраняет WAV
во временный каталог и кодирует в MP3 ffmpeg'ом в формат для контроллеров:
моно, 22050 Гц, 48 кбит/с — ровно тот, в который сервер приводит загружаемые файлы.

    python3 tools/gen_sounds.py            # перезаписать bell/seed_data/sounds/*.mp3
    python3 tools/gen_sounds.py --out /tmp # выложить результат в другой каталог
"""
from __future__ import annotations

import argparse
import math
import random
import struct
import subprocess
import tempfile
import wave
from pathlib import Path

SR = 22050
SAMPLE_RATE = 22050
BITRATE = "48k"

ROOT = Path(__file__).resolve().parent.parent


def bell_hit(freq: float, dur: float, decay: float,
             partials=((1.0, 1.0, 1.0), (2.0, 0.55, 0.7), (2.76, 0.28, 0.5), (4.07, 0.14, 0.35),
                       (5.43, 0.07, 0.25)),
             attack: float = 0.003) -> list[float]:
    """Один удар колокола: набор затухающих обертонов с разной постоянной времени."""
    n = int(dur * SR)
    out = [0.0] * n
    for ratio, amp, decay_scale in partials:
        w = 2.0 * math.pi * freq * ratio
        for i in range(n):
            t = i / SR
            env = math.exp(-t / (decay * decay_scale))
            if t < attack:
                env *= t / attack
            out[i] += amp * env * math.sin(w * t)
    return out


def mix(dst: list[float], src: list[float], offset_s: float, gain: float = 1.0) -> None:
    start = int(offset_s * SR)
    need = start + len(src)
    if need > len(dst):
        dst.extend([0.0] * (need - len(dst)))
    for i, v in enumerate(src):
        dst[start + i] += v * gain


def normalize(samples: list[float], peak: float = 0.85) -> list[float]:
    m = max(abs(v) for v in samples) or 1.0
    return [v / m * peak for v in samples]


def fade(samples: list[float], fade_in_s: float = 0.002, fade_out_s: float = 0.012) -> list[float]:
    n = len(samples)
    fi, fo = int(fade_in_s * SR), int(fade_out_s * SR)
    for i in range(n):
        g = 1.0
        if fi and i < fi:
            g *= i / fi
        if fo and i >= n - fo:
            g *= (n - 1 - i) / fo
        samples[i] *= g
    return samples


def soft_clip(samples: list[float]) -> list[float]:
    """Мягкое ограничение, чтобы наложение нот не давало жёстких клиппингов."""
    return [math.tanh(v * 1.15) / math.tanh(1.15) for v in samples]


def std_bell() -> list[float]:
    """«Дин-дон»: до'' + соль' — классический школьный звонок."""
    out: list[float] = []
    mix(out, bell_hit(1046.50, 1.5, 0.42), 0.0)
    mix(out, bell_hit(783.99, 2.3, 0.62), 0.75)
    return fade(soft_clip(normalize(out, 0.92)))


def short_bell() -> list[float]:
    """Один короткий удар."""
    return fade(soft_clip(normalize(bell_hit(1318.51, 1.6, 0.38), 0.92)))


def melody_bell() -> list[float]:
    """Восходящее арпеджио до–ми–соль–до."""
    out: list[float] = []
    for k, f in enumerate((523.25, 659.25, 783.99)):
        mix(out, bell_hit(f, 0.9, 0.22), 0.32 * k, 0.7)
    mix(out, bell_hit(1046.50, 2.4, 0.55), 0.96)
    return fade(soft_clip(normalize(out, 0.9)))


def classic_bell() -> list[float]:
    """Имитация электромеханического звонка: молоточек бьёт по чаше ~22 раза в секунду."""
    dur = 4.0
    n = int(dur * SR)
    rnd = random.Random(42)
    partials = ((1180.0, 1.0, 0.016), (2360.0, 0.6, 0.011), (3540.0, 0.35, 0.008), (790.0, 0.5, 0.022))
    out = [0.0] * n
    t_strike = 0.0
    while t_strike < dur - 0.05:
        length = int(0.06 * SR)
        s0 = int(t_strike * SR)
        jitter = 0.85 + rnd.random() * 0.3
        for i in range(length):
            idx = s0 + i
            if idx >= n:
                break
            t = i / SR
            env = math.exp(-t / 0.02)
            v = 0.0
            for f, a, tau in partials:
                v += a * math.exp(-t / tau) * math.sin(2 * math.pi * f * t)
            out[idx] += v * env * jitter
        t_strike += 1.0 / 22.0
    # электромеханический звонок не затухает — звучит ровно и обрывается
    for i in range(n - int(0.01 * SR), n):
        out[i] *= (n - 1 - i) / (0.01 * SR)
    return normalize(soft_clip(out), 0.7)


def alarm() -> list[float]:
    """Двухтоновая сирена, бесшовно зацикливается (период 1 с, длина 4 с)."""
    dur = 4.0
    n = int(dur * SR)
    out = [0.0] * n
    for i in range(n):
        t = i / SR
        hi = (int(t * 2) % 2) == 0
        phase_t = (t * 2) % 1.0
        # сглаживаем переключение частот, чтобы не было щелчков на стыке
        blend = min(1.0, phase_t / 0.04)
        f_eff = (880.0 * blend + 622.25 * (1 - blend)) if hi else (622.25 * blend + 880.0 * (1 - blend))
        out[i] = math.sin(2 * math.pi * f_eff * t)
    return normalize(out, 0.6)


def gong() -> list[float]:
    """Гонг «Внимание!» — низкий удар с длинным хвостом."""
    out: list[float] = []
    mix(out, bell_hit(261.63, 3.2, 1.1,
                      partials=((1.0, 1.0, 1.0), (1.5, 0.5, 0.8), (2.03, 0.35, 0.6), (2.94, 0.2, 0.45),
                                (4.11, 0.1, 0.3))), 0.0)
    return fade(soft_clip(normalize(out, 0.9)), fade_out_s=0.25)


SOUNDS = (
    # (файл, название, категория, синтез)
    ("default_bell.mp3", "Стандартный звонок", "bell", std_bell),
    ("short_bell.mp3", "Короткий звонок", "bell", short_bell),
    ("melody_bell.mp3", "Мелодичный звонок", "bell", melody_bell),
    ("classic_bell.mp3", "Классический звонок", "bell", classic_bell),
    ("alarm.mp3", "Сигнал тревоги", "alarm", alarm),
    ("gong_attention.mp3", "Гонг «Внимание!»", "jingle", gong),
)


def write_wav(path: Path, samples: list[float]) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(b"".join(struct.pack("<h", int(max(-1.0, min(1.0, v)) * 32767)) for v in samples))


def encode(wav: Path, mp3: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-i", str(wav), "-ac", "1", "-ar", str(SAMPLE_RATE),
         "-codec:a", "libmp3lame", "-b:a", BITRATE, "-write_xing", "1", str(mp3)],
        check=True,
    )


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default=str(ROOT / "bell" / "seed_data" / "sounds"), help="каталог результата")
    args = ap.parse_args()
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        for name, title, _cat, fn in SOUNDS:
            wav = Path(tmp) / (name + ".wav")
            write_wav(wav, fn())
            encode(wav, out_dir / name)
            print(f"  {name:<22} {title}")


if __name__ == "__main__":
    main()
