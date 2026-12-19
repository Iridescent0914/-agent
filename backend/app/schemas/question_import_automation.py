from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.questions import QuestionAnswerItemInput


class AutomationStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    budget_cny: float = Field(gt=0, allow_inf_nan=False)


class FinalMatchDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    match_id: UUID
    decision: Literal["skip_existing", "not_duplicate"]
    reason: str | None = Field(default=None, max_length=500)


class FinalImportItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_id: UUID
    expected_revision: int = Field(ge=1, strict=True)
    route: Literal["library_only", "direct_pool", "skip"] = "library_only"
    question_text: str | None = Field(default=None, min_length=1, max_length=30000)
    answer_text: str | None = Field(default=None, max_length=30000)
    selected_answer_id: str | None = Field(default=None, min_length=1, max_length=180)
    source_answer_issue_key: str | None = Field(default=None, min_length=1, max_length=240)
    exam_point_id: UUID | None = None
    question_type: Literal["choice", "fill_blank", "true_false", "calculation", "solution"] | None = None
    difficulty: int | None = Field(default=None, ge=1, le=5, strict=True)
    matches: list[FinalMatchDecision] = Field(default_factory=list, max_length=100)
    acknowledged_issue_keys: list[str] = Field(default_factory=list, max_length=200)
    answer_review_items: list[QuestionAnswerItemInput] | None = Field(default=None, max_length=50)

    @model_validator(mode="after")
    def validate_decisions(self):
        if self.selected_answer_id and self.source_answer_issue_key:
            raise ValueError("已有答案版本和待认领资料答案不能同时选用")
        if self.route == "skip" and self.source_answer_issue_key:
            raise ValueError("跳过题目时不能认领资料答案")
        if len({row.match_id for row in self.matches}) != len(self.matches):
            raise ValueError("同一查重记录不能重复判断")
        if self.route != "direct_pool" and self.answer_review_items is not None:
            raise ValueError("只有直接入池才接收判分答案项")
        return self


class FinalImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: UUID
    snapshot: str = Field(min_length=64, max_length=64)
    items: list[FinalImportItem] = Field(default_factory=list, max_length=200)

    @model_validator(mode="after")
    def distinct_items(self):
        if len({row.item_id for row in self.items}) != len(self.items):
            raise ValueError("同一候选题不能重复提交")
        sources = [row.source_answer_issue_key for row in self.items if row.source_answer_issue_key]
        if len(set(sources)) != len(sources):
            raise ValueError("同一资料答案不能同时认领给多道题")
        return self
