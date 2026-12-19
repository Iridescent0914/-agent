from __future__ import annotations

import asyncio
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from typing import Callable
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.router import api_router
from app.core.config import get_settings
from app.services.maintenance import (
    run_system_maintenance,
    seconds_until_next_business_midnight,
)
from app.services.question_import import ImportProblem
from app.services.question_import_capacity import model_task_slots
from app.services.question_import_worker import process_file_validation_one
from app.services.question_import_automation import process_automation_one
from app.services.question_import_s2_worker import process_s2_one
from app.services.question_import_s3_global import process_global_dedupe_one
from app.services.question_import_s3_separate import process_separate_answers_one
from app.services.question_import_s3_answer_match import process_answer_matching_one
from app.services.question_import_s3_answer_generation import process_answer_generation_one
from app.services.question_import_s3_labels import process_labels_one
from app.services.question_relabel import process_one as process_question_relabel
from app.services.assessment import AssessmentProblem
from app.services.assessment_worker import process_one as process_assessment
from app.services.vision_page_worker import process_one as process_vision_page
from app.services.answer_upload_worker import process_one as process_answer_upload
from app.services.assignment_grading_worker import process_one as process_assignment_grading
from app.services.import_teacher_auth import ensure_auth_configuration
from app.services.protected_assets import LegacyAssetRedirect, ProtectedStaticFiles
from app.services.csrf import CSRFMiddleware, AuditFailureMiddleware
from app.services.assignment_export_worker import process_one as process_export


settings = get_settings()
settings.web_asset_dir.mkdir(parents=True, exist_ok=True)
for chapter in ("rational", "expr"):
    (settings.web_asset_dir / chapter).mkdir(parents=True, exist_ok=True)
settings.teacher_asset_dir.mkdir(parents=True, exist_ok=True)

logger = logging.getLogger(__name__)


def validate_startup_security() -> None:
    """Reject a production configuration that could expose private records."""
    try:
        ensure_auth_configuration()
    except HTTPException as exc:
        raise RuntimeError(f"Production requires secure authentication configuration: {exc.detail}") from exc
    if settings.app_env not in {"development", "test"} and not settings.question_import_secure_cookies:
        raise RuntimeError("Production requires secure session cookies")
    if settings.app_env not in {"development", "test"}:
        if any(os.environ.get(name) for name in ('POSTGRES_PASSWORD', 'POSTGRES_PASSWORD_FILE',
                'MIGRATION_DATABASE_URL', 'DATABASE_ADMIN_URL', 'DB_ADMIN_PASSWORD', 'DB_ADMIN_PASSWORD_FILE')):
            raise RuntimeError('生产业务进程不应接收数据库管理员或迁移凭据，请使用独立初始化服务')
        if settings.database_url_file and os.environ.get('DATABASE_URL'):
            raise RuntimeError('使用数据库连接密钥文件时，请移除运行环境中的明文 DATABASE_URL')
        if not settings.cors_origin_list:
            raise RuntimeError("Production requires explicit HTTPS origins")
        for origin in settings.cors_origin_list:
            parsed = urlsplit(origin)
            if (parsed.scheme != "https" or not parsed.hostname or parsed.hostname in {"localhost", "127.0.0.1", "::1"}
                or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment or "*" in origin):
                raise RuntimeError("Production requires explicit HTTPS origins without paths or credentials")
        if settings.stage6_production_enabled:
            from app.services.vision_bailian import configuration as vision_configuration
            from app.services.equivalence_bailian import configuration as text_configuration
            try:
                if vision_configuration()["provider"] != "bailian" or text_configuration()["provider"] != "bailian":
                    raise ValueError()
            except ValueError:
                raise RuntimeError("Production model processing requires configured real providers") from None


async def _maintenance_loop(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.to_thread(run_system_maintenance)
        except Exception:
            logger.exception("system maintenance failed")
        timeout = min(
            max(settings.maintenance_interval_seconds, 60),
            seconds_until_next_business_midnight() + 1,
        )
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(
                stop.wait(), timeout=timeout
            )


async def _run_import_one(stop: asyncio.Event, process: Callable[[], bool], *, paid_model: bool,
                          model_requests: int = 1) -> bool:
    if not paid_model:
        return await asyncio.to_thread(process)
    ticket = object()
    acquired = False
    try:
        while not stop.is_set():
            if model_task_slots.try_acquire(ticket, model_requests):
                acquired = True
                if stop.is_set():
                    return False
                return await asyncio.to_thread(process)
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=0.1)
        return False
    finally:
        if acquired:
            model_task_slots.release(ticket)
        else:
            model_task_slots.cancel(ticket)


async def _question_import_loop(stop: asyncio.Event, process: Callable[[], bool], lane: str,
                                *, paid_model: bool = False, model_requests: int = 1) -> None:
    while not stop.is_set():
        try:
            while not stop.is_set() and await _run_import_one(
                    stop, process, paid_model=paid_model, model_requests=model_requests):
                pass
        except Exception:
            logger.exception("question import %s worker failed", lane)
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=max(settings.question_import_worker_interval_seconds, 5))


async def _assessment_loop(stop: asyncio.Event, executor: ThreadPoolExecutor | None = None) -> None:
    while not stop.is_set():
        try:
            while not stop.is_set() and await asyncio.get_running_loop().run_in_executor(executor, process_assessment):
                pass
        except Exception as exc:
            # SQL/provider exception text may include private answer snapshots.
            logger.error("stage6 assessment worker failed (%s)", type(exc).__name__)
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=settings.stage6_worker_interval_seconds)


async def _vision_page_loop(stop: asyncio.Event, executor: ThreadPoolExecutor | None = None) -> None:
    while not stop.is_set():
        try:
            while not stop.is_set() and await asyncio.get_running_loop().run_in_executor(executor, process_vision_page):
                pass
        except Exception as exc:
            logger.error("stage6 page vision worker failed (%s)", type(exc).__name__)
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=settings.stage6_worker_interval_seconds)


async def _answer_upload_loop(stop: asyncio.Event, executor: ThreadPoolExecutor | None = None) -> None:
    while not stop.is_set():
        try:
            while not stop.is_set() and await asyncio.get_running_loop().run_in_executor(executor, process_answer_upload):
                pass
        except Exception as exc:
            logger.error("stage6 batch identity worker failed (%s)", type(exc).__name__)
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=settings.stage6_worker_interval_seconds)


async def _assignment_grading_loop(stop: asyncio.Event, executor: ThreadPoolExecutor | None = None) -> None:
    while not stop.is_set():
        try:
            while not stop.is_set() and await asyncio.get_running_loop().run_in_executor(executor, process_assignment_grading):
                pass
        except Exception as exc:
            logger.error("stage6 assignment grading worker failed (%s)", type(exc).__name__)
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=settings.stage6_worker_interval_seconds)


async def _export_loop(stop: asyncio.Event, executor: ThreadPoolExecutor) -> None:
    from functools import partial
    while not stop.is_set():
        try:
            worked = await asyncio.get_running_loop().run_in_executor(executor, partial(process_export, stop=stop))
            if worked:
                continue
        except Exception as exc:
            logger.error('assignment export worker failed (%s)', type(exc).__name__)
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=2)


@asynccontextmanager
async def lifespan(_: FastAPI):
    validate_startup_security()
    if settings.app_env == 'production':
        from app.core.database import verify_runtime_database
        await asyncio.to_thread(verify_runtime_database)
    stop = asyncio.Event()
    task = asyncio.create_task(_maintenance_loop(stop))
    import_lanes = (
        ("automation", process_automation_one, 1, False, 1),
        ("S1", process_file_validation_one, settings.question_import_s1_workers, False, 1),
        ("S2", process_s2_one, settings.question_import_s2_workers, True,
         settings.question_import_s2_parallel_units),
        ("S3/dedupe", process_global_dedupe_one, settings.question_import_s3_dedupe_workers, True, 1),
        ("S3/separate", process_separate_answers_one, settings.question_import_s3_separate_workers, True,
         settings.question_import_s2_parallel_units),
        ("S3/match", process_answer_matching_one, settings.question_import_s3_match_workers, True, 1),
        ("S3/generation", process_answer_generation_one, settings.question_import_s3_generation_workers, True, 1),
        ("S3/labels", process_labels_one, settings.question_import_s3_label_workers, True,
         settings.question_import_s3_label_parallel_groups),
        ("question-relabel", process_question_relabel, 1, True,
         settings.question_relabel_parallel_groups),
    )
    import_tasks = [
        asyncio.create_task(_question_import_loop(stop, process, f"{lane}-{index + 1}",
                                                  paid_model=paid_model, model_requests=model_requests))
        for lane, process, count, paid_model, model_requests in import_lanes for index in range(count)
    ]
    # Import and maintenance keep the default executor. Teaching queues get
    # reserved execution capacity even while import model requests are waiting.
    teaching_executor = ThreadPoolExecutor(thread_name_prefix="teaching", max_workers=(settings.stage6_text_workers
        + settings.stage6_vision_workers + settings.stage6_answer_upload_workers + settings.stage6_grading_workers))
    assessment_tasks = [asyncio.create_task(_assessment_loop(stop, teaching_executor)) for _ in range(settings.stage6_text_workers)]
    vision_tasks = [asyncio.create_task(_vision_page_loop(stop, teaching_executor)) for _ in range(settings.stage6_vision_workers)]
    upload_tasks = [asyncio.create_task(_answer_upload_loop(stop, teaching_executor))
                    for _ in range(settings.stage6_answer_upload_workers)]
    grading_tasks = [asyncio.create_task(_assignment_grading_loop(stop, teaching_executor)) for _ in range(settings.stage6_grading_workers)]
    export_executor = ThreadPoolExecutor(thread_name_prefix='assignment-export', max_workers=settings.assignment_export_concurrency)
    export_tasks = ([asyncio.create_task(_export_loop(stop, export_executor))
        for _ in range(settings.assignment_export_concurrency)] if settings.assignment_export_embedded_worker else [])
    try:
        yield
    finally:
        stop.set()
        await task
        await asyncio.gather(*import_tasks)
        await asyncio.gather(*assessment_tasks, *vision_tasks)
        await asyncio.gather(*upload_tasks)
        await asyncio.gather(*grading_tasks)
        await asyncio.gather(*export_tasks)
        export_executor.shutdown(wait=True)
        teaching_executor.shutdown(wait=True)


app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)
app.add_middleware(AuditFailureMiddleware)
app.add_middleware(CSRFMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["X-CSRF-Token"],
)
app.include_router(api_router, prefix=settings.api_v1_prefix)
for kind, directory in (
    ("rational", settings.web_asset_dir / "rational"),
    ("expr", settings.web_asset_dir / "expr"),
    ("teacher", settings.teacher_asset_dir),
):
    protected_path = f"{settings.api_v1_prefix}/assets/{kind}"
    app.mount(
        protected_path,
        ProtectedStaticFiles(directory=directory),
        name=f"protected-assets-{kind}",
    )
    app.mount(
        f"/assets/{kind}",
        LegacyAssetRedirect(api_path=protected_path),
        name=f"assets-{kind}",
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(_: Request, exc: HTTPException) -> JSONResponse:
    headers = dict(exc.headers or {})
    if exc.status_code in {401, 403}:
        headers["Cache-Control"] = "no-store"
    return JSONResponse(
        status_code=exc.status_code,
        content={"code": f"http_{exc.status_code}", "message": str(exc.detail), "details": None},
        headers=headers,
    )


@app.exception_handler(ImportProblem)
async def import_problem_handler(_: Request, exc: ImportProblem) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={
        "code": exc.code, "message": str(exc), "details": exc.details,
    })


@app.exception_handler(AssessmentProblem)
async def assessment_problem_handler(_: Request, exc: AssessmentProblem) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={
        "code": exc.code, "message": str(exc), "task_id": str(exc.task_id) if exc.task_id else None,
        "unit_key": None, "retryable": exc.retryable,
    })


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    _: Request, exc: RequestValidationError
) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={"code": "validation_error", "message": "请求参数无效",
                 "details": jsonable_encoder(safe_validation_errors(exc.errors()))},
    )


def safe_validation_errors(errors: list[dict]) -> list[dict]:
    """Keep validation locations and rules without reflecting submitted secrets.

    Pydantic inputs can contain an entire request body, including passwords on
    unrelated field errors. Context may also retain the original ValueError or
    raw payload. Neither belongs in a client response. Custom validator messages
    can interpolate those values, so use a stable message for those failures.
    """
    result = []
    for error in errors:
        safe = {key: value for key, value in error.items() if key in {"type", "loc", "msg", "url"}}
        if safe.get("type") in {"value_error", "assertion_error"}:
            safe["msg"] = "Invalid value"
        result.append(safe)
    return result
