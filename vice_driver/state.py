"""Observe monitor state directly, at execution checkpoints or at stores."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, TypeVar

from .clock import clock_of
from .protocol import CHECK_STORE, MEMSPACE_MAIN, BinmonTimeout, Checkpoint

if TYPE_CHECKING:
    from .monitor import Monitor

T = TypeVar("T")

# How a stop condition names a main-CPU memory byte: VICE, then vagrant-moses.
BYTE_CONDITION = "@cpu:(${addr:04x}) == ${value:02x}"


class StateTimeout(TimeoutError):
    """The requested state was not reached within the observation budget."""

    def __init__(self, last: object, checkpoint: int | None):
        self.last = last
        self.checkpoint = checkpoint
        where = "" if checkpoint is None else f" at ${checkpoint:04X}"
        super().__init__(f"State wait expired{where}, last observation: {last!r}")


def wait_for_state(  # pylint: disable=too-many-arguments
    bm: Monitor,
    read: Callable[[], T],
    ready: Callable[[T], bool],
    *,
    timeout: float = 5.0,
    checkpoint: int | None = None,
    memspace: int = MEMSPACE_MAIN,
    advance: Callable[[], object] | None = None,
) -> T:
    """Return the first observation satisfying ready, or raise StateTimeout.

    Direct reads start at once; a stopped machine is run between them by
    ``advance`` or by ``read`` itself. With a checkpoint, each read is a halted
    snapshot at its next execution. The deadline is on the monitor's clock; a
    clock that a direct read leaves standing cannot reach it and expires the wait.
    """
    if checkpoint is not None and advance is not None:
        raise ValueError("choose a checkpoint or an advance callback")
    clock = clock_of(bm)
    now = clock.monotonic()
    deadline = now + timeout
    last = None
    while True:
        seen = now
        if checkpoint is None:
            last = read()
        else:
            remaining = deadline - now
            if remaining <= 0 or not bm.run_until(checkpoint, memspace=memspace, timeout=remaining):
                raise StateTimeout(last, checkpoint)
            with bm.halted():
                last = read()
        if ready(last):
            return last
        now = clock.monotonic()
        frozen = now == seen and checkpoint is None and advance is None
        if now >= deadline or frozen:
            raise StateTimeout(last, checkpoint)
        if advance is not None:
            advance()


def wait_for_change(  # pylint: disable=too-many-arguments
    bm: Monitor,
    read: Callable[[], T],
    previous: T,
    *,
    timeout: float = 5.0,
    checkpoint: int | None = None,
    memspace: int = MEMSPACE_MAIN,
    advance: Callable[[], object] | None = None,
) -> T:
    """Return the first value different from the caller's baseline."""
    return wait_for_state(
        bm,
        read,
        lambda value: value != previous,
        timeout=timeout,
        checkpoint=checkpoint,
        memspace=memspace,
        advance=advance,
    )


def _store_checkpoint(
    bm: Monitor, addr: int, ready: int | Callable[[int], bool], memspace: int
) -> tuple[Checkpoint, bool]:
    """A stop checkpoint on stores to ``addr``, and whether it stops only at the
    value ``ready``. Conditions read main-CPU memory, so a drive's byte and a
    predicate are checked by the caller at every store."""
    if not callable(ready) and memspace == MEMSPACE_MAIN:
        condition = BYTE_CONDITION.format(addr=addr, value=ready)
        return bm.stop_checkpoint(addr, op=CHECK_STORE, condition=condition), True
    return bm.stop_checkpoint(addr, op=CHECK_STORE, memspace=memspace), False


def wait_for_store(
    bm: Monitor,
    addr: int,
    ready: int | Callable[[int], bool],
    *,
    timeout: float = 5.0,
    memspace: int = MEMSPACE_MAIN,
) -> int:
    """Return the byte at ``addr`` once it equals or satisfies ``ready``.

    Read with the CPU stopped; if not ready, the CPU runs to the next store that
    leaves it so, or StateTimeout after ``timeout`` on the monitor's clock. The
    CPU is running afterwards if the monitor auto-resumes, else stopped.
    """
    matches = ready if callable(ready) else ready.__eq__
    clock = clock_of(bm)
    try:
        with bm.halted():
            deadline = clock.monotonic() + timeout
            value = bm.mem_get(addr, addr, memspace=memspace)[0]
            if matches(value):
                return value
            cp, conditioned = _store_checkpoint(bm, addr, ready, memspace)
            try:
                with bm.enabled(cp):
                    while not matches(value):
                        remaining = deadline - clock.monotonic()
                        try:
                            if remaining <= 0:
                                raise BinmonTimeout
                            bm.wait_for_checkpoints((cp.checknum,), timeout=remaining)
                        except BinmonTimeout as error:
                            last = bm.mem_get(addr, addr, memspace=memspace)[0]
                            raise StateTimeout(last, None) from error
                        value = bm.mem_get(addr, addr, memspace=memspace)[0]
            finally:
                if conditioned:
                    bm.checkpoint_delete(cp.checknum)
            return value
    finally:
        if bm.auto_resume:
            bm.exit()


def wait_for_byte_change(
    bm: Monitor,
    addr: int,
    previous: int,
    *,
    timeout: float = 5.0,
    memspace: int = MEMSPACE_MAIN,
) -> int:
    """Return the byte at ``addr`` once a store leaves it different from ``previous``."""
    return wait_for_store(bm, addr, previous.__ne__, timeout=timeout, memspace=memspace)
