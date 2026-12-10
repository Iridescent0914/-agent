"""Reserve shared database capacity before expensive password verification.

Reservation and failure events commit independently of the rejected business
transaction. Successful events commit with the new account/session instead.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import math
import uuid

from fastapi import HTTPException, Request
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models import AuthRateLimit, AuthSecurityEvent


def protection_now() -> datetime:
    return datetime.now(timezone.utc)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AuthTicket:
    action: str
    subject_key: str
    source_key: str
    pair_key: str | None = None


def audit(db: Session, ticket: AuthTicket, outcome: str, teacher_id: uuid.UUID | None = None):
    db.add(AuthSecurityEvent(action=ticket.action, outcome=outcome, teacher_id=teacher_id,
        subject_key=ticket.subject_key, source_key=ticket.source_key, occurred_at=protection_now()))


def reserve_attempt(request: Request, username: str, action: str) -> AuthTicket | None:
    settings = get_settings()
    if not settings.auth_rate_limit_enabled:
        return None  # Explicit isolated development/test bypass only.
    now = protection_now()
    # Never read a caller-supplied X-Forwarded-For here. Proxy trust belongs to deployment.
    source = digest("source:" + (request.client.host if request.client else "unknown"))
    subject = digest("username:" + username.strip().lower())
    credential_action = action in {"login", "admin_action", "password_change", "password_reset"}
    window = settings.auth_login_window_seconds if credential_action else settings.auth_registration_window_seconds
    start = datetime.fromtimestamp(math.floor(now.timestamp() / window) * window, timezone.utc)
    source_key = digest(f"{action}:source:{source}:{start.isoformat()}")
    pair_key = digest(f"{action}:pair:{source}:{subject}:{start.isoformat()}") if credential_action else None
    ticket = AuthTicket(action, subject, source, pair_key)
    limits = [(source_key, settings.auth_login_source_limit if credential_action else settings.auth_registration_source_limit)]
    if pair_key:
        limits.append((pair_key, settings.auth_login_pair_limit))
    blocked = False
    with SessionLocal.begin() as db:
        for key, limit in limits:
            statement = insert(AuthRateLimit).values(key=key, attempt_count=1,
                expires_at=start + timedelta(seconds=window * 2))
            count = db.scalar(statement.on_conflict_do_update(
                index_elements=[AuthRateLimit.key],
                set_={"attempt_count": AuthRateLimit.attempt_count + 1},
                where=AuthRateLimit.attempt_count <= limit,
            ).returning(AuthRateLimit.attempt_count))
            if count is None or count > limit:
                if count == limit + 1:
                    audit(db, ticket, "throttled")  # One event per blocked bucket/window, not per flood request.
                blocked = True
                break
    if blocked:
        retry = max(1, math.ceil((start + timedelta(seconds=window) - now).total_seconds()))
        raise HTTPException(429, f"尝试过于频繁，请在 {retry} 秒后重试", headers={"Retry-After": str(retry), "Cache-Control": "no-store"})
    return ticket


def record_failure(ticket: AuthTicket | None, outcome: str):
    if ticket:
        with SessionLocal.begin() as db:
            audit(db, ticket, outcome)


def record_success(db: Session, ticket: AuthTicket | None, teacher_id: uuid.UUID):
    if ticket:
        audit(db, ticket, "success", teacher_id)
        if ticket.pair_key:
            db.execute(delete(AuthRateLimit).where(AuthRateLimit.key == ticket.pair_key))


def purge_expired_limits() -> int:
    with SessionLocal.begin() as db:
        return db.execute(delete(AuthRateLimit).where(AuthRateLimit.expires_at <= protection_now())).rowcount
