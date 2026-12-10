"""Teacher-confirmed answer slots for an import candidate."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from app.services.answer_units import _expected_coordinates, _prefix_subquestion_markers


def _content_signature(payload: dict[str, Any]) -> str:
    content = payload.get("content") or {}
    tags = payload.get("tags") or {}
    value = {"question_text": content.get("question_text"),
             "question_type": tags.get("question_type")}
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def answer_structure(payload: dict[str, Any], *, grouped_answer: bool | None = None) -> dict[str, Any]:
    content = payload.get("content") or {}
    tags = payload.get("tags") or {}
    question_text = content.get("question_text") or ""
    question_type = tags.get("question_type") or "unknown"
    if grouped_answer is None:
        draft = payload.get("answer_review_draft") or []
        selected = next((row for row in payload.get("answers") or []
                         if isinstance(row, dict) and row.get("answer_id") == payload.get("selected_answer_id")), None)
        grouped_answer = len(draft) > 1 or (question_type == "choice" and selected is not None
                                           and len(_prefix_subquestion_markers(selected.get("text") or "")) > 1)
    automatic = _expected_coordinates(question_type, question_text, grouped_answer=grouped_answer)
    saved = payload.get("answer_structure_confirmation")
    current = (isinstance(saved, dict) and saved.get("content_signature") == _content_signature(payload))
    confirmed = saved.get("coordinates") if current else None
    return {
        "source": "teacher_confirmed" if confirmed else "automatic",
        "automatic": [{"subquestion_no": sub, "blank_no": blank} for sub, blank in automatic],
        "effective": confirmed if confirmed else
            [{"subquestion_no": sub, "blank_no": blank} for sub, blank in automatic],
        "confirmation_stale": bool(saved) and not current,
        "confirmed_at": saved.get("confirmed_at") if current else None,
    }
