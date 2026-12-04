"""Process-wide admission for paid question import jobs and their model calls."""

from collections import deque
from contextlib import contextmanager
from threading import Condition
from typing import Iterator

from app.core.config import get_settings


class ModelTaskCapacity:
    """FIFO admission before a worker claims a batch, reserving peak call capacity."""

    def __init__(self, limit: int, request_limit: int | None = None) -> None:
        if limit < 1 or (request_limit is not None and request_limit < 1):
            raise ValueError("model capacity must be positive")
        self._limit = limit
        self._request_limit = request_limit if request_limit is not None else limit
        self._active: dict[object, int] = {}
        self._reserved_requests = 0
        self._waiters: deque[object] = deque()
        self._pending: dict[object, int] = {}
        self._condition = Condition()

    def _queue(self, ticket: object, requests: int) -> None:
        if requests < 1 or requests > self._request_limit:
            raise ValueError("reserved model requests exceed capacity")
        if ticket in self._active:
            raise RuntimeError("model capacity ticket already active")
        if ticket in self._pending:
            if self._pending[ticket] != requests:
                raise ValueError("model capacity ticket changed its reservation")
        else:
            self._waiters.append(ticket)
            self._pending[ticket] = requests

    def _can_enter(self, ticket: object) -> bool:
        return (self._waiters[0] is ticket and len(self._active) < self._limit
                and self._reserved_requests + self._pending[ticket] <= self._request_limit)

    def _enter(self, ticket: object) -> None:
        self._waiters.popleft()
        requests = self._pending.pop(ticket)
        self._active[ticket] = requests
        self._reserved_requests += requests
        self._condition.notify_all()

    def try_acquire(self, ticket: object, requests: int = 1) -> bool:
        with self._condition:
            self._queue(ticket, requests)
            if self._can_enter(ticket):
                self._enter(ticket)
                return True
            return False

    def acquire(self, ticket: object, requests: int = 1) -> None:
        with self._condition:
            self._queue(ticket, requests)
            while not self._can_enter(ticket):
                self._condition.wait()
            self._enter(ticket)

    def cancel(self, ticket: object) -> None:
        with self._condition:
            if ticket in self._pending:
                self._waiters.remove(ticket)
                del self._pending[ticket]
                self._condition.notify_all()

    def release(self, ticket: object) -> None:
        with self._condition:
            if ticket not in self._active:
                raise RuntimeError("model task capacity released without an owner")
            self._reserved_requests -= self._active.pop(ticket)
            self._condition.notify_all()

    @property
    def waiting_count(self) -> int:
        with self._condition:
            return len(self._waiters)


model_task_slots = ModelTaskCapacity(
    get_settings().question_import_model_task_slots,
    get_settings().question_import_model_request_slots,
)


@contextmanager
def model_task_slot() -> Iterator[None]:
    """Include a synchronous, teacher-triggered model task in the same limit."""
    ticket = object()
    model_task_slots.acquire(ticket)
    try:
        yield
    finally:
        model_task_slots.release(ticket)
