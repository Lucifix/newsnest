"""How long one user's turn of the work loop may take, so nobody keeps the next one waiting.

The long loops (feeds, scoring batches, articles) ask over() before each step and stop there; the rest waits for
the next turn. The owner's turn has no limit: it has its own job.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

TURN_SECONDS = 300.0

_end: ContextVar[float | None] = ContextVar("newsnest_turn_end", default=None)


@contextmanager
def limited(seconds: float | None = None) -> Iterator[None]:
    token = _end.set(time.monotonic() + (TURN_SECONDS if seconds is None else seconds))
    try:
        yield
    finally:
        _end.reset(token)


def over() -> bool:
    end = _end.get()
    return end is not None and time.monotonic() >= end
