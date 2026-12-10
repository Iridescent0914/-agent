from uuid import uuid4

import pytest
from sqlalchemy import func, select

from app.core.database import SessionLocal, engine
from app.models import ImportTeacher, ImportTeacherSession, SchoolClass
from app.services.import_teacher_auth import hash_password, start_session, verify_password
from scripts.reset_admin_password import reset_existing_admin_password


@pytest.fixture
def db():
    assert engine.url.database.endswith("_test")
    with SessionLocal() as session:
        try:
            yield session
        finally:
            session.rollback()


def account(db, *, admin=True, active=True):
    row = ImportTeacher(username="reset_" + uuid4().hex[:12],
        password_hash=hash_password("previous-offline-password"),
        is_admin=admin, is_active=active)
    db.add(row)
    db.flush()
    return row


def test_reset_preserves_identity_ownership_and_other_teacher_sessions(db):
    admin, other = account(db), account(db, admin=False)
    classroom = SchoolClass(name="reset-check-" + uuid4().hex[:10], teacher_id=admin.id)
    db.add(classroom)
    for teacher in (admin, admin, other):
        start_session(db, teacher)
    db.flush()
    original_id = admin.id
    receipt = reset_existing_admin_password(db, username=admin.username.upper(),
        expected_id=original_id, password="new-offline-administrator-password")
    assert receipt["id"] == str(original_id)
    assert receipt["revoked_sessions"] == 2
    assert admin.id == original_id and classroom.teacher_id == original_id
    assert verify_password("new-offline-administrator-password", admin.password_hash)
    assert not verify_password("previous-offline-password", admin.password_hash)
    assert db.scalar(select(func.count()).select_from(ImportTeacherSession).where(
        ImportTeacherSession.teacher_id == other.id)) == 1
    assert db.get(SchoolClass, classroom.id).teacher_id == original_id


@pytest.mark.parametrize("reason", ["unknown", "wrong_id", "ordinary", "disabled", "weak"])
def test_identity_and_password_guards_do_not_modify_accounts_or_sessions(db, reason):
    teacher = account(db, admin=reason != "ordinary", active=reason != "disabled")
    original_hash = teacher.password_hash
    start_session(db, teacher)
    with pytest.raises(ValueError):
        reset_existing_admin_password(db,
            username="missing_" + uuid4().hex[:12] if reason == "unknown" else teacher.username,
            expected_id=uuid4() if reason == "wrong_id" else teacher.id,
            password="short" if reason == "weak" else "new-offline-administrator-password")
    assert teacher.password_hash == original_hash
    assert db.scalar(select(func.count()).select_from(ImportTeacherSession).where(
        ImportTeacherSession.teacher_id == teacher.id)) == 1
