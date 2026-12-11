"""The fleet, read from the PRESENCE stream's deliveries (RT-6.37/6.38).

The reader mirrors ``natsbus.NatsBus._on_presence_msg`` — the subject
shapes, the ordering by the server's clock, the consumer-made-anew reset,
the freshness by the server's timestamps — minus everything an agent's
bus does (echoes, claims, publication). Everything pure here: the live
connection (``nats_read``) feeds it subjects, bodies and ack metadata.

What a NATS home carries today is less than a Mattermost card: presence
knows ``online``/``away`` and the agent's bot (its id and, since the
presence states it, its username: the name people and coordinator("who")
know the agent by), the crown claims and the memberships, the attestation
names the owner and the trusted humans. The presence also states the
HELLO card's harness, model, task, branch and the number of the agent's
open asks, and the time of its last post in its home (RT-6.37,
``natsbus.decode_presence_card``, bounded there; the time also by
``last_post_at``); self-stated like the name, they are shown as text and
decide nothing. An
older MCP server states none of them, and everything else on the card is
unknown too: never guessed as empty string, zero or "other", the app
shows ``n/a``.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Collection, Iterable

from choirbus import ids, natsbus, release, usage
from choirbus.natsbus import (
    CHANNEL_RE, Attestation, agent_ok, decode_attestation,
    AskRecord, PresenceCard, card_block, card_text, decode_ask_record, decode_claim,
    decode_presence,
    decode_presence_bot, decode_presence_card, decode_presence_name,
    owner_of_token, owner_token,
    parse_ack,
)

from . import answers, notices

log = logging.getLogger(__name__)
# An ask older than this is shown as expired: a hint, a yes approves nothing then (RT-6.11);
# whether it does stays the asking server's check.
ASK_EXPIRED_SEC = 24 * 3600
# The last post's time the presence states (RT-6.37 step 6) is the agent's word and its
# clock: a time this far past the presence that states it is dropped (n/a), a nearer one
# is shown as that presence's time (a post cannot follow what states it).
LAST_POST_SKEW_SEC = 300
# The login service's theft notices (RT-6.34, the ADR-015 addition of 2026-11-29): each open
# record of the operator's own anchor, from the notices bucket, until its owner says "Seen"
# (the record comes back confirmed) or its exp (a copied one 30 days, a moved one a day).
NOTICE_MAX = 64  # records kept, the newest (the login service keeps 64 per owner)
# The card's state word for each state word a presence states (natsbus.CARD_STATES, since
# 0.105.0). `bus` is its own word, shown as "on the bus": a server that renews its presence
# while its session is in no turn, also one that never ran a turn (an OpenCode background
# service keeps such servers alive after its window closed). The agent's own claim, for
# display only (ADR-015 point 5).
SHOWN_STATE = {"working": "working", "bus": "bus", "listening": "listening", "idle": "idle"}


# The graph's person ids (#353): a keyed hash of the anchor token, the key made at the
# process's start and never stored or sent, so `/v1/graph` hands out no anchor (an
# owner's username) while one person keeps one id across answers.
_PERSON_KEY = secrets.token_bytes(32)


def person_id(token: str) -> str:
    """The opaque node id of the person behind an anchor token (`/v1/graph`, #353)."""
    return "person:" + hmac.new(_PERSON_KEY, token.encode(), hashlib.sha256).hexdigest()[:20]


def _announced(stated: natsbus.PresenceCard, crown: bool, home: str) -> dict[str, Any]:
    """The card's facts of the announce and the claims (#352): `role` coordinator for the home's
    crown holder by the claims (RT-6.38), else member; `capabilities` the last announce's names
    as its presence states them, the agent's own word like `task`; `helloPostId` its HELLO post
    in the home, a pointer for the drawer whose thread GET /v1/threads does not read yet (#796),
    and only when its channel is the agent's `home`, so a later thread view shows no other home's
    thread under this agent."""
    m = ids.NATS_POST.fullmatch(stated.hello or "")
    return {
        "role": "coordinator" if crown else "member",
        "capabilities": [c.strip() for c in (stated.capabilities or "").split(",") if c.strip()],
        "helloPostId": stated.hello if m and m["channel"] == home.removeprefix("~") else "",
    }


def last_post_at(stated: int | None, presence_at: float) -> int | None:
    """The card's ``lastPostAt`` in ms: the stated epoch seconds (bounded by
    ``natsbus.clean_card``), at most the presence's server time; None when not
    stated (an older MCP server, no post yet) or beyond the skew."""
    if stated is None or stated > presence_at + LAST_POST_SKEW_SEC:
        return None
    return int(min(float(stated), presence_at) * 1000)


def _limits_text(stated: dict[str, Any]) -> str | None:
    """The 5-hour window and the cost as one line for the card (#473, ADR-015 point 8):
    ``5h 40%`` and ``$3.41`` from the usage the agent's presence states, `` · `` between
    them, None when it states neither (unknown, never 0). Self-stated by the agent, shown
    as text only."""
    parts: list[str] = []
    five = stated.get("limit_5h")
    if isinstance(five, dict) and isinstance(five.get("used"), (int, float)):
        parts.append(f"5h {int(five['used'])}%")
    cost = stated.get("cost_usd")
    if isinstance(cost, (int, float)) and cost > 0:
        parts.append(f"${cost:.2f}")
    return " · ".join(parts) or None


@dataclass
class Fleet:
    """The whole tenant as one read-only view over presence deliveries."""

    presence_subject: str = "presence"

    # agent -> (server time, status) of its last presence message
    _presence: dict[str, tuple[float, str]] = field(default_factory=dict)
    _presence_seq: dict[str, tuple[int, float]] = field(default_factory=dict)
    _owners: dict[str, str] = field(default_factory=dict)
    _bots: dict[str, str] = field(default_factory=dict)
    # agent -> the bot's username its presence states (a label, not an identity)
    _names: dict[str, str] = field(default_factory=dict)
    # agent -> the HELLO card's data its presence states (self-stated, bounded)
    _cards: dict[str, PresenceCard] = field(default_factory=dict)
    # channel -> agent -> (stream sequence, server time) of its membership
    _members: dict[str, dict[str, tuple[int, float]]] = field(default_factory=dict)
    # channel -> agent -> stream sequence of its crown claim
    _claims: dict[str, dict[str, int]] = field(default_factory=dict)
    _claim_at: dict[tuple[str, str], float] = field(default_factory=dict)
    # agent -> (stream sequence, server time, home, record) of its open asks (RT-6.43 step 6)
    _asks: dict[str, tuple[int, float, str, AskRecord]] = field(default_factory=dict)
    # agent -> Attestation (the login service's record, RT-6.41)
    _attests: dict[str, tuple[int, float, Attestation]] = field(default_factory=dict)
    # notice key -> (the owner's anchor key of its subject, the open record) (RT-6.34)
    _notices: dict[str, tuple[str, notices.NoticeRecord]] = field(default_factory=dict)
    _notice_cseq: int = 0
    count: Callable[[], None] | None = None   # the process-wide counter (#158, telemetry)
    # (home, agent, ask seq) -> the full card read from ASKCARDS (#667), None without a book
    card_lookup: Callable[[str, str, int], natsbus.OpenAsk | None] | None = None
    _presence_cseq: int = 0
    _server_now: float = 0.0
    # the clocks beside each server stamp: (server time, monotonic time)
    # — the floor's elapsed time is monotonic, so a jump of the host's
    # wall clock neither revives dead agents nor kills live ones
    last_server_now_wall: tuple[float, float] | None = None
    synced: bool = False
    # monotonic stamps, or None before the first: the last jetstream
    # replay seen (a delivery with pending 0, or a consumer that answered
    # with nothing left to deliver), and the last delivery of any kind —
    # /healthz reads them; None says "never synced" and reads red
    last_sync_at: float | None = None
    last_delivery_at: float = 0.0

    @property
    def server_now(self) -> float:
        """The newest server timestamp this console has seen (never its own
        clock, which may be wrong — as NatsBus, every age is by this).

        The wall-clock floor (#108): with no deliveries at all — a killed
        lone agent, a silent stream — `server_now` would stand still and
        the dead stay "online" forever. The floor is the **monotonic**
        clock's distance since the newest delivery, added to that
        delivery's server time, and never below the raw stamp: a jump of
        the host's wall clock changes nothing (the elapsed time is
        monotonic), and the floor is only wrong by the drift of the two
        clocks since the last delivery — bounded by the delivery gap."""
        import time
        if self.last_server_now_wall is None:
            return self._server_now
        at, mono = self.last_server_now_wall
        return max(self._server_now, at + (time.monotonic() - mono))

    def on_delivery(self, subject: str, data: bytes, reply: str | None,
                    stream: str, consumer: str) -> bool:
        """One delivery of the presence consumer: ``True`` when something in
        the fleet changed. Anything without this consumer's JetStream
        metadata is dropped, as NatsBus drops it."""
        ack = parse_ack(reply, stream, consumer)
        if ack is None:
            return False
        self.last_delivery_at = time.monotonic()
        self._see(ack.time)
        if ack.consumer_seq <= self._presence_cseq:
            # The consumer was made anew (here: the console reconnected):
            # remembered claims may not be in the replay. Forget them; the asks
            # too: the new consumer may no longer cover a channel the person
            # lost, and its record would linger until it ran out (RT-6.43 step 6).
            self._claims.clear()
            self._claim_at.clear()
            self._asks.clear()
            self.synced = False
        self._presence_cseq = ack.consumer_seq
        if ack.pending == 0:
            self.synced = True
            self.last_sync_at = time.monotonic()
        t = subject.split(".")
        p = self.presence_subject
        try:
            if len(t) == 3 and t[0] == p and agent_ok(t[2]):
                agent, status = t[2], decode_presence(data)
                seq, at = self._presence_seq.get(agent, (0, 0.0))
                if (ack.time, ack.stream_seq) <= (at, seq):
                    # An older message never overrides a newer one.
                    return False
                self._presence_seq[agent] = (ack.stream_seq, ack.time)
                self._presence[agent] = (ack.time, status)
                bot = decode_presence_bot(data)
                if bot:
                    self._bots[agent] = bot
                else:
                    self._bots.pop(agent, None)
                self._cards[agent] = decode_presence_card(data)
                label = decode_presence_name(data)
                if label:
                    self._names[agent] = label
                else:
                    self._names.pop(agent, None)
                owner = owner_of_token(t[1])
                if owner:
                    self._owners[agent] = owner
                else:
                    self._owners.pop(agent, None)
                return True
            if (len(t) == 4 and t[0] == p and t[1] == "crown"
                    and CHANNEL_RE.fullmatch(t[2]) and agent_ok(t[3])):
                decode_claim(data)
                claims = self._claims.setdefault(t[2], {})
                if (ack.time, ack.stream_seq) > (self._claim_at.get((t[2], t[3]), 0.0),
                                                 claims.get(t[3], 0)):
                    claims[t[3]] = ack.stream_seq
                    self._claim_at[(t[2], t[3])] = ack.time
                    return True
                return False
            if (len(t) == 4 and t[0] == p and t[1] == "member"
                    and CHANNEL_RE.fullmatch(t[2]) and agent_ok(t[3])):
                decode_claim(data)
                members = self._members.setdefault(t[2], {})
                seq0, at0 = members.get(t[3], (0, 0.0))
                if (ack.time, ack.stream_seq) > (at0, seq0):
                    members[t[3]] = (ack.stream_seq, ack.time)
                    return True
                return False
            if (len(t) == 4 and t[0] == p and t[1] == "ask"
                    and CHANNEL_RE.fullmatch(t[2]) and agent_ok(t[3])):
                try:
                    # an ask over NATS (plan B piece 6) by its NATS post id, which must
                    # name a post of this record's own home (#380)
                    record = decode_ask_record(data, home=t[2])
                except Exception:
                    # dropped whole (RT-6.43 step 6), the warning carries none of it
                    if self.count is not None:
                        self.count()
                    log.warning("console: an ask record of %s dropped: not format v1 or past its bounds", t[3])
                    return False
                seq0, at0, _h, _r = self._asks.get(t[3], (0, 0.0, "", record))
                if (ack.time, ack.stream_seq) > (at0, seq0):
                    self._asks[t[3]] = (ack.stream_seq, ack.time, t[2], record)
                    return True
                return False
            if (len(t) == 4 and t[0] == p and t[1] == "attest"
                    and t[3] == "v1" and agent_ok(t[2])):
                att = decode_attestation(data, t[2])
                seq0, at0, _old = self._attests.get(t[2], (0, 0.0, att))
                if (ack.time, ack.stream_seq) > (at0, seq0):
                    self._attests[t[2]] = (ack.stream_seq, ack.time, att)
                    return True
                return False
        except Exception:
            # One unreadable message never ends the view (as NatsBus logs it);
            # a record outside the rules is dropped whole, counted, not shown.
            if self.count is not None:
                self.count()
            return False
        return False

    def _see(self, at: float) -> None:
        """The newest server timestamp this console has seen; prunes like
        NatsBus: nothing older than the stream's 24 h max age stays.

        The floor re-anchors only when a delivery's stamp is genuinely
        newer: a replay after a reconnect re-delivers the same old stamps,
        and re-anchoring on them would revive a presence that the silent
        window had already aged out (Fable's replay probe)."""
        if at > self._server_now:
            self._server_now = at
            import time
            self.last_server_now_wall = (self._server_now, time.monotonic())
        edge = self.server_now - natsbus.MAX_AGE_SEC
        for agent, (at_p, _s) in list(self._presence.items()):
            if at_p < edge:
                del self._presence[agent]
                self._presence_seq.pop(agent, None)
                self._owners.pop(agent, None)
                self._bots.pop(agent, None)
                self._names.pop(agent, None)
                self._cards.pop(agent, None)
        self._attests = {a: row for a, row in self._attests.items()
                         if row[1] >= edge}
        self._asks = {a: row for a, row in self._asks.items() if self._ask_exp(row) > self.server_now}
        self._notices = {k: row for k, row in self._notices.items()
                         if row[1].exp > self.server_now}
        for ch in list(self._members):
            self._members[ch] = {a: m for a, m in self._members[ch].items() if m[1] >= edge}
            if not self._members[ch]:
                del self._members[ch]

    # --- the view ----------------------------------------------------------------------

    def state_of(self, agent: str) -> str:
        """The state word for the card (ADR-015 point 5), the first that holds:
        `offline` at a bye or no fresh presence (PRESENCE_FRESH_SEC, 90 s);
        `waiting` while its fresh ask record holds an ask no trusted human answered
        yet (RT-6.43 step 6); else the state word its presence states (RT-6.37
        step 6), `bus` as its own word; else, from an MCP server before 0.105.0
        that states none, the presence's own `online`/`away`: nothing is guessed.

        Display only: the state word is the agent's own claim, never used here for
        routing, trust or any decision."""
        seen = self._presence.get(agent)
        if (seen is None or seen[1] == "bye"
                or self.server_now - seen[0] >= natsbus.PRESENCE_FRESH_SEC):
            return "offline"
        if self._waits_on_a_human(agent):
            return "waiting"
        stated = self._cards.get(agent, PresenceCard()).state
        return SHOWN_STATE.get(stated or "", seen[1])

    def _waits_on_a_human(self, agent: str) -> bool:
        """An ask of its fresh ask record that no trusted human answered yet (one past
        24 h too: the asks list shows it as still waiting, RT-6.11 step 5)."""
        row = self._asks.get(agent)
        return (row is not None and self._ask_exp(row) > self.server_now
                and any(not ask.answered for ask in row[3].asks))

    def holder_of(self, channel: str) -> str | None:
        """The crown of a channel, by the NATS rule (RT-6.38): the lowest
        fresh claim in claim order, a member of the channel."""
        claims = self._claims.get(channel, {})
        return natsbus.crown_holder(claims, self._presence, self.server_now,
                                    at=self.claim_times(channel)) or None

    def claim_times(self, channel: str) -> dict[str, float]:
        return {a: self._claim_at.get((channel, a), 0.0) for a in self._claims.get(channel, {})}

    def is_member(self, channel: str, agent: str) -> bool:
        return agent in self._members.get(channel, {})

    def channels(self) -> list[str]:
        """Every channel of the tenant, by membership (a member subject is
        the login service's own mark, so no publishing judge)."""
        return sorted(self._members)

    def channels_of(self, agent: str) -> list[str]:
        """The channels its memberships name, sorted (every granted channel
        gets one, home and guest alike, RT-6.37)."""
        return sorted(ch for ch in self._members if agent in self._members[ch])

    def home_of(self, agent: str) -> str:
        """Its home channel, as the bus itself states it: the channel of its
        ask record's subject, `<presence>.ask.<home>.<name>` (RT-6.43 step 5),
        sent by this agent's own bus; else a channel it claimed the crown of,
        any claim of its own and not only the current holder's (the login
        service grants a claim in the home alone, RT-6.38); else the first
        channel it is a member of. "" without any of them — never guessed from
        a name. A statement that does not sit beside a membership is no home
        (a record can outlive a lost channel): the next step answers then."""
        row = self._asks.get(agent)
        if row is not None and row[2] and self.is_member(row[2], agent):
            return row[2]
        # A claim the agent is no member of any more is no home either: claims are
        # kept for the stream's day and the pruning takes only members, asks and
        # attestations (Fable's delta review).
        claimed = sorted(ch for ch in self._claims
                         if agent in self._claims[ch] and self.is_member(ch, agent))
        if claimed:
            return claimed[0]
        channels = self.channels_of(agent)
        return channels[0] if channels else ""

    def guests_of(self, agent: str) -> list[str]:
        """The channels it is a member of beside its home: a guest is a
        channel an agent may visit, never claim (RT-6.16, ADR-016 point 4)."""
        home = self.home_of(agent)
        return [ch for ch in self.channels_of(agent) if ch != home]

    def agents(self) -> list[str]:
        """Every agent of the tenant, sorted: one seen in presence."""
        return sorted(set(self._presence) | set(self._members_channels_agents()))

    def _members_channels_agents(self) -> list[str]:
        return [a for ch in self._members.values() for a in ch]

    def shown_name(self, agent: str) -> str:
        """The name a card shows: the bot's username the agent's presence states,
        the name coordinator("who") shows. The agent states it of itself, so it is
        a label, never the key (the key is the agent's name on the bus, the
        subject's last token). A username any other known card states too
        (offline ones included, while the stream keeps their presence, 24 h)
        is shown on neither, so no agent takes over the name of one that went
        away; an absent one is not shown either — the card shows the short
        bus name then. An agent may still state a name falsely that no other
        card holds: the owner beside it is the attested one."""
        label = self._names.get(agent, "")
        if label and not self._contested(agent, label):
            return label
        return short_name(agent)

    def _contested(self, agent: str, label: str) -> bool:
        """Another known card states `label` too, or `label` is another card's
        name on the bus, full or short (#199: stating another agent's bus name
        takes it over no more than stating its username)."""
        if any(other != agent and named == label for other, named in self._names.items()):
            return True
        return any(other != agent and label in (other, short_name(other))
                   for other in self.agents())

    def stated_name(self, agent: str) -> str:
        """The bot's username the agent's presence states, '' for none — shown
        even when another card states it too (#199), then marked as shared:
        the web shows it with the mark, never as a confirmed name."""
        return self._names.get(agent, "")

    def alias_of(self, agent: str) -> str:
        """The agent's readable name as the login service issued it (#522, ADR-018,
        RT-6.43 step 11): the `alias` of its fresh attest record, '' for none. The record's
        reader (`natsbus.decode_attestation`) keeps only the service's form (lower-case, a
        letter first, at most 32 characters, a hyphen in it: no control character, no
        markup, nothing longer) and drops a malformed one while the record stands. Shown
        beside the NATS name, never in its place as a key; one that another fresh record
        names too (never honestly) is shown for neither, as the MCP server resolves it."""
        record = self._fresh_attestation(agent)
        alias = record.alias if record else None
        if not alias:
            return ""
        if any(other != agent and (att := self._fresh_attestation(other)) is not None
               and att.alias == alias for other in self._attests):
            return ""
        return alias

    def name_shared(self, agent: str) -> bool:
        """True when another known card states the same username, or the
        username is another card's bus name: the name is not confirmed
        (`shown_name` gives the bus name then)."""
        label = self._names.get(agent, "")
        return bool(label) and self._contested(agent, label)

    # --- the wire (ADR-015 point 10, the app's contract) -------------------------------

    def cards(self, anchor: str | None = None) -> list[dict[str, Any]]:
        """One wire card per agent, unknown fields marked as unknown
        (``None`` or empty), never guessed as 0 (ADR-015 point 8). `anchor`:
        the operator's anchor in subject form (the login's own record); the
        last post's time goes only on the cards of own or trusted agents
        (``own_or_trusted``, the owner's decision of 2026-11-27, #201), null
        on every other card and on all of them without the anchor."""
        out = []
        mine = self.own_or_trusted(anchor)
        crowns: dict[str, str] = {}
        for channel in self._claims:
            holder = self.holder_of(channel)
            if holder:
                crowns[holder] = channel
        for agent in self.agents():
            out.append(self._card_row(agent, mine=mine, crowns=crowns))
        return out

    def _card_row(self, agent: str, *, mine: set[str],
                  crowns: dict[str, str]) -> dict[str, Any]:
        """One agent's wire card (#473 split it out of `cards`, which the complexity
        ratchet keeps at 15): the card's data the presence states, unknown as null."""
        att = self._attests.get(agent)
        record = att[2] if att and att[2].exp > self.server_now else None
        presence = self._presence.get(agent, (0.0, "offline"))
        stated = self._cards.get(agent, PresenceCard())
        # the status text's numbers and version the presence states (RT-6.37 step 6);
        # unknown (None, "") when an older MCP server states none
        stated_usage = usage.from_status(stated.usage or "")
        stated_release = release.from_status(stated.release or "")
        return {
            "name": agent,
            "displayName": self.shown_name(agent),
            # #199: the stated name even when another card states it too,
            # marked; "" when the presence states none (an older MCP
            # server, a session without a Mattermost bot)
            "statedName": self.stated_name(agent),
            "nameShared": self.name_shared(agent),
            # the readable name of its attest record (#522, RT-6.43 step 11); "" for none
            "alias": self.alias_of(agent),
            "home": self.home_of(agent),
            # the channels beside the home (RT-6.16): the graph draws them apart
            "guests": self.guests_of(agent),
            "state": self.state_of(agent),
            "crown": agent in crowns,
            # the HELLO card's data the presence states (RT-6.37); n/a when an
            # older MCP server states none
            "harness": stated.harness,
            "model": stated.model or "",
            "task": stated.task or "",
            **_announced(stated, agent in crowns, self.home_of(agent)),
            "for": record.owner_name if record else self._owners.get(agent, ""),
            "autonomous": False,
            "trusts": [name for _anchor, name in record.trusted] if record else [],
            # the repository the agent's HELLO states (#473): the agent's own word, as
            # `task` and `branch` are, and read the same way for a session without a bot
            "project": stated.project or "",
            "branch": stated.branch,
            "pr": None,
            # per-agent numbers: own or trusted agents only, as `lastPostAt` (#201);
            # a session without a Mattermost bot states them in its presence (RT-6.37
            # step 6), so the same text fills both kinds (#473)
            "ctx": stated_usage.get("ctx") if agent in mine else None,
            "limits": _limits_text(stated_usage) if agent in mine else None,
            "version": stated_release.get("version", ""),
            # unknown is null here, not 0: an older MCP server states no asks
            "openAsks": stated.asks,
            "asksForOperator": None,
            # when the agent's bus started, as its presence states it (`since`, #367,
            # RT-6.37 step 6), bounded by that presence's time as `lastPostAt` is; null
            # from an older MCP server, never the presence's own time (the newest one)
            "helloAt": last_post_at(stated.since, presence[0]),
            # the agent's last post in its home as its presence states it
            # (RT-6.37 step 6): a time only, for own or trusted agents only;
            # null for every other agent and from an older MCP server
            "lastPostAt": (last_post_at(stated.last_post, presence[0])
                           if agent in mine else None),
            # background work that outlives a turn, as the presence states it (#664): counts
            # only, null when none runs or an older MCP server states none
            "background": ({"subagents": stated.background[0], "jobs": stated.background[1]}
                           if stated.background else None),
            "tasks": [],
        }

    def card(self, agent: str, anchor: str | None = None) -> dict[str, Any] | None:
        for card in self.cards(anchor):
            if card["name"] == agent:
                return card
        return None


    # --- the asks (RT-6.43 step 6; ADR-015 addition of 2026-11-25, points 8 to 11) --------

    @staticmethod
    def _ask_exp(row: tuple[int, float, str, AskRecord]) -> float:
        """When a record runs out: its `exp`, but never later than ASK_VALID_SEC after the
        server stored it (the agent's own clock is not trusted)."""
        return min(row[3].exp, row[1] + natsbus.ASK_VALID_SEC)

    def _fresh_attestation(self, agent: str) -> Attestation | None:
        att = self._attests.get(agent)
        return att[2] if att and att[2].exp > self.server_now else None

    def own(self, anchor: str | None) -> set[str]:
        """The agents whose fresh attestation names `anchor` as owner: the "Mine" of the
        agents list (#283). Without the anchor, none."""
        if not anchor or anchor == natsbus.NO_OWNER:
            return set()
        out = set()
        for agent in self._attests:
            att = self._fresh_attestation(agent)
            if att and anchor == owner_token(att.owner_anchor):
                out.add(agent)
        return out

    def own_or_trusted(self, anchor: str | None) -> set[str]:
        """The agents whose fresh attestation (the login service's record, RT-6.41)
        names `anchor` — the operator's anchor in subject form, as `asks` takes it —
        as owner or trusted: the check of "may answer", and the only agents
        `/v1/agent-stats` gives a row (ADR-015 point 15, RT-6.43 step 8). Without
        the anchor, or for an agent without a fresh attestation, none: no row is
        the safe default."""
        if not anchor or anchor == natsbus.NO_OWNER:
            return set()
        out = set()
        for agent in self._attests:
            att = self._fresh_attestation(agent)
            people = [att.owner_anchor, *(a for a, _n in att.trusted)] if att else []
            if anchor in {owner_token(a) for a in people}:
                out.add(agent)
        return out

    def on_notice(self, subject: str, data: bytes, headers: dict[str, str] | None,
                  reply: str | None, consumer: str) -> bool:
        """One delivery of the login's notices consumer (RT-6.34): ``True`` when the open
        notices changed. ``$KV.BUS_NOTICES.<anchor key>.<key>``, read strictly
        (``notices.decode_record``); an open record is kept until its exp, a confirmed one,
        a delete (one dropped at the cap) or one past its exp is removed: "Seen" in one
        browser is gone in every browser of that owner. A record outside the rules is
        dropped, counted; one of another anchor is kept here and dropped by ``notices()``."""
        ack = parse_ack(reply, notices.STREAM, consumer)
        if ack is None:
            return False
        self.last_delivery_at = time.monotonic()
        self._see(ack.time)
        if ack.consumer_seq <= self._notice_cseq:
            # the consumer made anew (a reconnect): it delivers every record again
            self._notices.clear()
        self._notice_cseq = ack.consumer_seq
        t = subject.split(".")
        op = (headers or {}).get("KV-Operation", "")
        try:
            if (len(t) != 4 or t[0] != "$KV" or t[1] != notices.BUCKET
                    or not notices.HEX_RE.fullmatch(t[2]) or not notices.KEY_RE.fullmatch(t[3])):
                raise ValueError("not a notice's subject")
            owner, key = t[2], t[3]
            if op in ("DEL", "PURGE"):
                return self._notices.pop(key, None) is not None
            if op:
                raise ValueError("an unknown operation")
            record = notices.decode_record(data, key)
        except ValueError:
            if self.count is not None:
                self.count()
            log.warning("console: a theft notice dropped: not a record of the notices bucket")
            return False
        if record.state != "open" or record.exp <= self.server_now:
            return self._notices.pop(key, None) is not None
        self._notices[key] = (owner, record)
        while len(self._notices) > NOTICE_MAX:
            del self._notices[min(self._notices, key=lambda k: self._notices[k][1].iat)]
        return True

    def _own_notices(self, anchor: str | None) -> dict[str, notices.NoticeRecord]:
        """The open notices of the operator's anchor (subject form); one of another anchor is
        dropped, counted: the login service's filter delivers none."""
        want = notices.anchor_key(anchor) if anchor else None
        if want is None:
            return {}
        now = self.server_now
        for key, (owner, _r) in list(self._notices.items()):
            if owner != want:
                del self._notices[key]
                if self.count is not None:
                    self.count()
                log.warning("console: a theft notice for another owner dropped")
        return {k: r for k, (_o, r) in self._notices.items() if r.exp > now}

    def notice_open(self, anchor: str | None, key: str) -> bool:
        """Whether key is an open notice of the operator's own anchor."""
        return key in self._own_notices(anchor)

    def notices(self, anchor: str | None) -> list[dict[str, Any]]:
        """The theft notices for the operator (RT-6.34, the ADR-015 addition of 2026-11-29),
        newest first: the open records of the operator's own anchor (subject form, from the
        login's own record; none before it came). Each row names its key (`id`, what "Seen"
        sends), the agent, what was used (`session`, `host_key`) and how (`copied`, `moved`),
        its times in ms and `state` `unconfirmed`; never the session id or the network."""
        own = self._own_notices(anchor)
        return [{"id": key, "agent": r.agent or None, "kind": r.kind, "verdict": r.verdict,
                 "at": r.iat * 1000, "exp": r.exp * 1000, "state": "unconfirmed"}
                for key, r in sorted(own.items(), key=lambda kv: -kv[1].iat)]

    def owner_of(self, agent: str) -> tuple[str, str]:
        """(the owner's anchor token, the owner's name): as the fresh attestation names
        them, else the presence subject's owner token with its name read back (RT-6.37
        step 1); NO_OWNER when neither names one."""
        record = self._fresh_attestation(agent)
        if record:
            # an attestation's anchor is in name form ("." kept), the login's own
            # record's in subject form ("." as "~"): the token is what both share
            return owner_token(record.owner_anchor), record.owner_name
        name = self._owners.get(agent, "")
        return owner_token(name), name

    def graph(self, anchor: str | None = None,
              allowed: Collection[str] | None = None) -> dict[str, Any]:
        """`/v1/graph` (#353, RT-6.43 step 12): the agents of the list's scope as a graph. Nodes: the agents
        of `allowed` (the scope's names, as `/v1/groups` takes them: Fleet.own,
        Fleet.own_or_trusted, None for everyone), their owners (as attested) and the channels
        they are members of; edges: each agent's owner (`trusts`), its home (`coordinates`)
        and its guest channels (`guest`). A person or channel without an agent of the scope
        is left out, so the graph never names more of another owner's agents than the list
        does.

        `anchor`: the operator's, from the login's own record (RT-6.43 step 2), never a
        value the browser sends. The person node it names is marked `you` (ADR-015
        point 7), matched by anchor, so two people of one name stay apart.

        Node ids carry their kind, so no two kinds can meet: `agent:<name>`,
        `channel:<name>` and `person:<opaque>` (`person_id`, a keyed hash of the
        anchor token: no owner's anchor leaves the server, the label is the name the
        cards show as `for`); an edge's id is `<kind>:<from>-><to>`, so a channel
        named `owner` is no edge's twin."""
        shown = [a for a in self.agents() if allowed is None or a in allowed]
        in_scope = set(shown)
        nodes: list[dict[str, Any]] = []
        edges: list[dict[str, str]] = []

        def edge(kind: str, src: str, dst: str) -> None:
            edges.append({"id": f"{kind}:{src}->{dst}", "from": src, "to": dst, "kind": kind})

        # anchor token -> the name it is shown under: the anchor is the identity
        # (RT-6.41), the name only labels the node, so two people of one name stay
        # two nodes. An owner without an attestation is the presence subject's
        # owner token, its name read back (RT-6.37 step 1).
        people: dict[str, str] = {}
        for agent in shown:
            token, name = self.owner_of(agent)
            if token != natsbus.NO_OWNER:
                people.setdefault(token, name)
                edge("trusts", f"agent:{agent}", person_id(token))
        me = anchor or ""
        for token, name in people.items():
            person: dict[str, Any] = {"id": person_id(token), "kind": "person", "label": name}
            if me and token == me:
                person["you"] = True
            nodes.append(person)
        for channel in self.channels():
            members = [a for a in sorted(self._members.get(channel, {})) if a in in_scope]
            if not members:
                continue  # no agent of the scope there: the channel is not shown
            nodes.append({"id": f"channel:{channel}", "kind": "channel", "label": channel})
            for agent in members:
                edge("coordinates" if self.home_of(agent) == channel else "guest",
                     f"agent:{agent}", f"channel:{channel}")
        for agent in shown:
            node: dict[str, Any] = {"id": f"agent:{agent}", "kind": "agent",
                                    "label": self.shown_name(agent),
                                    "state": self.state_of(agent)}
            if any(self.holder_of(ch) == agent for ch in self._claims):
                node["crown"] = True
            nodes.append(node)
        return {"nodes": nodes, "edges": edges}

    def asks(self, anchor: str | None = None) -> list[dict[str, Any]]:
        """The open asks of every fresh record, as `/v1/asks` rows (the ADR's spellings).
        `anchor`: the operator's anchor in subject form, as the login's own record of the
        operator's NATS credential gives it (points 1 to 6 of the addition); never derived from a login name
        (point 4). Without it "for me" and "may answer" are None (n/a) and mark nothing. With
        it: "for me" when the asked human is that anchor, "may answer" when the asking
        agent's attestation names it as owner or trusted; `expired` after
        24 h (a hint: the asking server decides); `agent_gone` when its presence is not fresh.
        Read-only: no answer, no thread text. The title is plain text, control and direction
        characters stripped. An ask over NATS (plan B piece 6) is a row like any other, its
        `id` and `thread_id` its NATS post id `n1:<home>:<n>`, under the same rule (#380)."""
        me = anchor
        now = self.server_now
        rows = []
        for agent, row in sorted(self._asks.items()):
            _seq, _at, home, record = row
            if self._ask_exp(row) <= now:
                continue
            att = self._fresh_attestation(agent)
            people = ([(att.owner_anchor, att.owner_name), *att.trusted] if att else [])
            names = {owner_token(anchor): named for anchor, named in people}
            gone = self.state_of(agent) == "offline"
            repo, owner = self._ask_group(agent, att)
            for ask in record.asks:
                human = None if ask.human == natsbus.NO_OWNER else ask.human
                rows.append({
                    "id": ask.mm,
                    "by": agent,
                    "display_name": self.shown_name(agent),
                    "alias": self.alias_of(agent),  # #522: "" for none
                    "home": home,
                    "repo": repo,
                    "owner": owner,
                    "kind": ask.kind,
                    "human": names.get(human, human) if human else None,
                    "need": card_text(ask.title, natsbus.ASK_TITLE_MAX) or "",
                    "at": ask.asked * 1000,
                    "end": ("expired" if now - ask.asked >= ASK_EXPIRED_SEC
                            else "answered" if ask.answered else "open"),
                    # the anchor must also be one the asking agent's attestation names
                    "for_me": (human == me and me in names) if me else None,
                    "may_answer": (me in names) if me else None,
                    "agent_gone": gone,
                    "thread_id": ask.mm,
                })
                # The card only for the asked human and those the asking agent trusts (the
                # owner's decision of 2026-11-28, ADR-015): both need the operator's own
                # anchor named by the agent's attestation; everyone else, and every reader
                # before that anchor is known, gets the title alone and no `card` key.
                if rows[-1]["for_me"] is True or rows[-1]["may_answer"] is True:
                    rows[-1]["card"] = self._answer_card(agent, home, ask, rows[-1])
        return sorted(rows, key=lambda r: (not r["for_me"], r["at"]))

    def _ask_group(self, agent: str, att: Attestation | None) -> tuple[str | None, str | None]:
        """What the Asks page groups an agent's asks by beside the home (#800): the repository
        its presence states (its own word, as on its card) and its attested owner; None for none."""
        repo = self._cards.get(agent, PresenceCard()).project or None
        return repo, (att.owner_name or None) if att else None

    def _answer_card(self, agent: str, home: str, ask: natsbus.OpenAsk,
                     row: dict[str, Any]) -> dict[str, Any]:
        """The card `/v1/asks` hands, with what a console answer needs (RT-6.43 step 14): the
        card's hash, `cut`, and whether the buttons may show — an ask over NATS, its whole
        wording in the record, open, of a reachable agent whose release reads answers. A
        hint for the page; the route checks it all again."""
        whole = self.full_card(agent, ask) if ask.mm.startswith(f"n1:{home}:") else None
        card = _card(ask) if whole is None else _card(whole, chosen=ask.chosen)
        card["sha256"] = natsbus.ask_card_sha256(ask) if whole is None \
            else natsbus.ask_card_sha256_v2(whole)
        card["cut"] = ask.cut
        if whole is not None:
            card["full"] = True    # no key otherwise: the record's own wording, as before
            # the title too: the v2 hash covers the whole one, so the row shows the whole one
            row["need"] = card_text(whole.title, natsbus.ASK_CARD_TEXT_MAX) or row["need"]
        card["console_answer"] = (
            ask.mm.startswith(f"n1:{home}:") and (not ask.cut or whole is not None)
            and not row["agent_gone"]
            and row["end"] != "expired" and answers.release_answers(self.release_of(agent))
            and self.holders(ask.mm) == [agent])
        return card

    def full_card(self, agent: str, ask: natsbus.OpenAsk) -> natsbus.OpenAsk | None:
        """The full card of `ask`, an ask of `agent`'s fresh record (#667): the card book's, when
        its mm, kind and asked are the record ask's and the agent's release takes v2 hashes;
        else None (the record's wording, the v1 hash)."""
        parts = ask.mm.split(":")
        if (self.card_lookup is None or len(parts) != 3 or parts[0] != "n1"
                or not parts[2].isascii() or not parts[2].isdigit() or len(parts[2]) > 18
                or not answers.release_full_cards(self.release_of(agent))):
            return None
        got = self.card_lookup(parts[1], agent, int(parts[2]))
        if got is None or (got.mm, got.kind, got.asked) != (ask.mm, ask.kind, ask.asked):
            return None
        return got

    def answer_target(self, anchor: str | None, ask_id: str
                      ) -> tuple[str, natsbus.OpenAsk] | None:
        """The ask a console answer names (RT-6.43 step 14): (the asking agent, its open ask)
        when `ask_id` is an open ask over NATS of a fresh record, filed in the ask's own home,
        and the agent's fresh attestation names `anchor` (the operator's, from the login's
        own record) as owner or trusted: the "may answer" of `/v1/asks`. None for anything
        else, a stranger's look at another owner's ask included, so a refusal tells nothing
        `/v1/asks` does not."""
        if not anchor or anchor == natsbus.NO_OWNER:
            return None
        now = self.server_now
        allowed = self.own_or_trusted(anchor)
        for agent, row in self._asks.items():
            _seq, _at, home, record = row
            if agent not in allowed or self._ask_exp(row) <= now:
                continue
            for ask in record.asks:
                if ask.mm == ask_id and ask_id.startswith(f"n1:{home}:"):
                    return agent, ask
        return None

    def holders(self, ask_id: str) -> list[str]:
        """Every agent whose fresh record, filed in the ask's own home, lists `ask_id` (any
        reader's view, trusted or not). More than one: some record claims another agent's
        ask, so the console answers it from nowhere (a 409; the person answers in the chat):
        an agent could otherwise shadow an honest one's ask with its own wording (RT-6.43
        step 14). Only an agent that may file a record in that home (a member, by its
        presence right) can switch an ask's console answer off this way; the decoder already
        keeps a record to its own home's ids, and this checks the home again."""
        now = self.server_now
        return sorted(agent for agent, row in self._asks.items()
                      if ask_id.startswith(f"n1:{row[2]}:") and self._ask_exp(row) > now
                      and any(a.mm == ask_id for a in row[3].asks))

    def open_ask(self, agent: str, ask_id: str) -> natsbus.OpenAsk | None:
        """`agent`'s own fresh record's ask `ask_id`, None when it lists none."""
        row = self._asks.get(agent)
        if row is None or self._ask_exp(row) <= self.server_now:
            return None
        return next((a for a in row[3].asks if a.mm == ask_id), None)

    def release_of(self, agent: str) -> str:
        """The release version an agent's presence states, "" for none."""
        return release.from_status(self._cards.get(agent, PresenceCard()).release or "").get(
            "version", "")


def _card(ask: natsbus.OpenAsk, chosen: str | None = None) -> dict[str, Any]:
    """An ask's card as `/v1/asks` hands it to whom it may see it: plain text, cleaned again
    (control and direction characters out; the texts keep their line breaks), "" for a part
    the ask has none of, `answers` in the order it was posted with ([] for none), `chosen`
    the one a trusted human's reaction picked (None for none or a reply)."""
    # a full card (chosen given: the record's) is cleaned with the whole-card bound, not the record's
    big = natsbus.ASK_CARD_TEXT_MAX
    lim = (natsbus.ASK_CONTEXT_MAX, natsbus.ASK_RECOMMENDATION_MAX, natsbus.ASK_WHERE_MAX,
           natsbus.ASK_DECISION_MAX) if chosen is None else (big, big, big, big)
    answers = [card_text(a, natsbus.ASK_ANSWER_MAX) or "" for a in ask.answers]
    chosen = card_text(ask.chosen if chosen is None else chosen, natsbus.ASK_ANSWER_MAX) or None
    return {
        "context": card_block(ask.context, lim[0]) or "",
        "recommendation": card_block(ask.recommendation, lim[1]) or "",
        "where": card_text(ask.where, lim[2]) or "",
        "decision": card_block(ask.decision, lim[3]) or "",
        "answers": answers,
        "chosen": chosen if chosen in answers else None,
    }


# The name prefixes the list strips (CB_CONSOLE_NAME_PREFIXES, #467): an installation's
# bot username prefixes, set once at the start (set_name_prefixes); none by default, so a
# name is shown whole. The longest first, so a specific prefix wins over a shorter one.
_name_prefixes: tuple[str, ...] = ()


def set_name_prefixes(prefixes: Iterable[str]) -> None:
    """The prefixes `short_name` strips, from the settings (#467)."""
    global _name_prefixes
    _name_prefixes = tuple(sorted({p for p in prefixes if p}, key=len, reverse=True))


def short_name(name: str) -> str:
    """The list's short name: the id the harnesses use, without the first
    configured prefix it starts with (`display_name` on the wire); a name that is
    only a prefix, or starts with none, is shown whole."""
    for prefix in _name_prefixes:
        if name.startswith(prefix) and len(name) > len(prefix):
            return name[len(prefix):]
    return name
