"""Teaching accounts, private classes and all descendant API resources."""
from uuid import UUID, uuid4
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.core.database import Base, engine, get_db
from app.main import app
from app.models import (Assignment, AssessmentCall, AssessmentInput, AssessmentTask, ImportTeacher, KnowledgePoint,
                        PaperInstance, Question, SchoolClass, Student)
from app.services.import_teacher_auth import hash_password, verify_password
from app.services.paper_snapshots import new_item, snapshot_payload
from app.services.assessment import now

PASSWORD = "teaching-offline-test-password"


@pytest.fixture
def scope(monkeypatch):
    assert engine.url.database.endswith("_test")
    monkeypatch.setattr(get_settings(), "teaching_auth_enabled", True)
    monkeypatch.setattr(get_settings(), "stage6_enabled", True)
    monkeypatch.setattr(get_settings(), "stage6_vision_provider", "fake")
    monkeypatch.setattr(get_settings(), "stage6_equivalence_provider", "fake")
    with engine.connect() as connection:
        transaction = connection.begin()
        factory = sessionmaker(bind=connection, expire_on_commit=False, join_transaction_mode="create_savepoint")
        with factory() as db:
            teachers = [ImportTeacher(username="teach_" + uuid4().hex[:12], password_hash=hash_password(PASSWORD),
                is_admin=admin, is_active=True) for admin in (False, False, True)]
            db.add_all(teachers)
            db.flush()
            accounts = [{"id": t.id, "username": t.username} for t in teachers]
            legacy = SchoolClass(name="历史班-" + uuid4().hex[:10])
            db.add(legacy); db.flush()
            legacy_id = legacy.id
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
        clients = [TestClient(app) for _ in accounts]
        try:
            yield factory, accounts, clients, legacy_id
        finally:
            for client in clients:
                client.close()
            app.dependency_overrides.pop(get_db, None)
            transaction.rollback()


def login(scope, index=0):
    client = scope[2][index]
    response = client.post("/api/v1/teaching-auth/login", json={
        "username": scope[1][index]["username"], "password": PASSWORD})
    assert response.status_code == 200, response.text
    return client


def classroom(client, name="相同班级名称"):
    response = client.post("/api/v1/classes", json={"name": name, "grade": "六年级", "school_year": "2026"})
    assert response.status_code == 201, response.text
    school_class = response.json()
    response = client.post("/api/v1/students", json={"class_id": school_class["id"],
        "student_code": "001", "display_name": "测试学生"})
    assert response.status_code == 201, response.text
    return school_class, response.json()


@pytest.mark.parametrize("path", ["/classes", "/students", "/analytics/classes", "/assignments",
    "/grading/queue", "/knowledge-points", "/students/00000000-0000-0000-0000-000000000001/profile",
    "/paper-instances/00000000-0000-0000-0000-000000000001/print-view",
    "/internal/stage6/status", "/internal/stage6/equivalence-tasks/00000000-0000-0000-0000-000000000001"])
def test_teaching_routes_require_login(scope, path):
    assert scope[2][0].get("/api/v1" + path).status_code == 401


def test_shared_identity_login_logout_origin_and_deactivated_account(scope):
    factory, accounts, _, _ = scope
    client = login(scope)
    assert client.get("/api/v1/teaching-auth/me").json()["id"] == str(accounts[0]["id"])
    assert client.get("/api/v1/import-auth/me").json()["id"] == str(accounts[0]["id"])
    assert client.post("/api/v1/classes", json={"name": "跨域"}, headers={"Origin": "https://other.invalid"}).status_code == 403
    assert client.post("/api/v1/teaching-auth/logout").status_code == 204
    assert client.get("/api/v1/classes").status_code == 401
    assert client.get("/api/v1/import-auth/me").status_code == 401
    assert client.post("/api/v1/teaching-auth/login", json={"username": accounts[0]["username"], "password": "wrong"}).status_code == 401
    login(scope)
    with factory() as db:
        db.get(ImportTeacher, accounts[0]["id"]).is_active = False
        db.commit()
    assert client.get("/api/v1/classes").status_code == 401


@pytest.mark.parametrize("prefix", ["import-auth", "teaching-auth"])
def test_registration_creates_shared_ordinary_identity_without_legacy_data(scope, prefix):
    client = scope[2][0]
    username = "signup_" + uuid4().hex[:12]
    response = client.post(f"/api/v1/{prefix}/register", json={"username": f" {username.upper()} ", "password": PASSWORD})
    assert response.status_code == 201, response.text
    teacher = response.json()
    assert teacher["username"] == username and teacher["is_admin"] is False
    assert not {"password", "password_hash"} & teacher.keys()
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/api/v1" in cookie
    for endpoint in ("import-auth", "teaching-auth"):
        assert client.get(f"/api/v1/{endpoint}/me").json()["id"] == teacher["id"]
    assert client.get("/api/v1/classes").json() == []
    assert client.get("/api/v1/students").json()["total"] == 0
    assert client.patch(f"/api/v1/classes/{scope[3]}", json={"name": "禁止修改历史班级"}).status_code == 404
    with scope[0]() as db:
        row = db.get(ImportTeacher, UUID(teacher["id"]))
        assert row.is_active and not row.is_admin
        assert row.password_hash != PASSWORD and verify_password(PASSWORD, row.password_hash)
    classroom(client)
    assert login(scope, 1).get("/api/v1/classes").json() == []
    assert client.post("/api/v1/import-auth/logout").status_code == 204
    assert client.get("/api/v1/teaching-auth/me").status_code == 401
    assert client.post("/api/v1/teaching-auth/login", json={"username": username.upper(), "password": PASSWORD}).status_code == 200


def test_duplicate_registration_preserves_account_password_and_current_session(scope):
    client = login(scope)
    with scope[0]() as db:
        original = db.get(ImportTeacher, scope[1][1]["id"]).password_hash
    response = client.post("/api/v1/import-auth/register", json={
        "username": scope[1][1]["username"].upper(), "password": "different-test-password"})
    assert response.status_code == 409 and "已存在" in response.json()["message"]
    assert "set-cookie" not in response.headers
    assert client.get("/api/v1/teaching-auth/me").json()["id"] == str(scope[1][0]["id"])
    with scope[0]() as db:
        assert db.get(ImportTeacher, scope[1][1]["id"]).password_hash == original
    login(scope, 1)


@pytest.mark.parametrize("payload", [
    {"username": "ab", "password": PASSWORD},
    {"username": "教师账号", "password": PASSWORD},
    {"username": "spaces inside", "password": PASSWORD},
    {"username": "a" * 41, "password": PASSWORD},
    {"username": "signup_valid", "password": "short"},
    {"username": "signup_valid", "password": "p" * 129},
    {"username": "signup_valid", "password": PASSWORD, "is_admin": True},
    {"username": "signup_valid", "password": PASSWORD, "is_active": True},
])
def test_invalid_registration_creates_no_account(scope, payload):
    with scope[0]() as db:
        before = db.scalar(select(func.count()).select_from(ImportTeacher))
    for prefix in ("import-auth", "teaching-auth"):
        response = scope[2][0].post(f"/api/v1/{prefix}/register", json=payload)
        assert response.status_code == 422, response.text
        assert "set-cookie" not in response.headers
    with scope[0]() as db:
        assert db.scalar(select(func.count()).select_from(ImportTeacher)) == before


def test_registration_checks_origin_and_reserves_admin(scope):
    client = scope[2][0]
    for prefix in ("import-auth", "teaching-auth"):
        assert client.post(f"/api/v1/{prefix}/register", json={"username": "admin", "password": PASSWORD}).status_code == 409
        assert client.post(f"/api/v1/{prefix}/register", json={"username": "cross_site", "password": PASSWORD},
            headers={"Origin": "https://other.invalid"}).status_code == 403
    assert client.get("/api/v1/teaching-auth/me").status_code == 401


def test_auth_cannot_be_disabled_in_production(scope, monkeypatch):
    monkeypatch.setattr(get_settings(), "teaching_auth_enabled", False)
    monkeypatch.setattr(get_settings(), "app_env", "production")
    assert scope[2][0].get("/api/v1/classes").status_code == 403


def test_same_class_names_codes_and_bulk_rename_are_isolated(scope):
    factory, accounts, _, legacy_id = scope
    a, b, admin = login(scope, 0), login(scope, 1), login(scope, 2)
    class_a, student_a = classroom(a)
    class_b, student_b = classroom(b)
    assert class_a["id"] != class_b["id"] and student_a["id"] != student_b["id"]
    assert [row["id"] for row in a.get("/api/v1/classes").json()] == [class_a["id"]]
    assert a.get("/api/v1/students").json()["total"] == 1
    assert b.get("/api/v1/students").json()["total"] == 1
    assert a.get(f"/api/v1/students/{student_b['id']}").status_code == 404
    assert a.get(f"/api/v1/students/{student_b['id']}/profile").status_code == 404
    assert a.patch(f"/api/v1/classes/{class_b['id']}", json={"name": "越权修改"}).status_code == 404
    assert a.delete(f"/api/v1/classes/{legacy_id}").status_code == 404
    assert [row["id"] for row in admin.get("/api/v1/classes").json()] == [str(legacy_id)]
    assert a.get("/api/v1/analytics/classes").json() == [{"class_name": "相同班级名称", "student_count": 1}]
    profile = a.get(f"/api/v1/students/{student_a['id']}/profile")
    assert profile.status_code == 200, profile.text
    renamed = a.patch(f"/api/v1/classes/{class_a['id']}", json={"name": "本教师改名"})
    assert renamed.status_code == 200, renamed.text
    assert b.get(f"/api/v1/students/{student_b['id']}").json()["class_name"] == "相同班级名称"
    with factory() as db:
        assert db.get(Student, UUID(student_a["id"])).teacher_id == accounts[0]["id"]
        assert db.get(SchoolClass, UUID(class_b["id"])).teacher_id == accounts[1]["id"]


def paper_fixture(scope, owner, class_id, student_id):
    factory = scope[0]
    with factory() as db:
        sample = db.scalar(select(Question).where(Question.grading_readiness == "machine_ready", Question.archived_at.is_(None)))
        assert sample is not None
        question = Question(original_qid="teaching-" + uuid4().hex, schema_version="1",
            chapter_code=sample.chapter_code, chapter_name=sample.chapter_name, grade=sample.grade,
            section=sample.section, question_type="fill_blank", difficulty=2, core_literacy=sample.core_literacy,
            main_knowledge_point_id=sample.main_knowledge_point_id,
            question_text="计算1+1=________。", correct_answer="2", reference_answer_raw="2",
            answer_match_type="numeric", answer_normalization_rule={}, source_file="offline",
            source_question_number=1, source_review_status="reviewed", grading_readiness="machine_ready")
        assignment = Assignment(teacher_id=owner, class_id=UUID(class_id), title="私有作业", chapter_code=sample.chapter_code)
        db.add_all([question, assignment]); db.flush()
        paper = PaperInstance(assignment_id=assignment.id, student_id=UUID(student_id), version_no=1,
            status="draft", instance_code="TEACH-" + uuid4().hex)
        db.add(paper); db.flush()
        item = new_item(paper_id=paper.id, order_no=1, payload=snapshot_payload(question), selection_audit={"source_module": "required"})
        db.add(item); db.flush()
        paper.status, paper.published_at = "published", now()
        assessment_input = AssessmentInput(paper_instance_item_id=item.id, item_id="answer", revision_no=1, snapshot={})
        db.add(assessment_input); db.flush()
        task = AssessmentTask(input_id=assessment_input.id, input_revision=1, kind="equivalence", dedup_key=uuid4().hex,
            snapshot={"paper_instance_id": str(paper.id)}, request_payload={}, provider="fake", model="offline",
            prompt_version="offline", policy_version="offline", status="queued", attempt_count=0,
            max_attempts=3, timeout_seconds=10, lease_seconds=30)
        db.add(task); db.flush()
        result = {"assignment": str(assignment.id), "paper": str(paper.id), "item": str(item.id), "task": str(task.id)}
        db.commit()
        return result


def test_papers_photos_tasks_exports_and_grades_cannot_cross_teachers(scope):
    a, b = login(scope, 0), login(scope, 1)
    class_a, student_a = classroom(a)
    classroom(b)
    ids = paper_fixture(scope, scope[1][0]["id"], class_a["id"], student_a["id"])
    assert a.get("/api/v1/assignments").json()["total"] == 1
    assert b.get("/api/v1/assignments").json()["total"] == 0
    progress = a.get(f"/api/v1/internal/stage6/assignments/{ids['assignment']}/grading/progress")
    assert progress.status_code == 200, progress.text
    assert progress.json()["total_count"] == 1
    assert progress.json()["jobs"][0]["paper_instance_id"] == str(ids["paper"])
    for path in (f"/assignments/{ids['assignment']}", f"/analytics/assignments/{ids['assignment']}",
        f"/paper-instances/{ids['paper']}", f"/paper-instances/{ids['paper']}/print-view",
        f"/paper-instances/{ids['paper']}/submission", f"/paper-instances/by-code/unused",
        f"/internal/stage6/paper-instances/{ids['paper']}/answer-card-artifacts",
        f"/internal/stage6/equivalence-tasks/{ids['task']}",
        f"/internal/stage6/assignments/{ids['assignment']}/grading",
        f"/internal/stage6/assignments/{ids['assignment']}/grading/progress",
        f"/internal/stage6/assignments/{ids['assignment']}/answer-uploads"):
        response = b.get("/api/v1" + path)
        assert response.status_code == 404, (path, response.text)
    assert b.post(f"/api/v1/assignments/{ids['assignment']}/export").status_code == 404
    verdict_url = f"/api/v1/paper-instances/{ids['paper']}/items/{ids['item']}/verdict"
    assert b.post(verdict_url, json={"operation_id": str(uuid4()), "is_correct": True}).status_code == 404
    assert b.get("/api/v1/grading/queue").json()["total"] == 0

    payload = {"student_id": student_a["id"], "idempotency_key": "teaching-" + uuid4().hex,
        "answers": [{"paper_instance_item_id": ids["item"], "order_no": 1, "response_status": "answered", "answer": "2"}]}
    response = a.post(f"/api/v1/paper-instances/{ids['paper']}/submissions/manual", json=payload)
    assert response.status_code == 201, response.text
    assert response.json()["summary"]["correct_count"] == 1
    submission_id = response.json()["submission_id"]
    assert b.get(f"/api/v1/submissions/{submission_id}").status_code == 404
    assert b.post(f"/api/v1/paper-instances/{ids['paper']}/submissions/manual", json=payload).status_code == 404
    replay = a.post(f"/api/v1/paper-instances/{ids['paper']}/submissions/manual", json=payload)
    assert replay.status_code == 201 and replay.json()["submission_id"] == submission_id
    profile = a.get(f"/api/v1/students/{student_a['id']}/profile")
    assert profile.status_code == 200, profile.text
    assert profile.json()["summary"]["valid_attempt_count"] == 1
    attempt = response.json()["items"][0]["attempt"]
    review = {"action": "confirm", "is_correct": False, "expected_revision_no": attempt["revision_no"],
        "actor": "forged-teacher-label", "reason": "联调核对改判"}
    assert b.patch(f"/api/v1/attempts/{attempt['id']}/review", json=review).status_code == 404
    changed = a.patch(f"/api/v1/attempts/{attempt['id']}/review", json=review)
    assert changed.status_code == 200, changed.text
    revisions = a.get(f"/api/v1/attempts/{attempt['id']}/revisions").json()
    assert max(revisions, key=lambda value: value["revision_no"])["operator_id"] == scope[1][0]["username"]


def test_foreign_class_in_creation_payload_is_rejected(scope):
    a, b = login(scope, 0), login(scope, 1)
    class_b, _ = classroom(b)
    response = a.post("/api/v1/students", json={"class_id": class_b["id"], "student_code": "foreign", "display_name": "拒绝"})
    assert response.status_code == 404


def test_assignment_creation_stamps_owner_and_rejects_foreign_students(scope):
    a, b = login(scope, 0), login(scope, 1)
    class_a, student_a = classroom(a)
    _, student_b = classroom(b)
    with scope[0]() as db:
        point = db.scalar(select(KnowledgePoint).where(KnowledgePoint.code == "math.g6.rational.kp.08_multiply_divide"))
        assert point is not None
        chapter, code = point.chapter_code, point.code
    payload = {"class_id": class_a["id"], "student_ids": [student_a["id"]],
        "title": "教师隔离创建测试", "idempotency_key": "teaching-create-" + uuid4().hex,
        "recommendation_parameters": {"chapter_code": chapter, "new_knowledge_point_codes": [code],
            "new_count": 1, "review_count": 0, "avoid_recent_days": 0, "max_knowledge_point_ratio": 1}}
    response = a.post("/api/v1/assignments", json=payload)
    assert response.status_code == 201, response.text
    assignment_id = response.json()["id"]
    with scope[0]() as db:
        assert db.get(Assignment, UUID(assignment_id)).teacher_id == scope[1][0]["id"]
    assert b.get(f"/api/v1/assignments/{assignment_id}").status_code == 404
    denied = a.post("/api/v1/assignments", json={**payload, "student_ids": [student_b["id"]],
        "idempotency_key": "teaching-denied-" + uuid4().hex})
    assert denied.status_code in {404, 422}, denied.text


def test_simultaneous_teacher_requests_keep_sessions_and_writes_separate(monkeypatch):
    assert engine.url.database.endswith("_test")
    monkeypatch.setattr(get_settings(), "teaching_auth_enabled", True)
    schema = "teaching_parallel_" + uuid4().hex
    with engine.begin() as db:
        db.execute(text(f'CREATE SCHEMA "{schema}"'))
    parallel_engine = create_engine(engine.url, connect_args={"options": f"-csearch_path={schema}"})
    factory = sessionmaker(bind=parallel_engine, expire_on_commit=False)
    clients = [TestClient(app), TestClient(app)]
    try:
        Base.metadata.create_all(parallel_engine)
        def database():
            with factory() as db:
                try:
                    yield db
                    db.commit()
                except Exception:
                    db.rollback()
                    raise

        app.dependency_overrides[get_db] = database
        barrier = Barrier(2)

        def work(index):
            client = clients[index]
            barrier.wait(timeout=10)
            assert client.post("/api/v1/teaching-auth/register", json={
                "username": ("parallel_a", "parallel_b")[index], "password": PASSWORD}).status_code == 201
            school_class, student = classroom(client, "并发同名班级")
            for _ in range(5):
                assert [row["id"] for row in client.get("/api/v1/classes").json()] == [school_class["id"]]
                listing = client.get("/api/v1/students").json()
                assert listing["total"] == 1 and listing["items"][0]["id"] == student["id"]
            return student["id"]

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(work, range(2)))
        assert results[0] != results[1]
        assert clients[0].get(f"/api/v1/students/{results[1]}").status_code == 404
        assert clients[1].get(f"/api/v1/students/{results[0]}").status_code == 404

        # Two independent transactions race for the same new username.
        def duplicate_signup(index):
            barrier.wait(timeout=10)
            return clients[index].post("/api/v1/import-auth/register", json={
                "username": "parallel_duplicate", "password": PASSWORD})

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(executor.map(duplicate_signup, range(2)))
        assert sorted(response.status_code for response in responses) == [201, 409]
        with factory() as db:
            assert db.scalar(select(func.count()).select_from(ImportTeacher).where(
                ImportTeacher.username == "parallel_duplicate")) == 1
        for index, response in enumerate(responses):
            current = clients[index].get("/api/v1/teaching-auth/me").json()
            assert current["username"] == ("parallel_duplicate" if response.status_code == 201 else ("parallel_a", "parallel_b")[index])
    finally:
        for client in clients:
            client.close()
        app.dependency_overrides.pop(get_db, None)
        parallel_engine.dispose()
        with engine.begin() as db:
            db.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


def test_global_accounting_does_not_cache_other_teachers_private_tasks(scope):
    from app.services.assessment_worker import budget_state
    from app.services.teaching_access import bind_principal
    a, b = login(scope, 0), login(scope, 1)
    classroom(a)
    class_b, student_b = classroom(b)
    ids = paper_fixture(scope, scope[1][1]["id"], class_b["id"], student_b["id"])
    with scope[0]() as db:
        task = db.get(AssessmentTask, UUID(ids["task"]))
        task.provider = "bailian"
        task.status = "succeeded"
        db.add(AssessmentCall(task_id=task.id, call_no=1, lease_token=uuid4(), status="succeeded",
            usage={"synthetic": False, "usage_status": "known", "cost_cny": 0}, started_at=now(), completed_at=now()))
        db.commit()
    with scope[0]() as db:
        bind_principal(db, db.get(ImportTeacher, scope[1][0]["id"]))
        assert db.get(AssessmentTask, UUID(ids["task"])) is None
        assert budget_state(db)["calls"] >= 1
        assert db.get(AssessmentTask, UUID(ids["task"])) is None
