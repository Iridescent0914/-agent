"""Shared, restart-safe checkpoint for periodic system maintenance."""
from datetime import datetime

from sqlalchemy import DateTime, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class MaintenanceJob(Base):
    __tablename__ = "maintenance_jobs"

    name: Mapped[str] = mapped_column(String(80), primary_key=True)
    policy: Mapped[dict] = mapped_column(JSONB, default=dict)
    next_run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_result: Mapped[dict] = mapped_column(JSONB, default=dict)
