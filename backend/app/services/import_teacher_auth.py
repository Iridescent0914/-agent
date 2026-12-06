"""Account and session checks for private question import batches."""

import hashlib
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, Request
from fastapi.routing import APIRoute
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models import ImportTeacher, ImportTeacherSession, QuestionImportBatch

COOKIE_NAME = "math_import_session"
SESSION_DAYS = 7
USERNAME_PATTERN = re.compile(r"^[a-z0-9_.-]{3,40}$")


def normalize_username(username: str) -> str:
    value = username.strip().lower()
    if not USERNAME_PATTERN.fullmatch(value):
        raise ValueError("账号须为 3–40 位英文字母、数字、点、下划线或短横线")
    return value


def hash_password(password: str) -> str:
    if len(password) < 12 or len(password) > 128:
        raise ValueError("密码长度须为 12–128 位")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1)
    return f"scrypt$16384$8$1${salt.hex()}${digest.hex()}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, n, r, p, salt, expected = encoded.split("$")
        if algorithm != "scrypt" or (int(n), int(r), int(p)) != (16384, 8, 1):
            return False
        actual = hashlib.scrypt(password.encode("utf-8"), salt=bytes.fromhex(salt),
                                n=int(n), r=int(r), p=int(p))
        return secrets.compare_digest(actual, bytes.fromhex(expected))
    except (ValueError, TypeError):
        return False


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def authenticate(db: Session, username: str, password: str) -> ImportTeacher | None:
    try:
        normalized = normalize_username(username)
    except ValueError:
        return None
    teacher = db.scalar(select(ImportTeacher).where(ImportTeacher.username == normalized))
    if teacher is None or not teacher.is_active or not verify_password(password, teacher.password_hash):
        return None
    return teacher


def register_teacher(db: Session, username: str, password: str) -> ImportTeacher:
    """Self-registration creates ordinary teachers only, never administrators."""
    username = normalize_username(username)
    if username == "admin":
        raise HTTPException(409, "该账号为管理员保留，请使用其他账号")
    teacher = ImportTeacher(username=username, password_hash=hash_password(password),
                            is_admin=False, is_active=True)
    try:
        with db.begin_nested():
            db.add(teacher)
            db.flush()
    except IntegrityError:
        # The database uniqueness constraint also handles simultaneous signups.
        if db.scalar(select(ImportTeacher.id).where(ImportTeacher.username == username)):
            raise HTTPException(409, "该账号已存在，请登录或使用其他账号") from None
        raise
    return teacher


def start_session(db: Session, teacher: ImportTeacher) -> str:
    token = secrets.token_urlsafe(32)
    db.add(ImportTeacherSession(token_hash=token_hash(token), teacher_id=teacher.id,
                                expires_at=datetime.now(timezone.utc) + timedelta(days=SESSION_DAYS)))
    db.flush()
    return token


def current_teacher(db: Session, request: Request) -> ImportTeacher:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        raise HTTPException(401, "请先登录导入账号")
    row = db.scalar(select(ImportTeacherSession).where(
        ImportTeacherSession.token_hash == token_hash(token),
        ImportTeacherSession.expires_at > datetime.now(timezone.utc)))
    teacher = db.get(ImportTeacher, row.teacher_id) if row else None
    if teacher is None or not teacher.is_active:
        raise HTTPException(401, "导入登录已失效，请重新登录")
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
