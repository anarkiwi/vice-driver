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
from collections.abc import Iterator
from typing import Callable, Iterable, Optional

from .clock import Clock
from .monitor import MonitorMixin
from .protocol import (  # noqa: F401  pylint: disable=unused-import
    CHECK_EXEC,
    CHECK_LOAD,
    CHECK_STORE,
    CHECKPOINT_INFO,
    DEFAULT_TIMEOUT,
    DRIVE_ATTACH_DELAY,
    ERR_OK,
    EVENT_REQ_ID,
    HISTORY_MAX,
    LONGEST_INSTRUCTION,
    MEMSPACE_DRIVE8,
    MEMSPACE_DRIVE9,
    MEMSPACE_DRIVE10,
    MEMSPACE_DRIVE11,
    MEMSPACE_MAIN,
    OPCODE,
    REGISTER_IDS,
    RELEASE_MANUAL,
    RELEASE_NONE,
    RELEASE_OBSERVED,
    RELEASE_TIMEOUT,
    RESOURCE_INT,
    RESOURCE_STRING,
    TAP_MODE_FIXED,
    TAP_MODE_OBSERVED,
    BinmonError,
    BinmonResponse,
    BinmonTimeout,
    Checkpoint,
    CpuHistoryRecord,
    MatrixKey,
    TapResult,
    matrix_keys,
    parse_cpuhistory,
)

log = logging.getLogger(__name__)

STX = 0x02
API_VERSION = 0x02
REQ_HEADER_LEN = 11
RESP_HEADER_LEN = 12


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


class BinMon(MonitorMixin):  # pylint: disable=too-many-public-methods,too-many-instance-attributes
    """Synchronous binmon client. One TCP socket per instance.

    ``connect`` pings the emulator, so the monitor is answering when it returns.
    Every command matches its response by request id; the unsolicited
    STOPPED/RESUMED/JAM and checkpoint events read on the way go to ``on_event``.
    """

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        host: str = "127.0.0.1",
        port: int = 6502,
        on_event: Optional[Callable[[BinmonResponse], None]] = None,
        auto_resume: bool = True,
        clock: Clock = time,
    ):
        """With ``auto_resume`` an EXIT follows every command, so the CPU runs between them.

        ``clock`` times the waits callers make between commands. Socket timeouts
        and connection retries always use the wall clock."""
        super().__init__()
        self.host = host
        self.port = port
        self.on_event = on_event
        self.auto_resume = auto_resume
        self.clock = clock
        self._sock: Optional[socket.socket] = None
        self._rx = bytearray()
        self._req_id = 0
        self._lock = threading.Lock()
        self._bank_map: Optional[dict[str, int]] = None

    # ---- lifecycle -----------------------------------------------------

    @classmethod
    def from_socket(
        cls,
        sock: socket.socket,
        on_event: Optional[Callable[[BinmonResponse], None]] = None,
        auto_resume: bool = True,
        clock: Clock = time,
    ) -> "BinMon":
        """A client on an already connected socket, which it owns from here.

        The other arguments are the constructor's; ``port`` is 0. No command is sent."""
        client = cls(port=0, on_event=on_event, auto_resume=auto_resume, clock=clock)
        client._adopt(sock)
        return client

    def _adopt(self, sock: Optional[socket.socket]) -> None:
        """Take ``sock`` as the connection, dropping what was known of the last one."""
        self._sock = sock
        self._rx.clear()
        self._forget()
        self._bank_map = None

    def connect(
        self, timeout: float = DEFAULT_TIMEOUT, attempts: int = 50, retry_delay: float = 0.2
    ) -> None:
        """Open the socket and ping the monitor, retrying until one answers.

        Bounded by ``attempts * retry_delay`` seconds in all and ``timeout`` a try.
        A refused, closed or silent connection is retried. The ping stops the
        CPU, and resumes it if ``auto_resume`` is set."""
        deadline = time.monotonic() + (attempts * retry_delay or timeout)
        last: Exception | None = None
        while (left := deadline - time.monotonic()) > 0:
            try:
                self._adopt(socket.create_connection((self.host, self.port), min(timeout, left)))
                self.call(OPCODE.PING, timeout=min(timeout, left))
                return
            except (OSError, BinmonError) as error:
                last = error
                self.close()
                time.sleep(max(0.0, min(retry_delay, deadline - time.monotonic())))
        raise BinmonError(f"could not connect to binmon at {self.host}:{self.port}: {last}")

    @property
    def connected(self) -> bool:
        """Whether the socket is open."""
        return self._sock is not None

    def close(self) -> None:
        """Close the socket; a no-op when there is none."""
        sock = self._sock
        self._adopt(None)
        if sock is not None:
            sock.close()

    def __enter__(self) -> "BinMon":
        if not self.connected:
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
        assert self._sock is not None, "call connect() first"
        header = struct.pack("<BBIIB", STX, API_VERSION, len(body), req_id, opcode)
        self._sock.sendall(header + body)

    def _fill(self, size: int, deadline: Optional[float]) -> None:
        """Receive until ``size`` bytes are buffered. Bytes read before a timeout
        stay buffered, so a later read resumes the same frame."""
        assert self._sock is not None, "call connect() first"
        while len(self._rx) < size:
            try:
                if deadline is not None:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise socket.timeout("deadline passed")
                    self._sock.settimeout(left)
                chunk = self._sock.recv(max(size - len(self._rx), 65536))
            except socket.timeout as error:
                raise BinmonTimeout("no response from the emulator") from error
            if not chunk:
                raise BinmonError("socket closed by emulator")
            self._rx += chunk

    def _recv_exact(self, n: int, deadline: Optional[float] = None) -> bytes:
        self._fill(n, deadline)
        data = bytes(self._rx[:n])
        del self._rx[:n]
        return data

    def _read_response(self, deadline: Optional[float] = None) -> BinmonResponse:
        """The next whole frame, by ``deadline`` on the wall clock (None: the
        socket's own timeout). Nothing is consumed until the frame is complete."""
        self._fill(RESP_HEADER_LEN, deadline)
        stx, ver, body_len, opcode, err, req_id = struct.unpack_from("<BBIBBI", self._rx)
        if stx != STX or ver != API_VERSION:
            raise BinmonError(f"bad framing: stx={stx:#x} ver={ver:#x}")
        self._fill(RESP_HEADER_LEN + body_len, deadline)
        body = self._recv_exact(RESP_HEADER_LEN + body_len)[RESP_HEADER_LEN:]
        return BinmonResponse(opcode=opcode, err=err, req_id=req_id, body=body)

    def _event(self, resp: BinmonResponse) -> None:
        """Hand an unsolicited event to ``on_event``."""
        if self.on_event is not None and resp.req_id == EVENT_REQ_ID:
            try:
                self.on_event(resp)
            except Exception:  # noqa: BLE001  pylint: disable=broad-exception-caught
                log.exception("on_event raised")

    def _request(self, opcode: int, body: bytes, deadline: float) -> BinmonResponse:
        """Send one command and return its response; the caller holds the lock."""
        req_id = self._next_req()
        self._send(opcode, body, req_id)
        while True:
            try:
                resp = self._read_response(deadline)
            except BinmonTimeout as error:
                raise BinmonTimeout(
                    f"timeout waiting for response to opcode {opcode:#x}"
                ) from error
            if resp.req_id == req_id:
                return resp
            self._event(resp)

    @contextlib.contextmanager
    def _exchange(self) -> Iterator[None]:
        """Hold the connection for a sequence of frames, then restore the socket timeout."""
        with self._lock:
            assert self._sock is not None, "call connect() first"
            saved = self._sock.gettimeout()
            try:
                yield
            finally:
                if self._sock is not None:
                    self._sock.settimeout(saved)

    # ---- public call interface -----------------------------------------

    def call(
        self,
        opcode: int,
        body: bytes = b"",
        require_ok: bool = True,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> BinmonResponse:
        """Send a command and return its response, resuming the CPU after it if
        ``auto_resume`` is set. Raises BinmonTimeout when no response comes."""
        return self._call_inner(opcode, body, require_ok, timeout, auto_resume=self.auto_resume)

    def call_keep_halted(
        self,
        opcode: int,
        body: bytes = b"",
        require_ok: bool = True,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> BinmonResponse:
        """Like call() but never sends a follow-up EXIT, regardless of auto_resume."""
        return self._call_inner(opcode, body, require_ok, timeout, auto_resume=False)

    @contextlib.contextmanager
    def halted(self) -> Iterator[None]:
        """Hold auto-resume off for the block, so its commands leave the CPU stopped."""
        saved = self.auto_resume
        self.auto_resume = False
        try:
            yield
        finally:
            self.auto_resume = saved

    def _call_inner(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        opcode: int,
        body: bytes,
        require_ok: bool,
        timeout: float,
        auto_resume: bool,
    ) -> BinmonResponse:
        with self._exchange():
            resp = self._request(opcode, body, time.monotonic() + timeout)
            if require_ok and resp.err != ERR_OK:
                raise BinmonError(f"opcode {opcode:#x} returned err {resp.err:#x}")
            if auto_resume and opcode != OPCODE.EXIT:
                self._request(OPCODE.EXIT, b"", time.monotonic() + timeout)
            return resp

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

    # ---- execution -------------------------------------------------------

    def _resume(
        self, opcode: int, body: bytes, timeout: float
    ) -> tuple[list[Checkpoint], bool] | None:
        """Send a resuming command and read to the STOPPED or JAM that ends its run.

        Returns the checkpoints hit and whether the CPU jammed, or None when
        ``timeout`` passed first, the emulator then stopped with a PING. Events
        before the acknowledgement belong to the stop that let the command in."""
        with self._exchange():
            req_id = self._next_req()
            self._send(opcode, body, req_id)
            deadline = time.monotonic() + timeout
            acked = False
            hits: list[Checkpoint] = []
            try:
                while True:
                    resp = self._read_response(deadline)
                    if resp.req_id == req_id:
                        if resp.err != ERR_OK:
                            raise BinmonError(f"opcode {opcode:#x} returned err {resp.err:#x}")
                        acked = True
                        continue
                    self._event(resp)
                    if not acked or resp.req_id != EVENT_REQ_ID:
                        continue
                    if resp.opcode == CHECKPOINT_INFO:
                        info = self._parse_checkpoint_info(resp.body)
                        if info.hit:
                            hits.append(info)
                    elif resp.opcode in (OPCODE.STOPPED, OPCODE.JAM):
                        return hits, resp.opcode == OPCODE.JAM
            except BinmonTimeout:
                self._request(OPCODE.PING, b"", time.monotonic() + DEFAULT_TIMEOUT)
                return None

    def _run(self, timeout: float) -> tuple[list[Checkpoint], bool] | None:
        """Resume and read to the next stop, as :meth:`_resume`, within ``timeout``
        seconds of the monitor's clock.

        Each wait for the stop lasts ``timeout`` wall seconds. One that passes is
        taken up again while the clock moved during it and is short of the deadline,
        so an emulator slower than its clock gets the budget in its own time."""
        with self.halted():
            now = self.clock.monotonic()
            deadline = now + timeout
            while True:
                stop = self._resume(OPCODE.EXIT, b"", timeout)
                if stop is not None:
                    return stop
                before, now = now, self.clock.monotonic()
                if not before < now < deadline:
                    return None

    def advance_instructions(
        self,
        count: int = 1,
        step_over_subroutines: bool = False,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        """ADVANCE_INSTRUCTIONS (0x71): execute ``count`` (1..65535) instructions
        of the main CPU and return with it stopped after the last.

        Raises BinmonError when a JAM or a stop checkpoint ends the step early,
        BinmonTimeout when it is not done in ``timeout`` wall seconds; the step
        is then abandoned one instruction on."""
        if not 1 <= count <= 0xFFFF:
            raise BinmonError(f"instruction count out of range: {count}")
        body = struct.pack("<BH", int(step_over_subroutines), count)
        stop = self._resume(OPCODE.ADVANCE_INSTRUCTIONS, body, timeout)
        if stop is None:
            # VICE keeps the count it did not finish and would stop the next run
            # where it ends, so a step of one instruction replaces it.
            self._resume(OPCODE.ADVANCE_INSTRUCTIONS, struct.pack("<BH", 0, 1), DEFAULT_TIMEOUT)
            raise BinmonTimeout(f"advance_instructions({count}) timed out")
        hits, jam = stop
        if jam:
            raise BinmonError("advance_instructions: CPU JAM")
        stops = sorted(cp.checknum for cp in hits if cp.stop_when_hit)
        if stops:
            raise BinmonError(f"advance_instructions: stopped by checkpoints {stops}")

    def condition_set(self, checknum: int, expr: str | bytes) -> None:
        """CONDITION_SET (0x22): checkpoint ``checknum`` hits only where ``expr`` holds.

        ``expr`` compares registers by name and numbers as ``$hh``. A main-CPU byte
        is ``@cpu:($c000)``. A
        watchpoint's condition is evaluated after the access."""
        body = struct.pack("<I", checknum & 0xFFFFFFFF) + _counted(expr)
        self.call(OPCODE.CONDITION_SET, body)

    def wait_for_checkpoints(
        self, checknums: Iterable[int], timeout: float = DEFAULT_TIMEOUT
    ) -> set[int]:
        """Resume to the next stop and return those of ``checknums`` hit there.

        The CPU is stopped on return and on every error. Raises BinmonTimeout when
        nothing stopped it in ``timeout`` seconds of the monitor's clock, checked
        every ``timeout`` wall seconds, BinmonError when it stopped
        without one of ``checknums`` (another checkpoint, a JAM)."""
        wanted = set(checknums)
        if not wanted:
            raise ValueError("at least one checkpoint required")
        stop = self._run(timeout)
        if stop is None:
            raise BinmonTimeout(f"wait_for_checkpoints({sorted(wanted)}) timed out")
        hits = wanted.intersection(cp.checknum for cp in stop[0])
        if not hits:
            raise BinmonError(f"checkpoints {sorted(wanted)} not hit: stopped elsewhere")
        return hits

    def run_until(
        self, target: int, memspace: int = MEMSPACE_MAIN, timeout: float = DEFAULT_TIMEOUT
    ) -> bool:
        """Resume until the CPU of ``memspace`` executes ``target``; whether it did.

        False on any other stop or when ``timeout`` passes on the monitor's clock,
        as for :meth:`wait_for_checkpoints`. The emulator is left
        stopped either way. A drive stopped at ``target`` runs on to the main
        CPU's clock at the next command unless it loops there."""
        cp = self.stop_checkpoint(target, memspace=memspace)
        with self.enabled(cp):
            stop = self._run(timeout)
        return stop is not None and any(hit.checknum == cp.checknum for hit in stop[0])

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

    def attach_drive(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        path: str,
        unit: int = 8,
        drive: int = 0,
        wait: bool = False,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        """Attach a host-side disk image to (unit, drive), after VICE detaches and
        so writes back the image that was there.

        The drive cannot read the disk at once: with ``wait`` this returns after
        :meth:`wait_for_disk`, the CPU stopped."""
        body = bytes([unit, drive]) + _path_field(path, empty_ok=True)
        if not wait:
            self.call(OPCODE.DRIVE_ATTACH, body)
            return
        with self.halted():
            self.call(OPCODE.DRIVE_ATTACH, body)
            self.wait_for_disk(unit, timeout)

    def detach_drive(self, unit: int = 8, drive: int = 0) -> None:
        """Detach whatever image is currently on (unit, drive)."""
        body = bytes([unit, drive, 0])
        self.call(OPCODE.DRIVE_ATTACH, body)

    def flush_drive(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        path: str,
        unit: int = 8,
        drive: int = 0,
        wait: bool = False,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        """Write (unit, drive)'s image back to the host file ``path`` by attaching
        it again, with ``wait`` as for :meth:`attach_drive`.

        Between the detach and the attach no writer owns the file."""
        self.attach_drive(path, unit, drive, wait, timeout)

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
        """CHECKPOINT_DELETE (0x13), forgetting a cached stop checkpoint too."""
        self.call(OPCODE.CHECKPOINT_DELETE, struct.pack("<I", checknum))
        self._forget(checknum)

    def checkpoint_toggle(self, checknum: int, enabled: bool) -> None:
        self.call(OPCODE.CHECKPOINT_TOGGLE, struct.pack("<IB", checknum, int(enabled)))

    def checkpoint_list(self, timeout: float = DEFAULT_TIMEOUT) -> list[Checkpoint]:
        """CHECKPOINT_LIST (0x14): every checkpoint. The emulator sends one
        CHECKPOINT_INFO each under the request's id, then the list response."""
        with self._exchange():
            req_id = self._next_req()
            self._send(OPCODE.CHECKPOINT_LIST, b"", req_id)
            deadline = time.monotonic() + timeout
            checkpoints: list[Checkpoint] = []
            while True:
                try:
                    resp = self._read_response(deadline)
                except BinmonTimeout as error:
                    raise BinmonTimeout("timeout waiting for the checkpoint list") from error
                if resp.req_id != req_id:
                    self._event(resp)
                elif resp.opcode == CHECKPOINT_INFO:
                    checkpoints.append(self._parse_checkpoint_info(resp.body))
                elif resp.opcode == OPCODE.CHECKPOINT_LIST:
                    if self.auto_resume:
                        self._request(OPCODE.EXIT, b"", time.monotonic() + timeout)
                    return checkpoints
                else:
                    raise BinmonError(f"unexpected opcode {resp.opcode:#x} in checkpoint_list")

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
