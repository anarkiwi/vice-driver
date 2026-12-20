"""Unit tests for BinMon's registers_available, keyboard_feed, vice_info, quit,
cpuhistory_raw, the stock-VICE checkpoint body and the memspace-aware run_until."""

from __future__ import annotations

import struct

import pytest

from vice_driver.binmon import (
    CHECK_EXEC,
    EVENT_REQ_ID,
    MEMSPACE_DRIVE8,
    OPCODE,
    BinmonError,
)

from .test_binmon_opcodes import _make_bm, _parse_header, _resp_bytes


def _requests(sent: bytes) -> list[tuple[int, bytes]]:
    """(opcode, body) of each request in the sent bytes."""
    out, at = [], 0
    while at < len(sent):
        _, _, length, _, opcode = _parse_header(sent[at:])
        out.append((opcode, bytes(sent[at + 11 : at + 11 + length])))
        at += 11 + length
    return out


def _info(checknum: int, hit: bool, memspace: int = MEMSPACE_DRIVE8) -> bytes:
    return struct.pack(
        "<I B HH BBBB II BB", checknum, int(hit), 0, 0, 1, 1, CHECK_EXEC, 0, 0, 0, 0, memspace
    )


def _names_body(items: list[tuple[str, int]]) -> bytes:
    out = struct.pack("<H", len(items))
    for name, rid in items:
        raw = name.encode()
        out += bytes([3 + len(raw), rid, 8, len(raw)]) + raw
    return out


def test_registers_available_parses_names_per_memspace() -> None:
    bm, s = _make_bm()
    body = _names_body([("PC", 3), ("A", 0), ("FL", 5), ("NV-BDIZC", 5)])
    s.recv_queue.extend(_resp_bytes(1, OPCODE.REGISTERS_AVAILABLE, body))
    assert bm.registers_available(MEMSPACE_DRIVE8) == {"PC": 3, "A": 0, "FL": 5, "NV-BDIZC": 5}
    assert _requests(bytes(s.sent)) == [(OPCODE.REGISTERS_AVAILABLE, bytes([MEMSPACE_DRIVE8]))]


@pytest.mark.parametrize("body", [b"\x01", _names_body([("PC", 3)])[:-1]])
def test_registers_available_rejects_short_body(body: bytes) -> None:
    bm, s = _make_bm()
    s.recv_queue.extend(_resp_bytes(1, OPCODE.REGISTERS_AVAILABLE, body))
    with pytest.raises(BinmonError, match="short"):
        bm.registers_available()


def test_keyboard_feed_sends_length_prefixed_text() -> None:
    bm, s = _make_bm()
    s.recv_queue.extend(_resp_bytes(1, OPCODE.KEYBOARD_FEED))
    s.recv_queue.extend(_resp_bytes(2, OPCODE.KEYBOARD_FEED))
    bm.keyboard_feed("SYS4864\r")
    bm.keyboard_feed(b"\x93")
    assert _requests(bytes(s.sent)) == [
        (OPCODE.KEYBOARD_FEED, b"\x08SYS4864\r"),
        (OPCODE.KEYBOARD_FEED, b"\x01\x93"),
    ]
    with pytest.raises(BinmonError, match="too long"):
        bm.keyboard_feed("x" * 256)


def test_vice_info_returns_version() -> None:
    bm, s = _make_bm()
    s.recv_queue.extend(_resp_bytes(1, OPCODE.VICE_INFO, bytes([4, 3, 10, 0, 0, 4, 1, 2, 3, 4])))
    assert bm.vice_info() == (3, 10, 0, 0)
    s.recv_queue.extend(_resp_bytes(2, OPCODE.VICE_INFO, bytes([4, 3])))
    with pytest.raises(BinmonError, match="short"):
        bm.vice_info()


def test_quit_tolerates_a_closed_connection() -> None:
    bm, s = _make_bm()
    s.recv_queue.extend(_resp_bytes(1, OPCODE.QUIT))
    bm.quit()
    bm.quit()  # no response: the emulator has gone
    assert [op for op, _ in _requests(bytes(s.sent))] == [OPCODE.QUIT, OPCODE.QUIT]


def test_connected_tracks_the_socket() -> None:
    bm, _ = _make_bm()
    assert bm.connected
    bm.close()
    assert not bm.connected


def test_checkpoint_set_body_is_stock_vice_size_unless_silent() -> None:
    bm, s = _make_bm()
    s.recv_queue.extend(_resp_bytes(1, OPCODE.CHECKPOINT_SET, _info(1, False)))
    s.recv_queue.extend(_resp_bytes(2, OPCODE.CHECKPOINT_SET, _info(2, False)))
    bm.checkpoint_set(0x1000, memspace=MEMSPACE_DRIVE8)
    bm.checkpoint_set(0x1000, silent=True)
    plain, silent = (body for _, body in _requests(bytes(s.sent)))
    assert len(plain) == 9 and plain[8] == MEMSPACE_DRIVE8
    assert silent == plain[:8] + b"\x00\x01"


def test_cpuhistory_raw_returns_body_and_checks_count() -> None:
    bm, s = _make_bm()
    s.recv_queue.extend(_resp_bytes(1, OPCODE.CPUHISTORY_GET, b"\x00\x00\x00\x00"))
    assert bm.cpuhistory_raw(5, MEMSPACE_DRIVE8) == b"\x00" * 4
    with pytest.raises(BinmonError, match="out of range"):
        bm.cpuhistory_raw(0x10000)


def test_run_until_stops_on_its_drive_checkpoint() -> None:
    bm, s = _make_bm()
    s.recv_queue.extend(_resp_bytes(1, OPCODE.CHECKPOINT_SET, _info(9, False)))
    s.recv_queue.extend(_resp_bytes(2, OPCODE.EXIT))
    s.recv_queue.extend(_resp_bytes(EVENT_REQ_ID, OPCODE.RESUMED))
    s.recv_queue.extend(_resp_bytes(EVENT_REQ_ID, 0x11, _info(9, True)))
    s.recv_queue.extend(_resp_bytes(EVENT_REQ_ID, OPCODE.STOPPED, b"\x00\x05"))
    s.recv_queue.extend(_resp_bytes(3, OPCODE.CHECKPOINT_DELETE))
    assert bm.run_until(0x0500, MEMSPACE_DRIVE8, timeout=1.0) is True
    reqs = _requests(bytes(s.sent))
    assert [op for op, _ in reqs] == [OPCODE.CHECKPOINT_SET, OPCODE.EXIT, OPCODE.CHECKPOINT_DELETE]
    start, end, stop, enabled, op, temporary, space = struct.unpack("<HHBBBBB", reqs[0][1])
    assert (start, end, stop, enabled, op, temporary, space) == (
        0x0500,
        0x0500,
        1,
        1,
        CHECK_EXEC,
        0,
        MEMSPACE_DRIVE8,
    )
    assert reqs[2][1] == struct.pack("<I", 9)


@pytest.mark.parametrize("stop", [OPCODE.STOPPED, OPCODE.JAM])
def test_run_until_is_false_on_another_stop(stop: int) -> None:
    bm, s = _make_bm()
    s.recv_queue.extend(_resp_bytes(1, OPCODE.CHECKPOINT_SET, _info(9, False)))
    s.recv_queue.extend(_resp_bytes(2, OPCODE.EXIT))
    s.recv_queue.extend(_resp_bytes(EVENT_REQ_ID, 0x11, _info(4, True)))
    s.recv_queue.extend(_resp_bytes(EVENT_REQ_ID, stop, b"\x00\x05"))
    s.recv_queue.extend(_resp_bytes(3, OPCODE.CHECKPOINT_DELETE))
    assert bm.run_until(0x0500, MEMSPACE_DRIVE8, timeout=1.0) is False
    assert [op for op, _ in _requests(bytes(s.sent))][-1] == OPCODE.CHECKPOINT_DELETE


def test_run_until_timeout_stops_the_emulator() -> None:
    bm, s = _make_bm()
    s.recv_queue.extend(_resp_bytes(1, OPCODE.CHECKPOINT_SET, _info(9, False)))
    s.recv_queue.extend(_resp_bytes(2, OPCODE.EXIT))

    def scripted_after_timeout() -> None:
        s.recv_queue.extend(_resp_bytes(EVENT_REQ_ID, OPCODE.STOPPED, b"\x00\x05"))
        s.recv_queue.extend(_resp_bytes(3, OPCODE.PING))
        s.recv_queue.extend(_resp_bytes(4, OPCODE.CHECKPOINT_DELETE))

    real_recv = s.recv

    def recv(n: int) -> bytes:
        try:
            return real_recv(n)
        except TimeoutError:
            if len(_requests(bytes(s.sent))) == 2:
                scripted_after_timeout()
            raise

    s.recv = recv  # type: ignore[method-assign]
    assert bm.run_until(0x0500, MEMSPACE_DRIVE8, timeout=0.5) is False
    ops = [op for op, _ in _requests(bytes(s.sent))]
    assert ops == [OPCODE.CHECKPOINT_SET, OPCODE.EXIT, OPCODE.PING, OPCODE.CHECKPOINT_DELETE]


def test_wait_for_checkpoint_times_out_with_binmon_error() -> None:
    bm, s = _make_bm()
    s.recv_queue.extend(_resp_bytes(1, OPCODE.EXIT))
    s.recv_queue.extend(_resp_bytes(EVENT_REQ_ID, OPCODE.STOPPED))
    with pytest.raises(BinmonError, match="timed out"):
        bm.wait_for_checkpoint(3, timeout=0.2)


def test_wait_for_checkpoint_returns_on_hit_then_stop() -> None:
    bm, s = _make_bm()
    s.recv_queue.extend(_resp_bytes(1, OPCODE.EXIT))
    s.recv_queue.extend(_resp_bytes(EVENT_REQ_ID, 0x11, _info(3, True)))
    s.recv_queue.extend(_resp_bytes(EVENT_REQ_ID, OPCODE.STOPPED))
    bm.wait_for_checkpoint(3, timeout=1.0)


def test_wait_for_checkpoints_collects_hits_and_restores_timeout():
    bm, sock = _make_bm()
    sock.settimeout(9)
    sock.recv_queue.extend(_resp_bytes(1, OPCODE.EXIT))
    for number, hit in [(3, True), (4, False), (5, True), (9, True)]:
        sock.recv_queue.extend(_resp_bytes(EVENT_REQ_ID, 0x11, _info(number, hit)))
    sock.recv_queue.extend(_resp_bytes(EVENT_REQ_ID, OPCODE.STOPPED))
    assert bm.wait_for_checkpoints([3, 4, 5]) == {3, 5}
    assert _requests(sock.sent) == [(OPCODE.EXIT, b"")]
    assert sock.gettimeout() == 9


def test_wait_for_checkpoints_requires_matching_stop():
    bm, sock = _make_bm()
    with pytest.raises(ValueError):
        bm.wait_for_checkpoints([])
    for stop in (OPCODE.STOPPED, OPCODE.JAM):
        sock.recv_queue.extend(_resp_bytes(EVENT_REQ_ID, 0x11, _info(9, True)))
        sock.recv_queue.extend(_resp_bytes(EVENT_REQ_ID, stop))
        with pytest.raises(BinmonError, match="elsewhere"):
            bm.wait_for_checkpoints([3])
    with pytest.raises(BinmonError, match="timed out"):
        bm.wait_for_checkpoints([3])


def test_snapshot_wire_and_restored_pc():
    bm, sock = _make_bm()
    sock.recv_queue.extend(_resp_bytes(1, OPCODE.DUMP))
    sock.recv_queue.extend(_resp_bytes(2, OPCODE.UNDUMP, b"\x34\x12"))
    sock.recv_queue.extend(_resp_bytes(3, OPCODE.UNDUMP))
    bm.save_snapshot("x.vsf")
    assert bm.load_snapshot("x.vsf") == 0x1234
    assert bm.load_snapshot("y.vsf") is None
    assert _requests(sock.sent) == [
        (0x41, b"\0\0\x05x.vsf"),
        (0x42, b"\x05x.vsf"),
        (0x42, b"\x05y.vsf"),
    ]


def test_rendered_recording_wire():
    bm, sock = _make_bm()
    for request in range(1, 4):
        sock.recv_queue.extend(_resp_bytes(request, OPCODE.VIDEO_RECORD))
    bm.video_record_rendered("a.mp4")
    bm.video_pause()
    bm.video_resume()
    assert _requests(sock.sent) == [
        (0x79, b"\x02\xd0\x02\x05a.mp4"),
        (0x79, b"\x03"),
        (0x79, b"\x04"),
    ]
