"""Reuse audited photo routing; extraction never needs a second human review."""
from copy import deepcopy
from uuid import UUID

from sqlalchemy import select

from app.models import AnswerIdentityCall, AnswerUploadBatch, AnswerUploadImage, PaperInstance, VisionPageCall
from app.services.assessment import AssessmentProblem, now
from app.services.assessment_protocol import canonical_json
from app.services.vision_page_protocol import identity_check, parse_page_response


def matched_identity(db, task):
    """Trust only the exact attached image and a real successful routing call."""
    expected = dict(task.snapshot["expected_identity"])
    for key in ("instance_code", "artifact_code"):
        expected[key] = expected[key].strip().upper()
    images = db.scalars(select(AnswerUploadImage).where(
        AnswerUploadImage.answer_page_image_id == task.image_id,
        AnswerUploadImage.image_sha256 == task.snapshot["image_sha256"],
        AnswerUploadImage.paper_instance_id == UUID(task.snapshot["paper_instance_id"]),
        AnswerUploadImage.artifact_id == UUID(task.snapshot["artifact_id"]),
        AnswerUploadImage.page_no == task.page_no,
        AnswerUploadImage.status == "matched").order_by(AnswerUploadImage.id))
    for image in images:
        batch = db.get(AnswerUploadBatch, image.batch_id)
        paper = db.get(PaperInstance, image.paper_instance_id)
        if (batch.status == "cancelled" or batch.provider_config.get("synthetic", True)
                or batch.assignment_id != paper.assignment_id):
            continue
        observed = image.observed_identity
        normalized = {key: (observed or {}).get(key) for key in expected}
        for key in ("instance_code", "artifact_code"):
            if isinstance(normalized[key], str):
                normalized[key] = normalized[key].strip().upper()
        if not observed or identity_check({"observed_identity": normalized}, expected)["status"] != "verified":
            continue
        source, visited = image, set()
        while source and source.id not in visited and len(visited) < 20:
            visited.add(source.id)
            source_batch = db.get(AnswerUploadBatch, source.batch_id)
            if (source.image_sha256 != image.image_sha256 or source.observed_identity != observed
                    or source_batch.assignment_id != batch.assignment_id
                    or source_batch.provider_config.get("synthetic", True)):
                break
            for call in db.scalars(select(AnswerIdentityCall).where(
                    AnswerIdentityCall.image_id == source.id, AnswerIdentityCall.provider == "bailian",
                    AnswerIdentityCall.status == "succeeded").order_by(AnswerIdentityCall.call_no.desc())):
                parsed = call.parsed_response or {}
                if (call.usage.get("synthetic") is False and parsed.get("observed_identity") == observed
                        and parsed.get("request_id") == source.request_payload.get("request_id")):
                    return {"source": "matched_upload", "upload_image_id": str(image.id),
                            "identity_call_id": str(call.id), "image_sha256": image.image_sha256}
            reuse = next((event.get("source_image_id") for event in reversed(source.action_history)
                         if event.get("action") == "reuse_identity"), None)
            source = db.get(AnswerUploadImage, UUID(reuse)) if reuse else None
    return None


def _printed_identity_check(parsed, expected):
    """Bind a frozen page by its unique artifact, retaining explicit conflicts."""
    observed = dict(parsed["observed_identity"])
    normalized_fields = []
    for key in ("artifact_code", "instance_code"):
        if isinstance(observed.get(key), str):
            observed[key] = observed[key].strip().upper()
    codes = {key: str(expected[key]).strip().upper() for key in ("artifact_code", "instance_code")}
    if (codes["artifact_code"] != codes["instance_code"]
            and observed.get("artifact_code") == codes["instance_code"]
            and observed.get("instance_code") == codes["artifact_code"]):
        observed["artifact_code"], observed["instance_code"] = observed["instance_code"], observed["artifact_code"]
        normalized_fields = ["artifact_code", "instance_code"]
    normalized_expected = {**expected, **codes}
    checked = identity_check({"observed_identity": observed}, normalized_expected)
    # The globally unique, immutable artifact binds its paper and version. The
    # short code/version may be unreadable, but never explicitly contradictory.
    # Every artifact, revision, layout and page marker must still be read exactly.
    anchors = ("artifact_code", "artifact_revision_no", "layout_version", "page_no", "total_pages")
    if not all(observed.get(key) == normalized_expected[key] for key in anchors):
        return None
    inferred_fields = checked["unknown_fields"]
    inferred = (checked["status"] == "unconfirmed" and bool(inferred_fields)
                and set(inferred_fields) <= {"instance_code", "version_no"}
                and not checked["mismatched_fields"])
    if checked["status"] != "verified" and not inferred:
        return None
    return {**checked, "status": "verified", "source": "printed_identity",
            "normalized_fields": normalized_fields,
            "inferred_fields": inferred_fields,
            "instance_from_frozen_artifact": "instance_code" in inferred_fields,
            "version_from_frozen_artifact": "version_no" in inferred_fields}


def checked_identity(db, task, parsed, *, automatic=False):
    check = identity_check(parsed, task.snapshot["expected_identity"])
    if automatic and check["status"] != "verified":
        proof = matched_identity(db, task)
        if proof:
            return {**check, "status": "verified", "extraction_identity_status": check["status"], **proof}
        printed = _printed_identity_check(parsed, task.snapshot["expected_identity"])
        if printed:
            return {**printed, "extraction_identity_status": check["status"]}
    return check


def real_result_call(db, task, parsed, *, routed=False):
    return next((call for call in db.scalars(select(VisionPageCall).where(VisionPageCall.task_id == task.id)
                .order_by(VisionPageCall.call_no.desc()))
        if not call.late_response and call.usage.get("synthetic") is False and call.parsed_response == parsed
        and (call.status == "succeeded" or routed and call.status == "failed"
             and call.error_code == "PAGE_IDENTITY_MISMATCH")), None)


def _unreadable_message(task, parsed):
    # Coordinates come from the frozen request, not response order or model text.
    statuses = {answer["slot_token"]: answer["recognition_status"] for answer in parsed["answers"]}
    reasons = {"ambiguous": "涂改答案无法辨认", "illegible": "字迹无法辨认", "missing": "作答区域未拍全"}
    problems = [(slot, statuses[slot["slot_token"]]) for slot in task.request_payload["slots"]
                if statuses[slot["slot_token"]] in reasons]
    if not problems:
        return None
    details = [f"第 {slot['order_no']} 题（{slot['subquestion_no']}）第 {slot['blank_no']} 空：{reasons[status]}"
               for slot, status in problems[:5]]
    if len(problems) > 5:
        details.append(f"另有 {len(problems) - 5} 空未能识别")
    if any(status == "ambiguous" for _, status in problems):
        advice = "请将最终答案写清楚后重新上传本页，再重试批改。"
    elif any(status == "missing" for _, status in problems):
        advice = "请补拍完整、清晰的答题页后重新上传，再重试批改。"
    else:
        advice = "请重新拍摄清晰照片后上传，再重试批改。"
    return f"第 {task.page_no} 页 · {'；'.join(details)}。{advice}"


def automatic_result(db, task, *, allow_unreadable=False):
    if task.provider == "fake" or not task.result or task.result.get("synthetic") is not False:
        raise AssessmentProblem("PAGE_RESULT_UNVERIFIED", "本页没有真实提取结果，请重新提取")
    try:
        parsed = parse_page_response(canonical_json({key: task.result[key] for key in (
            "schema_version", "request_id", "page_token", "observed_identity", "answers")}), task.request_payload)
    except (ValueError, KeyError, TypeError):
        raise AssessmentProblem("MODEL_SCHEMA_INVALID", "本页提取结果不完整，请重新提取") from None
    identity = checked_identity(db, task, parsed, automatic=True)
    if identity["status"] != "verified":
        raise AssessmentProblem("PAGE_RESULT_UNVERIFIED", "本页未能确定照片归属，请重新提取")
    if not real_result_call(db, task, parsed, routed=identity.get("source") in {"matched_upload", "printed_identity"}):
        raise AssessmentProblem("PAGE_RESULT_UNVERIFIED", "本页缺少有效提取记录，请重新提取")
    message = _unreadable_message(task, parsed)
    if message and not allow_unreadable:
        raise AssessmentProblem("ANSWERS_UNREADABLE", message)
    return parsed, identity


def recover_routed_result(db, task):
    """Keep old provider failures intact; recover only a redundant OCR-ID error."""
    if (task.status != "failed" or task.error_code != "PAGE_IDENTITY_MISMATCH"
            or task.provider != "bailian"):
        return False
    for call in db.scalars(select(VisionPageCall).where(VisionPageCall.task_id == task.id)
                          .order_by(VisionPageCall.call_no.desc())):
        if (call.status != "failed" or call.error_code != "PAGE_IDENTITY_MISMATCH"
                or call.late_response or call.usage.get("synthetic") is not False):
            continue
        try:
            parsed = parse_page_response(canonical_json(call.parsed_response), task.request_payload)
        except (ValueError, TypeError):
            continue
        checked = checked_identity(db, task, parsed, automatic=True)
        if checked["status"] != "verified":
            continue
        routed = checked.get("source") == "matched_upload"
        task.result = {**deepcopy(parsed), "identity_check": checked,
                       "synthetic": False, "requires_transcription_confirmation": False, "can_submit": False}
        task.status, task.error_code, task.completed_at = "needs_review", None, now()
        task.revision_no += 1
        task.action_history = [*task.action_history, {
            "action": "reuse_matched_extraction" if routed else "reuse_verified_extraction", "at": now().isoformat(),
            "call_id": str(call.id), "identity_check": checked,
            "reason": "同一照片已有真实归属记录，复用答案，无需重复核对编号" if routed else
                      "纸面产物编号、修订及答题页标记与冻结产物一致，复用已返回的答案"}]
        db.flush()
        return True
    return False
