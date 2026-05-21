"""Deterministic reproducer for the asgiref stale-event-loop deadlock.

Upstream issue: https://github.com/django/asgiref/issues/525
Upstream fix (open): https://github.com/django/asgiref/pull/528

The bug:

`AsyncToSync.__call__` falls back to a captured `main_event_loop` from
`SyncToAsync.threadlocal` when the calling thread has no running loop.
Nothing checks whether that captured loop is still running. If it's
stopped, `call_soon_threadsafe` cheerfully queues a callback that will
never execute, and `current_executor.run_until_future` then blocks
forever waiting for a result.

In real codebases this fires when pytest-asyncio's session-scoped runner
stops the loop between tests; a thread-pool worker that captured the
loop earlier still references it via its threadlocal. When something
fires async work through that worker (Django signal teardown, etc.),
`async_to_sync` schedules onto the stopped loop → hang.

This script manufactures that condition directly, without any test
framework. It exits with code 0 if the deadlock fires (caught by a
watchdog) and 1 if the call returns — making it a clear pass/fail.

Run:
    uv sync
    uv run python repro.py

Expected on asgiref >= 3.9 without PR #528: prints DEADLOCK and exits 0.
Expected with PR #528 applied (or asgiref < 3.9): prints "no deadlock"
and exits 1.
"""

from __future__ import annotations

import asyncio
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from asgiref.sync import SyncToAsync, async_to_sync

# 1. Create a loop and immediately drop it on the floor (never started).
#    `is_running()` will return False; `call_soon_threadsafe` still accepts
#    callbacks but they'll never run.
stale_loop = asyncio.new_event_loop()
assert not stale_loop.is_running(), "loop should be stopped at this point"

# 2. Plant the stale loop on a worker thread's `SyncToAsync.threadlocal`,
#    matching what asgiref's own `thread_handler` does after a real
#    `sync_to_async` dispatch — but without re-running the handler in this
#    repro, so nothing refreshes the reference later.
worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stale-worker")


def _plant_stale_threadlocal() -> str:
    SyncToAsync.threadlocal.main_event_loop = stale_loop
    SyncToAsync.threadlocal.main_event_loop_pid = os.getpid()
    return threading.current_thread().name


worker_name = worker.submit(_plant_stale_threadlocal).result()
print(f"planted stale loop in {worker_name}", flush=True)
print(f"stale_loop.is_running()={stale_loop.is_running()}", flush=True)


# 3. From the same worker thread, call `async_to_sync(coro)()`.
#    - `AsyncToSync.__init__` calls `asyncio.get_running_loop()` → there's
#      no running loop in this thread, so `main_event_loop` is None.
#    - `AsyncToSync.__call__` then falls back to `SyncToAsync.threadlocal`
#      and picks up our stale loop.
#    - It schedules the coroutine via `call_soon_threadsafe` onto the
#      stopped loop. The callback is queued but the loop will never
#      process it.
#    - `current_executor.run_until_future` blocks forever.
async def hello() -> str:
    return "hello"


def _trigger() -> str:
    return async_to_sync(hello)()


print("calling async_to_sync from the worker thread — should deadlock...", flush=True)

future = worker.submit(_trigger)


# 4. Watchdog: if the call returns within the window, the bug is gone.
TIMEOUT_S = 5
start = time.perf_counter()
try:
    result = future.result(timeout=TIMEOUT_S)
except TimeoutError:
    elapsed = time.perf_counter() - start
    print(f"DEADLOCK confirmed: async_to_sync blocked for {elapsed:.1f}s", flush=True)
    print("(the worker thread is stuck on `run_until_future` waiting for a", flush=True)
    print(" result the stopped loop will never produce — bug reproduced)", flush=True)
    sys.stdout.flush()
    # The worker thread is still hung; force-exit so we don't wait on it.
    os._exit(0)
else:
    elapsed = time.perf_counter() - start
    print(f"no deadlock: async_to_sync returned {result!r} in {elapsed:.3f}s", flush=True)
    print("(either asgiref < 3.9, or PR #528's fix is in this asgiref build)", flush=True)
    worker.shutdown(wait=False)
    sys.exit(1)
