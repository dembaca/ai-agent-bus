"""People's posts onto NATS, the MCP server's side (RT-6.42, ADR-016 step 2): the strict
decoders of a person's body, an account record and the bridge's signal (natsbus), the
person's consumer `<agent>_hu_<channel>`, and the port's people with every plan B piece on
(ADR-032): Mattermost's people dropped, the keys against repeats (nats_port).
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import pytest
from fakes import WORK, FakeBus
from test_nats_port import FakeNats, arrive, make
from test_natsbus import T0, FakeMsg, _presence_reply, _unit_bus

from choirbus import channel, files
from choirbus.events import PostEvent, ReactionEvent
from choirbus.model import Post, Reaction
from choirbus.nats_port import NatsEvents, NatsPort, person_id
from choirbus.natsbus import (
    UNBOUND,
    Attestation,
    Message,
    MessageError,
    PersonEvent,
    PersonMessage,
    decode_account,
    decode_bridge_signal,
    decode_bridge_signal_full,
    decode_person,
)

MM1 = "q1w2e3r4t5y6u7i8o9p0a1s2d3"
MM2 = "z9x8c7v6b5n4m3l2k1j0h9g8f7"
ASK = "a" * 26
ACCOUNT = "u" * 26
HUMAN = "h" * 26
FILE = "9" * 26  # a Mattermost file id


ALL_PIECES = frozenset(n for n in range(1, 16) if n != 14)  # every plan B piece (ADR-032)


def all_on(fake: FakeNats, ids: dict[str, str] | None = None) -> FakeNats:
    """The records a session reads with every plan B piece on (ADR-032), where the fake bus has
    none of its own: the credential's channel ids (piece 1) and the bridge's signal naming every
    piece wherever it carries the people."""
    got = {"home": WORK} if ids is None else ids
    if not hasattr(fake, "channel_ids"):
        fake.channel_ids = lambda: dict(got)  # type: ignore[attr-defined]
    if not hasattr(fake, "wait_channel_ids"):
        async def wait_channel_ids(_timeout: float) -> dict[str, str]:
            return dict(got)
        fake.wait_channel_ids = wait_channel_ids  # type: ignore[attr-defined]
    if not hasattr(fake, "bot_records"):
        fake.bot_records = lambda: {}  # type: ignore[attr-defined]
    if not hasattr(fake, "bridge_pieces"):
        fake.bridge_pieces = (  # type: ignore[attr-defined]
            lambda ch: ALL_PIECES if fake.people_switched(ch) else frozenset())
    return fake


def _make(**kw: Any) -> tuple[NatsPort, FakeBus, FakeNats]:
    port, inner, fake = make(**kw)
    assert fake is not None
    return port, inner, all_on(fake)


def _body(**kw: Any) -> bytes:
    return json.dumps({"v": 1, **kw}).encode()


# --- the decoders (natsbus) ------------------------------------------------------------------

def test_the_protocols_bodies_decode() -> None:
    """RT-6.42 step 5: the three bodies of docs/protocol.md."""
    post = decode_person(_body(kind="post", text="go ahead", name="dembaca", mm=MM1, mm_root=MM2,
                               root=4711, files=[FILE]))
    assert (post.kind, post.mm, post.mm_root, post.root, post.name, post.text) == (
        "post", MM1, MM2, 4711, "dembaca", "go ahead")
    assert post.files == (FILE,) and post.file_count == 1
    # a bridge before the ids (plan B piece 8) names only the count
    assert decode_person(_body(kind="post", text="x", name="dembaca", mm=MM1,
                               files=2)).file_count == 2
    r = decode_person(_body(kind="reaction", emoji="+1", name="dembaca", mm=MM1, ref=4712))
    assert (r.kind, r.emoji, r.ref) == ("reaction", "+1", 4712)
    u = decode_person(_body(kind="unreaction", emoji="+1", name="dembaca", mm=MM1))
    assert (u.kind, u.ref) == ("unreaction", None)
    assert decode_person(_body(kind="post", text="", name="a", mm=MM1, cut=True)).cut


@pytest.mark.parametrize("body", [
    b"", b"   ", b"null", b"[]",
    _body(kind="post", text="x", name="dembaca", mm=MM1, props={"x_k": 1}),  # no props
    _body(kind="post", text="x", name="dembaca", mm=MM1, sender="boss"),  # no unknown key
    b'{"v":1,"kind":"post","text":"x","name":"dembaca","mm":"' + MM1.encode() + b'","text":"y"}',
    json.dumps({"v": 2, "kind": "post", "text": "x", "name": "dembaca", "mm": MM1}).encode(),
    _body(kind="edit", text="x", name="dembaca", mm=MM1),
    _body(kind="post", text="x", name="dembaca", mm="n1:home:4"),
    _body(kind="post", text="x", name="dembaca", mm=MM1, mm_root="short"),
    _body(kind="post", text="x", mm=MM1),  # no name
    _body(kind="post", text="x", name="Not A Name", mm=MM1),
    _body(kind="post", name="dembaca", mm=MM1),  # no text
    _body(kind="post", text="x" * 16001, name="dembaca", mm=MM1),
    _body(kind="post", text="x", name="dembaca", mm=MM1, root=0),
    _body(kind="post", text="x", name="dembaca", mm=MM1, files=-1),
    _body(kind="post", text="x", name="dembaca", mm=MM1, files=None),
    _body(kind="post", text="x", name="dembaca", mm=MM1, files=True),
    _body(kind="post", text="x", name="dembaca", mm=MM1, files=FILE),  # not a list
    _body(kind="post", text="x", name="dembaca", mm=MM1, files=["short"]),
    _body(kind="post", text="x", name="dembaca", mm=MM1, files=[FILE, FILE]),  # twice
    _body(kind="post", text="x", name="dembaca", mm=MM1,
          files=[c * 26 for c in "abcdefghijk"]),  # eleven
    _body(kind="post", text="x", name="dembaca", mm=MM1, emoji="+1"),
    _body(kind="reaction", emoji="", name="dembaca", mm=MM1),
    _body(kind="reaction", emoji="+1", name="dembaca", mm=MM1, text="x"),
    _body(kind="reaction", emoji="+1", name="dembaca", mm=MM1, ref=True),
])
def test_a_persons_body_is_decoded_strictly(body: bytes) -> None:
    """RT-6.42 step 9: format v1, exactly the fields of its kind, no props, no duplicate key."""
    with pytest.raises(MessageError):
        decode_person(body)


def _account(**kw: Any) -> bytes:
    return _body(**({"account": ACCOUNT, "anchor": "dembaca", "name": "dembaca", "approver": True,
                     "token_iat": 1, "iat": 2, "exp": 3} | kw))


async def test_the_bridges_signal_names_its_bot_prefix() -> None:
    """RT-6.36 step 4: the signal may name the bridge's bot prefix (the agents' own bots); a
    signal without one keeps the prefix last named, one that is no username's start is refused."""
    sig = _body(home="home", people=True, iat=1, exp=9, bot_prefix="mm-")
    assert decode_bridge_signal_full(sig, "home") == (9.0, "mm-")
    assert decode_bridge_signal_full(_body(home="home", people=True, iat=1, exp=9), "home") == (9.0, "")
    for bad in ("", "Mm-", "-mm", 7, "a" * 33, "mm/"):
        with pytest.raises(MessageError):
            decode_bridge_signal_full(_body(home="home", people=True, iat=1, exp=9, bot_prefix=bad), "home")
    bus, _ = _unit_bus()
    bus._connected, bus._nc = True, object()  # type: ignore[assignment]  # a live connection

    async def presence(seq: int, data: bytes) -> None:
        await bus._on_presence_msg(FakeMsg("presence.bridge.home.v1", _presence_reply(bus, seq, seq, T0 + seq), data))

    assert bus.bridge_prefix("home") == ""
    await presence(1, _body(home="home", people=True, iat=int(T0), exp=int(T0) + 180, bot_prefix="mm-"))
    assert bus.bridge_prefix("home") == "mm-" and bus.people_switched("home") and bus.bridge_prefix("other") == ""
    await presence(2, _body(home="home", people=True, iat=int(T0), exp=int(T0) + 180))
    assert bus.bridge_prefix("home") == "mm-"  # the copies made stay in the channel


def test_an_account_record_and_the_bridges_signal_are_decoded_strictly() -> None:
    rec = decode_account(_account(), ACCOUNT)
    assert (rec.anchor, rec.approver, rec.exp) == ("dembaca", True, 3.0)
    assert decode_account(_account(anchor=None, name=None, approver=False), ACCOUNT).anchor is None
    for bad in (b"", _account(extra=1), _account(account=HUMAN), _account(anchor="A B"), _account(approver=1),
                _account(exp="3")):
        with pytest.raises(MessageError):
            decode_account(bad, ACCOUNT)
    sig = _body(home="home", people=True, iat=1, exp=9)
    assert decode_bridge_signal(sig, "home") == 9.0
    for bad in (b"", _body(home="home", people=False, iat=1, exp=9), _body(home="other", people=True, iat=1, exp=9),
                _body(home="home", people=True, iat=1, exp=9, extra=1)):
        with pytest.raises(MessageError):
            decode_bridge_signal(bad, "home")


# --- the bus: the consumer and the records -----------------------------------------------------------

def _hu_reply(name: str, ch: str, sseq: int, cseq: int, t: float = T0) -> str:
    return f"$JS.ACK.BUS.{name}_hu_{ch}.1.{sseq}.{cseq}.{int(t * 1e9)}.0"


async def test_the_persons_consumer_gives_the_author_from_the_subject(caplog: pytest.LogCaptureFixture) -> None:
    """RT-6.42 steps 4, 8, 9: `<name>_hu_<channel>`; the sender is the subject's last token
    ("~" for "."), `-` an account bound to nobody; anything else is dropped without content."""
    caplog.set_level(logging.INFO)
    people: list[PersonEvent] = []
    bus, _ = _unit_bus()
    bus._on_person = people.append
    n = bus.name
    ok = _body(kind="post", text="SECRET-TEXT", name="dembaca", mm=MM1)
    await bus._on_person_deliver("home", "bus.hu.home.a~b", _hu_reply(n, "home", 10, 1), ok)
    await bus._on_person_deliver("home", "bus.hu.home.-", _hu_reply(n, "home", 11, 2), ok)
    await bus._on_person_deliver("home", "bus.hu.home.a~b", _hu_reply(n, "home", 11, 3), ok)  # a repeat
    await bus._on_person_deliver("home", "bus.hu.home.a~b", f"$JS.ACK.BUS.{n}_ch_home.1.12.4.1.0", ok)  # other consumer
    await bus._on_person_deliver("home", "bus.ch.home.a~b", _hu_reply(n, "home", 13, 4), ok)  # an agent's subject
    await bus._on_person_deliver("home", "bus.hu.other.a~b", _hu_reply(n, "home", 14, 5), ok)
    await bus._on_person_deliver("home", "bus.hu.home.A?", _hu_reply(n, "home", 15, 6), ok)
    await bus._on_person_deliver("home", "bus.hu.home.a~b", _hu_reply(n, "home", 16, 7),
                                 _body(kind="post", text="SECRET-TEXT", name="dembaca", mm=MM1, props={}))
    assert [(e.anchor, e.stream_seq, e.message.text) for e in people] == [
        ("a.b", 10, "SECRET-TEXT"), (UNBOUND, 11, "SECRET-TEXT")]
    assert "SECRET-TEXT" not in caplog.text
    assert bus.since() == {}  # people's sequences are not the channel's `since`


async def test_the_records_and_the_signal_count_by_the_servers_clock() -> None:
    """RT-6.42 steps 3, 7, 10: an account's anchor and approver flag, the bridge's signal;
    a message there that does not decode erases what was there (fail closed)."""
    bus, _ = _unit_bus()
    bus._connected, bus._nc = True, object()  # type: ignore[assignment]  # a live connection

    async def presence(subject: str, seq: int, t: float, data: bytes) -> None:
        await bus._on_presence_msg(FakeMsg(subject, _presence_reply(bus, seq, seq, t), data))

    acct = f"presence.account.mattermost.{ACCOUNT}.v1"
    assert bus.anchor_of_account(ACCOUNT) == UNBOUND and not bus.approver("dembaca")
    await presence(acct, 1, T0, _account(exp=int(T0) + 900))
    assert bus.anchor_of_account(ACCOUNT) == "dembaca" and bus.approver("dembaca")
    assert not bus.approver(UNBOUND)
    await presence("presence.bridge.home.v1", 2, T0 + 1, _body(home="home", people=True, iat=int(T0), exp=int(T0) + 180))
    assert bus.people_switched("home") and not bus.people_switched("other")
    await presence(f"presence.-.{bus.name}", 3, T0 + 901, b'{"v":1,"status":"online"}')  # the clock moves
    assert not bus.approver("dembaca") and bus.anchor_of_account(ACCOUNT) == "dembaca"  # stale: no approval
    assert not bus.people_switched("home")  # the signal ran out
    await presence(acct, 4, T0 + 902, _account(exp=int(T0) + 2000))
    assert bus.approver("dembaca")
    await presence(acct, 5, T0 + 903, b"")  # a stray answer erased it: no approver
    # the keys still know the anchor last read (Fable finding 8), the trust does not
    assert bus.anchor_of_account(ACCOUNT) == "dembaca" and not bus.approver("dembaca")
    await presence(acct, 4, T0 + 902, _account(exp=int(T0) + 2000))  # an older one never overrides
    assert not bus.approver("dembaca")
    await presence(acct, 6, T0 + 904, _account(anchor=None, name=None))  # unbound by the service
    assert bus.anchor_of_account(ACCOUNT) == UNBOUND


def _anchor(**kw: Any) -> bytes:
    rec: dict[str, Any] = {"v": 1, "anchor": "dembaca", "approver": True, "token_iat": 10,
                           "iat": int(T0), "exp": int(T0) + 900}
    rec.update(kw)
    return json.dumps(rec).encode()


async def test_the_anchor_record_says_who_approves_by_the_servers_clock() -> None:
    """ADR-032 point 4, RT-6.42 step 3: the login service's record of a person for the hosts
    (`<presence>.anchor.<token>.v1`, #842) carries the approver flag; strict, fresh by the
    server's clock and at most 15 min from its write, the newest token wins, and a message
    that does not decode erases it (fail closed)."""
    bus, _ = _unit_bus()
    bus._connected, bus._nc = True, object()  # type: ignore[assignment]

    async def presence(subject: str, seq: int, t: float, data: bytes) -> None:
        await bus._on_presence_msg(FakeMsg(subject, _presence_reply(bus, seq, seq, t), data))

    subj = "presence.anchor.dembaca.v1"
    assert not bus.approver("dembaca")
    await presence(subj, 1, T0, _anchor())
    assert bus.approver("dembaca") and not bus.approver("bob") and not bus.approver(UNBOUND)
    await presence(subj, 2, T0 + 1, _anchor(approver=False, token_iat=9))  # an older token: kept
    assert bus.approver("dembaca")
    await presence(subj, 3, T0 + 2, _anchor(approver=False, token_iat=11))  # a newer one counts
    assert not bus.approver("dembaca")
    await presence(subj, 4, T0 + 3, _anchor(token_iat=12, exp=int(T0) + 99999))
    assert bus.approver("dembaca")
    await presence(f"presence.-.{bus.name}", 5, T0 + 904, b'{"v":1,"status":"online"}')
    assert not bus.approver("dembaca")  # never longer than 15 min from its write
    await presence(subj, 6, T0 + 905, _anchor(token_iat=13, exp=int(T0) + 2000))
    assert bus.approver("dembaca")
    for bad in (b"", _anchor(token_iat=14, sub="x"), _anchor(token_iat=14, anchor="bob"),
                _anchor(token_iat=14, v=2), _anchor(token_iat=14, approver="yes")):
        await presence(subj, 6 + len(bad), T0 + 906 + len(bad), _anchor(token_iat=13, exp=int(T0) + 2000))
        await presence(subj, 7 + len(bad), T0 + 907 + len(bad), bad)
        assert not bus.approver("dembaca"), bad  # erased: no approver
    await presence("presence.anchor.a~b.v1", 100, T0 + 2000, _anchor(anchor="a.b", exp=int(T0) + 3000))
    assert bus.approver("a.b")  # the token's "~" is the anchor's "."


async def test_a_signal_counts_only_while_connected_and_never_past_its_cap() -> None:
    """Fable findings 4 and 9: while the connection is down or the own echo is old the
    server's clock stands still, so no signal is fresh; an exp is capped at 3 minutes
    (a signal) and 15 minutes (a record) from the message's server time."""
    bus, _ = _unit_bus()

    async def presence(subject: str, seq: int, t: float, data: bytes) -> None:
        await bus._on_presence_msg(FakeMsg(subject, _presence_reply(bus, seq, seq, t), data))

    await presence("presence.bridge.home.v1", 1, T0, _body(home="home", people=True, iat=1, exp=int(T0) + 99999))
    await presence(f"presence.account.mattermost.{ACCOUNT}.v1", 2, T0, _account(exp=int(T0) + 99999))
    assert not bus.people_switched("home")  # not connected
    bus._connected, bus._nc = True, object()  # type: ignore[assignment]
    assert bus.people_switched("home") and bus.approver("dembaca")
    bus._own_echo = time.monotonic() - 1000  # the own presence has not come back
    assert not bus.people_switched("home")
    bus._own_echo = time.monotonic()
    await presence(f"presence.-.{bus.name}", 3, T0 + 181, b'{"v":1,"status":"online"}')
    assert not bus.people_switched("home") and bus.approver("dembaca")
    await presence(f"presence.-.{bus.name}", 4, T0 + 901, b'{"v":1,"status":"online"}')
    assert not bus.approver("dembaca")


async def test_a_gap_on_the_persons_consumer_reads_mattermost() -> None:
    """Fable finding 7: the consumer has no `since`; a gap starts the catch-up there."""
    bus, _ = _unit_bus()
    gaps: list[str] = []
    bus.on_person_gap = gaps.append
    n = bus.name
    ok = _body(kind="post", text="x", name="dembaca", mm=MM1)
    await bus._on_person_deliver("home", "bus.hu.home.a", _hu_reply(n, "home", 10, 1), ok)
    await bus._on_person_deliver("home", "bus.hu.home.a", _hu_reply(n, "home", 14, 3), ok)
    assert gaps == ["home"]


# --- the port: the switch, the keys, trust ------------------------------------------------------------

def _mm(pid: str, user: str, message: str, at: int, reactions: tuple[tuple[str, str, int], ...] = ()) -> dict[str, Any]:
    """A Mattermost post as its JSON (a read rebuilds the post from it)."""
    return {"id": pid, "channel_id": WORK, "user_id": user, "message": message, "create_at": at,
            "metadata": {"reactions": [{"user_id": u, "post_id": pid, "emoji_name": e, "create_at": t}
                                       for u, e, t in reactions]}}


def _person(where: str, anchor: str, seq: int, message: PersonMessage, t: float | None = None) -> PersonEvent:
    return PersonEvent(where, anchor, seq, time.time() if t is None else t, message)


def _att() -> Attestation:
    return Attestation(owner_anchor="dembaca", owner_name="dembaca", trusted=(("dembaca", "dembaca"),),
                       cut=False, exp=1e12)


async def _events(port: NatsPort) -> NatsEvents:
    ev = NatsEvents(port)
    await ev.open()
    return ev


def _queued(ev: NatsEvents) -> list[Any]:
    q = ev._queue
    assert q is not None
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


async def test_a_persons_post_over_nats_keeps_its_mattermost_id_and_comes_once() -> None:
    """RT-6.42 step 9: a PostEvent with the Mattermost id, its root (a NATS post in the memory,
    else mm_root), author hu:<anchor>. Before the signal it is delivered too (Fable finding 6):
    its later Mattermost copy is the repeat, dropped by its key."""
    port, _, fake = _make()
    assert fake is not None
    ev = await _events(port)
    await port._on_person(_person("home", "dembaca", 20, PersonMessage("post", "e" * 26, "dembaca", text="hi")))
    assert [e.post.id for e in _queued(ev)] == ["e" * 26]
    fake.switched.add("home")
    assert await port.skip(PostEvent(post=Post(id="e" * 26, channel_id=WORK, user_id=HUMAN, message="hi"),
                                     channel_type=None, edited=False))
    fake.switched.clear()
    assert await port.skip(PostEvent(post=Post(id="e" * 26, channel_id=WORK, user_id=HUMAN, message="hi"),
                                     channel_type=None, edited=False))  # not switched: the key drops it
    fake.switched.add("home")
    await arrive(port, "home", "alice" + "a" * 20, 30, Message("post", "a root"))
    _queued(ev)
    await port._on_person(_person("home", "dembaca", 31, PersonMessage("post", MM1, "dembaca", text="go",
                                                                       mm_root=MM2, root=30)))
    await port._on_person(_person("home", UNBOUND, 32, PersonMessage("post", MM2, "someone", text="hey",
                                                                     mm_root=ASK, root=9)))
    await port._on_person(_person("home", "dembaca", 33, PersonMessage("post", MM1, "dembaca", text="go")))  # repeat
    got = _queued(ev)
    assert [(e.post.id, e.post.root_id, e.post.user_id, e.post.message) for e in got] == [
        (MM1, "n1:home:30", person_id("dembaca"), "go"), (MM2, ASK, "hu:-", "hey")]
    assert all(isinstance(e, PostEvent) and e.post.channel_id == WORK and not e.post.props for e in got)
    assert await port.usernames({"hu:-", person_id("dembaca")}) == {"hu:-": "someone", "hu:dembaca": "dembaca"}
    assert await port.agents({"hu:-"}) == set() and await port.presences(["hu:-"]) == {"hu:-": "offline"}


async def test_mattermosts_people_are_dropped_while_switched_and_a_repeat_by_its_key() -> None:
    """RT-6.42 step 9: in a switched channel Mattermost's people go (bots, webhooks and system
    posts stay); over NATS a repeated event is dropped by its key."""
    port, inner, fake = _make(bridge_bot="")
    assert fake is not None
    inner.bots["helper"] = type("U", (), {"id": "b" * 26})()  # another bot
    person = Post(id=MM1, channel_id=WORK, user_id=HUMAN, message="hi")
    fake.switched.add("home")
    assert await port.skip(PostEvent(post=person, channel_type=None, edited=False))
    assert not await port.skip(PostEvent(post=Post(id=MM2, channel_id=WORK, user_id="b" * 26),
                                         channel_type=None, edited=False))
    assert not await port.skip(PostEvent(post=Post(id=MM2, channel_id=WORK, user_id=HUMAN, from_webhook=True),
                                         channel_type=None, edited=False))
    assert not await port.skip(PostEvent(post=Post(id=MM2, channel_id="elsewhere", user_id=HUMAN),
                                         channel_type=None, edited=False))
    assert await port.skip(ReactionEvent(Reaction(HUMAN, ASK, "+1", 1), WORK))
    # Over NATS each comes once: a repeat is dropped by its key.
    ev = await _events(port)
    await port._on_person(_person("home", "dembaca", 40, PersonMessage("post", MM1, "dembaca", text="hi")))
    await port._on_person(_person("home", "dembaca", 41, PersonMessage("reaction", ASK, "dembaca", emoji="+1")))
    assert len(_queued(ev)) == 2
    await port._on_person(_person("home", "dembaca", 40, PersonMessage("post", MM1, "dembaca", text="hi")))
    await port._on_person(_person("home", "dembaca", 41, PersonMessage("reaction", ASK, "dembaca", emoji="+1")))
    assert _queued(ev) == []
    # Taken back and given again: it counts again.
    await port._on_person(_person("home", "dembaca", 42, PersonMessage("unreaction", ASK, "dembaca", emoji="+1")))
    await port._on_person(_person("home", "dembaca", 43, PersonMessage("reaction", ASK, "dembaca", emoji="+1")))
    got = _queued(ev)
    assert [(type(e).__name__, e.reaction.post_id, e.reaction.user_id) for e in got] == [
        ("ReactionEvent", ASK, "hu:dembaca")]


async def test_a_persons_file_ids_come_with_the_post_and_take_the_bridge(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.42 step 2, RT-6.23 step 2, plan B piece 8: the body names the files' Mattermost
    ids; with the bridge's people read (piece 5) they stay on the post with their channel, so
    get_file takes the bridge and the session reads no Mattermost file."""
    monkeypatch.setenv("CB_PLANB_TEST", "5")
    port, inner, fake = _make()
    assert fake is not None
    ev = await _events(port)
    calls: list[str] = []
    real = inner.thread

    async def thread(pid: str) -> Any:
        calls.append(pid)
        return await real(pid)

    inner.thread = thread  # type: ignore[method-assign]
    await port._on_person(_person("home", "dembaca", 70, PersonMessage(
        "post", MM1, "dembaca", text="see", files=(FILE,))))
    (got,) = _queued(ev)
    assert [f.id for f in got.post.files] == [FILE]
    assert got.post.raw["file_count"] == 1
    assert files.channel_of(FILE) == WORK and calls == []


def test_not_approver_reaches_a_channel_tag() -> None:
    """Fable finding 1 (High): in channel mode the mark is a tag attribute too."""
    item = {"kind": "mention", "from_trusted_human": True, "not_approver": True,
            "post": {"id": MM1, "message": "go"}}
    assert channel.notification(item)["meta"]["not_approver"] == "true"
