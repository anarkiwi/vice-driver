"""Vice against a real emulator container. Skipped unless Docker and the image are there.

``VICE_DRIVER_IMAGE`` picks the image (default: ViceContainer's), ``VICE_DRIVER_HOST``
the host its published port is reached on. Disk images are written under the
gitignored ``build/`` directory of this checkout, since Docker mounts host paths.
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from vice_driver import (
    C64_PAL_HZ,
    BinmonTimeout,
    Expect,
    MonitorClock,
    StateTimeout,
    verify,
    wait_for_byte_change,
    wait_for_state,
    wait_for_store,
)
from vice_driver.binmon import (
    CHECK_STORE,
    DRIVE_ATTACH_DELAY,
    LONGEST_INSTRUCTION,
    MEMSPACE_MAIN,
    RELEASE_OBSERVED,
    TAP_MODE_OBSERVED,
    BinmonError,
)
from vice_driver.history import accesses
from vice_driver.state import BYTE_CONDITION
from vice_driver.vice import Vice, memspace
from vice_driver.vice_docker import ViceContainer

IMAGE = os.environ.get("VICE_DRIVER_IMAGE", ViceContainer.image)
BUILD = Path(__file__).resolve().parents[2] / "build" / "test-docker"


def _image_present() -> bool:
    if shutil.which("docker") is None:
        return False
    r = subprocess.run(
        ["docker", "image", "inspect", IMAGE], capture_output=True, check=False, timeout=30
    )
    return r.returncode == 0


AVAILABLE = pytest.mark.skipif(not _image_present(), reason=f"docker or {IMAGE} not available")
BACKENDS = pytest.mark.parametrize(
    "backend", [pytest.param("vice", marks=[pytest.mark.docker, AVAILABLE]), "native"]
)

# lda $c100 / sta $c101 / inc $c100 / jmp $c000
LOOP = bytes([0xAD, 0x00, 0xC1, 0x8D, 0x01, 0xC1, 0xEE, 0x00, 0xC1, 0x4C, 0x00, 0xC0])


@BACKENDS
def test_main_cpu_run_until_history_and_accesses(backend: str) -> None:
    """Check the recorded CPU history and sample at the next loop execution."""
    if backend == "native":
        pytest.importorskip("vagrant_moses")
    options = {"image": IMAGE} if backend == "vice" else {}
    with Vice(backend=backend, timeout=60, **options) as v:
        if backend == "vice":
            assert v.mon.vice_info()[:2] >= (3, 0)
        v.mon.mem_set(0xC000, LOOP)
        v.mon.mem_set(0xC100, b"\x41")
        v.set_registers(MEMSPACE_MAIN, pc=0xC000)
        assert v.run_until(MEMSPACE_MAIN, 0xC009, 10)
        assert v.registers(MEMSPACE_MAIN)["PC"] == 0xC009
        h = v.history(MEMSPACE_MAIN, 8)
        assert h["pc"][-3:].tolist() == [0xC000, 0xC003, 0xC006]
        _, addr, value = accesses(h, 0xC100, 0xC101)
        assert addr[-2:].tolist() == [0xC100, 0xC101]
        assert value[-2:].tolist() == [0x41, 0x41]
        assert v.mon.mem_get(0xC100, 0xC101) == b"\x42\x41"
        assert v.clock(MEMSPACE_MAIN) == int(h["clock"][-1])
        assert (
            wait_for_state(
                v.mon,
                lambda: v.mon.mem_get(0xC100, 0xC101),
                lambda pair: pair[1] == 0x43,
                checkpoint=0xC009,
            )
            == b"DC"
        )
        assert v.registers(MEMSPACE_MAIN)["PC"] == 0xC009


# sei / lda $c100 / sta $c101 / inc $c100 / jmp $c001
COUNTER = bytes([0x78]) + LOOP[:-2] + bytes([0x01, 0xC0])
COUNTER_TOP, COUNTER_STORED = 0xC001, 0xC007


def _counter(backend: str) -> Vice:
    """A stopped machine about to run COUNTER's loop with the screen blanked, so
    every instruction takes its own cycles: no interrupt, no video DMA."""
    if backend == "native":
        pytest.importorskip("vagrant_moses")
    v = Vice(backend=backend, timeout=60, **({"image": IMAGE} if backend == "vice" else {}))
    try:
        v.mon.mem_set(0xD011, b"\x0b", bank="io")
        v.mon.mem_set(0xC000, COUNTER)
        v.mon.mem_set(0xC100, bytes(2))
        v.set_registers(MEMSPACE_MAIN, pc=0xC000)
        v.mon.run_until_pc(COUNTER_TOP)
    except BaseException:
        v.close()
        raise
    return v


def _stopped(v: Vice) -> bool:
    """Whether no instruction runs between two commands."""
    return v.mon.cpuhistory_get(2) == v.mon.cpuhistory_get(2)


@BACKENDS
def test_run_cycles_stops_at_the_first_instruction_past_the_target(backend: str) -> None:
    with _counter(backend) as v:
        mon = v.mon
        for count in (1, LONGEST_INSTRUCTION, 5000, 3 * 0xFFFF * LONGEST_INSTRUCTION):
            start = mon.cycle()
            mon.run_cycles(count)
            before, last = mon.cpuhistory_get(2)
            assert before.cycle < start + count <= last.cycle == mon.cycle()
        mon.run_cycles(0)
        assert mon.cycle() == last.cycle
        clock = MonitorClock(mon, C64_PAL_HZ)
        begun = clock.monotonic()
        clock.sleep(0.02)
        assert 0.02 <= clock.monotonic() - begun < 0.02 + 2 * LONGEST_INSTRUCTION / C64_PAL_HZ


@BACKENDS
def test_state_waits_are_timed_on_the_monitor_clock(backend: str) -> None:
    with _counter(backend) as v:
        mon = v.mon
        mon.clock = clock = MonitorClock(mon, C64_PAL_HZ)
        begun = clock.monotonic()
        with pytest.raises(StateTimeout):
            wait_for_state(
                mon, mon.cycle, lambda _: False, timeout=0.05, advance=lambda: clock.sleep(0.01)
            )
        assert 0.05 <= clock.monotonic() - begun < 0.07
        ready = begun + 0.1
        assert (
            wait_for_state(
                mon, clock.monotonic, lambda now: now >= ready, advance=lambda: clock.sleep(0.01)
            )
            >= ready
        )


@BACKENDS
def test_verify_stops_at_the_store_of_the_wanted_value(backend: str) -> None:
    with _counter(backend) as v:
        mon = v.mon
        assert verify(mon, Expect(0xC101, 0x50)) == (True, 0x50)
        assert v.registers(MEMSPACE_MAIN)["PC"] == COUNTER_STORED
        assert mon.mem_get(0xC100, 0xC101) == b"\x50\x50"
        assert verify(mon, Expect(0xC101, 0x50)) == (True, 0x50)
        assert v.registers(MEMSPACE_MAIN)["PC"] == COUNTER_STORED
        assert verify(mon, Expect(0xC101, lambda value: value & 0x0F == 0x03)) == (True, 0x53)
        assert mon.mem_get(0xC100, 0xC100) == b"\x53"
        assert wait_for_byte_change(mon, 0xC101, 0x53) == 0x54
        mon.mem_set(0xC200, b"\0")
        assert verify(mon, Expect(0xC200, 1, timeout=0.3)) == (False, 0)
        assert _stopped(v)
        assert not [cp for cp in mon.checkpoint_list() if cp.enabled]
        mon.auto_resume = True
        assert verify(mon, Expect(0xC101, 0x60)) == (True, 0x60)
        assert not _stopped(v)


@BACKENDS
def test_a_store_condition_sees_the_stored_byte(backend: str) -> None:
    """Both backends take the one spelling of a memory byte and refuse what does not parse."""
    with _counter(backend) as v:
        mon = v.mon
        with pytest.raises(BinmonError):
            mon.stop_checkpoint(0xC101, op=CHECK_STORE, condition="@(")
        cp = mon.stop_checkpoint(
            0xC101, op=CHECK_STORE, condition=BYTE_CONDITION.format(addr=0xC101, value=0x70)
        )
        assert [other.checknum for other in mon.checkpoint_list()] == [
            mon.stop_checkpoint(COUNTER_TOP).checknum,
            cp.checknum,
        ]
        with mon.enabled(cp):
            assert mon.wait_for_checkpoints([cp.checknum]) == {cp.checknum}
        assert mon.mem_get(0xC100, 0xC101) == b"\x70\x70"
        assert mon.checkpoint_get(cp.checknum).hit_count == 1


@BACKENDS
def test_a_wait_that_times_out_leaves_the_cpu_stopped(backend: str) -> None:
    with _counter(backend) as v:
        mon = v.mon
        never = mon.stop_checkpoint(0xC200)
        with mon.enabled(never):
            with pytest.raises(BinmonTimeout):
                mon.wait_for_checkpoints([never.checknum], timeout=0.3)
            assert _stopped(v)
            with pytest.raises(BinmonTimeout):
                mon.wait_for_checkpoint(never.checknum, timeout=0.3)
            assert _stopped(v)
        with pytest.raises(BinmonTimeout):
            mon.run_until_pc(0xC200, timeout=0.3)
        assert _stopped(v)
        v.set_registers(MEMSPACE_MAIN, x=0)
        with pytest.raises(BinmonTimeout):
            mon.run_until_pc(COUNTER_TOP, timeout=0.3, condition="X == $01")
        assert _stopped(v)
        assert mon.run_until(0xC200, timeout=0.3) is False
        assert _stopped(v)
        mon.run_until_pc(COUNTER_STORED, condition="A == $7f")
        assert mon.mem_get(0xC101, 0xC101) == b"\x7f"
        assert v.registers(MEMSPACE_MAIN)["PC"] == COUNTER_STORED


@BACKENDS
def test_a_run_is_budgeted_in_emulated_time_after_an_abandoned_step(backend: str) -> None:
    """A step given up on leaves no count behind to stop the next run short."""
    with _counter(backend) as v:
        mon = v.mon
        with pytest.raises(BinmonTimeout):
            mon.advance_instructions(0xFFFF, timeout=0)
        assert _stopped(v)
        mon.clock = clock = MonitorClock(mon, C64_PAL_HZ)
        begun = clock.monotonic()
        assert mon.run_until(0xC200, timeout=2) is False
        assert _stopped(v) and clock.monotonic() - begun >= 2
        begun = clock.monotonic()
        with pytest.raises(BinmonTimeout):
            mon.run_until_pc(0xC200, timeout=0.5)
        assert _stopped(v) and clock.monotonic() - begun >= 0.5


@BACKENDS
def test_run_cycles_outlasts_steps_slower_than_their_timeout(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A checkpoint event per instruction makes a full step outlast its timeout."""
    with _counter(backend) as v:
        mon = v.mon
        mon.checkpoint_set(0xC000, 0xC0FF)
        abandoned = []
        step = mon.advance_instructions

        def stepping(count: int = 1, *args, **kwargs) -> None:
            try:
                step(count, *args, **kwargs)
            except BinmonTimeout:
                abandoned.append(count)
                raise

        monkeypatch.setattr(mon, "advance_instructions", stepping)
        start = mon.cycle()
        mon.run_cycles(1_000_000, timeout=0.01)
        assert abandoned and _stopped(v)
        assert 0 <= mon.cycle() - start - 1_000_000 < 2 * LONGEST_INSTRUCTION


@pytest.mark.docker
@AVAILABLE
def test_attaching_with_wait_returns_when_the_1541_reads_the_disk() -> None:
    """The DOS copy of the write-protect sensor follows VICE's staged disk swap."""
    BUILD.mkdir(parents=True, exist_ok=True)
    image = BUILD / "swap.d64"
    image.write_bytes(bytes(174848))
    with Vice({8: ("1541", str(image))}, image=IMAGE) as v:
        mon, space = v.mon, memspace(8)
        assert v.container is not None
        path = v.container.drive_image_path(8)

        def sensor() -> int:
            return mon.mem_get(0x1E, 0x1E, memspace=space)[0]

        mon.run_cycles(DRIVE_ATTACH_DELAY, memspace=space)
        assert sensor() == 0x10
        mon.attach_drive(path)
        mon.run_cycles(DRIVE_ATTACH_DELAY // 6, memspace=space)
        assert sensor() == 0
        begun = mon.cycle(space)
        mon.flush_drive(path, wait=True)
        ran = mon.cycle(space) - begun - DRIVE_ATTACH_DELAY
        assert LONGEST_INSTRUCTION <= ran < LONGEST_INSTRUCTION * (1 + LONGEST_INSTRUCTION)
        assert _stopped(v)
        mon.clock = MonitorClock(mon, C64_PAL_HZ)
        assert wait_for_store(mon, 0x1E, 0x10, memspace=space, timeout=0.1) == 0x10
        mon.run_cycles(DRIVE_ATTACH_DELAY, memspace=space)
        assert sensor() == 0x10


@BACKENDS
def test_tracker_clients(backend: str) -> None:
    """Exercise tracker monitor calls against an isolated CIA reader."""
    defmon = pytest.importorskip("defmon_driver.defmon")
    wizard = pytest.importorskip("sidwizard_driver.sidwizard")
    if backend == "native":
        pytest.importorskip("vagrant_moses")
    options = {"image": IMAGE} if backend == "vice" else {}
    with Vice(backend=backend, **options) as v:
        mon = v.mon
        mon.mem_set(
            0xC000, bytes.fromhex("78 a9 ff 8d 02 dc a9 00 8d 00 dc ad 01 dc 8d 00 04 4c 0b c0")
        )
        v.set_registers(0, pc=0xC000)
        assert v.run_until(0, 0xC00B, 5)
        editor = defmon.Defmon(mon)
        tracker = wizard.Sidwizard(mon)
        start = tracker.cycle()
        mon.auto_resume = True
        tap = editor.tap("A", mode=TAP_MODE_OBSERVED, require_observed=True)
        assert tap.release_reason == RELEASE_OBSERVED
        assert tap.cia1_reads_sampling == 1
        assert editor.screen().cols == 40
        assert tracker.cycle() > start


@pytest.mark.docker
@AVAILABLE
def test_x128_drive_park_and_image_write_back() -> None:
    """Verify a C128 format operation survives drive shutdown."""
    BUILD.mkdir(parents=True, exist_ok=True)
    image = BUILD / "x128-1581.d81"
    image.write_bytes(bytes(819200))
    with Vice({8: ("1581", str(image)), 10: ("1541", None)}, machine="x128", image=IMAGE) as v:
        space = memspace(8)
        irq = struct.unpack("<H", v.mon.mem_get(0xFFFE, 0xFFFF, memspace=space))[0]
        assert v.run_until(space, irq, 60)
        assert v.run_until(space, 0x0600, 0.5) is False
        assert v.run_until(
            MEMSPACE_MAIN, 0xC25E, 60
        )  # Editor waits on the keyboard and function key queues
        done = v.mon.checkpoint_set(0x0B00, op=CHECK_STORE, stop_when_hit=True)
        # Reading track 1 commits the 1581 firmware's cached directory track.
        v.mon.keyboard_feed(
            'OPEN1,8,15,"N0:VICEDRIVER,VD":E=DS\r'
            'OPEN2,8,2,"#":PRINT#1,"U1:2 0 1 0":E=E+DS:CLOSE2:CLOSE1:POKE2816,E\r'
        )
        v.mon.wait_for_checkpoint(done.checknum, timeout=120)
        assert v.mon.mem_get(0x0B00, 0x0B00) == b"\x00"
    assert b"VICEDRIVER" in image.read_bytes()
