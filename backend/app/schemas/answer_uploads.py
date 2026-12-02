from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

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
