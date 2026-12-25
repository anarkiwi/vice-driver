"""vice-driver — Python automation framework for driving asid-vice (a binmon-
extended C64 emulator).

Public surface:

  * :mod:`vice_driver.binmon` — wire-level binary-monitor client + the
    asid-vice keymatrix / screen-scrape / cpuhistory extensions.
  * :mod:`vice_driver.keys` — symbolic C64 key-matrix names and
    ASCII → chord conversion.
  * :mod:`vice_driver.screen` — SCREEN_GET response parsing + screencode →
    ASCII rendering.
  * :mod:`vice_driver.display` — DISPLAY_GET / PALETTE_GET parsing +
    true-colour framebuffer extraction and a stdlib-only PNG writer.
  * :mod:`vice_driver.vice_docker` — one-shot container management for
    the asid-vice (or any VICE) Docker image, with per-unit drives.
  * :mod:`vice_driver.vice` — :class:`Vice`: a stopped emulator container
    and its binmon client, with drive-memspace helpers.
  * :mod:`vice_driver.history` — CPU history as a numpy structured array
    (needs the ``numpy`` extra; not imported here).
  * :mod:`vice_driver.coverage` — per-action code-coverage harness using
    CHECK_EXEC checkpoints + cpuhistory drains.
  * :mod:`vice_driver.expect` — :class:`Expect` predicate and
    :func:`verify` polling helper for post-action state assertions.
  * :mod:`vice_driver.state` — waits on observed state, at execution
    checkpoints and at stores.
  * :mod:`vice_driver.clock` — :class:`Clock` protocol, :func:`clock_of`, the
    clock those waits use, and :class:`MonitorClock`, emulated time.
  * :mod:`vice_driver.monitor` — :class:`Monitor`, the protocol they are
    written against.

See ``README.md`` for installation, container setup, and a worked
"connect → screen-grab → tap a chord" example.
"""

from .binmon import OPCODE, BinMon, BinmonError, BinmonTimeout
from .clock import C64_NTSC_HZ, C64_PAL_HZ, Clock, MonitorClock, clock_of
from .coverage import ActionCoverage, Coverage
from .display import (
    DisplaySnapshot,
    parse_display_response,
    parse_palette_response,
    write_png,
)
from .expect import Expect, ExpectPredicate, verify
from .keys import KEY, canonical_name, chord_to_keys, lookup, text_to_chords
from .monitor import Monitor
from .native import native_monitor
from .screen import ScreenSnapshot, parse_screen_response, screencode_to_ascii, wait_for_screen
from .state import (
    StateStalled,
    StateTimeout,
    wait_for_byte_change,
    wait_for_change,
    wait_for_state,
    wait_for_store,
)
from .vice import Vice, memspace
from .vice_docker import DiskMount, ViceContainer, ViceContainerError

__all__ = [
    "ActionCoverage",
    "BinMon",
    "BinmonError",
    "BinmonTimeout",
    "C64_NTSC_HZ",
    "C64_PAL_HZ",
    "Clock",
    "Coverage",
    "DiskMount",
    "DisplaySnapshot",
    "Expect",
    "ExpectPredicate",
    "KEY",
    "Monitor",
    "MonitorClock",
    "OPCODE",
    "ScreenSnapshot",
    "Vice",
    "ViceContainer",
    "ViceContainerError",
    "canonical_name",
    "chord_to_keys",
    "clock_of",
    "lookup",
    "memspace",
    "native_monitor",
    "parse_display_response",
    "parse_palette_response",
    "parse_screen_response",
    "screencode_to_ascii",
    "text_to_chords",
    "verify",
    "StateStalled",
    "StateTimeout",
    "wait_for_byte_change",
    "wait_for_change",
    "wait_for_screen",
    "wait_for_state",
    "wait_for_store",
    "write_png",
]

__version__ = "0.14.0"
