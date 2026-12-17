"""Only authorized automatic jobs retry; every real retry uses normal admission."""
from datetime import datetime, timedelta, timezone

from app.core.config import get_settings

TRANSIENT = {"MODEL_TIMEOUT", "MODEL_RATE_LIMITED", "MODEL_PROVIDER_FAILED", "MODEL_SCHEMA_INVALID"}


def retrying(task):
    return task.status in {"queued", "running"} and task.attempt_count > 0 and any(
        event.get("action") == "automatic_retry" for event in task.action_history or [])


def schedule_retry(task, error, usage, *, authorized):
    # A timeout with unknown billing is deliberately NOT automatically repeated.
    if not authorized or error not in TRANSIENT or not usage or usage.get("synthetic") is not False:
        return False
    if usage.get("usage_status") != "known" or usage.get("cost_cny") is None:
        task.error_code = "MODEL_USAGE_UNKNOWN"
        task.action_history = [*(task.action_history or []), {
            "action": "automatic_retry_paused", "at": datetime.now(timezone.utc).isoformat(),
            "original_error_code": error, "reason": "MODEL_USAGE_UNKNOWN", "attempt_count": task.attempt_count,
        }]
        return False
    maximum = min(3, get_settings().stage6_max_attempts, getattr(task, "max_attempts", 3))
    if task.attempt_count >= maximum:
        return False
    current = datetime.now(timezone.utc)
    delay = (5 if task.attempt_count == 1 else 15) + task.id.int % 4
    task.next_attempt_at = current + timedelta(seconds=delay)
    task.status = "queued"
    if hasattr(task, "completed_at"):
        task.completed_at = None
    task.action_history = [*(task.action_history or []), {
        "action": "automatic_retry", "at": current.isoformat(), "error_code": error,
        "attempt_count": task.attempt_count, "next_attempt_at": task.next_attempt_at.isoformat(),
    }]
    return True
