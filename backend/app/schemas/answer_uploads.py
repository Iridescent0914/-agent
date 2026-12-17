from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.schemas.assessment import StrictModel
from app.schemas.vision_pages import PageObservedIdentity


class IdentityVisionRequest(StrictModel):
    schema_version: Literal["stage6-identity-request-v1"]
    request_id: str


class IdentityVisionResponse(StrictModel):
    schema_version: Literal["stage6-identity-response-v1"]
    request_id: str
    observed_identity: PageObservedIdentity


class CreateAnswerUpload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation_id: UUID
    expected_count: int = Field(ge=1, le=1000, strict=True)
    external_images_reviewed: bool = Field(default=False, strict=True)


class AnswerUploadAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision_no: int = Field(ge=1, strict=True)


class UploadAndGradeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    external_processing_authorized: Literal[True]
    paper_instance_id: UUID | None = None

    @model_validator(mode="before")
    @classmethod
    def explicit_authorization(cls, value):
        if isinstance(value, dict) and value.get("external_processing_authorized") is not True:
            raise ValueError("请明确授权照片用于识别及自动批改")
        return value
