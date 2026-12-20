"""Календарь учебного года: явные записи, дни недели, массовое назначение."""
from conftest import Harness


async def test_implicit_day_follows_weekday(ready: Harness):
    status, day = await ready.api("GET", "/api/calendar/day/2026-09-01")     # вторник
    assert day["explicit"] is False and day["day_type"] == "study"
    assert day["template_name"] == "Обычный день" and len(day["events"]) == 14
    sunday = (await ready.api("GET", "/api/calendar/day/2026-09-06"))[1]     # воскресенье: без звонков
    assert sunday["has_bells"] is False


async def test_mass_assignment_with_weekday_filter(ready: Harness):
    templates = (await ready.api("GET", "/api/templates"))[1]
    holidays = next(t for t in templates if "Сокращённый" in t["name"])
    status, body = await ready.api("PUT", "/api/calendar/range", json={
        "from_date": "2026-10-26", "to_date": "2026-10-30", "weekdays": [0, 2, 4],
        "day_type": "study", "template_id": holidays["id"], "note": "диагностика"})
    assert status == 200 and body["updated"] == 3
    status, calendar = await ready.api("GET", "/api/calendar?from=2026-10-01&to=2026-10-31")
    assert sorted(calendar["days"]) == ["2026-10-26", "2026-10-28", "2026-10-30"]
    assert all(d["template_id"] == holidays["id"] and d["note"] == "диагностика" for d in calendar["days"].values())
    day = (await ready.api("GET", "/api/calendar/day/2026-10-26"))[1]
    assert day["explicit"] is True and day["template_name"].startswith("Сокращённый")


async def test_holidays_disable_bells(ready: Harness):
    await ready.api("PUT", "/api/calendar/range", json={
        "from_date": "2026-12-28", "to_date": "2027-01-10", "day_type": "holidays"})
    day = (await ready.api("GET", "/api/calendar/day/2027-01-04"))[1]
    assert day["day_type"] == "holidays" and day["has_bells"] is False and day["events"] == []


async def test_selected_dates_and_clear(ready: Harness):
    status, body = await ready.api("PUT", "/api/calendar/range", json={
        "dates": ["2026-09-05", "2026-09-06"], "day_type": "holiday", "template_id": None})
    assert status == 200 and body["updated"] == 2
    status, body = await ready.api("DELETE", "/api/calendar/range", json={"dates": ["2026-09-05"]})
    assert body["removed"] == 1
    calendar = (await ready.api("GET", "/api/calendar?from=2026-09-01&to=2026-09-30"))[1]
    assert list(calendar["days"]) == ["2026-09-06"]


async def test_weekday_defaults(ready: Harness):
    templates = (await ready.api("GET", "/api/templates"))[1]
    second = next(t for t in templates if t["name"] == "Вторая смена")
    status, body = await ready.api("PUT", "/api/calendar/defaults", json={
        "weekday_templates": [second["id"]] * 5 + [None, None]})
    assert status == 200
    day = (await ready.api("GET", "/api/calendar/day/2026-09-01"))[1]
    assert day["template_name"] == "Вторая смена"
    status, body = await ready.api("PUT", "/api/calendar/defaults", json={"weekday_templates": [999] * 7})
    assert status == 400 and body["detail"]["code"] == "unknown_template"


async def test_study_day_needs_template(ready: Harness):
    status, body = await ready.api("PUT", "/api/calendar/range", json={
        "from_date": "2026-09-01", "to_date": "2026-09-02", "day_type": "study"})
    assert status == 422
    status, body = await ready.api("PUT", "/api/calendar/range", json={
        "from_date": "2026-09-05", "to_date": "2026-09-01", "day_type": "holidays"})
    assert status == 422
