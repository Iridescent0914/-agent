from __future__ import annotations

from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from fastapi import Request, HTTPException

from app.core.config import get_settings


class Base(DeclarativeBase):
    pass


settings = get_settings()
engine = create_engine(settings.database_url, pool_pre_ping=True)
if settings.app_env == "production":
    from app.core.database_permissions import protect_runtime_engine
    protect_runtime_engine(engine)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def verify_runtime_database() -> None:
    with engine.connect():
        pass  # Production pool connection hook checks effective privileges.


def get_db(request: Request) -> Generator[Session, None, None]:
    session = SessionLocal()
    session.info["audit_request"] = request
    try:
        yield session
        session.commit()
    except Exception as exc:
        session.rollback()
        if not isinstance(exc, HTTPException):
            from app.services.business_audit import record_failure
            record_failure(request, outcome="transaction_failed")
            request.state.audit_db_failed = True
        raise
    finally:
        session.close()
