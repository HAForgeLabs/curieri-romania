"""Diagnostic opt-in, fara date personale sau modificari ale cererilor HTTP."""
from __future__ import annotations

from asyncio import CancelledError
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from itertools import count
import logging
from time import perf_counter
from threading import Lock

_LOGGER = logging.getLogger(__name__)
_IDS = count(1)


@dataclass
class _Run:
    id: int
    parent: int | None
    metrics: dict = field(default_factory=dict)
    lock: Lock = field(default_factory=Lock)


_RUN: ContextVar[_Run | None] = ContextVar("curieri_performance_run", default=None)


def _record(label, started, outcome, status=None, *, individual=True):
    elapsed = perf_counter() - started
    run = _RUN.get()
    if run is not None:
        with run.lock:
            metric = run.metrics.setdefault(label, [0, 0.0, 0.0, 0])
            metric[0] += 1
            metric[1] += elapsed
            metric[2] = max(metric[2], elapsed)
            metric[3] += int(outcome != "ok" or (status is not None and status >= 400))
    if individual:
        _LOGGER.debug("[CR PERF] run=%s stage=%s duration=%.3fs outcome=%s http=%s",
                      run.id if run else "standalone", label, elapsed, outcome,
                      status if status is not None else "-")


def _outcome(error):
    return "cancelled" if isinstance(error, CancelledError) else "error"


@contextmanager
def stage(label, *, individual=True):
    if not _LOGGER.isEnabledFor(logging.DEBUG):
        yield
        return
    started = perf_counter()
    outcome = "ok"
    try:
        yield
    except BaseException as error:
        outcome = _outcome(error)
        raise
    finally:
        _record(label, started, outcome, individual=individual)


def run_timed(label):
    """Separat pentru fiecare setup/update, inclusiv conturi simultane."""
    def decorate(func):
        @wraps(func)
        async def wrapped(*args, **kwargs):
            if not _LOGGER.isEnabledFor(logging.DEBUG):
                return await func(*args, **kwargs)
            parent = _RUN.get()
            run = _Run(next(_IDS), parent.id if parent else None)
            token = _RUN.set(run)
            _LOGGER.debug("[CR PERF] run=%s parent=%s start=%s", run.id, run.parent, label)
            try:
                with stage(label):
                    return await func(*args, **kwargs)
            finally:
                try:
                    with run.lock:
                        metrics = [(name, tuple(values)) for name, values in run.metrics.items()]
                    for name, (calls, total, maximum, failures) in metrics:
                        _LOGGER.debug("[CR PERF] run=%s summary=%s calls=%d total=%.3fs max=%.3fs failures=%d",
                                      run.id, name, calls, total, maximum, failures)
                finally:
                    _RUN.reset(token)
        return wrapped
    return decorate


def timed(label, *, count_items=False):
    def decorate(func):
        @wraps(func)
        async def wrapped(*args, **kwargs):
            with stage(label):
                result = await func(*args, **kwargs)
                if count_items and _LOGGER.isEnabledFor(logging.DEBUG) and isinstance(result, list):
                    run = _RUN.get()
                    _LOGGER.debug("[CR PERF] run=%s stage=%s items=%d", run.id if run else "standalone", label, len(result))
                return result
        return wrapped
    return decorate


def timed_sync(label):
    def decorate(func):
        @wraps(func)
        def wrapped(*args, **kwargs):
            with stage(label, individual=False):
                return func(*args, **kwargs)
        return wrapped
    return decorate


@asynccontextmanager
async def timed_http(label, request):
    """Masoara intrarea, citirea corpului si iesirea; nu modifica timeout-uri."""
    if not _LOGGER.isEnabledFor(logging.DEBUG):
        async with request as response:
            yield response
        return
    started = perf_counter()
    run = _RUN.get()
    _LOGGER.debug("[CR PERF] run=%s http_start=%s", run.id if run else "standalone", label)
    status = None
    outcome = "ok"
    try:
        async with request as response:
            status = response.status
            yield response
    except BaseException as error:
        outcome = _outcome(error)
        raise
    finally:
        _record(label, started, outcome, status)


def timed_sync_http(label, request, *args, **kwargs):
    if not _LOGGER.isEnabledFor(logging.DEBUG):
        return request(*args, **kwargs)
    started = perf_counter()
    run = _RUN.get()
    _LOGGER.debug("[CR PERF] run=%s http_start=%s", run.id if run else "standalone", label)
    status = None
    outcome = "ok"
    try:
        response = request(*args, **kwargs)
        status = response.status_code
        return response
    except BaseException as error:
        outcome = _outcome(error)
        raise
    finally:
        _record(label, started, outcome, status)
