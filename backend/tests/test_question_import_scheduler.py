from __future__ import annotations

import asyncio
import importlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from app.api.routes.question_imports import S3ReviewRequest, run_batch_dedup
from app.main import _question_import_loop, _run_import_one
from app.services.question_import import ImportProblem
import app.services.question_import_capacity as import_capacity
from app.services.question_import_capacity import ModelTaskCapacity

import_main = importlib.import_module("app.main")


def test_lifespan_starts_separate_worker_pools(monkeypatch):
    seen = []

    async def fake_import_loop(stop, process, lane, *, paid_model=False, model_requests=1):
        seen.append((lane.split("-")[0], process, paid_model, model_requests))
        await stop.wait()

    async def fake_other_loop(stop, *_args):
        await stop.wait()

    monkeypatch.setattr(import_main, "_question_import_loop", fake_import_loop)
    for name in ("_maintenance_loop", "_assessment_loop", "_vision_page_loop"):
        monkeypatch.setattr(import_main, name, fake_other_loop)

    async def scenario():
        async with import_main.lifespan(import_main.app):
            await asyncio.sleep(0)

    asyncio.run(scenario())
    expected = {
        "automation": (import_main.process_automation_one, 1, False, 1),
        "S1": (import_main.process_file_validation_one, import_main.settings.question_import_s1_workers, False, 1),
        "S2": (import_main.process_s2_one, import_main.settings.question_import_s2_workers, True,
               import_main.settings.question_import_s2_parallel_units),
        "S3/dedupe": (import_main.process_global_dedupe_one, import_main.settings.question_import_s3_dedupe_workers, True, 1),
        "S3/separate": (import_main.process_separate_answers_one, import_main.settings.question_import_s3_separate_workers, True,
                        import_main.settings.question_import_s2_parallel_units),
        "S3/match": (import_main.process_answer_matching_one, import_main.settings.question_import_s3_match_workers, True, 1),
        "S3/generation": (import_main.process_answer_generation_one, import_main.settings.question_import_s3_generation_workers, True, 1),
        "S3/labels": (import_main.process_labels_one, import_main.settings.question_import_s3_label_workers, True,
                      import_main.settings.question_import_s3_label_parallel_groups),
    }
    for lane, (process, count, paid_model, model_requests) in expected.items():
        assert seen.count((lane, process, paid_model, model_requests)) == count


def test_file_validation_and_s3_can_run_while_s2_model_call_is_blocked():
    s2_started = threading.Event()
    s2_finished = threading.Event()
    release_s2 = threading.Event()
    s1_started = threading.Event()
    s3_started = threading.Event()

    def slow_s2() -> bool:
        s2_started.set()
        release_s2.wait(timeout=5)
        s2_finished.set()
        return False

    def run_s1() -> bool:
        s1_started.set()
        return False

    def run_s3() -> bool:
        s3_started.set()
        return False

    async def scenario() -> None:
        stop = asyncio.Event()
        s2_task = asyncio.create_task(_question_import_loop(stop, slow_s2, "S2"))
        s1_task = None
        s3_task = None
        try:
            assert await asyncio.to_thread(s2_started.wait, 2)
            s1_task = asyncio.create_task(_question_import_loop(stop, run_s1, "S1"))
            s3_task = asyncio.create_task(_question_import_loop(stop, run_s3, "S3"))
            assert await asyncio.to_thread(s1_started.wait, 2)
            assert await asyncio.to_thread(s3_started.wait, 2)
            assert not s2_finished.is_set()
        finally:
            stop.set()
            release_s2.set()
            await asyncio.gather(*(task for task in (s1_task, s2_task, s3_task) if task is not None))

    asyncio.run(scenario())


def test_two_batches_in_one_lane_can_run_concurrently():
    started = threading.Barrier(3)
    release = threading.Event()

    def blocked_work():
        started.wait(timeout=3)
        release.wait(timeout=3)
        return False

    async def scenario():
        stop = asyncio.Event()
        tasks = [asyncio.create_task(_question_import_loop(stop, blocked_work, f"S2-{i}")) for i in range(2)]
        try:
            await asyncio.wait_for(asyncio.to_thread(started.wait, 3), timeout=4)
        finally:
            stop.set()
            release.set()
            await asyncio.gather(*tasks)

    asyncio.run(scenario())


def test_model_capacity_waits_before_claiming_batch(monkeypatch):
    monkeypatch.setattr(import_main, "model_task_slots", ModelTaskCapacity(1))
    first_started = threading.Event()
    release = threading.Event()
    second_started = threading.Event()

    def slow_model():
        first_started.set()
        release.wait(timeout=3)
        return False

    def next_model():
        second_started.set()
        return False

    async def scenario():
        stop = asyncio.Event()
        first = asyncio.create_task(_run_import_one(stop, slow_model, paid_model=True))
        second = None
        try:
            assert await asyncio.to_thread(first_started.wait, 2)
            second = asyncio.create_task(_run_import_one(stop, next_model, paid_model=True))
            await asyncio.sleep(0.1)
            assert not second_started.is_set()
            release.set()
            assert await asyncio.wait_for(second, timeout=2) is False
        finally:
            release.set()
            stop.set()
            await asyncio.gather(*(task for task in (first, second) if task is not None))

    asyncio.run(scenario())


def test_model_capacity_serves_waiting_stages_in_order(monkeypatch):
    capacity = ModelTaskCapacity(1)
    monkeypatch.setattr(import_main, "model_task_slots", capacity)
    first_started = threading.Event()
    release_first = threading.Event()
    order = []

    def first_model():
        order.append("first")
        first_started.set()
        release_first.wait(timeout=3)
        return False

    def model(name):
        order.append(name)
        return False

    async def wait_for_waiters(count):
        while capacity.waiting_count < count:
            await asyncio.sleep(0.01)

    async def scenario():
        stop = asyncio.Event()
        first = asyncio.create_task(_run_import_one(stop, first_model, paid_model=True))
        second = third = None
        try:
            assert await asyncio.to_thread(first_started.wait, 2)
            second = asyncio.create_task(_run_import_one(stop, lambda: model("second"), paid_model=True))
            await asyncio.wait_for(wait_for_waiters(1), timeout=2)
            third = asyncio.create_task(_run_import_one(stop, lambda: model("third"), paid_model=True))
            await asyncio.wait_for(wait_for_waiters(2), timeout=2)
            release_first.set()
            await asyncio.wait_for(asyncio.gather(first, second, third), timeout=3)
        finally:
            release_first.set()
            stop.set()
            await asyncio.gather(*(task for task in (first, second, third) if task is not None))

    asyncio.run(scenario())
    assert order == ["first", "second", "third"]


def test_manual_model_slot_shares_capacity_with_background(monkeypatch):
    capacity = ModelTaskCapacity(1)
    monkeypatch.setattr(import_main, "model_task_slots", capacity)
    monkeypatch.setattr(import_capacity, "model_task_slots", capacity)
    started = threading.Event()

    async def scenario():
        stop = asyncio.Event()
        with import_capacity.model_task_slot():
            task = asyncio.create_task(_run_import_one(
                stop, lambda: started.set() or False, paid_model=True))
            await asyncio.sleep(0.1)
            assert not started.is_set()
        assert await asyncio.wait_for(task, timeout=2) is False

    asyncio.run(scenario())
    assert started.is_set()


def test_model_capacity_reserves_peak_requests_before_claiming_batch(monkeypatch):
    capacity = ModelTaskCapacity(6, request_limit=3)
    monkeypatch.setattr(import_main, "model_task_slots", capacity)
    first_started = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()

    def first_model():
        first_started.set()
        release_first.wait(timeout=3)
        return False

    async def scenario():
        stop = asyncio.Event()
        first = asyncio.create_task(_run_import_one(
            stop, first_model, paid_model=True, model_requests=3))
        second = None
        try:
            assert await asyncio.to_thread(first_started.wait, 2)
            second = asyncio.create_task(_run_import_one(
                stop, lambda: second_started.set() or False, paid_model=True, model_requests=1))
            await asyncio.sleep(0.1)
            assert not second_started.is_set()
            assert capacity.waiting_count == 1
            release_first.set()
            assert await asyncio.wait_for(second, timeout=2) is False
        finally:
            release_first.set()
            stop.set()
            await asyncio.gather(*(task for task in (first, second) if task is not None))

    asyncio.run(scenario())
    assert second_started.is_set()


def test_model_capacity_allows_mixed_stages_up_to_both_limits():
    capacity = ModelTaskCapacity(3, request_limit=5)
    first, second, third, fourth = (object() for _ in range(4))
    assert capacity.try_acquire(first, 3)
    assert capacity.try_acquire(second, 1)
    assert capacity.try_acquire(third, 1)
    assert not capacity.try_acquire(fourth, 1)
    capacity.release(second)
    assert capacity.try_acquire(fourth, 1)
    capacity.release(first)
    capacity.release(third)
    capacity.release(fourth)


def test_model_capacity_rejects_unreservable_task():
    capacity = ModelTaskCapacity(6, request_limit=2)
    try:
        capacity.try_acquire(object(), 3)
    except ValueError:
        pass
    else:
        raise AssertionError("an oversized reservation would wait forever")


def test_many_contending_model_tasks_finish_within_both_capacity_limits():
    capacity = ModelTaskCapacity(6, request_limit=9)
    requests_per_task = [3, 2, 1] * 10
    start = threading.Barrier(len(requests_per_task) + 1)
    lock = threading.Lock()
    active = reserved = peak_active = peak_reserved = 0

    def run(requests: int) -> None:
        nonlocal active, reserved, peak_active, peak_reserved
        ticket = object()
        start.wait(timeout=5)
        capacity.acquire(ticket, requests)
        try:
            with lock:
                active += 1
                reserved += requests
                peak_active = max(peak_active, active)
                peak_reserved = max(peak_reserved, reserved)
            time.sleep(0.02)
        finally:
            with lock:
                active -= 1
                reserved -= requests
            capacity.release(ticket)

    with ThreadPoolExecutor(max_workers=len(requests_per_task)) as pool:
        futures = [pool.submit(run, requests) for requests in requests_per_task]
        start.wait(timeout=5)
        for future in futures:
            future.result(timeout=5)

    assert 1 < peak_active <= 6
    assert peak_reserved <= 9
    assert active == reserved == capacity.waiting_count == 0


def test_invalid_manual_dedupe_does_not_wait_for_model_capacity(monkeypatch):
    def fail_if_capacity_requested():
        pytest.fail("invalid operator token entered the model queue")

    monkeypatch.setattr(import_capacity, "model_task_slot", fail_if_capacity_requested)
    with pytest.raises(ImportProblem) as error:
        run_batch_dedup(uuid4(), S3ReviewRequest(budget_cny=1), db=None, operator_token=None)
    assert error.value.code == "S2_OPERATOR_REQUIRED"
