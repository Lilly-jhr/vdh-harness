"""When the caller must have our answer, as a context variable the relay sets per item.

Sim Hours puts an absolute deadline on every relay item (``deadline_ms``). Time the item spent in
the relay queue before we fetched it counts against that deadline, so a handler that measures its
budget from when *it* received the item answers late whenever the queue was slow (incident 004:
8 deliveries answered at 61-72 s against a 60 s deadline, after 1-15 s in the queue).

The relay sets :data:`ANSWER_BY` to that deadline minus :data:`REPLY_MARGIN_S` (the time the reply
itself takes to reach Sim Hours) before calling the handler; ``deliver`` stops waiting for the app
by then and answers ``deferred``. Outside the relay (HTTP transport, tests) it is ``None`` and the
handler falls back to its own per-product deadline.
"""

from __future__ import annotations

import time
from contextvars import ContextVar

#: Wall-clock time (epoch seconds) by which the handler must return its answer, or ``None``.
ANSWER_BY: ContextVar[float | None] = ContextVar("answer_by", default=None)

#: Seconds kept back for the reply to travel to Sim Hours (endpoint_reply measured 0.6-6.4 s).
REPLY_MARGIN_S = 6.0


def answer_by_monotonic() -> float | None:
    """:data:`ANSWER_BY` on the ``time.monotonic()`` clock, or ``None`` when it is not set."""
    by = ANSWER_BY.get()
    if by is None:
        return None
    return time.monotonic() + (by - time.time())
