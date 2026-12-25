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

from .clock import clock_of
from .monitor import Monitor
from .state import StateTimeout, wait_for_state, wait_for_store

# Either an exact u8 to match, or a callable taking the observed byte
# and returning True iff the desired state has been reached.
ExpectPredicate = Union[int, Callable[[int], bool]]


@dataclass(frozen=True)
class Expect:
    """Post-action state assertion: the byte at ``addr`` equals or satisfies ``want``.

    ``poll_interval`` samples it at that interval and ``checkpoint`` each time
    that address executes. With neither, a
    :class:`~vice_driver.monitor.Monitor` waits on the CPU's stores to it.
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


def verify(bm: Monitor, expect: Expect) -> tuple[bool, int]:
    """Wait until ``expect.want`` matches the byte at ``expect.addr``.

    Returns ``(ok, last byte seen)``, ``ok`` False once ``expect.timeout``
    seconds of ``bm.clock`` have passed.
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
        if expect.checkpoint is None and isinstance(bm, Monitor):
            return True, wait_for_store(
                bm, expect.addr, expect.want, timeout=expect.timeout, memspace=expect.memspace
            )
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
