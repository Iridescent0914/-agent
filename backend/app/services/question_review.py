from __future__ import annotations

import logging
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Question
from app.services.assets import question_asset_exists
from app.schemas.questions import (
    QuestionAnswerItemDraftInput, QuestionAnswerItemInput, QuestionReviewRequest, QuestionWithdrawRequest,
)
from app.services.grading.engine import grade_answer
from app.services.grading.normalize import EXACT_ANSWER_MAX_LENGTH
from app.services.grading.numeric import NumericComplexityError, NumericParseError, parse_numeric
from app.services.literacy_catalog import normalize_literacy_label
from app.services.question_pool_quality import pool_answer_issues
from app.services.question_exact_duplicates import find_exact_duplicate, lock_question_catalog
from app.services.question_fingerprint_v2 import catalog_content_key
from app.services.profile_evidence import PROFILE_QUESTION_TYPES


class QuestionReviewConflict(RuntimeError):
    pass


class QuestionReviewValidation(ValueError):
    pass


logger = logging.getLogger(__name__)


_CHOICE_RE = re.compile(r"^[A-H]$")
_NUMERIC_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$")

_POOL_ANSWER_ISSUE_MESSAGES = {
    "invalid_answer_structure": "答案项结构不完整，请重新核对",
    "missing_answer_units": "请填写每个答案项的标准答案",
    "non_automatic_answer_units": "当前判分方式不能自动判分，请更换判分方式",
    "image_in_structured_answer": "答案中仍含图片引用，请改为文字、数值或公式",
    "placeholder_in_answer": "答案中仍含待补充内容，请核对标准答案",
}


def _self_grade_failure_messages(answer: dict[str, Any], rules: dict[str, Any]) -> list[str]:
    result = grade_answer(answer, answer, {
        "answer_match_type": "group", "answer_normalization_rule": rules,
    }, response_status="answered")
    items_by_id = {
        item["item_id"]: (index, item)
        for index, item in enumerate(answer["items"], start=1)
    }
    failures = [row for row in result.item_results if row["is_correct"] is not True]
    if not failures:
        logger.error("Answer self-grade failed without item details: reason=%s", result.reason_code)
        return ["判分校验异常，请稍后重试；若仍无法通过，可选择仅题目入库"]

    messages = []
    for row in failures:
        index, item = items_by_id.get(row["item_id"], (None, None))
        label = f"答案项 {index}" if index is not None else "答案项"
        reason = row["reason_code"]
        if item is not None and item["answer_match_type"] == "numeric":
            try:
                parse_numeric(item["answer"], rules)
            except NumericComplexityError:
                messages.append(f"{label}：数值超过当前判分器的计算范围；请缩短答案或改用精确文字判分")
                continue
            except NumericParseError:
                if len(item["answer"]) > 128:
                    messages.append(f"{label}：数值答案超过 128 个字符，当前数值判分无法解析；请缩短答案或改用精确文字判分")
                else:
                    messages.append(f"{label}：数值答案无法解析；请核对答案或改用精确文字判分")
                continue
        logger.error("Answer self-grade inconsistency: item_id=%s, match_type=%s, reason=%s",
                     row["item_id"], item["answer_match_type"] if item else None, reason)
        messages.append(f"{label}：判分校验异常，请稍后重试；若仍无法通过，可选择仅题目入库")
    return messages


def validate_review_items(
    question_type: str, items: list[dict[str, Any]], *,
    final_answer_only: bool = False, allow_incomplete: bool = False,
) -> None:
    if question_type not in {
        "choice", "fill_blank", "true_false", "calculation", "solution"
    }:
        raise QuestionReviewValidation("当前题型不支持结构化答案审核")
    if not items:
        raise QuestionReviewValidation("至少需要一个答案项")
    ids = [item["item_id"] for item in items]
    if len(ids) != len(set(ids)):
        raise QuestionReviewValidation("答案项编号不能重复")
    coordinates = [(item.get("subquestion_no"), item.get("blank_no")) for item in items
                   if item.get("subquestion_no") is not None and item.get("blank_no") is not None]
    if len(coordinates) != len(set(coordinates)):
        raise QuestionReviewValidation("同一小题中的空号不能重复")

    for item in items:
        answer = item["answer"].strip()
        if allow_incomplete and not answer:
            continue
        candidate_answers = [answer, *item.get("accepted_answers", [])]
        match_type = item["answer_match_type"]
        if match_type in {"exact", "latex_exact"} and any(
            len(candidate) > EXACT_ANSWER_MAX_LENGTH for candidate in candidate_answers
        ):
            raise QuestionReviewValidation(
                f"答案项 {item['item_id']} 的精确文本或公式答案最多 {EXACT_ANSWER_MAX_LENGTH} 个字符；请按空位拆分或缩短答案"
            )
        if any("[ASSET:" in candidate for candidate in candidate_answers):
            raise QuestionReviewValidation(
                f"答案项 {item['item_id']} 仍引用原始图片，请改为文字、数值或 LaTeX 公式"
            )
        if question_type == "choice":
            if match_type != "choice":
                raise QuestionReviewValidation("选择题只能使用选项匹配")
            if any(
                not _CHOICE_RE.fullmatch(candidate.upper())
                for candidate in candidate_answers
            ):
                raise QuestionReviewValidation(
                    f"答案项 {item['item_id']} 必须是 A-H 中的单个选项"
                )
        elif question_type == "true_false":
            if (
                match_type != "exact"
                or any(
                    candidate not in {"正确", "错误"}
                    for candidate in candidate_answers
                )
            ):
                raise QuestionReviewValidation("判断题答案必须是“正确”或“错误”")
        elif question_type in {"calculation", "solution"}:
            if question_type == "calculation" and final_answer_only:
                if match_type not in {"numeric", "exact", "latex_exact"}:
                    raise QuestionReviewValidation("仅判最终结果时必须设置可自动判分的答案")
            elif match_type != "manual":
                raise QuestionReviewValidation(
                    "计算题和简答题当前只能保存人工评分参考答案"
                )
        elif match_type not in {"numeric", "exact", "latex_exact"}:
            raise QuestionReviewValidation("填空题匹配类型只能是数值、精确文本或公式")
        elif match_type == "numeric" and any(
            not _NUMERIC_RE.fullmatch(candidate)
            for candidate in candidate_answers
        ):
            raise QuestionReviewValidation(
                f"答案项 {item['item_id']} 不是标准整数或小数；分数/公式请使用公式匹配"
            )


def _locked_question(db: Session, question_id: UUID) -> Question:
    question = db.scalar(
        select(Question).where(
            Question.id == question_id,
            Question.archived_at.is_(None),
        ).with_for_update()
    )
    if question is None:
        raise LookupError("question not found")
    return question


def _require_available_assets(question: Question) -> None:
    assets = question.assets or []
    if question.has_image and not assets:
        raise QuestionReviewValidation('题目图片缺失，请先在“编辑题目内容”中补齐')
    if any(not isinstance(asset, dict) or not isinstance(asset.get('path'), str)
           or not question_asset_exists(asset['path'])
           for asset in assets):
        raise QuestionReviewValidation('题目图片不可用，请先在“编辑题目内容”中重新上传或移除')


def _check_single_numeric_reference(
    question_type: str, reference: str,
    items: list[QuestionAnswerItemInput], rules: dict[str, Any],
) -> None:
    """Catch an unambiguous reference answer that the stored rule would mark wrong."""
    if question_type != 'fill_blank' or len(items) != 1:
        return
    value = reference.strip()
    if value.startswith(r'\(') and value.endswith(r'\)'):
        value = value[2:-2].strip()
    elif value.startswith('$') and value.endswith('$') and len(value) > 2:
        value = value[1:-1].strip()
    value = unicodedata.normalize('NFKC', value).replace('−', '-')
    if not _NUMERIC_RE.fullmatch(value):
        return
    item = items[0]
    if item.answer_match_type not in {'numeric', 'exact'}:
        return
    candidates = [item.answer, *item.accepted_answers]
    outcomes = [grade_answer(value, candidate, {
        'answer_match_type': item.answer_match_type,
        'answer_normalization_rule': rules,
    }, response_status='answered').is_correct for candidate in candidates]
    if outcomes and all(outcome is False for outcome in outcomes):
        raise QuestionReviewValidation(
            '参考答案中的单个数值与判分项不一致；请在“编辑题目内容”中核对标准答案或可接受答案'
        )


def _answer_payload(items: list[QuestionAnswerItemInput | QuestionAnswerItemDraftInput]) -> dict[str, Any]:
    next_blank_by_subquestion: dict[int, int] = {}
    payload_items = []
    for index, item in enumerate(items, start=1):
        subquestion_no = item.subquestion_no or 1
        blank_no = item.blank_no or next_blank_by_subquestion.get(
            subquestion_no, 1
        )
        next_blank_by_subquestion[subquestion_no] = blank_no + 1
        answer = (
            item.answer.upper()
            if item.answer_match_type == "choice"
            else item.answer
        )
        payload_item = {
            "item_id": f"sub_{subquestion_no}.blank_{blank_no}",
            "subquestion_id": f"sub_{subquestion_no}",
            "subquestion_no": subquestion_no,
            "blank_id": f"blank_{blank_no}",
            "blank_no": blank_no,
            "order_no": index,
            "answer": answer,
            "answer_match_type": item.answer_match_type,
            "reference_answer_raw": item.answer,
        }
        accepted_answers = list(dict.fromkeys([
            answer,
            *(
                value.upper()
                if item.answer_match_type == "choice"
                else value
                for value in item.accepted_answers
            ),
        ]))
        if len(accepted_answers) > 1:
            payload_item["accepted_answers"] = accepted_answers
        payload_items.append(payload_item)
    return {
        "kind": "group",
        "schema_version": "answer-units-v1",
        "items": payload_items,
    }


def _normalization_rules(items: list[QuestionAnswerItemInput | QuestionAnswerItemDraftInput]) -> dict[str, Any]:
    types = {item.answer_match_type for item in items}
    return {
        "trim_whitespace": True,
        "normalize_full_width": True,
        "case_insensitive": "choice" in types,
        "latex_source_exact": "latex_exact" in types,
    }


def prepare_pool_review(
    question_type: str, items: list[QuestionAnswerItemInput], *,
    previous_rules: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate a draft with the same pure rules used for pool promotion."""
    if question_type not in PROFILE_QUESTION_TYPES:
        raise QuestionReviewValidation(
            "日常自动组卷池仅支持选择、填空、判断题；计算题参考答案和最终结果判分能力可保留用于专项验证"
        )
    validate_review_items(question_type, [item.model_dump() for item in items])
    answer = _answer_payload(items)
    rules = {**(previous_rules or {}), **_normalization_rules(items)}
    issues = pool_answer_issues(answer, "group", rules)
    if issues:
        messages = [
            _POOL_ANSWER_ISSUE_MESSAGES.get(issue, "答案格式需核对")
            for issue in issues if issue != "standard_answer_does_not_self_grade"
        ]
        if "standard_answer_does_not_self_grade" in issues:
            messages.extend(_self_grade_failure_messages(answer, rules))
        raise QuestionReviewValidation("答案审核未通过：" + "；".join(messages))
    return answer, rules


def prepare_review_draft(
    question_type: str, items: list[QuestionAnswerItemInput], *, final_answer_only: bool = False,
    previous_rules: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    validate_review_items(question_type, [item.model_dump() for item in items], final_answer_only=final_answer_only)
    rules = {**(previous_rules or {}), **_normalization_rules(items)}
    if final_answer_only and question_type == 'calculation':
        rules.update({'final_answer_only': True, 'normalize_fullwidth_symbols': True,
                      'allow_fraction_decimal_equivalence': True, 'allow_equivalent_fraction': True})
        if previous_rules and previous_rules.get('symbolic_variable'):
            rules.update({key: previous_rules[key] for key in ('symbolic_variable', 'symbolic_domain')
                          if key in previous_rules})
    return _answer_payload(items), rules


def prepare_incomplete_review_draft(
    question_type: str, items: list[QuestionAnswerItemDraftInput], *,
    final_answer_only: bool = False, previous_rules: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    validate_review_items(
        question_type, [item.model_dump() for item in items],
        final_answer_only=final_answer_only, allow_incomplete=True,
    )
    rules = {**(previous_rules or {}), **_normalization_rules(items)}
    if final_answer_only and question_type == 'calculation':
        rules.update({'final_answer_only': True, 'normalize_fullwidth_symbols': True,
                      'allow_fraction_decimal_equivalence': True, 'allow_equivalent_fraction': True})
    return _answer_payload(items), rules


def _reject_ready_duplicate(db: Session, question: Question) -> None:
    key = catalog_content_key(
        question.question_text, question.options, question.assets,
        has_image=question.has_image,
    )
    existing = find_exact_duplicate(db, key, exclude_id=question.id, ready_only=True)
    if existing is not None:
        raise QuestionReviewConflict(
            f'自动组卷池中已有内容相同的题目（{existing.original_qid}），请核对后处理重复题'
        )


def confirm_stored_question(
    db: Session, question_id: UUID, request: QuestionWithdrawRequest, *, reviewer_name: str,
) -> Question:
    lock_question_catalog(db)
    question = _locked_question(db, question_id)
    if question.grading_readiness != 'raw_answer_only':
        raise QuestionReviewConflict('该题已经在自动组卷池中')
    if question.review_revision != request.expected_review_revision:
        raise QuestionReviewConflict('题目已被其他人修改，请刷新后再操作')
    if 'missing_question_text' in (question.import_issues or []):
        raise QuestionReviewValidation('请先在“编辑题目内容”中补充题干文字，再确认进入组卷池')
    _require_available_assets(question)
    raw_items = question.correct_answer.get('items') if isinstance(question.correct_answer, dict) else None
    if not question.reference_answer_raw or not isinstance(raw_items, list) or not raw_items:
        raise QuestionReviewValidation('请先在“编辑题目内容”中填写参考答案及判分项')
    try:
        question.core_literacy = normalize_literacy_label(question.core_literacy)
    except ValueError as exc:
        raise QuestionReviewValidation('题目进入自动组卷池前必须标注正式核心素养：' + str(exc)) from exc
    try:
        allowed_fields = QuestionAnswerItemInput.model_fields.keys()
        items = [QuestionAnswerItemInput.model_validate({key: item[key] for key in allowed_fields if key in item})
                 for item in raw_items]
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise QuestionReviewValidation('已保存的答案项不完整，请在“编辑题目内容”中重新核对') from exc
    if question.question_type == 'choice':
        available = None
        if isinstance(question.options, list) and question.options:
            available = {str(item.get('key', '')).upper() if isinstance(item, dict)
                         else chr(ord('A') + index)
                         for index, item in enumerate(question.options)}
        elif isinstance(question.options, dict) and question.options:
            available = {str(key).upper().rstrip('.．、:：') for key in question.options}
        if available and any(candidate.upper() not in available for item in items
                             for candidate in [item.answer, *item.accepted_answers]):
            raise QuestionReviewValidation('标准答案不在当前选择题选项中，请在“编辑题目内容”中核对')
        reference = question.reference_answer_raw.strip().upper()
        if (len(items) == 1 and _CHOICE_RE.fullmatch(reference)
                and reference not in {value.upper() for value in [items[0].answer, *items[0].accepted_answers]}):
            raise QuestionReviewValidation('参考答案与判分项的正确选项不一致，请在“编辑题目内容”中核对')
    elif question.question_type == 'true_false' and len(items) == 1:
        reference = question.reference_answer_raw.strip()
        if reference in {'正确', '错误'} and reference not in {items[0].answer, *items[0].accepted_answers}:
            raise QuestionReviewValidation('参考答案与判分项的判断结果不一致，请在“编辑题目内容”中核对')
    answer, rules = prepare_pool_review(
        question.question_type, items, previous_rules=question.answer_normalization_rule,
    )
    _check_single_numeric_reference(question.question_type, question.reference_answer_raw, items, rules)
    _reject_ready_duplicate(db, question)
    before_revision = question.review_revision
    question.correct_answer = answer
    question.answer_match_type = 'group'
    question.answer_normalization_rule = rules
    question.grading_readiness = 'machine_ready'
    question.import_issues = [
        issue for issue in (question.import_issues or [])
        if issue not in {'answer_items_not_structured', 'answer_units_need_review', 'missing_reference_answer'}
    ]
    question.review_revision += 1
    question.reviewed_by = reviewer_name
    question.reviewed_at = datetime.now(timezone.utc)
    question.review_history = [*(question.review_history or []), {
        'event_id': str(uuid4()), 'type': 'promoted', 'at': question.reviewed_at.isoformat(),
        'reviewer': reviewer_name, 'note': (request.review_note or '').strip() or None,
        'before_revision': before_revision, 'after_revision': question.review_revision,
        'before_answer': answer, 'after_answer': answer,
    }]
    db.flush()
    return question


def _mutate(
    db: Session,
    question_id: UUID,
    request: QuestionReviewRequest,
    *,
    promote: bool,
    reviewer_name: str,
) -> Question:
    if promote:
        lock_question_catalog(db)
    question = _locked_question(db, question_id)
    if question.grading_readiness != "raw_answer_only":
        raise QuestionReviewConflict("请先将题目撤回到待审核状态，再修改答案")
    if question.review_revision != request.expected_review_revision:
        raise QuestionReviewConflict("题目已被其他人修改，请刷新后再提交")

    items = [item.model_dump() for item in request.items]
    final_answer_only = request.final_answer_only and question.question_type == "calculation"
    if promote:
        if 'missing_question_text' in (question.import_issues or []):
            raise QuestionReviewValidation('请先在“编辑题目内容”中补充题干文字，再确认进入组卷池')
        _require_available_assets(question)
        if not question.reference_answer_raw:
            raise QuestionReviewValidation('请先在“编辑题目内容”中填写参考答案，再确认进入组卷池')
        try:
            question.core_literacy = normalize_literacy_label(question.core_literacy)
        except ValueError as exc:
            raise QuestionReviewValidation(
                "题目进入自动组卷池前必须标注正式核心素养：" + str(exc)
            ) from exc
    before_revision = question.review_revision
    before_answer = question.correct_answer
    if promote:
        answer, rules = prepare_pool_review(question.question_type, request.items)
        _check_single_numeric_reference(
            question.question_type, question.reference_answer_raw, request.items, rules,
        )
        _reject_ready_duplicate(db, question)
    else:
        validate_review_items(question.question_type, items, final_answer_only=final_answer_only)
        answer = _answer_payload(request.items)
        rules = _normalization_rules(request.items)
    if final_answer_only:
        rules.update({"final_answer_only": True, "normalize_fullwidth_symbols": True, "allow_fraction_decimal_equivalence": True, "allow_equivalent_fraction": True})
        if question.answer_normalization_rule.get("symbolic_variable"):
            rules.update({key: question.answer_normalization_rule[key] for key in ("symbolic_variable", "symbolic_domain")})
    question.correct_answer = answer
    question.answer_match_type = "group"
    question.answer_normalization_rule = rules
    question.review_revision += 1
    question.reviewed_by = reviewer_name
    question.reviewed_at = datetime.now(timezone.utc)
    question.import_issues = [
        issue for issue in (question.import_issues or [])
        if issue != "answer_items_not_structured"
    ]
    if promote:
        question.grading_readiness = "machine_ready"

    history = list(question.review_history or [])
    history.append(
        {
            "event_id": str(uuid4()),
            "type": "promoted" if promote else "draft_saved",
            "at": question.reviewed_at.isoformat(),
            "reviewer": reviewer_name,
            "note": (request.review_note or "").strip() or None,
            "before_revision": before_revision,
            "after_revision": question.review_revision,
            "before_answer": before_answer,
            "after_answer": answer,
        }
    )
    question.review_history = history
    db.flush()
    return question


def save_review_draft(
    db: Session, question_id: UUID, request: QuestionReviewRequest, *, reviewer_name: str,
) -> Question:
    return _mutate(db, question_id, request, promote=False, reviewer_name=reviewer_name)


def promote_question(
    db: Session, question_id: UUID, request: QuestionReviewRequest, *, reviewer_name: str,
) -> Question:
    return _mutate(db, question_id, request, promote=True, reviewer_name=reviewer_name)


def withdraw_question(
    db: Session, question_id: UUID, request: QuestionWithdrawRequest, *, reviewer_name: str,
) -> Question:
    question = _locked_question(db, question_id)
    if question.grading_readiness != "machine_ready":
        raise QuestionReviewConflict("该题当前不在自动组卷池中")
    if question.question_type not in {"choice", "fill_blank", "true_false"} and not (question.question_type == "calculation" and question.answer_normalization_rule.get("final_answer_only")):
        raise QuestionReviewValidation("当前题型不在自动判分池中")
    if question.review_revision != request.expected_review_revision:
        raise QuestionReviewConflict("题目已被其他人修改，请刷新后再操作")

    before_revision = question.review_revision
    question.grading_readiness = "raw_answer_only"
    question.review_revision += 1
    question.reviewed_by = reviewer_name
    question.reviewed_at = datetime.now(timezone.utc)
    history = list(question.review_history or [])
    history.append(
        {
            "event_id": str(uuid4()),
            "type": "withdrawn",
            "at": question.reviewed_at.isoformat(),
            "reviewer": reviewer_name,
            "note": (request.review_note or "").strip() or None,
            "before_revision": before_revision,
            "after_revision": question.review_revision,
            "before_answer": question.correct_answer,
            "after_answer": question.correct_answer,
        }
    )
    question.review_history = history
    db.flush()
    return question
