"""Assignment-level intake; existing grading endpoints are unchanged."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Response, UploadFile
from sqlalchemy.orm import Session

from app.api.routes.assessment import internal_only
from app.core.config import get_settings
from app.core.database import get_db
from app.schemas.answer_uploads import AnswerUploadAction, CreateAnswerUpload, UploadAndGradeRequest
from app.services import answer_uploads as service

router = APIRouter(prefix="/internal/stage6/assignments/{assignment_id}/answer-uploads",
                   tags=["answer-uploads"], dependencies=[Depends(internal_only)])


@router.get("")
def overview(assignment_id: UUID, db: Session = Depends(get_db)):
    return service.overview(db, assignment_id)


@router.post("", status_code=201)
def create(assignment_id: UUID, request: CreateAnswerUpload, db: Session = Depends(get_db)):
    return service.create_batch(db, assignment_id, request)


@router.get("/{batch_id}")
def detail(assignment_id: UUID, batch_id: UUID, db: Session = Depends(get_db)):
    return service.batch_view(db, assignment_id, batch_id)


@router.post("/{batch_id}/images")
def upload(assignment_id: UUID, batch_id: UUID, file: UploadFile = File(...),
           file_index: int = Form(..., ge=0, le=999), db: Session = Depends(get_db)):
    data = file.file.read(get_settings().recognition_max_upload_bytes + 1)
    return service.upload_image(db, assignment_id, batch_id, file_index, file.filename, data)


@router.get("/{batch_id}/images/{image_id}")
def image(assignment_id: UUID, batch_id: UUID, image_id: UUID, db: Session = Depends(get_db)):
    return Response(service.read_image(db, assignment_id, batch_id, image_id), media_type="image/jpeg",
                    headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@router.post("/{batch_id}/start")
def start(assignment_id: UUID, batch_id: UUID, db: Session = Depends(get_db)):
    return service.start_batch(db, assignment_id, batch_id)


@router.post("/{batch_id}/cancel")
def cancel(assignment_id: UUID, batch_id: UUID, db: Session = Depends(get_db)):
    return service.cancel_batch(db, assignment_id, batch_id)


@router.post("/{batch_id}/start-and-grade")
def start_and_grade(assignment_id: UUID, batch_id: UUID, request: UploadAndGradeRequest,
                    db: Session = Depends(get_db)):
    from app.services.assignment_grading import start_after_upload
    return start_after_upload(db, assignment_id, batch_id, request)


@router.post("/{batch_id}/images/{image_id}/{action}")
def action(assignment_id: UUID, batch_id: UUID, image_id: UUID, action: Literal["retry", "ignore", "use"],
           request: AnswerUploadAction, db: Session = Depends(get_db)):
    return service.image_action(db, assignment_id, batch_id, image_id, action, request)
