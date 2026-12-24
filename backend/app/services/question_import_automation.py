"""Durable import orchestration. Model execution stays in existing workers."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import logging
import uuid

from sqlalchemy import select

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models import QuestionImportBatch, QuestionImportItem
from app.services.account_tasks import active_owner
from app.services.question_import import (
    ImportProblem, OWNER_SCOPE, active_candidate, require_s2_operator_token,
    require_unexpired_import_batch, retry_batch,
)
from app.services.question_import_control import automation_authorization, usable_answer, call_counts, stage_call_limit

STEPS = ("files", "extraction", "dedupe", "catalog", "answers", "labels", "final_check")
COMBINED_STEPS = ("files", "extraction", "dedupe", "source_answers", "answer_matching",
                  "catalog", "answers", "labels", "final_check")
SEPARATE_STEPS = ("files", "extraction", "dedupe", "answer_extraction", "source_answers",
                  "answer_matching", "catalog", "answers", "labels", "final_check")
STEP_NAMES = dict(zip(STEPS, ("文件校验", "提取题目和题图", "批内去重", "题库查重",
                              "生成缺失答案", "模型打标签", "准备统一确认")))
logger = logging.getLogger(__name__)
STEP_NAMES.update(answer_extraction="提取答案文件", source_answers="关联资料答案",
                  answer_matching="模型辅助配对答案")


def steps_for(batch):
    return {"combined": COMBINED_STEPS, "separate": SEPARATE_STEPS}.get(batch.source_mode, STEPS)


def costs(batch):
    from app.services.question_import_s3_global import _batch_review_spent
    checkpoint = batch.checkpoint or {}
    s3 = checkpoint.get("s3") or {}
    result = {"extraction": float((checkpoint.get("s2") or {}).get("estimated_cny") or 0),
              "dedupe": _batch_review_spent(s3)}
    for step, key in (("answers", "answer_generation"), ("labels", "labels"),
                      ("answer_matching", "answer_model_matching"), ("answer_extraction", "separate_answers")):
        result[step] = float((s3.get(key) or {}).get("estimated_cny") or 0)
    return result


def _save(batch, state):
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    state["costs"] = costs(batch)
    state["calls"] = sum(call_counts(batch).values())
    state["estimated_cny"] = round(sum(state["costs"].values())
                                   + float(state.get("unknown_reserved_cny") or 0), 6)
    state["step_name"] = STEP_NAMES.get(state.get("step"), "等待统一确认")
    state["total_steps"] = len(steps_for(batch))
    batch.checkpoint = {**(batch.checkpoint or {}), "automation": state}


def _locked(db, batch_id):
    batch = db.scalar(select(QuestionImportBatch).where(
        QuestionImportBatch.id == batch_id, QuestionImportBatch.owner_scope == OWNER_SCOPE,
    ).with_for_update().execution_options(populate_existing=True))
    if batch is None:
        raise ImportProblem("NOT_FOUND", "导入批次不存在", 404)
    if batch.source_mode not in {"questions_only", "combined", "separate"}:
        raise ImportProblem("AUTOMATION_MODE_UNSUPPORTED", "当前批次类型不支持自动全流程", 409)
    return batch


def start_automation(db, batch_id, *, budget_cny, operator_token=None, teacher_id=None,
                     resume=False):
    require_s2_operator_token(operator_token)
    settings = get_settings()
    if (not settings.question_import_s2_enabled or not settings.question_import_s2_api_key
            or not settings.question_import_s2_base_url.startswith("https://")
            or settings.question_import_s2_model != "qwen3.8-flash"):
        raise ImportProblem("S2_NOT_CONFIGURED", "请先配置题目导入模型", 409)
    if not 0 < budget_cny <= settings.question_import_s2_max_budget_cny:
        raise ImportProblem("INVALID_S2_BUDGET", "全流程预算超出服务端允许范围")
    batch = _locked(db, batch_id)
    require_unexpired_import_batch(batch)
    if batch.status in {"cancelled", "completed", "completed_with_unassigned", "ended_partial"}:
        raise ImportProblem("COMMIT_CONFLICT", "已结束的批次不能启动自动流程", 409)
    state = deepcopy((batch.checkpoint or {}).get("automation") or {})
    if state.get("status") in {"queued", "running", "ready_for_confirmation"}:
        return batch  # Double clicks never create a second run or reset its budget.
    if state and state.get("status") != "paused":
        raise ImportProblem("COMMIT_CONFLICT", "此自动流程不能恢复", 409)
    if not state:
        s3 = (batch.checkpoint or {}).get("s3") or {}
        if (batch.stage in {"s2_queued", "s2_processing"}
                or any((s3.get(key) or {}).get("status") in {"queued", "processing", "running", "auto_claimed"}
                       for key in ("global_dedupe", "separate_answers", "answer_model_matching", "answer_generation", "labels"))):
            raise ImportProblem("COMMIT_CONFLICT", "现有模型任务正在处理，请完成后再接入自动全流程", 409)
        state = {"version": f"{batch.source_mode}-automation-v1", "run_id": uuid.uuid4().hex,
                 "authorized_by": str(teacher_id or batch.teacher_id or OWNER_SCOPE),
                 "started_at": datetime.now(timezone.utc).isoformat(),
                 "step": "files", "steps": {}, "retries": {}, "unknown_reserved_cny": 0.0,
                 "max_calls": settings.question_import_s2_max_calls}
    if budget_cny <= sum(costs(batch).values()) + float(state.get("unknown_reserved_cny") or 0):
        raise ImportProblem("AUTOMATION_BUDGET", "全流程预算须高于已记录费用和未知用量预留", 409)
    state.update(status="queued", budget_cny=budget_cny)
    state.pop("error_code", None)
    state.pop("error_message", None)
    state.pop("retry_at", None)
    if resume:
        # An explicit resume adopts the current server cap, so batches created
        # under an older lower limit can continue without restarting extraction.
        state["max_calls"] = settings.question_import_s2_max_calls
        state["retries"] = {}
        state["resume_requested"] = True
    _save(batch, state)
    return batch


def pause_automation(db, batch_id):
    batch = _locked(db, batch_id)
    state = deepcopy((batch.checkpoint or {}).get("automation") or {})
    if state.get("status") not in {"queued", "running", "paused"}:
        raise ImportProblem("COMMIT_CONFLICT", "当前没有可以暂停的自动流程", 409)
    state.update(status="paused", error_code="USER_PAUSED",
                 error_message="已暂停自动推进；在途请求会保存结果，点击继续可恢复")
    _save(batch, state)
    return batch


def _targets(db, batch):
    return [item for item in db.scalars(select(QuestionImportItem).where(
        QuestionImportItem.batch_id == batch.id).order_by(QuestionImportItem.ordinal))
        if active_candidate(item) and not item.is_fake
        and item.payload.get("teacher_decision", "pending") == "pending"]


def _stage_budget(batch, state, step):
    if call_counts(batch).get(step, 0) >= stage_call_limit(batch, step):
        raise ImportProblem("AUTOMATION_CALL_LIMIT", "本批全流程模型调用次数已达到上限", 409)
    charges = costs(batch)
    remaining = float(state["budget_cny"]) - sum(value for name, value in charges.items()
                                                   if name != step)
    remaining -= float(state.get("unknown_reserved_cny") or 0)
    if remaining <= charges.get(step, 0):
        raise ImportProblem("AUTOMATION_BUDGET", "全流程估算费用已达到阈值，请提高预算后继续", 409)
    return remaining


def _finish_step(batch, state, *, skipped=False):
    step = state["step"]
    state["steps"][step] = "skipped" if skipped else "completed"
    steps = steps_for(batch)
    index = steps.index(step) + 1
    state["step"] = steps[index] if index < len(steps) else "confirmation"
    state["status"] = "running" if index < len(steps) else "ready_for_confirmation"
    _save(batch, state)
    return True


def _failure(batch, state, code, message, *, unknown=False):
    retryable = code in {"MODEL_CONNECT_TIMEOUT", "MODEL_RESPONSE_TIMEOUT", "MODEL_REQUEST_FAILED",
                         "INVALID_MODEL_OUTPUT", "INCOMPLETE_MODEL_OUTPUT", "MODEL_OUTPUT_TRUNCATED",
                         "S3_LABEL_OUTPUT_INVALID", "S3_ANSWER_OUTPUT_INVALID", "WORKER_TIMEOUT"}
    retryable = retryable or code in {"S3_MATCH_FAILED", "S3_MATCH_OUTPUT_INVALID"}
    attempts = state["retries"].get(state["step"], 0)
    if unknown:
        fingerprint = f"{state['step']}:{code}:{state.get('step_attempt', 0)}"
        if fingerprint not in state.setdefault("unknown_attempts", []):
            state["unknown_attempts"].append(fingerprint)
            state["unknown_reserved_cny"] += (
                get_settings().question_import_s2_max_output_tokens
                * get_settings().question_import_s2_output_million_price_cny / 1_000_000 + 0.05)
    if retryable and not unknown and attempts < 2:
        state["retries"][state["step"]] = attempts + 1
        state["retry_at"] = (datetime.now(timezone.utc) + timedelta(seconds=10 * (attempts + 1))).isoformat()
        state["retry_requested"] = True
        state.update(error_code=code, error_message=f"{message}；正在等待自动重试")
    else:
        state.update(status="paused", error_code=code, error_message=message)
    _save(batch, state)
    return True


def _advance(db, batch):
    from app.services.question_import_s2_worker import start_s2
    from app.services.question_import_s3_answer_generation import start_answer_generation
    from app.services.question_import_s3_labels import start_labels
    from app.services.question_import_s4_review import run_catalog_review

    state = deepcopy(batch.checkpoint["automation"])
    require_unexpired_import_batch(batch)
    if batch.status in {"cancelled", "completed", "completed_with_unassigned", "ended_partial"}:
        state["status"] = "cancelled" if batch.status == "cancelled" else "completed"
        _save(batch, state)
        return True
    retry_at = state.get("retry_at")
    if retry_at and datetime.fromisoformat(retry_at) > datetime.now(timezone.utc):
        return False
    retry_requested = state.pop("retry_requested", False)
    resume_requested = state.pop("resume_requested", False)
    retry = bool(retry_requested or resume_requested)
    if retry:
        state.pop("retry_at", None)
        state["step_attempt"] = int(state.get("step_attempt") or 0) + 1
    state["status"] = "running"
    step = state["step"]
    s2 = (batch.checkpoint or {}).get("s2") or {}
    s3 = (batch.checkpoint or {}).get("s3") or {}
    if step == "files":
        if batch.stage == "file_validation_failed":
            if retry:
                retry_batch(db, batch.id)
            else:
                return _failure(batch, state, batch.error_code or "INVALID_FILE", batch.error_message or "文件校验失败")
        if batch.stage not in {"files_saved", "validating_files"}:
            return _finish_step(batch, state)
    elif step == "extraction":
        if batch.stage == "s2_completed":
            if s2.get("cost_unknown"):
                if not retry:
                    return _failure(batch, state, "MODEL_USAGE_UNKNOWN",
                                    "题目已提取，但模型用量不明；已保留结果与费用预留，请核对后继续", unknown=True)
                s2 = {**s2, "cost_unknown": False, "unknown_cost_retries": [
                    *(s2.get("unknown_cost_retries") or []),
                    {"at": datetime.now(timezone.utc).isoformat(), "prior_error_code": "MODEL_USAGE_UNKNOWN"}]}
                batch.checkpoint = {**batch.checkpoint, "s2": s2}
            return _finish_step(batch, state)
        if batch.stage in {"awaiting_s2", "s2_budget_paused"}:
            if batch.stage == "s2_budget_paused" and not retry:
                return _failure(batch, state, batch.error_code or "AUTOMATION_BUDGET",
                                batch.error_message or "题目识别已暂停", unknown=bool(s2.get("cost_unknown")))
            start_s2(db, batch.id, budget_cny=_stage_budget(batch, state, step))
            _save(batch, state)
            return True
        if batch.stage == "s2_failed":
            if retry:
                retry_batch(db, batch.id)
                _save(batch, state)
                return True
            return _failure(batch, state, batch.error_code or "S2_FAILED", batch.error_message or "题目提取失败",
                            unknown=bool(s2.get("cost_unknown")) or batch.error_code == "MODEL_RESPONSE_TIMEOUT")
    elif step == "dedupe":
        task = s3.get("global_dedupe") or {}
        if task.get("status") == "completed":
            return _finish_step(batch, state)
        if task.get("status") in {"failed", "pending_budget"}:
            if not retry:
                return _failure(batch, state, task.get("error_code", "S3_GLOBAL_FAILED"),
                                task.get("error_message", "批内去重失败"),
                                unknown=bool(task.get("cost_may_have_occurred")))
            # The existing dedupe worker owns paid dispatch; preserve earlier attempts.
            history = list(s3.get("global_dedupe_history") or []) + [deepcopy(task)]
            s3 = {**s3, "global_dedupe_history": history}
            s3.pop("global_dedupe", None)
        if retry or (not task and not state.get("dedupe_dispatched")):
            available = _stage_budget(batch, state, "dedupe")
            checkpoint = dict(batch.checkpoint or {})
            checkpoint["s2"] = {**s2, "auto_global_dedupe": True,
                                "budget_cny": available + float(s2.get("estimated_cny") or 0)}
            checkpoint["s3"] = s3
            batch.checkpoint = checkpoint
            state["dedupe_dispatched"] = True
            _save(batch, state)
            return True
    elif step == "answer_extraction":
        from app.services.question_import_s3_separate import start_separate_answers
        task = deepcopy(s3.get("separate_answers") or {})
        if task.get("cost_unknown"):
            if not resume_requested:
                return _failure(batch, state, task.get("error_code") or "MODEL_USAGE_UNKNOWN",
                                "答案识别用量不明；已保留结果与费用预留，请核对后继续", unknown=True)
            task["cost_unknown"] = False
            task.setdefault("unknown_cost_retries", []).append({
                "at": datetime.now(timezone.utc).isoformat(),
                "prior_error_code": task.get("error_code") or "MODEL_USAGE_UNKNOWN"})
            s3 = {**s3, "separate_answers": task}
            batch.checkpoint = {**batch.checkpoint, "s3": s3}
        if task.get("status") == "completed":
            return _finish_step(batch, state)
        if resume_requested and task.get("status") == "queued":
            task.update(budget_cny=_stage_budget(batch, state, step),
                        call_limit=stage_call_limit(batch, step))
            batch.checkpoint = {**batch.checkpoint, "s3": {**s3, "separate_answers": task}}
            _save(batch, state)
            return True
        if task.get("status") in {"failed", "paused"} and not retry:
            return _failure(batch, state, task.get("error_code", "S3_ANSWER_FAILED"),
                            task.get("error_message", "答案文件识别失败"))
        if not task or (retry and task.get("status") in {"failed", "paused"}):
            start_separate_answers(db, batch.id, budget_cny=_stage_budget(batch, state, step), automatic=True)
            stages = dict(batch.checkpoint.get("s3") or {})
            stages["separate_answers"] = {**stages["separate_answers"],
                                          "call_limit": stage_call_limit(batch, step)}
            batch.checkpoint = {**batch.checkpoint, "s3": stages}
            _save(batch, state)
            return True
    elif step in {"catalog", "final_check"}:
        run_catalog_review(db, batch.id)
        return _finish_step(batch, state)
    elif step == "source_answers":
        from app.services.question_import_s3 import reconcile_source_answers
        prior = s3.get("source_answer_reconciliation") or {}
        reconcile_source_answers(db, batch.id, force=bool(prior.get("manual_candidate_changes_pending")))
        return _finish_step(batch, state)
    elif step == "answer_matching":
        from app.services.question_import_s3_answer_match import start_answer_matching, _new_state
        task = s3.get("answer_model_matching") or {}
        if task.get("status") == "completed" and not task.get("cost_unknown"):
            return _finish_step(batch, state, skipped=not task.get("groups"))
        if task.get("status") in {"failed", "pending_budget"} and not retry:
            return _failure(batch, state, task.get("error_code", "S3_MATCH_FAILED"),
                            task.get("error_message", "资料答案配对失败"), unknown=bool(task.get("cost_unknown")))
        if not task or (retry and task.get("status") in {"failed", "pending_budget"}):
            if not task:
                planned = _new_state(batch, _targets(db, batch), 0)
                if not planned["groups"]:
                    batch.checkpoint = {**batch.checkpoint, "s3": {**s3, "answer_model_matching": planned}}
                    return _finish_step(batch, state, skipped=True)
            start_answer_matching(db, batch.id, budget_cny=_stage_budget(batch, state, step))
            stages = dict(batch.checkpoint.get("s3") or {})
            stages["answer_model_matching"] = {**stages["answer_model_matching"],
                                                "call_limit": stage_call_limit(batch, step)}
            batch.checkpoint = {**batch.checkpoint, "s3": stages}
            _save(batch, state)
            return True
    elif step in {"answers", "labels"}:
        key = "answer_generation" if step == "answers" else "labels"
        task = s3.get(key) or {}
        if task.get("status") == "completed" and not task.get("cost_unknown"):
            return _finish_step(batch, state)
        if task.get("status") in {"failed", "paused"} and not retry:
            return _failure(batch, state, task.get("error_code", "MODEL_REQUEST_FAILED"),
                            task.get("error_message", "模型处理失败"), unknown=bool(task.get("cost_unknown")))
        if not task or (retry and task.get("status") in {"failed", "paused"}):
            targets = _targets(db, batch)
            if step == "answers":
                targets = [item for item in targets if not usable_answer(item.payload)]
            if not targets and not task.get("groups"):
                return _finish_step(batch, state, skipped=True)
            amount = _stage_budget(batch, state, step)
            if step == "answers":
                start_answer_generation(db, batch.id, budget_cny=amount,
                                        retry_unknown_cost=bool(task.get("cost_unknown")))
            else:
                start_labels(db, batch.id, budget_cny=amount)
            current = dict(batch.checkpoint or {})
            stages = dict(current.get("s3") or {})
            stages[key] = {**stages[key], "call_limit": stage_call_limit(batch, step)}
            batch.checkpoint = {**current, "s3": stages}
            _save(batch, state)
            return True
    # Persist dispatch/resume bookkeeping once, then yield to the model workers.
    if (retry or batch.checkpoint.get("automation", {}).get("status") == "queued"
            or state.get("costs") != costs(batch)):
        _save(batch, state)
        return True
    return False


def process_automation_one():
    with SessionLocal() as db:
        ids = list(db.scalars(select(QuestionImportBatch.id).where(
            QuestionImportBatch.owner_scope == OWNER_SCOPE,
            QuestionImportBatch.source_mode.in_(("questions_only", "combined", "separate")),
            active_owner(QuestionImportBatch.teacher_id),
            QuestionImportBatch.checkpoint["automation"]["status"].astext.in_(("queued", "running")),
        ).order_by(QuestionImportBatch.created_at, QuestionImportBatch.id)))
        for batch_id in ids:
            batch = db.scalar(select(QuestionImportBatch).where(
                QuestionImportBatch.id == batch_id,
                QuestionImportBatch.checkpoint["automation"]["status"].astext.in_(("queued", "running")),
            ).with_for_update(skip_locked=True))
            if batch is None:
                continue
            try:
                with automation_authorization(batch.id):
                    changed = _advance(db, batch)
                if changed:
                    db.commit()
                    return True
            except ImportProblem as exc:
                state = deepcopy(batch.checkpoint["automation"])
                state.update(status="paused", error_code=exc.code, error_message=str(exc))
                _save(batch, state)
                db.commit()
                return True
            except Exception:
                logger.exception("Import automation failed for batch %s", batch_id)
                db.rollback()
                batch = db.scalar(select(QuestionImportBatch).where(
                    QuestionImportBatch.id == batch_id).with_for_update())
                if batch is not None and batch.checkpoint.get("automation", {}).get("status") in {"queued", "running"}:
                    state = deepcopy(batch.checkpoint["automation"])
                    state.update(status="paused", error_code="AUTOMATION_INTERNAL",
                                 error_message="自动处理遇到异常，已保留结果，请检查后继续")
                    _save(batch, state)
                    db.commit()
                return True
            db.rollback()
    return False
