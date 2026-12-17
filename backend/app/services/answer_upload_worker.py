"""Blind identity calls use leases and the shared page-vision budget."""
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
import hashlib
import json
import time
from uuid import UUID, uuid4

from sqlalchemy import and_, exists, or_, select

from app.core.config import get_settings, stage6_runtime_enabled
from app.services import answer_image_policy as image_policy
from app.core.database import SessionLocal
from app.services.teaching_queue import next_candidate
from app.models import AnswerIdentityCall, AnswerUploadBatch, AnswerUploadImage
from app.schemas.answer_uploads import IdentityVisionRequest, IdentityVisionResponse
from app.services import answer_uploads as service
from app.services.assessment import AssessmentProblem, now
from app.services.assessment_protocol import _unique_object, canonical_json
from app.services.vision_bailian import BailianPageVisionAdapter, VisionProviderResult, reservation
from app.services.vision_budget import budget_state

MAX_RESPONSE_CHARS = 16384


class FakeIdentityAdapter:
    def invoke(self, request, *, image, image_sha256, timeout_seconds):
        return canonical_json({"schema_version": "stage6-identity-response-v1", "request_id": request["request_id"],
            "observed_identity": {k: None for k in ("instance_code", "version_no", "artifact_code",
                "artifact_revision_no", "layout_version", "page_no", "total_pages")}})


def parse_response(raw, request):
    if not isinstance(raw, str) or len(raw) > MAX_RESPONSE_CHARS:
        raise ValueError("MODEL_SCHEMA_INVALID")
    expected = IdentityVisionRequest.model_validate(request)
    result = IdentityVisionResponse.model_validate(json.loads(raw, object_pairs_hook=_unique_object))
    if result.request_id != expected.request_id:
        raise ValueError("MODEL_SCHEMA_INVALID")
    return result.model_dump()


@dataclass(frozen=True)
class Claim:
    batch_id: UUID
    image_id: UUID
    call_id: UUID
    token: UUID
    request: dict
    image: bytes
    image_sha256: str
    config: dict
    timeout_seconds: int


def finalize_ready(session_factory=SessionLocal):
    pending = exists(select(AnswerUploadImage.id).where(AnswerUploadImage.batch_id == AnswerUploadBatch.id,
        AnswerUploadImage.status.in_(("uploaded", "queued", "running"))))
    with session_factory.begin() as db:
        batch = db.scalar(select(AnswerUploadBatch).where(
            AnswerUploadBatch.status.in_(("queued", "running")), ~pending)
            .order_by(AnswerUploadBatch.created_at, AnswerUploadBatch.id).limit(1).with_for_update(skip_locked=True))
        return service.finalize_batch(db, batch) if batch is not None else False


def claim_one(session_factory=SessionLocal):
    settings = get_settings()
    if not stage6_runtime_enabled(settings):
        return None
    try:
        config = service.configuration()
    except AssessmentProblem:
        return None
    current = now()
    eligible = or_(AnswerUploadImage.status == "queued",
                   and_(AnswerUploadImage.status == "running", AnswerUploadImage.lease_until <= current))
    with session_factory.begin() as db:
        # Admission is shared with answer extraction and rotates across teachers.
        candidate_id = next_candidate(db, "identity", current)
        candidate = db.get(AnswerUploadImage, candidate_id) if candidate_id else None
        if candidate is None:
            return None
        # Keep the existing batch -> image lock order.
        batch = db.scalar(select(AnswerUploadBatch).where(
            AnswerUploadBatch.id == candidate.batch_id, AnswerUploadBatch.status.in_(("queued", "running")))
            .with_for_update(skip_locked=True))
        if batch is None:
            return None
        image = db.scalar(select(AnswerUploadImage).where(AnswerUploadImage.id == candidate.id, eligible)
                          .with_for_update(skip_locked=True))
        if image is None:
            return None
        if image.status == "running":
            old = db.scalar(select(AnswerIdentityCall).where(AnswerIdentityCall.lease_token == image.lease_token))
            if old and old.status == "running":
                old.status, old.error_code, old.completed_at = "abandoned", "LEASE_EXPIRED", current
        error, reserve, data = None, None, None
        if config != batch.provider_config:
            error = "CONFIG_CHANGED"
        elif image.attempt_count >= settings.stage6_max_attempts:
            error = "MAX_ATTEMPTS_REACHED"
        elif not image_policy.available(image, current):
            error = "IMAGE_EXPIRED"
        else:
            data = image.image_data
            if not data or hashlib.sha256(data).hexdigest() != image.image_sha256:
                error = "IMAGE_INTEGRITY_ERROR"
        if not error and config["provider"] == "bailian":
            try:
                reserve = reservation(image.request_payload, config)
                budget = budget_state(db, lock=True)
                authorized_at = max([image.created_at, *[
                    datetime.fromisoformat(event["at"]) for event in image.action_history
                    if event["action"] in {"start", "retry"}]])
                if budget["latest_unknown_at"] and authorized_at <= budget["latest_unknown_at"]:
                    error = "MODEL_USAGE_UNKNOWN"
                elif (budget["calls"] >= budget["max_calls"] or sum(Decimal(str(v)) for v in (
                        budget["estimated_cost_cny"], budget["reserved_cost_cny"], reserve["reserved_cost_cny"]))
                      > Decimal(str(budget["max_budget_cny"]))):
                    error = "VISION_BUDGET_EXHAUSTED"
            except ValueError:
                error = "VISION_INPUT_TOO_LARGE"
        if error:
            image.status, image.error_code = "failed", error
            image.lease_token, image.lease_until = None, None
            image.revision_no += 1
            return True  # Progress without an HTTP call; continue draining the queue.
        image.status, image.error_code = "running", None
        image.attempt_count += 1
        image.revision_no += 1
        image.lease_token = uuid4()
        image.lease_until = current + timedelta(seconds=settings.stage6_vision_lease_seconds)
        batch.status = "running"
        call = AnswerIdentityCall(image_id=image.id, call_no=image.attempt_count, lease_token=image.lease_token,
            provider=config["provider"], status="running", started_at=current,
            usage=({"usage_status": "reserved", "synthetic": False, "cost_cny": None,
                    "provider_config": config, **reserve} if reserve else
                   {"usage_status": "known", "synthetic": True, "cost_cny": 0,
                    "input_tokens": 0, "output_tokens": 0}))
        db.add(call); db.flush()
        return Claim(batch.id, image.id, call.id, image.lease_token, image.request_payload,
                     data, image.image_sha256, config, settings.stage6_vision_timeout_seconds)


def finish(claim, raw, parsed, error, session_factory=SessionLocal, *, usage=None):
    with session_factory.begin() as db:
        batch = db.scalar(select(AnswerUploadBatch).where(AnswerUploadBatch.id == claim.batch_id).with_for_update())
        image = db.scalar(select(AnswerUploadImage).where(AnswerUploadImage.id == claim.image_id).with_for_update())
        call = db.get(AnswerIdentityCall, claim.call_id)
        if call.status in {"succeeded", "failed", "late"}:
            return
        if usage is not None:
            call.usage = {**call.usage, **usage}
        call.raw_response, call.parsed_response, call.completed_at = raw, parsed, now()
        if (batch.status == "cancelled" or image.status != "running" or image.lease_token != claim.token
                or image.lease_until is None or image.lease_until <= now()):
            call.status, call.error_code = "late", error or "LEASE_EXPIRED_OR_CANCELLED"
            db.flush()
            from app.services.answer_image_retention import release_upload_images
            release_upload_images(db, batch_id=batch.id)
            return
        if not image_policy.available(image, now()):
            error = "IMAGE_EXPIRED"
        try:
            if service.configuration() != batch.provider_config:
                error = "CONFIG_CHANGED"
        except AssessmentProblem:
            error = "CONFIG_CHANGED"
        call.status, call.error_code = ("failed", error) if error else ("succeeded", None)
        image.lease_token, image.lease_until = None, None
        image.revision_no += 1
        image.error_code = error
        image.status = "failed" if error else "identified"
        if error:
            from app.services.teaching_retry import schedule_retry
            schedule_retry(image, error, call.usage, authorized=any(
                event.get("action") == "automatic_retry_authorized" for event in image.action_history))
        if not error:
            image.observed_identity = parsed["observed_identity"]
        # Attachment runs in another transaction. A routing failure must never
        # lose a paid call's output and force another model request.


def process_one(session_factory=SessionLocal, adapter=None):
    settings = get_settings()
    if not stage6_runtime_enabled(settings):
        return False
    if finalize_ready(session_factory):
        return True
    claim = claim_one(session_factory)
    if not isinstance(claim, Claim):
        return bool(claim)
    raw = parsed = error = usage = None
    started = time.monotonic()
    try:
        transport = adapter or (BailianPageVisionAdapter(claim.config)
            if claim.config["provider"] == "bailian" else FakeIdentityAdapter())
        output = transport.invoke(claim.request, image=claim.image,
            image_sha256=claim.image_sha256, timeout_seconds=claim.timeout_seconds)
        if isinstance(output, VisionProviderResult):
            raw, content, usage, error = output.raw, output.content, output.usage, output.error
        else:
            raw = content = output
            if claim.config["provider"] != "fake":
                error = "MODEL_USAGE_UNKNOWN"
        if time.monotonic() - started > claim.timeout_seconds:
            error = "MODEL_TIMEOUT"
        elif not error:
            parsed = parse_response(content, claim.request)
    except TimeoutError:
        error = "MODEL_TIMEOUT"
    except (ValueError, TypeError):
        error = "MODEL_SCHEMA_INVALID"
    except Exception:
        error = "MODEL_PROVIDER_FAILED"
    if claim.config["provider"] == "bailian" and usage is None:
        usage = {"usage_status": "unknown", "synthetic": False, "cost_cny": None}
    if raw is not None and (not isinstance(raw, str) or len(raw) > 262144):
        raw, error = None, "MODEL_RESPONSE_TOO_LARGE"
    finish(claim, raw, parsed, error, session_factory, usage=usage)
    finalize_ready(session_factory)
    return True
