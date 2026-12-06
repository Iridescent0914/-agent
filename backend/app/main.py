from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from typing import Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.router import api_router
from app.core.config import get_settings
from app.services.maintenance import (
    run_system_maintenance,
    seconds_until_next_business_midnight,
)
from app.services.question_import import ImportProblem
from app.services.question_import_capacity import model_task_slots
from app.services.question_import_worker import process_file_validation_one
from app.services.question_import_s2_worker import process_s2_one
from app.services.question_import_s3_global import process_global_dedupe_one
from app.services.question_import_s3_separate import process_separate_answers_one
from app.services.question_import_s3_answer_match import process_answer_matching_one
from app.services.question_import_s3_answer_generation import process_answer_generation_one
from app.services.question_import_s3_labels import process_labels_one
from app.services.assessment import AssessmentProblem
from app.services.assessment_worker import process_one as process_assessment
from app.services.vision_page_worker import process_one as process_vision_page
from app.services.answer_upload_worker import process_one as process_answer_upload
from app.services.assignment_grading_worker import process_one as process_assignment_grading


settings = get_settings()
settings.web_asset_dir.mkdir(parents=True, exist_ok=True)
for chapter in ("rational", "expr"):
    (settings.web_asset_dir / chapter).mkdir(parents=True, exist_ok=True)
settings.teacher_asset_dir.mkdir(parents=True, exist_ok=True)

logger = logging.getLogger(__name__)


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


@asynccontextmanager
async def lifespan(_: FastAPI):
    stop = asyncio.Event()
    task = asyncio.create_task(_maintenance_loop(stop))
    import_lanes = (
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
    try:
        yield
    finally:
        stop.set()
        await task
        await asyncio.gather(*import_tasks)
        await asyncio.gather(*assessment_tasks, *vision_tasks)
        await asyncio.gather(*upload_tasks)
        await asyncio.gather(*grading_tasks)
        teaching_executor.shutdown(wait=True)


app = FastAPI(title=settings.app_name, version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)
app.include_router(api_router, prefix=settings.api_v1_prefix)
for chapter in ("rational", "expr"):
    app.mount(
        f"/assets/{chapter}",
        StaticFiles(directory=settings.web_asset_dir / chapter),
        name=f"assets-{chapter}",
    )
app.mount(
    "/assets/teacher",
    StaticFiles(directory=settings.teacher_asset_dir),
    name="teacher-assets",
)


@app.exception_handler(HTTPException)
async def http_exception_handler(_: Request, exc: HTTPException) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"code": f"http_{exc.status_code}", "message": str(exc.detail), "details": None},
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
                 "details": jsonable_encoder(exc.errors(), custom_encoder={ValueError: str})},
    )
