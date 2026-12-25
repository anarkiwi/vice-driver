"""The monitor surface that waits, expectations and coverage are written against,
and the part of it any monitor derives from its primitive commands."""

# pylint: disable=missing-function-docstring

from __future__ import annotations

import contextlib
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager
from dataclasses import replace
from typing import Protocol, runtime_checkable

from .clock import Clock
from .keys import chord_to_keys, text_to_chords
from .protocol import (
    CHECK_EXEC,
    DEFAULT_TIMEOUT,
    DRIVE_ATTACH_DELAY,
    LONGEST_INSTRUCTION,
    MEMSPACE_DRIVE8,
    MEMSPACE_MAIN,
    REGISTER_IDS,
    RELEASE_NONE,
    TAP_MODE_OBSERVED,
    BinmonError,
    BinmonTimeout,
    Checkpoint,
    CpuHistoryRecord,
    MatrixKey,
    TapResult,
    matrix_keys,
    parse_cpuhistory,
)
from .state import StateTimeout, wait_for_state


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


class MonitorMixin(ABC):  # pylint: disable=too-many-public-methods
    """What a monitor derives from its own primitive commands.

    The abstract methods are the primitives: one command each, however the
    monitor carries it. Everything else here only calls them."""

    auto_resume: bool
    clock: Clock

    def __init__(self) -> None:
        self._stops: dict[tuple, Checkpoint] = {}
        self._register_names: dict[int, dict[str, int]] = {}

    def _forget(self, checknum: int | None = None) -> None:
        """Drop what is cached of checkpoint ``checknum``, or of the whole machine."""
        if checknum is None:
            self._register_names.clear()
        self._stops = {
            key: cp
            for key, cp in self._stops.items()
            if checknum is not None and cp.checknum != checknum
        }

    @abstractmethod
    def halted(self) -> AbstractContextManager[None]: ...

    @abstractmethod
    def exit(self) -> None: ...

    @abstractmethod
    def mem_get(self, start: int, end: int, *, memspace: int = MEMSPACE_MAIN) -> bytes: ...

    @abstractmethod
    def mem_set(self, start: int, data: bytes, *, memspace: int = MEMSPACE_MAIN) -> None: ...

    @abstractmethod
    def registers_available(self, memspace: int = MEMSPACE_MAIN) -> dict[str, int]: ...

    @abstractmethod
    def registers_get(self, memspace: int = MEMSPACE_MAIN) -> dict[int, int]: ...

    @abstractmethod
    def registers_set(self, regs: dict[int, int], memspace: int = MEMSPACE_MAIN) -> None: ...

    @abstractmethod
    def checkpoint_set(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        start: int,
        end: int | None = None,
        op: int = CHECK_EXEC,
        stop_when_hit: bool = False,
        enabled: bool = True,
        temporary: bool = False,
        memspace: int = MEMSPACE_MAIN,
        silent: bool = False,
    ) -> Checkpoint: ...

    @abstractmethod
    def checkpoint_delete(self, checknum: int) -> None: ...

    @abstractmethod
    def checkpoint_toggle(self, checknum: int, enabled: bool) -> None: ...

    @abstractmethod
    def checkpoint_list(self) -> list[Checkpoint]: ...

    @abstractmethod
    def condition_set(self, checknum: int, expr: str | bytes) -> None: ...

    @abstractmethod
    def wait_for_checkpoints(
        self, checknums: Iterable[int], timeout: float = DEFAULT_TIMEOUT
    ) -> set[int]: ...

    @abstractmethod
    def run_until(
        self, target: int, memspace: int = MEMSPACE_MAIN, timeout: float = DEFAULT_TIMEOUT
    ) -> bool: ...

    @abstractmethod
    def advance_instructions(
        self,
        count: int = 1,
        step_over_subroutines: bool = False,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None: ...

    @abstractmethod
    def cpuhistory_raw(self, count: int = 256, memspace: int = MEMSPACE_MAIN) -> bytes: ...

    @abstractmethod
    def keymatrix_set(self, keys: Iterable[tuple[int, int, int]]) -> None: ...

    @abstractmethod
    def keymatrix_release_all(self) -> None: ...

    @abstractmethod
    def keymatrix_tap(
        self, keys: Iterable[tuple[int, int]], mode: int = TAP_MODE_OBSERVED, frames: int = 60
    ) -> None: ...

    @abstractmethod
    def keymatrix_get(self) -> TapResult: ...

    def cpuhistory_get(
        self, count: int = 256, memspace: int = MEMSPACE_MAIN
    ) -> list[CpuHistoryRecord]:
        """The last ``count`` instructions executed in ``memspace``, oldest first."""
        return parse_cpuhistory(self.cpuhistory_raw(count, memspace))

    def register_names(self, memspace: int = MEMSPACE_MAIN) -> dict[str, int]:
        """``{register name: id}`` of a memspace's CPU, asked once per connection."""
        if memspace not in self._register_names:
            self._register_names[memspace] = self.registers_available(memspace)
        return self._register_names[memspace]

    def registers(self, memspace: int = MEMSPACE_MAIN) -> dict[str, int]:
        """``{register name: value}`` of a memspace's CPU."""
        values = self.registers_get(memspace)
        return {k: values[v] for k, v in self.register_names(memspace).items() if v in values}

    def set_registers(self, memspace: int = MEMSPACE_MAIN, **values: int) -> None:
        """Set registers by name (case-insensitive), e.g. ``pc=0x0500, a=0``."""
        names = self.register_names(memspace)
        self.registers_set({names[k.upper()]: v for k, v in values.items()}, memspace)

    def cycle(self, memspace: int = MEMSPACE_MAIN) -> int:
        """The CPU clock at the start of the memspace's last executed instruction,
        from its CPU history; 0 while that is empty."""
        records = self.cpuhistory_get(1, memspace)
        return records[-1].cycle if records else 0

    def run_cycles(
        self, count: int, timeout: float = DEFAULT_TIMEOUT, memspace: int = MEMSPACE_MAIN
    ) -> None:
        """Run the main CPU until :meth:`cycle` of ``memspace`` has advanced by at
        least ``count``.

        Steps ``remaining // LONGEST_INSTRUCTION`` instructions at a time and leaves
        the CPU stopped. Needs CPU history. A step not done in ``timeout`` wall
        seconds is taken up again as long as the clock moved during it.

        Raises:
            BinmonError: a JAM or a stop checkpoint ended a step, or the clock stands.
            BinmonTimeout: a whole ``timeout`` passed without the clock moving.
        """
        least = 1 if memspace == MEMSPACE_MAIN else LONGEST_INSTRUCTION
        with self.halted():
            if not self.cpuhistory_get(1, memspace):
                self.advance_instructions(least, timeout=timeout)
                if not self.cpuhistory_get(1, memspace):
                    raise BinmonError("run_cycles needs CPU history")
            now = self.cycle(memspace)
            target = now + count
            while (left := target - now) > 0:
                steps = min(0xFFFF, max(least, left // LONGEST_INSTRUCTION))
                stalled: BinmonError = BinmonError(f"the clock of memspace {memspace} stands")
                try:
                    self.advance_instructions(steps, timeout=timeout)
                except BinmonTimeout as error:
                    stalled = error
                before, now = now, self.cycle(memspace)
                if now == before:
                    raise stalled

    def wait_for_disk(self, unit: int = 8, timeout: float = DEFAULT_TIMEOUT) -> None:
        """Run until the disk just attached to drive ``unit`` is under its head.

        VICE holds a new disk off the head and its write-protect sensor for
        DRIVE_ATTACH_DELAY cycles of the drive, counted here on the drive's CPU
        history. ``timeout`` is as for :meth:`run_cycles`; the CPU is left stopped."""
        memspace = MEMSPACE_DRIVE8 + unit - 8
        self.run_cycles(DRIVE_ATTACH_DELAY + LONGEST_INSTRUCTION, timeout, memspace)

    def stop_checkpoint(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        start: int,
        end: int | None = None,
        op: int = CHECK_EXEC,
        memspace: int = MEMSPACE_MAIN,
        condition: str | None = None,
    ) -> Checkpoint:
        """The stop-on-hit checkpoint with these properties, cached for the connection.

        It is installed disabled on first use, leaving the CPU stopped; arm it
        with :meth:`enabled`. Reuse matters: a checkpoint set on a running
        emulator is only installed at its next frame."""
        key = (start, start if end is None else end, op, memspace, condition)
        cp = self._stops.get(key)
        if cp is None:
            with self.halted():
                cp = self.checkpoint_set(
                    start, end, op, stop_when_hit=True, enabled=False, memspace=memspace
                )
                if condition is not None:
                    try:
                        self.condition_set(cp.checknum, condition)
                    except BinmonError:
                        self.checkpoint_delete(cp.checknum)
                        raise
                    cp = replace(cp, has_condition=True)
            self._stops[key] = cp
        return cp

    @contextlib.contextmanager
    def enabled(self, *checkpoints: Checkpoint) -> Iterator[None]:
        """Enable ``checkpoints`` for the block and disable them after it,
        leaving the CPU stopped both times."""
        with self.halted():
            for cp in checkpoints:
                self.checkpoint_toggle(cp.checknum, True)
        try:
            yield
        finally:
            with self.halted():
                for cp in checkpoints:
                    self.checkpoint_toggle(cp.checknum, False)

    def wait_for_checkpoint(self, checknum: int, timeout: float = DEFAULT_TIMEOUT) -> None:
        """:meth:`wait_for_checkpoints` for one installed checkpoint."""
        self.wait_for_checkpoints((checknum,), timeout)

    def run_until_pc(
        self, target: int, timeout: float = DEFAULT_TIMEOUT, condition: str | None = None
    ) -> None:
        """Resume the main CPU until it executes ``target``, and leave it stopped.

        With ``condition`` (see :meth:`condition_set`) only an execution where it
        holds stops the CPU. Without one, a CPU already stopped at ``target``
        returns at once. Raises as :meth:`wait_for_checkpoints` does."""
        if condition is None:
            with self.halted():
                if self.registers_get().get(REGISTER_IDS["PC"]) == target:
                    return
        cp = self.stop_checkpoint(target, condition=condition)
        try:
            with self.enabled(cp):
                self.wait_for_checkpoints((cp.checknum,), timeout)
        finally:
            if condition is not None:
                with self.halted():
                    self.checkpoint_delete(cp.checknum)

    def tap(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        keys: Iterable[MatrixKey],
        mode: int = TAP_MODE_OBSERVED,
        frames: int = 60,
        timeout: float = DEFAULT_TIMEOUT,
        advance: Callable[[], object] | None = None,
    ) -> TapResult:
        """Tap a chord of key names or ``(row, col)`` and return its result once released.

        The emulator releases it at the first CIA1 read that sees it (observed
        mode) or after ``frames``, so a stopped machine needs ``advance`` to run
        it between looks. A chord still held after ``timeout`` is released and
        raises StateTimeout."""
        self.keymatrix_tap(matrix_keys(keys), mode, frames)
        try:
            return wait_for_state(
                self,
                self.keymatrix_get,
                lambda result: result.release_reason != RELEASE_NONE,
                timeout=timeout,
                advance=advance,
            )
        except StateTimeout:
            self.keymatrix_release_all()
            raise

    @contextlib.contextmanager
    def pressed(self, *keys: MatrixKey) -> Iterator[None]:
        """Hold ``keys`` (names or ``(row, col)``) down for the block."""
        held = matrix_keys(keys)
        self.keymatrix_set((row, col, 1) for row, col in held)
        try:
            yield
        finally:
            self.keymatrix_set((row, col, 0) for row, col in held)

    def type_text(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        text: str,
        mode: int = TAP_MODE_OBSERVED,
        frames: int = 60,
        timeout: float = DEFAULT_TIMEOUT,
        advance: Callable[[], object] | None = None,
    ) -> list[TapResult]:
        """:meth:`tap` each chord of ``text`` (``keys.text_to_chords``) in turn.

        ``advance`` also runs after each released chord, for a program that has
        to see the keys up between two taps."""
        results = []
        for chord in text_to_chords(text):
            results.append(self.tap(chord_to_keys(*chord), mode, frames, timeout, advance))
            if advance is not None:
                advance()
        return results
