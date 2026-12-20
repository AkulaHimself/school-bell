"""Собирает используемые иконки Material Symbols (Rounded) в один модуль bell/static/js/icons.js.

Исходники — npm-пакет @material-symbols/svg-400 (Apache-2.0), из него нужны только файлы rounded/*.svg:
    npm pack @material-symbols/svg-400 && tar -xzf svg-400-*.tgz
    python tools/gen_icons.py <каталог package>/rounded
Перегенерация нужна лишь при добавлении новых имён в ICONS: результат уже лежит в репозитории.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "bell" / "static" / "js" / "icons.js"

ICONS = """
space_dashboard mic edit_calendar calendar_month library_music domain receipt_long manage_accounts settings
add close check delete edit refresh sync download upload_file content_copy save restart_alt volume_up play_arrow pause stop
more_vert search filter_list chevron_left chevron_right keyboard_arrow_down keyboard_arrow_up arrow_back arrow_forward
arrow_upward arrow_downward first_page last_page menu logout content_cut undo done_all open_in_new drag_indicator swap_vert
tune palette label send add_circle check_circle cancel error warning info help task_alt problem
notifications notifications_off notifications_active notification_important alarm alarm_on alarm_off timer schedule history
school thermostat memory router wifi wifi_off dns link link_off cloud_sync cloud_done cloud_off cable key token lock person
password visibility visibility_off account_circle badge security shield database storage hard_drive science build bolt
description table_chart view_agenda weekend celebration festival event_busy event_available light_mode dark_mode contrast
graphic_eq music_note audio_file campaign record_voice_over settings_voice text_to_speech mic_off volume_off speed
monitoring update autorenew pending_actions sync_problem list_alt grid_view edit_note format_list_bulleted sort
more_horiz select_check_box group groups admin_panel_settings fact_check inventory_2 topic book menu_book flag bookmark
repeat network_ping lan device_hub electric_bolt power toggle_on toggle_off sensors speaker radio content_paste numbers pin
local_fire_department emergency report notification_add hourglass timelapse av_timer unfold_more zoom_in zoom_out
""".split()


def svg_inner(path: Path) -> str:
    text = path.read_text(encoding="utf-8").strip()
    match = re.search(r"<svg[^>]*>(.*)</svg>", text, re.S)
    if match is None:
        raise SystemExit(f"неожиданный формат: {path}")
    return re.sub(r"\s+", " ", match.group(1)).strip()


def main(source: str) -> None:
    folder = Path(source)
    missing = [name for name in ICONS if not (folder / f"{name}.svg").is_file()]
    if missing:
        raise SystemExit("нет иконок: " + ", ".join(missing))
    items = ",\n  ".join(f"{json.dumps(name)}: {json.dumps(svg_inner(folder / f'{name}.svg'))}" for name in ICONS)
    OUT.write_text(
        "// Иконки Material Symbols Rounded (Apache-2.0). Сгенерировано tools/gen_icons.py — не править вручную.\n"
        "// Значение — содержимое <svg viewBox=\"0 -960 960 960\"> без обёртки.\n"
        f"export const icons = {{\n  {items}\n}};\n", encoding="utf-8")
    print(f"{len(ICONS)} иконок → {OUT.relative_to(ROOT)} ({OUT.stat().st_size // 1024} КБ)")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    main(sys.argv[1])
