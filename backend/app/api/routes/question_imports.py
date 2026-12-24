from __future__ import annotations

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Header, Query, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import get_db
from app.models import Question, QuestionImportBatch, QuestionImportItem
from app.schemas.question_import_s5 import (
    S5AnswerClaimRequest, S5AnswerDraftRequest, S5AnswerSourceRequest, S5AnswerStructureRequest,
    S5IssueDecisionRequest,
    S5BulkDecisionRequest, S5BulkRevokeRequest, S5ItemDecisionRequest, S5PreflightRequest,
)
from app.schemas.question_import_s6 import S6CommitRequest, S6PreflightRequest
from app.services.question_import import (
    OWNER_SCOPE, ImportProblem, active_candidate, cancel_batch, create_batch,
    create_teacher_candidate, delete_terminal_batch, delete_teacher_candidate, get_batch, require_s2_operator_token,
    retry_batch, update_candidate,
)
from app.services.import_teacher_auth import PrivateImportRoute, owned_batches
from app.services.question_import_s2_worker import skip_incomplete_s2_page, start_s2
from app.services.question_import_s3 import reconcile_source_answers
from app.services.question_import_s3_global import dedupe_batch
from app.services.question_import_s3_answer_match import start_answer_matching
from app.services.question_import_s3_images import (
    discard_unmatched_images, extract_images, image_bytes, list_images, set_candidate_image, upload_candidate_image,
)
from app.services.question_import_s3_separate import start_separate_answers
from app.services.question_import_s3_labels import _allowed_exam_points, start_labels
from app.services.question_import_s3_answer_generation import start_answer_generation
from app.services.question_import_s3_review import list_review_issues
from app.services.question_import_s4_exact import exact_catalog_matches
from app.services.question_import_s4_near import catalog_near_matches
from app.services.question_import_s4_review import (
    decide_catalog_match, read_catalog_review, revoke_skipped_duplicate, run_catalog_review,
)
from app.services.question_import_figure_review import set_figure_text_confirmation
from app.services.question_import_s5_preflight import import_review_summary, preflight_import
from app.services.question_import_s5_review import (
    claim_source_answer, confirm_answer_source, decide_issue, decide_item, decide_items_bulk,
    read_answer_structure, read_item_reviews, revoke_bulk_decision, save_answer_draft, save_answer_structure,
)
from app.services.question_import_s6_preflight import preflight_commit
from app.services.question_import_s6_commit import (
    commit_import, complete_import_batch, end_partial_import_batch, try_auto_complete_import_batch,
)
from app.schemas.question_import_automation import AutomationStartRequest, FinalImportRequest
from app.services.question_import_automation import start_automation, pause_automation
from app.services.question_import_final import final_review, confirm_final_import
from app.services.question_import_control import require_manual_access


def guard_manual_import_request(request: Request, db: Session = Depends(get_db)):
    """Serialize manual admission with automation starts in the handler's transaction."""
    raw_id = request.path_params.get("batch_id")
    if (not raw_id or request.method in {"GET", "HEAD", "OPTIONS"}
            or "/automation/" in request.url.path or request.url.path.endswith("/cancel")):
        return
    try:
        batch_id = UUID(str(raw_id))
    except ValueError:
        return  # Preserve the endpoint's normal validation error.
    batch = db.scalar(select(QuestionImportBatch).where(
        QuestionImportBatch.id == batch_id).with_for_update())
    if batch is not None:
        require_manual_access(batch)


router = APIRouter(prefix="/question-imports", tags=["question-imports"], route_class=PrivateImportRoute,
                   dependencies=[Depends(guard_manual_import_request)])


@router.post("/{batch_id}/automation/start")
@router.post("/{batch_id}/automation/resume")
def start_automatic_import(batch_id: UUID, body: AutomationStartRequest, request: Request,
                           db: Session = Depends(get_db),
                           operator_token: str | None = Header(None, alias="X-Import-S2-Token")):
    teacher = getattr(request.state, "import_teacher", None)
    batch = start_automation(db, batch_id, budget_cny=body.budget_cny, operator_token=operator_token,
                             teacher_id=teacher.id if teacher else None,
                             resume=request.url.path.endswith("/resume"))
    db.commit()
    return {"id": str(batch.id), "automation": batch.checkpoint["automation"]}


@router.post("/{batch_id}/automation/pause")
def pause_automatic_import(batch_id: UUID, db: Session = Depends(get_db)):
    batch = pause_automation(db, batch_id)
    db.commit()
    return {"id": str(batch.id), "automation": batch.checkpoint["automation"]}


@router.post("/{batch_id}/automation/final-review")
def refresh_automatic_final_review(batch_id: UUID, db: Session = Depends(get_db)):
    result = final_review(db, batch_id, refresh=True)
    db.commit()
    return result


@router.post("/{batch_id}/automation/confirm")
def confirm_automatic_import(batch_id: UUID, body: FinalImportRequest, request: Request,
                              db: Session = Depends(get_db)):
    teacher = getattr(request.state, "import_teacher", None)
    return confirm_final_import(db, batch_id, body, actor=teacher.username if teacher else OWNER_SCOPE)


class BatchOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    source_mode: str
    status: str
    stage: str
    files: list[dict]
    checkpoint: dict
    catalog_snapshot_sha256: str
    error_code: str | None
    error_message: str | None
    attempt_count: int
    expires_at: datetime
    files_purged_at: datetime | None
    created_at: datetime


class BatchPage(BaseModel):
    items: list[BatchOut]
    total: int
    page: int
    imported_counts: dict[str, int]
    remaining_counts: dict[str, int]


class CandidateOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    batch_id: UUID
    ordinal: int
    revision: int
    payload: dict
    is_fake: bool


class CandidateUpdate(BaseModel):
    expected_revision: int = Field(ge=1)
    changes: dict


class CandidateCreate(BaseModel):
    question_text: str
    options: list[dict[str, str]] = Field(default_factory=list)
    answer_text: str | None = None
    original_number: str | None = None
    source_page: int | None = None


class CandidateDelete(BaseModel):
    expected_revision: int = Field(ge=1)


class CatalogDecisionRequest(BaseModel):
    expected_revision: int = Field(ge=1)
    decision: str
    reason: str | None = None


class FigureTextConfirmationRequest(BaseModel):
    expected_revision: int = Field(ge=1)
    confirmed: bool


class S2StartRequest(BaseModel):
    budget_cny: float = Field(gt=0)


class S2SkipPageRequest(BaseModel):
    page: int = Field(ge=1)


class S3ReviewRequest(BaseModel):
    budget_cny: float = Field(gt=0)


class S3AnswerGenerationRequest(S3ReviewRequest):
    item_ids: list[UUID] | None = None
    retry_unknown_cost: bool = False


class ImageLinkRequest(BaseModel):
    expected_revision: int = Field(ge=1)
    linked: bool


@router.post("", response_model=BatchOut, status_code=201)
async def upload_batch(
    request: Request,
    response: Response,
    source_mode: str = Form(...),
    question_file: UploadFile = File(...),
    answer_file: UploadFile | None = File(None),
    db: Session = Depends(get_db),
):
    limit = get_settings().question_import_max_file_bytes
    primary = await question_file.read(limit + 1)
    if len(primary) > limit:
        raise ImportProblem("FILE_LIMIT_EXCEEDED", "题目文件超过单文件上限", 413)
    files = [("questions", question_file.filename or "", primary)]
    if answer_file is not None:
        secondary = await answer_file.read(limit + 1)
        if len(secondary) > limit:
            raise ImportProblem("FILE_LIMIT_EXCEEDED", "答案文件超过单文件上限", 413)
        files.append(("answers", answer_file.filename or "", secondary))
    teacher = getattr(request.state, "import_teacher", None)
    batch = create_batch(db, source_mode=source_mode, files=files,
                         teacher_id=teacher.id if teacher else None)
    if batch.reused_existing:
        response.status_code = 200
    return batch


@router.get("", response_model=list[BatchOut])
def list_batches(request: Request, db: Session = Depends(get_db)):
    teacher = getattr(request.state, "import_teacher", None)
    query = select(QuestionImportBatch).where(QuestionImportBatch.owner_scope == OWNER_SCOPE)
    if teacher:
        query = query.where(owned_batches(teacher))
    return list(db.scalars(query.order_by(
        QuestionImportBatch.created_at.desc(), QuestionImportBatch.id.desc(),
    ).limit(100)))


@router.get("/page", response_model=BatchPage)
def page_batches(request: Request,
                 status_filter: str = Query("all", pattern="^(all|active|completed|ended_partial|cancelled|failed)$"),
                 page: int = Query(1, ge=1), page_size: int = Query(10, ge=1, le=50),
                 db: Session = Depends(get_db)):
    query = select(QuestionImportBatch).where(QuestionImportBatch.owner_scope == OWNER_SCOPE)
    teacher = getattr(request.state, "import_teacher", None)
    if teacher:
        query = query.where(owned_batches(teacher))
    if status_filter == "active":
        query = query.where(QuestionImportBatch.status.not_in((
            "completed", "completed_with_unassigned", "ended_partial", "cancelled", "failed")))
    elif status_filter == "completed":
        query = query.where(QuestionImportBatch.status.in_(("completed", "completed_with_unassigned")))
    elif status_filter != "all":
        query = query.where(QuestionImportBatch.status == status_filter)
    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = list(db.scalars(query.order_by(
        QuestionImportBatch.created_at.desc(), QuestionImportBatch.id.desc(),
    ).offset((page - 1) * page_size).limit(page_size)))
    batch_ids = [row.id for row in rows]
    remaining_counts: dict[str, int] = {}
    imported_counts: dict[str, int] = {}
    if batch_ids:
        items = list(db.scalars(select(QuestionImportItem).where(
            QuestionImportItem.batch_id.in_(batch_ids),
        )))
        item_batches = {item.id: item.batch_id for item in items}
        for item in items:
            payload = item.payload or {}
            if not item.is_fake and not payload.get("teacher_deleted_at") and not payload.get("imported_question_id"):
                key = str(item.batch_id)
                remaining_counts[key] = remaining_counts.get(key, 0) + 1
        question_filter = Question.import_batch_id.in_(batch_ids)
        if item_batches:
            question_filter = or_(question_filter, Question.import_item_id.in_(item_batches))
        for direct_batch_id, item_id in db.execute(select(
            Question.import_batch_id, Question.import_item_id,
        ).where(question_filter)):
            batch_id = direct_batch_id if direct_batch_id in batch_ids else item_batches.get(item_id)
            if batch_id is not None:
                key = str(batch_id)
                imported_counts[key] = imported_counts.get(key, 0) + 1
    return {"items": rows, "total": total, "page": page,
            "imported_counts": imported_counts,
            "remaining_counts": remaining_counts}


@router.get("/s2-config")
def s2_config():
    settings = get_settings()
    return {"ready": bool(settings.question_import_s2_enabled and settings.question_import_s2_api_key
                          and settings.question_import_s2_operator_token
                          and settings.question_import_s2_base_url.startswith("https://")),
            "model": settings.question_import_s2_model,
            "max_budget_cny": settings.question_import_s2_max_budget_cny,
            "max_calls": settings.question_import_s2_max_calls,
            "max_output_tokens": settings.question_import_s2_max_output_tokens,
            "pages_per_unit": settings.question_import_s2_pages_per_unit,
            "overlap_pages": settings.question_import_s2_overlap_pages}


@router.get("/label-catalog")
def label_catalog(db: Session = Depends(get_db)):
    return [{"exam_point_id": point_id, "exam_point_name": point["exam_point_name"],
             "is_default": point["is_default"],
             "code": point["main_kp_code"], "name": point["name"], "grade": point["grade"],
             "chapter_code": point["chapter_code"], "chapter_name": point["chapter_name"],
             "section": point["section"], "core_literacies": point["core_competencies"]}
            for point_id, point in _allowed_exam_points(db).items()]


@router.get("/{batch_id}", response_model=BatchOut)
def read_batch(batch_id: UUID, db: Session = Depends(get_db)):
    return get_batch(db, batch_id)


@router.post("/{batch_id}/cancel", response_model=BatchOut)
def cancel(batch_id: UUID, db: Session = Depends(get_db)):
    batch = cancel_batch(db, batch_id)
    db.commit()
    return batch


@router.delete("/{batch_id}")
def delete_batch(batch_id: UUID, db: Session = Depends(get_db)):
    delete_terminal_batch(db, batch_id)
    db.commit()
    return {"deleted": True}


@router.post("/{batch_id}/retry", response_model=BatchOut)
def retry(batch_id: UUID, db: Session = Depends(get_db),
          operator_token: str | None = Header(None, alias="X-Import-S2-Token")):
    batch = retry_batch(db, batch_id, operator_token=operator_token)
    db.commit()
    return batch


@router.post("/{batch_id}/start-s2", response_model=BatchOut)
def start_extraction(batch_id: UUID, request: S2StartRequest, db: Session = Depends(get_db),
                     operator_token: str | None = Header(None, alias="X-Import-S2-Token")):
    return start_s2(db, batch_id, budget_cny=request.budget_cny, operator_token=operator_token)


@router.post("/{batch_id}/s2/skip-page", response_model=BatchOut)
def skip_s2_page(batch_id: UUID, request: S2SkipPageRequest, db: Session = Depends(get_db),
                 operator_token: str | None = Header(None, alias="X-Import-S2-Token")):
    return skip_incomplete_s2_page(db, batch_id, page=request.page, operator_token=operator_token)


@router.get("/{batch_id}/items", response_model=list[CandidateOut])
def list_items(batch_id: UUID, db: Session = Depends(get_db)):
    get_batch(db, batch_id)
    return [item for item in db.scalars(select(QuestionImportItem).where(
        QuestionImportItem.batch_id == batch_id
    ).order_by(QuestionImportItem.ordinal)) if active_candidate(item)]


@router.get("/{batch_id}/s4/exact-matches")
def read_exact_catalog_matches(batch_id: UUID, db: Session = Depends(get_db)):
    return exact_catalog_matches(db, batch_id)


@router.get("/{batch_id}/s4/catalog-matches")
def read_catalog_matches(batch_id: UUID, db: Session = Depends(get_db)):
    return catalog_near_matches(db, batch_id)


@router.post("/{batch_id}/s4/review")
def check_and_save_catalog_matches(batch_id: UUID, db: Session = Depends(get_db)):
    result = run_catalog_review(db, batch_id)
    db.commit()
    return result


@router.get("/{batch_id}/s4/review")
def read_saved_catalog_matches(batch_id: UUID, db: Session = Depends(get_db)):
    return read_catalog_review(db, batch_id)


@router.post("/{batch_id}/s5/preflight")
def read_s5_preflight(batch_id: UUID, request: S5PreflightRequest,
                      db: Session = Depends(get_db)):
    return preflight_import(db, batch_id, request)


@router.post("/{batch_id}/s6/preflight")
def read_s6_preflight(batch_id: UUID, request: S6PreflightRequest,
                     db: Session = Depends(get_db)):
    return preflight_commit(db, batch_id, request)


@router.post("/{batch_id}/s6/commit")
def commit_s6_import(batch_id: UUID, request: S6CommitRequest,
                     db: Session = Depends(get_db)):
    return commit_import(db, batch_id, request)


@router.post("/{batch_id}/s6/complete")
def complete_s6_import(batch_id: UUID, db: Session = Depends(get_db)):
    return complete_import_batch(db, batch_id)


@router.post("/{batch_id}/s6/end-partial")
def end_partial_s6_import(batch_id: UUID, db: Session = Depends(get_db)):
    return end_partial_import_batch(db, batch_id)


@router.get("/{batch_id}/s5/summary")
def read_s5_summary(batch_id: UUID, db: Session = Depends(get_db)):
    return import_review_summary(db, batch_id)


@router.get("/{batch_id}/s5/reviews")
def read_s5_reviews(batch_id: UUID, db: Session = Depends(get_db)):
    return read_item_reviews(db, batch_id)


@router.post("/{batch_id}/s5/items/{item_id}/answer-draft", response_model=CandidateOut)
def save_s5_answer_draft(batch_id: UUID, item_id: UUID, request: S5AnswerDraftRequest,
                         db: Session = Depends(get_db)):
    result = save_answer_draft(db, batch_id, item_id, request)
    db.commit()
    return result


@router.get("/{batch_id}/s5/items/{item_id}/answer-structure")
def read_s5_answer_structure(batch_id: UUID, item_id: UUID,
                             grouped_answer: bool | None = Query(None), db: Session = Depends(get_db)):
    return read_answer_structure(db, batch_id, item_id, grouped_answer=grouped_answer)


@router.post("/{batch_id}/s5/items/{item_id}/answer-structure", response_model=CandidateOut)
def save_s5_answer_structure(batch_id: UUID, item_id: UUID, request: S5AnswerStructureRequest,
                             db: Session = Depends(get_db)):
    result = save_answer_structure(db, batch_id, item_id, request)
    db.commit()
    return result


@router.post("/{batch_id}/s5/items/{item_id}/decision")
def save_s5_item_decision(batch_id: UUID, item_id: UUID, request: S5ItemDecisionRequest,
                          db: Session = Depends(get_db)):
    result = decide_item(db, batch_id, item_id, request)
    db.commit()
    try_auto_complete_import_batch(db, batch_id)
    return result


@router.post("/{batch_id}/s5/items/bulk-decision")
def save_s5_bulk_decision(batch_id: UUID, request: S5BulkDecisionRequest,
                          db: Session = Depends(get_db)):
    result = decide_items_bulk(db, batch_id, request)
    db.commit()
    try_auto_complete_import_batch(db, batch_id)
    return result


@router.post("/{batch_id}/s5/items/bulk-revoke")
def revoke_s5_bulk_decision(batch_id: UUID, request: S5BulkRevokeRequest,
                            db: Session = Depends(get_db)):
    return revoke_bulk_decision(db, batch_id, request)


@router.post("/{batch_id}/s5/issues/decision")
def save_s5_issue_decision(batch_id: UUID, request: S5IssueDecisionRequest,
                           db: Session = Depends(get_db)):
    result = decide_issue(db, batch_id, request)
    db.commit()
    try_auto_complete_import_batch(db, batch_id)
    return result


@router.post("/{batch_id}/s5/issues/claim-answer")
def save_s5_answer_claim(batch_id: UUID, request: S5AnswerClaimRequest,
                         db: Session = Depends(get_db)):
    return claim_source_answer(db, batch_id, request)


@router.post("/{batch_id}/s5/items/{item_id}/confirm-answer-source")
def save_s5_answer_source(batch_id: UUID, item_id: UUID, request: S5AnswerSourceRequest,
                          db: Session = Depends(get_db)):
    return confirm_answer_source(db, batch_id, item_id, request)


@router.post("/{batch_id}/s4/items/{item_id}/matches/{match_id}/decision")
def save_catalog_match_decision(batch_id: UUID, item_id: UUID, match_id: UUID,
                                request: CatalogDecisionRequest,
                                db: Session = Depends(get_db)):
    result = decide_catalog_match(db, batch_id, item_id, match_id,
                                  expected_revision=request.expected_revision,
                                  decision=request.decision, reason=request.reason)
    db.commit()
    try_auto_complete_import_batch(db, batch_id)
    return result


@router.post("/{batch_id}/s4/items/{item_id}/revoke-skip")
def revoke_catalog_skip(batch_id: UUID, item_id: UUID, request: CandidateDelete,
                        db: Session = Depends(get_db)):
    result = revoke_skipped_duplicate(db, batch_id, item_id,
                                      expected_revision=request.expected_revision)
    db.commit()
    return result


@router.post("/{batch_id}/s5/items/{item_id}/figure-text-confirmation", response_model=CandidateOut)
def save_figure_text_confirmation(batch_id: UUID, item_id: UUID,
                                  request: FigureTextConfirmationRequest,
                                  db: Session = Depends(get_db)):
    item = set_figure_text_confirmation(db, batch_id, item_id,
                                        expected_revision=request.expected_revision,
                                        confirmed=request.confirmed)
    run_catalog_review(db, batch_id)
    db.commit()
    return item


@router.post("/{batch_id}/items", response_model=CandidateOut, status_code=201)
def create_item(batch_id: UUID, request: CandidateCreate, db: Session = Depends(get_db)):
    return create_teacher_candidate(db, batch_id, question_text=request.question_text,
                                    options=request.options, answer_text=request.answer_text,
                                    original_number=request.original_number,
                                    source_page=request.source_page)


@router.get("/{batch_id}/s3/images")
def read_images(batch_id: UUID, db: Session = Depends(get_db)):
    return list_images(db, batch_id)


@router.post("/{batch_id}/s3/images")
def collect_images(batch_id: UUID, db: Session = Depends(get_db)):
    return extract_images(db, batch_id)


@router.post("/{batch_id}/s5/images/discard-unmatched")
def discard_unmatched_question_images(batch_id: UUID, db: Session = Depends(get_db)):
    result = discard_unmatched_images(db, batch_id)
    db.commit()
    try_auto_complete_import_batch(db, batch_id)
    return result


@router.get("/{batch_id}/s3/images/{asset_id}/content")
def read_question_image(batch_id: UUID, asset_id: UUID, db: Session = Depends(get_db)):
    return Response(content=image_bytes(db, batch_id, asset_id), media_type="image/png",
                    headers={"Cache-Control": "private, no-store"})


@router.post("/{batch_id}/s3/images/{asset_id}/items/{item_id}", response_model=CandidateOut)
def link_question_image(batch_id: UUID, asset_id: UUID, item_id: UUID, request: ImageLinkRequest,
                        db: Session = Depends(get_db)):
    return set_candidate_image(db, batch_id, item_id, asset_id,
                               expected_revision=request.expected_revision, linked=request.linked)


@router.post("/{batch_id}/s3/items/{item_id}/images", response_model=CandidateOut)
async def upload_import_candidate_image(batch_id: UUID, item_id: UUID,
                                        expected_revision: int = Form(...), file: UploadFile = File(...),
                                        db: Session = Depends(get_db)):
    if file.content_type not in {"image/jpeg", "image/png", "image/webp"}:
        raise ImportProblem("INVALID_IMAGE", "仅支持 JPG、PNG 或 WebP 图片", 415)
    limit = get_settings().question_asset_max_upload_bytes
    payload = await file.read(limit + 1)
    await file.close()
    if not payload:
        raise ImportProblem("INVALID_IMAGE", "图片文件不能为空", 422)
    if len(payload) > limit:
        raise ImportProblem("IMAGE_LIMIT_EXCEEDED", "单张图片不能超过 8MB", 413)
    return upload_candidate_image(db, batch_id, item_id, payload,
                                  expected_revision=expected_revision)


@router.post("/{batch_id}/s3/reconcile-source-answers")
def reconcile_extracted_source_answers(batch_id: UUID, db: Session = Depends(get_db)):
    """Link only unambiguous source answers; never confirm or import them."""
    return reconcile_source_answers(db, batch_id, force=True)


@router.post("/{batch_id}/s3/start-separate-answers", response_model=BatchOut)
def start_separate_answer_extraction(batch_id: UUID, request: S3ReviewRequest,
                                     db: Session = Depends(get_db),
                                     operator_token: str | None = Header(None, alias="X-Import-S2-Token")):
    return start_separate_answers(db, batch_id, budget_cny=request.budget_cny,
                                  operator_token=operator_token)


@router.post("/{batch_id}/s3/start-answer-matching", response_model=BatchOut)
def start_model_answer_matching(batch_id: UUID, request: S3ReviewRequest,
                                db: Session = Depends(get_db),
                                operator_token: str | None = Header(None, alias="X-Import-S2-Token")):
    return start_answer_matching(db, batch_id, budget_cny=request.budget_cny,
                                 operator_token=operator_token)


@router.post("/{batch_id}/s3/start-answer-generation", response_model=BatchOut)
def start_model_answer_generation(batch_id: UUID, request: S3AnswerGenerationRequest,
                                  db: Session = Depends(get_db),
                                  operator_token: str | None = Header(None, alias="X-Import-S2-Token")):
    return start_answer_generation(db, batch_id, budget_cny=request.budget_cny,
                                   operator_token=operator_token, item_ids=request.item_ids,
                                   retry_unknown_cost=request.retry_unknown_cost)


@router.post("/{batch_id}/s3/start-labels", response_model=BatchOut)
def start_label_suggestions(batch_id: UUID, request: S3ReviewRequest,
                            db: Session = Depends(get_db),
                            operator_token: str | None = Header(None, alias="X-Import-S2-Token")):
    return start_labels(db, batch_id, budget_cny=request.budget_cny,
                        operator_token=operator_token)


@router.post("/{batch_id}/s3/rerun-labels", response_model=BatchOut)
def rerun_label_suggestions(batch_id: UUID, request: S3ReviewRequest,
                            db: Session = Depends(get_db),
                            operator_token: str | None = Header(None, alias="X-Import-S2-Token")):
    return start_labels(db, batch_id, budget_cny=request.budget_cny,
                        operator_token=operator_token, rerun=True)


@router.post("/{batch_id}/s3/dedupe-batch")
def run_batch_dedup(batch_id: UUID, request: S3ReviewRequest, db: Session = Depends(get_db),
                    operator_token: str | None = Header(None, alias="X-Import-S2-Token")):
    from app.services.question_import_capacity import model_task_slot
    require_s2_operator_token(operator_token)
    with model_task_slot():
        return dedupe_batch(db, batch_id, budget_cny=request.budget_cny, operator_token=operator_token)


@router.get("/{batch_id}/s3/review-issues")
def read_review_issues(batch_id: UUID, db: Session = Depends(get_db)):
    return list_review_issues(db, batch_id)


@router.patch("/{batch_id}/items/{item_id}", response_model=CandidateOut)
def patch_item(batch_id: UUID, item_id: UUID, request: CandidateUpdate,
               db: Session = Depends(get_db)):
    return update_candidate(db, batch_id, item_id,
                            expected_revision=request.expected_revision,
                            changes=request.changes)


@router.delete("/{batch_id}/items/{item_id}")
def delete_item(batch_id: UUID, item_id: UUID, request: CandidateDelete,
                db: Session = Depends(get_db)):
    delete_teacher_candidate(db, batch_id, item_id, expected_revision=request.expected_revision)
    db.commit()
    try_auto_complete_import_batch(db, batch_id)
    return {"deleted": True}
