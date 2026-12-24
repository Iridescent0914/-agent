"""Login for teachers who manage private import batches."""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.models import ImportTeacherSession, ImportTeacher, PasswordResetGrant
from app.services.business_audit import record
from app.services.registration_policy import validate_registration_password
from app.services import auth_protection
from app.services.import_teacher_auth import (
    COOKIE_NAME, authenticate, check_origin, current_teacher, ensure_auth_configuration,
    normalize_username, record_session_activity, register_teacher, start_session,
    teacher_session_response, token_hash,
)
from app.services import import_teacher_auth as auth

router = APIRouter(prefix="/import-auth", tags=["import-auth"])


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=128)


class RegisterIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=3, max_length=40)
    password: str = Field(min_length=15, max_length=128)
    invite_code: str | None = Field(default=None, max_length=128)

    @field_validator("username")
    @classmethod
    def valid_username(cls, value: str) -> str:
        return normalize_username(value)


def _development_response() -> dict | None:
    settings = get_settings()
    ensure_auth_configuration()
    if settings.app_env in {"development", "test"} and not (
        settings.teaching_auth_enabled or settings.question_import_auth_enabled
    ):
        return {"id": "development", "username": "开发测试", "is_admin": True, "auth_enabled": False}
    return None


def create_session_response(db: Session, teacher, response: Response) -> dict:
    token = start_session(db, teacher)
    session = db.get(ImportTeacherSession, token_hash(token))
    response.headers["Cache-Control"] = "no-store"
    response.set_cookie(
        auth.session_cookie_name(), token, max_age=get_settings().auth_session_lifetime_seconds,
        httponly=True, secure=get_settings().question_import_secure_cookies,
        samesite="strict", path=auth.session_cookie_path(),
    )
    return teacher_session_response(teacher, session)


@router.post("/register", status_code=201)
def register(payload: RegisterIn, request: Request, response: Response, db: Session = Depends(get_db)):
    check_origin(request)
    ticket = auth_protection.reserve_attempt(request, payload.username, "register")
    try:
        teacher = register_teacher(db, payload.username, payload.password, payload.invite_code)
        result = create_session_response(db, teacher, response)
        auth_protection.record_success(db, ticket, teacher.id)
        # Yield dependencies may commit after ASGI has already sent the cookie.
        # Account, invitation, audit and session must be visible before success.
        db.commit()
        return result
    except HTTPException as exc:
        auth_protection.record_failure(ticket, "duplicate" if exc.status_code == 409 else "denied")
        raise


@router.post("/login")
def login(payload: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)):
    check_origin(request)
    ticket = auth_protection.reserve_attempt(request, payload.username, "login")
    teacher = authenticate(db, payload.username, payload.password)
    if teacher is None:
        auth_protection.record_failure(ticket, "invalid_credentials")
        raise HTTPException(401, "账号或密码错误")
    result = create_session_response(db, teacher, response)
    auth_protection.record_success(db, ticket, teacher.id)
    db.commit()
    return result


@router.get("/registration-policy")
def registration_policy(response: Response):
    ensure_auth_configuration()
    response.headers["Cache-Control"] = "no-store"
    mode = get_settings().auth_registration_mode
    return {"registration_enabled": mode != "closed", "invite_required": mode == "invite",
            "password_min_length": 15, "password_max_length": 128}


@router.get("/me")
def me(request: Request, response: Response, db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    development = _development_response()
    if development is not None:
        return development
    teacher = current_teacher(db, request)
    return teacher_session_response(teacher, request.state.auth_session)


@router.post("/activity")
def activity(request: Request, response: Response, db: Session = Depends(get_db)):
    check_origin(request)
    response.headers["Cache-Control"] = "no-store"
    development = _development_response()
    if development is not None:
        return development
    teacher = record_session_activity(db, request)
    result = teacher_session_response(teacher, request.state.auth_session)
    db.commit()
    return result


@router.post("/logout", status_code=204)
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    check_origin(request)
    response.headers["Cache-Control"] = "no-store"
    token = request.cookies.get(auth.session_cookie_name())
    if token:
        try:
            teacher = current_teacher(db, request)
            record(db, teacher, "logout", "teacher", teacher.id)
        except HTTPException:
            pass
        db.execute(delete(ImportTeacherSession).where(ImportTeacherSession.token_hash == token_hash(token)))
    db.commit()
    response.delete_cookie(auth.session_cookie_name(), path=auth.session_cookie_path())


class ChangePasswordIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=15, max_length=128)


class ResetPasswordIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=3, max_length=40)
    reset_code: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=15, max_length=128)


def password_updated(db, teacher, new_password):
    validate_registration_password(new_password, teacher.username)
    if auth.verify_password(new_password, teacher.password_hash):
        raise HTTPException(422, "新密码不能与原密码相同")
    teacher.password_hash = auth.hash_password(new_password)
    teacher.password_reset_required = False
    from app.api.routes.admin_accounts import revoke
    revoke(db, teacher)


@router.post("/change-password", status_code=204)
def change_password(payload: ChangePasswordIn, request: Request, response: Response, db: Session = Depends(get_db)):
    check_origin(request)
    current = current_teacher(db, request)
    ticket = auth_protection.reserve_attempt(request, current.username, "password_change")
    teacher = db.scalar(select(ImportTeacher).where(ImportTeacher.id == current.id).with_for_update()
        .execution_options(populate_existing=True))
    # Recheck after the account lock: an admin may have revoked this cookie.
    current_teacher(db, request)
    if not auth.verify_password(payload.current_password, teacher.password_hash):
        auth_protection.record_failure(ticket, "invalid_credentials")
        raise HTTPException(403, "当前密码不正确")
    password_updated(db, teacher, payload.new_password)
    record(db, teacher, "password_change", "teacher", teacher.id)
    auth_protection.record_success(db, ticket, teacher.id)
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    response.delete_cookie(auth.session_cookie_name(), path=auth.session_cookie_path())


@router.post("/reset-password", status_code=204)
def reset_password(payload: ResetPasswordIn, request: Request, response: Response, db: Session = Depends(get_db)):
    check_origin(request)
    ticket = auth_protection.reserve_attempt(request, payload.username, "password_reset")
    try:
        username = auth.normalize_username(payload.username)
    except ValueError:
        username = ""
    teacher = db.scalar(select(ImportTeacher).where(ImportTeacher.username == username).with_for_update())
    grant = db.scalar(select(PasswordResetGrant).where(PasswordResetGrant.code_hash == token_hash(payload.reset_code.strip()),
        PasswordResetGrant.teacher_id == teacher.id).with_for_update()) if teacher else None
    if not teacher or not teacher.is_active or not grant or grant.used_at or grant.revoked_at or (
        grant.expires_at <= auth.session_now() or grant.auth_version != teacher.auth_version):
        auth_protection.record_failure(ticket, "denied")
        raise HTTPException(403, "重置码无效、已使用或已过期；请先核对输入，若已失效请联系管理员获取新重置码")
    grant.used_at = auth.session_now()
    db.flush()
    password_updated(db, teacher, payload.new_password)
    record(db, teacher, "password_reset", "teacher", teacher.id)
    auth_protection.record_success(db, ticket, teacher.id)
    db.commit()
    response.headers["Cache-Control"] = "no-store"
