"""Transport recovery, run-to-stop waits, stop checkpoints, emulated time, keys and names."""

from __future__ import annotations

import struct
import time
from types import SimpleNamespace

import pytest

from vice_driver import (
    BinMon,
    BinmonError,
    BinmonTimeout,
    Monitor,
    MonitorClock,
    StateTimeout,
    binmon,
    wait_for_screen,
)
from vice_driver.binmon import (
    CHECK_EXEC,
    CHECK_LOAD,
    CHECK_STORE,
    DRIVE_ATTACH_DELAY,
    EVENT_REQ_ID,
    LONGEST_INSTRUCTION,
    MEMSPACE_DRIVE8,
    OPCODE,
    REGISTER_IDS,
    RELEASE_NONE,
    RELEASE_OBSERVED,
    TAP_MODE_FIXED,
)
from vice_driver.history import REGISTER_IDS as HISTORY_REGISTER_IDS
from vice_driver.keys import KEY

from .fakemon import FakeMonitor, connected, frame
from .test_screen import SCREEN_BYTES, _build_screen_body

TARGET = 0xC000


def _silent() -> tuple[BinMon, FakeMonitor]:
    """A connection whose peer reads requests and never answers."""
    bm, peer = connected()
    peer.sendall = peer.requests.append  # type: ignore[method-assign,assignment]
    return bm, peer


# ---- transport ---------------------------------------------------------------


def test_a_frame_cut_by_timeouts_is_read_whole_later() -> None:
    bm, peer = connected()
    whole = frame(EVENT_REQ_ID, OPCODE.STOPPED, b"\x34\x12")
    for part in (whole[:7], whole[7:13]):
        peer.recv_queue += part
        with pytest.raises(BinmonTimeout):
            bm._read_response(time.monotonic() + 60)
    peer.recv_queue += whole[13:]
    event = bm._read_response(time.monotonic() + 60)
    assert (event.opcode, event.req_id, event.body) == (OPCODE.STOPPED, EVENT_REQ_ID, b"\x34\x12")
    bm.ping()
    assert not peer.recv_queue


def test_a_passed_deadline_reads_nothing() -> None:
    bm, peer = connected()
    peer.recv_queue += frame(EVENT_REQ_ID, OPCODE.STOPPED)
    with pytest.raises(BinmonTimeout):
        bm._read_response(time.monotonic() - 1)
    assert bm._read_response().opcode == OPCODE.STOPPED


@pytest.mark.parametrize("ask", [BinMon.ping, BinMon.checkpoint_list, BinMon.registers_get])
def test_an_unanswered_command_raises_a_timeout_of_both_kinds(ask) -> None:
    bm, _ = _silent()
    with pytest.raises(BinmonTimeout) as error:
        ask(bm)
    assert isinstance(error.value, BinmonError) and isinstance(error.value, TimeoutError)


class _WallClock:
    """A wall clock that only sleeping advances."""

    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.mark.parametrize(("auto_resume", "sent"), [(False, [0x81]), (True, [0x81, 0xAA])])
def test_connect_retries_until_a_monitor_answers_its_ping(
    monkeypatch: pytest.MonkeyPatch, auto_resume: bool, sent: list[int]
) -> None:
    silent, answering = _silent()[1], FakeMonitor()
    peers = iter([OSError("refused"), silent, answering])

    def create_connection(address, timeout):
        assert address == ("emulator", 6510) and 0 < timeout <= 5
        peer = next(peers)
        if isinstance(peer, OSError):
            raise peer
        return peer

    monkeypatch.setattr(binmon.socket, "create_connection", create_connection)
    monkeypatch.setattr(binmon, "time", _WallClock())
    bm = BinMon("emulator", 6510, auto_resume=auto_resume)
    bm.connect(timeout=5, attempts=10, retry_delay=0.5)
    assert bm.connected and silent.closed and not answering.closed
    assert answering.opcodes() == sent and answering.running is auto_resume


def test_connect_gives_up_at_its_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = _WallClock()
    tries = []

    def create_connection(_address, timeout):
        tries.append(timeout)
        raise OSError("refused")

    monkeypatch.setattr(binmon.socket, "create_connection", create_connection)
    monkeypatch.setattr(binmon, "time", clock)
    bm = BinMon()
    with pytest.raises(BinmonError, match="could not connect.*refused"):
        bm.connect(timeout=0.75, attempts=4, retry_delay=0.5)
    assert tries == [0.75, 0.75, 0.75, 0.5] and clock.now == 2.0
    assert not bm.connected


def test_from_socket_adopts_a_connection_without_a_command() -> None:
    bm, peer = connected(auto_resume=True)
    assert bm.connected and bm.port == 0 and bm.auto_resume and not peer.requests
    bm.close()
    assert peer.closed and not bm.connected


def test_checkpoint_list_passes_events_and_resumes_an_auto_resuming_cpu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[int] = []
    bm, peer = connected(auto_resume=True, on_event=lambda event: seen.append(event.opcode))
    numbers = [bm.checkpoint_set(addr).checknum for addr in (0x1000, 0x2000)]
    assert [cp.checknum for cp in bm.checkpoint_list()] == numbers
    assert peer.running and seen.count(OPCODE.STOPPED) == 2
    monkeypatch.setattr(peer, "_info", lambda _number: bytes(23))
    answer = peer._answer
    peer._answer = lambda req, _op, body: answer(req, OPCODE.PING, body)  # type: ignore[method-assign]
    with pytest.raises(BinmonError, match="unexpected opcode 0x81"):
        bm.checkpoint_list()
    with BinMon.from_socket(FakeMonitor()) as entered:  # type: ignore[arg-type]
        assert entered.connected
    assert not entered.connected


# ---- the timeout contract ------------------------------------------------------

WAITS = {
    "run_until_pc": lambda bm, cp: bm.run_until_pc(TARGET, timeout=1),
    "run_until_pc_if": lambda bm, cp: bm.run_until_pc(TARGET, timeout=1, condition="A == $01"),
    "wait_for_checkpoint": lambda bm, cp: bm.wait_for_checkpoint(cp, timeout=1),
    "wait_for_checkpoints": lambda bm, cp: bm.wait_for_checkpoints([cp], timeout=1),
    "advance_instructions": lambda bm, cp: bm.advance_instructions(3, timeout=1),
}


def _waiting(**options) -> tuple[BinMon, FakeMonitor, int]:
    """A connection with one foreign stop checkpoint installed and enabled."""
    bm, peer = connected(**options)
    foreign = bm.checkpoint_set(0x1000, stop_when_hit=True).checknum
    peer.registers[REGISTER_IDS["PC"]] = 0x0800
    return bm, peer, foreign


@pytest.mark.parametrize("wait", WAITS)
def test_a_wait_that_times_out_stops_the_cpu_and_raises(wait: str) -> None:
    bm, peer, foreign = _waiting()
    peer.step_end = lambda: None
    with pytest.raises(BinmonTimeout, match="timed out"):
        WAITS[wait](bm, foreign)
    resumed = max(i for i, op in enumerate(peer.opcodes()) if op in (0xAA, 0x71))
    assert peer.opcodes()[resumed + 1] == OPCODE.PING and not peer.running
    assert [n for n, point in peer.points.items() if point[3]] == [foreign]


def test_run_until_times_out_false_with_the_cpu_stopped() -> None:
    bm, peer, foreign = _waiting()
    assert bm.run_until(TARGET, MEMSPACE_DRIVE8, timeout=1) is False
    assert OPCODE.PING in peer.opcodes() and not peer.running
    assert [n for n, point in peer.points.items() if point[3]] == [foreign]


@pytest.mark.parametrize("jam", [False, True])
@pytest.mark.parametrize("wait", [w for w in WAITS if w != "advance_instructions"])
def test_a_stop_elsewhere_is_an_error_but_no_timeout(wait: str, jam: bool) -> None:
    bm, peer, foreign = _waiting()
    other = bm.checkpoint_set(0x2000, stop_when_hit=True).checknum
    peer.runs.append(lambda: peer.stop(*(() if jam else (other,)), jam=jam))
    with pytest.raises(BinmonError, match="elsewhere") as error:
        WAITS[wait](bm, foreign)
    assert not isinstance(error.value, TimeoutError)
    assert OPCODE.PING not in peer.opcodes()
    peer.runs.append(lambda: peer.stop(jam=jam))
    assert bm.run_until(TARGET, timeout=1) is False


def test_events_before_the_acknowledgement_do_not_end_a_wait() -> None:
    bm, peer, foreign = _waiting()
    peer.stop(foreign)
    peer.running = True
    with pytest.raises(BinmonTimeout):
        bm.wait_for_checkpoints([foreign], timeout=1)
    peer.stop(foreign)
    peer.runs.append(lambda: peer.stop(foreign))
    assert bm.wait_for_checkpoints([foreign, 99], timeout=1) == {foreign}


def test_events_of_a_wait_reach_on_event() -> None:
    seen: list[int] = []
    bm, peer, foreign = _waiting(on_event=lambda event: seen.append(event.opcode))
    peer.runs.append(lambda: peer.stop(foreign))
    bm.wait_for_checkpoint(foreign)
    assert seen == [OPCODE.RESUMED, 0x11, OPCODE.STOPPED]


def test_a_refused_resume_is_an_error() -> None:
    bm, peer = connected()
    peer.sendall = lambda data: peer.recv_queue.extend(  # type: ignore[method-assign]
        frame(struct.unpack_from("<I", data, 6)[0], OPCODE.EXIT, err=0x8F)
    )
    with pytest.raises(BinmonError, match="err 0x8f"):
        bm.wait_for_checkpoints([1])
    with pytest.raises(ValueError):
        bm.wait_for_checkpoints([])


# ---- stop checkpoints ----------------------------------------------------------


def test_stop_checkpoint_is_installed_once_per_key_and_disabled() -> None:
    bm, peer = connected(auto_resume=True)
    first = bm.stop_checkpoint(TARGET)
    assert bm.stop_checkpoint(TARGET, TARGET, CHECK_EXEC) is first
    assert peer.points[first.checknum][:7] == [TARGET, TARGET, True, False, CHECK_EXEC, False, 0]
    others = [
        bm.stop_checkpoint(TARGET, TARGET + 1),
        bm.stop_checkpoint(TARGET, op=CHECK_LOAD),
        bm.stop_checkpoint(TARGET, memspace=MEMSPACE_DRIVE8),
        bm.stop_checkpoint(TARGET, condition="A == $01"),
    ]
    assert len({cp.checknum for cp in [first, *others]}) == 5
    assert peer.points[others[2].checknum][6] == MEMSPACE_DRIVE8
    assert peer.conditions == {others[3].checknum: b"A == $01"}
    assert OPCODE.EXIT not in peer.opcodes() and not peer.running
    bm.checkpoint_delete(first.checknum)
    assert bm.stop_checkpoint(TARGET).checknum not in {first.checknum, *peer.conditions}


def test_a_rejected_condition_leaves_no_checkpoint() -> None:
    bm, peer = connected()
    peer.accepts = lambda condition: condition != b"nonsense"
    with pytest.raises(BinmonError, match="0x22"):
        bm.stop_checkpoint(TARGET, condition="nonsense")
    assert not peer.points
    kept = bm.stop_checkpoint(TARGET, condition="A == $01")
    assert kept.has_condition and bm.checkpoint_get(kept.checknum).has_condition


def test_enabled_arms_for_the_block_only_and_does_not_resume() -> None:
    bm, peer = connected(auto_resume=True)
    one, two = bm.stop_checkpoint(TARGET), bm.stop_checkpoint(TARGET + 1)
    with pytest.raises(KeyError):
        with bm.enabled(one, two):
            assert [point[3] for point in peer.points.values()] == [True, True]
            raise KeyError
    assert [point[3] for point in peer.points.values()] == [False, False]
    assert OPCODE.EXIT not in peer.opcodes()


def test_run_until_pc_reuses_its_checkpoint_and_returns_at_once_when_there() -> None:
    bm, peer = connected()
    for _ in range(2):
        peer.runs.append(lambda: peer.stop(1))
        bm.run_until_pc(TARGET)
    assert peer.opcodes().count(OPCODE.CHECKPOINT_SET) == 1
    peer.registers[REGISTER_IDS["PC"]] = TARGET
    sent = len(peer.requests)
    bm.run_until_pc(TARGET)
    assert peer.opcodes()[sent:] == [OPCODE.REGISTERS_GET]


def test_run_until_pc_with_a_condition_runs_from_the_target_and_cleans_up() -> None:
    bm, peer = connected()
    peer.registers[REGISTER_IDS["PC"]] = TARGET
    peer.runs.append(lambda: peer.stop(1))
    bm.run_until_pc(TARGET, condition="A == $01")
    assert OPCODE.EXIT in peer.opcodes() and not peer.points and not peer.conditions


def test_run_until_is_true_at_its_own_checkpoint() -> None:
    bm, peer = connected()
    peer.runs.append(lambda: peer.stop(1))
    assert bm.run_until(TARGET, MEMSPACE_DRIVE8) is True
    assert peer.points[1][:7] == [TARGET, TARGET, True, False, CHECK_EXEC, False, MEMSPACE_DRIVE8]


# ---- emulated time -------------------------------------------------------------


def _steps(peer: FakeMonitor) -> list[int]:
    return [struct.unpack("<xH", body)[0] for op, body in peer.requests if op == 0x71]


@pytest.mark.parametrize("cost", [2, 5, LONGEST_INSTRUCTION])
@pytest.mark.parametrize("count", [1, 7, 1000, 3_000_000])
def test_run_cycles_stops_at_the_first_instruction_at_or_past_the_target(
    cost: int, count: int
) -> None:
    bm, peer = connected(auto_resume=True)
    peer.cost = cost
    peer.cycles = [40]
    bm.run_cycles(count)
    assert OPCODE.EXIT not in peer.opcodes() and not peer.running
    assert peer.cycles[-2] < 40 + count <= peer.cycles[-1] == bm.cycle()
    steps = _steps(peer)
    assert steps[0] == min(0xFFFF, max(1, count // LONGEST_INSTRUCTION))
    assert len(steps) == 1 or cost < LONGEST_INSTRUCTION or count > 0xFFFF * cost


def test_run_cycles_starts_an_empty_history_and_needs_one() -> None:
    bm, peer = connected()
    peer.cycles = []
    bm.run_cycles(10)
    assert peer.cycles[-2] < 10 <= peer.cycles[-1]
    assert bm.cycle(MEMSPACE_DRIVE8) == peer.cycles[-1]
    peer.cycles = []
    assert bm.cycle() == 0
    peer.execute = lambda count: None  # type: ignore[method-assign]
    with pytest.raises(BinmonError, match="CPU history"):
        bm.run_cycles(10)


def _slowed(peer: FakeMonitor, done: int) -> None:
    """Make every step time out after ``done`` of its instructions."""
    peer.step_end = lambda: None
    peer.execute = lambda count: FakeMonitor.execute(peer, min(count, done))  # type: ignore[method-assign]


def test_run_cycles_takes_up_a_timed_out_step_while_the_clock_moves() -> None:
    bm, peer = connected()
    _slowed(peer, 5)
    bm.run_cycles(1000)
    assert 1000 <= peer.cycles[-1] <= 1000 + peer.cost
    steps = _steps(peer)
    assert steps[:2] == [1000 // LONGEST_INSTRUCTION, 1] and len(steps) > 4
    assert peer.opcodes().count(OPCODE.PING) == len(steps) and not peer.running


def test_run_cycles_gives_up_on_a_timeout_with_no_cycle_run() -> None:
    bm, peer = connected()
    _slowed(peer, 0)
    with pytest.raises(BinmonTimeout, match="advance_instructions"):
        bm.run_cycles(1000)
    assert _steps(peer) == [1000 // LONGEST_INSTRUCTION, 1]


def test_run_cycles_of_a_clock_that_stands_is_an_error() -> None:
    bm, peer = connected()
    peer.execute = lambda count: None  # type: ignore[method-assign]
    with pytest.raises(BinmonError, match="memspace 1 stands"):
        bm.run_cycles(1000, memspace=MEMSPACE_DRIVE8)
    assert _steps(peer) == [1000 // LONGEST_INSTRUCTION]


@pytest.mark.parametrize("flush", [False, True])
def test_attaching_with_wait_runs_the_drive_past_its_attach_delay(flush: bool) -> None:
    bm, peer = connected(auto_resume=True)
    peer.cost, peer.cycles = 7, [100]
    (bm.flush_drive if flush else bm.attach_drive)("disk.d64", unit=9, wait=True)
    assert peer.requests[0] == (OPCODE.DRIVE_ATTACH, b"\x09\x00\x08disk.d64")
    ran = peer.cycles[-1] - 100 - DRIVE_ATTACH_DELAY
    assert LONGEST_INSTRUCTION <= ran < LONGEST_INSTRUCTION * (1 + peer.cost)
    assert {body[0] for op, body in peer.requests if op == OPCODE.CPUHISTORY_GET} == {
        MEMSPACE_DRIVE8 + 1
    }
    assert min(_steps(peer)) >= LONGEST_INSTRUCTION
    assert OPCODE.EXIT not in peer.opcodes() and not peer.running
    bm.attach_drive("disk.d64")
    assert peer.opcodes()[-2:] == [OPCODE.DRIVE_ATTACH, OPCODE.EXIT]


def _emulated(hz: float = 1) -> tuple[BinMon, FakeMonitor, int]:
    """A stopped connection timed by its own cycle counter, and its stop at TARGET."""
    bm, peer = connected()
    bm.clock = MonitorClock(bm, hz=hz)
    peer.registers[REGISTER_IDS["PC"]] = 0x0800
    return bm, peer, bm.stop_checkpoint(TARGET).checknum


def _exits(peer: FakeMonitor) -> int:
    return peer.opcodes().count(OPCODE.EXIT)


def test_a_run_the_monitor_gave_up_on_goes_on_while_its_clock_is_short_of_the_deadline() -> None:
    bm, peer, stop = _emulated()
    peer.runs.extend([lambda: peer.execute(10), lambda: peer.execute(10), lambda: peer.stop(stop)])
    bm.run_until_pc(TARGET, timeout=100)
    assert _exits(peer) == 3 and not peer.running
    peer.runs.extend([lambda: peer.execute(10), lambda: peer.stop(stop)])
    assert bm.run_until(TARGET, timeout=100) is True and _exits(peer) == 5


BUDGETED = {
    "run_until": lambda bm, stop: bm.run_until(TARGET, timeout=100),
    "run_until_pc": lambda bm, stop: bm.run_until_pc(TARGET, timeout=100),
    "wait_for_checkpoints": lambda bm, stop: bm.wait_for_checkpoints([stop], timeout=100),
}


@pytest.mark.parametrize("wait", BUDGETED)
def test_a_run_ends_at_the_deadline_of_the_monitor_clock(wait: str) -> None:
    bm, peer, stop = _emulated()
    peer.runs.extend([lambda: peer.execute(30)] * 5)
    if wait == "run_until":
        assert BUDGETED[wait](bm, stop) is False
    else:
        with pytest.raises(BinmonTimeout, match="timed out"):
            BUDGETED[wait](bm, stop)
    assert _exits(peer) == 2 and peer.cycles[-1] == 120 and not peer.running


def test_a_run_ends_at_the_first_timeout_in_which_the_clock_stood() -> None:
    bm, peer, _ = _emulated()
    peer.runs.append(lambda: peer.execute(3))
    with pytest.raises(BinmonTimeout):
        bm.run_until_pc(TARGET, timeout=100)
    assert _exits(peer) == 2 and peer.opcodes().count(OPCODE.PING) == 2


def test_a_step_reports_what_ended_it_early() -> None:
    bm, peer = connected()
    trace = bm.checkpoint_set(0x1000).checknum
    stop = bm.checkpoint_set(0x1001, stop_when_hit=True).checknum
    peer.step_end = lambda: peer.stop(trace)
    bm.run_cycles(4)
    peer.step_end = lambda: peer.stop(trace, stop)
    with pytest.raises(BinmonError, match=rf"checkpoints \[{stop}\]"):
        bm.run_cycles(4)
    peer.step_end = lambda: peer.stop(jam=True)
    with pytest.raises(BinmonError, match="JAM"):
        bm.advance_instructions()
    for count in (0, 0x10000):
        with pytest.raises(BinmonError, match="out of range"):
            bm.advance_instructions(count)


def test_monitor_clock_is_the_cycle_counter() -> None:
    bm, peer = connected()
    peer.cost = 3
    clock = MonitorClock(bm, hz=1000)
    peer.cycles = [2500]
    assert clock.monotonic() == 2.5
    clock.sleep(0.0005)
    assert peer.cycles[-1] == 2503
    clock.sleep(1.25)
    assert peer.cycles[-2] < 3753 <= peer.cycles[-1] and clock.monotonic() >= 3.75


def test_binmon_is_a_monitor() -> None:
    assert isinstance(BinMon(), Monitor)
    assert not isinstance(SimpleNamespace(mem_get=bytes, auto_resume=True), Monitor)


# ---- keys and screen -----------------------------------------------------------


def test_tap_returns_the_result_once_released() -> None:
    bm, peer = connected(auto_resume=True)
    peer.tap_results.extend([RELEASE_NONE, RELEASE_OBSERVED])
    result = bm.tap(["lshift", KEY.A], mode=TAP_MODE_FIXED, frames=9)
    assert result.release_reason == RELEASE_OBSERVED
    assert peer.taps == [struct.pack("<BHBbbbb", TAP_MODE_FIXED, 9, 2, *KEY.LSHIFT, *KEY.A)]
    assert peer.opcodes().count(OPCODE.KEYMATRIX_GET) == 3


def test_tap_on_a_stopped_machine_runs_it_with_advance() -> None:
    bm, peer = connected()
    with pytest.raises(StateTimeout):
        bm.tap(["A"], timeout=0.01)
    assert peer.matrix == [(row, col, 0) for row in range(8) for col in range(8)]
    ran = []
    peer.tap_results.append(RELEASE_OBSERVED)
    assert bm.tap(["A"], advance=lambda: ran.append(1)).release_reason == RELEASE_OBSERVED
    assert ran == [1]


def test_a_tap_never_released_times_out_and_lets_go() -> None:
    bm, peer = connected(auto_resume=True)
    with pytest.raises(StateTimeout) as error:
        bm.tap(["A"], timeout=0)
    assert error.value.last.release_reason == RELEASE_NONE and len(peer.matrix) == 64


def test_pressed_holds_keys_for_the_block() -> None:
    bm, peer = connected()
    with pytest.raises(KeyError):
        with bm.pressed("CTRL", (1, 2)):
            assert peer.matrix == [(*KEY.CTRL, 1), (1, 2, 1)]
            raise KeyError
    assert peer.matrix[2:] == [(*KEY.CTRL, 0), (1, 2, 0)]


def test_type_text_taps_each_chord_and_advances_between() -> None:
    bm, peer = connected()
    peer.tap_results[0] = RELEASE_OBSERVED
    ran = []
    results = bm.type_text('a"', frames=3, advance=lambda: ran.append(len(peer.taps)))
    assert [r.release_reason for r in results] == [RELEASE_OBSERVED] * 2 and ran == [1, 2]
    assert peer.taps == [
        struct.pack("<BHBbb", 0, 3, 1, *KEY.A),
        struct.pack("<BHBbbbb", 0, 3, 2, *KEY.LSHIFT, *getattr(KEY, "2")),
    ]


def test_wait_for_screen_returns_the_first_ready_screen() -> None:
    bm, peer = connected(auto_resume=True)
    blank = bytes([0x20]) * SCREEN_BYTES
    peer.screens.extend(
        _build_screen_body(text + blank[len(text) :]) for text in (b"", b"\x08\x09")
    )
    assert wait_for_screen(bm, lambda screen: screen.contains("HI")).lines()[0].startswith("HI")
    assert peer.opcodes().count(OPCODE.SCREEN_GET) == 2
    with pytest.raises(StateTimeout) as error:
        wait_for_screen(bm, lambda screen: screen.contains("NO"), timeout=0)
    assert error.value.last.contains("HI")


# ---- registers by name -----------------------------------------------------------


def test_registers_by_name_ask_for_the_names_once() -> None:
    bm, peer = connected()
    bm.set_registers(pc=0x0801, a=7)
    bm.set_registers(MEMSPACE_DRIVE8, Fl=0x24)
    assert bm.registers() == {"A": 7, "X": 0, "Y": 0, "PC": 0x0801, "SP": 0, "FL": 0x24}
    assert bm.register_names() == REGISTER_IDS and REGISTER_IDS is HISTORY_REGISTER_IDS
    asked = [body for op, body in peer.requests if op == OPCODE.REGISTERS_AVAILABLE]
    assert asked == [b"\x00", bytes([MEMSPACE_DRIVE8])]
    assert CHECK_STORE == 2
