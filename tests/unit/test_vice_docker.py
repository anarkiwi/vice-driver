"""Unit tests for vice_driver.vice_docker — covers the pure-python
``x64sc_args()`` command-line builder, the ``DiskMount.docker_arg()``
helper, and the container-lifecycle methods (start/stop/logs/
is_running) with ``subprocess.run`` mocked. No real Docker invocation."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from vice_driver import vice_docker
from vice_driver.vice_docker import DiskMount, ViceContainer, ViceContainerError


def test_x64sc_args_defaults() -> None:
    args = ViceContainer().x64sc_args()
    assert "-default" in args
    assert "-binarymonitor" in args
    assert "-binarymonitoraddress" in args
    assert "ip4://0.0.0.0:6502" in args
    assert "-sounddev" in args
    assert args[args.index("-sounddev") + 1] == "dummy"
    # warp=True is the default
    assert "-warp" in args
    # No autostart / silent / sid extras by default
    assert "-autostart" not in args
    assert "-silent" not in args
    assert "-sidextra" not in args
    assert "+drive8truedrive" not in args  # truedrive=True is default


def test_x64sc_args_autostart_path_threaded_through() -> None:
    args = ViceContainer(autostart="/work/foo.d64").x64sc_args()
    assert args[args.index("-autostart") + 1] == "/work/foo.d64"


def test_x64sc_args_silent_and_no_warp() -> None:
    args = ViceContainer(warp=False, silent=True).x64sc_args()
    assert "-warp" not in args
    assert "-silent" in args


def test_x64sc_args_disables_truedrive_when_requested() -> None:
    args = ViceContainer(truedrive=False).x64sc_args()
    assert "+drive8truedrive" in args


def test_x64sc_args_sound_dump_passes_path_via_soundarg() -> None:
    args = ViceContainer(
        sounddev="dump",
        sounddump_path="/work/sound.dump",
    ).x64sc_args()
    assert args[args.index("-sounddev") + 1] == "dump"
    assert "-soundarg" in args
    assert args[args.index("-soundarg") + 1] == "/work/sound.dump"


def test_x64sc_args_sound_dump_without_path_omits_soundarg() -> None:
    # Missing sounddump_path should NOT inject a None or crash.
    args = ViceContainer(sounddev="dump").x64sc_args()
    assert "-soundarg" not in args


def test_x64sc_args_2sid_emits_sid2_address_only() -> None:
    args = ViceContainer(sid_extras=1, sid2_address=0xD420).x64sc_args()
    assert "-sidextra" in args
    assert args[args.index("-sidextra") + 1] == "1"
    assert "-sid2address" in args
    assert args[args.index("-sid2address") + 1] == "0xd420"
    assert "-sid3address" not in args


def test_x64sc_args_3sid_emits_sid3_address() -> None:
    args = ViceContainer(sid_extras=2, sid2_address=0xD420, sid3_address=0xD440).x64sc_args()
    assert args[args.index("-sidextra") + 1] == "2"
    assert args[args.index("-sid3address") + 1] == "0xd440"


def test_x64sc_args_extra_args_appended() -> None:
    args = ViceContainer(extra_args=["-myextra", "1"]).x64sc_args()
    # Extras come after the rest.
    assert args[-2:] == ["-myextra", "1"]


def test_x64sc_args_extra_args_after_autostart() -> None:
    # Both autostart and extra_args set: extra_args still trail autostart.
    args = ViceContainer(autostart="/work/a.d64", extra_args=["-x", "1"]).x64sc_args()
    autostart_i = args.index("-autostart")
    extras_i = args.index("-x")
    assert extras_i > autostart_i


def test_disk_mount_docker_arg_readonly() -> None:
    m = DiskMount("/host/path.d64", "/work/path.d64", read_only=True)
    flag = m.docker_arg()
    assert flag[0] == "-v"
    # second element is "<abs-host>:/work/path.d64:ro"
    spec = flag[1]
    assert spec.endswith(":/work/path.d64:ro")


def test_disk_mount_docker_arg_writable_default() -> None:
    m = DiskMount("/host/p.d64", "/work/p.d64")
    spec = m.docker_arg()[1]
    assert spec.endswith(":/work/p.d64:rw")


def test_vice_container_generates_unique_name_when_unset() -> None:
    a = ViceContainer()
    b = ViceContainer()
    assert a.name is not None
    assert b.name is not None
    # Two distinct constructions should produce two distinct names.
    assert a.name != b.name


def test_vice_container_name_respected_when_set() -> None:
    c = ViceContainer(name="my-container")
    assert c.name == "my-container"


# ---- lifecycle tests with subprocess + which mocked -------------------------


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> Any:
    """Build a CompletedProcess-shaped object the start/stop methods accept."""
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.fixture
def mock_docker(monkeypatch: pytest.MonkeyPatch) -> dict[str, list]:
    """Patch shutil.which + subprocess.run so the container lifecycle
    methods run end-to-end without invoking Docker. Returns a dict whose
    'calls' key collects every subprocess.run argv for inspection."""
    monkeypatch.setattr(vice_docker.shutil, "which", lambda _b: "docker")

    state: dict[str, list] = {"calls": [], "responses": []}

    def fake_run(cmd, **kwargs):  # noqa: ARG001
        state["calls"].append(cmd)
        if state["responses"]:
            return state["responses"].pop(0)
        return _completed(stdout="fake-container-id-abcdef\n")

    monkeypatch.setattr(vice_docker.subprocess, "run", fake_run)
    return state


def test_start_invokes_docker_run_with_expected_args(mock_docker: dict[str, list]) -> None:
    c = ViceContainer(name="probe", binmon_port=6712, autostart="/work/disk.d64")
    c.start()
    assert c.container_id == "fake-container-id-abcdef"
    [run_cmd] = mock_docker["calls"]
    assert run_cmd[:4] == ["docker", "run", "-d", "--rm"]
    assert "probe" in run_cmd
    assert "6712:6502" in run_cmd
    # x64sc_args are appended after the image name.
    assert "-autostart" in run_cmd
    assert "/work/disk.d64" in run_cmd
    # No --entrypoint override by default.
    assert "--entrypoint" not in run_cmd


def test_start_passes_entrypoint_override(mock_docker: dict[str, list]) -> None:
    c = ViceContainer(
        image="anarkiwi/headlessvice:latest",
        entrypoint="x64sc",
    )
    c.start()
    [run_cmd] = mock_docker["calls"]
    # --entrypoint must precede the image so docker treats it as a
    # ``docker run`` flag rather than passing it as container argv.
    image_idx = run_cmd.index("anarkiwi/headlessvice:latest")
    ep_idx = run_cmd.index("--entrypoint")
    assert ep_idx < image_idx
    assert run_cmd[ep_idx + 1] == "x64sc"
    # The trailing flags must still be the x64sc_args, not consumed by the
    # entrypoint pair.
    assert "-binarymonitor" in run_cmd[image_idx + 1 :]


def test_start_omits_entrypoint_when_none(mock_docker: dict[str, list]) -> None:
    ViceContainer().start()
    [run_cmd] = mock_docker["calls"]
    assert "--entrypoint" not in run_cmd


def test_default_image_is_published_dockerhub_image() -> None:
    assert ViceContainer().image == "anarkiwi/asid-vice:latest"


def test_start_prepends_emulator_binary_when_no_entrypoint(
    mock_docker: dict[str, list],
) -> None:
    # The published image's ENTRYPOINT is the Xvfb wrapper (execs its argv),
    # so the emulator binary must directly follow the image name and precede
    # the flags.
    ViceContainer(image="anarkiwi/asid-vice:latest").start()
    [run_cmd] = mock_docker["calls"]
    image_idx = run_cmd.index("anarkiwi/asid-vice:latest")
    assert run_cmd[image_idx + 1] == "x64sc"
    assert run_cmd.index("x64sc") < run_cmd.index("-binarymonitor")


def test_start_emulator_override_is_prepended(mock_docker: dict[str, list]) -> None:
    ViceContainer(emulator="x128").start()
    [run_cmd] = mock_docker["calls"]
    assert "x128" in run_cmd
    assert run_cmd.index("x128") < run_cmd.index("-binarymonitor")
    assert "x64sc" not in run_cmd


def test_start_entrypoint_override_does_not_prepend_emulator(
    mock_docker: dict[str, list],
) -> None:
    # With an explicit entrypoint the flags are that entrypoint's argv, so
    # the image is followed directly by the first x64sc_args flag.
    ViceContainer(image="anarkiwi/headlessvice:latest", entrypoint="x64sc").start()
    [run_cmd] = mock_docker["calls"]
    image_idx = run_cmd.index("anarkiwi/headlessvice:latest")
    assert run_cmd[image_idx + 1] == "-default"


def test_start_passes_disk_mounts(mock_docker: dict[str, list]) -> None:
    c = ViceContainer(
        mounts=[DiskMount("/host/x.d64", "/work/x.d64", read_only=True)],
    )
    c.start()
    [run_cmd] = mock_docker["calls"]
    # The -v <mount> pair must appear in the docker argv.
    assert "-v" in run_cmd
    spec_i = run_cmd.index("-v") + 1
    assert run_cmd[spec_i].endswith(":/work/x.d64:ro")


def test_start_refuses_double_start(mock_docker: dict[str, list]) -> None:
    c = ViceContainer()
    c.start()
    with pytest.raises(ViceContainerError, match="already started"):
        c.start()


def test_start_raises_when_docker_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vice_docker.shutil, "which", lambda _b: None)
    c = ViceContainer()
    with pytest.raises(ViceContainerError, match="not on PATH"):
        c.start()


def test_start_raises_on_docker_run_failure(
    monkeypatch: pytest.MonkeyPatch, mock_docker: dict[str, list]
) -> None:
    def fail_run(cmd, **kwargs):  # noqa: ARG001
        mock_docker["calls"].append(cmd)
        raise subprocess.CalledProcessError(
            returncode=125, cmd=cmd, output="", stderr="port in use"
        )

    monkeypatch.setattr(vice_docker.subprocess, "run", fail_run)
    c = ViceContainer()
    with pytest.raises(ViceContainerError, match="port in use"):
        c.start()


def test_pull_runs_pull_before_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vice_docker.shutil, "which", lambda _b: "docker")
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):  # noqa: ARG001
        calls.append(cmd)
        return _completed(stdout="cid\n")

    monkeypatch.setattr(vice_docker.subprocess, "run", fake_run)
    c = ViceContainer(pull=True)
    c.start()
    assert calls[0][:2] == ["docker", "pull"]
    assert calls[1][:2] == ["docker", "run"]


def test_stop_invokes_docker_stop_and_clears_id(mock_docker: dict[str, list]) -> None:
    c = ViceContainer()
    c.start()
    c.stop()
    # First call was `docker run`, second is `docker stop`.
    assert mock_docker["calls"][-1][:3] == ["docker", "stop", "-t"]
    assert c.container_id is None


def test_stop_is_noop_when_not_started(mock_docker: dict[str, list]) -> None:
    c = ViceContainer()
    c.stop()
    assert mock_docker["calls"] == []


def test_is_running_returns_false_when_not_started(mock_docker: dict[str, list]) -> None:
    assert ViceContainer().is_running() is False
    assert mock_docker["calls"] == []  # no docker call when no container_id


def test_is_running_parses_inspect_output(mock_docker: dict[str, list]) -> None:
    c = ViceContainer()
    c.start()
    mock_docker["responses"].append(_completed(stdout="true\n"))
    assert c.is_running() is True
    mock_docker["responses"].append(_completed(stdout="false\n"))
    assert c.is_running() is False


def test_logs_returns_concatenated_stdout_and_stderr(mock_docker: dict[str, list]) -> None:
    c = ViceContainer()
    c.start()
    mock_docker["responses"].append(_completed(stdout="out\n", stderr="err\n"))
    assert c.logs() == "out\nerr\n"


def test_logs_empty_when_not_started() -> None:
    assert ViceContainer().logs() == ""


def test_context_manager_starts_and_stops(mock_docker: dict[str, list]) -> None:
    with ViceContainer() as c:
        assert c.container_id is not None
    # Container ID cleared after stop.
    assert c.container_id is None
    # Both run + stop were issued.
    cmds = [c[1] for c in mock_docker["calls"]]
    assert "run" in cmds
    assert "stop" in cmds


# ---- drive bench options, port discovery, host modes ------------------------


class FakeDocker:
    """A runner standing in for subprocess.run: records argv, answers by subcommand."""

    def __init__(self, port_out: str = "127.0.0.1:49153\n") -> None:
        self.calls: list[list[str]] = []
        self.port_out = port_out

    def __call__(self, cmd: list[str], **kwargs: Any) -> Any:
        self.calls.append(cmd)
        if cmd[1] == "port":
            return _completed(stdout=self.port_out)
        if cmd[1] == "wait" and kwargs.get("timeout") == 0:
            raise subprocess.TimeoutExpired(cmd, 0)
        return _completed(stdout="cid\n")

    def run_cmd(self) -> list[str]:
        return next(c for c in self.calls if c[1] == "run")


@pytest.fixture
def docker_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vice_docker.shutil, "which", lambda _b: "docker")
    monkeypatch.delenv(vice_docker.HOST_ENV, raising=False)


def _flag(args: list[str], flag: str) -> str:
    return args[args.index(flag) + 1]


def test_bench_args_drives_history_seed_sound_and_extra(tmp_path: Any) -> None:
    image = tmp_path / "work.d81"
    image.write_bytes(b"\0")
    c = ViceContainer(
        drives={8: ("1581", str(image)), 10: ("1541", None)},
        history_lines=1234,
        seed=1,
        sound=False,
        logcolorize=False,
        warp=False,
        extra_args=["-ntsc"],
    )
    args = c.x64sc_args()
    assert _flag(args, "-monchislines") == "1234"
    assert _flag(args, "-seed") == "1"
    assert "+sound" in args and "+logcolorize" in args and "-warp" not in args
    assert [_flag(args, f"-drive{u}type") for u in (8, 9, 10, 11)] == ["1581", "0", "1541", "0"]
    assert "-drive8truedrive" in args and _flag(args, "-drive8idle") == "0"
    assert "-drive10truedrive" in args and "-10" not in args
    assert "-drive9truedrive" not in args
    assert _flag(args, "-8") == "/vice/drive8/work.d81"
    assert args[-1] == "-ntsc"


def test_bench_args_absent_by_default() -> None:
    args = ViceContainer(logcolorize=True).x64sc_args()
    assert "-logcolorize" in args
    for flag in ("-drive8type", "-monchislines", "-seed", "+sound"):
        assert flag not in args


@pytest.mark.usefixtures("docker_on_path")
def test_drive_images_are_mounted_read_write(tmp_path: Any) -> None:
    image = tmp_path / "a.d64"
    image.write_bytes(b"\0")
    docker = FakeDocker()
    ViceContainer(drives={9: ("1541", str(image))}, runner=docker).start()
    run = docker.run_cmd()
    assert f"{image}:/vice/drive9/a.d64:rw" in run


@pytest.mark.parametrize(
    ("drives", "match"),
    [
        ({12: ("1541", None)}, "not 8..11"),
        ({8: ("1540", None)}, "unknown drive model"),
        ({8: ("1581", "/nonexistent/x.d81")}, "does not exist"),
    ],
)
@pytest.mark.usefixtures("docker_on_path")
def test_bad_drives_are_refused_before_docker_runs(drives: Any, match: str) -> None:
    docker = FakeDocker()
    with pytest.raises(ViceContainerError, match=match):
        ViceContainer(drives=drives, runner=docker).start()
    assert docker.calls == []


def test_drive_image_path_needs_an_image() -> None:
    with pytest.raises(ViceContainerError, match="no image"):
        ViceContainer(drives={8: ("1581", None)}).drive_image_path(8)


@pytest.mark.usefixtures("docker_on_path")
def test_workdir_must_exist_and_home_stays_in_the_container(tmp_path: Any) -> None:
    docker = FakeDocker()
    with pytest.raises(ViceContainerError, match="workdir"):
        ViceContainer(workdir=str(tmp_path / "missing"), runner=docker).start()
    ViceContainer(workdir=str(tmp_path), runner=docker).start()
    run = docker.run_cmd()
    assert f"{tmp_path}:/vice/work:rw" in run
    assert _flag(run, "--tmpfs") == "/vice/home" and _flag(run, "-e") == "HOME=/vice/home"
    assert not any(a.startswith("HOME=/vice/work") for a in run)


@pytest.mark.usefixtures("docker_on_path")
def test_picked_port_is_published_on_loopback_and_read_back() -> None:
    docker = FakeDocker("0.0.0.0:49160\n[::]:49160\n")
    c = ViceContainer(binmon_port=None, runner=docker)
    with pytest.raises(ViceContainerError, match="before start"):
        c.binmon_address()
    c.start()
    assert _flag(docker.run_cmd(), "-p") == "127.0.0.1::6502"
    assert docker.calls[-1] == ["docker", "port", "cid", "6502/tcp"]
    assert c.binmon_address() == ("127.0.0.1", 49160)
    c.stop()
    assert c.published_port is None


@pytest.mark.usefixtures("docker_on_path")
def test_explicit_port_is_honoured() -> None:
    docker = FakeDocker()
    c = ViceContainer(binmon_port=7000, runner=docker)
    c.start()
    assert _flag(docker.run_cmd(), "-p") == "7000:6502"
    assert [cmd[1] for cmd in docker.calls] == ["run"]
    assert c.binmon_address() == ("127.0.0.1", 7000)


@pytest.mark.usefixtures("docker_on_path")
def test_host_from_env_publishes_on_all_interfaces(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(vice_docker.HOST_ENV, "172.17.0.1")
    docker = FakeDocker("0.0.0.0:49161\n")
    c = ViceContainer(binmon_port=None, runner=docker)
    c.start()
    assert _flag(docker.run_cmd(), "-p") == "0.0.0.0::6502"
    assert c.binmon_address() == ("172.17.0.1", 49161)
    assert ViceContainer(binmon_host="dockerhost", binmon_port=1).binmon_address()[0] == (
        "dockerhost"
    )


@pytest.mark.usefixtures("docker_on_path")
def test_publish_address_override() -> None:
    docker = FakeDocker()
    ViceContainer(binmon_port=None, publish_address="10.0.0.2", runner=docker).start()
    assert _flag(docker.run_cmd(), "-p") == "10.0.0.2::6502"


@pytest.mark.usefixtures("docker_on_path")
def test_network_mode_connects_by_name_without_publishing() -> None:
    docker = FakeDocker()
    c = ViceContainer(name="bench", network="testnet", binmon_port=None, runner=docker)
    c.start()
    run = docker.run_cmd()
    assert _flag(run, "--network") == "testnet" and "-p" not in run
    assert [cmd[1] for cmd in docker.calls] == ["run"]
    assert c.binmon_address() == ("bench", 6502)


@pytest.mark.usefixtures("docker_on_path")
def test_unreadable_port_stops_the_container() -> None:
    docker = FakeDocker("")
    c = ViceContainer(binmon_port=None, runner=docker)
    with pytest.raises(ViceContainerError, match="no binmon port"):
        c.start()
    assert docker.calls[-1][1] == "stop" and c.container_id is None


@pytest.mark.usefixtures("docker_on_path")
def test_wait_reports_exit_or_timeout() -> None:
    docker = FakeDocker()
    c = ViceContainer(runner=docker)
    assert c.wait() is True
    c.start()
    assert c.wait(5.0) is True
    assert docker.calls[-1] == ["docker", "wait", "cid"]
    assert c.wait(0) is False


def test_cleanup_limits_removal_to_own_and_dead_in_namespace(monkeypatch):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(
            cmd, 0, stdout=f"own {vice_docker.os.getpid()}\nlive 1\norphan 99999999\nunknown\n"
        )

    monkeypatch.setattr(subprocess, "run", run)
    ViceContainer.kill_stale("test:image")
    assert "ancestor=test:image" in calls[0]
    assert f"label=org.anarkiwi.vice-driver.scope={vice_docker._scope()}" in calls[0]
    assert calls[1] == ["docker", "rm", "-f", "own", "orphan"]
    monkeypatch.setattr(vice_docker, "_scope", lambda: None)
    ViceContainer.kill_stale("test:image")
    assert len(calls) == 2


def test_bridge_lookup(monkeypatch):
    def run(cmd, **kwargs):
        if cmd[-1] == "missing":
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="172.17.0.3\n")

    monkeypatch.setattr(subprocess, "run", run)
    assert ViceContainer.bridge_ip("running") == "172.17.0.3"
    assert ViceContainer.bridge_ip("missing") is None
