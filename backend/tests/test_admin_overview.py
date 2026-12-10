"""Administrator-only global reads must not change ordinary teacher scope."""
from datetime import datetime, timedelta, timezone
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.core.database import engine, get_db
from app.main import app
from app.models import (Assignment, AuthSecurityEvent, ImportTeacher, ImportTeacherSession,
    Question, QuestionImportBatch, QuestionImportItem, SchoolClass, Student)
from app.services import import_teacher_auth as auth
from app.services.auth_protection import digest


@pytest.fixture
def scope(monkeypatch):
    assert engine.url.database.endswith("_test")
    for key in ("teaching_auth_enabled", "question_import_auth_enabled"):
        monkeypatch.setattr(get_settings(), key, True)
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(auth, "session_now", lambda: now)
    # Route imports the clock explicitly, so freeze it too.
    monkeypatch.setattr("app.api.routes.admin_overview.session_now", lambda: now)
    with engine.connect() as connection:
        transaction = connection.begin()
        factory = sessionmaker(bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint")
        with factory() as db:
            teachers = [ImportTeacher(username="overview_" + uuid4().hex[:16],
                password_hash="never-return-this-password-hash", is_admin=index == 0,
                is_active=index != 3) for index in range(4)]
            db.add_all(teachers); db.flush()
            tokens = [auth.start_session(db, teacher) for teacher in teachers]
            db.add(ImportTeacherSession(teacher_id=teachers[1].id, token_hash=uuid4().hex,
                last_activity_at=now - timedelta(minutes=16), expires_at=now + timedelta(hours=1)))
            db.add(ImportTeacherSession(teacher_id=teachers[1].id, token_hash=uuid4().hex,
                last_activity_at=now, expires_at=now))
            classes = [SchoolClass(name="overview_" + uuid4().hex, teacher_id=teacher.id if teacher else None)
                for teacher in (teachers[1], teachers[2], None)]
            db.add_all(classes); db.flush()
            db.add_all([Student(teacher_id=teachers[1].id, class_id=classes[0].id,
                class_name=classes[0].name, student_code="O" + str(index), display_name="Fixture student",
                archived_at=now if index == 2 else None) for index in range(3)])
            db.add_all([Assignment(title="Fixture assignment", chapter_code="fixture",
                class_id=classes[0].id, teacher_id=teachers[1].id) for _ in range(2)])
            batches = [QuestionImportBatch(teacher_id=teacher.id if teacher else None,
                owner_scope=str(teacher.id) if teacher else "internal-demo", request_fingerprint=uuid4().hex,
                catalog_snapshot_sha256="fixture", source_mode="pdf", status=status,
                files=[{"path": "never-return-private-path.pdf"}], expires_at=now + timedelta(days=7))
                for teacher, status in ((teachers[1], "uploaded"), (teachers[2], "failed"), (None, "uploaded"))]
            db.add_all(batches); db.flush()
            db.add_all([QuestionImportItem(batch_id=batches[0].id, ordinal=index,
                payload={"private_answer": "never-return-candidate-content"}) for index in range(2)])
            template = db.scalar(select(Question).where(Question.archived_at.is_(None)).limit(1))
            assert template is not None
            values = {column.name: deepcopy(getattr(template, column.name)) for column in Question.__table__.columns
                if column.name not in {"id", "original_qid", "created_at", "updated_at", "import_batch_id", "import_item_id", "archived_at", "archived_by"}}
            db.add_all([Question(**values, original_qid="overview-" + uuid4().hex,
                import_batch_id=batches[0].id, archived_at=now if archived else None) for archived in (False, True)])
            events = [AuthSecurityEvent(action=action, outcome=outcome, teacher_id=teacher_id,
                subject_key=digest("username:" + teachers[1].username), source_key="never-return-source-digest",
                occurred_at=now - timedelta(minutes=offset)) for action, outcome, teacher_id, offset in (
                    ("login", "success", teachers[1].id, 2),
                    ("login", "invalid_credentials", None, 1),
                    ("register", "success", teachers[2].id, 3))]
            db.add_all(events); db.commit()

        def database():
            with factory() as db:
                try:
                    yield db
                    db.commit()
                except Exception:
                    db.rollback(); raise
        app.dependency_overrides[get_db] = database
        clients = [TestClient(app) for _ in teachers]
        for client, token in zip(clients, tokens):
            client.cookies.set(auth.COOKIE_NAME, token, path="/api/v1")
        anonymous = TestClient(app)
        try:
            yield SimpleNamespace(factory=factory, clients=clients, anonymous=anonymous,
                teachers=teachers, classes=classes, batches=batches, now=now)
        finally:
            for client in [*clients, anonymous]:
                client.close()
            app.dependency_overrides.pop(get_db, None)
            transaction.rollback()


@pytest.mark.parametrize("path", ["accounts", "classes", "imports", "summary", "security-events"])
def test_only_real_active_admins_read_global_views_even_when_development_auth_flags_are_off(scope, path):
    url = "/api/v1/admin/overview/" + path
    assert scope.anonymous.get(url).status_code == 401
    assert scope.clients[1].get(url).status_code == 403
    assert scope.clients[3].get(url).status_code == 401
    get_settings().teaching_auth_enabled = False
    get_settings().question_import_auth_enabled = False
    assert scope.anonymous.get(url).status_code == 401
    assert scope.clients[1].get(url).status_code == 403
    response = scope.clients[0].get(url)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"


def test_accounts_are_paginated_and_never_return_passwords_or_session_tokens(scope):
    client = scope.clients[0]
    name = scope.teachers[1].username
    response = client.get("/api/v1/admin/overview/accounts", params={"keyword": name.upper()})
    row = response.json()["items"][0]
    assert response.json()["total"] == 1
    assert row["active_sessions"] == 1  # idle-expired and absolute-expired rows excluded
    assert row["last_login_at"] == (scope.now - timedelta(minutes=2)).isoformat()
    assert set(row) == {"id", "username", "is_admin", "is_active", "password_reset_required", "created_at", "last_login_at", "active_sessions"}
    assert "password_hash" not in response.text and "token_hash" not in response.text
    disabled = client.get("/api/v1/admin/overview/accounts", params={"keyword": scope.teachers[3].username, "active": False}).json()
    assert disabled["total"] == 1 and disabled["items"][0]["active_sessions"] == 0
    wildcard = client.get("/api/v1/admin/overview/accounts", params={"keyword": "%"}).json()
    assert wildcard["total"] == 0
    page1 = client.get("/api/v1/admin/overview/accounts?page_size=1").json()
    page2 = client.get("/api/v1/admin/overview/accounts?page_size=1&page=2").json()
    assert page1["total"] == page2["total"] and page1["items"][0]["id"] != page2["items"][0]["id"]


def test_global_class_counts_do_not_multiply_joins_or_relax_daily_teacher_access(scope):
    admin = scope.clients[0]
    for index in (1, 2):
        result = admin.get("/api/v1/admin/overview/classes", params={"teacher_id": str(scope.teachers[index].id)}).json()
        assert result["total"] == 1
        row = result["items"][0]
        assert row["teacher_username"] == scope.teachers[index].username
        assert row["student_count"] == (2 if index == 1 else 0)
        assert row["assignment_count"] == (2 if index == 1 else 0)
    legacy = admin.get("/api/v1/admin/overview/classes?legacy_only=true").json()
    assert str(scope.classes[2].id) in [row["id"] for row in legacy["items"]]
    assert all(row["teacher_id"] is None for row in legacy["items"])
    own_classes = scope.clients[1].get("/api/v1/classes").json()
    assert [row["id"] for row in own_classes] == [str(scope.classes[0].id)]
    assert str(scope.classes[1].id) not in [row["id"] for row in admin.get("/api/v1/classes").json()]


def test_import_overview_shows_counts_without_private_files_or_candidates(scope):
    response = scope.clients[0].get("/api/v1/admin/overview/imports", params={"teacher_id": str(scope.teachers[1].id)})
    row = response.json()["items"][0]
    assert response.json()["total"] == 1
    assert row["candidate_count"] == 2 and row["question_count"] == 1
    assert row["status"] == "uploaded"
    assert "never-return" not in response.text and "payload" not in response.text
    empty = scope.clients[0].get("/api/v1/admin/overview/imports", params={"teacher_id": str(scope.teachers[1].id), "status": "failed"}).json()
    assert empty["total"] == 0 and empty["items"] == []


def test_summary_counts_active_formal_questions_independently_of_candidates(scope):
    with scope.factory() as db:
        count = db.scalar(select(func.count()).select_from(Question).where(Question.archived_at.is_(None)))
    result = scope.clients[0].get("/api/v1/admin/overview/summary").json()
    assert result["question_count"] == count
    assert sum(result["readiness_counts"].values()) == count
    assert result["import_status_counts"]["uploaded"] >= 2
    assert result["import_status_counts"]["failed"] >= 1


def test_log_filters_include_unverified_failures_without_exposing_subject_or_source_hashes(scope):
    response = scope.clients[0].get("/api/v1/admin/overview/security-events", params={
        "teacher_id": str(scope.teachers[1].id), "action": "login", "since": (scope.now - timedelta(minutes=5)).isoformat()})
    assert response.json()["total"] == 2
    rows = response.json()["items"]
    assert rows[0]["outcome"] == "invalid_credentials" and rows[0]["username"] is None
    assert rows[1]["username"] == scope.teachers[1].username
    assert "subject_key" not in response.text and "source_key" not in response.text and "never-return" not in response.text
    filtered = scope.clients[0].get("/api/v1/admin/overview/security-events", params={
        "teacher_id": str(scope.teachers[1].id), "outcome": "success", "page_size": 1}).json()
    assert filtered["total"] == 1


@pytest.mark.parametrize("path", ["accounts?page_size=101", "classes?page=0", "imports?teacher_id=bad",
    "security-events?since=2026-12-10T12:00:00", "security-events?since=2030-01-02T00:00:00Z&until=2030-01-01T00:00:00Z"])
def test_invalid_pagination_identity_and_time_filters_are_rejected(scope, path):
    assert scope.clients[0].get("/api/v1/admin/overview/" + path).status_code == 422


def test_ambiguous_owner_filter_is_rejected_and_reads_do_not_create_sessions_or_events(scope):
    params = {"teacher_id": str(scope.teachers[1].id), "legacy_only": True}
    for section in ("classes", "imports"):
        assert scope.clients[0].get("/api/v1/admin/overview/" + section, params=params).status_code == 422
    with scope.factory() as db:
        before = [db.scalar(select(func.count()).select_from(model)) for model in (ImportTeacherSession, AuthSecurityEvent)]
    for section in ("accounts", "classes", "imports", "summary", "security-events"):
        assert scope.clients[0].get("/api/v1/admin/overview/" + section).status_code == 200
    with scope.factory() as db:
        after = [db.scalar(select(func.count()).select_from(model)) for model in (ImportTeacherSession, AuthSecurityEvent)]
    assert before == after
