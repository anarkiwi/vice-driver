"""Binary-monitor wire protocol for asid-vice.

Implements the request/response framing documented in the asid-vice README and
the keymatrix/screenscrape opcode extensions (0x74-0x77). All multi-byte
fields are little-endian. STX = 0x02, API version = 0x02.

Public surface is the BinMon class. Every call() routes through one socket
and matches responses by request_id, so unsolicited STOPPED/RESUMED/JAM
events that arrive between requests are silently consumed and surfaced
via the on_event callback.
"""

from __future__ import annotations

import contextlib
import logging
import socket
import struct
import threading
import time
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

from .clock import Clock

log = logging.getLogger(__name__)

STX = 0x02
API_VERSION = 0x02
REQ_HEADER_LEN = 11
RESP_HEADER_LEN = 12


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

# RESOURCE_SET value types.
RESOURCE_STRING = 0x00
RESOURCE_INT = 0x01


def _counted(text: str | bytes) -> bytes:
    """``text`` (ASCII if a str) prefixed with its u8 length."""
    raw = text.encode("ascii") if isinstance(text, str) else bytes(text)
    return bytes([len(raw)]) + raw


def _path_field(path: str, empty_ok: bool) -> bytes:
    """A u8-length-prefixed ASCII path of at most 255 bytes, empty only if ``empty_ok``."""
    raw = path.encode("ascii")
    if len(raw) > 255:
        raise BinmonError(
            "path too long (255 bytes max)" if empty_ok else "path must be 1..255 bytes"
        )
    if not raw and not empty_ok:
        raise BinmonError("path must be 1..255 bytes")
    return _counted(raw)


class BinmonError(RuntimeError):
    """Raised when the emulator returns a non-zero error code or framing breaks."""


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


class BinMon:
    """Synchronous binmon client. One TCP socket per instance.

    Drains the initial STOPPED notification on connect and resumes the CPU
    by sending EXIT once. After that, every call() matches its response by
    request_id, so any unsolicited STOPPED/RESUMED/JAM that arrives between
    calls is consumed and (optionally) reported via on_event.
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 6502,
        on_event: Optional[Callable[[BinmonResponse], None]] = None,
        auto_resume: bool = True,
        clock: Clock = time,
    ):
        """auto_resume: if True (default), every call() is followed by an
        EXIT opcode to leave the CPU running. asid-vice halts the CPU for
        every command, so without this the C64 makes no progress between
        polls (the autostart never finishes etc.). Set False if you need
        precise control over when the CPU runs (e.g. raster checkpoints).

        clock: times the waits callers make between commands. Socket
        timeouts and connection retries always use the wall clock."""
        self.host = host
        self.port = port
        self.on_event = on_event
        self.auto_resume = auto_resume
        self.clock = clock
        self._sock: Optional[socket.socket] = None
        self._req_id = 0
        self._lock = threading.Lock()
        self._bank_map: Optional[dict[str, int]] = None

    # ---- lifecycle -----------------------------------------------------

    def connect(self, timeout: float = 5.0, attempts: int = 50, retry_delay: float = 0.2) -> None:
        """Open the socket. Retries on connection failure AND on early
        close-by-peer — docker-proxy accepts on the host port before the
        container's x64sc has bound inside, so the first few connects can
        complete-then-immediately-close."""
        last_err: Exception | None = None
        for _ in range(attempts):
            s: Optional[socket.socket] = None
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(timeout)
                s.connect((self.host, self.port))
                self._sock = s
                self._drain_unsolicited(0.3)
                return
            except (OSError, BinmonError) as e:
                last_err = e
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass
                self._sock = None
                time.sleep(retry_delay)
        raise BinmonError(f"could not connect to binmon at {self.host}:{self.port}: {last_err}")

    @property
    def connected(self) -> bool:
        """Whether the socket is open."""
        return self._sock is not None

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None

    def __enter__(self) -> "BinMon":
        self.connect()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- low-level framing ---------------------------------------------

    def _next_req(self) -> int:
        self._req_id = (self._req_id + 1) & 0xFFFFFFFF
        if self._req_id == 0:
            self._req_id = 1
        return self._req_id

    def _send(self, opcode: int, body: bytes, req_id: int) -> None:
        assert self._sock is not None
        header = struct.pack("<BBII B", STX, API_VERSION, len(body), req_id, opcode)
        # struct format above produces 11 bytes (B+B+I+I+B); the space in the
        # format string is ignored by struct.
        self._sock.sendall(header + body)

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        buf = bytearray()
        while len(buf) < n:
            chunk = self._sock.recv(n - len(buf))
            if not chunk:
                raise BinmonError("socket closed by emulator")
            buf.extend(chunk)
        return bytes(buf)

    def _read_response(self) -> BinmonResponse:
        head = self._recv_exact(RESP_HEADER_LEN)
        stx, ver, body_len, opcode, err, req_id = struct.unpack("<BBIBBI", head)
        if stx != STX or ver != API_VERSION:
            raise BinmonError(f"bad framing: stx={stx:#x} ver={ver:#x}")
        body = self._recv_exact(body_len) if body_len else b""
        return BinmonResponse(opcode=opcode, err=err, req_id=req_id, body=body)

    def _drain_unsolicited(self, max_wait: float) -> None:
        assert self._sock is not None
        deadline = time.monotonic() + max_wait
        old_to = self._sock.gettimeout()
        try:
            while time.monotonic() < deadline:
                self._sock.settimeout(max(0.05, deadline - time.monotonic()))
                try:
                    resp = self._read_response()
                except socket.timeout:
                    return
                if self.on_event is not None and resp.req_id == 0xFFFFFFFF:
                    try:
                        self.on_event(resp)
                    except Exception:  # noqa: BLE001
                        log.exception("on_event raised")
        finally:
            self._sock.settimeout(old_to)

    # ---- public call interface -----------------------------------------

    def call(
        self,
        opcode: int,
        body: bytes = b"",
        require_ok: bool = True,
        timeout: float = 5.0,
    ) -> BinmonResponse:
        return self._call_inner(opcode, body, require_ok, timeout, auto_resume=self.auto_resume)

    def call_keep_halted(
        self,
        opcode: int,
        body: bytes = b"",
        require_ok: bool = True,
        timeout: float = 5.0,
    ) -> BinmonResponse:
        """Like call() but never sends a follow-up EXIT, regardless of
        auto_resume. Use for the initial post-connect handshake or for
        scripted breakpoint sequences."""
        return self._call_inner(opcode, body, require_ok, timeout, auto_resume=False)

    def halted(self):
        """Context manager: temporarily disable auto-resume so subsequent
        mem_set / registers_set calls leave the CPU halted between them.

        Required when scripting a multi-step inject-and-run flow, e.g.

            bm.run_until_pc(LOOP_TOP)        # CPU halts here
            with bm.halted():
                bm.mem_set(0x0E44, b"\\x30")  # would otherwise resume CPU
                bm.registers_set({0: 0x30})
                bm.run_until_pc(LOOP_TOP)    # explicit resume + wait

        Without this, every mem_set call sends an EXIT after the operation,
        so the CPU runs for a few microseconds between each setup step
        (long enough for an IRQ to fire and for the keyboard scanner to
        rewrite $0E44 back to $FF, breaking the injection)."""
        from contextlib import contextmanager

        @contextmanager
        def _hold():
            saved = self.auto_resume
            self.auto_resume = False
            try:
                yield
            finally:
                self.auto_resume = saved

        return _hold()

    def _call_inner(
        self,
        opcode: int,
        body: bytes,
        require_ok: bool,
        timeout: float,
        auto_resume: bool,
    ) -> BinmonResponse:
        with self._lock:
            assert self._sock is not None, "call connect() first"
            req_id = self._next_req()
            old_to = self._sock.gettimeout()
            self._sock.settimeout(timeout)
            try:
                self._send(opcode, body, req_id)
                deadline = time.monotonic() + timeout
                while True:
                    if time.monotonic() > deadline:
                        raise BinmonError(f"timeout waiting for response to opcode {opcode:#x}")
                    resp = self._read_response()
                    if resp.req_id == req_id:
                        if require_ok and resp.err != ERR_OK:
                            raise BinmonError(f"opcode {opcode:#x} returned err {resp.err:#x}")
                        # Send EXIT (CPU resume) after each command unless this
                        # call was itself EXIT (avoid infinite recursion) or the
                        # caller asked to stay halted.
                        if auto_resume and opcode != OPCODE.EXIT:
                            exit_req = self._next_req()
                            self._send(OPCODE.EXIT, b"", exit_req)
                            # Drain the EXIT response (and any RESUMED event).
                            ex_deadline = time.monotonic() + timeout
                            while time.monotonic() < ex_deadline:
                                ex = self._read_response()
                                if ex.req_id == exit_req:
                                    break
                                if self.on_event is not None and ex.req_id == 0xFFFFFFFF:
                                    try:
                                        self.on_event(ex)
                                    except Exception:  # noqa: BLE001
                                        log.exception("on_event raised")
                        return resp
                    if self.on_event is not None and resp.req_id == 0xFFFFFFFF:
                        try:
                            self.on_event(resp)
                        except Exception:  # noqa: BLE001
                            log.exception("on_event raised")
            finally:
                self._sock.settimeout(old_to)

    # ---- wrappers ------------------------------------------------------

    def exit(self) -> None:
        """Resume the CPU (ack the initial STOPPED that binmon connect emits)."""
        self.call(OPCODE.EXIT)

    def reset(self, mode: int = 0) -> None:
        """0=soft reset, 1=hard reset; 8/9/10/11 = drive resets."""
        self.call(OPCODE.RESET, bytes([mode]), require_ok=False)

    def ping(self) -> None:
        self.call(OPCODE.PING)

    def mem_get(
        self,
        start: int,
        end: int,
        side_effects: bool = False,
        memspace: int = 0,
        bank: int | str = 0,
    ) -> bytes:
        """Read [start, end] (inclusive) and return the raw bytes.

        bank is a bank number or a name (e.g. "ram") resolved via
        banks_available(). Length is taken from the request, since the
        response's u16 length field wraps at 65536.
        """
        if start > end:
            raise BinmonError(f"mem_get: start ({start:#x}) > end ({end:#x})")
        banknum = self._resolve_bank(bank)
        expected = end - start + 1
        body = struct.pack("<BHHBH", int(side_effects), start, end, memspace, banknum)
        resp = self.call(OPCODE.MEM_GET, body)
        if len(resp.body) < 2:
            raise BinmonError("mem_get short response")
        data = resp.body[2:]
        if len(data) != expected:
            raise BinmonError(f"mem_get: expected {expected} bytes, server sent {len(data)}")
        return data

    def mem_set(
        self,
        start: int,
        data: bytes,
        side_effects: bool = False,
        memspace: int = 0,
        bank: int | str = 0,
    ) -> None:
        """Write data into memory at [start, start+len(data)).

        bank is a bank number or a name (e.g. "ram") resolved via
        banks_available()."""
        if not data:
            return
        banknum = self._resolve_bank(bank)
        end = start + len(data) - 1
        body = struct.pack("<BHHBH", int(side_effects), start, end, memspace, banknum) + bytes(data)
        self.call(OPCODE.MEM_SET, body)

    def banks_available(self) -> dict[str, int]:
        """Return the C64 named banks as {name: banknum} (opcode 0x82).

        e.g. {"default": 0, "cpu": 0, "ram": 1, "rom": 2, "io": 3, "cart": 4}.
        Values may be used directly, or the names as bank= in mem_get/mem_set.
        """
        resp = self.call(OPCODE.BANKS_AVAILABLE)
        return self._parse_banks_available(resp.body)

    @staticmethod
    def _parse_banks_available(body: bytes) -> dict[str, int]:
        """Decode a BANKS_AVAILABLE body: u16 count then, per bank, u8 size,
        u16 number, u8 name length, and the name."""
        if len(body) < 2:
            raise BinmonError("banks_available short response")
        n = struct.unpack_from("<H", body, 0)[0]
        out: dict[str, int] = {}
        p = 2
        for _ in range(n):
            if p + 1 > len(body):
                raise BinmonError("banks_available short response")
            item_size = body[p]
            if p + 1 + item_size > len(body):
                raise BinmonError("banks_available short response")
            banknum = struct.unpack_from("<H", body, p + 1)[0]
            name_len = body[p + 3]
            name = body[p + 4 : p + 4 + name_len].decode("latin-1")
            out[name] = banknum
            p += 1 + item_size
        return out

    def _resolve_bank(self, bank: int | str) -> int:
        """Return bank as a number; if it is a name, look it up via
        banks_available() (cached on the instance)."""
        if isinstance(bank, int):
            return bank
        if self._bank_map is None:
            self._bank_map = self.banks_available()
        if bank not in self._bank_map:
            available = ", ".join(sorted(self._bank_map))
            raise BinmonError(f"unknown bank {bank!r}; available: {available}")
        return self._bank_map[bank]

    # ---- CPU registers (REGISTERS_GET 0x31 / REGISTERS_SET 0x32) ------
    #
    # VICE register IDs (monitor.h): 0=A, 1=X, 2=Y, 3=PC, 4=SP, 5=FLAGS.
    # Each register entry in the protocol is `size(u8) id(u8) value(u16 LE)`;
    # size is the byte count of (id + value) — always 3 for these regs.

    def registers_get(self, memspace: int = 0) -> dict[int, int]:
        """Return all registers as {id: value}."""
        resp = self.call(OPCODE.REGISTERS_GET, struct.pack("<B", memspace))
        if len(resp.body) < 2:
            raise BinmonError("registers_get short response")
        n = struct.unpack("<H", resp.body[:2])[0]
        out: dict[int, int] = {}
        p = 2
        for _ in range(n):
            sz = resp.body[p]
            rid = resp.body[p + 1]
            val = struct.unpack("<H", resp.body[p + 2 : p + 4])[0]
            out[rid] = val
            p += 1 + sz
        return out

    def registers_set(self, regs: dict[int, int], memspace: int = 0) -> None:
        """Set named registers. regs: {id: value}."""
        items = list(regs.items())
        body = struct.pack("<BH", memspace, len(items))
        for rid, val in items:
            body += struct.pack("<BBH", 3, rid, val & 0xFFFF)
        self.call(OPCODE.REGISTERS_SET, body)

    # ---- registers by name, keyboard, info, quit ----------------------

    def registers_available(self, memspace: int = MEMSPACE_MAIN) -> dict[str, int]:
        """REGISTERS_AVAILABLE (0x83): ``{name: register id}`` of a memspace's CPU.

        Body per register: u8 size, u8 id, u8 bits, u8 name length, name. Several
        names may share an id (e.g. the flags)."""
        resp = self.call(OPCODE.REGISTERS_AVAILABLE, struct.pack("<B", memspace & 0xFF))
        return self._parse_registers_available(resp.body)

    @staticmethod
    def _parse_registers_available(body: bytes) -> dict[str, int]:
        if len(body) < 2:
            raise BinmonError("registers_available short response")
        (n,) = struct.unpack_from("<H", body)
        out: dict[str, int] = {}
        p = 2
        for _ in range(n):
            if p + 4 > len(body) or p + 1 + body[p] > len(body):
                raise BinmonError("registers_available short response")
            name_len = body[p + 3]
            out[body[p + 4 : p + 4 + name_len].decode("latin-1")] = body[p + 1]
            p += 1 + body[p]
        return out

    def keyboard_feed(self, text: str | bytes) -> None:
        """KEYBOARD_FEED (0x72): put PETSCII text into the KERNAL keyboard buffer."""
        raw = text.encode("latin-1") if isinstance(text, str) else bytes(text)
        if len(raw) > 255:
            raise BinmonError("keyboard_feed text too long (255 bytes max)")
        self.call(OPCODE.KEYBOARD_FEED, bytes([len(raw)]) + raw)

    def vice_info(self) -> tuple[int, ...]:
        """VICE_INFO (0x85): the emulator version, e.g. ``(3, 10, 0, 0)``."""
        body = self.call(OPCODE.VICE_INFO).body
        if not body or len(body) < 1 + body[0]:
            raise BinmonError("vice_info short response")
        return tuple(body[1 : 1 + body[0]])

    def quit(self) -> None:
        """QUIT (0xBB): exit the emulator, which writes attached images back. The
        emulator may close the connection before answering; that is not an error."""
        with contextlib.suppress(OSError, BinmonError):
            self.call_keep_halted(OPCODE.QUIT, require_ok=False)

    # ---- single-shot execution helpers --------------------------------

    def advance_instructions(self, count: int = 1, step_over_subroutines: bool = False) -> None:
        """ADVANCE_INSTRUCTIONS (0x71). Steps the CPU by `count` instructions
        while keeping it halted (no auto-resume)."""
        body = struct.pack("<BH", int(step_over_subroutines), count)
        self._call_inner(
            OPCODE.ADVANCE_INSTRUCTIONS,
            body,
            require_ok=True,
            timeout=5.0,
            auto_resume=False,
        )

    def condition_set(self, checknum: int, expr: str | bytes) -> None:
        """Attach a VICE monitor condition to checkpoint `checknum` (CONDITION_SET
        $22). The checkpoint then only stops/reports when `expr` evaluates true --
        `expr` uses the same grammar as the text monitor's `condition` command
        (registers by name, numbers as `$hh`/`0xhh`, memory as `@(addr)`), e.g.
        ``@(0x09c0) == 0x90``. This is what lets a resume stop at EXACTLY a target
        memory value instead of at every checkpoint hit."""
        body = struct.pack("<I", checknum & 0xFFFFFFFF) + _counted(expr)
        self.call(OPCODE.CONDITION_SET, body)

    def _checkpoint_for(self, target: int, timeout: float) -> "Checkpoint":
        """A cached, initially-disabled stop_when_hit checkpoint at ``target``."""
        cache = getattr(self, "_cp_cache", None)
        if cache is None:
            cache = self._cp_cache = {}
        cp = cache.get(target)
        if cp is None:
            body = struct.pack(
                "<HHBBBB B",
                target & 0xFFFF,
                target & 0xFFFF,
                1,
                0,
                CHECK_EXEC,
                0,  # stop_when_hit, enabled=0, op, temporary=0
                MEMSPACE_MAIN,
            )
            resp = self._call_inner(
                OPCODE.CHECKPOINT_SET,
                body,
                require_ok=True,
                timeout=timeout,
                auto_resume=False,
            )
            cp = cache[target] = self._parse_checkpoint_info(resp.body)
        return cp

    def _toggle_checkpoint(self, checknum: int, enabled: bool, timeout: float) -> None:
        self._call_inner(
            OPCODE.CHECKPOINT_TOGGLE,
            struct.pack("<IB", checknum, 1 if enabled else 0),
            require_ok=False,
            timeout=timeout,
            auto_resume=False,
        )

    def _resume_wait(
        self, checknum: int, timeout: float, any_stop: bool = False
    ) -> tuple[bool, bool, bool]:
        """Resume the CPU and read events until checkpoint ``checknum``'s hit and the
        STOPPED that follows it. With ``any_stop``, a STOPPED or JAM without that hit
        ends the wait too. Returns ``(stopped, hit, exit_acked)``; ``stopped`` is
        False when ``timeout`` passed first, the CPU then still running."""
        stopped, hits, ack = self._resume_hits({checknum}, timeout, any_stop)
        return stopped, bool(hits), ack

    def _resume_hits(
        self, wanted: set[int], timeout: float, any_stop: bool
    ) -> tuple[bool, set[int], bool]:
        with self._lock:
            assert self._sock is not None, "call connect() first"
            old_to = self._sock.gettimeout()
            exit_req = self._next_req()
            exit_acked = False
            hits = set()
            try:
                self._send(OPCODE.EXIT, b"", exit_req)
                deadline = time.monotonic() + timeout
                while (left := deadline - time.monotonic()) > 0:
                    self._sock.settimeout(left)
                    resp = self._read_response()
                    if resp.req_id == exit_req:
                        exit_acked = True
                    elif resp.req_id != EVENT_REQ_ID:
                        continue
                    elif resp.opcode == CHECKPOINT_INFO:
                        if len(resp.body) >= 5 and resp.body[4]:
                            number = struct.unpack_from("<I", resp.body)[0]
                            if number in wanted:
                                hits.add(number)
                    elif resp.opcode == OPCODE.STOPPED and (hits or any_stop):
                        return True, hits, exit_acked
                    elif resp.opcode == OPCODE.JAM and any_stop:
                        return True, set(), exit_acked
            except socket.timeout:
                pass
            finally:
                self._sock.settimeout(old_to)
            return False, hits, exit_acked

    def wait_for_checkpoints(self, checknums: Iterable[int], timeout: float = 5.0) -> set[int]:
        """Resume to the first stop and return all requested checkpoint hits there."""
        wanted = set(checknums)
        if not wanted:
            raise ValueError("at least one checkpoint required")
        stopped, hits, _ = self._resume_hits(wanted, timeout, any_stop=True)
        if not stopped:
            raise BinmonError(f"wait_for_checkpoints({sorted(wanted)}) timed out")
        if not hits:
            raise BinmonError(f"checkpoints {sorted(wanted)} not hit: stopped elsewhere")
        return hits

    def wait_for_checkpoint(self, checknum: int, timeout: float = 5.0) -> None:
        """Resume the CPU and wait for an ALREADY-INSTALLED stop_when_hit checkpoint.

        Unlike run_until_pc this installs nothing: CHECKPOINT_SET delivered to a
        RUNNING machine is only serviced at the next vsync poll
        (monitor_check_binary, once per emulated frame), so a per-call install lands
        on a host-timed frame boundary and can miss the frame it was meant to catch.
        Reusing one checkpoint removes that lottery.
        """
        stopped, hit, _ = self._resume_wait(checknum, timeout)
        if not stopped:
            raise BinmonError(f"wait_for_checkpoint(#{checknum}) timed out (hit={hit})")

    def run_until(self, target: int, memspace: int = MEMSPACE_MAIN, timeout: float = 5.0) -> bool:
        """Resume until the CPU of ``memspace`` executes ``target``; True when its
        checkpoint stopped the emulator there.

        Installs a stop-on-hit exec checkpoint while halted, resumes, and waits
        for the first stop. False on any other stop (another checkpoint, a JAM) or
        when ``timeout`` passes, in which case the emulator is stopped with a PING.
        The emulator is left halted and the checkpoint deleted either way.

        A drive CPU stopped at ``target`` lags the main CPU; the next command runs
        the drives on to the main CPU's clock, so only a loop at ``target`` holds a
        drive there."""
        body = struct.pack(
            "<HHBBBBB", target & 0xFFFF, target & 0xFFFF, 1, 1, CHECK_EXEC, 0, memspace & 0xFF
        )
        resp = self._call_inner(
            OPCODE.CHECKPOINT_SET, body, require_ok=True, timeout=timeout, auto_resume=False
        )
        cp = self._parse_checkpoint_info(resp.body)
        try:
            stopped, hit, _ = self._resume_wait(cp.checknum, timeout, any_stop=True)
            if not stopped:
                self.call_keep_halted(OPCODE.PING, timeout=timeout)
            return stopped and hit
        finally:
            with contextlib.suppress(BinmonError):
                self.call_keep_halted(
                    OPCODE.CHECKPOINT_DELETE, struct.pack("<I", cp.checknum), require_ok=False
                )

    def run_until_pc(self, target: int, timeout: float = 5.0, condition: str | None = None) -> None:
        """Resume CPU until execution reaches `target`. Implementation: set a
        stop-on-hit checkpoint at target, EXIT, wait for the unsolicited
        CHECKPOINT_INFO with hit=True, then delete the checkpoint.

        Use after registers_set(PC=...) to "run one routine to completion".
        Caller is responsible for arranging that PC will actually reach
        target (typically: push fake return address, set PC to routine,
        target = the dummy return-to-self instruction).

        With `condition` (a VICE condition expression), the checkpoint stops
        ONLY when the condition holds at `target` -- so the CPU runs through
        every intermediate hit at full speed and halts exactly when the
        condition is met (e.g. an angle register reaching its target notch).
        The caller must guarantee the condition will eventually hold, else this
        raises BinmonError on timeout.

        Always installs the checkpoint without auto-resuming, so behaviour
        is identical whether or not the caller is inside `bm.halted()`.

        Fast-path: if the CPU is already halted at `target`, return
        immediately without installing a checkpoint or resuming."""
        # Fast-path: PC already at target (e.g. caller's previous
        # run_until_pc() left us here). Avoids installing a checkpoint
        # and waiting on an event that will never fire because CPU never
        # leaves target. Skipped when a condition is set: being AT target
        # does not imply the condition holds, so we must install and watch.
        if condition is not None:
            return self._run_until_pc_cond(target, condition, timeout)
        try:
            regs_now = self._call_inner(
                OPCODE.REGISTERS_GET,
                struct.pack("<B", MEMSPACE_MAIN),
                require_ok=True,
                timeout=timeout,
                auto_resume=False,
            )
            # Parse PC out of the response (same shape as registers_get).
            if len(regs_now.body) >= 2:
                n = struct.unpack("<H", regs_now.body[:2])[0]
                p = 2
                for _ in range(n):
                    sz = regs_now.body[p]
                    rid = regs_now.body[p + 1]
                    val = struct.unpack("<H", regs_now.body[p + 2 : p + 4])[0]
                    if rid == 3 and val == target:
                        return
                    p += 1 + sz
        except BinmonError:
            pass

        # Reuse one checkpoint per target, toggled while the CPU is HALTED.
        # CHECKPOINT_SET delivered to a RUNNING machine is only serviced at the next
        # vsync poll (monitor_check_binary), so a per-call install lands on a
        # host-timed frame boundary and can miss the frame it was meant to catch.
        cp = self._checkpoint_for(target, timeout)
        self._toggle_checkpoint(cp.checknum, True, timeout)
        try:
            stopped, hit, exit_acked = self._resume_wait(cp.checknum, timeout)
            if not stopped:
                raise BinmonError(
                    f"run_until_pc(${target:04X}) timed out (exit_acked={exit_acked}, hit={hit})"
                )
        finally:
            # Disable rather than delete: the checkpoint is cached for reuse, and a
            # live stop-on-hit would otherwise pre-empt every later wait.
            try:
                self._toggle_checkpoint(cp.checknum, False, 2.0)
            except BinmonError:
                pass

    def _run_until_pc_cond(self, target: int, condition: str, timeout: float) -> None:
        """run_until_pc with a VICE condition: install a NON-temporary stop-on-hit
        checkpoint at `target`, attach `condition`, resume, and halt only when the
        condition holds (the CPU runs through every condition-false hit at full
        speed). Non-temporary because a condition-false hit must NOT retire the
        checkpoint; the finally block deletes it."""
        body = struct.pack(
            "<HHBBBB B",
            target & 0xFFFF,
            target & 0xFFFF,
            1,
            1,
            CHECK_EXEC,
            0,  # stop_when_hit, enabled, op, temporary=0 (condition-gated)
            MEMSPACE_MAIN,
        )
        resp = self._call_inner(
            OPCODE.CHECKPOINT_SET,
            body,
            require_ok=True,
            timeout=timeout,
            auto_resume=False,
        )
        cp = self._parse_checkpoint_info(resp.body)
        expr = condition.encode("ascii") if isinstance(condition, str) else condition
        cond_body = struct.pack("<IB", cp.checknum & 0xFFFFFFFF, len(expr)) + expr
        self._call_inner(
            OPCODE.CONDITION_SET,
            cond_body,
            require_ok=True,
            timeout=timeout,
            auto_resume=False,
        )
        try:
            stopped, hit, exit_acked = self._resume_wait(cp.checknum, timeout)
            if not stopped:
                raise BinmonError(
                    f"run_until_pc(${target:04X} if {condition!r}) timed out "
                    f"(exit_acked={exit_acked}, hit={hit})"
                )
        finally:
            try:
                self._call_inner(
                    OPCODE.CHECKPOINT_DELETE,
                    struct.pack("<I", cp.checknum),
                    require_ok=False,
                    timeout=2.0,
                    auto_resume=False,
                )
            except BinmonError:
                pass

    def autostart(self, path: bytes | str, run_after: bool = True, file_index: int = 0) -> None:
        """Autostart a disk/PRG image at runtime. path may be PETSCII bytes
        or a UTF-8 str (will be encoded to ASCII)."""
        body = struct.pack("<BH", int(run_after), file_index) + _counted(path)
        self.call(OPCODE.AUTOSTART, body)

    # ---- resources -----------------------------------------------------

    def resource_set_string(self, name: str, value: str) -> None:
        """RESOURCE_SET (0x44) for a string-typed resource. Used to attach
        and detach disk images at runtime by setting Drive8Image, etc."""
        self._resource_set(name, RESOURCE_STRING, value.encode("ascii"))

    def resource_set_int(self, name: str, value: int) -> None:
        """RESOURCE_SET (0x44) for an int-typed resource."""
        self._resource_set(name, RESOURCE_INT, struct.pack("<I", value & 0xFFFFFFFF))

    def _resource_set(self, name: str, kind: int, value: bytes) -> None:
        """RESOURCE_SET body: u8 type, then the name and the value, each u8-length prefixed."""
        self.call(OPCODE.RESOURCE_SET, bytes([kind]) + _counted(name) + _counted(value))

    # ---- DRIVE_ATTACH (asid-vice 0x78) --------------------------------
    #
    # Stock VICE binmon has no clean attach/detach primitive — the disk
    # image isn't bound to a resource, so RESOURCE_SET cannot reach it,
    # and the RESOURCE_SET handler also rejects zero-length values. The
    # asid-vice fork adds opcode 0x78 specifically for this. See the
    # 'DRIVE_ATTACH' section of the asid-vice README.

    def attach_drive(self, path: str, unit: int = 8, drive: int = 0) -> None:
        """Attach a host-side disk image to (unit, drive). VICE detaches
        any previously-attached image first, which closes open files and
        flushes the BAM back to host disk — so a same-path call is also
        the canonical way to flush after a guest-side save."""
        self.call(OPCODE.DRIVE_ATTACH, bytes([unit, drive]) + _path_field(path, empty_ok=True))

    def detach_drive(self, unit: int = 8, drive: int = 0) -> None:
        """Detach whatever image is currently on (unit, drive)."""
        body = bytes([unit, drive, 0])
        self.call(OPCODE.DRIVE_ATTACH, body)

    def flush_drive(self, path: str, unit: int = 8, drive: int = 0) -> None:
        """Force a flush of drive (unit, drive)'s in-memory state to the
        host-side .d64 file at `path`. Implementation: re-attach the
        same path. VICE's attach code detaches the existing image first,
        which closes any open files and writes the BAM/dirent state
        back to disk before the same image is re-opened.

        Also a useful hook for an external observer wanting a consistent
        snapshot of the disk: between the implicit detach and the
        re-attach no writer owns the file, so a `shutil.copy()` taken
        in that window is guaranteed safe."""
        self.attach_drive(path, unit=unit, drive=drive)

    def save_snapshot(self, path: str, timeout: float = 30.0) -> None:
        """Save machine state without ROMs or disks at an emulator-side path."""
        self.call(OPCODE.DUMP, bytes(2) + _counted(path.encode()), timeout=timeout)

    def load_snapshot(self, path: str, timeout: float = 30.0) -> int | None:
        """Restore a snapshot and return the PC if supplied by the emulator."""
        body = self.call(OPCODE.UNDUMP, _counted(path.encode()), timeout=timeout).body
        return struct.unpack_from("<H", body)[0] if len(body) >= 2 else None

    # ---- video recording (asid-vice 0x79) ------------------------------
    #
    # Drives VICE's native screenshot/movie recorder via the in-tree ZMBV
    # gfxoutput driver: lossless ZMBV video inside an AVI container. Depends
    # only on zlib (already linked), so no external ffmpeg binary is needed.
    #
    # Body layout (see monitor_binary_process_video_record):
    #     u8  action     0 = stop (finalize/close file), 1 = start
    #     u8  path_len   (start only) length of path, 1..255
    #     u8  path[]     (start only) ASCII host-side path, NOT NUL-terminated
    #
    # NOTE: recording forces warp mode OFF for the duration (VICE skips
    # encoding while warping), and video_stop() restores the prior warp
    # state. So a warp-booted harness should: pause/settle, video_record(),
    # let the emulator run in real time for the desired clip length, then
    # video_stop() — which re-enables warp.

    def video_record(self, path: str) -> None:
        """Start recording the emulated screen to `path` (an AVI file, host
        side / inside the container). Turns warp mode off so frames are
        actually encoded; call video_stop() to finalize the file and
        restore the previous warp state. Path should end in .avi."""
        self.call(OPCODE.VIDEO_RECORD, bytes([1]) + _path_field(path, empty_ok=False))

    def video_record_rendered(self, path: str, height: int = 720) -> None:
        """Record the filtered display to an emulator-side MP4 file."""
        body = struct.pack("<BH", 2, height) + _path_field(path, empty_ok=False)
        self.call(OPCODE.VIDEO_RECORD, body)

    def video_pause(self) -> None:
        """Suspend rendered frame capture."""
        self.call(OPCODE.VIDEO_RECORD, bytes([3]))

    def video_resume(self) -> None:
        """Resume rendered frame capture."""
        self.call(OPCODE.VIDEO_RECORD, bytes([4]))

    def video_stop(self) -> None:
        """Stop recording: flush and close the AVI file and restore the warp
        state that was active before video_record() was called."""
        self.call(OPCODE.VIDEO_RECORD, bytes([0]))

    # ---- keymatrix (asid-vice) -----------------------------------------

    def keymatrix_set(self, keys: Iterable[tuple[int, int, int]]) -> None:
        """Sticky bit-set. keys = [(row, col, value), ...] (value 0/1).
        row may be a negative custom-key sentinel (e.g. -3 for RESTORE)."""
        keys = list(keys)
        body = bytes([len(keys)]) + b"".join(struct.pack("<bbB", r, c, v) for r, c, v in keys)
        self.call(OPCODE.KEYMATRIX_SET, body)

    def keymatrix_release_all(self) -> None:
        """Hard clear of the entire matrix (passes count=0)."""
        # The text command 'keymatrix release' with no args clears all bits;
        # the binmon equivalent is KEYMATRIX_SET with count=0 which the
        # server interprets as "no changes" — so we set every bit explicitly.
        keys = [(r, c, 0) for r in range(8) for c in range(8)]
        self.keymatrix_set(keys)

    def keymatrix_tap(
        self,
        keys: Iterable[tuple[int, int]],
        mode: int = TAP_MODE_OBSERVED,
        frames: int = 60,
    ) -> None:
        """Tap a chord. Returns immediately — call keymatrix_get() to read result."""
        keys = list(keys)
        body = struct.pack("<BHB", mode, frames, len(keys)) + b"".join(
            struct.pack("<bb", r, c) for r, c in keys
        )
        self.call(OPCODE.KEYMATRIX_TAP, body)

    def keymatrix_get(self) -> TapResult:
        resp = self.call(OPCODE.KEYMATRIX_GET)
        if len(resp.body) < 24:
            raise BinmonError(f"keymatrix_get short response ({len(resp.body)} bytes)")
        b = resp.body
        return TapResult(
            keyarr=b[0:8],
            custom=b[8],
            cia1_reads_total=struct.unpack("<I", b[12:16])[0],
            cia1_reads_sampling=struct.unpack("<I", b[16:20])[0],
            release_reason=b[20],
            n_keys=b[21],
            frames_until_timeout=struct.unpack("<H", b[22:24])[0],
        )

    def screen_get(self) -> bytes:
        """Return the raw 4072-byte SCREEN_GET response body."""
        resp = self.call(OPCODE.SCREEN_GET)
        return resp.body

    def display_get(self, use_vic: bool = True) -> bytes:
        """Return the raw DISPLAY_GET response body: VICE's rendered framebuffer.

        Unlike screen_get (text-mode screen codes), this is the full
        indexed bitmap VICE actually draws — border, sprites, raster
        effects, any video mode. Parse with
        ``vice_driver.display.parse_display_response`` and combine with
        palette_get() for a true-colour grab. ``use_vic`` selects the
        VIC-II (vs VDC) on machines that have both; ignored on the C64."""
        resp = self.call(OPCODE.DISPLAY_GET, bytes([1 if use_vic else 0, 0x00]))
        return resp.body

    def palette_get(self, use_vic: bool = True) -> bytes:
        """Return the raw PALETTE_GET response body: the active VICE palette.

        Parse with ``vice_driver.display.parse_palette_response``."""
        resp = self.call(OPCODE.PALETTE_GET, bytes([1 if use_vic else 0]))
        return resp.body

    # ---- checkpoints (CHECKPOINT_*, opcodes 0x11..0x15) ----------------

    @staticmethod
    def _parse_checkpoint_info(body: bytes) -> Checkpoint:
        if len(body) < 23:
            raise BinmonError(f"checkpoint info short response ({len(body)} bytes)")
        (
            checknum,
            hit,
            start,
            end,
            stop,
            enabled,
            op,
            temp,
            hit_count,
            ignore_count,
            has_cond,
            memspace,
        ) = struct.unpack("<I B HH BBBB II BB", body[:23])
        return Checkpoint(
            checknum=checknum,
            hit=bool(hit),
            start=start,
            end=end,
            stop_when_hit=bool(stop),
            enabled=bool(enabled),
            op=op,
            temporary=bool(temp),
            hit_count=hit_count,
            ignore_count=ignore_count,
            has_condition=bool(has_cond),
            memspace=memspace,
        )

    def checkpoint_set(
        self,
        start: int,
        end: int | None = None,
        op: int = CHECK_EXEC,
        stop_when_hit: bool = False,
        enabled: bool = True,
        temporary: bool = False,
        memspace: int = MEMSPACE_MAIN,
        silent: bool = False,
    ) -> Checkpoint:
        """Add a checkpoint over [start, end] (inclusive). Defaults to a
        non-stopping exec-only watchpoint suitable for live PC tracing.

        stop_when_hit=False keeps the CPU running through the hit. The
        hit is reported as an unsolicited CHECKPOINT_INFO event with
        req_id=0xFFFFFFFF and hit=True; route on_event to capture them.

        silent=True (asid-vice extension) suppresses the per-hit
        CHECKPOINT_INFO event AND VICE-side trace-print/disassemble
        work. hit_count still increments and is readable via
        checkpoint_list, so this is the right mode for byte-granular
        polled coverage where the harness only needs the cumulative
        hit set and does not want to drain ~10^7 events/s during warp
        playback. The silent byte is sent only when set, so stock VICE
        sees the standard 9-byte body."""
        if end is None:
            end = start
        body = struct.pack(
            "<HHBBBBB",
            start & 0xFFFF,
            end & 0xFFFF,
            int(stop_when_hit),
            int(enabled),
            op & 0xFF,
            int(temporary),
            memspace & 0xFF,
        )
        if silent:
            body += b"\x01"
        resp = self.call(OPCODE.CHECKPOINT_SET, body)
        return self._parse_checkpoint_info(resp.body)

    def checkpoint_get(self, checknum: int) -> Checkpoint:
        resp = self.call(OPCODE.CHECKPOINT_GET, struct.pack("<I", checknum))
        return self._parse_checkpoint_info(resp.body)

    def checkpoint_delete(self, checknum: int) -> None:
        self.call(OPCODE.CHECKPOINT_DELETE, struct.pack("<I", checknum))

    def checkpoint_toggle(self, checknum: int, enabled: bool) -> None:
        self.call(OPCODE.CHECKPOINT_TOGGLE, struct.pack("<IB", checknum, int(enabled)))

    def checkpoint_list(self) -> list[Checkpoint]:
        """Issue CHECKPOINT_LIST. The server replies with one
        CHECKPOINT_INFO per existing checkpoint and ONE final
        CHECKPOINT_LIST response. We collect the infos that share our
        request_id, then accept the LIST as the terminator."""
        with self._lock:
            assert self._sock is not None, "call connect() first"
            req_id = self._next_req()
            self._send(OPCODE.CHECKPOINT_LIST, b"", req_id)
            checkpoints: list[Checkpoint] = []
            old_to = self._sock.gettimeout()
            self._sock.settimeout(5.0)
            try:
                while True:
                    resp = self._read_response()
                    if resp.req_id != req_id:
                        if self.on_event is not None and resp.req_id == 0xFFFFFFFF:
                            try:
                                self.on_event(resp)
                            except Exception:  # noqa: BLE001
                                log.exception("on_event raised")
                        continue
                    if resp.opcode == 0x11:  # CHECKPOINT_INFO
                        checkpoints.append(self._parse_checkpoint_info(resp.body))
                        continue
                    if resp.opcode == 0x14:  # CHECKPOINT_LIST terminator
                        if self.auto_resume:
                            exit_req = self._next_req()
                            self._send(OPCODE.EXIT, b"", exit_req)
                            while True:
                                ex = self._read_response()
                                if ex.req_id == exit_req:
                                    break
                        return checkpoints
                    raise BinmonError(f"unexpected opcode {resp.opcode:#x} in checkpoint_list")
            finally:
                self._sock.settimeout(old_to)

    # ---- cpuhistory (CPUHISTORY_GET, opcode 0x86) ----------------------

    def cpuhistory_raw(self, count: int = 256, memspace: int = MEMSPACE_MAIN) -> bytes:
        """The raw CPUHISTORY_GET response body for the last ``count``
        (1..HISTORY_MAX) instructions of ``memspace``; decode it with
        cpuhistory_get's layout or ``vice_driver.history.parse_history``."""
        if count < 1 or count > HISTORY_MAX:
            raise BinmonError(f"cpuhistory count out of range: {count}")
        body = struct.pack("<BI", memspace & 0xFF, count)
        resp = self.call(OPCODE.CPUHISTORY_GET, body, timeout=10.0)
        if len(resp.body) < 4:
            raise BinmonError("cpuhistory short response")
        return resp.body

    def cpuhistory_get(
        self, count: int = 256, memspace: int = MEMSPACE_MAIN
    ) -> list[CpuHistoryRecord]:
        """Return the last `count` instructions executed in `memspace`.

        Body layout per monitor_binary_process_cpuhistory():
          [0]    memspace (u8)
          [1..4] count (u32 LE — server truncates to u16)

        Response body:
          [0..3] N records (u32 LE)
          then N * (1 byte item_size + item_size payload):
            payload[0..1]   register_block_count (u16 LE)
            payload[2..]    each register: 1 byte item_size, 1 byte id,
                            2 bytes LE value
            (after register block) 8 bytes cycle (u64 LE), 1 byte
            instruction_length (=4), then op, p1, p2, 0xff placeholder.
        """
        body = self.cpuhistory_raw(count, memspace)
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
