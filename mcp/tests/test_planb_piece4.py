"""Plan B piece 4 (ADR-014 phase 5, RT-6.41 step 6): with the switch `planb.on(4, home)` on,
every check of a trusted human and every agent's owner come from the login service's
attestation and account records, compared by anchor; nothing from the host's Mattermost ids,
a lookup with the bot token or a bot's description. Off, today's path.

Unit tests on the fakes of test_nats_port.py (the switch from CB_PLANB_TEST, which counts only
under pytest), the natsbus reading of the account records, and, with MM_TEST_NATS=1 and
CB_NATS_SERVER, one test against a real nats-server where the switch, the attestation and the
account record come from the PRESENCE stream as the login service writes them.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import time
from typing import Any

import pytest
from fakes import BOT, FakeBus, FakeRegistrar
from test_crown_nats import claimant
from test_nats_port import FakeNats, make
from test_natsbus import T0, FakeMsg, Rig, _api, _consumer_specs, _presence_reply, _unit_bus, until  # the rig fixture comes from conftest.py

from mattermost_ai_agent_bus import gate, lease, mandate, owners, planb, server
from mattermost_ai_agent_bus.events import PostEvent, ReactionEvent
from mattermost_ai_agent_bus.model import ChannelUser, Post, Reaction
from mattermost_ai_agent_bus.nats_port import NatsPort, person_id
from mattermost_ai_agent_bus.natsbus import UNBOUND, Attestation, BotRecord, NatsSettings
from mattermost_ai_agent_bus.websocket_inbox import ClassifiedEvent

HUMAN = "h" * 26      # alice's Mattermost account, bound to the anchor u1
VISITOR = "v" * 26    # a person bound to u9, whom this session does not trust
LOOSE = "l" * 26      # an account without a record
PEERBOT = "p" * 26    # a registrar bot of a peer agent, linked to NAME_A
FARBOT = "f" * 26     # a registrar bot of another owner's agent, linked to NAME_B
NAME_A = "a" * 25
NAME_B = "b" * 25
ALICE = (("u1", "alice"),)


@pytest.fixture
def on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(planb.TEST_ENV, "4")


def _boom(what: str) -> Any:
    async def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError(f"plan B piece 4: a Mattermost call for {what}")
    return boom


def _no_mattermost_trust(monkeypatch: pytest.MonkeyPatch, inner: FakeBus) -> None:
    """Every read the switch takes away fails the test when made."""
    for name in ("trusted_humans", "may_approve", "bot_description", "agent_owner",
                 "agent_attestation", "attestation_record"):
        monkeypatch.setattr(inner, name, _boom(name))


def _attest(fake: FakeNats, agent: str, owner: tuple[str, str], trusted: tuple[tuple[str, str], ...],
            cut: bool = False, exp: float | None = None) -> None:
    fake.owners[agent] = owner[0]
    fake.attestations[agent] = Attestation(owner[0], owner[1], trusted, cut,
                                           fake.server_now + 600 if exp is None else exp)


def _world(**chat: Any) -> tuple[NatsPort, FakeBus, FakeNats]:
    port, inner, fake = make(**chat)
    assert fake is not None
    fake.server_now = 1_000_000.0
    fake.accounts = {HUMAN: "u1", VISITOR: "u9"}
    _attest(fake, fake.name, ("u1", "alice"), ALICE)
    inner.trusted = {HUMAN: "alice", "x" * 26: "bob"}  # what the host's lookup would say
    return port, inner, fake


def _linked_bot(inner: FakeBus, fake: FakeNats, bot_id: str, username: str, name: str,
                tag: str | None = None) -> None:
    """A Mattermost bot whose status names `name`'s link tag (or `tag`) and whose NATS name's
    fresh presence names the bot back (RT-6.37 step 6)."""
    inner.names[bot_id] = username
    inner._agents.add(bot_id)
    shown = name[-26:][:16] if tag is None else tag
    inner.bots[username] = ChannelUser(bot_id, username, 1, custom_status={"text": f"working · ⇄{shown} · ~home"})
    fake.presence[name] = "online"
    fake.bots[name] = bot_id


# --- the switch off: today's path ----------------------------------------------------------------------

async def test_off_the_trusted_humans_and_owners_are_mattermosts_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the switch off, the host's Mattermost ids, the adapter's approval rule and the
    bot's description count as before; the login service's anchors only add people over NATS."""
    monkeypatch.delenv(planb.TEST_ENV, raising=False)
    port, inner, _fake = _world(descriptions={PEERBOT: "for @alice · trusts @alice"})
    assert await port.trusted_humans() == {HUMAN: "alice", "x" * 26: "bob", person_id("u1"): "alice"}
    assert await port.may_approve(HUMAN) is None  # the adapter's rule
    assert await port.bot_description(PEERBOT) == "for @alice · trusts @alice"
    assert await port.attested_circle(PEERBOT) is None
    assert port.trusted_source == inner.trusted_source
    # the reads judge nothing at the read, and a missing attestation closes nothing
    unseen = Post(id="q" * 26, channel_id="c" * 26, user_id=HUMAN, message="yes",
                  reactions=(Reaction(user_id=HUMAN, post_id="q" * 26, emoji_name="+1", create_at=1),))
    assert await port.unapproved([unseen]) == set()
    del _fake.attestations[_fake.name]
    assert not await port.trust_closed()


async def test_the_hooks_ids_count_with_the_switch_off_and_are_ignored_with_it_on(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.41 step 6: the start hook hands over CB_MM_TRUSTED_HUMAN_USER_IDS in every home,
    also one over NATS. With the switch off the server uses them as before; with it on it
    ignores them and takes the trusted humans from its own attestation alone."""
    monkeypatch.setenv("CB_MM_TRUSTED_HUMAN_USER_IDS", "z" * 26)
    monkeypatch.setenv("CB_TRUSTED_HUMANS", "zed")
    monkeypatch.delenv(planb.TEST_ENV, raising=False)
    port, inner, _fake = _world()
    inner.trusted = {"z" * 26: "zed"}  # what the client reads from those variables
    assert await port.trusted_humans() == {"z" * 26: "zed", person_id("u1"): "alice"}
    monkeypatch.setenv(planb.TEST_ENV, "4")
    _no_mattermost_trust(monkeypatch, inner)
    assert await port.trusted_humans() == {HUMAN: "alice", person_id("u1"): "alice"}


# --- the trusted humans -------------------------------------------------------------------------------

async def test_on_the_trusted_humans_are_the_attested_anchors_with_no_mattermost_read(
        on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.41 step 6: the trusted humans are the anchors of this session's own fresh
    attestation: each as a person over NATS, and each Mattermost account the login service's
    record binds to one of them; never the host's ids, never a lookup."""
    port, inner, _fake = _world()
    _no_mattermost_trust(monkeypatch, inner)
    assert await port.trusted_humans() == {HUMAN: "alice", person_id("u1"): "alice"}
    assert list(await port.trusted_humans())[0] == HUMAN  # a Mattermost account first, for a DM
    assert "login service" in port.trusted_source


@pytest.mark.parametrize("state", ["none", "expired", "another-name", "no-bus"])
async def test_on_without_a_fresh_own_attestation_nobody_is_trusted(
        on: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, state: str) -> None:
    """Fail closed: a missing or expired own attestation (or none for this session's name, or
    no bus) makes nobody a trusted human, and the host's Mattermost ids never come back."""
    port, inner, fake = _world()
    _no_mattermost_trust(monkeypatch, inner)
    if state == "none":
        del fake.attestations[fake.name]
    elif state == "expired":
        _attest(fake, fake.name, ("u1", "alice"), ALICE, exp=fake.server_now - 1)
    elif state == "another-name":
        fake.attestations = {NAME_A: fake.attestations.pop(fake.name)}
    else:
        port._bus = None
    caplog.set_level(logging.WARNING)
    assert await port.trusted_humans() == {}
    assert await port.trusted_humans() == {}
    assert await port.may_approve(HUMAN) is False
    assert "none yet" in port.trusted_source
    if state != "no-bus":
        assert sum("no fresh attestation of this session" in r.getMessage() for r in caplog.records) == 1


async def test_on_an_unbound_or_erased_account_is_no_trusted_human(on: None) -> None:
    """An account without a record, one bound to a person this session does not trust, and
    one whose record a stray message erased (the keys still know its anchor) are trusted by
    no one: trust comes only from a record that decodes."""
    port, _inner, fake = _world()
    fake.accounts[LOOSE] = UNBOUND
    trusted = await port.trusted_humans()
    assert VISITOR not in trusted and LOOSE not in trusted
    assert await port.may_approve(VISITOR) is False and await port.may_approve(LOOSE) is False


async def test_the_bus_binds_an_account_only_by_a_record_that_decodes() -> None:
    """natsbus.bound_accounts (RT-6.42 step 3): a record that decodes binds its account to its
    anchor, a stale one too (only `approver` needs it fresh); an erased record (a stray
    message) and `anchor` null bind none, although the keys still know the last anchor."""
    from test_people_over_nats import ACCOUNT, _account
    bus, _ = _unit_bus()
    bus._connected, bus._nc = True, object()  # type: ignore[assignment]

    async def presence(subject: str, seq: int, t: float, data: bytes) -> None:
        await bus._on_presence_msg(FakeMsg(subject, _presence_reply(bus, seq, seq, t), data))

    acct = f"presence.account.mattermost.{ACCOUNT}.v1"
    assert bus.bound_accounts() == {}
    await presence(acct, 1, T0, _account(exp=int(T0) + 900))
    assert bus.bound_accounts() == {ACCOUNT: "dembaca"}
    await presence(f"presence.-.{bus.name}", 2, T0 + 901, b'{"v":1,"status":"online"}')  # stale now
    assert bus.bound_accounts() == {ACCOUNT: "dembaca"} and not bus.approver("dembaca")
    await presence(acct, 3, T0 + 902, b"")  # erased
    assert bus.bound_accounts() == {} and bus.anchor_of_account(ACCOUNT) == "dembaca"
    await presence(acct, 4, T0 + 903, _account(anchor=None, name=None))
    assert bus.bound_accounts() == {}


# --- approvals ------------------------------------------------------------------------------------------

async def test_on_an_approval_needs_the_binding_to_a_trusted_anchor_and_no_approver_flag(on: None) -> None:
    """RT-6.41 step 6, the owner's decision of 2026-11-27 (#266): a Mattermost account approves
    when the login service's record binds it to one of the attested trusted anchors, and a
    person over NATS when its anchor is one of them; no approver record, so no 15 minutes
    after a login. An account bound to an untrusted anchor, an unbound one and `hu:-` never;
    without a fresh own attestation nobody (fail closed)."""
    port, _inner, fake = _world()
    assert not fake.approvers
    assert await port.may_approve(HUMAN) is True
    assert await port.may_approve(person_id("u1")) is True  # a person over NATS alike
    fake.approvers = {"u1", "u9"}
    assert await port.may_approve(VISITOR) is False  # an approver, but no trusted human here
    assert await port.may_approve(person_id("u9")) is False
    assert await port.may_approve(LOOSE) is False and await port.may_approve(person_id("-")) is False
    fake.attestations.pop(fake.name)
    assert await port.may_approve(HUMAN) is False and await port.may_approve(person_id("u1")) is False


async def test_on_an_untrusted_persons_event_on_mattermost_is_marked_for_the_reads(on: None) -> None:
    """A bound account's post or reaction that comes on Mattermost is judged as it comes: the
    reads mark it not_approver when its anchor is not a trusted one, or while the session had
    no fresh own attestation; a trusted human's is approved, with no approver record (#266)."""
    port, _inner, fake = _world()
    fake.attestations.pop(fake.name)  # no own attestation yet: judged without approval
    post = Post(id="q" * 26, channel_id="c" * 26, user_id=HUMAN, message="yes")
    other = Post(id="r" * 26, channel_id="c" * 26, user_id=VISITOR, message="yes")
    assert not await port.skip(PostEvent(post=post, channel_type=None, edited=False))
    assert not await port.skip(PostEvent(post=other, channel_type=None, edited=False))
    react = Reaction(user_id=HUMAN, post_id="a" * 26, emoji_name="+1", create_at=1)
    assert not await port.skip(ReactionEvent(react, "c" * 26))
    asked = Post(id="a" * 26, channel_id="c" * 26, user_id=BOT, message="ask", reactions=(react,))
    assert await port.unapproved([post, other, asked]) == {
        ("post", post.id), ("post", other.id), ("reaction", asked.id, "+1", HUMAN)}
    _attest(fake, fake.name, ("u1", "alice"), ALICE)
    later = Post(id="s" * 26, channel_id="c" * 26, user_id=HUMAN, message="yes")
    stranger = Post(id="t" * 26, channel_id="c" * 26, user_id=VISITOR, message="yes")
    assert not await port.skip(PostEvent(post=later, channel_type=None, edited=False))
    assert not await port.skip(PostEvent(post=stranger, channel_type=None, edited=False))
    # the visitor is bound to a person this session does not trust: no approval (the reads
    # show not_approver only on a trusted human's, slim.py)
    assert await port.unapproved([later, stranger]) == {("post", stranger.id)}


@pytest.mark.parametrize("gap", ["down", "no-attestation"])
async def test_on_an_answer_the_session_did_not_see_come_is_judged_by_the_binding(on: None, gap: str) -> None:
    """RT-6.42 step 9 at the read (the unmarked reads of the #264 review): a reaction or reply of a
    bound account that the session did not judge as it came, because it was down or reconnecting
    or read the thread from history, is judged by that account's record at the read: bound to a
    trusted anchor, it answers the ask with no approver record (#266; tasks.ask_answered, as
    remind and the open asks use it). One that came while the session had no own attestation
    was judged then, without approval, and stays so."""
    from mattermost_ai_agent_bus import tasks
    port, _inner, fake = _world()
    ask = Post(id="a" * 26, channel_id="c" * 26, user_id=BOT, message="ask", create_at=1)
    react = Reaction(user_id=HUMAN, post_id=ask.id, emoji_name="+1", create_at=2)
    reply = Post(id="b" * 26, channel_id="c" * 26, user_id=HUMAN, message="yes", root_id=ask.id, create_at=3)
    names = {HUMAN: "alice"}
    if gap == "no-attestation":  # it came, but this session had no attestation of its own then
        att = fake.attestations.pop(fake.name)
        assert not await port.skip(ReactionEvent(react, ask.channel_id))
        assert not await port.skip(PostEvent(post=reply, channel_type=None, edited=False))
        fake.attestations[fake.name] = att
    asked = Post(**{**ask.__dict__, "reactions": (react,)})

    async def answered() -> bool:
        unapproved = await port.unapproved([asked, reply])
        return tasks.ask_answered(asked, [asked, reply], [react], names, "alice",
                                  await port.trusted_humans(), unapproved)

    assert HUMAN in await port.trusted_humans() and not fake.approvers
    # unseen: judged now by the binding; seen without an own attestation: stays unapproved
    seen = {("post", reply.id), ("reaction", ask.id, "+1", HUMAN)}
    assert await port.unapproved([asked, reply]) == (set() if gap == "down" else seen)
    assert await answered() is (gap == "down")
    # a reply that comes now approves, with no approver record
    later = Post(id="d" * 26, channel_id="c" * 26, user_id=HUMAN, message="yes", root_id=ask.id, create_at=4)
    assert not await port.skip(PostEvent(post=later, channel_type=None, edited=False))
    assert ("post", later.id) not in await port.unapproved([later])
    assert tasks.ask_answered(ask, [ask, later], [], names, "alice", await port.trusted_humans(),
                              await port.unapproved([ask, later]))


async def test_on_each_account_bound_to_a_trusted_person_approves_without_a_flag(on: None) -> None:
    """The owner's decision of 2026-11-27 (#266) in place of the #264 review's fresh record of the
    account itself: two Mattermost accounts bound to one trusted person (u1), neither with an
    approver flag. Both are trusted humans and both approve: the record binds an account as
    long as the login service keeps it (a stale one too, natsbus.bound_accounts; it unbinds
    one that Mattermost no longer shows as proven), and the 15 minutes of the approver flag
    count for nothing here."""
    port, _inner, fake = _world()
    second = "k" * 26
    fake.accounts[second] = "u1"
    assert not fake.approver("u1")
    assert await port.may_approve(HUMAN) is True
    assert await port.may_approve(second) is True
    assert HUMAN in await port.trusted_humans() and second in await port.trusted_humans()
    post = Post(id="q" * 26, channel_id="c" * 26, user_id=HUMAN, message="yes")
    other = Post(id="r" * 26, channel_id="c" * 26, user_id=second, message="yes")
    assert not await port.skip(PostEvent(post=post, channel_type=None, edited=False))
    assert not await port.skip(PostEvent(post=other, channel_type=None, edited=False))
    assert await port.unapproved([post, other]) == set()


async def test_the_bus_binds_a_stale_record_and_approves_off_only_by_a_fresh_one() -> None:
    """natsbus.bound_accounts binds by a stale record too (plan B piece 4 approves by it, #266);
    natsbus.approver(anchor), the path with the piece off, stays true by any fresh record with
    `approver` of the anchor, and false once none is."""
    from test_people_over_nats import ACCOUNT, _account
    bus, _ = _unit_bus()
    bus._connected, bus._nc = True, object()  # type: ignore[assignment]
    second = "k" * 26

    async def presence(subject: str, seq: int, t: float, data: bytes) -> None:
        await bus._on_presence_msg(FakeMsg(subject, _presence_reply(bus, seq, seq, t), data))

    await presence(f"presence.account.mattermost.{ACCOUNT}.v1", 1, T0, _account(exp=int(T0) + 900))
    await presence(f"presence.account.mattermost.{second}.v1", 2, T0 + 600,
                   _account(account=second, exp=int(T0) + 1500))
    assert bus.approver("dembaca")
    await presence(f"presence.-.{bus.name}", 3, T0 + 901, b'{"v":1,"status":"online"}')  # the first stale
    assert bus.approver("dembaca") and bus.bound_accounts() == {ACCOUNT: "dembaca", second: "dembaca"}
    await presence(f"presence.account.mattermost.{second}.v1", 4, T0 + 902, _account(account=second, approver=False,
                                                                                     exp=int(T0) + 1500))
    assert not bus.approver("dembaca") and bus.bound_accounts() == {ACCOUNT: "dembaca", second: "dembaca"}


async def test_on_the_events_say_from_trusted_human_by_anchor(on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.8 step 3 by anchor: a post by the account bound to a trusted anchor is
    from_trusted_human and approves with no approver record (#266); the visitor's and an
    unbound account's are not; nothing reads the Mattermost trust."""
    from mattermost_ai_agent_bus import gate
    from mattermost_ai_agent_bus.websocket_inbox import ClassifiedEvent
    port, inner, fake = _world()
    _no_mattermost_trust(monkeypatch, inner)
    monkeypatch.setattr(server, "_get_client", lambda: port)
    monkeypatch.setattr(gate, "_coord", None)
    posts = [Post(id=c * 26, channel_id="c" * 26, user_id=u, message="hello")
             for c, u in (("1", HUMAN), ("2", VISITOR), ("3", LOOSE))]
    items = await server._event_items([ClassifiedEvent(kind="watched_channel", post=p) for p in posts])
    assert [i["from_trusted_human"] for i in items] == [True, False, False]
    assert not fake.approvers
    assert items[0]["trusted_human"] == "alice" and "not_approver" not in items[0]


# --- owners: peer or foreign ----------------------------------------------------------------------------

async def test_on_a_peer_is_classed_by_its_linked_name_with_no_description_read(
        on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """A peer's owner from its NATS name, which presence proves, and its trusted list from the
    login service's attestation: a registrar bot linked to a peer's name is a peer, one linked
    to another owner's name is foreign; no description, attestation or native owner is read."""
    port, inner, fake = _world(descriptions={PEERBOT: "for @alice · trusts @alice",
                                             FARBOT: "for @alice · trusts @alice"})
    _no_mattermost_trust(monkeypatch, inner)
    _linked_bot(inner, fake, PEERBOT, "agent-peer", NAME_A)
    _linked_bot(inner, fake, FARBOT, "agent-far", NAME_B)
    _attest(fake, NAME_A, ("u1", "alice"), ALICE)
    _attest(fake, NAME_B, ("u5", "carol"), (("u5", "carol"),))
    assert await owners.peer(port, PEERBOT)  # type: ignore[arg-type]
    assert await owners.foreign(port, {PEERBOT, FARBOT}) == {FARBOT: "carol"}  # type: ignore[arg-type]
    agent = await owners.read(port, PEERBOT)  # type: ignore[arg-type]
    assert agent is not None and agent.by_anchor and agent.owner == "u1" and agent.display() == "alice"
    assert await owners.peer(port, NAME_A) and not await owners.peer(port, NAME_B)  # type: ignore[arg-type]


@pytest.mark.parametrize("break_it", ["no-tag", "other-tag", "presence-names-another", "offline",
                                      "no-attestation", "cut"])
async def test_on_a_bot_without_a_proven_link_and_attestation_is_foreign(
        on: None, monkeypatch: pytest.MonkeyPatch, break_it: str) -> None:
    """In doubt foreign: a bot whose description says it is alice's is foreign without the
    two-sided link to a fresh NATS name with a usable attestation, or with a cut one."""
    port, inner, fake = _world(descriptions={PEERBOT: "for @alice · trusts @alice"})
    _no_mattermost_trust(monkeypatch, inner)
    _linked_bot(inner, fake, PEERBOT, "agent-peer", NAME_A,
                tag="" if break_it == "no-tag" else "b" * 16 if break_it == "other-tag" else None)
    _attest(fake, NAME_A, ("u1", "alice"), ALICE, cut=break_it == "cut")
    if break_it == "presence-names-another":
        fake.bots[NAME_A] = FARBOT
    elif break_it == "offline":
        fake.presence[NAME_A] = "offline"
    elif break_it == "no-attestation":
        del fake.attestations[NAME_A]
    assert not await owners.peer(port, PEERBOT)  # type: ignore[arg-type]
    assert PEERBOT in await owners.foreign(port, {PEERBOT})  # type: ignore[arg-type]


async def test_a_lapsed_record_says_unknown_with_its_reason(
        on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """#429 point 3: authority is unchanged — an expired record is foreign — but the event no
    longer says `owner: "none"`: it says `unknown` with `owner_reason: "record expired"`."""
    port, inner, fake = _world()
    _linked_bot(inner, fake, PEERBOT, "agent-peer", NAME_A)
    _attest(fake, NAME_A, ("u1", "alice"), ALICE)
    monkeypatch.setattr(server, "_get_client", lambda: port)
    monkeypatch.setattr(gate, "_coord", None)
    assert await owners.foreign(port, {PEERBOT}) == {}  # type: ignore[arg-type]  # fresh: a peer
    fake.attestations[NAME_A] = dataclasses.replace(fake.attestations[NAME_A],
                                                    exp=fake.server_now - 1)
    owners.reset()
    assert await owners.foreign(port, {PEERBOT}) == {PEERBOT: ""}  # type: ignore[arg-type]
    assert await owners.no_owner_reason(port, PEERBOT) == "record expired"  # type: ignore[arg-type]
    post = Post(id="1" * 26, channel_id="c" * 26, user_id=PEERBOT, message="hello")
    items = await server._event_items([ClassifiedEvent(kind="watched_channel", post=post)])
    assert items[0]["foreign"] and items[0]["owner"] == "unknown"
    assert items[0]["owner_reason"] == "record expired"


async def test_a_record_never_seen_says_no_record(
        on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """#429 point 3: the label tells an expired record from one that never came."""
    port, inner, fake = _world()
    _linked_bot(inner, fake, PEERBOT, "agent-peer", NAME_A)
    _attest(fake, NAME_A, ("u1", "alice"), ALICE)
    del fake.attestations[NAME_A]
    owners.reset()
    assert await owners.no_owner_reason(port, PEERBOT) == "no record"  # type: ignore[arg-type]


async def test_without_a_bot_the_own_bot_link_says_no_bot_link(
        on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """#429 point 3, the second way in: a session without a bot cannot read an agent's own
    bot's status, so the two-sided link is unknown — the reason says why, not "none"."""
    port, inner, fake = _world()
    _linked_bot(inner, fake, PEERBOT, "agent-peer", NAME_A)
    _attest(fake, NAME_A, ("u1", "alice"), ALICE)
    monkeypatch.setattr(inner, "usernames", _boom("usernames"))
    monkeypatch.setattr(inner, "bots_named", _boom("bots_named"))
    monkeypatch.setattr("mattermost_ai_agent_bus.identity.bot_less", lambda client: True)
    assert await port.agent_owner(PEERBOT) == ""
    assert await owners.no_owner_reason(port, PEERBOT) == "no bot link without a bot"


async def test_on_a_bot_no_fresh_presence_names_costs_no_mattermost_read(
        on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """A Mattermost bot that no fresh NATS presence names has no owner, decided without a read."""
    port, inner, _fake = _world()
    _no_mattermost_trust(monkeypatch, inner)
    monkeypatch.setattr(inner, "usernames", _boom("usernames"))
    monkeypatch.setattr(inner, "bots_named", _boom("bots_named"))
    assert await port.agent_owner(PEERBOT) == ""
    assert await port.attested_circle(PEERBOT) is None


async def test_on_my_own_bot_takes_my_attestation_and_its_absence_keeps_the_split_on(
        on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """The session's own owner and trusted list come from its own attestation; without one my
    bot's owner is not readable (None), so the owner split stays on in doubt (ADR-016) and no
    agent becomes a peer by the gap."""
    monkeypatch.setenv("CB_TRUSTED_HUMANS", "alice")
    port, inner, fake = _world()
    _no_mattermost_trust(monkeypatch, inner)
    _linked_bot(inner, fake, PEERBOT, "agent-peer", NAME_A)
    _attest(fake, NAME_A, ("u1", "alice"), ALICE)
    assert await port.agent_owner(BOT) == "alice"
    names, me = await owners.mine(port)  # type: ignore[arg-type]
    assert names == {"alice"} and me == BOT
    del fake.attestations[fake.name]
    owners.reset()
    assert await port.agent_owner(BOT) is None
    names, _ = await owners.mine(port)  # type: ignore[arg-type]
    assert names is owners.NOBODY  # the split stays on, and not by the configured names
    assert not await owners.peer(port, PEERBOT)  # type: ignore[arg-type]  # no own anchors: foreign


async def test_on_without_a_fresh_own_attestation_fail_closed_needs_no_host_variable(
        on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail closed without the host (the #264 review): with no trusted variable set (a harness without the corral
    hook) and no fresh own attestation, the gate stays on and names_in_doubt gives NOBODY, also
    right after names were read (no grace for the last ones): no agent becomes a peer and
    nobody's post passes the gate. With the attestation back, its names. With the switch off
    and nothing configured, the gate is off as before."""
    from mattermost_ai_agent_bus import gate
    assert not owners.configured()
    port, inner, fake = _world()
    _linked_bot(inner, fake, PEERBOT, "agent-peer", NAME_A)
    _attest(fake, NAME_A, ("u1", "alice"), ALICE)
    assert not await port.trust_closed()
    assert await gate.active(port) and await owners.peer(port, PEERBOT)  # type: ignore[arg-type]
    assert await owners.names_in_doubt(port) == ({"alice"}, BOT)  # type: ignore[arg-type]
    att = fake.attestations.pop(fake.name)
    assert await port.trust_closed()
    assert await gate.active(port)
    names, me = await owners.names_in_doubt(port)  # type: ignore[arg-type]
    assert names is owners.NOBODY and me == BOT
    assert not await owners.peer(port, PEERBOT)  # type: ignore[arg-type]
    assert PEERBOT in await owners.foreign(port, {PEERBOT})  # type: ignore[arg-type]
    fake.attestations[fake.name] = att
    assert await owners.names_in_doubt(port) == ({"alice"}, BOT)  # type: ignore[arg-type]
    monkeypatch.delenv(planb.TEST_ENV)
    del fake.attestations[fake.name]
    inner.trusted = {}
    assert not await port.trust_closed() and not await gate.active(port)


async def test_on_the_crown_compares_by_anchor_before_any_record_was_seen(on: None) -> None:
    """With the switch on, a claimant without a usable record never stands by a name in its
    presence subject, also before any record was seen in this process (records_on)."""
    port, _inner, fake = _world()
    fake.attestations.clear()  # no record of anyone
    assert port._records_on()
    fake.owners[NAME_A] = "alice"  # before the import an anchor is a name
    assert await port.agent_owner(NAME_A) == ""


async def test_on_the_crown_reads_the_trusted_names_without_a_lookup(on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """NatsPort.prime (RT-6.38) takes the names of this session's own attestation."""
    port, inner, _fake = _world()
    _no_mattermost_trust(monkeypatch, inner)
    await port.prime()
    assert port._names == {"alice"}


async def test_on_a_linked_mirror_keeps_its_crown_after_the_import(on: None) -> None:
    """lease._linked_owned: the bot's owner (the linked name's attested one, by anchor) is
    compared by the name it shows, so a mirror stays linked when anchor and name differ."""
    port, inner, fake = _world()
    _linked_bot(inner, fake, PEERBOT, "agent-peer", NAME_A)
    _attest(fake, NAME_A, ("sub-1", "alice"), (("sub-1", "alice"),))
    rows = [{"id": PEERBOT, "text": f"working · ⇄{NAME_A[-26:][:16]} · ~home"}]
    assert await lease._linked_owned(port, port, rows) == {PEERBOT: NAME_A}  # type: ignore[arg-type]


async def test_on_an_attestation_outage_gives_no_session_the_crown_until_the_records_return(on: None) -> None:
    """RT-6.38 step 1, #397: two bot-less sessions of one circle claim the home while the login
    service writes no records (an outage). Neither sees itself as the only claimant and holder:
    both views are not known (never free, never mine). One record back is not enough; once
    both are, both views name the same one holder, the lower claim."""
    port, _inner, fake = _world()
    fake.attestations.clear()
    me = fake.name
    claimant(fake, me, 30, owner="u1")
    claimant(fake, NAME_A, 20, owner="u1")
    await port.prime()

    def view_of(name: str) -> lease.CrownView | None:
        fake.name = name  # the same bus as each session reads it
        try:
            return port.crown_view("home")
        finally:
            fake.name = me

    assert view_of(me) is None and view_of(NAME_A) is None
    _attest(fake, me, ("u1", "alice"), ALICE)
    assert view_of(me) is None and view_of(NAME_A) is None  # the other's record is still missing
    _attest(fake, NAME_A, ("u1", "alice"), ALICE)
    await port.prime()
    views = [view_of(me), view_of(NAME_A)]
    assert all(v is not None and v.holder == NAME_A for v in views)
    assert [v.mine for v in views if v is not None] == [False, True]
    # a record that expires again (a failed renewal) makes the view not known once more
    _attest(fake, NAME_A, ("u1", "alice"), ALICE, exp=fake.server_now - 1)
    assert view_of(me) is None and view_of(NAME_A) is None


# --- the mandate ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("author,counts", [(HUMAN, True), (VISITOR, False), (LOOSE, False)])
async def test_on_a_mandate_counts_only_by_a_trusted_anchor(
        on: None, monkeypatch: pytest.MonkeyPatch, author: str, counts: bool) -> None:
    """RT-6.26 step 2 by anchor: a pinned mandate counts when its author's account is bound to
    a trusted anchor of this session's attestation; a visitor's or an unbound one's does not.
    The switches are read (piece 4 on, 5 off: the pinned-post path); CB_PLANB_TEST naming piece 4
    alone does not stand in for them (#385)."""
    port, inner, _fake = _world()
    _no_mattermost_trust(monkeypatch, inner)
    monkeypatch.setattr(planb, "_source", lambda _ch: frozenset({4}))
    monkeypatch.setattr(planb, "_known", lambda: True)
    monkeypatch.setattr(planb, "_held", lambda _ch: frozenset({4}))
    inner.names.update({HUMAN: "alice", VISITOR: "visitor", LOOSE: "loose"})
    inner.pinned = [{"id": "m" * 26, "user_id": author, "channel_id": "c" * 26,
                     "message": "mandate: \U0001F451 of ~other", "create_at": int(time.time() * 1000) - 60_000,
                     "is_pinned": True}]
    got, why = await mandate.current(port)  # type: ignore[arg-type]
    assert (got is not None) is counts, why
    if counts:
        assert got is not None and got.by == "alice" and got.by_id == HUMAN


# --- against a real server ----------------------------------------------------------------------------------

async def _agent4(rig: Rig, who: str) -> tuple[NatsPort, FakeBus]:
    """An agent whose presence consumer delivers the login service's records, as
    consumers/manager.go makes it: attestations, account records and the home's plan B record."""
    inner = FakeBus(FakeRegistrar())
    inner.registrar.session = inner.registrar.info
    inner.work_channel_name = "home"
    name = rig.names[who]
    for stream, cname, cfg in _consumer_specs(name, ["home"], {}):
        if cname.endswith("_presence"):
            cfg = cfg | {"filter_subjects": [*cfg["filter_subjects"],
                                             "presence.account.mattermost.*.v1"]}  # planb: _consumer_specs
        await _api(rig.admin, f"$JS.API.CONSUMER.CREATE.{stream}.{cname}", {"stream_name": stream, "config": cfg})
    port = NatsPort(inner, NatsSettings(servers=(rig.url,), home="home"), ("home",),  # type: ignore[arg-type]
                    bus_options={"heartbeat_sec": 0.2})
    await port.start(rig.logins[who], owner=who)
    return port, inner


async def _publish(rig: Rig, subject: str, body: dict[str, Any]) -> None:
    """As the login service writes a record (the streams acknowledge nothing: no_ack)."""
    await rig.admin.publish(subject, json.dumps(body).encode())
    await rig.admin.flush()


async def test_against_a_real_server_no_records_give_no_crown_and_their_arrival_exactly_one(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.38 step 1, #397: two sessions without a bot (alice's and bob's, peers by their
    records) claim the home over a real server before the login service wrote any attestation:
    neither holds the crown, each view is not known. Once both records are on the PRESENCE
    stream, the normal election resumes and exactly one of them holds it."""
    monkeypatch.setenv(planb.TEST_ENV, "4")
    a, _ia = await _agent4(rig, "alice")
    b, _ib = await _agent4(rig, "bob")
    try:
        ports = (a, b)
        names = [rig.names["alice"], rig.names["bob"]]
        for p in ports:
            bus = p._bus
            assert bus is not None
            await until(lambda bus=bus: bus.synced and all(bus.is_member("home", n) for n in names),
                        what="both memberships")
            await p.claim("home")
        for p in ports:
            bus = p._bus
            assert bus is not None
            await until(lambda bus=bus: set(bus.claim_info("home")) >= set(names), what="both claims")
            await p.prime()
        assert [p.crown_view("home") for p in ports] == [None, None]
        now = int(time.time())
        circle = [{"anchor": "alice", "name": "alice"}, {"anchor": "bob", "name": "bob"}]
        for who, name in zip(("alice", "bob"), names, strict=True):
            await _publish(rig, f"presence.attest.{name}.v1", {
                "v": 1, "agent": name, "owner": {"anchor": who, "name": who},
                "trusted": circle, "cut": False, "iat": now, "exp": now + 900})
        for p in ports:
            bus = p._bus
            assert bus is not None
            await until(lambda bus=bus: all(bus.attestation_of(n) is not None for n in names),
                        what="both records")
            await p.prime()
        views = [p.crown_view("home") for p in ports]
        assert all(v is not None for v in views), views
        assert len({v.holder for v in views if v is not None}) == 1
        assert sorted(v.mine for v in views if v is not None) == [False, True]
    finally:
        for p in ports:
            await p.stop()


async def test_against_a_real_server_the_switch_and_the_records_decide(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The switch from the home's plan B record, this session's attestation and a person's
    account record, all on the PRESENCE stream as the login service writes them: the trusted
    humans are the attested anchor and the bound account, which approves without an approver
    flag (#266) while an account bound to an untrusted anchor does not, and no Mattermost trust
    is read. Before the record names piece 4, the old path."""
    monkeypatch.delenv(planb.TEST_ENV, raising=False)
    now = int(time.time())
    await _publish(rig, "presence.planb.home.v1", {"v": 1, "channel": "home", "pieces": []})
    port, inner = await _agent4(rig, "alice")
    try:
        inner.trusted = {"x" * 26: "bob"}
        name = rig.names["alice"]
        await _publish(rig, f"presence.attest.{name}.v1", {
            "v": 1, "agent": name, "owner": {"anchor": "alice", "name": "alice"},
            "trusted": [{"anchor": "alice", "name": "alice"}], "cut": False, "iat": now, "exp": now + 900})
        for account, anchor, approver in ((HUMAN, "alice", False), (VISITOR, "carol", True)):
            await _publish(rig, f"presence.account.mattermost.{account}.v1", {
                "v": 1, "account": account, "anchor": anchor, "name": anchor, "approver": approver,
                "token_iat": now, "iat": now, "exp": now + 900})
        bus = port._bus
        assert bus is not None
        await until(lambda: bus.attestation_of(name) is not None and len(bus.bound_accounts()) == 2,
                    what="the attestation and the account records")
        assert not planb.on(4, "home")
        assert "x" * 26 in await port.trusted_humans()  # off: the host's ids, as before
        await _publish(rig, "presence.planb.home.v1", {"v": 1, "channel": "home", "pieces": [4]})
        await until(lambda: planb.on(4, "home"), what="the plan B record naming piece 4")
        _no_mattermost_trust(monkeypatch, inner)
        assert await port.trusted_humans() == {HUMAN: "alice", person_id("alice"): "alice"}
        assert await port.may_approve(HUMAN) is True and await port.may_approve(VISITOR) is False
    finally:
        await port.stop()

async def test_a_read_back_post_is_judged_by_the_record_that_covered_its_time(
        on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """#438: a post read from history is judged by the attestation that covered its time, so an
    agent that was a peer when it posted stays one after its credential expired; a time no kept
    record covers takes the live rule (decision 11 as corrected), so it is "owner not known now"
    ('') only when the live record is gone too. A live read keeps the fresh rule."""
    port, inner, fake = _world()
    _no_mattermost_trust(monkeypatch, inner)
    first = Attestation("u1", "alice", ALICE, False, 1_600.0)
    second = Attestation("u1", "alice", ALICE, False, 2_600.0)
    _attest(fake, NAME_A, ("u1", "alice"), ALICE)  # the presence subject's anchor
    fake.owners[NAME_A] = "u1"  # the presence subject proves the anchor
    fake.attestations[NAME_A] = second
    fake.attestation_written[NAME_A] = [(1_000.0, first), (2_000.0, second)]
    fake.server_now = 2_100.0
    assert await port.agent_owner(NAME_A) == "alice"                 # live, fresh
    assert await port.agent_owner(NAME_A, at=1_500.0) == "alice"     # the first record covered it
    assert await port.agent_owner(NAME_A, at=2_500.0) == "alice"     # the second one
    assert await port.agent_owner(NAME_A, at=900.0) == "alice"       # before every record: the live rule
    # the live record is gone: the live rule fails closed, the history rule still judges
    fake.attestations[NAME_A] = Attestation("u1", "alice", ALICE, False, 2_000.0)
    fake.server_now = 2_100.0
    assert await port.agent_owner(NAME_A) == ""
    assert await port.agent_owner(NAME_A, at=1_500.0) == "alice"
    assert await port.agent_owner(NAME_A, at=900.0) == ""            # no record then, none now


def test_no_approval_path_passes_a_posts_time() -> None:
    """#438: a post's time reaches only the read-back judgement - `gate.author_classes` from the
    task rows, and the port/owners forwarding - never an approval's `owners.read`/`foreign`.
    Pinned over the sources, so a later call cannot quietly judge an approval by a past record
    (RT-6.41 step 4)."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "src" / "mattermost_ai_agent_bus"
    def calls(path: Path, funcs: tuple[str, ...]) -> list[str]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        with_at: list[str] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            if not isinstance(fn, ast.Attribute) or fn.attr not in funcs:
                continue
            if any(k.arg == "at" for k in node.keywords):
                with_at.append(fn.attr)
        return with_at

    owners_at = {p.name: n for p in sorted(root.glob("*.py"))
                 if (n := len(calls(p, ("read", "known", "foreign"))))}
    # only the gate's pass-through (fed by the task rows) and the replayed-event read
    assert owners_at == {"gate.py": 1, "server.py": 1}, owners_at
    # the port's own reads take it only where owners.py forwards it (plus the port's forwarding)
    assert calls(root / "owners.py", ("agent_owner", "attested_circle")) == [
        "agent_owner", "attested_circle"], "owners.read must pass at= to both"
    # and the call that feeds the gate is the task rows' only
    server = (root / "server.py").read_text(encoding="utf-8")
    # the two read-back judgements: the task rows (through the gate) and a replayed event
    assert server.count("gate.author_classes(") == 2  # the signature's use in _tasks and the call
    assert "gate.author_classes(\n                client, roots, at=" in server
    assert "async def _replayed_foreign(" in server  # _event_items, only for `replayed` events
    assert server.count("_replayed_foreign(") == 2  # the definition and its one call


async def test_a_bot_less_session_links_a_bot_by_its_record_alone(
        on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """#438: a session without a bot cannot read a bot's Mattermost status, so a bot is linked
    by the bridge's fresh record alone - no Mattermost call. Without a record there is no link
    (never the presence's `bot` field alone), and that is logged once."""
    port, inner, fake = _world()
    _no_mattermost_trust(monkeypatch, inner)
    monkeypatch.setattr(inner, "usernames", _boom("usernames"))
    monkeypatch.setattr(inner, "bots_named", _boom("bots_named"))
    monkeypatch.setattr("mattermost_ai_agent_bus.identity.bot_less", lambda client: True)
    _attest(fake, NAME_A, ("u1", "alice"), ALICE)
    record = BotRecord(agent=NAME_A, bot=PEERBOT, username="nats-" + NAME_A,
                       owner_account=HUMAN, exp=fake.server_now + 60)
    monkeypatch.setattr(port, "_known2",
                        lambda ids: ({PEERBOT: (NAME_A, record)}, {PEERBOT}) if PEERBOT in ids else ({}, set()))
    assert await port.agent_owner(PEERBOT) == "alice"
    assert await port.attested_circle(PEERBOT) is not None
    # no fresh record: no link, decided without any Mattermost call
    monkeypatch.setattr(port, "_known2", lambda ids: ({}, set()))
    assert await port.agent_owner(PEERBOT) == ""
    assert await port.attested_circle(PEERBOT) is None


# --- decision 11 (#448): a read-back post may only make the label right, never wider -----------------

async def _history_world(monkeypatch: pytest.MonkeyPatch) -> tuple[NatsPort, FakeNats, float]:
    """A peer agent NAME_A whose earlier record, written 1600 s ago and expired 1000 s ago, the
    session kept (attestation_covering); today's record is fresh unless a test takes it away."""
    port, inner, fake = _world()
    _no_mattermost_trust(monkeypatch, inner)
    monkeypatch.setattr(owners, "_last", {})  # no grace from an earlier test
    now = fake.server_now
    _attest(fake, NAME_A, ("u1", "alice"), ALICE)
    fake.attestation_written[NAME_A] = [(now - 1600, Attestation("u1", "alice", ALICE, False, now - 1000))]
    return port, fake, now


async def test_decision_11_a_time_no_record_covered_takes_the_live_rule(
        on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Decision 11 (1), as corrected (fcae45, 2026-12-02): a post from a time no kept record
    covered is judged by the live rule, never wider. A gone agent (no fresh record) stays
    foreign; a live peer stays a peer, so its old TASK roots are not lost; a covered time is
    judged by its own record."""
    port, fake, now = await _history_world(monkeypatch)
    assert await owners.foreign(port, {NAME_A}, at={NAME_A: now - 5000}) == {}  # type: ignore[arg-type]
    assert await owners.foreign(port, {NAME_A}, at={NAME_A: now - 1300}) == {}  # type: ignore[arg-type]
    del fake.attestations[NAME_A]  # gone today
    assert NAME_A in await owners.foreign(port, {NAME_A}, at={NAME_A: now - 5000})  # type: ignore[arg-type]
    assert await owners.foreign(port, {NAME_A}, at={NAME_A: now - 1300}) == {}  # type: ignore[arg-type]


async def test_a_live_peers_task_root_older_than_the_kept_history_is_still_a_task(
        on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """fcae45's read of #448: after a session start the session keeps only the newest record of
    each agent. A live peer's TASK root from hours before, which no kept record covers, is still
    a peer's (a task row), by the live rule; a gone agent's is not."""
    port, fake, now = await _history_world(monkeypatch)
    fake.attestation_written[NAME_A] = [(now - 300, fake.attestations[NAME_A])]  # only the newest
    root = _post("t", NAME_A, now - 6 * 3600)
    assert await gate.author_classes(port, [root], at=server._post_times([root])) == [gate.AGENT]  # type: ignore[arg-type]
    del fake.attestations[NAME_A]
    assert await gate.author_classes(port, [root], at=server._post_times([root])) == [gate.FOREIGN]  # type: ignore[arg-type]


async def test_decision_11_a_record_of_that_time_naming_another_owner_is_never_todays_peer(
        on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Decision 11 (2): a record that covered the post's time but names another owner than the one
    the agent's presence pins today. The case cannot arise honestly: a NATS name is a hash over
    the owner and the host key (services/auth/internal/callout/service.go, `name`), so one name
    has one owner for good, and the presence subject pins that owner's anchor (perms.go);
    `_circle` takes a record only when its owner anchor is the pinned one. So such a record is
    refused and the post is foreign: never a peer of today's owner, never another owner's word
    taken - the fail-closed reading of "judged by that time's owner"."""
    port, fake, now = await _history_world(monkeypatch)
    fake.attestation_written[NAME_A] = [(now - 1600, Attestation("u5", "carol", (("u5", "carol"),), False, now - 1000))]
    assert NAME_A in await owners.foreign(port, {NAME_A}, at={NAME_A: now - 1300})  # type: ignore[arg-type]
    assert await owners.foreign(port, {NAME_A}) == {}  # type: ignore[arg-type]  # the live read: today's record


async def test_decision_11_a_record_that_cannot_be_read_now_keeps_the_post_foreign(
        on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Decision 11 (3): when the record cannot be judged now - the agent's presence no longer pins
    an anchor, or the bus is down - a covered time is foreign, never "no record, so a peer"."""
    port, fake, now = await _history_world(monkeypatch)
    fake.owners.pop(NAME_A)  # no presence anchor to compare the record with
    assert NAME_A in await owners.foreign(port, {NAME_A}, at={NAME_A: now - 1300})  # type: ignore[arg-type]
    port, fake, now = await _history_world(monkeypatch)
    port._fatal = RuntimeError("the bus is down")  # no bus at all
    assert NAME_A in await owners.foreign(port, {NAME_A}, at={NAME_A: now - 1300})  # type: ignore[arg-type]


async def test_decision_11_nothing_read_from_history_approves_or_lifts_a_live_judgement(
        on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Decision 11 (4): a covered time makes the read-back label right, and nothing more. With
    today's record gone, the read-back post is a peer, but the live power checks (`peer`, the
    live `foreign`) stay foreign right after the history judgement, and no approval path takes a
    time (test_no_approval_path_passes_a_posts_time)."""
    port, fake, now = await _history_world(monkeypatch)
    del fake.attestations[NAME_A]  # today's record is gone
    assert await owners.foreign(port, {NAME_A}, at={NAME_A: now - 1300}) == {}  # type: ignore[arg-type]
    assert not await owners.peer(port, NAME_A)  # type: ignore[arg-type]
    assert NAME_A in await owners.foreign(port, {NAME_A})  # type: ignore[arg-type]


async def test_decision_11_a_history_peer_still_approves_nothing(on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """Decision 11 (4), as named: a post read from history that is judged a peer at its time still
    approves nothing - whatever its label. An agent never approves (no ✅ and no ask answer count
    from it: only a trusted human's, `may_approve`), and a mandate takes its holder by the live
    check (`mandate._nats_peer` through `owners.peer`), which no time reaches."""
    from mattermost_ai_agent_bus import mandate

    port, fake, now = await _history_world(monkeypatch)
    del fake.attestations[NAME_A]  # today's record is gone; the time the post was written is covered
    assert await owners.foreign(port, {NAME_A}, at={NAME_A: now - 1300}) == {}  # type: ignore[arg-type]
    assert not await port.may_approve(NAME_A)  # an agent approves no ask, history or not
    assert not await mandate._nats_peer(port, NAME_A, None)  # type: ignore[arg-type]  # no mandate holder
    assert not await mandate._nats_peer(port, NAME_A, "u1")  # type: ignore[arg-type]


async def test_a_judgement_of_an_old_time_feeds_no_grace_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """#448 (6qqn47u2's edge case): `owners.known` keeps the owner it last read live for a short
    grace when a later read fails; a judgement of an old time (`at`) must not feed it, or reading
    back an old record would widen a later live judgement. A live read still does (the control)."""
    cache: dict[str, tuple[float, owners.Owner]] = {}
    monkeypatch.setattr(owners, "_last", cache)
    peer = owners.Owner(owner="u1", trusts=frozenset(), cut=False, by_anchor=True)
    readable = {"history": True, "live": False}

    async def read(_client: Any, _uid: str, *, at: float | None = None) -> owners.Owner | None:
        return peer if readable["history" if at is not None else "live"] else None

    monkeypatch.setattr(owners, "read", read)
    assert await owners.known(None, NAME_A, at=1_000.0) is peer  # type: ignore[arg-type]
    assert NAME_A not in cache
    assert await owners.known(None, NAME_A) is None  # type: ignore[arg-type]  # no grace from history
    readable["live"] = True
    assert await owners.known(None, NAME_A) is peer  # type: ignore[arg-type]  # a live read is cached
    readable["live"] = False
    assert await owners.known(None, NAME_A) is peer  # type: ignore[arg-type]  # and holds its grace


def test_the_attestation_history_window_and_its_bounds() -> None:
    """#448 (6qqn47u2's edge case), on the bus's own code: a record covers `written - 60 <= at <=
    exp + 60`; the history keeps the newest ATTEST_KEEP records and none older than ATTEST_KEEP_SEC
    before the newest; an older record that arrives late is not taken; a time outside every kept
    record is no record (foreign, decision 11 test 1)."""
    from types import SimpleNamespace

    from mattermost_ai_agent_bus import natsbus

    bus = SimpleNamespace(_attest={})
    keep = natsbus.NatsBus._keep_attestation
    cover = natsbus.NatsBus.attestation_covering
    att = Attestation("u1", "alice", ALICE, False, 2_000.0)
    keep(bus, NAME_A, 1, 1_000.0, att)  # type: ignore[arg-type]
    assert cover(bus, NAME_A, 940.0) is att and cover(bus, NAME_A, 2_060.0) is att  # type: ignore[arg-type]
    assert cover(bus, NAME_A, 939.0) is None and cover(bus, NAME_A, 2_061.0) is None  # type: ignore[arg-type]
    keep(bus, NAME_A, 0, 900.0, Attestation("u9", "x", (), False, 9_999.0))  # type: ignore[arg-type]
    assert len(bus._attest[NAME_A]) == 1  # an older record arriving late is not taken
    for i in range(2, natsbus.ATTEST_KEEP + 3):  # more than the count keeps
        keep(bus, NAME_A, i, 1_000.0 + i, Attestation("u1", "alice", ALICE, False, 2_000.0 + i))  # type: ignore[arg-type]
    assert len(bus._attest[NAME_A]) == natsbus.ATTEST_KEEP
    newest = 1_100.0 + natsbus.ATTEST_KEEP_SEC  # every earlier record more than ATTEST_KEEP_SEC before it
    keep(bus, NAME_A, 99, newest, Attestation("u1", "alice", ALICE, False, newest + 900))  # type: ignore[arg-type]
    assert len(bus._attest[NAME_A]) == 1  # every record more than ATTEST_KEEP_SEC before the newest is gone
    assert cover(bus, NAME_A, 1_500.0) is None  # the dropped records cover nothing any more  # type: ignore[arg-type]


# --- #448 delta read: one post's time never judges another post ---------------------------------------

def _post(pid: str, author: str, at: float, root: str = "") -> Post:
    return Post(id=pid * 26, channel_id="c" * 26, user_id=author, message="TASK x", root_id=root,
                create_at=int(at * 1000))


@pytest.mark.parametrize("order", ["old-first", "new-first"])
async def test_two_read_back_posts_of_one_author_are_judged_each_by_its_own_time(
        on: None, monkeypatch: pytest.MonkeyPatch, order: str) -> None:
    """ntag3bx2's read of #448: the time is a post's, never its author's. Of two task roots by one
    agent, the one from a time no record covered stays foreign and the covered one is a peer's,
    in either order; a post without a time beside them keeps the live rule."""
    port, fake, now = await _history_world(monkeypatch)
    del fake.attestations[NAME_A]  # today's record is gone: live, foreign
    old, covered, live = _post("o", NAME_A, now - 5000), _post("n", NAME_A, now - 1300), _post("l", NAME_A, now)
    posts = [old, covered] if order == "old-first" else [covered, old]
    classes = dict(zip([p.id for p in posts], await gate.author_classes(
        port, posts, at=server._post_times(posts)), strict=True))  # type: ignore[arg-type]
    assert classes == {old.id: gate.FOREIGN, covered.id: gate.AGENT}
    mixed = [covered, live]
    assert await gate.author_classes(port, mixed, at=server._post_times([covered])) == [  # type: ignore[arg-type]
        gate.AGENT, gate.FOREIGN]


async def test_a_live_event_beside_a_replayed_one_of_the_same_agent_keeps_the_live_rule(
        on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """ntag3bx2's read of #448, tried through `_event_items`: today's record gone, a live event and
    a replayed one of the same agent in one batch. The replayed one is judged by the record of
    its time (a peer's); the live one stays foreign, as alone."""
    port, fake, now = await _history_world(monkeypatch)
    del fake.attestations[NAME_A]
    monkeypatch.setattr(server, "_get_client", lambda: port)
    live = ClassifiedEvent(kind="watched_channel", post=_post("l", NAME_A, now))
    back = ClassifiedEvent(kind="watched_channel", post=_post("r", NAME_A, now - 1300), replayed=True)
    alone = await server._event_items([live], raw=True)
    both = await server._event_items([live, back], raw=True)
    assert alone[0].get("foreign") is True
    assert both[0].get("foreign") is True and both[0]["from_agent"]
    assert not both[1].get("foreign") and both[1]["from_agent"] and both[1]["replayed"]


def test_an_older_record_never_stands_in_for_a_newer_one_that_did_not_reach_the_time() -> None:
    """ntag3bx2's read of #448: the newest record written by the time decides; when it ended
    before the time, the post is not covered, though an older, longer record would reach it."""
    from types import SimpleNamespace

    from mattermost_ai_agent_bus import natsbus

    bus = SimpleNamespace(_attest={})
    older = Attestation("u1", "alice", ALICE, False, 2_000.0)
    newer = Attestation("u1", "alice", ALICE + (("u7", "dave"),), False, 1_150.0)
    natsbus.NatsBus._keep_attestation(bus, NAME_A, 1, 1_000.0, older)  # type: ignore[arg-type]
    natsbus.NatsBus._keep_attestation(bus, NAME_A, 2, 1_100.0, newer)  # type: ignore[arg-type]
    cover = natsbus.NatsBus.attestation_covering
    assert cover(bus, NAME_A, 1_500.0) is None  # type: ignore[arg-type]
    assert cover(bus, NAME_A, 1_120.0) is newer and cover(bus, NAME_A, 1_020.0) is older  # type: ignore[arg-type]


async def test_an_old_time_unreadable_now_is_foreign_not_the_live_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Decision 11 (3), on the grace: a live read cached the owner; a judgement at a post's time
    that cannot read a record gives None (foreign), never the cached live owner."""
    monkeypatch.setattr(owners, "_last", {})
    peer = owners.Owner(owner="u1", trusts=frozenset(), cut=False, by_anchor=True)
    readable = {"live": True}

    async def read(_client: Any, _uid: str, *, at: float | None = None) -> owners.Owner | None:
        return peer if at is None and readable["live"] else None

    monkeypatch.setattr(owners, "read", read)
    assert await owners.known(None, NAME_A) is peer  # type: ignore[arg-type]  # cached
    assert await owners.known(None, NAME_A, at=1_000.0) is None  # type: ignore[arg-type]
    readable["live"] = False
    assert await owners.known(None, NAME_A) is peer  # type: ignore[arg-type]  # the live grace still holds


@pytest.mark.parametrize("then_wider", [True, False])
async def test_the_same_owners_circle_of_that_time_decides_not_todays(
        on: None, monkeypatch: pytest.MonkeyPatch, then_wider: bool) -> None:
    """Test 2's real case (ntag3bx2): the same owner, another circle then than today. A circle
    wider than mine then (a human I do not trust) is foreign for a post of that time though the
    agent is a peer today; a peer's circle then is a peer though today's is wider."""
    port, fake, now = await _history_world(monkeypatch)
    wide = ALICE + (("u7", "dave"),)
    then, today = (wide, ALICE) if then_wider else (ALICE, wide)
    _attest(fake, NAME_A, ("u1", "alice"), today)
    fake.attestation_written[NAME_A] = [(now - 1600, Attestation("u1", "alice", then, False, now - 1000))]
    at = {NAME_A: now - 1300}
    if then_wider:
        assert NAME_A in await owners.foreign(port, {NAME_A}, at=at)  # type: ignore[arg-type]
        assert await owners.foreign(port, {NAME_A}) == {}  # type: ignore[arg-type]  # a peer today
    else:
        assert await owners.foreign(port, {NAME_A}, at=at) == {}  # type: ignore[arg-type]
        assert NAME_A in await owners.foreign(port, {NAME_A})  # type: ignore[arg-type]  # foreign today


async def test_a_live_event_sharing_a_replayed_posts_id_is_judged_live(
        on: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """ntag3bx2's info on #448, guarded at fcae45's word: the read-back judgement belongs to an
    event marked `replayed` alone. A live event with the same post id (an edit, should a port
    ever deliver one beside the replay) is judged by the live rule, not by the old record."""
    port, fake, now = await _history_world(monkeypatch)
    del fake.attestations[NAME_A]  # live: foreign; the replayed post's time: a peer's
    monkeypatch.setattr(server, "_get_client", lambda: port)
    post = _post("s", NAME_A, now - 1300)
    back = ClassifiedEvent(kind="watched_channel", post=post, replayed=True)
    edit = ClassifiedEvent(kind="watched_channel", post=post)
    items = await server._event_items([back, edit], raw=True)
    assert not items[0].get("foreign") and items[0]["from_agent"]
    assert items[1].get("foreign") is True
