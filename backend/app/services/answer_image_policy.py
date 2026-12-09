"""The photo expires at its stored deadline or the current TTL, whichever is sooner."""
from datetime import timedelta

from sqlalchemy import func

from app.core.config import get_settings


def retention_window():
    return timedelta(days=get_settings().answer_card_retention_days)


def deadline(image):
    return min(image.retention_until, image.stored_at + retention_window())


def available(image, current):
    return image.purged_at is None and deadline(image) > current


def sql_deadline(model):
    return func.least(model.retention_until, model.stored_at + retention_window())
