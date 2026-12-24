"""Shared authentication and catalog permissions."""

from contextlib import ExitStack
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from io import BytesIO
from threading import Barrier, Event, Lock, Thread
import time
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from PIL import Image
import pytest
from pypdf import PdfWriter
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.core.database import engine, get_db
from app.main import app
from app.models import (
    Assignment, ExamPoint, ImportTeacher, PaperInstance, PaperInstanceItem,
    Question, SchoolClass, Student,
)
from app.services import import_teacher_auth
from app.services import question_relabel
from app.services import maintenance
from app.services.question_import_s2 import FLASH_MODEL
from app.models import (
    QuestionRelabelAttempt, QuestionRelabelJob, QuestionRelabelResult,
    QuestionRelabelReviewDraft,
)
from app.services.assets import (
    cleanup_orphan_teacher_assets, delete_teacher_asset_if_unreferenced,
    referenced_teacher_assets,
)
from app.services.paper_snapshots import new_item, snapshot_payload
from app.services.teaching_access import bind_principal


PASSWORD = "unified-offline-test-password"
_real_start_relabel_group = question_relabel._start_model_group


def _sleep_relabel_group(group, allowed):
    time.sleep(30)


def _quick_relabel_group(group, allowed):
    return {"suggestions": [{"item_id": group[0]["item_id"],
                              "main_exam_point_id": next(iter(allowed)), "uncertainty": None}],
            "missing": set(), "cost": 0.01, "error": None, "requested": True,
            "usage_unavailable": False, "failed_call_cost": None}


def _test_start_relabel_group(group, allowed):
    """Keep transactional tests' patched providers in the same Python process."""
    future = Future()

    def run():
        try:
            future.set_result(question_relabel._run_group(group, allowed))
        except BaseException as exc:
            future.set_exception(exc)
        finally:
            question_relabel.RELABEL_MAX_MODEL_THREADS.release()

    Thread(target=run, daemon=True).start()
    return future


@pytest.fixture
def scope(monkeypatch):
    assert engine.url.database.endswith("_test")
    settings = get_settings()
    monkeypatch.setattr(settings, "app_env", "test")
    monkeypatch.setattr(settings, "teaching_auth_enabled", True)
    monkeypatch.setattr(settings, "question_import_auth_enabled", True)
    monkeypatch.setattr(question_relabel, "_start_model_group", _test_start_relabel_group)
    with engine.connect() as connection:
        transaction = connection.begin()
        factory = sessionmaker(
            bind=connection, expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        monkeypatch.setattr(import_teacher_auth, "SessionLocal", factory)
        with factory() as db:
            teachers = [ImportTeacher(
                username="unified_" + uuid4().hex[:16],
                password_hash=import_teacher_auth.hash_password(PASSWORD),
                is_admin=is_admin, is_active=True,
            ) for is_admin in (False, False, True)]
            db.add_all(teachers)
            template = db.scalar(select(Question).where(
                Question.archived_at.is_(None),
                Question.grading_readiness == "machine_ready",
            ).order_by(Question.original_qid))
            assert template is not None
            values = {
                column.name: deepcopy(getattr(template, column.name))
                for column in Question.__table__.columns
                if column.name not in {
                    "id", "original_qid", "created_at", "updated_at",
                    "import_batch_id", "import_item_id", "archived_at", "archived_by",
                }
            }
            values.update(original_qid="unified-question-" + uuid4().hex, assets=[])
            question = Question(**values)
            db.add(question)
            db.flush()
            accounts = [{
                "id": teacher.id, "username": teacher.username,
                "is_admin": teacher.is_admin,
            } for teacher in teachers]
            question_id, knowledge_point_id = question.id, question.main_knowledge_point_id
            knowledge_code = question.main_knowledge_point.code
            default = db.scalar(select(ExamPoint).where(
                ExamPoint.knowledge_point_key == knowledge_code,
                ExamPoint.is_default.is_(True),
            ))
            assert default is not None
            default_id = default.id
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
        with ExitStack() as stack:
            clients = [TestClient(app) for _ in accounts]
            for client in clients:
                stack.callback(client.close)
            try:
                yield {
                    "factory": factory, "accounts": accounts, "clients": clients,
                    "question_id": question_id, "knowledge_point_id": knowledge_point_id,
                    "knowledge_code": knowledge_code, "default_id": default_id,
                }
            finally:
                app.dependency_overrides.pop(get_db, None)
                transaction.rollback()


def login(scope, index=0, prefix="auth"):
    client = scope["clients"][index]
    account = scope["accounts"][index]
    response = client.post(f"/api/v1/{prefix}/login", json={
        "username": account["username"], "password": PASSWORD,
    })
    assert response.status_code == 200, response.text
    return client


@pytest.mark.parametrize("path", [
    "/questions", "/questions/stats", "/questions/catalog",
    "/questions/literacy-dimensions", "/questions/{question_id}", "/exam-points/tree",
    "/exam-points/relabel-jobs",
    "/exam-points/relabel-jobs/00000000-0000-0000-0000-000000000000/results",
])
def test_shared_catalog_reads_require_login(scope, path):
    response = scope["clients"][0].get("/api/v1" + path.format(**scope))
    assert response.status_code == 401, response.text


TEACHER_WRITES = [
    ("POST", "/questions"),
    ("DELETE", "/questions/{question_id}"),
    ("POST", "/questions/assets"),
    ("DELETE", "/questions/assets/00000000000000000000000000000001.png"),
    ("PUT", "/questions/{question_id}"),
    ("PUT", "/questions/{question_id}/review-draft"),
    ("POST", "/questions/{question_id}/promote"),
    ("POST", "/questions/{question_id}/confirm-pool"),
    ("POST", "/questions/{question_id}/withdraw"),
    ("PUT", "/questions/{question_id}/exam-point"),
    ("POST", "/exam-points"),
    ("PUT", "/exam-points/{default_id}"),
    ("DELETE", "/exam-points/{default_id}"),
    ("POST", "/exam-points/relabel-jobs/00000000-0000-0000-0000-000000000000/results/{question_id}/confirm"),
    ("PUT", "/exam-points/relabel-jobs/00000000-0000-0000-0000-000000000000/drafts/{question_id}"),
    ("POST", "/exam-points/relabel-jobs/00000000-0000-0000-0000-000000000000/confirm-batch"),
    ("POST", "/exam-points/relabel-jobs/00000000-0000-0000-0000-000000000000/rerun-changed"),
]


@pytest.mark.parametrize("method,path", TEACHER_WRITES)
def test_teacher_writes_still_require_login(scope, method, path):
    url = "/api/v1" + path.format(**scope)
    response = scope["clients"][0].request(method, url, json={})
    assert response.status_code == 401, response.text


def test_ordinary_teachers_can_upload_and_archive_shared_question(scope):
    author = login(scope)
    peer = login(scope, 1)
    created = author.post("/api/v1/questions", json={
        "question_type": "fill_blank", "difficulty": 3,
        "question_text": f"教师单题上传 {uuid4().hex}：1+1=____。",
        "reference_answer_raw": "2",
        "main_knowledge_point_code": scope["knowledge_code"],
    })
    assert created.status_code == 201, created.text
    question_id = created.json()["id"]
    assert created.json()["reviewed_by"] == scope["accounts"][0]["username"]
    assert peer.get(f"/api/v1/questions/{question_id}").status_code == 200

    archived = peer.request("DELETE", f"/api/v1/questions/{question_id}", json={})
    assert archived.status_code == 200, archived.text
    assert archived.json()["deleted_id"] == question_id
    assert author.get(f"/api/v1/questions/{question_id}").status_code == 404
    with scope["factory"]() as db:
        question = db.get(Question, UUID(question_id))
        assert question.archived_at is not None
        assert question.archived_by == scope["accounts"][1]["username"]


def test_ordinary_teacher_reads_shared_questions_and_exam_points(scope):
    client = login(scope)
    question = client.get(f"/api/v1/questions/{scope['question_id']}")
    assert question.status_code == 200, question.text
    assert question.json()["id"] == str(scope["question_id"])
    assert client.get("/api/v1/questions").status_code == 200
    points = client.get("/api/v1/exam-points/knowledge/" + scope["knowledge_code"])
    assert points.status_code == 200, points.text
    assert str(scope["default_id"]) in {point["id"] for point in points.json()}


def test_ordinary_teacher_can_edit_and_withdraw_shared_question(scope):
    client = login(scope)
    actor = scope["accounts"][0]["username"]
    question_url = f"/api/v1/questions/{scope['question_id']}"
    before = client.get(question_url).json()
    point = client.post("/api/v1/exam-points", json={
        "knowledge_point_key": scope["knowledge_code"],
        "name": "teacher-assignment-" + uuid4().hex,
    })
    assert point.status_code == 201, point.text
    assigned = client.put(question_url + "/exam-point", json={
        "exam_point_id": point.json()["id"],
        "expected_review_revision": before["review_revision"],
    })
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["reviewed_by"] == actor
    assert assigned.json()["review_history"][-1]["reviewer"] == actor
    before = assigned.json()
    answer_items = [{
        "item_id": "sub_1.blank_1", "subquestion_no": 1, "blank_no": 1,
        "answer": "2", "answer_match_type": "numeric",
    }]
    edited = client.put(question_url, json={
        "expected_review_revision": before["review_revision"],
        "question_type": "fill_blank", "difficulty": 3,
        "question_text": f"普通教师编辑测试 {uuid4().hex}：1+1=____。",
        "reference_answer_raw": "2", "answer_items": answer_items,
        "main_knowledge_point_code": scope["knowledge_code"],
        "operator_name": "伪造管理员",
    })
    assert edited.status_code == 200, edited.text
    assert edited.json()["grading_readiness"] == "raw_answer_only"
    assert edited.json()["reviewed_by"] == actor
    confirmed = client.post(question_url + "/confirm-pool", json={
        "expected_review_revision": edited.json()["review_revision"],
    })
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["grading_readiness"] == "machine_ready"
    withdrawn = client.post(question_url + "/withdraw", json={
        "expected_review_revision": confirmed.json()["review_revision"],
        "reviewer_name": "伪造管理员",
    })
    assert withdrawn.status_code == 200, withdrawn.text
    assert withdrawn.json()["grading_readiness"] == "raw_answer_only"
    assert withdrawn.json()["reviewed_by"] == actor
    assert withdrawn.json()["review_history"][-1]["reviewer"] == actor


def test_ordinary_teacher_can_add_rename_and_delete_exam_point(scope):
    client = login(scope)
    created = client.post("/api/v1/exam-points", json={
        "knowledge_point_key": scope["knowledge_code"],
        "name": "教师新增考点-" + uuid4().hex,
    })
    assert created.status_code == 201, created.text
    point_id = created.json()["id"]
    renamed_name = "教师改名考点-" + uuid4().hex
    renamed = client.put(f"/api/v1/exam-points/{point_id}", json={"name": renamed_name})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["name"] == renamed_name
    assert client.delete(f"/api/v1/exam-points/{point_id}").status_code == 204


def test_ordinary_teacher_reviews_whole_bank_relabel_without_changing_pool_state(scope, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-key")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/v1")
    monkeypatch.setattr(settings, "question_import_s2_model", FLASH_MODEL)
    monkeypatch.setattr(question_relabel, "SessionLocal", scope["factory"])
    client = login(scope)
    point = client.post("/api/v1/exam-points", json={
        "knowledge_point_key": scope["knowledge_code"],
        "name": "relabel-target-" + uuid4().hex,
    })
    assert point.status_code == 201, point.text
    point_id = point.json()["id"]
    before = client.get(f"/api/v1/questions/{scope['question_id']}").json()
    started = client.post("/api/v1/exam-points/relabel-jobs", json={})
    assert started.status_code == 202, started.text
    job_id = UUID(started.json()["id"])
    assert started.json()["budget_cny"] == 20
    assert started.json()["total_count"] >= 1
    assert client.post("/api/v1/exam-points/relabel-jobs", json={}).status_code == 409

    # Keep the worker test small; the start endpoint above still snapshots the
    # actual full bank and current tree.
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, job_id)
        job.questions = [entry for entry in job.questions
                         if entry["item_id"] == str(scope["question_id"])]
        job.total_count = 1
        db.commit()

    class FakeProvider:
        last_response = None

        def suggest(self, group, allowed, images):
            assert point_id in allowed
            assert images[group[0]["item_id"]] == []
            return ([{"item_id": group[0]["item_id"], "main_exam_point_id": point_id,
                      "uncertainty": None}], {"estimated_cny": 0.01})

    monkeypatch.setattr(question_relabel, "QwenExamPointProvider", FakeProvider)
    assert question_relabel.process_one() is True
    result = client.get(f"/api/v1/exam-points/relabel-jobs/{job_id}")
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "completed"
    assert result.json()["updated_count"] == 1
    assert client.get(f"/api/v1/questions/{scope['question_id']}").json()["exam_point_id"] == before["exam_point_id"]
    review_url = f"/api/v1/exam-points/relabel-jobs/{job_id}/results"
    suggestions = client.get(review_url, params={
        "suggestion": "with_suggestion", "readiness": "machine_ready"})
    assert suggestions.status_code == 200, suggestions.text
    assert suggestions.json()["total"] == 1
    assert suggestions.json()["items"][0]["suggested_exam_point_id"] == point_id
    current_labels = suggestions.json()["items"][0]["current_labels"]
    suggested_labels = suggestions.json()["items"][0]["suggested_labels"]
    assert set(current_labels) == {"grade", "chapter", "section", "knowledge_point", "exam_point", "core_literacy"}
    assert set(suggested_labels) == set(current_labels)
    assert suggested_labels["exam_point"] == point.json()["name"]
    assert suggested_labels["grade"] == current_labels["grade"]
    assert suggestions.json()["items"][0]["status"] == "suggested"
    assert suggestions.json()["items"][0]["comparison"] == "different"
    assert client.get(review_url, params={
        "suggestion": "with_suggestion", "readiness": "machine_ready",
        "comparison": "different"}).json()["total"] == 1
    assert client.get(review_url, params={"comparison": "same"}).json()["total"] == 0
    assert client.get(review_url, params={"suggestion": "without_suggestion"}).json()["total"] == 0
    assert client.get(review_url, params={
        "suggestion": "with_suggestion", "readiness": "raw_answer_only"}).json()["total"] == 0
    assert client.get(review_url, params={"readiness": "invalid"}).status_code == 422
    assert client.get(review_url, params={"suggestion": "invalid"}).status_code == 422
    assert client.get(review_url, params={"comparison": "invalid"}).status_code == 422
    assert client.get(review_url, params={"status": "invalid"}).status_code == 422
    assert client.get(review_url, params={"status": "needs_manual"}).json()["total"] == 0
    assert client.post(review_url + f"/{scope['question_id']}/confirm", json={
        "exam_point_id": point_id, "question_type": "choice",
        "expected_review_revision": before["review_revision"],
    }).status_code == 422  # Relabel confirmation cannot accept a type change.
    original_allowed = question_relabel._allowed_exam_points

    def changed_catalog(db):
        points = original_allowed(db)
        points[point_id] = {**points[point_id], "section": "已修改的节"}
        return points

    monkeypatch.setattr(question_relabel, "_allowed_exam_points", changed_catalog)
    assert client.post(review_url + f"/{scope['question_id']}/confirm", json={
        "exam_point_id": point_id, "expected_review_revision": before["review_revision"],
    }).status_code == 409
    monkeypatch.setattr(question_relabel, "_allowed_exam_points", original_allowed)
    assert client.get(f"/api/v1/questions/{scope['question_id']}").json()["grading_readiness"] == "machine_ready"
    approved = client.post(review_url + f"/{scope['question_id']}/confirm", json={
        "exam_point_id": point_id, "expected_review_revision": before["review_revision"],
    })
    assert approved.status_code == 200, approved.text
    assert approved.json()["grading_readiness"] == before["grading_readiness"]
    confirmed_result = client.get(review_url, params={"suggestion": "with_suggestion"}).json()["items"][0]
    assert confirmed_result["status"] == "confirmed"
    assert confirmed_result["comparison"] == "same"
    assert client.get(review_url, params={"comparison": "same"}).json()["total"] == 1
    assert client.get(review_url, params={"comparison": "different"}).json()["total"] == 0
    after = client.get(f"/api/v1/questions/{scope['question_id']}").json()
    assert after["exam_point_id"] == point_id
    assert after["question_type"] == before["question_type"]
    assert after["difficulty"] == before["difficulty"]
    assert after["is_required"] == before["is_required"]
    assert after["correct_answer"] == before["correct_answer"]
    assert after["grading_readiness"] == before["grading_readiness"]
    assert after["review_history"][-1]["type"] == "ai_relabel_confirmed"
    assert after["review_history"][-1]["reviewer"] == scope["accounts"][0]["username"]

    restarted = client.post("/api/v1/exam-points/relabel-jobs", json={})
    assert restarted.status_code == 202, restarted.text
    history = client.get("/api/v1/exam-points/relabel-jobs", params={"page_size": 1})
    assert history.status_code == 200, history.text
    assert history.json()["total"] >= 2
    assert history.json()["items"][0]["id"] == restarted.json()["id"]
    assert client.get("/api/v1/exam-points/relabel-jobs", params={
        "page": 2, "page_size": 1}).json()["items"][0]["id"] == str(job_id)
    assert client.get(review_url).status_code == 200  # Historical results remain inspectable.
    obsolete_confirm = client.post(review_url + f"/{scope['question_id']}/confirm", json={
        "exam_point_id": point_id, "expected_review_revision": after["review_revision"],
    })
    assert obsolete_confirm.status_code == 409 and "取代" in obsolete_confirm.text
    obsolete_batch = client.post(f"/api/v1/exam-points/relabel-jobs/{job_id}/confirm-batch", json={
        "items": [{"question_id": str(scope["question_id"]), "exam_point_id": point_id,
                   "expected_review_revision": after["review_revision"]}],
    })
    assert obsolete_batch.status_code == 409 and "取代" in obsolete_batch.text
    obsolete_draft = client.put(f"/api/v1/exam-points/relabel-jobs/{job_id}/drafts/{scope['question_id']}", json={
        "selection": {}, "decision": "deferred", "expected_review_revision": after["review_revision"],
    })
    assert obsolete_draft.status_code == 409 and "取代" in obsolete_draft.text
    obsolete_rerun = client.post(f"/api/v1/exam-points/relabel-jobs/{job_id}/rerun-changed", json={})
    assert obsolete_rerun.status_code == 409 and "取代" in obsolete_rerun.text
    obsolete_resume = client.post(f"/api/v1/exam-points/relabel-jobs/{job_id}/resume", json={})
    assert obsolete_resume.status_code == 409 and "取代" in obsolete_resume.text
    with scope["factory"]() as db:
        second = db.get(QuestionRelabelJob, UUID(restarted.json()["id"]))
        second.questions = [entry for entry in second.questions
                            if entry["item_id"] == str(scope["question_id"])]
        second.total_count = 1
        changed = db.get(Question, scope["question_id"])
        changed.review_revision += 1  # Simulate a teacher edit after the snapshot.
        db.commit()
    assert question_relabel.process_one() is True
    skipped = client.get(f"/api/v1/exam-points/relabel-jobs/{second.id}").json()
    assert skipped["status"] == "completed"
    assert skipped["skipped_count"] == 1
    assert skipped["stale_count"] == 1
    assert skipped["over_limit_count"] == 0
    stale_url = f"/api/v1/exam-points/relabel-jobs/{second.id}/results"
    assert client.get(stale_url, params={"suggestion": "with_suggestion"}).json()["items"][0]["status"] == "stale"
    assert client.post(stale_url + f"/{scope['question_id']}/confirm", json={
        "exam_point_id": point_id, "expected_review_revision": after["review_revision"] + 1,
    }).status_code == 409
    assert client.get(f"/api/v1/questions/{scope['question_id']}").json()["review_revision"] == after["review_revision"] + 1

    with scope["factory"]() as db:
        pending_question = db.get(Question, scope["question_id"])
        pending_question.grading_readiness = "raw_answer_only"
        pending_question.review_revision += 1
        db.commit()

    class UncertainProvider:
        last_response = None

        def suggest(self, group, allowed, images):
            return ([{"item_id": group[0]["item_id"], "main_exam_point_id": None,
                      "uncertainty": "题干不足"}], {"estimated_cny": 0.01})

    monkeypatch.setattr(question_relabel, "QwenExamPointProvider", UncertainProvider)
    third = client.post("/api/v1/exam-points/relabel-jobs", json={})
    assert third.status_code == 202, third.text
    third_id = UUID(third.json()["id"])
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, third_id)
        job.questions = [entry for entry in job.questions
                         if entry["item_id"] == str(scope["question_id"])]
        job.total_count = 1
        db.commit()
    assert question_relabel.process_one() is True
    uncertain_url = f"/api/v1/exam-points/relabel-jobs/{third_id}/results"
    no_suggestion = client.get(uncertain_url, params={
        "suggestion": "without_suggestion", "readiness": "raw_answer_only"})
    assert no_suggestion.status_code == 200 and no_suggestion.json()["total"] == 1
    assert no_suggestion.json()["items"][0]["status"] == "needs_manual"
    assert no_suggestion.json()["items"][0]["suggested_exam_point_id"] is None
    assert client.get(uncertain_url, params={"status": "needs_manual"}).json()["total"] == 1
    assert client.get(uncertain_url, params={
        "status": "needs_manual", "suggestion": "without_suggestion"}).json()["total"] == 1
    uncertain_summary = client.get(f"/api/v1/exam-points/relabel-jobs/{third_id}").json()
    assert (uncertain_summary["unreadable_image_count"],
            uncertain_summary["model_uncertain_count"]) == (0, 1)
    assert no_suggestion.json()["items"][0]["suggested_labels"] is None
    assert no_suggestion.json()["items"][0]["current_labels"]["exam_point"] == point.json()["name"]
    assert no_suggestion.json()["items"][0]["comparison"] == "unavailable"
    assert client.get(uncertain_url, params={"comparison": "same"}).json()["total"] == 0
    assert client.get(uncertain_url, params={"comparison": "different"}).json()["total"] == 0
    assert client.get(uncertain_url, params={
        "suggestion": "without_suggestion", "readiness": "machine_ready"}).json()["total"] == 0
    current = client.get(f"/api/v1/questions/{scope['question_id']}").json()
    assert current["exam_point_id"] == point_id  # AI uncertainty never clears an existing label.
    def changed_literacy_catalog(db):
        points = original_allowed(db)
        points[point_id] = {**points[point_id], "core_competencies": ["changed"]}
        return points

    monkeypatch.setattr(question_relabel, "_allowed_exam_points", changed_literacy_catalog)
    assert client.post(uncertain_url + f"/{scope['question_id']}/confirm", json={
        "exam_point_id": point_id, "expected_review_revision": current["review_revision"],
    }).status_code == 409  # Manual selection must use the same frozen catalog.
    monkeypatch.setattr(question_relabel, "_allowed_exam_points", original_allowed)
    manually_confirmed = client.post(uncertain_url + f"/{scope['question_id']}/confirm", json={
        "exam_point_id": point_id, "expected_review_revision": current["review_revision"],
    })
    assert manually_confirmed.status_code == 200, manually_confirmed.text
    assert manually_confirmed.json()["grading_readiness"] == "raw_answer_only"
    manual_result = client.get(uncertain_url, params={"suggestion": "without_suggestion"}).json()
    assert manual_result["total"] == 1
    assert manual_result["items"][0]["status"] == "confirmed"
    assert client.get(uncertain_url, params={"suggestion": "with_suggestion"}).json()["total"] == 0

    fourth = client.post("/api/v1/exam-points/relabel-jobs", json={})
    assert fourth.status_code == 202, fourth.text
    fourth_id = UUID(fourth.json()["id"])
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, fourth_id)
        job.questions = [entry for entry in job.questions
                         if entry["item_id"] == str(scope["question_id"])]
        job.total_count = 1
        changed = db.get(Question, scope["question_id"])
        changed.review_revision += 1
        db.commit()
    assert question_relabel.process_one() is True
    stale_no_point_url = f"/api/v1/exam-points/relabel-jobs/{fourth_id}/results"
    stale_no_point = client.get(stale_no_point_url, params={"suggestion": "without_suggestion"}).json()
    assert stale_no_point["total"] == 1
    assert stale_no_point["items"][0]["status"] == "stale"
    assert client.get(f"/api/v1/exam-points/relabel-jobs/{fourth_id}").json()["uncertain_count"] == 0

    fifth = client.post("/api/v1/exam-points/relabel-jobs", json={})
    assert fifth.status_code == 202, fifth.text
    fifth_id = UUID(fifth.json()["id"])
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, fifth_id)
        job.questions = [entry for entry in job.questions
                         if entry["item_id"] == str(scope["question_id"])]
        job.total_count = 1
        db.commit()
    assert question_relabel.process_one() is True
    with scope["factory"]() as db:
        changed = db.get(Question, scope["question_id"])
        changed.review_revision += 1  # Edit after the model produced an uncertain result.
        db.commit()
    edited_url = f"/api/v1/exam-points/relabel-jobs/{fifth_id}/results"
    edited = client.get(edited_url, params={"suggestion": "without_suggestion"}).json()
    assert edited["items"][0]["status"] == "stale"
    assert client.post(edited_url + f"/{scope['question_id']}/confirm", json={
        "exam_point_id": point_id, "expected_review_revision": edited["items"][0]["review_revision"],
    }).status_code == 409


def test_other_teacher_must_explicitly_replace_unreviewed_relabel_job(scope, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-key")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/v1")
    monkeypatch.setattr(settings, "question_import_s2_model", FLASH_MODEL)
    first_teacher = login(scope, 0)
    second_teacher = login(scope, 1)
    url = "/api/v1/exam-points/relabel-jobs"
    started = first_teacher.post(url, json={})
    assert started.status_code == 202, started.text
    first_job_id = UUID(started.json()["id"])
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, first_job_id)
        job.status = "completed"
        result = db.scalar(select(QuestionRelabelResult).where(
            QuestionRelabelResult.job_id == first_job_id,
            QuestionRelabelResult.question_id == scope["question_id"]))
        result.status = "suggested"
        result.suggested_exam_point_id = scope["default_id"]
        db.commit()

    revision = first_teacher.get(f"/api/v1/questions/{scope['question_id']}").json()["review_revision"]
    draft_url = f"{url}/{first_job_id}/drafts/{scope['question_id']}"
    saved = first_teacher.put(draft_url, json={
        "selection": {}, "decision": "deferred", "expected_review_revision": revision,
    })
    assert saved.status_code == 200, saved.text
    latest = second_teacher.get(url + "/latest")
    assert latest.status_code == 200
    assert latest.json()["job"]["pending_review_count"] == 1
    assert latest.json()["job"]["requested_by"] == scope["accounts"][0]["username"]
    second_view = second_teacher.get(f"{url}/{first_job_id}/results",
                                     params={"suggestion": "with_suggestion"}).json()["items"]
    assert second_view[0]["draft"] is None  # Drafts belong to the account that saved them.
    blocked = second_teacher.post(url, json={})
    assert blocked.status_code == 409 and "待审核" in blocked.text
    assert second_teacher.post(url, json={"supersede_job_id": str(uuid4())}).status_code == 409
    assert second_teacher.get(url + "/latest").json()["job"]["id"] == str(first_job_id)

    replaced = second_teacher.post(url, json={"supersede_job_id": str(first_job_id)})
    assert replaced.status_code == 202, replaced.text
    assert replaced.json()["requested_by"] == scope["accounts"][1]["username"]
    assert first_teacher.get(f"{url}/{first_job_id}/results").json()["items"]
    old_results = first_teacher.get(f"{url}/{first_job_id}/results",
                                    params={"draft": "deferred"}).json()["items"]
    assert old_results[0]["draft"]["decision"] == "deferred"
    assert first_teacher.put(draft_url, json={
        "selection": {}, "decision": "ai", "expected_review_revision": revision,
    }).status_code == 409
    assert first_teacher.post(f"{url}/{first_job_id}/results/{scope['question_id']}/confirm", json={
        "exam_point_id": str(scope["default_id"]), "expected_review_revision": revision,
    }).status_code == 409


def test_relabel_history_retains_newest_30_and_seven_days(scope, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_relabel_retention_days", 7)
    monkeypatch.setattr(settings, "question_relabel_history_limit", 30)
    monkeypatch.setattr(maintenance, "SessionLocal", scope["factory"])
    now = datetime.now(timezone.utc)
    with scope["factory"]() as db:
        jobs = []
        for index in range(33):
            job = QuestionRelabelJob(
                requested_by="retention-teacher", status="completed", model=FLASH_MODEL,
                catalog={}, questions=[], total_count=0, budget_cny=20,
                created_at=now - (timedelta(days=8) if index == 32 else timedelta(hours=index)),
            )
            db.add(job)
            jobs.append(job)
        db.flush()
        for index in (0, 31, 32):
            db.add(QuestionRelabelResult(
                job_id=jobs[index].id, question_id=scope["question_id"],
                snapshot_revision=0, snapshot_fingerprint="0" * 64, status="suggested",
            ))
            db.add(QuestionRelabelReviewDraft(
                job_id=jobs[index].id, reviewer_key="retention-reviewer",
                question_id=scope["question_id"], review_revision=0,
                selection={}, decision="deferred",
            ))
        attempt = QuestionRelabelAttempt(
            job_id=jobs[32].id, worker_token=uuid4(), status="in_flight")
        db.add(attempt)
        db.commit()
        job_ids = [job.id for job in jobs]
        attempt_id = attempt.id

    assert maintenance.run_relabel_history_maintenance() == {"removed": 2}
    with scope["factory"]() as db:
        assert db.get(QuestionRelabelJob, job_ids[0]) is not None
        assert db.get(QuestionRelabelJob, job_ids[29]) is not None
        assert db.get(QuestionRelabelJob, job_ids[30]) is None
        assert db.get(QuestionRelabelJob, job_ids[31]) is None
        assert db.get(QuestionRelabelResult, (job_ids[31], scope["question_id"])) is None
        assert db.get(QuestionRelabelReviewDraft, (job_ids[31], "retention-reviewer", scope["question_id"])) is None
        assert db.get(QuestionRelabelJob, job_ids[32]) is not None
        attempt = db.get(QuestionRelabelAttempt, attempt_id)
        attempt.status = "unknown"
        db.commit()

    assert maintenance.run_relabel_history_maintenance() == {"removed": 0}
    with scope["factory"]() as db:
        db.get(QuestionRelabelAttempt, attempt_id).finished_at = now
        db.commit()
    assert maintenance.run_relabel_history_maintenance() == {"removed": 1}
    with scope["factory"]() as db:
        assert db.get(QuestionRelabelJob, job_ids[32]) is None
        assert db.get(QuestionRelabelAttempt, attempt_id) is None
        assert db.get(QuestionRelabelResult, (job_ids[0], scope["question_id"])) is not None
        assert question_relabel.prune_history(db, as_of=now + timedelta(days=9)) == 29
        assert db.get(QuestionRelabelJob, job_ids[0]) is not None  # Keep current task.
        db.commit()


def test_start_relabel_job_immediately_prunes_excess_history(scope, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-key")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/v1")
    monkeypatch.setattr(settings, "question_import_s2_model", FLASH_MODEL)
    monkeypatch.setattr(settings, "question_relabel_retention_days", 7)
    monkeypatch.setattr(settings, "question_relabel_history_limit", 30)
    now = datetime.now(timezone.utc)
    with scope["factory"]() as db:
        for index in range(30):
            db.add(QuestionRelabelJob(
                requested_by="old-teacher", status="completed", model=FLASH_MODEL,
                catalog={}, questions=[], total_count=0, budget_cny=20,
                created_at=now - timedelta(minutes=index + 1),
            ))
        db.commit()

    client = login(scope)
    started = client.post("/api/v1/exam-points/relabel-jobs", json={})
    assert started.status_code == 202, started.text
    history = client.get("/api/v1/exam-points/relabel-jobs?page=1&page_size=30")
    assert history.status_code == 200, history.text
    assert history.json()["total"] == 30
    assert history.json()["items"][0]["id"] == started.json()["id"]


def test_relabel_oversized_images_are_counted_separately_without_model_call(scope, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-key")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/v1")
    monkeypatch.setattr(settings, "question_import_s2_model", FLASH_MODEL)
    monkeypatch.setattr(question_relabel, "SessionLocal", scope["factory"])
    client = login(scope)
    started = client.post("/api/v1/exam-points/relabel-jobs", json={})
    assert started.status_code == 202, started.text
    job_id = UUID(started.json()["id"])
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, job_id)
        entry = next(entry for entry in job.questions
                     if UUID(entry["item_id"]) == scope["question_id"])
        job.questions = [{**entry, "asset_ids": [f"image-{index}" for index in range(13)]}]
        job.total_count = 1
        db.commit()

    class UnexpectedProvider:
        def suggest(self, group, allowed, images):
            raise AssertionError("Oversized input must not call the model")

    monkeypatch.setattr(question_relabel, "QwenExamPointProvider", UnexpectedProvider)
    assert question_relabel.process_one() is True
    summary = client.get(f"/api/v1/exam-points/relabel-jobs/{job_id}").json()
    assert (summary["stale_count"], summary["over_limit_count"], summary["skipped_count"]) == (0, 1, 1)
    assert (summary["unreadable_image_count"], summary["model_uncertain_count"]) == (0, 0)
    assert summary["calls"] == 0
    results = client.get(f"/api/v1/exam-points/relabel-jobs/{job_id}/results",
                         params={"suggestion": "without_suggestion"}).json()
    assert results["items"][0]["status"] == "needs_manual"
    assert "13 张" in results["items"][0]["uncertainty"]
    assert "12 张" in results["items"][0]["uncertainty"]


def test_relabel_unreadable_images_have_separate_count(scope, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-key")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/v1")
    monkeypatch.setattr(settings, "question_import_s2_model", FLASH_MODEL)
    monkeypatch.setattr(question_relabel, "SessionLocal", scope["factory"])
    client = login(scope)
    started = client.post("/api/v1/exam-points/relabel-jobs", json={})
    assert started.status_code == 202, started.text
    job_id = UUID(started.json()["id"])
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, job_id)
        job.questions = [entry for entry in job.questions
                         if UUID(entry["item_id"]) == scope["question_id"]]
        job.total_count = 1
        db.commit()

    def unreadable_images(group):
        item_id = group[0]["item_id"]
        return {item_id: []}, {item_id}

    class FakeProvider:
        last_response = None

        def suggest(self, group, allowed, images):
            return ([{"item_id": group[0]["item_id"],
                      "main_exam_point_id": str(scope["default_id"]),
                      "uncertainty": None}], {"estimated_cny": 0.01})

    monkeypatch.setattr(question_relabel, "_images", unreadable_images)
    monkeypatch.setattr(question_relabel, "QwenExamPointProvider", FakeProvider)
    assert question_relabel.process_one() is True
    summary = client.get(f"/api/v1/exam-points/relabel-jobs/{job_id}").json()
    assert (summary["uncertain_count"], summary["unreadable_image_count"],
            summary["model_uncertain_count"]) == (1, 1, 0)
    results_url = f"/api/v1/exam-points/relabel-jobs/{job_id}/results"
    assert client.get(results_url, params={"status": "needs_manual"}).json()["total"] == 1
    assert client.get(results_url, params={
        "status": "needs_manual", "suggestion": "with_suggestion"}).json()["total"] == 1
    assert client.get(results_url, params={
        "status": "needs_manual", "suggestion": "without_suggestion"}).json()["total"] == 0
    with scope["factory"]() as db:
        item = db.get(QuestionRelabelResult, (job_id, scope["question_id"]))
        assert item.status == "needs_manual"
        assert item.uncertainty == "题图不可读取，请人工核对"


def test_whole_bank_relabel_batch_confirmation_is_atomic(scope, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-key")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/v1")
    monkeypatch.setattr(settings, "question_import_s2_model", FLASH_MODEL)
    monkeypatch.setattr(question_relabel, "SessionLocal", scope["factory"])
    client = login(scope)
    point = client.post("/api/v1/exam-points", json={
        "knowledge_point_key": scope["knowledge_code"],
        "name": "batch-relabel-" + uuid4().hex,
    })
    assert point.status_code == 201, point.text
    point_id = point.json()["id"]
    with scope["factory"]() as db:
        original = db.get(Question, scope["question_id"])
        values = {
            column.name: deepcopy(getattr(original, column.name))
            for column in Question.__table__.columns
            if column.name not in {
                "id", "original_qid", "created_at", "updated_at",
                "import_batch_id", "import_item_id", "archived_at", "archived_by",
            }
        }
        second = Question(**values, original_qid="batch-relabel-" + uuid4().hex)
        db.add(second)
        db.commit()
        second_id = second.id
    question_ids = [scope["question_id"], second_id]
    before = [client.get(f"/api/v1/questions/{question_id}").json() for question_id in question_ids]
    started = client.post("/api/v1/exam-points/relabel-jobs", json={})
    assert started.status_code == 202, started.text
    job_id = UUID(started.json()["id"])
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, job_id)
        job.questions = [entry for entry in job.questions if UUID(entry["item_id"]) in question_ids]
        job.total_count = 2
        db.commit()

    class FakeProvider:
        last_response = None

        def suggest(self, group, allowed, images):
            return ([{"item_id": entry["item_id"], "main_exam_point_id": point_id,
                      "uncertainty": None} for entry in group], {"estimated_cny": 0.01})

    monkeypatch.setattr(question_relabel, "QwenExamPointProvider", FakeProvider)
    assert question_relabel.process_one() is True
    draft_url = f"/api/v1/exam-points/relabel-jobs/{job_id}/drafts"
    results_url = f"/api/v1/exam-points/relabel-jobs/{job_id}/results"
    first_draft = client.put(f"{draft_url}/{question_ids[0]}", json={
        "selection": {"examPointId": point_id}, "decision": "ai",
        "expected_review_revision": before[0]["review_revision"],
    })
    assert first_draft.status_code == 200, first_draft.text
    partial_draft = client.put(f"{draft_url}/{question_ids[1]}", json={
        "selection": {"gradeIndex": 0}, "decision": None,
        "expected_review_revision": before[1]["review_revision"],
    })
    assert partial_draft.status_code == 200, partial_draft.text
    own_rows = client.get(results_url, params={"reviewable": True}).json()["items"]
    assert {row["question_id"]: row["draft"]["decision"] for row in own_rows} == {
        str(question_ids[0]): "ai", str(question_ids[1]): None,
    }
    paged_rows = [client.get(results_url, params={
        "reviewable": True, "page": page, "page_size": 1,
    }).json()["items"][0] for page in (1, 2)]
    assert {row["question_id"] for row in paged_rows} == {str(question_id) for question_id in question_ids}
    assert all(row["draft"] is not None for row in paged_rows)
    other_teacher = login(scope, index=1)
    other_rows = other_teacher.get(results_url, params={"reviewable": True}).json()["items"]
    assert all(row["draft"] is None for row in other_rows)
    deferred = client.put(f"{draft_url}/{question_ids[1]}", json={
        "selection": {}, "decision": "deferred",
        "expected_review_revision": before[1]["review_revision"],
    })
    assert deferred.status_code == 200, deferred.text
    assert client.get(results_url, params={"reviewable": True, "draft": "deferred"}).json()["total"] == 1
    assert other_teacher.get(results_url, params={"reviewable": True, "draft": "deferred"}).json()["total"] == 0
    url = f"/api/v1/exam-points/relabel-jobs/{job_id}/confirm-batch"
    items = [{"question_id": str(question_id), "exam_point_id": point_id,
              "expected_review_revision": current["review_revision"]}
             for question_id, current in zip(question_ids, before)]
    assert client.post(url, json={"items": []}).status_code == 422
    assert client.post(url, json={"items": [items[0], items[0]]}).status_code == 422

    with scope["factory"]() as db:
        uncertain = db.get(QuestionRelabelResult, (job_id, second_id))
        uncertain.status = "needs_manual"
        uncertain.suggested_exam_point_id = None
        db.commit()
    reviewable = client.get(f"/api/v1/exam-points/relabel-jobs/{job_id}/results",
                            params={"reviewable": True, "suggestion": "without_suggestion"})
    assert reviewable.status_code == 200, reviewable.text
    assert [row["question_id"] for row in reviewable.json()["items"]] == [str(second_id)]
    assert "options" in reviewable.json()["items"][0]
    assert "assets" in reviewable.json()["items"][0]
    invalid_point = [items[0], {**items[1], "exam_point_id": str(uuid4())}]
    assert client.post(url, json={"items": invalid_point}).status_code == 422

    wrong_revision = [items[0], {**items[1], "expected_review_revision": items[1]["expected_review_revision"] + 1}]
    assert client.post(url, json={"items": wrong_revision}).status_code == 409
    assert client.get(f"/api/v1/exam-points/relabel-jobs/{job_id}").json()["confirmed_count"] == 0
    for question_id, current in zip(question_ids, before):
        assert client.get(f"/api/v1/questions/{question_id}").json()["exam_point_id"] == current["exam_point_id"]

    confirmed = client.post(url, json={"items": items})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["confirmed_count"] == 2
    assert client.get(f"/api/v1/exam-points/relabel-jobs/{job_id}").json()["confirmed_count"] == 2
    assert client.get(results_url, params={"draft": "deferred"}).json()["total"] == 0
    for question_id, current in zip(question_ids, before):
        updated = client.get(f"/api/v1/questions/{question_id}").json()
        assert updated["exam_point_id"] == point_id
        assert updated["grading_readiness"] == current["grading_readiness"]
        assert updated["question_type"] == current["question_type"]
        assert updated["difficulty"] == current["difficulty"]
        assert updated["is_required"] == current["is_required"]
        assert updated["review_history"][-1]["type"] == "ai_relabel_confirmed"


def test_relabel_batch_skips_changed_and_deleted_questions_then_reruns_only_changed(scope, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-key")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/v1")
    monkeypatch.setattr(settings, "question_import_s2_model", FLASH_MODEL)
    monkeypatch.setattr(question_relabel, "SessionLocal", scope["factory"])
    client = login(scope)
    point = client.post("/api/v1/exam-points", json={
        "knowledge_point_key": scope["knowledge_code"],
        "name": "partial-relabel-" + uuid4().hex,
    })
    assert point.status_code == 201, point.text
    point_id = point.json()["id"]
    with scope["factory"]() as db:
        original = db.get(Question, scope["question_id"])
        values = {column.name: deepcopy(getattr(original, column.name))
                  for column in Question.__table__.columns
                  if column.name not in {"id", "original_qid", "created_at", "updated_at",
                                         "import_batch_id", "import_item_id", "archived_at", "archived_by"}}
        changed = Question(**deepcopy(values), original_qid="changed-relabel-" + uuid4().hex)
        deleted = Question(**deepcopy(values), original_qid="deleted-relabel-" + uuid4().hex)
        db.add_all([changed, deleted])
        db.commit()
        changed_id, deleted_id = changed.id, deleted.id
    question_ids = [scope["question_id"], changed_id, deleted_id]
    before = [client.get(f"/api/v1/questions/{question_id}").json() for question_id in question_ids]
    started = client.post("/api/v1/exam-points/relabel-jobs", json={})
    assert started.status_code == 202, started.text
    job_id = UUID(started.json()["id"])
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, job_id)
        job.questions = [entry for entry in job.questions if UUID(entry["item_id"]) in question_ids]
        job.total_count = 3
        db.commit()

    calls = []

    class FakeProvider:
        last_response = None

        def suggest(self, group, allowed, images):
            calls.append([entry["item_id"] for entry in group])
            return ([{"item_id": entry["item_id"], "main_exam_point_id": point_id,
                      "uncertainty": None} for entry in group], {"estimated_cny": 0.01})

    monkeypatch.setattr(question_relabel, "QwenExamPointProvider", FakeProvider)
    assert question_relabel.process_one() is True
    assert client.get(f"/api/v1/exam-points/relabel-jobs/{job_id}").json()["status"] == "completed"
    with scope["factory"]() as db:
        edited = db.get(Question, changed_id)
        edited.question_text += "（教师已修改题干）"
        removed = db.get(Question, deleted_id)
        removed.archived_at = datetime.now(timezone.utc)
        removed.review_revision += 1
        db.commit()

    url = f"/api/v1/exam-points/relabel-jobs/{job_id}/confirm-batch"
    items = [{"question_id": str(question_id), "exam_point_id": point_id,
              "expected_review_revision": current["review_revision"]}
             for question_id, current in zip(question_ids, before)]
    confirmed = client.post(url, json={"items": items})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["confirmed_count"] == 1
    assert confirmed.json()["skipped_count"] == 2
    assert {item["reason"] for item in confirmed.json()["skipped"]} == {
        "question_changed", "question_deleted"}
    assert client.get(f"/api/v1/questions/{scope['question_id']}").json()["exam_point_id"] == point_id
    assert client.get(f"/api/v1/questions/{changed_id}").json()["exam_point_id"] == before[1]["exam_point_id"]

    rerun_url = f"/api/v1/exam-points/relabel-jobs/{job_id}/rerun-changed"
    rerun = client.post(rerun_url, json={"budget_cny": 20})
    assert rerun.status_code == 202, rerun.text
    assert rerun.json()["rerun_count"] == 1
    assert rerun.json()["removed_count"] == 1
    assert rerun.json()["total_count"] == 4
    assert client.post(rerun_url, json={"budget_cny": 20}).status_code == 409
    with scope["factory"]() as db:
        assert db.get(QuestionRelabelResult, (job_id, changed_id)).status == "pending"
        assert db.get(QuestionRelabelResult, (job_id, scope["question_id"])).status == "confirmed"
    assert question_relabel.process_one() is True
    assert calls[-1] == [str(changed_id)]
    assert client.get(f"/api/v1/exam-points/relabel-jobs/{job_id}").json()["status"] == "completed"
    refreshed = client.get(f"/api/v1/exam-points/relabel-jobs/{job_id}/results",
                           params={"suggestion": "with_suggestion"}).json()["items"]
    assert next(row for row in refreshed if row["question_id"] == str(changed_id))["status"] == "suggested"
    assert next(row for row in refreshed if row["question_id"] == str(deleted_id))["status"] == "stale"
    assert client.post(rerun_url, json={"budget_cny": 20}).status_code == 409


def test_whole_bank_relabel_runs_three_groups_in_parallel_and_reuses_completed_groups(scope, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-key")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/v1")
    monkeypatch.setattr(settings, "question_import_s2_model", FLASH_MODEL)
    monkeypatch.setattr(settings, "question_relabel_parallel_groups", 3)
    monkeypatch.setattr(question_relabel, "GROUP_SIZE", 1)
    monkeypatch.setattr(question_relabel, "SessionLocal", scope["factory"])
    client = login(scope)
    with scope["factory"]() as db:
        original = db.get(Question, scope["question_id"])
        values = {
            column.name: deepcopy(getattr(original, column.name))
            for column in Question.__table__.columns
            if column.name not in {
                "id", "original_qid", "created_at", "updated_at",
                "import_batch_id", "import_item_id", "archived_at", "archived_by",
            }
        }
        copies = [Question(**deepcopy(values), original_qid="parallel-relabel-" + uuid4().hex)
                  for _ in range(2)]
        db.add_all(copies)
        db.commit()
        question_ids = {scope["question_id"], *(question.id for question in copies)}
    started = client.post("/api/v1/exam-points/relabel-jobs", json={})
    assert started.status_code == 202, started.text
    job_id = UUID(started.json()["id"])
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, job_id)
        entries = [entry for entry in job.questions if UUID(entry["item_id"]) in question_ids]
        assert len(entries) == 3
        job.questions = entries
        job.total_count = 3
        db.commit()
    failed_id = entries[1]["item_id"]
    barrier = Barrier(3)

    class FirstProvider:
        last_response = None

        def suggest(self, group, allowed, images):
            barrier.wait(timeout=5)
            if group[0]["item_id"] == failed_id:
                raise ValueError("第二组模拟失败")
            return ([{"item_id": group[0]["item_id"],
                      "main_exam_point_id": str(scope["default_id"]), "uncertainty": None}],
                    {"estimated_cny": 0.01})

    monkeypatch.setattr(question_relabel, "QwenExamPointProvider", FirstProvider)
    assert question_relabel.process_one() is True
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, job_id)
        assert (job.status, job.cursor, job.calls, job.processed_count) == ("failed", 1, 3, 2)
        assert [db.get(QuestionRelabelResult, (job_id, UUID(entry["item_id"]))).status
                for entry in entries] == ["suggested", "pending", "suggested"]

    retried_ids = []

    class RetryProvider:
        last_response = None

        def suggest(self, group, allowed, images):
            retried_ids.append(group[0]["item_id"])
            return ([{"item_id": group[0]["item_id"],
                      "main_exam_point_id": str(scope["default_id"]), "uncertainty": None}],
                    {"estimated_cny": 0.01})

    monkeypatch.setattr(question_relabel, "QwenExamPointProvider", RetryProvider)
    assert client.post(f"/api/v1/exam-points/relabel-jobs/{job_id}/resume", json={}).status_code == 409
    resumed = client.post(f"/api/v1/exam-points/relabel-jobs/{job_id}/resume",
                          json={"acknowledge_unpriced_calls": True})
    assert resumed.status_code == 202, resumed.text
    assert question_relabel.process_one() is True
    assert retried_ids == [failed_id]
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, job_id)
        assert (job.status, job.cursor, job.calls, job.processed_count) == ("completed", 3, 4, 3)

    monkeypatch.setattr(settings, "question_relabel_max_calls", 2)

    class BudgetProvider:
        last_response = None

        def suggest(self, group, allowed, images):
            return ([{"item_id": group[0]["item_id"],
                     "main_exam_point_id": str(scope["default_id"]), "uncertainty": None}],
                    {"estimated_cny": 0.1})

    monkeypatch.setattr(question_relabel, "QwenExamPointProvider", BudgetProvider)
    assert client.post("/api/v1/exam-points/relabel-jobs", json={"budget_cny": 0}).status_code == 422
    limited = client.post("/api/v1/exam-points/relabel-jobs", json={
        "budget_cny": 0.2, "supersede_job_id": str(job_id),
    })
    assert limited.status_code == 202, limited.text
    limited_id = UUID(limited.json()["id"])
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, limited_id)
        job.questions = [entry for entry in job.questions if UUID(entry["item_id"]) in question_ids]
        job.total_count = 3
        db.commit()
    assert question_relabel.process_one() is True
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, limited_id)
        assert (job.status, job.cursor, job.calls, job.processed_count) == ("paused", 2, 2, 2)
        assert job.budget_cny == 0.2
    limited_url = f"/api/v1/exam-points/relabel-jobs/{limited_id}"
    assert client.get(limited_url).json()["can_resume"] is False
    monkeypatch.setattr(settings, "question_relabel_max_calls", 3)
    assert client.get(limited_url).json()["can_resume"] is True
    assert client.post(f"{limited_url}/resume", json={}).status_code == 409
    assert client.post(f"{limited_url}/resume", json={"budget_cny": 0.1}).status_code == 422
    resumed = client.post(f"{limited_url}/resume", json={"budget_cny": 0.3})
    assert resumed.status_code == 202, resumed.text
    assert resumed.json()["budget_cny"] == 0.3
    assert question_relabel.process_one() is True
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, limited_id)
        assert (job.status, job.cursor, job.calls, job.processed_count) == ("completed", 3, 3, 3)
        assert job.budget_cny == 0.3


def test_whole_bank_relabel_late_attempt_cannot_write_into_resumed_attempt(scope, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-key")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/v1")
    monkeypatch.setattr(settings, "question_import_s2_model", FLASH_MODEL)
    monkeypatch.setattr(question_relabel, "SessionLocal", scope["factory"])
    client = login(scope)
    started = client.post("/api/v1/exam-points/relabel-jobs", json={})
    assert started.status_code == 202, started.text
    job_id = UUID(started.json()["id"])
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, job_id)
        job.questions = [next(entry for entry in job.questions
                              if UUID(entry["item_id"]) == scope["question_id"])]
        job.total_count = 1
        db.commit()

    first_started, second_started = Event(), Event()
    release_first, release_second = Event(), Event()
    call_lock = Lock()
    call_count = 0

    class BlockingProvider:
        last_response = None

        def suggest(self, group, allowed, images):
            nonlocal call_count
            with call_lock:
                call_count += 1
                attempt = call_count
            started_event, release_event = ((first_started, release_first) if attempt == 1
                                            else (second_started, release_second))
            started_event.set()
            assert release_event.wait(timeout=15)
            return ([{"item_id": group[0]["item_id"],
                     "main_exam_point_id": str(scope["default_id"]), "uncertainty": None}],
                    {"estimated_cny": 0.01})

    monkeypatch.setattr(question_relabel, "QwenExamPointProvider", BlockingProvider)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            old_attempt = pool.submit(question_relabel.process_one)
            assert first_started.wait(timeout=15)
            with scope["factory"]() as db:
                job = db.get(QuestionRelabelJob, job_id)
                old_token = job.worker_token
                assert old_token is not None
                job.lease_until = datetime.now(timezone.utc) - timedelta(seconds=1)
                db.commit()
            assert question_relabel.process_one() is True
            with scope["factory"]() as db:
                job = db.get(QuestionRelabelJob, job_id)
                assert (job.status, job.worker_token, job.unpriced_calls) == ("failed", None, 1)
            assert client.post(f"/api/v1/exam-points/relabel-jobs/{job_id}/resume", json={}).status_code == 409
            resumed = client.post(f"/api/v1/exam-points/relabel-jobs/{job_id}/resume",
                                  json={"acknowledge_unpriced_calls": True})
            assert resumed.status_code == 202, resumed.text
            new_attempt = pool.submit(question_relabel.process_one)
            assert second_started.wait(timeout=15)
            with scope["factory"]() as db:
                job = db.get(QuestionRelabelJob, job_id)
                new_token = job.worker_token
                assert new_token is not None and new_token != old_token
            release_first.set()
            assert old_attempt.result(timeout=15) is True
            with scope["factory"]() as db:
                job = db.get(QuestionRelabelJob, job_id)
                result = db.get(QuestionRelabelResult, (job_id, scope["question_id"]))
                assert (job.status, job.worker_token, job.calls, job.processed_count) == (
                    "processing", new_token, 2, 0)
                assert (job.unpriced_calls, job.estimated_cny) == (0, 0.01)
                assert result.status == "pending"
            release_second.set()
            assert new_attempt.result(timeout=15) is True
            with scope["factory"]() as db:
                job = db.get(QuestionRelabelJob, job_id)
                result = db.get(QuestionRelabelResult, (job_id, scope["question_id"]))
                assert (job.status, job.worker_token, job.calls, job.processed_count) == (
                    "completed", None, 2, 1)
                assert (job.unpriced_calls, job.estimated_cny) == (0, 0.02)
                assert result.status == "suggested"
        finally:
            release_first.set()
            release_second.set()


def test_whole_bank_relabel_missing_usage_blocks_same_job_retry(scope, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-key")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/v1")
    monkeypatch.setattr(settings, "question_import_s2_model", FLASH_MODEL)
    monkeypatch.setattr(question_relabel, "SessionLocal", scope["factory"])
    client = login(scope)
    started = client.post("/api/v1/exam-points/relabel-jobs", json={})
    assert started.status_code == 202, started.text
    job_id = UUID(started.json()["id"])
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, job_id)
        job.questions = [next(entry for entry in job.questions
                              if UUID(entry["item_id"]) == scope["question_id"])]
        job.total_count = 1
        db.commit()

    class MissingUsageProvider:
        last_response = {"usage": {}}

        def suggest(self, group, allowed, images):
            return ([{"item_id": group[0]["item_id"],
                     "main_exam_point_id": str(scope["default_id"]), "uncertainty": None}],
                    {"estimated_cny": None})

    monkeypatch.setattr(question_relabel, "QwenExamPointProvider", MissingUsageProvider)
    assert question_relabel.process_one() is True
    job_url = f"/api/v1/exam-points/relabel-jobs/{job_id}"
    state = client.get(job_url).json()
    assert (state["status"], state["calls"], state["unpriced_calls"], state["can_resume"]) == (
        "failed", 1, 1, False)
    assert client.post(f"{job_url}/resume", json={"acknowledge_unpriced_calls": True}).status_code == 409


def test_whole_bank_relabel_renews_lease_while_model_is_running(scope, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-key")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/v1")
    monkeypatch.setattr(settings, "question_import_s2_model", FLASH_MODEL)
    monkeypatch.setattr(question_relabel, "SessionLocal", scope["factory"])
    monkeypatch.setattr(question_relabel, "RELABEL_HEARTBEAT_SECONDS", 0.05)
    client = login(scope)
    started = client.post("/api/v1/exam-points/relabel-jobs", json={})
    assert started.status_code == 202, started.text
    job_id = UUID(started.json()["id"])
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, job_id)
        job.questions = [next(entry for entry in job.questions
                              if UUID(entry["item_id"]) == scope["question_id"])]
        job.total_count = 1
        db.commit()

    model_started, release_model, heartbeat_seen = Event(), Event(), Event()
    original_extend = question_relabel._extend_lease

    def observed_extend(job_id, worker_token):
        extended = original_extend(job_id, worker_token)
        if extended:
            heartbeat_seen.set()
        return extended

    class BlockingProvider:
        last_response = None

        def suggest(self, group, allowed, images):
            model_started.set()
            assert release_model.wait(timeout=15)
            return ([{"item_id": group[0]["item_id"],
                     "main_exam_point_id": str(scope["default_id"]), "uncertainty": None}],
                    {"estimated_cny": 0.01})

    monkeypatch.setattr(question_relabel, "_extend_lease", observed_extend)
    monkeypatch.setattr(question_relabel, "QwenExamPointProvider", BlockingProvider)
    with ThreadPoolExecutor(max_workers=1) as pool:
        try:
            future = pool.submit(question_relabel.process_one)
            assert model_started.wait(timeout=15)
            assert heartbeat_seen.wait(timeout=15)
            with scope["factory"]() as db:
                job = db.get(QuestionRelabelJob, job_id)
                assert job.status == "processing" and job.worker_token is not None
            release_model.set()
            assert future.result(timeout=15) is True
        finally:
            release_model.set()


def test_whole_bank_relabel_timeout_stops_request_and_teacher_can_resume(scope, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "question_import_s2_enabled", True)
    monkeypatch.setattr(settings, "question_import_s2_api_key", "test-key")
    monkeypatch.setattr(settings, "question_import_s2_base_url", "https://example.invalid/v1")
    monkeypatch.setattr(settings, "question_import_s2_model", FLASH_MODEL)
    monkeypatch.setattr(settings, "question_relabel_round_timeout_seconds", 0.2)
    monkeypatch.setattr(question_relabel, "RELABEL_HEARTBEAT_SECONDS", 0.03)
    monkeypatch.setattr(question_relabel, "SessionLocal", scope["factory"])
    client = login(scope)
    started = client.post("/api/v1/exam-points/relabel-jobs", json={})
    assert started.status_code == 202, started.text
    job_id = UUID(started.json()["id"])
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, job_id)
        job.questions = [next(entry for entry in job.questions
                              if UUID(entry["item_id"]) == scope["question_id"])]
        job.total_count = 1
        db.commit()

    monkeypatch.setattr(question_relabel, "_start_model_group", lambda group, allowed:
                        _real_start_relabel_group(group, allowed, worker=_sleep_relabel_group))
    assert question_relabel.process_one() is True
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, job_id)
        result = db.get(QuestionRelabelResult, (job_id, scope["question_id"]))
        assert (job.status, job.worker_token, job.unpriced_calls, job.calls) == (
            "failed", None, 1, 1)
        assert result.status == "pending"
    assert client.post(f"/api/v1/exam-points/relabel-jobs/{job_id}/resume", json={}).status_code == 409
    resumed = client.post(f"/api/v1/exam-points/relabel-jobs/{job_id}/resume",
                          json={"acknowledge_unpriced_calls": True})
    assert resumed.status_code == 202, resumed.text
    monkeypatch.setattr(settings, "question_relabel_round_timeout_seconds", 10)
    monkeypatch.setattr(question_relabel, "_start_model_group", lambda group, allowed:
                        _real_start_relabel_group(group, allowed, worker=_quick_relabel_group))
    assert question_relabel.process_one() is True
    with scope["factory"]() as db:
        job = db.get(QuestionRelabelJob, job_id)
        result = db.get(QuestionRelabelResult, (job_id, scope["question_id"]))
        assert (job.status, job.calls, job.unpriced_calls, job.estimated_cny) == (
            "completed", 2, 1, 0.01)
        assert result.status == "suggested"


def test_ordinary_teacher_can_upload_and_remove_unused_question_image(scope, tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "teacher_asset_dir", tmp_path)
    client = login(scope)
    image = BytesIO()
    Image.new("RGB", (8, 8), "white").save(image, format="PNG")
    uploaded = client.post("/api/v1/questions/assets", files={
        "file": ("question.png", image.getvalue(), "image/png"),
    })
    assert uploaded.status_code == 201, uploaded.text
    filename = uploaded.json()["path"].split("/")[-1]
    deleted = client.delete(f"/api/v1/questions/assets/{filename}")
    assert deleted.status_code == 204, deleted.text


def test_ordinary_teacher_keeps_private_import_permissions(scope, tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "question_import_dir", tmp_path / "imports")
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    output = BytesIO()
    writer.write(output)
    owner, peer = login(scope), login(scope, 1)
    uploaded = owner.post(
        "/api/v1/question-imports", data={"source_mode": "questions_only"},
        files={"question_file": ("teacher.pdf", output.getvalue(), "application/pdf")},
    )
    assert uploaded.status_code == 201, uploaded.text
    batch_id = uploaded.json()["id"]
    assert owner.get(f"/api/v1/question-imports/{batch_id}").status_code == 200
    assert owner.get("/api/v1/question-imports/page").json()["items"][0]["id"] == batch_id
    assert peer.get(f"/api/v1/question-imports/{batch_id}").status_code == 404
    assert peer.get("/api/v1/question-imports/page").json()["total"] == 0


def test_admin_can_manage_shared_exam_points_and_archive_question(scope):
    client = login(scope, 2)
    created = client.post("/api/v1/exam-points", json={
        "knowledge_point_key": scope["knowledge_code"],
        "name": "administrator-exam-" + uuid4().hex,
    })
    assert created.status_code == 201, created.text
    point_id = created.json()["id"]
    renamed = client.put(f"/api/v1/exam-points/{point_id}", json={
        "name": "administrator-renamed-" + uuid4().hex,
    })
    assert renamed.status_code == 200, renamed.text
    question_url = f"/api/v1/questions/{scope['question_id']}"
    detail = client.get(question_url).json()
    assigned = client.put(question_url + "/exam-point", json={
        "exam_point_id": point_id,
        "expected_review_revision": detail["review_revision"],
    })
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["exam_point_id"] == point_id
    restored = client.put(question_url + "/exam-point", json={
        "exam_point_id": str(scope["default_id"]),
        "expected_review_revision": assigned.json()["review_revision"],
    })
    assert restored.status_code == 200, restored.text
    assert client.delete(f"/api/v1/exam-points/{point_id}").status_code == 204
    archived = client.request("DELETE", question_url, json={"operator_name": "管理员回归测试"})
    assert archived.status_code == 200, archived.text
    assert client.get(question_url).status_code == 404


def test_question_review_actor_comes_from_authenticated_admin(scope):
    client = login(scope, 2)
    actor = scope["accounts"][2]["username"]
    forged = "伪造的审核人"
    answer_items = [{
        "item_id": "sub_1.blank_1", "subquestion_no": 1, "blank_no": 1,
        "answer": "2", "answer_match_type": "numeric",
    }]
    created = client.post("/api/v1/questions", json={
        "question_type": "fill_blank", "difficulty": 3,
        "question_text": f"身份记录测试 {uuid4().hex}：1+1=____。",
        "reference_answer_raw": "2", "answer_items": answer_items,
        "main_knowledge_point_code": scope["knowledge_code"],
        "operator_name": forged,
    })
    assert created.status_code == 201, created.text
    question_id = created.json()["id"]
    assert created.json()["reviewed_by"] == actor
    assert created.json()["review_history"][-1]["reviewer"] == actor

    edited = client.put(f"/api/v1/questions/{question_id}", json={
        "expected_review_revision": created.json()["review_revision"],
        "question_type": "fill_blank", "difficulty": 3,
        "question_text": created.json()["question_text"] + " 请计算。",
        "reference_answer_raw": "2", "answer_items": answer_items,
        "main_knowledge_point_code": scope["knowledge_code"],
        "operator_name": forged,
    })
    assert edited.status_code == 200, edited.text
    assert edited.json()["reviewed_by"] == actor
    assert edited.json()["review_history"][-1]["reviewer"] == actor

    draft = client.put(f"/api/v1/questions/{question_id}/review-draft", json={
        "expected_review_revision": edited.json()["review_revision"],
        "reviewer_name": forged, "items": answer_items,
    })
    assert draft.status_code == 200, draft.text
    assert draft.json()["review_history"][-1]["reviewer"] == actor
    promoted = client.post(f"/api/v1/questions/{question_id}/promote", json={
        "expected_review_revision": draft.json()["review_revision"],
        "reviewer_name": forged, "items": answer_items,
    })
    assert promoted.status_code == 200, promoted.text
    assert promoted.json()["reviewed_by"] == actor
    assert promoted.json()["review_history"][-1]["reviewer"] == actor
    withdrawn = client.post(f"/api/v1/questions/{question_id}/withdraw", json={
        "expected_review_revision": promoted.json()["review_revision"],
        "reviewer_name": forged,
    })
    assert withdrawn.status_code == 200, withdrawn.text
    assert withdrawn.json()["review_history"][-1]["reviewer"] == actor
    confirmed = client.post(f"/api/v1/questions/{question_id}/confirm-pool", json={
        "expected_review_revision": withdrawn.json()["review_revision"],
    })
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["reviewed_by"] == actor
    assert confirmed.json()["review_history"][-1]["reviewer"] == actor
    archived = client.request("DELETE", f"/api/v1/questions/{question_id}", json={
        "operator_name": forged,
    })
    assert archived.status_code == 200, archived.text
    with scope["factory"]() as db:
        assert db.get(Question, UUID(question_id)).archived_by == actor


def test_admin_catalog_mutations_and_auth_reject_cross_origin(scope):
    client = login(scope, 2)
    headers = {"Origin": "https://untrusted.invalid"}
    assert client.post("/api/v1/exam-points", headers=headers, json={
        "knowledge_point_key": scope["knowledge_code"], "name": "cross-origin",
    }).status_code == 403
    for prefix in ("auth", "teaching-auth", "import-auth"):
        assert client.post(f"/api/v1/{prefix}/login", headers=headers, json={
            "username": scope["accounts"][2]["username"], "password": PASSWORD,
        }).status_code == 403
        assert client.post(f"/api/v1/{prefix}/logout", headers=headers).status_code == 403
    assert client.get("/api/v1/auth/me").status_code == 200


@pytest.mark.parametrize("prefix", ["auth", "teaching-auth", "import-auth"])
def test_auth_aliases_share_identity_cookie_and_logout(scope, prefix):
    client = login(scope, prefix=prefix)
    for other in ("auth", "teaching-auth", "import-auth"):
        response = client.get(f"/api/v1/{other}/me")
        assert response.status_code == 200, response.text
        assert response.json()["id"] == str(scope["accounts"][0]["id"])
        assert response.json()["is_admin"] is False
    canonical = client.get("/api/v1/auth/me").json()
    assert canonical["auth_enabled"] is True
    assert set(canonical) == {"id", "username", "is_admin", "auth_enabled", "session"}
    assert set(canonical["session"]) == {"session_id", "server_time", "idle_expires_at", "absolute_expires_at",
                                         "idle_timeout_seconds", "warning_seconds", "activity_throttle_seconds"}
    assert client.post("/api/v1/auth/logout").status_code == 204
    for other in ("auth", "teaching-auth", "import-auth"):
        assert client.get(f"/api/v1/{other}/me").status_code == 401
    assert client.get("/api/v1/questions").status_code == 401


def test_canonical_registration_reuses_shared_ordinary_account_rules(scope):
    client = scope["clients"][0]
    username = "canonical_signup_" + uuid4().hex[:12]
    registered = client.post("/api/v1/auth/register", json={
        "username": username, "password": PASSWORD,
    })
    assert registered.status_code == 201, registered.text
    identity = registered.json()
    assert identity["username"] == username
    assert identity["is_admin"] is False and identity["auth_enabled"] is True
    cookie = registered.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/api/v1" in cookie
    assert client.get("/api/v1/import-auth/me").json()["id"] == identity["id"]
    assert client.get("/api/v1/teaching-auth/me").json()["id"] == identity["id"]
    assert client.post("/api/v1/auth/register", json={
        "username": "admin", "password": PASSWORD,
    }).status_code == 409
    assert client.post("/api/v1/auth/register", json={
        "username": "forged_admin", "password": PASSWORD, "is_admin": True,
    }).status_code == 422


@pytest.mark.parametrize("disabled", ["teaching_auth_enabled", "question_import_auth_enabled"])
def test_either_disabled_auth_switch_fails_closed_in_production(scope, monkeypatch, disabled):
    client = login(scope)
    monkeypatch.setattr(get_settings(), "app_env", "production")
    monkeypatch.setattr(get_settings(), disabled, False)
    for path in ("/questions", "/classes", "/question-imports", "/auth/me", "/teaching-auth/me", "/import-auth/me"):
        response = client.get("/api/v1" + path)
        assert response.status_code == 403, (path, response.text)
    for prefix in ("auth", "teaching-auth", "import-auth"):
        assert client.post(f"/api/v1/{prefix}/login", json={
            "username": scope["accounts"][0]["username"], "password": PASSWORD,
        }).status_code == 403


def test_explicit_test_auth_bypass_remains_compatible(scope, monkeypatch):
    monkeypatch.setattr(get_settings(), "teaching_auth_enabled", False)
    monkeypatch.setattr(get_settings(), "question_import_auth_enabled", False)
    client = scope["clients"][0]
    assert client.get("/api/v1/auth/me").json()["auth_enabled"] is False
    assert client.get("/api/v1/questions").status_code == 200
    created = client.post("/api/v1/exam-points", json={
        "knowledge_point_key": scope["knowledge_code"], "name": "test-bypass-" + uuid4().hex,
    })
    assert created.status_code == 201, created.text


def test_asset_retention_scans_foreign_papers_without_exposing_them(scope, tmp_path, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "teacher_asset_dir", tmp_path)
    filename = uuid4().hex + ".png"
    source_path = "assets/teacher/" + filename
    target = tmp_path / filename
    target.write_bytes(b"historical-shared-question-image")
    with scope["factory"]() as db:
        school_class = SchoolClass(
            teacher_id=scope["accounts"][1]["id"], name="foreign-image-class-" + uuid4().hex,
        )
        db.add(school_class)
        db.flush()
        student = Student(
            teacher_id=school_class.teacher_id, class_id=school_class.id,
            class_name=school_class.name, student_code=uuid4().hex, display_name="foreign student",
        )
        assignment = Assignment(
            teacher_id=school_class.teacher_id, class_id=school_class.id,
            title="foreign historical paper", chapter_code="math.g6.rational",
        )
        db.add_all([student, assignment])
        db.flush()
        paper = PaperInstance(
            assignment_id=assignment.id, student_id=student.id,
            version_no=1, status="draft", edit_history=[], edit_revision=1,
        )
        db.add(paper)
        db.flush()
        question = db.get(Question, scope["question_id"])
        payload = snapshot_payload(question)
        payload["question_snapshot"]["assets"] = [{"path": source_path}]
        item = new_item(paper_id=paper.id, order_no=1, payload=payload, selection_audit=None)
        db.add(item)
        db.flush()
        item_id = item.id
        db.commit()

    with scope["factory"]() as db:
        bind_principal(db, db.get(ImportTeacher, scope["accounts"][2]["id"]))
        assert db.get(PaperInstanceItem, item_id) is None
        assert source_path in referenced_teacher_assets(db)
        assert db.get(PaperInstanceItem, item_id) is None
        assert cleanup_orphan_teacher_assets(db, now=datetime.now(timezone.utc) + timedelta(days=30)) == 0
        assert target.exists()
        with pytest.raises(RuntimeError, match="历史试卷引用"):
            delete_teacher_asset_if_unreferenced(db, source_path)
        assert target.exists()
