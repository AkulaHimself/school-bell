"""ASGI-приложение: маршруты, статика панели, защита запросов, единый формат ошибок."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware

from . import __version__
from .api import (auth, buildings, broadcast, calendar, controller, dashboard, logs, sounds, system,
                  templates, users)
from .config import APP_NAME, Settings
from .context import AppContext

log = logging.getLogger("bell.main")

STATIC_DIR = Path(__file__).resolve().parent / "static"
MUTATING = {"POST", "PUT", "PATCH", "DELETE"}

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    # Alpine.js собирает выражения через new Function — нужен 'unsafe-eval' для своих же скриптов
    "Content-Security-Policy": "default-src 'self'; script-src 'self' 'unsafe-eval'; "
                               "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
                               "media-src 'self' blob:; connect-src 'self'; worker-src 'self' blob:; "
                               "frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
}

FIELD_LABELS = {
    "name": "название", "title": "название", "username": "логин", "password": "пароль",
    "new_password": "новый пароль", "current_password": "текущий пароль", "node_id": "идентификатор",
    "ip": "IP-адрес", "ip_start": "начальный IP", "time": "время", "kind": "тип события",
    "building_ids": "корпуса", "sound_id": "звук", "template_id": "шаблон", "role_id": "роль",
    "from_date": "начало периода", "to_date": "конец периода", "day_type": "режим дня",
    "trim_start_ms": "начало фрагмента", "trim_end_ms": "конец фрагмента",
    "weekday_templates": "шаблоны дней недели", "permissions": "права", "timezone": "часовой пояс",
    "until": "время окончания", "file": "файл", "category": "категория", "color": "цвет",
}


def human_error(error: dict) -> str:
    """Сообщение валидации pydantic → одна понятная фраза по-русски."""
    loc = [str(part) for part in error.get("loc", ()) if part not in ("body", "query", "path")]
    field = FIELD_LABELS.get(loc[-1], loc[-1]) if loc else "форма"
    kind = error.get("type", "")
    message = str(error.get("msg", ""))
    if message.startswith("Value error, "):
        return message[len("Value error, "):]
    if kind == "missing":
        return f"Не заполнено поле «{field}»"
    if kind in ("string_too_short", "too_short"):
        return f"Поле «{field}» слишком короткое"
    if kind in ("string_too_long", "too_long"):
        return f"Поле «{field}» слишком длинное"
    if kind.startswith(("int_", "float_", "int_parsing", "float_parsing", "greater_than", "less_than")):
        return f"Недопустимое значение в поле «{field}»"
    if kind == "literal_error":
        return f"Недопустимое значение в поле «{field}»"
    if kind in ("date_from_datetime_parsing", "date_parsing", "datetime_parsing"):
        return f"Неверный формат даты или времени в поле «{field}»"
    if kind == "json_invalid":
        return "Нарушен формат JSON в запросе"
    return f"Неверное значение в поле «{field}»"


class PanelFiles(StaticFiles):
    """Статика панели: браузер каждый раз сверяется с сервером по ETag — после обновления
    никто не останется на старых скриптах при новом index.html."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


class PanelGzip(GZipMiddleware):
    """Сжимает статику и ответы API; поток событий (SSE) отдаём как есть — без промежуточной буферизации."""

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path", "").startswith("/api/events"):
            await self.app(scope, receive, send)
            return
        await super().__call__(scope, receive, send)


def create_app(settings: Settings | None = None, *, bus=None, clock=None) -> FastAPI:
    env = settings or Settings.load()
    ctx = AppContext.build(env, bus=bus, clock=clock)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await ctx.initialize()
        await ctx.start()
        log.info("%s v%s запущен: данные %s, MQTT %s", APP_NAME, __version__, env.data_dir,
                 "включён" if env.mqtt_enabled else "отключён")
        try:
            yield
        finally:
            await ctx.stop()

    app = FastAPI(title=APP_NAME, version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.state.ctx = ctx
    app.add_middleware(PanelGzip, minimum_size=1024)
    for router in (system.r, auth.r, dashboard.r, broadcast.r, templates.r, calendar.r, sounds.r,
                   buildings.r, logs.r, users.users, users.roles, controller.r):
        app.include_router(router)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        # межсайтовая защита: cookie SameSite=Strict + проверка Origin для изменяющих запросов
        if request.method in MUTATING:
            origin = request.headers.get("origin")
            if origin:
                host = request.headers.get("x-forwarded-host") or request.headers.get("host")
                if urlsplit(origin).netloc != host:
                    return JSONResponse(status_code=403, content={"detail": {
                        "code": "bad_origin", "message": "Запрос отклонён: чужой источник"}})
        response = await call_next(request)
        for header, value in SECURITY_HEADERS.items():
            if header not in response.headers:
                response.headers[header] = value
        return response

    @app.exception_handler(RequestValidationError)
    async def on_validation_error(_request: Request, exc: RequestValidationError):
        errors = exc.errors()
        message = human_error(errors[0]) if errors else "Неверные данные"
        return JSONResponse(status_code=422, content={"detail": {"code": "validation", "message": message}})

    @app.exception_handler(Exception)
    async def on_error(_request: Request, exc: Exception):
        log.exception("Внутренняя ошибка")
        return JSONResponse(status_code=500, content={"detail": {
            "code": "internal", "message": "Внутренняя ошибка сервера. Подробности — в журнале сервера."}})

    if STATIC_DIR.is_dir():
        app.mount("/static", PanelFiles(directory=STATIC_DIR), name="static")

        @app.get("/", include_in_schema=False)
        async def index():
            page = STATIC_DIR / "index.html"
            if not page.is_file():
                return HTMLResponse("<h1>Файлы панели не найдены</h1><p>Отсутствует bell/static/index.html</p>",
                                    status_code=503)
            return FileResponse(page, headers={"Cache-Control": "no-cache"})
    else:
        @app.get("/", include_in_schema=False)
        async def no_ui():
            return HTMLResponse("<h1>Файлы панели не найдены</h1>", status_code=503)

    return app
