"""Account actions require current admin password and serialize last-admin checks."""
from datetime import timedelta
import secrets
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.api.routes.admin_invitations import administrator
from app.core.database import get_db
from app.models import ImportTeacher, ImportTeacherSession, PasswordResetGrant
from app.services import import_teacher_auth as auth, auth_protection
from app.services.business_audit import record

router = APIRouter(prefix="/admin/accounts", tags=["admin-accounts"])


class ActionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str = Field(min_length=1, max_length=128)
    reason: str = Field(min_length=2, max_length=200)


def revoke(db, target):
    target.auth_version += 1
    db.execute(delete(ImportTeacherSession).where(ImportTeacherSession.teacher_id == target.id))
    db.execute(update(PasswordResetGrant).where(PasswordResetGrant.teacher_id == target.id,
        PasswordResetGrant.used_at.is_(None), PasswordResetGrant.revoked_at.is_(None)).values(revoked_at=auth.session_now()))


@router.post("/{teacher_id}/{action}")
def account_action(teacher_id: UUID, action: str, payload: ActionIn, request: Request, response: Response,
                   admin: ImportTeacher = Depends(administrator), db: Session = Depends(get_db)):
    if action not in {"enable", "disable", "revoke-sessions", "reset-password", "grant-admin", "revoke-admin"}:
        raise HTTPException(404, "账号操作不存在")
    reason = payload.reason.strip()
    if len(reason) < 2:
        raise HTTPException(422, "请填写至少两个字的操作原因")
    ticket = auth_protection.reserve_attempt(request, admin.username, "admin_action")
    db.execute(select(func.pg_advisory_xact_lock(70072026)))
    rows = list(db.scalars(select(ImportTeacher).where(ImportTeacher.id.in_([admin.id, teacher_id]))
        .order_by(ImportTeacher.id).with_for_update().execution_options(populate_existing=True)))
    actor = next((row for row in rows if row.id == admin.id), None)
    target = next((row for row in rows if row.id == teacher_id), None)
    session = db.scalar(select(ImportTeacherSession).where(
        ImportTeacherSession.token_hash == request.state.auth_session.token_hash,
        *auth._valid_session_conditions(auth.session_now())).execution_options(populate_existing=True))
    if not actor or not actor.is_active or not actor.is_admin or not session or session.auth_version != actor.auth_version:
        raise HTTPException(401, "管理会话已失效，请重新登录")
    if not auth.verify_password(payload.password, actor.password_hash):
        auth_protection.record_failure(ticket, "invalid_credentials")
        raise HTTPException(403, "管理员密码不正确")
    if target is None:
        raise HTTPException(404, "账号不存在")
    if action == "reset-password" and target.id == actor.id:
        raise HTTPException(409, "请通过个人账号的修改密码入口更新自己的密码")
    removes_admin = target.is_active and target.is_admin and not target.password_reset_required and action in {"disable", "revoke-admin"}
    if removes_admin and db.scalar(select(func.count()).select_from(ImportTeacher).where(
        ImportTeacher.is_active.is_(True), ImportTeacher.is_admin.is_(True), ImportTeacher.password_reset_required.is_(False))) <= 1:
        raise HTTPException(409, "必须保留至少一个启用的管理员")
    if action == "reset-password" and not target.is_active:
        raise HTTPException(409, "请先启用账号，再生成重置码")
    code = None
    revoke(db, target)
    if action == "enable":
        target.is_active = True
    else:
        if action == "disable": target.is_active = False
        if action == "grant-admin": target.is_admin = True
        if action == "revoke-admin": target.is_admin = False
        if action == "reset-password":
            code = secrets.token_urlsafe(32)
            target.password_reset_required = True
            db.add(PasswordResetGrant(teacher_id=target.id, created_by=actor.id, code_hash=auth.token_hash(code),
                auth_version=target.auth_version, expires_at=auth.session_now() + timedelta(hours=1)))
    record(db, actor, "account_" + action.replace("-", "_"), "teacher", target.id, reason=reason, secret=payload.password)
    auth_protection.record_success(db, ticket, actor.id)
    result = {"id": str(target.id), "is_active": target.is_active, "is_admin": target.is_admin,
        "password_reset_required": target.password_reset_required, "self_revoked": target.id == actor.id}
    if code:
        result.update(reset_code=code, expires_in_seconds=3600)
    response.headers["Cache-Control"] = "no-store"
    if result["self_revoked"]:
        response.delete_cookie(auth.session_cookie_name(), path=auth.session_cookie_path())
    db.commit()
    return result
