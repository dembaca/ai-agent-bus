"""Plan B piece 14a, the decision (ADR-014; RT-6.18 step 13, RT-6.10 step 8): a session whose
every channel - the home, each guest, the lobby and the stats channel - runs over NATS with every
plan B piece on registers no Mattermost bot and holds no token; with any channel or piece off, or
when the records cannot be read, it registers as before. The MCP server's session_start decides
(nobot.decide), on NatsPort.bot_needed; the host process that decided for a corral session went
with the host side (plan B piece 14d).

Unit tests on a fake bus, and, with MM_TEST_NATS=1 and CB_NATS_SERVER, against a real nats-server
whose records the test publishes as the login service does, with a registrar that records calls.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from fakes import FakeBus, FakeRegistrar
from test_natsbus import _login_service
from test_planb_piece12 import rig  # noqa: F401 — the real nats-server's fixture

from mattermost_ai_agent_bus import compose, nobot, sandbox, server, stats
from mattermost_ai_agent_bus.client import MattermostAdapter
from mattermost_ai_agent_bus.nats_port import NatsPort
from mattermost_ai_agent_bus.natsbus import NatsSettings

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
    monkeypatch.delenv("MM_STATS_CHANNEL", raising=False)
    monkeypatch.delenv("CB_PLANB_TEST", raising=False)
    # The decision logic as piece 14c will run it: until then the crown needs the bot
    # (nobot.CROWN_NEEDS_BOT), test_until_14c_the_crown_keeps_a_fully_switched_session_registering.
    monkeypatch.setattr(nobot, "CROWN_NEEDS_BOT", False)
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


async def test_until_14c_the_crown_keeps_a_fully_switched_session_registering(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.18 step 13, RT-6.6 step 13, RT-6.38 step 10: until piece 14c the crown needs the bot's identity, so with every
    channel and piece on the predicate still names a reason and the session registers."""
    monkeypatch.setattr(nobot, "CROWN_NEEDS_BOT", True)
    port, inner, _ = _port()
    assert port.bot_needed() == nobot.CROWN_REASON == "the crown needs the bot's identity until piece 14c"
    assert await nobot.decide(port, timeout=0) == nobot.CROWN_REASON and not nobot.held()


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


def test_a_stats_channel_on_mattermost_needs_a_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stats channel counts as over NATS through the home's piece 13 (STATS written to NATS
    alone); bot_needed checks the home's pieces first, so it names that piece."""
    monkeypatch.setenv("CB_MM_STATS_CHANNEL", "agents-stats")
    bus = Bus()
    bus.pieces["home"] = ALL - {13}
    port, _, _ = _port(bus)
    assert port.bot_needed() == "plan B piece 13 is off in ~home"
    assert stats.channel() == "agents-stats"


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


async def test_until_14c_decide_registers_at_once_without_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.10 step 8, RT-6.18 step 13: while nobot.CROWN_NEEDS_BOT is set, decide answers the
    crown's reason at once: no NATS side looked up, no record read, no wait, nothing held."""
    monkeypatch.setattr(nobot, "CROWN_NEEDS_BOT", True)
    port, inner, _ = _port(Bus(synced=False))  # the replay never comes: a wait would last 60 s
    touched: list[str] = []
    monkeypatch.setattr(nobot, "_port", lambda client: touched.append("port"))
    monkeypatch.setattr(port, "bot_needed", lambda: touched.append("read") or NatsPort.NOT_READ)
    why = await asyncio.wait_for(nobot.decide(port, 60), timeout=5)  # the wait it rules out is 60 s
    assert why == nobot.CROWN_REASON and not nobot.held()
    assert touched == [] and inner.registrar.calls == []


async def test_with_the_crown_off_decide_still_waits_for_the_records() -> None:
    """The constant off (the module's fixture, as after piece 14c): the wait is unchanged."""
    assert nobot.CROWN_NEEDS_BOT is False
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
    with pytest.raises(RuntimeError, match=r"bot token required \(session_start or CB_MM_BOT_TOKEN\)"):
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


async def test_session_start_registers_no_bot_when_all_is_on(mcp: Any) -> None:
    port, inner, _ = _port()
    mcp(port)
    out = json.loads(await server.session_start("x"))
    assert out["registered"] is False and "no Mattermost bot" in out["no_bot"]
    assert inner.registrar.calls == []
    again = json.loads(await server.session_start("x"))  # kept for the session
    assert again["registered"] is False and inner.registrar.calls == []


    async def no_token() -> Any:  # as the adapter without a token (client._auth_headers)
        raise RuntimeError(nobot.reason())

    inner.get_me = no_token  # type: ignore[method-assign]
    info = json.loads(await server.bus_info())
    assert info["on_bus"] is True and info["bot"] is None and info["home"] == "home"


async def test_in_a_corral_sandbox_session_start_decides_before_it_refuses(
        mcp: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.18, RT-6.10 step 8 (plan B piece 14d, review of #365): with the host process gone,
    session_start decides in a corral sandbox as anywhere. Every channel in CB_NATS_HOMES and
    every piece on: held, no refusal and no registration. With nobot.CROWN_NEEDS_BOT on (until
    the flip, 14c-2c) decide answers "register" at once, and the sandbox refusal is as before."""
    monkeypatch.setenv("CORRAL_SANDBOX", "1")
    port, inner, _ = _port()
    mcp(port)
    monkeypatch.setenv("CORRAL_SANDBOX", "1")  # the fixture cleared the markers
    out = json.loads(await server.session_start("x"))
    assert out["registered"] is False and "no Mattermost bot" in out["no_bot"] and "refused" not in out
    assert nobot.held() and inner.registrar.calls == []
    nobot.reset()
    monkeypatch.setattr(nobot, "CROWN_NEEDS_BOT", True)
    port, inner, _ = _port()
    mcp(port)
    monkeypatch.setenv("CORRAL_SANDBOX", "1")
    out = json.loads(await server.session_start("x"))
    assert out["registered"] is False and out["refused"].startswith("self-registration refused")
    assert not nobot.held() and inner.registrar.calls == []


async def test_session_start_registers_as_before_with_a_piece_off(mcp: Any) -> None:
    bus = Bus()
    bus.pieces["guest"] = ALL - {5}
    port, inner, _ = _port(bus)
    mcp(port)
    out = json.loads(await server.session_start("x"))
    assert out["user_id"] == inner.registrar.info.user_id
    assert inner.registrar.calls == ["session_start x", "finish_session_setup"]
    assert bus.linked == [(inner.registrar.info.user_id, inner.registrar.info.username)]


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


# --- against a real nats-server (MM_TEST_NATS=1) ----------------------------------------------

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


