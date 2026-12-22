"""Bounded execution of independent reads. Only the caller commits loop state."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from time import monotonic
from typing import Generic, TypeVar

T = TypeVar("T")

# A timed-out Python thread can still be inside a transport. Share a finite pool
# across turns so a failing upstream cannot create fresh threads on every retry.
# Keep one turn to four slots, also for the chat parser's eight-call responses.
_WIDTH = 4
_POOL = ThreadPoolExecutor(max_workers=16, thread_name_prefix="azom-read")


_CHECK: ContextVar[Callable[[], None] | None] = ContextVar("azom_read_check", default=None)


def check_read_owner() -> None:
    """Verify ownership before a read turn persists a new child or command."""
    check = _CHECK.get()
    if check is not None:
        check()


@contextmanager
def guard_reads(check: Callable[[], None]) -> Iterator[None]:
    """Run the caller's cancellation check while waiting, without consuming steers.

    Only the requesting thread sees this guard. A raised exception cancels
    queued work and prevents a late result being processed by the caller.
    """
    token = _CHECK.set(check)
    try:
        yield
    finally:
        _CHECK.reset(token)


@dataclass(frozen=True)
class ReadTask(Generic[T]):
    invoke: Callable[[], T]
    timeout_s: float | None


@dataclass(frozen=True)
class ReadResult(Generic[T]):
    value: T | None
    error: Exception | None
    elapsed_s: float

    @property
    def timed_out(self) -> bool:
        return isinstance(self.error, TimeoutError)


def _expired(elapsed: float) -> ReadResult:
    return ReadResult(None, TimeoutError(), max(0.0, elapsed))


def _invoke(task: ReadTask[T], start: float, deadline: float) -> ReadResult[T]:
    # A queued call may have expired while waiting for a worker.
    if monotonic() >= deadline:
        return _expired(deadline - start)
    try:
        value = task.invoke()
    except Exception as exc:
        result = ReadResult(None, exc, monotonic() - start)
    else:
        result = ReadResult(value, None, monotonic() - start)
    # A slow collector must never turn a late success into usable evidence.
    return result if result.elapsed_s < deadline - start else _expired(deadline - start)


def run_reads(
    tasks: Sequence[ReadTask[T]], *, remaining_s: float | None = None
) -> list[ReadResult[T]]:
    """Run pre-authorized reads, return exactly one outcome per input in plan order.

    The turn deadline includes queueing and all waves. Individual deadlines run
    from submission. Workers never receive a result callback or a mutable budget.
    A running transport may finish later, but its result is discarded.
    """
    end = float("inf") if remaining_s is None else monotonic() + max(0.0, remaining_s)
    pending: dict[Future[ReadResult[T]], tuple[int, float, float]] = {}
    # A running task that times out still occupies a real worker. Don't
    # refill that slot until it exits, even if a later wave is waiting.
    draining: set[Future[ReadResult[T]]] = set()
    results: dict[int, ReadResult[T]] = {}
    cursor = 0
    check = _CHECK.get()
    try:
        while cursor < len(tasks) or pending:
            if check is not None:
                check()
            draining = {f for f in draining if not f.done()}
            if len(draining) == _WIDTH:
                # A whole wave stalled. Fail fast rather than blocking on
                # already expired transports or monopolizing the shared pool.
                for index in range(cursor, len(tasks)):
                    results[index] = _expired(0.0)
                break
            while cursor < len(tasks) and len(pending) + len(draining) < _WIDTH:
                task = tasks[cursor]
                start = monotonic()
                deadline = (
                    end if task.timeout_s is None else min(end, start + max(0.0, task.timeout_s))
                )
                if deadline <= start:
                    results[cursor] = _expired(0.0)
                else:
                    future = _POOL.submit(_invoke, task, start, deadline)
                    pending[future] = cursor, start, deadline
                cursor += 1
            if not pending:
                break
            nearest = min(deadline for _, _, deadline in pending.values())
            timeout = None if nearest == float("inf") else max(0.0, nearest - monotonic())
            waiting = pending.keys() | draining if cursor < len(tasks) else pending
            if check is not None:
                timeout = 0.25 if timeout is None else min(0.25, timeout)
            wait(waiting, timeout=timeout, return_when=FIRST_COMPLETED)
            now = monotonic()
            for future, (index, start, deadline) in list(pending.items()):
                if future.done():
                    results[index] = future.result()
                elif now >= deadline:
                    if not future.cancel():
                        draining.add(future)
                    results[index] = _expired(deadline - start)
                else:
                    continue
                del pending[future]
    finally:
        for future in pending:
            future.cancel()
    if check is not None:
        check()
    return [results[i] for i in range(len(tasks))]
