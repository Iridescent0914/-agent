from uuid import UUID
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models import AssignmentExportJob as Job
from app.schemas.assignment_exports import AssignmentExportRequest, ExportKind
from app.services import assignment_export_jobs as service
from app.api.routes.assignments import _error

router = APIRouter(prefix='/assignments/{assignment_id}/export-jobs', tags=['assignment-exports'])


@router.post('', status_code=202)
def create(assignment_id: UUID, request: AssignmentExportRequest = AssignmentExportRequest(), db: Session = Depends(get_db)):
    try:
        result = service.create(db, assignment_id, request.export_kind)
        db.commit()
        return result
    except (LookupError, ValueError, RuntimeError) as exc:
        raise _error(exc) from exc


@router.get('')
def recent(assignment_id: UUID, export_kind: ExportKind | None = Query(default=None), db: Session = Depends(get_db)):
    query = select(Job).where(Job.assignment_id == assignment_id, Job.teacher_id == service.owner_id(db))
    if export_kind == 'full':
        query = query.where(Job.input_signature['export_kind'].astext.is_(None))
    elif export_kind is not None:
        query = query.where(Job.input_signature['export_kind'].astext == export_kind)
    jobs = db.scalars(query.order_by(Job.requested_at.desc(), Job.created_at.desc(), Job.id.desc()).limit(5))
    return {'items': [service.view(db, job) for job in jobs]}


@router.get('/{job_id}')
def detail(assignment_id: UUID, job_id: UUID, db: Session = Depends(get_db)):
    return service.view(db, service.get_job(db, assignment_id, job_id))


@router.post('/{job_id}/cancel')
def cancel(assignment_id: UUID, job_id: UUID, db: Session = Depends(get_db)):
    result = service.cancel(db, service.get_job(db, assignment_id, job_id))
    db.commit()
    return result


@router.get('/{job_id}/download')
def download(assignment_id: UUID, job_id: UUID, db: Session = Depends(get_db)):
    job = service.get_job(db, assignment_id, job_id)
    if not service.view(db, job)['can_download']:
        raise HTTPException(409, '导出尚未完成、已过期或试卷已更新，请刷新导出状态')
    try:
        # Open before releasing the transaction: Unix cleanup can unlink the
        # name safely; Windows cleanup retries while this descriptor is open.
        stream = service.result_path(job.storage_key).open('rb')
    except FileNotFoundError:
        raise HTTPException(410, '导出文件已清理，请重新导出') from None
    filename = job.filename
    try:
        db.commit()
    except BaseException:
        stream.close()
        raise
    def chunks():
        try:
            while chunk := stream.read(1024 * 1024):
                yield chunk
        finally:
            stream.close()
    _, media_type = service.renderer.export_format(service.job_kind(job))
    return StreamingResponse(chunks(), media_type=media_type, headers={
        'Cache-Control': 'no-store', 'Content-Disposition': f"attachment; filename*=utf-8''{quote(filename)}",
        'X-Content-Type-Options': 'nosniff',
    }, background=BackgroundTask(stream.close))
