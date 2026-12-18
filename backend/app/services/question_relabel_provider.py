"""Exam-point-only model suggestions for whole-bank relabeling."""

from __future__ import annotations

import base64
import json
import time
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from app.core.config import get_settings
from app.services.question_import import ImportProblem
from app.services.question_import_s3_labels import _prompt_exam_point_tree, _text_cost


class ExamPointSuggestion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    item_id: str
    main_exam_point_id: str | None
    uncertainty: str | None


class ExamPointOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    suggestions: list[ExamPointSuggestion]


def validate_exam_suggestions(value: object, group: list[dict], allowed: dict[str, dict]) -> list[dict]:
    try:
        output = ExamPointOutput.model_validate(value)
    except ValidationError as exc:
        raise ImportProblem("RELABEL_OUTPUT_INVALID", "考点模型响应结构无效") from exc
    expected = {entry["item_id"] for entry in group}
    actual = [item.item_id for item in output.suggestions]
    if len(actual) != len(expected) or set(actual) != expected:
        raise ImportProblem("RELABEL_OUTPUT_INVALID", "考点模型未逐题返回或引用了错误题目")
    for item in output.suggestions:
        if (item.main_exam_point_id is not None and item.main_exam_point_id not in allowed
                or item.main_exam_point_id is None and not item.uncertainty):
            raise ImportProblem("RELABEL_OUTPUT_INVALID", "考点模型返回无效考点或缺少不确定原因")
    return [item.model_dump(mode="json") for item in output.suggestions]


class QwenExamPointProvider:
    def __init__(self, *, transport: httpx.BaseTransport | None = None):
        self.settings = get_settings()
        self.transport = transport
        self.last_response: dict[str, Any] | None = None

    def suggest(self, group: list[dict], allowed: dict[str, dict],
                images: dict[str, list[tuple[str, bytes]]]) -> tuple[list[dict], dict]:
        catalog = _prompt_exam_point_tree(allowed)
        questions = [{key: value for key, value in entry.items()
                      if key in {"item_id", "question_text", "options", "asset_ids"}}
                     for entry in group]
        prompt = (
            "你是初中数学题目考点归属建议员。逐题只判断一个主属考点，"
            "不要判断或输出题型、难度、是否必做、年级、章节、知识点、核心素养。"
            "年级、章节、知识点和核心素养由系统按照所选考点自动确定。"
            "主属考点必须从下列实时考点树中选择一个 exam_point_id；"
            "同名知识点须依据年级、章、节、知识点和考点完整路径区分。"
            "若题干残缺、关键题图缺失或依据不足，main_exam_point_id 填 null，"
            "并在 uncertainty 中说明原因。不要根据文件名或题号推断。"
            "图片按相邻的 item_id 和 asset_id 对应题目。考点树："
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
                    "name": "question_exam_point_suggestions", "strict": True,
                    "schema": ExamPointOutput.model_json_schema()}},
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
        except (httpx.HTTPError, ValueError) as exc:
            raise ImportProblem("MODEL_REQUEST_FAILED", "考点建议请求失败") from exc
        try:
            choice = raw["choices"][0]
            if choice["finish_reason"] != "stop":
                raise ValueError("truncated")
            value = json.loads(choice["message"]["content"])
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise ImportProblem("RELABEL_OUTPUT_INVALID", "考点模型响应不完整") from exc
        suggestions = validate_exam_suggestions(value, group, allowed)
        usage = raw.get("usage") or {}
        return suggestions, {"usage": usage, "estimated_cny": _text_cost(usage),
                             "elapsed_seconds": round(time.monotonic() - started, 3),
                             "response_id": raw.get("id")}
