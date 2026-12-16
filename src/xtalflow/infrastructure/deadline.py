"""Calls that must come back, on a filesystem that need not.

A network share that has stalled does not fail. The read does not raise and
does not return: on a hard mount the kernel retries for as long as it is
left, and the thread that made the call is not interruptible while it does.
Nothing in Python can take that call back. All that can be done is to stop
waiting for it, which is what this is.

The thread is abandoned, not killed - there is no killing it - so this is
only for calls where an abandoned thread can do no harm when it finally
returns minutes later. A read is such a call. Deciding which copy of a
database is the real one is not: that one renames files and writes state,
and an abandoned copy of it would do so into a program that has since
decided otherwise.
"""

from __future__ import annotations

import threading
from typing import Callable, TypeVar

T = TypeVar("T")


def call_within(
    seconds: float, call: Callable[[], T], instead: T
) -> tuple[bool, T]:
    """Run ``call``, giving up after ``seconds``.

    Returns whether it answered and what it answered with - ``instead`` if it
    did not. An exception from ``call`` is not caught here; it is the
    caller's, and it arrives as a failure to answer with nothing said about
    why, which is why callers of this guard their own calls.
    """
    answer: list[T] = []

    def run() -> None:
        try:
            answer.append(call())
        except BaseException:  # noqa: BLE001 - the caller decides what this means
            pass

    worker = threading.Thread(target=run, name="xtalflow-deadline", daemon=True)
    worker.start()
    worker.join(timeout=seconds)
    if answer:
        return True, answer[0]
    return False, instead
