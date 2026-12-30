"""Short queue transactions; no browser work in HTTP handlers."""
import hashlib
import json

from fastapi import HTTPException
from sqlalchemy import func, select

from app.core.config import get_settings
from app.models import Assignment, AssignmentExportJob, ImportTeacher, Student
from app.services import assignment_export as renderer
from app.services.answer_card_renderer import LAYOUT_VERSION, RENDERER_VERSION
from app.services.assessment import now
from app.services.account_tasks import active_owner

ACTIVE = ("queued", "preparing", "rendering", "packaging")
RUNNING = ACTIVE[1:]
LOCK = 612152026


def current_input(db, assignment_id, export_kind='full'):
    renderer.export_format(export_kind)
    assignment, papers = renderer.export_papers(db, assignment_id)
    students = {row.id: row for row in db.scalars(select(Student).where(Student.id.in_([p.student_id for p in papers])))}
    if any(p.student_id not in students or students[p.student_id].archived_at for p in papers):
        raise renderer.PaperConflict("作业中存在已停用学生，请先核对学生和试卷状态")
    signature = {"title": assignment.title, "assignment_type": assignment.assignment_type,
        "answer_cards": get_settings().stage6_enabled,
        "layout": LAYOUT_VERSION, "renderer": RENDERER_VERSION,
        "print_layout": renderer.PRINT_LAYOUT_VERSION,
        "papers": sorted([[str(p.id), p.version_no, students[p.student_id].student_code] for p in papers])}
    if export_kind != 'full':
        signature.update(export_kind=export_kind, export_format_version='split-v1')
    return signature


def job_kind(job):
    return job.input_signature.get('export_kind', 'full')


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def owner_id(db):
    principal = db.info.get("teaching_principal")
    return principal.id if principal else None


def get_job(db, assignment_id, job_id):
    job = db.scalar(select(AssignmentExportJob).where(AssignmentExportJob.id == job_id,
        AssignmentExportJob.assignment_id == assignment_id, AssignmentExportJob.teacher_id == owner_id(db)))
    if job is None:
        raise HTTPException(404, "导出任务不存在")
    return job


def result_path(key):
    root = get_settings().assignment_export_dir.resolve()
    path = (root / key).resolve()
    if not path.is_relative_to(root) or path == root:
        raise ValueError("导出文件路径无效")
    return path


def is_current(db, job):
    try:
        return fingerprint(current_input(db, job.assignment_id, job_kind(job))) == job.fingerprint
    except (LookupError, ValueError, RuntimeError):
        return False


def view(db, job):
    status = job.status
    if status == "completed":
        if not job.expires_at or job.expires_at <= now() or not job.storage_key or not result_path(job.storage_key).is_file():
            status = "expired"
        elif not is_current(db, job):
            status = "stale"
    position = None
    if status == "queued":
        # Expose only an aggregate position, never other teachers' task details.
        table = AssignmentExportJob.__table__
        position = 1 + db.scalar(select(func.count()).select_from(table).where(table.c.status == "queued",
            active_owner(table.c.teacher_id), (table.c.created_at < job.created_at) |
            ((table.c.created_at == job.created_at) & (table.c.id < job.id))))
    return {"id": str(job.id), "status": status, "export_kind": job_kind(job), "total_count": job.total_count,
        "completed_count": job.completed_count, "queue_position": position, "attempt_count": job.attempt_count,
        "created_at": job.created_at, "expires_at": job.expires_at, "filename": job.filename,
        "error_code": job.error_code, "error_message": job.error_message,
        "can_download": status == "completed"}


def create(db, assignment_id, export_kind='full'):
    # Serialize deduplication and per-teacher admission across processes.
    db.execute(select(func.pg_advisory_xact_lock(LOCK)))
    signature = current_input(db, assignment_id, export_kind)
    digest, teacher = fingerprint(signature), owner_id(db)
    existing = db.scalar(select(AssignmentExportJob).where(AssignmentExportJob.assignment_id == assignment_id,
        AssignmentExportJob.teacher_id == teacher, AssignmentExportJob.fingerprint == digest,
        AssignmentExportJob.status.in_((*ACTIVE, "completed"))).order_by(AssignmentExportJob.created_at.desc()).limit(1))
    if existing:
        effective = view(db, existing)
        if effective["status"] in (*ACTIVE, "completed"):
            existing.requested_at = now()
            return effective
    # Cancel superseded queued work so a replacement does not consume quota.
    for row in db.scalars(select(AssignmentExportJob).where(AssignmentExportJob.assignment_id == assignment_id,
            AssignmentExportJob.teacher_id == teacher, AssignmentExportJob.status == "queued")):
        if job_kind(row) != export_kind:
            continue
        row.status, row.completed_at = "stale", now()
        row.error_message = "试卷已更新，请重新导出"
    db.flush()
    count = db.scalar(select(func.count()).select_from(AssignmentExportJob).where(
        AssignmentExportJob.teacher_id == teacher, AssignmentExportJob.status.in_(ACTIVE)))
    if count >= get_settings().assignment_export_teacher_pending_limit:
        raise HTTPException(409, f"您已有 {count} 份作业正在排队或生成，请完成或取消后再提交")
    if export_kind != 'full':
        _, papers = renderer.export_papers(db, assignment_id)
        renderer.split_views(db, papers, export_kind)
    row = AssignmentExportJob(assignment_id=assignment_id, teacher_id=teacher, fingerprint=digest,
        input_signature=signature, total_count=1 if export_kind == 'required' else len(signature["papers"]), status="queued")
    db.add(row); db.flush()
    return view(db, row)


def cancel(db, job):
    row = db.scalar(select(AssignmentExportJob).where(AssignmentExportJob.id == job.id).with_for_update()
        .execution_options(populate_existing=True))
    if row.status in ACTIVE:
        # A running Chromium still occupies capacity until it acknowledges
        # cancellation (or its lease expires). Do not admit a second browser.
        row.status, row.completed_at = "cancelled", now()
    return view(db, row)


def worker_owner_valid(db, job):
    assignment = db.get(Assignment, job.assignment_id)
    if assignment is None:
        return False
    if job.teacher_id is None:
        return (assignment.teacher_id is None and get_settings().app_env in {"test", "development"}
            and not get_settings().teaching_auth_enabled)
    teacher = db.get(ImportTeacher, job.teacher_id)
    return bool(teacher and (assignment.teacher_id == teacher.id or teacher.is_admin and assignment.teacher_id is None))
