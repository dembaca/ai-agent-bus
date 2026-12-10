"""The console reads the bus as the logged-in operator (RT-6.43 steps 1 to
4, the console decision's addition of 2026-11-25 to ADR-015, points 1 and 5
to 7): one reader per login with a key pair of its own and the operator's
access token as the connect token, subscribed by the login alone and named
by the login service's own record, renewed with a fresh token and the same
key, the session ended when the realm or the group refuses, the reading
ended (key and tokens wiped, the reason shown) when the bus refuses, and no
static account. NATS itself is a fake here (``PersonReader.dial`` is the
seam); ``test_nats_live.py`` drives the same reader against a real
nats-server.
"""
from __future__ import annotations

import asyncio
import json
import time
import unittest.mock as mock
from types import SimpleNamespace
from typing import Any

import pytest

from console_server import auth, config, nats_read
from console_server.app import Console
from console_server.nats_read import PersonReader, View
from choirbus import stats
from test_asks_stats import A, LINE, fields
from test_http import get

SETTINGS = config.Settings(public_url="http://127.0.0.1:8747",
                           issuer="http://127.0.0.1:8747/kc",
                           client_id="console", operator_group="operators",
                           nats_url="nats://127.0.0.1:4", listen_port=0)


class FakeConn:
    """A connection as the reader uses it: subscriptions, a flush, a close
    that tells the reader it is gone."""

    def __init__(self, lost: Any) -> None:
        self.subs: dict[str, Any] = {}
        self.published: list[tuple[str, bytes]] = []
        self.is_closed = False
        self._lost = lost
        self.close_gate: asyncio.Event | None = None
        # subjects the server refuses (#628): their -ERR reaches the reader's error
        # callback before the flush returns, as nats-py hands it over
        self.deny: set[str] = set()
        self.unreadable: set[str] = set()   # refused with a text that names no subject
        self.on_error: Any = None
        self._errors: list[str] = []
        self.events: list[str] = []          # publish and flush, in their order
        self.pending_data_size = 0

    async def subscribe(self, subject: str, cb: Any = None) -> None:
        self.subs[subject] = cb

    async def publish(self, subject: str, payload: bytes = b"", *a: Any, **k: Any) -> None:
        self.events.append("publish " + subject)
        if subject in self.unreadable:
            self._errors.append("nats: permissions violation for publish")
            return
        if subject in self.deny:
            self._errors.append(f'nats: permissions violation for publish to "{subject.lower()}"')
            return
        self.published.append((subject, payload))

    async def flush(self, *a: Any, **k: Any) -> None:
        self.events.append("flush")
        await asyncio.sleep(0.01)            # the PONG's round trip: others may run
        errors, self._errors = self._errors, []
        for e in errors:
            if self.on_error is not None:
                self.on_error(e)

    async def close(self) -> None:
        if self.close_gate is not None:
            await self.close_gate.wait()     # a close that hangs
        if not self.is_closed:
            self.is_closed = True
            await self._lost()


class Dialer:
    """Stands in for nats-py: what each connect presented, and a script of
    outcomes ("ok", "authz" for the login service's refusal, "down")."""

    def __init__(self, *script: str) -> None:
        self.script = list(script)
        self.tokens: list[str] = []
        self.keys: list[str] = []
        self.conns: list[FakeConn] = []

    async def __call__(self, reader: PersonReader, access: str, lost: Any) -> FakeConn:
        self.tokens.append(access)
        self.keys.append(reader.public_key)
        outcome = self.script.pop(0) if self.script else "ok"
        if outcome == "authz":
            raise Exception("nats: 'Authorization Violation'")
        if outcome == "down":
            raise OSError("connection refused")
        conn = FakeConn(lost)
        conn.on_error = reader._note_error
        self.conns.append(conn)
        return conn


async def until(cond: Any, timeout: float = 3.0) -> None:
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)


def reader_with(dialer: Dialer, renew: Any, *, renew_sec: float = 60.0,
                until_wall: float | None = None,
                on_end: Any = None) -> tuple[PersonReader, View]:
    view = View("presence")
    r = PersonReader(SETTINGS, auth.Tokens("first-access", "first-refresh"),
                     renew, view, until=until_wall or time.time() + 3600,
                     on_end=on_end or (lambda: None), renew_sec=renew_sec)
    r.dial = lambda access, lost: dialer(r, access, lost)  # type: ignore[method-assign]
    view.reader = r
    return r, view


def ack(consumer: str, sseq: int, cseq: int | None = None, pending: int = 0) -> str:
    cseq = sseq if cseq is None else cseq
    return f"$JS.ACK.PRESENCE.{consumer}.1.{sseq}.{cseq}.{int(time.time() * 1e9)}.{pending}"


def online(agent: str, reply: str) -> SimpleNamespace:
    return SimpleNamespace(subject=f"presence.dion.{agent}",
                           data=b'{"v":1,"status":"online"}', reply=reply)


def record(r: PersonReader, sseq: int, data: bytes | None = None) -> SimpleNamespace:
    body = data if data is not None else json.dumps(
        {"v": 1, "name": "person-ann~k", "anchor": "ann~k",
         "iat": int(time.time()), "exp": int(time.time()) + 900}).encode()
    return SimpleNamespace(subject=r.record_subject, data=body,
                           reply=ack("svc-own-name", sseq))


async def test_the_reader_subscribes_by_the_login_and_learns_its_name() -> None:
    """Step 1: the login's own key and the operator's access token; the
    login's subjects by its whole key, never a name the console made up;
    the name, anchor and credential end come from the login's own record,
    delivered with the presence lines. Until it comes the reader waits."""
    dialer = Dialer()
    r, view = reader_with(dialer, renew=None)
    r.start()
    try:
        await until(lambda: r.state.startswith("waiting: for the login"))
        assert dialer.tokens == ["first-access"]
        assert dialer.keys[0].startswith("U") and dialer.keys[0] == r.public_key
        login = r.public_key.lower()
        assert len(login) == 56
        assert set(dialer.conns[0].subs) == {
            f"deliver.person.{login}.presence", f"deliver.person.{login}.stats",
            f"deliver.person.{login}.goals",  # #326: the goals consumer's, by the login alone too
            f"deliver.person.{login}.askcards",  # #667: the ask cards consumer's
            f"deliver.person.{login}.notices"}
        assert r.record_subject == f"presence.person.{login}.v1"
        assert r.name is None and view.bus()["name"] is None
        cb = dialer.conns[0].subs[r.deliver_presence]
        # an unreadable record changes nothing; one without JetStream's reply is dropped
        await cb(record(r, 1, b'{"v": 2, "name": "x", "anchor": "y", "exp": 1}'))
        await cb(SimpleNamespace(subject=r.record_subject, reply=None,
                                 data=record(r, 9).data))
        assert r.name is None
        good = record(r, 2)
        await cb(good)
        assert (r.name, r.anchor) == ("person-ann~k", "ann~k")
        assert r.credential_exp == json.loads(good.data)["exp"]
        assert r.state == "reading"
        # #326: a goal record on the goals subject reaches the session's book; another
        # consumer's delivery there is dropped (the first consumer seen is pinned)
        goals_cb = dialer.conns[0].subs[r.deliver_goals]
        body = json.dumps({"v": 1, "home": "dev", "by": "agent-a", "at": "2026-11-28T23:00:00Z",
                           "goals": [{"id": "g", "title": "A goal", "state": "active"}]}).encode()
        gack = f"$JS.ACK.GOALS.{{}}.1.1.1.{int(time.time() * 1e9)}.0"
        await goals_cb(SimpleNamespace(subject="goals.dev.v1", data=body, reply=gack.format("own_goals")))
        await goals_cb(SimpleNamespace(subject="goals.ops.v1", data=body.replace(b'"dev"', b'"ops"'),
                                       reply=gack.format("other")))
        assert view.goal_book.homes() == ["dev"]
        assert view.bus() == {"state": "reading", "name": "person-ann~k",
                              "anchor": "ann~k", "until": r.credential_exp}
        assert view.fleet.cards() == []      # the record is no agent

        wake = asyncio.Event()
        view.wakes.add(wake)
        # a delivery without JetStream metadata is dropped
        await cb(SimpleNamespace(subject="presence.dion.agent-a",
                                 data=b'{"v":1,"status":"online"}', reply=None))
        assert view.fleet.cards() == [] and not wake.is_set()
        await cb(online("agent-a", ack("svc-own-name", 3)))
        assert [c["name"] for c in view.fleet.cards()] == ["agent-a"]
        assert view.fleet.synced and wake.is_set()
        st = dialer.conns[0].subs[r.deliver_stats]
        line = SimpleNamespace(subject="stats.agent-a", data=b"{}",
                               reply=ack("svc-stats", 1).replace("PRESENCE", "STATS"))
        await st(line)
        await st(line)                           # the overlap's repeat counts once
        await st(SimpleNamespace(subject="stats.agent-a", data=b"{}", reply=None))
        await st(SimpleNamespace(subject="stats.agent-a", data=b"{}",
                                 reply=ack("other", 2).replace("PRESENCE", "STATS")))
        assert view.stats_lines == 1             # no reply, another consumer: dropped
        assert fields(view.stats.reports()[1])["lines"] == 1   # "{}": a line, all fields absent
        # a line within the rules reaches the session's reports (RT-6.43 steps 7 and 8)
        await st(SimpleNamespace(subject=f"stats.{A}", data=stats.nats_body(LINE),
                                 reply=ack("svc-stats", 7).replace("PRESENCE", "STATS")))
        assert view.stats_lines == 2
        assert fields(view.stats.reports()[1])["lines"] == 2
        # the asks compare the anchor of the login's own record (RT-6.43 step 6)
        with mock.patch.object(view.fleet, "asks", return_value=[]) as asks:
            assert view.asks() == []
        asks.assert_called_once_with("ann~k")
        # another consumer's presence is dropped too: the first name is pinned
        await cb(online("agent-b", ack("another-consumer", 4)))
        assert [c["name"] for c in view.fleet.cards()] == ["agent-a"]
    finally:
        await r.aclose()
    assert not r.holds_secrets            # key wiped, tokens dropped
    assert dialer.conns[0].is_closed


async def test_seen_publishes_only_the_own_confirmation_subject() -> None:
    """RT-6.34: the owner's "Seen" is the reader's one publish, on
    notice.confirm.<anchor>.<login> with the anchor of the login's own record; nothing
    before that record, nothing for a key that is no open notice of that anchor."""
    from console_server import notices
    dialer = Dialer()
    r, view = reader_with(dialer, renew=None)
    r.start()
    try:
        await until(lambda: r.state.startswith("waiting: for the login"))
        conn = dialer.conns[0]
        key = "k3x9q2m4n5p6r7s8"
        assert not await r.confirm(key)           # no own record yet: no anchor
        await conn.subs[r.deliver_presence](record(r, 1))
        nt = conn.subs[r.deliver_notices]
        now = int(time.time())
        body = json.dumps({"v": 1, "key": key, "kind": "session", "verdict": "copied",
                           "iat": now, "exp": now + 86400, "state": "open"}).encode()
        owner = notices.anchor_key("ann~k")
        await nt(SimpleNamespace(subject=f"$KV.{notices.BUCKET}.{owner}.{key}", data=body, headers=None,
                                 reply=ack("svc-notices", 1).replace("PRESENCE", notices.STREAM)))
        assert [n["id"] for n in view.notices()] == [key]
        assert await view.confirm_notice("zzzzzzzzzzzzzzzz", wait=0.01) == "unknown"
        assert conn.published == []
        assert await view.confirm_notice(key, wait=0.01) == "sent"
        assert conn.published == [(f"notice.confirm.ann~k.{r.login}", json.dumps({"v": 1, "key": key}).encode())]
    finally:
        await r.aclose()


async def test_an_answer_publishes_only_on_the_own_anchors_ans_subject() -> None:
    """RT-6.43 step 14: the answer goes out on <bus>.ans.<the ask's home>.<the anchor of the
    login's own record>, the body the asking MCP server decodes; nothing before that record
    and nothing for the anchor "-"."""
    from choirbus.natsbus import decode_console_answer
    from console_server import answers
    dialer = Dialer()
    r, _view = reader_with(dialer, renew=None)
    req = answers.decode_request(json.dumps({"ask": "n1:dev:7", "choice": "no",
                                             "card": "c" * 64}).encode())
    r.start()
    try:
        await until(lambda: r.state.startswith("waiting: for the login"))
        conn = dialer.conns[0]
        assert await r.answer(req, "Ann") == "unavailable"   # no own record yet: no anchor
        await conn.subs[r.deliver_presence](record(r, 1))
        assert await r.answer(req, "Ann") == "sent"
        (subject, body), = conn.published
        assert subject == "bus.ans.dev.ann~k"
        assert decode_console_answer(body) == decode_console_answer(answers.body(req, "Ann"))
        r.anchor = "-"
        assert await r.answer(req, "Ann") == "unavailable" and len(conn.published) == 1
    finally:
        await r.aclose()


async def test_no_record_in_time_is_shown() -> None:
    dialer = Dialer()
    r, view = reader_with(dialer, renew=None)
    with mock.patch.object(nats_read, "RECORD_WAIT_SEC", 0.05):
        r.start()
        try:
            await until(lambda: r.state.startswith("waiting: no record"))
            assert view.bus()["state"].startswith("waiting: no record")
            await dialer.conns[0].subs[r.deliver_presence](record(r, 1))
            assert r.state == "reading"
        finally:
            await r.aclose()


async def test_two_logins_of_one_person_have_their_own_keys() -> None:
    dialer = Dialer()
    a, _ = reader_with(dialer, renew=None)
    b, _ = reader_with(dialer, renew=None)
    assert a.public_key != b.public_key and a.login != b.login
    assert a.deliver_presence != b.deliver_presence


async def test_the_renewal_takes_a_fresh_token_and_the_same_key() -> None:
    """Step 4: every renewal refreshes the access token and connects again
    with the same key; the new connection subscribes before the old one
    closes."""
    dialer = Dialer()
    refreshes: list[str] = []

    async def renew(refresh: str) -> auth.Tokens:
        refreshes.append(refresh)
        n = len(refreshes)
        return auth.Tokens(f"access-{n}", f"refresh-{n}")
    r, _view = reader_with(dialer, renew, renew_sec=0.05)
    r.start()
    try:
        await until(lambda: r.connects >= 3)
    finally:
        await r.aclose()
    assert dialer.tokens[:3] == ["first-access", "access-1", "access-2"]
    assert refreshes[:2] == ["first-refresh", "refresh-1"]   # a rotated one is used
    assert len(set(dialer.keys)) == 1                         # the same key
    assert dialer.conns[0].is_closed and dialer.conns[1].is_closed


async def test_a_renewals_overlap_drops_repeats_not_a_new_consumer() -> None:
    """Both connections may deliver one message during a renewal: the
    second copy is dropped, so no repeat reads as a consumer made anew
    (which would forget the crown claims); a consumer really made anew
    (its sequence from 1 over other stream sequences) still is one."""
    dialer = Dialer()
    r, view = reader_with(dialer, renew=None)
    r.start()
    try:
        await until(lambda: r.state.startswith("waiting"))
        cb = dialer.conns[0].subs[r.deliver_presence]
        consumer = "svc-own-name"
        crown = SimpleNamespace(subject="presence.crown.dev.agent-a", data=b'{"v": 1}',
                                reply=ack(consumer, 2, 2))
        await cb(online("agent-a", ack(consumer, 1, 1)))
        await cb(crown)
        assert view.fleet.holder_of("dev") == "agent-a"
        await cb(crown)                                 # the overlap's repeat
        await cb(online("agent-a", ack(consumer, 1, 1)))
        assert view.fleet.holder_of("dev") == "agent-a"
        assert view.fleet.synced
        # a consumer made anew: sequence 1 again, a later stream sequence
        await cb(online("agent-a", ack(consumer, 9, 1)))
        assert view.fleet.holder_of("dev") is None      # claims forgotten, replay comes
    finally:
        await r.aclose()


async def test_a_refused_renewal_ends_the_session() -> None:
    """The realm refuses the refresh (the session ended) or the refreshed
    token has no operators' group: the reader closes, drops key and
    tokens, and ends its session."""
    dialer = Dialer()
    ended: list[bool] = []

    async def renew(refresh: str) -> auth.Tokens:
        raise auth.Refused("not a member of the operators group")
    r, _view = reader_with(dialer, renew, renew_sec=0.05,
                           on_end=lambda: ended.append(True))
    r.start()
    await until(lambda: ended == [True])
    await until(lambda: not r.running)
    assert r.state.startswith("ended") and not r.holds_secrets
    assert dialer.conns[0].is_closed


async def test_a_refused_connect_is_retried_until_the_credential_ends() -> None:
    """NATS answers "authorization violation" alike for a refusal and for a
    login service that is down or slow: the reader retries with fresh
    tokens until the current credential's end, then the reading ends, key
    and tokens wiped, the reason the state the browser sees; the session
    stays so it can be shown."""
    dialer = Dialer(*["authz"] * 50)
    calls: list[str] = []
    ended: list[bool] = []

    async def renew(refresh: str) -> auth.Tokens:
        calls.append(refresh)
        return auth.Tokens("x", "y")
    r, view = reader_with(dialer, renew, on_end=lambda: ended.append(True))
    with mock.patch.object(nats_read, "CREDENTIAL_SEC", 0.3), \
            mock.patch.object(nats_read, "BACKOFF_MAX_SEC", 0.05):
        r.start()
        await until(lambda: r.state.startswith("waiting: the bus refused"))
        await until(lambda: not r.running)
    assert r.state.startswith("refused:") and "too many logins" in r.state
    assert view.bus()["state"] == r.state
    assert not r.holds_secrets
    assert len(dialer.tokens) >= 2 and calls and ended == []


async def test_an_outage_at_renewal_recovers() -> None:
    """The login service is down at a renewal (NATS: authorization
    violation): the reading waits and comes back once the service is."""
    dialer = Dialer("ok", "authz", "authz", "ok")

    async def renew(refresh: str) -> auth.Tokens:
        return auth.Tokens("fresh", refresh)
    r, _view = reader_with(dialer, renew, renew_sec=0.05)
    with mock.patch.object(nats_read, "BACKOFF_MAX_SEC", 0.05):
        r.start()
        try:
            await until(lambda: r.connects >= 2, timeout=8.0)
            assert r.running and r.holds_secrets
        finally:
            await r.aclose()
    assert len(dialer.tokens) >= 4


def test_the_own_record_is_decoded_strictly() -> None:
    now = 1_800_000_000
    good = {"v": 1, "name": "person-ann", "anchor": "ann", "iat": now, "exp": now + 900}
    assert nats_read.decode_record(json.dumps(good).encode(), now=now) == (
        "person-ann", "ann", now + 900, None)
    # answer_until (#628): 0 none, else within iat and exp; absent from an older service
    capped = {**good, "exp": now + 600, "answer_until": now + 600}
    assert nats_read.decode_record(json.dumps(capped).encode(), now=now) == (
        "person-ann", "ann", now + 600, now + 600)
    assert nats_read.decode_record(json.dumps({**good, "answer_until": 0}).encode(),
                                   now=now).answer_until == 0  # type: ignore[union-attr]
    for bad in ({**good, "v": True}, {**good, "v": 1.0}, {**good, "iat": float(now)},
                {k: v for k, v in good.items() if k != "iat"}, {**good, "extra": 1},
                {**good, "iat": now + 120}, {**good, "exp": now - 1},
                {**good, "exp": now + 1201}, {**good, "name": 5},
                {**good, "anchor": "a.b"}, {**good, "answer_until": None},
                {**good, "answer_until": True}, {**good, "answer_until": float(now + 60)},
                {**good, "answer_until": now}, {**good, "answer_until": now + 901},
                {**good, "answer_until": -1}, {**good, "answer_until": 0, "extra": 1}):
        assert nats_read.decode_record(json.dumps(bad).encode(), now=now) is None, bad


def issue(auth_time: int, now: float) -> tuple[int, int]:
    """The login service's issue (callout.answerRight, #628), for one answerable home: exp
    and answer_until of the credential a token of that login gets at `now`."""
    if -60 <= now - auth_time < 600:
        return auth_time + 600, auth_time + 600
    return int(now) + 900, 0


def test_a_capped_credential_is_renewed_at_its_end_not_in_a_loop() -> None:
    """#628: a credential from a fresh login ends with the login's window (600 s after
    auth_time). Renewing it 5 minutes before its end would get the same end again, every
    minute until the window closes. It is renewed at its end instead, once, and the
    credential after it (no answer right, 15 minutes) by the usual rhythm."""
    dialer = Dialer()
    r, _view = reader_with(dialer, renew=None, renew_sec=600.0)
    login = 1_800_000_000
    now, connects = float(login), []
    while now < login + 1800:
        connects.append(now - login)
        r.credential_exp, r.answer_until = issue(login, now)
        now += min(r.renew_sec, r._renew_after(now))
    assert connects == [0, 600, 1200]
    # a reconnect inside the window (the connection was lost) waits for that end too,
    # never sooner than a minute
    r.credential_exp, r.answer_until = issue(login, login + 580)
    assert r._renew_after(login + 580) == 60.0
    r.credential_exp, r.answer_until = issue(login, login + 200)
    assert r._renew_after(login + 200) == 400.0
    # no word from the record: every renew_sec; a credential without the right as before
    r.credential_exp, r.answer_until = None, None
    assert r._renew_after(login) == 600.0
    r.credential_exp, r.answer_until = login + 900, None
    assert r._renew_after(login) == 600.0


async def test_the_renewal_waits_for_the_capped_end() -> None:
    """#628, through the reader's loop: the record of a capped credential moves the
    renewal to its end (here 2 s on); the renewed one, without the right, renews no sooner
    than its own rhythm."""
    dialer = Dialer()
    tokens = 0

    async def renew(refresh: str) -> auth.Tokens:
        nonlocal tokens
        tokens += 1
        return auth.Tokens(f"access-{tokens}", f"refresh-{tokens}")
    r, _view = reader_with(dialer, renew, renew_sec=60.0)
    floor = mock.patch.object(nats_read, "RENEW_MIN_SEC", 0.05)   # the minute, shortened
    floor.start()
    r.start()
    try:
        await until(lambda: len(dialer.conns) == 1)
        now = int(time.time())
        end = now + 2
        await dialer.conns[0].subs[r.deliver_presence](record(r, 1, json.dumps(
            {"v": 1, "name": "person-ann~k", "anchor": "ann~k", "iat": now, "exp": end,
             "answer_until": end}).encode()))
        assert r.answer_until == end and r.view.answer_right()
        await until(lambda: len(dialer.conns) == 2, timeout=5.0)
        assert time.time() >= end - 0.05
        await dialer.conns[1].subs[r.deliver_presence](record(r, 2))
        await asyncio.sleep(0.5)
        assert len(dialer.conns) == 2 and r.answer_until is None
    finally:
        floor.stop()
        await r.aclose()


async def test_two_answers_at_once_never_take_each_others_refusal() -> None:
    """#628, the Opus review: one answer at a time per login, from its publish through its
    flushes to reading the refusals, so an answer whose refusal names no subject (503) does
    not turn another answer, sent at the same moment, into a 503 too."""
    from console_server import answers
    dialer = Dialer()
    r, _view = reader_with(dialer, renew=None)

    def req(home: str) -> answers.Request:
        return answers.decode_request(json.dumps({"ask": f"n1:{home}:7", "choice": "go",
                                                  "card": "c" * 64}).encode())
    r.start()
    try:
        await until(lambda: len(dialer.conns) == 1)
        conn = dialer.conns[0]
        await conn.subs[r.deliver_presence](record(r, 1))
        conn.unreadable = {"bus.ans.ops.ann~k"}
        conn.events.clear()
        got = await asyncio.gather(r.answer(req("ops"), "Ann"), r.answer(req("dev"), "Ann"))
        assert got == ["unavailable", "sent"]
        first = conn.events.index("publish bus.ans.dev.ann~k")
        assert conn.events[:first] == ["publish bus.ans.ops.ann~k", "flush", "flush"]
        assert conn.events[first:] == ["publish bus.ans.dev.ann~k", "flush", "flush"]
    finally:
        await r.aclose()


async def test_an_answer_still_pending_is_flushed_out_or_unavailable() -> None:
    """#628, the Opus review: under backpressure the answer may still sit in nats-py's
    buffer after a flush; the reader flushes until it is out (at most ANSWER_FLUSHES
    times) and once more, and calls it `unavailable` when it never left."""
    from console_server import answers
    dialer = Dialer()
    r, _view = reader_with(dialer, renew=None)
    req = answers.decode_request(json.dumps({"ask": "n1:dev:7", "choice": "go",
                                             "card": "c" * 64}).encode())
    r.start()
    try:
        await until(lambda: len(dialer.conns) == 1)
        conn = dialer.conns[0]
        await conn.subs[r.deliver_presence](record(r, 1))
        flushes = 0
        plain = conn.flush

        async def slow(*a: Any, **k: Any) -> None:
            nonlocal flushes
            flushes += 1
            conn.pending_data_size = 0 if flushes >= 3 else 10
            await plain()
        conn.flush = slow  # type: ignore[method-assign]
        conn.pending_data_size = 10
        assert await r.answer(req, "Ann") == "sent" and flushes == 4
        conn.pending_data_size, flushes = 10, -100   # never drains
        assert await r.answer(req, "Ann") == "unavailable"
        assert flushes == -100 + nats_read.ANSWER_FLUSHES + 1
    finally:
        await r.aclose()


async def test_a_refused_connect_at_the_capped_end_recovers() -> None:
    """#628, the Fable review: a capped credential renews at its exp, so a connect NATS
    refuses there (the login service restarting at that moment) must not end the reading
    because that exp has passed: it is retried for RENEW_BEFORE_SEC past it, as an ordinary
    credential is retried for that long before its own. Then a credential that arrives
    already expired (issued in the window's last second, the NATS clock a little ahead):
    its record is dropped, the server closes it at once, and the reader connects again."""
    dialer = Dialer("ok", "authz", "ok", "ok")
    tokens = 0

    async def renew(refresh: str) -> auth.Tokens:
        nonlocal tokens
        tokens += 1
        return auth.Tokens(f"access-{tokens}", f"refresh-{tokens}")
    r, _view = reader_with(dialer, renew, renew_sec=60.0)
    with mock.patch.object(nats_read, "RENEW_MIN_SEC", 0.05):
        r.start()
        try:
            await until(lambda: len(dialer.conns) == 1)
            now = int(time.time())
            end = now + 1
            await dialer.conns[0].subs[r.deliver_presence](record(r, 1, json.dumps(
                {"v": 1, "name": "person-ann~k", "anchor": "ann~k", "iat": now, "exp": end,
                 "answer_until": end}).encode()))
            assert r._capped() and r._retry_until() == end + nats_read.RENEW_BEFORE_SEC
            await until(lambda: len(dialer.conns) == 2, timeout=6.0)   # after one refusal
            assert len(dialer.tokens) == 3 and r.running and r.holds_secrets
            # the next credential arrives expired: its record is dropped, the server closes it
            stale = int(time.time()) - 1
            await dialer.conns[1].subs[r.deliver_presence](record(r, 2, json.dumps(
                {"v": 1, "name": "person-ann~k", "anchor": "ann~k", "iat": stale - 5,
                 "exp": stale, "answer_until": stale}).encode()))
            assert r.credential_exp == end            # dropped, the last good record stays
            await dialer.conns[1].close()
            await until(lambda: len(dialer.conns) == 3, timeout=6.0)
            assert r.running and r.holds_secrets and not r.state.startswith("refused")
        finally:
            await r.aclose()
    # without a record or capped one: the bound is as before
    r2, _ = reader_with(Dialer(), renew=None)
    assert r2._retry_until() == r2._started + nats_read.CREDENTIAL_SEC
    r2.credential_exp, r2.answer_until = 1_800_000_900, 0
    assert r2._retry_until() == 1_800_000_900


async def test_a_publish_nats_refuses_is_refused_not_sent() -> None:
    """#628: NATS refuses an answer whose home the credential has no right in (a stale
    login): its -ERR comes before the flush's answer, so the reader says `refused`, never
    `sent`. Another subject's refusal in between is not this answer's; one whose subject
    cannot be read is `unavailable`, never `sent`."""
    from console_server import answers
    dialer = Dialer()
    r, _view = reader_with(dialer, renew=None)
    req = answers.decode_request(json.dumps({"ask": "n1:dev:7", "choice": "go",
                                             "card": "c" * 64}).encode())
    r.start()
    try:
        await until(lambda: len(dialer.conns) == 1)
        conn = dialer.conns[0]
        await conn.subs[r.deliver_presence](record(r, 1))
        conn.deny = {"bus.ans.dev.ann~k"}
        assert await r.answer(req, "Ann") == "refused" and conn.published == []
        conn.deny = set()
        assert await r.answer(req, "Ann") == "sent"
        r._note_error('nats: permissions violation for publish to "notice.confirm.x.y"')
        assert await r.answer(req, "Ann") == "sent"   # an older refusal, another subject

        async def unreadable(subject: str, payload: bytes = b"", *a: Any, **k: Any) -> None:
            r._note_error("nats: permissions violation for publish")
        conn.publish = unreadable  # type: ignore[method-assign]
        assert await r.answer(req, "Ann") == "unavailable"
    finally:
        await r.aclose()


async def test_a_passing_failure_waits_and_retries() -> None:
    """NATS unreachable, or Keycloak failing for a while: the reader waits,
    says so, and tries again with a fresh token."""
    dialer = Dialer("down")
    calls: list[int] = []

    async def renew(refresh: str) -> auth.Tokens:
        calls.append(1)
        if len(calls) == 1:
            raise OSError("realm down")
        return auth.Tokens(f"access-{len(calls)}", refresh)
    r, _view = reader_with(dialer, renew)
    with mock.patch.object(nats_read, "BACKOFF_MAX_SEC", 0.05):
        r.start()
        try:
            await until(lambda: r.state.startswith("waiting"))
            await until(lambda: r.connects >= 1, timeout=8.0)
        finally:
            await r.aclose()
    assert dialer.tokens[0] == "first-access" and "first-access" not in dialer.tokens[1:]


async def test_a_cancel_during_the_close_still_wipes() -> None:
    """Logout while the connection's close hangs: key and tokens are gone
    anyway, the wipe never waits for the close."""
    dialer = Dialer()
    r, _view = reader_with(dialer, renew=None)
    r.start()
    await until(lambda: r.connects == 1)
    dialer.conns[0].close_gate = asyncio.Event()      # the close never ends
    r.stop()
    assert not r.holds_secrets                        # at once, before any await
    await asyncio.sleep(0.05)
    assert r._task is not None
    r._task.cancel()                                  # a second cancel, mid-close
    await until(lambda: not r.running)
    assert not r.holds_secrets


async def test_the_session_end_ends_the_reader() -> None:
    dialer = Dialer()
    ended: list[bool] = []
    r, _view = reader_with(dialer, renew=None, until_wall=time.time() + 0.2,
                           on_end=lambda: ended.append(True))
    r.start()
    await until(lambda: ended == [True])
    assert not r.holds_secrets


# --- the app: a reader per login, logout, refusal → /login, no static reader ---------

VERIFIED = auth.Operator(operator=True, username="dion", display="D", groups=("operators",),
                         sub="sub-dion")


async def logged_in(c: Console, dialer: Dialer, cookie: str | None = None,
                    send_record: bool = True) -> str:
    async def fake_exchange(*a: Any, **k: Any) -> auth.Tokens:
        return auth.Tokens("login-access", "login-refresh")

    async def fake_verify(*a: Any, **k: Any) -> auth.Operator:
        return VERIFIED
    status, headers, _b = await get(c, "/login")
    from urllib.parse import parse_qs, urlsplit
    state = parse_qs(urlsplit(headers["location"]).query)["state"][0]
    flow = next(v for v in headers["__set-cookie__"]
                if v.startswith("choirbus_flow_")).split(";")[0]
    with mock.patch.object(auth, "exchange", fake_exchange), \
            mock.patch.object(auth, "verify", fake_verify), \
            mock.patch.object(PersonReader, "dial",
                              lambda self, *a: dialer(self, *a)):
        status, headers, _b = await get(c, f"/callback?code=x&state={state}",
                                        cookie=flow + (f"; {cookie}" if cookie else ""))
        assert status == 303
        new = next(v for v in headers["__set-cookie__"]
                   if v.startswith("choirbus_session=")).split(";")[0]
        view = c.sessions.view(new.split("=", 1)[1])
        await until(lambda: view.reader.connects >= 1)
        if send_record:
            conn = dialer.conns[-1]
            await conn.subs[view.reader.deliver_presence](record(view.reader, 1))
            assert view.reader.state == "reading"
    return new


@pytest.fixture
async def console():
    c = Console(SETTINGS)
    c.endpoints = auth.Endpoints(issuer=SETTINGS.issuer,
                                 authorization="http://127.0.0.1:8747/kc/auth",
                                 token="http://127.0.0.1:8747/kc/token",
                                 jwks="http://127.0.0.1:8747/kc/certs")

    async def discover(issuer: str) -> auth.Endpoints:
        return c.endpoints  # type: ignore[return-value]
    await c.start(discover=discover)
    try:
        yield c
    finally:
        await c.stop()


async def test_no_reader_before_a_login_and_one_per_login(console: Console) -> None:
    assert console.sessions.views() == []
    dialer = Dialer()
    cookie = await logged_in(console, dialer)
    assert dialer.tokens == ["login-access"]       # the operator's own token
    view = console.sessions.views()[0]
    assert view.reader is not None and view.reader.running
    # the fleet the session shows is its own reader's
    cb = dialer.conns[0].subs[view.reader.deliver_presence]
    await cb(online("agent-a", ack("svc-own-name", 2)))
    status, _h, body = await get(console, "/v1/groups?by=none&scope=everyone", cookie=cookie)
    assert status == 200 and "agent-a" in json.dumps(json.loads(body))
    assert console.fleet.cards() == []             # the stand-in stays empty
    status, _h, body = await get(console, "/v1/me", cookie=cookie)
    assert json.loads(body)["bus"]["state"] == "reading"
    # logout: the reader stops, key and tokens go
    status, _h, _b = await get(console, "/logout", cookie=cookie, method="POST")
    await until(lambda: not view.reader.running)
    assert not view.reader.holds_secrets and dialer.conns[0].is_closed
    assert console.sessions.views() == []


async def test_asks_and_stats_are_each_sessions_own(console: Console) -> None:
    """RT-6.43 steps 6 and 8: two logins with their own fleets and their own anchors see
    their own asks and reports by their cookie; "for me" follows each login's own record,
    n/a until it came."""
    from choirbus.natsbus import (
        OpenAsk, agent_name, encode_ask_record, encode_presence)
    from test_asks_stats import NKEY, mm
    now = int(time.time())
    agents = {"dion": agent_name("dion", NKEY), "carol~x": agent_name("carol", NKEY)}

    def attest(agent: str, anchor: str) -> bytes:
        owner = {"anchor": anchor.replace("~", "."), "name": anchor.split("~")[0]}
        return json.dumps({"v": 1, "agent": agent, "owner": owner,
                           "trusted": [], "cut": False, "iat": now, "exp": now + 900}).encode()

    def own(anchor: str) -> bytes:
        return json.dumps({"v": 1, "name": f"person-{anchor}", "anchor": anchor,
                           "iat": now, "exp": now + 900}).encode()

    dialer = Dialer()
    sessions = []
    for i, anchor in enumerate(agents, 1):
        cookie = await logged_in(console, dialer, send_record=False)
        view = console.sessions.view(cookie.split("=", 1)[1])
        assert view.reader is not None
        pres = dialer.conns[-1].subs[view.reader.deliver_presence]
        agent = agents[anchor]
        ask = encode_ask_record([OpenAsk(mm(i), "approval", anchor, f"ask {i}", now - 60)], now)
        for seq, (subject, data) in enumerate([
                (f"presence.{anchor}.{agent}", encode_presence("online", "", f"agent-{i}")),
                (f"presence.attest.{agent}.v1", attest(agent, anchor)),
                (f"presence.ask.home{i}.{agent}", ask)], 2):
            await pres(SimpleNamespace(subject=subject, data=data,
                                       reply=ack("svc-own-name", seq)))
        sessions.append((cookie, view, anchor))
    # only the first login reports a STATS line
    cookie1, view1, _a = sessions[0]
    body = stats.nats_body(LINE)
    assert body is not None
    stats_cb = dialer.conns[0].subs[view1.reader.deliver_stats]  # type: ignore[union-attr]
    await stats_cb(SimpleNamespace(subject=f"stats.{agents['dion']}", data=body,
                                   reply=ack("svc-stats", 1).replace("PRESENCE", "STATS")))

    async def asks(cookie: str) -> list[dict[str, Any]]:
        status, _h, b = await get(console, "/v1/asks", cookie=cookie)
        assert status == 200
        return json.loads(b)

    async def lines(cookie: str) -> Any:
        status, _h, b = await get(console, "/v1/stats", cookie=cookie)
        assert status == 200
        return fields(json.loads(b)[1])["lines"]

    for i, (cookie, _view, _anchor) in enumerate(sessions, 1):
        rows = await asks(cookie)
        assert [r["id"] for r in rows] == [mm(i)]          # its own fleet only
        assert rows[0]["for_me"] is None                   # n/a: no own record yet
    assert await lines(cookie1) == 1
    assert await lines(sessions[1][0]) is None             # no STATS line delivered there
    # each login's own record arrives: "for me" by its own anchor
    for seq, (cookie, view, anchor) in enumerate(sessions, 10):
        conn = dialer.conns[sessions.index((cookie, view, anchor))]
        await conn.subs[view.reader.deliver_presence](  # type: ignore[union-attr]
            SimpleNamespace(subject=view.reader.record_subject,  # type: ignore[union-attr]
                            data=own(anchor), reply=ack("svc-own-name", seq)))
        assert view.reader.anchor == anchor                # type: ignore[union-attr]
    for i, (cookie, _view, _anchor) in enumerate(sessions, 1):
        rows = await asks(cookie)
        assert [(r["id"], r["for_me"], r["may_answer"]) for r in rows] == [(mm(i), True, True)]


async def test_a_second_login_from_one_browser_ends_the_first(console: Console) -> None:
    dialer = Dialer()
    first = await logged_in(console, dialer)
    old = console.sessions.views()[0]
    second = await logged_in(console, dialer, cookie=first)
    await until(lambda: not old.reader.running)
    assert not old.reader.holds_secrets and dialer.conns[0].is_closed
    assert console.sessions.views() == [console.sessions.view(second.split("=", 1)[1])]
    status, _h, _b = await get(console, "/v1/me", cookie=first)
    assert status == 401


async def test_a_persons_fifth_session_closes_the_oldest(console: Console) -> None:
    """Below the login service's cap of 8 logins per person: the console
    keeps at most four sessions of one person and closes the oldest."""
    dialer = Dialer()
    cookies = [await logged_in(console, dialer) for _ in range(5)]
    assert len(console.sessions.views()) == 4
    status, _h, _b = await get(console, "/v1/me", cookie=cookies[0])
    assert status == 401
    for cookie in cookies[1:]:
        status, _h, _b = await get(console, "/v1/me", cookie=cookie)
        assert status == 200
    assert dialer.conns[0].is_closed


async def test_the_services_refusal_shows_after_the_credential(console: Console) -> None:
    """The login service keeps refusing a login (its cap, say): retried
    until the credential's end, then the session shows why and holds no
    secret."""
    dialer = Dialer(*["authz"] * 50)

    async def renew(sub: str, refresh: str, in_group: bool = True) -> auth.Tokens:
        return auth.Tokens("x", "y")
    console._renew = renew  # type: ignore[method-assign]

    async def fake_exchange(*a: Any, **k: Any) -> auth.Tokens:
        return auth.Tokens("login-access", "login-refresh")

    async def fake_verify(*a: Any, **k: Any) -> auth.Operator:
        return VERIFIED
    status, headers, _b = await get(console, "/login")
    from urllib.parse import parse_qs, urlsplit
    state = parse_qs(urlsplit(headers["location"]).query)["state"][0]
    flow = next(v for v in headers["__set-cookie__"]
                if v.startswith("choirbus_flow_")).split(";")[0]
    with mock.patch.object(auth, "exchange", fake_exchange), \
            mock.patch.object(auth, "verify", fake_verify), \
            mock.patch.object(PersonReader, "dial", lambda self, *a: dialer(self, *a)), \
            mock.patch.object(nats_read, "CREDENTIAL_SEC", 0.3), \
            mock.patch.object(nats_read, "BACKOFF_MAX_SEC", 0.05):
        status, headers, _b = await get(console, f"/callback?code=x&state={state}",
                                        cookie=flow)
        cookie = next(v for v in headers["__set-cookie__"]
                      if v.startswith("choirbus_session=")).split(";")[0]
        view = console.sessions.views()[0]
        await until(lambda: not view.reader.running)
    status, _h, body = await get(console, "/v1/me", cookie=cookie)
    assert status == 200
    assert json.loads(body)["bus"]["state"].startswith("refused:")
    assert not view.reader.holds_secrets


async def test_a_stale_code_says_the_login_expired(console: Console) -> None:
    async def stale(*a: Any, **k: Any) -> auth.Tokens:
        raise auth.Refused("token endpoint refused the code")
    status, headers, _b = await get(console, "/login")
    from urllib.parse import parse_qs, urlsplit
    state = parse_qs(urlsplit(headers["location"]).query)["state"][0]
    flow = next(v for v in headers["__set-cookie__"]
                if v.startswith("choirbus_flow_")).split(";")[0]
    with mock.patch.object(auth, "exchange", stale):
        status, _h, body = await get(console, f"/callback?code=x&state={state}",
                                     cookie=flow)
    # RT-6.43 step 1: a refused code is the error page, never a restart
    assert status == 400 and b"The login expired or was already used." in body
    assert b'<a href="/login">Sign in again</a>' in body and b"<script" not in body
    assert b"operators" not in body


async def test_a_refused_renewal_sends_the_browser_to_login(console: Console) -> None:
    dialer = Dialer()
    cookie = await logged_in(console, dialer)
    view = console.sessions.views()[0]

    async def refused(sub: str, refresh: str, in_group: bool = True) -> auth.Tokens:
        assert (sub, refresh) == ("sub-dion", "login-refresh")
        raise auth.Refused("token endpoint refused the refresh")
    console._renew = refused  # type: ignore[method-assign]
    await dialer.conns[0].close()       # the connection ends: a fresh token is asked
    await until(lambda: not view.reader.running)
    status, _h, _b = await get(console, "/v1/me", cookie=cookie)
    assert status == 401                # the app goes to /login
    assert not view.reader.holds_secrets


async def test_the_renewal_checks_the_group_and_the_sub_again(console: Console) -> None:
    """``Console._renew``: a refreshed token is verified as at the login —
    without the group it is a refusal, and so is another ``sub``, even under
    the same username."""
    async def fresh(*a: Any, **k: Any) -> auth.Tokens:
        return auth.Tokens("new-access", "new-refresh")

    async def no_group(*a: Any, **k: Any) -> auth.Operator:
        raise auth.Refused("not a member of the operators group")

    async def same_name_other_sub(*a: Any, **k: Any) -> auth.Operator:
        return auth.Operator(operator=True, username="dion", display="d", groups=("operators",),
                             sub="someone-else")
    with mock.patch.object(auth, "refresh", fresh), \
            mock.patch.object(auth, "verify", no_group):
        with pytest.raises(auth.Refused):
            await console._renew("sub-dion", "r")
    with mock.patch.object(auth, "refresh", fresh), \
            mock.patch.object(auth, "verify", same_name_other_sub):
        with pytest.raises(auth.Refused, match="another person"):
            await console._renew("sub-dion", "r")


async def test_stop_closes_every_login(console: Console) -> None:
    dialer = Dialer()
    await logged_in(console, dialer)
    view = console.sessions.views()[0]
    await console.stop()
    assert not view.reader.running and not view.reader.holds_secrets


# --- readiness: the settings and NATS reachable, no fleet before a login ------------

async def test_healthz_is_ready_when_nats_answers() -> None:
    async def nothing(reader: Any, writer: Any) -> None:
        writer.close()
    server = await asyncio.start_server(nothing, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    c = Console(config.Settings(public_url="http://127.0.0.1:8747", login_off=True, listen_port=0,
                                nats_url=f"nats://127.0.0.1:{port}"))
    await c.start()
    try:
        status, _h, body = await get(c, "/healthz")
        assert (status, body) == (200, b"ok\npin: no pin\nmarketplace: off")   # no login, no fleet: ready
        server.close()
        await server.wait_closed()
        c._reach = None                          # past the 5 s cache
        status, _h, _b = await get(c, "/healthz")
        assert status == 503
        status, _h, _b = await get(c, "/livez")
        assert status == 200                     # NATS down is no restart
    finally:
        await c.stop()
