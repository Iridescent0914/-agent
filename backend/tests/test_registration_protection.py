"""Real shared database transactions, isolated users; never start model workers."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from threading import Barrier
from types import SimpleNamespace
from uuid import UUID, uuid4
import json
from http.cookies import SimpleCookie

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.core.database import engine, get_db
from app.main import app, validate_startup_security
from app.models import AuthRateLimit, AuthSecurityEvent, ImportTeacher, RegistrationInvite
from app.services import auth_protection as protection, import_teacher_auth as auth
from app.services.registration_policy import validate_registration_password

PASSWORD = "Bright river stones under moonlight."
PREFIXES = ("auth", "teaching-auth", "import-auth")


def response_observer(scope, inspect):
    """Inspect independent DB visibility when ASGI sends, before dependency exit."""
    async def observed_app(asgi_scope, receive, send):
        async def observed_send(message):
            inspect(message)
            await send(message)
        await app(asgi_scope, receive, observed_send)
    return TestClient(observed_app, client=(scope.host, 50000))


@pytest.fixture
def scope(monkeypatch):
    assert engine.url.database.endswith("_test")
    settings = get_settings()
    for key, value in {
        "app_env": "test", "teaching_auth_enabled": True, "question_import_auth_enabled": True,
        "auth_rate_limit_enabled": True, "auth_registration_mode": "invite",
        "auth_login_window_seconds": 600, "auth_login_pair_limit": 8, "auth_login_source_limit": 180,
        "auth_registration_window_seconds": 3600, "auth_registration_source_limit": 60,
    }.items():
        monkeypatch.setattr(settings, key, value)
    tag = uuid4().hex[:16]
    prefix, host = "secure_" + tag, "source-" + tag
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    clock = SimpleNamespace(now=datetime(2030, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(auth, "session_now", lambda: clock.now)
    monkeypatch.setattr(protection, "protection_now", lambda: clock.now)
    monkeypatch.setattr(protection, "SessionLocal", factory)
    with factory() as db:
        baseline_keys = set(db.scalars(select(AuthRateLimit.key)))
        teachers = [ImportTeacher(username=prefix + suffix, password_hash=auth.hash_password(PASSWORD),
            is_admin=admin, is_active=True) for suffix, admin in (("_admin", True), ("_peer", False))]
        db.add_all(teachers)
        db.commit()
        accounts = [(t.id, t.username) for t in teachers]

    def database():
        with factory() as db:
            try:
                yield db
                db.commit()
            except Exception:
                db.rollback()
                raise

    app.dependency_overrides[get_db] = database
    clients = [TestClient(app, client=(host, 50000)) for _ in range(3)]
    result = SimpleNamespace(factory=factory, clients=clients, accounts=accounts, clock=clock,
                             prefix=prefix, host=host, settings=settings)
    try:
        yield result
    finally:
        for client in clients:
            client.close()
        app.dependency_overrides.pop(get_db, None)
        with factory() as db:
            ids = select(ImportTeacher.id).where(ImportTeacher.username.startswith(prefix))
            db.execute(delete(RegistrationInvite).where(RegistrationInvite.created_by.in_(ids)))
            db.execute(delete(ImportTeacher).where(ImportTeacher.username.startswith(prefix)))
            db.execute(delete(AuthSecurityEvent).where(AuthSecurityEvent.source_key == protection.digest("source:" + host)))
            new_keys = set(db.scalars(select(AuthRateLimit.key))) - baseline_keys
            if new_keys:
                db.execute(delete(AuthRateLimit).where(AuthRateLimit.key.in_(new_keys)))
            db.commit()


def login(scope, index=0):
    client = scope.clients[index]
    response = client.post("/api/v1/auth/login", json={"username": scope.accounts[index][1], "password": PASSWORD})
    assert response.status_code == 200, response.text
    return client


def invitation(scope, **payload):
    client = login(scope)
    response = client.post("/api/v1/admin/invitations", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def signup(scope, code=None, username=None, prefix="auth", client=None, password=PASSWORD):
    return (client or scope.clients[2]).post(f"/api/v1/{prefix}/register", json={
        "username": username or scope.prefix + "_new", "password": password, "invite_code": code,
    })


@pytest.mark.parametrize("prefix", PREFIXES)
def test_policy_and_invitation_requirement_are_shared_by_all_auth_aliases(scope, prefix):
    response = scope.clients[2].get(f"/api/v1/{prefix}/registration-policy")
    assert response.json() == {"registration_enabled": True, "invite_required": True,
                               "password_min_length": 15, "password_max_length": 128}
    assert response.headers["cache-control"] == "no-store"
    missing = signup(scope, prefix=prefix)
    assert missing.status_code == 403 and "邀请码" in missing.json()["message"]
    invite = invitation(scope)
    created = signup(scope, invite["code"], prefix=prefix)
    assert created.status_code == 201, created.text
    assert created.json()["is_admin"] is False
    assert created.json()["session"]["idle_timeout_seconds"] == 1800
    with scope.factory() as db:
        stored = db.get(RegistrationInvite, UUID(invite["id"]))
        assert stored.used_by == UUID(created.json()["id"])
        assert stored.used_at == scope.clock.now
        assert stored.code_hash != invite["code"]
    reused = signup(scope, invite["code"], username=scope.prefix + "_other", prefix=prefix)
    assert reused.status_code == 403
    assert invite["code"] not in reused.text


@pytest.mark.parametrize("reason", ["expired", "revoked", "invalid"])
def test_expired_revoked_and_unknown_codes_cannot_create_accounts(scope, reason):
    invite = invitation(scope, lifetime_hours=1)
    if reason == "expired":
        scope.clock.now += timedelta(hours=1)
    elif reason == "revoked":
        assert scope.clients[0].post(f"/api/v1/admin/invitations/{invite['id']}/revoke").status_code == 200
    code = "unknown-invitation" if reason == "invalid" else invite["code"]
    response = signup(scope, code)
    assert response.status_code == 403
    with scope.factory() as db:
        assert db.scalar(select(ImportTeacher.id).where(ImportTeacher.username == scope.prefix + "_new")) is None


def test_duplicate_username_preserves_password_session_and_unused_invitation(scope):
    invite = invitation(scope)
    with scope.factory() as db:
        before = db.get(ImportTeacher, scope.accounts[1][0]).password_hash
    response = signup(scope, invite["code"], username=scope.accounts[1][1].upper(), client=scope.clients[0])
    assert response.status_code == 409
    assert "set-cookie" not in response.headers
    assert scope.clients[0].get("/api/v1/auth/me").json()["id"] == str(scope.accounts[0][0])
    with scope.factory() as db:
        assert db.get(ImportTeacher, scope.accounts[1][0]).password_hash == before
        assert db.get(RegistrationInvite, UUID(invite["id"])).used_at is None


@pytest.mark.parametrize("password", ["123456789012345", "Password123456789!", "aaaaaaaaaaaaaaab",
    "ababababababababa", "MathTeachingAgent2026!", "bright\nriver stones under moonlight", "a" * 129, "short"])
def test_new_registration_rejects_weak_or_invalid_passwords_without_consuming_code(scope, password):
    invite = invitation(scope)
    response = signup(scope, invite["code"], password=password)
    assert response.status_code == 422, response.text
    assert '"input"' not in response.text
    if len(password) >= 15:
        assert password not in response.text
    with scope.factory() as db:
        assert db.get(RegistrationInvite, UUID(invite["id"])).used_at is None


def test_password_phrases_unicode_and_existing_twelve_character_passwords_remain_usable(scope):
    validate_registration_password("春天的河流穿过山谷带来温柔的晚风", "teacher_new")
    legacy = "LegacyPass12"
    assert len(legacy) == 12
    with scope.factory() as db:
        db.get(ImportTeacher, scope.accounts[1][0]).password_hash = auth.hash_password(legacy)
        db.commit()
    response = scope.clients[1].post("/api/v1/auth/login", json={"username": scope.accounts[1][1], "password": legacy})
    assert response.status_code == 200
    invite = invitation(scope)
    response = signup(scope, invite["code"], password=" " + PASSWORD + " ")
    assert response.status_code == 201
    name = response.json()["username"]
    scope.clients[2].post("/api/v1/auth/logout")
    assert scope.clients[2].post("/api/v1/auth/login", json={"username": name, "password": " " + PASSWORD + " "}).status_code == 200
    assert scope.clients[2].post("/api/v1/auth/login", json={"username": name, "password": PASSWORD}).status_code == 401


def test_only_active_authenticated_admins_manage_invites_and_plain_codes_are_not_relisted(scope):
    for client in scope.clients[:2]:
        assert client.get("/api/v1/admin/invitations").status_code == 401
    peer = login(scope, 1)
    assert peer.get("/api/v1/admin/invitations").status_code == 403
    assert peer.post("/api/v1/admin/invitations", json={}).status_code == 403
    invite = invitation(scope, label="试用教师")
    response = scope.clients[0].get("/api/v1/admin/invitations")
    assert response.status_code == 200
    assert invite["code"] not in response.text and "code_hash" not in response.text
    assert "no-store" in response.headers["cache-control"]
    assert scope.clients[0].post("/api/v1/admin/invitations", json={}, headers={"Origin": "https://untrusted.invalid"}).status_code == 403
    with scope.factory() as db:
        db.get(ImportTeacher, scope.accounts[0][0]).is_active = False
        db.commit()
    assert scope.clients[0].get("/api/v1/admin/invitations").status_code == 401


@pytest.mark.parametrize("same_username", [False, True])
def test_concurrent_registration_consumes_each_invitation_at_most_once(scope, same_username):
    invites = [invitation(scope)]
    if same_username:
        invites.append(invitation(scope))
    barrier = Barrier(2)
    def run(index):
        client = TestClient(app, client=(scope.host, 50000 + index))
        try:
            barrier.wait(timeout=10)
            return signup(scope, invites[index if same_username else 0]["code"],
                username=scope.prefix + ("_race" if same_username else "_race" + str(index)),
                client=client).status_code
        finally:
            client.close()
    with ThreadPoolExecutor(max_workers=2) as executor:
        statuses = list(executor.map(run, range(2)))
    assert sorted(statuses) == [201, 409 if same_username else 403]
    with scope.factory() as db:
        consumed = list(db.scalars(select(RegistrationInvite).where(RegistrationInvite.id.in_([UUID(i["id"]) for i in invites]))))
        assert sum(i.used_at is not None for i in consumed) == 1
        assert db.scalar(select(func.count()).select_from(ImportTeacher).where(ImportTeacher.username.startswith(scope.prefix + "_race"))) == 1


def test_login_limit_is_shared_across_aliases_case_variants_and_spoofed_forwarded_headers(scope, monkeypatch):
    original, calls = auth.verify_password, []
    def counted(*args):
        calls.append(1)
        return original(*args)
    monkeypatch.setattr(auth, "verify_password", counted)
    client = scope.clients[1]
    for index in range(8):
        response = client.post(f"/api/v1/{PREFIXES[index % 3]}/login", json={
            "username": scope.accounts[1][1].upper(), "password": "incorrect-password"})
        assert response.status_code == 401
    response = client.post("/api/v1/auth/login", headers={"X-Forwarded-For": "203.0.113.55"},
        json={"username": scope.accounts[1][1], "password": PASSWORD})
    assert response.status_code == 429
    assert int(response.headers["retry-after"]) > 0
    assert response.headers["cache-control"] == "no-store"
    assert len(calls) == 8  # Expensive verification never runs once the budget is reserved out.
    scope.clock.now += timedelta(seconds=601)
    assert client.post("/api/v1/auth/login", json={"username": scope.accounts[1][1], "password": PASSWORD}).status_code == 200
    with scope.factory() as db:
        events = list(db.scalars(select(AuthSecurityEvent).where(AuthSecurityEvent.source_key == protection.digest("source:" + scope.host))))
        assert sum(e.outcome == "invalid_credentials" for e in events) == 8
        assert sum(e.outcome == "throttled" for e in events) == 1
        assert all(PASSWORD not in str(vars(e)) and "incorrect-password" not in str(vars(e)) for e in events)


def test_source_limit_covers_rotating_usernames_and_register_aliases(scope, monkeypatch):
    monkeypatch.setattr(scope.settings, "auth_login_source_limit", 3)
    monkeypatch.setattr(scope.settings, "auth_registration_source_limit", 3)
    for action in ("login", "register"):
        for index in range(4):
            response = scope.clients[2].post(f"/api/v1/{PREFIXES[index % 3]}/{action}", json={
                "username": scope.prefix + str(index), "password": PASSWORD})
            assert response.status_code == (429 if index == 3 else 401 if action == "login" else 403)


def test_closed_registration_and_production_require_protection(scope, monkeypatch):
    monkeypatch.setattr(scope.settings, "auth_registration_mode", "closed")
    assert scope.clients[2].get("/api/v1/auth/registration-policy").json()["registration_enabled"] is False
    assert signup(scope).status_code == 403
    monkeypatch.setattr(scope.settings, "app_env", "production")
    monkeypatch.setattr(scope.settings, "auth_rate_limit_enabled", False)
    assert scope.clients[2].get("/api/v1/auth/registration-policy").status_code == 403
    monkeypatch.setattr(scope.settings, "auth_rate_limit_enabled", True)
    monkeypatch.setattr(scope.settings, "auth_registration_mode", "open")
    assert scope.clients[2].get("/api/v1/auth/registration-policy").status_code == 403


@pytest.mark.parametrize("mode", ["invite", "closed"])
def test_secure_production_configuration_still_starts(monkeypatch, mode):
    settings = get_settings()
    for key, value in {"app_env": "production", "teaching_auth_enabled": True,
        "question_import_auth_enabled": True, "question_import_secure_cookies": True,
        "auth_csrf_enabled": True, "cors_origins": "https://math.school.example",
        "auth_rate_limit_enabled": True, "auth_registration_mode": mode}.items():
        monkeypatch.setattr(settings, key, value)
    validate_startup_security()


def test_password_based_on_the_account_name_is_rejected_without_spending_invitation(scope):
    invite = invitation(scope)
    name = scope.prefix + "_new"
    assert signup(scope, invite["code"], username=name, password=name + "2026!!!").status_code == 422
    with scope.factory() as db:
        assert db.get(RegistrationInvite, UUID(invite["id"])).used_at is None


def test_thirty_teachers_can_log_in_from_one_source_without_hitting_pair_or_source_limits(scope):
    with scope.factory() as db:
        encoded = auth.hash_password(PASSWORD)
        names = [scope.prefix + "_parallel_" + str(i) for i in range(30)]
        db.add_all([ImportTeacher(username=name, password_hash=encoded, is_admin=False, is_active=True) for name in names])
        db.commit()
    barrier = Barrier(30)
    def run(name):
        client = TestClient(app, client=(scope.host, 50000))
        try:
            barrier.wait(timeout=30)
            response = client.post("/api/v1/auth/login", json={"username": name, "password": PASSWORD})
            assert response.status_code == 200, response.text
            return response.json()["username"]
        finally:
            client.close()
    with ThreadPoolExecutor(max_workers=30) as executor:
        assert set(executor.map(run, names)) == set(names)


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("action", ("login", "register"))
def test_authentication_session_is_committed_before_success_headers_are_sent(scope, prefix, action):
    payload = {"username": scope.accounts[1][1], "password": PASSWORD}
    if action == "register":
        payload.update(username=scope.prefix + "_response", invite_code=invitation(scope)["code"])
    visible = []
    def inspect(message):
        if message["type"] != "http.response.start" or message["status"] not in (200, 201):
            return
        cookie = SimpleCookie()
        for key, value in message["headers"]:
            if key.lower() == b"set-cookie":
                cookie.load(value.decode())
        token = cookie[auth.COOKIE_NAME].value
        from app.models import ImportTeacherSession
        with scope.factory() as db:
            teacher = db.scalar(select(ImportTeacher).where(ImportTeacher.username == payload["username"]))
            session = db.get(ImportTeacherSession, auth.token_hash(token))
            event = db.scalar(select(AuthSecurityEvent.id).where(
                AuthSecurityEvent.teacher_id == teacher.id, AuthSecurityEvent.action == action,
                AuthSecurityEvent.outcome == "success")) if teacher else None
            visible.append(teacher is not None and session is not None and event is not None)
    with closing(response_observer(scope, inspect)) as client:
        response = client.post(f"/api/v1/{prefix}/{action}", json=payload)
    assert response.status_code == (201 if action == "register" else 200)
    assert visible == [True]


@pytest.mark.parametrize("prefix", PREFIXES)
@pytest.mark.parametrize("action", ("activity", "logout"))
def test_session_renewal_and_revocation_are_committed_before_success_is_sent(scope, prefix, action):
    client = login(scope, 1)
    token = client.cookies.get(auth.COOKIE_NAME)
    scope.clock.now += timedelta(seconds=65)
    visible = []
    def inspect(message):
        if message["type"] != "http.response.start" or message["status"] not in (200, 204):
            return
        from app.models import ImportTeacherSession
        with scope.factory() as db:
            session = db.get(ImportTeacherSession, auth.token_hash(token))
            visible.append(session is None if action == "logout" else session.last_activity_at == scope.clock.now)
    with closing(response_observer(scope, inspect)) as observed:
        observed.cookies.update(client.cookies)
        response = observed.post(f"/api/v1/{prefix}/{action}")
    assert response.status_code == (204 if action == "logout" else 200)
    assert visible == [True]


@pytest.mark.parametrize("action", ("create", "revoke"))
def test_invitation_changes_are_committed_before_the_response_body_is_sent(scope, action):
    client = login(scope)
    invite = invitation(scope) if action == "revoke" else None
    visible = []
    def inspect(message):
        if message["type"] != "http.response.body" or not message.get("body"):
            return
        result = json.loads(message["body"])
        if "id" not in result:
            return
        with scope.factory() as db:
            stored = db.get(RegistrationInvite, UUID(result["id"]))
            visible.append(stored is not None and (action == "create" or stored.revoked_at is not None))
    with closing(response_observer(scope, inspect)) as observed:
        observed.cookies.update(client.cookies)
        url = "/api/v1/admin/invitations" + (f"/{invite['id']}/revoke" if invite else "")
        response = observed.post(url, json={})
    assert response.status_code == (201 if action == "create" else 200)
    assert visible == [True]


@pytest.mark.parametrize("action", ("login", "register"))
def test_commit_failure_cannot_send_success_or_a_new_session_cookie(scope, monkeypatch, action):
    from sqlalchemy.orm import Session
    from app.models import ImportTeacherSession
    payload = {"username": scope.accounts[1][1], "password": PASSWORD}
    invite = None
    if action == "register":
        invite = invitation(scope)
        payload.update(username=scope.prefix + "_failed_commit", invite_code=invite["code"])
    def unavailable_commit(self):
        raise RuntimeError("simulated commit unavailable")
    with monkeypatch.context() as patch, closing(TestClient(app, client=(scope.host, 50000), raise_server_exceptions=False)) as client:
        patch.setattr(Session, "commit", unavailable_commit)
        response = client.post("/api/v1/auth/" + action, json=payload)
    assert response.status_code == 500
    assert "set-cookie" not in response.headers
    with scope.factory() as db:
        teacher = db.scalar(select(ImportTeacher).where(ImportTeacher.username == payload["username"]))
        if action == "register":
            assert teacher is None
            assert db.get(RegistrationInvite, UUID(invite["id"])).used_at is None
        else:
            assert db.scalar(select(ImportTeacherSession.token_hash).where(ImportTeacherSession.teacher_id == teacher.id)) is None
