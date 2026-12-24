"""Waits on a monitor use its clock, and the wall clock when it has none."""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from vice_driver import BinMon, Coverage, Expect, clock_of, verify


class MachineClock:
    """Time that passes only while something sleeps on it."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float, /) -> None:
        self.now += seconds


class Monitor(BinMon):
    """A monitor whose memory changes at a time on its own clock."""

    def __init__(self, clock: MachineClock, ready_at: float) -> None:
        super().__init__(clock=clock)
        self.ready_at = ready_at

    def mem_get(self, *_args: object, **_kwargs: object) -> bytes:
        return bytes([self.clock.monotonic() >= self.ready_at])

    def cpuhistory_get(self, *_args: object, **_kwargs: object) -> list:
        return []


@pytest.fixture(name="clock")
def fixture_clock(monkeypatch: pytest.MonkeyPatch) -> MachineClock:
    """A machine clock, with the wall clock out of reach."""

    def wall(*_args: object) -> float:
        raise AssertionError("wall clock used")

    monkeypatch.setattr("vice_driver.clock.time", SimpleNamespace(monotonic=wall, sleep=wall))
    return MachineClock()


def test_default_is_the_wall_clock() -> None:
    assert clock_of(BinMon()) is time
    assert clock_of(SimpleNamespace()) is time


@pytest.mark.parametrize(
    ("ready_at", "last", "waited"), [(0, 1, 0), (500, 1, 500), (5000, 0, 1000)]
)
def test_verify_waits_on_the_monitor_clock(
    clock: MachineClock, ready_at: float, last: int, waited: float
) -> None:
    expect = Expect(addr=0x1234, want=1, timeout=1000, poll_interval=250)
    assert verify(Monitor(clock, ready_at), expect) == (bool(last), last)
    assert clock.now == waited


def test_measure_settles_on_the_monitor_clock(
    clock: MachineClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    coverage = Coverage(Monitor(clock, 0), start=0x1000, end=0x10FF, granularity="page")
    coverage._key_to_checknum = {0x10: 1}
    monkeypatch.setattr(coverage, "snapshot_hits", dict)
    coverage.measure_idle(duration=3600)
    assert clock.now == 3600
