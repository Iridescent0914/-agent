"""Shared admission rules for durable import automation and manual requests."""
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import or_

_authorized_batch = ContextVar("authorized_import_automation", default=None)
ACTIVE = {"queued", "running"}


@contextmanager
def automation_authorization(batch_id):
    token = _authorized_batch.set(batch_id)
    try:
        yield
    finally:
        _authorized_batch.reset(token)


def internally_authorized():
    return _authorized_batch.get() is not None


def automation_runnable():
    from app.models import QuestionImportBatch
    status = QuestionImportBatch.checkpoint["automation"]["status"].astext
    return or_(status.is_(None), status.in_((*ACTIVE, "ready_for_confirmation")))


def require_manual_access(batch):
    from app.services.question_import import ImportProblem
    if ((batch.checkpoint or {}).get("automation") or {}).get("status") in ACTIVE:
        raise ImportProblem("AUTOMATION_RUNNING", "自动流程正在处理，请先暂停后再进行手动操作", 409)


def usable_answer(payload):
    return any(isinstance(answer, dict) and isinstance(answer.get("text"), str)
               and answer["text"].strip() for answer in payload.get("answers") or [])


def call_counts(batch):
    checkpoint = batch.checkpoint or {}
    s3 = checkpoint.get("s3") or {}
    global_tasks = [*(s3.get("global_dedupe_history") or []), s3.get("global_dedupe") or {}]
    state = checkpoint.get("automation") or {}
    return {
        "extraction": int((checkpoint.get("s2") or {}).get("calls") or 0)
                      + sum(str(key).startswith("extraction:") for key in state.get("unknown_attempts") or []),
        "dedupe": sum(int(row.get("calls", bool(row.get("reserved_cny") or row.get("estimated_cny"))))
                      for row in global_tasks),
        "answers": int((s3.get("answer_generation") or {}).get("calls") or 0),
        "answer_matching": int((s3.get("answer_model_matching") or {}).get("calls") or 0),
        "answer_extraction": int((s3.get("separate_answers") or {}).get("calls") or 0),
        "labels": int((s3.get("labels") or {}).get("calls") or 0),
    }


def stage_call_limit(batch, step):
    from app.core.config import get_settings
    state = (batch.checkpoint or {}).get("automation") or {}
    if not state:
        return 10**9
    maximum = int(state.get("max_calls") or get_settings().question_import_s2_max_calls)
    return max(0, maximum - sum(value for key, value in call_counts(batch).items() if key != step))
