"""Resumable, teacher-unconfirmed label suggestions for deduplicated candidates."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.services.question_import_claim import iter_locked_batches
from app.models import ExamPoint, QuestionImportBatch, QuestionImportItem
from app.services.exam_point_catalog import catalog_points, chapter_key
from app.services.knowledge_catalog import CATALOG_PATH, formal_literacy_dimensions
from app.services.question_import import OWNER_SCOPE, ImportProblem, active_candidate, require_s2_operator_token
from app.services.question_import_s2 import FLASH_MODEL
from app.services.question_import_s3_images import image_bytes


LABEL_VERSION = "s3-label-suggestions-v3-exam-points"
GROUP_SIZE = 12
MAX_GROUP_CHARACTERS = 24_000
MAX_IMAGES_PER_GROUP = 12
logger = logging.getLogger(__name__)


class LabelSuggestion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    item_id: str
    question_type: Literal["choice", "fill_blank", "calculation", "solution", "true_false", "unknown"]
    difficulty: int | None
    main_exam_point_id: str | None
    uncertainty: str | None


class LabelOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    suggestions: list[LabelSuggestion]


def _allowed_kps(db: Session) -> dict[str, dict[str, Any]]:
    literacies = set(formal_literacy_dimensions())
    return {code: {**point, "code": code, "grade": chapter["grade"],
                   "chapter_code": chapter_key(chapter), "chapter_name": chapter["name"]}
            for code, chapter, point in catalog_points()
            if point.get("core_competencies") and set(point["core_competencies"]) <= literacies}


def _allowed_exam_points(db: Session) -> dict[str, dict[str, Any]]:
    kps = _allowed_kps(db)
    return {str(exam.id): {**kps[exam.knowledge_point_key], "main_kp_code": exam.knowledge_point_key,
                           "exam_point_name": exam.name, "is_default": exam.is_default}
            for exam in db.scalars(select(ExamPoint).order_by(ExamPoint.sort_order, ExamPoint.created_at))
            if exam.knowledge_point_key in kps}


def _prompt_exam_point_tree(allowed: dict[str, dict]) -> list[dict[str, Any]]:
    """Share grade/chapter/section/knowledge-point names without merging distinct IDs."""
    grouped: dict[str, dict[tuple[str, str], dict[str, dict[str, dict[str, Any]]]]] = {}
    for point_id, point in allowed.items():
        grade = point["grade"]
        chapter = (point.get("chapter_code") or point["chapter_name"], point["chapter_name"])
        section = point["section"]
        kp_key = point.get("main_kp_code") or point_id
        knowledge_point = grouped.setdefault(grade, {}).setdefault(chapter, {}).setdefault(section, {}).setdefault(
            kp_key, {"knowledge_point": point["name"], "exam_points": []})
        knowledge_point["exam_points"].append([point_id, point.get("exam_point_name", point["name"])])
    return [{"grade": grade, "chapters": [
        {"chapter": chapter_name, "sections": [
            {"section": section, "knowledge_points": list(knowledge_points.values())}
            for section, knowledge_points in sections.items()]}
        for (_, chapter_name), sections in chapters.items()]}
        for grade, chapters in grouped.items()]


def _fingerprint(item: QuestionImportItem) -> str:
    content = item.payload.get("content") or {}
    material = {"question_text": content.get("question_text"), "options": content.get("options"),
                "asset_ids": content.get("asset_ids"), "subquestions":
                    (item.payload.get("extraction") or {}).get("subquestions")}
    return hashlib.sha256(json.dumps(material, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _groups(items: list[QuestionImportItem]) -> list[list[dict[str, Any]]]:
    groups: list[list[dict[str, Any]]] = []
    group: list[dict[str, Any]] = []
    size = images = 0
    for item in items:
        content = item.payload.get("content") or {}
        entry = {"item_id": str(item.id), "revision": item.revision, "fingerprint": _fingerprint(item),
                 "question_text": content.get("question_text") or "",
                 "options": content.get("options") or [],
                 "subquestions": (item.payload.get("extraction") or {}).get("subquestions") or [],
                 "asset_ids": content.get("asset_ids") or []}
        length = len(json.dumps(entry, ensure_ascii=False))
        count = len(entry["asset_ids"])
        if length > MAX_GROUP_CHARACTERS or count > MAX_IMAGES_PER_GROUP:
            raise ImportProblem("S3_LABEL_INPUT_TOO_LARGE", "单题内容或图片过多，请先人工整理", 409)
        if group and (len(group) >= GROUP_SIZE or size + length > MAX_GROUP_CHARACTERS
                      or images + count > MAX_IMAGES_PER_GROUP):
            groups.append(group)
            group, size, images = [], 0, 0
        group.append(entry)
        size += length
        images += count
    if group:
        groups.append(group)
    return groups


def _split_failed_group(state: dict[str, Any]) -> bool:
    """A teacher-triggered retry reduces a paid invalid group's size once."""
    if state.get("error_code") != "S3_LABEL_OUTPUT_INVALID":
        return False
    group = next((row for row in state.get("groups") or [] if row["status"] == "pending"), None)
    if group is None or len(group["items"]) < 2:
        return False
    middle = len(group["items"]) // 2
    next_index = max(row["index"] for row in state["groups"]) + 1
    group["status"] = "superseded"
    for offset, entries in enumerate((group["items"][:middle], group["items"][middle:])):
        state["groups"].append({"index": next_index + offset, "status": "pending", "items": entries})
    return True


def _text_cost(usage: dict[str, Any]) -> float | None:
    # Keep the budget estimate conservative; cache discounts are not assumed.
    settings = get_settings()
    try:
        prompt = int(usage["prompt_tokens"])
        completion = int(usage["completion_tokens"])
        if min(prompt, completion) < 0:
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return round((prompt * settings.question_import_s2_input_million_price_cny
                  + completion * settings.question_import_s2_output_million_price_cny) / 1_000_000, 6)


def _label_artifact(batch_id: uuid.UUID, run_id: str, index: int) -> Path:
    return get_settings().question_import_dir / str(batch_id) / f"s3-label-{run_id}-{index}.json"


def _save_label_artifact(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)


def _read_label_artifact(path: Path, group: list[dict[str, Any]], allowed: dict[str, dict]
                         ) -> tuple[list[dict], dict]:
    saved = json.loads(path.read_text(encoding="utf-8"))
    if "output" in saved:
        return validate_suggestions({"suggestions": saved["output"]}, group, allowed), saved["meta"]
    raw = saved["raw_response"]
    try:
        choice = raw["choices"][0]
        if choice["finish_reason"] != "stop":
            raise ValueError("truncated")
        value = json.loads(choice["message"]["content"])
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise ImportProblem("S3_LABEL_OUTPUT_INVALID", "标签模型响应不完整") from exc
    usage = raw.get("usage") or {}
    return validate_suggestions(value, group, allowed), {
        "usage": usage, "estimated_cny": _text_cost(usage),
        "elapsed_seconds": saved.get("elapsed_seconds"), "response_id": raw.get("id")}


def _run_label_group(batch_id: uuid.UUID, run_id: str, group: dict,
                     allowed: dict[str, dict], images: dict) -> tuple[list[dict], dict]:
    path = _label_artifact(batch_id, run_id, group["index"])
    if path.is_file():
        return _read_label_artifact(path, group["active_items"], allowed)
    provider = QwenLabelProvider()

    def capture(raw: dict, elapsed: float) -> None:
        _save_label_artifact(path, {"raw_response": raw, "elapsed_seconds": elapsed})

    provider.capture_response = capture
    try:
        suggestions, meta = provider.suggest(group["active_items"], allowed, images)
        suggestions = validate_suggestions({"suggestions": suggestions}, group["active_items"], allowed)
        if not path.is_file():
            _save_label_artifact(path, {"output": suggestions, "meta": meta})
        return suggestions, meta
    except Exception:
        raw = getattr(provider, "last_response", None)
        if isinstance(raw, dict) and not path.is_file():
            capture(raw, 0.0)
        raise


def _account_label_artifact(state: dict, batch_id: uuid.UUID, group: dict) -> None:
    if group.get("accounted"):
        return
    path = _label_artifact(batch_id, state["run_id"], group["index"])
    if not path.is_file():
        state["cost_unknown"] = True
        return
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        raw = saved.get("raw_response") or {}
        meta = saved.get("meta") or {}
        usage = raw.get("usage") or meta.get("usage") or {}
        response_id = raw.get("id") or meta.get("response_id")
    except (OSError, ValueError, TypeError, AttributeError):
        state["cost_unknown"] = True
        return
    cost = meta.get("estimated_cny") if "output" in saved else _text_cost(usage)
    group.update({"accounted": True, "usage": usage, "response_id": response_id,
                  "estimated_cny": cost})
    state["calls"] += 1
    if group["estimated_cny"] is None:
        state["cost_unknown"] = True
    else:
        state["estimated_cny"] = round(float(state["estimated_cny"]) + group["estimated_cny"], 6)


def _parallel_label_count(state: dict, pending: list[dict]) -> int:
    available = max(0, int(state.get("call_limit", 10**9)) - int(state.get("calls") or 0))
    if available <= 1:
        return available
    if len(pending) < 2 or get_settings().question_import_s3_label_parallel_groups < 2:
        return 1
    settings = get_settings()
    # Leave room for two full replies and their inputs before starting both paid requests.
    reserve_each = max(0.10, 0.05 + min(8192, settings.question_import_s2_max_output_tokens)
                       * settings.question_import_s2_output_million_price_cny / 1_000_000)
    return 2 if float(state["budget_cny"]) - float(state["estimated_cny"]) >= 2 * reserve_each else 1


def validate_suggestions(value: object, group: list[dict[str, Any]], allowed: dict[str, dict]) -> list[dict]:
    # Convert old saved/mock responses at the service boundary. The live model
    # receives the new JSON schema and is only asked for an exam point ID.
    if isinstance(value, dict) and isinstance(value.get("suggestions"), list):
        normalized = []
        for raw in value["suggestions"]:
            if isinstance(raw, dict) and "main_exam_point_id" not in raw and "main_kp_code" in raw:
                old_code = raw.get("main_kp_code")
                point_id = (None if old_code is None else old_code if old_code in allowed else
                            next((key for key, point in allowed.items()
                                  if point.get("main_kp_code") == old_code and point.get("is_default")), old_code))
                raw = {key: item for key, item in raw.items()
                       if key not in {"main_kp_code", "alternative_kp_codes"}}
                raw["main_exam_point_id"] = point_id
            elif isinstance(raw, dict) and "main_exam_point_id" in raw:
                raw = {key: item for key, item in raw.items()
                       if key not in {"main_kp_code", "alternative_kp_codes"}}
            normalized.append(raw)
        value = {**value, "suggestions": normalized}
    try:
        output = LabelOutput.model_validate(value)
    except ValidationError as exc:
        raise ImportProblem("S3_LABEL_OUTPUT_INVALID", "标签模型响应结构无效") from exc
    expected = {entry["item_id"] for entry in group}
    actual = [row.item_id for row in output.suggestions]
    if len(actual) != len(expected) or set(actual) != expected:
        raise ImportProblem("S3_LABEL_OUTPUT_INVALID", "标签模型未逐题返回或引用了错误候选")
    for row in output.suggestions:
        if (row.main_exam_point_id is not None and row.main_exam_point_id not in allowed
                or row.difficulty is not None and not 1 <= row.difficulty <= 5
                or row.main_exam_point_id is None and not row.uncertainty):
            raise ImportProblem("S3_LABEL_OUTPUT_INVALID", "标签模型给出非法或不完整的考点建议")
    return [{**row.model_dump(mode="json"),
             "main_kp_code": (allowed[row.main_exam_point_id].get("main_kp_code", row.main_exam_point_id)
                              if row.main_exam_point_id else None)} for row in output.suggestions]


class QwenLabelProvider:
    def __init__(self, *, transport: httpx.BaseTransport | None = None):
        self.settings = get_settings()
        self.transport = transport
        self.last_response: dict[str, Any] | None = None

    def suggest(self, group: list[dict[str, Any]], allowed: dict[str, dict],
                images: dict[str, list[tuple[str, bytes]]]) -> tuple[list[dict], dict]:
        catalog = _prompt_exam_point_tree(allowed)
        questions = [{key: value for key, value in entry.items()
                      if key in {"item_id", "question_text", "options", "subquestions", "asset_ids"}}
                     for entry in group]
        prompt = (
            "你是初中数学题目标签建议员。逐题只判断题型、难度和主属考点。"
            "题型只能是 choice、fill_blank、calculation、solution、true_false 或 unknown；"
            "难度为1到5星，无法判断填null。主属考点必须从下列实时考点树中选一个 exam_point_id，"
            "同名知识点须依据年级、章、节、知识点和考点完整路径区分。"
            "若题干残缺、关键题图缺失或依据不足，main_exam_point_id 填 null，"
            "并在 uncertainty 中说明原因。不要根据文件名或题号推断。"
            "不要输出知识点、节、章、年级、核心素养或必做标记；系统按考点关系派生。"
            "图片按相邻的 item_id 和 asset_id 对应题目。"
            "实时考点树按年级、章、节、知识点、考点逐级展开；exam_points 中每项依次为"
            "[exam_point_id, exam_point_name]："
            + json.dumps(catalog, ensure_ascii=False, separators=(",", ":"))
            + f"。本次共有 {len(group)} 道题，suggestions 必须恰好返回 {len(group)} 条，"
            "以下 item_id 均须且只须出现一次："
            + json.dumps([entry["item_id"] for entry in group], ensure_ascii=False)
            + "。题目："
            + json.dumps(questions, ensure_ascii=False)
        )
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        for entry in group:
            for asset_id, png in images.get(entry["item_id"], []):
                content.append({"type": "text", "text": f"题目 {entry['item_id']} 的图片 {asset_id}"})
                content.append({"type": "image_url", "image_url": {
                    "url": "data:image/png;base64," + base64.b64encode(png).decode("ascii")}})
        body = {"model": self.settings.question_import_s2_model,
                "messages": [{"role": "user", "content": content}],
                "response_format": {"type": "json_schema", "json_schema": {
                    "name": "question_label_suggestions", "strict": True,
                    "schema": LabelOutput.model_json_schema()}},
                "include_tool_usage": True,
                "max_tokens": min(8192, self.settings.question_import_s2_max_output_tokens)}
        started = time.monotonic()
        try:
            with httpx.Client(timeout=self.settings.question_import_s2_timeout_seconds,
                              transport=self.transport) as client:
                response = client.post(self.settings.question_import_s2_base_url.rstrip("/") + "/chat/completions",
                                       headers={"Authorization": "Bearer " + self.settings.question_import_s2_api_key},
                                       json=body)
                response.raise_for_status()
                raw = response.json()
                self.last_response = raw
                capture = getattr(self, "capture_response", None)
                if capture is not None:
                    capture(raw, round(time.monotonic() - started, 3))
        except (httpx.HTTPError, ValueError) as exc:
            raise ImportProblem("MODEL_REQUEST_FAILED", "标签建议请求失败") from exc
        try:
            choice = raw["choices"][0]
            if choice["finish_reason"] != "stop":
                raise ValueError("truncated")
            value = json.loads(choice["message"]["content"])
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ImportProblem("S3_LABEL_OUTPUT_INVALID", "标签模型响应不完整") from exc
        suggestions = validate_suggestions(value, group, allowed)
        usage = raw.get("usage") or {}
        return suggestions, {"usage": usage, "estimated_cny": _text_cost(usage),
                             "elapsed_seconds": round(time.monotonic() - started, 3),
                             "response_id": raw.get("id")}


def start_labels(db: Session, batch_id: uuid.UUID, *, budget_cny: float,
                 operator_token: str | None = None, rerun: bool = False) -> QuestionImportBatch:
    require_s2_operator_token(operator_token)
    settings = get_settings()
    if (not settings.question_import_s2_enabled or not settings.question_import_s2_api_key
            or not settings.question_import_s2_base_url.startswith("https://")
            or settings.question_import_s2_model != FLASH_MODEL):
        raise ImportProblem("S3_LABEL_NOT_CONFIGURED", "标签建议模型尚未配置", 409)
    if not 0 < budget_cny <= settings.question_import_s2_max_budget_cny:
        raise ImportProblem("INVALID_S3_BUDGET", "标签建议预算超出允许范围")
    batch = db.scalar(select(QuestionImportBatch).where(
        QuestionImportBatch.id == batch_id, QuestionImportBatch.owner_scope == OWNER_SCOPE).with_for_update())
    if batch is None:
        raise ImportProblem("NOT_FOUND", "导入批次不存在", 404)
    if batch.status != "review_pending" or batch.stage != "s2_completed":
        raise ImportProblem("S3_LABEL_UNAVAILABLE", "请先完成题目识别", 409)
    s3 = (batch.checkpoint or {}).get("s3") or {}
    if (s3.get("global_dedupe") or {}).get("status") != "completed":
        raise ImportProblem("S3_DEDUPE_PENDING", "请先完成整批去重", 409)
    if (s3.get("answer_generation") or {}).get("status") in {"queued", "processing"}:
        raise ImportProblem("COMMIT_CONFLICT", "请等待答案生成任务完成后再生成标签", 409)
    if batch.source_mode == "separate" and (s3.get("separate_answers") or {}).get("status") != "completed":
        raise ImportProblem("S3_ANSWERS_PENDING", "请先完成答案文件识别和关联", 409)
    if batch.source_mode in {"combined", "separate"} and not s3.get("source_answer_reconciliation"):
        raise ImportProblem("S3_ANSWERS_PENDING", "请先完成来源答案关联", 409)
    if batch.source_mode in {"combined", "separate"}:
        matching = s3.get("answer_model_matching") or {}
        authorized = ((batch.checkpoint or {}).get("s2") or {}).get("auto_answer_matching") if batch.source_mode == "combined" else (
            (s3.get("separate_answers") or {}).get("auto_answer_matching"))
        if (authorized or matching) and matching.get("status") != "completed":
            raise ImportProblem("S3_MATCH_PENDING", "请先完成模型辅助配对或处理预算与失败状态", 409)
    if batch.catalog_snapshot_sha256 != hashlib.sha256(CATALOG_PATH.read_bytes()).hexdigest():
        raise ImportProblem("CATALOG_CHANGED", "正式标签目录已变化，请重新上传批次", 409)
    if batch.files_purged_at or batch.expires_at <= datetime.now(timezone.utc):
        raise ImportProblem("FILE_EXPIRED", "原文件和题图已过期，请重新上传", 409)
    prior = s3.get("labels") or {}
    legacy_resume = (bool(prior.get("groups")) and prior.get("version") != LABEL_VERSION
                     and prior.get("status") in {"failed", "paused"})
    if prior.get("groups") and prior.get("version") != LABEL_VERSION and not (
            rerun and prior.get("status") == "completed") and not legacy_resume:
        raise ImportProblem("S3_LABEL_MIGRATION_REQUIRED", "旧标签任务仍在运行，请等待任务结束后重试", 409)
    if rerun:
        if prior.get("status") != "completed":
            raise ImportProblem("S3_LABEL_UNAVAILABLE", "请先完成当前整批标签任务", 409)
    elif prior.get("status") in {"queued", "processing", "completed"}:
        raise ImportProblem("COMMIT_CONFLICT", "标签任务已排队、进行中或完成", 409)
    if budget_cny <= float(prior.get("estimated_cny") or 0):
        raise ImportProblem("INVALID_S3_BUDGET", "新预算须高于已记录费用")
    if not _allowed_exam_points(db):
        raise ImportProblem("TAG_OUT_OF_SCOPE", "当前没有可入库的考点", 409)
    items = [item for item in db.scalars(select(QuestionImportItem).where(
        QuestionImportItem.batch_id == batch_id).order_by(QuestionImportItem.ordinal)) if active_candidate(item)]
    from app.services.question_import_control import internally_authorized
    if internally_authorized():
        items = [item for item in items if item.payload.get("teacher_decision", "pending") == "pending"]
    if any(item.is_fake for item in items):
        raise ImportProblem("S3_LABEL_UNAVAILABLE", "模拟候选题不能调用正式标签模型", 409)
    if legacy_resume:
        pending_ids = {entry["item_id"] for group in prior["groups"]
                       if group["status"] != "completed" for entry in group["items"]}
        groups = _groups([item for item in items if str(item.id) in pending_ids])
    else:
        groups = _groups(items) if rerun or not prior.get("groups") else []
    checkpoint = dict(batch.checkpoint or {})
    s3 = dict(checkpoint.get("s3") or {})
    state = deepcopy(s3.get("labels") or {})
    if state.get("cost_unknown"):
        state.setdefault("unknown_cost_retries", []).append({
            "at": datetime.now(timezone.utc).isoformat(),
            "prior_error_code": state.get("error_code"),
            "pending_group_indices": [group["index"] for group in state.get("groups") or []
                                      if group.get("status") != "completed"],
        })
    if rerun or legacy_resume:
        if state.get("groups"):
            s3.setdefault("label_group_audit", []).append({
                "version": state.get("version"), "groups": state["groups"],
                "calls": state.get("calls"), "estimated_cny": state.get("estimated_cny"),
            })
        state.pop("skipped_item_ids", None)
        state["run_id"] = uuid.uuid4().hex
        state["overwrite_manual_tags"] = bool(rerun)
        state["groups"] = [{"index": index, "status": "pending", "items": group}
                           for index, group in enumerate(groups)]
    elif not state.get("groups"):
        state["run_id"] = uuid.uuid4().hex
        state["overwrite_manual_tags"] = False
        state["groups"] = [{"index": index, "status": "pending", "items": group}
                           for index, group in enumerate(groups)]
    else:
        state.setdefault("run_id", uuid.uuid4().hex)
        _split_failed_group(state)
    has_pending = any(row["status"] == "pending" for row in state["groups"])
    state.update({"status": "queued" if has_pending else "completed", "version": LABEL_VERSION,
                  "budget_cny": budget_cny, "model": settings.question_import_s2_model,
                  "catalog_snapshot_sha256": batch.catalog_snapshot_sha256})
    state.setdefault("calls", 0)
    state.setdefault("estimated_cny", 0.0)
    state.pop("error_code", None)
    state.pop("error_message", None)
    state.pop("cost_unknown", None)
    s3["labels"] = state
    checkpoint["s3"] = s3
    batch.checkpoint = checkpoint
    return batch


def _apply_suggestions(db: Session, batch: QuestionImportBatch, group: dict,
                       suggestions: list[dict], allowed: dict[str, dict],
                       *, overwrite_manual_tags: bool = False) -> tuple[int, list[str]]:
    rows = {str(item.id): item for item in db.scalars(select(QuestionImportItem).where(
        QuestionImportItem.batch_id == batch.id).with_for_update()) if active_candidate(item)}
    applied = 0
    skipped: list[str] = []
    by_id = {result["item_id"]: result for result in suggestions}
    current_exam_ids = set(db.scalars(select(ExamPoint.id)))
    for entry in group["items"]:
        result = by_id[entry["item_id"]]
        selected = result.get("main_exam_point_id")
        if selected and uuid.UUID(selected) not in current_exam_ids:
            skipped.append(entry["item_id"])
            continue
        item = rows.get(entry["item_id"])
        if item is None or item.revision != entry["revision"] or _fingerprint(item) != entry["fingerprint"]:
            skipped.append(entry["item_id"])
            continue
        if not overwrite_manual_tags and (item.payload.get("teacher_decision") or "pending") != "pending":
            skipped.append(entry["item_id"])
            continue
        payload = dict(item.payload)
        tags = dict(payload.get("tags") or {})
        previous = payload.get("label_suggestion") or {}
        replace_previous = bool(previous)
        overrides = set(previous.get("teacher_overrides") or [])
        if overwrite_manual_tags or ("question_type" not in overrides and (tags.get("question_type") in {None, "unknown"} or (
                replace_previous and tags.get("question_type") == previous.get("question_type")))):
            tags["question_type"] = result["question_type"]
        if overwrite_manual_tags or ("difficulty" not in overrides and (tags.get("difficulty") is None or (
                replace_previous and tags.get("difficulty") == previous.get("difficulty")))):
            tags["difficulty"] = result["difficulty"]
        if overwrite_manual_tags or ("exam_point_id" not in overrides and "main_kp_code" not in overrides and (
                not tags.get("exam_point_id") and not tags.get("main_kp_code") or
                replace_previous and tags.get("exam_point_id") == previous.get("main_exam_point_id")
                and tags.get("main_kp_code") == previous.get("main_kp_code"))):
            if result["main_exam_point_id"]:
                kp = allowed[result["main_exam_point_id"]]
                tags.update({"exam_point_id": result["main_exam_point_id"],
                             "main_kp_code": kp["main_kp_code"], "grade": kp["grade"],
                             "chapter_code": kp["chapter_code"], "section": kp["section"],
                             "core_literacies": kp["core_competencies"]})
            else:
                tags.update({"exam_point_id": None, "main_kp_code": None, "grade": None, "chapter_code": None,
                             "section": None, "core_literacies": []})
        payload["tags"] = tags
        payload["label_status"] = "needs_confirmation" if tags.get("main_kp_code") else "out_of_scope"
        if overwrite_manual_tags and payload.get("teacher_decision") == "approved":
            payload["teacher_decision"] = "pending"
        payload["label_suggestion"] = {**result, "model": get_settings().question_import_s2_model,
                                        "version": LABEL_VERSION, "revision": item.revision + 1,
                                        "fingerprint": entry["fingerprint"],
                                        "catalog_snapshot_sha256": batch.catalog_snapshot_sha256,
                                        "teacher_overrides": [] if overwrite_manual_tags else sorted(overrides),
                                        "stale": False}
        item.revision += 1
        payload["revision"] = item.revision
        item.payload = payload
        applied += 1
    return applied, skipped


def _process_parallel_labels_one() -> bool:
    with SessionLocal() as db:
        rows = iter_locked_batches(db,
            QuestionImportBatch.owner_scope == OWNER_SCOPE,
            QuestionImportBatch.status == "review_pending",
            QuestionImportBatch.stage == "s2_completed")
        batch = None
        resuming = False
        for row in rows:
            state = ((row.checkpoint or {}).get("s3") or {}).get("labels") or {}
            if state.get("status") == "queued":
                pending = [group for group in state.get("groups") or [] if group["status"] == "pending"]
                if pending:
                    batch = row
                    break
            elif state.get("status") == "processing" and state.get("inflight_indices"):
                try:
                    expired = datetime.fromisoformat(state["started_at"]) <= datetime.now(timezone.utc) - timedelta(
                        seconds=get_settings().question_import_s2_timeout_seconds + 120)
                except (KeyError, ValueError, TypeError):
                    expired = True
                if expired:
                    batch, resuming = row, True
                    break
        if batch is None:
            return False
        batch_id = batch.id
        checkpoint = dict(batch.checkpoint or {})
        s3 = dict(checkpoint.get("s3") or {})
        state = deepcopy(s3["labels"])
        state.setdefault("run_id", uuid.uuid4().hex)
        state.setdefault("cost_unknown", False)
        allowed = _allowed_exam_points(db)
        if not resuming and int(state["calls"]) >= int(state.get("call_limit", 10**9)):
            state.update({"status": "paused", "error_code": "AUTOMATION_CALL_LIMIT",
                          "error_message": "本批全流程模型调用次数已达到上限"})
            s3["labels"] = state
            batch.checkpoint = {**checkpoint, "s3": s3}
            db.commit()
            return True
        if not resuming and float(state["estimated_cny"]) >= float(state["budget_cny"]):
            state.update({"status": "paused", "error_code": "S3_LABEL_BUDGET",
                          "error_message": "标签建议预算已用完，请增加预算后继续"})
            s3["labels"] = state
            checkpoint["s3"] = s3
            batch.checkpoint = checkpoint
            db.commit()
            return True
        if resuming:
            selected = [next(group for group in state["groups"] if group["index"] == index)
                        for index in state["inflight_indices"]]
            for group in selected:
                if group.get("active_items") and _label_artifact(
                        batch_id, state["run_id"], group["index"]).is_file():
                    _account_label_artifact(state, batch_id, group)
            missing = [group for group in selected if group.get("active_items") and not
                       _label_artifact(batch_id, state["run_id"], group["index"]).is_file()]
            if missing:
                state.update({"status": "paused", "cost_unknown": True,
                              "error_code": "S3_LABEL_COST_UNKNOWN",
                              "error_message": "标签任务中断，请点击重试"})
                s3["labels"] = state
                checkpoint["s3"] = s3
                batch.checkpoint = checkpoint
                db.commit()
                return True
        else:
            pending = [group for group in state["groups"] if group["status"] == "pending"]
            selected = pending[:_parallel_label_count(state, pending)]
            active = {str(item.id): item for item in db.scalars(select(QuestionImportItem).where(
                QuestionImportItem.batch_id == batch_id).with_for_update()) if active_candidate(item)}
            for group in selected:
                group["active_items"] = [entry for entry in group["items"]
                                         if (item := active.get(entry["item_id"])) is not None
                                         and item.revision == entry["revision"]
                                         and _fingerprint(item) == entry["fingerprint"]
                                         and (state.get("overwrite_manual_tags") or
                                              (item.payload.get("teacher_decision") or "pending") == "pending")]
                chosen = {entry["item_id"] for entry in group["active_items"]}
                group["skipped_item_ids"] = [entry["item_id"] for entry in group["items"]
                                             if entry["item_id"] not in chosen]
            if batch.files_purged_at or batch.expires_at <= datetime.now(timezone.utc):
                failure = ImportProblem("FILE_EXPIRED", "原文件和题图已过期，请重新上传", 409)
            elif batch.catalog_snapshot_sha256 != hashlib.sha256(CATALOG_PATH.read_bytes()).hexdigest():
                failure = ImportProblem("CATALOG_CHANGED", "正式标签目录已变化，请重新上传批次", 409)
            else:
                failure = None
            if failure is not None:
                state.update({"status": "failed", "error_code": failure.code, "error_message": str(failure)})
                s3["labels"] = state
                checkpoint["s3"] = s3
                batch.checkpoint = checkpoint
                db.commit()
                return True
            state.update({"status": "processing", "started_at": datetime.now(timezone.utc).isoformat(),
                          "inflight_indices": [group["index"] for group in selected]})
        try:
            images = {group["index"]: {entry["item_id"]: [
                (asset_id, image_bytes(db, batch_id, uuid.UUID(asset_id))) for asset_id in entry["asset_ids"]]
                for entry in group.get("active_items") or []} for group in selected}
        except (ImportProblem, ValueError):
            state.update({"status": "failed", "error_code": "S3_LABEL_IMAGE_MISSING",
                          "error_message": "候选题图片不可用，请重新上传或核对资产"})
            s3["labels"] = state
            checkpoint["s3"] = s3
            batch.checkpoint = checkpoint
            db.commit()
            return True
        s3["labels"] = state
        checkpoint["s3"] = s3
        batch.checkpoint = checkpoint
        db.commit()

    results: dict[int, tuple[list[dict], dict] | Exception] = {}
    active_groups = [group for group in selected if group.get("active_items")]
    with ThreadPoolExecutor(max_workers=min(2, len(active_groups)) or 1) as pool:
        futures = {group["index"]: pool.submit(_run_label_group, batch_id, state["run_id"], group,
                                               allowed, images[group["index"]]) for group in active_groups}
        for group in active_groups:
            try:
                results[group["index"]] = futures[group["index"]].result()
            except Exception as exc:
                results[group["index"]] = exc

    with SessionLocal() as db:
        batch = db.scalar(select(QuestionImportBatch).where(QuestionImportBatch.id == batch_id).with_for_update())
        if batch is None or batch.status != "review_pending" or batch.stage != "s2_completed":
            return True
        checkpoint = dict(batch.checkpoint or {})
        s3 = dict(checkpoint.get("s3") or {})
        state = deepcopy(s3["labels"])
        by_index = {group["index"]: group for group in state["groups"]}
        for original in active_groups:
            _account_label_artifact(state, batch_id, by_index[original["index"]])
        s3["labels"] = state
        checkpoint["s3"] = s3
        batch.checkpoint = checkpoint
        db.commit()

        first_error: ImportProblem | None = None
        for original in selected:
            group = by_index[original["index"]]
            if group["status"] == "completed":
                continue
            if not group.get("active_items"):
                group.update({"status": "completed", "applied_count": 0})
                continue
            result = results[original["index"]]
            if isinstance(result, Exception):
                if not isinstance(result, ImportProblem):
                    logger.exception("S3 label worker failed for batch %s group %s", batch_id, group["index"],
                                     exc_info=(type(result), result, result.__traceback__))
                    result = ImportProblem("S3_LABEL_WORKER_FAILED", "标签任务处理失败；请检查服务端日志")
                if first_error is None:
                    first_error = result
                path = _label_artifact(batch_id, state["run_id"], group["index"])
                if path.is_file():
                    raw_text = path.read_text(encoding="utf-8")
                    group["raw_response_excerpt"] = raw_text[:64_000]
                    group["raw_response_truncated"] = len(raw_text) > 64_000
                continue
            suggestions, meta = result
            applied, late_skipped = _apply_suggestions(
                db, batch, group, suggestions, allowed,
                overwrite_manual_tags=bool(state.get("overwrite_manual_tags")))
            group.update({"status": "completed", "suggestions": suggestions,
                          "applied_count": applied,
                          "skipped_item_ids": [*group.get("skipped_item_ids", []), *late_skipped], **meta})
            group.pop("active_items", None)
        state.pop("inflight_indices", None)
        if first_error is not None:
            state.update({"status": "failed", "error_code": first_error.code,
                          "error_message": str(first_error)})
        elif state.get("cost_unknown"):
            state.update({"status": "paused", "error_code": "S3_LABEL_COST_UNKNOWN",
                          "error_message": "标签任务已暂停，请点击重试"})
        elif any(group["status"] == "pending" for group in state["groups"]):
            if float(state["estimated_cny"]) >= float(state["budget_cny"]):
                state.update({"status": "paused", "error_code": "S3_LABEL_BUDGET",
                              "error_message": "标签建议预算已用完，请增加预算后继续"})
            else:
                state["status"] = "queued"
        else:
            state["status"] = "completed"
        checkpoint = dict(batch.checkpoint or {})
        s3 = dict(checkpoint.get("s3") or {})
        s3["labels"] = state
        checkpoint["s3"] = s3
        batch.checkpoint = checkpoint
        flag_modified(batch, "checkpoint")
        db.commit()
    return True


def process_labels_one() -> bool:
    if _process_parallel_labels_one():
        return True
    with SessionLocal() as db:
        rows = iter_locked_batches(db,
            QuestionImportBatch.owner_scope == OWNER_SCOPE,
            QuestionImportBatch.status == "review_pending",
            QuestionImportBatch.stage == "s2_completed")
        now = datetime.now(timezone.utc)
        timeout = timedelta(seconds=get_settings().question_import_s2_timeout_seconds + 120)

        def runnable(row: QuestionImportBatch) -> bool:
            state = ((row.checkpoint or {}).get("s3") or {}).get("labels") or {}
            if state.get("status") == "queued":
                return True
            if state.get("status") != "processing":
                return False
            try:
                return datetime.fromisoformat(state["started_at"]) <= now - timeout
            except (KeyError, ValueError, TypeError):
                return True

        batch = next((row for row in rows if runnable(row)), None)
        if batch is None:
            return False
        batch_id = batch.id
        checkpoint = dict(batch.checkpoint or {})
        s3 = dict(checkpoint.get("s3") or {})
        state = deepcopy(s3["labels"])
        if state["status"] == "processing":
            try:
                started = datetime.fromisoformat(state["started_at"])
                if started > datetime.now(timezone.utc) - timedelta(seconds=get_settings().question_import_s2_timeout_seconds + 120):
                    return False
            except (KeyError, ValueError, TypeError):
                pass
            state.update({"status": "paused", "cost_unknown": True,
                          "error_code": "S3_LABEL_COST_UNKNOWN",
                          "error_message": "标签任务中断，请点击重试"})
            s3["labels"] = state
            checkpoint["s3"] = s3
            batch.checkpoint = checkpoint
            db.commit()
            return True
        group = next((row for row in state["groups"] if row["status"] == "pending"), None)
        if group is None:
            state["status"] = "completed"
            s3["labels"] = state
            checkpoint["s3"] = s3
            batch.checkpoint = checkpoint
            db.commit()
            return True
        current_items = {str(item.id): item for item in db.scalars(select(QuestionImportItem).where(
            QuestionImportItem.batch_id == batch_id).with_for_update()) if active_candidate(item)}
        active_items = [entry for entry in group["items"]
                        if (item := current_items.get(entry["item_id"])) is not None
                        and item.revision == entry["revision"]
                        and _fingerprint(item) == entry["fingerprint"]
                        and (state.get("overwrite_manual_tags") or
                             (item.payload.get("teacher_decision") or "pending") == "pending")]
        skipped_ids = [entry["item_id"] for entry in group["items"] if entry not in active_items]
        if not active_items:
            group.update({"status": "completed", "applied_count": 0, "skipped_item_ids": skipped_ids})
            state["status"] = "completed" if not any(row["status"] == "pending" for row in state["groups"]) else "queued"
            s3["labels"] = state
            checkpoint["s3"] = s3
            batch.checkpoint = checkpoint
            db.commit()
            return True
        if int(state["calls"]) >= int(state.get("call_limit", 10**9)):
            state.update({"status": "paused", "error_code": "AUTOMATION_CALL_LIMIT",
                          "error_message": "本批全流程模型调用次数已达到上限"})
            s3["labels"] = state
            batch.checkpoint = {**checkpoint, "s3": s3}
            db.commit()
            return True
        if float(state["estimated_cny"]) >= float(state["budget_cny"]):
            state.update({"status": "paused", "error_code": "S3_LABEL_BUDGET",
                          "error_message": "标签建议预算已用完，请增加预算后继续"})
            s3["labels"] = state
            checkpoint["s3"] = s3
            batch.checkpoint = checkpoint
            db.commit()
            return True
        state.update({"status": "processing", "started_at": datetime.now(timezone.utc).isoformat()})
        s3["labels"] = state
        checkpoint["s3"] = s3
        batch.checkpoint = checkpoint
        db.commit()
        group = {**group, "items": active_items, "skipped_item_ids": skipped_ids}
        allowed = _allowed_exam_points(db)
        if batch.files_purged_at or batch.expires_at <= datetime.now(timezone.utc):
            failure = ImportProblem("FILE_EXPIRED", "原文件和题图已过期，请重新上传", 409)
        elif batch.catalog_snapshot_sha256 != hashlib.sha256(CATALOG_PATH.read_bytes()).hexdigest():
            failure = ImportProblem("CATALOG_CHANGED", "正式标签目录已变化，请重新上传批次", 409)
        else:
            failure = None
        try:
            images = {entry["item_id"]: [(asset_id, image_bytes(db, batch_id, uuid.UUID(asset_id)))
                                           for asset_id in entry["asset_ids"]]
                      for entry in group["items"]}
        except (ImportProblem, ValueError) as exc:
            failure = ImportProblem("S3_LABEL_IMAGE_MISSING", "候选题图片不可用，请重新上传或核对资产", 409)
            images = {}
    provider = QwenLabelProvider()
    try:
        if failure:
            raise failure
        suggestions, meta = provider.suggest(group["items"], allowed, images)
        suggestions = validate_suggestions({"suggestions": suggestions}, group["items"], allowed)
    except Exception as exc:
        if not isinstance(exc, ImportProblem):
            logger.exception("S3 label worker failed for batch %s", batch_id)
            exc = ImportProblem("S3_LABEL_WORKER_FAILED", "标签任务处理失败；请检查服务端日志")
        raw = getattr(provider, "last_response", None)
        usage = (raw.get("usage") or {}) if isinstance(raw, dict) else {}
        known_cost = _text_cost(usage) if usage else None
        with SessionLocal() as db:
            batch = db.scalar(select(QuestionImportBatch).where(
                QuestionImportBatch.id == batch_id).with_for_update())
            if batch is not None and batch.status == "review_pending" and batch.stage == "s2_completed":
                checkpoint = dict(batch.checkpoint or {})
                s3 = dict(checkpoint.get("s3") or {})
                state = deepcopy(s3["labels"])
                state["calls"] += 0 if failure else 1
                if known_cost is not None:
                    state["estimated_cny"] = round(float(state["estimated_cny"]) + known_cost, 6)
                    state["groups"][group["index"]]["usage"] = usage
                    state["groups"][group["index"]]["response_id"] = raw.get("id")
                if isinstance(raw, dict):
                    raw_text = json.dumps(raw, ensure_ascii=False)
                    state["groups"][group["index"]]["raw_response_excerpt"] = raw_text[:64_000]
                    state["groups"][group["index"]]["raw_response_truncated"] = len(raw_text) > 64_000
                state.update({"status": "failed", "error_code": exc.code,
                              "error_message": str(exc),
                              "cost_unknown": not bool(failure) and known_cost is None})
                s3["labels"] = state
                checkpoint["s3"] = s3
                batch.checkpoint = checkpoint
                db.commit()
        return True
    with SessionLocal() as db:
        batch = db.scalar(select(QuestionImportBatch).where(
            QuestionImportBatch.id == batch_id).with_for_update())
        if batch is None or batch.status != "review_pending" or batch.stage != "s2_completed":
            return True
        checkpoint = dict(batch.checkpoint or {})
        s3 = dict(checkpoint.get("s3") or {})
        state = deepcopy(s3["labels"])
        unit = next(row for row in state["groups"] if row["index"] == group["index"])
        if unit["status"] == "completed":
            return True
        applied, late_skipped = _apply_suggestions(
            db, batch, group, suggestions, allowed,
            overwrite_manual_tags=bool(state.get("overwrite_manual_tags")))
        unit.update({"status": "completed", "suggestions": suggestions,
                     "applied_count": applied,
                     "skipped_item_ids": [*group["skipped_item_ids"], *late_skipped], **meta})
        state["calls"] += 1
        if meta.get("estimated_cny") is None:
            state.update({"status": "paused", "cost_unknown": True,
                          "error_code": "S3_LABEL_COST_UNKNOWN",
                          "error_message": "标签任务已暂停，请点击重试"})
        else:
            state["estimated_cny"] = round(float(state["estimated_cny"]) + meta["estimated_cny"], 6)
            state["status"] = "completed" if not any(row["status"] == "pending" for row in state["groups"]) else "queued"
        s3["labels"] = state
        checkpoint["s3"] = s3
        batch.checkpoint = checkpoint
        db.commit()
    return True
