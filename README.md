# asgiref stale-loop deadlock — deterministic repro

Reproducer for [`django/asgiref#525`](https://github.com/django/asgiref/issues/525):
`AsyncToSync` hangs when it picks up a stopped event loop from
`SyncToAsync.threadlocal`.

Upstream fix has been open and unmerged since 2025-07:
[`django/asgiref#528`](https://github.com/django/asgiref/pull/528).

## Run

```sh
uv sync
uv run python -u repro.py
```

Expected on `asgiref >= 3.9` without the [#528](https://github.com/django/asgiref/pull/528) fix:

```
planted stale loop in stale-worker_0
stale_loop.is_running()=False
calling async_to_sync from the worker thread — should deadlock...
DEADLOCK confirmed: async_to_sync blocked for 5.0s
```

Exit code `0` means the deadlock fired; `1` means it didn't (fix is in
place, or asgiref is too old to have the bug).

## What the script does

```text
1. Create a fresh event loop, never start it. → is_running() = False.

2. Plant it on a worker thread's SyncToAsync.threadlocal.main_event_loop
   (mimicking what asgiref's `thread_handler` does at the start of every
   `sync_to_async` dispatch).

3. From that same worker thread, call `async_to_sync(coro)()`.

4. Inside AsyncToSync.__call__:
   • asyncio.get_running_loop() raises (no running loop in this thread)
   • main_event_loop is None, so the threadlocal fallback fires
   • main_event_loop is now the stopped loop from step 1
   • `if self.main_event_loop is not None:` → True (no is_running check)
   • loop.call_soon_threadsafe(...) — queued, but loop won't run it
   • current_executor.run_until_future(...) blocks forever
```

A 5-second watchdog catches the hang and force-exits so the still-stuck
worker thread doesn't keep the process alive.

## Why this matters in practice

In real codebases (Django, FastAPI, Channels, anything using
pytest-asyncio with `asyncio_mode = "auto"`), the conditions above arise
naturally:

- pytest-asyncio's session-scoped loop runs each test on the same loop
  but is **not running** between tests.
- A `sync_to_async` thread-pool worker captures the loop in its
  threadlocal during a test.
- Between tests — during teardown, signal handlers, transaction rollback
  — code in that worker thread can fire `async_to_sync(...)`.
- The threadlocal still references the now-stopped loop.
- → deadlock.

Different repros of [`django/asgiref#525`](https://github.com/django/asgiref/issues/525)
typically hide this chain inside `pytest-django` + `AsyncClient` and
attribute the hang to nested signal cascades. The real cause is the
missing `is_running()` guard — provable by patching one line and re-running.

## The one-line fix

`asgiref/sync.py`, in `AsyncToSync.__call__`, around line 281:

```diff
- if self.main_event_loop is not None:
+ if self.main_event_loop is not None and self.main_event_loop.is_running():
      try:
          self.main_event_loop.call_soon_threadsafe(
              self.main_event_loop.create_task, awaitable
          )
```

That's [`django/asgiref#528`](https://github.com/django/asgiref/pull/528).

If you want to ship it before upstream merges, monkey-patch
`AsyncToSync.__call__` at process start:

```python
def _patched_call(self, *args, **kwargs):
    loop = self.main_event_loop
    if loop is not None and not loop.is_running():
        self.main_event_loop = None
        self.force_new_loop = True  # bypass the threadlocal restore
    return _orig_call(self, *args, **kwargs)
```

`force_new_loop=True` is necessary because `AsyncToSync.__call__` would
otherwise re-restore the same stopped loop from
`SyncToAsync.threadlocal.main_event_loop`.

## Versions tested

- Python 3.13
- asgiref 3.11.1 (December 2024 release) — bug present
- asgiref 3.11.1 with the one-line patch applied — bug gone
