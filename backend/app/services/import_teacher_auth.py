"""Account and session checks for private question import batches."""

import hashlib
import re
import secrets
import uuid
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, Request
from fastapi.routing import APIRoute
from sqlalchemy import case, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from functools import lru_cache
from threading import BoundedSemaphore

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models import ImportTeacher, ImportTeacherSession, QuestionImportBatch, RegistrationInvite
from app.services.registration_policy import validate_registration_password

COOKIE_NAME = "math_import_session"
USERNAME_PATTERN = re.compile(r"^[a-z0-9_.-]{3,40}$")
PASSWORD_PARAMETERS = (32768, 8, 3)
PASSWORD_SLOTS = BoundedSemaphore(4)


def session_cookie_name():
    settings = get_settings()
    return "__Host-math_import_session" if settings.app_env == "production" and settings.question_import_secure_cookies else COOKIE_NAME


def session_cookie_path():
    return "/" if session_cookie_name().startswith("__Host-") else "/api/v1"


def session_now() -> datetime:
    return datetime.now(timezone.utc)


def ensure_auth_configuration() -> None:
    settings = get_settings()
    if settings.app_env not in {"development", "test"} and (
        not settings.teaching_auth_enabled or not settings.question_import_auth_enabled
    ):
        raise HTTPException(403, "生产环境必须同时启用教学与导入账号校验")
    if settings.app_env not in {"development", "test"} and (
        not settings.auth_rate_limit_enabled or not settings.auth_csrf_enabled or settings.auth_registration_mode == "open"
    ):
        raise HTTPException(403, "生产环境必须开启登录和 CSRF 防护，注册须采用邀请或关闭模式")


def normalize_username(username: str) -> str:
    value = username.strip().lower()
    if not USERNAME_PATTERN.fullmatch(value):
        raise ValueError("账号须为 3–40 位英文字母、数字、点、下划线或短横线")
    return value


def hash_password(password: str) -> str:
    if len(password) < 12 or len(password) > 128:
        raise ValueError("密码长度须为 12–128 位")
    salt = secrets.token_bytes(16)
    n, r, p = PASSWORD_PARAMETERS
    with PASSWORD_SLOTS:
        digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=64 * 1024 * 1024)
    return f"scrypt${n}${r}${p}${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, n, r, p, salt, expected = encoded.split("$")
        if algorithm != "scrypt" or (int(n), int(r), int(p)) not in {(16384, 8, 1), PASSWORD_PARAMETERS}:
            return False
        if len(salt) != 32 or len(expected) != 128:
            return False
        with PASSWORD_SLOTS:
            actual = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt),
                                    n=int(n), r=int(r), p=int(p), maxmem=64 * 1024 * 1024)
        return secrets.compare_digest(actual, bytes.fromhex(expected))
    except (ValueError, TypeError):
        return False


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@lru_cache(maxsize=1)
def _dummy_password_hash() -> str:
    return hash_password(secrets.token_urlsafe(24))


def authenticate(db: Session, username: str, password: str) -> ImportTeacher | None:
    try:
        normalized = normalize_username(username)
    except ValueError:
        verify_password(password, _dummy_password_hash())
        return None
    teacher = db.scalar(select(ImportTeacher).where(ImportTeacher.username == normalized).with_for_update())
    verified = verify_password(password, teacher.password_hash if teacher else _dummy_password_hash())
    if teacher is None or not teacher.is_active or teacher.password_reset_required or not verified:
        return None
    if not teacher.password_hash.startswith("scrypt$32768$8$3$"):
        teacher.password_hash = hash_password(password)
    return teacher


def register_teacher(db: Session, username: str, password: str, invite_code: str | None = None) -> ImportTeacher:
    """Self-registration creates ordinary teachers only, never administrators."""
    username = normalize_username(username)
    mode = get_settings().auth_registration_mode
    if mode == "closed":
        raise HTTPException(403, "当前暂停注册，请联系管理员")
    validate_registration_password(password, username)
    invitation = None
    if mode == "invite":
        if not invite_code or not invite_code.strip():
            raise HTTPException(403, "注册需要管理员提供的一次性邀请码")
        invitation = db.scalar(select(RegistrationInvite).where(
            RegistrationInvite.code_hash == token_hash(invite_code.strip())).with_for_update())
        if (invitation is None or invitation.used_at is not None or invitation.revoked_at is not None
            or invitation.expires_at <= session_now()):
            raise HTTPException(403, "邀请码无效、已使用或已过期；请先核对输入，若已失效请联系管理员获取新邀请码")
    if username == "admin":
        raise HTTPException(409, "该账号为管理员保留，请使用其他账号")
    if db.scalar(select(ImportTeacher.id).where(ImportTeacher.username == username)):
        raise HTTPException(409, "该账号已存在，请登录或使用其他账号")
    teacher = ImportTeacher(username=username, password_hash=hash_password(password),
                            is_admin=False, is_active=True)
    try:
        with db.begin_nested():
            db.add(teacher)
            db.flush()
            if invitation is not None:
                invitation.used_at, invitation.used_by = session_now(), teacher.id
                db.flush()
    except IntegrityError:
        # The database uniqueness constraint also handles simultaneous signups.
        if db.scalar(select(ImportTeacher.id).where(ImportTeacher.username == username)):
            raise HTTPException(409, "该账号已存在，请登录或使用其他账号") from None
        raise
    return teacher


def start_session(db: Session, teacher: ImportTeacher) -> str:
    now = session_now()
    token = secrets.token_urlsafe(32)
    db.add(ImportTeacherSession(token_hash=token_hash(token), teacher_id=teacher.id,
                                auth_version=teacher.auth_version,
                                session_id=uuid.uuid4(), last_activity_at=now,
                                expires_at=now + timedelta(seconds=get_settings().auth_session_lifetime_seconds)))
    db.flush()
    return token


def session_metadata(row: ImportTeacherSession, *, now: datetime | None = None) -> dict:
    settings = get_settings()
    now = now or session_now()
    return {
        "session_id": str(row.session_id),
        "server_time": now.isoformat(),
        "idle_expires_at": min(row.last_activity_at + timedelta(seconds=settings.auth_idle_timeout_seconds),
                               row.expires_at).isoformat(),
        "absolute_expires_at": row.expires_at.isoformat(),
        "idle_timeout_seconds": settings.auth_idle_timeout_seconds,
        "warning_seconds": settings.auth_idle_warning_seconds,
        "activity_throttle_seconds": settings.auth_activity_throttle_seconds,
    }


def teacher_session_response(teacher: ImportTeacher, row: ImportTeacherSession) -> dict:
    return {"id": str(teacher.id), "username": teacher.username, "is_admin": teacher.is_admin,
            "auth_enabled": True, "session": session_metadata(row)}


def _valid_session_conditions(now: datetime):
    return (
        ImportTeacherSession.expires_at > now,
        ImportTeacherSession.last_activity_at > now - timedelta(seconds=get_settings().auth_idle_timeout_seconds),
    )


def current_teacher(db: Session, request: Request) -> ImportTeacher:
    """Read-only authorization: polling, assets and ordinary APIs never renew."""
    ensure_auth_configuration()
    token = request.cookies.get(session_cookie_name())
    if not token:
        raise HTTPException(401, "请先登录导入账号")
    row = db.scalar(select(ImportTeacherSession).where(
        ImportTeacherSession.token_hash == token_hash(token),
        *_valid_session_conditions(session_now())))
    teacher = db.get(ImportTeacher, row.teacher_id) if row else None
    if teacher is None or not teacher.is_active or teacher.password_reset_required or row.auth_version != teacher.auth_version:
        raise HTTPException(401, "导入登录已失效，请重新登录")
    request.state.auth_session = row
    request.state.audit_actor = SimpleNamespace(id=teacher.id, username=teacher.username)
    return teacher


def record_session_activity(db: Session, request: Request) -> ImportTeacher:
    """Renew only a still-valid cookie session, atomically with logout/expiry.

    A concurrent DELETE can never be undone: there is no INSERT or upsert. Using
    the later activity timestamp also prevents delayed concurrent requests from
    moving the deadline backwards. The absolute expiry is never changed.
    """
    check_origin(request)
    token = request.cookies.get(session_cookie_name())
    if not token:
        raise HTTPException(401, "请先登录教学账号")
    now = session_now()
    row = db.scalar(update(ImportTeacherSession).where(
        ImportTeacherSession.token_hash == token_hash(token),
        *_valid_session_conditions(now),
        ImportTeacherSession.teacher_id.in_(select(ImportTeacher.id).where(
            ImportTeacher.is_active.is_(True), ImportTeacher.password_reset_required.is_(False))),
        ImportTeacherSession.auth_version == select(ImportTeacher.auth_version).where(
            ImportTeacher.id == ImportTeacherSession.teacher_id).scalar_subquery(),
    ).values(last_activity_at=case(
        (ImportTeacherSession.last_activity_at < now, now),
        else_=ImportTeacherSession.last_activity_at,
    )).returning(ImportTeacherSession).execution_options(synchronize_session=False, populate_existing=True))
    teacher = db.get(ImportTeacher, row.teacher_id) if row else None
    if teacher is None or not teacher.is_active or teacher.password_reset_required:
        raise HTTPException(401, "登录已过期，请重新登录")
    request.state.auth_session = row
    return teacher


def owned_batches(teacher: ImportTeacher):
    predicate = QuestionImportBatch.teacher_id == teacher.id
    if teacher.is_admin:
        predicate = or_(predicate, QuestionImportBatch.teacher_id.is_(None))
    return predicate


def check_batch_owner(db: Session, batch_id: uuid.UUID, teacher: ImportTeacher) -> None:
    found = db.scalar(select(QuestionImportBatch.id).where(
        QuestionImportBatch.id == batch_id, owned_batches(teacher)))
    if found is None:
        raise HTTPException(404, "导入批次不存在")


def check_origin(request: Request) -> None:
    ensure_auth_configuration()
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    origin = request.headers.get("origin")
    current_origin = f"{request.url.scheme}://{request.url.netloc}"
    if origin and origin not in {*get_settings().cors_origin_list, current_origin}:
        raise HTTPException(403, "请求来源不允许")
    if not origin and request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, "请求来源不允许")


class PrivateImportRoute(APIRoute):
    """Enforce login and batch ownership before any import route handler runs."""

    def get_route_handler(self):
        original = super().get_route_handler()

        async def secured(request: Request):
            ensure_auth_configuration()
            if not get_settings().question_import_auth_enabled:
                return await original(request)
            check_origin(request)
            with SessionLocal() as db:
                teacher = current_teacher(db, request)
                request.state.import_teacher = teacher
                raw_batch_id = request.path_params.get("batch_id")
                if raw_batch_id is not None:
                    try:
                        batch_id = uuid.UUID(str(raw_batch_id))
                    except ValueError:
                        return await original(request)
                    check_batch_owner(db, batch_id, teacher)
            return await original(request)

        return secured
