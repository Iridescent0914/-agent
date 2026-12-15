"""Only fixed event fields; never inspect or serialize request bodies/queries."""
from uuid import UUID
from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session
from types import SimpleNamespace


def record(db, actor, action, object_type, object_id=None, *, outcome="success", reason="", secret=None):
    from app.models import BusinessAuditEvent
    if secret and secret in reason:
        reason = "操作说明含敏感内容，已省略"
    db.add(BusinessAuditEvent(actor_id=actor.id if actor else None,
        actor_username=actor.username if actor else None, action=action[:160], object_type=object_type,
        object_id=object_id, outcome=outcome, reason=reason.strip()[:200]))


def request_event(db, request, *, outcome):
    path = request.url.path
    if request.method in {"GET", "HEAD", "OPTIONS"} or any(part in path for part in (
        "/auth/", "/teaching-auth/", "/import-auth/", "/admin/accounts/")):
        return
    actor = getattr(request.state, "audit_actor", None)
    if actor is None:
        return
    route = request.scope.get("route")
    if route is None:
        return
    # Included routers can expose only their local suffix as route.path.
    # Rebuild the full template, replacing every dynamic value before storage.
    route_path = request.scope.get("path", path)
    for key, value in sorted(request.path_params.items(), key=lambda item: len(str(item[1])), reverse=True):
        if str(value):
            route_path = route_path.replace(str(value), "{" + key + "}")
    object_type, object_id = "system", None
    for key, value in request.path_params.items():
        if key.endswith("_id"):
            try:
                object_id = UUID(str(value)); object_type = key[:-3]; break
            except ValueError:
                pass
    created = db.info.get("audit_created")
    if object_id is None and created:
        object_type, row = created
        object_id = row.id
    record(db, actor, f"{request.method} {route_path}", object_type, object_id, outcome=outcome)


def record_failure(request, *, outcome="request_failed"):
    from app.core.database import SessionLocal
    actor = getattr(request.state, "audit_actor", None)
    if actor is None or request.method in {"GET", "HEAD", "OPTIONS"}:
        return
    path = request.url.path
    if any(part in path for part in ("/auth/", "/teaching-auth/", "/import-auth/")):
        return
    if "/admin/accounts/" in path:
        try:
            target = UUID(str(request.path_params.get("teacher_id")))
        except (ValueError, TypeError):
            target = None
        action = request.path_params.get("action")
        if action not in {"enable", "disable", "revoke-sessions", "reset-password", "grant-admin", "revoke-admin"}:
            action = "unknown"
        with SessionLocal.begin() as db:
            record(db, actor, "account_" + action.replace("-", "_"), "teacher", target, outcome=outcome)
    else:
        with SessionLocal.begin() as db:
            request_event(db, request, outcome=outcome)


@event.listens_for(Session, "before_commit")
def audit_transaction(db):
    request = db.info.get("audit_request")
    if request is not None and not db.info.get("audit_recorded"):
        db.info["audit_recorded"] = True
        request_event(db, request, outcome="transaction_committed")


@event.listens_for(Session, "before_flush")
def capture_business_objects(db, *_):
    from app.models import (Assignment, AssignmentExportJob, AssignmentGradingJob, AssignmentGradingRun, ImportTeacher,
        QuestionImportBatch, QuestionImportCommit, SchoolClass, Student)
    request = db.info.get("audit_request")
    roots = {SchoolClass: ("/classes", "class"), Student: ("/students", "student"),
        Assignment: ("/assignments", "assignment"), QuestionImportBatch: ("/question-imports", "import_batch")}
    for row in list(db.new):
        if request is not None and type(row) in roots and "audit_created" not in db.info:
            suffix, kind = roots[type(row)]
            if request.url.path.endswith(suffix): db.info["audit_created"] = (kind, row)
    for row in list(db.new) + list(db.dirty):
        actor, action, kind, identifier = None, None, None, None
        if isinstance(row, AssignmentExportJob) and row.status in {"completed", "failed", "stale", "cancelled", "expired"}:
            if row not in db.new and not inspect(row).attrs.status.history.has_changes(): continue
            t = ImportTeacher.__table__
            owner = db.execute(select(t.c.id, t.c.username).where(t.c.id == row.teacher_id)).first()
            actor = SimpleNamespace(id=owner.id, username=owner.username) if owner and owner.id else None
            action, kind, identifier = "assignment_export_" + row.status, "assignment", row.assignment_id
        elif isinstance(row, AssignmentGradingJob) and row.status in {"completed", "failed", "needs_attention", "skipped", "cancelled"}:
            if row not in db.new and not inspect(row).attrs.status.history.has_changes(): continue
            r, a, t = AssignmentGradingRun.__table__, Assignment.__table__, ImportTeacher.__table__
            owner = db.execute(select(t.c.id, t.c.username).select_from(r.join(a, a.c.id == r.c.assignment_id)
                .outerjoin(t, t.c.id == a.c.teacher_id)).where(r.c.id == row.run_id)).first()
            actor = SimpleNamespace(id=owner.id, username=owner.username) if owner and owner.id else None
            action, kind, identifier = "grading_job_" + row.status, "paper", row.paper_instance_id
        elif isinstance(row, QuestionImportCommit) and row in db.new:
            b, t = QuestionImportBatch.__table__, ImportTeacher.__table__
            owner = db.execute(select(t.c.id, t.c.username).select_from(b.outerjoin(t, t.c.id == b.c.teacher_id))
                .where(b.c.id == row.batch_id)).first()
            actor = SimpleNamespace(id=owner.id, username=owner.username) if owner and owner.id else None
            action, kind, identifier = "import_commit", "import_batch", row.batch_id
        if action:
            record(db, actor, action, kind, identifier, outcome="transaction_committed")
