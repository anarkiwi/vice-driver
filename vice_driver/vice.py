"""A stopped native or Docker emulator with a connected binmon client.

:class:`Vice` starts a :class:`ViceContainer` with true drive emulation on the
units it is given, sound off and a fixed random seed, connects a :class:`BinMon`
that keeps the CPU halted between commands, and stops the container on close.
"""

from __future__ import annotations

import time
from contextlib import ExitStack
from typing import TYPE_CHECKING, Any, Iterable, Mapping, Optional

from .binmon import HISTORY_MAX, MEMSPACE_DRIVE8, MEMSPACE_MAIN, OPCODE, BinMon, BinmonError
from .native import native_monitor
from .vice_docker import DRIVE_TYPE, ViceContainer, ViceContainerError

if TYPE_CHECKING:
    import numpy as np

__all__ = ["DRIVE_HZ", "DRIVE_TYPE", "Vice", "memspace"]

# CPU clock of each drive model.
DRIVE_HZ = {"1541": 1_000_000, "1571": 1_000_000, "1581": 2_000_000}

CONNECT_RETRY = 0.25


def memspace(unit: Optional[int]) -> int:
    """The binmon memspace of drive unit 8..11 (1..4), MEMSPACE_MAIN for None."""
    if unit is None:
        return MEMSPACE_MAIN
    if not 8 <= unit <= 11:
        raise ValueError(f"unit {unit} is not 8..11")
    return unit - 8 + MEMSPACE_DRIVE8


class Vice:
    """An emulator and its binmon client ``mon``, the CPU stopped.

    ``drives`` maps units to ``(model, host image path)``; images are mounted
    read-write. Flush guest firmware caches before :meth:`close`. Other
    keywords go to :class:`ViceContainer` (e.g. ``image``, ``network``).
    Select ``backend="native"`` to use a local C64, optionally supplying
    a preconfigured ``native_machine`` from vagrant-moses."""

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        drives: Optional[Mapping[int, tuple[Optional[str], Optional[str]]]] = None,
        machine: str = "x64sc",
        history_lines: int = 200_000,
        timeout: float = 60.0,
        warp: bool = True,
        extra: Iterable[str] = (),
        *,
        backend: str = "vice",
        native_machine: Any = None,
        **container: Any,
    ) -> None:
        self.machine, self.drives = machine, dict(drives or {})
        self._names: dict[int, dict[str, int]] = {}
        self._native = ExitStack()
        if backend == "native":
            if machine != "x64sc" or extra or container or not warp:
                raise ValueError("native backend requires C64 and no VICE options")
            self.container = None
            self.mon = self._native.enter_context(
                native_monitor(
                    native_machine,
                    history=min(history_lines, HISTORY_MAX),
                    auto_resume=False,
                    drives=self.drives,
                )
            )
            return
        if backend != "vice" or native_machine is not None:
            raise ValueError("select backend='native' for a local machine or 'vice' for Docker")
        options: dict[str, Any] = {
            "emulator": machine,
            "drives": self.drives,
            "history_lines": history_lines,
            "warp": warp,
            "extra_args": list(extra),
            "seed": 1,
            "sound": False,
            "logcolorize": False,
            "binmon_port": None,
        }
        self.container = ViceContainer(**(options | container))
        self.container.start()
        try:
            host, port = self.container.binmon_address()
            self.mon = BinMon(host, port, auto_resume=False)
            self._connect(timeout)
        except BaseException:
            self.container.stop()
            raise

    def _connect(self, timeout: float) -> None:
        assert self.container is not None
        attempts = max(1, int(timeout / CONNECT_RETRY))
        deadline = time.monotonic() + timeout
        try:
            self.mon.connect(timeout=5.0, attempts=attempts, retry_delay=CONNECT_RETRY)
            self.mon.call_keep_halted(OPCODE.PING, timeout=max(1.0, deadline - time.monotonic()))
        except BinmonError as exc:
            raise ViceContainerError(
                f"{self.machine} opened no binary monitor: {exc}\n{self.container.logs()[-2000:]}"
            ) from exc

    @property
    def port(self) -> int:
        """The host port of the monitor, zero for the native backend."""
        return self.mon.port

    def names(self, space: int) -> dict[str, int]:
        """``{register name: id}`` of a memspace's CPU, cached."""
        if space not in self._names:
            self._names[space] = self.mon.registers_available(space)
        return self._names[space]

    def registers(self, space: int) -> dict[str, int]:
        """``{register name: value}`` of a memspace's CPU."""
        ids = self.mon.registers_get(space)
        return {k: ids[v] for k, v in self.names(space).items() if v in ids}

    def set_registers(self, space: int, **values: int) -> None:
        """Set registers by name (case-insensitive), e.g. ``pc=0x0500, a=0``."""
        names = self.names(space)
        self.mon.registers_set({names[k.upper()]: v for k, v in values.items()}, space)

    def history(self, space: int, count: int = HISTORY_MAX) -> np.ndarray:
        """The last ``count`` instructions of a memspace's CPU (HISTORY_DTYPE); needs numpy."""
        from .history import cpuhistory_array  # pylint: disable=import-outside-toplevel

        return cpuhistory_array(self.mon, count, space, self.names(space))

    def clock(self, space: int) -> int:
        """The CPU clock at the start of the memspace's last instruction."""
        records = self.mon.cpuhistory_get(1, space)
        return records[-1].cycle if records else 0

    def run_until(self, space: int, addr: int, timeout: float) -> bool:
        """Run until the memspace's CPU executes addr (:meth:`BinMon.run_until`)."""
        return self.mon.run_until(addr, space, timeout)

    def close(self, timeout: float = 30.0) -> None:
        """Write back completed disk I/O by quitting VICE, then stop the container."""
        if self.container is None:
            self._native.close()
            return
        try:
            if self.mon.connected:
                self.mon.quit()
                self.container.wait(timeout)
        finally:
            self.mon.close()
            self.container.stop()

    def __enter__(self) -> Vice:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
