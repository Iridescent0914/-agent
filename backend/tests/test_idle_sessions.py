"""Idle sessions on the dedicated test database; no workers or model calls."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from uuid import UUID, uuid4

from fastapi import HTTPException, Request
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.core.database import engine, get_db
from app.main import app
from app.models import ImportTeacher, ImportTeacherSession
from app.services import import_teacher_auth as auth, protected_assets


PASSWORD = "idle-session-offline-password"
PREFIXES = ("auth", "teaching-auth", "import-auth")
SESSION_FIELDS = {"session_id", "server_time", "idle_expires_at", "absolute_expires_at",
                  "idle_timeout_seconds", "warning_seconds", "activity_throttle_seconds"}


@pytest.fixture
def clock(monkeypatch):
    settings = get_settings()
    for key, value in {
        "app_env": "test", "teaching_auth_enabled": True, "question_import_auth_enabled": True,
        "question_import_secure_cookies": False, "auth_idle_timeout_seconds": 1800,
        "auth_session_lifetime_seconds": 28800, "auth_idle_warning_seconds": 60,
        "auth_activity_throttle_seconds": 60,
    }.items():
        monkeypatch.setattr(settings, key, value)
    result = SimpleNamespace(now=datetime(2027, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(auth, "session_now", lambda: result.now)
    return result


@pytest.fixture
def scope(monkeypatch, clock):
    assert engine.url.database.endswith("_test")
    with engine.connect() as connection:
        transaction = connection.begin()
        factory = sessionmaker(bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint")
        monkeypatch.setattr(auth, "SessionLocal", factory)
        monkeypatch.setattr(protected_assets, "SessionLocal", factory)
        with factory() as db:
            teacher = ImportTeacher(username="idle_" + uuid4().hex[:16],
                password_hash=auth.hash_password(PASSWORD), is_admin=False, is_active=True)
            db.add(teacher)
            db.flush()
            identity = {"id": teacher.id, "username": teacher.username}
            db.commit()

        def database():
            with factory() as db:
                try:
                    yield db
                    db.commit()
                except Exception:
                    db.rollback()
                    raise

        app.dependency_overrides[get_db] = database
        client = TestClient(app)  # Deliberately never enter lifespan/background workers.
        mount = next(route.app for route in app.routes if getattr(route, "path", None) == "/api/v1/assets/rational")
        filename = "idle-" + uuid4().hex + ".svg"
        image = Path(mount.directory) / filename
        image.write_text("<svg>idle fixture</svg>", encoding="utf-8")
        try:
            yield SimpleNamespace(factory=factory, client=client, identity=identity, clock=clock, filename=filename)
        finally:
            client.close()
            image.unlink(missing_ok=True)
            app.dependency_overrides.pop(get_db, None)
            transaction.rollback()


def login(scope, prefix="auth"):
    response = scope.client.post(f"/api/v1/{prefix}/login", json={
        "username": scope.identity["username"], "password": PASSWORD,
    })
    assert response.status_code == 200, response.text
    return response


def session_values(scope, token=None):
    token = token or scope.client.cookies.get(auth.COOKIE_NAME)
    with scope.factory() as db:
        row = db.get(ImportTeacherSession, auth.token_hash(token))
        return None if row is None else {
            "session_id": row.session_id, "last_activity_at": row.last_activity_at, "expires_at": row.expires_at,
        }


@pytest.mark.parametrize("prefix", PREFIXES)
def test_auth_aliases_issue_the_same_safe_session_contract_and_eight_hour_cookie(scope, prefix):
    response = login(scope, prefix)
    data = response.json()
    assert set(data) == {"id", "username", "is_admin", "auth_enabled", "session"}
    assert data["auth_enabled"] is True and data["is_admin"] is False
    metadata = data["session"]
    assert set(metadata) == SESSION_FIELDS
    assert UUID(metadata["session_id"]) == session_values(scope)["session_id"]
    assert datetime.fromisoformat(metadata["server_time"]) == scope.clock.now
    assert datetime.fromisoformat(metadata["idle_expires_at"]) == scope.clock.now + timedelta(minutes=30)
    assert datetime.fromisoformat(metadata["absolute_expires_at"]) == scope.clock.now + timedelta(hours=8)
    assert metadata["idle_timeout_seconds"] == 1800 and metadata["warning_seconds"] == 60
    assert metadata["activity_throttle_seconds"] == 60
    cookie = response.headers["set-cookie"].lower()
    assert all(part in cookie for part in ("max-age=28800", "httponly", "samesite=strict", "path=/api/v1"))
    assert response.headers["cache-control"] == "no-store"
    assert scope.client.cookies.get(auth.COOKIE_NAME) not in response.text
    assert PASSWORD not in response.text
    for other in PREFIXES:
        me = scope.client.get(f"/api/v1/{other}/me")
        assert me.json()["session"]["session_id"] == metadata["session_id"]
        assert me.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("prefix", PREFIXES)
def test_registration_aliases_return_session_metadata_for_ordinary_teachers(scope, prefix):
    response = scope.client.post(f"/api/v1/{prefix}/register", json={
        "username": "idle_signup_" + uuid4().hex[:12], "password": PASSWORD,
    })
    assert response.status_code == 201, response.text
    data = response.json()
    assert data["auth_enabled"] is True and data["is_admin"] is False
    assert set(data["session"]) == SESSION_FIELDS
    assert response.headers["cache-control"] == "no-store"


def test_get_polling_and_images_never_renew_and_all_entry_points_expire_at_idle_boundary(scope):
    login(scope)
    original = session_values(scope)
    paths = ["/api/v1/auth/me", "/api/v1/teaching-auth/me", "/api/v1/import-auth/me",
             "/api/v1/classes", "/api/v1/question-imports", "/api/v1/questions",
             f"/api/v1/assets/rational/{scope.filename}", f"/assets/rational/{scope.filename}"]
    for elapsed in (300, 900, 1799):
        scope.clock.now = original["last_activity_at"] + timedelta(seconds=elapsed)
        for path in paths:
            response = scope.client.get(path)
            assert response.status_code == 200, (path, response.text)
        assert session_values(scope) == original
    scope.clock.now = original["last_activity_at"] + timedelta(seconds=1800)
    for path in paths:
        response = scope.client.get(path)
        assert response.status_code == 401, (path, response.text)
        assert "no-store" in response.headers["cache-control"]
    assert session_values(scope) == original


@pytest.mark.parametrize("prefix", PREFIXES)
def test_only_explicit_activity_renews_idle_without_changing_absolute_expiry_or_cookie(scope, prefix):
    initial = login(scope).json()["session"]
    before = session_values(scope)
    scope.clock.now += timedelta(minutes=29)
    response = scope.client.post(f"/api/v1/{prefix}/activity", headers={"Origin": "http://testserver"})
    assert response.status_code == 200, response.text
    assert response.json()["session"]["session_id"] == initial["session_id"]
    assert response.json()["session"]["absolute_expires_at"] == initial["absolute_expires_at"]
    assert "set-cookie" not in response.headers
    assert response.headers["cache-control"] == "no-store"
    after = session_values(scope)
    assert after["last_activity_at"] == scope.clock.now
    assert after["expires_at"] == before["expires_at"]
    scope.clock.now += timedelta(minutes=29)
    assert scope.client.get("/api/v1/auth/me").status_code == 200
    scope.clock.now += timedelta(minutes=1)
    assert scope.client.post("/api/v1/auth/activity").status_code == 401
    assert session_values(scope) == after


def test_activity_clamps_idle_to_absolute_expiry_and_cannot_extend_eight_hours(scope):
    login(scope)
    before = session_values(scope)
    scope.clock.now = before["expires_at"] - timedelta(seconds=1)
    with scope.factory() as db:
        db.execute(update(ImportTeacherSession).where(
            ImportTeacherSession.session_id == before["session_id"]).values(last_activity_at=scope.clock.now))
        db.commit()
    response = scope.client.post("/api/v1/auth/activity")
    assert response.status_code == 200
    metadata = response.json()["session"]
    assert metadata["idle_expires_at"] == metadata["absolute_expires_at"]
    assert session_values(scope)["expires_at"] == before["expires_at"]
    scope.clock.now = before["expires_at"]
    assert scope.client.get("/api/v1/auth/me").status_code == 401
    assert scope.client.post("/api/v1/auth/activity").status_code == 401


@pytest.mark.parametrize("reason", ["idle", "absolute", "logout", "disabled"])
def test_activity_cannot_recreate_or_renew_an_invalid_old_session(scope, reason):
    login(scope)
    token = scope.client.cookies.get(auth.COOKIE_NAME)
    original = session_values(scope)
    if reason == "idle":
        scope.clock.now += timedelta(minutes=30)
    elif reason == "absolute":
        scope.clock.now = original["expires_at"]
    elif reason == "logout":
        assert scope.client.post("/api/v1/auth/logout").status_code == 204
    else:
        with scope.factory() as db:
            db.get(ImportTeacher, scope.identity["id"]).is_active = False
            db.commit()
    scope.client.cookies.set(auth.COOKIE_NAME, token, domain="testserver.local", path="/api/v1")
    response = scope.client.post("/api/v1/auth/activity")
    assert response.status_code == 401
    assert "set-cookie" not in response.headers
    assert session_values(scope, token) == (None if reason == "logout" else original)


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("headers", [
    {"Origin": "https://untrusted.invalid"}, {"Origin": "null"}, {"Sec-Fetch-Site": "cross-site"},
])
def test_activity_aliases_reject_untrusted_origins_without_renewing(scope, prefix, headers):
    login(scope)
    original = session_values(scope)
    scope.clock.now += timedelta(minutes=5)
    response = scope.client.post(f"/api/v1/{prefix}/activity", headers=headers)
    assert response.status_code == 403
    assert session_values(scope) == original


def test_activity_requires_cookie_and_post_and_accepts_configured_frontend_origin(scope):
    assert scope.client.post("/api/v1/auth/activity").status_code == 401
    login(scope)
    original = session_values(scope)
    scope.clock.now += timedelta(minutes=5)
    assert scope.client.get("/api/v1/auth/activity").status_code == 405
    assert session_values(scope) == original
    trusted = get_settings().cors_origin_list[0]
    assert scope.client.post("/api/v1/auth/activity", headers={"Origin": trusted}).status_code == 200


def test_an_older_activity_timestamp_does_not_move_shared_tab_deadline_backwards(scope):
    login(scope)
    original = session_values(scope)
    scope.clock.now += timedelta(minutes=5)
    assert scope.client.post("/api/v1/auth/activity").status_code == 200
    renewed = session_values(scope)
    scope.clock.now -= timedelta(seconds=30)
    response = scope.client.post("/api/v1/auth/activity")
    assert response.status_code == 200
    assert session_values(scope) == renewed
    assert renewed["session_id"] == original["session_id"]


def test_new_login_rotates_public_session_id_and_old_activity_never_sets_cookie(scope):
    old = login(scope).json()["session"]["session_id"]
    old_token = scope.client.cookies.get(auth.COOKIE_NAME)
    assert scope.client.post("/api/v1/auth/logout").status_code == 204
    new = login(scope).json()["session"]["session_id"]
    assert new != old
    old_request = Request({"type": "http", "method": "POST", "scheme": "http", "path": "/api/v1/auth/activity",
                           "headers": [(b"cookie", f"{auth.COOKIE_NAME}={old_token}".encode())],
                           "server": ("testserver", 80)})
    with scope.factory() as db, pytest.raises(HTTPException) as error:
        auth.record_session_activity(db, old_request)
    assert error.value.status_code == 401
    assert scope.client.get("/api/v1/auth/me").json()["session"]["session_id"] == new


@pytest.mark.parametrize("prefix", PREFIXES)
def test_development_auth_bypass_has_no_session_metadata(scope, monkeypatch, prefix):
    monkeypatch.setattr(get_settings(), "teaching_auth_enabled", False)
    monkeypatch.setattr(get_settings(), "question_import_auth_enabled", False)
    for method, endpoint in (("GET", "me"), ("POST", "activity")):
        response = scope.client.request(method, f"/api/v1/{prefix}/{endpoint}")
        assert response.status_code == 200
        assert response.json()["auth_enabled"] is False
        assert "session" not in response.json()


@pytest.mark.parametrize("first", ["activity", "logout"])
def test_activity_logout_race_with_independent_database_connections_never_resurrects_session(clock, first):
    assert engine.url.database.endswith("_test")
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as db:
        teacher = ImportTeacher(username="idle_race_" + uuid4().hex[:16], password_hash=auth.hash_password(PASSWORD),
                                is_active=True, is_admin=False)
        db.add(teacher)
        db.flush()
        teacher_id = teacher.id
        token = auth.start_session(db, teacher)
        db.commit()
    clock.now += timedelta(seconds=60)
    token_digest = auth.token_hash(token)
    request = Request({"type": "http", "method": "POST", "scheme": "http", "path": "/api/v1/auth/activity",
                       "headers": [(b"cookie", f"{auth.COOKIE_NAME}={token}".encode())], "server": ("testserver", 80)})
    locked, release = Event(), Event()

    def operation(kind, *, hold=False):
        with factory() as db:
            try:
                if kind == "activity":
                    auth.record_session_activity(db, request)
                else:
                    db.execute(delete(ImportTeacherSession).where(ImportTeacherSession.token_hash == token_digest))
                if hold:
                    locked.set()
                    assert release.wait(10), "Timed out releasing test transaction"
                db.commit()
                return 200
            except HTTPException as exc:
                db.rollback()
                return exc.status_code

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            leading = executor.submit(operation, first, hold=True)
            assert locked.wait(10), "Leading transaction did not acquire session row"
            trailing = executor.submit(operation, "logout" if first == "activity" else "activity")
            try:
                with pytest.raises(FutureTimeout):
                    trailing.result(timeout=0.1)  # The independent transaction waits on the row lock.
            finally:
                release.set()
            assert leading.result(timeout=10) == 200
            assert trailing.result(timeout=10) == (200 if first == "activity" else 401)
        with factory() as db:
            assert db.scalar(select(func.count()).select_from(ImportTeacherSession).where(
                ImportTeacherSession.token_hash == token_digest)) == 0
    finally:
        release.set()
        with factory() as db:
            db.execute(delete(ImportTeacher).where(ImportTeacher.id == teacher_id))
            db.commit()


def test_idle_session_migration_revokes_only_existing_session_rows(monkeypatch):
    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0055_idle_teacher_sessions.py"
    spec = importlib.util.spec_from_file_location("idle_session_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []
    monkeypatch.setattr(module, "op", SimpleNamespace(
        execute=lambda statement: calls.append(("execute", str(statement))),
        add_column=lambda table, column: calls.append(("add", table, column.name, column.nullable)),
        create_unique_constraint=lambda name, table, columns: calls.append(("unique", table, tuple(columns))),
    ))
    module.upgrade()
    assert module.revision == "0055" and module.down_revision == "0054"
    assert calls[0] == ("execute", "DELETE FROM import_teacher_sessions")
    assert all(call[1] == "import_teacher_sessions" for call in calls[1:])
    assert {call[2] for call in calls if call[0] == "add"} == {"session_id", "last_activity_at"}
