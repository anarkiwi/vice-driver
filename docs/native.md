# Local C64 automation

Install the native extra with `pip install 'vice-driver[native]'`.
Both backends expose the same `BinMon` client. Select `backend="vice"`
(the default) for Docker or `backend="native"` for vagrant-moses on Linux.

```python
from vice_driver import Vice

with Vice(backend="native") as vm:
    vm.mon.mem_set(0xC000, bytes.fromhex("a9 41 8d 00 04 4c 05 c0"))
    vm.set_registers(0, pc=0xC000)
    assert vm.run_until(0, 0xC005, timeout=5)
    assert vm.mon.mem_get(0x0400, 0x0400) == b"A"
```

Checkpoint conditions on the local machine take one comparison. They name a
main-memory byte `@cpu:($c000)` as VICE does, the form `wait_for_store` and
`verify` use, which needs vagrant-moses 0.63.0.

`Vice` keeps the CPU stopped between calls. For applications that use
keyboard taps and inspect the screen while the CPU runs, pass a prepared
C64 to `native_monitor`. This enables auto-resume after commands.

```python
from vice_driver import native_monitor, parse_screen_response

with native_monitor(machine) as monitor:
    screen = parse_screen_response(monitor.screen_get())
    print(screen.lines()[0])
```

A local session has no TCP port or container. The monitor owns the machine
until context exit. It can access files on the local host. Use trusted
clients and working copies of disks. Context exit stops the server and
flushes modified host images. Provide drive models in the `drives` argument
when attaching new drives. Specify `None` for the model when mounting a
file in an existing drive. New drives require DOS ROMs.

The default local machine uses stub ROMs. Supply a configured
`native_machine` to `Vice` for real ROMs, another video clock or previously
loaded applications. CPU history retains up to 65,535 entries per CPU.
See [native monitor commands](https://github.com/anarkiwi/vagrant-moses/blob/main/docs/binmon.md)
for supported commands. Use Docker for C128, VICE resources, framebuffer
capture and VICE snapshots.

To run the same CPU and application client checks against both backends,
install `.[dev,native]`, `defmon-driver` and `sidwizard-driver`. Pull
`anarkiwi/asid-vice:latest` and run
`pytest -n auto --dist=worksteal tests/integration --no-cov`.
The client check uses a matrix-scanning fixture that requires no editor binaries.

## Editor sessions

For native sessions with original release disks, set `SIDWIZARD_D64` to
the SID-Wizard 1.94 disk 1 image and `DEFMON_D64` to defMON 20201008.
Run `pytest -n auto --dist=worksteal tests/integration/test_editors.py --no-cov`.
These optional tests start the first PRG through BASIC with real ROMs.
They check SID-Wizard's menu and live SWM1 header, and verify that
defMON displays its voice editor and samples the injected RUN/STOP key.
