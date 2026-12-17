"""Collect an assignment's unordered photos and bind observed paper identities.

This intake does not extract answers, submit work, grade, or refresh profiles.
All automatic attachments wait until the complete batch has been identified so
two different photos of the same page can be reported together.
"""
from collections import Counter, defaultdict
import hashlib
from uuid import uuid4

from sqlalchemy import func, select

from app.core.config import get_settings
from app.models import (
    AnswerCardArtifact, AnswerIdentityCall, AnswerPageCollection, AnswerPageImage,
    AnswerUploadBatch, AnswerUploadImage, Assignment, PaperInstance, Student, Submission,
    AssignmentGradingRun, Attempt,
)
from app.schemas.answer_pages import CreatePageCollection, SelectPageImage
from app.services import answer_pages
from app.services import answer_image_policy as image_policy
from app.services.assessment import AssessmentProblem, enabled, now
from app.services.assessment_protocol import input_hash
from app.services.vision_bailian import configuration as vision_configuration
from app.services.vision_budget import budget_state
from app.services.vision_page_protocol import identity_check

MAX_IMAGES = 1000
MAX_BATCH_BYTES = 512 * 1024 * 1024
PROMPT_VERSION = "stage6-paper-identity-v1"
ERROR_MESSAGES = {
    "IDENTITY_UNREADABLE": "短码、打印产物编号或答题页码未读全，请上传清晰照片后重试",
    "ARTIFACT_NOT_FOUND": "纸面打印产物编号未找到，请核对照片是否来自本系统",
    "WRONG_ASSIGNMENT": "照片属于其他作业，未归入本次作业",
    "WRONG_STUDENT": "照片不属于本次选择的学生，未归入其他学生试卷；请选择该学生的答题卡",
    "INPUT_STALE": "对应试卷版本或学生已失效，未自动归入",
    "PAGE_IDENTITY_MISMATCH": "纸面短码、版本、打印产物或页码不一致",
    "DUPLICATE_PAGE": "同一答题页有多张不同照片，请选择使用哪一张",
    "EXISTING_PAGE_CONFLICT": "该答题页已有另一张照片，请选择是否使用本次照片",
    "ALREADY_SUBMITTED": "该试卷已有作答，保留原照片，请在原批改页处理",
    "SIMULATED_RESULT": "当前为模拟模式，不会识别真实照片或自动归属",
    "IMAGE_EXPIRED": "照片已过期，请重新上传",
    "MODEL_USAGE_UNKNOWN": "此前调用用量未知，点击重试可重新申请识别",
    "VISION_BUDGET_EXHAUSTED": "视觉调用次数或预算已达上限，请联系项目维护人员调整配置",
    "MAX_ATTEMPTS_REACHED": "已达到本张照片的重试次数上限，请重新上传清晰照片",
    "MODEL_TIMEOUT": "识别超时，可重试本张照片",
    "MODEL_SCHEMA_INVALID": "识别结果格式无效，可重试本张照片",
    "CONFIG_CHANGED": "识别配置已改变，请重新创建上传批次",
    "MODEL_PROVIDER_FAILED": "识别服务请求失败，可重试本张照片",
    "IMAGE_INTEGRITY_ERROR": "照片内容校验失败，请重新上传",
    "ARTIFACT_CHANGED": "打印产物清单校验失败，请核对原打印记录",
}


def configuration():
    try:
        config = vision_configuration()
    except ValueError:
        raise AssessmentProblem("VISION_CONFIG_INCOMPLETE", "视觉配置不可用，请检查阶段六模型配置", 422) from None
    return {**config, "prompt_version": PROMPT_VERSION,
            **({"max_output_tokens": min(config["max_output_tokens"], 1024)} if not config["synthetic"] else {})}


def _assignment(db, assignment_id):
    assignment = db.get(Assignment, assignment_id)
    if assignment is None:
        raise AssessmentProblem("NOT_FOUND", "作业不存在", 404)
    return assignment


def batch_row(db, assignment_id, batch_id, *, lock=False):
    enabled()
    query = select(AnswerUploadBatch).where(AnswerUploadBatch.id == batch_id,
                                          AnswerUploadBatch.assignment_id == assignment_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = db.scalar(query)
    if row is None:
        raise AssessmentProblem("NOT_FOUND", "上传批次不属于当前作业", 404)
    return row


def _images(db, batch_id):
    return list(db.scalars(select(AnswerUploadImage).where(AnswerUploadImage.batch_id == batch_id)
                          .order_by(AnswerUploadImage.file_index)))


def _event(image, action, **detail):
    image.action_history = [*image.action_history, {"action": action, "at": now().isoformat(), **detail}]
    image.revision_no += 1


def _summary(batch, images):
    from app.services.teaching_retry import retrying
    counts = Counter(image.status for image in images)
    retry_count = sum(retrying(image) for image in images)
    return {"id": str(batch.id), "status": batch.status, "expected_count": batch.expected_count,
            "workflow_status": "retrying" if retry_count else "processing" if batch.status == "running" else (
                "queued" if batch.status in {"uploading", "queued"} else batch.status),
            "retrying_count": retry_count,
            "uploaded_count": len(images), "matched_count": counts["matched"],
            "duplicate_count": counts["duplicate"], "ignored_count": counts["ignored"],
            "attention_count": counts["failed"] + counts["needs_attention"],
            "pending_count": counts["queued"] + counts["running"] + counts["identified"],
            "synthetic": batch.provider_config.get("synthetic", True),
            "created_at": batch.created_at, "completed_at": batch.completed_at}


def batch_view(db, assignment_id, batch_id):
    batch = batch_row(db, assignment_id, batch_id)
    rows = _images(db, batch.id)
    student_labels = {str(paper.id): (student.student_code, student.display_name)
        for paper, student in db.execute(select(PaperInstance, Student).join(Student, Student.id == PaperInstance.student_id)
            .where(PaperInstance.assignment_id == assignment_id,
                   PaperInstance.id.in_([i.paper_instance_id for i in rows if i.paper_instance_id])))}
    prefix = f"/api/v1/internal/stage6/assignments/{assignment_id}/answer-uploads/{batch.id}"
    grading_run = db.scalar(select(AssignmentGradingRun).where(
        AssignmentGradingRun.operation_id == batch.operation_id,
        AssignmentGradingRun.assignment_id == assignment_id))
    if grading_run is None:
        # Recovery binds a legacy matching batch to an existing authorized run
        # in its audit. Reading that association never starts grading.
        grading_run = db.scalar(select(AssignmentGradingRun).where(
            AssignmentGradingRun.assignment_id == assignment_id,
            AssignmentGradingRun.action_history.contains([{"upload_batch_id": str(batch.id)}]))
            .order_by(AssignmentGradingRun.created_at.desc(), AssignmentGradingRun.id.desc()).limit(1))
    from app.services.assignment_grading import photo_recovery_pending
    auto_resume_pending = not grading_run and batch.status in {"completed", "needs_attention"} and photo_recovery_pending(
        db, assignment_id, [i.paper_instance_id for i in rows if i.status == "matched" and i.paper_instance_id])
    return {**_summary(batch, rows), "assignment_id": str(assignment_id),
            "operation_id": str(batch.operation_id), "external_images_reviewed": batch.external_images_reviewed,
            "grading_run_id": str(grading_run.id) if grading_run else None,
            "auto_resume_pending": bool(auto_resume_pending),
            "paper_instance_id": grading_run.action_history[0].get("paper_instance_id") if grading_run and grading_run.action_history else None,
            "images": [{"id": str(i.id), "file_index": i.file_index, "filename": i.filename,
                        "status": i.status, "revision_no": i.revision_no, "attempt_count": i.attempt_count,
                        "error_code": i.error_code,
                        "error_message": ERROR_MESSAGES.get(i.error_code, "识别未完成，可重试或重新上传") if i.error_code else None,
                        "observed_identity": i.observed_identity, "duplicate_of": str(i.duplicate_of) if i.duplicate_of else None,
                        "paper_instance_id": str(i.paper_instance_id) if i.paper_instance_id else None,
                        "student_code": student_labels.get(str(i.paper_instance_id), (None, None))[0],
                        "student_name": student_labels.get(str(i.paper_instance_id), (None, None))[1],
                        "artifact_id": str(i.artifact_id) if i.artifact_id else None,
                        "page_no": i.page_no,
                        "image_url": f"{prefix}/images/{i.id}" if image_policy.available(i, now()) else None,
                        "retention_until": image_policy.deadline(i),
                        "can_retry": i.status in {"failed", "needs_attention"} and i.error_code not in {"DUPLICATE_PAGE", "EXISTING_PAGE_CONFLICT"}
                                     and i.attempt_count < get_settings().stage6_max_attempts
                                     and batch.status not in {"uploading", "cancelled"} and image_policy.available(i, now()),
                        "can_use": i.status == "needs_attention" and i.error_code in {"DUPLICATE_PAGE", "EXISTING_PAGE_CONFLICT"}
                                   and not batch.provider_config.get("synthetic", True) and image_policy.available(i, now()),
                        "can_ignore": i.status in {"failed", "needs_attention"},
                        } for i in rows]}


def overview(db, assignment_id):
    enabled()
    assignment = _assignment(db, assignment_id)
    try:
        config, config_error = configuration(), None
    except AssessmentProblem as exc:
        config, config_error = {"provider": get_settings().stage6_vision_provider}, exc.code
    batches = list(db.scalars(select(AnswerUploadBatch).where(AnswerUploadBatch.assignment_id == assignment_id)
                             .order_by(AnswerUploadBatch.created_at.desc(), AnswerUploadBatch.id.desc()).limit(20)))
    unfinished = list(db.scalars(select(AnswerUploadBatch).where(AnswerUploadBatch.assignment_id == assignment_id,
        AnswerUploadBatch.status == "uploading").order_by(AnswerUploadBatch.created_at)))
    batch_ids = list({b.id for b in [*batches, *unfinished]})
    grouped = defaultdict(list)
    if batch_ids:
        for image in db.scalars(select(AnswerUploadImage).where(AnswerUploadImage.batch_id.in_(batch_ids))):
            grouped[image.batch_id].append(image)
    papers = list(db.execute(select(PaperInstance, Student).join(Student, Student.id == PaperInstance.student_id)
        .where(PaperInstance.assignment_id == assignment_id, PaperInstance.status == "published",
               PaperInstance.invalidated_at.is_(None), Student.archived_at.is_(None))
        .order_by(Student.student_code, PaperInstance.id)))
    paper_ids = [p.id for p, _ in papers]
    grades = {paper_id: (submission_id, pending) for paper_id, submission_id, pending in db.execute(
        select(Submission.paper_instance_id, Submission.id,
               func.count(Attempt.id).filter(Attempt.grade_status == "needs_review"))
        .outerjoin(Attempt, Attempt.submission_id == Submission.id)
        .where(Submission.paper_instance_id.in_(paper_ids))
        .group_by(Submission.paper_instance_id, Submission.id))} if paper_ids else {}
    artifacts = defaultdict(list)
    if paper_ids:
        for artifact, collection in db.execute(select(AnswerCardArtifact, AnswerPageCollection).outerjoin(
            AnswerPageCollection, AnswerPageCollection.artifact_id == AnswerCardArtifact.id
        ).where(AnswerCardArtifact.paper_instance_id.in_(paper_ids)).order_by(AnswerCardArtifact.revision_no.desc())):
            artifacts[artifact.paper_instance_id].append((artifact, collection))
    collection_ids = [c.id for pairs in artifacts.values() for _, c in pairs if c is not None]
    available_images = set(db.scalars(select(AnswerPageImage.id).where(
        AnswerPageImage.collection_id.in_(collection_ids), AnswerPageImage.purged_at.is_(None),
        image_policy.sql_deadline(AnswerPageImage) > now()))) if collection_ids else set()
    available = {str(i) for i in available_images}
    students = []
    for paper, student in papers:
        variants = []
        for artifact, collection in artifacts[paper.id]:
            selected = collection.effective_pages if collection else {}
            # String comparisons avoid trusting arbitrary JSON as UUID input.
            missing = [n for n in range(1, artifact.total_pages + 1) if selected.get(str(n)) not in available]
            variants.append({"artifact_id": str(artifact.id), "artifact_code": artifact.artifact_code,
                             "total_pages": artifact.total_pages, "uploaded_count": artifact.total_pages - len(missing),
                             "missing_page_nos": missing,
                             "recognition_url": f"/paper-instances/{paper.id}/recognize?artifact_id={artifact.id}"})
        submission_id, pending = grades.get(paper.id, (None, 0))
        students.append({"paper_instance_id": str(paper.id), "student_code": student.student_code,
                         "student_name": student.display_name, "instance_code": paper.instance_code,
                         "version_no": paper.version_no, "artifacts": variants,
                         "collected": any(not v["missing_page_nos"] for v in variants),
                         "submission_id": str(submission_id) if submission_id else None,
                         "grading_status": "needs_review" if pending else "completed" if submission_id else "unsubmitted"})
    run_scopes = {r.operation_id: r.action_history[0].get("paper_instance_id") if r.action_history else None
        for r in db.scalars(select(AssignmentGradingRun).where(AssignmentGradingRun.assignment_id == assignment_id,
            AssignmentGradingRun.operation_id.in_([batch.operation_id for batch in batches])))}
    return {"assignment_id": str(assignment.id), "title": assignment.title,
            "configuration": {"provider": config.get("provider"), "synthetic": config.get("synthetic", True),
                              "error_code": config_error}, "max_images": MAX_IMAGES,
            "max_file_bytes": get_settings().recognition_max_upload_bytes, "max_batch_bytes": MAX_BATCH_BYTES,
            "budget": budget_state(db), "batches": [{**_summary(b, grouped[b.id]),
                "paper_instance_id": run_scopes.get(b.operation_id)} for b in batches],
            "unfinished_uploads": [{**_summary(b, grouped[b.id]), "operation_id": str(b.operation_id),
                "external_images_reviewed": b.external_images_reviewed,
                "uploaded_files": [{"file_index": image.file_index, "filename": image.filename} for image in grouped[b.id]]}
                for b in unfinished],
            "students": students, "collected_student_count": sum(s["collected"] for s in students)}


def create_batch(db, assignment_id, request):
    enabled()
    _assignment(db, assignment_id)
    # Serialize operation-id replay and resource checks without a long upload transaction.
    db.scalar(select(Assignment).where(Assignment.id == assignment_id).with_for_update())
    old = db.scalar(select(AnswerUploadBatch).where(AnswerUploadBatch.operation_id == request.operation_id))
    if old:
        if (old.assignment_id != assignment_id or old.expected_count != request.expected_count
                or old.external_images_reviewed != request.external_images_reviewed):
            raise AssessmentProblem("OPERATION_CONFLICT", "操作编号已用于另一批上传，请刷新", 409)
        return batch_view(db, assignment_id, old.id)
    config = configuration()
    if not config["synthetic"] and not request.external_images_reviewed:
        raise AssessmentProblem("VISION_EXTERNAL_REVIEW_REQUIRED", "请先核对照片已遮挡姓名等个人信息", 422)
    paper = db.scalar(select(PaperInstance.id).where(PaperInstance.assignment_id == assignment_id,
        PaperInstance.status == "published", PaperInstance.invalidated_at.is_(None)).limit(1))
    if paper is None:
        raise AssessmentProblem("NO_PUBLISHED_PAPERS", "请先发布本次作业的学生试卷", 422)
    count = db.scalar(select(func.count()).select_from(AnswerUploadBatch).where(
        AnswerUploadBatch.assignment_id == assignment_id, AnswerUploadBatch.status.in_(("uploading", "queued", "running"))))
    if count >= 10:
        raise AssessmentProblem("BATCH_LIMIT", "本次作业已有较多进行中的上传，请先完成或取消已有批次", 422)
    batch = AnswerUploadBatch(assignment_id=assignment_id, operation_id=request.operation_id,
        expected_count=request.expected_count, status="uploading", provider_config=config,
        external_images_reviewed=request.external_images_reviewed, authorized_at=now())
    db.add(batch); db.flush()
    return batch_view(db, assignment_id, batch.id)


def upload_image(db, assignment_id, batch_id, file_index, filename, data):
    enabled()
    if len(data) > get_settings().recognition_max_upload_bytes:
        raise AssessmentProblem("INVALID_IMAGE", "照片超过单文件大小限制", 413)
    normalized, width, height = answer_pages.normalize_upload_image(data)
    digest = hashlib.sha256(normalized).hexdigest()
    batch = batch_row(db, assignment_id, batch_id, lock=True)
    if not 0 <= file_index < batch.expected_count:
        raise AssessmentProblem("FILE_INDEX_INVALID", "照片序号超出本批次范围", 422)
    old = db.scalar(select(AnswerUploadImage).where(AnswerUploadImage.batch_id == batch_id,
                                                   AnswerUploadImage.file_index == file_index))
    if old and old.image_sha256 != digest:
        raise AssessmentProblem("FILE_CONFLICT", "此序号已上传另一张照片，请保留原文件顺序或新建批次", 409)
    if old and image_policy.available(old, now()):
        return {"id": str(old.id), "file_index": file_index, "reused": True}
    if batch.status != "uploading":
        raise AssessmentProblem("BATCH_SEALED", "本批次已开始识别，请新建批次补传", 409)
    total = db.scalar(select(func.coalesce(func.sum(AnswerUploadImage.byte_size), 0)).where(
        AnswerUploadImage.batch_id == batch.id))
    if total + len(normalized) - (old.byte_size if old else 0) > MAX_BATCH_BYTES:
        raise AssessmentProblem("BATCH_LIMIT", "本批次照片总大小超过512MB，请分批上传", 413)
    if old is None:
        old = AnswerUploadImage(batch_id=batch.id, file_index=file_index,
            filename=(filename or "答题页").replace("\\", "/").split("/")[-1][:255],
            image_sha256=digest, width=width, height=height, byte_size=len(normalized),
            request_payload={"schema_version": "stage6-identity-request-v1", "request_id": str(uuid4())},
            status="uploaded", action_history=[])
        db.add(old)
    old.image_data, old.purged_at = normalized, None
    old.stored_at = now()
    old.retention_until = old.stored_at + image_policy.retention_window()
    db.flush()
    return {"id": str(old.id), "file_index": file_index, "reused": False}


def start_batch(db, assignment_id, batch_id):
    batch = batch_row(db, assignment_id, batch_id, lock=True)
    if batch.status != "uploading":
        return batch_view(db, assignment_id, batch_id)
    rows = _images(db, batch_id)
    if len(rows) != batch.expected_count:
        raise AssessmentProblem("UPLOAD_INCOMPLETE", "还有照片未上传成功，请继续上传后开始匹配", 422)
    if any(not image_policy.available(i, now()) for i in rows):
        raise AssessmentProblem("IMAGE_EXPIRED", ERROR_MESSAGES["IMAGE_EXPIRED"], 422)
    if configuration() != batch.provider_config:
        raise AssessmentProblem("CONFIG_CHANGED", ERROR_MESSAGES["CONFIG_CHANGED"], 409)
    cached = {}
    if not batch.provider_config.get("synthetic", True):
        for previous in db.scalars(select(AnswerUploadImage).join(
            AnswerUploadBatch, AnswerUploadBatch.id == AnswerUploadImage.batch_id
        ).where(AnswerUploadBatch.assignment_id == assignment_id,
                AnswerUploadBatch.status != "cancelled",
                AnswerUploadBatch.id != batch.id, AnswerUploadBatch.provider_config == batch.provider_config,
                AnswerUploadImage.status == "matched", AnswerUploadImage.observed_identity.is_not(None),
                AnswerUploadImage.image_sha256.in_([i.image_sha256 for i in rows]))
                .order_by(AnswerUploadImage.created_at.desc(), AnswerUploadImage.id.desc())):
            cached.setdefault(previous.image_sha256, previous)
    if not batch.provider_config.get("synthetic", True):
        required_calls = len({i.image_sha256 for i in rows} - set(cached))
        budget = budget_state(db)
        if required_calls > budget["max_calls"] - budget["calls"]:
            raise AssessmentProblem("VISION_BUDGET_EXHAUSTED",
                f"本批需要识别 {required_calls} 张不同照片，当前剩余调用次数 {max(0, budget['max_calls'] - budget['calls'])}；"
                "请联系项目维护人员调整视觉调用上限后继续，已上传照片会保留", 422)
    seen = {}
    for image in rows:
        first = seen.get(image.image_sha256)
        image.status = "duplicate" if first else "queued"
        image.duplicate_of = first.id if first else None
        if first is None:
            seen[image.image_sha256] = image
        _event(image, "start")
        if first is None and image.image_sha256 in cached:
            previous = cached[image.image_sha256]
            image.observed_identity, image.status = dict(previous.observed_identity), "identified"
            _event(image, "reuse_identity", source_image_id=str(previous.id))
    batch.status, batch.authorized_at = "queued", now()
    db.flush()
    return batch_view(db, assignment_id, batch_id)


def target_for_identity(db, batch, observed, *, lock=False):
    if not observed or any(observed.get(k) is None for k in (
            "instance_code", "version_no", "artifact_code", "artifact_revision_no", "layout_version", "page_no", "total_pages")):
        raise AssessmentProblem("IDENTITY_UNREADABLE", ERROR_MESSAGES["IDENTITY_UNREADABLE"])
    observed = {**observed, "instance_code": observed["instance_code"].strip().upper(),
                "artifact_code": observed["artifact_code"].strip().upper()}
    artifact = db.scalar(select(AnswerCardArtifact).where(AnswerCardArtifact.artifact_code == observed["artifact_code"]))
    if artifact is None:
        raise AssessmentProblem("ARTIFACT_NOT_FOUND", ERROR_MESSAGES["ARTIFACT_NOT_FOUND"])
    query = select(PaperInstance).where(PaperInstance.id == artifact.paper_instance_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    paper = db.scalar(query)
    if paper.assignment_id != batch.assignment_id:
        raise AssessmentProblem("WRONG_ASSIGNMENT", ERROR_MESSAGES["WRONG_ASSIGNMENT"])
    grading_run = db.scalar(select(AssignmentGradingRun).where(AssignmentGradingRun.operation_id == batch.operation_id))
    target = grading_run.action_history[0].get("paper_instance_id") if grading_run else None
    if target and str(paper.id) != target:
        raise AssessmentProblem("WRONG_STUDENT", ERROR_MESSAGES["WRONG_STUDENT"])
    student = db.get(Student, paper.student_id)
    if paper.status != "published" or paper.invalidated_at or student is None or student.archived_at:
        raise AssessmentProblem("INPUT_STALE", ERROR_MESSAGES["INPUT_STALE"])
    if input_hash(artifact.manifest) != artifact.manifest_sha256:
        raise AssessmentProblem("ARTIFACT_CHANGED", ERROR_MESSAGES["ARTIFACT_CHANGED"])
    expected = {"artifact_code": artifact.artifact_code, "artifact_revision_no": artifact.revision_no,
                "instance_code": paper.instance_code.upper(), "version_no": paper.version_no,
                "layout_version": artifact.layout_version, "page_no": observed["page_no"],
                "total_pages": artifact.total_pages}
    if (identity_check({"observed_identity": observed}, expected)["status"] != "verified"
            or not 1 <= observed["page_no"] <= artifact.total_pages
            or artifact.manifest["version_no"] != paper.version_no):
        raise AssessmentProblem("PAGE_IDENTITY_MISMATCH", ERROR_MESSAGES["PAGE_IDENTITY_MISMATCH"])
    return paper, artifact, observed["page_no"]


def _attach(db, batch, image, *, replace=False):
    if batch.provider_config.get("synthetic", True):
        raise AssessmentProblem("SIMULATED_RESULT", ERROR_MESSAGES["SIMULATED_RESULT"])
    if not image_policy.available(image, now()):
        raise AssessmentProblem("IMAGE_EXPIRED", ERROR_MESSAGES["IMAGE_EXPIRED"])
    paper, artifact, page_no = target_for_identity(db, batch, image.observed_identity, lock=True)
    collection = db.scalar(select(AnswerPageCollection).where(AnswerPageCollection.artifact_id == artifact.id)
                           .with_for_update().execution_options(populate_existing=True))
    existing = None
    if collection and collection.effective_pages.get(str(page_no)):
        existing = db.get(AnswerPageImage, collection.effective_pages[str(page_no)])
    if existing and answer_pages._available(existing, now()) and existing.image_sha256 == image.image_sha256:
        image.answer_page_image_id = existing.id
    else:
        if db.scalar(select(Submission.id).where(Submission.paper_instance_id == paper.id).limit(1)):
            from app.services.grading_recovery import repairable_page_nos
            if page_no not in repairable_page_nos(db, paper.id, artifact.id):
                raise AssessmentProblem("ALREADY_SUBMITTED", ERROR_MESSAGES["ALREADY_SUBMITTED"])
        if existing and answer_pages._available(existing, now()) and not replace:
            raise AssessmentProblem("EXISTING_PAGE_CONFLICT", ERROR_MESSAGES["EXISTING_PAGE_CONFLICT"])
        if collection is None:
            answer_pages.create_collection(db, paper.id, artifact.id, CreatePageCollection(
                artifact_code=artifact.artifact_code, instance_code=paper.instance_code, expected_version_no=paper.version_no))
            collection = db.scalar(select(AnswerPageCollection).where(AnswerPageCollection.artifact_id == artifact.id))
        data = image.image_data
        if not data or hashlib.sha256(data).hexdigest() != image.image_sha256:
            raise AssessmentProblem("IMAGE_INTEGRITY_ERROR", ERROR_MESSAGES["IMAGE_INTEGRITY_ERROR"])
        view = answer_pages.store_normalized_image(db, paper.id, artifact.id, page_no,
            SelectPageImage(expected_revision_no=collection.revision_no, image_id=None,
                replace_existing=replace,
                reviewer="作业批量上传", reason=f"{'教师选择照片' if replace else '模型读取纸面编号自动归属'}；批次 {batch.id}"),
            data, image.width, image.height, source_upload_id=image.id)
        image.answer_page_image_id = view["pages"][page_no - 1]["effective_image_id"]
    image.paper_instance_id, image.artifact_id, image.page_no = paper.id, artifact.id, page_no
    image.status, image.error_code = "matched", None
    _event(image, "select" if replace else "auto_match")
    # Matching has handed ownership of the bytes to the student's page. Keep
    # this intake row for routing proof and billing, with a transparent preview.
    page_image = db.get(AnswerPageImage, image.answer_page_image_id)
    image.image_data = None
    image.retention_until = min(image_policy.deadline(image), image_policy.deadline(page_image))


def finalize_batch(db, batch):
    rows = _images(db, batch.id)
    if batch.status not in {"queued", "running"} or any(i.status in {"queued", "running", "uploaded"} for i in rows):
        return False
    grouped = defaultdict(list)
    for image in rows:
        if image.status not in {"identified", "matched", "needs_attention"}:
            continue
        try:
            if batch.provider_config.get("synthetic", True):
                raise AssessmentProblem("SIMULATED_RESULT", ERROR_MESSAGES["SIMULATED_RESULT"])
            paper, artifact, number = target_for_identity(db, batch, image.observed_identity)
            image.paper_instance_id, image.artifact_id, image.page_no = paper.id, artifact.id, number
            grouped[(paper.id, artifact.id, number)].append(image)
        except AssessmentProblem as exc:
            image.status, image.error_code = "needs_attention", exc.code
            image.paper_instance_id, image.artifact_id, image.page_no = None, None, None
            _event(image, "routing_blocked", error_code=exc.code)
    for key in sorted(grouped, key=lambda k: (str(k[0]), str(k[1]), k[2])):
        images = grouped[key]
        if len(images) > 1:
            for image in images:
                image.status, image.error_code = "needs_attention", "DUPLICATE_PAGE"
                _event(image, "routing_blocked", error_code="DUPLICATE_PAGE")
            continue
        image = images[0]
        if image.status == "matched":
            continue
        try:
            with db.begin_nested():
                _attach(db, batch, image)
        except AssessmentProblem as exc:
            image.status, image.error_code = "needs_attention", exc.code
            _event(image, "routing_blocked", error_code=exc.code)
    by_id = {i.id: i for i in rows}
    for image in rows:
        if image.status == "duplicate":
            first = by_id[image.duplicate_of]
            image.paper_instance_id, image.artifact_id, image.page_no = first.paper_instance_id, first.artifact_id, first.page_no
            image.answer_page_image_id = first.answer_page_image_id
    batch.status = "needs_attention" if any(i.status in {"failed", "needs_attention"} for i in rows) else "completed"
    batch.completed_at = now()
    db.flush()
    from app.services.answer_image_retention import release_upload_images
    release_upload_images(db, batch_id=batch.id)
    from app.services.assignment_grading import resume_matching_jobs
    resume_matching_jobs(db, batch)
    return True


def image_action(db, assignment_id, batch_id, image_id, action, request):
    batch = batch_row(db, assignment_id, batch_id, lock=True)
    image = db.scalar(select(AnswerUploadImage).where(AnswerUploadImage.id == image_id,
        AnswerUploadImage.batch_id == batch.id).with_for_update().execution_options(populate_existing=True))
    if image is None:
        raise AssessmentProblem("NOT_FOUND", "照片不属于本批次", 404)
    if image.revision_no != request.expected_revision_no:
        raise AssessmentProblem("REVISION_CONFLICT", "照片处理状态已变化，请刷新", 409)
    if batch.status in {"uploading", "cancelled"} or image.status not in {"failed", "needs_attention"}:
        raise AssessmentProblem("ACTION_UNAVAILABLE", "当前照片状态不能执行此操作", 409)
    if action == "retry":
        if configuration() != batch.provider_config:
            raise AssessmentProblem("CONFIG_CHANGED", ERROR_MESSAGES["CONFIG_CHANGED"])
        if not image_policy.available(image, now()):
            raise AssessmentProblem("IMAGE_EXPIRED", ERROR_MESSAGES["IMAGE_EXPIRED"])
        if image.attempt_count >= get_settings().stage6_max_attempts:
            raise AssessmentProblem("MAX_ATTEMPTS_REACHED", ERROR_MESSAGES["MAX_ATTEMPTS_REACHED"])
        image.status, image.error_code = "queued", None
        image.observed_identity = None
        image.paper_instance_id, image.artifact_id, image.page_no = None, None, None
        _event(image, "retry")
        batch.status, batch.completed_at = "queued", None
    elif action == "ignore":
        image.status, image.error_code = "ignored", None
        _event(image, "ignore")
        batch.status = "running"
        finalize_batch(db, batch)
    elif action == "use":
        if image.error_code not in {"DUPLICATE_PAGE", "EXISTING_PAGE_CONFLICT"}:
            raise AssessmentProblem("ACTION_UNAVAILABLE", "仅可选择已明确匹配但照片重复的答题页")
        # The explicit choice resolves only this validated target, never an
        # unreadable identity or a photo belonging to a different assignment.
        _attach(db, batch, image, replace=True)
        for other in _images(db, batch.id):
            if (other.id != image.id and other.status == "needs_attention"
                    and other.error_code == "DUPLICATE_PAGE"
                    and (other.paper_instance_id, other.artifact_id, other.page_no)
                    == (image.paper_instance_id, image.artifact_id, image.page_no)):
                other.status, other.error_code = "ignored", None
                _event(other, "another_photo_selected")
        batch.status = "running"
        finalize_batch(db, batch)
    db.flush()
    from app.services.assignment_grading import resume_matching_jobs
    resume_matching_jobs(db, batch)
    return batch_view(db, assignment_id, batch_id)


def cancel_batch(db, assignment_id, batch_id):
    batch = batch_row(db, assignment_id, batch_id, lock=True)
    if batch.status == "cancelled":
        return batch_view(db, assignment_id, batch_id)
    for image in _images(db, batch.id):
        if image.status in {"uploaded", "queued", "running", "identified"}:
            image.status, image.lease_token, image.lease_until = "cancelled", None, None
            _event(image, "cancel")
    batch.status, batch.completed_at = "cancelled", now()
    db.flush()
    from app.services.answer_image_retention import release_upload_images
    release_upload_images(db, batch_id=batch.id)
    return batch_view(db, assignment_id, batch_id)


def read_image(db, assignment_id, batch_id, image_id):
    batch_row(db, assignment_id, batch_id)
    image = db.scalar(select(AnswerUploadImage).where(AnswerUploadImage.id == image_id, AnswerUploadImage.batch_id == batch_id))
    if image is None:
        raise AssessmentProblem("NOT_FOUND", "照片不属于本批次", 404)
    if not image_policy.available(image, now()):
        raise AssessmentProblem("IMAGE_EXPIRED", ERROR_MESSAGES["IMAGE_EXPIRED"], 410)
    data = image.image_data
    if data is None and image.answer_page_image_id:
        page = db.get(AnswerPageImage, image.answer_page_image_id)
        if page and answer_pages._available(page, now()) and page.image_sha256 == image.image_sha256:
            data = page.image_data
    if not data or hashlib.sha256(data).hexdigest() != image.image_sha256:
        raise AssessmentProblem("IMAGE_INTEGRITY_ERROR", ERROR_MESSAGES["IMAGE_INTEGRITY_ERROR"])
    return data


def purge_expired_upload_images(db, *, current=None):
    current = current or now()
    batches = list(db.scalars(select(AnswerUploadBatch).where(AnswerUploadBatch.id.in_(
        select(AnswerUploadImage.batch_id).where(image_policy.sql_deadline(AnswerUploadImage) <= current,
                                                AnswerUploadImage.purged_at.is_(None))
    )).with_for_update(skip_locked=True)))
    count = 0
    for batch in batches:
        for image in _images(db, batch.id):
            if image_policy.deadline(image) <= current and image.purged_at is None:
                from app.services.answer_image_retention import _in_flight
                if _in_flight(db, upload_id=image.id, current=current):
                    continue
                image.retention_until = image_policy.deadline(image)
                image.image_data, image.purged_at = None, current
                if image.status in {"uploaded", "queued", "running", "identified"}:
                    image.status, image.error_code = "failed", "IMAGE_EXPIRED"
                    image.lease_token, image.lease_until = None, None
                    _event(image, "expired")
                count += 1
        if batch.status in {"queued", "running"}:
            finalize_batch(db, batch)
    db.flush()
    return count
