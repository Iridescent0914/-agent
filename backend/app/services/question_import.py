"""Private import staging shared by S1 and S2."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import shutil
import unicodedata
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Any

from pypdf import PdfReader
from sqlalchemy import event, func, or_, select, text
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import ExamPoint, KnowledgePoint, Question, QuestionImportBatch, QuestionImportItem
from app.services.knowledge_catalog import CATALOG_PATH, formal_kp, formal_literacy_dimensions


OWNER_SCOPE = "internal-demo"
FINISHED = {"completed", "completed_with_unassigned", "ended_partial", "cancelled", "failed"}
PURGEABLE_FOR_CAP = {"completed", "completed_with_unassigned", "ended_partial", "cancelled"}
MODES = {"questions_only", "combined", "separate"}
logger = logging.getLogger(__name__)
_CLEANUP_AFTER_COMMIT = "question_import_cleanup_after_commit"
_IMAGE_CLEANUP_AFTER_COMMIT = "question_import_image_cleanup_after_commit"
_NEW_FOLDERS_ON_ROLLBACK = "question_import_new_folders_on_rollback"


def _safe_batch_folder(root: Path, batch_id: uuid.UUID) -> Path:
    folder = root / str(batch_id)
    if folder.is_symlink() or folder.resolve().parent != root:
        raise ImportProblem("IMPORT_FILE_PATH_INVALID", "批次文件目录异常，无法安全清理", 409)
    return folder


def _schedule_batch_folder_cleanup(db: Session, batch_id: uuid.UUID) -> None:
    root = get_settings().question_import_dir.resolve()
    _safe_batch_folder(root, batch_id)
    db.info.setdefault(_CLEANUP_AFTER_COMMIT, set()).add((root, batch_id))


def schedule_import_image_cleanup(db: Session, batch_id: uuid.UUID, asset_id: uuid.UUID) -> None:
    root = get_settings().question_import_dir.resolve()
    _safe_batch_folder(root, batch_id)
    db.info.setdefault(_IMAGE_CLEANUP_AFTER_COMMIT, set()).add((root, batch_id, asset_id))


@event.listens_for(Session, "after_commit")
def _cleanup_committed_import_folders(session: Session) -> None:
    if session.in_nested_transaction():
        return
    session.info.pop(_NEW_FOLDERS_ON_ROLLBACK, None)
    for root, batch_id, asset_id in session.info.pop(_IMAGE_CLEANUP_AFTER_COMMIT, set()):
        try:
            folder = _safe_batch_folder(root, batch_id)
            (folder / f"s3-image-{asset_id.hex}.png").unlink(missing_ok=True)
        except (OSError, ImportProblem):
            logger.exception("Committed import image %s has pending file cleanup", asset_id)
    for root, batch_id in session.info.pop(_CLEANUP_AFTER_COMMIT, set()):
        try:
            folder = _safe_batch_folder(root, batch_id)
            if folder.exists():
                shutil.rmtree(folder)
        except (OSError, ImportProblem):
            logger.exception("Committed import batch %s has pending file cleanup", batch_id)


@event.listens_for(Session, "after_rollback")
def _discard_rolled_back_import_cleanup(session: Session) -> None:
    if session.in_nested_transaction():
        return
    session.info.pop(_CLEANUP_AFTER_COMMIT, None)
    session.info.pop(_IMAGE_CLEANUP_AFTER_COMMIT, None)
    for root, batch_id in session.info.pop(_NEW_FOLDERS_ON_ROLLBACK, set()):
        try:
            folder = _safe_batch_folder(root, batch_id)
            if folder.exists():
                shutil.rmtree(folder)
        except (OSError, ImportProblem):
            logger.exception("Could not remove files for rolled-back import batch %s", batch_id)


def active_candidate(item: QuestionImportItem) -> bool:
    payload = item.payload or {}
    return not payload.get("teacher_deleted_at") and not payload.get("imported_question_id")


def _editable_after_dedupe(batch: QuestionImportBatch) -> None:
    s3 = (batch.checkpoint or {}).get("s3") or {}
    if (batch.status != "review_pending" or batch.stage != "s2_completed"
            or (s3.get("global_dedupe") or {}).get("status") != "completed"):
        raise ImportProblem("COMMIT_CONFLICT", "请在整批去重完成后修改候选题", 409)
    if batch.source_mode == "separate" and (s3.get("separate_answers") or {}).get("status") != "completed":
        raise ImportProblem("COMMIT_CONFLICT", "请在答案文件识别完成后修改候选题", 409)
    matching = (s3.get("answer_model_matching") or {}).get("status")
    if matching in {"queued", "processing"}:
        raise ImportProblem("COMMIT_CONFLICT", "答案模型配对期间不可修改题目、答案或标签，请等待任务完成", 409)
    generation = (s3.get("answer_generation") or {}).get("status")
    if generation in {"queued", "processing"}:
        raise ImportProblem("COMMIT_CONFLICT", "答案生成期间不可修改题目、答案或标签，请等待任务完成", 409)
    labels = (s3.get("labels") or {}).get("status")
    if labels in {"queued", "processing"}:
        raise ImportProblem("COMMIT_CONFLICT", "标签建议生成期间不可修改题目、答案或标签，请等待任务完成", 409)


def require_s2_operator_token(provided: str | None) -> None:
    from app.services.question_import_control import internally_authorized
    if internally_authorized():
        return
    expected = get_settings().question_import_s2_operator_token
    if not expected or not provided or not secrets.compare_digest(expected, provided):
        raise ImportProblem("S2_OPERATOR_REQUIRED", "模型任务操作口令缺失或不正确", 403)


class ImportProblem(ValueError):
    def __init__(self, code: str, message: str, status_code: int = 422, details=None):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.details = details


# Bump when DOCX rendering changes so an identical upload does not reuse an old batch.
DOCX_CONVERSION_VERSION = "libreoffice-math-omml-v2"


def content_fingerprint(question_text: str, options: object = None, assets: object = None) -> str:
    normalized = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", question_text)).strip()
    value = json.dumps(
        {"text": normalized, "options": options or [], "assets": assets or []},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str,
    )
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _validate_document(filename: str, data: bytes) -> tuple[str, int | None]:
    settings = get_settings()
    if not data or len(data) > settings.question_import_max_file_bytes:
        raise ImportProblem("FILE_LIMIT_EXCEEDED", "单个文件为空或超过大小限制", 413)
    suffix = Path(filename).suffix.lower()
    if suffix == ".pdf":
        if not data.startswith(b"%PDF-"):
            raise ImportProblem("INVALID_FILE", "PDF 文件头无效")
        try:
            reader = PdfReader(BytesIO(data), strict=True)
            if reader.is_encrypted:
                raise ImportProblem("INVALID_FILE", "不支持加密 PDF")
            pages = len(reader.pages)
        except ImportProblem:
            raise
        except Exception as exc:
            raise ImportProblem("INVALID_FILE", "PDF 结构损坏或不受支持") from exc
        if pages < 1 or pages > settings.question_import_max_pdf_pages:
            raise ImportProblem("FILE_LIMIT_EXCEEDED", "PDF 页数超过试点上限", 413)
        return "application/pdf", pages
    if suffix == ".docx":
        if not data.startswith(b"PK\x03\x04"):
            raise ImportProblem("INVALID_FILE", "DOCX 文件头无效")
        try:
            with zipfile.ZipFile(BytesIO(data)) as archive:
                infos = archive.infolist()
                names = {info.filename for info in infos}
                if "[Content_Types].xml" not in names or "word/document.xml" not in names:
                    raise ImportProblem("INVALID_FILE", "DOCX 缺少必要结构")
                if any(info.flag_bits & 1 for info in infos):
                    raise ImportProblem("INVALID_FILE", "不支持加密 DOCX")
                if any("vbaProject" in name or name.endswith(".bin") for name in names):
                    raise ImportProblem("INVALID_FILE", "不支持宏或二进制嵌入文档")
                if len(infos) > 5000 or sum(info.file_size for info in infos) > 300 * 1024 * 1024:
                    raise ImportProblem("FILE_LIMIT_EXCEEDED", "DOCX 解压内容超过安全上限", 413)
                if any(info.file_size > 30 * 1024 * 1024 or
                       (info.compress_size and info.file_size / info.compress_size > 1000)
                       for info in infos):
                    raise ImportProblem("INVALID_FILE", "DOCX 包含异常压缩内容")
                content_types = archive.read("[Content_Types].xml")
                if b"macroEnabled" in content_types:
                    raise ImportProblem("INVALID_FILE", "不支持宏文档")
        except ImportProblem:
            raise
        except (zipfile.BadZipFile, RuntimeError, OSError) as exc:
            raise ImportProblem("INVALID_FILE", "DOCX 结构损坏") from exc
        return "application/vnd.openxmlformats-officedocument.wordprocessingml.document", None
    raise ImportProblem("INVALID_FILE", "只支持 PDF 或 DOCX 文件")


def _path_for(batch_id: uuid.UUID, file_id: uuid.UUID) -> Path:
    return get_settings().question_import_dir / str(batch_id) / file_id.hex


def _purge_files(db: Session, batch: QuestionImportBatch, *, now: datetime) -> None:
    if batch.files_purged_at is not None:
        return
    _schedule_batch_folder_cleanup(db, batch.id)
    batch.files_purged_at = now


def create_batch(db: Session, *, source_mode: str,
                 files: list[tuple[str, str, bytes]], teacher_id: uuid.UUID | None = None) -> QuestionImportBatch:
    settings = get_settings()
    if source_mode not in MODES:
        raise ImportProblem("INVALID_FILE", "文件场景无效")
    if len(files) != (2 if source_mode == "separate" else 1):
        raise ImportProblem("INVALID_FILE", "文件数量与题答场景不符")
    if len(files) > settings.question_import_max_files or sum(len(data) for _, _, data in files) > settings.question_import_max_batch_bytes:
        raise ImportProblem("FILE_LIMIT_EXCEEDED", "批次文件超过试点上限", 413)
    validated = [(_validate_document(name, data), name, role, data) for role, name, data in files]
    if source_mode == "separate" and [role for _, _, role, _ in validated] != ["questions", "answers"]:
        raise ImportProblem("INVALID_FILE", "分文件场景需题目文件和答案文件")
    catalog_hash = hashlib.sha256(CATALOG_PATH.read_bytes()).hexdigest()
    fingerprint_data = {
        "mode": source_mode, "catalog": catalog_hash,
        "files": [(role, hashlib.sha256(data).hexdigest()) for _, _, role, data in validated],
    }
    if teacher_id is not None:
        fingerprint_data["teacher_id"] = str(teacher_id)
    if any(role == "questions" and media_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
           for (media_type, _), _, role, _ in validated):
        fingerprint_data["docx_conversion_version"] = DOCX_CONVERSION_VERSION
    request_hash = hashlib.sha256(json.dumps(fingerprint_data, sort_keys=True).encode()).hexdigest()
    # The transaction lock makes idempotency and the configured batch limit atomic across workers.
    # Uploads share the directory-scan lock; per-teacher limits remain serialized.
    if teacher_id is not None:
        db.execute(text("SELECT pg_advisory_xact_lock_shared(:key)"), {"key": 0x51494D504F5254})
    lock_key = (
        int.from_bytes(hashlib.sha256(teacher_id.bytes).digest()[:8], "big", signed=True)
        if teacher_id else 0x51494D504F5254
    )
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})
    existing = db.scalar(select(QuestionImportBatch).where(
        QuestionImportBatch.owner_scope == OWNER_SCOPE,
        QuestionImportBatch.teacher_id == teacher_id,
        QuestionImportBatch.request_fingerprint == request_hash,
        QuestionImportBatch.files_purged_at.is_(None),
    ))
    now = datetime.now(timezone.utc)
    if existing is not None:
        if existing.status != "cancelled" and existing.expires_at > now:
            existing.reused_existing = True
            return existing
        _purge_files(db, existing, now=now)
        db.flush()
    retained = list(db.scalars(select(QuestionImportBatch).where(
        QuestionImportBatch.owner_scope == OWNER_SCOPE,
        QuestionImportBatch.teacher_id == teacher_id,
        QuestionImportBatch.files_purged_at.is_(None),
    ).order_by(QuestionImportBatch.created_at, QuestionImportBatch.id).with_for_update()))
    if len(retained) >= settings.question_import_recent_batches:
        removable = next((row for row in retained if row.status in PURGEABLE_FOR_CAP), None)
        if removable is None:
            raise ImportProblem(
                "FILE_LIMIT_EXCEEDED",
                f"已有 {settings.question_import_recent_batches} 个批次保留原文件，且都不能自动清理；请取消不再使用的批次，或等待临时文件到期清理",
                409,
            )
        _purge_files(db, removable, now=now)
        db.flush()
    batch = QuestionImportBatch(
        id=uuid.uuid4(), owner_scope=OWNER_SCOPE, teacher_id=teacher_id, request_fingerprint=request_hash,
        catalog_snapshot_sha256=catalog_hash, source_mode=source_mode,
        status="uploaded", stage="files_saved", files=[], checkpoint={},
        expires_at=now + timedelta(hours=settings.question_import_retention_hours),
    )
    db.add(batch)
    db.flush()
    folder = settings.question_import_dir / str(batch.id)
    folder.mkdir(parents=True, exist_ok=False)
    manifest = []
    try:
        for (media_type, pages), name, role, data in validated:
            file_id = uuid.uuid4()
            path = _path_for(batch.id, file_id)
            with path.open("xb") as output:
                output.write(data)
            manifest.append({
                "file_id": str(file_id), "role": role,
                "original_name": name.replace("\\", "/").split("/")[-1][:255],
                "media_type": media_type, "size_bytes": len(data), "page_count": pages,
                "sha256": hashlib.sha256(data).hexdigest(),
            })
    except Exception:
        for item in manifest:
            _path_for(batch.id, uuid.UUID(item["file_id"])).unlink(missing_ok=True)
        folder.rmdir()
        raise
    batch.files = manifest
    batch.reused_existing = False
    try:
        db.flush()
    except Exception:
        for item in manifest:
            _path_for(batch.id, uuid.UUID(item["file_id"])).unlink(missing_ok=True)
        folder.rmdir()
        raise
    db.info.setdefault(_NEW_FOLDERS_ON_ROLLBACK, set()).add((settings.question_import_dir.resolve(), batch.id))
    return batch


def get_batch(db: Session, batch_id: uuid.UUID) -> QuestionImportBatch:
    batch = db.get(QuestionImportBatch, batch_id)
    if batch is None or batch.owner_scope != OWNER_SCOPE:
        raise ImportProblem("NOT_FOUND", "导入批次不存在", 404)
    return batch


def import_batch_expired(batch: QuestionImportBatch) -> bool:
    return batch.files_purged_at is not None or batch.expires_at <= datetime.now(timezone.utc)


def require_unexpired_import_batch(batch: QuestionImportBatch) -> None:
    if import_batch_expired(batch):
        raise ImportProblem("FILE_EXPIRED", "临时文件已过期，请重新上传", 409)


def cancel_batch(db: Session, batch_id: uuid.UUID) -> QuestionImportBatch:
    batch = db.scalar(select(QuestionImportBatch).where(
        QuestionImportBatch.id == batch_id, QuestionImportBatch.owner_scope == OWNER_SCOPE,
    ).with_for_update())
    if batch is None:
        raise ImportProblem("NOT_FOUND", "导入批次不存在", 404)
    if batch.status in {"completed", "completed_with_unassigned", "ended_partial"}:
        raise ImportProblem("COMMIT_CONFLICT", "已结束的批次不能取消", 409)
    formal_question = db.scalar(select(Question.id).where(
        or_(Question.import_batch_id == batch.id,
            Question.import_item_id.in_(select(QuestionImportItem.id).where(
                QuestionImportItem.batch_id == batch.id))),
    ).limit(1))
    if formal_question is not None:
        raise ImportProblem("COMMIT_CONFLICT", "已有题目入库，请使用结束（部分入库）", 409)
    batch.status = "cancelled"
    batch.stage = "cancelled"
    batch.worker_token = None
    batch.lease_until = None
    checkpoint = dict(batch.checkpoint or {})
    s3 = dict(checkpoint.get("s3") or {})
    for name in ("global_dedupe", "separate_answers", "answer_model_matching",
                 "answer_generation", "labels"):
        task = s3.get(name)
        if isinstance(task, dict) and task.get("status") in {
            "queued", "processing", "running", "auto_claimed",
        }:
            s3[name] = {**task, "status": "cancelled"}
            s3[name].pop("worker_token", None)
            s3[name].pop("lease_until", None)
    if s3:
        checkpoint["s3"] = s3
    if checkpoint.get("automation"):
        checkpoint["automation"] = {**checkpoint["automation"], "status": "cancelled"}
    batch.checkpoint = checkpoint
    return batch


def delete_terminal_batch(db: Session, batch_id: uuid.UUID) -> None:
    batch = db.scalar(select(QuestionImportBatch).where(
        QuestionImportBatch.id == batch_id, QuestionImportBatch.owner_scope == OWNER_SCOPE,
    ).with_for_update())
    if batch is None:
        raise ImportProblem("NOT_FOUND", "导入批次不存在", 404)
    if batch.status not in {"cancelled", "completed", "completed_with_unassigned", "ended_partial"}:
        raise ImportProblem("COMMIT_CONFLICT", "只能永久删除已取消或已结束的导入任务", 409)
    if batch.status == "cancelled":
        formal_question = db.scalar(select(Question.id).where(
            or_(Question.import_batch_id == batch.id,
                Question.import_item_id.in_(select(QuestionImportItem.id).where(
                    QuestionImportItem.batch_id == batch.id))),
        ).limit(1))
        if formal_question is not None:
            raise ImportProblem("COMMIT_CONFLICT", "该批次已有正式题库题目引用，不能删除", 409)

    _schedule_batch_folder_cleanup(db, batch.id)
    db.delete(batch)
    db.flush()  # The item FK cascades; files are removed only after commit succeeds.


def retry_batch(db: Session, batch_id: uuid.UUID, *, operator_token: str | None = None) -> QuestionImportBatch:
    batch = db.scalar(select(QuestionImportBatch).where(
        QuestionImportBatch.id == batch_id, QuestionImportBatch.owner_scope == OWNER_SCOPE,
    ).with_for_update())
    if batch is None:
        raise ImportProblem("NOT_FOUND", "导入批次不存在", 404)
    if batch.status != "failed" or batch.files_purged_at is not None or batch.expires_at <= datetime.now(timezone.utc):
        raise ImportProblem("COMMIT_CONFLICT", "该批次无法重试，请重新上传", 409)
    if batch.stage == "s2_failed":
        require_s2_operator_token(operator_token)
        settings = get_settings()
        if not settings.question_import_s2_enabled or not settings.question_import_s2_api_key or not settings.question_import_s2_base_url.startswith("https://"):
            raise ImportProblem("S2_NOT_CONFIGURED", "题目识别模型尚未在服务端配置", 409)
        checkpoint = dict(batch.checkpoint or {})
        s2 = dict(checkpoint.get("s2") or {})
        if s2.get("cost_unknown"):
            s2.setdefault("unknown_cost_retries", []).append({"at": datetime.now(timezone.utc).isoformat(),
                                                             "prior_error_code": batch.error_code})
            s2["cost_unknown"] = False
            checkpoint["s2"] = s2
            batch.checkpoint = checkpoint
    batch.status = "uploaded"
    batch.stage = "s2_queued" if batch.stage == "s2_failed" else "files_saved"
    batch.error_code = batch.error_message = None
    batch.worker_token = None
    batch.lease_until = None
    batch.attempt_count = 0
    return batch


def add_candidate(db: Session, batch: QuestionImportBatch, payload: dict[str, Any], *, fake: bool = False) -> QuestionImportItem:
    batch = db.scalar(select(QuestionImportBatch).where(
        QuestionImportBatch.id == batch.id,
        QuestionImportBatch.owner_scope == OWNER_SCOPE,
    ).with_for_update())
    if batch is None:
        raise ImportProblem("NOT_FOUND", "导入批次不存在", 404)
    count = db.scalar(select(func.count(QuestionImportItem.id)).where(
        QuestionImportItem.batch_id == batch.id,
        ~QuestionImportItem.payload.has_key("teacher_deleted_at"),
    )) or 0
    if count >= get_settings().question_import_max_candidates:
        raise ImportProblem("FILE_LIMIT_EXCEEDED", "候选题数量超过试点上限", 413)
    item_id = uuid.uuid4()
    payload = dict(payload)
    payload["batch_id"] = str(batch.id)
    payload["item_id"] = str(item_id)
    payload["revision"] = 1
    payload["catalog_snapshot_sha256"] = batch.catalog_snapshot_sha256
    tags = dict(payload.get("tags") or {})
    tags["is_required"] = False
    payload["tags"] = tags
    next_ordinal = (db.scalar(select(func.max(QuestionImportItem.ordinal)).where(
        QuestionImportItem.batch_id == batch.id)) or 0) + 1
    item = QuestionImportItem(id=item_id, batch_id=batch.id, ordinal=next_ordinal,
                              revision=1, payload=payload, is_fake=fake)
    db.add(item)
    db.flush()
    return item


def _mark_answer_reconciliation_stale(batch: QuestionImportBatch) -> None:
    checkpoint = dict(batch.checkpoint or {})
    s3 = dict(checkpoint.get("s3") or {})
    result = s3.get("source_answer_reconciliation")
    if result:
        s3["source_answer_reconciliation"] = {**result, "manual_candidate_changes_pending": True}
        checkpoint["s3"] = s3
        batch.checkpoint = checkpoint


def create_teacher_candidate(db: Session, batch_id: uuid.UUID, *, question_text: str,
                             options: list[dict[str, str]], answer_text: str | None = None,
                             original_number: str | None = None,
                             source_page: int | None = None) -> QuestionImportItem:
    batch = db.scalar(select(QuestionImportBatch).where(
        QuestionImportBatch.id == batch_id, QuestionImportBatch.owner_scope == OWNER_SCOPE,
    ).with_for_update())
    if batch is None:
        raise ImportProblem("NOT_FOUND", "导入批次不存在", 404)
    _editable_after_dedupe(batch)
    if batch.catalog_snapshot_sha256 != hashlib.sha256(CATALOG_PATH.read_bytes()).hexdigest():
        raise ImportProblem("CATALOG_CHANGED", "正式标签目录已变化，请重新上传批次", 409)
    if (not isinstance(question_text, str) or not question_text.strip() or len(question_text) > 30000
            or not isinstance(options, list) or len(options) > 20
            or any(not isinstance(option, dict) or not isinstance(option.get("key"), str)
                   or not option["key"].strip() or not isinstance(option.get("text"), str)
                   or not option["text"].strip() or len(option["text"]) > 10000 for option in options)):
        raise ImportProblem("INVALID_CANDIDATE", "题干或选项为空、结构无效或过长")
    cleaned_options = [{"key": option["key"].strip(), "text": option["text"].strip()}
                       for option in options]
    if len({option["key"] for option in cleaned_options}) != len(cleaned_options):
        raise ImportProblem("INVALID_CANDIDATE", "选项编号不能重复")
    if answer_text is not None and (not isinstance(answer_text, str) or not answer_text.strip()
                                    or len(answer_text) > 30000):
        raise ImportProblem("INVALID_CANDIDATE", "答案须为非空且不超过 30000 字的文本")
    if original_number is not None and (not isinstance(original_number, str)
                                        or len(original_number) > 80):
        raise ImportProblem("INVALID_CANDIDATE", "原题号无效")
    page_count = ((batch.checkpoint or {}).get("s2") or {}).get("page_count")
    if source_page is not None and (isinstance(source_page, bool) or not isinstance(source_page, int)
                                    or source_page < 1 or (page_count and source_page > page_count)):
        raise ImportProblem("INVALID_CANDIDATE", "来源页码超出题目文件范围")
    source_file = next(file for file in batch.files if file["role"] == "questions")
    answer_id = "teacher-" + str(uuid.uuid4()) if answer_text else None
    payload = {
        "schema_version": "import-candidate-v1",
        "source": {"file_id": source_file["file_id"],
                   "original_number": original_number.strip() or None if original_number else None,
                   "page_start": source_page, "page_end": source_page, "evidence": []},
        "content": {"question_text": question_text.strip(), "options": cleaned_options,
                    "solution": None, "asset_ids": []},
        "tags": {"question_type": "unknown", "difficulty": None, "grade": None,
                 "chapter_code": None, "section": None, "main_kp_code": None,
                 "core_literacies": [], "is_required": False},
        "answers": ([{"answer_id": answer_id, "answer_source": "teacher_entered",
                     "text": answer_text.strip(), "evidence": [], "teacher_confirmed": False}]
                    if answer_id else []),
        "selected_answer_id": answer_id, "answer_match_status": "not_applicable",
        "precheck_status": "not_run", "label_status": "needs_confirmation",
        "teacher_decision": "pending", "commit_intent": "library_only",
        "duplicate_status": "none", "field_confidence": {}, "field_evidence": {},
        "warnings": ["教师新增题目，请核对是否与本批已有题目重复"],
        "extraction": {"prompt_version": "teacher-entered-v1", "subquestions": [],
                       "math_fragments": [], "diagram_clues": [], "uncertain_fragments": []},
        "teacher_added_at": datetime.now(timezone.utc).isoformat(),
    }
    item = add_candidate(db, batch, payload)
    _mark_answer_reconciliation_stale(batch)
    return item


def delete_teacher_candidate(db: Session, batch_id: uuid.UUID, item_id: uuid.UUID,
                             *, expected_revision: int) -> None:
    batch = db.scalar(select(QuestionImportBatch).where(
        QuestionImportBatch.id == batch_id, QuestionImportBatch.owner_scope == OWNER_SCOPE,
    ).with_for_update())
    if batch is None:
        raise ImportProblem("NOT_FOUND", "导入批次不存在", 404)
    _editable_after_dedupe(batch)
    item = db.scalar(select(QuestionImportItem).where(
        QuestionImportItem.id == item_id, QuestionImportItem.batch_id == batch.id,
    ).with_for_update())
    if item is None or not active_candidate(item):
        raise ImportProblem("NOT_FOUND", "候选题不存在", 404)
    if item.revision != expected_revision:
        raise ImportProblem("REVISION_CONFLICT", "候选题已被修改，请刷新", 409)
    require_unskipped_candidate(item)
    item.revision += 1
    item.payload = {**item.payload, "revision": item.revision,
                    "teacher_deleted_at": datetime.now(timezone.utc).isoformat()}
    _mark_answer_reconciliation_stale(batch)


def require_unskipped_candidate(item: QuestionImportItem) -> None:
    if (item.payload or {}).get("teacher_decision") == "skipped_duplicate":
        raise ImportProblem("DUPLICATE_DECISION_REQUIRED", "请先撤销“题库已有，不再入库”审核", 409)


def update_candidate(db: Session, batch_id: uuid.UUID, item_id: uuid.UUID,
                     *, expected_revision: int, changes: dict[str, Any]) -> QuestionImportItem:
    batch = db.scalar(select(QuestionImportBatch).where(
        QuestionImportBatch.id == batch_id, QuestionImportBatch.owner_scope == OWNER_SCOPE,
    ).with_for_update())
    if batch is None:
        raise ImportProblem("NOT_FOUND", "导入批次不存在", 404)
    if batch.status in {"cancelled", "completed", "completed_with_unassigned", "ended_partial"}:
        raise ImportProblem("COMMIT_CONFLICT", "批次当前不可编辑", 409)
    item = db.scalar(select(QuestionImportItem).where(
        QuestionImportItem.id == item_id, QuestionImportItem.batch_id == batch.id,
    ).with_for_update())
    if item is None or not active_candidate(item):
        raise ImportProblem("NOT_FOUND", "候选题不存在", 404)
    if item.revision != expected_revision:
        raise ImportProblem("REVISION_CONFLICT", "候选题已被修改，请刷新", 409)
    if batch.catalog_snapshot_sha256 != hashlib.sha256(CATALOG_PATH.read_bytes()).hexdigest():
        raise ImportProblem("CATALOG_CHANGED", "正式标签目录已变化，请重新上传批次", 409)
    allowed = {"content", "tags", "selected_answer_id", "teacher_answer_text"}
    if not changes or set(changes) - allowed:
        raise ImportProblem("INVALID_CANDIDATE", "审核决定与入库路径只能通过入库审核操作修改")
    payload = dict(item.payload)
    require_unskipped_candidate(item)
    if "content" in changes and (
        not isinstance(changes["content"], dict)
        or not isinstance(changes["content"].get("question_text"), str)
        or not isinstance(changes["content"].get("options"), list)
        or not isinstance(changes["content"].get("asset_ids"), list)
    ):
        raise ImportProblem("INVALID_CANDIDATE", "题目内容结构无效")
    if "content" in changes and changes["content"]["asset_ids"] != (payload.get("content") or {}).get("asset_ids", []):
        raise ImportProblem("INVALID_CANDIDATE", "题图须通过原页核对与关联接口修改")
    if "content" in changes:
        content = changes["content"]
        if (not content["question_text"].strip() or len(content["question_text"]) > 30000
                or len(content["options"]) > 20
                or any(not isinstance(option, dict) or not isinstance(option.get("key"), str)
                       or not option["key"].strip() or not isinstance(option.get("text"), str)
                       or not option["text"].strip() or len(option["text"]) > 10000
                       for option in content["options"])
                or len({option["key"].strip() for option in content["options"]}) != len(content["options"])):
            raise ImportProblem("INVALID_CANDIDATE", "题干或选项为空、重复或过长")
    if "teacher_answer_text" in changes:
        answer_text = changes["teacher_answer_text"]
        if (not isinstance(answer_text, str) or not answer_text.strip()
                or len(answer_text) > 30000):
            raise ImportProblem("INVALID_CANDIDATE", "请填写非空且不超过 30000 字的答案")
    if set(changes) & {"content", "tags", "selected_answer_id", "teacher_answer_text"}:
        _editable_after_dedupe(batch)
    if "tags" in changes:
        submitted = changes["tags"]
        if not isinstance(submitted, dict) or set(submitted) - {
            "question_type", "difficulty", "main_kp_code", "exam_point_id", "is_required"
        }:
            raise ImportProblem("TAG_CONFLICT", "知识点、章、年级、节和素养只能由主属考点派生")
        if "is_required" in submitted and not isinstance(submitted["is_required"], bool):
            raise ImportProblem("INVALID_CANDIDATE", "必做标记必须是布尔值")
        if "question_type" in submitted and submitted["question_type"] not in {
            "choice", "fill_blank", "calculation", "solution", "true_false", "unknown"
        }:
            raise ImportProblem("INVALID_CANDIDATE", "题型无效")
        if "difficulty" in submitted and (
            submitted["difficulty"] is not None
            and (type(submitted["difficulty"]) is not int or not 1 <= submitted["difficulty"] <= 5)
        ):
            raise ImportProblem("INVALID_CANDIDATE", "难度必须为 1～5 星")
        tags = {**payload.get("tags", {}), **submitted}
        exam_point_id = tags.get("exam_point_id")
        if "main_kp_code" in submitted and "exam_point_id" not in submitted:
            default = db.scalar(select(ExamPoint).where(
                ExamPoint.knowledge_point_key == submitted["main_kp_code"], ExamPoint.is_default))
            exam_point_id = str(default.id) if default else None
        if exam_point_id:
            try:
                exam_point = db.get(ExamPoint, uuid.UUID(str(exam_point_id)))
            except (ValueError, TypeError, AttributeError) as exc:
                raise ImportProblem("TAG_OUT_OF_SCOPE", "主属考点无效") from exc
            if exam_point is None:
                raise ImportProblem("TAG_OUT_OF_SCOPE", "主属考点已不存在，请重新选择")
            kp_code = exam_point.knowledge_point_key
        else:
            kp_code = tags.get("main_kp_code") if "exam_point_id" not in submitted else None
        if kp_code is not None and not isinstance(kp_code, str):
            raise ImportProblem("INVALID_CANDIDATE", "主属知识点编码无效")
        if kp_code:
            try:
                kp = formal_kp(kp_code)
            except ValueError as exc:
                raise ImportProblem("TAG_OUT_OF_SCOPE", "知识点不在正式目录内") from exc
            if not kp.get("core_competencies"):
                raise ImportProblem("TAG_OUT_OF_SCOPE", "知识点尚未开放入库")
            literacies = kp["core_competencies"]
            if not literacies or any(name not in formal_literacy_dimensions() for name in literacies):
                raise ImportProblem("TAG_CONFLICT", "知识点素养映射不完整")
            tags.update({"exam_point_id": str(exam_point.id) if exam_point_id else None,
                         "main_kp_code": kp_code, "grade": kp["grade"], "chapter_code": kp["chapter_code"],
                         "section": kp["section"], "core_literacies": literacies})
        else:
            tags.update({"exam_point_id": None, "main_kp_code": None,
                         "grade": None, "chapter_code": None, "section": None,
                         "core_literacies": []})
        payload["tags"] = tags
    payload.update({key: value for key, value in changes.items() if key not in {"tags", "teacher_answer_text"}})
    if "content" in changes:
        payload.pop("figure_text_confirmation", None)
    if "teacher_answer_text" in changes:
        answers = list(payload.get("answers") or [])
        version = {"answer_id": "teacher-" + str(uuid.uuid4()), "answer_source": "teacher_entered",
                   "text": changes["teacher_answer_text"].strip(), "evidence": [],
                   "teacher_confirmed": False}
        payload["answers"] = [*answers, version]
        payload["selected_answer_id"] = version["answer_id"]
    payload["teacher_decision"] = "pending"
    payload["commit_intent"] = None
    if "content" in changes and payload.get("answers"):
        payload["answer_match_status"] = "uncertain"
        warnings = list(payload.get("warnings") or [])
        warning = "题目已修改，请重新核对答案是否仍适用"
        if warning not in warnings:
            warnings.append(warning)
        payload["warnings"] = warnings
    # Model metadata, source evidence, batch identity and fake marker are immutable here.
    answers = payload.get("answers", [])
    if not isinstance(answers, list) or any(not isinstance(answer, dict) for answer in answers):
        raise ImportProblem("INVALID_CANDIDATE", "答案版本结构无效")
    if payload.get("selected_answer_id") is not None and payload["selected_answer_id"] not in {
        answer.get("answer_id") for answer in answers
    }:
        raise ImportProblem("INVALID_CANDIDATE", "所选答案版本不存在")
    item.revision += 1
    payload["revision"] = item.revision
    if payload.get("label_suggestion"):
        suggestion = dict(payload["label_suggestion"])
        suggestion["revision"] = item.revision
        if "tags" in changes:
            suggestion["teacher_overrides"] = sorted(set(suggestion.get("teacher_overrides") or []) |
                                                     set(changes["tags"]))
        payload["label_suggestion"] = suggestion
    item.payload = payload
    return item


def purge_expired_import_files(db: Session, *, now: datetime | None = None) -> int:
    current = now or datetime.now(timezone.utc)
    # Serialize the directory scan with uploads, which create their folder before
    # committing the batch row. Otherwise an in-flight upload could look orphaned.
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": 0x51494D504F5254})
    rows = list(db.scalars(select(QuestionImportBatch).where(
        QuestionImportBatch.files_purged_at.is_(None),
        QuestionImportBatch.expires_at <= current,
    ).with_for_update(skip_locked=True)))
    for batch in rows:
        _purge_files(db, batch, now=current)
        if batch.status not in FINISHED:
            batch.status = "failed"
            batch.stage = "expired"
            batch.error_code = "FILE_EXPIRED"
            batch.error_message = "临时文件已过期，请重新上传"
            batch.worker_token = None
            batch.lease_until = None
    root = get_settings().question_import_dir.resolve()
    if root.is_dir():
        retained = set(db.scalars(select(QuestionImportBatch.id).where(
            QuestionImportBatch.files_purged_at.is_(None))))
        for folder in root.iterdir():
            if not folder.is_dir():
                continue
            try:
                batch_id = uuid.UUID(folder.name)
            except ValueError:
                continue
            if batch_id not in retained:
                try:
                    _schedule_batch_folder_cleanup(db, batch_id)
                except ImportProblem:
                    logger.warning("Import batch folder %s is unsafe to clean automatically", folder)
    return len(rows)
