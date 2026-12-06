"""Login for teachers who manage private import batches."""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.models import ImportTeacherSession
from app.services.import_teacher_auth import (
    COOKIE_NAME, SESSION_DAYS, authenticate, check_origin, current_teacher,
    normalize_username, register_teacher, start_session, token_hash,
)

router = APIRouter(prefix="/import-auth", tags=["import-auth"])


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=128)


class RegisterIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=3, max_length=40)
    password: str = Field(min_length=12, max_length=128)

    @field_validator("username")
    @classmethod
    def valid_username(cls, value: str) -> str:
        return normalize_username(value)


def _public_teacher(teacher) -> dict:
    return {"id": str(teacher.id), "username": teacher.username, "is_admin": teacher.is_admin}


def create_session_response(db: Session, teacher, response: Response) -> dict:
    token = start_session(db, teacher)
    response.set_cookie(
        COOKIE_NAME, token, max_age=SESSION_DAYS * 86400,
        httponly=True, secure=get_settings().question_import_secure_cookies,
        samesite="strict", path="/api/v1",
    )
    return _public_teacher(teacher)


@router.post("/register", status_code=201)
def register(payload: RegisterIn, request: Request, response: Response, db: Session = Depends(get_db)):
    check_origin(request)
    teacher = register_teacher(db, payload.username, payload.password)
    return create_session_response(db, teacher, response)


@router.post("/login")
def login(payload: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)):
    check_origin(request)
    teacher = authenticate(db, payload.username, payload.password)
    if teacher is None:
        raise HTTPException(401, "账号或密码错误")
    return create_session_response(db, teacher, response)


@router.get("/me")
def me(request: Request, db: Session = Depends(get_db)):
    return _public_teacher(current_teacher(db, request))


@router.post("/logout", status_code=204)
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    check_origin(request)
    token = request.cookies.get(COOKIE_NAME)
    if token:
        db.execute(delete(ImportTeacherSession).where(ImportTeacherSession.token_hash == token_hash(token)))
    response.delete_cookie(COOKIE_NAME, path="/api/v1")
