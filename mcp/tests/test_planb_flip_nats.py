"""Plan B piece 14c-2c, the flip's third part: a session without a Mattermost bot, run whole
against a real nats-server (MM_TEST_NATS=1, CB_NATS_SERVER or on PATH; skipped without).

Gate 16 of docs/plan-b-piece-14.md asks for the phase 4 and phase 5 rows again with no agent
holding a Mattermost token. Each test here runs the fully switched session of the gate 9 audit
(test_planb_gate9_audit.switched: the real MattermostAdapter with every method and wire request
recorded and refused, every plan B piece in every channel's record): no bot when every channel
and piece runs over NATS (RT-6.18 step 13), its login, the crown over NATS between sessions
without a bot and in a mixed home, and its hand-over at a hard stop (RT-6.38), an ask and its
answer by a trusted person (RT-6.11), the inbox, and a restart that takes the state over
(RT-6.2 step 9). The other sessions of a home are bare NATS buses of the same rig (one server
process holds one session's module state); the testrig's `coord-run --no-bot` and `--mixed`
run whole server processes (testrig/tests/test_coord_nobot.py).
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any

import pytest

from test_natsbus import _api, until
import test_planb_gate9_audit as gate9
from test_planb_gate9_audit import HOME, KNOWN, PIECES, switched

from mattermost_ai_agent_bus import asks, crownlog, identity, lease, natsbus, nobot, server, session_file
from mattermost_ai_agent_bus.nats_port import parse_post_id
from mattermost_ai_agent_bus.natsbus import NatsBus, NatsSettings

PEOPLE = "dembaca"
# Three logins of one owner, the trusted person: the session, a peer of its home, the
# session's next process. An owner outside the trusted humans would be a foreign circle.
OWNERS = {"alice": PEOPLE, "bob": PEOPLE, "alice2": PEOPLE}
pytestmark = pytest.mark.parametrize("rig", [OWNERS], indirect=True, ids=["rig"])
rig = gate9.rig  # the audit's real nats-server, with these logins
STRANGER = "mallory"  # a person the bridge carries, outside every attestation's trusted list
# a trusted human by the host's setting (CB_TRUSTED_HUMANS), but not in the attestation's list
UNATTESTED = "carol"
MM_COPY, MM_REPLY = "c" * 26, "r" * 26
# What a fully switched session still reaches today, each with the gate that removes it
# (test_planb_gate9_audit.KNOWN): the rows here may reach these and nothing else.
OPEN = frozenset(m for _, methods in KNOWN.values() for m in methods)
# Found here, listed by no gate: handing an event over clears Mattermost's unread display
# of its channel (websocket_inbox.WebSocketInbox.view, cosmetic, its failure logged). Gate
# 9's wait_for_events row hands over no event, so it does not reach this call. Issue #397:
# this allowance goes when that is fixed.
VIEW = "view_channel"


async def _records(rig: Any, name: str) -> None:
    """What the login service and the bridge write besides the gate 9 audit's records: every
    agent's attestation (with piece 4 on a claimant without one does not stand, RT-6.41, and
    its `trusted` list is who approves: NatsPort._person_approves, RT-6.42 step 9), and the
    agent's consumer of the home's people (`<name>_hu_home`, consumers/manager.go). No account
    record: with piece 4 on, an approver flag counts for nothing."""
    now = int(time.time())
    for who, n in rig.names.items():
        owner = OWNERS[who]
        await rig.admin.publish(f"presence.attest.{n}.v1", json.dumps({
            "v": 1, "agent": n, "home": HOME, "owner": {"anchor": owner, "name": owner},
            "trusted": [{"anchor": PEOPLE, "name": PEOPLE}], "cut": False, "iat": now,
            "exp": now + 3600}).encode())
    hu = {"durable_name": f"{name}_hu_{HOME}", "deliver_subject": f"deliver.{name}.hu.{HOME}",
          "ack_policy": "none", "deliver_policy": "new", "filter_subject": f"bus.hu.{HOME}.*",
          "metadata": {"agent": name}}
    await _api(rig.admin, f"$JS.API.CONSUMER.CREATE.BUS.{name}_hu_{HOME}", {"stream_name": "BUS", "config": hu})
    await rig.admin.flush()


def _session(rig: Any, monkeypatch: pytest.MonkeyPatch, who: str = "alice") -> Any:
    async def before(name: str) -> None:
        await _records(rig, name)
    return switched(rig, monkeypatch, who=who, owner=OWNERS[who], before_start=before,
                    filters=("presence.attest.*.v1", "presence.account.mattermost.*.v1"))


@pytest.fixture
async def flip(rig: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    async with _session(rig, monkeypatch) as a:
        await until(lambda: a.port._bus is not None and a.port._bus.records_on(), what="the attestations")
        yield a


async def _peer(rig: Any, who: str, bot: str = "") -> NatsBus:
    """Another session of the home over the same server, a bare bus (of the same owner), member of the home; `bot` links its Mattermost bot (a mixed home)."""
    from test_natsbus import _login_service

    bus = NatsBus(NatsSettings(servers=(rig.url,), home=HOME), rig.logins[who], OWNERS[who],
                  lambda _e: None, heartbeat_sec=0.2)
    assert bus.name == rig.names[who]
    await _login_service(rig.admin, bus.name, [HOME], {})
    if bot:
        bus.link_bot(bot)
    await bus.start()
    rig.buses.append(bus)
    await until(lambda: bus.synced, what=f"{who}'s presence replay")
    await bus.member(HOME)
    return bus


async def _hard_stop(bus: NatsBus) -> None:
    """SIGKILL as test_natsbus does it: no stop(), no bye; its tasks end, the socket closes."""
    for task in [*bus._tasks, *(t for t in (bus._renew_task, bus._member_task) if t is not None)]:
        task.cancel()
    await asyncio.gather(*bus._tasks, return_exceptions=True)
    assert bus._nc is not None
    bus._nc._transport.close()


async def _tick(a: Any) -> lease.CrownView:
    await lease.command(a.client, "tick")
    view = a.port.crown_view(HOME)
    assert view is not None
    return view


def _clean(a: Any, *also: str) -> None:
    assert set(a.chat.attempts) <= OPEN | set(also) and not a.direct, a.chat.attempts + a.direct


async def _items(timeout: float = 5.0) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = json.loads(await server.wait_for_events(timeout_sec=1))
        out += got if isinstance(got, list) else got.get("events", [])
        if out:
            return out
    return out


# --- RT-6.18 step 13: no bot, and the login ------------------------------------------------------


async def test_no_bot_is_needed_with_every_channel_and_piece_on_and_the_records_decide(flip: Any, rig: Any) -> None:
    """RT-6.18 step 13: the records carry pieces 1 to 13 for the home, the guest and the
    lobby: no bot, and session_start registers none. A record without piece 13 names it,
    though CB_PLANB_TEST still says every piece: the decision reads the records alone."""
    assert os.environ["CB_PLANB_TEST"] == PIECES
    assert flip.port.bot_needed() == "" and nobot.held() and not nobot.has_bot(flip.port)
    assert flip.chat.token is None
    out = json.loads(await server.session_start("flip"))
    assert out["registered"] is False and "no Mattermost bot" in out["no_bot"]
    await rig.admin.publish("presence.planb.guest.v1", json.dumps(
        {"v": 1, "channel": "guest", "pieces": list(range(1, 13))}).encode())
    await until(lambda: flip.port.bot_needed() == "plan B piece 13 is off in ~guest", what="piece 13 off")
    await rig.admin.publish("presence.planb.guest.v1", json.dumps(
        {"v": 1, "channel": "guest", "pieces": list(range(1, 14))}).encode())
    await until(lambda: flip.port.bot_needed() == "", what="piece 13 on again")
    assert flip.chat.attempts == [] and not flip.direct


async def test_the_login_gives_the_session_its_nats_name_and_no_mattermost_token(flip: Any, rig: Any) -> None:
    """RT-6.18 step 13, RT-6.10 step 8: the session's NATS credential comes from its login
    (the login service's nkey user), without a bot: get_me names the NATS name, the bus is
    connected under it, and nothing reached Mattermost."""
    name = rig.names["alice"]
    assert natsbus.agent_name(PEOPLE, rig.logins["alice"].nkey().public_key) == name
    bus = flip.port._bus
    assert bus is not None and bus.connected and bus.name == name
    me = json.loads(await server.get_me())
    assert me["id"] == name and await identity.self_key(flip.client) == name
    assert flip.chat.token is None and flip.chat.session is None
    assert flip.chat.attempts == [] and not flip.direct


# --- RT-6.38: the crown over NATS -----------------------------------------------------------------


async def test_two_sessions_without_a_bot_elect_exactly_one_crown(flip: Any, rig: Any) -> None:
    """RT-6.38: the session claims at its tick, its peer without a bot after it: both read
    the same holder, the first claim, and only the holder's mirror holds the crown."""
    view = await _tick(flip)
    assert view.member
    bob = await _peer(rig, "bob")
    await bob.claim(HOME)
    me = rig.names["alice"]
    await until(lambda: bob.holder(HOME) == me and set(bob.candidates(HOME)) == {me, bob.name},
                what="bob reads alice's claim first")
    await until(lambda: (v := flip.port.crown_view(HOME)) is not None and bob.name in v.candidates,
                what="alice reads bob standing")
    view = await _tick(flip)
    assert view.holder == me == bob.holder(HOME) and view.candidates == (me, bob.name)
    assert lease.crown_held(me)
    lines = [json.loads(x) for x in (crownlog.log_path() or session_file.state_dir()).read_text().splitlines()]
    assert lines[-1]["event"] == "gained" and lines[-1]["way"] == "nats"
    _clean(flip)


async def test_a_mixed_home_has_one_crown(flip: Any, rig: Any) -> None:
    """RT-6.38 in a mixed home: a peer with a Mattermost bot claims first, the session
    without one after it; both read the peer as the holder, the session's mirror holds none."""
    bob = await _peer(rig, "bob", bot="b" * 26)
    await bob.claim(HOME)
    bus = flip.port._bus
    assert bus is not None
    await until(lambda: bus.bot_of(bob.name) == "b" * 26, what="bob's bot in its presence")
    await until(lambda: bob.name in bus.claim_info(HOME), what="bob's claim")
    await _tick(flip)  # alice claims now, behind bob
    me = rig.names["alice"]
    await until(lambda: set(bob.candidates(HOME)) == {me, bob.name}, what="bob reads alice's claim")
    view = await _tick(flip)
    assert view.holder == bob.name == bob.holder(HOME) and not view.mine
    assert not lease.crown_held(me)
    _clean(flip)


async def test_a_hard_stop_of_the_holder_hands_the_crown_over_within_its_freshness(flip: Any, rig: Any) -> None:
    """RT-6.38 step 1, the coordinator row of phase 4 without a bot: the holder (a peer without
    a bot) is killed, no bye. Its presence stays fresh for PRESENCE_FRESH_SEC by the server's
    clock, then the session's next tick takes the crown: not before, and within one more
    HEARTBEAT_SEC (the beat the holder may have missed). About 90 s."""
    bob = await _peer(rig, "bob")
    await bob.claim(HOME)
    bus = flip.port._bus
    assert bus is not None
    await until(lambda: bob.name in bus.claim_info(HOME), what="bob's claim")
    assert (await _tick(flip)).holder == bob.name
    await until(lambda: rig.names["alice"] in bob.candidates(HOME), what="bob reads alice's claim")
    await _hard_stop(bob)
    rig.buses.remove(bob)
    killed = time.monotonic()
    while not (view := await _tick(flip)).mine:
        assert time.monotonic() - killed < natsbus.PRESENCE_FRESH_SEC + natsbus.HEARTBEAT_SEC, view
        await asyncio.sleep(1)
    took = time.monotonic() - killed
    assert natsbus.PRESENCE_FRESH_SEC - 2 <= took <= natsbus.PRESENCE_FRESH_SEC + natsbus.HEARTBEAT_SEC, took
    assert view.holder == rig.names["alice"] and lease.crown_held(rig.names["alice"])
    assert bus.presence_snapshot()[bob.name][1] != "bye"  # a hard stop: no bye was sent
    _clean(flip)


# --- RT-6.11: an ask over NATS and the answer of a trusted person ---------------------------------


async def test_an_ask_over_nats_is_answered_by_a_trusted_persons_reply_and_reaction(flip: Any, rig: Any) -> None:
    """RT-6.11 with plan B piece 6, no token anywhere: the ask goes on bus.ch.home.<name>;
    the bridge's events of dembaca's reply and 👍 on its copy (bus.hu.home.dembaca) reach the
    inbox as a trusted person's answer, the 👍 as the approval: with piece 4 on, dembaca is in
    the session's own attestation's trusted list (NatsPort._person_approves, RT-6.42 step 9)."""
    seen: list[Any] = []

    async def keep(m: Any) -> None:
        seen.append(m)
    sub = await rig.admin.subscribe(f"bus.ch.{HOME}.{rig.names['alice']}", cb=keep)
    out = json.loads(await server.ask_human(need="Merge #42?", decision="merge #42 into main",
                                            human=PEOPLE, answers=["go", "no-go"]))
    ask = str(out["ask"])
    got = parse_post_id(ask)
    assert got is not None and got[0] == HOME
    await until(lambda: bool(seen), what="the ask on NATS")
    await sub.unsubscribe()
    assert json.loads(seen[0].data)["props"]
    key = await identity.self_key(flip.client)
    assert ask in asks.open_asks(key)
    await _items(1)  # the inbox connects; what it had is read
    for body in ({"v": 1, "kind": "post", "mm": MM_REPLY, "name": PEOPLE, "text": "go",
                  "mm_root": MM_COPY, "root": got[1]},
                 {"v": 1, "kind": "reaction", "mm": MM_COPY, "name": PEOPLE, "emoji": "+1", "ref": got[1]}):
        await rig.admin.publish(f"bus.hu.{HOME}.{PEOPLE}", json.dumps(body).encode())
    await rig.admin.flush()
    items: list[dict[str, Any]] = []
    end = time.monotonic() + 10
    while time.monotonic() < end and not {"reaction"} <= {i.get("kind") for i in items}:
        items += await _items(2)
    (react,) = [i for i in items if i.get("kind") == "reaction"]
    assert react["ask"] == ask and react["answer"] == "yes" and react["from_trusted_human"]
    assert not react.get("not_approver") and not react.get("expired")
    replies = [i for i in items if i.get("kind") != "reaction"]
    assert replies and replies[0]["from_trusted_human"] and replies[0]["post"]["root_id"] == ask, replies
    assert replies[0]["post"]["message"] == "go"
    _clean(flip, VIEW)


async def test_an_answer_from_a_person_outside_the_trusted_list_approves_nothing(
        flip: Any, rig: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The negative cases (RT-6.42 step 9): a reply and a 👍 over bus.hu from an anchor the
    session's attestation does not list as trusted approve nothing: neither a stranger's nor
    those of a person the host's CB_TRUSTED_HUMANS names but the attestation does not (with
    piece 4 on the host's setting alone trusts no anchor). None is from a trusted human, so
    none is an approval or an answer (server._ask_answer); the ask stays open and waiting,
    and dembaca's 👍 after them still approves it."""
    monkeypatch.setenv("CB_TRUSTED_HUMANS", f"{PEOPLE},{UNATTESTED}")
    out = json.loads(await server.ask_human(need="Deploy?", decision="deploy the flip",
                                            human=PEOPLE, answers=["go", "no-go"]))
    ask = str(out["ask"])
    got = parse_post_id(ask)
    assert got is not None
    key = await identity.self_key(flip.client)
    await _items(1)

    async def send(anchor: str, *bodies: dict[str, Any]) -> list[dict[str, Any]]:
        for body in bodies:
            await rig.admin.publish(f"bus.hu.{HOME}.{anchor}", json.dumps(body).encode())
        await rig.admin.flush()
        return await _items(4)

    strangers = await send(STRANGER, {"v": 1, "kind": "post", "mm": MM_REPLY, "name": STRANGER, "text": "go",
                                      "mm_root": MM_COPY, "root": got[1]},
                           {"v": 1, "kind": "reaction", "mm": MM_COPY, "name": STRANGER, "emoji": "+1",
                            "ref": got[1]})
    assert strangers and all(not i.get("from_trusted_human") for i in strangers), strangers
    unattested = await send(UNATTESTED, {"v": 1, "kind": "post", "mm": "q" * 26, "name": UNATTESTED,
                                         "text": "go", "mm_root": MM_COPY, "root": got[1]},
                            {"v": 1, "kind": "reaction", "mm": MM_COPY, "name": UNATTESTED, "emoji": "+1",
                             "ref": got[1]})
    assert unattested and all(not i.get("from_trusted_human") for i in unattested), unattested
    assert ask in asks.open_asks(key) and ask in asks.blocking(key, PEOPLE)
    items = await send(PEOPLE, {"v": 1, "kind": "reaction", "mm": MM_COPY, "name": PEOPLE, "emoji": "+1",
                                "ref": got[1]})
    (ok,) = [i for i in items if i.get("kind") == "reaction"]
    assert ok["ask"] == ask and ok["answer"] == "yes" and ok["from_trusted_human"] and not ok.get("not_approver")
    _clean(flip, VIEW)


# --- the inbox --------------------------------------------------------------------------------------


async def test_the_inbox_gets_a_mention_and_a_dm_over_nats(flip: Any, rig: Any) -> None:
    """Without a bot the inbox is NATS alone: a peer's post in the home that mentions the
    session's name and the peer's DM come out of wait_for_events, as mention and dm."""
    bob = await _peer(rig, "bob")
    me = rig.names["alice"]
    await _items(1)  # the inbox connects
    await bob.post(HOME, f"@{me} please look at the flip")
    await bob.dm(me, "a word in private")
    items: list[dict[str, Any]] = []
    end = time.monotonic() + 10
    while time.monotonic() < end and not {"mention", "dm"} <= {i.get("kind") for i in items}:
        items += await _items(2)
    kinds = {i.get("kind"): i for i in items}
    assert {"mention", "dm"} <= set(kinds), items
    assert "please look" in kinds["mention"]["post"]["message"] and "in private" in kinds["dm"]["post"]["message"]
    assert not kinds["mention"].get("foreign") and kinds["dm"]["post"]["author"] == bob.name
    _clean(flip, VIEW)


# --- RT-6.2 step 9: a restart takes the state over -------------------------------------------------


def _restart() -> None:
    """The process ends: its locks go with it, and the next one latches afresh."""
    for fd in [*session_file._key_fds.values(), *([session_file._tie_fd] if session_file._tie_fd is not None else [])]:
        os.close(fd)
    session_file._key_fds = {}
    session_file._tie_fd = None
    session_file._tie_refused = ""
    session_file._claims = set()
    session_file._stranded = []
    session_file._nats_name = None
    session_file._mirrors = {}


async def test_a_restart_without_a_bot_takes_the_read_mark_and_the_open_asks_to_its_new_name(
        rig: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.2 step 9 without a bot: the tie (CB_TIE, the Claude Code session) alone decides.
    The first process asks and reads a peer's post; the next process of the same session has
    a new login and so a new NATS name, and takes over the predecessor's open ask and read mark."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "flip-restart-session")
    monkeypatch.setattr(session_file, "_key_fds", {})
    first, second = rig.names["alice"], rig.names["alice2"]
    async with _session(rig, monkeypatch) as a:
        ask = str(json.loads(await server.ask_human(need="Ship it?", human=PEOPLE, answers=["go", "no-go"]))["ask"])
        bob = await _peer(rig, "bob")
        await _items(1)
        await bob.dm(first, "before the restart")
        items: list[dict[str, Any]] = []
        end = time.monotonic() + 10
        while time.monotonic() < end and not any(i.get("kind") == "dm" for i in items):
            items += await _items(2)
        assert any(i.get("kind") == "dm" for i in items), items
        assert ask in asks.open_asks(first)
        read = session_file.state_dir() / f"read-{first}.env"
        await until(lambda: read.is_file(), what="the read mark")
        mark = read.read_text()
        _clean(a, VIEW)
    _restart()
    async with _session(rig, monkeypatch, who="alice2") as b:
        assert await identity.self_key(b.client) == second != first
        assert ask in asks.open_asks(second)
        assert (session_file.state_dir() / f"read-{second}.env").read_text() == mark
        assert f"CB_TAKEN_BY={second}" in (session_file.state_dir() / f"copied-{first}.env").read_text()
        assert f"CB_TIE={session_file.tie()}" in (session_file.state_dir() / f"copied-{second}.env").read_text()
        _clean(b)
