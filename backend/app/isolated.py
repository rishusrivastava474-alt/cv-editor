"""Run heavy work (PyMuPDF / OCR / face detection) in a separate, throw-away process.

Why: on a small host a CV can use more RAM than the container owns, or PyMuPDF can hold the GIL for a long time so
the web server cannot even answer /api/health. The host then restarts the *whole* service, and the browser only
reports a misleading "blocked by CORS policy". With the work in a child process:

* the web server keeps answering (health checks keep passing),
* if the child dies (out of memory) or is too slow, the server survives and returns a clear JSON error,
* RAM used by the job is given back to the system when the child exits.
"""
from __future__ import annotations

import importlib
import multiprocessing as mp
import time


class WorkerCrashed(RuntimeError):
    """The child process died without a result (typically killed for using too much memory)."""

    def __init__(self, exitcode):
        super().__init__(f"worker exited with code {exitcode}")
        self.exitcode = exitcode


class WorkerTimeout(RuntimeError):
    """The job did not finish in time and was stopped."""


def _child(conn, module: str, func: str, args: tuple, kwargs: dict):
    try:
        fn = getattr(importlib.import_module(module), func)
        conn.send(("ok", fn(*args, **kwargs)))
    except BaseException as exc:                       # noqa: BLE001 - everything must reach the parent
        try:
            conn.send(("err", exc))
        except Exception:
            conn.send(("err", RuntimeError(f"{type(exc).__name__}: {exc}")))
    finally:
        conn.close()


def run(module: str, func: str, args: tuple = (), kwargs: dict | None = None, timeout: float = 170.0):
    """Call `module.func(*args, **kwargs)` in a fresh process and return its result (or raise its exception)."""
    ctx = mp.get_context("spawn")                      # spawn: never inherit the parent's memory
    recv, send = ctx.Pipe(duplex=False)
    proc = ctx.Process(target=_child, args=(send, module, func, tuple(args), dict(kwargs or {})), daemon=True)
    proc.start()
    send.close()
    deadline = time.monotonic() + timeout
    kind = payload = None
    try:
        while True:
            if recv.poll(0.25):
                try:
                    kind, payload = recv.recv()
                except EOFError:
                    proc.join(1)
                    raise WorkerCrashed(proc.exitcode)
                break
            if not proc.is_alive():
                if recv.poll(0.3):                      # result arrived just before the process ended
                    continue
                proc.join(1)
                raise WorkerCrashed(proc.exitcode)
            if time.monotonic() > deadline:
                raise WorkerTimeout(f"no result after {timeout:.0f}s")
    finally:
        if proc.is_alive():
            proc.kill()
        proc.join(2)
        recv.close()
    if kind == "ok":
        return payload
    if isinstance(payload, BaseException):
        raise payload
    raise RuntimeError(str(payload))
