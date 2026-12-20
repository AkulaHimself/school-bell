"""Общие вспомогательные функции."""
from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime, timedelta, timezone
from typing import Iterable

NODE_ID_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
IPV4_RE = re.compile(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$")

WEEKDAYS_SHORT = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
WEEKDAYS_LONG = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")

MONTHS_ROD = ("января", "февраля", "марта", "апреля", "мая", "июня", "июля",
              "августа", "сентября", "октября", "ноября", "декабря")


def parse_time(value) -> int:
    """«ЧЧ:ММ:СС» или «ЧЧ:ММ» (или число секунд) → секунды с полуночи."""
    if isinstance(value, (int, float)):
        seconds = int(value)
    else:
        parts = [int(p) for p in str(value).strip().split(":")]
        if len(parts) == 2:
            parts.append(0)
        if len(parts) != 3:
            raise ValueError(f"Неверный формат времени: {value!r}")
        hours, minutes, secs = parts
        if not (0 <= hours < 24 and 0 <= minutes < 60 and 0 <= secs < 60):
            raise ValueError(f"Время вне допустимого диапазона: {value!r}")
        seconds = hours * 3600 + minutes * 60 + secs
    if not 0 <= seconds < 86400:
        raise ValueError("Время должно быть в пределах суток")
    return seconds


def seconds_to_hms(seconds: int) -> str:
    seconds = int(seconds) % 86400
    return "%02d:%02d:%02d" % (seconds // 3600, seconds // 60 % 60, seconds % 60)


def seconds_to_hm(seconds: int) -> str:
    seconds = int(seconds) % 86400
    return "%02d:%02d" % (seconds // 3600, seconds // 60 % 60)


def fmt_seconds(seconds: int) -> str:
    seconds = int(seconds)
    if seconds < 3600:
        return f"{seconds // 60} мин"
    hours, rem = divmod(seconds, 3600)
    return f"{hours} ч {rem // 60:02d} мин" if rem else f"{hours} ч"


def fmt_duration_ms(ms: int) -> str:
    total = int(round(ms / 1000))
    if total < 60:
        return f"{total} с"
    minutes, secs = divmod(total, 60)
    return f"{minutes}:{secs:02d}"


def fmt_bytes(n: int | float | None) -> str:
    if n is None:
        return "—"
    value = float(n)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if value < 1024 or unit == "ГБ":
            return f"{value:.0f} {unit}" if unit == "Б" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} ГБ"


def parse_date(value: str | date) -> date:
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value))


def parse_iso_datetime(value: str | datetime | None, tz=None) -> datetime | None:
    """ISO-строка → aware datetime; наивное время трактуется в поясе tz."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(str(value))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tz or timezone.utc)
    return dt


def local_start_of_day(day: date, tz) -> datetime:
    """Начало локальных суток как aware datetime."""
    return datetime(day.year, day.month, day.day, tzinfo=tz)


def date_range(start: date, end: date) -> Iterable[date]:
    cur = start
    while cur <= end:
        yield cur
        cur += timedelta(days=1)


def human_date(day: date, with_weekday: bool = True) -> str:
    text = f"{day.day} {MONTHS_ROD[day.month - 1]}"
    return f"{WEEKDAYS_SHORT[day.weekday()]}, {text}" if with_weekday else text


def valid_node_id(value: str) -> bool:
    return bool(NODE_ID_RE.match(value or ""))


def valid_ipv4(value: str) -> bool:
    match = IPV4_RE.match(value or "")
    return bool(match) and all(0 <= int(g) <= 255 for g in match.groups())


def valid_multicast_group(value: str) -> bool:
    match = IPV4_RE.match(value or "")
    if not match or not all(0 <= int(g) <= 255 for g in match.groups()):
        return False
    first = int(match.group(1))
    return 224 <= first <= 239 and value.split(".")[-1] != "255"   # 224.0.0.0/24 и x.x.x.255 — служебные


def csv_escape_row(values: list) -> str:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";", lineterminator="\r\n")
    writer.writerow(values)
    return buf.getvalue()


def dt_to_iso(value: datetime | None, tz) -> str | None:
    if value is None:
        return None
    return value.astimezone(tz).isoformat(timespec="seconds")
