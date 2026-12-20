"""Manage the asid-vice Docker container that hosts x64sc + binmon.

The default image is the published ``anarkiwi/asid-vice:latest`` (built
from https://github.com/anarkiwi/asid-vice). It is the full GTK3 (X11)
build, so its ENTRYPOINT is an ``Xvfb`` wrapper (``x11-entrypoint.sh``)
that brings up a virtual X server and then ``exec``s its argv. The
emulator binary must therefore be the first token of that argv, so
:meth:`ViceContainer.start` prepends :attr:`ViceContainer.emulator`
(``x64sc`` by default) ahead of the :meth:`ViceContainer.x64sc_args`
flags. The wrapper needs no host X server; binmon, screen-scrape and
DISPLAY_GET all work headlessly against the virtual framebuffer.

Set ``ViceContainer.entrypoint`` when running against an image whose
ENTRYPOINT should be overridden — e.g. ``anarkiwi/headlessvice``, whose
default entrypoint is ``/bin/bash``, driven with ``entrypoint="x64sc"``.
The string is passed through ``docker run --entrypoint`` and the emulator
binary is *not* prepended: the ``x64sc_args()`` flags become that
entrypoint's argv directly.

This module deliberately uses the docker CLI rather than docker-py so the
harness has no Python dependencies beyond stdlib.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

log = logging.getLogger(__name__)

# Env override of the host the client connects to for a published binmon port.
HOST_ENV = "VICE_DRIVER_HOST"
DEFAULT_HOST = "127.0.0.1"
LOOPBACK = ("127.0.0.1", "localhost", "::1")

# VICE -driveNtype value of each drive model.
DRIVE_TYPE = {"1541": 1541, "1571": 1571, "1581": 1581}
DRIVE_UNITS = (8, 9, 10, 11)

# Container-side directories for drive images, the optional workdir and the
# emulator's HOME, a tmpfs private to the container.
DRIVE_DIR = "/vice/drive{unit}"
WORKDIR = "/vice/work"
HOME = "/vice/home"


_OWNER = "org.anarkiwi.vice-driver.pid"
_SCOPE = "org.anarkiwi.vice-driver.scope"


def _scope() -> str | None:
    """Identify the caller's boot and PID namespace on a shared Docker daemon."""
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        return f"{boot}-{os.stat('/proc/self/ns/pid').st_ino}"
    except OSError:
        return None


def _owner_dead(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_bytes().rpartition(b")")[2].split()
        return bool(state) and state[0] in (b"Z", b"X")
    except FileNotFoundError:
        return True
    except OSError:
        return False


class ViceContainerError(RuntimeError):
    pass


@dataclass
class DiskMount:
    """A host file made available inside the container."""

    host_path: str
    container_path: str
    read_only: bool = False

    def docker_arg(self) -> list[str]:
        flag = "ro" if self.read_only else "rw"
        return ["-v", f"{os.path.abspath(self.host_path)}:{self.container_path}:{flag}"]


@dataclass
class ViceContainer:
    image: str = "anarkiwi/asid-vice:latest"
    # Emulator binary run inside the container. Prepended to x64sc_args()
    # when ``entrypoint`` is None, because the published image's ENTRYPOINT
    # is the Xvfb wrapper, which execs its argv. Override for x128 etc.
    emulator: str = "x64sc"
    # ``docker run --entrypoint`` override. ``None`` => use the image's
    # own ENTRYPOINT (the Xvfb wrapper). Set to ``"x64sc"`` to drive an
    # image such as ``anarkiwi/headlessvice`` whose entrypoint is a shell.
    entrypoint: Optional[str] = None
    # Host port to publish binmon on; None: one Docker picks, read back after start.
    binmon_port: Optional[int] = 6502
    container_binmon_port: int = 6502
    autostart: Optional[str] = None  # container-side path of disk/PRG to autostart
    extra_args: list[str] = field(default_factory=list)
    mounts: list[DiskMount] = field(default_factory=list)
    name: Optional[str] = None  # container name; auto-generated if omitted
    docker_bin: str = "docker"
    container_id: Optional[str] = None
    pull: bool = False  # `docker pull` before run
    warp: bool = True  # -warp (run as fast as possible)
    silent: bool = False  # -silent (suppress VICE startup banner)
    # Stereo SID config. ``sid_extras`` is the number of EXTRA SID chips
    # beyond the always-present SID#1 (VICE's `-sidextra` 0..3); 1 = 2SID.
    # ``sid2_address`` is the base of SID#2 when sid_extras >= 1; the
    # canonical reachable high-byte slots are $D4xx/$D5xx/$DExx/$DFxx,
    # default $D420.
    sid_extras: int = 0
    sid2_address: int = 0xD420
    sid3_address: int = 0xD440  # used only when sid_extras >= 2
    # VICE true drive emulation on drive 8. Default True matches VICE's
    # ``-default`` behaviour. Set False to pass ``+drive8truedrive`` —
    # disk I/O then uses KERNAL traps instead of cycle-accurate 1541
    # emulation, which is faster and less timing-sensitive. Useful when
    # investigating save-flush regressions that smell like TDE timing.
    truedrive: bool = True
    # Sound device override. Default `dummy` means audio silently discarded.
    # `dump` writes a per-SID-write record to ``sounddump_path`` (container
    # path) — use this when you want a deterministic offline record of
    # what VICE wrote to the SID register space.
    sounddev: str = "dummy"
    sounddump_path: Optional[str] = None
    # Units 8..11 as {unit: (model, host image path or None)}. When set, every
    # unit gets -driveNtype (0: off); a model adds true drive emulation, no idle
    # method and the image, mounted read-write so the emulator's writes reach it.
    drives: dict[int, tuple[Optional[str], Optional[str]]] = field(default_factory=dict)
    history_lines: Optional[int] = None  # -monchislines N (CPU history depth)
    seed: Optional[int] = None  # -seed N
    sound: bool = True  # False: +sound
    logcolorize: Optional[bool] = None  # False: +logcolorize, True: -logcolorize
    # Host the client connects to; None: $VICE_DRIVER_HOST, else 127.0.0.1.
    binmon_host: Optional[str] = None
    # Host address the binmon port is published on; None: 127.0.0.1 when the
    # connect host is loopback, else 0.0.0.0 (the client is a sibling container).
    publish_address: Optional[str] = None
    # docker --network: the client reaches the container by name on it, unpublished.
    network: Optional[str] = None
    # Existing host directory mounted read-write at WORKDIR for the caller's files.
    workdir: Optional[str] = None
    # subprocess.run stand-in for every docker call; None: subprocess.run.
    runner: Optional[Callable[..., Any]] = None
    published_port: Optional[int] = None

    def __post_init__(self):
        if self.name is None:
            # monotonic_ns is unique per construction even when two
            # ViceContainer() calls land in the same millisecond — which
            # they will if the harness builds containers in a loop.
            self.name = f"asid-vice-{os.getpid()}-{time.monotonic_ns() % 10**9}"

    def x64sc_args(self) -> list[str]:
        """Full command line for x64sc.

        Docker's `CMD` is REPLACED (not appended to) by anything passed
        after the image on the command line, so we must re-specify every
        flag the default CMD provides — binary monitor binding, sound,
        warp — alongside our own additions."""
        args = [
            "-default",
            "-binarymonitor",
            "-binarymonitoraddress",
            f"ip4://0.0.0.0:{self.container_binmon_port}",
            "-sounddev",
            self.sounddev,
        ]
        if self.sounddev == "dump" and self.sounddump_path is not None:
            args += ["-soundarg", self.sounddump_path]
        if self.warp:
            args.append("-warp")
        if self.silent:
            args.append("-silent")
        if not self.truedrive:
            args.append("+drive8truedrive")
        if self.sid_extras > 0:
            # VICE: -sidextra is the count of EXTRA chips (0..3),
            # -sidNaddress gives each extra chip its base address (high
            # byte typically one of $D4/$D5/$DE/$DF).
            args += [
                "-sidextra",
                str(self.sid_extras),
                "-sid2address",
                f"0x{self.sid2_address:04x}",
            ]
            if self.sid_extras >= 2:
                args += ["-sid3address", f"0x{self.sid3_address:04x}"]
        args += self._bench_args()
        if self.autostart is not None:
            args += ["-autostart", self.autostart]
        if self.extra_args:
            args += list(self.extra_args)
        return args

    def _bench_args(self) -> list[str]:
        """The history, seed, sound, log and per-unit drive flags."""
        args: list[str] = []
        if self.logcolorize is not None:
            args.append("-logcolorize" if self.logcolorize else "+logcolorize")
        if not self.sound:
            args.append("+sound")
        if self.seed is not None:
            args += ["-seed", str(self.seed)]
        if self.history_lines is not None:
            args += ["-monchislines", str(self.history_lines)]
        if not self.drives:
            return args
        for unit in DRIVE_UNITS:
            model, image = self.drives.get(unit, (None, None))
            args += [f"-drive{unit}type", str(DRIVE_TYPE[model] if model else 0)]
            if model:
                args += [f"-drive{unit}truedrive", f"-drive{unit}idle", "0"]
                if image is not None:
                    args += [f"-{unit}", self.drive_image_path(unit)]
        return args

    def drive_image_path(self, unit: int) -> str:
        """The container-side path of unit's image."""
        image = self.drives[unit][1]
        if image is None:
            raise ViceContainerError(f"unit {unit} has no image")
        return f"{DRIVE_DIR.format(unit=unit)}/{os.path.basename(image)}"

    def bench_mounts(self) -> list[DiskMount]:
        """Read-write mounts of the drive images and the workdir, which must exist:
        a missing bind source would be created by the docker daemon, as root."""
        out: list[DiskMount] = []
        for unit in sorted(self.drives):
            if unit not in DRIVE_UNITS:
                raise ViceContainerError(f"unit {unit} is not 8..11")
            model, image = self.drives[unit]
            if model is not None and model not in DRIVE_TYPE:
                raise ViceContainerError(f"unknown drive model {model!r}")
            if model and image is not None:
                if not os.path.isfile(image):
                    raise ViceContainerError(f"drive {unit} image {image} does not exist")
                out.append(DiskMount(str(image), self.drive_image_path(unit)))
        if self.workdir is not None:
            if not os.path.isdir(self.workdir):
                raise ViceContainerError(f"workdir {self.workdir} does not exist")
            out.append(DiskMount(self.workdir, WORKDIR))
        return out

    def _run(self, cmd: list[str], **kwargs: Any) -> Any:
        """Run a docker command through ``runner`` (default subprocess.run)."""
        run: Callable[..., Any] = self.runner or subprocess.run
        return run(cmd, **({"check": False} | kwargs))

    def binmon_address(self) -> tuple[str, int]:
        """The (host, port) a client connects to for binmon."""
        if self.network is not None:
            return str(self.name), self.container_binmon_port
        host = self.binmon_host or os.environ.get(HOST_ENV) or DEFAULT_HOST
        port = self.binmon_port if self.binmon_port is not None else self.published_port
        if port is None:
            raise ViceContainerError("binmon port not known before start()")
        return host, port

    def _publish_args(self) -> list[str]:
        if self.network is not None:
            return ["--network", self.network]
        if self.binmon_port is not None:
            return ["-p", f"{self.binmon_port}:{self.container_binmon_port}"]
        address = self.publish_address
        if address is None:
            host = self.binmon_host or os.environ.get(HOST_ENV) or DEFAULT_HOST
            address = "127.0.0.1" if host in LOOPBACK else "0.0.0.0"
        return ["-p", f"{address}::{self.container_binmon_port}"]

    def _read_published_port(self) -> int:
        """The host port Docker published the binmon port on (``docker port``)."""
        r = self._run(
            [self.docker_bin, "port", str(self.container_id), f"{self.container_binmon_port}/tcp"],
            capture_output=True,
            text=True,
        )
        for line in (r.stdout or "").splitlines():
            port = line.strip().rsplit(":", 1)[-1]
            if port.isdigit():
                return int(port)
        raise ViceContainerError(f"docker port gave no binmon port: {(r.stderr or r.stdout)!r}")

    # ---- lifecycle ------------------------------------------------------

    @staticmethod
    def bridge_ip(container_id: str, log: Callable[[str], None] = print) -> str | None:
        """Get the default Docker bridge address when host port forwarding is unavailable."""
        try:
            result = subprocess.run(
                [
                    "docker",
                    "inspect",
                    "-f",
                    "{{with .NetworkSettings.Networks.bridge}}{{.IPAddress}}{{end}}",
                    container_id,
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )
            return result.stdout.strip() or None
        except (OSError, subprocess.SubprocessError) as exc:
            log(f"bridge lookup failed: {exc}")
            return None

    @staticmethod
    def kill_stale(image: str, log: Callable[[str], None] = print) -> None:
        """Remove this process's containers and orphans in its PID namespace for image."""
        scope = _scope()
        if not scope:
            return
        try:
            listing = subprocess.run(
                [
                    "docker",
                    "ps",
                    "-a",
                    "--no-trunc",
                    "--filter",
                    f"ancestor={image}",
                    "--filter",
                    f"label={_SCOPE}={scope}",
                    "--format",
                    '{{.ID}} {{.Label "' + _OWNER + '"}}',
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )
            ids = []
            for line in listing.stdout.splitlines():
                cid, _, owner = line.partition(" ")
                if owner.isdecimal() and (int(owner) == os.getpid() or _owner_dead(int(owner))):
                    ids.append(cid)
            if ids:
                subprocess.run(
                    ["docker", "rm", "-f", *ids], capture_output=True, check=True, timeout=30
                )
                log(f"removed {len(ids)} stale container(s)")
        except (OSError, subprocess.SubprocessError) as exc:
            log(f"container cleanup failed: {exc}")

    def start(self) -> None:
        if self.container_id is not None:
            raise ViceContainerError("already started")
        if shutil.which(self.docker_bin) is None:
            raise ViceContainerError(f"docker binary {self.docker_bin!r} not on PATH")

        bench = self.bench_mounts()
        if self.pull:
            self._run([self.docker_bin, "pull", self.image], check=True)

        cmd: list[str] = [
            self.docker_bin,
            "run",
            "-d",
            "--rm",
            "--name",
            self.name,  # type: ignore[list-item]
            *self._publish_args(),
        ]
        if scope := _scope():
            cmd += ["--label", f"{_SCOPE}={scope}", "--label", f"{_OWNER}={os.getpid()}"]
        cmd += ["--tmpfs", HOME, "-e", f"HOME={HOME}"]
        if self.entrypoint is not None:
            cmd += ["--entrypoint", self.entrypoint]
        for m in [*self.mounts, *bench]:
            cmd += m.docker_arg()
        cmd += [self.image]
        # The image's own ENTRYPOINT (the Xvfb wrapper) execs its argv, so
        # the emulator binary must lead. When entrypoint is overridden the
        # flags are that entrypoint's argv and no binary is prepended.
        if self.entrypoint is None:
            cmd += [self.emulator]
        cmd += self.x64sc_args()

        log.info("starting container: %s", " ".join(cmd))
        try:
            cid = self._run(cmd, check=True, capture_output=True, text=True).stdout.strip()
        except subprocess.CalledProcessError as e:
            raise ViceContainerError(f"docker run failed: {e.stderr.strip() or e.stdout}") from e
        self.container_id = cid
        log.info("container id: %s", cid)
        if self.network is None and self.binmon_port is None:
            try:
                self.published_port = self._read_published_port()
            except ViceContainerError:
                self.stop()
                raise

    def stop(self, timeout: int = 5) -> None:
        if self.container_id is None:
            return
        try:
            self._run(
                [self.docker_bin, "stop", "-t", str(timeout), self.container_id],
                check=False,
                capture_output=True,
            )
        finally:
            self.container_id = None
            self.published_port = None

    def wait(self, timeout: float = 30.0) -> bool:
        """Wait for the container to exit on its own; False if it still runs."""
        if self.container_id is None:
            return True
        try:
            r = self._run(
                [self.docker_bin, "wait", self.container_id],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return False
        return r.returncode == 0 or "No such container" in (r.stderr or "")

    def is_running(self) -> bool:
        if self.container_id is None:
            return False
        r = self._run(
            [self.docker_bin, "inspect", "-f", "{{.State.Running}}", self.container_id],
            capture_output=True,
            text=True,
        )
        return r.returncode == 0 and r.stdout.strip() == "true"

    def logs(self) -> str:
        if self.container_id is None:
            return ""
        r = self._run(
            [self.docker_bin, "logs", self.container_id],
            capture_output=True,
            text=True,
        )
        return (r.stdout or "") + (r.stderr or "")

    def __enter__(self) -> "ViceContainer":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()
