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

from vice_driver import wait_for_state
from vice_driver.binmon import CHECK_STORE, MEMSPACE_MAIN, RELEASE_OBSERVED, TAP_MODE_OBSERVED
from vice_driver.history import accesses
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
