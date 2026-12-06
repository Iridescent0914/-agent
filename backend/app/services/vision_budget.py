"""Database-wide cumulative real-vision gate, independent of text/import budgets."""
from decimal import Decimal

from sqlalchemy import select, text

from app.core.config import get_settings
from app.models import AnswerIdentityCall, AnswerUploadImage, VisionPageCall, VisionPageTask
from app.services.assessment import now


def budget_state(db, *, lock=False):
    if lock:
        db.execute(text("SELECT pg_advisory_xact_lock(60063026)"))
    db.flush()
    # Select accounting scalars only: this global summary must not populate an
    # authorized request's identity map with another teacher's private objects.
    rows = db.execute(select(VisionPageCall.usage, VisionPageCall.completed_at, VisionPageCall.started_at,
        VisionPageCall.status.label("call_status"), VisionPageTask.status.label("task_status"), VisionPageTask.lease_until).join(
        VisionPageTask, VisionPageCall.task_id == VisionPageTask.id
    ).where(VisionPageTask.provider == "bailian").execution_options(populate_existing=True, teaching_system_budget=True)).all()
    # Identification and answer extraction spend from the same real-vision cap.
    # Both queues reserve under the advisory lock above before doing HTTP.
    identity_rows = db.execute(select(AnswerIdentityCall.usage, AnswerIdentityCall.completed_at, AnswerIdentityCall.started_at,
        AnswerIdentityCall.status.label("call_status"), AnswerUploadImage.status.label("task_status"), AnswerUploadImage.lease_until).join(
        AnswerUploadImage, AnswerIdentityCall.image_id == AnswerUploadImage.id
    ).where(AnswerIdentityCall.provider == "bailian").execution_options(populate_existing=True, teaching_system_budget=True)).all()
    rows = [*rows, *identity_rows]
    cost, reserved, unknown, latest_unknown_at = Decimal(0), Decimal(0), 0, None
    for row in rows:
        usage = row.usage
        if usage.get("usage_bound_exceeded"):
            unknown += 1
            timestamp = row.completed_at or row.started_at
            if timestamp and (latest_unknown_at is None or timestamp > latest_unknown_at):
                latest_unknown_at = timestamp
        if usage.get("usage_status") == "known" and usage.get("cost_cny") is not None:
            cost += Decimal(str(usage["cost_cny"]))
        elif (usage.get("usage_status") == "reserved" and row.call_status == "running"
              and row.task_status == "running" and row.lease_until and row.lease_until > now()):
            reserved += Decimal(str(usage["reserved_cost_cny"]))
        else:
            unknown += 1
            timestamp = row.completed_at or row.started_at
            if timestamp and (latest_unknown_at is None or timestamp > latest_unknown_at):
                latest_unknown_at = timestamp
    settings = get_settings()
    return {"scope": "database_cumulative_page_vision", "calls": len(rows), "unknown_calls": unknown,
            "latest_unknown_at": latest_unknown_at,
            "estimated_cost_cny": float(cost), "reserved_cost_cny": float(reserved),
            "max_calls": settings.stage6_vision_max_calls, "max_budget_cny": settings.stage6_vision_max_budget_cny}
