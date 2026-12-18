import json

import httpx
import pytest

from app.core.config import get_settings
from app.services.question_import import ImportProblem
from app.services.question_relabel_provider import QwenExamPointProvider, validate_exam_suggestions


def test_whole_bank_model_only_requests_exam_points(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-key")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/v1")
    item_id = "00000000-0000-0000-0000-000000000001"
    point_id = "00000000-0000-0000-0000-000000000002"
    group = [{"item_id": item_id, "question_text": "解方程 x+1=2", "options": [], "asset_ids": []}]
    allowed = {point_id: {"grade": "七年级", "chapter_code": "c1", "chapter_name": "第一章",
                          "section": "第一节", "main_kp_code": "kp1", "name": "一元一次方程",
                          "exam_point_name": "解一元一次方程"}}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        schema = body["response_format"]["json_schema"]["schema"]
        suggestion_schema = schema["$defs"]["ExamPointSuggestion"]["properties"]
        assert set(suggestion_schema) == {"item_id", "main_exam_point_id", "uncertainty"}
        assert "只判断一个主属考点" in body["messages"][0]["content"][0]["text"]
        return httpx.Response(200, json={
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({
                "suggestions": [{"item_id": item_id, "main_exam_point_id": point_id,
                                 "uncertainty": None}],
            })}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5},
        })

    suggestions, _ = QwenExamPointProvider(transport=httpx.MockTransport(handler)).suggest(
        group, allowed, {item_id: []})
    assert suggestions == [{"item_id": item_id, "main_exam_point_id": point_id,
                            "uncertainty": None}]
    with pytest.raises(ImportProblem):
        validate_exam_suggestions({"suggestions": [{**suggestions[0], "difficulty": 3}]},
                                  group, allowed)
