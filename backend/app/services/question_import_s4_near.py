"""Indexed, read-only catalog neighbours for teacher duplicate review."""

from __future__ import annotations

import re
import time
import uuid
from collections import Counter
from typing import Any

from sqlalchemy import Integer, String, column, func, literal_column, select, values
from sqlalchemy.orm import Session

from app.models import Question, QuestionImportItem
from app.services.question_fingerprint_v2 import (
    catalog_content_key, normalized_options, normalized_text,
)
from app.services.question_import import active_candidate
from app.services.question_import_s4_exact import _candidate_key, exact_catalog_matches


VERSION = "s4-near-v9"
RECALL_LIMIT = 32
DISPLAY_LIMIT = 6
NEAR_REVIEW_MIN_SIMILARITY = 0.30
COMPOSITE_CONTENT_MIN_SIMILARITY = 0.10
COMPOSITE_STRUCTURE_MIN_SIMILARITY = 0.65
_NUMBER = re.compile(r"(?<![A-Za-z0-9_])[-+]?\d+(?:\.\d+)?(?:\^[-+]?\d+)?")
_SUBQUESTION_NUMBER = re.compile(r"(?:^|[\s:：;；])\(\s*\d{1,2}\s*\)")
_MATH_PUNCTUATION = re.compile(r"[\s()\[\]{}（）【】、，。；;：:．.,$\\]")
_LATEX_COMMAND = re.compile(r"\\[A-Za-z]+\b")
_OPTION_START = re.compile(r"(?:^|\s)(?:\(\s*A\s*\)|A[.．、:：])(?=\s*\S)", re.IGNORECASE)
_SEARCH_EXPRESSION = literal_column("(questions.question_text || ' ' || coalesce(questions.options::text, ''))")


def _search_text(question_text: str, options: Any) -> str:
    stem = normalized_text(question_text, strip_question_number=True)
    choices = normalized_options(options) or []
    return " ".join([stem, *(" ".join(choice) for choice in choices)]).strip()


def _stem_text(question_text: str, options: Any) -> str:
    stem = normalized_text(question_text, strip_question_number=True)
    if normalized_options(options):
        embedded_options = _OPTION_START.search(stem)
        if embedded_options:
            stem = stem[:embedded_options.start()].strip()
    return stem


def _calculation_content(stem: str) -> str | None:
    """Keep operands and operators while removing shared exercise formatting."""
    content = re.sub(r"\\(?:dfrac|tfrac|frac)\b", "/", stem)
    content = re.sub(r"\\(?:times|cdot)\b", "×", content)
    content = re.sub(r"\\div\b", "÷", content)
    content = _LATEX_COMMAND.sub("", content)
    content = _MATH_PUNCTUATION.sub("", content)
    return content if len(content) >= 10 else None


def _has_subquestions(stem: str) -> bool:
    return len(_SUBQUESTION_NUMBER.findall(stem)) >= 2


def _shared_fourgram_similarity(left: str, right: str) -> float:
    """Multiset Dice score; shared punctuation alone cannot raise this score."""
    left_grams = Counter(left[index:index + 4] for index in range(len(left) - 3))
    right_grams = Counter(right[index:index + 4] for index in range(len(right) - 3))
    shared = sum((left_grams & right_grams).values())
    return 2 * shared / (sum(left_grams.values()) + sum(right_grams.values()))


def _shared_calculation_structure(left: str, right: str) -> float:
    left = re.sub(r"\d+", "#", left)
    right = re.sub(r"\d+", "#", right)
    return _shared_fourgram_similarity(left, right)


def _differences(candidate: dict[str, Any], question: Question,
                 candidate_key: dict[str, Any] | None,
                 formal_key: dict[str, Any] | None) -> tuple[list[str], str]:
    content = candidate.get("content") or {}
    left = normalized_text(content.get("question_text") or "", strip_question_number=True)
    right = normalized_text(question.question_text, strip_question_number=True)
    differences: list[str] = []
    if _NUMBER.findall(left) != _NUMBER.findall(right):
        differences.append("题干中的数字或指数不同")
    if left != right:
        differences.append("题干文字或公式不同")
    if normalized_options(content.get("options")) != normalized_options(question.options):
        differences.append("选项内容或顺序不同")

    if formal_key is None or candidate_key is None:
        extraction = candidate.get("extraction") or {}
        figure_expected = bool(extraction.get("diagram_clues")) or extraction.get("figure_status") in {"complete", "uncertain"}
        image_relation = ("均无题图" if not content.get("asset_ids") and not question.has_image
                          and not question.assets and not figure_expected else "无法可靠比对")
    elif bool(candidate_key["images"]) != bool(formal_key["images"]):
        image_relation = "一侧缺图"
    elif not candidate_key["images"]:
        image_relation = "均无题图"
    elif sorted(candidate_key["images"]) == sorted(formal_key["images"]):
        image_relation = "题图文件相同"
    else:
        image_relation = "题图文件不同"
    if image_relation not in {"均无题图", "题图文件相同"}:
        differences.append("题干文字相同，但题图文件不同，请人工核对是否为同一道题"
                           if left == right and image_relation == "题图文件不同"
                           else image_relation)
    return differences, image_relation


def catalog_near_matches(db: Session, batch_id: uuid.UUID) -> dict[str, Any]:
    """Use pg_trgm GiST KNN; scores are ranking hints, not duplicate decisions."""
    exact = exact_catalog_matches(db, batch_id)
    exact_by_item = {row["item_id"]: row for row in exact["results"]}
    items = {str(item.id): item for item in db.scalars(select(QuestionImportItem).where(
        QuestionImportItem.batch_id == batch_id
    )) if active_candidate(item) and not item.is_fake}
    started = time.perf_counter()
    results: list[dict[str, Any]] = []
    formal_keys: dict[uuid.UUID, dict[str, Any] | None] = {}
    for item_id, exact_row in exact_by_item.items():
        item = items[item_id]
        if exact_row["matches"]:
            results.append({"item_id": item_id, "revision": item.revision,
                            "near_matches": [], "query_ms": 0})
            continue
        payload = item.payload or {}
        content = payload.get("content") or {}
        query_text = _search_text(content.get("question_text") or "", content.get("options"))
        query_stem = _stem_text(content.get("question_text") or "", content.get("options"))
        query_calculation_content = _calculation_content(query_stem)
        query_has_subquestions = _has_subquestions(query_stem)
        candidate_key = _candidate_key(db, batch_id, item)
        if not query_text:
            results.append({"item_id": item_id, "revision": item.revision,
                            "near_matches": [], "query_ms": 0})
            continue
        exact_ids = {match["question_id"] for match in exact_row["matches"]}
        distance = _SEARCH_EXPRESSION.op("<->")(query_text)
        query_started = time.perf_counter()
        neighbors = db.execute(select(Question, distance).where(
            Question.archived_at.is_(None)
        ).order_by(distance).limit(RECALL_LIMIT)).all()
        stems = values(column("position", Integer), column("stem", String), name="formal_stems").data([
            (position, _stem_text(question.question_text, question.options))
            for position, (question, _) in enumerate(neighbors)
        ])
        stem_scores = dict(db.execute(select(
            stems.c.position, func.similarity(query_stem, stems.c.stem)
        )).all()) if neighbors and query_stem else {}
        query_ms = round((time.perf_counter() - query_started) * 1000, 2)
        matches: list[dict[str, Any]] = []
        for position, (question, trigram_distance) in enumerate(neighbors):
            if str(question.id) in exact_ids:
                continue
            raw_similarity = max(0.0, 1.0 - float(trigram_distance))
            stem_similarity = float(stem_scores.get(position, 0.0))
            if (raw_similarity < NEAR_REVIEW_MIN_SIMILARITY
                    or stem_similarity < NEAR_REVIEW_MIN_SIMILARITY):
                continue
            formal_stem = _stem_text(question.question_text, question.options)
            if query_calculation_content is not None and (query_has_subquestions or _has_subquestions(formal_stem)):
                formal_calculation_content = _calculation_content(formal_stem)
                if (formal_calculation_content is not None
                        and _shared_fourgram_similarity(query_calculation_content, formal_calculation_content)
                        < COMPOSITE_CONTENT_MIN_SIMILARITY
                        and _shared_calculation_structure(query_calculation_content, formal_calculation_content)
                        < COMPOSITE_STRUCTURE_MIN_SIMILARITY):
                    continue
            trigram_similarity = round(stem_similarity, 3)
            if question.id not in formal_keys:
                formal_keys[question.id] = catalog_content_key(
                    question.question_text, question.options, question.assets, has_image=question.has_image
                )
            formal_key = formal_keys[question.id]
            differences, image_relation = _differences(payload, question, candidate_key, formal_key)
            matches.append({
                "question_id": str(question.id),
                "original_qid": question.original_qid,
                "question_text": question.question_text,
                "options": question.options or [],
                "review_revision": question.review_revision,
                "trigram_similarity": trigram_similarity,
                "differences": differences,
                "image_relation": image_relation,
            })
        matches.sort(key=lambda row: (-row["trigram_similarity"], row["original_qid"]))
        results.append({"item_id": item_id, "revision": item.revision,
                        "near_matches": matches[:DISPLAY_LIMIT], "query_ms": query_ms})
    return {"version": VERSION, "exact_version": exact["version"], "batch_id": str(batch_id),
            "unindexed_catalog_count": exact["unindexed_catalog_count"],
            "exact_results": exact["results"], "results": results,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
            "recall_limit": RECALL_LIMIT,
            "near_review_min_similarity": NEAR_REVIEW_MIN_SIMILARITY,
            "calibrated": False}
