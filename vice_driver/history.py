"""CPU history as a numpy structured array, and the memory accesses in it.

Needs numpy: ``pip install 'vice-driver[numpy]'``. :meth:`BinMon.cpuhistory_raw`
fetches the body :func:`parse_history` decodes; ``cpuhistory_get`` needs no numpy.
"""

from __future__ import annotations

import struct
from typing import TYPE_CHECKING, Mapping

try:
    import numpy as np
except ImportError as exc:
    raise ImportError("vice_driver.history needs numpy: pip install 'vice-driver[numpy]'") from exc

from .binmon import HISTORY_MAX, MEMSPACE_MAIN, BinmonError

if TYPE_CHECKING:
    from .binmon import BinMon

__all__ = [
    "ABSOLUTE",
    "HISTORY_DTYPE",
    "HISTORY_FIELDS",
    "HISTORY_MAX",
    "LOADS",
    "REGISTER_IDS",
    "STORES",
    "accesses",
    "cpuhistory_array",
    "operands",
    "parse_history",
]

HISTORY_DTYPE = np.dtype(
    [
        ("clock", np.uint64),
        ("pc", np.uint16),
        ("a", np.uint8),
        ("x", np.uint8),
        ("y", np.uint8),
        ("sp", np.uint8),
        ("fl", np.uint8),
        ("op", np.uint8, 3),
    ]
)

# VICE register names (REGISTERS_AVAILABLE) of each HISTORY_DTYPE register field.
HISTORY_FIELDS = {"PC": "pc", "A": "a", "X": "x", "Y": "y", "SP": "sp", "FL": "fl"}

# The 6502 register ids of VICE's monitor.h, for when no names are given.
REGISTER_IDS = {"A": 0, "X": 1, "Y": 2, "PC": 3, "SP": 4, "FL": 5}

# Absolute-addressed loads and stores of each register (abs, abs,X, abs,Y).
LOADS = {"a": (0xAD, 0xBD, 0xB9), "x": (0xAE, 0xBE), "y": (0xAC, 0xBC)}
STORES = {"a": (0x8D, 0x9D, 0x99), "x": (0x8E,), "y": (0x8C,)}


def _absolute_opcodes() -> np.ndarray:
    """Opcodes with a two-byte address operand (absolute, absolute X or Y)."""
    table = np.zeros(256, bool)
    low = np.arange(256) & 0x1F
    table[np.isin(low, (0x0C, 0x0D, 0x0E, 0x19, 0x1D, 0x1E))] = True
    table[[0x20, 0xBC, 0xBE]] = True
    table[[0x0C, 0x1C, 0x3C, 0x5C, 0x7C, 0xDC, 0xFC, 0x9C, 0x9E]] = False
    return table


ABSOLUTE = _absolute_opcodes()


def parse_history(body: bytes, names: Mapping[str, int] | None = None) -> np.ndarray:
    """A CPUHISTORY_GET response body as HISTORY_DTYPE rows, oldest first.

    ``names`` is ``{register name: id}`` (default REGISTER_IDS). Registers are those
    at each instruction's start, so a load shows in the next row. Every record must
    share one size and register layout, else BinmonError."""
    if len(body) < 4:
        raise BinmonError("cpuhistory short response")
    (count,) = struct.unpack_from("<I", body)
    out = np.zeros(count, HISTORY_DTYPE)
    if not count:
        return out
    if len(body) < 5:
        raise BinmonError("cpuhistory truncated mid-record")
    size = body[4] + 1
    if len(body) < 4 + count * size:
        raise BinmonError("cpuhistory truncated mid-record")
    rows = np.frombuffer(body, np.uint8, count * size, 4).reshape(count, size)
    if np.any(rows[:, 0] != size - 1):
        raise BinmonError("cpuhistory records differ in size")
    names = REGISTER_IDS if names is None else names
    fields = {names[n]: f for n, f in HISTORY_FIELDS.items() if n in names}
    at = 3
    for _ in range(int(rows[0, 1]) | int(rows[0, 2]) << 8):
        field = fields.get(int(rows[0, at + 1]))
        if field is not None:
            out[field] = rows[:, at + 2].astype(np.uint16) | rows[:, at + 3].astype(np.uint16) << 8
        at += int(rows[0, at]) + 1
    if at + 9 > size:
        raise BinmonError("cpuhistory cycle field short")
    out["clock"] = rows[:, at : at + 8].copy().view("<u8").ravel()
    n = min(int(rows[0, at + 8]), 3, size - at - 9)
    out["op"][:, :n] = rows[:, at + 9 : at + 9 + n]
    return out


def cpuhistory_array(
    bm: BinMon,
    count: int = HISTORY_MAX,
    memspace: int = MEMSPACE_MAIN,
    names: Mapping[str, int] | None = None,
) -> np.ndarray:
    """The last ``count`` instructions of a memspace's CPU as HISTORY_DTYPE rows."""
    return parse_history(bm.cpuhistory_raw(min(count, HISTORY_MAX), memspace), names)


def operands(history: np.ndarray) -> np.ndarray:
    """The address operand of each row, -1 where the opcode has none."""
    op = history["op"].astype(np.int64)
    return np.where(ABSOLUTE[op[:, 0]], op[:, 1] | op[:, 2] << 8, -1)


def accesses(history: np.ndarray, lo: int, hi: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Rows touching [lo, hi] as ``(row, address, value)``.

    The value is the one loaded (the next row's register) or stored, -1 for any
    other access (bit, inc, jmp ...). The last row is left out: its load is unknown."""
    addr = operands(history)
    at = np.flatnonzero((addr >= lo) & (addr <= hi))
    at = at[at + 1 < len(history)]
    op = history["op"][at, 0]
    value = np.full(len(at), -1, np.int64)
    for reg, codes in LOADS.items():
        hit = np.isin(op, codes)
        value[hit] = history[reg][at + 1][hit]
    for reg, codes in STORES.items():
        hit = np.isin(op, codes)
        value[hit] = history[reg][at][hit]
    return at, addr[at], value
