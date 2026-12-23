"""Optional native sessions with unmodified tracker releases."""

import os
from pathlib import Path

import pytest

from vice_driver import native_monitor
from vice_driver.binmon import TAP_MODE_OBSERVED


@pytest.mark.parametrize("editor", ["DEFMON", "SIDWIZARD"])
def test_editor(editor: str) -> None:
    """Start the first PRG on the editor disk through BASIC and operate its UI."""
    disk = os.getenv(f"{editor}_D64")
    if not disk:
        pytest.skip(f"set {editor}_D64 to a local editor disk image")
    vm = pytest.importorskip("vagrant_moses")
    machine = vm.kernal.boot(
        vm.machine.Machine(roms=vm.roms.load_roms(("basic", "chargen", "kernal")), backend="native")
    )
    vm.kernal.load_prg(machine, vm.media.read_disk(Path(disk).read_bytes())[0].data)
    machine.ram[631:635] = b"RUN\r"
    machine.ram[198] = 4
    with native_monitor(machine) as monitor:
        monitor.exit()
        if editor == "DEFMON":
            tracker = pytest.importorskip("defmon_driver.defmon").Defmon(monitor)
            tracker.wait_for_screen_text("VOC0")
            outcome = tracker.tap("RUNSTOP", mode=TAP_MODE_OBSERVED, require_observed=True)
            assert outcome.cia1_reads_sampling > 0
        else:
            address = (
                pytest.importorskip("sidwizard_driver.sidwizard").Sidwizard(monitor).wait_for_idle()
            )
            assert monitor.mem_get(address, address + 3) == b"SWM1"
