from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.routes.assessment import internal_only
from app.core.database import get_db
from app.schemas.assignment_grading import AssignmentGradingAction, StartAssignmentGrading, RetryExtractionPage
from app.services import assignment_grading as service

router = APIRouter(prefix="/internal/stage6/assignments/{assignment_id}/grading", tags=["assignment-grading"],
                   dependencies=[Depends(internal_only)])


@router.get("")
def overview(assignment_id: UUID, db: Session = Depends(get_db)):
    return service.overview(db, assignment_id)


@router.post("/runs", status_code=201)
def start(assignment_id: UUID, request: StartAssignmentGrading, db: Session = Depends(get_db)):
    return service.start(db, assignment_id, request)


@router.get("/progress")
def progress(assignment_id: UUID, paper_instance_id: UUID | None = None, db: Session = Depends(get_db)):
    return service.progress(db, assignment_id, paper_instance_id=paper_instance_id)


@router.get("/runs/{run_id}")
def detail(assignment_id: UUID, run_id: UUID, db: Session = Depends(get_db)):
    return service.run_view(db, assignment_id, run_id)


@router.post("/runs/{run_id}/{action}")
def action(assignment_id: UUID, run_id: UUID, action: Literal["retry", "cancel"],
           request: AssignmentGradingAction, db: Session = Depends(get_db)):
    return service.action(db, assignment_id, run_id, action, request)


@router.post("/runs/{run_id}/jobs/{job_id}/pages/{page_no}/retry-extraction")
def retry_page(assignment_id: UUID, run_id: UUID, job_id: UUID, page_no: int,
               request: RetryExtractionPage, db: Session = Depends(get_db)):
    return service.retry_page(db, assignment_id, run_id, job_id, page_no, request)
