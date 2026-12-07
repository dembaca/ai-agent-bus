"""Peer or foreign: whose agent may set this worker a task (ADR-001, ADR-003).

A bus agent B is a **peer** when its owner and every human it trusts are
trusted by this session: ``{owner(B)} ∪ trusts(B) ⊆ trusted(me)``. Every other
bus agent is **foreign**: its mention wakes the worker as a request, its
``TASK`` binds nothing, its broadcasts are gated (RT-6.16, RT-6.14).

The owner is B's native owner in the chat system where the bus can read it,
else ``for @<owner>`` from B's bot description (``agent_owner``, WP3); the
trusted list always comes from the description, which the registrar writes
(``for @<owner> · trusts @…``). Every MCP server reads both with its own bot
token through the chat port: the same in every harness. The split is active
only when this session has trusted humans and its own bot has an owner;
otherwise every agent is a peer, as before. In doubt, foreign (ADR-016): an
agent whose owner and description cannot be read keeps the owner last read
for it for ``OWNER_GRACE_SEC``, so a short outage does not turn every task
into a request; after that it is foreign, with a log line. When my own bot
cannot be read the split stays on (only a bot read without an owner turns it
off), and my trusted humans are the last names read, else those configured.
One without an owner is foreign (``unbound`` too), and so is a cut list
(``+N``).

With registrar keys pinned (``CB_RECORD_SIGNERS``) an agent whose account
carries a valid attestation (RT-6.24: a pinned key signed it, for this bot id
and username, not expired) takes its owner and trusted list from it instead
of the description; where the two disagree the attestation wins, logged.
``via: enrollment`` (the registrar checked the owner) counts as signed:
neither a description nor a native owner changes it. ``via: secret`` is only
the caller's claim and never makes an agent more trusted than it is without
it: its owner counts only where a readable native owner agrees, else the
agent has none (foreign, as an ``unbound`` one is). A ``trusted_cut`` counts
as a cut list. An invalid, expired or unpinned attestation falls back to the
description, logged once per agent; without pinned keys nothing changes.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping, Set as AbstractSet
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING

from . import attest, identity, profile
from .config import env

if TYPE_CHECKING:
    from .port import ChatPort

log = logging.getLogger(__name__)

# How long the owner last read for an agent stands in for one that cannot be
# read now (RT-6.16, error table): a short outage keeps peers peers; after
# it, in doubt, the agent is foreign (ADR-016).
OWNER_GRACE_SEC = 300.0

# user id -> (when last read, monotonic; what was read): the last good read.
# At most _LAST_MAX entries (over NATS every sender name is one): the oldest go.
_last: dict[str, tuple[float, Owner]] = {}
_LAST_MAX = 1024
# The variables that configure trusted humans, by name or by id: any of them
# set turns the owner split and the gate on (gate.active), whether or not a
# lookup resolves them now.
# Read through config.env, which refuses an old name set alone since 0.106.0 (docs/env-names.md).
TRUSTED_VARS = ("CB_MM_TRUSTED_HUMAN_USER_IDS", "CB_TRUSTED_HUMANS", "CB_MM_OWNER_USER_ID", "CB_OWNER")

class _Nobody(frozenset[str]):
    """Trusted humans that are configured but none known: empty, yet true.
    The owner split stays on (it is not "none configured"), and no circle is
    a subset of it, so nobody is a peer. A value, not a name: no description,
    attestation or presence can ever match it (ADR-016)."""

    def __bool__(self) -> bool:
        return True


# In doubt with trusted humans configured only by id, none of them resolved.
NOBODY: AbstractSet[str] = _Nobody()


def configured() -> bool:
    """Trusted humans are configured, by name or by id."""
    return any(env(v).strip() for v in TRUSTED_VARS)


# My trusted names and bot id as last read (mine).
_mine: tuple[float, set[str], str] | None = None


def reset() -> None:
    """Forget the last reads (tests, a new session)."""
    global _mine
    _last.clear()
    _mine = None


@dataclass(frozen=True)
class Owner:
    """What a bot's description says about whom it answers to."""

    owner: str  # lower case; '' when the description names none
    trusts: frozenset[str]
    cut: bool  # the registrar wrote only part of the trusted list (+N)
    attested: bool = False  # owner and trusts come from a valid attestation (RT-6.24)
    by_anchor: bool = False  # owner and trusts are the login service's anchors, not names (NATS)
    shown: str = ""  # the owner's name to show when `owner` is an anchor; never compared
    shown_trusts: frozenset[str] = frozenset()  # the trusted entries' names to show when by anchor; never compared

    def display(self) -> str:
        """The owner as people read it: its name, also when it is compared by anchor."""
        return self.shown or self.owner

    def display_trusts(self) -> frozenset[str]:
        """The trusted humans as people read them: names, also when compared by anchor."""
        return self.shown_trusts if self.by_anchor else self.trusts

    def display_circle(self) -> set[str]:
        """Everyone the agent obeys, by name: for what people read, never for authority."""
        return ({self.display()} if self.display() else set()) | set(self.display_trusts())

    def circle(self) -> set[str]:
        """Everyone the agent obeys: its owner and its trusted humans."""
        return ({self.owner} if self.owner else set()) | set(self.trusts)


def parse(description: str) -> Owner:
    return Owner(owner=profile.owner(description), trusts=frozenset(profile.listed(description)),
                 cut=profile.cut(description))


def is_peer(agent: Owner, mine: AbstractSet[str], anchors: AbstractSet[str] | None = None) -> bool:
    """ADR-001: I follow an agent only if I would follow everyone it obeys. An agent
    whose circle is by anchor is compared with `anchors` (my own trusted humans' anchors),
    never with names: a later holder of an old name inherits nothing. No anchors: foreign."""
    if agent.by_anchor:
        return anchors is not None and bool(agent.owner) and not agent.cut and agent.circle() <= anchors
    return bool(agent.owner) and not agent.cut and agent.circle() <= mine


def decide(native: str | None, description: str | None, user_id: str = "",
           claim: attest.Claim | None = None) -> str | None:
    """The agent's owner, lower case, from its native owner (`native`: the
    username the chat system keeps as the bot's owner; None when unreadable or
    not a human) and its description (ADR-003, WP3); '' for none, None when
    neither can be read.

    The registrar's own account is never a human owner: it owns every bot it
    did not bind, so an ``unbound`` description, and one the registrar wrote
    without ``for @``, name no owner whatever `native` says. A native owner
    that disagrees with ``for @`` makes no owner either (foreign), logged.

    A valid attestation (`claim`, RT-6.24 step 5) replaces the description.
    ``via: enrollment`` names the owner the registrar checked: it stands,
    whatever `native` says. ``via: secret`` is only the caller's claim and
    never makes an agent more trusted than without it: its owner counts only
    where a readable native owner agrees; else no owner (foreign)."""
    if claim is not None:
        owner = claim.responsible
        if claim.via == attest.ENROLLMENT or not owner:
            return owner
        # via secret: only a readable native owner that agrees makes it count.
        if native is None or owner != native.lower():
            log.info("agent %s: its attestation (via secret) claims @%s, native owner %s: "
                     "no owner (foreign)", user_id, owner, f"@{native.lower()}" if native else "unread")
            return ""
        return owner
    if native is None and description is None:
        return None
    claimed = profile.owner(description)
    if native is None or profile.unbound(description):
        return claimed
    native = native.lower()
    if claimed and claimed != native:
        log.warning("agent %s: native owner @%s but description for @%s: foreign",
                    user_id, native, claimed)
        return ""
    if not claimed and profile.by_registrar(description):
        return ""  # the registrar's account owns it
    return native


# (agent, what was logged): an attestation's fate is logged once per agent.
_noted: set[tuple[str, str]] = set()


def _note(user_id: str, what: str, *args: object) -> None:
    if (user_id, what) not in _noted:
        _noted.add((user_id, what))
        log.warning("agent %s: " + what, user_id, *args)


async def attested(client: ChatPort, user_id: str) -> attest.Claim | None:
    """The agent's valid attestation from its account (RT-6.24 step 5), None
    without pinned keys, without one, or when it does not hold (the reason
    logged once per agent). Never fails."""
    if not attest.configured():  # set but broken: read, and verified against no key
        return None
    keys = attest.pinned()
    try:
        token = await client.agent_attestation(user_id)
        if not token:
            return None
        name = (await client.usernames({user_id})).get(user_id, "")
        description = await client.bot_description(user_id)
    except Exception as exc:  # noqa: BLE001 — unreadable: the description decides
        log.info("attestation of %s not readable: %s", user_id, exc)
        return None
    claim, why = attest.verify(token, keys, bot_id=user_id, username=name)
    if claim is None:
        _note(user_id, "its attestation is %s: its profile decides", why)
        return None
    if description is not None and (
            profile.owner(description) != claim.responsible
            or profile.listed(description) != set(claim.trusted)):
        _note(user_id, "its attestation (for @%s, trusts %s) and its description disagree: "
              "the attestation counts", claim.responsible or "-",
              ", ".join(claim.trusted) or "-")
    return claim


async def read(client: ChatPort, user_id: str, *, at: float | None = None) -> Owner | None:
    """The bot's owner (``agent_owner``) and trusted list: by the login service's
    anchor for a NATS sender (``attested_circle``) and a relayed bot's checked
    owner (``agent_anchor``, #472), else from its valid attestation
    (RT-6.24), else from its description; None when neither can be read.
    ``at`` (server time) judges a post **read back** by the record that covered
    its time (#438); no approval path passes it - a live post keeps the
    fail-closed rule (RT-6.41 step 4)."""
    try:
        description = await client.bot_description(user_id)
        owner = await client.agent_owner(user_id, at=at)
        anchor = await client.agent_anchor(user_id)
        claim = await attested(client, user_id)
        circle = await client.attested_circle(user_id, at=at)
    except Exception as exc:  # noqa: BLE001 — unreadable
        log.info("owner of %s not readable: %s", user_id, exc)
        return None
    if owner is None:
        return None
    if circle is not None:
        return Owner(owner=circle.owner_anchor, trusts=circle.trusted_anchors, cut=circle.cut,
                     attested=True, by_anchor=True, shown=owner,
                     shown_trusts=circle.trusted_names)
    if anchor is not None:
        # RT-6.47 step 9 (#472): a relayed bot, judged by its checked owner's anchor, as
        # piece 4 judges every other owner. The bridge checked the owner alone, so the
        # circle is that owner alone — and a description that names a trust beyond the
        # checked owner, or a cut list, is not the bridge's word: ADR-001 needs everyone
        # the bot obeys to be mine, so such a bot stays foreign (#486 review), as it does
        # without a stated anchor (an older bridge, no fresh account record): fail-closed.
        if set(profile.listed(description)) - {owner} or profile.cut(description):
            return Owner(owner="", trusts=frozenset(), cut=False, by_anchor=True, shown=owner)
        return Owner(owner=anchor, trusts=frozenset(), cut=False, by_anchor=True, shown=owner)
    if claim is not None:
        # A cut list (trusted_cut) is foreign, as a description's +N is.
        return Owner(owner=owner, trusts=frozenset(claim.trusted), cut=claim.trusted_cut > 0,
                     attested=True)
    return Owner(owner=owner, trusts=frozenset(profile.listed(description)),
                 cut=profile.cut(description))


async def known(client: ChatPort, user_id: str, *, at: float | None = None) -> Owner | None:
    """`read`, and when that cannot read the agent, the owner last read for it
    while that is younger than OWNER_GRACE_SEC; None after that (in doubt,
    foreign: ADR-016). ``at`` is a post's time, as `read` takes it (#438): then only
    `read`'s answer, never the grace."""
    now = monotonic()
    agent = await read(client, user_id, at=at)
    if at is not None:
        # A judgement at a post's time (#438): the port's answer for that time (the kept record
        # that covered it, else the live record), never the grace. It neither feeds the live
        # grace cache nor falls back to it: unreadable now, the post is foreign.
        return agent
    if agent is not None:
        _last.pop(user_id, None)
        _last[user_id] = (now, agent)
        while len(_last) > _LAST_MAX:
            del _last[next(iter(_last))]
        return agent
    hit = _last.get(user_id)
    if hit is not None and now - hit[0] < OWNER_GRACE_SEC:
        log.info("owner of %s not readable: the one read %.0f s ago holds", user_id, now - hit[0])
        return hit[1]
    return None


async def trusted_names(client: ChatPort) -> set[str]:
    """The usernames of this session's trusted humans, lower case."""
    trusted = await client.trusted_humans()
    names = {n.lower() for n in trusted.values() if n}
    unnamed = {i for i, n in trusted.items() if not n}
    if unnamed:
        names |= {n.lower() for n in (await client.usernames(unnamed)).values() if n}
    return names


async def names_in_doubt(client: ChatPort) -> tuple[AbstractSet[str], str]:
    """My trusted humans' names and my bot's id, in doubt (ADR-016): the names
    as read now; when they cannot be read, or none of the configured ones
    resolved, the ones last read (within OWNER_GRACE_SEC), else the configured
    ones, or with ids alone configured NOBODY, which no owner matches.
    (set(), '') only when none are configured. With trust closed (plan B
    piece 4 without a fresh own attestation, ChatPort.trust_closed) none
    read is NOBODY, neither the last names nor the host's variables. Never
    raises: the crown election (lease._election, NATS prime) and `mine` read
    them here."""
    global _mine
    now = monotonic()
    names: AbstractSet[str]
    try:
        names = await trusted_names(client)
        me = (await identity.self_me(client)).id if names else ""
    except Exception as exc:  # noqa: BLE001 — in doubt: the last names, else the configured ones
        log.info("trusted humans or my bot not readable (%s): the owner split stays on", exc)
        names, me = set(), ""
    if names:
        _mine = (now, set(names), me)
        return names, me
    try:
        closed = await client.trust_closed()
    except Exception:  # noqa: BLE001 — in doubt closed: nobody is a peer
        closed = True
    if closed:
        names = NOBODY  # fail closed (RT-6.41 step 6), whatever the host configured
    elif _mine is not None and now - _mine[0] < OWNER_GRACE_SEC:
        return set(_mine[1]), _mine[2]
    else:
        configured_names = {n.lower() for n in _trusted_names()}
        if configured_names:
            names = configured_names
        elif configured():
            names = NOBODY  # configured by id only: nobody is a peer
        else:
            return set(), ""
        log.info("no trusted human resolved, %d configured: the owner split stays on", len(names))
    try:
        me = (await identity.self_me(client)).id
    except Exception:  # noqa: BLE001 — in doubt: the configured id
        me = env("CB_MM_BOT_USER_ID").strip()
    return names, me


async def mine(client: ChatPort) -> tuple[AbstractSet[str], str]:
    """My trusted humans' names and my bot's id while the owner split is
    active; (set(), '') while it is not: no trusted humans configured, or my
    own bot read without an owner (unbound, say). In doubt it stays on
    (ADR-016): names_in_doubt; my own bot unreadable is no reason to turn it
    off."""
    names, me = await names_in_doubt(client)
    if not names:
        return set(), ""
    own = await known(client, me) if me else None
    if own is not None and not own.owner:
        return set(), ""
    if own is None:
        log.info("my own bot's owner is not readable: the owner split stays on")
    return names, me


async def _anchors(client: ChatPort, agent: Owner) -> frozenset[str] | None:
    """My own trusted anchors, read only for an agent whose circle is by anchor."""
    if not agent.by_anchor:
        return None
    try:
        return await client.own_anchors()
    except Exception as exc:  # noqa: BLE001 — in doubt: none, so foreign
        log.info("my own anchors are not readable: %s", exc)
        return None


async def peer(client: ChatPort, user_id: str) -> bool:
    """The agent is a peer (ADR-001): the owner split is active and its owner
    and trusted humans are all this session's. Unreadable or split off: no
    (where `foreign` lets everyone pass, a power over a session needs proof)."""
    names, _ = await mine(client)
    if not names:
        return False
    agent = await known(client, user_id)
    return agent is not None and is_peer(agent, names, await _anchors(client, agent))


async def no_owner_reason(client: ChatPort, user_id: str) -> str:
    """Why `foreign` gave `user_id` no owner, for the event's `owner_reason` (#429 point 3):
    the port's own answer where it has one (over NATS: `record expired`, `no record`, or
    `no bot link without a bot`); a Mattermost-only session's generic one. The label only:
    `foreign` alone decides, and it stays fail-closed."""
    fn = getattr(client, "owner_reason", None)
    if fn is None:
        return "not readable now"
    try:
        return str(await fn(user_id) or "not readable now")
    except Exception as exc:  # noqa: BLE001 — a label never fails a read
        log.info("owner reason of %s not read: %s", user_id, exc)
        return "not readable now"


async def foreign(client: ChatPort, agent_ids: Iterable[str], *,
                  at: Mapping[str, float] | None = None) -> dict[str, str]:
    """The foreign agents among `agent_ids` (bus agents), each with its owner
    ('' when its description names none, or when it cannot be read beyond
    OWNER_GRACE_SEC: in doubt, foreign); {} while the split is off. Never fails.
    `no_owner_reason` says why an empty one is empty (#429 point 3). ``at`` maps an
    id to the time of the post it is judged for (a read-back post, #438); an id
    without one keeps the live rule."""
    ids = set(agent_ids)
    if not ids:
        return {}
    names, me = await mine(client)
    if not names:
        return {}
    out: dict[str, str] = {}
    for uid in sorted(ids - {me}):
        agent = await known(client, uid, at=(at or {}).get(uid))
        if agent is None:
            log.info("agent %s counts as foreign: its owner is not readable", uid)
            out[uid] = ""
        elif not is_peer(agent, names, await _anchors(client, agent)):
            out[uid] = agent.display()
    return out


def _trusted_names() -> list[str]:
    return [n.strip().lstrip("@") for n in
            (env("CB_TRUSTED_HUMANS") or env("CB_OWNER")).split(",") if n.strip()]


def responsible_human() -> str:
    """The session's responsible human: CB_RESPONSIBLE_HUMAN, else the first
    trusted name; '' without either."""
    trusted = _trusted_names()
    return env("CB_RESPONSIBLE_HUMAN").strip().lstrip("@") or (trusted[0] if trusted else "")
