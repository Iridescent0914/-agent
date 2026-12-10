"""Exercise the real middleware and commit boundary with a disposable database."""
from uuid import uuid4
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import sessionmaker

from app.core import database
from app.core.config import get_settings
from app.main import app, validate_startup_security
from app.models import BusinessAuditEvent, ImportTeacher, SchoolClass, AuthSecurityEvent, QuestionImportBatch, QuestionImportCommit
from app.services import import_teacher_auth as auth
from app.services.csrf import HEADER, token

PASSWORD = "Quiet stars above the mountain garden."


@pytest.fixture
def secured(monkeypatch):
    assert database.engine.url.database.endswith("_test")
    for key, value in {"app_env": "test", "auth_csrf_enabled": True, "teaching_auth_enabled": True,
        "question_import_auth_enabled": True, "auth_rate_limit_enabled": False,
        "question_import_secure_cookies": False}.items():
        monkeypatch.setattr(get_settings(), key, value)
    factory = sessionmaker(bind=database.engine, expire_on_commit=False)
    monkeypatch.setattr(database, "SessionLocal", factory)
    username = "csrf_" + uuid4().hex[:16]
    with factory.begin() as db:
        teacher = ImportTeacher(username=username, password_hash=auth.hash_password(PASSWORD), is_active=True, is_admin=False)
        db.add(teacher); db.flush(); identifier = teacher.id
    clients = [TestClient(app) for _ in range(2)]
    try:
        yield SimpleNamespace(clients=clients, factory=factory, username=username, id=identifier)
    finally:
        for client in clients: client.close()
        with factory.begin() as db:
            db.execute(delete(SchoolClass).where(SchoolClass.teacher_id == identifier))
            db.execute(delete(QuestionImportBatch).where(QuestionImportBatch.teacher_id == identifier))
            db.execute(delete(BusinessAuditEvent).where(BusinessAuditEvent.actor_id == identifier))
            db.execute(delete(AuthSecurityEvent).where(AuthSecurityEvent.teacher_id == identifier))
            db.execute(delete(ImportTeacher).where(ImportTeacher.id == identifier))


def bootstrap(client):
    response = client.get("/api/v1/auth/me")
    assert response.status_code == 401
    return {HEADER: response.headers[HEADER]}


def login(secured, index=0, prefix="auth"):
    client = secured.clients[index]
    response = client.post(f"/api/v1/{prefix}/login", headers=bootstrap(client),
        json={"username": secured.username, "password": PASSWORD})
    assert response.status_code == 200
    return {HEADER: response.headers[HEADER]}


@pytest.mark.parametrize("prefix", ["auth", "teaching-auth", "import-auth"])
def test_login_needs_csrf_and_session_rotation_invalidates_anonymous_token(secured, prefix):
    client = secured.clients[0]
    old = bootstrap(client)
    payload = {"username": secured.username, "password": PASSWORD}
    assert client.post(f"/api/v1/{prefix}/login", json=payload).status_code == 403
    response = client.post(f"/api/v1/{prefix}/login", headers=old, json=payload)
    assert response.status_code == 200 and response.headers[HEADER] != old[HEADER]
    assert client.post("/api/v1/auth/activity", headers=old).status_code == 403
    assert client.post("/api/v1/auth/activity", headers={HEADER: response.headers[HEADER]}).status_code == 200
    assert "httponly" in response.headers["set-cookie"].lower()


def test_cross_session_wrong_header_and_cross_origin_cannot_mutate(secured):
    first, second = login(secured), login(secured, 1)
    client = secured.clients[0]
    for headers in ({}, second, {HEADER: "z" * 64}, {**first, "origin": "https://attacker.invalid"},
                    {**first, "sec-fetch-site": "cross-site"}):
        assert client.post("/api/v1/classes", headers=headers, json={"name": "CSRF must not create this"}).status_code == 403
    with secured.factory() as db:
        assert db.scalar(select(SchoolClass.id).where(SchoolClass.teacher_id == secured.id)) is None
    # A valid CSRF token never substitutes for administrator authorization.
    assert client.post(f"/api/v1/admin/accounts/{secured.id}/disable", headers=first,
        json={"password": PASSWORD, "reason": "越权测试"}).status_code == 403


def test_business_commit_and_failed_request_audits_have_actor_target_but_no_request_body(secured):
    headers = login(secured)
    client = secured.clients[0]
    private_name = "Private classroom " + uuid4().hex
    response = client.post("/api/v1/classes", headers=headers, json={"name": private_name})
    assert response.status_code == 201, response.text
    identifier = response.json()["id"]
    assert client.post("/api/v1/classes", headers=headers, json={"name": private_name}).status_code == 409
    with secured.factory() as db:
        rows = list(db.scalars(select(BusinessAuditEvent).where(BusinessAuditEvent.actor_id == secured.id,
            BusinessAuditEvent.action == "POST /api/v1/classes")))
        assert len(rows) == 2, [(r.action, r.outcome) for r in db.scalars(select(BusinessAuditEvent).where(BusinessAuditEvent.actor_id == secured.id))]
        assert {row.outcome for row in rows} == {"transaction_committed", "request_failed"}
        success = next(row for row in rows if row.outcome == "transaction_committed")
        assert success.actor_username == secured.username and str(success.object_id) == identifier
        assert private_name not in str([row.__dict__ for row in rows]) and PASSWORD not in str([row.__dict__ for row in rows])
    response = client.post("/api/v1/auth/logout", headers=headers)
    assert response.status_code == 204
    assert client.get("/api/v1/auth/me").status_code == 401


def production(monkeypatch):
    for key, value in {"app_env": "production", "auth_csrf_enabled": True, "auth_rate_limit_enabled": True,
        "teaching_auth_enabled": True, "question_import_auth_enabled": True,
        "question_import_secure_cookies": True, "auth_registration_mode": "invite",
        "cors_origins": "https://math.school.example", "stage6_production_enabled": False}.items():
        monkeypatch.setattr(get_settings(), key, value)


@pytest.mark.parametrize("field,value", [("auth_csrf_enabled", False), ("question_import_secure_cookies", False),
    ("cors_origins", "http://school.example"), ("cors_origins", "https://localhost"),
    ("cors_origins", "https://math.school.example/path"), ("cors_origins", "*")])
def test_production_rejects_insecure_configuration(monkeypatch, field, value):
    production(monkeypatch)
    monkeypatch.setattr(get_settings(), field, value)
    with pytest.raises(RuntimeError): validate_startup_security()


def test_production_host_cookie_scope_and_csrf_bootstrap(monkeypatch):
    production(monkeypatch)
    validate_startup_security()
    client = TestClient(app, base_url="https://math.school.example")
    try:
        response = client.get("/api/v1/auth/me")
        assert response.status_code == 401
        cookie = response.headers["set-cookie"]
        assert "__Host-math_csrf_nonce=" in cookie and "Path=/;" in cookie and "Secure" in cookie and "HttpOnly" in cookie
        assert auth.session_cookie_name() == "__Host-math_import_session" and auth.session_cookie_path() == "/"
        assert response.headers[HEADER] == token(client.cookies.get("__Host-math_csrf_nonce"))
        assert "Domain=" not in cookie
    finally: client.close()


def test_production_grading_requires_explicit_real_provider_configuration(monkeypatch):
    production(monkeypatch)
    monkeypatch.setattr(get_settings(), "stage6_production_enabled", True)
    monkeypatch.setattr(get_settings(), "stage6_vision_provider", "fake")
    with pytest.raises(RuntimeError): validate_startup_security()


def test_production_session_cookie_covers_shared_assets_and_rotates_csrf(secured, monkeypatch):
    production(monkeypatch)
    client = TestClient(app, base_url="https://math.school.example", client=(secured.username, 50000))
    try:
        response = client.post("/api/v1/auth/login", headers=bootstrap(client),
            json={"username": secured.username, "password": PASSWORD})
        assert response.status_code == 200
        cookie = response.headers["set-cookie"]
        assert "__Host-math_import_session=" in cookie and "Path=/;" in cookie and "Secure" in cookie and "HttpOnly" in cookie
        assert "Domain=" not in cookie
        assert response.headers[HEADER] == token(client.cookies.get("__Host-math_import_session"))
        assert client.get("/api/v1/auth/me").status_code == 200
        assert client.post("/api/v1/auth/logout", headers={HEADER: response.headers[HEADER]}).status_code == 204
    finally: client.close()


def test_background_import_commit_records_owner_and_batch_without_candidate_contents(secured):
    from datetime import datetime, timedelta, timezone
    with secured.factory.begin() as db:
        batch = QuestionImportBatch(teacher_id=secured.id, request_fingerprint=uuid4().hex,
            catalog_snapshot_sha256="0" * 64, source_mode="questions_only",
            expires_at=datetime.now(timezone.utc) + timedelta(days=1))
        db.add(batch); db.flush(); batch_id = batch.id
        db.add(QuestionImportCommit(batch_id=batch_id, operation_id=uuid4(), request_signature="0" * 64,
            result={"private_candidate_text": "do not log this"}))
    with secured.factory() as db:
        event = db.scalar(select(BusinessAuditEvent).where(BusinessAuditEvent.object_id == batch_id))
        assert event and event.action == "import_commit" and event.actor_id == secured.id
        assert "do not log this" not in str(event.__dict__)
