"""The monitor surface that waits, expectations and coverage are written against."""

# pylint: disable=missing-function-docstring

from __future__ import annotations

from collections.abc import Iterable
from contextlib import AbstractContextManager
from typing import Protocol, runtime_checkable

from .binmon import Checkpoint, CpuHistoryRecord
from .clock import Clock


@runtime_checkable
class Monitor(Protocol):
    """What :class:`~vice_driver.binmon.BinMon` offers its helpers.

    Addresses and ranges are inclusive, ``memspace`` 0 is the main CPU and 1..4
    drives 8..11. Checkpoint waits leave the CPU stopped."""

    auto_resume: bool
    clock: Clock

    def mem_get(self, start: int, end: int, *, memspace: int = 0) -> bytes: ...

    def mem_set(self, start: int, data: bytes, *, memspace: int = 0) -> None: ...

    def registers_get(self, memspace: int = 0) -> dict[int, int]: ...

    def registers_set(self, regs: dict[int, int], memspace: int = 0) -> None: ...

    def checkpoint_set(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        start: int,
        end: int | None = None,
        op: int = 4,
        stop_when_hit: bool = False,
        enabled: bool = True,
        temporary: bool = False,
        memspace: int = 0,
        silent: bool = False,
    ) -> Checkpoint: ...

    def checkpoint_delete(self, checknum: int) -> None: ...

    def checkpoint_toggle(self, checknum: int, enabled: bool) -> None: ...

    def checkpoint_list(self) -> list[Checkpoint]: ...

    def stop_checkpoint(  # pylint: disable=too-many-arguments
        self,
        start: int,
        end: int | None = None,
        op: int = 4,
        memspace: int = 0,
        condition: str | None = None,
    ) -> Checkpoint: ...

    def enabled(self, *checkpoints: Checkpoint) -> AbstractContextManager[None]: ...

    def run_until(self, target: int, memspace: int = 0, timeout: float = 5.0) -> bool: ...

    def wait_for_checkpoints(self, checknums: Iterable[int], timeout: float = 5.0) -> set[int]: ...

    def cpuhistory_get(self, count: int = 256, memspace: int = 0) -> list[CpuHistoryRecord]: ...

    def cycle(self, memspace: int = 0) -> int: ...

    def run_cycles(self, count: int) -> None: ...

    def halted(self) -> AbstractContextManager[None]: ...

    def exit(self) -> None: ...
