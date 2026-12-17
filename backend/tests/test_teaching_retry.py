"""Offline provider responses exercise durable retries and partial grading."""
from copy import deepcopy
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from app.models import Assignment, AssignmentGradingJob, AssessmentCall, AssessmentTask, Attempt, PaperInstance, PaperInstanceItem, Submission, VisionPageCall, VisionPageTask, AnswerUploadImage
from app.schemas.answer_uploads import AnswerUploadAction, UploadAndGradeRequest
from app.schemas.submissions import AttemptReviewRequest
from app.services import assessment_worker, answer_upload_worker, assignment_grading, submission_workflow, vision_page_worker
from app.services.assessment import now
from app.services.equivalence_bailian import ProviderResult
from app.services.vision_bailian import VisionProviderResult
from tests.test_assignment_grading import real_context, context, base_context, photos, start, tick, read, complete_vision, finish


KNOWN = {"synthetic": False, "usage_status": "known", "cost_cny": 0}


class BrokenPage:
    def __init__(self, code="MODEL_SCHEMA_INVALID", usage=None):
        self.code, self.usage = code, usage or KNOWN

    def invoke(self, request, **kwargs):
        return VisionProviderResult(raw="offline", content=None, error=self.code, usage=self.usage)


def test_page_retry_is_delayed_shared_and_limited_to_three_calls(real_context):
    db, factory, _, _, _ = real_context
    photos(real_context); run_id, _ = start(real_context); tick(real_context)
    for number in range(1, 4):
        assert vision_page_worker.process_one(factory, BrokenPage())
        db.expire_all(); task = db.scalar(select(VisionPageTask))
        assert task.attempt_count == number
        assert db.scalar(select(func.count()).select_from(VisionPageCall)) == number
        if number < 3:
            assert task.status == "queued" and task.next_attempt_at > now()
            assert read(real_context, run_id)["workflow_status"] == "retrying"
            assert not vision_page_worker.process_one(factory, BrokenPage())
            task.next_attempt_at = now() - timedelta(seconds=1); db.commit()
        else:
            assert task.status == "failed"
    tick(real_context)
    assert read(real_context, run_id)["status"] == "needs_attention"
    assert db.scalar(select(func.count()).select_from(Submission)) == 0


@pytest.mark.parametrize("code,usage", [
    ("MODEL_TIMEOUT", {"synthetic": False, "usage_status": "unknown", "cost_cny": None}),
    ("VISION_BUDGET_EXHAUSTED", KNOWN), ("MODEL_AUTH_FAILED", KNOWN),
])
def test_unknown_cost_budget_and_credentials_stop_without_automatic_retry(real_context, code, usage):
    db, factory, _, _, _ = real_context
    photos(real_context); start(real_context); tick(real_context)
    assert vision_page_worker.process_one(factory, BrokenPage(code, usage))
    db.expire_all(); task = db.scalar(select(VisionPageTask))
    assert task.status == "failed" and task.attempt_count == 1
    assert not vision_page_worker.process_one(factory, BrokenPage())
    assert db.scalar(select(func.count()).select_from(VisionPageCall)) == 1


def test_identity_retry_recovers_without_reuploading_or_new_batch(real_context):
    from tests.test_assignment_answer_uploads import create, transport, identity
    db, factory, paper, _, _ = real_context
    artifact, _ = photos(real_context)
    _, _, _, batch_id = create(real_context, start=False)
    assignment_grading.start_after_upload(db, paper.assignment_id, batch_id,
        UploadAndGradeRequest(external_processing_authorized=True))
    db.commit()
    assert answer_upload_worker.process_one(factory, BrokenPage())
    db.expire_all(); image = db.scalar(select(AnswerUploadImage))
    assert image.status == "queued" and image.attempt_count == 1
    assert not answer_upload_worker.process_one(factory, BrokenPage())
    image.next_attempt_at = now() - timedelta(seconds=1); db.commit()
    assert answer_upload_worker.process_one(factory, transport(identity(paper, artifact)))
    db.expire_all(); db.refresh(image)
    assert image.status == "matched" and image.attempt_count == 2


def test_text_retry_keeps_task_and_input_binding(real_context):
    from app.services import assessment
    db, factory, _, _, _ = real_context
    photos(real_context); start(real_context); tick(real_context)
    complete_vision(real_context); tick(real_context); tick(real_context)
    tasks = list(db.scalars(select(AssessmentTask).order_by(AssessmentTask.id)))
    assert tasks
    selected = tasks[0]
    for task in tasks[1:]:
        task.status = "cancelled"
    db.commit()
    class Adapter:
        def invoke(self, request, **kwargs):
            return ProviderResult(raw="offline", content=None, usage=KNOWN, error="MODEL_RATE_LIMITED")
    assert assessment_worker.process_one(factory, Adapter())
    db.expire_all(); db.refresh(selected)
    assert selected.status == "queued" and selected.attempt_count == 1
    assert assessment.binding_error(db, selected) is None
    assert not assessment_worker.process_one(factory, Adapter())
    assert db.scalar(select(func.count()).select_from(AssessmentCall)) == 1


def test_partial_question_does_not_block_other_question_and_manual_verdict_clears_issue(real_context):
    db, factory, original, original_item, question = real_context
    assignment = Assignment(title="Partial grading fixture", chapter_code="s1")
    db.add(assignment); db.flush()
    paper = PaperInstance(assignment_id=assignment.id, student_id=original.student_id,
        version_no=1, status="draft", instance_code="PARTIAL-" + uuid4().hex[:20])
    db.add(paper); db.flush()
    payload = {key: deepcopy(getattr(original_item, key)) for key in ("question_snapshot", "options_snapshot", "answer_snapshot", "answer_rule_snapshot", "knowledge_point_snapshot", "selection_audit")}
    item, other = [PaperInstanceItem(paper_instance_id=paper.id, question_id=original_item.question_id, order_no=number,
        **deepcopy(payload)) for number in (3, 4)]
    db.add_all([item, other]); db.flush()
    paper.status, paper.published_at = "published", now()
    db.commit()
    current = (db, factory, paper, item, question)
    photos(current); run_id, _ = start(current); tick(current)
    complete_vision(current, illegible=True)
    finish(current)
    result = read(current, run_id)
    assert result["status"] == "needs_attention" and result["graded_count"] == 1
    attempts = {a.paper_instance_item_id: a for a in db.scalars(select(Attempt))}
    unresolved, confirmed = attempts[item.id], attempts[other.id]
    assert unresolved.grade_status == "needs_review" and unresolved.is_correct is None
    assert confirmed.is_correct is True and confirmed.grade_status == "auto_confirmed"
    before = deepcopy(unresolved.student_answer)
    assert result["jobs"][0]["issues"][0]["order_no"] == 3
    job = db.scalar(select(AssignmentGradingJob).where(AssignmentGradingJob.paper_instance_id == paper.id))
    job.status = "skipped"; db.commit()
    reused = read(current, run_id)
    assert reused["status"] == "needs_attention" and reused["attention_count"] == 1
    assert reused["jobs"][0]["issues"]
    job.status = "needs_attention"; db.commit()
    submission_workflow.review_attempt(db, unresolved.id, AttemptReviewRequest(action="confirm",
        expected_revision_no=unresolved.revision_no, is_correct=True, actor="fixture", reason="人工判分"))
    db.commit()
    assert unresolved.student_answer == before
    result = read(current, run_id)
    assert result["status"] == "completed" and result["attention_count"] == 0
    assert result["jobs"][0]["issues"] == []
    assert result["jobs"][0]["summary"]["needs_review_count"] == 0


def test_missing_page_is_unresolved_and_never_fabricated_as_blank(real_context):
    from tests.test_stage6_s3_vision_pages import prepared
    from tests.test_stage6_s3_pages import picture, mutation
    from app.services import answer_pages
    db, factory, paper, artifact, view = prepared(real_context, many=True, complete=False, grading_ready=True)
    answer_pages.upload_image(db, paper.id, artifact.id, 1, mutation(view["revision_no"]), picture())
    db.commit()
    current = (db, factory, paper, real_context[3], real_context[4])
    run_id, _ = start(current); tick(current); complete_vision(current)
    tick(current); tick(current)
    result = read(current, run_id)
    assert result["status"] == "needs_attention" and result["graded_count"] == 1
    attempt = db.scalar(select(Attempt))
    assert attempt.is_correct is None and attempt.grade_status == "needs_review"
    assert any(unit["page_no"] == 2 for unit in attempt.grading_details["recognition_issues"])
    assert result["jobs"][0]["pages"][1]["status"] == "missing"


def test_explicit_photo_choice_resumes_the_linked_grading_without_a_second_start(real_context):
    from tests.test_assignment_answer_uploads import create, transport, identity
    from tests.test_stage6_s3_pages import picture
    from app.services import answer_uploads
    db, factory, paper, _, _ = real_context
    artifact, _ = photos(real_context)
    _, _, _, batch_id = create(real_context, [picture((1, 2, 3)), picture((4, 5, 6))], start=False)
    response = assignment_grading.start_after_upload(db, paper.assignment_id, batch_id,
        UploadAndGradeRequest(external_processing_authorized=True))
    run_id = UUID(response["grading_run_id"])
    db.commit()
    adapter = transport(identity(paper, artifact))
    assert answer_upload_worker.process_one(factory, adapter)
    assert answer_upload_worker.process_one(factory, adapter)
    db.expire_all(); tick(real_context)
    assert read(real_context, run_id)["status"] == "needs_attention"
    batch = answer_uploads.batch_view(db, paper.assignment_id, batch_id)
    image = next(image for image in batch["images"] if image["can_use"])
    answer_uploads.image_action(db, paper.assignment_id, batch_id, UUID(image["id"]), "use",
        AnswerUploadAction(expected_revision_no=image["revision_no"]))
    db.commit()
    assert read(real_context, run_id)["status"] == "running"
    tick(real_context)
    assert db.scalar(select(func.count()).select_from(VisionPageTask)) == 1
