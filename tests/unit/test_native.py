"""Native monitor transport and tracker-facing commands."""

from __future__ import annotations

from pathlib import Path

import pytest

from vice_driver import Vice, native_monitor, parse_screen_response
from vice_driver.binmon import RELEASE_OBSERVED, BinmonError

vm = pytest.importorskip("vagrant_moses.machine")


def test_native_keyboard_screen_and_lifetime() -> None:
    machine = vm.Machine(backend="native")
    with native_monitor(machine, history=2, auto_resume=False) as mon:
        mon.mem_set(
            0x1000, bytes.fromhex("78 a9 ff 8d 02 dc a9 f9 8d 00 dc ad 01 dc 85 40 4c 10 10")
        )
        mon.registers_set({3: 0x1000})
        mon.keymatrix_tap([(1, 2)])
        mon.run_until_pc(0x1010)
        tap = mon.keymatrix_get()
        assert tap.release_reason == RELEASE_OBSERVED
        assert tap.cia1_reads_sampling == 1 and tap.keyarr == bytes(8)
        assert parse_screen_response(mon.screen_get()).cols == 40
        assert [row.pc for row in mon.cpuhistory_get()] == [0x100B, 0x100E]
    assert machine.ram[0x40] == 0xFB
    assert not mon.connected


def test_native_disk_binding(tmp_path: Path) -> None:
    media = pytest.importorskip("vagrant_moses.media")
    machine = vm.Machine(backend="native")
    machine.attach_drive(8, rom=bytes(16384))
    file = tmp_path / "test.d64"
    data = media.format("d64", "TEST", "01")
    file.write_bytes(data)
    with Vice({8: (None, str(file))}, backend="native", native_machine=machine) as v:
        v.mon.mem_set(0x500, b"B", memspace=1)
        v.mon.flush_drive(str(file))
        assert v.mon.mem_get(0x500, 0x500, memspace=1) == b"B"
        v.mon.detach_drive()
    assert file.read_bytes() == data
    with pytest.raises(BinmonError):
        Vice({8: (None, str(tmp_path / "missing.d64"))}, backend="native", native_machine=machine)


def test_native_configuration() -> None:
    with pytest.raises(ValueError, match="backend"):
        Vice(backend="unknown")
    with pytest.raises(ValueError, match="C64"):
        Vice(backend="native", machine="x128")
    with pytest.raises(ValueError, match="history"):
        Vice(backend="native", history_lines=-1)
    with pytest.raises(ValueError, match="unit"):
        Vice({7: (None, None)}, backend="native")
    with pytest.raises(ValueError, match="drive"):
        Vice({8: ("unsupported", None)}, backend="native")
