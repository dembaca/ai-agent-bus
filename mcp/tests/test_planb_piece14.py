"""Plan B piece 14a, the decision (ADR-014; RT-6.18 step 13, RT-6.10 step 8): a session whose
every channel - the home, each guest, the lobby and the stats channel - runs over NATS with every
plan B piece on registers no Mattermost bot and holds no token; with any channel or piece off, or
when the records cannot be read, it registers as before. The MCP server's session_start decides
(nobot.decide), on NatsPort.bot_needed; the host process that decided for a corral session went
with the host side (plan B piece 14d).

Unit tests on a fake bus, and, with CB_TEST_NATS=1 and CB_NATS_SERVER, against a real nats-server
whose records the test publishes as the login service does, with a registrar that records calls.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeBus, FakeRegistrar
from test_natsbus import _login_service
from test_planb_piece12 import rig  # noqa: F401 — the real nats-server's fixture

from choirbus import compose, identity, lease, nobot, sandbox, server, stats
from choirbus.client import MattermostAdapter
from choirbus.nats_port import NatsPort
from choirbus.natsbus import NatsSettings

ALL = frozenset(range(1, 14))
CHANNELS = ("home", "guest", "lobby")


@dataclass
class Bus:
    """What bot_needed reads of a natsbus.NatsBus: its channels, whether it is connected and
    has read the presence replay, and the plan B pieces of each channel's record (as the bus
    holds them: a stale record reads as none)."""

    pieces: dict[str, frozenset[int]] = field(default_factory=lambda: {c: ALL for c in CHANNELS})
    channels: list[str] = field(default_factory=lambda: list(CHANNELS))
    connected: bool = True
    synced: bool = True
    linked: list[tuple[str, str]] = field(default_factory=list)
    dm_source: Any = None
    shown_source: Any = None
    # the credential's granted channels (name -> id); None while no record was read (#428)
    granted: dict[str, str] | None = None

    def channel_ids(self) -> dict[str, str] | None:
        return self.granted

    def planb_pieces(self, channel: str) -> frozenset[int]:
        return self.pieces.get(channel, frozenset()) if channel in self.channels else frozenset()

    def link_bot(self, bot_id: str, username: str = "") -> None:
        self.linked.append((bot_id, username))

    def presence_soon(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> Any:
    nobot.reset()
    monkeypatch.setenv("CB_NATS_HOMES", "home guest lobby")
    monkeypatch.delenv("CB_MM_STATS_CHANNEL", raising=False)
    monkeypatch.delenv("CB_MM_STATS_CHANNEL", raising=False)
    monkeypatch.delenv("CB_PLANB_TEST", raising=False)
    yield
    nobot.reset()


def _inner() -> FakeBus:
    inner = FakeBus(FakeRegistrar())
    inner.token = None  # no bot yet
    inner.work_channel_name = "home"
    inner.guest_channel_names = ["guest"]  # type: ignore[attr-defined]
    inner.channel_name = "lobby"
    return inner


def _port(bus: Bus | None = None, inner: FakeBus | None = None) -> tuple[NatsPort, FakeBus, Bus]:
    inner = inner or _inner()
    settings = NatsSettings(servers=("nats://127.0.0.1:1",), home="home", guests=("guest",), lobby=True,
                            lobby_channel="lobby")
    port = NatsPort(inner, settings, ("home",))  # type: ignore[arg-type]
    port.bot_deferred = nobot.deferrable(port)
    bus = bus or Bus()
    port.use_bus(bus)  # type: ignore[arg-type]
    return port, inner, bus


# --- the predicate ---------------------------------------------------------------------------

def test_every_channel_with_every_piece_on_needs_no_bot() -> None:
    """RT-6.18 step 13: home, guest and lobby over NATS, pieces 1 to 13 in each record."""
    port, _, _ = _port()
    assert port.bot_deferred
    assert port.bot_needed() == ""


def test_the_flip_asks_for_pieces_one_to_thirteen_not_the_file_list() -> None:
    """RT-6.18 step 13: the flip's "every piece on" is pieces 1 to 13 (nobot.ALL_PIECES),
    deliberately not planb.MAX_PIECE, which also counts 15, the file ids' switch (RT-6.42 step
    2): a home with 1 to 13 on and 15 off still holds no bot."""
    assert nobot.ALL_PIECES == frozenset(range(1, 14))
    assert 15 not in nobot.ALL_PIECES
    bus = Bus()  # pieces 1 to 13 on; 14 and 15 off
    port, _, _ = _port(bus)
    assert port.bot_needed() == ""


def test_the_crown_no_longer_needs_the_bot() -> None:
    """RT-6.6 step 13, RT-6.38 step 10, RT-6.18 step 13: the flip (plan B piece 14c-2c) deleted
    the constant that kept every session registering for the crown, and its reason."""
    assert not hasattr(nobot, "CROWN_NEEDS_BOT") and not hasattr(nobot, "CROWN_REASON")


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("piece", sorted(ALL))
def test_any_single_piece_off_in_any_channel_needs_a_bot(channel: str, piece: int) -> None:
    bus = Bus()
    bus.pieces[channel] = ALL - {piece}
    port, _, _ = _port(bus)
    assert port.bot_needed() == f"plan B piece {piece} is off in ~{channel}"


@pytest.mark.parametrize("channel", CHANNELS)
def test_a_channel_not_over_nats_needs_a_bot(channel: str) -> None:
    bus = Bus()
    bus.channels.remove(channel)  # not asked for, or not granted by the login service
    port, _, _ = _port(bus)
    assert port.bot_needed() == f"~{channel} does not run over NATS"


def test_a_channel_not_over_nats_is_named_before_the_grant() -> None:
    """#428's review: a channel CB_NATS_HOMES does not list is not "not granted" — the two
    reasons differ, and the first is the one the operator acts on."""
    bus = Bus()
    bus.channels.remove("lobby")
    bus.granted = {"home": "h" * 26, "guest": "g" * 26}
    port, _, _ = _port(bus)
    assert port.bot_needed() == "~lobby does not run over NATS"


def test_a_channel_the_credential_does_not_grant_says_so() -> None:
    """#428: a wanted channel the credential does not grant has no record, so the old reason
    said "piece 1 is off" and named the wrong cause. It says it was not granted instead."""
    bus = Bus()
    bus.granted = {"home": "h" * 26, "lobby": "l" * 26}
    port, _, _ = _port(bus)
    assert port.bot_needed() == ("~guest was not granted by the login service: this session's "
                                 "person is no member of it in its directory")


def test_an_ungranted_lobby_names_the_setting_that_decides_it() -> None:
    """#428: the lobby is the usual one, because the login service grants it from CB_AUTH_LOBBY,
    which is unset by default: the reason names that setting, not plan B piece 1."""
    bus = Bus()
    bus.granted = {"home": "h" * 26, "guest": "g" * 26}
    port, _, _ = _port(bus)
    assert port.bot_needed() == ("~lobby was not granted: the login service's CB_AUTH_LOBBY is "
                                 "unset or names another channel")


@pytest.mark.parametrize("channel", CHANNELS)
def test_a_stale_or_missing_record_needs_a_bot(channel: str) -> None:
    bus = Bus()
    del bus.pieces[channel]  # planb_pieces reads a stale record (2 h) as none
    port, _, _ = _port(bus)
    assert port.bot_needed().startswith("plan B piece 1 is off")


@pytest.mark.parametrize("attr", ["connected", "synced"])
def test_records_not_read_needs_a_bot(attr: str) -> None:
    bus = Bus()
    setattr(bus, attr, False)
    port, _, _ = _port(bus)
    assert port.bot_needed() == NatsPort.NOT_READ


def test_no_bus_yet_needs_a_bot() -> None:
    inner = _inner()
    port = NatsPort(inner, NatsSettings(servers=("nats://127.0.0.1:1",), home="home"), ("home",))  # type: ignore[arg-type]
    assert port.bot_needed() == NatsPort.NOT_READ


def test_the_environment_switch_never_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    """CB_PLANB_TEST turns pieces on for planb.on, never for the decision: the records alone."""
    monkeypatch.setenv("CB_PLANB_TEST", ",".join(str(n) for n in sorted(ALL)))
    bus = Bus()
    bus.pieces["guest"] = frozenset()
    port, _, _ = _port(bus)
    assert port.bot_needed() == "plan B piece 1 is off in ~guest"


def test_the_stats_never_keep_a_session_on_a_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    """#542 (RT-6.10 step 8, RT-6.18 step 13): the STATS go on NATS alone, so the stats channel
    is no reason for a bot: with stats on and every channel and piece on, none is needed; a
    piece off is named by its channel, never as the stats channel."""
    monkeypatch.setenv("CB_MM_STATS_CHANNEL", "agents-stats")
    bus = Bus()
    port, _, _ = _port(bus)
    assert stats.channel() == "agents-stats" and port.bot_needed() == ""
    bus.pieces["home"] = ALL - {13}
    assert port.bot_needed() == "plan B piece 13 is off in ~home"


# --- who may wait for the decision -----------------------------------------------------------

def test_a_channel_not_listed_in_cb_nats_homes_is_not_deferred(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CB_NATS_HOMES", "home lobby")
    port, _, _ = _port()
    assert not port.bot_deferred and not nobot.deferrable(port)


def test_a_session_with_a_bot_is_not_deferred() -> None:
    inner = _inner()
    inner.token = "t"
    port, _, _ = _port(inner=inner)
    assert not port.bot_deferred


async def test_a_deferred_bus_starts_without_the_bots_id() -> None:
    port, inner, _ = _port()
    assert await port._bot_id() == ""
    inner.token = "t"
    port.bot_deferred = False
    assert await port._bot_id() == inner.registrar.info.user_id  # the old path, as before


# --- the decision ----------------------------------------------------------------------------

async def test_decide_all_on_holds_and_keeps_it() -> None:
    port, inner, bus = _port()
    assert await nobot.decide(port, 0) == ""
    assert nobot.held()
    bus.pieces["guest"] = frozenset()  # a record that goes off later changes nothing
    assert await nobot.decide(port, 0) == ""
    assert inner.registrar.calls == []


async def test_decide_waits_for_the_records_then_registers_in_doubt() -> None:
    bus = Bus(synced=False)
    port, _, _ = _port(bus)
    assert await nobot.decide(port, 0.3) == NatsPort.NOT_READ
    assert not nobot.held()


async def test_decide_waits_until_the_bus_has_read_its_records() -> None:
    bus = Bus(synced=False)
    port, _, _ = _port(bus)

    async def later() -> None:
        await asyncio.sleep(0.2)
        bus.synced = True

    task = asyncio.create_task(later())
    assert await nobot.decide(port, 5) == ""
    await task


async def test_decide_without_a_nats_side_registers() -> None:
    assert await nobot.decide(_inner(), 0) == "no channel runs over NATS"


async def test_decide_waits_for_the_records_it_cannot_read_yet() -> None:
    """RT-6.10 step 8: decide waits for the records up to its timeout, then registers."""
    port, _, _ = _port(Bus(synced=False))
    loop = asyncio.get_running_loop()
    start = loop.time()
    assert await nobot.decide(port, 0.3) == NatsPort.NOT_READ
    assert loop.time() - start >= 0.3


# --- without the bot: what needs Mattermost fails closed --------------------------------------

async def test_without_a_bot_mattermost_calls_fail_with_the_reason() -> None:
    adapter = MattermostAdapter(base_url="https://mm.example")
    nobot.hold(adapter)
    with pytest.raises(RuntimeError, match="restart the session"):
        adapter._auth_headers()
    with pytest.raises(RuntimeError, match="no Mattermost bot"):
        await adapter.session_start("x")


async def test_with_a_bot_the_old_error_is_unchanged() -> None:
    adapter = MattermostAdapter(base_url="https://mm.example")
    with pytest.raises(RuntimeError, match=r"bot token required \(outside a corral sandbox: session_start or CB_MM_BOT_TOKEN\)"):
        adapter._auth_headers()


# --- the MCP server without corral (RT-6.10 step 8) -------------------------------------------

@pytest.fixture
def mcp(monkeypatch: pytest.MonkeyPatch) -> Any:
    for name, value in (("STALE", ""), ("_client", None), ("_inbox", None), ("_client_named", True),
                        ("_adopt_tried", True), ("_roots_pending", False)):
        monkeypatch.setattr(server, name, value)
    for marker in sandbox.SANDBOX_MARKERS:
        monkeypatch.delenv(marker, raising=False)
    monkeypatch.setattr(stats, "_uid", "")
    monkeypatch.setattr(nobot, "DECIDE_SEC", 0.2)

    def use(port: NatsPort) -> None:
        monkeypatch.setattr(server, "_client", compose.Remembered(port))  # type: ignore[arg-type]

    return use


async def test_session_start_registers_no_bot_when_all_is_on(
        mcp: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    port, inner, bus = _port()
    mcp(port)
    out = json.loads(await server.session_start("x"))
    assert out["registered"] is False and "no Mattermost bot" in out["no_bot"]
    assert inner.registrar.calls == []
    again = json.loads(await server.session_start("x"))  # kept for the session
    assert again["registered"] is False and inner.registrar.calls == []


    async def no_token() -> Any:  # as the adapter without a token (client._auth_headers)
        raise RuntimeError(nobot.reason())

    inner.get_me = no_token  # type: ignore[method-assign]
    # #527 row 9: on the bus as the hook API's gate reads it - without its NATS name the bus is
    # not up, and the decision alone does not say otherwise.
    info = json.loads(await server.bus_info())
    assert info["on_bus"] is False and info["reason"] == "the NATS bus is not up yet"
    assert info["login"] == {"state": "none", "reason": "no NATS login runs in this session"}
    bus.name = "a" * 25  # type: ignore[attr-defined]  # the NATS name the credential gave
    info = json.loads(await server.bus_info())
    assert info["on_bus"] is True and info["bot"] is None and info["home"] == "home"
    assert "reason" not in info
    # #429 point 6: the runbook's "Crown election" row reads bus_info.crown, also without a bot.
    assert info["crown"] is False

    async def crowned(_client: Any, _name: str) -> bool:
        return True

    monkeypatch.setattr(lease, "crown_here", crowned)
    monkeypatch.setattr(identity, "nats_name", lambda _client: "agent-name")
    info = json.loads(await server.bus_info())
    assert info["nats_name"] == "agent-name" and info["crown"] == "~home"


async def test_in_a_corral_sandbox_session_start_decides_before_it_refuses(
        mcp: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.18, RT-6.10 step 8 (plan B piece 14d, review of #365): with the host process gone,
    session_start decides in a corral sandbox as anywhere. Every channel in CB_NATS_HOMES and
    every piece on: held, no refusal and no registration. With a piece off the sandbox refusal is
    as before (test_in_a_corral_sandbox_session_start_never_registers)."""
    monkeypatch.setenv("CORRAL_SANDBOX", "1")
    port, inner, _ = _port()
    mcp(port)
    monkeypatch.setenv("CORRAL_SANDBOX", "1")  # the fixture cleared the markers
    out = json.loads(await server.session_start("x"))
    assert out["registered"] is False and "no Mattermost bot" in out["no_bot"] and "refused" not in out
    assert nobot.held() and inner.registrar.calls == []


async def test_session_start_registers_as_before_with_a_piece_off(mcp: Any) -> None:
    bus = Bus()
    bus.pieces["guest"] = ALL - {5}
    port, inner, _ = _port(bus)
    mcp(port)
    out = json.loads(await server.session_start("x"))
    assert out["user_id"] == inner.registrar.info.user_id
    assert inner.registrar.calls == ["session_start x", "finish_session_setup"]
    assert bus.linked == [(inner.registrar.info.user_id, inner.registrar.info.username)]


@pytest.mark.parametrize("off", [None, 5])
async def test_in_a_corral_sandbox_session_start_never_registers(
        mcp: Any, monkeypatch: pytest.MonkeyPatch, off: int | None) -> None:
    """RT-6.18 step 13 after the flip (plan B piece 14c-2c), inside a corral sandbox: with every
    channel and piece on, or one off, session_start registers nothing from inside and calls no
    registrar; the registration secret never reaches the sandbox."""
    monkeypatch.setenv("CORRAL_SANDBOX", "1")
    bus = Bus()
    if off is not None:
        bus.pieces["guest"] = ALL - {off}
    port, inner, _ = _port(bus)
    mcp(port)
    out = json.loads(await server.session_start("x"))
    assert out["registered"] is False and ("refused" in out or "no_bot" in out), out
    assert inner.registrar.calls == []


@pytest.mark.parametrize("off", [None, 9])
async def test_in_a_corral_sandbox_the_server_decides_at_its_start(
        mcp: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, off: int | None) -> None:
    """RT-6.18 step 13, plan B piece 14d: nobody calls session_start for a corral session, so the
    server's start (`_nats_start`) decides. With every channel and piece on the session holds no
    bot; with a piece off it holds none of that decision and registers nothing from inside. No
    registrar call either way."""
    monkeypatch.setenv("CORRAL_SANDBOX", "1")
    bus = Bus()
    if off is not None:
        bus.pieces["guest"] = ALL - {off}
    port, inner, _ = _port(bus)
    mcp(port)

    async def started(_client: object) -> None:
        return None

    monkeypatch.setattr(compose, "start_nats", started)
    with caplog.at_level(logging.INFO):
        await server._nats_start()
    assert nobot.held() is (off is None)
    assert inner.registrar.calls == []
    # with a piece off the start decided too, and found a bot needed (none registered from inside)
    assert ("no-bot decision at the server's start: a bot is needed" in caplog.text) is (off is not None)
    # #427 point 3: at warning, since Claude Code's MCP log keeps warnings and errors only
    said = [r for r in caplog.records if r.getMessage().startswith("no-bot decision at the server's start")]
    assert [r.levelno for r in said] == ([logging.WARNING] if off is not None else [])


async def test_outside_a_sandbox_the_server_decides_at_its_start_too(
        mcp: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.18 step 13: a plain session (no corral) with every channel and piece on is decided at
    the server's start as well; no registrar call, and session_start then keeps the decision."""
    port, inner, _ = _port()
    mcp(port)

    async def started(_client: object) -> None:
        return None

    monkeypatch.setattr(compose, "start_nats", started)
    await server._nats_start()
    assert nobot.held() and inner.registrar.calls == []
    out = json.loads(await server.session_start("x"))
    assert out["registered"] is False and "no_bot" in out and inner.registrar.calls == []


async def test_a_bot_registered_while_deciding_is_not_held(mcp: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The race of the two decide calls (the server's start and session_start): a bot that came
    while one polled is never declared absent, so bus_info never says no_bot beside a bot."""
    port, _, _ = _port()
    mcp(port)
    monkeypatch.setattr(nobot, "has_bot", lambda _client: True)
    why = await nobot.decide(server._client)
    assert why == "a Mattermost bot was registered meanwhile" and not nobot.held()


async def test_session_start_registers_when_the_records_are_not_read(mcp: Any) -> None:
    port, inner, _ = _port(Bus(synced=False))
    mcp(port)
    json.loads(await server.session_start("x"))
    assert inner.registrar.calls == ["session_start x", "finish_session_setup"]


async def test_session_start_without_the_opt_in_does_not_wait(mcp: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every install today: a channel not in CB_NATS_HOMES registers at once, as before 14a."""
    monkeypatch.setenv("CB_NATS_HOMES", "home")
    monkeypatch.setattr(nobot, "DECIDE_SEC", 30.0)
    port, inner, _ = _port()  # all on, but not opted in
    mcp(port)
    await asyncio.wait_for(server.session_start("x"), 5)
    assert inner.registrar.calls == ["session_start x", "finish_session_setup"]
    assert not nobot.held()


# --- against a real nats-server (CB_TEST_NATS=1) ----------------------------------------------

async def _real(rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,  # noqa: F811
                pieces: dict[str, list[int]]) -> tuple[NatsPort, FakeBus]:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    for ch, ps in pieces.items():
        await rig.admin.publish(f"presence.planb.{ch}.v1", json.dumps({"v": 1, "channel": ch, "pieces": ps}).encode())
    name = rig.names["alice"]
    await rig.admin.publish(f"presence.directory.{name}.v1", json.dumps(
        {"v": 1, "agent": name, "channels": {"home": "h" * 26, "guest": "g" * 26, "lobby": "l" * 26},
         "iat": 1, "exp": 2 ** 40}).encode())
    await rig.admin.flush()
    await _login_service(rig.admin, name, list(CHANNELS), {})
    inner = _inner()
    settings = NatsSettings(servers=(rig.url,), home="home", guests=("guest",), lobby=True, lobby_channel="lobby")
    port = NatsPort(inner, settings, ("home",), bus_options={"heartbeat_sec": 0.2})  # type: ignore[arg-type]
    port.bot_deferred = nobot.deferrable(port)
    assert port.bot_deferred
    await asyncio.wait_for(port.start(rig.logins["alice"], owner="alice"), 20)
    return port, inner


async def test_real_nats_all_on_registers_nothing(rig: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
                                                  tmp_path: Path) -> None:
    port, inner = await _real(rig, monkeypatch, tmp_path, {c: sorted(ALL) for c in CHANNELS})
    try:
        assert await nobot.decide(port, timeout=10) == "" and nobot.held()
        assert inner.registrar.calls == [] and inner.token is None
    finally:
        await port.stop()


async def test_real_nats_one_piece_off_registers_as_before(rig: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
                                                           tmp_path: Path) -> None:
    pieces = {c: sorted(ALL) for c in CHANNELS}
    pieces["guest"] = sorted(ALL - {7})
    port, inner = await _real(rig, monkeypatch, tmp_path, pieces)
    try:
        assert await nobot.decide(port, timeout=10) == "plan B piece 7 is off in ~guest"
        assert not nobot.held()
    finally:
        await port.stop()


async def test_real_nats_no_record_registers_as_before(rig: Any, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
                                                       tmp_path: Path) -> None:
    port, inner = await _real(rig, monkeypatch, tmp_path, {"home": sorted(ALL), "guest": sorted(ALL)})
    try:
        assert await nobot.decide(port, timeout=10) == "plan B piece 1 is off in ~lobby"
        assert not nobot.held()
    finally:
        await port.stop()


# --- bus_info and session_end without a bot -----------------------------------------------------

async def test_bus_info_without_a_client_is_off_the_bus(mcp: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    nobot.hold(MattermostAdapter(base_url="https://mm.example"))

    def stale() -> Any:
        raise RuntimeError("a stale copy")

    monkeypatch.setattr(server, "_get_client", stale)
    info = json.loads(await server.bus_info())
    assert info["on_bus"] is False and info["reason"] == "a stale copy"


async def test_session_end_without_a_bot_says_why(mcp: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.18 step 13, RT-6.10 step 8: session_end of a session without a bot answers with the
    no_bot text, not "call session_start first", also with the bot's name in the environment."""
    monkeypatch.setenv("MM_REG_BOT_NAME", "host-proj-abc")
    adapter = MattermostAdapter(base_url="https://mm.example")
    nobot.hold(adapter)
    monkeypatch.setattr(server, "_get_client", lambda: adapter)
    with pytest.raises(RuntimeError) as err:
        await server.session_end()
    assert str(err.value) == nobot.status() and "session_start first" not in str(err.value)




def test_bus_info_says_how_to_get_on_while_the_login_waits(monkeypatch) -> None:
    """#637: while the no-bot decision waits for the NATS login, bus_info's `how` points at the
    login, not at the sandbox's refusal ("self-registration refused … Tell your human"), which
    read as an error at the moment a person follows the quick start's login step."""
    monkeypatch.setenv("CORRAL_SANDBOX", "1")
    monkeypatch.setattr(server, "STALE", "")
    monkeypatch.setattr(server.hostsettings, "gate", lambda: "")
    monkeypatch.setattr(nobot, "deferrable", lambda client, environ=None: True)
    assert server._off_how(object()) == server.LOGIN_HOW
    assert "refused" not in server.LOGIN_HOW and "Tell your human" not in server.LOGIN_HOW
    monkeypatch.setattr(nobot, "_needed", "plan B piece 7 is off in ~proj")  # decided: a bot is needed
    assert server._off_how(object()).startswith("self-registration refused")  # its refusal, deferrable or not
    monkeypatch.setattr(nobot, "_needed", "")
    monkeypatch.setattr(nobot, "deferrable", lambda client, environ=None: False)
    assert server._off_how(object()).startswith("self-registration refused")
    assert nobot.STATE.startswith("no Mattermost bot") and "restart" not in nobot.STATE
