"""Process-wide capacity for paid question import model tasks."""

from collections import deque
from contextlib import contextmanager
from threading import Condition
from typing import Iterator

from app.core.config import get_settings


class ModelTaskCapacity:
    """FIFO admission before a worker claims a database batch."""

    def __init__(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("model task capacity must be positive")
        self._limit = limit
        self._active = 0
        self._waiters: deque[object] = deque()
        self._condition = Condition()

    def _queue(self, ticket: object) -> None:
        if ticket not in self._waiters:
            self._waiters.append(ticket)

    def try_acquire(self, ticket: object) -> bool:
        with self._condition:
            self._queue(ticket)
            if self._waiters[0] is ticket and self._active < self._limit:
                self._waiters.popleft()
                self._active += 1
                self._condition.notify_all()
                return True
            return False

    def acquire(self, ticket: object) -> None:
        with self._condition:
            self._queue(ticket)
            while self._waiters[0] is not ticket or self._active >= self._limit:
                self._condition.wait()
            self._waiters.popleft()
            self._active += 1
            self._condition.notify_all()

    def cancel(self, ticket: object) -> None:
        with self._condition:
            if ticket in self._waiters:
                self._waiters.remove(ticket)
                self._condition.notify_all()

    def release(self) -> None:
        with self._condition:
            if self._active < 1:
                raise RuntimeError("model task capacity released without an owner")
            self._active -= 1
            self._condition.notify_all()

    @property
    def waiting_count(self) -> int:
        with self._condition:
            return len(self._waiters)


model_task_slots = ModelTaskCapacity(get_settings().question_import_model_task_slots)


@contextmanager
def model_task_slot() -> Iterator[None]:
    """Include a synchronous, teacher-triggered model task in the same limit."""
    ticket = object()
    model_task_slots.acquire(ticket)
    try:
        yield
    finally:
        model_task_slots.release()
