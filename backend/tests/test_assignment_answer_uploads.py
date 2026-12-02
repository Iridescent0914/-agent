"""Assignment intake tests use an isolated DB and intercepted model requests."""
from copy import deepcopy
from datetime import timedelta
import json
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
import httpx
from pydantic import SecretStr
import pytest
from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.database import engine, get_db
from app.main import app
from app.models import (
    AnswerCardArtifact, AnswerIdentityCall, AnswerPageCollection, AnswerPageImage,
    AnswerUploadBatch, AnswerUploadImage, Assignment, PaperInstance, PaperInstanceItem, Student, Submission,
)
from app.schemas.answer_uploads import AnswerUploadAction, CreateAnswerUpload
from app.services import answer_uploads as service, answer_upload_worker as worker, answer_pages
from app.services.answer_card_artifacts import create_artifact
from app.services.assessment import AssessmentProblem, now
from app.services.assessment_protocol import canonical_json
from app.services.vision_bailian import BailianPageVisionAdapter, VisionProviderResult
from app.services.vision_budget import budget_state
from tests.test_stage6_s1 import context, protected_counts
from tests.test_stage6_s3_pages import picture, mutation
from tests.test_stage6_s3_vision_pages import prepared


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    assert engine.url.database.endswith("_test"), "batch upload tests require an isolated database"
    monkeypatch.setattr(get_settings(), "stage6_vision_provider", "fake")


@pytest.fixture
def real_context(context, monkeypatch):
    for name, value in {
        "stage6_vision_provider": "bailian", "stage6_vision_api_key": SecretStr("sk-offline-identity-only"),
        "stage6_vision_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "stage6_vision_model": "qwen3.8-flash", "stage6_vision_max_calls": 30,
        "stage6_vision_max_budget_cny": 2,
    }.items():
        monkeypatch.setattr(get_settings(), name, value)
    return context


def identity(paper, artifact, page_no=1):
    return {"instance_code": paper.instance_code, "version_no": paper.version_no,
            "artifact_code": artifact.artifact_code, "artifact_revision_no": artifact.revision_no,
            "layout_version": artifact.layout_version, "page_no": page_no, "total_pages": artifact.total_pages}


def create(context, photos=None, *, start=True, paper=None):
    db, factory, original, _, _ = context
    paper = paper or original
    photos = photos or [picture()]
    request = CreateAnswerUpload(operation_id=uuid4(), expected_count=len(photos), external_images_reviewed=True)
    view = service.create_batch(db, paper.assignment_id, request)
    batch_id = UUID(view["id"])
    for n, photo in enumerate(photos):
        service.upload_image(db, paper.assignment_id, batch_id, n, f"image-{n}.png", photo)
    if start:
        service.start_batch(db, paper.assignment_id, batch_id)
    db.commit()
    return db, factory, paper, batch_id


def transport(observed):
    def handle(req):
        body = json.loads(req.content)
        wire = json.loads(body["messages"][1]["content"][0]["text"])
        assert set(wire) == {"schema_version", "request_id"}
        assert wire["schema_version"] == "stage6-identity-request-v1"
        assert "PRIVATE_" not in req.content.decode()
        assert "sk-offline" not in req.content.decode()
        assert body["max_tokens"] <= 1024
        content = canonical_json({"schema_version": "stage6-identity-response-v1",
            "request_id": wire["request_id"], "observed_identity": observed})
        return httpx.Response(200, json={"usage": {"prompt_tokens": 300, "completion_tokens": 200},
            "choices": [{"finish_reason": "stop", "message": {"content": content}}]})
    return BailianPageVisionAdapter(service.configuration(), client=httpx.Client(transport=httpx.MockTransport(handle)))


def view(db, paper, batch_id):
    db.expire_all()
    return service.batch_view(db, paper.assignment_id, batch_id)


def second_paper(context, *, same_assignment=True):
    db, _, original, item, _ = context
    student = Student(student_code="BATCH-" + uuid4().hex[:16], display_name="PRIVATE_SECOND", class_name="test")
    db.add(student)
    assignment_id = original.assignment_id
    if not same_assignment:
        assignment = Assignment(title="另一份作业", chapter_code="s1")
        db.add(assignment); db.flush(); assignment_id = assignment.id
    db.flush()
    paper = PaperInstance(assignment_id=assignment_id, student_id=student.id, version_no=1,
        status="draft", instance_code="BATCH-" + uuid4().hex)
    db.add(paper); db.flush()
    db.add(PaperInstanceItem(paper_instance_id=paper.id, question_id=item.question_id, order_no=item.order_no,
        question_snapshot=deepcopy(item.question_snapshot), options_snapshot=deepcopy(item.options_snapshot),
        answer_snapshot=deepcopy(item.answer_snapshot), answer_rule_snapshot=deepcopy(item.answer_rule_snapshot),
        knowledge_point_snapshot=deepcopy(item.knowledge_point_snapshot), selection_audit={"source_module": "required"}))
    db.flush(); paper.status, paper.published_at = "published", now(); db.flush()
    artifact, _ = create_artifact(db, paper.id, paper.version_no)
    return paper, artifact


def test_upload_replay_seal_completeness_and_scope(context):
    db, _, paper, _, _ = context
    before = protected_counts(db)
    req = CreateAnswerUpload(operation_id=uuid4(), expected_count=2)
    batch = service.create_batch(db, paper.assignment_id, req)
    batch_id = UUID(batch["id"])
    assert service.create_batch(db, paper.assignment_id, req)["id"] == batch["id"]
    first = service.upload_image(db, paper.assignment_id, batch_id, 0, "x.png", picture())
    assert service.upload_image(db, paper.assignment_id, batch_id, 0, "x.png", picture())["reused"]
    with pytest.raises(AssessmentProblem, match="另一张"):
        service.upload_image(db, paper.assignment_id, batch_id, 0, "x.png", picture("red"))
    with pytest.raises(AssessmentProblem, match="未上传"):
        service.start_batch(db, paper.assignment_id, batch_id)
    with pytest.raises(AssessmentProblem): service.batch_view(db, uuid4(), batch_id)
    service.upload_image(db, paper.assignment_id, batch_id, 1, "y.png", picture("red"))
    started = service.start_batch(db, paper.assignment_id, batch_id)
    assert started["pending_count"] == 2 and started["status"] == "queued"
    assert service.start_batch(db, paper.assignment_id, batch_id)["pending_count"] == 2
    assert first["id"] and protected_counts(db) == before


def test_real_blind_identity_routes_to_existing_collection_without_grading(real_context):
    db, _, paper, _, _ = real_context
    artifact, _ = create_artifact(db, paper.id, 1)
    before = protected_counts(db)
    db, factory, paper, batch_id = create(real_context)
    assert worker.process_one(factory, transport(identity(paper, artifact)))
    result = view(db, paper, batch_id)
    assert result["status"] == "completed" and result["matched_count"] == 1
    collection = answer_pages.collection_view(db, paper.id, artifact.id)
    assert collection["collection_ready"] and collection["revision_no"] == 1
    stored = db.scalar(select(AnswerUploadImage).where(AnswerUploadImage.batch_id == batch_id))
    assert db.get(AnswerPageImage, stored.answer_page_image_id).image_sha256 == stored.image_sha256
    assert budget_state(db)["calls"] == 1 and budget_state(db)["estimated_cost_cny"] > 0
    assert protected_counts(db) == before
    assert not worker.process_one(factory)
    result = service.overview(db, paper.assignment_id)
    assert result["collected_student_count"] == 1
    assert str(artifact.id) in result["students"][0]["artifacts"][0]["recognition_url"]


def test_unordered_two_students_and_multiple_pages(real_context):
    db, factory, paper, artifact, _ = prepared(real_context, many=True, complete=False)
    other, other_artifact = second_paper((db, factory, paper, real_context[3], real_context[4]))
    targets = [(other, other_artifact, 1)] + [(paper, artifact, n) for n in reversed(range(1, artifact.total_pages + 1))]
    db, factory, _, batch_id = create(real_context, [picture((n * 50 % 255, 10, 40)) for n in range(len(targets))], paper=paper)
    before = protected_counts(db)
    for target, printed, number in targets:
        assert worker.process_one(factory, transport(identity(target, printed, number)))
    result = view(db, paper, batch_id)
    assert result["matched_count"] == len(targets)
    assert result["status"] == "completed"
    assert all(row["collected"] for row in service.overview(db, paper.assignment_id)["students"])
    assert protected_counts(db) == before


def test_identical_photos_share_one_call_and_reupload_reuses_identity(real_context):
    db, _, paper, _, _ = real_context
    artifact, _ = create_artifact(db, paper.id, 1)
    db, factory, paper, batch_id = create(real_context, [picture(), picture()])
    worker.process_one(factory, transport(identity(paper, artifact)))
    result = view(db, paper, batch_id)
    assert result["matched_count"] == result["duplicate_count"] == 1
    assert budget_state(db)["calls"] == 1
    assert answer_pages.collection_view(db, paper.id, artifact.id)["revision_no"] == 1
    _, _, _, again = create(real_context)
    assert worker.process_one(factory)  # cached identity; no transport called
    assert view(db, paper, again)["matched_count"] == 1
    assert budget_state(db)["calls"] == 1
    assert answer_pages.collection_view(db, paper.id, artifact.id)["revision_no"] == 1


def test_conflicting_photos_wait_for_explicit_choice(real_context):
    db, _, paper, _, _ = real_context
    artifact, _ = create_artifact(db, paper.id, 1)
    db, factory, paper, batch_id = create(real_context, [picture(), picture("red")])
    adapter = transport(identity(paper, artifact))
    worker.process_one(factory, adapter)
    assert answer_pages.collection_view(db, paper.id, artifact.id) is None
    worker.process_one(factory, adapter)
    result = view(db, paper, batch_id)
    assert result["attention_count"] == 2 and result["matched_count"] == 0
    assert answer_pages.collection_view(db, paper.id, artifact.id) is None
    first = result["images"][0]
    chosen = service.image_action(db, paper.assignment_id, batch_id, UUID(first["id"]), "use",
                                 AnswerUploadAction(expected_revision_no=first["revision_no"]))
    assert chosen["matched_count"] == 1 and chosen["ignored_count"] == 1
    assert chosen["status"] == "completed"
    assert answer_pages.collection_view(db, paper.id, artifact.id)["revision_no"] == 1


def test_existing_capture_is_preserved_until_explicit_replacement(real_context):
    db, factory, paper, artifact, old = prepared(real_context)
    db, factory, _, batch_id = create(real_context, [picture("red")])
    worker.process_one(factory, transport(identity(paper, artifact)))
    result = view(db, paper, batch_id)
    image = result["images"][0]
    assert image["error_code"] == "EXISTING_PAGE_CONFLICT"
    assert answer_pages.collection_view(db, paper.id, artifact.id)["pages"] == old["pages"]
    service.image_action(db, paper.assignment_id, batch_id, UUID(image["id"]), "use",
        AnswerUploadAction(expected_revision_no=image["revision_no"]))
    latest = answer_pages.collection_view(db, paper.id, artifact.id)
    assert latest["pages"] != old["pages"] and len(latest["history"]) == 2


@pytest.mark.parametrize("change,error", [
    ({"instance_code": None}, "IDENTITY_UNREADABLE"),
    ({"version_no": 2}, "PAGE_IDENTITY_MISMATCH"),
    ({"total_pages": 2, "page_no": 2}, "PAGE_IDENTITY_MISMATCH"),
    ({"artifact_code": "UNKNOWN"}, "ARTIFACT_NOT_FOUND"),
])
def test_unreadable_or_wrong_identity_never_guesses_a_target(real_context, change, error):
    db, _, paper, _, _ = real_context
    artifact, _ = create_artifact(db, paper.id, 1)
    db, factory, paper, batch_id = create(real_context)
    worker.process_one(factory, transport({**identity(paper, artifact), **change}))
    result = view(db, paper, batch_id)
    assert result["images"][0]["error_code"] == error
    assert result["matched_count"] == 0
    assert answer_pages.collection_view(db, paper.id, artifact.id) is None


def test_foreign_assignment_is_not_routed_or_exposed(real_context):
    db, _, paper, _, _ = real_context
    foreign, artifact = second_paper(real_context, same_assignment=False)
    db, factory, paper, batch_id = create(real_context)
    worker.process_one(factory, transport(identity(foreign, artifact)))
    row = view(db, paper, batch_id)["images"][0]
    assert row["error_code"] == "WRONG_ASSIGNMENT" and row["paper_instance_id"] is None
    assert answer_pages.collection_view(db, foreign.id, artifact.id) is None


def test_synthetic_observed_identity_cannot_assign_real_photos(context):
    db, _, paper, _, _ = context
    artifact, _ = create_artifact(db, paper.id, 1)
    db, factory, paper, batch_id = create(context)
    class FakeButPlausible:
        def invoke(self, request, **kwargs):
            return canonical_json({"schema_version": "stage6-identity-response-v1",
                "request_id": request["request_id"], "observed_identity": identity(paper, artifact)})
    worker.process_one(factory, FakeButPlausible())
    assert view(db, paper, batch_id)["images"][0]["error_code"] == "SIMULATED_RESULT"
    assert answer_pages.collection_view(db, paper.id, artifact.id) is None


def test_unknown_usage_stops_old_queue_and_explicit_retry_keeps_audit(real_context):
    db, _, paper, _, _ = real_context
    artifact, _ = create_artifact(db, paper.id, 1)
    db, factory, paper, batch_id = create(real_context, [picture(), picture("red")])
    class Unknown:
        def invoke(self, request, **kwargs):
            return VisionProviderResult(None, None, {"usage_status": "unknown", "cost_cny": None}, "MODEL_TIMEOUT")
    worker.process_one(factory, Unknown())
    assert worker.process_one(factory)  # second image stopped before HTTP
    assert worker.process_one(factory)  # finalize failed batch
    result = view(db, paper, batch_id)
    assert [i["error_code"] for i in result["images"]] == ["MODEL_TIMEOUT", "MODEL_USAGE_UNKNOWN"]
    first = result["images"][0]
    service.image_action(db, paper.assignment_id, batch_id, UUID(first["id"]), "retry",
        AnswerUploadAction(expected_revision_no=first["revision_no"]))
    db.commit()
    worker.process_one(factory, transport(identity(paper, artifact)))
    assert view(db, paper, batch_id)["matched_count"] == 1
    assert budget_state(db)["calls"] == 2 and budget_state(db)["unknown_calls"] == 1


def test_cancelled_inflight_output_is_audited_without_routing(real_context):
    db, _, paper, _, _ = real_context
    artifact, _ = create_artifact(db, paper.id, 1)
    db, factory, paper, batch_id = create(real_context)
    claim = worker.claim_one(factory)
    service.cancel_batch(db, paper.assignment_id, batch_id); db.commit()
    worker.finish(claim, "retained response", {"observed_identity": identity(paper, artifact)}, None, factory,
        usage={"usage_status": "known", "cost_cny": .001})
    result = view(db, paper, batch_id)
    assert result["status"] == "cancelled" and result["matched_count"] == 0
    assert db.get(AnswerIdentityCall, claim.call_id).status == "late"
    assert answer_pages.collection_view(db, paper.id, artifact.id) is None
    assert budget_state(db)["calls"] == 1


def test_shared_vision_budget_counts_identity_reservations(real_context, monkeypatch):
    from app.services import vision_pages, vision_page_worker
    from tests.test_stage6_s3_vision_pages import request
    db, factory, paper, artifact, collection = prepared(real_context)
    _, _, _, batch_id = create(real_context, [picture("red")])
    monkeypatch.setattr(get_settings(), "stage6_vision_max_calls", 1)
    claim = worker.claim_one(factory)
    assert isinstance(claim, worker.Claim)
    vision_pages.create_tasks(db, paper.id, artifact.id, request(collection).model_copy(update={"external_images_reviewed": True}))
    db.commit()
    assert vision_page_worker.claim_one(factory) is None
    assert budget_state(db)["calls"] == 1
    service.cancel_batch(db, paper.assignment_id, batch_id)


def test_expired_images_are_unavailable_and_purged_without_changing_grades(context):
    db, _, paper, batch_id = create(context, start=False)
    before = protected_counts(db)
    image = db.scalar(select(AnswerUploadImage).where(AnswerUploadImage.batch_id == batch_id))
    image.retention_until = now() - timedelta(seconds=1); db.flush()
    with pytest.raises(AssessmentProblem) as exc:
        service.read_image(db, paper.assignment_id, batch_id, image.id)
    assert exc.value.status_code == 410
    assert service.purge_expired_upload_images(db) == 1
    assert image.image_data is None and image.purged_at is not None
    assert protected_counts(db) == before


def test_batch_call_limit_is_checked_before_start_and_can_be_increased(real_context, monkeypatch):
    db, _, paper, batch_id = create(real_context, [picture(), picture("red")], start=False)
    monkeypatch.setattr(get_settings(), "stage6_vision_max_calls", 1)
    with pytest.raises(AssessmentProblem, match="需要识别 2 张"):
        service.start_batch(db, paper.assignment_id, batch_id)
    assert service.batch_view(db, paper.assignment_id, batch_id)["status"] == "uploading"
    assert db.scalar(select(func.count()).select_from(AnswerIdentityCall)) == 0
    monkeypatch.setattr(get_settings(), "stage6_vision_max_calls", 10)
    assert service.start_batch(db, paper.assignment_id, batch_id)["pending_count"] == 2


def test_two_claims_are_distinct_and_a_reclaimed_lease_rejects_late_output(context):
    db, factory, paper, batch_id = create(context, [picture(), picture("red")])
    one, two = worker.claim_one(factory), worker.claim_one(factory)
    assert one.image_id != two.image_id and one.call_id != two.call_id
    assert worker.claim_one(factory) is None
    db.expire_all()
    expired = db.get(AnswerUploadImage, one.image_id)
    expired.lease_until = now() - timedelta(seconds=1); db.commit()
    reclaimed = worker.claim_one(factory)
    assert reclaimed.image_id == one.image_id and reclaimed.token != one.token
    worker.finish(one, "late old call", {"observed_identity": {}}, None, factory)
    db.expire_all()
    assert db.get(AnswerIdentityCall, one.call_id).status == "late"
    current = db.get(AnswerUploadImage, one.image_id)
    assert current.status == "running" and current.lease_token == reclaimed.token
    assert current.observed_identity is None


def test_invalidated_paper_is_rechecked_after_the_provider_returns(real_context):
    db, factory, paper, _, _ = real_context
    artifact, _ = create_artifact(db, paper.id, 1)
    db, factory, paper, batch_id = create(real_context)
    claim = worker.claim_one(factory)
    paper.invalidated_at, paper.invalidation_type, paper.invalidation_reason = now(), "withdrawn", "本次撤回"
    db.commit()
    worker.finish(claim, "read codes", {"observed_identity": identity(paper, artifact)}, None, factory,
        usage={"usage_status": "known", "cost_cny": .001})
    worker.finalize_ready(factory)
    result = view(db, paper, batch_id)
    assert result["images"][0]["error_code"] == "INPUT_STALE"
    assert result["images"][0]["student_name"] is None
    assert answer_pages.collection_view(db, paper.id, artifact.id) is None


def test_existing_submission_blocks_photo_replacement_and_preserves_results(real_context):
    db, factory, paper, artifact, old = prepared(real_context)
    db.add(Submission(paper_instance_id=paper.id, student_id=paper.student_id, source="manual",
        idempotency_key=str(uuid4()), submitted_at=now(), attachments=[]))
    db.commit()
    before = protected_counts(db)
    db, factory, paper, batch_id = create(real_context, [picture("red")])
    worker.process_one(factory, transport(identity(paper, artifact)))
    result = view(db, paper, batch_id)
    assert result["images"][0]["error_code"] == "ALREADY_SUBMITTED"
    assert not result["images"][0]["can_use"]
    assert answer_pages.collection_view(db, paper.id, artifact.id)["pages"] == old["pages"]
    assert protected_counts(db) == before


@pytest.mark.parametrize("mutation", [
    lambda response: response.update(extra="unexpected"),
    lambda response: response.update(request_id=str(uuid4())),
    lambda response: response["observed_identity"].update(page_no=0),
    lambda response: response["observed_identity"].update(page_no=True),
])
def test_identity_protocol_is_strict(mutation):
    request = {"schema_version": "stage6-identity-request-v1", "request_id": str(uuid4())}
    raw = json.loads(worker.FakeIdentityAdapter().invoke(request, image=b"x", image_sha256="x", timeout_seconds=1))
    mutation(raw)
    with pytest.raises(ValueError): worker.parse_response(canonical_json(raw), request)


def test_api_assignment_scope_and_internal_gate(context, monkeypatch):
    db, _, paper, _, _ = context
    app.dependency_overrides[get_db] = lambda: db
    try:
        client = TestClient(app)
        base = f"/api/v1/internal/stage6/assignments/{paper.assignment_id}/answer-uploads"
        response = client.post(base, json={"operation_id": str(uuid4()), "expected_count": 1})
        assert response.status_code == 201
        batch_id = response.json()["id"]
        response = client.post(f"{base}/{batch_id}/images", data={"file_index": "0"}, files={"file": ("page.png", picture(), "image/png")})
        assert response.status_code == 200
        assert client.post(f"{base}/{batch_id}/start").status_code == 200
        assert client.get(base).json()["batches"][0]["id"] == batch_id
        assert client.get(base.replace(str(paper.assignment_id), str(uuid4())) + f"/{batch_id}").status_code == 404
        monkeypatch.setattr(get_settings(), "app_env", "production")
        assert client.get(base).status_code == 403
    finally:
        app.dependency_overrides.clear()
