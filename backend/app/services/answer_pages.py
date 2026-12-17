"""Collect photos against a frozen printed artifact. No model or grading calls."""
import hashlib
import warnings

from PIL import Image
from sqlalchemy import func, select

from app.core.config import get_settings
from app.models import AnswerPageCollection, AnswerPageEvent, AnswerPageImage, PaperInstance, Student, Submission, VisionPageTask
from app.services.answer_card_artifacts import get_artifact
from app.services.assessment import AssessmentProblem, now
from app.services.assessment_protocol import input_hash
from app.services import answer_image_policy as image_policy
from app.services.recognition_workflow import normalize_image
from app.services.submission_workflow import GradingValidation

MAX_IMAGES = 500
MAX_STORED_BYTES = 128 * 1024 * 1024
MAX_EVENTS = 2000


def _scope(db, paper_id, artifact_id, *, write=False, page_no=None):
    # Same lock order as printing/paper changes: paper, then collection.
    statement = select(PaperInstance).where(PaperInstance.id == paper_id)
    if write:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    paper = db.scalar(statement)
    artifact = get_artifact(db, paper_id, artifact_id)
    student = db.get(Student, paper.student_id)
    active = (paper.status == "published" and paper.invalidated_at is None
              and student is not None and student.archived_at is None
              and paper.version_no == artifact.manifest["version_no"])
    if write and not active:
        raise AssessmentProblem("INPUT_STALE", "试卷或学生已失效，只能查看照片历史")
    if write and db.scalar(select(Submission.id).where(Submission.paper_instance_id == paper.id).limit(1)):
        from app.services.grading_recovery import repairable_page_nos
        repairable = repairable_page_nos(db, paper.id, artifact.id)
        if not repairable or (page_no is not None and page_no not in repairable):
            raise AssessmentProblem("ALREADY_SUBMITTED", "本页成绩已确定，答题卡已锁定；仅未识别成功的页面可补传")
    return paper, artifact, active


def _collection(db, artifact, *, write=False):
    statement = select(AnswerPageCollection).where(AnswerPageCollection.artifact_id == artifact.id)
    if write:
        statement = statement.with_for_update().execution_options(populate_existing=True)
    return db.scalar(statement)


def create_collection(db, paper_id, artifact_id, request):
    paper, artifact, _ = _scope(db, paper_id, artifact_id, write=True)
    if (request.artifact_code.upper() != artifact.artifact_code
            or request.instance_code.upper() != paper.instance_code.upper()
            or request.expected_version_no != paper.version_no):
        raise AssessmentProblem("PAGE_IDENTITY_MISMATCH", "纸面短码、版本或产物编号不符，请核对实际打印的答题页")
    collection = _collection(db, artifact, write=True)
    if collection is None:
        collection = AnswerPageCollection(artifact_id=artifact.id, revision_no=0, effective_pages={})
        db.add(collection)
        db.flush()
    return collection_view(db, paper_id, artifact_id)


def _available(image, current):
    # Do not fetch deferred bytes just to render the list. Retention applies even
    # before the next scheduled purge physically clears database bytes.
    return image_policy.available(image, current)


def collection_view(db, paper_id, artifact_id):
    _, artifact, active = _scope(db, paper_id, artifact_id)
    collection = _collection(db, artifact)
    if collection is None:
        return None
    current = now()
    submission_id = db.scalar(select(Submission.id).where(Submission.paper_instance_id == paper_id).limit(1))
    from app.services.grading_recovery import repairable_page_nos
    repairable = repairable_page_nos(db, paper_id, artifact_id) if submission_id else set()
    images = db.scalars(select(AnswerPageImage).where(AnswerPageImage.collection_id == collection.id)
                        .order_by(AnswerPageImage.created_at, AnswerPageImage.id)).all()
    image_map = {str(image.id): image for image in images}
    events = db.scalars(select(AnswerPageEvent).where(AnswerPageEvent.collection_id == collection.id)
                        .order_by(AnswerPageEvent.revision_no.desc())).all()
    prefix = f"/api/v1/internal/stage6/paper-instances/{paper_id}/answer-card-artifacts/{artifact_id}/page-collection"
    pages, missing = [], []
    for number in range(1, artifact.total_pages + 1):
        selected = collection.effective_pages.get(str(number))
        image = image_map.get(selected)
        available = image is not None and _available(image, current)
        if not available:
            missing.append(number)
        pages.append({"page_no": number, "effective_image_id": selected,
                      "status": "uploaded" if available else "expired" if image else "missing"})
    fingerprint = input_hash({"artifact_id": str(artifact.id), "manifest_sha256": artifact.manifest_sha256,
                              "collection_revision": collection.revision_no,
                              "pages": [{**p, "sha256": image_map[p["effective_image_id"]].image_sha256
                                         if p["effective_image_id"] in image_map else None} for p in pages]})
    return {"id": str(collection.id), "artifact_id": str(artifact.id), "artifact_code": artifact.artifact_code,
            "revision_no": collection.revision_no, "total_pages": artifact.total_pages,
            "status": "collected" if not missing else "collecting", "missing_page_nos": missing,
            "collection_ready": not missing and active, "is_active": active,
            "is_writable": active and (submission_id is None or bool(repairable)),
            "repairable_page_nos": sorted(repairable),
            "submission_id": str(submission_id) if submission_id else None,
            "identity_status": "manually_assigned_not_model_verified",
            "recognition_status": "tasks_created" if db.scalar(select(VisionPageTask.id).where(
                VisionPageTask.collection_id == collection.id).limit(1)) else "not_started",
            "can_submit": False, "effective_input_sha256": fingerprint, "pages": pages,
            "images": [{"id": str(i.id), "image_sha256": i.image_sha256, "width": i.width, "height": i.height,
                        "byte_size": i.byte_size, "created_at": i.created_at, "retention_until": image_policy.deadline(i),
                        "available": _available(i, current),
                        "image_url": f"{prefix}/images/{i.id}" if _available(i, current) else None} for i in images],
            "history": [{"revision_no": e.revision_no, "page_no": e.page_no, "action": e.action,
                         "before_image_id": str(e.before_image_id) if e.before_image_id else None,
                         "after_image_id": str(e.after_image_id) if e.after_image_id else None,
                         "reviewer": e.reviewer, "reason": e.reason, "created_at": e.created_at} for e in events]}


def _write_scope(db, paper_id, artifact_id, page_no):
    _, artifact, _ = _scope(db, paper_id, artifact_id, write=True, page_no=page_no)
    if not 1 <= page_no <= artifact.total_pages:
        raise AssessmentProblem("PAGE_OUT_OF_RANGE", "答题页编号超出范围；不使用整卷PDF页码", 422)
    collection = _collection(db, artifact, write=True)
    if collection is None:
        raise AssessmentProblem("NOT_FOUND", "请先核对纸面编号并建立照片集合", 404)
    return artifact, collection


def _revision(collection, expected):
    if collection.revision_no != expected:
        raise AssessmentProblem("REVISION_CONFLICT", "照片集合已改变，请刷新后操作")
    if collection.revision_no >= MAX_EVENTS:
        raise AssessmentProblem("COLLECTION_LIMIT", "照片集合已达到修改次数上限")


def _select(db, collection, page_no, image, *, action, reviewer, reason, source_upload_id=None):
    principal = db.info.get("teaching_principal")
    reviewer = principal.username if principal else reviewer
    key = str(page_no)
    before = collection.effective_pages.get(key)
    after = str(image.id) if image else None
    if after and any(value == after and page != key for page, value in collection.effective_pages.items()):
        raise AssessmentProblem("DUPLICATE_PAGE_IMAGE", "同一照片已用于另一答题页；请先核对并移除错误归属")
    mapping = dict(collection.effective_pages)
    if after:
        mapping[key] = after
    else:
        mapping.pop(key, None)
    collection.effective_pages = mapping
    collection.revision_no += 1
    db.add(AnswerPageEvent(collection_id=collection.id, revision_no=collection.revision_no,
                          page_no=page_no, action=action, before_image_id=before, after_image_id=after,
                          reviewer=reviewer, reason=reason))
    db.flush()
    from app.services.answer_image_retention import retire_collection_images, resolve_page_conflicts
    if image is not None:
        resolve_page_conflicts(db, collection, page_no, source_upload_id=source_upload_id)
    retire_collection_images(db, collection)


def normalize_upload_image(data):
    # Decode before taking DB row locks. Normalize EXIF orientation, remove
    # metadata, and deduplicate on actual stored JPEG bytes rather than filename.
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            image_data, _, width, height = normalize_image(data)
    except GradingValidation as exc:
        raise AssessmentProblem("INVALID_IMAGE", str(exc), 422) from exc
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise AssessmentProblem("INVALID_IMAGE", "图片解码后的分辨率过大，请降低 WPS 导出分辨率后重试", 422) from exc
    if len(image_data) > get_settings().recognition_max_upload_bytes:
        raise AssessmentProblem("INVALID_IMAGE", "图片转码后超过大小限制", 413)
    return image_data, width, height


def upload_image(db, paper_id, artifact_id, page_no, request, data):
    image_data, width, height = normalize_upload_image(data)
    return store_normalized_image(db, paper_id, artifact_id, page_no, request, image_data, width, height)


def store_normalized_image(db, paper_id, artifact_id, page_no, request, image_data, width, height, *, source_upload_id=None):
    """Internal handoff for already decoded/normalized batch photos; do not recompress JPEGs."""
    _, collection = _write_scope(db, paper_id, artifact_id, page_no)
    digest = hashlib.sha256(image_data).hexdigest()
    image = db.scalar(select(AnswerPageImage).where(AnswerPageImage.collection_id == collection.id,
                                                  AnswerPageImage.image_sha256 == digest))
    current = now()
    if image and any(value == str(image.id) and key != str(page_no)
                     for key, value in collection.effective_pages.items()):
        raise AssessmentProblem("DUPLICATE_PAGE_IMAGE", "同一照片已用于另一答题页；请先核对并移除错误归属")
    if image and _available(image, current) and collection.effective_pages.get(str(page_no)) == str(image.id):
        return {**collection_view(db, paper_id, artifact_id), "reused": True}
    _revision(collection, request.expected_revision_no)
    seen_on_page = image and db.scalar(select(AnswerPageEvent.id).where(
        AnswerPageEvent.collection_id == collection.id, AnswerPageEvent.page_no == page_no,
        AnswerPageEvent.after_image_id == image.id).limit(1))
    if seen_on_page and collection.effective_pages.get(str(page_no)) != str(image.id) and not request.replace_existing:
        return {**collection_view(db, paper_id, artifact_id), "reused": True,
                "notice": "旧照片已被替换，未恢复旧页；需要使用原照片时请重新选择并上传"}
    if image and _available(image, current):
        seen_on_page = db.scalar(select(AnswerPageEvent.id).where(
            AnswerPageEvent.collection_id == collection.id, AnswerPageEvent.page_no == page_no,
            AnswerPageEvent.after_image_id == image.id).limit(1))
        if not seen_on_page or request.replace_existing:
            _select(db, collection, page_no, image, action="select", reviewer=request.reviewer, reason=request.reason,
                    source_upload_id=source_upload_id)
            return {**collection_view(db, paper_id, artifact_id), "reused": True}
        # A duplicate of a superseded photo must not undo a newer capture.
        return {**collection_view(db, paper_id, artifact_id), "reused": True,
                "notice": "照片已存在，未替换当前有效页；需要恢复时请显式选择历史照片"}
    stored = int(db.scalar(select(func.coalesce(func.sum(AnswerPageImage.byte_size), 0)).where(
        AnswerPageImage.collection_id == collection.id, AnswerPageImage.purged_at.is_(None))) or 0)
    count = db.scalar(select(func.count()).select_from(AnswerPageImage).where(
        AnswerPageImage.collection_id == collection.id, AnswerPageImage.purged_at.is_(None)))
    extra_bytes = len(image_data) - (image.byte_size if image is not None and image.purged_at is None else 0)
    if stored + extra_bytes > MAX_STORED_BYTES or (image is None and count >= MAX_IMAGES):
        raise AssessmentProblem("COLLECTION_LIMIT", "照片集合超过保存上限，请联系维护人员")
    restored = image is not None
    if image is None:
        image = AnswerPageImage(collection_id=collection.id, image_sha256=digest, width=width,
                                height=height, byte_size=len(image_data))
        db.add(image)
    image.image_data = image_data
    image.purged_at = None
    image.stored_at = current
    image.retention_until = current + image_policy.retention_window()
    db.flush()
    _select(db, collection, page_no, image, action="restore" if restored else "upload",
            reviewer=request.reviewer, reason=request.reason, source_upload_id=source_upload_id)
    return {**collection_view(db, paper_id, artifact_id), "reused": False}


def select_image(db, paper_id, artifact_id, page_no, request):
    _, collection = _write_scope(db, paper_id, artifact_id, page_no)
    image = None
    if request.image_id is not None:
        image = db.scalar(select(AnswerPageImage).where(AnswerPageImage.id == request.image_id,
                                                       AnswerPageImage.collection_id == collection.id))
        if image is None:
            raise AssessmentProblem("NOT_FOUND", "照片不属于当前产物的照片集合", 404)
        if not _available(image, now()):
            raise AssessmentProblem("IMAGE_EXPIRED", "照片已过期，请重新上传或补拍")
    selected = str(image.id) if image else None
    if collection.effective_pages.get(str(page_no)) == selected:
        return collection_view(db, paper_id, artifact_id)
    _revision(collection, request.expected_revision_no)
    _select(db, collection, page_no, image, action="select" if image else "remove",
            reviewer=request.reviewer, reason=request.reason)
    return collection_view(db, paper_id, artifact_id)


def read_image(db, paper_id, artifact_id, image_id):
    _, artifact, _ = _scope(db, paper_id, artifact_id)
    collection = _collection(db, artifact)
    image = db.scalar(select(AnswerPageImage).where(AnswerPageImage.id == image_id,
        AnswerPageImage.collection_id == collection.id)) if collection else None
    if image is None:
        raise AssessmentProblem("NOT_FOUND", "照片不存在或不属于当前试卷产物", 404)
    if not _available(image, now()):
        raise AssessmentProblem("IMAGE_EXPIRED", "照片已按保留策略过期", 410)
    data = image.image_data
    if data is None or hashlib.sha256(data).hexdigest() != image.image_sha256:
        raise AssessmentProblem("IMAGE_INTEGRITY_ERROR", "照片内容校验失败")
    return data


def purge_expired_page_images(db, *, current=None):
    current = current or now()
    # Same collection lock as selection/upload; skip collections currently edited.
    ids = select(AnswerPageImage.collection_id).where(AnswerPageImage.purged_at.is_(None),
                                                     image_policy.sql_deadline(AnswerPageImage) <= current)
    collections = db.scalars(select(AnswerPageCollection).where(AnswerPageCollection.id.in_(ids))
                             .with_for_update(skip_locked=True)).all()
    count = 0
    for collection in collections:
        images = db.scalars(select(AnswerPageImage).where(AnswerPageImage.collection_id == collection.id,
            AnswerPageImage.purged_at.is_(None), image_policy.sql_deadline(AnswerPageImage) <= current)).all()
        for image in images:
            from app.services.answer_image_retention import _in_flight
            if _in_flight(db, image_id=image.id, current=current):
                continue
            image.retention_until = image_policy.deadline(image)
            image.image_data, image.purged_at = None, current
            count += 1
    db.flush()
    return count
