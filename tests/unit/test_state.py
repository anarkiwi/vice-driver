"""State transitions, sampling boundaries and failure diagnostics."""

from unittest.mock import Mock

import pytest

from vice_driver import BinMon, Expect, StateTimeout, verify, wait_for_change, wait_for_state
from vice_driver.binmon import MEMSPACE_DRIVE8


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
    bm = BinMon()
    run = Mock(side_effect=[True, True, False])
    monkeypatch.setattr(bm, "run_until", run)
    ticks = iter([1, 2, 3, 4, 5, 6])
    monkeypatch.setattr("vice_driver.state.time", Mock(monotonic=ticks.__next__))

    def read():
        assert not bm.auto_resume
        return run.call_count

    with pytest.raises(StateTimeout) as error:
        wait_for_state(bm, read, lambda n: n == 3, checkpoint=0x1234, memspace=1, timeout=10)
    assert error.value.last == 2
    assert error.value.checkpoint == 0x1234
    assert bm.auto_resume
    assert [call.kwargs["timeout"] for call in run.call_args_list] == [9, 7, 5]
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
    assert verify(bm, Expect(0x1E, 0, timeout=0)) == (False, 16)
