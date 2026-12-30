"""Offline regressions for class summaries and per-question/page recovery."""
from copy import deepcopy
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from app.models import (AnswerTranscription, AnswerTranscriptionRevision, Assignment, AssignmentGradingJob,
    AssignmentGradingRun, Attempt, AttemptRevision, PaperInstance, PaperInstanceItem, StudentMastery, Submission,
    VisionPageCall, VisionPageTask)
from app.schemas.answer_uploads import CreateAnswerUpload
from app.schemas.submissions import AttemptReviewRequest, ItemVerdictRequest, SubmissionRegradeRequest
from app.services import answer_pages, answer_uploads, assignment_grading as service, submission_workflow as grading
from app.services.assessment import AssessmentProblem, now
from tests.test_assignment_grading import (base_context, context, real_context, isolated, photos, start, tick, read,
    complete_vision, complete_equivalence, finish, second_paper, mutation, picture, retry_page_request)


def two_items(ctx):
    db, factory, original, item, question = ctx
    assignment = Assignment(title="multi-question recovery", chapter_code="s1")
    db.add(assignment); db.flush()
    paper = PaperInstance(assignment_id=assignment.id, student_id=original.student_id,
        version_no=1, status="draft", instance_code="RECOVERY-" + uuid4().hex)
    db.add(paper); db.flush()
    for number in (1, 2):
        db.add(PaperInstanceItem(paper_instance_id=paper.id, question_id=question.id,
            order_no=number, question_snapshot=deepcopy(item.question_snapshot), answer_snapshot=deepcopy(item.answer_snapshot),
            answer_rule_snapshot=deepcopy(item.answer_rule_snapshot), knowledge_point_snapshot=deepcopy(item.knowledge_point_snapshot),
            selection_audit={"source_module": "history"}))
    db.flush()
    paper.status, paper.published_at = "published", now()
    db.commit()
    return db, factory, paper, item, question


def test_manual_verdict_protects_only_that_question_and_other_model_results_complete(real_context):
    ctx = two_items(real_context)
    db, _, paper, _, _ = ctx
    photos(ctx); run_id, _ = start(ctx)
    tick(ctx); complete_vision(ctx); tick(ctx); tick(ctx)
    attempts = list(db.scalars(select(Attempt).join(PaperInstanceItem,
        PaperInstanceItem.id == Attempt.paper_instance_item_id).where(
        PaperInstanceItem.paper_instance_id == paper.id).order_by(PaperInstanceItem.order_no)))
    first, other = attempts
    original = deepcopy(first.student_answer)
    grading.review_attempt(db, first.id, AttemptReviewRequest(action="confirm", expected_revision_no=first.revision_no,
        is_correct=False, actor="teacher", reason="人工判为错误"))
    db.commit()
    complete_equivalence(db, paper); db.commit(); tick(ctx)
    db.refresh(first); db.refresh(other)
    assert first.student_answer == original and first.grade_status == "teacher_confirmed" and first.is_correct is False
    assert other.grade_status == "auto_confirmed" and other.is_correct is True
    assert read(ctx, run_id)["status"] == "completed"
    assert any(event["action"] == "preserve_manual_verdicts" for event in db.scalar(
        select(AssignmentGradingJob).where(AssignmentGradingJob.run_id == run_id)).action_history)


def test_server_lists_orphan_upload_for_recovery_or_cancel(real_context):
    db, _, paper, _, _ = real_context
    other, _ = second_paper(real_context)
    photos(real_context); run_id, _ = start(real_context)
    tick(real_context); complete_vision(real_context); finish(real_context)
    orphan = answer_uploads.create_batch(db, paper.assignment_id,
        CreateAnswerUpload(operation_id=uuid4(), expected_count=2, external_images_reviewed=True))
    answer_uploads.upload_image(db, paper.assignment_id, UUID(orphan["id"]), 0, "original.png", picture())
    db.commit()
    photos(real_context, other)
    unfinished = answer_uploads.overview(db, paper.assignment_id)["unfinished_uploads"]
    assert len(unfinished) == 1 and unfinished[0]["operation_id"]
    assert unfinished[0]["uploaded_files"] == [{"file_index": 0, "filename": "original.png"}]
    assert not service.resume_photo_jobs(db, paper.assignment_id)
    answer_uploads.cancel_batch(db, paper.assignment_id, UUID(orphan["id"])); db.commit()
    assert service.resume_photo_jobs(db, paper.assignment_id)
    assert answer_uploads.overview(db, paper.assignment_id)["unfinished_uploads"] == []


def test_legacy_manual_revision_blocker_automatically_continues_other_questions(real_context):
    ctx = two_items(real_context)
    db, _, paper, _, _ = ctx
    photos(ctx); run_id, _ = start(ctx)
    tick(ctx); complete_vision(ctx); tick(ctx); tick(ctx)
    attempt = db.scalar(select(Attempt).join(PaperInstanceItem).where(
        PaperInstanceItem.paper_instance_id == paper.id, PaperInstanceItem.order_no == 1))
    grading.review_attempt(db, attempt.id, AttemptReviewRequest(action="confirm", expected_revision_no=attempt.revision_no,
        is_correct=False, actor="teacher", reason="保留先前人工改判"))
    job = db.scalar(select(AssignmentGradingJob).where(AssignmentGradingJob.run_id == run_id))
    service._terminal(job, "needs_attention", "GRADES_CHANGED", "legacy whole-paper guard")
    service.update_run(db, run_id)
    job.next_poll_at = now() - timedelta(seconds=1)
    complete_equivalence(db, paper); db.commit()
    tick(ctx)
    assert read(ctx, run_id)["status"] == "completed"
    db.refresh(attempt)
    assert attempt.manual_override and attempt.is_correct is False


def test_total_ocr_failure_accepts_explicit_manual_verdict_without_fake_blank_grades(real_context):
    ctx = two_items(real_context)
    db, _, paper, _, _ = ctx
    photos(ctx); run_id, _ = start(ctx); tick(ctx)
    for task in db.scalars(select(VisionPageTask)):
        task.status, task.error_code, task.completed_at = "failed", "MODEL_SCHEMA_INVALID", now()
    db.commit(); tick(ctx)
    detail = grading.submission_view(db, paper.id)
    assert detail.can_manual_grade and detail.submission_id is None
    request = ItemVerdictRequest(operation_id=uuid4(), is_correct=True)
    result = grading.review_paper_item(db, paper.id, detail.items[0].id, request)
    assert result.summary.correct_count == result.summary.needs_review_count == 1
    assert result.items[1].attempt.student_answer is None and result.items[1].attempt.is_correct is None
    assert result.items[1].attempt.grading_details["answer_not_extracted"]
    before = db.scalar(select(func.count()).select_from(AttemptRevision))
    assert grading.review_paper_item(db, paper.id, detail.items[0].id, request).replayed
    assert db.scalar(select(func.count()).select_from(AttemptRevision)) == before
    refreshed = grading.regrade_submission(db, result.submission_id, SubmissionRegradeRequest())
    assert refreshed.items[0].attempt.is_correct is True and refreshed.items[1].attempt.is_correct is None
    assert db.scalar(select(func.count()).select_from(AttemptRevision)) == before
    grading.review_paper_item(db, paper.id, detail.items[1].id, ItemVerdictRequest(
        operation_id=uuid4(), expected_attempt_revision=result.items[1].attempt.revision_no, is_correct=False))
    db.commit()
    assert read(ctx, run_id)["status"] == "completed"
    score = db.scalar(select(StudentMastery).where(StudentMastery.student_id == paper.student_id))
    assert score.attempt_count == 2 and score.correct_count == 1


def test_missing_page_repair_appends_evidence_without_changing_submitted_original(real_context):
    from tests.test_stage6_s3_vision_pages import prepared
    db, factory, _, item, question = real_context
    db, factory, paper, artifact, view = prepared(real_context, many=True, complete=False, grading_ready=True)
    view = answer_pages.upload_image(db, paper.id, artifact.id, 1, mutation(view["revision_no"]), picture())
    db.commit()
    ctx = db, factory, paper, item, question
    run_id, _ = start(ctx); tick(ctx)
    values = {number: "PRIVATE_REFERENCE" for number in range(1, 37)}
    complete_vision(ctx, values=values); tick(ctx); tick(ctx)
    head = db.scalar(select(AnswerTranscription).where(AnswerTranscription.submission_id.is_not(None)))
    original = deepcopy((head.evidence, head.units, head.revision_no))
    original_task = db.scalar(select(VisionPageTask).where(VisionPageTask.page_no == 1))
    original_result = deepcopy(original_task.result)
    view = answer_pages.collection_view(db, paper.id, artifact.id)
    assert view["is_writable"] and 1 not in view["repairable_page_nos"]
    with pytest.raises(AssessmentProblem):
        answer_pages.upload_image(db, paper.id, artifact.id, 1, mutation(view["revision_no"]), picture("red"))
    for number in range(2, artifact.total_pages + 1):
        view = answer_pages.upload_image(db, paper.id, artifact.id, number, mutation(view["revision_no"]), picture((number * 31, 20, 20)))
    db.scalar(select(AssignmentGradingJob).where(AssignmentGradingJob.run_id == run_id)).next_poll_at = now() - timedelta(seconds=1)
    db.commit(); tick(ctx)
    complete_vision(ctx, values=values); tick(ctx); tick(ctx)
    result = read(ctx, run_id)
    assert result["status"] == "completed", [(job["status"], job["error_code"], job["error_message"]) for job in result["jobs"]]
    db.refresh(head); db.refresh(original_task)
    assert (head.evidence, head.units, head.revision_no) == original
    assert original_task.result == original_result
    assert db.scalar(select(func.count()).select_from(AnswerTranscriptionRevision).where(
        AnswerTranscriptionRevision.action == "auto_repair")) == 1
    assert db.scalar(select(func.count()).select_from(Submission).where(Submission.paper_instance_id == paper.id)) == 1
    assert not answer_pages.collection_view(db, paper.id, artifact.id)["is_writable"]


def test_partial_page_retry_preserves_manual_verdict_and_readable_answers(real_context):
    ctx = two_items(real_context)
    db, _, paper, _, _ = ctx
    artifact, _ = photos(ctx); run_id, _ = start(ctx); tick(ctx)
    complete_vision(ctx, values={1: "相等", 2: "负", 3: "30"})
    task = db.scalar(select(VisionPageTask))
    bad_slot = next(slot for slot in task.snapshot["slots"] if slot["order_no"] == 2)
    parsed = deepcopy(task.result)
    next(answer for answer in parsed["answers"] if answer["slot_token"] == bad_slot["slot_token"]).update(
        recognition_status="ambiguous", answer=None)
    task.result = parsed
    db.scalar(select(VisionPageCall).where(VisionPageCall.task_id == task.id)).parsed_response = {
        key: parsed[key] for key in ("schema_version", "request_id", "page_token", "observed_identity", "answers")}
    db.commit(); tick(ctx); tick(ctx)
    detail = grading.submission_view(db, paper.id)
    first = db.get(Attempt, detail.items[0].attempt.id)
    grading.review_attempt(db, first.id, AttemptReviewRequest(action="confirm", expected_revision_no=first.revision_no,
        is_correct=False, actor="teacher", reason="人工改判"))
    db.commit()
    preserved = deepcopy(grading._attempt_state(first))
    job = read(ctx, run_id)["jobs"][0]
    page = job["pages"][0]
    assert page["can_retry"] and job["submission_id"]
    service.retry_page(db, paper.assignment_id, run_id, UUID(job["id"]), 1, retry_page_request(page)); db.commit()
    complete_vision(ctx, values={1: "相等", 2: "不得覆盖原答案", 3: "999"}); tick(ctx); tick(ctx)
    db.refresh(first)
    assert grading._attempt_state(first) == preserved
    result = grading.submission_view(db, paper.id)
    assert result.items[1].attempt.is_correct is True
    assert [part["answer"] for part in result.items[1].attempt.student_answer["items"]] == ["相等", "负", "30"]
    assert read(ctx, run_id)["status"] == "completed"


def test_clear_reupload_with_unread_short_code_and_version_replaces_only_unresolved_answers(real_context):
    from app.services import answer_transcription
    from app.services.vision_page_protocol import identity_check
    db, _, paper, item, _ = real_context
    artifact, _ = photos(real_context)
    run_id, _ = start(real_context)
    tick(real_context)
    complete_vision(real_context, values={1: '相等', 2: None, 3: '30'}, unreadable='ambiguous')
    tick(real_context); tick(real_context)
    before = read(real_context, run_id)
    assert before['status'] == 'needs_attention'
    assert before['jobs'][0]['issues'][0]['message'] == '涂改答案无法辨认'
    original_task_id = UUID(before['jobs'][0]['pages'][0]['task_id'])
    head = db.scalar(select(AnswerTranscription))
    original = deepcopy((head.units, head.evidence, head.revision_no))
    view = answer_pages.collection_view(db, paper.id, artifact.id)
    answer_pages.upload_image(db, paper.id, artifact.id, 1, mutation(view['revision_no']), picture('red'))
    db.commit()
    assert service.resume_photo_jobs(db, paper.assignment_id)
    db.commit(); tick(real_context)
    # Deliberately change already decided slots: the repair must retain them.
    complete_vision(real_context, values={1: '相等', 2: '不得覆盖留白', 3: '999'})
    task = db.scalar(select(VisionPageTask).where(VisionPageTask.id != original_task_id))
    assert task and task.status == 'needs_review'
    parsed = {key: deepcopy(task.result[key]) for key in (
        'schema_version', 'request_id', 'page_token', 'observed_identity', 'answers')}
    parsed['observed_identity'].update(instance_code=None, version_no=None)
    task.result = {**parsed, 'identity_check': identity_check(parsed, task.snapshot['expected_identity']), 'synthetic': False}
    call = db.scalar(select(VisionPageCall).where(VisionPageCall.task_id == task.id))
    call.parsed_response = deepcopy(parsed)
    db.commit(); tick(real_context); tick(real_context)
    after = read(real_context, run_id)
    assert after['status'] == 'completed'
    assert after['jobs'][0]['issues'] == []
    assert after['jobs'][0]['pages'][0]['status'] == 'extracted'
    attempt = db.scalar(select(Attempt).where(Attempt.paper_instance_item_id == item.id))
    assert attempt.is_correct is False and not attempt.grading_details.get('recognition_issues')
    assert [part['answer'] for part in attempt.student_answer['items']] == ['相等', None, '30']
    assert attempt.grading_details['item_results'][1]['reason_code'] == 'blank_answer'
    db.refresh(head)
    assert (head.units, head.evidence, head.revision_no) == original
    effective = answer_transcription.submitted_state(db, head)
    assert effective.evidence['pages'][0]['identity_check']['source'] == 'printed_identity'
    assert all(unit['recognition_status'] in {'readable', 'blank'} for unit in effective.units)
    assert db.scalar(select(func.count()).select_from(AnswerTranscriptionRevision).where(
        AnswerTranscriptionRevision.action == 'auto_repair')) == 1
    assert db.scalar(select(func.count()).select_from(VisionPageCall)) == 2
    assert db.scalar(select(func.count()).select_from(Submission)) == 1
    db.refresh(call)
    assert call.parsed_response == parsed


def test_class_progress_keeps_other_students_when_latest_run_is_student_scoped(real_context):
    db, _, paper, _, _ = real_context
    other, _ = second_paper(real_context)
    photos(real_context); run_id, _ = start(real_context)
    tick(real_context); complete_vision(real_context); finish(real_context)
    newer = AssignmentGradingRun(assignment_id=paper.assignment_id, operation_id=uuid4(), status="completed",
        provider_config=service._configs(), action_history=[{"at": now().isoformat(), "paper_instance_id": str(paper.id)}])
    db.add(newer); db.flush()
    db.add(AssignmentGradingJob(run_id=newer.id, paper_instance_id=paper.id, status="skipped",
        submission_id=db.scalar(select(Submission.id).where(Submission.paper_instance_id == paper.id))))
    db.commit()
    view = service.progress(db, paper.assignment_id)
    assert view["total_count"] == 2 and view["completed_count"] == 1 and view["attention_count"] == 1
    assert next(job for job in view["jobs"] if job["paper_instance_id"] == str(other.id))["run_id"] == str(run_id)
    scoped = service.progress(db, paper.assignment_id, paper_instance_id=paper.id)
    assert scoped["total_count"] == scoped["completed_count"] == 1
    with pytest.raises(AssessmentProblem):
        service.progress(db, paper.assignment_id, paper_instance_id=uuid4())


def test_stopped_text_judgment_is_not_reported_as_processing(real_context):
    db, _, paper, _, _ = real_context
    photos(real_context); start(real_context)
    tick(real_context); complete_vision(real_context); finish(real_context, verdict="uncertain")
    view = grading.submission_view(db, paper.id)
    assert view.grading_workflow["status"] == "needs_attention"
    assert view.grading_workflow["processing_item_ids"] == []
    assert view.summary.needs_review_count == 1
