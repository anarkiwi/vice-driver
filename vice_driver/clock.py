"""The clock that waits on a monitor's machine are timed by."""

from __future__ import annotations

import time
from typing import Protocol


class Clock(Protocol):
    """Time as a monitor's machine sees it; the ``time`` module is one."""

    def monotonic(self) -> float:
        """Seconds since a fixed point."""
        ...

    def sleep(self, seconds: float, /) -> None:
        """Return once ``monotonic`` has advanced by ``seconds``."""
        ...


def clock_of(monitor: object) -> Clock:
    """``monitor.clock``, or the wall clock for a monitor without one."""
    return getattr(monitor, "clock", time)
