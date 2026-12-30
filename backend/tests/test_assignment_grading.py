"""Offline class-level grading; real-provider records are fabricated fixtures."""
from copy import deepcopy
from datetime import timedelta
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from pydantic import SecretStr
import pytest
from sqlalchemy import func, select, update

from app.core.config import get_settings
from app.core.database import engine, get_db
from app.main import app
from app.models import (
    AnswerTranscription, AnswerUploadBatch, AnswerUploadImage, AssessmentTask, Assignment,
    AssignmentGradingJob, AssignmentGradingRun, Attempt, AttemptRevision,
    StudentMastery, Submission, VisionPageCall, VisionPageTask, BusinessAuditEvent,
)
from app.schemas.answer_pages import CreatePageCollection
from app.schemas.assignment_grading import AssignmentGradingAction, StartAssignmentGrading
from app.schemas.submissions import AttemptReviewRequest
from app.services import answer_pages, assignment_grading as service, assignment_grading_worker as worker
from app.services import submission_workflow as grading, vision_pages
from app.services.answer_card_artifacts import create_artifact
from app.services.assessment import AssessmentProblem, now
from app.services.vision_page_protocol import identity_check
from tests.test_assignment_answer_uploads import second_paper
from tests.test_stage6_s1 import protected_counts
from tests.test_stage6_s3_pages import mutation, picture
from tests.test_stage6_s3_vision_pages import response_for
from tests.test_stage6_s5 import base_context, context, complete as complete_equivalence


@pytest.fixture(autouse=True)
def isolated():
    assert engine.url.database.endswith("_test"), "automatic grading requires an isolated test database"


@pytest.fixture
def real_context(context, monkeypatch):
    # The S5 fixture's catalog lambda captures a Session-bound ORM object.
    # Freeze it before opening worker sessions on the shared test connection.
    from app.services import knowledge_catalog
    catalog = deepcopy(knowledge_catalog.formal_kps_by_code())
    monkeypatch.setattr(knowledge_catalog, "formal_kps_by_code", lambda: catalog)
    for key, value in {
        "stage6_vision_provider": "bailian", "stage6_vision_api_key": SecretStr("offline-vision-fixture"),
        "stage6_vision_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "stage6_vision_model": "qwen3.8-flash", "stage6_equivalence_provider": "bailian",
        "stage6_equivalence_api_key": SecretStr("offline-text-fixture"),
        "stage6_equivalence_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "stage6_equivalence_model": "qwen3.7-flash",
    }.items():
        monkeypatch.setattr(get_settings(), key, value)
    return context


def photos(context, paper=None):
    db, _, original, _, _ = context
    paper = paper or original
    artifact, _ = create_artifact(db, paper.id, paper.version_no)
    view = answer_pages.create_collection(db, paper.id, artifact.id, CreatePageCollection(
        artifact_code=artifact.artifact_code, instance_code=paper.instance_code, expected_version_no=paper.version_no))
    for number in range(1, artifact.total_pages + 1):
        view = answer_pages.upload_image(db, paper.id, artifact.id, number, mutation(view["revision_no"]), picture())
    db.commit()
    return artifact, view


def start(context, request=None):
    db, _, paper, _, _ = context
    request = request or StartAssignmentGrading(operation_id=uuid4(), external_processing_authorized=True)
    result = service.start(db, paper.assignment_id, request)
    db.commit()
    return UUID(result["id"]), request


def tick(context, paper=None):
    db, factory, original, _, _ = context
    paper = paper or original
    db.execute(update(AssignmentGradingJob).where(AssignmentGradingJob.status.in_(service.ACTIVE))
        .values(next_poll_at=now() + timedelta(days=1)))
    db.execute(update(AssignmentGradingJob).where(AssignmentGradingJob.paper_instance_id == paper.id,
        AssignmentGradingJob.status.in_(service.ACTIVE)).values(next_poll_at=now() - timedelta(seconds=1)))
    db.commit()
    result = worker.process_one(factory)
    db.expire_all()
    return result


def read(context, run_id):
    db, _, paper, _, _ = context
    db.expire_all()
    return service.run_view(db, paper.assignment_id, run_id)


def complete_vision(context, *, values=None, unknown=False, illegible=False, unreadable=None, real_call=True, late=False, synthetic=False):
    db = context[0]
    values = values or {1: "一样", 2: "负数", 3: "+30"}
    for task in db.scalars(select(VisionPageTask).where(VisionPageTask.status == "queued")):
        parsed = response_for(task)
        for answer, slot in zip(parsed["answers"], task.snapshot["slots"], strict=True):
            text = values.get(slot["subquestion_no"])
            answer.update(recognition_status="blank" if text is None else "readable", answer=text)
        if unknown:
            parsed["observed_identity"]["artifact_code"] = None
        if illegible or unreadable:
            parsed["answers"][0].update(recognition_status=unreadable or "illegible", answer=None)
        task.status, task.completed_at = "needs_review", now()
        task.result = {**parsed, "identity_check": identity_check(parsed, task.snapshot["expected_identity"]), "synthetic": False}
        if real_call:
            db.add(VisionPageCall(task_id=task.id, call_no=1, lease_token=uuid4(), status="succeeded",
                raw_response="offline fixture", parsed_response=deepcopy(parsed), late_response=late,
                usage={"synthetic": synthetic, "usage_status": "known", "cost_cny": 0},
                started_at=now(), completed_at=now()))
    db.commit()


def finish(context, *, verdict="equivalent", paper=None):
    db, _, original, _, _ = context
    paper = paper or original
    tick(context, paper)  # Submit complete visual answers.
    tick(context, paper)  # Schedule text tasks.
    complete_equivalence(db, paper, verdict=verdict)
    db.commit()
    tick(context, paper)  # Adopt all definite results.


def test_one_action_runs_extraction_grading_and_profiles_without_teacher_confirmations(real_context):
    db, _, paper, item, _ = real_context
    artifact, _ = photos(real_context)
    run_id, request = start(real_context)
    tick(real_context)
    task = db.scalar(select(VisionPageTask))
    assert not task.snapshot["external_images_reviewed"]
    assert task.snapshot["external_processing_authorization"]["grading_run_id"] == str(run_id)
    complete_vision(real_context)
    finish(real_context)
    result = read(real_context, run_id)
    assert result["status"] == "completed" and result["completed_count"] == result["graded_count"] == 1
    attempt = db.scalar(select(Attempt).where(Attempt.paper_instance_item_id == item.id))
    assert attempt.grade_status == "auto_confirmed" and attempt.is_correct is True and not attempt.manual_override
    assert attempt.grading_details["recognition_reviewed"] is False
    assert attempt.grading_details["recognition_accepted_automatically"] is True
    assert attempt.grading_details["equivalence_review"]["adoption_mode"] == "automatic"
    head = db.scalar(select(AnswerTranscription).where(AnswerTranscription.collection_id ==
        vision_pages._context(db, paper.id, artifact.id)[2].id))
    assert head.confirmed_page_nos == [] and head.submission_id == attempt.submission_id
    assert all(revision.operator_type == "system" for revision in db.scalars(select(AttemptRevision)
        .where(AttemptRevision.attempt_id == attempt.id)))
    mastery = db.scalar(select(StudentMastery).where(StudentMastery.student_id == paper.student_id))
    assert mastery.attempt_count == mastery.correct_count == 1
    events = list(db.scalars(select(BusinessAuditEvent).where(BusinessAuditEvent.object_id == paper.id,
        BusinessAuditEvent.action == "grading_job_completed")))
    assert len(events) == 1
    before = protected_counts(db)
    assert service.start(db, paper.assignment_id, request)["id"] == str(run_id)
    tick(real_context)
    assert protected_counts(db) == before


def test_repeated_new_click_while_running_returns_same_run_and_does_not_duplicate_tasks(real_context):
    db, _, paper, _, _ = real_context
    photos(real_context)
    run_id, _ = start(real_context)
    again, _ = start(real_context)
    assert again == run_id
    tick(real_context); tick(real_context)
    assert db.scalar(select(func.count()).select_from(AssignmentGradingRun)) == 1
    assert db.scalar(select(func.count()).select_from(VisionPageTask)) == 1


def test_rule_only_answers_finish_without_text_calls(real_context):
    db, _, _, item, _ = real_context
    photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context)
    complete_vision(real_context, values={1: "相等", 2: "负", 3: "30"})
    tick(real_context); tick(real_context)
    assert read(real_context, run_id)["status"] == "completed"
    assert db.scalar(select(func.count()).select_from(AssessmentTask)) == 0
    assert db.scalar(select(Attempt).where(Attempt.paper_instance_item_id == item.id)).is_correct is True


def test_text_pending_and_uncertain_are_not_scored_as_wrong(real_context):
    db, _, paper, item, _ = real_context
    photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context); complete_vision(real_context)
    tick(real_context)
    attempt = db.scalar(select(Attempt).where(Attempt.paper_instance_item_id == item.id))
    assert attempt.is_correct is None and attempt.grade_status == "needs_review"
    assert db.scalar(select(StudentMastery).where(StudentMastery.student_id == paper.student_id)) is None
    tick(real_context)
    complete_equivalence(db, paper, verdict="uncertain"); db.commit()
    tick(real_context)
    result = read(real_context, run_id)
    assert result["status"] == "needs_attention" and result["graded_count"] == 1
    db.refresh(attempt)
    assert attempt.is_correct is None and attempt.grade_status == "needs_review"


@pytest.mark.parametrize("options", [{"unknown": True}, {"illegible": True}, {"unreadable": "ambiguous"},
                                      {"unreadable": "missing"}, {"real_call": False}, {"late": True}, {"synthetic": True}])
def test_unverified_pages_never_grade_and_unreadable_units_require_manual_verdict(real_context, options):
    db = real_context[0]
    photos(real_context)
    run_id, _ = start(real_context)
    before = protected_counts(db)
    tick(real_context); complete_vision(real_context, **options); tick(real_context)
    result = read(real_context, run_id)
    if options.get("illegible") or options.get("unreadable"):
        tick(real_context)
        result = read(real_context, run_id)
        assert result["status"] == "needs_attention" and result["graded_count"] == 1
        attempt = db.scalar(select(Attempt))
        assert attempt.grade_status == "needs_review" and attempt.is_correct is None
        assert attempt.grading_details["recognition_issues"]
        reason = {"ambiguous": "涂改答案无法辨认", "missing": "作答区域未拍全"}.get(options.get("unreadable"), "字迹无法辨认")
        page = result["jobs"][0]["pages"][0]
        assert page["error_code"] == "ANSWERS_UNREADABLE"
        assert f"第 1 页 · 第 3 题（1）第 1 空：{reason}" in page["error_message"]
        assert result["jobs"][0]["issues"][0]["order_no"] == 3
        return
    assert result["status"] == "needs_attention" and result["graded_count"] == 0
    assert protected_counts(db) == before


def test_explicit_blank_is_graded_but_missing_photos_are_not(real_context):
    db, _, _, item, _ = real_context
    photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context); complete_vision(real_context, values={1: None, 2: None, 3: None})
    tick(real_context); tick(real_context)
    attempt = db.scalar(select(Attempt).where(Attempt.paper_instance_item_id == item.id))
    assert read(real_context, run_id)["status"] == "completed"
    assert attempt.student_answer is None and attempt.is_correct is False


def test_missing_student_does_not_block_ready_classmate_and_can_resume_after_upload(real_context):
    db = real_context[0]
    second, _ = second_paper(real_context)
    photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context); complete_vision(real_context); finish(real_context)
    result = read(real_context, run_id)
    assert result["status"] == "needs_attention" and result["completed_count"] == result["attention_count"] == 1
    assert db.scalar(select(Submission).where(Submission.paper_instance_id == second.id)) is None
    photos(real_context, second)
    assert service.resume_ready_photo_jobs(db)
    db.commit()
    tick(real_context, second); complete_vision(real_context); finish(real_context, paper=second)
    assert read(real_context, run_id)["completed_count"] == 2
    assert db.scalar(select(func.count()).select_from(Submission)) == 2


def test_changed_photo_stops_frozen_job_and_retry_uses_new_input(real_context):
    db, _, paper, _, _ = real_context
    artifact, view = photos(real_context)
    run_id, _ = start(real_context)
    answer_pages.upload_image(db, paper.id, artifact.id, 1, mutation(view["revision_no"]), picture((99, 20, 20)))
    db.commit(); tick(real_context)
    result = read(real_context, run_id)
    assert result["jobs"][0]["error_code"] == "PAGE_INPUT_CHANGED"
    assert db.scalar(select(func.count()).select_from(VisionPageTask)) == 0
    service.action(db, paper.assignment_id, run_id, "retry", AssignmentGradingAction(expected_revision_no=result["revision_no"]))
    db.commit(); tick(real_context)
    assert db.scalar(select(func.count()).select_from(VisionPageTask)) == 1


def test_teacher_changes_while_text_pending_are_preserved(real_context):
    db, _, paper, item, _ = real_context
    photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context); complete_vision(real_context); tick(real_context); tick(real_context)
    attempt = db.scalar(select(Attempt).where(Attempt.paper_instance_item_id == item.id))
    grading.review_attempt(db, attempt.id, AttemptReviewRequest(expected_revision_no=attempt.revision_no,
        action="confirm", is_correct=False, actor="fixture-teacher", reason="人工核对为错误"))
    db.commit(); tick(real_context)
    result = read(real_context, run_id)
    # A manual verdict protects this question without stopping the paper.
    assert result["jobs"][0]["status"] == "completed"
    assert result["jobs"][0]["error_code"] is None
    job = db.scalar(select(AssignmentGradingJob).where(AssignmentGradingJob.run_id == run_id))
    assert job.status == "completed" and job.error_code is None
    assert any(event["action"] == "preserve_manual_verdicts" for event in job.action_history)
    db.refresh(attempt)
    assert attempt.grade_status == "teacher_confirmed" and attempt.is_correct is False


def test_stop_cancels_owned_queued_calls_without_grading(real_context):
    db, _, paper, _, _ = real_context
    photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context)
    result = read(real_context, run_id)
    stopped = service.action(db, paper.assignment_id, run_id, "cancel", AssignmentGradingAction(expected_revision_no=result["revision_no"]))
    db.commit()
    assert stopped["status"] == "cancelled" and stopped["cancelled_count"] == 1
    assert db.scalar(select(VisionPageTask)).status == "cancelled"
    assert not tick(real_context)
    assert db.scalar(select(func.count()).select_from(Submission)) == 0


def test_fake_mode_and_in_progress_identity_matching_block_start(real_context, monkeypatch):
    db, _, paper, _, _ = real_context
    photos(real_context)
    monkeypatch.setattr(get_settings(), "stage6_vision_provider", "fake")
    with pytest.raises(AssessmentProblem, match="真实视觉"):
        start(real_context)
    monkeypatch.setattr(get_settings(), "stage6_vision_provider", "bailian")
    db.add(AnswerUploadBatch(assignment_id=paper.assignment_id, operation_id=uuid4(), expected_count=1,
        status="running", provider_config={}, external_images_reviewed=True, authorized_at=now()))
    db.flush()
    with pytest.raises(AssessmentProblem, match="匹配"):
        start(real_context)


def test_scope_and_read_only_progress_do_not_trigger_calls_or_grades(real_context):
    db, _, paper, _, _ = real_context
    photos(real_context)
    run_id, _ = start(real_context)
    other = Assignment(title="其他作业", chapter_code="s1")
    db.add(other); db.flush()
    with pytest.raises(AssessmentProblem) as error:
        service.run_view(db, other.id, run_id)
    assert error.value.status_code == 404
    before = protected_counts(db)
    for _ in range(3):
        service.overview(db, paper.assignment_id)
        read(real_context, run_id)
    assert protected_counts(db) == before
    assert db.scalar(select(func.count()).select_from(VisionPageTask)) == 0


def test_api_requires_explicit_authorization_and_exposes_durable_progress(real_context):
    db, _, paper, _, _ = real_context
    photos(real_context)
    app.dependency_overrides[get_db] = lambda: db
    try:
        client = TestClient(app)
        prefix = f"/api/v1/internal/stage6/assignments/{paper.assignment_id}/grading"
        assert client.get(prefix).json()["ready_count"] == 1
        assert client.post(prefix + "/runs", json={"operation_id": str(uuid4())}).status_code == 422
        response = client.post(prefix + "/runs", json={"operation_id": str(uuid4()), "external_processing_authorized": True})
        assert response.status_code == 201, response.text
        assert client.get(prefix + "/runs/" + response.json()["id"]).json()["pending_count"] == 1
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_uncertain_result_can_be_explicitly_rerun_without_duplicate_submission(real_context):
    db, _, paper, _, _ = real_context
    photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context); complete_vision(real_context); finish(real_context, verdict="uncertain")
    result = read(real_context, run_id)
    original_submission = result["jobs"][0]["submission_id"]
    service.action(db, paper.assignment_id, run_id, "retry", AssignmentGradingAction(expected_revision_no=result["revision_no"]))
    db.commit()
    # Complete only the new generation; old call receipts remain untouched.
    tasks = list(db.scalars(select(AssessmentTask).where(AssessmentTask.status == "queued")))
    assert tasks and all(task.rerun_of is not None for task in tasks)
    for task in tasks:
        task.status = "succeeded"
        from app.models import AssessmentCall
        task.result = {"schema_version": "stage6-equivalence-response-v2", "request_id": task.request_payload["request_id"],
            "verdict": "equivalent", "reason_code": "contextual_match", "explanation": "离线重试夹具"}
        db.add(AssessmentCall(task_id=task.id, call_no=1, lease_token=uuid4(), status="succeeded",
            parsed_response=deepcopy(task.result), usage={"synthetic": False, "usage_status": "known", "cost_cny": 0},
            started_at=now(), completed_at=now()))
    db.commit(); tick(real_context)
    final = read(real_context, run_id)
    assert final["status"] == "completed", [(job["error_code"], job["error_message"]) for job in final["jobs"]]
    assert final["jobs"][0]["submission_id"] == original_submission
    assert db.scalar(select(func.count()).select_from(Submission)) == 1


def test_reextract_unconfirmed_identity_preserves_original_authorization(real_context):
    db, _, paper, _, _ = real_context
    photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context); complete_vision(real_context, unknown=True); tick(real_context)
    result = read(real_context, run_id)
    service.action(db, paper.assignment_id, run_id, "retry", AssignmentGradingAction(expected_revision_no=result["revision_no"]))
    db.commit(); tick(real_context)
    new_task = db.scalar(select(VisionPageTask).where(VisionPageTask.generation == 2))
    assert new_task and new_task.status == "queued"
    assert new_task.snapshot["external_processing_authorization"]["grading_run_id"] == str(run_id)
    assert new_task.snapshot["external_images_reviewed"] is False
    complete_vision(real_context); finish(real_context)
    assert read(real_context, run_id)["status"] == "completed"


def test_retry_reuses_successful_blanks_when_another_blank_has_invalid_response(real_context):
    from app.models import AssessmentCall
    db, _, paper, _, _ = real_context
    photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context); complete_vision(real_context); tick(real_context); tick(real_context)
    good, bad = complete_equivalence(db, paper)
    good_id, good_result = good.id, deepcopy(good.result)
    bad.status, bad.error_code, bad.result = "failed", "MODEL_SCHEMA_INVALID", None
    bad_call = db.scalar(select(AssessmentCall).where(AssessmentCall.task_id == bad.id))
    bad_call.status, bad_call.error_code, bad_call.parsed_response = "failed", "MODEL_SCHEMA_INVALID", None
    db.commit(); tick(real_context)
    result = read(real_context, run_id)
    assert result["status"] == "needs_attention"
    submission_id = result["jobs"][0]["submission_id"]

    service.action(db, paper.assignment_id, run_id, "retry",
        AssignmentGradingAction(expected_revision_no=result["revision_no"]))
    db.commit()
    queued = list(db.scalars(select(AssessmentTask).where(AssessmentTask.status == "queued")))
    assert len(queued) == 1 and queued[0].rerun_of == bad.id
    assert db.scalar(select(func.count()).select_from(AssessmentTask)) == 3
    assert db.get(AssessmentTask, good_id).result == good_result
    assert db.scalar(select(func.count()).select_from(AssessmentCall).where(AssessmentCall.task_id == good_id)) == 1

    task = queued[0]
    task.status, task.completed_at = "succeeded", now()
    task.result = {"schema_version": "stage6-equivalence-response-v2", "request_id": task.request_payload["request_id"],
        "verdict": "equivalent", "reason_code": "contextual_match", "explanation": "离线重试夹具"}
    db.add(AssessmentCall(task_id=task.id, call_no=1, lease_token=uuid4(), status="succeeded",
        parsed_response=deepcopy(task.result), usage={"synthetic": False, "usage_status": "known", "cost_cny": 0},
        started_at=now(), completed_at=now()))
    db.commit(); tick(real_context)
    final = read(real_context, run_id)
    assert final["status"] == "completed", final["jobs"]
    assert final["jobs"][0]["submission_id"] == submission_id
    assert db.scalar(select(func.count()).select_from(Submission)) == 1
    assert db.scalar(select(func.count()).select_from(AssessmentCall)) == 3
    db.refresh(bad_call)
    assert bad_call.status == "failed" and bad_call.error_code == "MODEL_SCHEMA_INVALID"


@pytest.mark.parametrize("limit", ["stage6_vision_max_calls", "stage6_vision_max_budget_cny"])
def test_vision_budget_failure_can_resume_only_after_explicit_retry(real_context, monkeypatch, limit):
    from app.services import vision_page_worker
    db, factory, paper, _, _ = real_context
    photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context)
    original_limit = getattr(get_settings(), limit)
    monkeypatch.setattr(get_settings(), limit, 0)
    assert vision_page_worker.claim_one(factory) is None
    tick(real_context)
    result = read(real_context, run_id)
    assert result["jobs"][0]["error_code"] == "VISION_BUDGET_EXHAUSTED"
    page = result["jobs"][0]["pages"][0]
    assert page["status"] == "failed" and page["error_code"] == "VISION_BUDGET_EXHAUSTED"
    assert "视觉识别次数或费用额度不足" in page["error_message"]
    assert "对应异常项重试" in page["error_message"] and "无需重新上传照片" in page["error_message"]
    assert page["error_message"] == result["jobs"][0]["error_message"]
    assert page["can_retry"]
    assert db.scalar(select(func.count()).select_from(VisionPageCall)) == 0
    assert db.scalar(select(VisionPageTask)).attempt_count == 0
    monkeypatch.setattr(get_settings(), limit, original_limit)
    tick(real_context)
    assert db.scalar(select(VisionPageTask)).status == "failed"
    service.action(db, paper.assignment_id, run_id, "retry", AssignmentGradingAction(expected_revision_no=result["revision_no"]))
    db.commit(); tick(real_context); complete_vision(real_context); finish(real_context)
    assert read(real_context, run_id)["status"] == "completed"


def test_existing_grade_is_skipped_without_overwriting_or_recounting_profiles(real_context):
    db, _, paper, _, _ = real_context
    photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context); complete_vision(real_context); finish(real_context)
    before = protected_counts(db)
    second, _ = second_paper(real_context)
    photos(real_context, second)
    new_run, _ = start(real_context)
    result = read(real_context, new_run)
    assert result["skipped_count"] == 1 and result["pending_count"] == 1
    assert protected_counts(db) == before
    assert next(job for job in result["jobs"] if job["paper_instance_id"] == str(paper.id))["status"] == "skipped"


def test_upload_and_grade_persists_handoff_and_completes_without_second_click(real_context):
    from app.schemas.answer_uploads import UploadAndGradeRequest
    from app.services import answer_upload_worker, answer_uploads
    from tests.test_assignment_answer_uploads import create, identity, transport
    db, factory, paper, _, _ = real_context
    artifact, _ = create_artifact(db, paper.id, paper.version_no)
    _, _, _, batch_id = create(real_context, start=False)
    request = UploadAndGradeRequest(external_processing_authorized=True)
    started = service.start_after_upload(db, paper.assignment_id, batch_id, request)
    run_id = UUID(started["grading_run_id"])
    db.commit()
    assert service.start_after_upload(db, paper.assignment_id, batch_id, request)["grading_run_id"] == str(run_id)
    assert answer_uploads.batch_view(db, paper.assignment_id, batch_id)["grading_run_id"] == str(run_id)
    db.commit()
    tick(real_context)
    assert db.scalar(select(func.count()).select_from(VisionPageTask)) == 0
    assert db.scalar(select(AssignmentGradingJob)).status == "queued"
    assert answer_upload_worker.process_one(factory, transport(identity(paper, artifact)))
    tick(real_context)
    complete_vision(real_context); finish(real_context)
    assert read(real_context, run_id)["status"] == "completed"
    assert db.scalar(select(func.count()).select_from(AssignmentGradingRun)) == 1


def test_student_upload_scope_rejects_other_students_photo(real_context):
    from app.schemas.answer_uploads import UploadAndGradeRequest
    from app.services import answer_upload_worker, answer_uploads
    from tests.test_assignment_answer_uploads import create, identity, transport
    db, factory, paper, _, _ = real_context
    other, artifact = second_paper(real_context)
    _, _, _, batch_id = create(real_context, start=False)
    request = UploadAndGradeRequest(external_processing_authorized=True, paper_instance_id=paper.id)
    started = service.start_after_upload(db, paper.assignment_id, batch_id, request)
    db.commit()
    assert db.scalar(select(func.count()).select_from(AssignmentGradingJob)) == 1
    with pytest.raises(AssessmentProblem, match="范围"):
        service.start_after_upload(db, paper.assignment_id, batch_id,
            request.model_copy(update={"paper_instance_id": other.id}))
    assert answer_upload_worker.process_one(factory, transport(identity(other, artifact)))
    batch = answer_uploads.batch_view(db, paper.assignment_id, batch_id)
    assert batch["images"][0]["error_code"] == "WRONG_STUDENT"
    from app.models import AnswerPageImage
    assert db.scalar(select(func.count()).select_from(AnswerPageImage)) == 0
    tick(real_context)
    assert read(real_context, UUID(started["grading_run_id"]))["status"] == "needs_attention"
    assert db.scalar(select(func.count()).select_from(Submission)) == 0


def test_legacy_match_without_prior_job_requires_first_grading_authorization(real_context):
    from app.schemas.answer_uploads import UploadAndGradeRequest
    from app.services import answer_upload_worker, answer_uploads
    from tests.test_assignment_answer_uploads import create, identity, transport
    db, factory, paper, _, _ = real_context
    photos(real_context)
    old_run, _ = start(real_context)
    tick(real_context); complete_vision(real_context); finish(real_context)
    assert read(real_context, old_run)["completed_count"] == 1
    original = db.scalar(select(Submission).where(Submission.paper_instance_id == paper.id))
    original_id = original.id
    revisions = _attempt_revisions_for_test(db, original_id)

    other, artifact = second_paper(real_context)

    _, _, _, batch_id = create(real_context, paper=other)
    assert answer_upload_worker.process_one(factory, transport(identity(other, artifact)))
    answer_upload_worker.finalize_ready(factory)
    db.expire_all()
    legacy = answer_uploads.batch_view(db, paper.assignment_id, batch_id)
    assert legacy["status"] == "completed" and legacy["grading_run_id"] is None
    assert not legacy["auto_resume_pending"]
    protected = protected_counts(db)
    summary = answer_uploads.overview(db, paper.assignment_id)
    students = {row["paper_instance_id"]: row for row in summary["students"]}
    assert students[str(paper.id)]["grading_status"] == "completed"
    assert students[str(paper.id)]["submission_id"] == str(original_id)
    assert students[str(other.id)]["collected"] is True
    assert students[str(other.id)]["grading_status"] == "unsubmitted"
    assert protected_counts(db) == protected  # Reading never schedules paid work.

    request = UploadAndGradeRequest(external_processing_authorized=True)
    result = service.start_after_upload(db, paper.assignment_id, batch_id, request)
    run_id = UUID(result["grading_run_id"])
    db.commit()
    assert service.start_after_upload(db, paper.assignment_id, batch_id, request)["grading_run_id"] == str(run_id)
    db.commit()
    tick(real_context)
    tick(real_context, other)
    complete_vision(real_context); finish(real_context, paper=other)
    result = read(real_context, run_id)
    assert result["status"] == "completed"
    assert result["skipped_count"] == 1 and result["completed_count"] == 1
    assert db.scalar(select(Submission.id).where(Submission.paper_instance_id == paper.id)) == original_id
    assert _attempt_revisions_for_test(db, original_id) == revisions
    assert all(row["grading_status"] == "completed" for row in answer_uploads.overview(db, paper.assignment_id)["students"])


def _attempt_revisions_for_test(db, submission_id):
    return {row.id: row.revision_no for row in db.scalars(select(Attempt).where(Attempt.submission_id == submission_id))}


def test_legacy_match_automatically_resumes_existing_authorized_run_and_binds_progress(real_context):
    from app.services import answer_upload_worker, answer_uploads
    from tests.test_assignment_answer_uploads import create, identity, transport
    db, factory, paper, _, _ = real_context
    other, artifact = second_paper(real_context)
    photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context); complete_vision(real_context); finish(real_context)
    assert read(real_context, run_id)["attention_count"] == 1
    original_id = db.scalar(select(Submission.id).where(Submission.paper_instance_id == paper.id))
    revisions = _attempt_revisions_for_test(db, original_id)
    _, _, _, batch_id = create(real_context, paper=other)
    assert answer_upload_worker.process_one(factory, transport(identity(other, artifact)))
    answer_upload_worker.finalize_ready(factory)
    db.expire_all()
    assert answer_uploads.batch_view(db, paper.assignment_id, batch_id)["grading_run_id"] == str(run_id)
    assert read(real_context, run_id)["pending_count"] == 1
    assert not service.resume_photo_jobs(db, paper.assignment_id)  # Duplicate callbacks do not resubmit.
    assert db.scalar(select(func.count()).select_from(AssignmentGradingRun)) == 1
    tick(real_context, other); complete_vision(real_context); finish(real_context, paper=other)
    assert read(real_context, run_id)["completed_count"] == 2
    assert _attempt_revisions_for_test(db, original_id) == revisions


@pytest.mark.parametrize("blocker", ["VISION_BUDGET_EXHAUSTED", "MODEL_USAGE_UNKNOWN", "CONFIG_CHANGED"])
def test_photo_reconciliation_does_not_retry_maintenance_failures(real_context, blocker):
    db, _, paper, _, _ = real_context
    photos(real_context)
    run_id, _ = start(real_context)
    job = db.scalar(select(AssignmentGradingJob).where(AssignmentGradingJob.run_id == run_id))
    service._terminal(job, "needs_attention", blocker, "maintenance required")
    service.update_run(db, run_id)
    db.commit()
    before = protected_counts(db)
    assert not service.resume_ready_photo_jobs(db)
    assert protected_counts(db) == before
    assert db.scalar(select(func.count()).select_from(VisionPageTask)) == 0


@pytest.mark.parametrize("mode", ["unauthorized", "cancelled", "superseded", "upload_cancelled"])
def test_photo_recovery_respects_authorization_and_newer_requests(real_context, mode):
    db, _, paper, _, _ = real_context
    photos(real_context)
    if mode == "upload_cancelled":
        from app.services import answer_uploads
        from app.schemas.answer_uploads import UploadAndGradeRequest
        from tests.test_assignment_answer_uploads import create
        _, _, _, batch_id = create(real_context, start=False)
        result = service.start_after_upload(db, paper.assignment_id, batch_id, UploadAndGradeRequest(external_processing_authorized=True))
        run_id = UUID(result["grading_run_id"])
        answer_uploads.cancel_batch(db, paper.assignment_id, batch_id)
    else:
        run_id, _ = start(real_context)
    job = db.scalar(select(AssignmentGradingJob).where(AssignmentGradingJob.run_id == run_id))
    service._terminal(job, "needs_attention", "COLLECTION_INCOMPLETE", "previously missing")
    service.update_run(db, run_id)
    db.commit()
    run = db.get(AssignmentGradingRun, run_id)
    assert run.status == "needs_attention"
    if mode == "unauthorized":
        run.action_history = [{"action": "legacy_start"}]
    elif mode == "cancelled":
        service.action(db, paper.assignment_id, run_id, "cancel", AssignmentGradingAction(expected_revision_no=run.revision_no))
    elif mode == "superseded":
        newer = service.start(db, paper.assignment_id, StartAssignmentGrading(operation_id=uuid4(), external_processing_authorized=True))
        service.action(db, paper.assignment_id, UUID(newer["id"]), "cancel", AssignmentGradingAction(expected_revision_no=newer["revision_no"]))
    db.commit()
    assert not service.resume_ready_photo_jobs(db)
    assert db.scalar(select(func.count()).select_from(VisionPageTask)) == 0


@pytest.mark.parametrize("unknown_cost", [False, True])
def test_retake_can_auto_resume_extraction_but_unchanged_photos_do_not_loop(real_context, unknown_cost):
    from tests.test_stage6_s3_pages import mutation
    db, _, paper, _, _ = real_context
    artifact, _ = photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context)
    task = db.scalar(select(VisionPageTask))
    complete_vision(real_context)
    task.status, task.error_code = "failed", "MODEL_TIMEOUT" if unknown_cost else "MODEL_SCHEMA_INVALID"
    if unknown_cost:
        call = db.scalar(select(VisionPageCall).where(VisionPageCall.task_id == task.id))
        call.usage = {"synthetic": False, "usage_status": "unknown", "cost_cny": None}
    db.commit(); tick(real_context)
    assert read(real_context, run_id)["jobs"][0]["error_code"] == task.error_code
    assert not service.resume_photo_jobs(db, paper.assignment_id)
    collection = answer_pages.collection_view(db, paper.id, artifact.id)
    answer_pages.upload_image(db, paper.id, artifact.id, 1, mutation(collection["revision_no"]), picture("red"))
    db.commit()
    if unknown_cost:
        assert not service.resume_photo_jobs(db, paper.assignment_id)
        assert db.scalar(select(func.count()).select_from(VisionPageTask)) == 1
        return
    assert service.resume_photo_jobs(db, paper.assignment_id)
    db.commit(); tick(real_context)
    assert db.scalar(select(func.count()).select_from(VisionPageTask).where(VisionPageTask.status == "queued")) == 1


def test_cancelled_upload_cannot_be_revived_for_automatic_grading(real_context):
    from app.schemas.answer_uploads import UploadAndGradeRequest
    from app.services import answer_uploads
    from tests.test_assignment_answer_uploads import create
    db, _, paper, _, _ = real_context
    _, _, _, batch_id = create(real_context, start=False)
    answer_uploads.cancel_batch(db, paper.assignment_id, batch_id)
    db.commit()
    with pytest.raises(AssessmentProblem) as error:
        service.start_after_upload(db, paper.assignment_id, batch_id, UploadAndGradeRequest(external_processing_authorized=True))
    assert error.value.code == "UPLOAD_CANCELLED"
    assert db.scalar(select(func.count()).select_from(AssignmentGradingRun)) == 0


def test_student_upload_scope_cannot_target_foreign_assignment(real_context):
    from app.schemas.answer_uploads import UploadAndGradeRequest
    from tests.test_assignment_answer_uploads import create
    db, _, paper, _, _ = real_context
    other, _ = second_paper(real_context, same_assignment=False)
    _, _, _, batch_id = create(real_context, start=False)
    with pytest.raises(AssessmentProblem) as exc:
        service.start_after_upload(db, paper.assignment_id, batch_id,
            UploadAndGradeRequest(external_processing_authorized=True, paper_instance_id=other.id))
    assert exc.value.status_code == 404
    assert db.get(AnswerUploadBatch, batch_id).status == "uploading"
    assert db.scalar(select(func.count()).select_from(AssignmentGradingRun)) == 0


def test_student_failure_rolls_back_grades_but_does_not_block_classmates(real_context, monkeypatch):
    db, _, paper, _, _ = real_context
    failing_student = paper.student_id
    second, _ = second_paper(real_context)
    photos(real_context); photos(real_context, second)
    run_id, _ = start(real_context)
    tick(real_context); tick(real_context, second); complete_vision(real_context)
    original = grading.refresh_student_profiles
    def fail_one(db, student_id):
        if student_id == failing_student:
            raise RuntimeError("offline profile failure")
        return original(db, student_id)
    monkeypatch.setattr(grading, "refresh_student_profiles", fail_one)
    tick(real_context)
    assert db.scalar(select(Submission).where(Submission.paper_instance_id == paper.id)) is None
    assert db.scalar(select(AnswerTranscription)) is None
    finish(real_context, paper=second)
    result = read(real_context, run_id)
    assert result["attention_count"] == result["completed_count"] == 1


def test_multiple_complete_prints_are_not_silently_mixed(real_context):
    db, _, paper, _, _ = real_context
    photos(real_context)
    assignment = db.get(Assignment, paper.assignment_id)
    assignment.title = "标题变更的新打印"
    db.flush()
    photos(real_context)
    assert service.overview(db, paper.assignment_id)["ready_count"] == 0
    with pytest.raises(AssessmentProblem, match="暂无可批改"):
        start(real_context)


def test_conflicting_new_upload_blocks_grading_an_older_effective_photo(real_context):
    db, _, paper, _, _ = real_context
    artifact, _ = photos(real_context)
    batch = AnswerUploadBatch(assignment_id=paper.assignment_id, operation_id=uuid4(), expected_count=1,
        status="needs_attention", provider_config={}, external_images_reviewed=True, authorized_at=now())
    db.add(batch); db.flush()
    db.add(AnswerUploadImage(batch_id=batch.id, file_index=0, filename="conflicting.png", image_sha256="a" * 64,
        width=10, height=10, byte_size=10, retention_until=now() + timedelta(days=1), request_payload={},
        status="needs_attention", paper_instance_id=paper.id, artifact_id=artifact.id, page_no=1,
        error_code="EXISTING_PAGE_CONFLICT"))
    db.flush()
    assert service.overview(db, paper.assignment_id)["ready_count"] == 0
    with pytest.raises(AssessmentProblem, match="暂无可批改"):
        start(real_context)


@pytest.mark.parametrize("review_status", ["incorrect", "uncertain"])
def test_known_bad_recognition_feedback_is_not_automatically_accepted(real_context, review_status):
    from app.models import PaperRecognitionReview
    from app.schemas.answer_transcription import MergeTranscription
    from app.services import answer_transcription, paper_recognition_review
    from app.services.assessment_protocol import input_hash
    db, _, paper, _, _ = real_context
    artifact, view = photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context); complete_vision(real_context)
    answer_transcription.merge(db, paper.id, artifact.id, MergeTranscription(expected_revision_no=0,
        expected_collection_revision=view["revision_no"], expected_input_sha256=view["effective_input_sha256"],
        reviewer="fixture-teacher", reason="人工检查识别质量"))
    _, _, collection = vision_pages._context(db, paper.id, artifact.id)
    head = answer_transcription._head(db, collection)
    evidence = paper_recognition_review._snapshot(paper, artifact, collection, head)
    db.add(PaperRecognitionReview(collection_id=collection.id, recognition_sha256=input_hash(evidence),
        revision_no=1, evidence=evidence, current={"review_status": review_status}))
    db.commit(); tick(real_context)
    result = read(real_context, run_id)
    assert result["jobs"][0]["error_code"] == "RECOGNITION_QUALITY_BLOCKED"
    assert result["graded_count"] == 0


def test_real_page_worker_result_flows_directly_into_automatic_grading(real_context):
    from app.services import vision_page_worker
    from app.services.assessment_protocol import canonical_json
    from app.services.vision_bailian import VisionProviderResult
    db, factory, _, _, _ = real_context
    photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context)
    task = db.scalar(select(VisionPageTask))
    parsed = response_for(task)
    for answer, slot in zip(parsed["answers"], task.snapshot["slots"], strict=True):
        answer["answer"] = {1: "一样", 2: "负数", 3: "+30"}[slot["subquestion_no"]]
    db.commit()
    class Adapter:
        def invoke(self, request, **kwargs):
            assert set(request) == {"schema_version", "request_id", "page_token", "page_size_pt", "slots"}
            assert "observed_identity" not in request and "reference_answer" not in str(request)
            return VisionProviderResult(raw="offline HTTP fixture", content=canonical_json(parsed), error=None,
                usage={"synthetic": False, "usage_status": "known", "cost_cny": 0})
    assert vision_page_worker.process_one(factory, Adapter())
    db.expire_all(); finish(real_context)
    assert read(real_context, run_id)["status"] == "completed"


def matched_photos(context):
    """Use the real intake worker with an offline provider, including its audit."""
    from app.services import answer_upload_worker
    from tests.test_assignment_answer_uploads import create, transport
    db, factory, paper, _, _ = context
    artifact, _ = photos(context)
    _, _, _, batch_id = create(context, [picture()])
    observed = {"artifact_code": artifact.artifact_code, "artifact_revision_no": artifact.revision_no,
        "instance_code": paper.instance_code.upper(), "version_no": paper.version_no,
        "layout_version": artifact.layout_version, "page_no": 1, "total_pages": artifact.total_pages}
    assert answer_upload_worker.process_one(factory, transport(observed))
    answer_upload_worker.finalize_ready(factory)
    db.expire_all()
    assert db.get(AnswerUploadBatch, batch_id).status == "completed"
    return artifact, batch_id


@pytest.mark.parametrize("mode", ["missing", "swapped"])
def test_routed_photo_does_not_need_repeated_identity_or_teacher_confirmation(real_context, mode):
    from app.services import vision_page_worker
    from app.services.assessment_protocol import canonical_json
    from app.services.vision_bailian import VisionProviderResult
    db, factory, _, _, _ = real_context
    matched_photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context)
    task = db.scalar(select(VisionPageTask))
    parsed = response_for(task)
    identity = parsed["observed_identity"]
    if mode == "missing":
        identity["instance_code"], identity["version_no"] = None, None
    else:
        identity["instance_code"], identity["artifact_code"] = identity["artifact_code"], identity["instance_code"][:32]
    for answer, slot in zip(parsed["answers"], task.snapshot["slots"], strict=True):
        answer["answer"] = {1: "相等", 2: "负", 3: "30"}[slot["subquestion_no"]]
    db.commit()
    class Adapter:
        def invoke(self, request, **kwargs):
            assert "observed_identity" not in request
            return VisionProviderResult(raw="offline extraction", content=canonical_json(parsed), error=None,
                usage={"synthetic": False, "usage_status": "known", "cost_cny": 0})
    assert vision_page_worker.process_one(factory, Adapter())
    db.expire_all()
    result = read(real_context, run_id)
    assert result["jobs"][0]["pages"][0]["status"] == "extracted", result["jobs"][0]["pages"]
    tick(real_context); tick(real_context)
    assert read(real_context, run_id)["status"] == "completed"
    head = db.scalar(select(AnswerTranscription))
    assert head.confirmed_page_nos == []
    assert head.evidence["pages"][0]["identity_check"]["source"] == "matched_upload"


@pytest.mark.parametrize("broken_proof", ["fake", "failed", "hash", "cancelled"])
def test_unknown_extraction_requires_a_genuine_same_photo_routing_call(real_context, broken_proof):
    from app.models import AnswerIdentityCall
    db = real_context[0]
    _, batch_id = matched_photos(real_context)
    call = db.scalar(select(AnswerIdentityCall))
    if broken_proof == "fake":
        call.usage = {**call.usage, "synthetic": True}
    elif broken_proof == "failed":
        call.status = "failed"
    elif broken_proof == "hash":
        image = db.scalar(select(AnswerUploadImage).where(AnswerUploadImage.batch_id == batch_id))
        image.image_sha256 = "0" * 64
    else:
        db.get(AnswerUploadBatch, batch_id).status = "cancelled"
    db.commit()
    run_id, _ = start(real_context)
    tick(real_context); complete_vision(real_context, unknown=True); tick(real_context)
    assert read(real_context, run_id)["graded_count"] == 0
    assert db.scalar(select(func.count()).select_from(Submission)) == 0


def test_old_redundant_identity_failure_reuses_answers_without_paying_again(real_context):
    db = real_context[0]
    matched_photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context)
    complete_vision(real_context, unknown=True, values={1: "相等", 2: "负", 3: "30"})
    task, call = db.scalar(select(VisionPageTask)), db.scalar(select(VisionPageCall))
    task.result, task.status, task.error_code = None, "failed", "PAGE_IDENTITY_MISMATCH"
    call.status, call.error_code = "failed", "PAGE_IDENTITY_MISMATCH"
    db.commit()
    tick(real_context); tick(real_context)
    assert read(real_context, run_id)["status"] == "completed"
    assert db.scalar(select(func.count()).select_from(VisionPageCall)) == 1
    db.refresh(call)
    assert call.status == "failed" and call.error_code == "PAGE_IDENTITY_MISMATCH"
    assert db.scalar(select(AnswerTranscription)).confirmed_page_nos == []


@pytest.mark.parametrize('mode', ['blank', 'mixed', 'ambiguous'])
def test_manual_photo_with_swapped_codes_reuses_answers_and_keeps_blanks_distinct(real_context, mode):
    from app.models import PaperInstance, PaperInstanceItem
    from app.services.assessment_protocol import canonical_json
    db, factory, original, old_item, question = real_context
    assignment = Assignment(title='Printed identity recovery', chapter_code='s1')
    db.add(assignment); db.flush()
    paper = PaperInstance(assignment_id=assignment.id, student_id=original.student_id,
        version_no=1, status='draft', instance_code='RAT-' + uuid4().hex[:12].upper())
    db.add(paper); db.flush()
    item = PaperInstanceItem(paper_instance_id=paper.id, question_id=question.id, order_no=old_item.order_no,
        question_snapshot=deepcopy(old_item.question_snapshot), answer_snapshot=deepcopy(old_item.answer_snapshot),
        answer_rule_snapshot=deepcopy(old_item.answer_rule_snapshot),
        knowledge_point_snapshot=deepcopy(old_item.knowledge_point_snapshot), selection_audit={'source_module': 'required'})
    db.add(item); db.flush(); paper.status, paper.published_at = 'published', now(); db.flush()
    scenario = (db, factory, paper, item, question)
    photos(scenario)
    run_id, _ = start(scenario)
    tick(scenario)
    complete_vision(scenario, values={1: None, 2: None if mode in {'blank', 'ambiguous'} else '负',
                                      3: None if mode == 'blank' else '30'})
    task = db.scalar(select(VisionPageTask))
    parsed = {key: deepcopy(task.result[key]) for key in (
        'schema_version', 'request_id', 'page_token', 'observed_identity', 'answers')}
    observed = parsed['observed_identity']
    observed['artifact_code'], observed['instance_code'] = observed['instance_code'], observed['artifact_code']
    observed['version_no'] = None
    if mode == 'ambiguous':
        parsed['answers'][0].update(recognition_status='ambiguous', answer=None)
    call = db.scalar(select(VisionPageCall).where(VisionPageCall.task_id == task.id))
    call.parsed_response, call.raw_response = deepcopy(parsed), canonical_json(parsed)
    raw = call.raw_response
    call.status, call.error_code = 'failed', 'PAGE_IDENTITY_MISMATCH'
    task.status, task.error_code, task.result = 'failed', 'PAGE_IDENTITY_MISMATCH', None
    job = db.scalar(select(AssignmentGradingJob).where(AssignmentGradingJob.run_id == run_id))
    service._terminal(job, 'needs_attention', 'PAGE_IDENTITY_MISMATCH', 'previous OCR failure')
    service.update_run(db, run_id); db.commit()
    page = read(scenario, run_id)['jobs'][0]['pages'][0]
    service.retry_page(db, paper.assignment_id, run_id, job.id, 1, retry_page_request(page)); db.commit()
    assert db.scalar(select(func.count()).select_from(VisionPageTask)) == 1
    assert db.scalar(select(func.count()).select_from(VisionPageCall)) == 1
    tick(scenario); tick(scenario)
    db.refresh(call)
    assert call.status == 'failed' and call.error_code == 'PAGE_IDENTITY_MISMATCH'
    assert call.raw_response == raw and call.parsed_response == parsed
    head = db.scalar(select(AnswerTranscription))
    assert all(unit['recognition_status'] != 'missing' for unit in head.units)
    assert head.evidence['pages'][0]['identity_check']['source'] == 'printed_identity'
    attempt = db.scalar(select(Attempt).where(Attempt.paper_instance_item_id == item.id))
    if mode == 'ambiguous':
        assert attempt.grade_status == 'needs_review'
        assert len(attempt.grading_details['recognition_issues']) == 1
        assert attempt.grading_details['recognition_issues'][0]['recognition_status'] == 'ambiguous'
        results = attempt.grading_details['item_results']
        assert results[0]['is_correct'] is None
        assert results[1]['is_correct'] is False and results[1]['reason_code'] == 'blank_answer'
    else:
        assert attempt.is_correct is False
        assert not attempt.grading_details.get('recognition_issues')
        if mode == 'mixed':
            blank_result = attempt.grading_details['item_results'][0]
            assert blank_result['is_correct'] is False and blank_result['reason_code'] == 'blank_answer'


def retry_page_request(page):
    from app.schemas.assignment_grading import RetryExtractionPage
    return RetryExtractionPage(operation_id=uuid4(), expected_task_id=UUID(page["task_id"]),
        expected_task_revision_no=page["task_revision_no"])


def test_retry_one_failed_page_resumes_automatically_and_replays_safely(real_context):
    db, _, paper, _, _ = real_context
    photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context); complete_vision(real_context, real_call=False); tick(real_context)
    view = read(real_context, run_id)
    job, page = view["jobs"][0], view["jobs"][0]["pages"][0]
    assert page["status"] == "failed" and page["can_retry"]
    request = retry_page_request(page)
    result = service.retry_page(db, paper.assignment_id, run_id, UUID(job["id"]), 1, request)
    db.commit()
    assert result["status"] == "running" and result["jobs"][0]["pages"][0]["status"] == "extracting"
    assert service.retry_page(db, paper.assignment_id, run_id, UUID(job["id"]), 1, request)["id"] == str(run_id)
    assert db.scalar(select(func.count()).select_from(VisionPageTask)) == 2
    complete_vision(real_context, values={1: "相等", 2: "负", 3: "30"})
    tick(real_context); tick(real_context)
    assert read(real_context, run_id)["status"] == "completed"
    assert db.scalar(select(func.count()).select_from(Submission)) == 1


def test_partial_grading_preserves_successful_pages_even_while_classmates_run(real_context):
    from tests.test_stage6_s3_vision_pages import prepared
    db, factory, original, item, question = real_context
    db, factory, paper, _, _ = prepared(real_context, many=True, grading_ready=True)
    context = (db, factory, paper, item, question)
    classmate, _ = second_paper(context)
    photos(context, classmate)
    run_id, _ = start(context)
    tick(context); complete_vision(context)
    tasks = list(db.scalars(select(VisionPageTask).order_by(VisionPageTask.page_no)))
    assert len(tasks) > 1
    bad = tasks[-1]
    payload = deepcopy(bad.result)
    payload["answers"][0].update(recognition_status="illegible", answer=None)
    payload["answers"][1].update(recognition_status="ambiguous", answer=None)
    payload["answers"][2].update(recognition_status="missing", answer=None)
    payload["answers"].reverse()  # Model output order must not change displayed coordinates.
    bad.result = payload
    call = db.scalar(select(VisionPageCall).where(VisionPageCall.task_id == bad.id))
    call.parsed_response = {key: payload[key] for key in (
        "schema_version", "request_id", "page_token", "observed_identity", "answers")}
    db.commit(); tick(context)
    view = read(context, run_id)
    job = next(job for job in view["jobs"] if job["paper_instance_id"] == str(paper.id))
    assert view["status"] == "running"
    good_before = [(task.id, task.revision_no, deepcopy(task.result)) for task in tasks[:-1]]
    page = next(page for page in job["pages"] if page["page_no"] == bad.page_no)
    for slot, reason in zip(bad.request_payload["slots"][:3], ("字迹无法辨认", "涂改答案无法辨认", "作答区域未拍全"), strict=True):
        assert f"第 3 题（{slot['subquestion_no']}）第 1 空：{reason}" in page["error_message"]
    assert job["submission_id"] is not None, job
    assert page["can_retry"]
    tick(context)
    for task_id, revision, result in good_before:
        db.refresh(db.get(VisionPageTask, task_id))
        assert db.get(VisionPageTask, task_id).revision_no == revision
        assert db.get(VisionPageTask, task_id).result == result
    assert db.scalar(select(func.count()).select_from(VisionPageTask)) == len(tasks)


def test_page_retry_checks_scope_revision_and_protects_successful_pages(real_context):
    db, _, paper, _, _ = real_context
    photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context); complete_vision(real_context)
    job = read(real_context, run_id)["jobs"][0]
    page = job["pages"][0]
    request = retry_page_request(page)
    with pytest.raises(AssessmentProblem) as scope:
        service.retry_page(db, paper.assignment_id, run_id, uuid4(), 1, request)
    assert scope.value.code == "NOT_FOUND"
    with pytest.raises(AssessmentProblem) as revision:
        service.retry_page(db, paper.assignment_id, run_id, UUID(job["id"]), 1,
            request.model_copy(update={"expected_task_revision_no": 999}))
    assert revision.value.code == "REVISION_CONFLICT"
    with pytest.raises(AssessmentProblem) as ready:
        service.retry_page(db, paper.assignment_id, run_id, UUID(job["id"]), 1, request)
    assert ready.value.code == "PAGE_NOT_RETRYABLE"
    assert db.scalar(select(func.count()).select_from(VisionPageTask)) == 1


def test_cached_routing_follows_original_call_instead_of_requiring_a_new_call(real_context):
    from app.services import answer_upload_worker
    from tests.test_assignment_answer_uploads import create
    db = real_context[0]
    _, original_batch = matched_photos(real_context)
    _, _, _, cached_batch = create(real_context, [picture()])
    assert answer_upload_worker.finalize_ready(real_context[1])
    original = db.scalar(select(AnswerUploadImage).where(AnswerUploadImage.batch_id == original_batch))
    original.status = "ignored"
    db.commit()
    run_id, _ = start(real_context)
    tick(real_context)
    complete_vision(real_context, unknown=True, values={1: "相等", 2: "负", 3: "30"})
    tick(real_context); tick(real_context)
    assert read(real_context, run_id)["status"] == "completed"


def test_page_retry_http_contract_and_validation(real_context):
    db, _, paper, _, _ = real_context
    photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context); complete_vision(real_context, real_call=False); tick(real_context)
    job = read(real_context, run_id)["jobs"][0]
    request = retry_page_request(job["pages"][0])
    path = f"/api/v1/internal/stage6/assignments/{paper.assignment_id}/grading/runs/{run_id}/jobs/{job['id']}/pages/1/retry-extraction"
    app.dependency_overrides[get_db] = lambda: db
    try:
        client = TestClient(app)
        assert client.post(path, json={}).status_code == 422
        response = client.post(path, json=request.model_dump(mode="json"))
        assert response.status_code == 200, response.text
        assert response.json()["jobs"][0]["pages"][0]["status"] == "extracting"
        assert client.post(path, json=request.model_dump(mode="json")).status_code == 200
        assert db.scalar(select(func.count()).select_from(VisionPageTask)) == 2
    finally:
        app.dependency_overrides.pop(get_db, None)


def formula_context(context, *, figure=False):
    from app.models import PaperInstance, PaperInstanceItem
    db, factory, original, original_item, question = context
    assignment = Assignment(title="公式等价自动批改", chapter_code="s1")
    db.add(assignment); db.flush()
    paper = PaperInstance(assignment_id=assignment.id, student_id=original.student_id,
        version_no=1, status="draft", instance_code="FORM-" + uuid4().hex[:12])
    db.add(paper); db.flush()
    reference = {"kind": "group", "schema_version": "answer-units-v1", "items": [
        {"item_id": "sub_1.blank_1", "subquestion_no": 1, "blank_no": 1, "answer": "2x+4y-6", "answer_match_type": "latex_exact"},
        {"item_id": "sub_2.blank_1", "subquestion_no": 2, "blank_no": 1, "answer": "9x/2-6", "answer_match_type": "latex_exact", "accepted_answers": ["4.5x-6"]},
        {"item_id": "sub_3.blank_1", "subquestion_no": 3, "blank_no": 1, "answer": "2.5", "answer_match_type": "numeric"}]}
    snapshot = {**deepcopy(original_item.question_snapshot),
        "question_text": ("如图[ASSET:assets/PRIVATE_FIGURE.svg]。\n" if figure else "")
            + "（1）化简________。\n（2）化简________。\n（3）计算________。",
        "assets": [{"path": "assets/PRIVATE_FIGURE.svg"}] if figure else []}
    item = PaperInstanceItem(paper_instance_id=paper.id, question_id=question.id, order_no=3,
        question_snapshot=snapshot, answer_snapshot=deepcopy(reference),
        answer_rule_snapshot={"answer_match_type": "group", "answer_normalization_rule": {"allow_fraction_decimal_equivalence": True}},
        knowledge_point_snapshot=deepcopy(original_item.knowledge_point_snapshot), selection_audit={"source_module": "history"})
    question.correct_answer = deepcopy(reference)
    db.add(item); db.flush()
    paper.status, paper.published_at = "published", now()
    db.commit()
    return db, factory, paper, item, question


@pytest.mark.parametrize("figure", [False, True])
@pytest.mark.parametrize("verdict,correct", [("equivalent", True), ("not_equivalent", False)])
def test_all_pending_formulas_are_model_graded_without_human_steps(real_context, figure, verdict, correct):
    from app.services import assessment
    context = formula_context(real_context, figure=figure)
    db, _, paper, item, _ = context
    photos(context)
    run_id, _ = start(context)
    tick(context)
    complete_vision(context, values={1: "4y+2x-6", 2: r"-6+\frac92x", 3: r"\frac52"})
    tick(context); tick(context)
    tasks = list(db.scalars(select(AssessmentTask)))
    assert len(tasks) == 3
    for task in tasks:
        assert task.snapshot["candidate_routing"]["reason_code"] == "automatic_pending_candidate"
        assert assessment.binding_error(db, task) is None
        assert task.request_payload["answer_context"]["scope"] == ("answer_pair" if figure else "subquestion")
        assert "PRIVATE_" not in str(task.request_payload)
    second = next(task for task in tasks if task.snapshot["item_id"] == "sub_2.blank_1")
    assert second.request_payload["student_answer"] == r"-6+\frac92x"
    assert "4.5x-6" in second.request_payload["answer_context"]["question_text"]
    complete_equivalence(db, paper, verdict=verdict); db.commit(); tick(context)
    result = read(context, run_id)
    assert result["status"] == "completed" and result["jobs"][0]["summary"]["needs_review_count"] == 0
    attempt = db.scalar(select(Attempt).where(Attempt.paper_instance_item_id == item.id))
    assert attempt.is_correct is correct and attempt.grade_status == "auto_confirmed"
    assert attempt.grading_details["equivalence_review"]["adoption_mode"] == "automatic"
    assert len(attempt.grading_details["equivalence_review"]["item_ids"]) == 3


def test_resuming_a_previously_unsupported_blank_keeps_other_model_grades(real_context, monkeypatch):
    from app.models import AssessmentCall
    from app.services import assessment
    context = formula_context(real_context, figure=True)
    db, _, paper, item, _ = context
    original = assessment.classify_unit
    def previous_routing(**kwargs):
        value = original(**kwargs)
        if kwargs["item_id"] == "sub_3.blank_1":
            value.update(eligible=False, reason_code="outside_scope", message="旧路由未覆盖")
        return value
    monkeypatch.setattr(assessment, "classify_unit", previous_routing)
    photos(context)
    run_id, _ = start(context)
    tick(context); complete_vision(context, values={1: "4y+2x-6", 2: r"-6+\frac92x", 3: r"\frac52"})
    tick(context); tick(context)
    complete_equivalence(db, paper); db.commit(); tick(context)
    assert read(context, run_id)["status"] == "needs_attention"
    attempt = db.scalar(select(Attempt).where(Attempt.paper_instance_item_id == item.id))
    old_decisions = deepcopy(attempt.grading_details["equivalence_review"]["decisions"])
    assert len(old_decisions) == 2
    monkeypatch.setattr(assessment, "classify_unit", original)
    view = read(context, run_id)
    service.action(db, paper.assignment_id, run_id, "retry", AssignmentGradingAction(expected_revision_no=view["revision_no"]))
    db.commit(); tick(context)
    task = db.scalar(select(AssessmentTask).where(AssessmentTask.status == "queued"))
    assert task.snapshot["item_id"] == "sub_3.blank_1"
    task.status, task.attempt_count, task.completed_at = "succeeded", 1, now()
    task.result = {"schema_version": "stage6-equivalence-response-v2", "request_id": task.request_payload["request_id"],
                   "verdict": "equivalent", "reason_code": "contextual_match", "explanation": "离线等价结果"}
    db.add(AssessmentCall(task_id=task.id, call_no=1, lease_token=uuid4(), status="succeeded",
        raw_response="offline fixture", parsed_response=deepcopy(task.result),
        usage={"synthetic": False, "usage_status": "known", "cost_cny": 0}, started_at=now(), completed_at=now()))
    db.commit(); tick(context)
    result = read(context, run_id)
    assert result["status"] == "completed" and result["jobs"][0]["summary"]["needs_review_count"] == 0
    db.refresh(attempt)
    assert attempt.is_correct is True
    final = attempt.grading_details["equivalence_review"]["decisions"]
    assert len(final) == 3 and all(final[key] == value for key, value in old_decisions.items())
