"""The console's NATS side: one connection per logged-in operator (RT-6.43
steps 1 to 4, the console decision's addition of 2026-11-25 to ADR-015,
points 1 and 5 to 7). No static account any more. It reads, and writes two
things only: the owner's "Seen" on their own theft notice (RT-6.34), and the
person's answer to an agent's open ask (RT-6.43 step 14, #285).

At a login the server makes a key pair for that login, kept in memory
only, and connects with the operator's Keycloak access token, bare, as the
connect token; the key signs the server's nonce. The login service issues
the person's credential and makes the login's consumers. The console never
derives the person's name: it subscribes by the login alone —
``deliver.person.<login>.presence``, ``.stats`` and ``.notices``, ``<login>``
the login's whole public key in lower case — and learns its NATS name and
anchor from the login's own record, which the service writes at each issue on
``<presence>.person.<login>.v1`` (``{"v":1,"name","anchor","iat","exp",
"answer_until"}``) and only this login's presence consumer delivers, with the
rest. Its ``exp`` is that credential's end, ``answer_until`` the end of its
answer right (0: none; the login service grants it only within 10 minutes of a
Keycloak login and caps the credential there, #628). No inbox, no JetStream API; the two
publishes are ``notice.confirm.<anchor>.<login>`` (``confirm``) and
``<bus>.ans.<home>.<anchor>`` (``answer``), the only subjects the credential
allows, with the anchor from that own record.

Every ``RENEW_SEC`` (10 minutes), or 5 minutes before the credential's
``exp`` when that comes sooner, the reader refreshes the access token with
the refresh token of the operator's ordinary Keycloak session and connects
again with the same key: the consumers keep their position. A credential
capped at the login's window is renewed at its ``exp`` instead (``_renew_after``). The new
connection subscribes while the old one still stands, then the old one
closes; a delivery seen on both is dropped the second time, so no repeat
reads as a consumer made anew. A refresh the realm refuses, a refreshed
token without the operators' group or of another ``sub``, ends the
session. A connect the login service refuses (not an operator, unknown to
the directory, too many logins; NATS says the same when the service is
down) is retried with fresh tokens and backoff until the current
credential's ``exp``; then the reading ends, its key and tokens wiped,
its reason shown to the browser.

Connection rules as the mcp package's transport (``natsbus``): ``tls://``
anywhere, ``nats://`` only to a loopback host, TLS first on the connection.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import ssl
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any, NamedTuple, Protocol
from urllib.parse import urlsplit

import nkeys  # type: ignore[import-untyped]
from nats.aio.client import Client as NatsClient

import hmac

from choirbus import natsbus
from choirbus.natsbus import NO_OWNER, connect_reason, parse_ack

from . import answers, askcards, config, goals, groups, notices
from .auth import Refused, Tokens
from .fleet import ASK_EXPIRED_SEC, Fleet
from .stats_view import StatsBook


log = logging.getLogger("console.nats")

RENEW_SEC = 600.0          # the credential lives 15 minutes; renewed every 10
RENEW_BEFORE_SEC = 300.0   # ... or this long before its record's exp
RENEW_MIN_SEC = 60.0       # never sooner after a connect (a skewed clock must not hammer)
DENIALS_MAX = 64           # publish refusals NATS reported, kept to tell an answer's own
ANSWER_FLUSHES = 5         # flushes until an answer has left nats-py's pending buffer
BACKOFF_MAX_SEC = 60.0
CONNECT_TIMEOUT_SEC = 5.0
REACH_TIMEOUT_SEC = 3.0
PERSON = "person"          # deliver.person.<login>.… (the login service's contract)
RECORD_MAX = 4096
RECORD_WAIT_SEC = 30.0     # no own record this long after a connect: say so
CREDENTIAL_SEC = 900.0     # a person's credential, when no record told its exp
RECORD_LEEWAY_SEC = 60.0   # an own record's iat may lie this far ahead
RECORD_SPAN_MAX_SEC = 1200.0   # exp at most 20 minutes after iat
SEEN_MAX = 512             # deliveries remembered to drop a renewal's repeats
CONFIRM_WAIT_SEC = 5.0     # "Seen": how long the route waits for the confirmed record


# nats-py's text of the server's -ERR, lower-cased (#628)
_PUB_DENIED = re.compile(r'permissions violation for publish to "([^"]*)"')


class Ended(Exception):
    """The session's reading ends; its text is the state the browser sees."""


Renew = Callable[[str], Awaitable[Tokens]]   # the refresh token → fresh tokens


def tls_context(settings: config.Settings) -> ssl.SSLContext | None:
    """The verifying context for a tls:// URL; None for loopback nats://."""
    if settings.nats_url.startswith("nats://"):
        return None
    return ssl.create_default_context(cafile=settings.nats_ca_file or None)


async def reachable(settings: config.Settings,
                    timeout: float = REACH_TIMEOUT_SEC) -> bool:
    """Readiness: the NATS server answers on its port — for ``tls://`` a
    finished, verified TLS handshake (the server speaks TLS first), for
    loopback ``nats://`` a TCP connect. No credential is needed or sent."""
    parts = urlsplit(settings.nats_url)
    host, port = parts.hostname, parts.port or 4222
    if not host:
        return False
    ctx = tls_context(settings)
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port, ssl=ctx,
                                    server_hostname=host if ctx else None),
            timeout)
    except (OSError, asyncio.TimeoutError, ssl.SSLError):
        return False
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), 1.0)
    except (OSError, asyncio.TimeoutError, ssl.SSLError):
        pass
    return True


def login_of(public_key: str) -> str:
    """A login's token in subjects: its whole public key in lower case (56
    characters), as the login service's ``callout.loginOf``."""
    return public_key.lower()


def consumer_of(reply: str | None) -> str:
    """The consumer named in a JetStream delivery's reply subject, or ''."""
    t = (reply or "").split(".")
    if t[:2] != ["$JS", "ACK"] or len(t) not in (9, 11, 12):
        return ""
    return t[3 if len(t) == 9 else 5]


def _int(value: object) -> bool:
    return type(value) is int          # not a bool, not a float


class OwnRecord(NamedTuple):
    """The login's own record, decoded."""
    name: str
    anchor: str            # its subject form
    exp: int               # the credential's end (Unix seconds)
    answer_until: int | None   # the answer right's end; 0 none; None: the record names none


_RECORD_KEYS = frozenset({"v", "name", "anchor", "iat", "exp"})


def _names_ok(name: object, anchor: object) -> bool:
    return (isinstance(name, str) and isinstance(anchor, str)
            and 0 < len(name) <= 128 and 0 < len(anchor) <= 128
            and all(c.isprintable() and c not in ". *>" for c in name + anchor))


def _until_ok(doc: dict[str, Any], iat: int, exp: int) -> bool:
    """``answer_until`` (#628): absent (a login service before 0.111.0), 0 (no answer
    right), or an integer after ``iat`` and not after ``exp`` (the right ends with the
    credential at the latest)."""
    if "answer_until" not in doc:
        return True
    until = doc["answer_until"]
    return _int(until) and (until == 0 or iat < until <= exp)


def decode_record(data: bytes, now: float | None = None) -> OwnRecord | None:
    """The login's own record (``callout.PersonRecord``): name, anchor (its
    subject form), ``exp``, the credential's end, and ``answer_until``, the
    end of its answer right (RT-6.43 step 2, #628). Strict: exactly the five
    fields, or those and ``answer_until``, ``v`` the integer 1, ``iat`` not
    ahead (a minute's leeway), ``exp`` still ahead and at most 20 minutes
    after ``iat``, ``answer_until`` 0 or within ``iat`` and ``exp``;
    anything else is None and dropped."""
    if len(data) > RECORD_MAX:
        return None
    try:
        doc = json.loads(data)
    except ValueError:
        return None
    if not isinstance(doc, dict) or set(doc) - {"answer_until"} != _RECORD_KEYS:
        return None
    v, name, anchor = doc["v"], doc["name"], doc["anchor"]
    iat, exp, until = doc["iat"], doc["exp"], doc.get("answer_until")
    at = time.time() if now is None else now
    if not (_int(v) and v == 1 and _int(iat) and _int(exp) and _names_ok(name, anchor)
            and iat <= at + RECORD_LEEWAY_SEC and exp > at
            and iat < exp <= iat + RECORD_SPAN_MAX_SEC and _until_ok(doc, iat, exp)):
        return None
    return OwnRecord(name, anchor, exp, until)


class Dedupe:
    """One consumer's deliveries across a renewal's overlap: its name pinned
    at the first delivery (others are dropped), and a delivery already read
    on the other connection dropped the second time. A consumer made anew
    starts its sequence again over other stream sequences: no repeat."""

    def __init__(self) -> None:
        self.consumer = ""
        self._seen: deque[tuple[int, int]] = deque(maxlen=SEEN_MAX)
        self._seen_set: set[tuple[int, int]] = set()
        self._last_cseq = 0

    def take(self, reply: str | None) -> str:
        """The consumer's name for a delivery to read, '' to drop it."""
        consumer = consumer_of(reply)
        ack = parse_ack(reply)
        if not consumer or ack is None:
            return ""
        if not self.consumer:
            self.consumer = consumer
        elif consumer != self.consumer:
            return ""
        key = (ack.consumer_seq, ack.stream_seq)
        if ack.consumer_seq <= self._last_cseq and key in self._seen_set:
            return ""
        if len(self._seen) == self._seen.maxlen:
            self._seen_set.discard(self._seen[0])
        self._seen.append(key)
        self._seen_set.add(key)
        self._last_cseq = ack.consumer_seq
        return consumer


class View:
    """What one session shows: its own fleet, fed by its own reader (or by
    nobody, without NATS), and one wake per live fleet stream.

    ``count`` is #158's process-wide event counter (telemetry.Telemetry,
    a callable taking the event's name): called where a connect, a renewal
    or a refused record happens, never read out of the view, so no
    session's end drops a series."""

    def __init__(self, presence_subject: str, stats_subject: str = "stats",
                 count: "Callable[[str], None] | None" = None) -> None:
        self.count = count if count is not None else (lambda _name: None)
        self.fleet = Fleet(presence_subject=presence_subject,
                           count=lambda: self.count("fleet_record_refused"))
        self.stats = StatsBook(stats_subject=stats_subject,
                               count=lambda: self.count("stats_line_refused"))
        # the goal records of the homes in view (#326, RT-6.43 step 13)
        self.goal_book = goals.GoalBook()
        # the full ask cards of the asks in the records (#667 part 2, RT-6.43 steps 6 and 14)
        self.card_book = askcards.CardBook()
        self.fleet.card_lookup = self.card_book.card
        self.wakes: set[asyncio.Event] = set()
        self.reader: PersonReader | None = None
        # the session's tokens (auth.Keys): the reader's renewals and the calls to
        # the login service as the person (RT-6.50); dropped with the session
        self.keys: Any = None
        self.stats_lines = 0          # STATS deliveries read; the book keeps the valid ones

    def fire(self) -> None:
        for wake in list(self.wakes):
            wake.set()

    def close(self) -> None:
        """The session ended: the reader stops and drops key and tokens."""
        if self.reader is not None:
            self.reader.stop()
        if self.keys is not None:
            self.keys.drop()
            self.keys = None

    def anchor(self) -> str | None:
        """The operator's anchor from the login's own record (RT-6.43 step 2), the only
        source of it: never the login name and never a value the browser sends. None until
        that record arrived."""
        return self.reader.anchor if self.reader is not None else None

    def asks(self) -> list[dict[str, Any]]:
        """The open asks this session's consumers delivered (RT-6.43 step 6): "for me" and
        "may answer" compare the operator's anchor from the login's own record, never the
        login name; n/a until that record came."""
        return self.fleet.asks(self.anchor())

    def notices(self) -> list[dict[str, Any]]:
        """`/v1/notices`: the login service's theft notices about the operator's own anchor
        (RT-6.34, the ADR-015 addition), by the anchor of the login's own record; none before
        it came."""
        return self.fleet.notices(self.anchor())

    async def confirm_notice(self, key: str, wait: float | None = None) -> str:
        """The owner's "Seen" on one of their notices (RT-6.34): `unknown` when key is no
        open notice of the operator's own anchor (another login's included: nothing is
        sent), `unavailable` with no live connection, else the confirmation is published and
        `confirmed` once the record came back confirmed on this login's own consumer, or
        `sent` after `wait` seconds (CONFIRM_WAIT_SEC) without it (the login service
        answers nothing)."""
        wait = CONFIRM_WAIT_SEC if wait is None else wait
        anchor = self.anchor()
        if not self.fleet.notice_open(anchor, key):
            return "unknown"
        if self.reader is None or not await self.reader.confirm(key):
            return "unavailable"
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        wake = asyncio.Event()
        self.wakes.add(wake)
        try:
            while self.fleet.notice_open(anchor, key):
                left = deadline - loop.time()
                if left <= 0:
                    return "sent"
                wake.clear()
                try:
                    await asyncio.wait_for(wake.wait(), left)
                except asyncio.TimeoutError:
                    pass
            return "confirmed"
        finally:
            self.wakes.discard(wake)

    def answer_check(self, req: answers.Request
                     ) -> tuple[str, tuple[str, natsbus.OpenAsk] | None]:
        """Whether this login may answer `req` now (RT-6.43 step 14), from this session's own
        reading: ("ok", (the asking agent, its ask)), or a refusal: `unknown` (no open ask
        over NATS of an agent that names the operator's anchor as owner or trusted),
        `ambiguous` (another agent's record lists the same id), `expired` (24 h, by the
        stream's time), `cut` (the record does not carry the whole wording, and no full card of
        the ask was read, #667), `agent_gone`,
        `agent_release` (its release reads no console answer), `choice` (not one the ask
        offers) or `card` (the wording changed since the browser showed it)."""
        target = self.fleet.answer_target(self.anchor(), req.ask)
        if target is None:
            return "unknown", None
        agent, ask = target
        if self.fleet.holders(req.ask) != [agent]:
            return "ambiguous", None   # another record claims the same ask id
        if self.fleet.server_now - ask.asked >= ASK_EXPIRED_SEC:
            return "expired", None
        whole = self.fleet.full_card(agent, ask)
        if ask.cut and whole is None:
            return "cut", None
        if self.fleet.state_of(agent) == "offline":
            return "agent_gone", None
        if not answers.release_answers(self.fleet.release_of(agent)):
            return "agent_release", None
        shown = ask if whole is None else whole
        if req.choice not in answers.choices(shown.answers):
            return "choice", None
        want = natsbus.ask_card_sha256(ask) if whole is None else natsbus.ask_card_sha256_v2(whole)
        if not hmac.compare_digest(want, req.card):
            return "card", None
        return "ok", (agent, shown)   # the wording the person saw: `chosen` is told by its answers

    def answer_right(self, now: float | None = None) -> bool:
        """Whether this login's credential still carries its answer right (RT-6.43 step 2,
        #628): False from its own record's ``answer_until`` on (0: none at all). True with no
        reader or no word on it (no record yet, or one from a login service before
        0.111.0): the publish tells then."""
        r = self.reader
        until = None if r is None else r.answer_until
        return until is None or (time.time() if now is None else now) < until

    async def answer_ask(self, req: answers.Request, target: tuple[str, natsbus.OpenAsk],
                         name: str, wait: float | None = None) -> str:
        """Publish the operator's answer to the asking agent's ask `target` (checked by
        answer_check) and wait up to `wait` seconds (answers.CONFIRM_WAIT_SEC) for that
        agent's own record to show it: `confirmed` (answered, its `chosen` the answer this
        choice stands for), `sent` (no sign in time, or none possible: an ask without
        answers of its own, whose record names no `chosen`, so a 👎 would look the same; the
        agent's server decides whether it counts, never the console), `refused` (NATS refused
        the publish: this credential has no answer right in that home, #628) or `unavailable`
        (no live connection or no own record, or a refusal that cannot be told apart:
        nothing counts as sent)."""
        wait = answers.CONFIRM_WAIT_SEC if wait is None else wait
        agent, ask = target
        want = answers.chosen_text(ask.answers, req.choice)

        def shown() -> bool:
            now = self.fleet.open_ask(agent, req.ask)
            return now is not None and now.answered and now.chosen == want

        before = shown()
        if self.reader is None:
            return "unavailable"
        out = await self.reader.answer(req, name)
        if out != "sent":
            return out   # refused (403 login_stale) or unavailable: nothing reached the agent
        if before or not want:
            return "sent"   # shown already, or the record cannot tell this answer apart
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        wake = asyncio.Event()
        self.wakes.add(wake)
        try:
            while not shown():
                left = deadline - loop.time()
                if left <= 0:
                    return "sent"
                wake.clear()
                try:
                    await asyncio.wait_for(wake.wait(), left)
                except asyncio.TimeoutError:
                    pass
            return "confirmed"
        finally:
            self.wakes.discard(wake)

    def agent_stats(self) -> list[dict[str, Any]]:
        """`/v1/agent-stats`: the per-agent rows of this session's STATS lines, only of
        the agents whose attestation names the operator's anchor as owner or trusted
        (ADR-015 point 15, RT-6.43 step 8); none until the login's own record gave the
        anchor. The aggregate reports (`/v1/stats`) stay over every agent."""
        return self.stats.agent_rows(self.fleet.own_or_trusted(self.anchor()))

    def groups(self, by: str, scope: str) -> dict[str, Any]:
        """`/v1/groups` (#283): the agents list's groups and the panel's numbers, counted
        here from this session's fleet. The operator's own and trusted agents come from
        the anchor of the login's own record; without it nothing is "mine" and no number
        of a single agent is summed."""
        anchor = self.anchor()
        return groups.groups(self.fleet.cards(anchor), self.fleet.asks(anchor),
                             self.agent_stats(), by=by, scope=scope,
                             own=self.fleet.own(anchor),
                             own_or_trusted=self.fleet.own_or_trusted(anchor))

    def graph(self, scope: str) -> dict[str, Any]:
        """`/v1/graph` (#353): the graph beside the agents list, over the agents of the
        same scope as `/v1/groups` (groups.scope_agents) and only their people and
        channels; the operator's own node is marked from the login's own record."""
        anchor = self.anchor()
        allowed = groups.scope_agents(scope, self.fleet.own(anchor),
                                      self.fleet.own_or_trusted(anchor))
        return self.fleet.graph(anchor, allowed)

    def goals(self, by: str, scope: str) -> dict[str, Any]:
        """`/v1/goals` (#326, RT-6.43 step 13): the goal records of the homes this login may
        see — the channels its presence consumer delivers (Fleet.channels), the login
        service's rule for the person — over the homes of the agents list's scopes
        (groups.scope_agents): "mine" the homes of the operator's own agents, "trusting"
        those of the agents that name it, "everyone" every home in view."""
        anchor = self.anchor()
        own, trusted = self.fleet.own(anchor), self.fleet.own_or_trusted(anchor)
        scope_homes: dict[str, set[str] | None] = {}
        for s in groups.SCOPES:
            allowed = groups.scope_agents(s, own, trusted)
            scope_homes[s] = (None if allowed is None
                              else {h for a in allowed if (h := self.fleet.home_of(a))})
        owners = {}
        for agent in self.fleet.agents():
            token, owner = self.fleet.owner_of(agent)
            if token != NO_OWNER:
                owners[agent] = (token, owner)
        return goals.answer(self.goal_book, visible=set(self.fleet.channels()),
                            scope_homes=scope_homes, by=by, scope=scope, anchor=anchor,
                            owners=owners, name=self.fleet.shown_name, alias=self.fleet.alias_of,
                            now=self.fleet.server_now, reading=self.bus()["state"])

    def bus(self) -> dict[str, Any]:
        """What the browser sees of this session's reading (``/v1/me``)."""
        r = self.reader
        if r is None:
            return {"state": "off", "name": None, "anchor": None, "until": None}
        return {"state": r.state, "name": r.name, "anchor": r.anchor,
                "until": r.credential_exp}


class Conn(Protocol):
    """What the reader uses of a NATS client (a seam for the tests)."""
    @property
    def is_closed(self) -> bool: ...

    async def subscribe(self, subject: str, *args: Any, **kwargs: Any) -> Any: ...
    async def publish(self, subject: str, payload: bytes = b"", *args: Any, **kwargs: Any) -> None: ...
    async def flush(self, *args: Any, **kwargs: Any) -> None: ...
    async def close(self) -> None: ...

    @property
    def pending_data_size(self) -> int: ...


class PersonReader:
    """One operator's login on the bus: its key, its tokens, its
    connection, renewed every ``renew_sec`` until the session ends."""

    def __init__(self, settings: config.Settings, tokens: Tokens, renew: Renew,
                 view: View, until: float, on_end: Callable[[], None],
                 renew_sec: float = RENEW_SEC) -> None:
        self.settings = settings
        self.view = view
        self.until = until                      # the session's end, wall clock
        self.renew_sec = renew_sec
        self._renew = renew
        self._on_end = on_end
        self._tokens: Tokens | None = tokens
        self._key: Any = nkeys.from_seed(
            nkeys.encode_seed(os.urandom(32), nkeys.PREFIX_BYTE_USER))
        self.public_key: str = self._key.public_key.decode()
        self.login = login_of(self.public_key)
        base = f"deliver.{PERSON}.{self.login}"
        self.deliver_presence = f"{base}.presence"
        self.deliver_stats = f"{base}.stats"
        # #326: the login's goals consumer, once the login service makes one; the
        # person's subscribe right deliver.person.<login>.> covers it already
        self.deliver_goals = f"{base}.goals"
        # #667: the login's askcards consumer, once the login service makes one
        self.deliver_askcards = f"{base}.askcards"
        self.deliver_notices = f"{base}.notices"
        self.record_subject = f"{settings.presence_subject}.{PERSON}.{self.login}.v1"
        self.name: str | None = None            # from the login's own record
        self.anchor: str | None = None
        self.credential_exp: int | None = None  # the record's exp (Unix seconds)
        # the record's answer_until (#628): 0 no answer right, None the record names none
        self.answer_until: int | None = None
        self._record = asyncio.Event()
        self._issued = asyncio.Event()          # the current connection's own record came
        # publishes NATS refused, as (sequence, subject): an answer's own is told by them
        self._denials: deque[tuple[int, str]] = deque(maxlen=DENIALS_MAX)
        self._denial_seq = 0
        # one answer at a time: no other answer's refusal is read as this one's
        self._answering = asyncio.Lock()
        self.state = "connecting"
        self.connects = 0
        self._nc: Conn | None = None
        self._task: asyncio.Task[None] | None = None
        self._stopped = False
        self._presence = Dedupe()
        self._stats = Dedupe()
        self._goals = Dedupe()
        self._askcards = Dedupe()
        self._askcards_logged = False
        self._notices = Dedupe()
        self._started = time.time()

    # --- the seam: one connection with this login's key -------------------------

    async def dial(self, access: str, lost: Callable[[], Awaitable[None]]) -> Conn:
        key = self._key
        nc = NatsClient()
        # nats-py has no argument for the public key with a signature
        # callback; this is the attribute its own seed path sets (as natsbus)
        nc._public_nkey = self.public_key

        def sign(nonce: str) -> bytes:
            return base64.b64encode(key.sign(nonce.encode()))

        async def error(exc: Exception) -> None:
            self._note_error(str(exc))
            log.warning("console: NATS %s", connect_reason(exc))

        kw: dict[str, Any] = {}
        tls = tls_context(self.settings)
        if tls is not None:
            kw = {"tls": tls, "tls_handshake_first": True}
        try:
            await asyncio.wait_for(
                nc.connect([self.settings.nats_url], token=access,
                           signature_cb=sign, allow_reconnect=False,
                           connect_timeout=int(CONNECT_TIMEOUT_SEC),
                           error_cb=error, disconnected_cb=lost,
                           closed_cb=lost, **kw),
                CONNECT_TIMEOUT_SEC * 2)
        except BaseException:
            try:
                await asyncio.wait_for(asyncio.shield(nc.close()), 2)
            except Exception:  # noqa: BLE001 - a half-open client goes either way
                pass
            raise
        return nc

    # --- the lifecycle -----------------------------------------------------------

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="console-login")

    def stop(self) -> None:
        """Logout or the session's end: close and drop key and tokens."""
        self._stopped = True
        self._wipe()
        if self._task is not None and not self._task.done():
            self._task.cancel()

    async def aclose(self) -> None:
        self.stop()
        if self._task is not None:
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def holds_secrets(self) -> bool:
        return self._key is not None or self._tokens is not None

    def _wipe(self) -> None:
        self._tokens = None
        if self._key is not None:
            self._key.wipe()
            self._key = None

    async def _run(self) -> None:
        ended, ends_session = False, False
        try:
            await self._loop()
        except Ended as exc:
            ended = True
            self.state = str(exc)
            ends_session = self.state.startswith("ended")
            log.info("console: login %.10s… reading ends: %s", self.login, exc)
        finally:
            # the wipe first: a cancel during the close cannot skip it
            self._wipe()
            if not ended:
                self.state = "ended"
            nc, self._nc = self._nc, None
            try:
                if nc is not None and not nc.is_closed:
                    await asyncio.wait_for(asyncio.shield(nc.close()), 2)
            except BaseException:  # noqa: BLE001 - closing is best effort
                pass
            finally:
                if ends_session and not self._stopped:
                    self._on_end()

    async def _loop(self) -> None:
        assert self._tokens is not None
        access: str | None = self._tokens.access   # the login's own, fresh
        backoff = 1.0
        while True:
            if time.time() >= self.until:
                raise Ended("ended: the console session ran out")
            if access is None:
                # every connect after the first takes a fresh access token
                access = await self._fresh(backoff)
                if access is None:
                    backoff = min(backoff * 2, BACKOFF_MAX_SEC)
                    continue
            closed: asyncio.Future[None] = asyncio.get_running_loop().create_future()

            async def lost(closed: "asyncio.Future[None]" = closed) -> None:
                if not closed.done():
                    closed.set_result(None)

            self._issued.clear()
            dialed = time.time()
            try:
                nc = await self.dial(access, lost)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                access = None
                if "authorization" in str(exc).lower():
                    # NATS says the same for a refusal (no operator, no
                    # anchor, too many logins) and for a login service that
                    # is down or slow: retried until _retry_until, then the
                    # reading ends and its secrets go
                    if time.time() >= self._retry_until():
                        raise Ended("refused: the bus refused this login (not an"
                                    " operator, unknown to the directory, too"
                                    " many logins, or the login service is"
                                    " down); log out and in again") from None
                    self.state = "waiting: the bus refused the connect; retrying"
                else:
                    self.state = "waiting: the bus is unreachable"
                log.warning("console: login %.10s… cannot connect (%s); retrying in %.0f s",
                            self.login, connect_reason(exc), backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX_SEC)
                continue
            access = None
            old, self._nc = self._nc, nc
            try:
                # overlap: the new subscriptions stand before the old
                # connection closes; repeats are dropped in _presence
                await self._subscribe(nc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.warning("console: login %.10s…: subscribe failed (%s)",
                            self.login, connect_reason(exc))
                self._nc = old
                await nc.close()
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX_SEC)
                continue
            if old is not None and not old.is_closed:
                await old.close()
            backoff = 1.0
            self.connects += 1
            self.view.count("bus_connect")
            if self._record.is_set():
                self.state = "reading"
            else:
                self.state = "waiting: for the login's own record"
            await self._hold(closed, dialed)

    async def _hold(self, closed: "asyncio.Future[None]", dialed: float) -> None:
        """Hold one connection until its renewal or its end. When it renews comes from
        this connection's own record (``_renew_after``), awaited up to RECORD_WAIT_SEC;
        without it, every ``renew_sec``."""
        wait = max(0.0, min(self.renew_sec, self.until - dialed))
        if not self._issued.is_set():
            issued: asyncio.Future[Any] = asyncio.ensure_future(self._issued.wait())
            either: set[asyncio.Future[Any]] = {issued, closed}
            try:
                await asyncio.wait(either, timeout=min(RECORD_WAIT_SEC, wait),
                                   return_when=asyncio.FIRST_COMPLETED)
            finally:
                issued.cancel()
            if not self._record.is_set() and not closed.done():
                self.state = ("waiting: no record from the login service"
                              f" after {RECORD_WAIT_SEC:.0f} s")
        if self._issued.is_set():
            wait = min(wait, self._renew_after(dialed))
        # from the connect, as _renew_after counts: a capped credential renews at its exp
        rest = max(0.0, wait - (time.time() - dialed))
        try:
            await asyncio.wait_for(asyncio.shield(closed), rest)
            self.state = "waiting: reconnecting"
            log.info("console: login %.10s…: connection ended; again", self.login)
        except asyncio.TimeoutError:
            pass   # the renewal: a fresh token, the same key

    def _capped(self) -> bool:
        """The last record's credential ends with its answer right (#628): capped at the
        end of the login's window."""
        exp, until = self.credential_exp, self.answer_until
        return exp is not None and bool(until) and exp <= (until or 0)

    def _retry_until(self) -> float:
        """Until when a connect NATS refuses is retried: the current credential's ``exp``,
        which an ordinary renewal comes RENEW_BEFORE_SEC ahead of; a capped credential
        renews at its ``exp`` (#628), so it gets that margin after it, as a login service
        restarted at that moment, or a credential issued in the window's last second and
        expired on arrival, must not end the reading; with no record, CREDENTIAL_SEC after
        the reader's start."""
        exp = self.credential_exp
        if exp is None:
            return self._started + CREDENTIAL_SEC
        return exp + RENEW_BEFORE_SEC if self._capped() else float(exp)

    def _renew_after(self, dialed: float) -> float:
        """Seconds after the connect at `dialed` until this credential's renewal, by its
        own record: RENEW_BEFORE_SEC before its ``exp``, never sooner than RENEW_MIN_SEC.
        A credential whose answer right ends with it (capped at the end of the login's
        window, #628) is renewed at its end, not before: a renewal inside the window
        gets the same end again, and every minute until then would be a loop; the one at
        its end gets a credential without the right, for the usual 15 minutes."""
        exp = self.credential_exp
        if exp is None:
            return self.renew_sec
        end = exp if self._capped() else exp - RENEW_BEFORE_SEC
        return max(RENEW_MIN_SEC, end - dialed)

    async def _fresh(self, backoff: float) -> str | None:
        """A fresh access token, or None after a passing failure (waited
        out). The realm's refusal and a missing group end the session."""
        assert self._tokens is not None
        try:
            self._tokens = await self._renew(self._tokens.refresh)
            self.view.count("credential_renewal")
            return self._tokens.access
        except asyncio.CancelledError:
            raise
        except Refused as exc:
            raise Ended(f"ended: the renewal was refused ({exc})") from None
        except Exception as exc:  # noqa: BLE001 - the realm or the network, passing
            self.view.count("credential_renewal_failure")
            self.state = "waiting: the renewal is failing"
            log.warning("console: login %.10s…: renewal failed (%s); retrying in %.0f s",
                        self.login, type(exc).__name__, backoff)
            await asyncio.sleep(backoff)
            return None

    async def _subscribe(self, nc: Conn) -> None:
        view, settings, login = self.view, self.settings, self.login

        async def presence(msg: Any) -> None:
            # the consumers' names are the login service's: the first seen
            # on this login's own deliver subject is pinned
            consumer = self._presence.take(msg.reply)
            if not consumer:
                return
            if msg.subject == self.record_subject:
                record = decode_record(msg.data)
                if record is None:
                    log.warning("console: login %.10s…: an unreadable own record", login)
                else:
                    self.name, self.anchor, self.credential_exp, self.answer_until = record
                    self._record.set()
                    self._issued.set()
                    if self.state.startswith("waiting: no record") or \
                            self.state.startswith("waiting: for the login"):
                        self.state = "reading"
                    view.fire()
            if view.fleet.on_delivery(msg.subject, msg.data, msg.reply,
                                      settings.presence_stream, consumer):
                view.fire()

        async def stats(msg: Any) -> None:
            consumer = self._stats.take(msg.reply)
            if consumer:
                view.stats_lines += 1
                # decoded strictly; a line outside the rules is dropped (steps 7 and 8)
                view.stats.on_delivery(msg.subject, msg.data, msg.reply,
                                       settings.stats_stream, consumer)

        async def goal_records(msg: Any) -> None:
            consumer = self._goals.take(msg.reply)
            # decoded strictly; a record outside the bridge's bounds is dropped (#326)
            if consumer:
                view.goal_book.on_delivery(msg.subject, msg.data, msg.reply, consumer)

        async def ask_cards(msg: Any) -> None:
            consumer = self._askcards.take(msg.reply)
            # decoded strictly; a card outside the rules is dropped (#667)
            if consumer and view.card_book.on_delivery(msg.subject, msg.data, msg.reply,
                                                       consumer):
                view.fire()

        async def notice(msg: Any) -> None:
            # the theft notices of the own anchor (RT-6.34), from the notices bucket
            consumer = self._notices.take(msg.reply)
            if consumer and view.fleet.on_notice(msg.subject, msg.data, msg.headers,
                                                 msg.reply, consumer):
                view.fire()

        await nc.subscribe(self.deliver_presence, cb=presence)
        await nc.subscribe(self.deliver_stats, cb=stats)
        await nc.subscribe(self.deliver_goals, cb=goal_records)
        try:
            await nc.subscribe(self.deliver_askcards, cb=ask_cards)
        except Exception as exc:   # a login service before the ask cards: the records alone
            if not self._askcards_logged:
                self._askcards_logged = True
                log.warning("console: no ask cards subscription (%s): the records' wording", exc)
        await nc.subscribe(self.deliver_notices, cb=notice)
        await nc.flush()

    async def confirm(self, key: str) -> bool:
        """Publish the owner's "Seen" on notice key (RT-6.34): ``{"v":1,"key":…}`` on
        ``notice.confirm.<anchor>.<login>``, the anchor from the login's own record, never
        from the browser; False with no live connection or no record yet."""
        nc = self._nc
        subject = notices.confirm_subject(self.anchor or "", self.login)
        if (nc is None or nc.is_closed or subject is None
                or not notices.KEY_RE.fullmatch(key)):
            return False
        try:
            await nc.publish(subject, json.dumps({"v": 1, "key": key}).encode())
            await nc.flush(timeout=2)
        except Exception as exc:  # noqa: BLE001 - the connection went; the caller says so
            log.warning("console: login %.10s…: the confirmation was not sent (%s)",
                        self.login, connect_reason(exc))
            return False
        return True

    def _note_error(self, text: str) -> None:
        """A publish NATS refused (its -ERR, which nats-py hands to the error callback
        before the flush's PONG, #628): kept with a sequence number, the subject "" when
        the text names none it can be read from."""
        low = text.lower()
        if "permissions violation" not in low or "publish" not in low:
            return
        m = _PUB_DENIED.search(low)
        self._denial_seq += 1
        self._denials.append((self._denial_seq, m.group(1) if m else ""))

    def _refusal(self, mark: int, subject: str) -> str:
        """What NATS said of the publishes since `mark`: "refused" (this subject),
        "unclear" (a refusal whose subject cannot be read, or more than were kept), or ""."""
        if self._denial_seq - mark > DENIALS_MAX:
            return "unclear"
        seen = [s for n, s in self._denials if n > mark]
        # nats-py lower-cases the server's -ERR text, so the subject is compared lower-cased
        if subject.lower() in seen:
            return "refused"
        return "unclear" if "" in seen else ""

    @staticmethod
    async def _flush_out(nc: Conn) -> bool:
        """Flush until nats-py's pending buffer is empty (at most ANSWER_FLUSHES times), then
        once more; True when data is still pending. nats-py writes a flush's PING straight
        to the socket, ahead of publishes still pending, so a PONG can come before the
        server read the answer; the last PING goes out after it, and the server's -ERR
        for it comes before that PONG (#628)."""
        for _ in range(ANSWER_FLUSHES):
            await nc.flush(timeout=2)
            if nc.pending_data_size == 0:
                break
        await nc.flush(timeout=2)
        return nc.pending_data_size > 0

    async def answer(self, req: answers.Request, name: str) -> str:
        """Publish the operator's answer (RT-6.43 step 14, RT-6.11 step 8) on
        ``<bus>.ans.<home>.<anchor>``, the anchor from the login's own record, never from the
        browser, the home the ask's own; the body checked with the MCP server's decoder.
        ``sent``; ``refused`` when NATS refused that publish (the credential has no answer
        right there: a stale login, #628, or a trust newer than the credential), told by the
        refusal NATS reports before the flush returns; ``unavailable`` with no live
        connection or no record yet, when the publish or flush fails, when the answer is
        still pending after the flushes, or when a refusal came that cannot be told apart.
        One answer at a time per login. Only ``sent`` may have reached an agent."""
        nc = self._nc
        anchor = self.anchor or ""
        if (nc is None or nc.is_closed or anchor == NO_OWNER
                or not notices.TOKEN_RE.fullmatch(anchor)):
            return "unavailable"
        subject = f"{self.settings.bus_subject}.ans.{req.home}.{anchor}"
        async with self._answering:
            mark = self._denial_seq
            try:
                await nc.publish(subject, answers.body(req, name))
                left = await self._flush_out(nc)
            except Exception as exc:  # noqa: BLE001 - the connection went; the caller says so
                log.warning("console: login %.10s…: the answer was not sent (%s)",
                            self.login, connect_reason(exc))
                return "unavailable"
            said = "unclear" if left else self._refusal(mark, subject)
        if said:
            log.warning("console: login %.10s…: NATS refused the answer on %s (%s)",
                        self.login, subject, said)
            return "refused" if said == "refused" else "unavailable"
        return "sent"
