"""Streaming revice RBT1 bus records, including integrity checks and cycle reconstruction."""

from __future__ import annotations

import struct
import zlib
from collections.abc import Iterable, Iterator
from pathlib import Path

import numpy as np

WRITE, FETCH, DUMMY = 1, 2, 4
_HEADER = struct.Struct("<4sHBBQ")
_TRAILER = struct.Struct("<4sQI")
_FIELDS = [("addr", "<u2"), ("value", "u1"), ("flags", "u1"), ("pc", "<u2")]
_PACKED = np.dtype([("delta", "<u4"), *_FIELDS])
ACCESS = np.dtype([("cycle", "<u8"), *_FIELDS])
_BLOCK = 65536


class Trace:
    """A validated, memory-mapped trace. Iteration yields absolute-cycle ACCESS arrays."""

    def __init__(self, path: str | Path):
        self._data = np.memmap(path, mode="r", dtype=np.uint8)
        if len(self._data) < _HEADER.size + _TRAILER.size:
            raise ValueError("truncated RBT1 trace")
        magic, version, size, flags, self.hz = _HEADER.unpack_from(self._data)
        if (magic, version, size, flags) != (b"RBT1", 1, _PACKED.itemsize, 1):
            raise ValueError("unsupported RBT1 header")
        end, self.count, crc = _TRAILER.unpack_from(self._data, -_TRAILER.size)
        raw = self._data[_HEADER.size : -_TRAILER.size]
        if end != b"RBTe" or len(raw) != self.count * size or zlib.crc32(raw) != crc:
            raise ValueError("invalid RBT1 trailer, record count or CRC")
        self._records = raw.view(_PACKED)

    def __len__(self) -> int:
        return self.count

    def writes(self) -> Iterator[np.ndarray]:
        """Yield writes in bus order, excluding dummy accesses."""
        for rows in self:
            mask = (rows["flags"] & (WRITE | DUMMY)) == WRITE
            if mask.any():
                yield rows[mask]

    def __iter__(self) -> Iterator[np.ndarray]:
        cycle = 0
        for offset in range(0, self.count, _BLOCK):
            chunk = self._records[offset : offset + _BLOCK]
            result = np.empty(len(chunk), dtype=ACCESS)
            for field, _ in _FIELDS:
                result[field] = chunk[field]
            np.cumsum(chunk["delta"], dtype=np.uint64, out=result["cycle"])
            result["cycle"] += cycle
            cycle = int(result["cycle"][-1])
            yield result


def write_trace(path: str | Path, hz: int, chunks: Iterable[np.ndarray]) -> None:
    """Create an RBT1 trace from ordered ACCESS arrays. Reject lossy cycle deltas."""
    count = crc = cycle = 0
    with Path(path).open("xb") as out:
        try:
            out.write(_HEADER.pack(b"RBT1", 1, _PACKED.itemsize, 1, hz))
            for chunk in chunks:
                if chunk.ndim != 1 or chunk.dtype != ACCESS:
                    raise ValueError("expected a vector of ACCESS records")
                if chunk.size == 0:
                    continue
                clocks = chunk["cycle"]
                delta = np.diff(clocks, prepend=np.uint64(cycle))
                if (
                    np.any(clocks[1:] < clocks[:-1])
                    or clocks[0] < cycle
                    or delta.max() > 0xFFFFFFFF
                ):
                    raise ValueError("RBT1 needs monotonic cycles with 32-bit deltas")
                cycle = int(clocks[-1])
                packed = np.empty(len(chunk), dtype=_PACKED)
                packed["delta"] = delta
                for field, _ in _FIELDS:
                    packed[field] = chunk[field]
                out.write(packed)
                crc = zlib.crc32(packed, crc)
                count += len(chunk)
            out.write(_TRAILER.pack(b"RBTe", count, crc))
        except BaseException:
            Path(path).unlink(missing_ok=True)
            raise
