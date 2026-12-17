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


def checked_identity(db, task, parsed, *, automatic=False):
    check = identity_check(parsed, task.snapshot["expected_identity"])
    if automatic and check["status"] != "verified":
        proof = matched_identity(db, task)
        if proof:
            return {**check, "status": "verified", "extraction_identity_status": check["status"], **proof}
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
    if not real_result_call(db, task, parsed, routed=identity.get("source") == "matched_upload"):
        raise AssessmentProblem("PAGE_RESULT_UNVERIFIED", "本页缺少有效提取记录，请重新提取")
    message = _unreadable_message(task, parsed)
    if message and not allow_unreadable:
        raise AssessmentProblem("ANSWERS_UNREADABLE", message)
    return parsed, identity


def recover_routed_result(db, task):
    """Keep old provider failures intact; recover only a redundant OCR-ID error."""
    if task.status != "failed" or task.error_code != "PAGE_IDENTITY_MISMATCH" or not matched_identity(db, task):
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
        task.result = {**deepcopy(parsed), "identity_check": checked_identity(db, task, parsed, automatic=True),
                       "synthetic": False, "requires_transcription_confirmation": False, "can_submit": False}
        task.status, task.error_code, task.completed_at = "needs_review", None, now()
        task.revision_no += 1
        task.action_history = [*task.action_history, {"action": "reuse_matched_extraction", "at": now().isoformat(),
            "call_id": str(call.id), "reason": "同一照片已有真实归属记录，复用答案，无需重复核对编号"}]
        db.flush()
        return True
    return False
