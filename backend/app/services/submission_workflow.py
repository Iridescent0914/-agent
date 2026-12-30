from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from typing import Any
from uuid import UUID

from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import (
    Assignment, Attempt, AttemptRevision, PaperInstance, PaperInstanceItem,
    Question, RecognitionRun, SchoolClass, Student, Submission, KnowledgePoint,
)
from app.schemas.submissions import (
    AttemptOut, AttemptReviewRequest, AttemptRevisionOut, GradingQueueItem,
    GradingQueueOut, GradingAssignmentItem, GradingAssignmentQueueOut,
    ManualAnswerIn, ManualSubmissionRequest, SubmissionCounts,
    SubmissionDetailOut, SubmissionPaperItemOut, SubmissionRegradeRequest,
)
from app.services.assets import resolve_assets
from app.services.grading import GradeResult, grade_answer
from app.services.paper_snapshots import published_knowledge_point_snapshot
from app.services.profile_refresh import refresh_student_profiles
from app.services.profile_evidence import attempt_problem


class GradingConflict(RuntimeError):
    pass


class GradingValidation(ValueError):
    pass


def _attempt_state(attempt: Attempt) -> dict[str, Any]:
    return {
        "student_answer": attempt.student_answer,
        "normalized_answer": attempt.normalized_answer,
        "grading_details": attempt.grading_details or {},
        "grade_status": attempt.grade_status,
        "is_correct": attempt.is_correct,
        "recognition_status": attempt.recognition_status,
        "ocr_confidence": float(attempt.ocr_confidence) if isinstance(attempt.ocr_confidence, Decimal) else None,
        "manual_override": attempt.manual_override,
        "revision_no": attempt.revision_no,
        "answered_at": attempt.answered_at.isoformat(),
        "reviewed_at": attempt.reviewed_at.isoformat() if attempt.reviewed_at else None,
    }


def _state_core(attempt: Attempt) -> tuple[Any, ...]:
    return (
        attempt.student_answer, attempt.normalized_answer, attempt.grading_details or {},
        attempt.grade_status, attempt.is_correct, attempt.manual_override,
    )


def _fingerprint(paper_id: UUID, student_id: UUID, answers: list[ManualAnswerIn]) -> str:
    payload = {
        "paper_instance_id": str(paper_id),
        "student_id": str(student_id),
        "answers": [
            {
                "paper_instance_item_id": str(item.paper_instance_item_id),
                "order_no": item.order_no,
                "response_status": item.response_status,
                "answer": item.answer,
            }
            for item in sorted(answers, key=lambda value: str(value.paper_instance_item_id))
        ],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _items(db: Session, paper_id: UUID) -> list[PaperInstanceItem]:
    return list(db.scalars(
        select(PaperInstanceItem)
        .where(PaperInstanceItem.paper_instance_id == paper_id)
        .order_by(PaperInstanceItem.order_no, PaperInstanceItem.id)
    ))


def _question_answer_rule(question: Question) -> dict[str, Any]:
    return {
        "answer_match_type": question.answer_match_type,
        "answer_normalization_rule": deepcopy(question.answer_normalization_rule or {}),
    }


def _grading_reference(
    item: PaperInstanceItem, attempt: Attempt | None,
) -> tuple[Any, dict[str, Any], str]:
    details = (attempt.grading_details or {}) if attempt is not None else {}
    if details.get("reference_source") == "question_revision":
        return (
            deepcopy(details.get("reference_answer_snapshot")),
            deepcopy(details.get("reference_answer_rule_snapshot") or {}),
            "question_revision",
        )
    return deepcopy(item.answer_snapshot), deepcopy(item.answer_rule_snapshot), "published_snapshot"


def _initial_grading_reference(
    item: PaperInstanceItem, question: Question | None,
) -> tuple[Any, dict[str, Any], str]:
    """Resolve the answer key that exists when an unsubmitted paper is entered."""
    if (
        question is not None
        and question.archived_at is None
        and question.grading_readiness == "machine_ready"
    ):
        answer_rule = _question_answer_rule(question)
        if (
            question.correct_answer != item.answer_snapshot
            or answer_rule != item.answer_rule_snapshot
        ):
            return deepcopy(question.correct_answer), answer_rule, "question_revision"
    return deepcopy(item.answer_snapshot), deepcopy(item.answer_rule_snapshot), "published_snapshot"


def _reference_details(
    result_details: dict[str, Any], question: Question, answer_rule: dict[str, Any],
    applied_at: datetime, *, regraded: bool,
) -> dict[str, Any]:
    details = {
        **result_details,
        "reference_source": "question_revision",
        "reference_answer_snapshot": deepcopy(question.correct_answer),
        "reference_answer_rule_snapshot": deepcopy(answer_rule),
        "reference_question_revision": question.review_revision,
        "reference_applied_at": applied_at.isoformat(),
    }
    if regraded:
        details["regraded_at"] = applied_at.isoformat()
    return details


def _recognition_details(details):
    # Confirmation/provenance survives later answer corrections and regrading.
    return {key: deepcopy(details[key]) for key in (
        "recognition_reviewed", "recognition_accepted_automatically", "recognition_review_source", "answer_transcription", "recognition_issues",
    ) if key in details}


def _validate_answer(
    item: PaperInstanceItem, incoming: ManualAnswerIn,
    reference: tuple[Any, dict[str, Any]] | None = None,
) -> None:
    if incoming.order_no != item.order_no:
        raise GradingValidation("answer item order does not match published paper")
    if incoming.response_status == "blank":
        return
    expected, answer_rule = reference or (item.answer_snapshot, item.answer_rule_snapshot)
    match_type = (answer_rule or {}).get("answer_match_type")
    if match_type != "group":
        if not isinstance(incoming.answer, str):
            raise GradingValidation("single answer must be text")
        return
    actual = incoming.answer
    if (not isinstance(expected, dict) or expected.get("kind") != "group"
            or not isinstance(expected.get("items"), list)):
        raise GradingValidation("published group answer snapshot is invalid")
    if (not isinstance(actual, dict) or actual.get("kind") != "group"
            or not isinstance(actual.get("items"), list)):
        raise GradingValidation("group answer has invalid shape")
    expected_ids = [part.get("item_id") for part in expected["items"] if isinstance(part, dict)]
    actual_ids = [part.get("item_id") for part in actual["items"] if isinstance(part, dict)]
    if (len(expected_ids) != len(expected["items"]) or len(actual_ids) != len(actual["items"])
            or len(actual_ids) != len(set(actual_ids)) or set(expected_ids) != set(actual_ids)):
        raise GradingValidation("group answer item ids do not match published snapshot")
    if any(part.get("answer") is not None and not isinstance(part.get("answer"), str)
           for part in actual["items"]):
        raise GradingValidation("group item answer must be text or null")


def _attempt_out(
    attempt: Attempt, order_no: int, *, exclusion_reason: str | None,
) -> AttemptOut:
    return AttemptOut(
        id=attempt.id, paper_instance_item_id=attempt.paper_instance_item_id,
        order_no=order_no, student_answer=attempt.student_answer,
        normalized_answer=attempt.normalized_answer,
        grading_details=attempt.grading_details or {}, grade_status=attempt.grade_status,
        is_correct=attempt.is_correct, manual_override=attempt.manual_override,
        revision_no=attempt.revision_no, answered_at=attempt.answered_at,
        reviewed_at=attempt.reviewed_at,
        used_in_profile=exclusion_reason is None,
        exclusion_reason=exclusion_reason,
        recognition_status=attempt.recognition_status,
        ocr_confidence=(
            float(attempt.ocr_confidence) if attempt.ocr_confidence is not None else None
        ),
    )


def submission_view(db: Session, paper_id: UUID, *, replayed: bool = False,
                    unchanged: bool = False,
                    mastery_stats: dict[str, int] | None = None,
                    regraded_count: int = 0) -> SubmissionDetailOut:
    paper = db.get(PaperInstance, paper_id)
    if paper is None:
        raise LookupError("paper instance not found")
    student = db.get(Student, paper.student_id)
    assignment = db.get(Assignment, paper.assignment_id)
    if student is None or assignment is None:
        raise GradingValidation("paper ownership is incomplete")
    submission = db.scalar(select(Submission).where(Submission.paper_instance_id == paper.id))
    attempts = {}
    recognition_run = None
    if submission is not None:
        recognition_run = db.scalar(
            select(RecognitionRun).where(RecognitionRun.submission_id == submission.id)
        )
        attempts = {
            value.paper_instance_item_id: value
            for value in db.scalars(
                select(Attempt).where(Attempt.submission_id == submission.id)
                .order_by(Attempt.answered_at, Attempt.id)
            )
        }
    revisions = {
        (revision.attempt_id, revision.revision_no): revision
        for revision in db.scalars(select(AttemptRevision).where(
            AttemptRevision.attempt_id.in_([attempt.id for attempt in attempts.values()])
        ))
    } if attempts else {}
    knowledge_codes = set(db.scalars(select(KnowledgePoint.code))) if attempts else set()
    output_items = []
    answer_key_update_count = 0
    paper_is_active = paper.status == "published" and paper.invalidated_at is None
    for item in _items(db, paper.id):
        attempt = attempts.get(item.id)
        question = db.get(Question, item.question_id)
        if attempt is None:
            grading_answer, grading_rule, answer_source = _initial_grading_reference(
                item, question,
            )
        else:
            grading_answer, grading_rule, answer_source = _grading_reference(item, attempt)
        answer_key_update_available = bool(
            attempt is not None
            and not attempt.grading_details.get("answer_not_extracted")
            and question is not None
            and question.archived_at is None
            and question.grading_readiness == "machine_ready"
            and (
                question.correct_answer != grading_answer
                or _question_answer_rule(question) != grading_rule
            )
        )
        answer_key_update_count += int(answer_key_update_available)
        output_items.append(SubmissionPaperItemOut(
            id=item.id, question_id=item.question_id, order_no=item.order_no,
            question_snapshot=item.question_snapshot, options_snapshot=item.options_snapshot,
            answer_snapshot=item.answer_snapshot, answer_rule_snapshot=item.answer_rule_snapshot,
            grading_answer_snapshot=grading_answer,
            grading_answer_rule_snapshot=grading_rule,
            standard_answer_source=answer_source,
            answer_key_update_available=answer_key_update_available,
            knowledge_point_snapshot=published_knowledge_point_snapshot(
                db, item.question_id, item.knowledge_point_snapshot
            ),
            assets=resolve_assets(item.question_snapshot.get("assets", [])),
            attempt=(
                _attempt_out(
                    attempt, item.order_no,
                    exclusion_reason=attempt_problem(
                        attempt, item, paper, submission,
                        revisions.get((attempt.id, attempt.revision_no)),
                        knowledge_codes=knowledge_codes,
                    ),
                )
                if attempt else None
            ),
        ))
    values = list(attempts.values())
    from app.services.answer_transcription import submission_provenance
    from app.services.assignment_grading import paper_workflow_status
    workflow = paper_workflow_status(db, paper.id)
    return SubmissionDetailOut(
        grading_workflow=workflow,
        can_manual_grade=paper_is_active and student.archived_at is None
            and (submission is not None or workflow["status"] not in {"queued", "extracting", "equivalence"}),
        submission_id=submission.id if submission else None,
        paper_instance_id=paper.id, assignment_id=assignment.id,
        assignment_title=assignment.title, instance_code=paper.instance_code,
        version_no=paper.version_no, paper_status=paper.status,
        is_active=paper_is_active,
        can_submit=(submission is None and paper_is_active),
        student_id=student.id, student_code=student.student_code,
        student_name=student.display_name, source=submission.source if submission else None,
        answer_transcription=submission_provenance(db, submission),
        recognition_run_id=recognition_run.id if recognition_run else None,
        recognition_image_url=(
            f"/recognition-runs/{recognition_run.id}/image"
            if recognition_run and recognition_run.image_purged_at is None
            and (
                get_settings().recognition_upload_dir
                / recognition_run.image_storage_key
            ).is_file()
            else None
        ),
        recognition_image_purged_at=(
            recognition_run.image_purged_at if recognition_run else None
        ),
        recognition_provider=recognition_run.provider if recognition_run else None,
        recognition_model=recognition_run.model if recognition_run else None,
        recognition_prompt_version=recognition_run.prompt_version if recognition_run else None,
        submitted_at=submission.submitted_at if submission else None,
        replayed=replayed, unchanged=unchanged,
        answer_key_update_count=answer_key_update_count,
        regraded_count=regraded_count,
        summary=SubmissionCounts(
            total_count=len(values),
            correct_count=sum(value.is_correct is True for value in values),
            incorrect_count=sum(value.is_correct is False for value in values),
            needs_review_count=sum(value.grade_status == "needs_review" for value in values),
        ), items=output_items, mastery_update_stats=mastery_stats,
    )


def submission_by_id(db: Session, submission_id: UUID) -> SubmissionDetailOut:
    submission = db.get(Submission, submission_id)
    if submission is None:
        raise LookupError("submission not found")
    return submission_view(db, submission.paper_instance_id)


def create_manual_submission(db: Session, paper_id: UUID,
                             request: ManualSubmissionRequest) -> SubmissionDetailOut:
    return _create_graded_submission(db, paper_id, request)


def grade_recognized_answer(answer, reference, rule, *, response_status, issues=()):
    """Grade known blanks while unresolved recognition stays explicitly undecided."""
    result = grade_answer(answer, reference, rule, response_status=response_status)
    if not issues:
        return result
    unknown_ids = {unit["item_id"] for unit in issues}
    parts = []
    for part in result.item_results:
        if part["item_id"] in unknown_ids:
            pending = GradeResult(normalized_answer=None, grade_status="needs_review", is_correct=None,
                reason_code="recognition_unresolved", match_type=part["grading_details"]["match_type"])
            part = {"item_id": part["item_id"], "normalized_answer": None, "grade_status": pending.grade_status,
                    "is_correct": None, "reason_code": pending.reason_code, "grading_details": pending.details()}
        parts.append(part)
    return GradeResult(normalized_answer=None, grade_status="needs_review", is_correct=None,
        reason_code="recognition_unresolved", match_type=rule.get("answer_match_type", "exact"),
        item_results=tuple(parts))


def create_confirmed_image_submission(db, paper_id, request, provenance, *, unresolved=None):
    """Internal bridge only, called after S3-E validates and locks all evidence."""
    return _create_graded_submission(db, paper_id, request, transcription=provenance, unresolved=unresolved)


def _create_graded_submission(db, paper_id, request, *, transcription=None, unresolved=None):
    automatic = bool(transcription and transcription.get("kind") == "stage6_auto_grading")
    if unresolved and not automatic:
        raise GradingValidation("unresolved answers require authorized automatic grading")
    unresolved = unresolved or {}
    initial_paper = db.get(PaperInstance, paper_id)
    if initial_paper is None:
        raise LookupError("paper instance not found")
    student = db.scalar(
        select(Student).where(Student.id == initial_paper.student_id).with_for_update()
    )
    if student is None or student.archived_at is not None:
        raise GradingValidation("student is unavailable")
    paper = db.scalar(select(PaperInstance).where(PaperInstance.id == paper_id).with_for_update())
    if paper is None:
        raise LookupError("paper instance not found")
    if request.student_id != paper.student_id:
        raise GradingValidation("student does not match paper instance")
    if paper.status != "published" or paper.invalidated_at is not None:
        raise GradingValidation("paper is not an active published version")

    paper_items = _items(db, paper.id)
    question_ids = sorted({item.question_id for item in paper_items}, key=str)
    questions = {
        question.id: question
        for question in db.scalars(
            select(Question).where(Question.id.in_(question_ids))
            .order_by(Question.id).with_for_update()
        )
    }
    grading_references = {
        item.id: _initial_grading_reference(item, questions.get(item.question_id))
        for item in paper_items
    }
    incoming = {item.paper_instance_item_id: item for item in request.answers}
    if set(incoming) != {item.id for item in paper_items}:
        raise GradingValidation("answer set must exactly match published paper items")
    for item in paper_items:
        reference_answer, reference_rule, _ = grading_references[item.id]
        _validate_answer(item, incoming[item.id], (reference_answer, reference_rule))
    fingerprint = _fingerprint(paper.id, paper.student_id, request.answers)

    key_owner = db.scalar(
        select(Submission).where(Submission.idempotency_key == request.idempotency_key)
        .with_for_update()
    )
    if key_owner is not None and key_owner.paper_instance_id != paper.id:
        raise GradingConflict("idempotency key belongs to another paper")
    existing = db.scalar(
        select(Submission).where(Submission.paper_instance_id == paper.id).with_for_update()
    )
    if existing is not None:
        if existing.request_fingerprint == fingerprint:
            return submission_view(db, paper.id, replayed=True)
        if existing.idempotency_key == request.idempotency_key:
            raise GradingConflict("idempotency key was reused with a different payload")
        raise GradingConflict("paper already has a different submission; use teacher review")

    answered_at = request.answered_at or datetime.now(timezone.utc)
    submission = Submission(
        student_id=paper.student_id, paper_instance_id=paper.id,
        source="image" if transcription else "manual",
        idempotency_key=request.idempotency_key, request_fingerprint=fingerprint,
        attachments=[deepcopy(transcription)] if transcription else [], submitted_at=answered_at,
    )
    db.add(submission)
    db.flush()
    attempts = []
    for item in paper_items:
        answer = incoming[item.id]
        reference_answer, reference_rule, reference_source = grading_references[item.id]
        result = grade_recognized_answer(
            answer.answer, reference_answer, reference_rule,
            response_status=answer.response_status,
            issues=unresolved.get(str(item.id), ()),
        )
        grading_details = result.details()
        if str(item.id) in unresolved:
            grading_details["recognition_issues"] = deepcopy(unresolved[str(item.id)])
        if transcription:
            grading_details = {**grading_details, "recognition_reviewed": not automatic,
                "recognition_accepted_automatically": automatic,
                "recognition_review_source": "stage6_auto_grading" if automatic else "stage6_transcription",
                "answer_transcription": deepcopy(transcription)}
        if reference_source == "question_revision":
            grading_details = _reference_details(
                grading_details, questions[item.question_id], reference_rule,
                answered_at, regraded=False,
            )
        attempt = Attempt(
            submission_id=submission.id, student_id=paper.student_id,
            paper_instance_item_id=item.id, question_id=item.question_id,
            student_answer=answer.answer, normalized_answer=result.normalized_answer,
            grading_details=grading_details, grade_status=result.grade_status,
            is_correct=result.is_correct, ocr_confidence=None,
            recognition_status="illegible" if str(item.id) in unresolved else (
                ("blank" if answer.response_status == "blank" else "readable") if transcription else None),
            manual_override=False, revision_no=1, answered_at=answered_at,
            reviewed_at=answered_at if transcription and not automatic else None,
        )
        db.add(attempt)
        attempts.append(attempt)
    db.flush()
    for attempt in attempts:
        db.add(AttemptRevision(
            attempt_id=attempt.id, revision_no=1, before_state=None,
            after_state=_attempt_state(attempt), operator_type="system",
            operator_id="grading_engine", reason="batch_image_submission_auto_grade" if automatic else (
                "confirmed_image_submission_auto_grade" if transcription else "manual_submission_auto_grade"),
            created_at=answered_at,
        ))
    db.flush()
    mastery_stats = refresh_student_profiles(db, paper.student_id)["mastery"]
    return submission_view(db, paper.id, mastery_stats=mastery_stats)


def review_attempt(db: Session, attempt_id: UUID,
                   request: AttemptReviewRequest, *, operation_id=None) -> SubmissionDetailOut:
    initial = db.get(Attempt, attempt_id)
    if initial is None:
        raise LookupError("attempt not found")
    student = db.scalar(select(Student).where(Student.id == initial.student_id).with_for_update())
    if student is None or student.archived_at is not None:
        raise GradingValidation("student is unavailable")
    attempt = db.scalar(select(Attempt).where(Attempt.id == attempt_id).with_for_update())
    if attempt is None:
        raise LookupError("attempt not found")
    if attempt.revision_no != request.expected_revision_no:
        raise GradingConflict("attempt was changed; refresh before reviewing")
    item = db.get(PaperInstanceItem, attempt.paper_instance_item_id)
    submission = db.get(Submission, attempt.submission_id)
    if item is None or submission is None:
        raise GradingValidation("attempt ownership is incomplete")

    before = _attempt_state(attempt)
    if request.action == "correct":
        reference_answer, reference_rule, reference_source = _grading_reference(item, attempt)
        incoming = ManualAnswerIn(
            paper_instance_item_id=item.id, order_no=item.order_no,
            response_status=request.corrected_response_status,
            answer=request.corrected_answer,
        )
        _validate_answer(item, incoming, (reference_answer, reference_rule))
        result = grade_answer(
            incoming.answer, reference_answer, reference_rule,
            response_status=incoming.response_status,
        )
        attempt.student_answer = incoming.answer
        attempt.normalized_answer = result.normalized_answer
        details = {**result.details(), **_recognition_details(attempt.grading_details or {})}
        if reference_source == "question_revision":
            previous = attempt.grading_details or {}
            details.update({
                key: deepcopy(previous[key])
                for key in (
                    "reference_source", "reference_answer_snapshot",
                    "reference_answer_rule_snapshot", "reference_question_revision",
                    "reference_applied_at", "regraded_at",
                )
                if key in previous
            })
        attempt.grading_details = details

    attempt.grade_status = "needs_review" if request.action == "reopen" else "teacher_confirmed"
    attempt.is_correct = None if request.action == "reopen" else request.is_correct
    attempt.manual_override = True
    target_core = _state_core(attempt)

    current_core = (
        before["student_answer"], before["normalized_answer"], before["grading_details"],
        before["grade_status"], before["is_correct"], before["manual_override"],
    )
    if target_core == current_core:
        db.refresh(attempt)
        return submission_view(db, submission.paper_instance_id, unchanged=True)

    attempt.revision_no += 1
    attempt.reviewed_at = datetime.now(timezone.utc)
    db.add(AttemptRevision(
        attempt_id=attempt.id, revision_no=attempt.revision_no,
        before_state=before, after_state={**_attempt_state(attempt),
            **({"manual_verdict_operation_id": str(operation_id)} if operation_id else {})},
        operator_type="teacher", operator_id=request.actor, reason=request.reason,
    ))
    db.flush()
    mastery_stats = refresh_student_profiles(db, attempt.student_id)["mastery"]
    return submission_view(db, submission.paper_instance_id, mastery_stats=mastery_stats)


def review_paper_item(db, paper_id, item_id, request):
    """Explicit teacher verdict, including when OCR could not create any answers."""
    paper = db.get(PaperInstance, paper_id)
    if paper is None:
        raise LookupError("paper instance not found")
    student = db.scalar(select(Student).where(Student.id == paper.student_id).with_for_update())
    paper = db.scalar(select(PaperInstance).where(PaperInstance.id == paper_id).with_for_update()
        .execution_options(populate_existing=True))
    if student is None or student.archived_at or paper.status != "published" or paper.invalidated_at:
        raise GradingValidation("学生或试卷已失效，不能人工判分")
    items = _items(db, paper.id)
    if item_id not in {item.id for item in items}:
        raise LookupError("题目不属于当前试卷")
    receipt = db.scalar(select(AttemptRevision).where(
        AttemptRevision.after_state["manual_verdict_operation_id"].astext == str(request.operation_id)))
    if receipt:
        previous = db.get(Attempt, receipt.attempt_id)
        if previous.paper_instance_item_id != item_id or receipt.after_state.get("is_correct") != request.is_correct:
            raise GradingConflict("操作编号已用于另一判分，请刷新")
        return submission_view(db, paper.id, replayed=True)
    submission = db.scalar(select(Submission).where(Submission.paper_instance_id == paper.id))
    if submission is None:
        from app.services.assignment_grading import paper_workflow_status
        if paper_workflow_status(db, paper.id)["status"] in {"queued", "extracting", "equivalence"}:
            raise GradingConflict("识别仍在进行，请等待结果后人工判分")
        if request.expected_attempt_revision is not None:
            raise GradingConflict("作答记录已变化，请刷新")
        current = datetime.now(timezone.utc)
        submission = Submission(student_id=paper.student_id, paper_instance_id=paper.id, source="manual",
            idempotency_key=f"manual-verdict-{request.operation_id}",
            request_fingerprint=hashlib.sha256(str(request.operation_id).encode()).hexdigest(),
            submitted_at=current, attachments=[{"kind": "teacher_verdict_only"}])
        db.add(submission); db.flush()
        for item in items:
            question = db.get(Question, item.question_id)
            _, rule, source = _initial_grading_reference(item, question)
            details = {"reason_code": "manual_verdict_pending", "answer_match_type": rule.get("answer_match_type"),
                       "answer_not_extracted": True}
            if source == "question_revision":
                details = _reference_details(details, question, rule, current, regraded=False)
            attempt = Attempt(submission_id=submission.id, student_id=paper.student_id,
                paper_instance_item_id=item.id, question_id=item.question_id, student_answer=None,
                normalized_answer=None, grading_details=details, grade_status="needs_review", is_correct=None,
                manual_override=False, revision_no=1, answered_at=current)
            db.add(attempt); db.flush()
            db.add(AttemptRevision(attempt_id=attempt.id, revision_no=1, before_state=None,
                after_state=_attempt_state(attempt), operator_type="system", operator_id="manual-verdict",
                reason="教师开始人工判分；未提取的答案保持未知，不判留白或错误"))
        db.flush()
    attempt = db.scalar(select(Attempt).where(Attempt.submission_id == submission.id,
        Attempt.paper_instance_item_id == item_id).with_for_update().execution_options(populate_existing=True))
    if request.expected_attempt_revision is None:
        if not (attempt.revision_no == 1 and attempt.grading_details.get("answer_not_extracted")):
            raise GradingConflict("已有识别或判分结果，请刷新后再人工判分")
    elif attempt.revision_no != request.expected_attempt_revision:
        raise GradingConflict("判分结果已变化，请刷新")
    return review_attempt(db, attempt.id, AttemptReviewRequest(action="confirm", expected_revision_no=attempt.revision_no,
        is_correct=request.is_correct, actor="当前教师", reason=f"教师人工判为{'正确' if request.is_correct else '错误'}"),
        operation_id=request.operation_id)


def record_equivalence_review(db, attempt, item, decisions, request, receipt, *, automatic_run_id=None):
    """Called only after S5 validates all current candidate leaves for this item."""
    before = deepcopy(_attempt_state(attempt))
    previous = (attempt.grading_details or {}).get("equivalence_review") or {}
    if previous.get("applied_revision_no") == attempt.revision_no:
        # A later model pass for formerly unsupported blanks must preserve
        # already adopted decisions on the other blanks in the same question.
        decisions = {**deepcopy(previous.get("decisions") or {}), **decisions}
    reference, rule, _ = _grading_reference(item, attempt)
    result = grade_answer(attempt.student_answer, reference, rule,
                          response_status="blank" if attempt.student_answer is None else "answered")
    leaves = deepcopy(list(result.item_results)) if result.match_type == "group" else [
        {"item_id": "answer", "is_correct": result.is_correct, "grade_status": result.grade_status,
         "reason_code": result.reason_code}]
    for leaf in leaves:
        decision = decisions.get(leaf["item_id"])
        if decision:
            leaf.update(is_correct=decision["verdict"] == "equivalent",
                        grade_status="auto_confirmed" if automatic_run_id else "teacher_confirmed",
                        reason_code="model_auto_equivalence" if automatic_run_id else "teacher_adopted_equivalence",
                        equivalence=decision)
    # Preserve the existing question-group aggregation: any wrong leaf is wrong;
    # otherwise an unresolved leaf keeps the question pending.
    correct = False if any(l["is_correct"] is False for l in leaves) else (
        True if all(l["is_correct"] is True for l in leaves) else None)
    attempt.is_correct = correct
    attempt.grade_status = "needs_review" if correct is None else "auto_confirmed" if automatic_run_id else "teacher_confirmed"
    attempt.manual_override = not bool(automatic_run_id)
    attempt.revision_no += 1
    attempt.reviewed_at = datetime.now(timezone.utc)
    details = deepcopy(attempt.grading_details or {})
    details.pop("automatic_grading_pending", None)
    attempt.grading_details = {**details, "equivalence_review": {
        "version": "stage6-contextual-auto-adoption-v1" if automatic_run_id else "stage6-contextual-teacher-adoption-v2",
        "adoption_mode": "automatic" if automatic_run_id else "teacher",
        "grading_run_id": str(automatic_run_id) if automatic_run_id else None,
        "judgment_mode": "contextual", "receipt": receipt,
        "applied_revision_no": attempt.revision_no, "item_ids": sorted(decisions),
        "decisions": decisions, "reviewed_item_results": leaves,
        "reviewer": request.reviewer, "reason": request.reason}}
    db.add(AttemptRevision(attempt_id=attempt.id, revision_no=attempt.revision_no,
        before_state=before, after_state=_attempt_state(attempt), operator_type="system" if automatic_run_id else "teacher",
        operator_id=request.reviewer, reason=request.reason))


def regrade_submission(
    db: Session, submission_id: UUID, request: SubmissionRegradeRequest,
) -> SubmissionDetailOut:
    initial = db.get(Submission, submission_id)
    if initial is None:
        raise LookupError("submission not found")
    student = db.scalar(
        select(Student).where(Student.id == initial.student_id).with_for_update()
    )
    if student is None or student.archived_at is not None:
        raise GradingValidation("student is unavailable")
    submission = db.scalar(
        select(Submission).where(Submission.id == submission_id).with_for_update()
    )
    if submission is None:
        raise LookupError("submission not found")
    attempts = list(db.scalars(
        select(Attempt).where(Attempt.submission_id == submission.id)
        .order_by(Attempt.id).with_for_update()
    ))
    items = {
        item.id: item
        for item in _items(db, submission.paper_instance_id)
    }
    question_ids = sorted({attempt.question_id for attempt in attempts}, key=str)
    questions = {
        question.id: question
        for question in db.scalars(
            select(Question).where(Question.id.in_(question_ids))
            .order_by(Question.id).with_for_update()
        )
    }
    now = datetime.now(timezone.utc)
    changed = 0
    for attempt in attempts:
        item = items.get(attempt.paper_instance_item_id)
        question = questions.get(attempt.question_id)
        if item is None or question is None:
            raise GradingValidation("attempt grading ownership is incomplete")
        if attempt.grading_details.get("answer_not_extracted") or (
                attempt.grade_status == "needs_review" and attempt.grading_details.get("recognition_issues")):
            continue
        if question.archived_at is not None or question.grading_readiness != "machine_ready":
            continue
        answer_rule = _question_answer_rule(question)
        effective_answer, effective_rule, _ = _grading_reference(item, attempt)
        if question.correct_answer == effective_answer and answer_rule == effective_rule:
            continue

        before = _attempt_state(attempt)
        response_status = "blank" if attempt.student_answer is None else "answered"
        result = grade_answer(
            attempt.student_answer,
            question.correct_answer,
            answer_rule,
            response_status=response_status,
        )
        attempt.normalized_answer = result.normalized_answer
        attempt.grading_details = _reference_details(
            {**result.details(), **_recognition_details(attempt.grading_details or {})},
            question, answer_rule, now, regraded=True,
        )
        attempt.grade_status = result.grade_status
        attempt.is_correct = result.is_correct
        attempt.manual_override = False
        attempt.revision_no += 1
        attempt.reviewed_at = now
        db.add(AttemptRevision(
            attempt_id=attempt.id,
            revision_no=attempt.revision_no,
            before_state=before,
            after_state=_attempt_state(attempt),
            operator_type="teacher",
            operator_id=request.actor,
            reason=request.reason,
            created_at=now,
        ))
        changed += 1

    if changed == 0:
        return submission_view(db, submission.paper_instance_id, unchanged=True)
    db.flush()
    mastery_stats = refresh_student_profiles(db, submission.student_id)["mastery"]
    return submission_view(
        db,
        submission.paper_instance_id,
        mastery_stats=mastery_stats,
        regraded_count=changed,
    )


def revision_history(db: Session, attempt_id: UUID) -> list[AttemptRevisionOut]:
    if db.get(Attempt, attempt_id) is None:
        raise LookupError("attempt not found")
    return [AttemptRevisionOut(
        revision_no=row.revision_no, before_state=row.before_state,
        after_state=row.after_state, operator_type=row.operator_type,
        operator_id=row.operator_id, reason=row.reason, created_at=row.created_at,
    ) for row in db.scalars(
        select(AttemptRevision).where(AttemptRevision.attempt_id == attempt_id)
        .order_by(AttemptRevision.revision_no)
    )]


def grading_queue(db: Session, *, offset: int = 0, limit: int = 100,
                  status: str | None = None,
                  class_id: UUID | None = None,
                  assignment_id: UUID | None = None) -> GradingQueueOut:
    item_counts = (
        select(
            PaperInstanceItem.paper_instance_id.label("paper_id"),
            func.count(PaperInstanceItem.id).label("item_count"),
        )
        .group_by(PaperInstanceItem.paper_instance_id)
        .subquery()
    )
    pending_counts = (
        select(
            Attempt.submission_id.label("submission_id"),
            func.count(Attempt.id).label("pending_count"),
        )
        .where(Attempt.grade_status == "needs_review")
        .group_by(Attempt.submission_id)
        .subquery()
    )
    pending = func.coalesce(pending_counts.c.pending_count, 0)
    query = (
        select(
            PaperInstance, Assignment, SchoolClass, Student, Submission,
            func.coalesce(item_counts.c.item_count, 0), pending,
        )
        .join(Assignment, Assignment.id == PaperInstance.assignment_id)
        .outerjoin(SchoolClass, SchoolClass.id == Assignment.class_id)
        .join(Student, Student.id == PaperInstance.student_id)
        .outerjoin(Submission, Submission.paper_instance_id == PaperInstance.id)
        .outerjoin(item_counts, item_counts.c.paper_id == PaperInstance.id)
        .outerjoin(
            pending_counts,
            pending_counts.c.submission_id == Submission.id,
        )
        .where(
            PaperInstance.status == "published",
            or_(PaperInstance.invalidated_at.is_(None), Submission.id.is_not(None)),
        )
    )
    if class_id is not None:
        query = query.where(Assignment.class_id == class_id)
    if assignment_id is not None:
        query = query.where(Assignment.id == assignment_id)
    if status == "unsubmitted":
        query = query.where(Submission.id.is_(None))
    elif status == "needs_review":
        query = query.where(Submission.id.is_not(None), pending > 0)
    elif status == "completed":
        query = query.where(Submission.id.is_not(None), pending == 0)
    total = int(db.scalar(select(func.count()).select_from(
        query.order_by(None).subquery()
    )) or 0)
    rows = db.execute(
        query.order_by(PaperInstance.published_at.desc(), PaperInstance.id)
        .offset(offset).limit(limit)
    ).all()
    output = []
    for paper, assignment, school_class, student, submission, item_count, pending_count in rows:
        grade_status = (
            "unsubmitted" if submission is None
            else "needs_review" if pending_count else "completed"
        )
        output.append(GradingQueueItem(
            paper_instance_id=paper.id, assignment_id=assignment.id,
            assignment_title=assignment.title,
            class_id=assignment.class_id,
            class_name=school_class.name if school_class else student.class_name,
            student_id=student.id,
            student_code=student.student_code, student_name=student.display_name,
            version_no=paper.version_no, instance_code=paper.instance_code or "",
            is_active=paper.invalidated_at is None,
            invalidation_type=paper.invalidation_type, grading_status=grade_status,
            item_count=int(item_count), needs_review_count=int(pending_count),
            submitted_at=submission.submitted_at if submission else None,
        ))
    return GradingQueueOut(items=output, total=total)


def grading_assignment_queue(db: Session, *, offset: int = 0, limit: int = 50,
                             status: str | None = None,
                             class_id: UUID | None = None) -> GradingAssignmentQueueOut:
    """Paginate published assignments, never individual students before grouping.

    Counts use the same visible versions as grading_queue, including submitted
    historical papers. Historical versions are explicitly counted separately.
    """
    pending_counts = (
        select(Attempt.submission_id.label("submission_id"),
               func.count(Attempt.id).label("pending_count"))
        .where(Attempt.grade_status == "needs_review")
        .group_by(Attempt.submission_id).subquery()
    )
    pending = func.coalesce(pending_counts.c.pending_count, 0)
    unsubmitted = func.sum(case((Submission.id.is_(None), 1), else_=0))
    needs_review = func.sum(case((Submission.id.is_not(None) & (pending > 0), 1), else_=0))
    completed = func.sum(case((Submission.id.is_not(None) & (pending == 0), 1), else_=0))
    query = (
        select(
            Assignment.id.label("assignment_id"), Assignment.title.label("assignment_title"),
            Assignment.class_id, SchoolClass.name.label("class_name"),
            func.count(func.distinct(Student.id)).label("student_count"),
            func.count(PaperInstance.id).label("paper_count"),
            unsubmitted.label("unsubmitted_count"), needs_review.label("needs_review_count"),
            completed.label("completed_count"),
            func.sum(case((PaperInstance.invalidated_at.is_not(None), 1), else_=0)).label("history_count"),
            func.max(PaperInstance.published_at).label("latest_published_at"),
        )
        .select_from(PaperInstance)
        .join(Assignment, Assignment.id == PaperInstance.assignment_id)
        .outerjoin(SchoolClass, SchoolClass.id == Assignment.class_id)
        .join(Student, Student.id == PaperInstance.student_id)
        .outerjoin(Submission, Submission.paper_instance_id == PaperInstance.id)
        .outerjoin(pending_counts, pending_counts.c.submission_id == Submission.id)
        .where(PaperInstance.status == "published",
               or_(PaperInstance.invalidated_at.is_(None), Submission.id.is_not(None)))
        .group_by(Assignment.id, SchoolClass.id)
    )
    if class_id is not None:
        query = query.where(Assignment.class_id == class_id)
    if status == "unsubmitted":
        query = query.having(unsubmitted > 0)
    elif status == "needs_review":
        query = query.having(needs_review > 0)
    elif status == "completed":
        query = query.having(completed == func.count(PaperInstance.id))
    total = int(db.scalar(select(func.count()).select_from(query.subquery())) or 0)
    rows = db.execute(query.order_by(func.max(PaperInstance.published_at).desc(), Assignment.id)
                      .offset(offset).limit(limit)).mappings().all()
    return GradingAssignmentQueueOut(
        items=[GradingAssignmentItem(**row) for row in rows], total=total,
    )
