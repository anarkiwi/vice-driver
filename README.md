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
  cpuhistory, mem_get / mem_set, register get/set and names, keyboard
  feed, VICE info, quit, keymatrix tap + set + get, SCREEN_GET.
- **`vice_driver.keys`** — symbolic C64 key-matrix names (case-insensitive
  with aliases) + ASCII → chord conversion for typing text into programs
  that read the matrix directly.
- **`vice_driver.screen`** — SCREEN_GET response parser + screencode →
  PETSCII → ASCII rendering with `find_text()`.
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
- **`vice_driver.expect`** — `Expect` dataclass + `verify()` polling
  helper for "did this byte change to X within T seconds" assertions.
- **`vice_driver.clock`** — `clock_of(monitor)`: the `clock` those waits
  use, [settable per monitor](#clock) and by default the wall clock.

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
    # Drain the initial halt and resume the CPU.
    bm.exit()

    # ... drive the program: bm.keymatrix_tap, bm.mem_get/set, bm.screen_get ...

    bm.close()
```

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

Without a checkpoint, reads begin immediately. For a paused backend pass
`advance=monitor.exit` or a step callback to advance between reads.
`StateTimeout.last` holds the last observation, or `None` if no checkpoint
was reached. The deadline bounds retries. Give blocking callbacks their
own I/O limits. Use `coverage.measure(action, name, until=predicate)` to
include work through an observable completion condition.

## Clock

Explicit polling intervals in `verify()` and timed sampling windows in
`Coverage.measure()` use the monitor's `clock`, any object
with `monotonic()` and `sleep(seconds)`. Set one when waiting has to run an
emulated machine:

```python
class MachineClock:
    def __init__(self, machine, hz):
        self.machine, self.hz = machine, hz

    def monotonic(self):
        return self.machine.cycle / self.hz

    def sleep(self, seconds):
        self.machine.run(int(seconds * self.hz))

monitor.clock = MachineClock(machine, 985248)  # or BinMon(clock=...)
```

A monitor without a `clock` uses the wall clock. `BinMon` socket timeouts and
connection retries always do.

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
