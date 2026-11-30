from __future__ import annotations

import asyncio
import threading

from app.main import _question_import_loop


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
