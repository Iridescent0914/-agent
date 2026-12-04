from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class StartAssignmentGrading(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: UUID
    external_processing_authorized: Literal[True]

    @model_validator(mode="before")
    @classmethod
    def explicit_authorization(cls, value):
        if isinstance(value, dict) and value.get("external_processing_authorized") is not True:
            raise ValueError("请明确授权照片用于识别及自动批改")
        return value


class AssignmentGradingAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision_no: int = Field(ge=1, strict=True)


class RetryExtractionPage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: UUID
    expected_task_id: UUID
    expected_task_revision_no: int = Field(ge=1, strict=True)
