"""Unit tests for vice_driver.history: the numpy CPUHISTORY_GET decode and accesses."""

from __future__ import annotations

import importlib
import struct
import sys

import numpy as np
import pytest

from vice_driver import history
from vice_driver.binmon import OPCODE, BinMon, BinmonError
from vice_driver.history import (
    HISTORY_DTYPE,
    accesses,
    cpuhistory_array,
    operands,
    parse_history,
)

from .test_binmon_opcodes import FakeSocket, _resp_bytes

A, X, Y, PC, SP, FL, LIN, CYC = 0, 1, 2, 3, 4, 5, 53, 54


def _record(regs: dict[int, int], clock: int, inst: bytes) -> bytes:
    """One CPUHISTORY_GET record as VICE sends it: size, registers, clock, instruction."""
    payload = struct.pack("<H", len(regs))
    payload += b"".join(struct.pack("<BBH", 3, rid, val) for rid, val in regs.items())
    payload += struct.pack("<Q", clock) + bytes([len(inst)]) + inst
    return bytes([len(payload)]) + payload


def _body(records: list[bytes]) -> bytes:
    return struct.pack("<I", len(records)) + b"".join(records)


def _regs(pc: int, a: int = 0, x: int = 0, y: int = 0, sp: int = 0xFF, fl: int = 0x20):
    return {A: a, X: x, Y: y, SP: sp, FL: fl, PC: pc, LIN: 0xFFFF, CYC: 0xFFFF}


# lda $c100 / sta $c101 / inc $c100 / ldx $c100,y / jmp $c000, then the loop top again
PROGRAM = [
    (_regs(0xC000, a=0x01, x=0x02, y=0x00), 1000, bytes([0xAD, 0x00, 0xC1, 0xFF])),
    (_regs(0xC003, a=0x42, x=0x02, y=0x00), 1004, bytes([0x8D, 0x01, 0xC1, 0xFF])),
    (_regs(0xC006, a=0x42, x=0x02, y=0x00), 1008, bytes([0xEE, 0x00, 0xC1, 0xFF])),
    (_regs(0xC009, a=0x42, x=0x02, y=0x00), 1014, bytes([0xBE, 0x00, 0xC1, 0xFF])),
    (_regs(0xC00C, a=0x42, x=0x43, y=0x00), 1018, bytes([0x4C, 0x00, 0xC0, 0xFF])),
    (_regs(0xC000, a=0x42, x=0x43, y=0x00), 1021, bytes([0xAD, 0x00, 0xC1, 0xFF])),
]


def _program_body() -> bytes:
    return _body([_record(r, c, i) for r, c, i in PROGRAM])


def test_parse_history_decodes_every_field() -> None:
    h = parse_history(_program_body())
    assert h.dtype == HISTORY_DTYPE
    assert h["pc"].tolist() == [0xC000, 0xC003, 0xC006, 0xC009, 0xC00C, 0xC000]
    assert h["clock"].tolist() == [1000, 1004, 1008, 1014, 1018, 1021]
    assert h["a"].tolist() == [0x01, 0x42, 0x42, 0x42, 0x42, 0x42]
    assert h["x"].tolist() == [2, 2, 2, 2, 0x43, 0x43]
    assert h["sp"].tolist() == [0xFF] * 6
    assert h["fl"].tolist() == [0x20] * 6
    assert h["op"][1].tolist() == [0x8D, 0x01, 0xC1]


def test_parse_history_agrees_with_list_decode() -> None:
    body = _program_body()
    bm = BinMon(auto_resume=False)
    s = FakeSocket()
    bm._sock = s  # type: ignore[assignment]
    s.recv_queue.extend(_resp_bytes(1, OPCODE.CPUHISTORY_GET, body))
    records = bm.cpuhistory_get(len(PROGRAM))
    h = parse_history(body)
    assert [r.pc for r in records] == h["pc"].tolist()
    assert [r.cycle for r in records] == h["clock"].tolist()
    assert [(r.op, r.p1, r.p2) for r in records] == [tuple(o) for o in h["op"].tolist()]
    assert [r.flags for r in records] == h["fl"].tolist()


def test_parse_history_maps_fields_through_names() -> None:
    names = {"PC": 7, "A": 8, "X": 1, "Y": 2, "SP": 4, "FL": 5, "NV-BDIZC": 5}
    regs = {8: 0x99, 1: 0x11, 2: 0x22, 4: 0xF0, 5: 0x81, 7: 0x1234}
    h = parse_history(_body([_record(regs, 5, bytes([0xEA, 0, 0, 0xFF]))]), names)
    assert (h["pc"][0], h["a"][0], h["fl"][0]) == (0x1234, 0x99, 0x81)


def test_parse_history_empty_and_short_instruction() -> None:
    assert len(parse_history(struct.pack("<I", 0))) == 0
    h = parse_history(_body([_record(_regs(0x1000), 1, bytes([0xEA]))]))
    assert h["op"][0].tolist() == [0xEA, 0, 0]


@pytest.mark.parametrize(
    ("body", "match"),
    [
        (b"\x01\x00", "short response"),
        (struct.pack("<I", 1), "truncated"),
        (_body([_record(_regs(0), 0, b"\xea")])[:-1], "truncated"),
        (
            struct.pack("<I", 2)
            + _record(_regs(0), 0, b"\xea\x00\x00\xff")
            + _record(_regs(0), 0, b"\xea\x00\x00"),
            "truncated|differ",
        ),
        (struct.pack("<I", 1) + bytes([4]) + struct.pack("<HBB", 0, 0, 0), "cycle field"),
    ],
)
def test_parse_history_rejects_malformed_bodies(body: bytes, match: str) -> None:
    with pytest.raises(BinmonError, match=match):
        parse_history(body)


def test_parse_history_rejects_mixed_record_sizes() -> None:
    long = _record(_regs(0), 0, b"\xea\x00\x00\xff")
    body = _body([_record(_regs(0), 0, b"\xea\x00\x00"), long, long])
    with pytest.raises(BinmonError, match="differ"):
        parse_history(body)


def test_cpuhistory_array_requests_memspace_and_count() -> None:
    bm = BinMon(auto_resume=False)
    s = FakeSocket()
    bm._sock = s  # type: ignore[assignment]
    s.recv_queue.extend(_resp_bytes(1, OPCODE.CPUHISTORY_GET, _program_body()))
    h = cpuhistory_array(bm, 1 << 20, memspace=2)
    assert struct.unpack_from("<BI", bytes(s.sent), 11) == (2, 0xFFFF)
    assert len(h) == len(PROGRAM)


def test_operands_only_for_absolute_opcodes() -> None:
    h = np.zeros(4, HISTORY_DTYPE)
    h["op"] = [[0xAD, 0x34, 0x12], [0xA9, 0x34, 0x12], [0x6C, 0xFE, 0xFF], [0x1C, 0, 0x10]]
    assert operands(h).tolist() == [0x1234, -1, 0xFFFE, -1]
    assert history.ABSOLUTE[0x20] and history.ABSOLUTE[0xBC] and not history.ABSOLUTE[0x0C]


def test_accesses_reports_loaded_stored_and_other_values() -> None:
    h = parse_history(_program_body())
    rows, addr, value = accesses(h, 0xC100, 0xC101)
    assert rows.tolist() == [0, 1, 2, 3]
    assert addr.tolist() == [0xC100, 0xC101, 0xC100, 0xC100]
    assert value.tolist() == [0x42, 0x42, -1, 0x43]


def test_accesses_outside_range_and_last_row() -> None:
    h = parse_history(_program_body())
    assert len(accesses(h, 0xD000, 0xDFFF)[0]) == 0
    rows, _, _ = accesses(h, 0xC000, 0xC000)
    assert rows.tolist() == [4]


def test_missing_numpy_raises_a_clear_import_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "numpy", None)
    monkeypatch.delitem(sys.modules, "vice_driver.history")
    with pytest.raises(ImportError, match=r"vice-driver\[numpy\]"):
        importlib.import_module("vice_driver.history")
    monkeypatch.undo()
    importlib.reload(history)
