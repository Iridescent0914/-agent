"""Create or reset a private-import teacher account.

Usage: python -m scripts.create_import_teacher USERNAME [--admin] [--credentials-file PATH]
The script generates a password and writes it only to a local file.
"""

import argparse
import os
import secrets
import uuid
from pathlib import Path

from sqlalchemy import delete, select

from app.core.database import SessionLocal
from app.models import ImportTeacher, ImportTeacherSession
from app.services.import_teacher_auth import hash_password, normalize_username


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("username")
    parser.add_argument("--admin", action="store_true")
    parser.add_argument("--credentials-file", type=Path, required=True)
    args = parser.parse_args()
    username = normalize_username(args.username)
    password = secrets.token_urlsafe(24)
    destination = args.credentials_file.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        raise SystemExit(f"Credentials file already exists: {destination}")
    with SessionLocal.begin() as db:
        teacher = db.scalar(select(ImportTeacher).where(ImportTeacher.username == username).with_for_update())
        if teacher is None:
            teacher = ImportTeacher(id=uuid.uuid4(), username=username,
                                    password_hash=hash_password(password),
                                    is_admin=args.admin, is_active=True)
            db.add(teacher)
            db.flush()
        else:
            teacher.password_hash = hash_password(password)
            teacher.password_reset_required = False
            teacher.auth_version += 1
            teacher.is_active = True
            if args.admin:
                teacher.is_admin = True
            db.execute(delete(ImportTeacherSession).where(ImportTeacherSession.teacher_id == teacher.id))
        from app.services.business_audit import record
        record(db, teacher, "account_cli_create_or_reset", "teacher", teacher.id,
               reason="维护人员通过本机命令创建或重置账号")
        fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(f"username={username}\npassword={password}\n")
    print(f"Account ready: {username}; credentials saved to {destination}")


if __name__ == "__main__":
    main()
