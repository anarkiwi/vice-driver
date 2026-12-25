"""Constants, errors and records of the VICE binary monitor protocol."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Iterable

from .keys import lookup


class OPCODE:
    """Binmon opcode constants. Values verified against
    src/monitor/monitor_binary.c in asid-vice."""

    # Standard binmon
    MEM_GET = 0x01
    MEM_SET = 0x02
    CHECKPOINT_GET = 0x11
    CHECKPOINT_SET = 0x12
    CHECKPOINT_DELETE = 0x13
    CHECKPOINT_LIST = 0x14
    CHECKPOINT_TOGGLE = 0x15
    CONDITION_SET = 0x22
    REGISTERS_GET = 0x31
    REGISTERS_SET = 0x32
    DUMP = 0x41
    UNDUMP = 0x42
    RESOURCE_GET = 0x51
    RESOURCE_SET = 0x52
    ADVANCE_INSTRUCTIONS = 0x71
    KEYBOARD_FEED = 0x72  # ASCII into KERNAL buffer (does not touch matrix)
    EXECUTE_UNTIL_RETURN = 0x73
    PING = 0x81
    BANKS_AVAILABLE = 0x82
    REGISTERS_AVAILABLE = 0x83
    DISPLAY_GET = 0x84
    VICE_INFO = 0x85
    CPUHISTORY_GET = 0x86
    PALETTE_GET = 0x91
    JOYPORT_SET = 0xA2
    USERPORT_SET = 0xB2
    EXIT = 0xAA
    QUIT = 0xBB
    RESET = 0xCC
    AUTOSTART = 0xDD

    # asid-vice extensions (see asid-vice README)
    KEYMATRIX_SET = 0x74
    KEYMATRIX_TAP = 0x75
    KEYMATRIX_GET = 0x76
    SCREEN_GET = 0x77
    DRIVE_ATTACH = 0x78
    VIDEO_RECORD = 0x79

    # Unsolicited events
    JAM = 0x61
    STOPPED = 0x62
    RESUMED = 0x63


# Tap modes for KEYMATRIX_TAP body:
TAP_MODE_OBSERVED = 0  # release on first observed CIA1 read of the injected bit
TAP_MODE_FIXED = 1  # hold for fixed N frames

# release_reason values from KEYMATRIX_GET body:
RELEASE_NONE = 0
RELEASE_OBSERVED = 1
RELEASE_TIMEOUT = 2
RELEASE_MANUAL = 3

# Checkpoint operation flags (montypes.h MEMORY_OP).
CHECK_LOAD = 0x01
CHECK_STORE = 0x02
CHECK_EXEC = 0x04

# Memspace selectors used by checkpoint_set / cpuhistory_get / mem_get.
# Verified against monitor_binary.c get_requested_memspace().
MEMSPACE_MAIN = 0  # e_comp_space (C64 main CPU)
MEMSPACE_DRIVE8 = 1
MEMSPACE_DRIVE9 = 2
MEMSPACE_DRIVE10 = 3
MEMSPACE_DRIVE11 = 4

# CPUHISTORY_GET returns at most this many instructions.
HISTORY_MAX = 0xFFFF

EVENT_REQ_ID = 0xFFFFFFFF
CHECKPOINT_INFO = 0x11

ERR_OK = 0x00

# Bound of one command's round trip, in wall-clock seconds.
DEFAULT_TIMEOUT = 5.0

# Cycles of the longest 6510 instruction, the undocumented read-modify-writes included.
LONGEST_INSTRUCTION = 8

# VICE monitor.h ids of the 6502 registers, for when REGISTERS_AVAILABLE is not asked.
REGISTER_IDS = {"A": 0, "X": 1, "Y": 2, "PC": 3, "SP": 4, "FL": 5}

MatrixKey = str | tuple[int, int]

# VICE drive.h: drive cycles before an attached disk is visible to the head.
DRIVE_ATTACH_DELAY = 1_800_000

# RESOURCE_SET value types.
RESOURCE_STRING = 0x00
RESOURCE_INT = 0x01


class BinmonError(RuntimeError):
    """Raised when the emulator returns a non-zero error code or framing breaks."""


class BinmonTimeout(BinmonError, TimeoutError):
    """The emulator did not answer, or a run did not stop, within its timeout."""


def matrix_keys(keys: Iterable[MatrixKey]) -> list[tuple[int, int]]:
    """Matrix positions of ``keys``: ``vice_driver.keys`` names or ``(row, col)``."""
    return [lookup(key) if isinstance(key, str) else (key[0], key[1]) for key in keys]


@dataclass
class BinmonResponse:
    opcode: int
    err: int
    req_id: int
    body: bytes


@dataclass
class Checkpoint:
    """Decoded CHECKPOINT_INFO (response 0x11) body — 23 bytes.

    Layout per monitor_binary_response_checkpoint_info():
      [0..3]   checknum (u32 LE) — opaque ID assigned by VICE
      [4]      hit flag (1 if this info is being delivered as a hit
               event, 0 if from a get/set/list reply)
      [5..6]   start_addr (u16 LE)
      [7..8]   end_addr (u16 LE), inclusive
      [9]      stop when hit
      [10]     enabled
      [11]     op bitmask (CHECK_LOAD|CHECK_STORE|CHECK_EXEC)
      [12]     temporary
      [13..16] hit_count (u32 LE)
      [17..20] ignore_count (u32 LE)
      [21]     has_condition
      [22]     memspace
    """

    checknum: int
    hit: bool
    start: int
    end: int
    stop_when_hit: bool
    enabled: bool
    op: int
    temporary: bool
    hit_count: int
    ignore_count: int
    has_condition: bool
    memspace: int


@dataclass
class CpuHistoryRecord:
    """One entry from CPUHISTORY_GET. Registers come back as a sparse
    dict keyed by VICE register id; well-known IDs are exposed as
    properties for ergonomic access. Only A/X/Y/SP/FLAGS/PC are
    populated by the cpuhistory path; rasterline/cycle slots are
    placeholders (0xFFFF) per monitor_binary_process_cpuhistory()."""

    cycle: int
    op: int  # opcode byte at PC
    p1: int  # operand byte 1
    p2: int  # operand byte 2
    registers: dict[int, int]

    # IDs are stable across VICE versions; values mirror monitor.h
    # e_A=0, e_X=1, e_Y=2, e_PC=3, e_SP=4, e_FLAGS=5, e_Rasterline=8, e_Cycle=9.
    @property
    def a(self) -> int:
        return self.registers.get(0, 0) & 0xFF

    @property
    def x(self) -> int:
        return self.registers.get(1, 0) & 0xFF

    @property
    def y(self) -> int:
        return self.registers.get(2, 0) & 0xFF

    @property
    def pc(self) -> int:
        return self.registers.get(3, 0) & 0xFFFF

    @property
    def sp(self) -> int:
        return self.registers.get(4, 0) & 0xFF

    @property
    def flags(self) -> int:
        return self.registers.get(5, 0) & 0xFF


@dataclass
class TapResult:
    keyarr: bytes  # 8 bytes — live matrix
    custom: int  # bitmap: bit0=RESTORE1, bit1=RESTORE2, bit2=CAPS, bit3=4080
    cia1_reads_total: int
    cia1_reads_sampling: int
    release_reason: int  # RELEASE_*
    n_keys: int
    frames_until_timeout: int


def parse_cpuhistory(body: bytes) -> list[CpuHistoryRecord]:
    """The records of a CPUHISTORY_GET response body, oldest first.

    Layout per monitor_binary_process_cpuhistory():
      [0..3] N records (u32 LE)
      then N * (1 byte item_size + item_size payload):
        payload[0..1]   register_block_count (u16 LE)
        payload[2..]    each register: 1 byte item_size, 1 byte id,
                        2 bytes LE value
        (after register block) 8 bytes cycle (u64 LE), 1 byte
        instruction_length (=4), then op, p1, p2, 0xff placeholder.
    """
    n = struct.unpack("<I", body[:4])[0]
    out: list[CpuHistoryRecord] = []
    cur = 4
    for _ in range(n):
        if cur >= len(body):
            raise BinmonError("cpuhistory truncated mid-record")
        item_size = body[cur]
        cur += 1
        payload = body[cur : cur + item_size]
        if len(payload) < item_size:
            raise BinmonError("cpuhistory payload short")
        cur += item_size

        # Register block.
        reg_count = struct.unpack("<H", payload[:2])[0]
        p = 2
        registers: dict[int, int] = {}
        for _r in range(reg_count):
            if p + 4 > len(payload):
                raise BinmonError("cpuhistory register block short")
            rsz = payload[p]
            rid = payload[p + 1]
            rval = struct.unpack("<H", payload[p + 2 : p + 4])[0]
            registers[rid] = rval
            p += 1 + rsz  # rsz already includes id+value
        # cycle (u64 LE)
        if p + 8 > len(payload):
            raise BinmonError("cpuhistory cycle field short")
        cycle = struct.unpack("<Q", payload[p : p + 8])[0]
        p += 8
        # instruction_length + bytes
        if p + 1 > len(payload):
            raise BinmonError("cpuhistory inst_len missing")
        inst_len = payload[p]
        p += 1
        if p + inst_len > len(payload):
            raise BinmonError("cpuhistory inst bytes short")
        op_b = payload[p] if inst_len > 0 else 0
        p1 = payload[p + 1] if inst_len > 1 else 0
        p2 = payload[p + 2] if inst_len > 2 else 0
        # payload[p+3] = 0xff placeholder (third operand for non-6502)
        out.append(
            CpuHistoryRecord(
                cycle=cycle,
                op=op_b,
                p1=p1,
                p2=p2,
                registers=registers,
            )
        )
    return out
