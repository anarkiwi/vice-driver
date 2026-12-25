"""A scripted binary-monitor peer: a socket that answers BinMon's requests.

It models memory, registers, checkpoints, a CPU clock and a key tap, and sends
the events an emulator does around stops and resumes. ``runs`` holds what each
resume does; a resume with no run left never stops.
"""

from __future__ import annotations

import struct
from collections import deque
from collections.abc import Callable

from vice_driver.binmon import (
    API_VERSION,
    EVENT_REQ_ID,
    OPCODE,
    RELEASE_NONE,
    STX,
    BinMon,
)

from .test_binmon_opcodes import FakeSocket

CHECKPOINT_INFO = 0x11
ERR_FAILURE = 0x8F
REGISTER_NAMES = {"A": 0, "X": 1, "Y": 2, "PC": 3, "SP": 4, "FL": 5}


def frame(req_id: int, opcode: int, body: bytes = b"", err: int = 0) -> bytes:
    """One response or event frame."""
    return struct.pack("<BBIBBI", STX, API_VERSION, len(body), opcode, err, req_id) + body


def history_body(cycles: list[int], pc: int = 0) -> bytes:
    """A CPUHISTORY_GET body of one PC register and a clock per instruction."""
    record = struct.pack("<HBBH", 1, 3, 3, pc)
    tail = bytes([4, 0xEA, 0, 0, 0xFF])
    items = [record + struct.pack("<Q", cycle) + tail for cycle in cycles]
    return struct.pack("<I", len(items)) + b"".join(bytes([len(i)]) + i for i in items)


class FakeMonitor(FakeSocket):  # pylint: disable=too-many-instance-attributes
    """The emulator end of a BinMon connection."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[tuple[int, bytes]] = []
        self.memory = bytearray(0x10000)
        self.registers = {name: 0 for name in REGISTER_NAMES.values()}
        self.points: dict[int, list] = {}
        self.conditions: dict[int, bytes] = {}
        self.accepts: Callable[[bytes], bool] = lambda _condition: True
        self.cycles: list[int] = [0]
        self.cost = 2
        self.running = False
        self.runs: deque[Callable[[], object]] = deque()
        self.step_end: Callable[[], object] = self.stop
        self.tap_results: deque[int] = deque([RELEASE_NONE])
        self.taps: list[bytes] = []
        self.matrix: list[tuple[int, int, int]] = []
        self.screens: deque[bytes] = deque()
        self._pending = bytearray()

    def sendall(self, data: bytes) -> None:
        """Answer every whole request in ``data``."""
        self._pending += data
        while len(self._pending) >= 11:
            _, _, size, req_id, opcode = struct.unpack_from("<BBIIB", self._pending)
            if len(self._pending) < 11 + size:
                break
            body = bytes(self._pending[11 : 11 + size])
            del self._pending[: 11 + size]
            self.requests.append((opcode, body))
            self._answer(req_id, opcode, body)

    def event(self, opcode: int, body: bytes = b"") -> None:
        """Queue an unsolicited event."""
        self.recv_queue += frame(EVENT_REQ_ID, opcode, body)

    def stop(self, *hits: int, jam: bool = False) -> None:
        """End the run at checkpoints ``hits``, or at a JAM."""
        for number in hits:
            self.points[number][8] += 1
            self.event(CHECKPOINT_INFO, self._info(number, hit=True))
        self.running = False
        self.event(OPCODE.JAM if jam else OPCODE.STOPPED, b"\0\0")

    def store(self, addr: int, value: int) -> bool:
        """The CPU stores ``value``; whether an enabled store checkpoint stopped it.

        A checkpoint with a condition stops only where the condition names the value."""
        self.memory[addr] = value
        wanted = f"${addr:04x}) == ${value:02x}".encode()
        hits = [
            number
            for number, point in self.points.items()
            if point[0] <= addr <= point[1]
            and point[3]
            and point[4] & 2
            and self.conditions.get(number, wanted).endswith(wanted)
        ]
        if hits:
            self.stop(*hits)
        return bool(hits)

    def count(self, addr: int, values: range) -> None:
        """Store ``values`` to ``addr`` in turn, up to the first stop."""
        any(self.store(addr, value) for value in values)

    def execute(self, count: int) -> None:
        """Run ``count`` instructions of ``cost`` cycles each."""
        for _ in range(count):
            self.cycles.append(self.cycles[-1] + self.cost if self.cycles else 0)

    def _info(self, number: int, hit: bool = False) -> bytes:
        start, end, stop, enabled, op, temporary, space, _, hits = self.points[number]
        conditioned = number in self.conditions
        return struct.pack(
            "<I?HH??B?II?B", number, hit, start, end, stop, enabled, op, temporary, hits, 0,
            conditioned, space,
        )  # fmt: skip

    def _resume(self) -> None:
        self.running = True
        self.event(OPCODE.RESUMED, b"\0\0")
        if self.runs:
            self.runs.popleft()()

    def _checkpoint(self, opcode: int, body: bytes) -> tuple[int, bytes, int]:
        """Answer a command on one existing checkpoint: (response opcode, body, error)."""
        (number,) = struct.unpack_from("<I", body)
        if number not in self.points:
            return opcode, b"", 1
        if opcode == OPCODE.CHECKPOINT_GET:
            return CHECKPOINT_INFO, self._info(number), 0
        if opcode == OPCODE.CHECKPOINT_DELETE:
            del self.points[number]
            self.conditions.pop(number, None)
        elif opcode == OPCODE.CHECKPOINT_TOGGLE:
            self.points[number][3] = bool(body[4])
        elif self.accepts(body[5:]):
            self.conditions[number] = body[5:]
        else:
            return opcode, b"", ERR_FAILURE
        return opcode, b"", 0

    def _answer(  # pylint: disable=too-many-branches,too-many-statements
        self, req_id: int, opcode: int, body: bytes
    ) -> None:
        if self.running:
            self.running = False
            self.event(OPCODE.STOPPED, b"\0\0")
        reply, err = b"", 0
        if opcode == OPCODE.MEM_GET:
            start, end = struct.unpack_from("<HH", body, 1)
            reply = struct.pack("<H", (end - start + 1) & 0xFFFF) + self.memory[start : end + 1]
        elif opcode == OPCODE.MEM_SET:
            start, end = struct.unpack_from("<HH", body, 1)
            self.memory[start : end + 1] = body[8:]
        elif opcode == OPCODE.REGISTERS_GET:
            reply = struct.pack("<H", len(self.registers)) + b"".join(
                struct.pack("<BBH", 3, number, value) for number, value in self.registers.items()
            )
        elif opcode == OPCODE.REGISTERS_SET:
            for _, number, value in struct.iter_unpack("<BBH", body[3:]):
                self.registers[number] = value
        elif opcode == OPCODE.REGISTERS_AVAILABLE:
            reply = struct.pack("<H", len(REGISTER_NAMES)) + b"".join(
                bytes([3 + len(name), number, 16, len(name)]) + name.encode()
                for name, number in REGISTER_NAMES.items()
            )
        elif opcode == OPCODE.CHECKPOINT_SET:
            number = max(self.points, default=0) + 1
            self.points[number] = [*struct.unpack("<HH??B?B", body[:9]), len(body) > 9, 0]
            reply, opcode = self._info(number), CHECKPOINT_INFO
        elif opcode == OPCODE.CHECKPOINT_LIST:
            for number in self.points:
                self.recv_queue += frame(req_id, CHECKPOINT_INFO, self._info(number))
            reply = struct.pack("<I", len(self.points))
        elif opcode in (0x11, 0x13, 0x15, 0x22):
            opcode, reply, err = self._checkpoint(opcode, body)
        elif opcode == OPCODE.CPUHISTORY_GET:
            (count,) = struct.unpack_from("<I", body, 1)
            reply = history_body(self.cycles[-count:], self.registers[3])
        elif opcode == OPCODE.KEYMATRIX_SET:
            self.matrix += struct.iter_unpack("<bbB", body[1:])
        elif opcode == OPCODE.KEYMATRIX_TAP:
            self.taps.append(body)
        elif opcode == OPCODE.KEYMATRIX_GET:
            reason = (
                self.tap_results.popleft() if len(self.tap_results) > 1 else self.tap_results[0]
            )
            reply = struct.pack("<8sB3xIIBBH", bytes(8), 0, 0, 0, reason, 1, 0)
        elif opcode == OPCODE.SCREEN_GET:
            reply = self.screens.popleft() if len(self.screens) > 1 else self.screens[0]
        self.recv_queue += frame(req_id, opcode, reply, err)
        if err:
            return
        if opcode == OPCODE.ADVANCE_INSTRUCTIONS:
            (count,) = struct.unpack_from("<H", body, 1)
            self.runs.appendleft(lambda: (self.execute(count), self.step_end()))
        if opcode in (OPCODE.EXIT, OPCODE.ADVANCE_INSTRUCTIONS):
            self._resume()

    def opcodes(self) -> list[int]:
        """The opcode of every request so far."""
        return [opcode for opcode, _ in self.requests]


def connected(**options) -> tuple[BinMon, FakeMonitor]:
    """A BinMon on a FakeMonitor, keeping the CPU stopped unless ``auto_resume`` is given."""
    peer = FakeMonitor()
    client = BinMon.from_socket(peer, **({"auto_resume": False} | options))  # type: ignore[arg-type]
    return client, peer
