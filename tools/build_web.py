"""Собирает панель: web/shell.html + web/pages/*.html → bell/static/index.html.

    python tools/build_web.py

Разметка страниц лежит отдельными файлами ради удобства правок; в итоге получается один
index.html без этапов сборки CSS/JS (стили и скрипты подключаются как есть).
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
OUT = ROOT / "bell" / "static" / "index.html"

# страница → (имя компонента Alpine, корневой тег, классы)
PAGES = {
    "login": ("LoginPage", "div", ""),
    "setup": ("SetupPage", "div", ""),
    "dashboard": ("DashboardPage", "main", "page page-enter"),
    "broadcast": ("BroadcastPage", "main", "page page-enter"),
    "templates": ("TemplatesPage", "main", "page page-enter"),
    "calendar": ("CalendarPage", "main", "page page-enter"),
    "sounds": ("SoundsPage", "main", "page page-enter"),
    "buildings": ("BuildingsPage", "main", "page page-enter"),
    "logs": ("LogsPage", "main", "page page-enter"),
    "access": ("AccessPage", "main", "page page-enter"),
    "settings": ("SettingsPage", "main", "page page-enter"),
}
MARKER = re.compile(r"^[ \t]*<!-- @page (\w+) -->[ \t]*\n", re.M)


def fragment(page: str) -> str:
    component, tag, classes = PAGES[page]
    body = (WEB / "pages" / f"{page}.html").read_text(encoding="utf-8").strip()
    attr = f' class="{classes}"' if classes else ""
    return (f'<template x-if="$store.app.page === \'{page}\'">\n'
            f'  <{tag}{attr} x-data="{component}">\n{body}\n  </{tag}>\n</template>\n')


def main() -> None:
    shell = (WEB / "shell.html").read_text(encoding="utf-8")
    used = set()

    def replace(match: re.Match) -> str:
        page = match.group(1)
        if page not in PAGES:
            raise SystemExit(f"неизвестная страница «{page}»")
        used.add(page)
        return fragment(page)

    html = MARKER.sub(replace, shell)
    missing = sorted(set(PAGES) - used)
    if missing:
        raise SystemExit("в shell.html нет мест для страниц: " + ", ".join(missing))
    if html.count("<template") != html.count("</template>"):
        raise SystemExit("в разметке не закрыт <template>")
    for path in (WEB / "pages").glob("*.html"):
        if path.stem not in PAGES:
            raise SystemExit(f"лишний файл страницы: {path.name}")
    OUT.write_text(html, encoding="utf-8")
    print(f"{OUT.relative_to(ROOT)}: {len(used)} страниц, {html.count(chr(10))} строк, {OUT.stat().st_size // 1024} КБ")


if __name__ == "__main__":
    sys.exit(main())
