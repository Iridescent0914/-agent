"""Real independent transactions; never start workers or call live models."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from hashlib import scrypt
from threading import Barrier
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.core.database import engine, get_db
from app.main import app
from app.models import (BusinessAuditEvent, ImportTeacher, ImportTeacherSession, PasswordResetGrant,
    SchoolClass, QuestionImportBatch, AuthSecurityEvent)
from app.services import import_teacher_auth as auth, auth_protection as protection

PASSWORD = "Bright river stones under moonlight."
NEW_PASSWORD = "Summer clouds above the silver valley."


@pytest.fixture
def scope(monkeypatch):
    assert engine.url.database.endswith("_test")
    for key, value in {"app_env": "test", "teaching_auth_enabled": True, "question_import_auth_enabled": True,
        "auth_csrf_enabled": False, "auth_rate_limit_enabled": False}.items():
        monkeypatch.setattr(get_settings(), key, value)
    clock = SimpleNamespace(now=datetime(2031, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(auth, "session_now", lambda: clock.now)
    prefix = "accounts_" + uuid4().hex[:12]
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(protection, "SessionLocal", factory)
    with factory() as db:
        # A rollback-only deactivation would be invisible to concurrent requests.
        # Use a disposable DB dedicated to this suite to control the final-admin case.
        existing = list(db.scalars(select(ImportTeacher).where(ImportTeacher.is_admin.is_(True), ImportTeacher.is_active.is_(True))))
        existing_ids = [row.id for row in existing]
        for row in existing: row.is_active = False
        encoded = auth.hash_password(PASSWORD)
        teachers = [ImportTeacher(username=prefix + suffix, password_hash=encoded, is_admin=admin, is_active=True)
            for suffix, admin in (("_admin", True), ("_peer", False), ("_other", False))]
        db.add_all(teachers); db.flush()
        accounts = [(row.id, row.username) for row in teachers]
        db.commit()
    def database():
        with factory() as db:
            try:
                yield db
                db.commit()
            except Exception:
                db.rollback(); raise
    app.dependency_overrides[get_db] = database
    clients = [TestClient(app, client=(prefix, 50000)) for _ in accounts]
    try:
        yield SimpleNamespace(factory=factory, clients=clients, accounts=accounts, prefix=prefix, clock=clock)
    finally:
        for client in clients: client.close()
        app.dependency_overrides.pop(get_db, None)
        with factory() as db:
            ids = [item[0] for item in accounts]
            db.execute(delete(SchoolClass).where(SchoolClass.teacher_id.in_(ids)))
            db.execute(delete(QuestionImportBatch).where(QuestionImportBatch.teacher_id.in_(ids)))
            db.execute(delete(PasswordResetGrant).where(PasswordResetGrant.teacher_id.in_(ids)))
            db.execute(delete(BusinessAuditEvent).where(BusinessAuditEvent.actor_id.in_(ids)))
            db.execute(delete(AuthSecurityEvent).where(AuthSecurityEvent.source_key == protection.digest("source:" + prefix)))
            db.execute(delete(ImportTeacher).where(ImportTeacher.id.in_(ids)))
            for row in db.scalars(select(ImportTeacher).where(ImportTeacher.id.in_(existing_ids))): row.is_active = True
            db.commit()


def login(scope, index=0, password=PASSWORD, client=None):
    client = client or scope.clients[index]
    response = client.post("/api/v1/auth/login", json={"username": scope.accounts[index][1], "password": password})
    assert response.status_code == 200, response.status_code
    return client


def action(scope, name, index=1, client=None, password=PASSWORD, reason="联调账号管理"):
    return (client or scope.clients[0]).post(f"/api/v1/admin/accounts/{scope.accounts[index][0]}/{name}",
        json={"password": password, "reason": reason})


def test_only_admins_with_their_current_password_can_change_accounts(scope):
    assert action(scope, "disable").status_code == 401
    login(scope, 1)
    assert action(scope, "disable", client=scope.clients[1]).status_code == 403
    login(scope)
    assert action(scope, "disable", password="wrong").status_code == 403
    assert action(scope, "disable", reason="  ").status_code == 422
    with scope.factory() as db:
        assert db.get(ImportTeacher, scope.accounts[1][0]).is_active
    assert action(scope, "delete").status_code == 404


def test_disable_reenable_and_session_revoke_preserve_class_and_never_restore_old_cookies(scope):
    login(scope); peer = login(scope, 1)
    cookie = peer.cookies.get(auth.COOKIE_NAME)
    with scope.factory() as db:
        row = SchoolClass(teacher_id=scope.accounts[1][0], name=scope.prefix)
        db.add(row); db.commit(); class_id = row.id
    assert action(scope, "disable").status_code == 200
    assert peer.get("/api/v1/auth/me").status_code == 401
    assert peer.post("/api/v1/auth/login", json={"username": scope.accounts[1][1], "password": PASSWORD}).status_code == 401
    assert action(scope, "enable").status_code == 200
    peer.cookies.set(auth.COOKIE_NAME, cookie, path="/api/v1")
    assert peer.get("/api/v1/auth/me").status_code == 401
    login(scope, 1)
    assert peer.get("/api/v1/classes").json()[0]["id"] == str(class_id)
    assert action(scope, "revoke-sessions").status_code == 200
    assert peer.post("/api/v1/auth/activity").status_code == 401
    login(scope, 1)


@pytest.mark.parametrize("name", ("disable", "revoke-admin"))
def test_last_active_administrator_cannot_be_removed(scope, name):
    login(scope)
    response = action(scope, name, index=0)
    assert response.status_code == 409
    assert scope.clients[0].get("/api/v1/auth/me").status_code == 200


def test_two_admins_cannot_concurrently_remove_each_other_and_leave_no_admin(scope):
    login(scope)
    assert action(scope, "grant-admin").status_code == 200
    login(scope, 1)
    barrier = Barrier(2)
    def run(actor_index, target_index):
        barrier.wait(timeout=10)
        return action(scope, "disable", index=target_index, client=scope.clients[actor_index]).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(run, 0, 1), pool.submit(run, 1, 0)]
        statuses = [job.result() for job in jobs]
    assert statuses.count(200) == 1
    assert any(status in (401, 409) for status in statuses)
    with scope.factory() as db:
        assert db.scalar(select(func.count()).select_from(ImportTeacher).where(
            ImportTeacher.is_active.is_(True), ImportTeacher.is_admin.is_(True))) == 1


def test_administrator_awaiting_password_reset_cannot_substitute_for_last_usable_admin(scope):
    login(scope)
    assert action(scope, "grant-admin").status_code == 200
    assert action(scope, "reset-password").status_code == 200
    assert action(scope, "disable", index=0).status_code == 409
    assert action(scope, "revoke-admin", index=0).status_code == 409


def test_recovery_code_is_one_use_expires_and_never_appears_in_lists_or_audits(scope):
    login(scope); login(scope, 1)
    response = action(scope, "reset-password")
    assert response.status_code == 200
    code = response.json()["reset_code"]
    assert response.headers["cache-control"] == "no-store"
    assert scope.clients[1].get("/api/v1/auth/me").status_code == 401
    assert scope.clients[1].post("/api/v1/auth/login", json={"username": scope.accounts[1][1], "password": PASSWORD}).status_code == 401
    for section in ("accounts", "security-events", "business-events"):
        result = scope.clients[0].get("/api/v1/admin/overview/" + section)
        assert result.status_code == 200 and code not in result.text and PASSWORD not in result.text
    payload = {"username": scope.accounts[1][1], "reset_code": code, "new_password": NEW_PASSWORD}
    result = scope.clients[1].post("/api/v1/auth/reset-password", json=payload)
    assert result.status_code == 204
    assert scope.clients[1].post("/api/v1/auth/reset-password", json=payload).status_code == 403
    login(scope, 1, NEW_PASSWORD)
    with scope.factory() as db:
        grant = db.scalar(select(PasswordResetGrant).where(PasswordResetGrant.code_hash == auth.token_hash(code)))
        assert grant.used_at is not None and grant.revoked_at is None


def test_reissuing_or_expiring_recovery_invalidates_previous_codes_and_weak_password_does_not_consume(scope):
    login(scope)
    first = action(scope, "reset-password").json()["reset_code"]
    second = action(scope, "reset-password").json()["reset_code"]
    def reset(code, password=NEW_PASSWORD):
        return scope.clients[1].post("/api/v1/auth/reset-password", json={"username": scope.accounts[1][1], "reset_code": code, "new_password": password})
    assert reset(first).status_code == 403
    assert reset(second, "Password123456789!").status_code == 422
    scope.clock.now += timedelta(hours=1)
    assert reset(second).status_code == 403
    login(scope)
    assert action(scope, "reset-password", index=0).status_code == 409


@pytest.mark.parametrize("prefix", ("auth", "teaching-auth", "import-auth"))
def test_password_change_verifies_old_password_revokes_every_session_and_accepts_new_login(scope, prefix):
    peer = login(scope, 1)
    extra = TestClient(app)
    try:
        login(scope, 1, client=extra)
        assert peer.post(f"/api/v1/{prefix}/change-password", json={"current_password": "wrong", "new_password": NEW_PASSWORD}).status_code == 403
        assert peer.post(f"/api/v1/{prefix}/change-password", json={"current_password": PASSWORD, "new_password": NEW_PASSWORD}).status_code == 204
        assert extra.get("/api/v1/auth/me").status_code == 401
        assert peer.post("/api/v1/auth/login", json={"username": scope.accounts[1][1], "password": PASSWORD}).status_code == 401
        login(scope, 1, NEW_PASSWORD)
    finally:
        extra.close()


def test_legacy_password_hash_upgrades_only_after_correct_login(scope):
    salt = bytes(range(16))
    old = "scrypt$16384$8$1$" + salt.hex() + "$" + scrypt(PASSWORD.encode(), salt=salt, n=16384, r=8, p=1).hex()
    with scope.factory() as db:
        db.get(ImportTeacher, scope.accounts[1][0]).password_hash = old
        db.commit()
    bad = scope.clients[1].post("/api/v1/auth/login", json={"username": scope.accounts[1][1], "password": "wrong"})
    assert bad.status_code == 401
    with scope.factory() as db: assert db.get(ImportTeacher, scope.accounts[1][0]).password_hash == old
    login(scope, 1)
    with scope.factory() as db:
        stored = db.get(ImportTeacher, scope.accounts[1][0]).password_hash
        assert stored.startswith("scrypt$32768$8$3$") and auth.verify_password(PASSWORD, stored)


def test_admin_audit_records_target_and_reason_and_redacts_password_in_reason(scope):
    login(scope)
    assert action(scope, "revoke-sessions", reason="误粘贴：" + PASSWORD).status_code == 200
    result = scope.clients[0].get("/api/v1/admin/overview/business-events", params={"teacher_id": str(scope.accounts[1][0])}).json()
    assert result["total"] == 1
    row = result["items"][0]
    assert row["actor_id"] == str(scope.accounts[0][0]) and row["object_id"] == str(scope.accounts[1][0])
    assert row["action"] == "account_revoke_sessions" and PASSWORD not in str(row)
