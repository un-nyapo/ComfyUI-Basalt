"""Bound read-only driver and OS calls without making owned-process teardown wait."""

import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar

from ..types import BasaltError, ErrorCode

_SLOT = threading.Lock()
_SCOPE = ContextVar("basalt_observation_scope", default=(float("inf"), None, 2.0))


@contextmanager
def observation_scope(deadline, check=None, timeout=2.0):
    token = _SCOPE.set((deadline, check, timeout))
    try:
        yield
    finally:
        _SCOPE.reset(token)


@contextmanager
def observation_window():
    deadline, check, timeout = _SCOPE.get()
    with observation_scope(min(deadline, time.monotonic() + timeout), check, timeout):
        yield


def observe_read(read, *args):
    """One read in flight. A stuck native call cannot hold the caller or submit new work."""
    deadline, check, timeout = _SCOPE.get()
    limit = min(deadline, time.monotonic() + timeout)

    def remaining():
        if check is not None:
            check()
        left = limit - time.monotonic()
        if left <= 0:
            raise BasaltError(ErrorCode.OBSERVATION, "Managed memory observation did not finish within its deadline.")
        return left

    remaining()
    if not _SLOT.acquire(blocking=False):
        raise BasaltError(ErrorCode.OBSERVATION, "A previous Managed memory observation is still pending.")
    result = Future()
    finished = threading.Event()

    def run():
        try:
            value = read(*args)
        except BaseException as error:
            result.set_exception(error)
        else:
            result.set_result(value)
        finally:
            _SLOT.release()
            finished.set()

    try:
        threading.Thread(target=run, name="basalt-memory-read", daemon=True).start()
    except BaseException:
        _SLOT.release()
        raise
    while not finished.wait(min(0.025, remaining())):
        pass
    remaining()
    return result.result()
