"""A person's answer from the operator console, the MCP server's side (RT-6.11 step 8, RT-6.42
step 8, #285): the strict decoder of `<bus>.ans.<home>.<anchor>`, the people consumer's second
filter, the card hash both the console and the asking session compute (natsbus.ask_card_sha256,
over the ask's id and its whole wording), and the matching that approves no more than a chat
reaction would: only for an open ask of this session, with its card's hash and one of its
answers, a repeat of its person's answer dropped, judged by the same trust, approver and 24 h rules,
`via: console`. A real nats-server carries it with CB_TEST_NATS=1.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import logging
import time
from pathlib import Path
from typing import Any

import pytest
from fakes import BOT, WORK, FakeBus, FakeRegistrar
from test_nats_port import ME, FakeNats, _settings
from test_natsbus import Rig, _api, _consumer_specs, _unit_bus, until

from choirbus import asks, channel, compose, natsbus, planb, server, stats
from choirbus.events import ReactionEvent
from choirbus.nats_port import REPEAT, NatsEvents, NatsPort, console_emoji, person_id
from choirbus.natsbus import (
    AnswerEvent,
    Attestation,
    ConsoleAnswer,
    Event,
    Message,
    MessageError,
    NatsSettings,
    OpenAsk,
    PersonEvent,
    PersonMessage,
    ask_card_sha256,
    decode_ask_record,
    decode_console_answer,
    encode_ask_record,
    record_cuts,
)
from choirbus.websocket_inbox import WebSocketInbox

SEQ = 77
ASK_ID = f"n1:home:{SEQ}"
HUMAN = "h" * 26
CARD = {"context": "The review is done.", "recommendation": "Merge it.", "decision": "Merge PR 118 into main",
        "where": "PR 118"}


def _body(**kw: Any) -> bytes:
    return json.dumps({"v": 1, "kind": "answer", "ask": SEQ, "choice": "go", "card": "a" * 64,
                       "name": "Ann Example"} | kw).encode()


# --- the decoder (natsbus) ----------------------------------------------------------------------

def test_the_protocols_body_decodes_and_drops_the_name() -> None:
    """RT-6.11 step 8: protocol.md's example, exactly its six fields; `name` is display only and
    is not kept: the answer names nobody, its person is the subject's anchor."""
    got = decode_console_answer(_body())
    assert got == ConsoleAnswer(SEQ, "go", "a" * 64)
    assert "Ann" not in repr(got) and not hasattr(got, "name")


# The vectors the MCP server and the bridge share (#603, `tests/vectors/console-answer.json`):
# `accepted` is this decoder's verdict; the bridge takes `accepted or rule == "name"`, so a body
# the agent counts always reaches the bridge's note (RISK-12).
VECTORS = json.loads((Path(__file__).parents[2] / "tests" / "vectors" / "console-answer.json").read_text())


@pytest.mark.parametrize("case", VECTORS, ids=[c["why"] for c in VECTORS])
def test_the_shared_vectors_hold_for_this_decoder(case: dict[str, Any]) -> None:
    """RT-6.11 step 8: each shared case decodes or is refused exactly as the file says."""
    body = bytes.fromhex(case["body_hex"]) if "body_hex" in case else case["body"].encode("utf-8")
    try:
        decode_console_answer(body)
        accepted = True
    except MessageError:
        accepted = False
    assert accepted == case["accepted"], case["why"]
    assert (case["rule"] == "ok") == case["accepted"], case["why"]


@pytest.mark.parametrize("body", [
    _body(by="dembaca"),  # an author in the body: an unknown key, the subject alone names the person
    _body(author="dembaca"),
    _body(anchor="dembaca"),
    _body(props={}),
    json.dumps({"v": 1, "kind": "answer", "ask": SEQ, "choice": "go", "name": "Ann"}).encode(),  # no card
    json.dumps({"v": 1, "kind": "answer", "ask": SEQ, "choice": "go", "card": "a" * 64}).encode(),  # no name
    _body(v=2), _body(v=True), _body(kind="reaction"), _body(kind=["answer"]),
    _body(ask=0), _body(ask=-1), _body(ask="77"), _body(ask=True), _body(ask=7.0), _body(ask=10**18),
    _body(choice="yes"), _body(choice="a"), _body(choice="E"), _body(choice=1), _body(choice=None),
    _body(card="A" * 64), _body(card="a" * 63), _body(card="a" * 65), _body(card="g" * 64), _body(card=None),
    _body(name=""), _body(name="x" * 65), _body(name="Ann\nExample"), _body(name="Ann‮Example"),
    _body(name=7), _body(name=None), _body(name="Ann \ud800"),
    _body()[:-1] + b" " * 1100 + b"}",  # over 1024 bytes
    b'{"v":1,"kind":"answer","ask":77,"ask":78,"choice":"go","card":"' + b"a" * 64 + b'","name":"A"}',  # duplicate
    b"", b"[]", b"not json", b'{"v":1}', b"\xff\xfe",
])
def test_a_console_answer_is_decoded_strictly(body: bytes) -> None:
    """RT-6.11 step 8: an unknown key (an author field among them), a missing one, a wrong type,
    an oversize body, a bad name or a duplicate key is refused; the error holds none of the body."""
    with pytest.raises(MessageError) as exc:
        decode_console_answer(body)
    assert "dembaca" not in str(exc.value) and "Ann" not in str(exc.value)


def test_the_largest_valid_body_fits_its_bound() -> None:
    body = _body(ask=10**18 - 1, choice="D", name="x" * 64)
    assert len(body) <= natsbus.ANSWER_MAX and decode_console_answer(body).ask == 10**18 - 1
    assert natsbus.ANSWER_MAX == 1024  # the login service's callout.MaxAnswer


# --- the card hash (natsbus.ask_card_sha256), the console's and the session's ------------------

def _open(mm: str = "8xqk3b1zwtrd5mfy6nqpe4hc1o", **kw: Any) -> OpenAsk:
    return OpenAsk(**({"mm": mm, "kind": "approval", "human": "dembaca", "title": "Merge PR 118?",
                       "asked": 1764061200, "answers": ("go", "no-go")} | CARD | kw))


def test_the_card_hash_is_the_same_for_the_session_and_the_console() -> None:
    """RT-6.11 step 8: the console hashes the ask it decoded from the record, the session its own:
    one canonical form (protocol.md: sorted keys, no spaces, UTF-8), the same 64 hex characters."""
    mine = _open(context="The review   is done.\r\n\n\n\nTwo checks run.", title="  Merge PR 118?  ",
                 where="Zürich")
    (shown,) = decode_ask_record(encode_ask_record([mine], 1764061800)).asks
    assert ask_card_sha256(mine) == ask_card_sha256(shown)
    assert len(ask_card_sha256(mine)) == 64 and ask_card_sha256(mine) == ask_card_sha256(mine).lower()
    canon = natsbus.ask_card_bytes(mine)
    assert sorted(json.loads(canon)) == ["answers", "asked", "context", "decision", "kind", "mm",
                                         "recommendation", "title", "v", "where"]
    assert canon == json.dumps(json.loads(canon), sort_keys=True, separators=(",", ":"),
                               ensure_ascii=False).encode()
    assert "Zürich".encode() in canon  # UTF-8, not \\u escapes
    # protocol.md's example, written out by hand as a console in another language would
    doc = ('{"answers":["go","no-go"],"asked":1764061200,"context":"The review is done.\\n\\nTwo checks run.",'
           '"decision":"Merge PR 118 into main","kind":"approval","mm":"8xqk3b1zwtrd5mfy6nqpe4hc1o",'
           '"recommendation":"Merge it.","title":"Merge PR 118?","v":1,"where":"Zürich"}')
    assert canon == doc.encode()


def test_protocol_md_pins_the_card_hash_of_its_example() -> None:
    """docs/protocol.md writes out the canonical bytes and the hash of its example ask over NATS,
    for a console in another language: they are natsbus's own."""
    from pathlib import Path
    doc = (Path(__file__).resolve().parents[2] / "docs" / "protocol.md").read_text()
    ask = OpenAsk(mm="n1:dev:2105", kind="approval", human="dembaca", title="Turn plan B piece 6 on for dev?",
                  asked=1764061500, decision="Turn plan B piece 6 on for dev")
    assert natsbus.ask_card_bytes(ask).decode() + "\n" + ask_card_sha256(ask) + "\n" in doc


def test_the_card_hash_binds_the_id_and_the_wording_not_the_state() -> None:
    """The coordinator's condition: the ask's id is in the hash, so the same wording under another
    ask (a new one after resolve_ask) hashes otherwise; every part of the wording and the ask's
    time change it; who is asked (whose form differs between session and record), answered and
    chosen do not."""
    base = ask_card_sha256(_open())
    for kw in ({"title": "Merge PR 119?"}, {"decision": "Merge PR 119 into main"}, {"context": "x"},
               {"recommendation": "Wait."}, {"where": "PR 119"}, {"answers": ("no-go", "go")},
               {"kind": "question"}, {"asked": 1764061201}, {"mm": "3hq9t1c6pzbuxk8e7wj2r5dn4a"},
               {"mm": "n1:home:78"}):
        assert ask_card_sha256(_open(**kw)) != base, kw
    assert ask_card_sha256(_open(human="-", answered=True, chosen="go")) == base


def test_a_card_the_record_cuts_is_marked_cut() -> None:
    """A part over its bound, or a card shed to fit the record, is marked `cut` in the record
    (the console then points to the chat); normalising spaces is no cut. The decoder reads the
    flag back and takes nothing but `true`."""
    assert not natsbus.card_cut(_open(context="The review   is done.\r\n\n\n\nTwo checks run.", title=" t "))
    for kw in ({"decision": "x" * 401}, {"context": "y" * 901}, {"recommendation": "z" * 901},
               {"where": "w" * 201}, {"title": "t" * 201}, {"answers": ("go", "a" * 121)}, {"answers": ("go",)}):
        assert natsbus.card_cut(_open(**kw)) and natsbus.clean_ask(_open(**kw)).cut, kw
    (shown,) = decode_ask_record(encode_ask_record([_open(decision="x" * 401)], 1764061800)).asks
    assert shown.cut and len(shown.decision) == 400
    big = "wérd " * 170
    older = _open(context=big, recommendation=big, decision=big[:399], asked=1)
    newer = _open(mm="3hq9t1c6pzbuxk8e7wj2r5dn4a", context=big, recommendation=big, decision=big[:399], asked=2)
    body = encode_ask_record([older, newer], 1764061800)
    got = {a.mm: a for a in decode_ask_record(body).asks}
    assert got[newer.mm].cut and not got[newer.mm].decision  # its texts were shed
    assert record_cuts(body) == {a.mm for a in got.values() if a.cut} and newer.mm in record_cuts(body)
    assert record_cuts(b"not json") == frozenset() and record_cuts(b"[]") == frozenset()
    (plain,) = decode_ask_record(encode_ask_record([_open()], 1764061800)).asks
    assert not plain.cut and '"cut"' not in encode_ask_record([_open()], 1764061800).decode()
    for bad in (False, 1, "true", None):
        rec = json.loads(encode_ask_record([_open()], 1764061800))
        rec["asks"][0]["cut"] = bad
        with pytest.raises(MessageError):
            decode_ask_record(json.dumps(rec).encode())


def test_the_choices_are_the_chats_own_marks() -> None:
    """go and no as 👍/👎 for an ask with none or two answers, A to D as the keycaps for three
    or four; nothing the chat would not offer there."""
    assert [console_emoji("go", n) for n in (0, 2)] == ["+1", "+1"]
    assert [console_emoji("no", n) for n in (0, 2)] == ["-1", "-1"]
    assert [console_emoji(c, 4) for c in "ABCD"] == ["one", "two", "three", "four"]
    assert console_emoji("D", 3) is None and console_emoji("A", 2) is None and console_emoji("A", 0) is None
    assert console_emoji("go", 3) is None and console_emoji("go", 1) is None and console_emoji("x", 2) is None
    assert asks.answer_of("+1") == "yes" and asks.answer_of("-1") == "no"
    assert [asks.choice_of(e) for e in ("one", "two", "three", "four")] == [1, 2, 3, 4]


# --- the people consumer's second filter (natsbus) ---------------------------------------------

def _hu_reply(name: str, sseq: int, cseq: int, t: float = 1_700_000_000.0) -> str:
    return f"$JS.ACK.BUS.{name}_hu_home.1.{sseq}.{cseq}.{int(t * 1e9)}.0"


async def test_the_answer_comes_on_the_people_consumer_with_the_author_from_the_subject(
        caplog: pytest.LogCaptureFixture) -> None:
    """RT-6.11 step 8: `<bus>.ans.<home>.<anchor>` on `<name>_hu_<home>`, the person the
    subject's last token ("~" for "."), never `-` or a malformed one, never the body's name; the
    time the stream's; a repeat is dropped; a drop is logged with its reason and the home, never
    the content, once a minute per reason and home."""
    caplog.set_level(logging.INFO)
    got: list[AnswerEvent] = []
    people: list[PersonEvent] = []
    bus, _ = _unit_bus()
    bus.on_answer = got.append
    bus._on_person = people.append
    n = bus.name
    ok = _body(card="c" * 64, name="mallory")  # a body naming another anchor changes nothing
    await bus._on_person_deliver("home", "bus.ans.home.a~b", _hu_reply(n, 10, 1), ok)
    await bus._on_person_deliver("home", "bus.ans.home.a~b", _hu_reply(n, 10, 2), ok)  # a repeat
    await bus._on_person_deliver("home", "bus.ans.home.-", _hu_reply(n, 11, 3), ok)  # nobody's
    await bus._on_person_deliver("home", "bus.ans.home.A?", _hu_reply(n, 12, 4), ok)
    await bus._on_person_deliver("home", "bus.ans.home.a.b", _hu_reply(n, 13, 5), ok)
    await bus._on_person_deliver("home", "bus.ans.other.a~b", _hu_reply(n, 14, 6), ok)
    await bus._on_person_deliver("home", "bus.ans.home", _hu_reply(n, 15, 7), ok)
    await bus._on_person_deliver("home", "bus.ans.home.mallory", _hu_reply(n, 16, 8),
                                 _body(card="c" * 64, name="Secret Name", by="dembaca"))
    await bus._on_person_deliver("home", "bus.ans.home.mallory", _hu_reply(n, 17, 9),
                                 _body(name="Secret Name")[:-1] + b" " * 1100 + b"}")
    await bus._on_person_deliver("home", "bus.ans.home.a~b", f"$JS.ACK.BUS.{n}_ch_home.1.18.10.1.0", ok)
    # a person's post on the same consumer goes on to the people, an answer never does
    post = json.dumps({"v": 1, "kind": "post", "text": "hi", "name": "ab", "mm": "q1w2e3r4t5y6u7i8o9p0a1s2d3"})
    await bus._on_person_deliver("home", "bus.hu.home.a~b", _hu_reply(n, 19, 11), post.encode())
    # a person's body on the answer subject is no answer
    await bus._on_person_deliver("home", "bus.ans.home.a~b", _hu_reply(n, 20, 12), post.encode())
    assert [(e.where, e.anchor, e.stream_seq, e.time, e.answer.choice) for e in got] == [
        ("home", "a.b", 10, 1_700_000_000.0, "go")]
    assert [e.stream_seq for e in people] == [19]
    assert "Secret Name" not in caplog.text and "c" * 64 not in caplog.text and "dembaca" not in caplog.text
    assert "mallory" not in caplog.text
    assert "dropped a malformed console answer on home" in caplog.text
    assert caplog.text.count("the sender is no anchor") == 1  # `-`, `A?`: once a minute
    assert caplog.text.count("dropped a malformed console answer") == 2  # unknown keys, too big


def test_drops_are_logged_once_a_minute_per_reason_and_home(monkeypatch: pytest.MonkeyPatch,
                                                            caplog: pytest.LogCaptureFixture) -> None:
    """RT-6.11 step 8: natsbus.DropLog writes one line per reason and home a minute (the
    monotonic clock), at the level it is given; another reason or home has its own minute."""
    caplog.set_level(logging.DEBUG)
    now = [1000.0]
    monkeypatch.setattr(natsbus.time, "monotonic", lambda: now[0])
    drops = natsbus.DropLog(logging.getLogger("t"))
    said = [drops.warn("wrong card", "home", "x %s", 1), drops.warn("wrong card", "home", "x %s", 2),
            drops.warn("wrong card", "dev", "x %s", 3), drops.warn("cut", "home", "x %s", 4, level=logging.DEBUG)]
    now[0] += 59.9
    said.append(drops.warn("wrong card", "home", "x %s", 5))
    now[0] += 0.2
    said.append(drops.warn("wrong card", "home", "x %s", 6))
    assert said == [True, False, True, True, False, True]
    assert [(r.getMessage(), r.levelno) for r in caplog.records] == [
        ("x 1", logging.WARNING), ("x 3", logging.WARNING), ("x 4", logging.DEBUG), ("x 6", logging.WARNING)]


# --- matching (nats_port) and the event (server) -------------------------------------------------

def _att() -> Attestation:
    return Attestation(owner_anchor="dembaca", owner_name="dembaca", trusted=(("dembaca", "dembaca"),),
                       cut=False, exp=1e12)


class World:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, answers: list[str] | None = None,
                 asked: float | None = None, approver: bool = True, card: dict[str, str] | None = None,
                 ask: bool = True) -> None:
        inner = FakeBus(FakeRegistrar(), trusted={HUMAN: "dembaca"}, names={HUMAN: "dembaca"})
        inner.registrar.session = inner.registrar.info
        inner.work_channel_name = "home"
        self.port = NatsPort(inner, _settings(), ("home",), echo_wait=0.5)  # type: ignore[arg-type]
        self.fake = FakeNats(self.port)
        self.port.use_bus(self.fake)
        self.fake.attestations[ME] = _att()
        self.fake.switched.add("home")
        if approver:
            self.fake.approvers.add("dembaca")
        monkeypatch.setattr(stats, "bot_id", lambda: BOT)
        self.port.ask_source = server._open_asks  # the server's own wiring (server.wire_nats)
        if ask:
            asks.add(BOT, ASK_ID, "dembaca", ASK_ID, title="Merge PR 118?", answers=answers,
                     at=time.time() if asked is None else asked, card=CARD if card is None else card)
        client = compose.Remembered(self.port)  # type: ignore[arg-type]
        monkeypatch.setattr(server, "_get_client", lambda: client)
        self.inbox = WebSocketInbox(client=client, watched_channel_ids={WORK},  # type: ignore[arg-type]
                                    source=NatsEvents(self.port))
        self._seq = 500

    def card(self, ask: str = ASK_ID) -> str:
        """The hash a console computes from the record the session publishes (natsbus's own
        functions, end to end: encode with the home, decode with the home, hash)."""
        body = encode_ask_record(self.port._asks(), int(time.time()), home="home")
        (shown,) = [a for a in decode_ask_record(body, home="home").asks if a.mm == ask]
        return ask_card_sha256(shown)

    async def answer(self, choice: str = "go", *, anchor: str = "dembaca", ask: int = SEQ,
                     card: str | None = None, at: float | None = None, where: str = "home") -> None:
        self._seq += 1
        await self.port._on_console_answer(AnswerEvent(
            where, anchor, self._seq, time.time() if at is None else at,
            ConsoleAnswer(ask, choice, self.card(f"n1:{where}:{ask}") if card is None else card)))

    async def chat(self, emoji: str, *, anchor: str = "dembaca") -> None:
        """The bridge's event of a person's reaction on the ask's Mattermost copy (RT-6.42)."""
        self._seq += 1
        await self.port._on_person(PersonEvent("home", anchor, self._seq, time.time(),
                                               PersonMessage("reaction", "q" * 26, anchor, emoji=emoji, ref=SEQ)))

    async def items(self, timeout: float = 1.0) -> list[tuple[Any, dict[str, Any]]]:
        events = await self.inbox.take(timeout_sec=timeout, max_events=10)
        return list(zip(events, await server._event_items(events), strict=True))


async def test_a_trusted_approvers_answer_within_24h_approves_via_the_console(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.11 step 8: the same reaction event a 👍 yields, plus `via: console`; it approves
    (server._ask_answer), marks the ask answered with the chosen answer and reaches a channel tag."""
    w = World(monkeypatch, answers=["go", "no-go"])
    try:
        await w.inbox.ensure_connected()
        await w.answer("go")
        ((e, item),) = await w.items()
        assert item["kind"] == "reaction" and item["via"] == "console" and item["ask"] == ASK_ID
        assert item["from_trusted_human"] is True and item["answer"] == "yes" and item["chosen"] == "go"
        assert "expired" not in item and "not_approver" not in item
        assert e.post.user_id == person_id("dembaca") and server._ask_answer(e, item)
        assert ASK_ID not in [a[0] for a in asks.waiting(BOT)]  # answered: the reminders stop
        assert asks.chosen_answers(BOT)[ASK_ID] == "go"
        assert channel.notification(item)["meta"]["via"] == "console"
    finally:
        await w.inbox.close()


async def test_a_chat_reaction_has_no_via(monkeypatch: pytest.MonkeyPatch) -> None:
    """The chat's own reaction is unchanged: no `via` in the item or the channel tag."""
    monkeypatch.setenv(planb.TEST_ENV, "6")
    w = World(monkeypatch)
    try:
        await w.inbox.ensure_connected()
        await w.chat("+1")
        ((_e, item),) = await w.items()
        assert "via" not in item and "via" not in channel.notification(item)["meta"]
    finally:
        await w.inbox.close()


async def test_the_author_is_the_subjects_anchor_whatever_the_body_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.11 step 8: the person is the subject's last token. An answer that came under
    mallory's anchor is mallory's, whatever name the console wrote: no trusted human, no approval."""
    w = World(monkeypatch)
    w.fake.approvers.add("mallory")
    bus, _ = _unit_bus()
    bus.on_answer = w.port._on_console_answer
    try:
        await w.inbox.ensure_connected()
        await bus._on_person_deliver("home", "bus.ans.home.mallory", _hu_reply(bus.name, 30, 1),
                                     _body(card=w.card(), name="dembaca"))
        ((e, item),) = await w.items()
        assert e.post.user_id == person_id("mallory") and item["from_trusted_human"] is False
        assert not server._ask_answer(e, item) and ASK_ID in [a[0] for a in asks.waiting(BOT)]
    finally:
        await w.inbox.close()


async def test_an_alternative_is_chosen_by_its_position(monkeypatch: pytest.MonkeyPatch) -> None:
    w = World(monkeypatch, answers=["rebase", "merge", "squash"])
    try:
        await w.inbox.ensure_connected()
        await w.answer("go")  # three answers have no 👍: the chat offers only their keycaps
        await w.answer("D")  # no fourth answer
        await w.answer("C")
        ((e, item),) = await w.items()
        assert item["choice"] == 3 and item["chosen"] == "squash" and item["via"] == "console"
        assert server._ask_answer(e, item)
    finally:
        await w.inbox.close()


async def test_no_on_a_two_answer_ask_chooses_the_second_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """As 👎 does: a console labels its buttons with the answers, go the first, no the second."""
    w = World(monkeypatch, answers=["merge now", "wait for CI"])
    try:
        await w.inbox.ensure_connected()
        await w.answer("no")
        ((_e, item),) = await w.items()
        assert item["answer"] == "no" and item["chosen"] == "wait for CI" and item["via"] == "console"
    finally:
        await w.inbox.close()


async def test_a_not_approvers_answer_approves_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.42 step 9's rule, reused: no fresh approver record, marked not_approver, the ask waits."""
    w = World(monkeypatch, approver=False)
    try:
        await w.inbox.ensure_connected()
        await w.answer("go")
        ((e, item),) = await w.items()
        assert item["not_approver"] is True and not server._ask_answer(e, item)
        assert ASK_ID in [a[0] for a in asks.waiting(BOT)]
    finally:
        await w.inbox.close()


async def test_an_untrusted_anchor_is_no_trusted_human(monkeypatch: pytest.MonkeyPatch) -> None:
    """An anchor that is none of the session's attested trusted anchors: from_trusted_human false."""
    w = World(monkeypatch)
    w.fake.approvers.add("mallory")
    try:
        await w.inbox.ensure_connected()
        await w.answer("go", anchor="mallory")
        ((e, item),) = await w.items()
        assert item["from_trusted_human"] is False and not server._ask_answer(e, item)
        assert ASK_ID in [a[0] for a in asks.waiting(BOT)]
    finally:
        await w.inbox.close()


async def test_an_answer_more_than_24h_after_the_ask_on_server_time_is_expired(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.11 step 5's rule, reused: the ask's and the answer's server times (the stream's time
    of the answer, nothing from its body) more than 24 h apart: `expired`, approves nothing; 23 h
    is in time."""
    now = time.time()
    w = World(monkeypatch, asked=now - 25 * 3600)
    try:
        await w.inbox.ensure_connected()
        await w.answer("go", at=now)
        ((e, item),) = await w.items()
        assert item["expired"] is True and item["via"] == "console" and not server._ask_answer(e, item)
        assert e.post.create_at == int(now * 1000)
    finally:
        await w.inbox.close()
    w = World(monkeypatch, asked=now - 23 * 3600)
    try:
        await w.inbox.ensure_connected()
        await w.answer("go", at=now)
        ((e, item),) = await w.items()
        assert "expired" not in item and server._ask_answer(e, item)
    finally:
        await w.inbox.close()


@pytest.mark.parametrize("case", ["wrong card", "another session's ask", "no such ask", "resolved",
                                  "choice not among the answers", "another home", "reused number"])
async def test_these_answers_approve_nothing_and_are_dropped(
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, case: str) -> None:
    """RT-6.11 step 8: dropped before they reach the agent, logged with the reason and the home
    alone (never the card, the name or the choice), another session's ask only at DEBUG."""
    caplog.set_level(logging.DEBUG)
    w = World(monkeypatch)
    q = NatsEvents(w.port)
    await q.open()
    card = w.card()
    try:
        if case == "wrong card":
            await w.answer("go", card="0" * 64)
            await w.answer("go", card=card[:-1] + ("0" if card[-1] != "0" else "1"))
        elif case == "another session's ask":
            asks.add("o" * 26, "n1:home:78", "dembaca", "n1:home:78", title="theirs")
            await w.answer("go", ask=78, card=card)
        elif case == "no such ask":
            await w.answer("go", ask=79, card=card)
        elif case == "resolved":
            asks.resolve(BOT, ASK_ID)
            await w.answer("go", card=card)
        elif case == "choice not among the answers":
            for c in ("A", "B", "C", "D"):
                await w.answer(c)
        elif case == "another home":
            await w.port._on_console_answer(AnswerEvent("elsewhere", "dembaca", 600, time.time(),
                                                        ConsoleAnswer(SEQ, "go", card)))
        elif case == "reused number":
            # after a stream reset another sender's post holds the ask's number in the memory
            w.port._dispatch(Event("home", "agent" + "x" * 20, SEQ, time.time(), Message("post", "not the ask")), WORK)
            await w.answer("go", card=card)
        qq = q._queue
        assert qq is not None
        told = [qq.get_nowait() for _ in range(qq.qsize())]
        assert not [e for e in told if isinstance(e, ReactionEvent)]
        if case != "another home":
            assert "dropped a console answer in ~home" in caplog.text
        assert card not in caplog.text and "Ann" not in caplog.text
        if case in ("another session's ask", "no such ask", "resolved", "reused number"):
            assert [r.levelno for r in caplog.records if "console answer" in r.getMessage()] == [logging.DEBUG]
    finally:
        await q.close()


async def test_the_same_wording_under_another_ask_id_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The coordinator's condition: an answer replays neither onto a new ask with the same text,
    nor after resolve_ask. The old ask's card names its id: refused on the new ask, and the old
    ask is no open ask any more; the new ask's own card is taken."""
    at = time.time()
    w = World(monkeypatch, asked=at)
    try:
        await w.inbox.ensure_connected()
        old = w.card()
        asks.resolve(BOT, ASK_ID)
        asks.add(BOT, "n1:home:80", "dembaca", "n1:home:80", title="Merge PR 118?", card=CARD, at=at)
        await w.answer("go", card=old)  # the replay on the resolved ask
        await w.answer("go", ask=80, card=old)  # the old card on the new ask, same wording
        assert await w.items(timeout=0.3) == []
        await w.answer("go", ask=80)
        ((e, item),) = await w.items()
        assert item["ask"] == "n1:home:80" and server._ask_answer(e, item)
    finally:
        await w.inbox.close()


@pytest.mark.parametrize("case", ["decision over its bound", "shed by the record", "answers shed, then no"])
async def test_a_cut_card_takes_no_console_answer(
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, case: str) -> None:
    """The hash binds what the console showed; a console that showed less than the ask's wording
    (a part over its bound, a card or its answers shed to fit) can approve nothing, whatever hash
    it sends: the person answers in the chat."""
    caplog.set_level(logging.INFO)
    if case == "decision over its bound":
        w = World(monkeypatch, card=CARD | {"decision": "Merge PR 118 into main " + "x" * 380 + " and also delete prod"})
        cards = [w.card()]  # the console's hash of the cut card
    else:
        w = World(monkeypatch, answers=["go", "no-go"] if case.startswith("answers") else None)
        w.fake.cuts.add(ASK_ID)  # the last record shed this ask's card
        (ask,) = w.port._asks()
        cards = [w.card(), ask_card_sha256(dataclasses.replace(ask, context="", recommendation="", decision="",
                                                               where="", answers=()))]
    try:
        await w.inbox.ensure_connected()
        for c in cards:
            await w.answer("no" if case.endswith("no") else "go", card=c)
        assert await w.items(timeout=0.3) == []
        assert "the card was cut" in caplog.text
        assert caplog.text.count("dropped a console answer") == 1  # once per reason and home a minute
    finally:
        await w.inbox.close()


async def test_an_own_ask_outside_the_home_takes_no_console_answer(
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """The record lists the home's asks alone: an own open ask in a guest channel is never
    answered from the console, even with its own card's hash."""
    w = World(monkeypatch)
    asks.add(BOT, "n1:guest:5", "dembaca", "n1:guest:5", title="in the guest channel")

    async def people() -> dict[str, str]:
        return {"home": WORK, "guest": "g" * 26}
    monkeypatch.setattr(w.port, "_people_map", people)
    (ask,) = [a for a in w.port._asks() if a.mm == "n1:guest:5"]
    q = NatsEvents(w.port)
    await q.open()
    try:
        await w.answer("go", ask=5, where="guest", card=ask_card_sha256(ask))
        qq = q._queue
        assert qq is not None and qq.empty()
        assert "the ask is not in this session's home" in caplog.text
    finally:
        await q.close()


async def test_a_lone_surrogate_in_the_ask_drops_the_answer_as_handled(
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """No card a console could hash: dropped with a reason, the callback does not fail (so the
    delivery is handled, not replayed)."""
    w = World(monkeypatch)

    def unhashable(a: OpenAsk) -> str:
        "\ud800".encode()
        return ""
    monkeypatch.setattr(natsbus, "ask_card_sha256", unhashable)
    await w.answer("go", card="a" * 64)
    assert "the card cannot be hashed (UnicodeEncodeError)" in caplog.text


# --- a repeat is dropped, a changed answer told -------------------------------------------------

async def test_a_console_answer_sent_twice_is_dropped_a_changed_one_told(
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """RT-6.11 step 8: the console's go twice is one answer (the repeat dropped, logged at INFO
    once a minute); a no after it is a changed answer and is told, so the agent sees the
    correction. Another person's answer is their own."""
    caplog.set_level(logging.INFO)
    w = World(monkeypatch)
    w.fake.approvers.add("bob")
    try:
        await w.inbox.ensure_connected()
        await w.answer("go")
        await w.answer("go")
        await w.answer("go")
        await w.answer("no")
        await w.answer("go", anchor="bob")
        got = await w.items()
        assert [(e.post.user_id, i["answer"], i["via"]) for e, i in got] == [
            (person_id("dembaca"), "yes", "console"), (person_id("dembaca"), "no", "console"),
            (person_id("bob"), "yes", "console")]
        assert await w.items(timeout=0.3) == []
        assert caplog.text.count(f"dropped a console answer in ~home: {REPEAT}") == 1
        assert [r.levelno for r in caplog.records if REPEAT in r.getMessage()] == [logging.INFO]
    finally:
        await w.inbox.close()


async def test_a_change_back_to_an_earlier_answer_is_told(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Fable read of #598: the inbox keys a console answer by its stream sequence, so a
    person's change back to an earlier answer reaches the agent: no, go, no and go, no, go
    each come whole, the last one the person's answer. A true repeat stays dropped."""
    w = World(monkeypatch)
    w.fake.approvers.add("bob")
    try:
        await w.inbox.ensure_connected()
        for choice in ("no", "go", "no"):
            await w.answer(choice)
        for choice in ("go", "no", "go", "go"):
            await w.answer(choice, anchor="bob")
        got = await w.items()
        assert [(e.post.user_id, i["answer"]) for e, i in got] == [
            (person_id("dembaca"), "no"), (person_id("dembaca"), "yes"), (person_id("dembaca"), "no"),
            (person_id("bob"), "yes"), (person_id("bob"), "no"), (person_id("bob"), "yes")]
        assert await w.items(timeout=0.3) == []
    finally:
        await w.inbox.close()


async def test_an_answer_of_no_approver_is_not_remembered(monkeypatch: pytest.MonkeyPatch) -> None:
    """The Fable read of #598: a console go of a person whose approver record is not fresh is
    told (and judged `not_approver`), but not remembered as their answer, so the same go once
    the record is fresh again is told, not dropped as a repeat; a repeat after that is."""
    w = World(monkeypatch)
    try:
        await w.inbox.ensure_connected()
        await w.answer("go", anchor="carol")
        w.fake.approvers.add("carol")
        await w.answer("go", anchor="carol")
        await w.answer("go", anchor="carol")
        got = await w.items()
        assert [(e.post.user_id, i["answer"]) for e, i in got] == [
            (person_id("carol"), "yes"), (person_id("carol"), "yes")]
        assert await w.items(timeout=0.3) == []
    finally:
        await w.inbox.close()


async def test_a_console_go_corrected_by_a_thumbs_down_in_the_chat_is_told(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The review's row: a mistaken console go, then the same person's 👎 in the chat on the
    ask's copy: both reach the agent, the change last. A remark emoji still comes."""
    monkeypatch.setenv(planb.TEST_ENV, "6")  # asks over NATS: the bridge's 👍 names the NATS ask by `ref`
    w = World(monkeypatch)
    try:
        await w.inbox.ensure_connected()
        await w.answer("go")
        await w.chat("-1")
        await w.chat("eyes")
        got = await w.items()
        assert [(i["emoji"], i["answer"], i.get("via")) for _e, i in got] == [
            ("+1", "yes", "console"), ("-1", "no", None), ("eyes", None, None)]
    finally:
        await w.inbox.close()


async def test_a_thumbs_up_in_the_chat_corrected_by_a_console_no_is_told(monkeypatch: pytest.MonkeyPatch) -> None:
    """The review's row: the same person's 👍 in the chat, then a console no: both are told."""
    monkeypatch.setenv(planb.TEST_ENV, "6")
    w = World(monkeypatch)
    try:
        await w.inbox.ensure_connected()
        await w.chat("+1")
        await w.answer("no")
        got = await w.items()
        assert [(i["answer"], i.get("via")) for _e, i in got] == [("yes", None), ("no", "console")]
    finally:
        await w.inbox.close()


@pytest.mark.parametrize("order", ["console, then chat", "chat, then console"])
async def test_the_same_answer_from_the_console_and_the_chat_is_one(
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, order: str) -> None:
    """The review's row: the same answer twice, once from the console and once in the chat
    (✅ is a yes as 👍 is), either way round, reaches the agent once; the repeat is logged."""
    caplog.set_level(logging.INFO)
    monkeypatch.setenv(planb.TEST_ENV, "6")
    w = World(monkeypatch)
    try:
        await w.inbox.ensure_connected()
        if order == "console, then chat":
            await w.answer("go")
            await w.chat("white_check_mark")
            where = "a reaction on an ask"
        else:
            await w.chat("+1")
            await w.answer("go")
            where = "a console answer"
        got = await w.items()
        assert len(got) == 1 and got[0][1]["answer"] == "yes"
        assert f"dropped {where} in ~home: {REPEAT}" in caplog.text
    finally:
        await w.inbox.close()


async def test_two_chat_reactions_stay_as_without_a_console(monkeypatch: pytest.MonkeyPatch) -> None:
    """Chat after chat is told as before, a yes twice (👍, ✅) included: the rule needs the console."""
    monkeypatch.setenv(planb.TEST_ENV, "6")
    w = World(monkeypatch)
    try:
        await w.inbox.ensure_connected()
        await w.chat("+1")
        await w.chat("white_check_mark")
        assert [i["emoji"] for _e, i in await w.items()] == ["+1", "white_check_mark"]
    finally:
        await w.inbox.close()


async def test_a_new_ask_under_a_reused_number_starts_afresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """The review's row: the record is per ask id and the ask's time. After a stream reset in the
    session's life a new ask gets the old one's number: the person's first go to it is told, not
    taken for a repeat of their go to the old ask."""
    t0 = time.time() - 600
    w = World(monkeypatch, asked=t0)
    q = NatsEvents(w.port)
    await q.open()
    try:
        await w.answer("go")
        asks.resolve(BOT, ASK_ID)
        asks.add(BOT, ASK_ID, "dembaca", ASK_ID, title="Merge PR 118?", card=CARD, at=t0 + 300)
        await w.answer("go")
        qq = q._queue
        assert qq is not None
        told = [e for e in (qq.get_nowait() for _ in range(qq.qsize())) if isinstance(e, ReactionEvent)]
        assert [(e.reaction.post_id, e.via) for e in told] == [(ASK_ID, "console"), (ASK_ID, "console")]
    finally:
        await q.close()


# --- ask mode coordinator (RT-6.25) ---------------------------------------------------------------

async def test_a_console_answer_to_a_question_routed_to_the_crown_is_the_humans_answer(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Ask mode coordinator (RT-6.25): a question routed to the 👑 falls back to the human. A
    person's console answer to it is that person's reaction, never `advice` (an agent's answer
    is): from a trusted approver within 24 h it answers the question as a 👍 in the chat would,
    and the record counts it as an answer to a question to the 👑 (`coord`)."""
    w = World(monkeypatch, ask=False)
    asks.add(BOT, ASK_ID, "crownagent", ASK_ID, title="Which branch?", question="dembaca", kind="question",
             at=time.time(), card=CARD)
    assert ASK_ID in asks.questions(BOT)
    recorded: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(stats, "record", lambda kind, **kw: recorded.append((kind, kw)))
    try:
        await w.inbox.ensure_connected()
        await w.answer("go")
        ((e, item),) = await w.items()
        assert item["via"] == "console" and item["from_trusted_human"] is True and "advice" not in item
        assert server._ask_answer(e, item)
        assert [kw.get("coord") for kind, kw in recorded if kind == "answer"] == [1]
    finally:
        await w.inbox.close()


# --- a real nats-server -------------------------------------------------------------------------

async def test_against_a_real_server_the_answer_comes_on_the_people_consumer(rig: Rig) -> None:
    """RT-6.42 step 8: the people consumer with the login service's second filter
    `bus.ans.home.*` delivers a console answer on `deliver.<name>.hu.home`; `-` is no sender."""
    bus, _ = await rig.agent("alice")
    got: list[AnswerEvent] = []
    bus.on_answer = got.append
    name = bus.name
    hu = {"durable_name": f"{name}_hu_home", "deliver_subject": f"deliver.{name}.hu.home", "ack_policy": "none",
          "deliver_policy": "new", "filter_subjects": ["bus.hu.home.*", "bus.ans.home.*"],
          "metadata": {"agent": name}}
    await _api(rig.admin, f"$JS.API.CONSUMER.CREATE.BUS.{name}_hu_home", {"stream_name": "BUS", "config": hu})
    await rig.admin.publish("bus.ans.home.-", _body())
    await rig.admin.publish("bus.ans.home.mallory", _body(by="dembaca"))
    await rig.admin.publish("bus.ans.home.dem~baca", _body(choice="B", name="mallory"))
    await rig.admin.flush()
    await until(lambda: bool(got), what="the console answer")
    assert [(e.anchor, e.answer.choice, e.answer.ask) for e in got] == [("dem.baca", "B", SEQ)]


async def test_against_a_real_server_a_console_answer_becomes_a_reaction_via_the_console(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """End to end over a real nats-server: the open ask's record as the console reads it, the
    person's answer published on `bus.ans.home.<anchor>` (the subject their credential may
    publish), the agent's `hu` consumer with the login service's two filters, and the session's
    port: a `reaction` event on the NATS ask, `via: console`, by the subject's anchor, at the
    stream's time."""
    monkeypatch.setattr(stats, "bot_id", lambda: BOT)
    asks.add(BOT, ASK_ID, "dembaca", ASK_ID, title="Merge PR 118?", answers=["go", "no-go"], card=CARD)
    inner = FakeBus(FakeRegistrar())
    inner.registrar.session = inner.registrar.info
    inner.work_channel_name = "home"
    name = rig.names["alice"]
    for stream, cname, cfg in _consumer_specs(name, ["home"], {}):
        await _api(rig.admin, f"$JS.API.CONSUMER.CREATE.{stream}.{cname}", {"stream_name": stream, "config": cfg})
    hu = {"durable_name": f"{name}_hu_home", "deliver_subject": f"deliver.{name}.hu.home", "ack_policy": "none",
          "deliver_policy": "new", "filter_subjects": ["bus.hu.home.*", "bus.ans.home.*"],
          "metadata": {"agent": name}}
    await _api(rig.admin, f"$JS.API.CONSUMER.CREATE.BUS.{name}_hu_home", {"stream_name": "BUS", "config": hu})
    port = NatsPort(inner, NatsSettings(servers=(rig.url,), home="home"), ("home",),  # type: ignore[arg-type]
                    bus_options={"heartbeat_sec": 0.2})
    port.ask_source = server._open_asks
    q = NatsEvents(port)
    await port.start(rig.logins["alice"], owner="alice")
    await q.open()
    try:
        body = encode_ask_record(port._asks(), int(time.time()), home="home")
        (shown,) = decode_ask_record(body, home="home").asks
        before = time.time()
        await rig.admin.publish("bus.ans.home.dembaca", _body(card=ask_card_sha256(shown), name="Dem"))
        await rig.admin.flush()
        qq = q._queue
        assert qq is not None
        await until(lambda: any(isinstance(e, ReactionEvent) for e in list(qq._queue)),  # type: ignore[attr-defined]
                    what="the console answer's reaction")
        (ev,) = [e for e in list(qq._queue) if isinstance(e, ReactionEvent)]  # type: ignore[attr-defined]
        assert ev.via == "console" and ev.channel_id == WORK
        assert ev.reaction.user_id == person_id("dembaca") and ev.reaction.post_id == ASK_ID
        assert ev.reaction.emoji_name == "+1" and ev.reaction.create_at >= int(before * 1000) - 1000
    finally:
        await q.close()
        await port.stop()


# --- #667 part 2: the full card on ASKCARDS and its v2 hash ------------------------------------

def test_the_full_card_is_the_whole_wording_with_v2() -> None:
    """ask_card_bytes_v2: v1's ten keys with `v` 2, the texts normalised but never cut, the
    answers by the record's rule; its bytes are the body published on ASKCARDS."""
    long = "Merge PR 118 into main " + "x" * 3000 + " and also delete prod"
    a = _open(decision=long)
    full = json.loads(natsbus.ask_card_bytes_v2(a))
    assert full["v"] == 2 and full["decision"] == long and set(full) == {
        "v", "mm", "kind", "title", "asked", "context", "recommendation", "decision", "where", "answers"}
    assert natsbus.encode_ask_card(a) == natsbus.ask_card_bytes_v2(a)
    assert natsbus.ask_card_sha256_v2(a) == hashlib.sha256(natsbus.ask_card_bytes_v2(a)).hexdigest()
    assert natsbus.ask_card_sha256_v2(a) != ask_card_sha256(a)  # v1 hashes the cut wording
    assert natsbus.ask_card_sha256_v2(_open()) != ask_card_sha256(_open())  # v differs: never one for the other
    with pytest.raises(natsbus.NatsBusError):
        natsbus.encode_ask_card(_open(context="字" * 7000))  # 21 000 bytes as UTF-8


async def test_a_full_cards_v2_hash_answers_an_ask_the_record_cut(
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """#667 part 2: the console showed the ask's full card, so its v2 hash approves exactly the
    whole wording also for an ask the record cut; the v1 hash of the cut card stays refused, and
    a v2 hash of another wording or another id is no match."""
    caplog.set_level(logging.INFO)
    long = "Merge PR 118 into main " + "x" * 3000 + " and also delete prod"
    w = World(monkeypatch, card=CARD | {"decision": long})
    (ask,) = w.port._asks()
    try:
        await w.inbox.ensure_connected()
        await w.answer("go", card=w.card())  # v1 of the cut card
        await w.answer("go", card=natsbus.ask_card_sha256_v2(dataclasses.replace(ask, decision=long[:-4])))
        await w.answer("go", card=natsbus.ask_card_sha256_v2(dataclasses.replace(ask, mm="n1:home:99")))
        assert await w.items(timeout=0.3) == []
        assert "the card was cut" in caplog.text
        await w.answer("go", card=natsbus.ask_card_sha256_v2(ask))
        ((e, item),) = await w.items()
        assert item["via"] == "console" and server._ask_answer(e, item)
    finally:
        await w.inbox.close()


async def test_a_v2_hash_answers_an_uncut_ask_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """A console on 0.113.0 sends v2 for every ask it read a card of: the same ask, uncut, takes
    it as it takes v1."""
    w = World(monkeypatch)
    (ask,) = w.port._asks()
    try:
        await w.inbox.ensure_connected()
        await w.answer("go", card=natsbus.ask_card_sha256_v2(ask))
        ((_e, item),) = await w.items()
        assert item["via"] == "console"
    finally:
        await w.inbox.close()


async def test_an_ask_written_before_0_113_takes_no_v2(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review of #667 part 2: an asks file entry of a release before 0.113.0 kept each part cut
    at 2000 characters with no mark, so its card is not the whole wording: no v2 for it, and
    no card is published (OpenAsk.full False)."""
    w = World(monkeypatch)
    (ask,) = w.port._asks()
    blob = base64.b64encode(json.dumps({"decision": ask.decision}).encode()).decode()  # no FULL_MARK
    assert not asks.card_full(blob)
    old = dataclasses.replace(ask, full=False)
    monkeypatch.setattr(w.port, "_asks", lambda: [old])
    monkeypatch.setattr(w.port, "ask_source", lambda: [old])
    try:
        await w.inbox.ensure_connected()
        await w.answer("go", card=natsbus.ask_card_sha256_v2(old))
        assert await w.items(timeout=0.3) == []
        await w.answer("go", card=w.card())  # its v1 still counts: not cut
        ((_e, item),) = await w.items()
        assert item["via"] == "console"
    finally:
        await w.inbox.close()


def test_an_old_ask_with_a_long_answer_has_no_whole_card() -> None:
    """The reread of #667 part 2: an ask without a CARD line counts as full, but one asked before
    0.113.0 could carry an answer over 120 characters, which the card cuts: no whole card."""
    ok = _open(answers=("go", "no-go"))
    long = _open(answers=("A: keep it " + "x" * 120 + " and drop prod", "B", "C"))
    assert natsbus.card_whole(ok) and not natsbus.card_whole(long)
    assert not natsbus.card_whole(dataclasses.replace(ok, full=False))
    assert natsbus.card_whole(_open(answers=()))


def test_a_card_line_written_now_is_marked_whole() -> None:
    asks.add(BOT, "n1:home:6", "dembaca", "n1:home:6", title="t", card={"decision": "Merge"})
    (rec,) = [r for r in asks.records(BOT) if r[0] == "n1:home:6"]
    assert rec[-1]["full"] is True and rec[-1]["decision"] == "Merge"
