"""Assignment-first grading navigation, pagination and teacher isolation."""
from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import select

from app.models import Assignment, Attempt, PaperInstance, Student
from app.services.assessment import now
from tests.test_teaching_access import scope, login, classroom, paper_fixture


def test_batches_are_grouped_before_pagination_and_students_stay_in_the_batch(scope):
    a, b = login(scope, 0), login(scope, 1)
    class_a, first_student = classroom(a)
    class_b = a.post("/api/v1/classes", json={"name": "Another class"}).json()
    owner = scope[1][0]["id"]
    with scope[0]() as db:
        students = [db.get(Student, UUID(first_student["id"]))]
        students.extend(Student(teacher_id=owner, class_id=UUID(class_a["id"]),
            class_name=class_a["name"], student_code=f"BATCH-{n:03}", display_name=f"Student {n}")
            for n in range(1, 70))
        db.add_all(students); db.flush()
        batches = [Assignment(teacher_id=owner, class_id=UUID(class_id),
            title=f"Batch {n}", chapter_code="offline") for n, class_id in enumerate(
                [class_a["id"], class_a["id"], class_b["id"], class_a["id"]])]
        db.add_all(batches); db.flush()
        for n, assignment in enumerate(batches):
            for student in (students if n == 0 else students[:1]):
                db.add(PaperInstance(assignment_id=assignment.id, student_id=student.id,
                    version_no=1, status="draft" if n == 3 else "published",
                    published_at=None if n == 3 else now() - timedelta(days=n),
                    instance_code=uuid4().hex))
        ids = [str(row.id) for row in batches]
        db.commit()

    response = a.get("/api/v1/grading/assignments", params={"class_id": class_a["id"], "limit": 1})
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 2
    row = response.json()["items"][0]
    assert row["assignment_id"] == ids[0]
    assert row["student_count"] == row["paper_count"] == row["unsubmitted_count"] == 70
    assert row["needs_review_count"] == row["completed_count"] == row["history_count"] == 0
    second = a.get("/api/v1/grading/assignments", params={"class_id": class_a["id"], "offset": 1, "limit": 1})
    assert second.json()["total"] == 2 and second.json()["items"][0]["assignment_id"] == ids[1]
    assert a.get("/api/v1/grading/assignments", params={"class_id": class_b["id"]}).json()["total"] == 1

    first = a.get(f"/api/v1/grading/assignments/{ids[0]}", params={"limit": 50}).json()
    last = a.get(f"/api/v1/grading/assignments/{ids[0]}", params={"limit": 50, "offset": 50}).json()
    assert first["total"] == last["total"] == 70
    assert len(first["items"]) == 50 and len(last["items"]) == 20
    assert first["assignment_title"] == "Batch 0" and first["class_id"] == class_a["id"]
    rows = first["items"] + last["items"]
    assert len({row["paper_instance_id"] for row in rows}) == 70
    assert all(row["assignment_id"] == ids[0] for row in rows)
    assert b.get("/api/v1/grading/assignments").json() == {"items": [], "total": 0}
    assert b.get("/api/v1/grading/assignments", params={"class_id": class_a["id"]}).json()["total"] == 0
    assert b.get(f"/api/v1/grading/assignments/{ids[0]}").status_code == 404
    legacy_queue = a.get("/api/v1/grading/queue", params={"class_id": class_a["id"], "limit": 200}).json()
    assert legacy_queue["total"] == 71
    assert len([row for row in legacy_queue["items"] if row["assignment_id"] == ids[0]]) == 70
    assert a.get(f"/api/v1/grading/assignments/{uuid4()}").status_code == 404
    anonymous = scope[2][2]
    assert anonymous.get("/api/v1/grading/assignments").status_code == 401
    assert anonymous.get(f"/api/v1/grading/assignments/{ids[0]}").status_code == 401


def test_batch_counts_and_status_filters_include_submitted_history(scope):
    client = login(scope)
    school_class, student = classroom(client)
    ids = paper_fixture(scope, scope[1][0]["id"], school_class["id"], student["id"])
    submitted = client.post(f"/api/v1/paper-instances/{ids['paper']}/submissions/manual", json={
        "student_id": student["id"], "idempotency_key": uuid4().hex,
        "answers": [{"paper_instance_item_id": ids["item"], "order_no": 1,
                     "response_status": "answered", "answer": "2"}],
    })
    assert submitted.status_code == 201, submitted.text
    completed = client.get("/api/v1/grading/assignments", params={"status": "completed"})
    assert completed.status_code == 200, completed.text
    assert completed.json()["total"] == 1
    assert completed.json()["items"][0]["completed_count"] == 1
    with scope[0]() as db:
        old = db.get(PaperInstance, UUID(ids["paper"]))
        old.invalidated_at, old.invalidation_type = now(), "superseded"
        attempt = db.scalar(select(Attempt).where(Attempt.paper_instance_item_id == UUID(ids["item"])))
        attempt.grade_status, attempt.is_correct = "needs_review", None
        db.add(PaperInstance(assignment_id=old.assignment_id, student_id=old.student_id,
            version_no=2, status="published", published_at=now(), instance_code=uuid4().hex))
        # An invalidated paper without results is excluded, as in the student queue.
        db.add(PaperInstance(assignment_id=old.assignment_id, student_id=old.student_id,
            version_no=3, status="published", published_at=now(), instance_code=uuid4().hex,
            invalidated_at=now(), invalidation_type="withdrawn"))
        db.commit()
    url = "/api/v1/grading/assignments"
    for status in ("unsubmitted", "needs_review"):
        response = client.get(url, params={"status": status})
        assert response.status_code == 200, response.text
        assert response.json()["total"] == 1
        row = response.json()["items"][0]
        assert row["student_count"] == 1 and row["paper_count"] == 2
        assert row["unsubmitted_count"] == row["needs_review_count"] == row["history_count"] == 1
        assert row["completed_count"] == 0
    assert client.get(url, params={"status": "completed"}).json()["total"] == 0
    detail = client.get(f"{url}/{ids['assignment']}", params={"status": "needs_review"}).json()
    assert detail["total"] == 1 and detail["items"][0]["paper_instance_id"] == ids["paper"]
    assert detail["items"][0]["is_active"] is False
