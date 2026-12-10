"""Session-bound HMAC tokens carried in a response header and a request header.

The high-entropy HttpOnly cookie is the HMAC key, never returned in plaintext.
An anonymous HttpOnly cookie covers login/registration before a session exists.
"""
import hashlib
import hmac
import secrets
from http.cookies import SimpleCookie

from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.config import get_settings
from app.services.import_teacher_auth import session_cookie_name

ANONYMOUS_COOKIE = "math_csrf_nonce"
HEADER = "X-CSRF-Token"


def token(key):
    return hmac.new(key.encode(), b"math-agent:csrf:v1", hashlib.sha256).hexdigest()


class CSRFMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        settings = get_settings()
        protected = request.url.path.startswith(settings.api_v1_prefix + "/") and not request.url.path.endswith("/health")
        if not protected or not settings.auth_csrf_enabled:
            return await call_next(request)
        production = settings.app_env == "production" and settings.question_import_secure_cookies
        nonce_cookie = "__Host-" + ANONYMOUS_COOKIE if production else ANONYMOUS_COOKIE
        cookie_name = session_cookie_name()
        anonymous = request.cookies.get(nonce_cookie) or secrets.token_urlsafe(32)
        session = request.cookies.get(cookie_name)
        expected = token(session or anonymous)
        supplied = request.headers.get(HEADER, "")
        origin = request.headers.get("origin")
        allowed = {*settings.cors_origin_list, f"{request.url.scheme}://{request.url.netloc}"}
        bad_origin = (origin is not None and origin not in allowed) or request.headers.get("sec-fetch-site") == "cross-site"
        valid = len(supplied) == 64 and supplied.isascii() and hmac.compare_digest(supplied, expected)
        if request.method not in {"GET", "HEAD", "OPTIONS"} and (bad_origin or not valid):
            response = JSONResponse(status_code=403, content={"code": "csrf_invalid", "message": "登录安全状态已更新，请刷新页面后重试", "details": None})
        else:
            response = await call_next(request)
        # Authentication can replace or clear the session cookie in this response.
        for raw_name, raw_value in response.raw_headers:
            if raw_name.lower() == b"set-cookie":
                cookies = SimpleCookie()
                cookies.load(raw_value.decode("latin-1"))
                if cookie_name in cookies:
                    session = cookies[cookie_name].value or None
        response.headers[HEADER] = token(session or anonymous)
        response.headers["Cache-Control"] = "no-store"
        if not request.cookies.get(nonce_cookie):
            response.set_cookie(nonce_cookie, anonymous, httponly=True, secure=settings.question_import_secure_cookies,
                samesite="strict", path="/" if production else settings.api_v1_prefix, max_age=settings.auth_session_lifetime_seconds)
        return response


class AuditFailureMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        if response.status_code >= 400 and not getattr(request.state, "audit_db_failed", False):
            from app.services.business_audit import record_failure
            # The original failed transaction has rolled back; this audit is independent.
            from starlette.concurrency import run_in_threadpool
            await run_in_threadpool(record_failure, request)
        return response
