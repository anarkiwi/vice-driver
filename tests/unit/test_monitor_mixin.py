"""A monitor with no socket gets BinMon's derived methods from MonitorMixin."""

from __future__ import annotations

import contextlib
import struct
import time

import pytest

from vice_driver import BinMon, BinmonError, Monitor, MonitorMixin, StateTimeout, binmon, protocol
from vice_driver.protocol import (
    CHECK_STORE,
    RELEASE_NONE,
    RELEASE_OBSERVED,
    Checkpoint,
    TapResult,
    parse_cpuhistory,
)

NAMES = {"A": 0, "X": 1, "PC": 3}


def history(*cycles: int) -> bytes:
    """A CPUHISTORY_GET body of one PC register and ``NOP`` per cycle."""
    item = struct.pack("<HBBH", 1, 3, 3, 0xC000)
    records = (item + struct.pack("<QB4B", cycle, 4, 0xEA, 0, 0, 0xFF) for cycle in cycles)
    return struct.pack("<I", len(cycles)) + b"".join(bytes([len(r)]) + r for r in records)


class Machine(MonitorMixin):  # pylint: disable=too-many-instance-attributes
    """Primitives over plain attributes: the machine executes one cycle a step."""

    def __init__(self) -> None:
        super().__init__()
        self.auto_resume, self.clock = False, time
        self.regs = {0: 1, 1: 2, 3: 0xC000}
        self.points: dict[int, list] = {}
        self.conditions: dict[int, bytes] = {}
        self.now = 0
        self.matrix: set[tuple[int, int]] = set()
        self.taps = [RELEASE_NONE, RELEASE_OBSERVED]
        self.asked = 0

    @contextlib.contextmanager
    def halted(self):
        yield

    def exit(self) -> None:
        raise AssertionError("a stopped monitor is not resumed")

    def mem_get(self, start, end, *, memspace=0):
        return bytes(end - start + 1)

    def mem_set(self, start, data, *, memspace=0):
        raise AssertionError("unused")

    def registers_available(self, memspace=0):
        self.asked += 1
        return NAMES

    def registers_get(self, memspace=0):
        return dict(self.regs)

    def registers_set(self, regs, memspace=0):
        self.regs.update(regs)

    def checkpoint_set(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        start,
        end=None,
        op=4,
        stop_when_hit=False,
        enabled=True,
        temporary=False,
        memspace=0,
        silent=False,
    ):
        number = max(self.points, default=0) + 1
        end = start if end is None else end
        self.points[number] = [start, end, op, enabled, memspace]
        return Checkpoint(
            number, False, start, end, stop_when_hit, enabled, op, temporary, 0, 0, False, memspace
        )

    def checkpoint_delete(self, checknum):
        del self.points[checknum]
        self._forget(checknum)

    def checkpoint_toggle(self, checknum, enabled):
        self.points[checknum][3] = enabled

    def checkpoint_list(self):
        raise AssertionError("unused")

    def condition_set(self, checknum, expr):
        if expr == "bad":
            raise BinmonError("refused")
        self.conditions[checknum] = expr

    def wait_for_checkpoints(self, checknums, timeout=5.0):
        armed = {n for n in checknums if self.points[n][3]}
        if not armed:
            raise BinmonError("stopped elsewhere")
        self.regs[3] = self.points[min(armed)][0]
        return armed

    def run_until(self, target, memspace=0, timeout=5.0):
        raise AssertionError("unused")

    def advance_instructions(self, count=1, step_over_subroutines=False, timeout=5.0):
        self.now += count

    def cpuhistory_raw(self, count=256, memspace=0):
        return history(*range(max(1, self.now - count + 1), self.now + 1))

    def keymatrix_set(self, keys):
        for row, col, down in keys:
            (self.matrix.add if down else self.matrix.discard)((row, col))

    def keymatrix_release_all(self):
        self.matrix.clear()

    def keymatrix_tap(self, keys, mode=0, frames=60):
        self.matrix.update(keys)

    def keymatrix_get(self):
        reason = self.taps.pop(0) if self.taps else RELEASE_NONE
        return TapResult(bytes(8), 0, 0, 0, reason, 1, 0)


def test_binmon_gets_its_derived_methods_from_the_mixin() -> None:
    assert issubclass(BinMon, MonitorMixin)
    for name in ("stop_checkpoint", "enabled", "run_until_pc", "tap", "pressed", "registers"):
        assert getattr(BinMon, name) is getattr(MonitorMixin, name)
    assert binmon.Checkpoint is protocol.Checkpoint and binmon.OPCODE is protocol.OPCODE
    with pytest.raises(TypeError, match="abstract"):
        MonitorMixin()  # pylint: disable=abstract-class-instantiated


def test_another_monitor_is_a_monitor_with_cached_stop_checkpoints() -> None:
    mon = Machine()
    assert isinstance(mon, Monitor)
    cp = mon.stop_checkpoint(0xC100)
    assert mon.stop_checkpoint(0xC100) is cp and mon.points[cp.checknum][3] is False
    store = mon.stop_checkpoint(0xC100, op=CHECK_STORE, condition="A == $01")
    assert store.has_condition and mon.conditions == {store.checknum: "A == $01"}
    with pytest.raises(BinmonError, match="refused"):
        mon.stop_checkpoint(0xC200, condition="bad")
    assert sorted(mon.points) == [cp.checknum, store.checknum]
    with mon.enabled(cp, store):
        assert all(point[3] for point in mon.points.values())
    assert not any(point[3] for point in mon.points.values())
    mon.checkpoint_delete(cp.checknum)
    assert mon.stop_checkpoint(0xC100).checknum != cp.checknum
    mon._forget()
    assert mon.stop_checkpoint(0xC100, op=CHECK_STORE, condition="A == $01") is not store


def test_runs_to_a_pc_and_for_cycles_use_only_primitives() -> None:
    mon = Machine()
    mon.run_until_pc(0xC000)
    assert not mon.points
    mon.run_until_pc(0xC123)
    assert mon.regs[3] == 0xC123 and not mon.points[1][3]
    mon.run_until_pc(0xC200, condition="X == $02")
    assert mon.regs[3] == 0xC200 and list(mon.points) == [1]
    mon.wait_for_checkpoint(mon.checkpoint_set(0xC300, stop_when_hit=True).checknum)
    assert mon.cycle() == 0
    mon.run_cycles(100)
    assert mon.cycle() == 101 and [r.cycle for r in mon.cpuhistory_get(2)] == [100, 101]


def test_registers_by_name_ask_the_names_once() -> None:
    mon = Machine()
    assert mon.registers() == {"A": 1, "X": 2, "PC": 0xC000}
    mon.set_registers(pc=0x0801, a=7)
    assert mon.registers()["PC"] == 0x0801 and mon.regs[0] == 7 and mon.asked == 1
    mon._forget()
    assert mon.register_names() == NAMES and mon.asked == 2


def test_keys_are_tapped_held_and_typed_through_the_matrix_primitives() -> None:
    mon = Machine()
    assert mon.tap(["A"]).release_reason == RELEASE_OBSERVED
    with mon.pressed("LSHIFT", (0, 0)):
        assert (0, 0) in mon.matrix and len(mon.matrix) == 3
    assert (0, 0) not in mon.matrix
    ran = []
    mon.taps = [RELEASE_OBSERVED] * 2
    assert len(mon.type_text("ab", advance=lambda: ran.append(1))) == 2 and len(ran) == 2
    with pytest.raises(StateTimeout):
        mon.tap(["A"], timeout=0.01)
    assert not mon.matrix


def test_cpuhistory_parses_without_a_monitor() -> None:
    records = parse_cpuhistory(history(7, 9))
    assert [(r.cycle, r.pc, r.op) for r in records] == [(7, 0xC000, 0xEA), (9, 0xC000, 0xEA)]
    with pytest.raises(BinmonError, match="truncated"):
        parse_cpuhistory(struct.pack("<I", 1))
