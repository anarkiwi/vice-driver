"""The clock that waits on a monitor's machine are timed by."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from .monitor import Monitor

# C64 CPU clocks, in cycles per second.
C64_PAL_HZ = 985248
C64_NTSC_HZ = 1022730


class Clock(Protocol):
    """Time as a monitor's machine sees it; the ``time`` module is one."""

    def monotonic(self) -> float:
        """Seconds since a fixed point."""
        ...

    def sleep(self, seconds: float, /) -> None:
        """Return once ``monotonic`` has advanced by ``seconds``."""
        ...


@dataclass(frozen=True)
class MonitorClock:
    """A :class:`Clock` in emulated seconds: the main CPU's cycle counter at
    ``hz`` cycles per second, which ``sleep`` advances by running the machine.

    Sleeping leaves the CPU stopped, so use it on a monitor that keeps it
    stopped between commands (``auto_resume=False``)."""

    monitor: Monitor
    hz: float = C64_PAL_HZ

    def monotonic(self) -> float:
        """Emulated seconds since the machine's power-on."""
        return self.monitor.cycle() / self.hz

    def sleep(self, seconds: float, /) -> None:
        """Run the machine for ``seconds`` of its own time."""
        self.monitor.run_cycles(math.ceil(seconds * self.hz))


def clock_of(monitor: object) -> Clock:
    """``monitor.clock``, or the wall clock for a monitor without one."""
    return getattr(monitor, "clock", time)
