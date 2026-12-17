from typing import Literal

from pydantic import BaseModel, ConfigDict


ExportKind = Literal['full', 'required', 'personalized']


class AssignmentExportRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')

    # Preserve existing clients and queued tasks; the UI explicitly selects a split export.
    export_kind: ExportKind = 'full'
