"""#402: a session of a home over NATS has up to three names - its NATS name, the bridge's bot of
it and its own Mattermost bot - and each counts only for the session that owns it: the NATS name
from the presence subject the login service pins, the bridge's bot from the bridge's record bound
to the name's owner (NatsPort.owned_link), the own bot by the one test of a link (RT-6.37 step 6).
A mention of any of them wakes the session (RT-6.36 step 8), a DM to any reaches it or is refused
with the name to use, never sent to the bridge's bot (RT-6.36 step 7), and the roster knows the
agent by all of them (RT-6.37 step 6, RT-6.21). Never by a name a presence states of itself.
"""

from __future__ import annotations

from typing import Any

import pytest
from fakes import WORK
from test_natsbus import T0, FakeMsg, _presence_reply
from test_planb_piece2 import AGENT_A, AGENT_B, _bot_body, _world

from mattermost_ai_agent_bus import departed, identity, lease, natsbus, unread
from mattermost_ai_agent_bus.model import ChannelUser, Post
from mattermost_ai_agent_bus.natsbus import NatsBus, encode_presence
from mattermost_ai_agent_bus.websocket_inbox import classify_post

OWN_BOT = "o" * 26  # agent-a's own Mattermost bot
OTHER = "x" * 26  # an account that binds no anchor


@pytest.fixture(autouse=True)
def _clean_lease() -> Any:
    yield
    lease.use_nats("", None)


_seq = [1000]


async def _msg(bus: NatsBus, subject: str, data: bytes, t: float = T0 + 1) -> None:
    _seq[0] += 1
    await bus._on_presence_msg(FakeMsg(subject, _presence_reply(bus, _seq[0], _seq[0], t), data))


def _own_bot(inner: Any, agent: str = AGENT_A, owner: str = "alice") -> None:
    """agent's own bot on Mattermost: its status shows the agent's tag, its owner `owner`."""
    inner.names[OWN_BOT] = "agent-own"
    inner.bots["agent-own"] = ChannelUser(id=OWN_BOT, username="agent-own", custom_status={
        "text": f"working · ⇄{natsbus.link_tag(agent)} · ~home"})
    inner.native_owners[OWN_BOT] = owner


# --- RT-6.36 step 8: a mention of any own name wakes the session -----------------------------

async def test_a_mention_of_the_nats_name_or_the_bridges_bot_wakes_only_its_own_session(
        monkeypatch: pytest.MonkeyPatch) -> None:
    port, bus, inner = await _world(monkeypatch)
    me = bus.name
    await _msg(bus, f"presence.alice.{me}", encode_presence("online"))
    await _msg(bus, f"presence.bot.{me}.v1", _bot_body(me, bot="b" * 26, username="bb-" + me))
    assert identity.own_names(port) == {me, "bb-" + me}

    def kind(text: str) -> str | None:
        post = Post(id="p" * 26, channel_id=WORK, user_id=AGENT_B, message=text)
        return classify_post(post, bot_user_id=me, bot_username="bb-" + me, channel_type="O",
                             own_names=identity.own_names(port))
    assert kind(f"TASK for @{me}") == "mention"  # the NATS name the bridge's bot was made for
    assert kind(f"TASK for @bb-{me}.") == "mention"
    assert unread.names_me(f"hi @{me}", me, "bb-" + me) is False  # before #402: missed
    assert unread.names_me(f"hi @{me}", me, "bb-" + me, identity.own_names(port)) is True
    # another session's names never wake this one
    assert kind(f"TASK for @bb-{AGENT_A}") is None and kind(f"TASK for @{AGENT_A}") is None


async def test_a_forged_name_or_a_record_for_another_owner_is_no_own_name(
        monkeypatch: pytest.MonkeyPatch) -> None:
    port, bus, inner = await _world(monkeypatch)
    me = bus.name
    await _msg(bus, f"presence.alice.{me}", encode_presence("online"))
    # a presence claiming this session's bridge bot as its own bot name changes nothing here
    await _msg(bus, f"presence.alice.{AGENT_B}", encode_presence("online", OWN_BOT, "bb-" + me))
    # the bridge's record of this name, but for an account that binds no anchor of its owner
    await _msg(bus, f"presence.bot.{me}.v1", _bot_body(me, bot="b" * 26, username="bb-" + me, owner_account=OTHER))
    assert identity.own_names(port) == {me}
    post = Post(id="p" * 26, channel_id=WORK, user_id=AGENT_B, message=f"@bb-{me} look")
    assert classify_post(post, bot_user_id=me, bot_username=me, channel_type="O",
                         own_names=identity.own_names(port)) is None


# --- RT-6.36 step 7: a DM to a NATS name or the bridge's bot of it ----------------------------

async def test_a_dm_resolves_the_nats_name_and_the_bridges_bot_without_a_mattermost_read(
        monkeypatch: pytest.MonkeyPatch) -> None:
    port, bus, inner = await _world(monkeypatch)
    assert await port._dm_linked(bus, AGENT_A) == AGENT_A
    assert await port._dm_linked(bus, "@BB-" + AGENT_A) == AGENT_A
    assert await port._dm_linked(bus, AGENT_B) == AGENT_B  # a bot-less agent by its NATS name
    assert await port._dm_linked(bus, "bb-" + AGENT_B) == ""  # no record of the bridge for it
    assert inner.reads == []
    assert await port._dm_linked(bus, "z" * 25) == ""  # no presence: Mattermost's bots decide, as before
    # over NATS when the recipient states DMs over NATS (RT-6.36 step 7)
    await _msg(bus, f"presence.alice.{AGENT_A}", encode_presence("online", dm=True))
    assert await port._dm_recipient(bus, "bb-" + AGENT_A) == AGENT_A


async def test_a_dm_that_stays_on_mattermost_goes_to_the_own_bot_never_to_the_bridges(
        monkeypatch: pytest.MonkeyPatch) -> None:
    port, bus, inner = await _world(monkeypatch)
    with pytest.raises(ValueError, match="no Mattermost bot of its own"):
        await port.direct_channel_with_bot("bb-" + AGENT_A)
    with pytest.raises(ValueError, match="bridge's bot of the NATS name .*no agent by that name"):
        await port.direct_channel_with_bot("bb-" + "z" * 25)
    with pytest.raises(ValueError, match=f"did you mean {AGENT_B}"):
        await port.direct_channel_with_bot("bb-" + AGENT_B)  # the record is not AGENT_B's
    _own_bot(inner)
    await _msg(bus, f"presence.alice.{AGENT_A}", encode_presence("online", OWN_BOT, "agent-own"))
    assert await port.direct_channel_with_bot("bb-" + AGENT_A) == await inner.direct_channel_with(OWN_BOT)
    assert await port.direct_channel_with_bot(AGENT_A) == await inner.direct_channel_with(OWN_BOT)
    assert await port.direct_channel_with_bot("agent-own") == await inner.direct_channel_with(OWN_BOT)


async def test_a_presence_claiming_another_agents_bot_or_name_reaches_nothing(
        monkeypatch: pytest.MonkeyPatch) -> None:
    port, bus, inner = await _world(monkeypatch)
    _own_bot(inner)
    await _msg(bus, f"presence.alice.{AGENT_A}", encode_presence("online", OWN_BOT, "agent-own"))
    # agent-b claims agent-a's own bot and the bridge's bot of agent-a as its own
    await _msg(bus, f"presence.alice.{AGENT_B}", encode_presence("online", OWN_BOT, "bb-" + AGENT_A))
    assert await port.own_bot(AGENT_B) == ""  # the bot's status names agent-a's tag
    assert port.named("bb-" + AGENT_A) == AGENT_A  # the record decides, never the claim
    with pytest.raises(ValueError, match="no Mattermost bot of its own"):
        await port.direct_channel_with_bot(AGENT_B)
    # a presence claiming the bridge's bot itself as its own bot: that is never an agent's own
    inner.names[OWN_BOT] = "bb-" + AGENT_A
    inner.bots = {"bb-" + AGENT_A: ChannelUser(id=OWN_BOT, username="bb-" + AGENT_A, custom_status={
        "text": f"⇄{natsbus.link_tag(AGENT_A)} · ~home"})}
    assert await port.own_bot(AGENT_A) == ""


async def test_a_nats_name_of_the_bridges_form_makes_the_name_name_nobody(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A NATS name that is the bridge's prefix plus another NATS name (a login service with that
    name prefix): `bb-<agent-a>` would name two sessions, so it names none."""
    port, bus, inner = await _world(monkeypatch)
    twin = "bb-" + AGENT_A
    assert natsbus.agent_ok(twin)
    await _msg(bus, f"presence.alice.{twin}", encode_presence("online"))
    assert port.named(twin) == "" and await port._dm_linked(bus, twin) == ""


# --- RT-6.37 step 6, RT-6.21: the roster's names, shown_as and the mention check ---------------

async def test_the_roster_knows_an_agent_by_its_names_and_prefers_its_own_bot(
        monkeypatch: pytest.MonkeyPatch) -> None:
    port, bus, inner = await _world(monkeypatch)
    rows = {r["id"]: r for r in await lease._rows(inner, WORK, "home")}  # type: ignore[arg-type]
    assert rows[AGENT_A]["names"] == [AGENT_A, "bb-" + AGENT_A] and rows[AGENT_B]["names"] == [AGENT_B]
    assert inner.reads == []  # no presence names a bot: nothing read on Mattermost
    _own_bot(inner)
    await _msg(bus, f"presence.alice.{AGENT_A}", encode_presence("online", OWN_BOT, "agent-own"))
    rows = {r["id"]: r for r in await lease._rows(inner, WORK, "home")}  # type: ignore[arg-type]
    assert rows[AGENT_A]["username"] == "agent-own"
    assert set(rows[AGENT_A]["names"]) == {"agent-own", AGENT_A, "bb-" + AGENT_A}
    assert await lease.shown_as(inner, {AGENT_A, AGENT_B}) == {AGENT_A: "agent-own"}  # type: ignore[arg-type]
    members = await departed._members(inner, WORK)  # type: ignore[arg-type]
    assert {"agent-own", AGENT_A, "bb-" + AGENT_A, AGENT_B} <= set(members)
    assert members["bb-" + AGENT_A]["id"] == AGENT_A


async def test_the_own_bot_needs_the_owner_and_a_session_that_holds_a_bot(
        monkeypatch: pytest.MonkeyPatch) -> None:
    port, bus, inner = await _world(monkeypatch)
    _own_bot(inner, owner="mallory")  # the bot's owner is not the name's
    await _msg(bus, f"presence.alice.{AGENT_A}", encode_presence("online", OWN_BOT, "agent-own"))
    assert await lease.shown_as(inner, {AGENT_A}) == {AGENT_A: "bb-" + AGENT_A}  # type: ignore[arg-type]
    _own_bot(inner)
    # a session without a bot of its own reads nothing on Mattermost: the bridge's record stands
    monkeypatch.setattr(identity, "bot_less", lambda client: True)
    inner.reads.clear()
    assert await lease.shown_as(inner, {AGENT_A}) == {AGENT_A: "bb-" + AGENT_A}  # type: ignore[arg-type]
    rows = {r["id"]: r for r in await lease._rows(inner, WORK, "home")}  # type: ignore[arg-type]
    assert rows[AGENT_A]["username"] == "bb-" + AGENT_A and inner.reads == []


async def test_a_mention_by_any_name_is_checked_and_an_unknown_one_gets_a_hint(
        monkeypatch: pytest.MonkeyPatch) -> None:
    port, bus, inner = await _world(monkeypatch)
    text = f"TASK for @{AGENT_A}, @bb-{AGENT_A}, @dembaca and @bb-{AGENT_B}"
    assert departed.mentioned(text, "agent-me") == [AGENT_A, "bb-" + AGENT_A, "bb-" + AGENT_B]
    assert departed.mentioned(text, "agent-me", {AGENT_A, "bb-" + AGENT_A}) == ["bb-" + AGENT_B]
    bad, unknown = await departed.unreachable(inner, text, "agent-me", WORK)  # type: ignore[arg-type]
    # both names of agent-a are reachable; bb-<agent-b> is no record of the bridge's for agent-b
    assert bad == []
    assert unknown == [f"bb-{AGENT_B} (no agent of this bus by that name that I can see; "
                       f"did you mean @{AGENT_B}?)"]


async def test_a_mention_of_another_owners_bridge_record_name_is_no_row(
        monkeypatch: pytest.MonkeyPatch) -> None:
    port, bus, inner = await _world(monkeypatch)
    await _msg(bus, f"presence.bot.{AGENT_B}.v1", _bot_body(AGENT_B, owner_account=OTHER))
    members = await departed._members(inner, WORK)  # type: ignore[arg-type]
    assert "bb-" + AGENT_B not in members and AGENT_B in members
