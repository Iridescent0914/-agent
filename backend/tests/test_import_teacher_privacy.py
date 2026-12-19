"""Import batches are private while the catalog can remain shared."""

from io import BytesIO
from contextlib import nullcontext
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from sqlalchemy.orm import Session

import app.services.import_teacher_auth as auth
from app.core.config import get_settings
from app.core.database import engine, get_db
from app.main import app
from app.models import ImportTeacher
from app.services.question_import import create_batch


@pytest.fixture
def db():
    with engine.connect() as connection:
        transaction = connection.begin()
        session = Session(bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint")
        try:
            yield session
        finally:
            session.close()
            transaction.rollback()


def _pdf():
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def test_teacher_batches_are_private_and_legacy_is_admin_only(db, tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_auth_enabled", True)
    monkeypatch.setattr(settings, "question_import_dir", tmp_path / "imports")
    monkeypatch.setattr(auth, "SessionLocal", lambda: nullcontext(db))
    app.dependency_overrides[get_db] = lambda: db
    password = "test-password-123456"
    teachers = [ImportTeacher(id=uuid4(), username=name,
                              password_hash=auth.hash_password(password),
                              is_admin=name == "privacy_admin", is_active=True)
                for name in ("privacy_a", "privacy_b", "privacy_admin")]
    db.add_all(teachers)
    db.flush()
    legacy = create_batch(db, source_mode="questions_only", files=[("questions", "legacy.pdf", _pdf())])
    try:
        clients = [TestClient(app) for _ in teachers]
        for client, teacher in zip(clients, teachers):
            login = client.post("/api/v1/import-auth/login",
                                json={"username": teacher.username, "password": password})
            assert login.status_code == 200, login.text
        assert clients[0].post(
            "/api/v1/import-auth/login", json={"username": teachers[0].username, "password": password},
            headers={"Origin": "https://untrusted.example"},
        ).status_code == 403
        body = {"source_mode": "questions_only"}
        files = {"question_file": ("same.pdf", _pdf(), "application/pdf")}
        first = clients[0].post("/api/v1/question-imports", data=body, files=files)
        second = clients[1].post("/api/v1/question-imports", data=body, files=files)
        assert first.status_code == second.status_code == 201
        first_id, second_id = first.json()["id"], second.json()["id"]
        assert first_id != second_id
        assert {b["id"] for b in clients[0].get("/api/v1/question-imports").json()} == {first_id}
        assert {b["id"] for b in clients[1].get("/api/v1/question-imports").json()} == {second_id}
        assert {b["id"] for b in clients[0].get("/api/v1/question-imports/page").json()["items"]} == {first_id}
        admin_ids = {b["id"] for b in clients[2].get("/api/v1/question-imports").json()}
        assert str(legacy.id) in admin_ids
        assert first_id not in admin_ids and second_id not in admin_ids
        assert clients[0].get(f"/api/v1/question-imports/{second_id}/items").status_code == 404
        assert clients[0].post(f"/api/v1/question-imports/{second_id}/cancel").status_code == 404
        for suffix, payload in (
            ("start", {"budget_cny": 2}), ("resume", {"budget_cny": 2}), ("pause", {}),
            ("final-review", {}),
            ("confirm", {"operation_id": str(uuid4()), "snapshot": "a" * 64, "items": []}),
        ):
            assert clients[0].post(f"/api/v1/question-imports/{second_id}/automation/{suffix}",
                                   json=payload).status_code == 404
        assert clients[0].post(
            f"/api/v1/question-imports/{first_id}/cancel",
            headers={"Origin": "https://untrusted.example"},
        ).status_code == 403
        assert clients[0].get(f"/api/v1/question-imports/{legacy.id}/items").status_code == 404
        assert TestClient(app).get("/api/v1/question-imports").status_code == 401
        assert TestClient(app).get("/api/v1/questions").status_code == 200
        assert clients[0].post("/api/v1/import-auth/logout").status_code == 204
        assert clients[0].get("/api/v1/question-imports").status_code == 401
    finally:
        app.dependency_overrides.pop(get_db, None)
