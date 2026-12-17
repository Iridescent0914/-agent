"""One explicit class-level action; each student's results commit independently.

This service only schedules existing paid workers. It never performs HTTP in a
transaction, treats uncertain readings as errors, or overwrites teacher edits.
"""
from collections import Counter, defaultdict
from types import SimpleNamespace
from uuid import UUID

from sqlalchemy import select

from app.models import (
    AnswerCardArtifact, AnswerPageCollection, AnswerUploadBatch, AnswerUploadImage, AssessmentTask,
    Assignment, AssignmentGradingJob, AssignmentGradingRun, Attempt, AttemptRevision,
    PaperInstance, Student, Submission, VisionPageTask,
)
from app.schemas.assessment import AdoptPaperEquivalence, PaperEquivalenceRequest
from app.schemas.vision_pages import CreatePageVisionTasks, PageVisionAction
from app.services import answer_pages, answer_transcription, assessment, paper_equivalence, vision_pages
from app.services.assessment import AssessmentProblem, enabled, now
from app.services.equivalence_bailian import configuration as equivalence_configuration
from app.services.page_extraction import automatic_result, recover_routed_result

ACTIVE = {"queued", "extracting", "equivalence"}
REVIEWER = "system:assignment-grading"
REASON = "教师点击全部批改，系统按有效照片自动提取、判分并保存结果"


def _extraction_failure_message(code):
    return {
        "VISION_BUDGET_EXHAUSTED": "上次提取因视觉识别次数或费用额度不足被暂停；请联系维护人员调整额度后点击“全部批改”重试，无需重新上传照片",
        "MODEL_USAGE_UNKNOWN": "上次识别用量未知，已暂停提取；核对模型用量后可点击“全部批改”重试",
        "MODEL_TIMEOUT": "视觉模型识别超时，可重新提取本页，无需重新上传照片",
        "MODEL_RATE_LIMITED": "视觉模型请求过于频繁，请稍后重新提取本页",
        "MODEL_AUTH_FAILED": "视觉模型认证失败，请联系维护人员检查识别服务密钥后重试",
        "MODEL_PERMISSION_DENIED": "视觉模型访问被拒绝，请联系维护人员检查模型权限后重试",
        "MODEL_NOT_FOUND": "视觉模型不可用，请联系维护人员检查模型配置后重试",
        "MODEL_REQUEST_REJECTED": "视觉模型拒绝了识别请求，请联系维护人员检查请求配置后重试",
        "MODEL_PROVIDER_FAILED": "视觉识别服务请求失败，可稍后重新提取本页",
        "MODEL_SCHEMA_INVALID": "视觉模型返回的答案格式不完整或不符合要求，可重新提取本页",
        "MODEL_RESPONSE_TOO_LARGE": "视觉模型返回内容超出限制，请联系维护人员检查识别配置后重试",
        "VISION_INPUT_TOO_LARGE": "本页识别内容超出模型输入限制，请联系维护人员检查识别配置后重试",
        "IMAGE_INTEGRITY_ERROR": "答题页照片缺失或校验失败，请重新上传本页照片",
        "PAGE_IDENTITY_MISMATCH": "识别出的纸面编号与本页不一致，可重新提取；若仍不一致，请检查照片归属",
        "MAX_ATTEMPTS_REACHED": "本页提取已达尝试次数上限，可点击“重新提取”建立新的提取任务",
    }.get(code, "本页提取未完成，可重新提取" + (f"（错误代码：{code}）" if code else ""))


def _event(row, action, **detail):
    row.action_history = [*(row.action_history or []), {"action": action, "at": now().isoformat(), **detail}]


def _assignment(db, assignment_id, *, lock=False):
    query = select(Assignment).where(Assignment.id == assignment_id)
    if lock:
        query = query.with_for_update()
    row = db.scalar(query)
    if row is None:
        raise AssessmentProblem("NOT_FOUND", "作业不存在", 404)
    return row


def _papers(db, assignment_id):
    return list(db.scalars(select(PaperInstance).join(Student, Student.id == PaperInstance.student_id)
        .where(PaperInstance.assignment_id == assignment_id, PaperInstance.status == "published",
               PaperInstance.invalidated_at.is_(None), Student.archived_at.is_(None))
        .order_by(PaperInstance.student_id, PaperInstance.id)))


def _configs():
    try:
        vision = vision_pages.configuration()
    except AssessmentProblem as exc:
        vision = {"error_code": exc.code}
    try:
        equivalence = equivalence_configuration()
    except ValueError:
        equivalence = {"error_code": "EQUIVALENCE_CONFIG_INCOMPLETE"}
    return {"vision": vision, "equivalence": equivalence}


def _matching(db, assignment_id):
    return db.scalar(select(AnswerUploadBatch.id).where(AnswerUploadBatch.assignment_id == assignment_id,
        AnswerUploadBatch.status.in_(["uploading", "queued", "running"])).limit(1)) is not None


def _plan(db, paper):
    existing = db.scalar(select(Submission.id).where(Submission.paper_instance_id == paper.id))
    if existing:
        return {"status": "skipped", "error_code": "ALREADY_SUBMITTED", "error_message": "已有作答或成绩，已跳过",
                "submission_id": existing}
    if _photo_conflict(db, paper.id):
        return {"status": "needs_attention", "error_code": "PHOTO_CONFLICT",
                "error_message": "该学生有重复或冲突照片，请先明确使用哪张答题页"}
    complete = []
    for artifact in db.scalars(select(AnswerCardArtifact).join(AnswerPageCollection,
            AnswerPageCollection.artifact_id == AnswerCardArtifact.id)
            .where(AnswerCardArtifact.paper_instance_id == paper.id).order_by(AnswerCardArtifact.id)):
        view = answer_pages.collection_view(db, paper.id, artifact.id)
        if view["collection_ready"]:
            complete.append((artifact, view))
    if len(complete) != 1:
        return {"status": "needs_attention", "error_code": "MULTIPLE_COMPLETE_ARTIFACTS" if complete else "COLLECTION_INCOMPLETE",
                "error_message": "有多套完整答题卡，请先明确本次批改使用哪套照片" if complete else "答题卡尚未收齐或照片已过期，请补齐后重试"}
    artifact, view = complete[0]
    return {"status": "queued", "artifact_id": artifact.id, "snapshot": {
        "version_no": paper.version_no, "collection_revision": view["revision_no"],
        "collection_input_sha256": view["effective_input_sha256"], "manifest_sha256": artifact.manifest_sha256}}


def _photo_conflict(db, paper_id):
    return db.scalar(select(AnswerUploadImage.id).join(AnswerUploadBatch, AnswerUploadBatch.id == AnswerUploadImage.batch_id)
        .where(AnswerUploadImage.paper_instance_id == paper_id, AnswerUploadImage.status == "needs_attention",
               AnswerUploadBatch.status != "cancelled").limit(1)) is not None


def _run(db, assignment_id, run_id, *, lock=False):
    query = select(AssignmentGradingRun).where(AssignmentGradingRun.id == run_id,
                                              AssignmentGradingRun.assignment_id == assignment_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    run = db.scalar(query)
    if run is None:
        raise AssessmentProblem("NOT_FOUND", "批改任务不属于当前作业", 404)
    return run


def _jobs(db, run_id, *, lock=False):
    query = select(AssignmentGradingJob).where(AssignmentGradingJob.run_id == run_id).order_by(AssignmentGradingJob.id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return list(db.scalars(query))


def _counts(jobs):
    counts = Counter(job.status for job in jobs)
    return {"total_count": len(jobs), "completed_count": counts["completed"],
        "graded_count": sum(job.submission_id is not None and job.status != "skipped" for job in jobs),
        "attention_count": counts["needs_attention"] + counts["failed"], "skipped_count": counts["skipped"],
        "cancelled_count": counts["cancelled"], "pending_count": sum(counts[key] for key in ACTIVE)}


def run_view(db, assignment_id, run_id):
    enabled()
    run = _run(db, assignment_id, run_id)
    jobs = _jobs(db, run.id)
    labels = {paper.id: student for paper, student in db.execute(select(PaperInstance, Student)
        .join(Student, Student.id == PaperInstance.student_id).where(PaperInstance.id.in_([j.paper_instance_id for j in jobs])))}
    return {"id": str(run.id), "assignment_id": str(run.assignment_id), "operation_id": str(run.operation_id),
        "status": run.status, "revision_no": run.revision_no, **_counts(jobs),
        "created_at": run.created_at, "completed_at": run.completed_at,
        "jobs": [{"id": str(j.id), "paper_instance_id": str(j.paper_instance_id), "status": j.status,
            "student_code": labels[j.paper_instance_id].student_code,
            "student_name": labels[j.paper_instance_id].display_name,
            "artifact_id": str(j.artifact_id) if j.artifact_id else None,
            "submission_id": str(j.submission_id) if j.submission_id else None,
            "error_code": j.error_code, "error_message": j.error_message, "summary": j.summary,
            "pages": extraction_pages(db, j),
            "grading_url": f"/paper-instances/{j.paper_instance_id}/grading",
            "recognition_url": f"/paper-instances/{j.paper_instance_id}/recognize" + (f"?artifact_id={j.artifact_id}" if j.artifact_id else "")}
            for j in jobs]}


def extraction_pages(db, job):
    if not job.artifact_id:
        return []
    paper, artifact, collection = vision_pages._context(db, job.paper_instance_id, job.artifact_id)
    bindings = vision_pages.page_bindings(db, artifact, collection)
    result = []
    for number in range(1, artifact.total_pages + 1):
        binding = bindings.get(number)
        task = vision_pages._latest(db, collection.id, binding["sha256"]) if binding else None
        status, code, message = "waiting", None, None
        if not binding:
            status, code, message = "missing", "COLLECTION_INCOMPLETE", "尚未上传有效照片"
        elif task:
            error = vision_pages.binding_error(db, task, paper, artifact, collection, bindings)
            if error:
                status, code, message = "failed", error, "照片或配置已变化，请更新照片后重试批改"
            elif task.status in {"queued", "running"}:
                status = "extracting"
            elif task.status == "needs_review":
                try:
                    automatic_result(db, task)
                    status = "extracted"
                except AssessmentProblem as exc:
                    status, code, message = "failed", exc.code, str(exc)
            else:
                status, code = "failed", task.error_code
                message = "本页提取已停止，可重新提取" if task.status == "cancelled" else _extraction_failure_message(code)
        result.append({"page_no": number, "status": status, "error_code": code, "error_message": message,
            "task_id": str(task.id) if task else None, "task_revision_no": task.revision_no if task else None,
            "can_retry": bool(task and status == "failed" and not job.submission_id
                and not vision_pages.binding_error(db, task, paper, artifact, collection, bindings)
                and task.generation < vision_pages.MAX_GENERATIONS)})
    return result


def overview(db, assignment_id):
    enabled()
    _assignment(db, assignment_id)
    papers, config = _papers(db, assignment_id), _configs()
    plans = [_plan(db, paper) for paper in papers]
    ready = sum(plan["status"] == "queued" for plan in plans)
    busy = _matching(db, assignment_id)
    runs = list(db.scalars(select(AssignmentGradingRun).where(AssignmentGradingRun.assignment_id == assignment_id)
        .order_by(AssignmentGradingRun.created_at.desc(), AssignmentGradingRun.id.desc()).limit(20)))
    active = next((run for run in runs if run.status in {"queued", "running"}), None)
    real = config["vision"].get("provider") == "bailian" and not config["vision"].get("error_code")
    return {"ready_count": ready, "student_count": len(papers), "matching_in_progress": busy,
        "can_start": bool(ready and not busy and real and not active),
        "configuration": {"real_provider_available": bool(real)},
        "runs": [{"id": str(run.id), "status": run.status, "created_at": run.created_at} for run in runs],
        "active_run_id": str(active.id) if active else None}


def start(db, assignment_id, request):
    enabled()
    _assignment(db, assignment_id, lock=True)
    previous = db.scalar(select(AssignmentGradingRun).where(AssignmentGradingRun.operation_id == request.operation_id))
    if previous:
        if previous.assignment_id != assignment_id:
            raise AssessmentProblem("OPERATION_SCOPE_MISMATCH", "该操作编号属于其他作业")
        return run_view(db, assignment_id, previous.id)
    active = db.scalar(select(AssignmentGradingRun).where(AssignmentGradingRun.assignment_id == assignment_id,
        AssignmentGradingRun.status.in_(["queued", "running"])))
    if active:
        return run_view(db, assignment_id, active.id)
    if _matching(db, assignment_id):
        raise AssessmentProblem("MATCHING_IN_PROGRESS", "答题卡仍在上传或匹配，请匹配完成后点击全部批改")
    config = _configs()
    if config["vision"].get("provider") != "bailian" or config["vision"].get("synthetic", True):
        raise AssessmentProblem("REAL_VISION_REQUIRED", "请先启用真实视觉模型；模拟模式不能写入正式成绩", 422)
    papers = _papers(db, assignment_id)
    plans = [(paper, _plan(db, paper)) for paper in papers]
    if not any(plan["status"] == "queued" for _, plan in plans):
        raise AssessmentProblem("NO_READY_PAPERS", "暂无可批改试卷：请先补齐答题卡，已有成绩的试卷会自动跳过", 422)
    run = AssignmentGradingRun(assignment_id=assignment_id, operation_id=request.operation_id, provider_config=config)
    _event(run, "start", external_processing_authorized=True, automatic_grading_authorized=True)
    db.add(run); db.flush()
    for paper, plan in plans:
        job = AssignmentGradingJob(run_id=run.id, paper_instance_id=paper.id, **plan)
        if job.status not in ACTIVE:
            job.completed_at = now()
        db.add(job)
    db.flush()
    return run_view(db, assignment_id, run.id)


def _attempt_revisions(db, submission_id):
    return {str(attempt.id): attempt.revision_no for attempt in db.scalars(select(Attempt)
        .where(Attempt.submission_id == submission_id).order_by(Attempt.id))}


def start_after_upload(db, assignment_id, batch_id, request):
    """Persist the handoff before returning; closing the browser cannot stop it."""
    from app.services import answer_uploads
    enabled()
    _assignment(db, assignment_id, lock=True)
    batch = answer_uploads.batch_row(db, assignment_id, batch_id, lock=True)
    previous = db.scalar(select(AssignmentGradingRun).where(AssignmentGradingRun.operation_id == batch.operation_id))
    scope = str(request.paper_instance_id) if request.paper_instance_id else None
    if previous:
        event = previous.action_history[0]
        if previous.assignment_id != assignment_id or event.get("upload_batch_id") != str(batch.id) or event.get("paper_instance_id") != scope:
            raise AssessmentProblem("OPERATION_SCOPE_MISMATCH", "本批上传已用于其他批改范围")
        return {**answer_uploads.batch_view(db, assignment_id, batch.id), "grading_run_id": str(previous.id)}
    if db.scalar(select(AssignmentGradingRun.id).where(AssignmentGradingRun.assignment_id == assignment_id,
            AssignmentGradingRun.status.in_(["queued", "running"]))):
        raise AssessmentProblem("GRADING_IN_PROGRESS", "本次作业正在批改，请等待完成后继续上传；已上传照片会保留")
    config = _configs()
    if config["vision"].get("provider") != "bailian" or config["vision"].get("synthetic", True):
        raise AssessmentProblem("REAL_VISION_REQUIRED", "请先启用真实视觉模型；模拟模式不能自动批改", 422)
    papers = _papers(db, assignment_id)
    if request.paper_instance_id:
        papers = [paper for paper in papers if paper.id == request.paper_instance_id]
        if not papers:
            raise AssessmentProblem("NOT_FOUND", "学生试卷不属于本次作业或已失效", 404)
    if not papers:
        raise AssessmentProblem("NO_PUBLISHED_PAPERS", "本次作业没有有效已发布试卷", 422)
    answer_uploads.start_batch(db, assignment_id, batch.id)
    run = AssignmentGradingRun(assignment_id=assignment_id, operation_id=batch.operation_id,
        provider_config=config, status="queued")
    _event(run, "upload_and_grade", upload_batch_id=str(batch.id), paper_instance_id=scope,
        external_processing_authorized=True, automatic_grading_authorized=True)
    db.add(run); db.flush()
    for paper in papers:
        db.add(AssignmentGradingJob(run_id=run.id, paper_instance_id=paper.id, status="queued",
            snapshot={"upload_batch_id": str(batch.id)}))
    db.flush()
    return {**answer_uploads.batch_view(db, assignment_id, batch.id), "grading_run_id": str(run.id)}


def _bound_context(db, job):
    initial = db.get(PaperInstance, job.paper_instance_id)
    student = db.scalar(select(Student).where(Student.id == initial.student_id).with_for_update()
                        .execution_options(populate_existing=True))
    paper, artifact, collection = vision_pages._context(db, job.paper_instance_id, job.artifact_id, lock=True)
    if (student is None or student.archived_at or paper.status != "published" or paper.invalidated_at
            or paper.version_no != job.snapshot["version_no"]):
        raise AssessmentProblem("INPUT_STALE", "学生或试卷版本已改变，已停止自动批改")
    if _photo_conflict(db, paper.id):
        raise AssessmentProblem("PHOTO_CONFLICT", "该学生有重复或冲突照片，请先明确使用哪张答题页")
    view = answer_pages.collection_view(db, paper.id, artifact.id)
    if (not view["collection_ready"] or collection.revision_no != job.snapshot["collection_revision"]
            or view["effective_input_sha256"] != job.snapshot["collection_input_sha256"]
            or artifact.manifest_sha256 != job.snapshot["manifest_sha256"]):
        raise AssessmentProblem("PAGE_INPUT_CHANGED", "照片已改变、缺页或过期，请核对后重试")
    if job.submission_id and _attempt_revisions(db, job.submission_id) != job.snapshot.get("attempt_revisions"):
        raise AssessmentProblem("GRADES_CHANGED", "已有人工改答、重判或确认，已停止自动处理以保留修改")
    return paper, artifact, collection, view


def _terminal(job, status, code=None, message=None):
    job.status, job.error_code, job.error_message, job.completed_at = status, code, message, now()
    _event(job, status, error_code=code)


def advance(db, job, run):
    config = _configs()
    if config["vision"] != run.provider_config["vision"]:
        raise AssessmentProblem("CONFIG_CHANGED", "视觉配置已改变，请按当前配置重新发起批改")
    existing = db.scalar(select(Submission).where(Submission.paper_instance_id == job.paper_instance_id))
    if existing and existing.id != job.submission_id:
        job.submission_id = existing.id
        _terminal(job, "skipped", "ALREADY_SUBMITTED", "已有作答或成绩，已跳过")
        return
    if job.status == "queued" and job.snapshot.get("upload_batch_id") and not job.artifact_id:
        batch = db.get(AnswerUploadBatch, UUID(job.snapshot["upload_batch_id"]))
        if batch is None or batch.status == "cancelled":
            _terminal(job, "cancelled", "UPLOAD_CANCELLED", "本批上传已取消")
            return
        if batch.status in {"uploading", "queued", "running"} or _matching(db, run.assignment_id):
            return
        plan = _plan(db, db.get(PaperInstance, job.paper_instance_id))
        for key, value in plan.items():
            setattr(job, key, value)
        if job.status != "queued":
            job.completed_at = now()
            return
    paper, artifact, collection, view = _bound_context(db, job)
    if job.status == "queued":
        result = vision_pages.create_tasks(db, paper.id, artifact.id, CreatePageVisionTasks(
            expected_collection_revision=collection.revision_no, expected_input_sha256=view["effective_input_sha256"],
            reviewer=REVIEWER, reason=REASON), automatic_authorization={"grading_run_id": str(run.id),
            "authorized_at": run.action_history[-1]["at"], "mode": "automatic_grading"})
        job.snapshot = {**job.snapshot, "vision_task_ids": [task["id"] for task in result["current_tasks"]]}
        job.status = "extracting"
        _event(job, "extract")
        return
    if job.status == "extracting":
        tasks = list(db.scalars(select(VisionPageTask).where(VisionPageTask.id.in_(
            [UUID(value) for value in job.snapshot["vision_task_ids"]]))))
        if len(tasks) != artifact.total_pages:
            raise AssessmentProblem("PAGE_RESULT_INCOMPLETE", "提取任务未完整覆盖所有答题页")
        for task in tasks:
            recover_routed_result(db, task)
        if any(task.status in {"failed", "stale", "cancelled"} for task in tasks):
            error = next(task.error_code for task in tasks if task.status in {"failed", "stale", "cancelled"})
            message = _extraction_failure_message(error)
            raise AssessmentProblem(error or "PAGE_EXTRACTION_FAILED", message)
        if any(task.status in {"queued", "running"} for task in tasks):
            return
        output = answer_transcription.submit_automatic(db, paper.id, artifact.id, SimpleNamespace(
            expected_collection_revision=collection.revision_no, expected_input_sha256=view["effective_input_sha256"],
            reviewer=REVIEWER, reason=REASON), grading_run_id=run.id)
        job.submission_id, job.status = output.submission_id, "equivalence"
        _hold_candidates(db, job, run)
        job.snapshot = {**job.snapshot, "attempt_revisions": _attempt_revisions(db, output.submission_id)}
        from app.services.submission_workflow import submission_view
        job.summary = submission_view(db, paper.id).summary.model_dump()
        _event(job, "rule_grade")
        return
    report = paper_equivalence.preview(db, paper.id)
    candidates = [unit for unit in report["units"] if unit["eligible"]]
    if not candidates:
        _finish_job(db, job)
        return
    if config["equivalence"].get("provider") != "bailian" or config["equivalence"] != run.provider_config["equivalence"]:
        raise AssessmentProblem("EQUIVALENCE_CONFIG_INCOMPLETE", "规则成绩已保存，文本判断配置不可用或已改变，请处理后重试")
    paper_equivalence.schedule(db, paper.id, PaperEquivalenceRequest(expected_input_sha256=report["input_sha256"],
        reviewer=REVIEWER, reason=REASON))
    report = paper_equivalence.preview(db, paper.id)
    candidates = [unit for unit in report["units"] if unit["eligible"]]
    job.snapshot = {**job.snapshot, "assessment_task_ids": [unit["task"]["id"] for unit in candidates if unit["task"]]}
    if any(unit["task"] and unit["task"]["status"] in {"queued", "running"} for unit in candidates):
        return
    groups = defaultdict(list)
    for unit in candidates:
        groups[unit["paper_instance_item_id"]].append(unit)
    ready = [unit["task"]["id"] for units in groups.values()
             if all(unit["task"] and unit["task"]["adoptable"] for unit in units) for unit in units]
    if ready:
        paper_equivalence.adopt(db, paper.id, AdoptPaperEquivalence(
            expected_input_sha256=report["input_sha256"], task_ids=[UUID(value) for value in ready],
            reviewer=REVIEWER, reason=REASON), automatic_run_id=run.id)
        job.snapshot = {**job.snapshot, "attempt_revisions": _attempt_revisions(db, job.submission_id)}
    if len(ready) != len(candidates):
        _finish_job(db, job, attention=True)
        job.error_code = "MODEL_RESULT_UNCERTAIN"
        job.error_message = "等价模型未能完成部分答案判分，点击全部批改可重新判断"
        codes = {unit["task"]["error_code"] for unit in candidates if unit["task"] and unit["task"].get("error_code")}
        if codes & {"BUDGET_EXHAUSTED", "MODEL_USAGE_UNKNOWN"}:
            job.error_code = "BUDGET_EXHAUSTED" if "BUDGET_EXHAUSTED" in codes else "MODEL_USAGE_UNKNOWN"
            job.error_message = "文本判断次数或费用额度已用完，请调整额度后重试异常批改" if job.error_code == "BUDGET_EXHAUSTED" else (
                "上次文本判断用量未知，已暂停；可点击重试异常批改继续")
    else:
        _finish_job(db, job)


def _hold_candidates(db, job, run):
    """An exact-text mismatch awaiting semantics is not a final wrong answer."""
    from copy import deepcopy
    from app.services import submission_workflow as grading
    report = paper_equivalence.preview(db, job.paper_instance_id)
    pending = {UUID(unit["paper_instance_item_id"]) for unit in report["units"] if unit["eligible"]}
    if not pending:
        return
    for attempt in db.scalars(select(Attempt).where(Attempt.submission_id == job.submission_id,
                                                   Attempt.paper_instance_item_id.in_(pending))):
        before = deepcopy(grading._attempt_state(attempt))
        attempt.grade_status, attempt.is_correct = "needs_review", None
        attempt.revision_no += 1
        attempt.grading_details = {**attempt.grading_details, "automatic_grading_pending": {"grading_run_id": str(run.id)}}
        db.add(AttemptRevision(attempt_id=attempt.id, revision_no=attempt.revision_no,
            before_state=before, after_state=grading._attempt_state(attempt), operator_type="system",
            operator_id=REVIEWER, reason="等待自动模型判断，尚未计为错误"))
    db.flush()
    grading.refresh_student_profiles(db, db.get(PaperInstance, job.paper_instance_id).student_id)


def _finish_job(db, job, *, attention=False):
    from app.services.submission_workflow import submission_view
    result = submission_view(db, job.paper_instance_id)
    job.summary = result.summary.model_dump()
    needs_review = result.summary.needs_review_count > 0
    _terminal(job, "needs_attention" if attention or needs_review else "completed",
              "UNRESOLVED_ANSWERS" if needs_review else None, "等价模型尚未完成判分，点击全部批改可继续" if needs_review else None)


def update_run(db, run_id):
    run = db.scalar(select(AssignmentGradingRun).where(AssignmentGradingRun.id == run_id)
                    .with_for_update().execution_options(populate_existing=True))
    if run.status == "cancelled":
        return
    counts = _counts(_jobs(db, run.id))
    status = "running" if counts["pending_count"] else "needs_attention" if counts["attention_count"] else "completed"
    if run.status != status:
        run.status, run.revision_no = status, run.revision_no + 1
        run.completed_at = None if counts["pending_count"] else now()


def action(db, assignment_id, run_id, action, request):
    enabled()
    _assignment(db, assignment_id, lock=True)
    run = _run(db, assignment_id, run_id, lock=True)
    if run.revision_no != request.expected_revision_no:
        raise AssessmentProblem("REVISION_CONFLICT", "批改任务状态已变化，请刷新后操作")
    jobs = _jobs(db, run.id, lock=True)
    if action == "cancel":
        for job in jobs:
            if job.status in ACTIVE:
                _cancel_owned_tasks(db, job, run.id)
                _terminal(job, "cancelled")
        run.status, run.completed_at = "cancelled", now()
    else:
        other = db.scalar(select(AssignmentGradingRun.id).where(AssignmentGradingRun.assignment_id == assignment_id,
            AssignmentGradingRun.id != run.id, AssignmentGradingRun.status.in_(["queued", "running"])))
        if other:
            raise AssessmentProblem("GRADING_IN_PROGRESS", "本次作业已有另一批改任务正在进行")
        if _matching(db, assignment_id):
            raise AssessmentProblem("MATCHING_IN_PROGRESS", "请等待照片上传及匹配结束后再重试")
        run.provider_config = _configs()
        for job in jobs:
            if job.status not in {"failed", "needs_attention", "cancelled"}:
                continue
            try:
                with db.begin_nested():
                    if job.submission_id:
                        _bound_context(db, job)
                        _retry_tasks(db, job, vision=False)
                        job.status = "equivalence"
                    else:
                        if job.error_code == "TEACHER_TRANSCRIPTION_EXISTS":
                            raise AssessmentProblem("TEACHER_TRANSCRIPTION_EXISTS", "已有人工核对或修改的答案，请在原批改页处理")
                        paper = db.get(PaperInstance, job.paper_instance_id)
                        plan = _plan(db, paper)
                        for key, value in plan.items():
                            setattr(job, key, value)
                        if job.status != "queued":
                            job.completed_at = now()
                            continue
                        _retry_tasks(db, job, vision=True)
                    job.next_poll_at, job.completed_at = now(), None
                    job.error_code, job.error_message = None, None
                    _event(job, "retry", authorized_at=now().isoformat())
            except AssessmentProblem as exc:
                _terminal(job, "needs_attention", exc.code, str(exc)[:500])
        run.status, run.completed_at = "running", None
    run.revision_no += 1
    _event(run, action, external_processing_authorized=True, automatic_grading_authorized=True)
    db.flush()
    if action != "cancel":
        update_run(db, run.id)
    return run_view(db, assignment_id, run.id)


def retry_page(db, assignment_id, run_id, job_id, page_no, request):
    enabled()
    _assignment(db, assignment_id, lock=True)
    run = _run(db, assignment_id, run_id, lock=True)
    job = db.scalar(select(AssignmentGradingJob).where(AssignmentGradingJob.id == job_id,
        AssignmentGradingJob.run_id == run.id).with_for_update().execution_options(populate_existing=True))
    if job is None:
        raise AssessmentProblem("NOT_FOUND", "该学生不属于本次批改", 404)
    previous = next((event for event in job.action_history
                     if event.get("operation_id") == str(request.operation_id)), None)
    if previous:
        if previous.get("page_no") != page_no or previous.get("task_id") != str(request.expected_task_id):
            raise AssessmentProblem("OPERATION_SCOPE_MISMATCH", "该操作编号已用于其他答题页")
        return run_view(db, assignment_id, run.id)
    if job.submission_id or db.scalar(select(Submission.id).where(Submission.paper_instance_id == job.paper_instance_id)):
        raise AssessmentProblem("ALREADY_SUBMITTED", "已有成绩，重新提取不会覆盖原成绩")
    other = db.scalar(select(AssignmentGradingRun.id).where(AssignmentGradingRun.assignment_id == assignment_id,
        AssignmentGradingRun.id != run.id, AssignmentGradingRun.status.in_(["queued", "running"])))
    if other or _matching(db, assignment_id):
        raise AssessmentProblem("GRADING_IN_PROGRESS", "请等待当前上传匹配或另一批改任务结束")
    if _configs()["vision"] != run.provider_config["vision"]:
        raise AssessmentProblem("CONFIG_CHANGED", "视觉配置已变化，请重新发起批改")
    paper, artifact, collection, _ = _bound_context(db, job)
    page = next((value for value in extraction_pages(db, job) if value["page_no"] == page_no), None)
    if not page:
        raise AssessmentProblem("NOT_FOUND", "答题页不存在", 404)
    if page["task_id"] != str(request.expected_task_id) or page["task_revision_no"] != request.expected_task_revision_no:
        raise AssessmentProblem("REVISION_CONFLICT", "本页提取状态已变化，请刷新后操作")
    if not page["can_retry"]:
        raise AssessmentProblem("PAGE_NOT_RETRYABLE", "本页已提取成功、正在提取或照片已失效，无需重复提取")
    task = db.scalar(select(VisionPageTask).where(VisionPageTask.id == request.expected_task_id)
                     .with_for_update().execution_options(populate_existing=True))
    recovered = recover_routed_result(db, task)
    if recovered:
        try:
            automatic_result(db, task)
        except AssessmentProblem:
            recovered = False
    if not recovered:
        # This click authorizes only the selected page; other results stay intact.
        vision_pages.task_action(db, paper.id, artifact.id, task.id, "rerun",
            PageVisionAction(expected_revision_no=task.revision_no, reviewer=REVIEWER, reason=f"教师重新提取答题页 {page_no}"),
            automatic_authorization={"grading_run_id": str(run.id), "authorized_at": now().isoformat(), "mode": "automatic_grading"})
    current = vision_pages.list_tasks(db, paper.id, artifact.id)["current_tasks"]
    job.snapshot = {**job.snapshot, "vision_task_ids": [value["id"] for value in current]}
    job.status, job.error_code, job.error_message = "extracting", None, None
    job.completed_at, job.next_poll_at = None, now()
    _event(job, "retry_page", operation_id=str(request.operation_id), page_no=page_no,
           task_id=str(request.expected_task_id), reused_result=recovered)
    run.status, run.completed_at, run.revision_no = "running", None, run.revision_no + 1
    _event(run, "retry_page", job_id=str(job.id), page_no=page_no,
           external_processing_authorized=True, automatic_grading_authorized=True)
    db.flush()
    return run_view(db, assignment_id, run.id)


def _retry_tasks(db, job, *, vision):
    if vision and job.artifact_id:
        report = vision_pages.list_tasks(db, job.paper_instance_id, job.artifact_id)
        for task in report["current_tasks"]:
            row = db.get(VisionPageTask, UUID(task["id"]))
            recover_routed_result(db, row)
            if row.status == "needs_review":
                try:
                    automatic_result(db, row)
                    continue
                except AssessmentProblem:
                    pass
            if row.status in {"failed", "cancelled", "needs_review"}:
                action = "rerun" if row.status == "needs_review" or row.attempt_count >= row.max_attempts else "retry"
                vision_pages.task_action(db, job.paper_instance_id, job.artifact_id, row.id, action,
                    PageVisionAction(expected_revision_no=row.revision_no, reviewer=REVIEWER, reason="教师点击重试异常批改"))
    elif not vision:
        report = paper_equivalence.preview(db, job.paper_instance_id)
        for unit in report["units"]:
            task = unit["task"]
            if (unit["eligible"] and task and task["status"] in {"failed", "cancelled", "succeeded"}
                    and not task["adoptable"]):
                assessment.task_action(db, UUID(task["id"]), "rerun", "教师点击重试异常批改")


def _cancel_owned_tasks(db, job, run_id):
    for task in db.scalars(select(VisionPageTask).where(VisionPageTask.id.in_(
            [UUID(value) for value in job.snapshot.get("vision_task_ids", [])]))):
        authorization = task.snapshot.get("external_processing_authorization") or {}
        if authorization.get("grading_run_id") == str(run_id) and task.status in {"queued", "running"}:
            vision_pages.task_action(db, job.paper_instance_id, job.artifact_id, task.id, "cancel",
                PageVisionAction(expected_revision_no=task.revision_no, reviewer=REVIEWER, reason="教师取消全部批改"))
    for task in db.scalars(select(AssessmentTask).where(AssessmentTask.id.in_(
            [UUID(value) for value in job.snapshot.get("assessment_task_ids", [])]))):
        if task.status in {"queued", "running"} and any(event.get("action") == "paper_schedule"
                and event.get("reason") == REASON for event in task.action_history):
            assessment.task_action(db, task.id, "cancel", "教师取消全部批改")
