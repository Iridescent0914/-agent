"""Teaching login reuses the import account/session contract without changing it."""
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.models import ImportTeacherSession
from app.api.routes.import_auth import LoginIn, RegisterIn, create_session_response
from app.services.import_teacher_auth import (
    COOKIE_NAME, authenticate, check_origin, current_teacher, register_teacher, token_hash,
)

router = APIRouter(prefix="/teaching-auth", tags=["teaching-auth"])


def public_teacher(teacher):
    return {"id": str(teacher.id), "username": teacher.username, "is_admin": teacher.is_admin}


@router.get("/me")
def me(request: Request, db: Session = Depends(get_db)):
    if not get_settings().teaching_auth_enabled and get_settings().app_env in {"development", "test"}:
        return {"id": "development", "username": "开发测试", "is_admin": True, "auth_enabled": False}
    try:
        return {**public_teacher(current_teacher(db, request)), "auth_enabled": True}
    except HTTPException as exc:
        if exc.status_code == 401:
            raise HTTPException(401, "请先登录教学账号") from None
        raise


@router.post("/login")
def login(payload: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)):
    check_origin(request)
    teacher = authenticate(db, payload.username, payload.password)
    if teacher is None:
        raise HTTPException(401, "账号或密码错误")
    return {**create_session_response(db, teacher, response), "auth_enabled": True}


@router.post("/register", status_code=201)
def register(payload: RegisterIn, request: Request, response: Response, db: Session = Depends(get_db)):
    check_origin(request)
    teacher = register_teacher(db, payload.username, payload.password)
    return {**create_session_response(db, teacher, response), "auth_enabled": True}


@router.post("/logout", status_code=204)
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    check_origin(request)
    token = request.cookies.get(COOKIE_NAME)
    if token:
        db.execute(delete(ImportTeacherSession).where(ImportTeacherSession.token_hash == token_hash(token)))
    response.delete_cookie(COOKIE_NAME, path="/api/v1")
