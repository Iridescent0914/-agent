"""Login for teachers who manage private import batches."""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.models import ImportTeacherSession
from app.services import auth_protection
from app.services.import_teacher_auth import (
    COOKIE_NAME, authenticate, check_origin, current_teacher, ensure_auth_configuration,
    normalize_username, record_session_activity, register_teacher, start_session,
    teacher_session_response, token_hash,
)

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
        COOKIE_NAME, token, max_age=get_settings().auth_session_lifetime_seconds,
        httponly=True, secure=get_settings().question_import_secure_cookies,
        samesite="strict", path="/api/v1",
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
    token = request.cookies.get(COOKIE_NAME)
    if token:
        db.execute(delete(ImportTeacherSession).where(ImportTeacherSession.token_hash == token_hash(token)))
    db.commit()
    response.delete_cookie(COOKIE_NAME, path="/api/v1")
