"""Local binary monitor transport for a vagrant-moses native machine."""

from __future__ import annotations

import socket
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from importlib import import_module
from typing import Any

from .binmon import HISTORY_MAX, OPCODE, BinMon


@contextmanager
def native_monitor(
    machine: Any = None,
    *,
    history: int = HISTORY_MAX,
    auto_resume: bool = True,
    drives: Mapping[int, tuple[str | None, str | None]] | None = None,
) -> Iterator[BinMon]:
    """Drive a native machine using a private socket pair.

    The server owns the machine until context exit. DRIVE_ATTACH paths refer
    to local files. Closing the client stops execution and flushes disk edits.
    """
    if not 0 <= history <= HISTORY_MAX:
        raise ValueError(f"history must be in 0..{HISTORY_MAX}")
    try:
        server = import_module("vagrant_moses.binmon")
    except ImportError as exc:
        raise ImportError("native automation requires vice-driver[native]") from exc
    if machine is None:
        machine = import_module("vagrant_moses.machine").Machine(backend="native")

    images = {}
    for unit, (model, path) in (drives or {}).items():
        if not 8 <= unit <= 11:
            raise ValueError(f"invalid drive unit {unit}")
        if model is not None:
            machine.attach_drive(unit, model)
        if path:
            images[unit] = path

    local, peer = socket.socketpair()

    def serve() -> None:
        with peer:
            server.serve_client(machine, peer, history=history, local_files=True)

    with local, ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(serve)
        client = BinMon(port=0, auto_resume=auto_resume)
        client._sock = local  # pylint: disable=protected-access
        try:
            client.call_keep_halted(OPCODE.PING)
            for unit, path in images.items():
                client.attach_drive(path, unit=unit)
            yield client
        finally:
            client.close()
            worker.result(timeout=30)
