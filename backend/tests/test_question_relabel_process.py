"""Model requests must release capacity after a hard timeout."""

import time
from threading import BoundedSemaphore

from app.services import question_relabel


def _sleep_group(group, allowed):
    time.sleep(30)
    return {"suggestions": [], "missing": set(), "cost": 0.01,
            "error": None, "requested": True, "usage_unavailable": False,
            "failed_call_cost": None}


def _quick_group(group, allowed):
    return {"suggestions": [], "missing": set(), "cost": 0.01,
            "error": None, "requested": True, "usage_unavailable": False,
            "failed_call_cost": None}


def test_model_group_process_returns_result_and_releases_slot(monkeypatch):
    monkeypatch.setattr(question_relabel, "RELABEL_MAX_MODEL_THREADS", BoundedSemaphore(1))
    assert question_relabel.RELABEL_MAX_MODEL_THREADS.acquire(blocking=False)
    future = question_relabel._start_model_group([], {}, worker=_quick_group)
    assert future.result(timeout=10)["cost"] == 0.01
    assert not future.process.is_alive()
    assert question_relabel.RELABEL_MAX_MODEL_THREADS.acquire(blocking=False)
    question_relabel.RELABEL_MAX_MODEL_THREADS.release()


def test_model_group_process_can_be_stopped_and_releases_slot(monkeypatch):
    monkeypatch.setattr(question_relabel, "RELABEL_MAX_MODEL_THREADS", BoundedSemaphore(1))
    assert question_relabel.RELABEL_MAX_MODEL_THREADS.acquire(blocking=False)
    future = question_relabel._start_model_group([], {}, worker=_sleep_group)
    try:
        future.stop()
        outcome = future.result(timeout=10)
        assert outcome["requested"] is True
        assert outcome["cost"] is None
        assert not future.process.is_alive()
        assert question_relabel.RELABEL_MAX_MODEL_THREADS.acquire(blocking=False)
        question_relabel.RELABEL_MAX_MODEL_THREADS.release()
    finally:
        future.stop()
