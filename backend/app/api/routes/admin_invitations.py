"""A small administrator entry for one-use invitations; no cross-teacher writes."""
from datetime import timedelta
import secrets
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models import ImportTeacher, RegistrationInvite
from app.services import import_teacher_auth as auth
from app.services.auth_protection import AuthTicket, audit, digest
from app.services.import_teacher_auth import check_origin, current_teacher, token_hash

router = APIRouter(prefix="/admin/invitations", tags=["admin-invitations"])


def administrator(request: Request, db: Session = Depends(get_db)) -> ImportTeacher:
    check_origin(request)
    teacher = current_teacher(db, request)
    if not teacher.is_admin:
        raise HTTPException(403, "此操作需要管理员权限")
    request.state.admin_teacher = teacher
    return teacher


class InviteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(default="", max_length=80)
    lifetime_hours: int = Field(default=72, ge=1, le=168)


def view(invite: RegistrationInvite) -> dict:
    status = "revoked" if invite.revoked_at else "used" if invite.used_at else "expired" if invite.expires_at <= auth.session_now() else "active"
    return {"id": str(invite.id), "label": invite.label, "created_at": invite.created_at,
            "expires_at": invite.expires_at, "used_at": invite.used_at,
            "revoked_at": invite.revoked_at, "status": status}


def invite_audit(db: Session, request: Request, admin: ImportTeacher, action: str):
    ticket = AuthTicket(action, digest("username:" + admin.username),
        digest("source:" + (request.client.host if request.client else "unknown")))
    audit(db, ticket, "success", admin.id)


@router.get("")
def list_invitations(response: Response, admin: ImportTeacher = Depends(administrator), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return [view(row) for row in db.scalars(select(RegistrationInvite).order_by(
        RegistrationInvite.created_at.desc(), RegistrationInvite.id).limit(100))]


@router.post("", status_code=201)
def create_invitation(payload: InviteIn, request: Request, response: Response,
                      admin: ImportTeacher = Depends(administrator), db: Session = Depends(get_db)):
    code = secrets.token_urlsafe(24)
    invite = RegistrationInvite(code_hash=token_hash(code), label=payload.label.strip(),
        created_by=admin.id, expires_at=auth.session_now() + timedelta(hours=payload.lifetime_hours))
    db.add(invite)
    db.flush()
    invite_audit(db, request, admin, "invite_create")
    response.headers["Cache-Control"] = "no-store"
    result = {**view(invite), "code": code}
    db.commit()
    return result


@router.post("/{invitation_id}/revoke")
def revoke_invitation(invitation_id: UUID, request: Request, response: Response,
                      admin: ImportTeacher = Depends(administrator), db: Session = Depends(get_db)):
    invite = db.scalar(select(RegistrationInvite).where(RegistrationInvite.id == invitation_id).with_for_update())
    if invite is None:
        raise HTTPException(404, "邀请码记录不存在")
    if invite.used_at is not None:
        raise HTTPException(409, "邀请码已使用，撤销邀请码不会停用已注册账号")
    if invite.revoked_at is None:
        invite.revoked_at = auth.session_now()
        invite_audit(db, request, admin, "invite_revoke")
    response.headers["Cache-Control"] = "no-store"
    result = view(invite)
    db.commit()
    return result
