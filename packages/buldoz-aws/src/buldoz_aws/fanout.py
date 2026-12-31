"""A listing's per-object reads, several at a time (native/driver.py ``_each``,
generic.py ``_read_all``).

- Each read runs in a copy of the caller's context: its calls are steps of the
  running ``ObserveBatch`` request (``buldoz_provider.progress``, 05 § observe,
  silence timeout).
- The first failure stops the fan-out: the worker that caught it records it
  before taking another item, and every worker checks the record before it
  starts a read, so no read starts once a failure is recorded; those in flight
  finish, then the failure raises (the earliest in item order of those that
  failed). A listing that fails is ``Partial`` and the engine reads it again
  whole (05 § observe ◆): what it sent after the failure was wasted, and
  against a throttle (an IAM role listing on real AWS 12-28) more load.
- Not ``Executor.map``, nor cancelling from the caller's thread once a wait
  returns: until that thread runs, the freed workers keep taking queued items
  (CI 12-31: 17 tag reads of a listing whose first read failed, 8 in flight).
"""

from __future__ import annotations

import contextvars
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor

_SKIPPED = object()  # a read not started: a failure was recorded before it


def each[T, R](items: Sequence[T], fn: Callable[[T], R], concurrency: int,
               on_stop: Callable[[], None] | None = None) -> list[R]:
    """``fn`` over ``items``, ``concurrency`` at a time, results in item order;
    the first failure stops the reads not started and raises. ``on_stop``: called
    once, on the failing worker, when the failure is recorded (no read starts
    after it)."""
    if len(items) <= 1 or concurrency <= 1:
        return [fn(i) for i in items]
    stopped = threading.Event()
    lock = threading.Lock()

    def one(item: T) -> R | object:
        if stopped.is_set():
            return _SKIPPED
        try:
            return fn(item)
        except BaseException:
            with lock:
                first = not stopped.is_set()
                stopped.set()
            if first and on_stop is not None:
                on_stop()
            raise

    # every queued item runs (a skip once stopped costs nothing): when the pool
    # is shut down, each future holds its result, its failure or _SKIPPED
    with ThreadPoolExecutor(max_workers=min(concurrency, len(items))) as pool:
        futures = [pool.submit(contextvars.copy_context().run, one, item) for item in items]
    for future in futures:
        if future.exception() is not None:
            raise future.exception()  # type: ignore[misc]
    return [f.result() for f in futures]  # type: ignore[misc]  # no failure: none skipped
