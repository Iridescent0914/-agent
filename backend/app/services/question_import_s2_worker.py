"""Explicitly started, resumable S2 extraction worker."""

from __future__ import annotations

import json
import hashlib
import copy
import logging
import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pymupdf as fitz
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models import QuestionImportBatch, QuestionImportItem
from app.services.question_import import DOCX_CONVERSION_VERSION, OWNER_SCOPE, ImportProblem, _path_for, add_candidate, get_batch, require_s2_operator_token, retry_batch
from app.services.question_import_s2 import (
    FLASH_MODEL, PROMPT_VERSION, LEGACY_PROMPT_VERSION, ModelOutput, PageUnit, QwenPdfProvider,
    COMBINED_PROMPT_VERSION, LEGACY_COMBINED_PROMPT_VERSION, CombinedModelOutput,
    candidate_from_question, candidate_key,
    decode_qwen_response, estimate_cost, overlap_candidate_is_duplicate,
    pdf_page_roles, pdf_unit_bytes, plan_units, prepare_pdf,
    resolved_overlap_subquestions,
)
from app.services.question_import_s3_images import _render, extract_images, question_figure_assets

logger = logging.getLogger(__name__)
FIGURE_VERSION = "s2-figure-coverage-v1"


def _account_saved_inflight_unit(s2: dict, batch_id: uuid.UUID, file_id: str, unit: dict) -> bool:
    artifact = _result_path(batch_id, file_id, _artifact_slot(unit))
    try:
        contents = artifact.read_bytes()
        saved = json.loads(contents)
        source = saved.get("raw_response") or saved.get("meta")
        if not isinstance(source, dict):
            return False
        usage = source.get("usage") or {}
        response_key = str(source.get("id") or source.get("response_id") or
                           hashlib.sha256(contents).hexdigest())
    except (OSError, ValueError, TypeError, AttributeError):
        return False
    accounted = list(s2.get("accounted_response_keys") or [])
    if response_key in accounted:
        return True
    accounted.append(response_key)
    s2["accounted_response_keys"] = accounted
    s2["calls"] = int(s2.get("calls") or 0) + 1
    cost = estimate_cost(usage, pdf_pages=unit["last_page"] - unit["first_page"] + 1)
    if cost is None:
        s2["cost_unknown"] = True
    else:
        s2["estimated_cny"] = round(float(s2.get("estimated_cny") or 0) + cost, 6)
    return True


def reconcile_completed_unit_costs(s2: dict) -> dict:
    """Repair a paused batch only when every paid response is a completed page unit.

    The provider sometimes omits PDF tool usage despite returning token usage.
    The submitted page count is a conservative fallback for budget gating.
    """
    if not s2.get("cost_unknown") or s2.get("failed_unit") or s2.get("accounted_response_keys"):
        return s2
    units = s2.get("units") or []
    paid_units = [unit for unit in units if unit.get("status") == "completed"
                  and not unit.get("skipped_by_teacher")]
    if int(s2.get("calls") or 0) != len(paid_units):
        return s2
    if len({unit.get("response_id") for unit in paid_units}) != len(paid_units):
        return s2
    total = 0.0
    repairs = []
    for unit in paid_units:
        if not unit.get("response_id") or not unit.get("usage"):
            return s2
        pages = int(unit["last_page"]) - int(unit["first_page"]) + 1
        cost = estimate_cost(unit["usage"], pdf_pages=pages)
        if cost is None:
            return s2
        if unit.get("estimated_cny") is None:
            repairs.append((unit, cost))
        total += float(unit["estimated_cny"] if unit.get("estimated_cny") is not None else cost)
    if not repairs:
        return s2
    for unit, cost in repairs:
        unit["estimated_cny"] = cost
        unit["cost_estimate_basis"] = "submitted_pdf_pages"
    s2["estimated_cny"] = round(total, 6)
    s2["cost_unknown"] = False
    return s2


def start_s2(db: Session, batch_id: uuid.UUID, *, budget_cny: float, operator_token: str | None = None) -> QuestionImportBatch:
    settings = get_settings()
    if settings.question_import_s2_model != FLASH_MODEL:
        raise ImportProblem("S2_MODEL_NOT_SUPPORTED", "题目识别当前仅支持 Flash 模型", 409)
    if not settings.question_import_s2_enabled or not settings.question_import_s2_api_key or not settings.question_import_s2_base_url.startswith("https://"):
        raise ImportProblem("S2_NOT_CONFIGURED", "题目识别模型尚未在服务端配置", 409)
    require_s2_operator_token(operator_token)
    if not 0 < budget_cny <= settings.question_import_s2_max_budget_cny:
        raise ImportProblem("INVALID_S2_BUDGET", "本批预算超出服务端允许范围")
    batch = db.scalar(select(QuestionImportBatch).where(
        QuestionImportBatch.id == batch_id, QuestionImportBatch.owner_scope == OWNER_SCOPE,
    ).with_for_update())
    if batch is None:
        raise ImportProblem("NOT_FOUND", "导入批次不存在", 404)
    if batch.files_purged_at is not None or batch.expires_at <= datetime.now(timezone.utc):
        raise ImportProblem("FILE_EXPIRED", "临时文件已过期，请重新上传", 409)
    if batch.stage not in {"awaiting_s2", "s2_budget_paused"} or batch.status not in {"uploaded", "paused"}:
        raise ImportProblem("COMMIT_CONFLICT", "当前批次不能启动题目识别", 409)
    if not any(item["role"] == "questions" for item in batch.files):
        raise ImportProblem("INVALID_FILE", "批次缺少题目文件")
    checkpoint = dict(batch.checkpoint or {})
    s2 = reconcile_completed_unit_costs(copy.deepcopy(checkpoint.get("s2") or {}))
    if not s2:
        s2["figure_version"] = FIGURE_VERSION
    question_file = next(item for item in batch.files if item["role"] == "questions")
    if (question_file["media_type"] == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            and s2.get("units") and s2.get("conversion_version") != DOCX_CONVERSION_VERSION):
        raise ImportProblem("S2_CONFIG_CHANGED", "DOCX 转换器已修复公式处理，请重新上传并重新识别题目", 409)
    if budget_cny <= float(s2.get("estimated_cny") or 0):
        raise ImportProblem("INVALID_S2_BUDGET", "新预算必须高于已估算费用")
    if s2.get("cost_unknown"):
        s2.setdefault("unknown_cost_retries", []).append({"at": datetime.now(timezone.utc).isoformat(),
                                                         "prior_error_code": batch.error_code})
        s2["cost_unknown"] = False
    s2["budget_cny"] = budget_cny
    s2["auto_global_dedupe"] = True
    s2["auto_answer_matching"] = True
    if s2.get("model") and s2["model"] != settings.question_import_s2_model:
        raise ImportProblem("S2_CONFIG_CHANGED", "模型配置已变化，请新建批次", 409)
    s2["model"] = settings.question_import_s2_model
    # Keep the batch's recorded contract when resuming paid work.
    s2["prompt_version"] = s2.get("prompt_version") or (
        COMBINED_PROMPT_VERSION if batch.source_mode == "combined" else PROMPT_VERSION
    )
    if question_file["media_type"] == "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
        s2["conversion_version"] = DOCX_CONVERSION_VERSION
    prices = {
        "pdf_page_cny": settings.question_import_s2_pdf_page_price_cny,
        "input_million_cny": settings.question_import_s2_input_million_price_cny,
        "output_million_cny": settings.question_import_s2_output_million_price_cny,
    }
    if s2.get("price_snapshot") and s2["price_snapshot"] != prices:
        raise ImportProblem("S2_CONFIG_CHANGED", "计费单价配置已变化，请新建批次", 409)
    s2["price_snapshot"] = prices
    s2.setdefault("units", [])
    s2.setdefault("estimated_cny", 0.0)
    s2.setdefault("calls", 0)
    checkpoint["s2"] = s2
    batch.checkpoint = checkpoint
    batch.status = "uploaded"
    batch.stage = "s2_queued"
    batch.error_code = batch.error_message = None
    return batch


def claim_s2(db: Session, *, now: datetime | None = None) -> tuple[uuid.UUID, uuid.UUID] | None:
    from app.services.account_tasks import active_owner
    from app.services.question_import_control import automation_runnable
    settings = get_settings()
    current = now or datetime.now(timezone.utc)
    row = db.scalar(select(QuestionImportBatch).where(
        active_owner(QuestionImportBatch.teacher_id),
        automation_runnable(),
        QuestionImportBatch.owner_scope == OWNER_SCOPE,
        QuestionImportBatch.files_purged_at.is_(None),
        QuestionImportBatch.expires_at > current,
        or_(
            (QuestionImportBatch.status == "uploaded") & (QuestionImportBatch.stage == "s2_queued"),
            (QuestionImportBatch.status == "parsing") & (QuestionImportBatch.stage == "s2_processing")
            & (QuestionImportBatch.lease_until < current),
        ),
    ).order_by(QuestionImportBatch.created_at, QuestionImportBatch.id).limit(1).with_for_update(skip_locked=True))
    if row is None:
        return None
    if row.stage == "s2_processing":
        checkpoint = dict(row.checkpoint or {})
        s2 = copy.deepcopy(checkpoint.get("s2") or {})
        units = s2.get("units") or []
        file_id = s2.get("source_file_id")
        for index in s2.get("inflight_units") or []:
            if index < len(units) and units[index]["status"] != "completed":
                if file_id:
                    _account_saved_inflight_unit(s2, row.id, file_id, units[index])
        checkpoint["s2"] = s2
        row.checkpoint = checkpoint
    if row.stage == "s2_processing":
        row.status = "failed"
        row.stage = "s2_failed"
        row.error_code = "WORKER_TIMEOUT"
        row.error_message = "题目识别任务中断；已完成页段已保留，请点击重试"
        row.worker_token = None
        row.lease_until = None
        return None
    token = uuid.uuid4()
    row.status = "parsing"
    row.stage = "s2_processing"
    row.worker_token = token
    row.heartbeat_at = current
    row.lease_until = current + timedelta(seconds=max(settings.question_import_lease_seconds,
                                                        int(settings.question_import_s2_timeout_seconds) + 120))
    row.attempt_count += 1
    db.flush()
    return row.id, token


def _locked_batch(db: Session, batch_id: uuid.UUID, token: uuid.UUID) -> QuestionImportBatch | None:
    return db.scalar(select(QuestionImportBatch).where(
        QuestionImportBatch.id == batch_id,
        QuestionImportBatch.worker_token == token,
        QuestionImportBatch.status == "parsing",
        QuestionImportBatch.stage == "s2_processing",
    ).with_for_update())


def _checkpoint_update(db: Session, batch_id: uuid.UUID, token: uuid.UUID, s2: dict) -> bool:
    row = _locked_batch(db, batch_id, token)
    if row is None:
        return False
    checkpoint = dict(row.checkpoint or {})
    checkpoint["s2"] = s2
    row.checkpoint = checkpoint
    now = datetime.now(timezone.utc)
    row.heartbeat_at = now
    row.lease_until = now + timedelta(seconds=max(get_settings().question_import_lease_seconds,
                                                 int(get_settings().question_import_s2_timeout_seconds) + 120))
    db.commit()
    return True


def _result_path(batch_id: uuid.UUID, file_id: str, artifact_slot: int | str):
    return _path_for(batch_id, uuid.UUID(file_id)).with_name(file_id.replace("-", "") + f".unit{artifact_slot}.json")


def _artifact_slot(unit: dict) -> int | str:
    return unit.get("artifact_slot", unit["index"])


def _saved_incomplete_reply(batch_id: uuid.UUID, file_id: str, state: dict,
                            *, include_answers: bool, prompt_version: str | None = None
                            ) -> tuple[ModelOutput | CombinedModelOutput, dict] | None:
    """Read a captured incomplete reply without making another model request."""
    artifact = _result_path(batch_id, file_id, _artifact_slot(state))
    try:
        saved = json.loads(artifact.read_text(encoding="utf-8"))
        output, meta = decode_qwen_response(
            saved["raw_response"], page_count=state["last_page"] - state["first_page"] + 1,
            elapsed=saved["elapsed_seconds"], model=get_settings().question_import_s2_model,
            include_answers=include_answers, allow_incomplete=True,
            prompt_version=prompt_version)
    except (OSError, KeyError, TypeError, ValueError, ImportProblem):
        return None
    return (output, meta) if not output.complete else None


def _reviewable_incomplete_reply(batch_id: uuid.UUID, file_id: str, state: dict,
                                 *, include_answers: bool, prompt_version: str | None = None
                                 ) -> tuple[ModelOutput | CombinedModelOutput, dict] | None:
    reply = _saved_incomplete_reply(batch_id, file_id, state, include_answers=include_answers,
                                    prompt_version=prompt_version)
    if reply is None:
        return None
    output, _ = reply
    core_pages = state["core_last_page"] - state["first_page"] + 1
    if not output.unresolved_fragments or not any(
            question.page_start <= core_pages for question in output.questions):
        return None
    return reply


def _covered_overlap_reply(batch_id: uuid.UUID, file_id: str, state: dict,
                           db: Session, *, include_answers: bool, prompt_version: str | None = None
                           ) -> tuple[ModelOutput | CombinedModelOutput, dict, list[dict]] | None:
    """Decode a saved reply only if earlier candidates cover all incomplete fragments."""
    reply = _saved_incomplete_reply(batch_id, file_id, state, include_answers=include_answers,
                                    prompt_version=prompt_version)
    if reply is None:
        return None
    output, meta = reply
    previous = [item.payload for item in db.scalars(select(QuestionImportItem).where(
        QuestionImportItem.batch_id == batch_id))]
    resolved = resolved_overlap_subquestions(
        output, boundary_page=state["first_page"], source_file_id=file_id, previous=previous)
    return (output, meta, resolved) if resolved is not None else None


def _recover_covered_overlap_response(s2: dict, batch_id: uuid.UUID, file_id: str,
                                      db: Session, *, include_answers: bool) -> bool:
    """Reuse a captured incomplete reply only when prior candidates cover every orphan."""
    failed = s2.get("failed_unit") or {}
    if failed.get("code") != "INCOMPLETE_MODEL_OUTPUT" or failed.get("recovery_applied"):
        return False
    index = failed.get("index")
    units = s2.get("units") or []
    if not isinstance(index, int) or not 0 < index < len(units):
        return False
    unit = units[index]
    if unit.get("status") != "pending" or any(row.get("status") != "completed" for row in units[:index]):
        return False
    reply = _covered_overlap_reply(batch_id, file_id, unit, db, include_answers=include_answers,
                                   prompt_version=s2.get("prompt_version"))
    if reply is None:
        return False
    _, _, resolved = reply
    failed["covered_overlap"] = True
    failed["recovery_applied"] = True
    s2["inflight_units"] = []
    s2.setdefault("recovery_history", []).append({
        "action": "reuse_covered_overlap_response", "failed_index": index,
        "first_page": unit["first_page"], "last_page": unit["last_page"],
        "resolved_fragments": len(resolved)})
    return True


def _recover_reviewable_incomplete_response(s2: dict, batch_id: uuid.UUID, file_id: str,
                                            *, include_answers: bool) -> bool:
    """On retry, keep valid questions and expose the remaining fragments for review."""
    failed = s2.get("failed_unit") or {}
    index = failed.get("index")
    units = s2.get("units") or []
    if (failed.get("code") != "INCOMPLETE_MODEL_OUTPUT" or failed.get("recovery_applied")
            or not isinstance(index, int) or not 0 <= index < len(units)
            or units[index].get("status") != "pending"
            or any(row.get("status") != "completed" for row in units[:index])):
        return False
    unit = units[index]
    if _reviewable_incomplete_reply(batch_id, file_id, unit, include_answers=include_answers,
                                    prompt_version=s2.get("prompt_version")) is None:
        return False
    failed["allow_partial_review"] = True
    failed["recovery_applied"] = True
    s2["inflight_units"] = []
    s2.setdefault("recovery_history", []).append({
        "action": "reuse_incomplete_response_for_review", "failed_index": index,
        "first_page": unit["first_page"], "last_page": unit["last_page"]})
    return True


def _adapt_incomplete_unit(s2: dict, batch_id: uuid.UUID, file_id: str) -> bool:
    """On an explicit retry, shrink a failed unit or retry its single core page."""
    failed = s2.get("failed_unit") or {}
    code = failed.get("code")
    shrink = code in {"INCOMPLETE_MODEL_OUTPUT", "MODEL_OUTPUT_TRUNCATED",
                      "MODEL_INPUT_TOO_LARGE", "MODEL_RESPONSE_TIMEOUT"}
    if not shrink or failed.get("recovery_applied"):
        return False
    units = s2["units"]
    for row in units:
        row.setdefault("artifact_slot", row["index"])
    index = failed.get("index")
    if not isinstance(index, int) or not 0 <= index < len(units):
        raise ImportProblem("S2_CONFIG_CHANGED", "失败页段检查点无效，请联系管理员")
    unit = units[index]
    if unit["status"] != "pending" or any(row["status"] != "pending" for row in units[index + 1:]):
        raise ImportProblem("S2_CONFIG_CHANGED", "失败页段状态不一致，请联系管理员")
    page_count = int(s2["page_count"])
    core_count = unit["core_last_page"] - unit["core_first_page"] + 1
    if core_count > 1:
        midpoint = unit["core_first_page"] + (core_count - 1) // 2
        context = 1 if code in {"INCOMPLETE_MODEL_OUTPUT", "MODEL_RESPONSE_TIMEOUT"} else 0
        first = {**unit, "core_last_page": midpoint,
                 "last_page": min(page_count, midpoint + context)}
        second_slot = f"{_artifact_slot(unit)}-split-{len(s2.get('recovery_history') or []) + 1}"
        second = {**unit, "index": index + 1, "artifact_slot": second_slot,
                  "first_page": midpoint + 1, "core_first_page": midpoint + 1,
                  "last_page": min(page_count, unit["core_last_page"] + context)}
        units[index:index + 1] = [first, second]
        for position in range(index + 2, len(units)):
            units[position]["index"] = position
        action = "split_core"
    elif code == "INCOMPLETE_MODEL_OUTPUT" and unit["last_page"] > unit["core_last_page"] + 1:
        # A cross-page question may need the following page. Legacy units can
        # contain several context pages; keep only the nearest one on retry.
        unit["last_page"] = unit["core_last_page"] + 1
        action = "trim_context"
    elif code in {"MODEL_OUTPUT_TRUNCATED", "MODEL_INPUT_TOO_LARGE", "MODEL_RESPONSE_TIMEOUT"} and unit["last_page"] > unit["core_last_page"]:
        unit["last_page"] = unit["core_last_page"]
        action = "remove_context"
    elif code == "MODEL_RESPONSE_TIMEOUT":
        return False
    else:
        # A retry was requested. A captured invalid or incomplete reply is
        # archived by _extract_unit before the new model call.
        action = "retry_single_page"
    s2.setdefault("recovery_history", []).append({"failed_index": index,
                                                     "first_page": unit["first_page"],
                                                     "core_last_page": unit["core_last_page"],
                                                     "action": action})
    # The failed worker has stopped; old in-flight indexes no longer match split units.
    s2["inflight_units"] = []
    failed["recovery_applied"] = True
    return True


def skip_incomplete_s2_page(db: Session, batch_id: uuid.UUID, *, page: int,
                            operator_token: str | None = None) -> QuestionImportBatch:
    """Record a reviewed one-page S2 gap and continue with later pending units."""
    batch = db.scalar(select(QuestionImportBatch).where(
        QuestionImportBatch.id == batch_id, QuestionImportBatch.owner_scope == OWNER_SCOPE,
    ).with_for_update())
    if batch is None:
        raise ImportProblem("NOT_FOUND", "导入批次不存在", 404)
    if (batch.status != "failed" or batch.stage != "s2_failed"
            or batch.error_code not in {"INCOMPLETE_MODEL_OUTPUT", "S2_REVIEW_REQUIRED"}):
        raise ImportProblem("S2_SKIP_NOT_ALLOWED", "当前批次没有可跳过的单页识别失败", 409)
    checkpoint = dict(batch.checkpoint or {})
    s2 = dict(checkpoint.get("s2") or {})
    failed = s2.get("failed_unit") or {}
    units = list(s2.get("units") or [])
    index = failed.get("index")
    if (failed.get("code") != "INCOMPLETE_MODEL_OUTPUT"
            or not isinstance(index, int) or not 0 <= index < len(units)
            or units[index].get("index") != index):
        raise ImportProblem("S2_SKIP_NOT_ALLOWED", "失败页段记录不符合跳过条件", 409)
    unit = units[index]
    if (unit.get("status") != "pending" or unit.get("core_first_page") != page
            or unit.get("core_last_page") != page
            or any(row.get("status") != "completed" for row in units[:index])
            or any(row.get("status") != "pending" for row in units[index + 1:])):
        raise ImportProblem("S2_SKIP_NOT_ALLOWED", "仅能跳过当前失败的单页主体，请刷新后重试", 409)

    skip_error_message = batch.error_message
    # The queued worker will process remaining units; the skipped page stays visible for review.
    batch = retry_batch(db, batch_id, operator_token=operator_token)
    units[index] = {**unit, "status": "completed", "candidate_count": 0,
                    "skipped_by_teacher": True, "skipped_at": datetime.now(timezone.utc).isoformat(),
                    "skip_error_message": skip_error_message,
                    "unresolved_fragments": [],
                    "source_answers": []}
    s2["units"] = units
    s2.setdefault("recovery_history", []).append({"failed_index": index, "first_page": page,
                                                   "core_last_page": page, "action": "teacher_skip"})
    s2.pop("failed_unit", None)
    checkpoint["s2"] = s2
    batch.checkpoint = checkpoint
    return batch


def _extract_unit(batch_id: uuid.UUID, file_id: str, pdf, unit: PageUnit,
                  *, retry_invalid: bool = False,
                  allow_incomplete: bool = False,
                  include_answers: bool = False,
                  document_page_roles: list[str] | None = None,
                  embedded_images: list[dict] | None = None,
                  artifact_slot: int | str | None = None,
                  prompt_version: str | None = None) -> tuple[ModelOutput | CombinedModelOutput, dict]:
    artifact = _result_path(batch_id, file_id, unit.index if artifact_slot is None else artifact_slot)
    if artifact.is_file():
        data = json.loads(artifact.read_text(encoding="utf-8"))
        if "output" in data:
            output_model = CombinedModelOutput if include_answers else ModelOutput
            return output_model.model_validate(data["output"]), data["meta"]
        try:
            return decode_qwen_response(data["raw_response"], page_count=unit.page_count,
                                        elapsed=data["elapsed_seconds"], model=get_settings().question_import_s2_model,
                                        include_answers=include_answers,
                                         allow_incomplete=allow_incomplete,
                                         prompt_version=prompt_version)
        except ImportProblem:
            if not retry_invalid:
                raise
            prior = artifact.with_name(artifact.name + ".prior.json")
            suffix = 2
            while prior.exists():
                prior = artifact.with_name(artifact.name + f".prior{suffix}.json")
                suffix += 1
            prior.write_bytes(artifact.read_bytes())
    provider = QwenPdfProvider()

    def save_artifact(data: dict) -> None:
        temp = artifact.with_name(artifact.name + ".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(temp, artifact)

    def capture_response(body: dict, elapsed: float) -> None:
        save_artifact({"raw_response": body, "elapsed_seconds": elapsed})

    kwargs = {"page_count": unit.page_count,
              "core_page_count": unit.core_last_page - unit.first_page + 1,
              "capture_response": capture_response,
              "prompt_version": prompt_version}
    if include_answers:
        kwargs["include_answers"] = True
        if document_page_roles:
            kwargs["page_roles"] = document_page_roles[unit.first_page - 1:unit.last_page]
    pdf_data = pdf_unit_bytes(pdf, unit)
    if embedded_images is not None:
        with fitz.open(stream=pdf_data, filetype="pdf") as document:
            kwargs["page_previews"] = [_render(page, page.rect, scale=1.5)[0] for page in document]
        kwargs["embedded_images"] = embedded_images
    output, meta, _ = provider.extract(pdf_data, **kwargs)
    save_artifact({"output": output.model_dump(mode="json"), "meta": meta})
    return output, meta


def _run_page_unit(batch_id: uuid.UUID, file_id: str, pdf, unit: PageUnit,
                   state: dict, *, include_answers: bool, document_page_roles: list[str],
                    embedded_inventory: dict, failed_unit: dict,
                    prompt_version: str | None = None) -> tuple[ModelOutput | CombinedModelOutput, dict]:
    unit_images = [{"asset_id": asset["asset_id"],
                    "page": asset["page"] - unit.first_page + 1,
                    "bbox": [round(value * 999) for value in asset["bbox"]]}
                   for asset in embedded_inventory["assets"]
                   if asset["kind"] == "embedded" and unit.first_page <= asset["page"] <= unit.last_page]
    return _extract_unit(
        batch_id, file_id, pdf, unit,
        retry_invalid=failed_unit.get("index") == unit.index and failed_unit.get("code") in {
            "INVALID_MODEL_OUTPUT", "INVALID_MODEL_PAGE", "INCOMPLETE_MODEL_OUTPUT",
            "MODEL_OUTPUT_TRUNCATED", "MODEL_INPUT_TOO_LARGE", "MODEL_RESPONSE_TIMEOUT"},
        allow_incomplete=failed_unit.get("index") == unit.index and (
            failed_unit.get("covered_overlap") is True or failed_unit.get("allow_partial_review") is True),
        include_answers=include_answers, document_page_roles=document_page_roles,
        embedded_images=unit_images, artifact_slot=_artifact_slot(state),
        prompt_version=prompt_version,
    )


def _parallel_window_size(s2: dict, units: list[PageUnit]) -> int:
    settings = get_settings()
    pending = [unit for unit in units if s2["units"][unit.index]["status"] != "completed"]
    limit = min(len(pending), settings.question_import_s2_parallel_units,
                settings.question_import_s2_max_calls - int(s2.get("calls") or 0))
    available_budget = float(s2["budget_cny"]) - float(s2.get("estimated_cny") or 0)
    for count in range(limit, 1, -1):
        reserve = sum(
            unit.page_count * settings.question_import_s2_pdf_page_price_cny
            + settings.question_import_s2_max_output_tokens * settings.question_import_s2_output_million_price_cny / 1_000_000
            + 0.05 for unit in pending[:count]
        )
        if available_budget >= reserve:
            return count
    return 1


def _account_parallel_responses(batch_id: uuid.UUID, token: uuid.UUID, file_id: str,
                                window: list[PageUnit], results: dict[int, tuple | Exception]) -> dict | None:
    with SessionLocal() as db:
        row = _locked_batch(db, batch_id, token)
        if row is None:
            return None
        current = copy.deepcopy((row.checkpoint or {}).get("s2") or {})
        accounted = list(current.get("accounted_response_keys") or [])
        for unit in window:
            state = current["units"][unit.index]
            artifact = _result_path(batch_id, file_id, _artifact_slot(state))
            result = results[unit.index]
            if isinstance(result, Exception):
                try:
                    saved = json.loads(artifact.read_text(encoding="utf-8"))
                    body = saved["raw_response"]
                    usage = body.get("usage") or {}
                    response_id = body.get("id")
                except (OSError, ValueError, TypeError, KeyError):
                    continue
            else:
                _, meta = result
                usage = meta.get("usage") or {}
                response_id = meta.get("response_id")
            response_key = str(response_id or hashlib.sha256(artifact.read_bytes()).hexdigest())
            if response_key in accounted:
                continue
            accounted.append(response_key)
            current["calls"] = int(current.get("calls") or 0) + 1
            cost = estimate_cost(usage, pdf_pages=unit.page_count)
            if cost is None:
                current["cost_unknown"] = True
            else:
                current["estimated_cny"] = round(float(current.get("estimated_cny") or 0) + cost, 6)
        current["accounted_response_keys"] = accounted
        checkpoint = dict(row.checkpoint or {})
        checkpoint["s2"] = current
        row.checkpoint = checkpoint
        now = datetime.now(timezone.utc)
        row.heartbeat_at = now
        row.lease_until = now + timedelta(seconds=max(get_settings().question_import_lease_seconds,
                                                     int(get_settings().question_import_s2_timeout_seconds) + 120))
        db.commit()
        return current


def process_s2_one() -> bool:
    with SessionLocal() as db:
        claimed = claim_s2(db)
        db.commit()
    if claimed is None:
        return False
    batch_id, token = claimed
    unit: PageUnit | None = None
    try:
        with SessionLocal() as db:
            batch = get_batch(db, batch_id)
            source = next(item for item in batch.files if item["role"] == "questions")
            s2 = dict((batch.checkpoint or {}).get("s2") or {})
        if (source["media_type"] == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
                and s2.get("units") and s2.get("conversion_version") != DOCX_CONVERSION_VERSION):
            raise ImportProblem("S2_CONFIG_CHANGED", "DOCX 转换器已修复公式处理，请重新上传并重新识别题目")
        pdf, pages, warnings = prepare_pdf(batch_id, source)
        with SessionLocal() as db:
            embedded_inventory = extract_images(db, batch_id, s2_worker_token=token)
            db.commit()
        document_page_roles = pdf_page_roles(pdf) if batch.source_mode == "combined" else []
        if not s2.get("units"):
            units = plan_units(pages, pages_per_unit=get_settings().question_import_s2_pages_per_unit,
                               overlap=get_settings().question_import_s2_overlap_pages)
            s2["source_file_id"] = source["file_id"]
            s2["source_sha256"] = source["sha256"]
            s2["page_count"] = pages
            s2["conversion_warnings"] = warnings
            s2["units"] = [{**unit.__dict__, "artifact_slot": unit.index, "status": "pending"} for unit in units]
            with SessionLocal() as db:
                if not _checkpoint_update(db, batch_id, token, s2):
                    return True
        else:
            for saved_unit in s2["units"]:
                saved_unit.setdefault("artifact_slot", saved_unit["index"])
            if s2.get("source_sha256") != source["sha256"] or s2.get("page_count") != pages:
                raise ImportProblem("SOURCE_CHANGED", "源文件或转换页数与检查点不一致")
            if s2.get("model") != get_settings().question_import_s2_model:
                raise ImportProblem("S2_CONFIG_CHANGED", "模型配置已变化，请新建批次")
            prices = {"pdf_page_cny": get_settings().question_import_s2_pdf_page_price_cny,
                      "input_million_cny": get_settings().question_import_s2_input_million_price_cny,
                      "output_million_cny": get_settings().question_import_s2_output_million_price_cny}
            if s2.get("price_snapshot") != prices:
                raise ImportProblem("S2_CONFIG_CHANGED", "计费单价配置已变化，请新建批次")
            supported_versions = (
                {LEGACY_COMBINED_PROMPT_VERSION, COMBINED_PROMPT_VERSION}
                if batch.source_mode == "combined" else {LEGACY_PROMPT_VERSION, PROMPT_VERSION})
            if s2.get("prompt_version") not in supported_versions:
                raise ImportProblem("S2_CONFIG_CHANGED", "提示词版本已变化，请新建批次")
            with SessionLocal() as db:
                covered_overlap = _recover_covered_overlap_response(
                    s2, batch_id, source["file_id"], db, include_answers=batch.source_mode == "combined")
            reviewable_incomplete = not covered_overlap and _recover_reviewable_incomplete_response(
                s2, batch_id, source["file_id"], include_answers=batch.source_mode == "combined")
            adapted = (covered_overlap or reviewable_incomplete
                       or _adapt_incomplete_unit(s2, batch_id, source["file_id"]))
            if adapted:
                with SessionLocal() as db:
                    if not _checkpoint_update(db, batch_id, token, s2):
                        return True
            units = [PageUnit(**{key: row[key] for key in PageUnit.__dataclass_fields__}) for row in s2["units"]]
        pending_units = [entry for entry in units if s2["units"][entry.index]["status"] != "completed"]
        window = pending_units[:_parallel_window_size(s2, units)]
        prefetched: dict[int, tuple | Exception] = {}
        if len(window) > 1 and not s2.get("cost_unknown") and float(s2.get("estimated_cny") or 0) < float(s2["budget_cny"]):
            s2["inflight_units"] = [entry.index for entry in window]
            with SessionLocal() as db:
                if not _checkpoint_update(db, batch_id, token, s2):
                    return True
            with ThreadPoolExecutor(max_workers=len(window)) as pool:
                futures = {
                    entry.index: pool.submit(
                        _run_page_unit, batch_id, source["file_id"], pdf, entry, s2["units"][entry.index],
                        include_answers=batch.source_mode == "combined",
                        document_page_roles=document_page_roles, embedded_inventory=embedded_inventory,
                        failed_unit=s2.get("failed_unit") or {},
                         prompt_version=s2["prompt_version"],
                    ) for entry in window
                }
                for entry in window:
                    try:
                        prefetched[entry.index] = futures[entry.index].result()
                    except Exception as exc:
                        prefetched[entry.index] = exc
            accounted = _account_parallel_responses(batch_id, token, source["file_id"], window, prefetched)
            if accounted is None:
                return True
            s2 = accounted
        for unit in units:
            state = s2["units"][unit.index]
            if state["status"] == "completed":
                continue
            if window and unit.index not in {entry.index for entry in window}:
                break
            include_answers = batch.source_mode == "combined"
            failed_unit = s2.get("failed_unit") or {}
            cached_response = (_result_path(batch_id, source["file_id"], _artifact_slot(state)).is_file()
                               and (failed_unit.get("index") != unit.index
                                    or failed_unit.get("covered_overlap") is True
                                    or failed_unit.get("allow_partial_review") is True))
            if not prefetched and not cached_response and (s2.get("cost_unknown") or float(s2.get("estimated_cny") or 0) >= float(s2["budget_cny"])):
                message = ("识别任务已暂停，可点击继续识别" if s2.get("cost_unknown")
                           else "预算阈值已达到，请提高阈值后继续识别")
                _pause(batch_id, token, s2, "BUDGET_REACHED", message)
                return True
            if not prefetched and not cached_response and int(s2.get("calls") or 0) >= get_settings().question_import_s2_max_calls:
                _pause(batch_id, token, s2, "CALL_LIMIT_REACHED", "题目识别的单批调用次数达到上限")
                return True
            try:
                if prefetched:
                    result = prefetched[unit.index]
                    if isinstance(result, Exception):
                        raise result
                    output, meta = result
                else:
                    if not cached_response:
                        s2["inflight_units"] = [unit.index]
                        with SessionLocal() as db:
                            if not _checkpoint_update(db, batch_id, token, s2):
                                return True
                    output, meta = _run_page_unit(
                        batch_id, source["file_id"], pdf, unit, state,
                        include_answers=include_answers, document_page_roles=document_page_roles,
                        embedded_inventory=embedded_inventory, failed_unit=s2.get("failed_unit") or {},
                        prompt_version=s2["prompt_version"],
                    )
            except ImportProblem as exc:
                if exc.code != "INCOMPLETE_MODEL_OUTPUT":
                    raise
                # Earlier units have now committed, even when this reply arrived first.
                with SessionLocal() as db:
                    reply = _covered_overlap_reply(
                        batch_id, source["file_id"], state, db, include_answers=include_answers,
                        prompt_version=s2["prompt_version"])
                if reply is None:
                    reviewable = _reviewable_incomplete_reply(
                        batch_id, source["file_id"], state, include_answers=include_answers,
                        prompt_version=s2["prompt_version"])
                    if reviewable is None:
                        raise
                    output, meta = reviewable
                else:
                    output, meta, _ = reply
            cost = estimate_cost(meta.get("usage") or {}, pdf_pages=unit.page_count)
            with SessionLocal() as db:
                row = _locked_batch(db, batch_id, token)
                if row is None:
                    return True
                current = copy.deepcopy((row.checkpoint or {}).get("s2") or {})
                if current["units"][unit.index]["status"] == "completed":
                    continue
                existing_items = list(db.scalars(select(QuestionImportItem).where(
                    QuestionImportItem.batch_id == batch_id).with_for_update()))
                resolved_overlap = []
                remaining_fragments = list(output.unresolved_fragments)
                incomplete_review_required = False
                if not output.complete:
                    previous = [item.payload for item in existing_items]
                    remaining_fragments = []
                    for fragment in output.unresolved_fragments:
                        fragment_output = output.model_copy(update={"unresolved_fragments": [fragment]})
                        resolved = resolved_overlap_subquestions(
                            fragment_output, boundary_page=unit.first_page,
                            source_file_id=source["file_id"], previous=previous)
                        if resolved is None:
                            remaining_fragments.append(fragment)
                        else:
                            resolved_overlap.extend(resolved)
                    core_pages = unit.core_last_page - unit.first_page + 1
                    if remaining_fragments and not any(
                            question.page_start <= core_pages for question in output.questions):
                        raise ImportProblem("INCOMPLETE_MODEL_OUTPUT", "模型报告页段提取不完整，且没有可保留的主体页题目")
                    if not output.unresolved_fragments:
                        raise ImportProblem("INCOMPLETE_MODEL_OUTPUT", "模型报告页段提取不完整，且没有可定位的待核对片段")
                    incomplete_review_required = bool(remaining_fragments)
                known = {candidate_key(item.payload) for item in existing_items}
                selected = 0
                overlap_duplicates = []
                overlap_suspects = []
                ignored_overlap_questions = []
                source_answers = []
                if include_answers:
                    for answer in output.source_answers:
                        if answer.page_start > unit.core_last_page - unit.first_page + 1:
                            continue
                        source_answers.append({
                            "source_file_id": source["file_id"],
                            "original_number": answer.original_number,
                            "subquestion_number": answer.subquestion_number,
                            "text": answer.answer_text,
                            "page_start": unit.first_page + answer.page_start - 1,
                            "page_end": unit.first_page + answer.page_end - 1,
                            "uncertain_fragments": answer.uncertain_fragments,
                            "question_excerpt": answer.question_excerpt,
                            "answer_form": answer.answer_form,
                        })
                for question in output.questions:
                    if question.page_start > unit.core_last_page - unit.first_page + 1:
                        ignored_overlap_questions.append({"original_number": question.original_number,
                                                          "page_start": unit.first_page + question.page_start - 1})
                        continue
                    payload = candidate_from_question(source["file_id"], question, unit,
                                                      prompt_version=s2["prompt_version"])
                    key = candidate_key(payload)
                    if key in known:
                        overlap_duplicates.append({"original_number": payload["source"]["original_number"],
                                                   "page_start": payload["source"]["page_start"],
                                                   "reason": "exact", "discarded_payload": payload})
                        continue
                    duplicate = next((item for item in existing_items if overlap_candidate_is_duplicate(
                        item.payload, payload, boundary_page=unit.first_page)), None)
                    if duplicate is not None:
                        payload["duplicate_status"] = "suspected"
                        payload["warnings"].append("与另一候选题疑似跨页重复；须核对原页后决定")
                    if embedded_inventory is not None:
                        asset_ids, figure_issues = question_figure_assets(
                            db, batch_id, token, source["file_id"], unit.first_page, question)
                        payload["content"]["asset_ids"] = asset_ids
                        payload["warnings"] = [warning for warning in payload["warnings"]
                                               if warning != "题图尚未裁剪；请对照原页复核"]
                        if asset_ids:
                            payload["warnings"].append("题图已自动关联，须核对原页和图片完整性")
                        elif question.figure_status != "no_figure" or question.diagram_clues:
                            payload["warnings"].append("题图尚未裁剪；请对照原页复核")
                        if figure_issues:
                            payload["warnings"].extend(figure_issues)
                        payload["extraction"]["figure_status"] = question.figure_status
                        payload["extraction"]["figure_issues"] = figure_issues
                    created = add_candidate(db, row, payload)
                    existing_items.append(created)
                    if duplicate is not None:
                        overlap_suspects.append({"candidate_item_id": str(created.id),
                                                 "other_item_id": str(duplicate.id),
                                                 "reason": "overlap_variant_requires_review"})
                    known.add(key)
                    selected += 1
                unresolved = [{"page": unit.first_page + fragment.page - 1,
                               "text": fragment.text, "reason": fragment.reason}
                              for fragment in remaining_fragments
                              if not (output.complete and unit.index > 0 and fragment.page == 1
                                      and re.match(r"^\s*[（(]?[A-Da-d](?:[)）.．、:：]|\s+)", fragment.text))]
                if not include_answers and not output.questions and not unresolved:
                    unresolved = [{"page": unit.first_page, "text": "本页段没有识别出题目",
                                   "reason": "需核对原文件是否为空白或漏题"}]
                source_answer_signals = [
                    {"page": unit.first_page + signal.page - 1, "evidence": signal.evidence}
                    for signal in output.source_answer_signals
                    if signal.page <= unit.core_last_page - unit.first_page + 1
                ]
                current["units"][unit.index] = {**current["units"][unit.index], "status": "completed",
                                                  "candidate_count": selected,
                                                  "incomplete_review_required": incomplete_review_required,
                                                  "unresolved_fragments": unresolved,
                                                  "resolved_overlap_fragments": resolved_overlap,
                                                  "overlap_duplicates": overlap_duplicates,
                                                  "overlap_suspects": overlap_suspects,
                                                  "ignored_overlap_questions": ignored_overlap_questions,
                                                  "source_answers": source_answers,
                                                  "source_answer_signals": source_answer_signals,
                                                  "usage": meta.get("usage") or {},
                                                  "estimated_cny": cost,
                                                  "cost_estimate_basis": "submitted_pdf_pages" if not ((meta.get("usage") or {}).get("x_tools") or {}).get("pdf_page_parser") else "provider_pdf_pages",
                                                  "elapsed_seconds": meta["elapsed_seconds"],
                                                  "response_id": meta.get("response_id")}
                artifact = _result_path(batch_id, source["file_id"], _artifact_slot(state))
                response_key = str(meta.get("response_id") or hashlib.sha256(artifact.read_bytes()).hexdigest())
                already_accounted = response_key in (current.get("accounted_response_keys") or [])
                if not prefetched and not already_accounted:
                    current["calls"] = int(current.get("calls") or 0) + 1
                    current.setdefault("accounted_response_keys", []).append(response_key)
                    if cost is None:
                        current["cost_unknown"] = True
                    else:
                        current["estimated_cny"] = round(float(current.get("estimated_cny") or 0) + cost, 6)
                current.pop("failed_unit", None)
                current["inflight_units"] = [index for index in current.get("inflight_units") or []
                                             if index != unit.index]
                checkpoint = dict(row.checkpoint or {})
                checkpoint["s2"] = current
                row.checkpoint = checkpoint
                remaining = any(item["status"] != "completed" for item in current["units"])
                now = datetime.now(timezone.utc)
                row.heartbeat_at = now
                row.attempt_count = 0
                if remaining and unit.index == window[-1].index:
                    row.status = "uploaded"
                    row.stage = "s2_queued"
                    row.worker_token = None
                    row.lease_until = None
                elif not remaining:
                    row.status = "review_pending"
                    row.stage = "s2_completed"
                    row.worker_token = None
                    row.lease_until = None
                db.commit()
                s2 = current
                if remaining and unit.index == window[-1].index:
                    return True
        with SessionLocal() as db:
            row = _locked_batch(db, batch_id, token)
            if row is not None:
                row.status = "review_pending"
                row.stage = "s2_completed"
                row.worker_token = None
                row.lease_until = None
                db.commit()
    except Exception as exc:
        logger.exception("S2 unit processing failed for batch %s", batch_id)
        with SessionLocal() as db:
            row = _locked_batch(db, batch_id, token)
            if row is not None:
                if unit is not None:
                    checkpoint = dict(row.checkpoint or {})
                    s2 = dict(checkpoint.get("s2") or {})
                    failed_unit = {"index": unit.index, "first_page": unit.first_page,
                                   "last_page": unit.last_page,
                                   "code": exc.code if isinstance(exc, ImportProblem) else "S2_INTERNAL_ERROR"}
                    artifact = _result_path(batch_id, s2["source_file_id"],
                                            _artifact_slot(s2["units"][unit.index]))
                    try:
                        saved = json.loads(artifact.read_text(encoding="utf-8"))
                        raw_response = saved.get("raw_response")
                        if isinstance(raw_response, dict):
                            usage = raw_response.get("usage") or {}
                            cost = estimate_cost(usage, pdf_pages=unit.page_count)
                            response_key = str(raw_response.get("id") or hashlib.sha256(
                                artifact.read_bytes()).hexdigest())
                            accounted = list(s2.get("accounted_response_keys") or [])
                            if response_key not in accounted:
                                accounted.append(response_key)
                                s2["accounted_response_keys"] = accounted
                                s2["calls"] = int(s2.get("calls") or 0) + 1
                                if cost is None:
                                    s2["cost_unknown"] = True
                                else:
                                    s2["estimated_cny"] = round(float(s2.get("estimated_cny") or 0) + cost, 6)
                            failed_unit.update({"response_id": raw_response.get("id"),
                                                "usage": usage, "estimated_cny": cost})
                    except (OSError, ValueError, TypeError, KeyError):
                        pass
                    s2["failed_unit"] = failed_unit
                    checkpoint["s2"] = s2
                    row.checkpoint = checkpoint
                row.status = "failed"
                row.stage = "s2_failed"
                row.error_code = exc.code if isinstance(exc, ImportProblem) else "S2_INTERNAL_ERROR"
                message = str(exc) if isinstance(exc, ImportProblem) else "题目识别失败；请检查服务日志"
                row.error_message = (f"第 {unit.first_page}–{unit.last_page} 页：" if unit is not None else "") + message[:180]
                row.worker_token = None
                row.lease_until = None
                db.commit()
    return True


def _pause(batch_id: uuid.UUID, token: uuid.UUID, s2: dict, code: str, message: str) -> None:
    with SessionLocal() as db:
        row = _locked_batch(db, batch_id, token)
        if row is not None:
            row.status = "paused"
            row.stage = "s2_budget_paused"
            row.error_code = code
            row.error_message = message
            row.worker_token = None
            row.lease_until = None
            db.commit()

