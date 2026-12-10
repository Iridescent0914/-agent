"""Reset an existing administrator without replacing its identity or data.

Passwords are read with a hidden terminal prompt, never from command arguments.
The database name and existing administrator UUID must be explicitly supplied.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.core.database import SessionLocal, engine
from app.models import ImportTeacher, ImportTeacherSession
from app.services.import_teacher_auth import hash_password, normalize_username


def reset_existing_admin_password(
    db: Session, *, username: str, expected_id: UUID, password: str,
) -> dict[str, str | int]:
    """The caller commits; any identity mismatch fails before changing data."""

    normalized = normalize_username(username)
    teacher = db.scalar(select(ImportTeacher).where(
        ImportTeacher.username == normalized,
    ).with_for_update())
    if teacher is None:
        raise ValueError("目标管理员不存在；本命令不会新建或替换账号")
    if teacher.id != expected_id:
        raise ValueError("管理员 ID 与预期不一致，已拒绝修改")
    if not teacher.is_admin or not teacher.is_active:
        raise ValueError("目标必须是已启用的管理员；本命令不会授予权限或激活账号")
    encoded = hash_password(password)
    teacher.password_hash = encoded
    teacher.password_reset_required = False
    teacher.auth_version += 1
    from app.services.business_audit import record
    record(db, teacher, "administrator_cli_password_reset", "teacher", teacher.id,
           reason="维护人员通过本机命令重置管理员密码")
    removed = db.execute(delete(ImportTeacherSession).where(
        ImportTeacherSession.teacher_id == teacher.id,
    ))
    db.flush()
    return {
        "id": str(teacher.id), "username": teacher.username,
        "revoked_sessions": removed.rowcount,
    }


def _credentials_destination(path: Path, username: str) -> Path:
    if path.is_symlink():
        raise ValueError("凭据文件不能是符号链接")
    destination = path.resolve()
    if destination.exists():
        first_line = destination.read_text(encoding="utf-8").splitlines()[:1]
        if first_line != [f"username={username}"]:
            raise ValueError("现有凭据文件的账号不匹配，已拒绝覆盖")
    return destination


def _save_credentials(path: Path, username: str, password: str) -> None:
    """An explicitly requested private file; no credentials enter stdout."""

    destination = _credentials_destination(path, username)
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".admin-credentials-", dir=destination.parent)
    try:
        os.chmod(temporary, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            output.write(f"username={username}\npassword={password}\n")
        os.replace(temporary, destination)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _verify_login(base_url: str, username: str, password: str, expected_id: UUID) -> None:
    import httpx

    # Verification must never forward a newly supplied password to a remote host.
    target = urlsplit(base_url)
    if target.scheme not in {"http", "https"} or target.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("登录验证只允许本机服务地址")
    with httpx.Client(base_url=base_url.rstrip("/") + "/", timeout=15) as client:
        try:
            bootstrap = client.get("auth/me")
            if bootstrap.headers.get("X-CSRF-Token"):
                client.headers["X-CSRF-Token"] = bootstrap.headers["X-CSRF-Token"]
            response = client.post("auth/login", json={"username": username, "password": password})
            if response.headers.get("X-CSRF-Token"):
                client.headers["X-CSRF-Token"] = response.headers["X-CSRF-Token"]
            if response.status_code != 200 or response.json().get("id") != str(expected_id):
                raise ValueError("密码已修改，但 HTTP 登录验证未通过")
            for path in ("auth/me", "teaching-auth/me", "import-auth/me"):
                identity = client.get(path)
                if identity.status_code != 200 or identity.json().get("id") != str(expected_id):
                    raise ValueError("密码已修改，但跨模块会话验证未通过")
        finally:
            client.post("auth/logout", json={})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("username")
    parser.add_argument("--expected-database", required=True)
    parser.add_argument("--expected-id", required=True, type=UUID)
    parser.add_argument("--credentials-file", type=Path)
    parser.add_argument("--verify-local-api", help="Optional local API base URL for login verification")
    args = parser.parse_args()
    if engine.url.database != args.expected_database:
        raise SystemExit("实际数据库与预期不符，已拒绝修改")
    if not sys.stdin.isatty():
        raise SystemExit("改密需要支持隐藏输入的交互终端；Docker 请勿使用 -T")
    username = normalize_username(args.username)
    if args.credentials_file is not None:
        try:
            _credentials_destination(args.credentials_file, username)
        except ValueError as exc:
            raise SystemExit(str(exc)) from None
    if args.verify_local_api:
        target = urlsplit(args.verify_local_api)
        if target.scheme not in {"http", "https"} or target.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise SystemExit("登录验证只允许本机服务地址")
    password = getpass.getpass("New administrator password (hidden): ")
    if password != getpass.getpass("Confirm administrator password (hidden): "):
        raise SystemExit("两次密码不一致，未修改账号")
    try:
        with SessionLocal.begin() as db:
            receipt = reset_existing_admin_password(
                db, username=username, expected_id=args.expected_id, password=password,
            )
        print(f"Administrator reset: {receipt['username']}; id={receipt['id']}; "
              f"revoked_sessions={receipt['revoked_sessions']}")
        if args.credentials_file is not None:
            _save_credentials(args.credentials_file, username, password)
            print("Private credentials file updated.")
        if args.verify_local_api:
            _verify_login(args.verify_local_api, username, password, args.expected_id)
            print("HTTP login and shared module sessions verified; verification session logged out.")
    except ValueError as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
