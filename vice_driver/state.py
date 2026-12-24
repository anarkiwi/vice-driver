"""Observe monitor state directly or at execution checkpoints."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TypeVar

from .binmon import MEMSPACE_MAIN, BinMon

T = TypeVar("T")


class StateTimeout(TimeoutError):
    """The requested state was not reached within the observation budget."""

    def __init__(self, last: object, checkpoint: int | None):
        self.last = last
        self.checkpoint = checkpoint
        where = "" if checkpoint is None else f" at ${checkpoint:04X}"
        super().__init__(f"State wait expired{where}, last observation: {last!r}")


def wait_for_state(  # pylint: disable=too-many-arguments
    bm: BinMon,
    read: Callable[[], T],
    ready: Callable[[T], bool],
    *,
    timeout: float = 5.0,
    checkpoint: int | None = None,
    memspace: int = MEMSPACE_MAIN,
    advance: Callable[[], object] | None = None,
) -> T:
    """Return the first observation satisfying ready, or raise StateTimeout.

    Direct reads start immediately. Use advance between reads for a paused
    machine. With a checkpoint, run to its next execution before every read,
    including the first. Reads then share a halted snapshot and leave the
    machine stopped. The deadline bounds retries, not a blocking callback.
    """
    if checkpoint is not None and advance is not None:
        raise ValueError("choose a checkpoint or an advance callback")
    deadline = time.monotonic() + timeout
    last = None
    while True:
        if checkpoint is None:
            last = read()
        else:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not bm.run_until(checkpoint, memspace=memspace, timeout=remaining):
                raise StateTimeout(last, checkpoint)
            with bm.halted():
                last = read()
        if ready(last):
            return last
        if time.monotonic() >= deadline:
            raise StateTimeout(last, checkpoint)
        if advance is not None:
            advance()


def wait_for_change(  # pylint: disable=too-many-arguments
    bm: BinMon,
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
