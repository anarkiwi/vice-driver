"""State transitions, sampling boundaries and failure diagnostics."""

from unittest.mock import Mock

import pytest

from vice_driver import (
    BinMon,
    BinmonError,
    Expect,
    MonitorClock,
    StateTimeout,
    verify,
    wait_for_byte_change,
    wait_for_change,
    wait_for_state,
    wait_for_store,
)
from vice_driver.binmon import CHECK_STORE, MEMSPACE_DRIVE8, OPCODE

from .fakemon import connected

ADDR = 0x1234


def test_advance_only_between_observations():
    """The initial sample and final result need no stepping."""
    samples = iter([(1, 2), (1, 2), (1, 3)])
    advance = Mock()
    assert wait_for_change(BinMon(), samples.__next__, (1, 2), advance=advance) == (1, 3)
    assert advance.call_count == 2


def test_immediate_observation():
    """A zero budget can still test the current state."""
    bm = BinMon()
    assert wait_for_state(bm, lambda: 17, bool, timeout=0) == 17
    with pytest.raises(StateTimeout) as error:
        wait_for_state(bm, lambda: 0, bool, timeout=0)
    assert error.value.last == 0
    with pytest.raises(ValueError):
        wait_for_change(bm, bool, False, advance=bool, checkpoint=1)


def test_checkpoint_snapshot(monkeypatch):
    """Observe a stopped drive at successive executions with one deadline."""
    ticks = iter([1, 2, 3, 4, 5, 6])
    bm = BinMon(clock=Mock(monotonic=ticks.__next__))
    run = Mock(side_effect=[True, True, False])
    monkeypatch.setattr(bm, "run_until", run)

    def read():
        assert not bm.auto_resume
        return run.call_count

    with pytest.raises(StateTimeout) as error:
        wait_for_state(bm, read, lambda n: n == 3, checkpoint=0x1234, memspace=1, timeout=10)
    assert error.value.last == 2
    assert error.value.checkpoint == 0x1234
    assert bm.auto_resume
    assert [call.kwargs["timeout"] for call in run.call_args_list] == [10, 9, 8]
    assert all(call.kwargs["memspace"] == MEMSPACE_DRIVE8 for call in run.call_args_list)


def test_drive_expectation(monkeypatch):
    """Select drive RAM and return the actual byte even on failure."""
    bm = BinMon()
    read = Mock(return_value=b"\x10")
    monkeypatch.setattr(bm, "mem_get", read)
    monkeypatch.setattr(bm, "run_until", Mock(side_effect=[True, False]))
    expect = Expect(0x1E, 16, checkpoint=0xF9AB, memspace=MEMSPACE_DRIVE8)
    assert verify(bm, expect) == (True, 16)
    read.assert_called_once_with(0x1E, 0x1E, memspace=MEMSPACE_DRIVE8)
    assert verify(bm, expect) == (False, 16)


def test_a_read_may_run_a_stopped_machine_itself():
    """A read that resumes to a checkpoint and looks is retried until it is ready."""
    bm = BinMon(auto_resume=False)
    scans = Mock(side_effect=[0x10, 0x10, 0x20])
    assert wait_for_state(bm, scans, lambda pc: pc == 0x20) == 0x20
    assert scans.call_count == 3


def test_a_read_that_moves_an_emulated_clock_is_retried():
    """The sentinel scan on a machine clock: each read runs the machine, so time passes."""
    cycles = iter(range(100, 1100, 100))
    bm = BinMon(auto_resume=False, clock=Mock(monotonic=lambda: now[0]))
    now = [0]

    def scan():
        now[0] = next(cycles)
        return now[0]

    assert wait_for_state(bm, scan, lambda cycle: cycle == 300, timeout=500) == 300
    with pytest.raises(StateTimeout) as expired:
        wait_for_state(bm, scan, lambda cycle: False, timeout=250)
    assert expired.value.last == 600


def test_a_clock_no_read_moves_expires_the_wait_at_once():
    """Nothing runs the machine, so an emulated deadline would never arrive."""
    bm = BinMon(auto_resume=False, clock=Mock(monotonic=Mock(return_value=42.0)))
    looks = Mock(return_value=0)
    with pytest.raises(StateTimeout) as expired:
        wait_for_state(bm, looks, bool, timeout=3600)
    assert expired.value.last == 0 and looks.call_count == 1
    ran = Mock()
    with pytest.raises(StopIteration):
        wait_for_state(bm, iter([0, 0, 0]).__next__, bool, timeout=3600, advance=ran)
    assert ran.call_count == 3


def test_a_stopped_machine_nothing_runs_expires_at_the_deadline():
    ticks = Mock(monotonic=Mock(side_effect=[0, 1, 2, 5]))
    looks = Mock(return_value=0)
    with pytest.raises(StateTimeout) as expired:
        wait_for_state(BinMon(auto_resume=False, clock=ticks), looks, bool, timeout=5)
    assert expired.value.last == 0 and looks.call_count == 3
    with pytest.raises(StateTimeout):
        wait_for_state(BinMon(auto_resume=False), looks, bool, timeout=0.01)


def test_a_ready_byte_needs_no_checkpoint():
    bm, peer = connected()
    peer.memory[ADDR] = 9
    assert wait_for_store(bm, ADDR, 9) == 9
    assert wait_for_store(bm, ADDR, lambda value: value > 8) == 9
    assert peer.opcodes() == [OPCODE.MEM_GET] * 2


def test_an_exact_byte_is_waited_for_with_a_conditional_store_stop():
    bm, peer = connected()
    peer.runs.append(lambda: peer.count(ADDR, range(1, 256)))
    seen = []
    peer.accepts = lambda text: seen.append(text) or True
    assert wait_for_store(bm, ADDR, 7) == 7
    assert peer.memory[ADDR] == 7 and seen == [b"@cpu:($1234) == $07"]
    assert peer.opcodes().count(OPCODE.EXIT) == 1 and not peer.points and not peer.running


def test_a_monitor_refusing_the_condition_fails_the_wait_and_keeps_no_checkpoint():
    bm, peer = connected()
    peer.accepts = lambda _text: False
    with pytest.raises(BinmonError, match="0x22"):
        wait_for_store(bm, ADDR, 7)
    assert not peer.points and not peer.running


def test_a_predicate_or_a_drive_byte_uses_a_plain_store_stop():
    bm, peer = connected()
    peer.runs.extend([lambda v=v: peer.count(ADDR, range(v, 256)) for v in range(1, 4)])
    assert wait_for_store(bm, ADDR, lambda value: value == 3) == 3
    assert peer.opcodes().count(OPCODE.EXIT) == 3
    peer.runs.append(lambda: peer.store(ADDR, 4))
    assert wait_for_byte_change(bm, ADDR, 3) == 4
    peer.runs.append(lambda: peer.store(ADDR, 6))
    assert wait_for_store(bm, ADDR, 6, memspace=MEMSPACE_DRIVE8) == 6
    assert OPCODE.CONDITION_SET not in peer.opcodes()
    assert [point[4:7] for point in peer.points.values()] == [
        [CHECK_STORE, False, 0],
        [CHECK_STORE, False, MEMSPACE_DRIVE8],
    ]


@pytest.mark.parametrize("auto_resume", [False, True])
def test_a_store_wait_ends_as_the_monitor_runs(auto_resume):
    bm, peer = connected(auto_resume=auto_resume)
    peer.runs.append(lambda: peer.store(ADDR, 5))
    assert verify(bm, Expect(ADDR, 5)) == (True, 5)
    assert peer.running is auto_resume
    peer.runs.append(lambda: peer.store(ADDR, 6))
    assert verify(bm, Expect(ADDR, 9, timeout=1)) == (False, 6)
    assert OPCODE.PING in peer.opcodes() and peer.running is auto_resume
    assert verify(bm, Expect(ADDR, lambda value: value == 9, timeout=0)) == (False, 6)
    assert not [point for point in peer.points.values() if point[3]]


def test_a_store_wait_stopped_elsewhere_is_an_error():
    bm, peer = connected()
    other = bm.checkpoint_set(0x2000, stop_when_hit=True).checknum
    peer.runs.append(lambda: peer.stop(other))
    with pytest.raises(BinmonError, match="elsewhere"):
        wait_for_store(bm, ADDR, 5)
    assert [n for n, point in peer.points.items() if point[3]] == [other]


def test_a_store_wait_is_budgeted_on_the_monitor_clock():
    bm, peer = connected()
    bm.clock = MonitorClock(bm, hz=1)
    peer.cost = 4
    peer.runs.extend([lambda: (peer.execute(1), peer.store(ADDR, 1)) for _ in range(9)])
    with pytest.raises(StateTimeout) as error:
        wait_for_store(bm, ADDR, lambda value: False, timeout=10)
    assert error.value.last == 1 and peer.cycles[-1] == 12
    assert peer.opcodes().count(OPCODE.EXIT) == 3


def test_a_silent_emulator_is_not_taken_for_a_rejected_condition():
    bm, peer = connected()
    answer = peer.sendall

    def sendall(data):
        if data[10] != OPCODE.CONDITION_SET:
            answer(data)

    peer.sendall = sendall
    with pytest.raises(TimeoutError, match="0x22"):
        wait_for_store(bm, ADDR, 5)
    assert peer.opcodes().count(OPCODE.CONDITION_SET) == 0 and OPCODE.EXIT not in peer.opcodes()
