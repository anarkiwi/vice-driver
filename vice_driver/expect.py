"""Post-action state assertions over a :class:`BinMon` connection.

When driving a 6502 program through asid-vice, the typical pattern is
"perform an action, then assert that some memory byte changed". The
:class:`Expect` dataclass packages the polling predicate and timeout,
and :func:`verify` runs the poll and returns ``(ok, last_byte_seen)``
so the caller can name that byte in a clear error message
without an extra mem_get.

These primitives are transport-agnostic: they work whether the action
was a ``keymatrix_tap`` chord, a direct memory write, or a CPU register
set + run.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Union

from .binmon import BinMon
from .clock import clock_of
from .state import StateTimeout, wait_for_state

# Either an exact u8 to match, or a callable taking the observed byte
# and returning True iff the desired state has been reached.
ExpectPredicate = Union[int, Callable[[int], bool]]


@dataclass(frozen=True)
class Expect:
    """Post-action state assertion.

    Polls the byte at ``addr`` until ``want`` is satisfied or ``timeout``
    expires. ``want`` is either an int (exact match) or a one-arg
    callable taking the observed byte (e.g. ``lambda v: v != prior`` for
    "advanced off the previous value").
    """

    addr: int
    want: ExpectPredicate
    timeout: float = 0.5
    poll_interval: float = 0.0
    checkpoint: int | None = None
    memspace: int = 0


def _matches(want: ExpectPredicate, observed: int) -> bool:
    if callable(want):
        return bool(want(observed))
    return observed == want


def verify(bm: BinMon, expect: Expect) -> tuple[bool, int]:
    """Poll ``expect.addr`` until ``expect.want`` matches or
    ``expect.timeout`` elapses.

    Returns ``(ok, last_byte_seen)`` — the second element is the byte
    value observed on the final read, so callers can surface it in
    error messages without an extra ``mem_get``. ``bm.clock`` times the wait.
    """

    def read() -> int:
        if expect.memspace:
            return bm.mem_get(expect.addr, expect.addr, memspace=expect.memspace)[0]
        return bm.mem_get(expect.addr, expect.addr)[0]

    if expect.poll_interval > 0 and expect.checkpoint is None:
        clock = clock_of(bm)
        deadline = clock.monotonic() + expect.timeout
        observed = read()
        while not _matches(expect.want, observed):
            remaining = deadline - clock.monotonic()
            if remaining <= 0:
                return False, observed
            clock.sleep(min(remaining, expect.poll_interval))
            observed = read()
        return True, observed

    try:
        return True, wait_for_state(
            bm,
            read,
            lambda value: _matches(expect.want, value),
            timeout=expect.timeout,
            checkpoint=expect.checkpoint,
            memspace=expect.memspace,
        )
    except StateTimeout as error:
        return False, error.last if isinstance(error.last, int) else read()
