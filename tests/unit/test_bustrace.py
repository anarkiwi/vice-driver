"""Interchange with the revice RBT1 wire format."""

import struct
import zlib

import numpy as np
import pytest

from vice_driver.bustrace import ACCESS, Trace, write_trace


def test_wire(tmp_path):
    """Compare against independently packed little-endian records."""
    path = tmp_path / "trace"
    rows = np.array([(100, 0xD400, 7, 1, 0x1200), (102, 0x1203, 0xA9, 2, 0x1203)], dtype=ACCESS)
    write_trace(path, 985248, [rows[:1], rows[1:]])
    payload = bytes.fromhex("64000000 00d4 07 01 0012 02000000 0312 a9 02 0312")
    trailer = struct.pack("<4sQI", b"RBTe", 2, zlib.crc32(payload))
    expected = b"RBT1\x01\x00\x0a\x01" + struct.pack("<Q", 985248) + payload + trailer
    assert path.read_bytes() == expected
    trace = Trace(path)
    assert len(trace) == 2 and np.array_equal(next(trace.writes()), rows[:1])
    assert trace.hz == 985248 and np.array_equal(next(iter(trace)), rows)
    for bad in (
        expected[:10],
        b"x" + expected[1:],
        expected[:16] + bytes(20) + trailer,
        expected[:-1],
    ):
        path.write_bytes(bad)
        with pytest.raises(ValueError):
            Trace(path)


def test_blocks(tmp_path):
    """Carry cycle totals across independent read and write boundaries."""
    rows = np.zeros(70000, dtype=ACCESS)
    rows["cycle"] = np.arange(len(rows), dtype=np.uint64) * 100000
    path = tmp_path / "bus"
    write_trace(path, 0, [rows[:0], rows[:20000], rows[20000:]])
    assert np.array_equal(np.concatenate(list(Trace(path))), rows)
    with pytest.raises(FileExistsError):
        write_trace(path, 0, [])
    for invalid in (rows[::-1], rows[-1:], np.zeros(2)):
        with pytest.raises(ValueError):
            write_trace(tmp_path / "invalid", 0, [invalid])
        assert not (tmp_path / "invalid").exists()
