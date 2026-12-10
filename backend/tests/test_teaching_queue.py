"""Independent database connections and delayed offline adapters, never paid HTTP."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Condition, Event
from uuid import uuid4
import asyncio
import time

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.core.database import Base, engine
from app.models import (
    AnswerIdentityCall, AnswerUploadImage, AssessmentCall, AssessmentTask, Assignment, ImportTeacher,
    KnowledgePoint, PaperInstance, PaperInstanceItem, Question, SchoolClass, Student,
    VisionPageCall, VisionPageTask,
)
from app.schemas.answer_pages import CreatePageCollection
from app.schemas.answer_uploads import CreateAnswerUpload
from app.schemas.assessment import CreateAssessmentTask
from app.schemas.vision_pages import CreatePageVisionTasks
from app.services import answer_pages, answer_uploads, answer_upload_worker
from app.services import assessment, assessment_worker, vision_pages, vision_page_worker
from app.services.answer_card_artifacts import create_artifact
from app.services.assessment import now
from app.services.assessment_protocol import FakeEquivalenceAdapter
from app.services.teaching_queue import next_candidate
from app.services.vision_page_protocol import FakePageVisionAdapter
from tests.test_stage6_s3_pages import mutation, picture


@pytest.fixture
def parallel(monkeypatch):
    assert engine.url.database.endswith("_test")
    for name, value in {"stage6_enabled": True, "app_env": "test", "stage6_vision_provider": "fake",
        "stage6_equivalence_provider": "fake", "stage6_vision_concurrency": 6,
        "stage6_text_concurrency": 6, "stage6_per_teacher_concurrency": 2}.items():
        monkeypatch.setattr(get_settings(), name, value)
    schema = "teaching_queue_" + uuid4().hex
    with engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
    parallel_engine = create_engine(engine.url, connect_args={"options": f"-csearch_path={schema}"}, pool_size=12)
    factory = sessionmaker(bind=parallel_engine, expire_on_commit=False)
    try:
        Base.metadata.create_all(parallel_engine)
        yield factory
    finally:
        parallel_engine.dispose()
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


def enqueue(factory, teacher_count, lane, *, suffix=""):
    """Each teacher has a backlog, so teacher fairness differs from plain FIFO."""
    owners, task_ids = {}, []
    with factory.begin() as db:
        point = KnowledgePoint(code="parallel-kp" + suffix, name="fixture", chapter_code="parallel", chapter_name="parallel")
        db.add(point); db.flush()
        reference = {"kind": "group", "schema_version": "answer-units-v1", "items": [
            {"item_id": f"sub_{i}.blank_1", "subquestion_no": i, "blank_no": 1,
             "answer": "x+x", "answer_match_type": "latex_exact"} for i in range(1, 4)]}
        question = Question(original_qid="parallel-question" + suffix, schema_version="1", chapter_code="parallel",
            chapter_name="parallel", section="parallel", question_type="fill_blank", difficulty=1,
            main_knowledge_point_id=point.id, question_text="化简。", correct_answer=reference,
            reference_answer_raw="x+x", answer_match_type="group", answer_normalization_rule={},
            source_file="offline", source_question_number=1, source_review_status="reviewed", grading_readiness="machine_ready")
        db.add(question); db.flush()
        for index in range(teacher_count):
            teacher = ImportTeacher(username=f"parallel{suffix}_{index}", password_hash="offline-unused", is_admin=False, is_active=True)
            db.add(teacher); db.flush()
            school_class = SchoolClass(teacher_id=teacher.id, name="并发同名班级")
            db.add(school_class); db.flush()
            assignment = Assignment(teacher_id=teacher.id, class_id=school_class.id, title="并发同名作业", chapter_code="parallel")
            db.add(assignment); db.flush()
            for number in range(3):
                student = Student(teacher_id=teacher.id, student_code=f"S{number}", display_name="虚构学生",
                    class_id=school_class.id, class_name=school_class.name)
                db.add(student); db.flush()
                paper = PaperInstance(assignment_id=assignment.id, student_id=student.id, version_no=1,
                    status="draft", instance_code="QUEUE-" + uuid4().hex)
                db.add(paper); db.flush()
                item = PaperInstanceItem(paper_instance_id=paper.id, question_id=question.id, order_no=1,
                    question_snapshot={"question_type": "fill_blank", "question_text": "\n".join(
                        f"（{i}）化简x+x得________。" for i in range(1, 4))},
                    answer_snapshot=reference, answer_rule_snapshot={"answer_match_type": "group", "answer_normalization_rule": {}},
                    knowledge_point_snapshot={"id": point.code, "name": point.name}, selection_audit={"source_module": "required"})
                db.add(item); db.flush()
                paper.status, paper.published_at = "published", now()
                db.flush()
                if lane == "text":
                    task, _ = assessment.create_task(db, CreateAssessmentTask(paper_instance_item_id=item.id,
                        item_id="sub_1.blank_1", student_answer="2x"))
                    owners[task.request_payload["request_id"]] = teacher.id
                    task_ids.append(task.id)
                elif lane == "page":
                    artifact, _ = create_artifact(db, paper.id, 1)
                    view = answer_pages.create_collection(db, paper.id, artifact.id, CreatePageCollection(
                        artifact_code=artifact.artifact_code, instance_code=paper.instance_code, expected_version_no=1))
                    view = answer_pages.upload_image(db, paper.id, artifact.id, 1, mutation(view["revision_no"]), picture())
                    vision_pages.create_tasks(db, paper.id, artifact.id, CreatePageVisionTasks(
                        expected_collection_revision=view["revision_no"], expected_input_sha256=view["effective_input_sha256"],
                        reviewer="offline", reason="parallel queue test"))
                    task = db.scalar(select(VisionPageTask).where(VisionPageTask.collection_id == view["id"]))
                    owners[task.request_payload["request_id"]] = teacher.id
                    task_ids.append(task.id)
                elif number == 0:
                    batch = answer_uploads.create_batch(db, assignment.id, CreateAnswerUpload(operation_id=uuid4(),
                        expected_count=3, external_images_reviewed=True))
                    for photo_no in range(3):
                        answer_uploads.upload_image(db, assignment.id, batch["id"], photo_no, "offline.png",
                            picture((photo_no * 60, 20, 30)))
                    answer_uploads.start_batch(db, assignment.id, batch["id"])
                    for image in db.scalars(select(AnswerUploadImage).where(AnswerUploadImage.batch_id == batch["id"])):
                        owners[image.request_payload["request_id"]] = teacher.id
                        task_ids.append(image.id)
    return owners, task_ids


class DelayedAdapter:
    def __init__(self, owners, lane, capacity):
        self.owners, self.capacity = owners, capacity
        self.condition, self.release = Condition(), Event()
        self.running = self.peak = 0
        self.started = []
        self.delegate = {"text": FakeEquivalenceAdapter, "page": FakePageVisionAdapter,
            "identity": answer_upload_worker.FakeIdentityAdapter}[lane]()

    def invoke(self, request, **kwargs):
        with self.condition:
            self.running += 1
            self.peak = max(self.peak, self.running)
            self.started.append(self.owners[request["request_id"]])
            first_wave = len(self.started) <= self.capacity
            self.condition.notify_all()
        try:
            if first_wave:
                if not self.release.wait(timeout=15):
                    raise TimeoutError("Offline test did not release the first wave")
            else:
                time.sleep(.005)
            return self.delegate.invoke(request, **kwargs)
        finally:
            with self.condition:
                self.running -= 1


@pytest.mark.parametrize("teacher_count", [20, 30])
@pytest.mark.parametrize("lane", ["identity", "page", "text"])
def test_many_teachers_overlap_rotate_and_respect_shared_capacity(parallel, teacher_count, lane):
    factory, capacity = parallel, 6
    owners, task_ids = enqueue(factory, teacher_count, lane)
    worker = {"identity": answer_upload_worker, "page": vision_page_worker, "text": assessment_worker}[lane]
    adapter = DelayedAdapter(owners, lane, capacity)

    def drain():
        while worker.process_one(factory, adapter=adapter):
            pass

    with ThreadPoolExecutor(max_workers=capacity) as executor:
        futures = [executor.submit(drain) for _ in range(capacity)]
        try:
            with adapter.condition:
                assert adapter.condition.wait_for(lambda: len(adapter.started) >= capacity, timeout=12)
            # Six independent sessions have committed claims and are in their
            # adapters simultaneously, rather than completing six serial calls.
            assert adapter.peak == capacity
            assert worker.claim_one(factory) is None
            if lane != "text":
                with factory.begin() as db:
                    assert next_candidate(db, "page" if lane == "identity" else "identity", now()) is None
        finally:
            adapter.release.set()
        for future in futures:
            future.result(timeout=90)
    assert adapter.peak == capacity
    assert len(adapter.started) == teacher_count * 3
    assert len(set(adapter.started[:teacher_count])) == teacher_count, "An early teacher monopolized the queue"
    model = {"identity": AnswerUploadImage, "page": VisionPageTask, "text": AssessmentTask}[lane]
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(model).where(model.id.in_(task_ids), model.status.in_(["queued", "running"]))) == 0
        call_model = {"identity": AnswerIdentityCall, "page": VisionPageCall, "text": AssessmentCall}[lane]
        assert db.scalar(select(func.count()).select_from(call_model).where(call_model.status == "succeeded")) == teacher_count * 3


def test_teacher_limit_cancelled_http_slot_and_lease_recovery(parallel, monkeypatch):
    factory = parallel
    monkeypatch.setattr(get_settings(), "stage6_text_concurrency", 3)
    monkeypatch.setattr(get_settings(), "stage6_per_teacher_concurrency", 2)
    enqueue(factory, 1, "text")
    first, second = assessment_worker.claim_one(factory), assessment_worker.claim_one(factory)
    assert first and second and assessment_worker.claim_one(factory) is None
    with factory.begin() as db:
        task = db.get(AssessmentTask, first.task_id)
        task.status, task.lease_token, task.lease_until = "cancelled", None, None
    assert assessment_worker.claim_one(factory) is None, "Cancellation released an HTTP call that is still running"
    assessment_worker.finish(first, None, None, "MODEL_TIMEOUT", factory)
    third = assessment_worker.claim_one(factory)
    assert third
    with factory.begin() as db:
        task = db.get(AssessmentTask, second.task_id)
        task.lease_until = now() - timedelta(seconds=1)
    reclaimed = assessment_worker.claim_one(factory)
    assert reclaimed and reclaimed.task_id == second.task_id and reclaimed.token != second.token
    with factory() as db:
        assert db.get(AssessmentCall, second.call_id).status == "abandoned"


def test_identity_and_extraction_share_one_database_capacity(parallel, monkeypatch):
    monkeypatch.setattr(get_settings(), "stage6_vision_concurrency", 3)
    enqueue(parallel, 3, "identity", suffix="_identity")
    enqueue(parallel, 3, "page", suffix="_page")
    identity = answer_upload_worker.claim_one(parallel)
    page = vision_page_worker.claim_one(parallel)
    another = answer_upload_worker.claim_one(parallel)
    assert identity and page and another
    assert answer_upload_worker.claim_one(parallel) is None
    assert vision_page_worker.claim_one(parallel) is None
    answer_upload_worker.finish(identity, None, None, "MODEL_TIMEOUT", parallel)
    assert vision_page_worker.claim_one(parallel) is not None


def test_lifespan_configures_reserved_teaching_execution_capacity(monkeypatch):
    from app import main
    counts = {"stage6_text_workers": 4, "stage6_vision_workers": 5,
        "stage6_answer_upload_workers": 3, "stage6_grading_workers": 2}
    for name, value in counts.items():
        monkeypatch.setattr(get_settings(), name, value)
    executors = []

    async def teaching_loop(stop, executor):
        executors.append(executor)
        await stop.wait()

    async def other_loop(stop, *_args, **_kwargs):
        await stop.wait()

    for name in ("_assessment_loop", "_vision_page_loop", "_answer_upload_loop", "_assignment_grading_loop"):
        monkeypatch.setattr(main, name, teaching_loop)
    monkeypatch.setattr(main, "_question_import_loop", other_loop)
    monkeypatch.setattr(main, "_maintenance_loop", other_loop)

    async def run():
        async with main.lifespan(main.app):
            await asyncio.sleep(0)
            assert len(executors) == sum(counts.values())
            assert len(set(executors)) == 1
            from threading import current_thread
            name = await asyncio.get_running_loop().run_in_executor(executors[0], lambda: current_thread().name)
            assert name.startswith("teaching")
    asyncio.run(run())


@pytest.mark.parametrize("lane", ["identity", "page", "text"])
@pytest.mark.parametrize("flag", ["disabled", "password_reset"])
def test_inactive_accounts_pause_claims_and_reenable_resumes_pending_work(parallel, lane, flag):
    owners, _ = enqueue(parallel, 2, lane)
    paused = next(iter(owners.values()))
    worker = {"identity": answer_upload_worker, "page": vision_page_worker, "text": assessment_worker}[lane]
    with parallel.begin() as db:
        teacher = db.get(ImportTeacher, paused)
        if flag == "disabled": teacher.is_active = False
        else: teacher.password_reset_required = True
    claims = [worker.claim_one(parallel), worker.claim_one(parallel)]
    assert all(claims)
    assert worker.claim_one(parallel) is None  # The other teacher has reached its personal limit.
    model = {"identity": AnswerUploadImage, "page": VisionPageTask, "text": AssessmentTask}[lane]
    with parallel() as db:
        running = list(db.scalars(select(model).where(model.status == "running")))
        assert len(running) == 2
        assert all(owners[row.request_payload["request_id"]] != paused for row in running)
    with parallel.begin() as db:
        teacher = db.get(ImportTeacher, paused)
        teacher.is_active, teacher.password_reset_required = True, False
    assert worker.claim_one(parallel) is not None
