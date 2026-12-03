"""#402: a session of a home over NATS has up to three names - its NATS name, the bridge's bot of
it and its own Mattermost bot - and each counts only for the session that owns it: the NATS name
from the presence subject the login service pins, the bridge's bot from the bridge's record bound
to the name's owner (NatsPort.owned_link), the own bot by the one test of a link (RT-6.37 step 6).
A mention of any of them wakes the session (RT-6.36 step 8), a DM to any reaches it or is refused
with the name to use, never sent to the bridge's bot (RT-6.36 step 7), and the roster knows the
agent by all of them (RT-6.37 step 6, RT-6.21). Never by a name a presence states of itself.
"""

from __future__ import annotations

import json

from typing import Any

import pytest
from fakes import WORK
from test_natsbus import T0, FakeMsg, _presence_reply
from test_planb_piece2 import AGENT_A, AGENT_B, _bot_body, _world

from mattermost_ai_agent_bus import departed, identity, lease, nats_port, natsbus, unread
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
    # over NATS when the recipient states DMs over NATS and this home runs the switch
    # (RT-6.36 step 7): neither statement alone takes it, and with no Mattermost path of its
    # own the DM lane's word (#460) does - all of it without one Mattermost read.
    await _msg(bus, f"presence.alice.{AGENT_A}", encode_presence("online", dm=True))
    assert await port._dm_recipient(bus, AGENT_A) == ""  # the switch is off here
    monkeypatch.setattr(nats_port.planb, "on", lambda piece, channel: piece == 3)
    assert await port._dm_recipient(bus, AGENT_A) == AGENT_A
    monkeypatch.setattr(nats_port.planb, "on", lambda piece, channel: False)
    await _msg(bus, f"presence.alice.{AGENT_A}", encode_presence("online", dm_lane=True))
    assert await port._dm_recipient(bus, AGENT_A) == AGENT_A  # no bot of its own, a lane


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


# --- the security review of #415 ---------------------------------------------------------------

UNKNOWN = "q" * 25  # a well-formed NATS name nobody has


async def test_a_bot_less_session_answers_an_unknown_nats_name_without_mattermost(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.14 step 10, gate 9: a mistyped NATS-form name in a TASK of a session without a bot
    is told as unknown from the NATS side alone; nothing reads Mattermost's bots."""
    port, bus, inner = await _world(monkeypatch)
    monkeypatch.setattr(identity, "bot_less", lambda client: True)

    async def home_id() -> str:  # the login service's channel record, as the session read it
        return WORK
    monkeypatch.setattr(port, "work_channel_id", home_id)
    inner.reads.clear()
    bad, unknown = await departed.unreachable(port, f"TASK for @{UNKNOWN} and @bb-{AGENT_A}",  # type: ignore[arg-type]
                                              "agent-me", WORK)
    assert bad == [] and unknown == [f"{UNKNOWN} (no agent of this bus by that name that I can see)"]
    assert not {"bots_named", "usernames", "is_member"} & set(inner.reads)


async def test_a_bot_less_session_refuses_every_dm_on_mattermost_before_a_read(
        monkeypatch: pytest.MonkeyPatch) -> None:
    port, bus, inner = await _world(monkeypatch)
    _own_bot(inner)
    await _msg(bus, f"presence.alice.{AGENT_A}", encode_presence("online", OWN_BOT, "agent-own"))
    monkeypatch.setattr(identity, "bot_less", lambda client: True)
    inner.reads.clear()
    for to in (AGENT_A, "bb-" + AGENT_A, "agent-own", "peer-bot"):
        with pytest.raises(ValueError, match="this session has no bot to DM from"):
            await port.direct_channel_with_bot(to)
    assert await port._dm_linked(bus, "agent-own") == ""
    assert await port.bot_rows([AGENT_A]) == []
    assert inner.reads == [] and inner.dms == set()


async def test_with_piece_2_off_a_linked_bot_row_is_known_by_the_nats_names(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Plan B piece 2 off: the roster is Mattermost's bots; a bot whose link to agent-a the one
    test of a link bound to the owner proves is also agent-a's NATS name and the bridge's bot of
    it, so neither is told as unknown."""
    port, bus, inner = await _world(monkeypatch, piece="")
    _own_bot(inner)
    inner.members = [inner.bots["agent-own"]]
    await _msg(bus, f"presence.alice.{AGENT_A}", encode_presence("online", OWN_BOT, "agent-own"))
    members = await departed._members(inner, WORK)  # type: ignore[arg-type]
    assert members[AGENT_A]["id"] == OWN_BOT and members["bb-" + AGENT_A]["id"] == OWN_BOT
    _, unknown = await departed.unreachable(inner, f"TASK for @{AGENT_A} and @bb-{AGENT_A}",  # type: ignore[arg-type]
                                            "agent-me", WORK)
    assert unknown == []
    inner.native_owners[OWN_BOT] = "mallory"  # bound to the owner: another owner's bot links none
    assert AGENT_A not in await departed._members(inner, WORK)  # type: ignore[arg-type]


async def test_with_piece_2_off_the_bridges_bot_of_a_bot_less_member_is_present(
        monkeypatch: pytest.MonkeyPatch) -> None:
    port, bus, inner = await _world(monkeypatch, piece="")
    await _msg(bus, f"presence.bot.{AGENT_B}.v1", _bot_body(AGENT_B, bot="c" * 26, username="bb-" + AGENT_B))
    assert await departed._present(port, WORK, [AGENT_B, "bb-" + AGENT_B]) == [AGENT_B, "bb-" + AGENT_B]  # type: ignore[arg-type]


async def test_a_dm_with_files_to_a_nats_name_is_refused_in_neutral_words(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A DM with files never tries NATS: its refusal does not claim the agent takes no DMs
    over NATS (RT-6.36 step 7)."""
    from mattermost_ai_agent_bus import server
    port, bus, inner = await _world(monkeypatch)
    out = await server.post_as_bot(port, "FYI · the log", to=AGENT_A, files=["/nonexistent/log.txt"])  # type: ignore[arg-type]
    assert out["posted"] is False
    assert out["refused"] == (f"{AGENT_A} is the agent {AGENT_A}: this DM cannot go over NATS and {AGENT_A} "
                              f"has no Mattermost bot of its own: nothing sent; mention it in its home "
                              f"instead (@{AGENT_A})")
    assert inner.dms == set()


async def test_a_bot_id_mattermost_lacks_is_not_asked_again_within_the_ttl(
        monkeypatch: pytest.MonkeyPatch) -> None:
    port, bus, inner = await _world(monkeypatch)
    await _msg(bus, f"presence.alice.{AGENT_A}", encode_presence("online", "u" * 26, "agent-ghost"))
    inner.reads.clear()
    for _ in range(3):
        assert await port.bot_rows([AGENT_A]) == []
        await lease.shown_as(inner, {AGENT_A})  # type: ignore[arg-type]
    assert inner.reads.count("usernames") == 1
    port._no_bot = {b: t - 3600 for b, t in port._no_bot.items()}  # the TTL ran out
    await port.bot_rows([AGENT_A])
    assert inner.reads.count("usernames") == 2


async def test_the_dm_path_binds_the_own_bot_to_the_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    port, bus, inner = await _world(monkeypatch)
    _own_bot(inner, owner="mallory")  # linked both ways, but another owner's bot
    await _msg(bus, f"presence.alice.{AGENT_A}", encode_presence("online", OWN_BOT, "agent-own"))
    assert await port.own_bot(AGENT_A) == ""
    with pytest.raises(ValueError, match="no Mattermost bot of its own"):
        await port.direct_channel_with_bot(AGENT_A)
    assert inner.dms == set()


async def test_a_nats_name_behind_a_prefix_the_bridge_never_named_is_refused(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """`nats-<name>` before the bridge's signal named its prefix (or for a home this port does
    not serve) never reaches a bridge-made bot: refused with the name to use."""
    port, bus, inner = await _world(monkeypatch)
    inner.bots["nats-" + AGENT_A] = ChannelUser(id="c" * 26, username="nats-" + AGENT_A)
    with pytest.raises(ValueError, match=f"did you mean {AGENT_A}"):
        await port.direct_channel_with_bot("nats-" + AGENT_A)
    assert inner.dms == set()


async def test_did_you_mean_never_names_the_sender(monkeypatch: pytest.MonkeyPatch) -> None:
    port, bus, inner = await _world(monkeypatch)
    rows = await departed._members(inner, WORK)  # type: ignore[arg-type]
    assert departed.did_you_mean("xx-" + AGENT_A, rows) == "bb-" + AGENT_A
    assert departed.did_you_mean("xx-" + AGENT_A, rows, ("agent-me", "bb-" + AGENT_A)) == ""
    _, unknown = await departed.unreachable(inner, f"TASK for @xx-{AGENT_A}", "agent-me", WORK,  # type: ignore[arg-type]
                                            {AGENT_A, "bb-" + AGENT_A})
    assert unknown == [f"xx-{AGENT_A} (no agent of this bus by that name that I can see)"]


async def test_a_bridge_made_bot_of_an_agent_that_is_not_fresh_gets_no_dm(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The bridge's bot record outlives the agent's presence: `nats-<name>` of an agent that is
    offline or not yet read, before any bridge signal named that prefix, is refused, never a DM
    to the bot nobody reads (RT-6.36 step 7, #402)."""
    port, bus, inner = await _world(monkeypatch)
    gone = "p" * 25  # no presence: offline or not yet read
    await _msg(bus, f"presence.bot.{gone}.v1", _bot_body(gone, bot="c" * 26, username="nats-" + gone))
    inner.bots["nats-" + gone] = ChannelUser(id="c" * 26, username="nats-" + gone)
    with pytest.raises(ValueError, match=f"bridge's bot of the NATS name {gone}.*mention it in its home"):
        await port.direct_channel_with_bot("nats-" + gone)
    bus._server_now = T0 + 3600  # the record went stale: it still names the bridge's bot
    with pytest.raises(ValueError, match="reads no DMs"):
        await port.direct_channel_with_bot("@NATS-" + gone)
    assert inner.dms == set()


async def test_a_bridge_made_bot_whose_name_has_two_fresh_tails_gets_no_dm(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Two fresh names that both end `to` leave _tail_name with none; the bot record still
    refuses the DM, with the name to use (#402)."""
    port, bus, inner = await _world(monkeypatch)
    longer = "qq" + AGENT_A  # a name with a prefix of its own that ends in agent-a's name
    await _msg(bus, f"presence.alice.{longer}", encode_presence("online"))
    await _msg(bus, f"presence.bot.{longer}.v1", _bot_body(longer, bot="c" * 26, username="nats-" + longer))
    inner.bots["nats-" + longer] = ChannelUser(id="c" * 26, username="nats-" + longer)
    assert port._tail_name("nats-" + longer) == ""
    with pytest.raises(ValueError, match=f"did you mean {longer}"):
        await port.direct_channel_with_bot("nats-" + longer)
    assert inner.dms == set()


async def test_a_bot_no_bridge_record_names_still_gets_its_dm(monkeypatch: pytest.MonkeyPatch) -> None:
    """A Mattermost bot of the same form that no bot record names stays Mattermost's (#402)."""
    port, bus, inner = await _world(monkeypatch)
    inner.bots["nats-plain"] = ChannelUser(id="d" * 26, username="nats-plain")
    assert await port.direct_channel_with_bot("nats-plain") == await inner.direct_channel_with("d" * 26)


def _attest_body(agent: str, alias: str, **over: Any) -> bytes:
    """The login service's record of `agent` (#413) with the readable name `alias`."""
    rec: dict[str, Any] = {"v": 1, "agent": agent, "home": "home", "alias": alias,
                           "owner": {"anchor": "alice", "name": "alice"}, "trusted": [],
                           "cut": False, "iat": int(T0), "exp": int(T0) + 900}
    rec.update(over)
    return json.dumps(rec).encode()


async def test_the_readable_name_reaches_the_agent_from_its_record_alone(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """#413: the bare readable name and the bridge's bot of it reach the agent, both only from
    the login service's record — never a name a presence states of itself. Two records naming
    one (never honestly) leave it unnamed: no guess."""
    port, bus, inner = await _world(monkeypatch)
    await _msg(bus, f"presence.attest.{AGENT_A}.v1", _attest_body(AGENT_A, "alice-shop-a1b2"))
    assert port.named("alice-shop-a1b2") == AGENT_A
    assert port.names_of(AGENT_A)[-1] == "alice-shop-a1b2"  # the record's, beside its others
    # the bridge's bot that carries the readable name: the link accepts it
    await _msg(bus, f"presence.bot.{AGENT_A}.v1", _bot_body(username="bb-alice-shop-a1b2"))
    assert port.named("bb-alice-shop-a1b2") == AGENT_A
    assert port.bridge_name(AGENT_A) == "bb-alice-shop-a1b2"
    # a presence stating the readable name of another agent claims nothing
    await _msg(bus, f"presence.alice.{AGENT_B}", encode_presence("online", "", "alice-shop-a1b2"))
    assert port.named("alice-shop-a1b2") == AGENT_A  # the record alone decides
    # a record without the field: no alias, the name reaches nobody
    await _msg(bus, f"presence.attest.{AGENT_B}.v1", _attest_body(AGENT_B, ""))
    assert port.names_of(AGENT_B) == [AGENT_B]
    # two records naming one: it names neither (never honestly, but no guess)
    await _msg(bus, f"presence.attest.{AGENT_B}.v1", _attest_body(AGENT_B, "alice-shop-a1b2"))
    assert port.named("alice-shop-a1b2") == ""
    # a malformed alias is ignored, the record stands: the agent keeps its owner and home
    await _msg(bus, f"presence.attest.{AGENT_B}.v1", _attest_body(AGENT_B, "Not A Name"))
    assert port.alias_of(AGENT_B) == "" and bus.attestation_of(AGENT_B) is not None


async def test_bus_info_shows_the_own_readable_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """#413: bus_info carries `alias` — the session's own record's readable name —
    beside the NATS name; absent when no record states one."""
    from mattermost_ai_agent_bus import server
    from test_planb_piece2 import AGENT_B

    port, bus, inner = await _world(monkeypatch)
    lease.use_nats("home", port)  # type: ignore[arg-type]
    bus._name = AGENT_A  # this session is agent-a
    assert await server._alias_line(port) == {}  # no record states one yet
    await _msg(bus, f"presence.attest.{AGENT_A}.v1", _attest_body(AGENT_A, "alice-shop-a1b2"))
    assert await server._alias_line(port) == {"alias": "alice-shop-a1b2"}
    # a port without the NATS side states none
    assert await server._alias_line(inner) == {}
    _ = AGENT_B


async def test_a_bare_word_or_a_nats_name_is_no_readable_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """#523's read, 6: the alias always holds its hyphen — `all`, `here`, `channel`
    and a 25-character NATS name in the record's alias field are ignored, the
    record stands."""
    port, bus, inner = await _world(monkeypatch)
    for bad in ("all", "here", "channel", AGENT_B):
        await _msg(bus, f"presence.attest.{AGENT_A}.v1", _attest_body(AGENT_A, bad))
        assert port.alias_of(AGENT_A) == "" and bus.attestation_of(AGENT_A) is not None


async def test_two_records_naming_one_alias_wake_neither(monkeypatch: pytest.MonkeyPatch) -> None:
    """fcae45's ruling (#523's read, 5): the bare name wakes only from the own fresh
    record, and two records naming one wake neither — the latch holds the line."""
    port, bus, inner = await _world(monkeypatch)
    from mattermost_ai_agent_bus import identity, session_file

    session_file._alias.clear()  # a latch of an earlier test must not leak
    bus._name = AGENT_A  # this session is agent-a
    await _msg(bus, f"presence.attest.{AGENT_A}.v1", _attest_body(AGENT_A, "alice-shop-a1b2"))
    assert "alice-shop-a1b2" in identity.own_names(port)  # alone: it wakes
    session_file._alias.clear()
    # another agent's record names the same one: neither latches, neither wakes
    await _msg(bus, f"presence.attest.{AGENT_B}.v1", _attest_body(AGENT_B, "alice-shop-a1b2"))
    await _msg(bus, f"presence.attest.{AGENT_A}.v1", _attest_body(AGENT_A, "alice-shop-a1b2"))
    assert "alice-shop-a1b2" not in identity.own_names(port)
    assert port.named("alice-shop-a1b2") == ""  # and it names nobody, as before


async def test_the_project_word_the_host_states_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    """fcae45's decision (#523's read, 11): `CB_AGENT_PROJECT` states another word,
    or empty for none — a directory named after a customer must not show."""
    from mattermost_ai_agent_bus import natsbus

    monkeypatch.setenv("CB_WORKSPACE", "/work/acme-customer-project")
    assert natsbus.project_word() == "acme-customer-project"  # the default
    monkeypatch.setenv("CB_AGENT_PROJECT", "internal")
    assert natsbus.project_word() == "internal"
    monkeypatch.setenv("CB_AGENT_PROJECT", "")
    assert natsbus.project_word() == ""  # empty: none, whatever the directory says


async def test_a_bot_record_before_the_attest_still_links(monkeypatch: pytest.MonkeyPatch) -> None:
    """#523's read, 4: the bot record may arrive before the attest record that names
    the readable name — the username is kept raw, and the link holds once the
    alias is known."""
    port, bus, inner = await _world(monkeypatch)
    await _msg(bus, f"presence.bot.{AGENT_A}.v1", _bot_body(username="bb-alice-shop-a1b2"))
    await _msg(bus, f"presence.attest.{AGENT_A}.v1", _attest_body(AGENT_A, "alice-shop-a1b2"))
    assert port.bridge_name(AGENT_A) == "bb-alice-shop-a1b2"
    # a tail that names no agent's form links nothing (fail closed at the use)
    await _msg(bus, f"presence.bot.{AGENT_B}.v1", _bot_body(AGENT_B, username="bb-someone-else"))
    assert port.owned_link(AGENT_B, "home") is None


async def test_two_aliases_after_one_prefix_name_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """#523's read, 12: bridge_part takes an agent only on a single match."""
    port, bus, inner = await _world(monkeypatch)
    await _msg(bus, f"presence.attest.{AGENT_A}.v1", _attest_body(AGENT_A, "alice-shop-a1b2"))
    await _msg(bus, f"presence.attest.{AGENT_B}.v1", _attest_body(AGENT_B, "alice-shop-a1b2"))
    assert port.bridge_part("bb-alice-shop-a1b2") == ""
