# vice-driver

[![CI](https://github.com/anarkiwi/vice-driver/actions/workflows/ci.yml/badge.svg)](https://github.com/anarkiwi/vice-driver/actions/workflows/ci.yml)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

`vice-driver` is a Python automation framework for driving
[asid-vice](https://github.com/anarkiwi/asid-vice), an extension of the
VICE C64 emulator that exposes a binary monitor with key-matrix tap and
screen-scrape opcodes.

It is application-agnostic: use it to drive any C64 program inside a
binmon-extended VICE container. (The companion
[`defmon-driver`](https://github.com/anarkiwi/defmon-driver) package
builds defMON-specific automation on top of this library.)

The Python driver uses the standard library to speak the binary monitor
protocol over TCP. The optional [native backend](docs/native.md) drives
a local vagrant-moses C64 over a private socket pair.

## Capabilities

- **`vice_driver.binmon`** — wire-level binary-monitor client. Handles
  framing, request/response matching by id, asynchronous events (STOPPED
  / RESUMED / JAM), checkpoints (CHECK_EXEC / CHECK_LOAD / CHECK_STORE),
  cpuhistory, mem_get / mem_set, registers by id or name, keyboard
  feed, VICE info, quit, keymatrix tap + set + get, SCREEN_GET, and
  [runs to a checkpoint or for a cycle count](#running-to-a-stop).
- **`vice_driver.keys`** — symbolic C64 key-matrix names (case-insensitive
  with aliases) + ASCII → chord conversion for typing text into programs
  that read the matrix directly.
- **`vice_driver.screen`** — SCREEN_GET response parser + screencode →
  PETSCII → ASCII rendering with `find_text()`, and `wait_for_screen()`.
- **`vice_driver.display`** — DISPLAY_GET / PALETTE_GET parser + true-colour
  framebuffer extraction (`DisplaySnapshot.to_rgb()` / `.save_png()`) with a
  stdlib-only PNG writer. Grabs VICE's own rendered display (border, sprites,
  raster effects, any video mode), not just text-mode screen codes.
- **`vice_driver.vice_docker`** — `ViceContainer` context manager that
  spins up a one-shot emulator Docker container (asid-vice by default, or any
  VICE image via `image=`) with the right binmon binding, sound dump, SID
  configuration, disk mounts and per-unit drives.
- **`vice_driver.vice`** — `Vice`: a stopped emulator container with a
  connected `BinMon`, true drive emulation on units 8-11, register access by
  name, CPU history, and `run_until(space, addr, timeout)` on any CPU.
  `memspace(unit)` maps drive units to binmon memspaces.
- **`vice_driver.history`** — CPUHISTORY_GET as a numpy structured array
  (`HISTORY_DTYPE`) and `accesses()`, the absolute loads and stores in it
  with their values. Needs the `numpy` extra.
- **`vice_driver.coverage`** — per-action 6502 code-coverage harness
  built on CHECK_EXEC checkpoints + cpuhistory drains. Byte- or
  page-granularity.
- **`vice_driver.state`** — [waits](#waiting-for-state) on observed state,
  at execution checkpoints and at stores to a byte.
- **`vice_driver.expect`** — `Expect` dataclass + `verify()` for "did this
  byte become X within T seconds" assertions.
- **`vice_driver.clock`** — `clock_of(monitor)`: the `clock` those waits
  use, [settable per monitor](#clock) and by default the wall clock;
  `MonitorClock` is emulated time.
- **`vice_driver.monitor`** — `Monitor`, the protocol the waits, `verify()`
  and `Coverage` are typed against, and `MonitorMixin`, which gives
  [another monitor](#writing-a-monitor) what `BinMon` derives from its commands.
- **`vice_driver.protocol`** — the protocol's constants, errors and records,
  also importable from `vice_driver.binmon`, and `parse_cpuhistory()`.

## Requirements

- Python ≥ 3.12, Linux
- Docker for the VICE backend. The default image is the published
  [`anarkiwi/asid-vice:latest`](https://hub.docker.com/r/anarkiwi/asid-vice)
  (pulled automatically on first run, or `docker pull anarkiwi/asid-vice:latest`).
  It is the full GTK3 (X11) build; its entrypoint auto-starts `Xvfb`, so binmon
  driving works with no host X server. Point `ViceContainer(image=...)` at a
  locally built image to override.
- A C64 `.d64` (or PRG / TAP) image to autostart.

## Installation

```sh
pip install vice-driver
pip install 'vice-driver[native]'  # for local C64 execution
pip install 'vice-driver[numpy]'   # for vice_driver.history and Vice.history
```

For development:

```sh
git clone https://github.com/anarkiwi/vice-driver
cd vice-driver
pip install -e ".[dev]"
pytest
```

## Quick start

```python
import logging

from vice_driver import BinMon, DiskMount, ViceContainer

logging.basicConfig(level=logging.INFO)

container = ViceContainer(
    autostart="/work/program.d64",
    mounts=[DiskMount("/host/path/to/program.d64", "/work/program.d64", read_only=True)],
)

with container:
    bm = BinMon("127.0.0.1", 6502)
    bm.connect(timeout=10.0, attempts=80, retry_delay=0.25)

    # ... drive the program: bm.tap, bm.mem_get/set, wait_for_screen(bm, ...) ...

    bm.close()
```

`connect()` returns once the monitor has answered a PING, within
`attempts * retry_delay` seconds, else raises `BinmonError`. A command
with no response in its `timeout` raises `BinmonTimeout`, a `BinmonError`
and a `TimeoutError`. `BinMon.from_socket(sock)` drives a connected socket.

## Drive bench

```python
from vice_driver import Vice, memspace

with Vice({8: ("1581", "/scratch/me/repo/build/disk.d81")}, machine="x128") as v:
    space = memspace(8)
    v.run_until(space, 0xFF03, timeout=30)
    print(v.registers(space)["PC"], v.history(space, 100)["pc"])
```

`Vice` (and `ViceContainer`) options:

| option | effect |
| --- | --- |
| `drives={unit: (model, image)}` | units 8-11: `-driveNtype` (0 off), true drive, `-driveNidle 0`, the image mounted read-write |
| `machine` / `emulator` | `x64sc`, `x128`, ... |
| `history_lines` | `-monchislines N` |
| `warp`, `seed`, `sound`, `logcolorize` | `-warp`, `-seed N`, `+sound`, `+logcolorize` |
| `extra` / `extra_args` | further flags, e.g. `-ntsc` |
| `image` | any VICE image (stock VICE 3.10 works) |
| `binmon_port=None` | publish on a port Docker picks, read back with `docker port` |
| `binmon_host`, `$VICE_DRIVER_HOST` | host to connect to (default 127.0.0.1) |
| `network` | `--network NAME`; connect by container name, nothing published |
| `workdir` | an existing directory mounted read-write at `/vice/work` for the caller's files |

Image and workdir paths are host paths Docker can bind; they must exist.
The emulator's HOME (its `.config` and `.cache`) is a tmpfs inside the
container, so nothing it writes there reaches the host.

An exec checkpoint at the address the PC was set to before resuming is not
hit by the instruction resumed at: VICE checks checkpoints from the next
instruction on.
`close()` quits the emulator and stops the container. VICE writes back disk
image changes, but pending writes in emulated drive RAM require the drive
firmware to run first. For a 1581, read a different track or issue a track
cache dump and check drive status before closing. The
[C128 integration test](tests/integration/test_docker_vice.py) uses a read
of track 1 after formatting the directory on track 40.

## Changing disks

`attach_drive(path, unit=8, drive=0)` attaches an image and `flush_drive`
writes one back by attaching it again. VICE stages either as a disk change:
for `DRIVE_ATTACH_DELAY` cycles of the drive the head reads nothing and the
write-protect sensor shows the disk leaving and arriving. Pass `wait=True`,
or call `wait_for_disk(unit)` straight after, to run the machine until the
disk is readable; the CPU is then stopped. It counts the drive's own clock,
so it holds for a write-protected disk and any drive with CPU history. A
1581 and the native backend change disks at once, and only run the cycles.

## Running to a stop

Every call below resumes the CPU and returns with it stopped, also when it
fails.

| call | runs until | `timeout` is | on timeout | stopped elsewhere (other checkpoint, JAM) |
| --- | --- | --- | --- | --- |
| `run_until(addr, memspace, timeout)` | that CPU executes `addr` | a budget | `False` | `False` |
| `run_until_pc(addr, timeout, condition=None)` | the main CPU executes `addr` (where `condition` holds) | a budget | `BinmonTimeout` | `BinmonError` |
| `wait_for_checkpoints(checknums, timeout)` | one of them hits; returns those hit | a budget | `BinmonTimeout` | `BinmonError` |
| `wait_for_checkpoint(checknum, timeout)` | it hits | a budget | `BinmonTimeout` | `BinmonError` |
| `run_cycles(count, timeout=, memspace=0)` | `cycle(memspace)` has advanced by `count` | a stall limit | `BinmonTimeout` | `BinmonError` |
| `advance_instructions(count, timeout=)` | `count` instructions are done | wall seconds | `BinmonTimeout` | `BinmonError` |

A budget is seconds of the monitor's [clock](#clock), as for the
[state waits](#waiting-for-state): wall seconds by default, emulated seconds
under a `MonitorClock`. The monitor looks at the clock every `timeout` wall
seconds and gives up when it has passed the budget or has not moved since
the last look. A stall limit is that second rule alone: `run_cycles` ends at
its count however slowly the emulator runs, and fails only when `timeout`
wall seconds pass with no cycle run. A step given up on has run one
instruction more than it had by then.

`stop_checkpoint(start, end=None, op=CHECK_EXEC, memspace=0, condition=None)`
returns a stop-on-hit checkpoint, installed disabled once per connection and
key; `with bm.enabled(cp, ...):` arms checkpoints for a block. Neither
resumes the CPU:

```python
done, failed = bm.stop_checkpoint(0xC100), bm.stop_checkpoint(0xC200)
with bm.enabled(done, failed):
    hit = bm.wait_for_checkpoints([done.checknum, failed.checknum], timeout=30)
```

A condition compares registers and numbers (`A == $7f`). A memory byte is
`@cpu:($c000)` and is read from main-CPU memory, for a drive's checkpoint
too. A watchpoint's condition sees memory after the access.

`cycle(memspace=0)` is the CPU clock at the start of the last executed
instruction, from CPU history. `run_cycles(count)` steps the main CPU
`remaining // 8` instructions at a time (8 cycles is the longest 6510
instruction) until `cycle()` has advanced by `count`, so it stops at the
first such instruction unless interrupt entry or video DMA lengthens the last
few steps.

## Keys and screen

```python
from vice_driver import wait_for_screen

bm.tap(["LSHIFT", "A"])                  # returns the TapResult once released
bm.type_text("LOAD")
with bm.pressed("CTRL", (7, 7)):         # names or (row, col)
    bm.run_cycles(40_000)
screen = wait_for_screen(bm, lambda screen: screen.contains("READY."), timeout=10)
```

`tap`, `type_text` and `wait_for_screen` wait as `wait_for_state` does and
take its `timeout` and `advance`. A tap still held at the timeout is released
and raises `StateTimeout`. `type_text` taps chord after chord; give it an
`advance` that runs the program through a scan if it must see keys up
between repeats.

## Writing a monitor

`MonitorMixin` holds everything `BinMon` builds from other commands, with no
knowledge of sockets or frames. A class that inherits it and defines its
abstract methods, one command each, is a `Monitor` with the same
`stop_checkpoint`, `enabled`, `run_until_pc`, `wait_for_checkpoint`, `cycle`,
`run_cycles`, `wait_for_disk`, `cpuhistory_get`, `register_names`, `registers`,
`set_registers`, `tap`, `pressed` and `type_text`. It calls
`MonitorMixin.__init__()` and, from its `checkpoint_delete`,
`self._forget(checknum)`; `self._forget()` drops everything cached when it
takes another machine.

## Waiting for state

Use a predicate over RAM, registers or a compound observation. Supply the
instruction address at which the state is valid to take a halted snapshot
on every visit, including the first. The monitor remains stopped on return.

```python
from vice_driver import wait_for_change, wait_for_state

jobs = wait_for_state(
    monitor,
    lambda: monitor.mem_get(0, 5, memspace=1),
    lambda slots: all(job < 128 for job in slots),
    checkpoint=directory_return_pc,
)
previous = monitor.mem_get(cursor, cursor)
monitor.keymatrix_tap(chord)
current = wait_for_change(monitor, lambda: monitor.mem_get(cursor, cursor), previous)
```

Without a checkpoint, reads begin immediately and repeat until the deadline.
On a monitor that keeps the CPU stopped (`auto_resume=False`) something must
run the machine between them: `advance=`, e.g.
`lambda: monitor.run_cycles(20_000)`, or the `read` callback itself. With
neither, every read sees the same state and the wait ends in `StateTimeout`:
at the deadline under the wall clock, and after the first read under a
`MonitorClock`, which stands still while nothing runs the machine.
`StateTimeout.last` holds the last observation, or `None` if no checkpoint
was reached. The deadline is on the monitor's [clock](#clock) and bounds
retries. Give blocking callbacks their own I/O limits. Use
`coverage.measure(action, name, until=predicate)` to include work through
an observable completion condition.

`wait_for_store(monitor, addr, ready, timeout=, memspace=)` returns the byte
at `addr` once it equals an int `ready` or satisfies a predicate, and
`wait_for_byte_change(monitor, addr, previous)` once it differs. The byte is
read with the CPU stopped; if it is not ready the CPU runs to a CHECK_STORE
checkpoint on `addr`, conditional on an int `ready` in main memory, else
re-read at every store. Only CPU stores are seen: sample a device
register with a checkpoint or `Expect.poll_interval`. Afterwards the CPU
runs if the monitor auto-resumes and is stopped otherwise.

`verify(monitor, Expect(addr, want))` is `(ok, last byte)`. It waits on stores
as above for a `Monitor`, samples every `poll_interval` when that is set, and
reads at each execution of `checkpoint` when that is.

## Clock

State wait deadlines, polling intervals in `verify()` and timed sampling
windows in `Coverage.measure()` use the monitor's `clock`, any object with
`monotonic()` and `sleep(seconds)`. `MonitorClock` counts the emulated CPU's
cycles and sleeps by running it with `run_cycles`:

```python
from vice_driver import C64_PAL_HZ, MonitorClock

monitor.clock = MonitorClock(monitor, C64_PAL_HZ)  # or C64_NTSC_HZ
monitor.clock.sleep(0.5)                           # half an emulated second
```

It needs CPU history and leaves the CPU stopped, so use it with
`auto_resume=False`. A monitor without a `clock` uses the wall clock.
`BinMon` socket timeouts and connection retries always do. The
[runs to a stop](#running-to-a-stop) are budgeted on the same clock.

## Testing

```sh
pytest                      # runs unit tests + lint + format gates
pytest --cov-report=html    # open htmlcov/index.html for the line-level report
```

CI enforces:

- `ruff check` (lint)
- `ruff format --check` (format)
- `black --check` (format, redundant with ruff format but explicit)
- `pytest` (unit tests)
- Coverage ≥ 85% over `vice_driver/`
- `pysayme check --behaviour`
- `pytest -m docker tests/integration` against the asid-vice image
  (`VICE_DRIVER_IMAGE` picks another; skipped when Docker or the image is missing)

Run individual gates locally:

```sh
ruff check vice_driver tests
ruff format --check vice_driver tests
black --check vice_driver tests
pytest --cov=vice_driver --cov-fail-under=85
```

## License

Apache 2.0 — see [`LICENSE`](LICENSE).
