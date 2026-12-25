# Changelog

All notable changes to `vice-driver` are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
this project uses semantic-versioning-ish tags but the v0.x line is
still pre-stable.

## [0.15.0]

### Added

- `MonitorMixin`: the methods `BinMon` derives from its primitive commands, for any monitor to inherit. `BinMon` inherits it.
- `vice_driver.protocol`: the constants, errors and records that were defined in `vice_driver.binmon`, which still exports them, and `parse_cpuhistory()`.

- `attach_drive(..., wait=True)`, `flush_drive(..., wait=True)` and `wait_for_disk(unit)` run the machine until the drive can read the attached disk, `DRIVE_ATTACH_DELAY` cycles of the drive's clock.
- `run_cycles(count, timeout, memspace)` counts the cycles of any CPU with history.

### Changed

- The `timeout` of `run_until()`, `run_until_pc()`, `wait_for_checkpoints()` and `wait_for_checkpoint()` is a budget on the monitor's clock: emulated seconds under a `MonitorClock`, wall seconds as before otherwise. A run still short of it is taken up again while the clock moves.
- `run_cycles()` takes up a step that outlasts `timeout` as long as the cycle counter moved, and raises `BinmonTimeout` only when it did not. A clock that stands through a finished step raises `BinmonError`.
- `wait_for_store()` and `verify()` state an exact main-memory byte as `@cpu:($addr) == $value` only. A monitor that refuses it raises `BinmonError`. `state.BYTE_CONDITIONS` is `state.BYTE_CONDITION`.
- The `native` extra requires vagrant-moses 0.63.0, which reads that form.
- `wait_for_state()` raises `StateTimeout` when a direct read with no `advance` leaves the monitor's clock where it was, since its deadline could not arrive.
- `binmon._matrix_keys` is `protocol.matrix_keys`.

### Fixed

- `advance_instructions()` that timed out left VICE holding the rest of its count, which stopped the next run early. It now spends the count with a step of one instruction before raising `BinmonTimeout`.

## [0.14.1]

### Fixed

- `wait_for_state()` on a monitor that keeps the CPU stopped retries until its deadline again, so a `read` that runs the machine itself works as in 0.13.0. `StateStalled` is removed.

## [0.14.0]

### Added

- `BinMon.stop_checkpoint()` and `BinMon.enabled()`: cached, disabled stop checkpoints for any range, operation, memspace and condition, armed for a block.
- `BinMon.cycle()`, `BinMon.run_cycles()` and `MonitorClock`: emulated time on a real emulator. `C64_PAL_HZ` and `C64_NTSC_HZ`.
- `wait_for_store()` and `wait_for_byte_change()`: wait for a byte at a CHECK_STORE checkpoint, conditional on the value where the monitor supports it.
- `BinMon.tap()`, `pressed()` and `type_text()`, and `wait_for_screen()`.
- `BinMon.register_names()`, `registers()` and `set_registers()`. `REGISTER_IDS` is in `vice_driver.binmon`; `vice_driver.history` re-exports it.
- `Monitor`, the protocol waits, `verify()` and `Coverage` are typed against.
- `BinmonTimeout`, a `BinmonError` and a `TimeoutError`, and `BinMon.from_socket()`.
- `StateStalled`, a `StateTimeout`, when a monitor that keeps the CPU stopped is polled with no `advance` and no checkpoint.

### Changed

- `connect()` returns after the monitor answers a PING, bounded in all by `attempts * retry_delay`. The PING stops the CPU; with `auto_resume` it is resumed.
- `run_until_pc()`, `wait_for_checkpoint()`, `wait_for_checkpoints()` stop the CPU and raise `BinmonTimeout` on timeout, as `run_until()` stops it and returns `False`. A stop at another checkpoint or a JAM raises `BinmonError` at once from all three.
- Only events after a resume's acknowledgement end a wait, so a stop or hit reported before it is not taken for the wait's own.
- `advance_instructions()` returns when the step has stopped, and raises on a JAM, a stop checkpoint or a timeout. Its count is 1..65535.
- `run_until()` keeps its checkpoint, disabled, for the next call.
- `verify()` without `poll_interval` or `checkpoint` waits on stores to the byte on a `Monitor`. It sees CPU stores only; a stop at another checkpoint during it raises `BinmonError`.
- State wait deadlines are on the monitor's clock, as polling intervals were.
- Events read during waits and `checkpoint_list()` reach `on_event`.
- `with BinMon.from_socket(...)` keeps the given socket; `with BinMon(...)` connects as before.

### Fixed

- A socket timeout inside a frame no longer drops the bytes already read.
- Timeouts of `call()` and `checkpoint_list()` raise `BinmonTimeout`, not a bare `socket.timeout`.
- `condition_set()` documents the memory operand each monitor accepts.

## [0.13.0]

- Add predicate and change waits with optional CPU or drive execution checkpoints and a stepping callback for paused machines.
- Support checkpoint and memory space selection in Expect. Default verification and action coverage no longer delay between observations. Explicit sampling intervals remain available.
- Allow coverage measurement through an observable completion predicate.

## [0.12.0]

### Added

- Time `verify()` and `ActionCoverage` waits with the monitor's `clock`, an object with `monotonic()` and `sleep()`. `BinMon(clock=...)` sets it and `vice_driver.clock_of(monitor)` reads it. The default is the wall clock.

## [0.11.1]

### Fixed

- Synchronize the C128 write-back check with the 1581 track cache on VICE 3.11 and document when guest writes reach the image.

## [0.11.0]

### Added

- Run `Vice(backend="native")` or `native_monitor(machine)` through the optional vagrant-moses backend.
- Run shared execution and tracker client checks on native and Docker backends.

## [0.10.0]

### Added

- Read and write revice RBT1 bus traces with `vice_driver.bustrace` and the numpy extra.

## [0.9.0]

### Added

- Expose the C64 keyboard matrix, aliases and KERNAL PETSCII codes through `vice_driver.keys.MATRIX`.

## [0.8.1]

### Fixed

- Decode stock VICE DISPLAY_GET responses with a 13-byte header. VICE 3.10
  omits the final four pixels from the wire. The driver sets those pixels to
  index zero and reports their count in `DisplaySnapshot.padded_pixels`.

## [0.8.0]

### Added

- BinMon supports multi-checkpoint waits, snapshots and rendered recording controls.
- ViceContainer supports bridge address lookup and cleanup scoped by image, boot and PID namespace.

## [0.7.1] — private emulator HOME

### Fixed

- The emulator's HOME is a tmpfs inside the container (`/vice/home`), not the
  `workdir`, so VICE no longer creates root-owned `.config` and `.cache` in a
  bind-mounted host directory. `workdir` is mounted at `/vice/work` only.

### Documented

- An exec checkpoint at the PC an emulator resumes at is not hit by that
  instruction.

## [0.7.0] — drive bench in Docker

### Added

- `vice_driver.vice.Vice`: a stopped emulator container with a connected
  `BinMon` (`auto_resume=False`), true drive emulation on units 8-11, sound off
  and seed 1. `names(space)`, `registers(space)` and `set_registers(space, **regs)`
  by register name, `history(space, count)`, `clock(space)`,
  `run_until(space, addr, timeout)`; `close()` quits, so images are written back.
  `memspace(unit)`, `DRIVE_HZ`, `DRIVE_TYPE`.
- `ViceContainer`: `drives={unit: (model, image)}` (images mounted read-write,
  refused if missing), `history_lines`, `seed`, `sound`, `logcolorize`,
  `binmon_port=None` (Docker picks the port; `published_port` after `start()`),
  `binmon_host` / `$VICE_DRIVER_HOST`, `publish_address`, `network`, `workdir`,
  `runner` (the subprocess.run used for docker), `binmon_address()`, `wait()`.
- `BinMon.registers_available(memspace)` (0x83), `keyboard_feed(text)` (0x72),
  `vice_info()` (0x85), `quit()` (0xBB), `cpuhistory_raw(count, memspace)`,
  `connected`, and `run_until(target, memspace, timeout) -> bool`: a stop-on-hit
  checkpoint on any CPU, False on another stop or a timeout (then stopped).
- `vice_driver.history` (extra `vice-driver[numpy]`): `HISTORY_DTYPE`,
  `parse_history(body, names)`, `cpuhistory_array`, `operands`, `accesses`,
  `ABSOLUTE`, `LOADS`, `STORES`, `HISTORY_MAX`.
- A `docker` pytest marker and CI job running the emulator tests in Docker;
  a pysayme CI job.

### Changed

- `checkpoint_set` sends asid-vice's `silent` byte only when `silent=True`, so
  stock VICE gets the standard 9-byte body.
- `run_until_pc` and `wait_for_checkpoint` raise `BinmonError` on a timeout
  where a socket timeout used to escape.
- Linux only: the macOS classifier is gone.

## [0.6.0] — named banks + full 64K memory reads

### Fixed

- `mem_get(start, end)` across the full 64K (e.g. `mem_get(0, 0xFFFF)`)
  silently returned `b""` because the protocol's response length field is a
  u16 that wraps to 0 for a 65536-byte body (the body itself is sent in
  full). The byte count is now taken from the request (`end - start + 1`)
  rather than that field, and a body whose size doesn't match is now an
  explicit error instead of a silent short read. A request with `start`
  greater than `end` is now rejected on the client side.

### Added

- `BinMon.banks_available() -> dict[str, int]` — opcode 0x82, which was
  previously exposed but had no wrapper. Returns the named memory banks for
  the C64, e.g. `{"default": 0, "cpu": 0, "ram": 1, "rom": 2, "io": 3,
  "cart": 4}`.
- `mem_get` and `mem_set` now accept `bank=` as either a bank number or a
  bank name (e.g. `bank="ram"`). Names are resolved via
  `banks_available()` and cached per connection, so dumping an unpacked
  image no longer requires hard-coding the bank number (previously bank 1
  for RAM under ROM/IO on x64sc).

## [0.5.0] — halted checkpoint installs

### Fixed

- `run_until_pc` installed a fresh temporary checkpoint per call. `CHECKPOINT_SET`
  delivered to a RUNNING machine is only serviced at the next vsync poll
  (`monitor_check_binary`, once per emulated frame), so the install landed on a
  host-timed frame boundary and could miss the frame it was meant to catch —
  measured in an instrumented emulator as 37 misses per 1655 stops, each costing one
  emulated frame. Checkpoints are now cached per target and toggled while the CPU is
  halted, making the arm synchronous.

### Added

- `wait_for_checkpoint(checknum, timeout)` — resume and wait on an already-installed
  checkpoint, for callers stepping the same address repeatedly.

## [0.4.1] — checkpoint-scoped run_until_pc wait

### Fixed

- `run_until_pc` accepted a hit event from ANY checkpoint, so a stale event from a
  previous call satisfied the current wait and returned with the CPU still running;
  the next command then halted it at a host-timing-dependent point. The wait now
  matches its own checknum. This narrows but does not close reproducible stepping:
  `run_until_pc` still occasionally advances two frames instead of one. After a hit the
  CPU halts at a PC other than the checkpoint address; that stop point is reproducible
  for a given machine state, so it is not a host-timing race, and the residual is
  unexplained (not a wall-clock timeout, and present with warp off).

## [0.4.0] — published X11 image

### Changed

- `ViceContainer.image` now defaults to the published
  `anarkiwi/asid-vice:latest` (was the locally built `asid-vice:latest`).
  That image is the full GTK3 (X11) build whose ENTRYPOINT is an `Xvfb`
  wrapper (`exec "$@"`), so `start()` now prepends the emulator binary to
  the flags; binmon driving still needs no host X server. New
  `ViceContainer.emulator` field (default `x64sc`) selects the binary —
  set it to `x128`, `xvic`, etc. An explicit `entrypoint=` override still
  suppresses the prepend for shell-entrypoint images.

## [0.3.2] — video recording

### Added

- `BinMon.video_record(path)` / `BinMon.video_stop()` — opcode 0x79
  wrappers driving VICE's native ZMBV movie recorder: lossless video
  inside an AVI container, no external ffmpeg dependency. Recording
  forces warp mode off (VICE skips encoding while warping);
  `video_stop()` finalizes the file and restores the prior warp state.

## [0.3.0] — display framebuffer grab

### Added

- `vice_driver.display` — DISPLAY_GET / PALETTE_GET parsing and true-colour
  framebuffer extraction. `parse_display_response` / `parse_palette_response`
  decode the responses; `DisplaySnapshot.to_rgb()` / `.save_png()` render the
  frame (optionally cropping the border); `write_png()` is a standalone
  stdlib-only PNG encoder. Captures VICE's own rendered display — border,
  sprites, raster/FLD effects, any video mode — unlike the text-only
  SCREEN_GET path, and keeps the package dependency-free (uses `zlib`).
- `BinMon.display_get()` / `BinMon.palette_get()` — opcode wrappers for
  0x84 / 0x91.

## [0.2.0] — entrypoint override

### Added

- `ViceContainer.entrypoint` field. When set, passed through to
  `docker run --entrypoint`. Enables driving images whose default
  `ENTRYPOINT` is not `x64sc` (e.g. `anarkiwi/headlessvice`, whose
  default entrypoint is `/bin/bash`).

## [0.1.0] — initial release

### Added

- `vice_driver.binmon` — asid-vice binary-monitor wire client. Single
  TCP socket per connection, request/response matching by id,
  asynchronous event surface (STOPPED / RESUMED / JAM). Wraps every
  documented opcode: mem_get / mem_set, registers_get / registers_set,
  exit / advance, checkpoint set / list / delete / toggle,
  cpuhistory_get, palette_get, keymatrix_tap / set / get, screen_get.
- `vice_driver.keys` — C64 key-matrix table mirroring asid-vice's
  ``mon_keymatrix.c``. Case-insensitive lookup with alias support
  (SHIFT→LSHIFT, BACKSPACE→DEL, etc.). ``canonical_name(name)`` for
  alias normalisation. ``text_to_chords(text)`` converts a printable
  ASCII string to a sequence of key-name chords.
- `vice_driver.screen` — ``SCREEN_GET`` response parser, screencode →
  PETSCII → ASCII conversion, ``ScreenSnapshot`` with ``text()``,
  ``find_text()``, ``contains()`` helpers.
- `vice_driver.vice_docker` — ``ViceContainer`` context manager and
  ``DiskMount`` dataclass. Spawns a one-shot asid-vice container with
  configurable binmon port, sound device + dump path, SID extras
  configuration, warp / silent / truedrive flags, and host disk mounts.
- `vice_driver.coverage` — per-action 6502 code-coverage harness.
  Byte-granular (one CHECK_EXEC per byte) or page-granular (one per
  256-byte page) installation. ``Coverage.measure(action, name)``
  records hit deltas, cpuhistory PCs, and cycle counts; ``ActionCoverage``
  records can be ``aggregate``d across runs.
- `vice_driver.expect` — ``Expect`` dataclass (addr + predicate +
  timeout + poll interval) and ``verify(bm, expect) -> (ok, last_byte)``
  helper for post-action state assertions.

### CI

GitHub Actions workflow runs on every push and PR:

- ``ruff check`` (lint)
- ``ruff format --check`` (format)
- ``black --check`` (format)
- ``pytest --cov=vice_driver --cov-fail-under=85`` (unit tests + 85%
  branch coverage gate)
- Python matrix: 3.10 / 3.11 / 3.12
