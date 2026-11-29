"""The session's own part of its NATS name (#163, RT-6.2 step 9, RT-6.34 step 7): taken only
once the client named itself and its roots came, held by one live process per tie, and never
kept for a workspace too broad to key (Fable's read of #412)."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import os
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fakes import FakeBus, FakeRegistrar
from test_nats_port import _settings

from mattermost_ai_agent_bus import server, session_file, stats
from mattermost_ai_agent_bus.nats_port import NatsPort

VARS = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_PROJECT_DIR", "CB_WORKSPACE",
        "OPENCODE_SESSION_ID", "PI_SESSION_ID")


@pytest.fixture(autouse=True)
def _clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    for var in VARS:
        monkeypatch.delenv(var, raising=False)
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.chdir(ws)
    for name, value in (("_roots_dir", None), ("_tie_fd", None), ("_tie_refused", ""),
                        ("_probe_fd", None), ("_nonce_fds", {})):
        monkeypatch.setattr(session_file, name, value, raising=False)  # raising: the test fails, not its setup
    for name, value in (("_client_named", False), ("_handshake_done", False),
                        ("_roots_pending", False), ("_hook_api", None)):
        monkeypatch.setattr(server, name, value, raising=False)
    monkeypatch.setattr(stats, "_client_name", "")
    yield
    _restart()


def _restart() -> None:
    """The process ends: its locks go with it."""
    for fd in session_file._nonce_fds.values():
        os.close(fd)
    session_file._nonce_fds.clear()
    if session_file._tie_fd is not None:
        os.close(session_file._tie_fd)
        session_file._tie_fd = None


async def _next(_ctx: Any) -> None:
    return None


async def _bus_start(monkeypatch: pytest.MonkeyPatch, client: str) -> str:
    """server._nats_start with a NatsPort whose part is still to be taken: the client named
    `client` finishes its handshake while the start waits; the part the bus starts with."""
    inner = FakeBus(FakeRegistrar())
    inner.work_channel_name = "home"
    port = NatsPort(inner, _settings(), ("home",), session_pending=True)  # type: ignore[arg-type]
    started: list[str] = []

    async def bus_client() -> NatsPort:
        return port

    async def start(_client: object) -> None:
        started.append(port._session)

    monkeypatch.setattr(server, "_bus_client", bus_client)
    monkeypatch.setattr(server, "wire_nats", lambda _p: None)
    monkeypatch.setattr(server.compose, "start_nats", start)
    monkeypatch.setattr(server.nobot, "held", lambda: True)
    task = asyncio.create_task(server._nats_start())
    await asyncio.sleep(0.2)
    assert started == []  # the bus waits for the handshake
    await server._note_client(SimpleNamespace(
        method="initialize", params={"clientInfo": {"name": client, "version": "1"}}), _next)
    await server._note_client(SimpleNamespace(
        method="notifications/initialized", params={},
        session=SimpleNamespace(client_capabilities=None)), _next)
    await asyncio.wait_for(task, 5)
    (part,) = started
    assert session_file.NONCE_RE.fullmatch(part)
    return part


async def test_a_non_claude_client_never_takes_the_inherited_claude_sessions_part(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.2 step 9: an OpenCode agent started from a Claude Code session's shell inherits
    CLAUDE_CODE_SESSION_ID; the part is taken only after _name_client dropped it, so the
    child is keyed on its own session and never shares the Claude session's name."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "the-parent")
    parent = "p" * 26
    session_file._keep_nonce(session_file.keyed_path("nonce"), parent)
    monkeypatch.setenv("OPENCODE_SESSION_ID", "the-child")
    part = await _bus_start(monkeypatch, "opencode")
    assert part != parent and session_file.session_tie() == ("opencode", "the-child")
    assert session_file.nonce() == part  # its own, kept for its own restart


async def test_a_plain_restart_keeps_its_part(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.2 step 9: Claude Code resumed (`--resume`, same session id) keeps its name."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "resumed")
    earlier = "k" * 26
    session_file._keep_nonce(session_file.keyed_path("nonce"), earlier)
    assert await _bus_start(monkeypatch, "claude-code") == earlier


async def test_a_handshake_that_never_ends_gets_an_unkept_part(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.2 step 9: the wait is bounded; then the bus gets a part of its own, kept nowhere."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "inherited")
    session_file._keep_nonce(session_file.keyed_path("nonce"), "k" * 26)
    assert await server._settle_session(timeout=0.1) is False
    inner = FakeBus(FakeRegistrar())
    inner.work_channel_name = "home"
    port = NatsPort(inner, _settings(), ("home",), session_pending=True)  # type: ignore[arg-type]
    port.settle_session(False)
    assert port._session != "k" * 26 and session_file.NONCE_RE.fullmatch(port._session)
    assert session_file._nonce_fds == {}  # nothing taken, nothing kept


@pytest.mark.parametrize("var", ["CLAUDE_CODE_SESSION_ID", "OPENCODE_SESSION_ID", "PI_SESSION_ID"])
def test_two_live_processes_on_one_tie_never_share_a_part(monkeypatch: pytest.MonkeyPatch, var: str) -> None:
    """RT-6.2 step 9: the lock beside the nonce file, held for the process's life on every tie:
    a second live server of the same session id gets a part of its own, not kept; a bot
    server does not adopt it while its holder lives."""
    monkeypatch.setenv(var, "one-session")
    first = session_file.nonce()  # the first live server: kept, its lock held
    path = session_file._unbound_nonce_path()
    assert path is not None
    lock = path.with_suffix(".lock")
    fds = dict(session_file._nonce_fds)
    session_file._nonce_fds.clear()  # the second process holds none of its own
    try:
        other = session_file.nonce()
        assert other != first and session_file.nonce() != other  # its own, not kept
        monkeypatch.setattr(session_file, "read", lambda: {"CB_MM_BOT_USER_ID": "u" * 26})
        assert session_file.nonce() != first and path.exists()  # no adoption from a live holder
        assert session_file._probe_fd is None
    finally:
        session_file._nonce_fds.update(fds)
    monkeypatch.setattr(session_file, "read", lambda: {})
    _restart()  # the first is gone: a restart keeps it
    assert session_file.nonce() == first
    probe = os.open(lock, os.O_RDWR)
    try:
        with pytest.raises(OSError):
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(probe)


@pytest.mark.parametrize("where", ["home", "root"])
def test_a_workspace_too_broad_to_key_keeps_no_part(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str) -> None:
    """RT-6.2 step 9: a harness started in / or the home directory, with no session id and
    no roots, keeps no part there: an earlier session's part there is never taken."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(home if where == "home" else "/")
    assert session_file.unkeyed()
    earlier = "e" * 26
    session_file._keep_nonce(session_file.keyed_path("nonce"), earlier)
    a, b = session_file.nonce(), session_file.nonce()
    assert a != b and earlier not in (a, b)
    assert session_file._tie_fd is None


def _hold_beside(path: Path) -> int:
    """Another live process (an fd of its own) holding the lock beside the nonce file `path`."""
    fd = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


async def test_a_reconnect_outwaits_its_predecessors_exit_work(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.2 step 9: an MCP reconnect starts the new server while the old one still does its
    exit work and holds the lock beside the nonce file; the new one waits for it in a thread
    (NONCE_LOCK_WAIT_SEC) and keeps the session's part, not a new name for the overlap."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "reconnected")
    earlier = "r" * 26
    path = session_file.keyed_path("nonce")
    session_file._keep_nonce(path, earlier)
    fd = _hold_beside(path)
    asyncio.get_running_loop().call_later(1.0, os.close, fd)  # the old server's exit work ends
    assert await _bus_start(monkeypatch, "claude-code") == earlier


async def test_a_holder_that_never_lets_go_still_yields_an_unkept_part(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.2 step 9: the wait for the lock is bounded; a second live server of the session id
    then gets a part of its own, kept nowhere."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "twice")
    monkeypatch.setattr(session_file, "NONCE_LOCK_WAIT_SEC", 0.3)
    earlier = "t" * 26
    path = session_file.keyed_path("nonce")
    session_file._keep_nonce(path, earlier)
    fd = _hold_beside(path)
    try:
        assert await _bus_start(monkeypatch, "claude-code") != earlier
        assert session_file._nonce_fds == {}
    finally:
        os.close(fd)


async def test_the_settle_waits_for_the_roots_asked_for(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.2 step 9: a roots request still open holds the settle, as _adopt waits for it."""
    monkeypatch.setattr(server, "_client_named", True)
    monkeypatch.setattr(server, "_handshake_done", True)
    monkeypatch.setattr(server, "_roots_pending", True)
    settle = asyncio.create_task(server._settle_session(timeout=3))
    await asyncio.sleep(0.2)
    assert not settle.done()  # the roots are not in yet
    server._roots_pending = False
    assert await asyncio.wait_for(settle, 1) is True


async def test_a_port_started_without_a_settle_gets_an_unkept_part_of_its_own() -> None:
    """RT-6.2 step 9: the safety net in NatsPort.start(): nobody settled, so the bus gets a
    part of its own, kept nowhere, never an empty one."""
    inner = FakeBus(FakeRegistrar())
    inner.work_channel_name = "home"
    port = NatsPort(inner, _settings(), ("home",), session_pending=True)  # type: ignore[arg-type]
    task = asyncio.create_task(port.start(SimpleNamespace(), owner="someone"))  # type: ignore[arg-type]
    await asyncio.sleep(0)
    task.cancel()
    with contextlib.suppress(BaseException):
        await task
    assert session_file.NONCE_RE.fullmatch(port._session)
    assert session_file._nonce_fds == {}
