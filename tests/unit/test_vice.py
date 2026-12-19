"""Unit tests for vice_driver.vice: memspace, and Vice over a fake docker and binmon."""

from __future__ import annotations

from typing import Any

import pytest

from vice_driver import vice, vice_docker
from vice_driver.binmon import OPCODE, BinmonError, CpuHistoryRecord
from vice_driver.vice import DRIVE_HZ, DRIVE_TYPE, Vice, memspace
from vice_driver.vice_docker import ViceContainerError

from .test_history import _program_body
from .test_vice_docker import FakeDocker

NAMES = {"PC": 3, "A": 0, "X": 1, "Y": 2, "SP": 4, "FL": 5}


class FakeBinMon:
    """Records what Vice asks of BinMon; connect fails when told to."""

    fail_connect = False

    def __init__(self, host: str, port: int, auto_resume: bool = True) -> None:
        self.host, self.port, self.auto_resume = host, port, auto_resume
        self.calls: list[tuple[str, Any]] = []
        self.connected = False

    def connect(self, **kwargs: Any) -> None:
        if self.fail_connect:
            raise BinmonError("refused")
        self.connected = True
        self.calls.append(("connect", kwargs))

    def call_keep_halted(self, opcode: int, **_: Any) -> None:
        self.calls.append(("halted", opcode))

    def registers_available(self, space: int) -> dict[str, int]:
        self.calls.append(("names", space))
        return dict(NAMES)

    def registers_get(self, space: int) -> dict[int, int]:
        return {3: 0x0500, 0: 7, 5: 0x24, 99: 1} if space else {}

    def registers_set(self, regs: dict[int, int], space: int) -> None:
        self.calls.append(("set", (regs, space)))

    def cpuhistory_raw(self, count: int, space: int) -> bytes:
        self.calls.append(("history", (count, space)))
        return _program_body()

    def cpuhistory_get(self, _count: int, space: int) -> list[CpuHistoryRecord]:
        return [CpuHistoryRecord(cycle=1234, op=0, p1=0, p2=0, registers={})] if space else []

    def run_until(self, addr: int, space: int, timeout: float) -> bool:
        self.calls.append(("run_until", (addr, space, timeout)))
        return True

    def quit(self) -> None:
        self.calls.append(("quit", None))

    def close(self) -> None:
        self.connected = False
        self.calls.append(("close", None))


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> FakeDocker:
    monkeypatch.setattr(vice_docker.shutil, "which", lambda _b: "docker")
    monkeypatch.delenv(vice_docker.HOST_ENV, raising=False)
    monkeypatch.setattr(vice, "BinMon", FakeBinMon)
    FakeBinMon.fail_connect = False
    return FakeDocker("127.0.0.1:40001\n")


def test_memspace_maps_units() -> None:
    assert [memspace(u) for u in (None, 8, 9, 10, 11)] == [0, 1, 2, 3, 4]
    with pytest.raises(ValueError, match="not 8..11"):
        memspace(12)
    assert DRIVE_HZ["1581"] == 2 * DRIVE_HZ["1541"] and DRIVE_TYPE["1571"] == 1571


def test_vice_starts_a_bench_container_and_stops_the_cpu(fakes: FakeDocker, tmp_path: Any) -> None:
    image = tmp_path / "d.d81"
    image.write_bytes(b"\0")
    v = Vice({8: ("1581", str(image))}, machine="x128", extra=["-ntsc"], runner=fakes)
    run = fakes.run_cmd()
    assert "x128" in run and "-ntsc" in run and "+sound" in run and "+logcolorize" in run
    assert run[run.index("-p") + 1] == "127.0.0.1::6502"
    assert run[run.index("-monchislines") + 1] == "200000"
    mon = v.mon
    assert isinstance(mon, FakeBinMon)
    assert (mon.host, mon.port, mon.auto_resume) == ("127.0.0.1", 40001, False)
    assert v.port == 40001
    assert ("halted", OPCODE.PING) in mon.calls


def test_vice_registers_by_name_and_cached_names(fakes: FakeDocker) -> None:
    v = Vice(runner=fakes)
    mon = v.mon
    assert isinstance(mon, FakeBinMon)
    assert v.registers(1) == {"PC": 0x0500, "A": 7, "FL": 0x24}
    v.set_registers(1, pc=0x0600, fl=0x04)
    assert ("set", ({3: 0x0600, 5: 0x04}, 1)) in mon.calls
    assert [c for c in mon.calls if c[0] == "names"] == [("names", 1)]


def test_vice_history_clock_and_run_until(fakes: FakeDocker) -> None:
    v = Vice(runner=fakes)
    mon = v.mon
    assert isinstance(mon, FakeBinMon)
    h = v.history(2, 10)
    assert h["pc"][0] == 0xC000 and ("history", (10, 2)) in mon.calls
    assert v.clock(1) == 1234 and v.clock(0) == 0
    assert v.run_until(1, 0x0500, 3.0) is True
    assert ("run_until", (0x0500, 1, 3.0)) in mon.calls


def test_vice_close_quits_waits_and_stops(fakes: FakeDocker) -> None:
    with Vice(runner=fakes) as v:
        mon = v.mon
    assert isinstance(mon, FakeBinMon)
    assert [c[0] for c in mon.calls[-2:]] == ["quit", "close"]
    assert [c[1] for c in fakes.calls[-2:]] == ["wait", "stop"]
    v.close()
    assert [c[1] for c in fakes.calls[-1:]] == ["stop"]


def test_vice_failed_connect_stops_the_container(fakes: FakeDocker) -> None:
    FakeBinMon.fail_connect = True
    with pytest.raises(ViceContainerError, match="no binary monitor"):
        Vice(runner=fakes, timeout=0.1)
    assert fakes.calls[-1][1] == "stop"


def test_vice_container_options_override_defaults(fakes: FakeDocker) -> None:
    v = Vice(runner=fakes, binmon_port=6600, seed=7, image="local/vice:3.10")
    run = fakes.run_cmd()
    assert "local/vice:3.10" in run and run[run.index("-seed") + 1] == "7"
    assert v.container.binmon_address() == ("127.0.0.1", 6600)
