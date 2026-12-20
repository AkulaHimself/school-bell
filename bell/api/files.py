"""Отдача файлов с поддержкой Range — без неё браузер не умеет перематывать аудио."""
from __future__ import annotations

import re
from pathlib import Path

from fastapi import Request
from fastapi.responses import FileResponse, Response

RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
CHUNK = 256 * 1024


def serve_file(request: Request, path: Path, media_type: str, etag: str | None = None,
               download_name: str | None = None) -> Response:
    headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-cache"}
    if etag:
        headers["ETag"] = f'"{etag}"'
    size = path.stat().st_size
    range_header = request.headers.get("range")
    match = RANGE_RE.match(range_header.strip()) if range_header else None
    if match and (match.group(1) or match.group(2)):
        start = int(match.group(1)) if match.group(1) else max(0, size - int(match.group(2)))
        end = int(match.group(2)) if match.group(1) and match.group(2) else size - 1
        end = min(end, size - 1)
        if start > end or start >= size:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}", **headers})
        with path.open("rb") as handle:
            handle.seek(start)
            data = handle.read(end - start + 1)
        return Response(
            content=data, status_code=206, media_type=media_type,
            headers={**headers, "Content-Range": f"bytes {start}-{end}/{size}",
                     "Content-Length": str(end - start + 1)})
    return FileResponse(
        path, media_type=media_type, headers=headers,
        content_disposition_type="attachment" if download_name else None,
        filename=download_name,
    )
