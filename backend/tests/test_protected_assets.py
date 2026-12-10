"""Isolated security checks: no database, worker startup, or external calls."""
from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.core.config import get_settings
from app.main import app, safe_validation_errors, validate_startup_security, validation_exception_handler
from app.services import assignment_export, protected_assets
from app.services.import_teacher_auth import COOKIE_NAME, token_hash


@pytest.fixture
def assets(monkeypatch, tmp_path):
    settings = get_settings()
    monkeypatch.setattr(settings, "app_env", "test")
    monkeypatch.setattr(settings, "teaching_auth_enabled", True)
    monkeypatch.setattr(settings, "question_import_auth_enabled", True)
    teacher = SimpleNamespace(id="teacher-a", username="teacher-a", is_active=True, is_admin=False,
        auth_version=1, password_reset_required=False)
    checks = []

    class FakeSession:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def scalar(self, statement):
            checks.append(statement)
            if token_hash("valid-session") in statement.compile().params.values():
                return SimpleNamespace(teacher_id=teacher.id, auth_version=1)
            return None

        def get(self, *_):
            return teacher

    monkeypatch.setattr(protected_assets, "SessionLocal", FakeSession)
    application = FastAPI()
    directories = {}
    for kind in ("rational", "expr", "teacher"):
        directory = tmp_path / kind
        directory.mkdir()
        (directory / "diagram.svg").write_text("<svg>shared diagram</svg>", encoding="utf-8")
        directories[kind] = directory
        api_path = f"/api/v1/assets/{kind}"
        application.mount(api_path, protected_assets.ProtectedStaticFiles(directory=directory))
        application.mount(f"/assets/{kind}", protected_assets.LegacyAssetRedirect(api_path=api_path))
    (tmp_path / "private.txt").write_text("OUTSIDE_SECRET", encoding="utf-8")
    client = TestClient(application)
    return SimpleNamespace(client=client, teacher=teacher, checks=checks, directories=directories, root=tmp_path)


@pytest.mark.parametrize("kind", ["rational", "expr", "teacher"])
def test_anonymous_assets_require_login_before_file_existence_is_disclosed(assets, kind):
    for filename in ("diagram.svg", "missing.svg"):
        response = assets.client.get(f"/api/v1/assets/{kind}/{filename}")
        assert response.status_code == 401
        assert response.json()["code"] == "http_401"
        assert response.headers["cache-control"] == "private, no-store"
    assert not assets.checks  # A missing cookie does not query the database.


@pytest.mark.parametrize("kind", ["rational", "expr", "teacher"])
def test_logged_in_teachers_share_formal_assets_and_head_is_protected(assets, kind):
    assets.client.cookies.set(COOKIE_NAME, "valid-session", path="/api/v1")
    response = assets.client.get(f"/api/v1/assets/{kind}/diagram.svg")
    assert response.status_code == 200
    assert response.text == "<svg>shared diagram</svg>"
    assert response.headers["cache-control"] == "private, no-store"
    assert "Cookie" in response.headers["vary"]
    assert assets.client.head(f"/api/v1/assets/{kind}/diagram.svg").status_code == 200
    # A different ordinary teacher has the same shared question-image access.
    assets.teacher.id, assets.teacher.username = "teacher-b", "teacher-b"
    assert assets.client.get(f"/api/v1/assets/{kind}/diagram.svg").status_code == 200
    assert assets.client.get(f"/api/v1/assets/{kind}/missing.svg").status_code == 404


def test_legacy_image_urls_redirect_under_existing_session_cookie_path(assets):
    url = "/assets/rational/diagram.svg?v=1"
    redirect = assets.client.get(url, follow_redirects=False)
    assert redirect.status_code == 307
    assert redirect.headers["location"] == "/api/v1/assets/rational/diagram.svg?v=1"
    assert assets.client.get(url).status_code == 401
    assets.client.cookies.set(COOKIE_NAME, "valid-session", path="/api/v1")
    assert assets.client.get(url).status_code == 200


def test_legacy_redirect_preserves_outer_deployment_root(assets):
    client = TestClient(assets.client.app, root_path="/math")
    response = client.get("/assets/expr/diagram.svg", follow_redirects=False)
    assert response.status_code == 307
    assert response.headers["location"] == "/math/api/v1/assets/expr/diagram.svg"


def test_invalid_or_disabled_teacher_cannot_reuse_a_cached_image(assets):
    url = "/api/v1/assets/teacher/diagram.svg"
    assets.client.cookies.set(COOKIE_NAME, "invalid-session", path="/api/v1")
    assert assets.client.get(url).status_code == 401
    assets.client.cookies.set(COOKIE_NAME, "valid-session", path="/api/v1")
    response = assets.client.get(url)
    assert response.status_code == 200
    assets.teacher.is_active = False
    response = assets.client.get(url, headers={"If-None-Match": response.headers["etag"]})
    assert response.status_code == 401
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize("path", ["%2e%2e/private.txt", "..%5cprivate.txt", "%2e%2e%2fprivate.txt"])
def test_authenticated_static_files_reject_path_traversal(assets, path):
    assets.client.cookies.set(COOKIE_NAME, "valid-session", path="/api/v1")
    response = assets.client.get(f"/api/v1/assets/rational/{path}")
    assert response.status_code == 404
    assert "OUTSIDE_SECRET" not in response.text


def test_static_files_do_not_follow_outside_symlinks(assets):
    try:
        (assets.directories["teacher"] / "escape.txt").symlink_to(assets.root / "private.txt")
    except OSError:
        pytest.skip("Creating symlinks requires privileges on this platform")
    assets.client.cookies.set(COOKIE_NAME, "valid-session", path="/api/v1")
    assert assets.client.get("/api/v1/assets/teacher/escape.txt").status_code == 404


def test_asset_mounts_only_support_read_methods(assets):
    assets.client.cookies.set(COOKIE_NAME, "valid-session", path="/api/v1")
    assert assets.client.post("/api/v1/assets/teacher/diagram.svg").status_code == 405
    assert assets.client.post("/assets/teacher/diagram.svg").status_code == 405


def test_main_app_mounts_formal_images_behind_authentication():
    mounts = {route.path: route.app for route in app.routes if hasattr(route, "app")}
    for kind in ("rational", "expr", "teacher"):
        assert isinstance(mounts[f"/api/v1/assets/{kind}"], protected_assets.ProtectedStaticFiles)
        assert isinstance(mounts[f"/assets/{kind}"], protected_assets.LegacyAssetRedirect)


@pytest.mark.parametrize("flag", ["teaching_auth_enabled", "question_import_auth_enabled", "question_import_secure_cookies"])
def test_production_startup_refuses_disabled_auth_or_insecure_cookies(monkeypatch, flag):
    settings = get_settings()
    monkeypatch.setattr(settings, "app_env", "production")
    for option in ("teaching_auth_enabled", "question_import_auth_enabled", "question_import_secure_cookies"):
        monkeypatch.setattr(settings, option, True)
    monkeypatch.setattr(settings, flag, False)
    with pytest.raises(RuntimeError, match="Production requires"):
        validate_startup_security()


@pytest.mark.parametrize("environment", ["development", "test"])
def test_explicit_local_auth_bypass_is_retained(monkeypatch, assets, environment):
    settings = get_settings()
    monkeypatch.setattr(settings, "app_env", environment)
    monkeypatch.setattr(settings, "teaching_auth_enabled", False)
    monkeypatch.setattr(settings, "question_import_auth_enabled", False)
    monkeypatch.setattr(settings, "question_import_secure_cookies", False)
    validate_startup_security()
    assert assets.client.get("/api/v1/assets/rational/diagram.svg").status_code == 200


def test_validation_errors_omit_nested_and_root_payload_secrets():
    secret = "NEVER_REFLECT_PASSWORD"
    errors = [
        {"type": "string_too_short", "loc": ("body", "password"), "msg": "String should have at least 12 characters",
         "input": secret, "ctx": {"min_length": 12}},
        {"type": "missing", "loc": ("body", "username"), "msg": "Field required",
         "input": {"credentials": {"password": secret, "pass": secret, "api_key": secret}, "token": secret}},
        {"type": "value_error", "loc": ("body",), "msg": "Invalid payload: " + secret,
         "input": {"password": secret}, "ctx": {"error": ValueError(secret)}},
    ]
    result = safe_validation_errors(errors)
    assert secret not in str(result)
    assert result[0]["loc"] == ("body", "password")
    assert result[0]["msg"] == "String should have at least 12 characters"
    assert result[1]["msg"] == "Field required"


def test_validation_exception_response_never_returns_password():
    from fastapi.exceptions import RequestValidationError
    from pydantic import BaseModel, Field

    class LoginInput(BaseModel):
        username: str
        password: str = Field(min_length=12)

    application = FastAPI()
    application.add_exception_handler(RequestValidationError, validation_exception_handler)

    # Explicit annotation assignment also works with deferred local annotations.
    def login(payload):
        return {"ok": True}

    login.__annotations__["payload"] = LoginInput
    application.post("/login")(login)
    response = TestClient(application).post("/login", json={"password": "secret123"})
    assert response.status_code == 422
    assert "secret123" not in response.text
    assert response.json()["details"][0]["loc"] == ["body", "username"]


def test_frozen_pdf_assets_are_read_locally_from_historical_urls(monkeypatch, assets):
    settings = get_settings()
    monkeypatch.setattr(settings, "public_asset_base_url", "http://backend:8000/assets")
    monkeypatch.setattr(settings, "web_asset_dir", assets.root)
    monkeypatch.setattr(settings, "public_teacher_asset_base_url", "http://backend:8000/assets/teacher")
    monkeypatch.setattr(settings, "teacher_asset_dir", assets.directories["teacher"])
    urls = [f"http://backend:8000/assets/{kind}/diagram.svg" for kind in ("rational", "expr", "teacher")]
    bundles = [{"view": {"items": [{"assets": [{"web_url": url} for url in urls]}]}}]
    local = assignment_export._asset_files(bundles)
    assert set(local) == set(urls)
    assert all(path.read_text(encoding="utf-8") == "<svg>shared diagram</svg>" for path in local.values())
    assert not assets.checks
