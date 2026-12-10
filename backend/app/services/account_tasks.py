"""Paused owners do not receive new work; already dispatched output is retained."""
from sqlalchemy import exists, or_, select
from app.models import ImportTeacher


def active_owner(column):
    t = ImportTeacher.__table__
    return or_(column.is_(None), exists(select(t.c.id).where(t.c.id == column,
        t.c.is_active.is_(True), t.c.password_reset_required.is_(False))))
