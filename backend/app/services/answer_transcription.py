"""Merge frozen pages; retain distinct teacher and automatic grading evidence.

No provider calls. Model results remain untouched; all edits have revisions.
Lock order follows grading: student (on commit), paper, collection, questions.
"""
from copy import deepcopy
from types import SimpleNamespace
from uuid import UUID

from sqlalchemy import select

from app.models import (
    AnswerTranscription, AnswerTranscriptionRevision, PaperInstance, Question,
    Student, Submission, PaperRecognitionReview, Attempt, AttemptRevision,
)
from app.schemas.submissions import ManualAnswerIn, ManualSubmissionRequest
from app.services import answer_pages, submission_workflow, vision_pages
from app.services.assessment import AssessmentProblem, enabled
from app.services.assessment_protocol import canonical_json, input_hash
from app.services.vision_page_protocol import identity_check, parse_page_response
from app.services.vision_preparation import build_inventory


def _problem(code, message, status=409):
    raise AssessmentProblem(code, message, status)


def _head(db, collection, *, lock=False):
    query = select(AnswerTranscription).where(AnswerTranscription.collection_id == collection.id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return db.scalar(query)


def submitted_state(db, head):
    """Amendments append immutable revisions; the submitted original stays sealed."""
    revision = db.scalar(select(AnswerTranscriptionRevision).where(
        AnswerTranscriptionRevision.transcription_id == head.id,
        AnswerTranscriptionRevision.action == "auto_repair")
        .order_by(AnswerTranscriptionRevision.revision_no.desc()).limit(1))
    if revision is None:
        return head
    state = revision.state
    return SimpleNamespace(id=head.id, collection_id=head.collection_id, submission_id=head.submission_id,
        revision_no=revision.revision_no, input_sha256=state["input_sha256"], evidence=deepcopy(state["evidence"]),
        units=deepcopy(state["units"]), confirmed_page_nos=[])


def _capture(db, paper, artifact, collection, *, lock=False, automatic=False):
    view = answer_pages.collection_view(db, paper.id, artifact.id)
    if not view["collection_ready"] and not (automatic and view["is_active"]):
        _problem("COLLECTION_INCOMPLETE", "照片缺页、过期或试卷失效，请先补齐有效答题页")
    inventory = build_inventory(db, paper.id)
    specs = {s.slot_key: s.model_dump() for s in inventory.slots}
    bindings = vision_pages.page_bindings(db, artifact, collection)
    pages, originals, seen, verified_pages = [], [], set(), 0
    for number in range(1, artifact.total_pages + 1):
        binding = bindings.get(number)
        task = vision_pages._latest(db, collection.id, binding["sha256"]) if binding else None
        page_error, parsed, identity = None, None, {"status": "unknown"}
        try:
            if task is None or task.status != "needs_review" or not task.result:
                _problem(task.error_code if task and task.error_code else "PAGE_RESULT_INCOMPLETE",
                         f"答题页 {number} 尚无可用提取结果")
            error = vision_pages.binding_error(db, task, paper, artifact, collection, bindings)
            if error:
                _problem(error, "提取结果已过期，请刷新照片及逐页任务")
            parsed = parse_page_response(canonical_json({k: task.result[k] for k in (
                "schema_version", "request_id", "page_token", "observed_identity", "answers")}), task.request_payload)
            if automatic:
                from app.services.page_extraction import automatic_result
                parsed, identity = automatic_result(db, task, allow_unreadable=True)
            else:
                identity = identity_check(parsed, task.snapshot["expected_identity"])
            if identity["status"] == "mismatch":
                _problem("PAGE_IDENTITY_MISMATCH", f"答题页 {number} 的纸面编号不一致，请检查照片归属")
            verified_pages += 1
        except (AssessmentProblem, ValueError, KeyError, TypeError) as exc:
            if not automatic:
                if isinstance(exc, AssessmentProblem):
                    raise
                _problem("MODEL_SCHEMA_INVALID", "提取结果结构无效，请重新提取")
            if task and task.status in {"queued", "running"}:
                _problem("PAGE_RESULT_INCOMPLETE", "答题页仍在处理或自动重试中")
            page_error = exc.code if isinstance(exc, AssessmentProblem) else "MODEL_SCHEMA_INVALID"
            parsed = None
        by_token = {a["slot_token"]: a for a in parsed["answers"]} if parsed else {}
        for slot in artifact.manifest["pages"][number - 1]["slots"]:
            key = slot["slot_key"]
            if key in seen or key not in specs or any(slot.get(k) != v for k, v in specs.get(key, {}).items()):
                _problem("SLOT_SET_MISMATCH", "冻结页空位与当前试卷不一致，不能录入")
            seen.add(key)
            raw = by_token.get(slot["slot_token"], {"recognition_status": "missing", "answer": None, "confidence": None})
            originals.append({**specs[key], "page_no": number,
                "original_status": raw["recognition_status"], "original_answer": raw["answer"],
                "confidence": raw["confidence"], "recognition_status": raw["recognition_status"],
                "answer": raw["answer"], **({"issue_code": page_error} if page_error else {})})
        pages.append({"page_no": number, "task_id": str(task.id) if task else None,
            "task_revision": task.revision_no if task else None, "generation": task.generation if task else None,
            "binding_sha256": binding["sha256"] if binding else None,
            "image_id": str(binding["image"].id) if binding else None,
            "image_sha256": binding["image"].image_sha256 if binding else None,
            "result_sha256": input_hash(task.result) if task and task.result else None, "identity_check": identity,
            "synthetic": task is None or task.provider == "fake" or not task.result or task.result.get("synthetic") is not False,
            "provider": task.provider if task else None, "model": task.model if task else None,
            **({"error_code": page_error} if page_error else {})})
    if seen != set(specs) or not seen:
        _problem("SLOT_SET_MISMATCH", "整卷逐空结果不完整，不能将缺失空位当作留白")
    if automatic and not verified_pages:
        code = next((p.get("error_code") for p in pages if p.get("error_code")), "PAGE_RESULT_UNVERIFIED")
        from app.services.assignment_grading import _extraction_failure_message
        _problem(code, _extraction_failure_message(code))
    items = submission_workflow._items(db, paper.id)
    query = select(Question).where(Question.id.in_({i.question_id for i in items})).order_by(Question.id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    questions = {q.id: q for q in db.scalars(query)}
    references = {str(i.id): input_hash(submission_workflow._initial_grading_reference(i, questions.get(i.question_id))) for i in items}
    evidence = {"collection_revision": collection.revision_no,
        "collection_input_sha256": view["effective_input_sha256"], "artifact_id": str(artifact.id),
        "manifest_sha256": artifact.manifest_sha256, "inventory_sha256": inventory.inventory_sha256,
        "references": references, "pages": pages}
    return evidence, sorted(originals, key=lambda u: (u["order_no"], u["subquestion_no"], u["blank_no"]))


def _record(db, head, action, request):
    db.flush()
    db.add(AnswerTranscriptionRevision(transcription_id=head.id, revision_no=head.revision_no,
        action=action, state={"input_sha256": head.input_sha256, "evidence": deepcopy(head.evidence),
            "units": deepcopy(head.units), "confirmed_page_nos": list(head.confirmed_page_nos),
            "submission_id": str(head.submission_id) if head.submission_id else None},
        reviewer=request.reviewer, reason=request.reason))
    db.flush()


def _check_revision(head, request):
    if request.expected_revision_no != (head.revision_no if head else 0):
        _problem("REVISION_CONFLICT", "核对清单已被修改，请刷新后再操作")
    if head and head.revision_no >= 1000:
        _problem("TRANSCRIPTION_REVISION_LIMIT", "核对清单修订已达上限，请联系维护人员处理")


def _current(db, paper, artifact, collection, head, request):
    _check_revision(head, request)
    if head is None:
        _problem("TRANSCRIPTION_MISSING", "请先合并整卷提取结果")
    if head.submission_id:
        _problem("ALREADY_SUBMITTED", "本清单已录入，请到批改页修正现有作答")
    evidence, _ = _capture(db, paper, artifact, collection, lock=True)
    if input_hash(evidence) != head.input_sha256 or request.expected_input_sha256 != head.input_sha256:
        _problem("TRANSCRIPTION_STALE", "照片、提取任务或评分标准已改变，请重新合并并核对")


def _blockers(head):
    errors = []
    if any(p["synthetic"] for p in head.evidence["pages"]):
        errors.append("模拟提取结果仅用于开发检查，不能录入正式批改")
    if any(p["page_no"] not in head.confirmed_page_nos for p in head.evidence["pages"]):
        errors.append("请逐页对照照片确认纸面编号和全部答案")
    if any(u["recognition_status"] not in {"readable", "blank"} for u in head.units):
        errors.append("仍有缺失、无法辨认或歧义空位，请修正或明确标记留白")
    return errors


def view(db, paper_id, artifact_id):
    enabled()
    paper, artifact, collection = vision_pages._context(db, paper_id, artifact_id)
    head = _head(db, collection)
    if head is None:
        return {"id": None, "revision_no": 0, "can_submit": False, "units": [], "history": []}
    if head.submission_id:
        head = submitted_state(db, head)
    stale, message = False, None
    if not head.submission_id:
        try:
            evidence, _ = _capture(db, paper, artifact, collection)
            stale = input_hash(evidence) != head.input_sha256
            if stale:
                message = "照片、提取任务或评分标准已改变，请重新合并并核对"
        except (AssessmentProblem, ValueError) as exc:
            stale, message = True, str(exc)
    existing = db.scalar(select(Submission.id).where(Submission.paper_instance_id == paper.id))
    history = list(db.scalars(select(AnswerTranscriptionRevision).where(
        AnswerTranscriptionRevision.transcription_id == head.id).order_by(AnswerTranscriptionRevision.revision_no.desc()).limit(100)))
    base = f"/internal/stage6/paper-instances/{paper.id}/answer-card-artifacts/{artifact.id}/page-collection"
    available = {i["id"]: i for i in answer_pages.collection_view(db, paper_id, artifact_id)["images"]}
    pages = [{**p, "image_url": f"{base}/images/{p['image_id']}" if available.get(p["image_id"], {}).get("available") else None}
             for p in head.evidence["pages"]]
    blockers = _blockers(head)
    return {"id": str(head.id), "revision_no": head.revision_no, "input_sha256": head.input_sha256,
        "collection_revision": head.evidence["collection_revision"], "stale": stale, "stale_message": message,
        "submission_id": str(head.submission_id) if head.submission_id else None,
        "existing_submission_id": str(existing) if existing else None,
        "can_submit": not stale and not existing and not blockers,
        "blockers": blockers, "pages": pages, "units": head.units,
        "confirmed_page_nos": head.confirmed_page_nos,
        "history": [{"revision_no": h.revision_no, "action": h.action, "reviewer": h.reviewer,
                     "reason": h.reason, "created_at": h.created_at} for h in history]}


def merge(db, paper_id, artifact_id, request):
    enabled()
    paper, artifact, collection = vision_pages._context(db, paper_id, artifact_id, lock=True)
    head = _head(db, collection, lock=True)
    _check_revision(head, request)
    if head and head.submission_id:
        _problem("ALREADY_SUBMITTED", "本清单已录入，请到批改页修正")
    evidence, units = _capture(db, paper, artifact, collection, lock=True)
    if (request.expected_collection_revision != collection.revision_no or
            request.expected_input_sha256 != evidence["collection_input_sha256"]):
        _problem("REVISION_CONFLICT", "照片集合已改变，请先刷新照片集合")
    digest = input_hash(evidence)
    if head and head.input_sha256 == digest:
        return view(db, paper_id, artifact_id)  # Reload never erases saved teacher edits.
    if head is None:
        head = AnswerTranscription(collection_id=collection.id, revision_no=0)
        db.add(head)
    head.revision_no += 1
    head.evidence, head.input_sha256, head.units, head.confirmed_page_nos = evidence, digest, units, []
    _record(db, head, "merge", request)
    return view(db, paper_id, artifact_id)


def save(db, paper_id, artifact_id, request):
    enabled()
    paper, artifact, collection = vision_pages._context(db, paper_id, artifact_id, lock=True)
    head = _head(db, collection, lock=True)
    _current(db, paper, artifact, collection, head, request)
    incoming = {u.slot_key: u for u in request.units}
    if len(incoming) != len(request.units) or set(incoming) != {u["slot_key"] for u in head.units}:
        _problem("SLOT_SET_MISMATCH", "保存必须完整覆盖原清单，不能增删或重复空位", 422)
    pages = request.confirmed_page_nos
    if (any(type(n) is not int for n in pages) or len(set(pages)) != len(pages)
            or not set(pages) <= {p["page_no"] for p in head.evidence["pages"]}):
        _problem("PAGE_SET_MISMATCH", "核对页码无效", 422)
    units = [{**unit, "recognition_status": incoming[unit["slot_key"]].recognition_status,
              "answer": incoming[unit["slot_key"]].answer} for unit in head.units]
    for unit in units:
        if (unit["answer_format"] == "choice_letter" and unit["recognition_status"] == "readable"
                and unit["answer"] not in unit["allowed_option_labels"]):
            _problem("CHOICE_LABEL_INVALID", "选择题请录入允许的选项字母", 422)
    head.units, head.confirmed_page_nos = units, sorted(pages)
    head.revision_no += 1
    _record(db, head, "save", request)
    return view(db, paper_id, artifact_id)


def confirm(db, paper_id, artifact_id, request):
    enabled()
    initial = db.get(PaperInstance, paper_id)
    if initial is None:
        _problem("NOT_FOUND", "试卷不存在", 404)
    db.scalar(select(Student).where(Student.id == initial.student_id).with_for_update())
    paper, artifact, collection = vision_pages._context(db, paper_id, artifact_id, lock=True)
    head = _head(db, collection, lock=True)
    # A network retry of the exact committed revision returns the same submission.
    if head and head.submission_id:
        if request.expected_revision_no != head.revision_no - 1 or request.expected_input_sha256 != head.input_sha256:
            _problem("REVISION_CONFLICT", "确认版本不一致，请查看现有批改")
        return submission_workflow.submission_view(db, paper_id, replayed=True)
    _current(db, paper, artifact, collection, head, request)
    blockers = _blockers(head)
    if blockers:
        _problem("TRANSCRIPTION_NOT_CONFIRMED", "；".join(blockers), 422)
    if db.scalar(select(Submission.id).where(Submission.paper_instance_id == paper.id)):
        _problem("ALREADY_SUBMITTED", "试卷已有作答，请在批改页修正，不能覆盖")
    return _submit_head(db, paper, artifact, collection, head, request)


def submit_automatic(db, paper_id, artifact_id, request, *, grading_run_id):
    """Server-only bridge: exact identities, real calls, complete readable units.

    A run authorizes automatic decisions; it never asserts that a teacher read
    the answers. Existing teacher edits are not overwritten.
    """
    enabled()
    initial = db.get(PaperInstance, paper_id)
    if initial is None:
        _problem("NOT_FOUND", "试卷不存在", 404)
    db.scalar(select(Student).where(Student.id == initial.student_id).with_for_update())
    paper, artifact, collection = vision_pages._context(db, paper_id, artifact_id, lock=True)
    if db.scalar(select(Submission.id).where(Submission.paper_instance_id == paper.id)):
        _problem("ALREADY_SUBMITTED", "已有成绩或作答记录，已跳过，不能覆盖")
    evidence, units = _capture(db, paper, artifact, collection, lock=True, automatic=True)
    if (request.expected_collection_revision != collection.revision_no
            or request.expected_input_sha256 != evidence["collection_input_sha256"]):
        _problem("INPUT_STALE", "照片已变化，请重新发起批改")
    head = _head(db, collection, lock=True)
    if head:
        from app.services.paper_recognition_review import _snapshot
        digest = input_hash(_snapshot(paper, artifact, collection, head, evidence, units))
        review = db.scalar(select(PaperRecognitionReview).where(PaperRecognitionReview.collection_id == collection.id,
                                                               PaperRecognitionReview.recognition_sha256 == digest))
        if review and review.current.get("review_status") in {"incorrect", "uncertain"}:
            _problem("RECOGNITION_QUALITY_BLOCKED", "本次识别已被标记为错误或无法确定，请处理异常后重新提取")
    if head and (head.submission_id or head.confirmed_page_nos or any(
            unit["recognition_status"] != unit["original_status"] or unit["answer"] != unit["original_answer"]
            for unit in head.units)):
        _problem("TEACHER_TRANSCRIPTION_EXISTS", "已有人工核对或修改的答案，请在原批改页处理")
    if head is None:
        head = AnswerTranscription(collection_id=collection.id, revision_no=0)
        db.add(head)
    if head.revision_no >= 998:
        _problem("TRANSCRIPTION_REVISION_LIMIT", "答案修订已达上限")
    head.revision_no += 1
    head.evidence, head.input_sha256, head.units, head.confirmed_page_nos = evidence, input_hash(evidence), units, []
    _record(db, head, "auto_merge", request)
    return _submit_head(db, paper, artifact, collection, head, request, grading_run_id=grading_run_id)


def _submit_head(db, paper, artifact, collection, head, request, *, grading_run_id=None):
    grouped = {}
    for unit in head.units:
        grouped.setdefault(unit["paper_instance_item_id"], []).append(unit)
    answers, unresolved = [], {}
    for item in submission_workflow._items(db, paper.id):
        units = grouped[str(item.id)]
        issues = [u for u in units if u["recognition_status"] not in {"readable", "blank"}]
        if grading_run_id and issues:
            unresolved[str(item.id)] = issues
        blank = all(u["recognition_status"] == "blank" for u in units)
        if blank:
            answer = None
        elif isinstance(item.answer_snapshot, dict) and item.answer_snapshot.get("kind") == "group":
            answer = {"kind": "group", "schema_version": "answer-units-v1", "items": [
                {"item_id": u["item_id"], "answer": u["answer"]} for u in units]}
        else:
            if len(units) != 1:
                _problem("ANSWER_STRUCTURE_CHANGED", "当前题目结构不能自动组装，请检查标准答案")
            answer = units[0]["answer"]
        answers.append(ManualAnswerIn(paper_instance_item_id=item.id, order_no=item.order_no,
            response_status="blank" if answer is None else "answered", answer=answer))
    provenance = {"kind": "stage6_auto_grading" if grading_run_id else "stage6_transcription",
        **({"grading_run_id": str(grading_run_id), "acceptance_mode": "automatic"} if grading_run_id else {}),
        "transcription_id": str(head.id),
        "revision_no": head.revision_no, "input_sha256": head.input_sha256,
        "collection_id": str(collection.id), "artifact_id": str(artifact.id),
        "reviewer": request.reviewer, "reason": request.reason}
    try:
        output = submission_workflow.create_confirmed_image_submission(db, paper.id, ManualSubmissionRequest(
            student_id=paper.student_id, idempotency_key=f"s3e-{head.id}-{head.revision_no}", answers=answers), provenance,
            unresolved=unresolved)
    except (submission_workflow.GradingValidation, submission_workflow.GradingConflict) as exc:
        _problem("GRADING_CONFLICT", str(exc), 422)
    head.submission_id = output.submission_id
    head.revision_no += 1
    _record(db, head, "auto_submit" if grading_run_id else "submit", request)
    return submission_workflow.submission_view(db, paper.id)


def repair_automatic(db, paper_id, artifact_id, request, *, grading_run_id):
    """Fill only previously unresolved units; never regrade a decided attempt."""
    initial = db.get(PaperInstance, paper_id)
    db.scalar(select(Student).where(Student.id == initial.student_id).with_for_update())
    paper, artifact, collection = vision_pages._context(db, paper_id, artifact_id, lock=True)
    head = _head(db, collection, lock=True)
    if head is None or head.submission_id is None or head.confirmed_page_nos:
        _problem("ALREADY_SUBMITTED", "原作答不是可补提取的自动识别记录")
    original = head
    head = submitted_state(db, head)
    if head is original:
        head = SimpleNamespace(id=head.id, collection_id=head.collection_id, submission_id=head.submission_id,
            revision_no=head.revision_no, input_sha256=head.input_sha256, evidence=deepcopy(head.evidence),
            units=deepcopy(head.units), confirmed_page_nos=[])
    evidence, fresh = _capture(db, paper, artifact, collection, lock=True, automatic=True)
    if (request.expected_collection_revision != collection.revision_no
            or request.expected_input_sha256 != evidence["collection_input_sha256"]):
        _problem("INPUT_STALE", "照片已变化，请等待当前照片匹配结束")
    if head.revision_no >= 998:
        _problem("TRANSCRIPTION_REVISION_LIMIT", "答案修订已达上限")
    attempts = list(db.scalars(select(Attempt).where(Attempt.submission_id == head.submission_id)
        .order_by(Attempt.id).with_for_update().execution_options(populate_existing=True)))
    targets = {str(a.paper_instance_item_id): a for a in attempts
        if a.grade_status == "needs_review" and not a.manual_override
        and a.grading_details.get("recognition_accepted_automatically") is True
        and a.grading_details.get("recognition_issues")}
    by_key = {unit["slot_key"]: unit for unit in fresh}
    merged, changed, changed_pages = [], set(), set()
    for original in head.units:
        unit = original
        candidate = by_key.get(original["slot_key"])
        if (original["paper_instance_item_id"] in targets and original["recognition_status"] not in {"readable", "blank"}
                and candidate and candidate["recognition_status"] in {"readable", "blank"}):
            unit = candidate
            changed.add(original["paper_instance_item_id"])
            changed_pages.add(original["page_no"])
        merged.append(deepcopy(unit))
    if not changed:
        return submission_workflow.submission_view(db, paper.id)
    old_pages = head.evidence["pages"]
    new_pages = {p["page_no"]: p for p in evidence["pages"]}
    previous = list(head.evidence.get("previous_pages", []))
    previous.extend(deepcopy(p) for p in old_pages if p["page_no"] in changed_pages and p.get("image_id")
        and p.get("image_id") != new_pages[p["page_no"]].get("image_id"))
    head.evidence = {**evidence,
        "pages": [new_pages[p["page_no"]] if p["page_no"] in changed_pages else p for p in old_pages],
        "previous_pages": previous}
    head.units, head.input_sha256 = merged, input_hash(head.evidence)
    head.revision_no += 1
    _record(db, head, "auto_repair", request)
    grouped = {}
    for unit in merged:
        grouped.setdefault(unit["paper_instance_item_id"], []).append(unit)
    items = {str(item.id): item for item in submission_workflow._items(db, paper.id)}
    for item_id in changed:
        attempt, item, units = targets[item_id], items[item_id], grouped[item_id]
        before = deepcopy(submission_workflow._attempt_state(attempt))
        issues = [u for u in units if u["recognition_status"] not in {"readable", "blank"}]
        answer = None if all(u["recognition_status"] == "blank" for u in units) else (
            {"kind": "group", "schema_version": "answer-units-v1", "items": [
                {"item_id": u["item_id"], "answer": u["answer"]} for u in units]}
            if isinstance(item.answer_snapshot, dict) and item.answer_snapshot.get("kind") == "group" else units[0]["answer"])
        reference, rule, _ = submission_workflow._grading_reference(item, attempt)
        result = submission_workflow.GradeResult(normalized_answer=None, grade_status="needs_review", is_correct=None,
            reason_code="recognition_unresolved", match_type=rule.get("answer_match_type", "exact")) if issues else (
            submission_workflow.grade_answer(answer, reference, rule, response_status="blank" if answer is None else "answered"))
        details = {**attempt.grading_details, **result.details()}
        details.pop("automatic_grading_pending", None)
        details.pop("recognition_issues", None)
        if issues:
            details["recognition_issues"] = deepcopy(issues)
        details["answer_transcription"] = {**details.get("answer_transcription", {}),
            "revision_no": head.revision_no, "input_sha256": head.input_sha256, "grading_run_id": str(grading_run_id)}
        attempt.student_answer, attempt.normalized_answer = answer, result.normalized_answer
        attempt.grade_status, attempt.is_correct, attempt.grading_details = result.grade_status, result.is_correct, details
        attempt.recognition_status = "illegible" if issues else "blank" if answer is None else "readable"
        attempt.revision_no += 1
        db.add(AttemptRevision(attempt_id=attempt.id, revision_no=attempt.revision_no, before_state=before,
            after_state=submission_workflow._attempt_state(attempt), operator_type="system", operator_id=request.reviewer,
            reason="仅补齐原未识别成功的答案，保留已确定成绩及人工判分"))
    db.flush()
    submission_workflow.refresh_student_profiles(db, paper.student_id)
    return submission_workflow.submission_view(db, paper.id)


def submission_provenance(db, submission):
    """Images bound to the submitted evidence, never silently use retakes."""
    if submission is None:
        return None
    head = db.scalar(select(AnswerTranscription).where(AnswerTranscription.submission_id == submission.id))
    if head is None:
        return None
    head = submitted_state(db, head)
    from app.models import AnswerPageImage
    from app.services.assessment import now
    pages = []
    seen = set()
    for page in [*head.evidence["pages"], *head.evidence.get("previous_pages", [])]:
        key = (page["page_no"], page.get("image_id"))
        if key in seen:
            continue
        seen.add(key)
        image = db.get(AnswerPageImage, UUID(page["image_id"])) if page.get("image_id") else None
        base = f"/internal/stage6/paper-instances/{submission.paper_instance_id}/answer-card-artifacts/{head.evidence['artifact_id']}/page-collection"
        pages.append({"page_no": page["page_no"], "image_id": page.get("image_id"),
            "historical": page in head.evidence.get("previous_pages", []), "provider": page["provider"], "model": page["model"],
            "image_url": f"{base}/images/{image.id}" if image and answer_pages._available(image, now()) else None})
    return {"id": str(head.id), "revision_no": head.revision_no, "pages": pages}
