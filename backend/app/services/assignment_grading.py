"""One explicit class-level action; each student's results commit independently.

This service only schedules existing paid workers. It never performs HTTP in a
transaction, treats uncertain readings as errors, or overwrites teacher edits.
"""
from collections import Counter, defaultdict
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID

from sqlalchemy import func, select

from app.models import (
    AnswerCardArtifact, AnswerPageCollection, AnswerTranscription, AnswerUploadBatch, AnswerUploadImage, AssessmentTask,
    Assignment, AssignmentGradingJob, AssignmentGradingRun, Attempt, AttemptRevision,
    PaperInstance, PaperInstanceItem, Student, Submission, VisionPageCall, VisionPageTask,
)
from app.schemas.assessment import AdoptPaperEquivalence, PaperEquivalenceRequest
from app.schemas.vision_pages import CreatePageVisionTasks, PageVisionAction
from app.services import answer_pages, answer_transcription, assessment, paper_equivalence, vision_pages
from app.services.assessment import AssessmentProblem, enabled, now
from app.services.equivalence_bailian import configuration as equivalence_configuration
from app.services.page_extraction import automatic_result, recover_routed_result
from app.services.teaching_retry import retrying

ACTIVE = {"queued", "extracting", "equivalence"}
PHOTO_RETAKE_BLOCKERS = {"PAGE_INPUT_CHANGED", "PAGE_IDENTITY_MISMATCH", "PAGE_RESULT_UNVERIFIED",
    "PAGE_RESULT_INCOMPLETE", "MODEL_SCHEMA_INVALID", "MODEL_TIMEOUT", "MODEL_RATE_LIMITED",
    "MODEL_PROVIDER_FAILED", "MODEL_RESPONSE_TOO_LARGE", "IMAGE_INTEGRITY_ERROR", "IMAGE_EXPIRED",
    "MAX_ATTEMPTS_REACHED", "UNRESOLVED_ANSWERS", "MODEL_RESULT_UNCERTAIN"}
PHOTO_BLOCKERS = {"PHOTO_CONFLICT", "COLLECTION_INCOMPLETE", "GRADES_CHANGED"} | PHOTO_RETAKE_BLOCKERS
REVIEWER = "system:assignment-grading"
REASON = "教师点击全部批改，系统按有效照片自动提取、判分并保存结果"


def _extraction_failure_message(code):
    return {
        "VISION_BUDGET_EXHAUSTED": "视觉识别次数或费用额度不足，已暂停提取；请联系维护人员调整额度后，在对应异常项重试，无需重新上传照片",
        "MODEL_USAGE_UNKNOWN": "上次模型调用用量未知，自动重试已暂停；请联系维护人员核对用量后再处理，可直接人工判分",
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


def _plan(db, paper, *, repair=False):
    existing = db.scalar(select(Submission.id).where(Submission.paper_instance_id == paper.id))
    repair_artifact = None
    if existing:
        head = db.scalar(select(AnswerTranscription).where(AnswerTranscription.submission_id == existing)) if repair else None
        from app.services.grading_recovery import repairable_page_nos
        if head:
            repair_artifact = UUID(head.evidence["artifact_id"])
        if not repair_artifact or not repairable_page_nos(db, paper.id, repair_artifact):
            return {"status": "skipped", "error_code": "ALREADY_SUBMITTED", "error_message": "已有作答或成绩，已跳过",
                    "submission_id": existing}
    if _photo_conflict(db, paper.id):
        return {"status": "needs_attention", "error_code": "PHOTO_CONFLICT",
                "error_message": "该学生有重复或冲突照片，请先明确使用哪张答题页"}
    complete, partial = [], []
    for artifact in db.scalars(select(AnswerCardArtifact).join(AnswerPageCollection,
            AnswerPageCollection.artifact_id == AnswerCardArtifact.id)
            .where(AnswerCardArtifact.paper_instance_id == paper.id).order_by(AnswerCardArtifact.id)):
        if repair_artifact and artifact.id != repair_artifact:
            continue
        view = answer_pages.collection_view(db, paper.id, artifact.id)
        if view["collection_ready"]:
            complete.append((artifact, view))
        elif view["is_active"] and any(page["status"] == "uploaded" for page in view["pages"]):
            partial.append((artifact, view))
    if not complete and len(partial) == 1:
        complete = partial
    if len(complete) != 1:
        return {"status": "needs_attention", "error_code": "MULTIPLE_COMPLETE_ARTIFACTS" if complete else "COLLECTION_INCOMPLETE",
                "error_message": "有多套完整答题卡，请先明确本次批改使用哪套照片" if complete else "答题卡尚未收齐或照片已过期，请补齐后重试"}
    artifact, view = complete[0]
    if existing:
        from app.services.grading_recovery import repairable_page_nos
        if not repairable_page_nos(db, paper.id, artifact.id):
            return {"status": "skipped", "submission_id": existing, "error_code": "ALREADY_SUBMITTED",
                    "error_message": "已有成绩，已保留；仅未识别成功的答案可重新提取"}
    return {"status": "queued", "artifact_id": artifact.id, **({"submission_id": existing} if existing else {}), "snapshot": {
        "version_no": paper.version_no, "collection_revision": view["revision_no"],
        "collection_input_sha256": view["effective_input_sha256"], "manifest_sha256": artifact.manifest_sha256,
        **({"attempt_revisions": _attempt_revisions(db, existing)} if existing else {})}}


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


def _latest_job_query(paper_id):
    return select(AssignmentGradingJob).join(AssignmentGradingRun).where(
        AssignmentGradingJob.paper_instance_id == paper_id).order_by(
        AssignmentGradingRun.created_at.desc(), AssignmentGradingRun.action_history[0]["at"].astext.desc().nulls_last(),
        AssignmentGradingRun.id.desc()).limit(1)


def paper_workflow_status(db, paper_id):
    job = db.scalar(_latest_job_query(paper_id))
    if job is None:
        return {"status": "unsubmitted", "processing_item_ids": []}
    run = db.get(AssignmentGradingRun, job.run_id)
    active = run.status in {"queued", "running"} and job.status in ACTIVE
    pending = list(db.scalars(select(Attempt.paper_instance_item_id).join(Submission,
        Submission.id == Attempt.submission_id).where(Submission.paper_instance_id == paper_id,
        Attempt.grade_status == "needs_review", Attempt.manual_override.is_(False)))) if active else []
    photos = []
    if job.artifact_id:
        view = answer_pages.collection_view(db, paper_id, job.artifact_id)
        by_id = {image["id"]: image for image in view["images"]}
        photos = [{"page_no": page["page_no"], "image_url": by_id[page["effective_image_id"]]["image_url"]}
            for page in view["pages"] if page["effective_image_id"] in by_id and by_id[page["effective_image_id"]]["available"]]
    return {"status": job.status if active else "needs_attention" if job.status in ACTIVE else job.status,
        "processing_item_ids": [str(value) for value in pending], "run_id": str(run.id), "job_id": str(job.id),
        "photos": photos,
        "error_code": job.error_code if not active else None, "error_message": job.error_message if not active else None}


def run_view(db, assignment_id, run_id):
    enabled()
    run = _run(db, assignment_id, run_id)
    jobs = _jobs(db, run.id)
    submissions = dict(db.execute(select(Submission.paper_instance_id, Submission.id).where(
        Submission.paper_instance_id.in_([job.paper_instance_id for job in jobs]))).all())
    submission_ids = [submissions.get(job.paper_instance_id, job.submission_id) for job in jobs]
    attempts_by_submission = defaultdict(list)
    for attempt in db.scalars(select(Attempt).where(Attempt.submission_id.in_(
            [value for value in submission_ids if value]))):
        attempts_by_submission[attempt.submission_id].append(attempt)
    item_map = {item.id: item for item in db.scalars(select(PaperInstanceItem).where(
        PaperInstanceItem.paper_instance_id.in_([job.paper_instance_id for job in jobs])))}
    rendered, retry_count = [], 0
    for job, submission_id in zip(jobs, submission_ids):
        attempts = attempts_by_submission[submission_id]
        issues = []
        for attempt in attempts:
            if attempt.grade_status != "needs_review":
                continue
            item = item_map[attempt.paper_instance_item_id]
            raw = attempt.grading_details.get("recognition_issues", [])
            for unit in raw or [{}]:
                reason = {"ambiguous": "涂改答案无法辨认", "illegible": "字迹无法辨认",
                          "missing": "答题页或作答区域缺失"}.get(unit.get("recognition_status"), "该题未能自动判定")
                code = unit.get("issue_code")
                issues.append({"order_no": item.order_no, "subquestion_no": unit.get("subquestion_no"),
                    "blank_no": unit.get("blank_no"), "page_no": unit.get("page_no"),
                    "message": _extraction_failure_message(code) if code else reason,
                    "advice": "请对照答题卡原图或纸卷，直接人工判定本题正确或错误；已完成题目的成绩保留。"})
        pages = extraction_pages(db, job)
        retry_count += sum(page.get("workflow_status") == "retrying" for page in pages)
        for task in db.scalars(select(AssessmentTask).where(AssessmentTask.id.in_(
                [UUID(value) for value in job.snapshot.get("assessment_task_ids", [])]))):
            retry_count += retrying(task)
        effective_status = job.status
        if job.status == "skipped" and issues:
            effective_status = "needs_attention"
        if job.status in {"needs_attention", "failed"} and attempts and not issues:
            effective_status = "completed"
        summary = {"total_count": len(attempts), "correct_count": sum(a.is_correct is True for a in attempts),
            "incorrect_count": sum(a.is_correct is False for a in attempts),
            "needs_review_count": sum(a.grade_status == "needs_review" for a in attempts)} if attempts else job.summary
        rendered.append({"status": effective_status, "issues": issues, "pages": pages, "summary": summary})
    display_jobs = [SimpleNamespace(status=row["status"], submission_id=submission_id)
        for row, submission_id in zip(rendered, submission_ids)]
    counts = _counts(display_jobs)
    status = run.status if run.status in {"queued", "running", "cancelled"} else (
        "needs_attention" if counts["attention_count"] else "completed")
    labels = {paper.id: student for paper, student in db.execute(select(PaperInstance, Student)
        .join(Student, Student.id == PaperInstance.student_id).where(PaperInstance.id.in_([j.paper_instance_id for j in jobs])))}
    return {"id": str(run.id), "assignment_id": str(run.assignment_id), "operation_id": str(run.operation_id),
        "status": status, "revision_no": run.revision_no, **counts,
        "workflow_status": "retrying" if retry_count else "processing" if status == "running" else status,
        "retrying_count": retry_count,
        "created_at": run.created_at, "completed_at": run.completed_at,
        "jobs": [{"id": str(j.id), "paper_instance_id": str(j.paper_instance_id), "status": rendered[index]["status"],
            "student_code": labels[j.paper_instance_id].student_code,
            "student_name": labels[j.paper_instance_id].display_name,
            "artifact_id": str(j.artifact_id) if j.artifact_id else None,
            "submission_id": str(submission_ids[index]) if submission_ids[index] else None,
            "run_id": str(run.id),
            "error_code": j.error_code if rendered[index]["status"] != "completed" else None,
            "error_message": j.error_message if rendered[index]["status"] != "completed" else None,
            "summary": rendered[index]["summary"],
            "pages": rendered[index]["pages"], "issues": rendered[index]["issues"],
            "grading_url": f"/paper-instances/{j.paper_instance_id}/grading",
            "recognition_url": f"/paper-instances/{j.paper_instance_id}/recognize" + (f"?artifact_id={j.artifact_id}" if j.artifact_id else "")}
            for index, j in enumerate(jobs)]}


def extraction_pages(db, job):
    if not job.artifact_id:
        return []
    paper, artifact, collection = vision_pages._context(db, job.paper_instance_id, job.artifact_id)
    bindings = vision_pages.page_bindings(db, artifact, collection)
    from app.services.grading_recovery import repairable_page_nos
    repairable = repairable_page_nos(db, job.paper_instance_id, job.artifact_id) if job.submission_id else set()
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
            "workflow_status": "retrying" if task and retrying(task) else status,
            "task_id": str(task.id) if task else None, "task_revision_no": task.revision_no if task else None,
            "can_retry": bool(task and status == "failed" and (not job.submission_id or number in repairable)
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


def progress(db, assignment_id, *, paper_instance_id=None):
    """Current papers across all upload batches, never just the latest click."""
    enabled()
    _assignment(db, assignment_id)
    papers = _papers(db, assignment_id)
    if paper_instance_id:
        papers = [paper for paper in papers if paper.id == paper_instance_id]
        if not papers:
            raise AssessmentProblem("NOT_FOUND", "学生试卷不属于本次作业", 404)
    ids = [paper.id for paper in papers]
    ranked = select(AssignmentGradingJob.id, func.row_number().over(
        partition_by=AssignmentGradingJob.paper_instance_id, order_by=(AssignmentGradingRun.created_at.desc(),
            AssignmentGradingRun.action_history[0]["at"].astext.desc().nulls_last(), AssignmentGradingRun.id.desc()))
        .label("position")).join(AssignmentGradingRun).where(AssignmentGradingJob.paper_instance_id.in_(ids)).subquery()
    latest = list(db.scalars(select(AssignmentGradingJob).join(ranked, ranked.c.id == AssignmentGradingJob.id)
        .where(ranked.c.position == 1)))
    views = {run_id: run_view(db, assignment_id, run_id) for run_id in {job.run_id for job in latest}}
    current = {job.paper_instance_id: next(row for row in views[job.run_id]["jobs"] if row["id"] == str(job.id)) for job in latest}
    submissions = dict(db.execute(select(Submission.paper_instance_id, Submission.id).where(
        Submission.paper_instance_id.in_(ids))).all())
    pending = Counter(db.scalars(select(Attempt.submission_id).where(
        Attempt.submission_id.in_(list(submissions.values())), Attempt.grade_status == "needs_review")))
    students = {student.id: student for student in db.scalars(select(Student).where(Student.id.in_([p.student_id for p in papers])))}
    rows = []
    for paper in papers:
        student, submission_id = students[paper.student_id], submissions.get(paper.id)
        row = current.get(paper.id, {"id": f"unsubmitted-{paper.id}", "paper_instance_id": str(paper.id),
            "student_code": student.student_code, "student_name": student.display_name, "pages": [], "issues": [],
            "status": "needs_attention", "run_id": None, "error_code": "SUBMISSION_REQUIRED",
            "error_message": "尚未完成批改，请上传答题卡；照片已匹配时可继续批改未完成作业",
            "grading_url": f"/paper-instances/{paper.id}/grading", "recognition_url": f"/paper-instances/{paper.id}/recognize"})
        row = {**row, "submission_id": str(submission_id) if submission_id else None}
        if submission_id and not pending[submission_id]:
            row.update(status="completed", error_code=None, error_message=None, issues=[])
        elif row["status"] == "skipped":
            row["status"] = "needs_attention"
        rows.append(row)
    counts = Counter(row["status"] for row in rows)
    active = sum(counts[status] for status in ACTIVE)
    attention = sum(counts[status] for status in ("needs_attention", "failed", "cancelled"))
    status = "running" if active else "needs_attention" if attention else "completed"
    from app.services import answer_uploads
    photos = []
    batches = list(db.scalars(select(AnswerUploadBatch).where(AnswerUploadBatch.assignment_id == assignment_id,
        AnswerUploadBatch.status == "needs_attention")))
    for batch in batches:
        view = answer_uploads.batch_view(db, assignment_id, batch.id)
        if paper_instance_id and view["paper_instance_id"] != str(paper_instance_id):
            allowed = lambda image: image["paper_instance_id"] == str(paper_instance_id)
        else:
            allowed = lambda image: True
        photos.extend({**image, "batch_id": str(batch.id)} for image in view["images"]
            if image["status"] in {"failed", "needs_attention"} and allowed(image))
    retry_count = sum(view["retrying_count"] for view in views.values())
    return {"id": str(assignment_id), "has_runs": bool(latest), "status": status,
        "workflow_status": "retrying" if active and retry_count else "processing" if active else status,
        "total_count": len(rows), "completed_count": counts["completed"], "graded_count": len(submissions),
        "attention_count": attention, "skipped_count": 0, "cancelled_count": counts["cancelled"],
        "pending_count": active, "retrying_count": retry_count, "jobs": rows, "photo_issues": photos}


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
    if batch.status == "cancelled":
        raise AssessmentProblem("UPLOAD_CANCELLED", "本批上传已取消，请选择有效的上传批次", 422)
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
    for image in db.scalars(select(AnswerUploadImage).where(AnswerUploadImage.batch_id == batch.id)):
        answer_uploads._event(image, "automatic_retry_authorized", grading_run_id=str(run.id))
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
    if (not view["is_active"] or collection.revision_no != job.snapshot["collection_revision"]
            or view["effective_input_sha256"] != job.snapshot["collection_input_sha256"]
            or artifact.manifest_sha256 != job.snapshot["manifest_sha256"]):
        raise AssessmentProblem("PAGE_INPUT_CHANGED", "照片已改变、缺页或过期，请核对后重试")
    if job.submission_id:
        current = _attempt_revisions(db, job.submission_id)
        frozen = job.snapshot.get("attempt_revisions") or {}
        changed = [attempt for attempt in db.scalars(select(Attempt).where(
            Attempt.submission_id == job.submission_id)) if frozen.get(str(attempt.id)) != attempt.revision_no]
        if set(current) != set(frozen) or any(
                not attempt.manual_override or attempt.grade_status != "teacher_confirmed" for attempt in changed):
            raise AssessmentProblem("GRADES_CHANGED", "作答或评分依据已改变，请核对后继续；人工判分会保留")
        if changed:
            protected = {str(attempt.paper_instance_item_id) for attempt in changed}
            for task in db.scalars(select(AssessmentTask).where(AssessmentTask.id.in_(
                    [UUID(value) for value in job.snapshot.get("assessment_task_ids", [])]))):
                if (task.snapshot.get("paper_instance_item_id") in protected and task.status == "queued"
                        and any(event.get("grading_run_id") == str(job.run_id)
                                and event.get("action") == "automatic_retry_authorized" for event in task.action_history)):
                    # Revalidation retires queued inputs. In-flight calls keep
                    # their reservation until finish records the actual cost.
                    assessment.get_task(db, task.id)
            job.snapshot = {**job.snapshot, "attempt_revisions": current}
            _event(job, "preserve_manual_verdicts", item_ids=sorted(protected))
    return paper, artifact, collection, view


def _terminal(job, status, code=None, message=None):
    job.status, job.error_code, job.error_message, job.completed_at = status, code, message, now()
    _event(job, status, error_code=code)


def advance(db, job, run):
    config = _configs()
    if config["vision"] != run.provider_config["vision"]:
        raise AssessmentProblem("CONFIG_CHANGED", "视觉配置已改变，请按当前配置重新发起批改")
    existing = db.scalar(select(Submission).where(Submission.paper_instance_id == job.paper_instance_id))
    if job.status == "queued" and job.snapshot.get("upload_batch_id") and not job.artifact_id:
        batch = db.get(AnswerUploadBatch, UUID(job.snapshot["upload_batch_id"]))
        if batch is None or batch.status == "cancelled":
            _terminal(job, "cancelled", "UPLOAD_CANCELLED", "本批上传已取消")
            return
        if batch.status in {"uploading", "queued", "running"}:
            return
        plan = _plan(db, db.get(PaperInstance, job.paper_instance_id), repair=True)
        for key, value in plan.items():
            setattr(job, key, value)
        if job.status != "queued":
            job.completed_at = now()
            return
    if existing and existing.id != job.submission_id:
        job.submission_id = existing.id
        _terminal(job, "skipped", "ALREADY_SUBMITTED", "已有作答或成绩，已跳过")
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
        for task in tasks:
            recover_routed_result(db, task)
        if any(task.status in {"queued", "running"} for task in tasks):
            return
        # Validate all available pages in the transcription service. Final failed
        # pages become unresolved items while valid classmates/items proceed.
        submit = answer_transcription.repair_automatic if job.submission_id else answer_transcription.submit_automatic
        output = submit(db, paper.id, artifact.id, SimpleNamespace(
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
        reviewer=REVIEWER, reason=REASON), automatic_run_id=run.id)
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
        job.error_message = "部分答案未能自动判定，请对照答题卡人工判定对错"
        codes = {unit["task"]["error_code"] for unit in candidates if unit["task"] and unit["task"].get("error_code")}
        if codes & {"BUDGET_EXHAUSTED", "MODEL_USAGE_UNKNOWN"}:
            job.error_code = "BUDGET_EXHAUSTED" if "BUDGET_EXHAUSTED" in codes else "MODEL_USAGE_UNKNOWN"
            job.error_message = "文本判断次数或费用额度已用完，请联系维护人员处理，或直接人工判分" if job.error_code == "BUDGET_EXHAUSTED" else (
                "上次文本判断用量未知，已暂停；请联系维护人员核对用量，或直接人工判分")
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
        if attempt.grade_status == "needs_review" and attempt.grading_details.get("automatic_grading_pending"):
            continue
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
              "UNRESOLVED_ANSWERS" if needs_review else None, "已保存可确定题目的成绩，剩余题目请直接人工判定对错" if needs_review else None)


def resume_matching_jobs(db, batch):
    return resume_photo_jobs(db, batch.assignment_id, batch=batch)


def _resumable_photo_plan(db, job, assignment_id):
    if job.status != "needs_attention" or job.error_code not in PHOTO_BLOCKERS:
        return None
    latest = db.scalar(select(AssignmentGradingJob.id).join(AssignmentGradingRun).where(
        AssignmentGradingJob.paper_instance_id == job.paper_instance_id)
        .order_by(AssignmentGradingRun.created_at.desc(),
                  AssignmentGradingRun.action_history[0]["at"].astext.desc().nulls_last(),
                  AssignmentGradingRun.id.desc()).limit(1))
    if latest != job.id:
        return None
    run = db.get(AssignmentGradingRun, job.run_id)
    origin_id = job.snapshot.get("upload_batch_id") or (run.action_history[0].get("upload_batch_id") if run.action_history else None)
    origin = db.get(AnswerUploadBatch, UUID(origin_id)) if origin_id else None
    if origin is not None and origin.status == "cancelled":
        return None
    if db.scalar(select(VisionPageCall.id).where(VisionPageCall.task_id.in_(
            [UUID(value) for value in job.snapshot.get("vision_task_ids", [])]),
            VisionPageCall.usage["usage_status"].astext == "unknown").limit(1)):
        return None
    paper = db.get(PaperInstance, job.paper_instance_id)
    student = db.get(Student, paper.student_id)
    if (paper.assignment_id != assignment_id or paper.status != "published" or paper.invalidated_at
            or student is None or student.archived_at):
        return None
    if job.error_code == "GRADES_CHANGED" and job.submission_id:
        attempts = list(db.scalars(select(Attempt).where(Attempt.submission_id == job.submission_id)))
        frozen = job.snapshot.get("attempt_revisions") or {}
        changed = [a for a in attempts if frozen.get(str(a.id)) != a.revision_no]
        if (set(frozen) != {str(a.id) for a in attempts} or not changed
                or any(a.grade_status != "teacher_confirmed" or not a.manual_override for a in changed)
                or not any(a.grade_status == "needs_review" and not a.manual_override for a in attempts)):
            return None
        view = answer_pages.collection_view(db, paper.id, job.artifact_id)
        if (not view["is_active"] or view["revision_no"] != job.snapshot.get("collection_revision")
                or view["effective_input_sha256"] != job.snapshot.get("collection_input_sha256")):
            return None
        return {"status": "equivalence", "artifact_id": job.artifact_id, "snapshot": dict(job.snapshot)}
    try:
        plan = _plan(db, paper, repair=True)
    except AssessmentProblem:
        return None
    if plan["status"] != "queued":
        return None
    if (job.error_code in PHOTO_RETAKE_BLOCKERS and plan["artifact_id"] == job.artifact_id
            and plan["snapshot"]["collection_revision"] == job.snapshot.get("collection_revision")):
        return None
    return plan


def _authorized_photo_run(run, config):
    return run.provider_config == config and any(event.get("automatic_grading_authorized") is True
        and event.get("external_processing_authorized") is True for event in run.action_history)


def photo_recovery_pending(db, assignment_id, paper_ids):
    """Read-only hint; actual scheduling belongs to the worker/mutation."""
    if not paper_ids:
        return False
    from app.services.account_tasks import active_owner
    candidates = list(db.scalars(select(AssignmentGradingJob).join(AssignmentGradingRun)
        .join(Assignment, Assignment.id == AssignmentGradingRun.assignment_id).where(
        AssignmentGradingRun.assignment_id == assignment_id, AssignmentGradingRun.status == "needs_attention",
        AssignmentGradingJob.paper_instance_id.in_(paper_ids),
        AssignmentGradingJob.status == "needs_attention", AssignmentGradingJob.error_code.in_(PHOTO_BLOCKERS),
        active_owner(Assignment.teacher_id))))
    config = _configs() if candidates else None
    return any(_authorized_photo_run(db.get(AssignmentGradingRun, job.run_id), config)
        and _resumable_photo_plan(db, job, assignment_id) is not None for job in candidates)


def resume_photo_jobs(db, assignment_id, *, batch=None):
    """Continue existing authorized work when its photo blocker is resolved.

    Mutations/worker transactions call this, never a progress GET. A nonblocking
    assignment lock avoids reversing the paper/collection/batch lock order in
    photo callbacks; the worker reconciles a skipped callback after commit.
    """
    from app.services.account_tasks import active_owner
    assignment = db.scalar(select(Assignment).where(Assignment.id == assignment_id,
        active_owner(Assignment.teacher_id)).with_for_update(skip_locked=True))
    if assignment is None or _matching(db, assignment_id):
        return False
    if db.scalar(select(AssignmentGradingRun.id).where(AssignmentGradingRun.assignment_id == assignment_id,
            AssignmentGradingRun.status.in_(["queued", "running"]))):
        return False
    config = _configs()
    runs = list(db.scalars(select(AssignmentGradingRun).where(
        AssignmentGradingRun.assignment_id == assignment_id, AssignmentGradingRun.status == "needs_attention")
        .order_by(AssignmentGradingRun.created_at.desc(), AssignmentGradingRun.id.desc())
        .with_for_update(skip_locked=True)))
    for run in runs:
        if not _authorized_photo_run(run, config):
            continue
        resumed, sources = False, set()
        for job in _jobs(db, run.id, lock=True):
            plan = _resumable_photo_plan(db, job, assignment_id)
            if plan is None:
                continue
            paper = db.get(PaperInstance, job.paper_instance_id)
            source = batch
            if source is None:
                source = db.scalar(select(AnswerUploadBatch).join(AnswerUploadImage).where(
                    AnswerUploadBatch.assignment_id == assignment_id, AnswerUploadBatch.status != "cancelled",
                    AnswerUploadImage.paper_instance_id == paper.id, AnswerUploadImage.artifact_id == plan["artifact_id"],
                    AnswerUploadImage.status == "matched")
                    .order_by(AnswerUploadBatch.created_at.desc(), AnswerUploadBatch.id.desc()).limit(1))
            for key, value in plan.items():
                setattr(job, key, value)
            if source:
                job.snapshot = {**job.snapshot, "upload_batch_id": str(source.id)}
                sources.add(str(source.id))
            job.completed_at, job.next_poll_at = None, now()
            job.error_code, job.error_message = None, None
            _event(job, "matching_resumed", collection_revision=job.snapshot["collection_revision"])
            resumed = True
        if resumed:
            run.status, run.completed_at, run.revision_no = "running", None, run.revision_no + 1
            for source_id in sources:
                _event(run, "matching_resumed", upload_batch_id=source_id,
                       automatic_grading_authorized=True, external_processing_authorized=True)
            if not sources:
                _event(run, "matching_resumed", automatic_grading_authorized=True, external_processing_authorized=True)
            db.flush()
            return True
    return False


def resume_ready_photo_jobs(db):
    """Bounded reconciliation also covers retakes and pre-handoff legacy runs."""
    from app.services.account_tasks import active_owner
    candidates = list(db.execute(select(AssignmentGradingJob.id, AssignmentGradingRun.assignment_id)
        .join(AssignmentGradingRun).join(Assignment, Assignment.id == AssignmentGradingRun.assignment_id)
        .where(AssignmentGradingRun.status == "needs_attention", AssignmentGradingJob.status == "needs_attention",
            AssignmentGradingJob.error_code.in_(PHOTO_BLOCKERS),
            AssignmentGradingJob.next_poll_at <= now(), active_owner(Assignment.teacher_id))
        .order_by(AssignmentGradingJob.next_poll_at, AssignmentGradingJob.id).limit(20)))
    checked = set()
    for job_id, assignment_id in candidates:
        if assignment_id in checked:
            continue
        checked.add(assignment_id)
        # No lock waits on a busy class; another worker will revisit it.
        assignment = db.scalar(select(Assignment).where(Assignment.id == assignment_id).with_for_update(skip_locked=True))
        if assignment is None:
            continue
        due = list(db.scalars(select(AssignmentGradingJob).join(AssignmentGradingRun).where(
            AssignmentGradingRun.assignment_id == assignment_id, AssignmentGradingJob.status == "needs_attention",
            AssignmentGradingJob.error_code.in_(PHOTO_BLOCKERS)).with_for_update(skip_locked=True)))
        for job in due:
            job.next_poll_at = now() + timedelta(seconds=10)
        if resume_photo_jobs(db, assignment_id):
            return True
    return False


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
        from app.services.grading_recovery import repairable_page_nos
        if page_no not in repairable_page_nos(db, job.paper_instance_id, job.artifact_id):
            raise AssessmentProblem("ALREADY_SUBMITTED", "本页成绩已确定，仅未识别成功的答案可重新提取")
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
            automatic_result(db, task, allow_unreadable=True)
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
