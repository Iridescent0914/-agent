"""Authenticated access to the shared, formal question image collection."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import quote

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse
from starlette.staticfiles import StaticFiles
from starlette.types import Receive, Scope, Send

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.services.import_teacher_auth import current_teacher, ensure_auth_configuration


def _authorize_asset(request: Request) -> None:
    ensure_auth_configuration()
    settings = get_settings()
    # Offline development fixtures explicitly disable both authentication lanes.
    # ensure_auth_configuration rejects this configuration outside dev/test.
    if not settings.teaching_auth_enabled and not settings.question_import_auth_enabled:
        return
    with SessionLocal() as db:
        current_teacher(db, request)


def _error_response(exc: HTTPException) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"code": f"http_{exc.status_code}", "message": str(exc.detail), "details": None},
        headers={**(exc.headers or {}), "Cache-Control": "private, no-store"},
    )


class ProtectedStaticFiles(StaticFiles):
    """Check the current session before every file read, including cache hits."""

    def __init__(self, *, directory: Path):
        super().__init__(directory=directory, follow_symlink=False)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def private_send(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "private, no-store"
                headers.add_vary_header("Cookie")
            await send(message)

        try:
            # SQLAlchemy sessions and session verification are synchronous.
            await run_in_threadpool(_authorize_asset, Request(scope, receive))
            await super().__call__(scope, receive, private_send)
        except HTTPException as exc:
            await _error_response(exc)(scope, receive, private_send)


class LegacyAssetRedirect:
    """Keep saved image URLs working with the existing /api/v1 session cookie."""

    def __init__(self, *, api_path: str):
        self.api_path = api_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["method"] not in {"GET", "HEAD"}:
            await _error_response(HTTPException(405, "Method Not Allowed", headers={"Allow": "GET, HEAD"}))(
                scope, receive, send)
            return
        # Mount adds its full prefix to root_path. Retain an outer deployment
        # prefix while moving the image itself beneath the session cookie path.
        path = scope["path"]
        mount_root = scope.get("root_path", "")
        deployment_root = scope.get("app_root_path", "")
        # ASGI servers may include or omit the deployment root in path.
        mount_path = mount_root.removeprefix(deployment_root)
        if path.startswith(mount_root):
            relative = path[len(mount_root):]
        else:
            relative = path[len(mount_path):]
        target = quote(deployment_root + self.api_path + "/" + relative.lstrip("/"), safe="/")
        if scope.get("query_string"):
            target += "?" + scope["query_string"].decode("latin-1")
        response = RedirectResponse(target, status_code=307, headers={"Cache-Control": "private, no-store"})
        await response(scope, receive, send)
