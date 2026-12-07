"""#633: the tests' consoles listen on a free port, so they pass beside the dev Compose stack,
whose `loopback` holds 8747 (conftest._free_ports)."""
from __future__ import annotations

import socket

from console_server import config
from console_server.app import Console


async def test_a_console_starts_while_8747_and_8748_are_held() -> None:
    held = []
    try:
        for port in (8747, 8748):
            s = socket.socket()
            try:
                s.bind(("127.0.0.1", port))
                s.listen()
                held.append(s)
            except OSError:
                s.close()  # held already (the dev stack): the case this test is about
        c = Console(config.Settings(public_url="http://127.0.0.1:8747", login_off=True, nats_url=""))
        await c.start()
        try:
            assert c._http is not None and c._http.bound_port not in (0, 8747)
        finally:
            await c.stop()
    finally:
        for s in held:
            s.close()
