"""A home that runs over NATS (RT-6.36, ADR-014 points 3 and 16).

`NatsPort` wraps the Mattermost adapter (the BusClient) and a `natsbus.NatsBus`.
For the channels of a home named in CB_NATS_HOMES the agents' posts, threads and
reactions go over NATS, and the roster and presence (plan B piece 2, RT-6.37), DMs between
agents (piece 3), trust (piece 4, RT-6.41) and asks for people (piece 6, RT-6.11) too where
the home's switch has them on; people see the agents' posts in Mattermost only through the
bridge's copies (RT-6.44). What a piece left off keeps stays the adapter's, handed on
unchanged: people's posts and reactions arrive over the Mattermost WebSocket unless the
bridge signals the channel (see "People over NATS" below), and headers, pinned posts,
files, status and users are read there. The agents' tools do not change. The crown of the
home is the claim order on the NATS bus, its status on Mattermost only the mirror
(crown_view, claim: RT-6.38). An agent's text goes out as people will read it in the
bridge's copy: links.send's misleading-link guard and table fix (RT-6.15, #599, for_people).

Ids. A channel keeps its Mattermost id and name. A post that went over NATS has an
opaque id `n1:<channel name>:<stream sequence>` (ids.NATS_POST): it never has the
26 characters of a Mattermost id, so the two cannot be taken for each other, and
the channel and the sequence a reply or reaction needs are in it. Its author
(Post.user_id) is the sender's agent name, the last token of the subject (it holds
a "-": no Mattermost user id does); the bot's own posts carry the bot's own
Mattermost id, so the inbox, ownpost and unanswered know them as they do now.
Post.create_at is the server's time in ms. The server tells nothing back for a
publish: `post` waits for the post's own copy from the stream (its echo) to know
the id, and raises when none comes.

What goes over NATS, in a NATS home's channel: every post, but the ask for a human
(kind ask) and a post with files, which are for people and go to Mattermost. With plan B
piece 6 on in the home (`planb.on(6, home)`, RT-6.11) the ask goes over NATS too, its card,
alternatives and mentioned username as the flat props `ask_card`, `ask_answers` and `ask_to`
(ask_wire), and the bridge posts it for people with that one mention; its reminders carry
`ask_to` alike, and people's answers come back as their events (RT-6.42). With plan B
piece 7 on in a channel (`planb.on(7, channel)`, RT-6.42 step 13) a reply in a person's
Mattermost thread and a reaction on a Mattermost post go over NATS too, naming the post by its
Mattermost id (`mm_root`, `mm_ref`), only while the bridge's fresh signal names piece 7; the
bridge checks the post is in that channel and writes the reply or reaction there. The
bus's own props (`a2a`) travel as flat keys `<CB_PROPS_PREFIX>a2a_<key>`, the
agent's own `<CB_PROPS_PREFIX>…` props as they are; the agent card and anything
else are not sent with a post. The card's harness, model, task, branch and open asks
ride the agent's presence instead (`card_source`, RT-6.37), for the operator console;
the open asks go as one record on `<presence>.ask.<home>.<name>` (`ask_source`), each open
ask's full card on `<askcards>.<home>.<name>.<seq>` (`publish_cards`, #667 part 2), and each
STATS part on `<stats>.<name>` (`publish_stats`), RT-6.43.

Memory. What arrives is kept per channel, at most `memory` posts (the lowest stream
sequence goes first); `thread` (of a NATS root) and `reactions` read it;
`channel_posts`, `list_recent` and `posts_after` of a home merge it with what
Mattermost has in that channel (a person's post, an ask, a BYE), sorted by time, and
`member_channels` gives a home's newest NATS post beside Mattermost's. What came while the
session was away comes back over the bus at its next connection (`since`); what fell
out of the memory does not. A reply whose root is a post
of another channel is dropped; one whose root is not in the memory keeps that root's id in
its own channel (RT-6.22 step 7, #430), so it stays in its thread; a
reaction to a post not known is ignored. Reactions are kept by (post, emoji,
sender); an unreaction removes the reaction of its own sender only.

The bridge's copies (RT-6.36 step 4). The central bridge (services/bridge) mirrors every
NATS post and reaction of the home into its Mattermost channel with one bot, which
CB_MM_BRIDGE_BOT names, or under each agent's own bot `<bot prefix><NATS agent name>`, the
prefix named by the bridge's signal for the home (`bridge_prefix`, RT-6.42 step 7). This
session has those posts from NATS already, so in its NATS home it drops the copies from
Mattermost: from the events (MergedEvents) and from the merged reads (channel_posts,
list_recent, posts_after; there only a copy of a NATS post the session has). A copy is a
post with `<prefix>nats_id` naming a post of this home AND either by the bridge bot, or by
the bot account named the bot prefix plus the NATS sender of that very post (the session
has the post; while it does not, the copy is kept). A reaction is a copy when it is the
bridge bot's or that of a bot named the bot prefix plus a NATS sender of the home's posts
or reactions the session has (they react only on their copies; a reaction has no props to
check). Anyone else's post with that prop is kept: a forged prop hides nobody, and an agent
bot's copy hides only that agent's own post. Only in the session's NATS home: in any other channel, and for a session that
reads the home on Mattermost alone, the copy is the only one. `thread` of a Mattermost root
keeps them: a person's reply to a copy is read with it, and nothing there is twice.

Owner (RT-6.37). A NATS sender's owner is the one its presence subject names
(`<presence>.<owner>.<name>`), which the login service pins by the credential's one
presence permission, as it pins the sender (natsbus.owner_of_token); `agent_owner`
says it, and "" while there is none, so such a sender is foreign for every
session that splits peers from foreign agents (its TASK is a request, owners.py). Its
trusted list is empty: only its owner counts. Its presence is the NATS one, fresh by
the server's clock. Its crown flag (`a2a_crown`) is dropped: the crown over NATS comes
from the claims, later.

Trust. Nothing an agent sends over NATS is from a human or an approval (a person's event
comes on `<bus>.hu`, below). The post carries the
sender's agent name as author, which is no trusted human's id (the trusted ids are
Mattermost's), no owner's and no mandate holder's; an author without a "-" in its
name is dropped. Text and props claim nothing: the server never reads them for
trust (gate.py, mandate.py, owners.py go by the author's id).

People over NATS (RT-6.42). The central bridge carries people's posts and reactions in a
bound channel on `<bus>.hu.<channel>.<anchor>` (natsbus.PersonEvent). Per channel the home,
each guest and the lobby, while a fresh signal of the bridge names it (`people_switched`),
this session takes that channel's people from NATS only and drops Mattermost's events of
people there (`skip`: a post or reaction by an account that is no bot, not a webhook or
system post); without one it reads them on Mattermost as before, and NATS's are dropped.
When the signal runs out, Mattermost is read from the channel's last people event on
(`check_people`). With plan B piece 11 on for the channel (`planb.on(11, channel)`, RT-6.42
step 12) nothing of its people is read on Mattermost, whatever the signal: no catch-up, and
Mattermost's events of people there are dropped as while switched; without a fresh signal its
people are not heard until the bridge carries the channel again, and bus_info says so
(`people_unheard`). Both sides may deliver one event at a switch: a key held for an hour
drops the second (a post's Mattermost id; a reaction's id, emoji, sender and kind, cleared
by the opposite kind; on Mattermost's side the sender is the account's anchor by the login
service's record). A person's post keeps its Mattermost id (`mm`), so replies and reactions
go to Mattermost as before; its root is the NATS post its `root` names when that is in the
memory, else `mm_root`. Its author is `hu:<anchor>` (person_id; `hu:-` for every account
bound to nobody), never a Mattermost account or an agent: trusted when the anchor is one of
the session's own attested trusted anchors (trusted_humans adds them), and an approval only
with a fresh approver record besides (may_approve); with plan B piece 4 on, the trusted anchor
alone approves, as the bridge carried the post under it only for an account whose binding the
login service proved (RT-6.41 step 6, #266). Direct messages and other bots stay on
Mattermost.

A NATS home that cannot start (no login, a NameMismatch) is reported in the log and
every send raises: it never falls back to Mattermost. A start that fails for a
reason that may pass (the server not reachable, the login or Mattermost not ready) is
tried again with backoff. Whatever NATS does, Mattermost's events keep flowing
(MergedEvents): a NATS error is logged and its side opens again when the bus is back.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hmac
import json
import logging
import re
from pathlib import Path
import secrets
import time
import weakref
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from datetime import datetime, timezone
from functools import partial
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Protocol, cast

from . import a2a, config, files, identity, lease, links, natsbus, natsfiles, owners, planb, session_file, startstage
from . import requests as bridge_requests
from .buserror import BusError
from .events import ChatEvent, EventSource, EventStream, MembershipEvent, PostEvent, ReactionEvent
from .ids import _ID, MIRROR_PROP, NATS_POST, dm_seq
from .natsbus import is_nats_user as is_nats_user  # natsbus's since #599, as before here too
from .model import BusNotFound, Channel, FileInfo, Post, Reaction, Thread, UnreadChannel
from .natsbus import (
    BOT_RE,
    DM_SINCE,
    Attestation,
    Event,
    NameMismatch,
    NatsBus,
    NatsBusError,
    NatsSettings,
    clean_why,
    closed_text,
)
from .port import AttestedCircle

if TYPE_CHECKING:
    from .compose import BusClient

log = logging.getLogger(__name__)

DEFAULT_MEMORY = 2000  # posts kept per channel
MAX_REACTIONS = 64  # distinct (emoji, sender) per post
MAX_QUEUE = 10_000  # events a subscriber or a merged stream holds
MAX_UNHEARD_PEOPLE = 200  # a person's events kept while no inbox listens (#450)
UNHEARD_PEOPLE_MS = 24 * 3600 * 1000  # and handed over at most a day after them
START_RETRY_SEC = 1.0  # first wait of a start that failed; doubles up to START_RETRY_MAX_SEC
START_RETRY_MAX_SEC = 30.0
CLAIM_ECHO_SEC = 2.0  # how long a claim waits for its own copy (RT-6.38)
ECHO_WAIT_SEC = 10.0  # how long a send waits for its own copy from the stream
_NOTE = "a2a_"  # after the props prefix: the bus's own note, flat
_NONCE = "nats_nonce"  # after the props prefix: tells a post its own copy
_ROOT = "nats_root"  # after the props prefix: the NATS post a Mattermost post answers
_NATS_ID = MIRROR_PROP  # after the props prefix: the NATS post the bridge's copy mirrors (RT-6.36 step 4)
# Plan B piece 6 (RT-6.11): an ask over NATS carries its card, its alternatives and the one person it
# mentions as flat props after the props prefix; the bridge posts the card and keeps that one mention.
_ASK_CARD = "ask_card"  # the ask's attachments (its card, a debug card after it) as JSON text
_DEBUG_CARD = "debug_card"  # a post's debug card (RT-6.31 step 5), when it is no ask, as JSON text
_ASK_ANSWERS = "ask_answers"  # the alternatives by position as JSON text (props.ask_answers)
_ASK_TO = "ask_to"  # the username the ask or its reminder mentions first: the one mention kept
_MENTION_HEAD = re.compile(r"@([A-Za-z0-9._-]+)")
BRIDGE_TTL_SEC = 300.0  # how long "CB_MM_BRIDGE_BOT is no bot account" holds before it is read again
COPY_READ_CAP = 1000  # Mattermost's most posts in one read after a time: a read this long may be cut
COPY_SETTLE_SEC = 5.0  # a copy younger than this is not passed by the count (a replica may lag)
ASK_AT_SLACK_SEC = 2.0  # an open ask's time against its post's in the memory (plan B piece 6)
ASK_PIECE = 6  # plan B's piece of asks to humans and their answers (RT-6.11 step 7)
REPLY_PIECE = 7  # plan B's piece of replies and reactions to a person's post (RT-6.42 step 13)
FILES_PIECE = 8  # plan B's piece of files over the bridge (RT-6.23, RT-6.33)
MM_WHERE_MAX = 10_000  # Mattermost posts whose channel the session remembers (plan B piece 7)
RELAY_NAMES_MAX = 1000  # bot ids whose username a relayed DM stated (RT-6.47)
MM_REACTORS_MAX = 1000  # senders per channel of reactions on Mattermost posts (plan B piece 7)
PERSON = "hu:"  # the author id of a person over NATS: PERSON + anchor (RT-6.42)
PEOPLE_KEY_SEC = 3600.0  # how long a person's event key drops its repeat (RT-6.42 step 9)
PEOPLE_KEYS_MAX = 100_000  # keys held at most; the oldest go first
PEOPLE_CHECK_SEC = 10.0  # how often the bridge's signals are looked at (RT-6.42 step 9)
UNAPPROVED_SEC = 86400.0  # how long the reads remember an event without approver: an ask's 24 h
PEOPLE_MARGIN_MS = 60_000  # the catch-up on Mattermost reads this much before the last people event
PERMISSION_PIECE = 10  # plan B's piece of permission prompts by DM over the bridge (RT-6.13 step 7)
PEOPLE_PIECE = 11  # plan B's piece of people's events where no bridge signal is fresh (RT-6.42 step 12)
# People's history through the bridge (plan B piece 5b, RT-6.42 step 11): the bridge answers
# the oldest `limit` posts from `since` on, so a read of the newest posts asks for a full page
# and walks forward with `next` while `more`.
HISTORY_LIMIT = 200  # the bridge's most posts one answer part carries (history.MaxPosts)
HISTORY_PAGES = 5  # how many pages one read walks at most
HISTORY_MAX_AGE_MS = 14 * 24 * 60 * 60 * 1000  # the bridge reads back 14 days at most
HISTORY_MARGIN_MS = 60_000  # inside that bound, so the bridge's clock never refuses the first read
# A whole window (posts_after: the task and roster reads) is read newest first, one Mattermost
# page per request (#457); an older bridge refuses the key, and the read walks forward as before
# until it is asked again after HISTORY_NEWEST_RETRY_SEC.
HISTORY_NEWEST_RETRY_SEC = 3600.0
# An older bridge's strict decode refuses the key: Go's `json: unknown field "newest"`, matched
# by its two parts so a rewording of either side of the message still falls back.
_NO_NEWEST = ("unknown field", '"newest"')
REPLAY_TRIES = 3  # how often the replay of one outage is asked of the bridge at most (RT-6.42 step 12)
REPLAY_SEEN_MAX = 5000  # people's events the replay remembers by count, not time (RT-6.42 step 12)
MM_CHANNEL_MAX = 10_000  # Mattermost post ids whose channel is kept for thread and reactions



def _handover_of(got: tuple[str, str, float] | None, now: float, me: str, standing: Sequence[str],
                 pending: Callable[[str], bool]) -> tuple[tuple[str, str, float] | None, str]:
    """RT-6.38 step 12: (the handover that counts, the holder that handed back to this session).
    A recorded handover younger than HANDOVER_SEC counts when its holder and its taker stand and
    the taker's take is pending; the holder that named the taker must stand too, as any holder
    does (a peer by its login record, step 2): the bus recorded it by the raw claim order alone
    (#478's read). handed_by (ADR-007 amendment 2 point 3): the holder of a young one naming this
    session, standing, whether or not its take is pending: its server takes a hand-back only from
    the agent its own record says the crown moved to (crownmove.went_to), '' otherwise."""
    if got is None or not (now - got[2] < natsbus.HANDOVER_SEC and got[0] in standing):
        return None, ""
    handed_by = got[0] if got[1] == me else ""
    return (got if got[1] in standing and pending(got[1]) else None), handed_by


def _awaited_of(got: tuple[str, str, float] | None, now: float, standing: Sequence[str], within: bool,
                last_claim: Callable[[str], float]) -> str:
    """#618 (RT-6.38 step 12, RT-6.6): the taker a release named whose take has not landed yet: the
    handover is young (HANDOVER_SEC) and within its bound (two crown beats from the release), its
    holder and taker stand, and the taker has made no claim since the release. It holds the view
    until its take lands (then _handover_of counts the handover), or, should it never take, until
    the bound ends and the claim order decides again; '' otherwise. Before, the claim order named a
    third agent in that gap, which acted as the 👑 for up to a minute (#618)."""
    if got is None or not within or not (now - got[2] < natsbus.HANDOVER_SEC):
        return ""
    taker = got[1]
    # a claim at the release's very time counts as one since it, as the bridge reads it (#618 nit)
    if got[0] not in standing or taker not in standing or last_claim(taker) >= got[2]:
        return ""
    return taker


def _view_holder(standing: Sequence[str], handover: tuple[str, str, float] | None, within: bool,
                 awaited: str = "") -> str:
    """RT-6.38 step 12, RT-6.6 (#588, #593): the view's holder. While a handover counts (_handover_of) and
    `within` its bound (NatsPort._crown_handover: younger than two crown beats, 2 × CB_CROWN_BEAT_SEC by
    the server's time, counted from the later of the release claim and the taker's take claim), it is
    the taker, from the release on, before the claims ahead of it step aside; otherwise the first of the
    claim order. The bound ends a split with a server that recorded no handover (it read the release
    claim in a replay): after two beats every view is the claim order again, while the handover still
    makes the claims ahead of the taker step aside. The taker's take stays live by the claim order's own
    rule for a holder: standing needs a presence younger than PRESENCE_FRESH_SEC (not bye or offline),
    pending a take claim younger than TAKE_PENDING_SEC; a taker past either falls back to the claim
    order in the next view."""
    if handover is not None and within:
        return handover[1]
    if awaited:
        return awaited  # #618: the named taker, until its take lands or the bound ends
    return standing[0] if standing else ""


# #856: how long a thread lookup waits between rounds of "not this channel" answers, while the
# bridge may not have read this session's membership yet.
THREAD_RETRY_SEC = (0.5, 1.0, 2.0, 4.0)
# #856: how long the first thread lookup of a session waits for its own membership and its bot
# record to be there; with the retries it stays within requests.HISTORY_SEC (35 s).
THREAD_READY_SEC = 20.0
# #856: the bridge's code for a transient "not yet" (the owner's binding pending): asked again.
PENDING_CODE = "pending"


class NatsPortError(Exception):
    """A NATS operation of the port failed. The text never holds content, a token
    or a seed."""


class NatsPortRefusal(NatsPortError, BusError):
    """A refusal of the port whose text the bus wrote (`buserror`): shown as written (#408)."""


class _EchoLost(NatsPortError):
    """The post was published, but its own copy (its echo) did not come back in time: it is
    on the bus, its id is not known."""


class _HistoryError(Exception):
    """The bridge's history answer does not hold together: the read stays empty."""


class BusLike(Protocol):
    """What the port needs of a natsbus.NatsBus (a fake in the unit tests)."""

    @property
    def name(self) -> str: ...

    @property
    def connected(self) -> bool: ...

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def post(self, channel: str, text: str, root: int | None = None,
                   props: dict[str, natsbus.Prop] | None = None,
                   files: Iterable[str] = ()) -> None: ...

    async def react(self, channel: str, ref: int, emoji: str) -> None: ...

    async def unreact(self, channel: str, ref: int, emoji: str) -> None: ...

    async def post_mm(self, channel: str, text: str, mm_root: str,
                      props: dict[str, natsbus.Prop] | None = None,
                      files: Iterable[str] = ()) -> None: ...

    async def react_mm(self, channel: str, mm_ref: str, emoji: str, remove: bool = False) -> None: ...

    async def dm(self, recipient: str, text: str, root: int | None = None,
                 props: dict[str, natsbus.Prop] | None = None) -> None: ...

    def dm_of(self, agent: str) -> bool: ...

    def dm_lane_of(self, agent: str) -> bool: ...

    def home_of(self, agent: str) -> str | None: ...

    def goal_record(self, home: str) -> dict[str, Any] | None: ...

    dm_source: Callable[[], bool] | None  # plan B piece 3: the home's DM switch, in the presence
    shown_source: Callable[[], Mapping[str, Any] | None] | None  # plan B piece 9: the status

    def presence_soon(self) -> None: ...

    def notice_teller(self, agent: str) -> str: ...

    def owner_of(self, agent: str) -> str: ...

    def anchor_of(self, agent: str) -> str: ...

    def attestation_of(self, agent: str) -> Attestation | None: ...
    def attestations_of(self, agent: str) -> list[Attestation]: ...
    def attestation_covering(self, agent: str, at: float) -> Attestation | None: ...
    def attestation_known(self, agent: str) -> bool: ...
    def records_on(self) -> bool: ...

    def presence_of(self, agent: str) -> str: ...

    def people_switched(self, channel: str) -> bool: ...

    def bridge_prefix(self, channel: str) -> str: ...

    def recorded_bot(self, username: str) -> str: ...

    def bridge_pieces(self, channel: str) -> frozenset[int]: ...

    def channel_ids(self) -> dict[str, str] | None: ...

    def closed_homes(self) -> tuple[natsbus.ClosedHome, ...]: ...

    async def wait_channel_ids(self, timeout: float) -> dict[str, str] | None: ...

    def anchor_of_account(self, account: str) -> str: ...

    def approver(self, anchor: str) -> bool: ...

    def bound_accounts(self) -> dict[str, str]: ...

    def link_bot(self, bot_id: str, username: str = "") -> None: ...

    def bot_of(self, agent: str) -> str: ...

    def bot_record(self, agent: str) -> natsbus.BotRecord | None: ...

    def bot_records(self) -> dict[str, natsbus.BotRecord]: ...

    def recorded_agent(self, bot_id: str) -> natsbus.BotRecord | None: ...

    def card_of(self, agent: str) -> natsbus.PresenceCard: ...

    def member_names(self, channel: str) -> list[str]: ...

    def account_person(self, account: str) -> tuple[str, str] | None: ...

    def accounts_of(self, anchor: str) -> list[str]: ...

    @property
    def synced(self) -> bool: ...

    def is_member(self, channel: str, agent: str) -> bool: ...

    def claimed(self, channel: str, agent: str) -> bool: ...

    def presence_snapshot(self) -> dict[str, tuple[float, str]]: ...

    def asks_changed(self) -> None: ...

    def card_cut(self, ask: str) -> bool: ...

    async def publish_stats(self, body: bytes) -> None: ...

    async def member(self, channel: str) -> None: ...

    async def claim(self, channel: str, take: bool = False, to: str = "") -> None: ...

    def claim_info(self, channel: str) -> dict[str, tuple[int, float]]: ...

    def claim_flags(self, channel: str) -> dict[str, tuple[bool, str]]: ...

    def handover(self, channel: str) -> tuple[str, str, float] | None: ...

    def own_echo_age(self) -> float: ...

    def own_echo_proof_age(self) -> float: ...

    @property
    def server_now(self) -> float: ...


def post_id(channel: str, seq: int) -> str:
    return f"n1:{channel}:{seq}"


def parse_post_id(value: str) -> tuple[str, int] | None:
    """(channel name, stream sequence) of a NATS post id, None for any other."""
    m = NATS_POST.fullmatch(value or "")
    return (m["channel"], int(m["seq"])) if m else None


def dm_post_id(seq: int) -> str:
    """A direct message's id (plan B piece 3): a DM has no channel, so its id says so
    (`n1:@dm:<stream sequence>`) and no channel's post can carry it."""
    return post_id(DM_SINCE, seq)


def parse_dm_id(value: str) -> int | None:
    """The stream sequence of a direct message's id (`n1:@dm:<seq>`), None for any other."""
    return dm_seq(value)


# How long a bot id that a presence states and Mattermost lacks is not asked again (bot_rows,
# #402): the adapter's PEER_TTL_SEC for the bots it reads by name (client.py, not imported here).
NO_BOT_TTL_SEC = 60.0


def person_id(anchor: str) -> str:
    """The author id of a person over NATS (RT-6.42): never a Mattermost id or an agent name."""
    return PERSON + anchor


# A person's answer from the operator console (RT-6.11 step 8, #285).
CONSOLE = "console"  # its `via`; a chat reaction has none
CHAT = "chat"  # a person's reaction in the chat, carried by the bridge, in _answered
NOT_OWN_ASK = "no open ask of this session"  # every session of the home hears an answer: DEBUG
REPEAT = "the same answer again"  # a person's repeat of their last answer, the console part of it
MAX_ANSWERED_ASKS = 512  # asks whose answerers are remembered (_answered), the oldest forgotten


def _answer_key(emoji: str) -> str:
    """What an answer reaction says, for telling a repeat from a change (RT-6.11 step 8): yes or
    no (👍, ✅, 👎 …, asks.answer_of), or the alternative a keycap picks."""
    answer = a2a.answer_of(emoji)
    return answer.value if answer is not None else f"choice {a2a.choice_of(emoji)}"


def console_emoji(choice: str, answers: int) -> str | None:
    """The reaction a console answer's `choice` stands for on an ask with `answers` answers, as
    the chat offers them (asks.marks): go or no for none or two (👍 and 👎), A to D for three or
    four, by position (the keycaps); None for a choice the chat would not offer there."""
    if choice in ("go", "no"):
        return a2a.console_reaction(choice) if answers in (0, 2) else None
    i = "ABCD".find(choice) if len(choice) == 1 else -1
    return a2a.console_reaction(choice) if answers in (3, 4) and 0 <= i < answers else None


def is_person(user_id: str) -> bool:
    return user_id.startswith(PERSON)


def _remember(keys: OrderedDict[tuple[str, ...], float], key: tuple[str, ...]) -> None:
    """Hold `key` as judged now: at most PEOPLE_KEYS_MAX keys, none older than UNAPPROVED_SEC."""
    now = time.monotonic()
    while keys and (len(keys) >= PEOPLE_KEYS_MAX or next(iter(keys.values())) < now - UNAPPROVED_SEC):
        keys.popitem(last=False)
    keys[key] = now
    keys.move_to_end(key)


class _Keys:
    """The keys of people's events this session delivered (RT-6.42 step 9), each for
    PEOPLE_KEY_SEC by the monotonic clock, at most PEOPLE_KEYS_MAX."""

    def __init__(self, ttl: float = PEOPLE_KEY_SEC) -> None:
        self._ttl = ttl
        self._at: OrderedDict[tuple[str, ...], float] = OrderedDict()

    def take(self, key: tuple[str, ...]) -> bool:
        """True for a key not held (now held), False for one held: a repeat."""
        now = time.monotonic()
        while self._at and (len(self._at) >= PEOPLE_KEYS_MAX or next(iter(self._at.values())) < now - self._ttl):
            self._at.popitem(last=False)
        if key in self._at:
            return False
        self._at[key] = now
        return True

    def drop(self, key: tuple[str, ...]) -> None:
        """Give a key back: its event was not delivered after all."""
        self._at.pop(key, None)

    def held(self, key: tuple[str, ...]) -> bool:
        """Whether a key is held now, without taking it."""
        at = self._at.get(key)
        return at is not None and at >= time.monotonic() - self._ttl

    def take_reaction(self, kind: str, mm: str, emoji: str, sender: str) -> bool:
        """A reaction's or unreaction's key; the opposite kind's is cleared, so a reaction
        taken back and given again counts again."""
        other = "unreaction" if kind == "reaction" else "reaction"
        self._at.pop((other, mm, emoji, sender), None)
        return self.take((kind, mm, emoji, sender))


def _scalar(v: object) -> bool:
    return isinstance(v, str | int | float | bool)


def _text(raw: Mapping[str, Any], key: str) -> str:
    """A string field of a bridge answer, "" when it is missing or of another type."""
    value = raw.get(key)
    return value if isinstance(value, str) else ""


def for_people(message: str) -> str:
    """A text an agent sends over NATS as people read it in the bridge's copy (RT-6.15, #599):
    the bot path's guard (client.post's links.send), odd links written out and a blank line
    before a table. No permalink base: a post id stays as written, since a NATS post has no
    Mattermost permalink."""
    return links.send(message, post_url="")


def wire_props(props: Mapping[str, Any] | None, prefix: str) -> dict[str, natsbus.Prop]:
    """The props a post sends over NATS: the bus's note (`a2a`) as flat keys
    `<prefix>a2a_<key>`, the agent's own `<prefix>…` keys as they are, nothing else."""
    out: dict[str, natsbus.Prop] = {}
    for k, v in (props or {}).items():
        if k == "a2a" and isinstance(v, Mapping):
            out.update({f"{prefix}{_NOTE}{nk}": nv for nk, nv in v.items() if _scalar(nv)})
        elif isinstance(k, str) and k.startswith(prefix) and _scalar(v):
            out[k] = v
    return out


def debug_wire(props: Mapping[str, Any] | None, prefix: str) -> dict[str, natsbus.Prop]:
    """RT-6.31 step 5 (#608): the debug card of a post that is no ask, as `debug_card` (JSON text
    of the one grey card), which the bridge posts in grey under its copy; {} without one. An ask's
    rides in its `ask_card` after the ask's own (ask_wire)."""
    cards = (props or {}).get("attachments")
    found = [c for c in cards if a2a.is_debug(c)] if isinstance(cards, list) else []
    if not found:
        return {}
    (card,) = links.card_texts(found[-1:], for_people)
    return {f"{prefix}{_DEBUG_CARD}": json.dumps(card, ensure_ascii=False, separators=(",", ":"))}


def ask_wire(props: Mapping[str, Any] | None, message: str, prefix: str) -> dict[str, natsbus.Prop]:
    """Plan B piece 6 (RT-6.11): what an ask or its reminder adds to its NATS props: the card
    (`attachments`) and the alternatives (`ask_answers`) as JSON text, and the username its first
    line mentions first (the ask's `@<human>`), which the bridge alone turns into a mention."""
    out: dict[str, natsbus.Prop] = {}
    cards = (props or {}).get("attachments")
    if isinstance(cards, list) and cards:
        # The card's texts are read by people as the bot path's are (RT-6.15 step 6, #599).
        out[f"{prefix}{_ASK_CARD}"] = json.dumps(links.card_texts(cards, for_people), ensure_ascii=False, separators=(",", ":"))
    answers = (props or {}).get("ask_answers")
    if isinstance(answers, list) and answers:
        out[f"{prefix}{_ASK_ANSWERS}"] = json.dumps(answers, ensure_ascii=False, separators=(",", ":"))
    if m := _MENTION_HEAD.search(message.split("\n", 1)[0]):
        out[f"{prefix}{_ASK_TO}"] = m.group(1)
    return out


def _json_list(value: object) -> list[Any] | None:
    if not isinstance(value, str):
        return None
    try:
        got = json.loads(value)
    except ValueError:
        return None
    return got if isinstance(got, list) else None


def read_props(wire: Mapping[str, natsbus.Prop], prefix: str, asks: bool = False) -> dict[str, Any]:
    """The inverse: props as a Mattermost post carries them, the note under `a2a`; with `asks`
    (plan B piece 6 on in the post's home), on a post of kind ask, its card and alternatives
    (ask_wire) back as `attachments` and `ask_answers`, data only (a2a.ask_card), as a reader of
    the Mattermost post had them."""
    note_prefix = f"{prefix}{_NOTE}"
    note = {k[len(note_prefix):]: v for k, v in wire.items() if k.startswith(note_prefix)}
    out: dict[str, Any] = {k: v for k, v in wire.items() if not k.startswith(note_prefix)}
    if note:
        out["a2a"] = note
    if asks and note.get("kind") == a2a.ASK and f"{prefix}{_ASK_CARD}" in out:
        cards = _json_list(out.pop(f"{prefix}{_ASK_CARD}"))
        if cards and all(isinstance(c, Mapping) for c in cards):
            out["attachments"] = cards
        answers = _json_list(out.pop(f"{prefix}{_ASK_ANSWERS}", None))
        if answers and all(isinstance(a, str) for a in answers):
            out["ask_answers"] = answers
    return out


def _notice_file(uid: str) -> Path:
    from .session_file import state_dir, state_key

    return state_dir() / f"notice-{state_key(uid)}.env"


def _since_from_read_mark(uid: str, channels: set[str]) -> dict[str, tuple[int, int]]:
    """The hand-over cursor a killed session left (#213): the read mark's NATS lane
    (`read-<uid>.env`, `<channel id>:nats`) holds the last post HANDED to the agent,
    `n1:<channel name>:<seq>`. That channel's sequence and the post's server time (ms, the
    mark's `at`) go into the first CONNECT; a channel the session no longer reads is
    ignored, and so is a sequence past 2^63-1 (the hello's `since` is a map of uint64).
    The DMs have a lane of their own (`watermark.DM_LANE`, RT-6.36 step 7): a direct message
    has no channel, so its mark is keyed on `@dm` and its id is `n1:@dm:<seq>`. Its cursor
    reaches the bus under the same key, so a DM that came while the session was away is
    delivered once after the restart (never further back than the stream's 14 days)."""
    from . import watermark

    out: dict[str, tuple[int, int]] = {}
    if not uid:
        return out
    for key, mark in watermark.read(uid).items():
        if key == watermark.DM_LANE:
            seq = dm_seq(mark.post_id or "")
            if seq is not None and 0 < seq < 1 << 63 and mark.at > 0:
                out[DM_SINCE] = (seq, mark.at)
            continue
        if not key.endswith(watermark.NATS_LANE):
            continue
        parsed = NATS_POST.fullmatch(mark.post_id or "")
        if parsed is None or parsed.group("channel") not in channels:
            continue
        seq = int(parsed.group("seq"))
        if 0 < seq < 1 << 63 and mark.at > 0:
            out[parsed.group("channel")] = (seq, mark.at)
    return out


CHANNEL_RECORD_WAIT_SEC = 20.0  # how long resolve waits for the credential's channel record (piece 1)
SWITCH_WAIT_SEC = 20.0  # how long the start waits for the bus to have read plan B's switches
NOTICE_KEY_MAX = 64  # notices remembered as told, per server
NOTICE_SAME_SEC = 30 * 60.0  # the block: the same kind, id and verdict is one DM


def _notice_repeat(seen: dict[tuple[str, str, str], float], key: tuple[str, str, str], now: float,
                   window: float = NOTICE_SAME_SEC) -> bool:
    """Whether this kind, id and verdict was told within the window (then no DM)."""
    at = seen.get(key)
    return at is not None and now - at < window


def _notice_read(uid: str) -> dict[str, float]:
    """The notices this server told before a restart: "<kind>:<id>" -> iat."""
    try:
        text = _notice_file(uid).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    out: dict[str, float] = {}
    for line in text.splitlines():
        k, _, v = line.rpartition("=")
        try:
            out[k] = float(v)
        except ValueError:
            continue
    return out


def _notice_told(uid: str, key: str) -> float:
    """The iat this server told for that kind and id (0 for none), never in the
    future: a skewed value must not silence every later notice."""
    return min(_notice_read(uid).get(key, 0.0), time.time())


def _notice_mark(uid: str, key: str, iat: float) -> None:
    """Remember that this kind and id was told, so a restarted server does not tell
    it again. Per kind and id: one copy must not hide another."""
    from .session_file import write_private

    marks = _notice_read(uid)
    marks[key] = min(iat, time.time())
    if len(marks) > NOTICE_KEY_MAX:
        for k in sorted(marks, key=marks.__getitem__)[: len(marks) - NOTICE_KEY_MAX]:
            del marks[k]
    try:
        write_private(_notice_file(uid), "".join(f"{k}={int(v)}\n" for k, v in sorted(marks.items())))
    except OSError as exc:
        # The DM is out; a restart may repeat it, which the log says.
        log.warning("login notice: the told mark was not written: %s", type(exc).__name__)




# The goal record's optional fields (the bridge's `omitempty`, goal.go): the bridge drops them
# when empty, so a sent "" or [] or 0 is the stored record's absence (RT-6.46 step 2).
_GOAL_OPTIONAL = ("repo", "why", "start", "estimate", "steps")  # why: a paused goal's reason (#785)
_STEP_OPTIONAL = ("weight", "who", "links")


def _kept_goals(goals: Any) -> Any:
    """`goals` as the bridge stores them, for the write's read-back: the optional fields that
    are empty dropped, and the estimate without `by`/`at`, which the bridge writes itself (the
    sender and its time). Anything not a list of goals is returned as it is."""
    if not isinstance(goals, list):
        return goals
    return [_kept_goal(g) if isinstance(g, dict) else g for g in goals]


def _kept_goal(g: dict[str, Any]) -> dict[str, Any]:
    # The estimate is a pointer in Go: only an absent or null one is dropped, and an object,
    # also `{}`, is stored with its `percent` (no omitempty, so 0 when not sent).
    g = {k: v for k, v in g.items()
         if not (k in _GOAL_OPTIONAL and (v is None if k == "estimate" else not v))}
    est = g.get("estimate")
    if isinstance(est, dict):
        est = {k: v for k, v in est.items() if k not in ("by", "at") and not (k == "end" and not v)}
        est.setdefault("percent", 0)
        g["estimate"] = est
    steps = g.get("steps")
    if isinstance(steps, list):
        g["steps"] = [_kept_step(s) for s in steps]
    return g


def _kept_step(s: Any) -> Any:
    return {k: v for k, v in s.items() if not (k in _STEP_OPTIONAL and not v)} if isinstance(s, dict) else s


class NatsPort:
    """The chat port of a session with a home over NATS (module docstring). Members
    not defined here are the Mattermost adapter's (`__getattr__`)."""

    def __init__(self, inner: BusClient, settings: NatsSettings, homes: Iterable[str], *,
                 memory: int = DEFAULT_MEMORY, echo_wait: float = ECHO_WAIT_SEC,
                 bus_options: Mapping[str, Any] | None = None, bridge_bot: str = "",
                 session: str = "", session_pending: bool = False) -> None:
        self.inner = inner
        self._thread_ready_waited = False  # #856: the first thread lookup waited for the bridge
        # CB_MM_BRIDGE_BOT: the bot the bridge mirrors NATS with (RT-6.36 step 4); "" drops only the
        # copies under the agents' own bots (the bot prefix of the bridge's signal, _bot_prefix).
        self._bridge_bot = bridge_bot.strip().lstrip("@").lower()
        # The session's own part of the name (#163): set only when the host key is
        # shared, so two sessions of one owner are two agents. session_pending: not taken yet
        # (settle_session), since the session it names is known only after the handshake.
        self._session = session
        self._session_pending = session_pending and not session
        self._bridge_id: str | None = None  # its Mattermost id, read once (_bridge)
        self._bridge_none_at = 0.0  # monotonic time it was found to be no bot account
        self._highest: dict[str, int] = {}  # channel -> the highest stream sequence received
        self._s = settings
        self._homes = tuple(sorted({h.strip().lower() for h in homes if h.strip()}))
        if not self._homes:
            raise ValueError("a NatsPort needs a home")
        self._memory = max(1, memory)
        self._echo_wait = echo_wait
        self._bus_options = dict(bus_options or {})
        self._bus: BusLike | None = None
        self._fatal: NatsPortError | None = None
        self._ungranted_told: Any = None  # the bus whose ungranted channels were told (#825)
        self._home_refused = ""  # why the credential does not grant the session's own home (#825)
        self._up = False  # the bus is started: once it is synced the switch can be read
        # Plan B piece 14a (RT-6.18 step 13, RT-6.10 step 8): the session may be fully switched and
        # has no bot yet, so the bus starts without one (nobot.deferrable); compose sets it.
        self.bot_deferred = False
        self._ids: dict[str, str] | None = None  # channel name -> Mattermost id
        self._ids_shut: frozenset[str] = frozenset()  # the closed homes left out of _ids (RT-6.50 step 8)
        # Plan B piece 12 (RT-6.22 step 7): the guests and the lobby switched to NATS whose id the
        # channel record does not name, latched with _ids: not reachable, never Mattermost; and
        # the Mattermost ids those are known by (the bot's memberships), whose events are dropped.
        self._closed12: frozenset[str] = frozenset()
        self._closed_read: frozenset[str] = frozenset()
        self._closed_ids: set[str] = set()
        self._resolving = asyncio.Lock()
        self._history_lock = asyncio.Lock()  # one history request at a time: the bridge answers busy to two
        self._no_newest_at: float | None = None  # when an older bridge refused the newest read (#457)
        self._posts: dict[str, OrderedDict[int, Post]] = {}  # channel -> seq -> post
        self._where: dict[int, str] = {}  # seq -> channel (stream sequences are global)
        self._reacts: dict[int, dict[tuple[str, str], int]] = {}  # seq -> (emoji, sender) -> ms
        # RT-6.11 step 8: each person's last answer to an open ask and how it came (CONSOLE or
        # CHAT), by (ask id, its time) -> anchor; at most MAX_ANSWERED_ASKS asks, held in memory
        # for the session's life. The ask's time keeps a new ask under a reused number apart.
        self._answered: OrderedDict[tuple[str, int], dict[str, tuple[str, str]]] = OrderedDict()
        self._answer_drops = natsbus.DropLog(log)  # once a minute per reason and home (RT-6.11 step 8)
        self._children: dict[str, set[int]] = {}  # root post id -> seqs of its replies (the count of _shown)
        self._echoes: dict[str, tuple[str, asyncio.Future[Post]]] = {}  # nonce -> (channel, future)
        self._subs: list[asyncio.Queue[ChatEvent | NatsPortError | None]] = []
        self._dropped = 0  # events a full subscriber's queue lost
        self._capped = 0  # reactions dropped at MAX_REACTIONS
        self._names: AbstractSet[str] | None = None  # this session's trusted humans, read by prime (RT-6.38)
        self._notice_recent: dict[tuple[str, str, str], float] = {}  # (kind, id, verdict) -> monotonic
        self._ambiguous: set[str] = set()  # link tags that fit more than one fresh name (RT-6.37)
        self._no_bot: dict[str, float] = {}  # bot id -> monotonic: a presence's bot Mattermost lacks (bot_rows)
        self._own_missing = False  # plan B piece 4: the missing own attestation was logged
        self._crown_unread = ""  # who lacks a usable record while the crown is unknown, logged (#397)
        self._crown_why = ""  # why the last crown_view was unknown for the records, '' otherwise (#397)
        # People over NATS (RT-6.42)
        self._keys = _Keys()
        self._person_names: dict[str, str] = {}  # person id -> the name the bridge last showed
        self._mm_post_channel: OrderedDict[str, str] = OrderedDict()  # Mattermost post id -> channel name
        # Plan B piece 6: people's replies in the thread of a NATS post (an ask's), by Mattermost id
        self._person_replies: OrderedDict[str, Post] = OrderedDict()
        # Plan B piece 7: the channel of a Mattermost post the session saw (a person's post over
        # NATS, or any post from Mattermost), "" for a channel not over NATS; and per channel the
        # NATS senders of reactions on Mattermost posts, whose own bots' copies are the bridge's
        self._mm_where: OrderedDict[str, str] = OrderedDict()
        self._mm_reactors: dict[str, set[str]] = {}
        # RT-6.47: the bot ids a relayed DM named, so a bot-less session can show and answer it,
        # and the bot description the bridge stated, for the owner's rule
        self._relay_names: dict[str, str] = {}
        self._relay_descriptions: dict[str, str] = {}
        self._relay_owners: dict[str, str] = {}  # bot id -> the owner the bridge checked (RT-6.47)
        self._relay_anchors: dict[str, str] = {}  # bot id -> the checked owner's anchor (#472)
        self._people_ids: dict[str, str] = {}  # channel name -> Mattermost id, for the bus's channels
        self._people_miss: dict[str, float] = {}  # channel name -> monotonic time its id was not readable
        self._switched: set[str] = set()  # channels whose people came over NATS at the last look
        self._people_at: dict[str, int] = {}  # channel -> ms of its last people event over NATS
        # channel -> ms of the newest person's post delivered over NATS: without a bot the
        # unread rows' Mattermost lane (#450), which no Mattermost read dates.
        self._people_post_at: dict[str, int] = {}
        # A person's posts and reactions delivered while no inbox listens (before the first
        # wait_for_events, or after one closed without reading them): handed to the next
        # subscriber. The backfill cannot be relied on for them, its read goes to the bridge's
        # history, which may refuse it (#450).
        self._unheard_people: list[PostEvent | ReactionEvent] = []
        self._catching_up: set[asyncio.Task[None]] = set()
        self._owed: dict[str, int] = {}  # channel -> start of a catch-up that failed: tried again
        self._no_catch_up: set[str] = set()  # channels a bot-less session skipped the catch-up of, logged
        # Plan B piece 11: channel -> its last people event over NATS when its people stopped being
        # heard (no fresh signal, nothing read on Mattermost); the start of the way back's catch-up
        self._unheard: dict[str, int] = {}
        # ... and the replay of that gap through the bridge's history once the signal is back
        # (RT-6.42 step 12): channel -> (the `since` it reads from, the tries left) while one is
        # owed (a failed read, the rest after the page cap, a gap while one runs); one task per
        # channel; the people's events delivered (live or replayed), by count, so a gap longer
        # than the keys' hour reads its margin without repeating the last event before it; and
        # the session's start, before which nothing is read.
        self._replay_owed: dict[str, tuple[int, int]] = {}
        self._replaying: dict[str, asyncio.Task[None]] = {}
        self._replay_seen: OrderedDict[tuple[str, ...], None] = OrderedDict()
        self._born_ms = int(time.time() * 1000)
        # Events that came over NATS from a person without a fresh approver record, judged as
        # they came, for the reads (`unapproved`): key -> monotonic time, kept as long as an ask
        self._unapproved: OrderedDict[tuple[str, ...], float] = OrderedDict()
        # ... and those judged with one: plan B piece 4 judges every other event of a bound
        # Mattermost account at the read, by that account's record then (`unapproved`)
        self._approved: OrderedDict[tuple[str, ...], float] = OrderedDict()
        self._watch: asyncio.Task[None] | None = None
        self._homes_task: asyncio.Task[None] | None = None  # #825: the grant check after the start
        # The HELLO card's data the presence carries (RT-6.37, ADR-015); the MCP server sets
        # it, read at every presence the bus sends. None:
        # no card's data. Called with the home's channel id (home_id), so that the last post
        # it states is one in the home (RT-6.37 step 6).
        self.card_source: Callable[[str], natsbus.PresenceCard | None] | None = None
        # The work channel's id, read at start; '' until then or when it could not be read.
        self.home_id = ""
        # The open asks for the ask record on `<presence>.ask.<home>.<name>` (RT-6.43 step 5);
        # set like card_source, read at every check of the bus. None: no record.
        self.ask_source: Callable[[], list[natsbus.OpenAsk]] | None = None
        # Plan B piece 6: the server's mention check (text -> text), run with the Mattermost
        # adapter on a post that goes to Mattermost while asks go over NATS (_for_mattermost).
        self.unmention: Callable[[Any, str], Awaitable[str]] | None = None
        # Plan B piece 10 (RT-6.13 step 7): a person's direct message carried by the bridge,
        # (anchor, message), for the permission relay's verdict; nothing else reads the lane.
        self.on_permission: Callable[[str, natsbus.PersonMessage], Awaitable[None]] | None = None
        self._piece10_seen = False  # piece 10 read on once in this session (permission_undecided)
        # The adapter's guest list leaves the lobby out by this port's id of it (piece 12).
        if hasattr(inner, "lobby_lookup"):
            inner.lobby_lookup = self.lobby_channel_id

    def __getattr__(self, name: str) -> Any:
        if name in ("inner", "__setstate__"):
            raise AttributeError(name)
        return getattr(self.inner, name)

# --- lifecycle ---------------------------------------------------------------
    @property
    def homes(self) -> tuple[str, ...]:
        return self._homes

    @property
    def bus_attached(self) -> bool:
        return self._bus is not None and self._fatal is None

    @property
    def bus_connected(self) -> bool:
        return self._bus is not None and self._fatal is None and self._bus.connected

    @property
    def failure(self) -> NatsPortError | None:
        return self._fatal

    def use_bus(self, bus: BusLike) -> None:
        """The bus this port sends and reads by (start makes one)."""
        self._bus = bus
        bus.dm_source = self._dm_on  # plan B piece 3: the home's DM switch, stated in its presence
        bus.shown_source = lease.presence_shown  # plan B piece 9: None while the switch is off
        self._up = True  # the caller brings it up

    def _dm_on(self) -> bool:
        """Whether this home runs plan B's agent DMs over NATS (piece 3): `planb.on(3, home)`,
        off while the switch (piece 1) is not there. Stated in every presence this agent
        sends, and read on every send of a DM and every DM event; a switch that cannot be read
        counts as off, so nothing leaves Mattermost by doubt."""
        try:
            return bool(self._s.home) and bool(planb.on(3, self._s.home))
        except Exception as exc:  # noqa: BLE001 — in doubt off: agent DMs stay on Mattermost
            log.info("nats: the DM switch was not read (%s): agent DMs stay on Mattermost",
                     type(exc).__name__)
            return False

    def settle_session(self, keep: bool, wait: float = 0.0) -> None:
        """Take the session's own part of the name, once (#163, RT-6.2 step 9): the kept one
        (session_file.nonce) when `keep`, that is once the client named itself and its roots
        came; else one of its own, kept nowhere, never another session's. `wait`: how long
        the lock beside the nonce file is waited for (session_file.NONCE_LOCK_WAIT_SEC); it
        sleeps, so the server calls it in a thread."""
        if not self._session_pending:
            return
        self._session_pending = False
        self._session = session_file.nonce(wait=wait) if keep else session_file.fresh_nonce()

    async def start(self, login: natsbus.LoginLike, owner: str | None = None) -> None:
        """Resolve the homes' channels, then start the bus as the login's owner
        (the access token's preferred_username unless `owner` is given). Waits for
        the login's approval. A failure that waiting does not cure (_final: a
        NameMismatch, wrong settings, a ConfigError of the login, a login the human
        declined or the wrong human approved) is logged, kept (every send then
        raises) and raised; any other (Mattermost, the login or the NATS server not
        ready, an answer that does not decode) is logged and tried again with backoff."""
        if self._bus is not None:
            return
        self.settle_session(False)  # not settled by the server: a part of its own, not kept
        delay = START_RETRY_SEC
        while True:
            try:
                # The channel ids are read after the bus is up (below): plan B's switch for
                # them (piece 1) is read from the bus's records (planb.known).
                if owner is None:
                    owner = await _owner_of(login)
                # #213: the cursor a killed session left is the read mark's NATS lane — the
                # last post it HANDED to the agent, never one merely queued. The login service
                # restarts each consumer after it, so a post still in the queue when the process
                # died is delivered again (at least once for that one, read once by the mark).
                # Nothing is written or deleted here: the mark outlives a bye (the next server
                # of a kept bot sends it, and the consumer it recreates replays the absence).
                bot = await self._bot_id()
                # Plan B piece 14c-2b: no bot (yet, piece 14a's deferred start): the read mark
                # is keyed by the session's NATS name (RT-6.2 step 9), the name this bus gets.
                key = bot if BOT_RE.fullmatch(bot) else "" if bot else self._name_before(login, owner)
                since = (_since_from_read_mark(key, {self._s.home, *self._asked_extra()} - {""})
                         if key else {})
                bus = NatsBus(self._s, login, owner, self._on_event, on_fatal=self._on_fatal,
                              on_person=self._on_person, on_notice=self._on_notice,
                              session=self._session, since=since, **self._bus_options)
                self._bus = bus
                bus.on_person_gap = self._person_gap
                bus.on_person_dm = self._on_person_dm  # plan B piece 10 (RT-6.13 step 7)
                bus.on_relay_dm = self._on_relay_dm  # RT-6.47: a DM the bridge relayed
                bus.on_answer = self._on_console_answer  # a person's answer from the console (RT-6.11 step 8)
                bus.card_source = self._card
                bus.dm_source = self._dm_on  # plan B piece 3: stated in every presence
                bus.shown_source = lease.presence_shown  # plan B piece 9: None while it is off
                bus.ask_source = self._asks
                try:
                    if bot or not self.bot_deferred:  # piece 14a: no bot yet, linked once registered
                        bus.link_bot(bot, await self._bot_name())
                except ValueError:
                    # A bot id that is no Mattermost user id (a bad CB_MM_BOT_USER_ID): the NATS
                    # home still starts, only without a link between bot and NATS name.
                    log.warning("nats: the bot id is not a Mattermost user id: starting without a link")
                await bus.start()
                try:  # a start that fails from here stops its bus: the retry starts the only one
                    self._up = True
                    await self._wait_switch()
                    if self._piece1():
                        await self.resolve()  # the channel record of the credential (RT-6.39 step 6)
                        work = self.inner.work_channel_name.lower()
                        if not self.home_id and work in self._homes:
                            self.home_id = (await self.resolve()).get(work, "")
                    else:  # the switch is read now (or counts as off): Mattermost's ids as before
                        await self.resolve()
                        if not self.home_id:
                            await self._read_home_id()
                except BaseException:
                    await bus.stop()
                    raise
                lease.use_nats_link(partial(_tag_of, bus))
                await self._announce_membership(bus)
                await self._theft_load()
                if self._closed12:
                    await self._closed_by_name()  # their Mattermost ids, whose events are dropped
                self._guests_moved()
                self._watch = asyncio.create_task(self._watch_people())
                startstage.clear("nats")
                self._homes_task = asyncio.create_task(self._check_homes_when_read(bus))
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — final, or it may pass: again
                if _final(exc):
                    self.fail(exc)
                    startstage.report("nats", f"the bus did not start: {_describe(exc)}",
                                      "check the bus URL and your network, then restart the session")
                    raise
                self._bus = None
                self._up = False
                log.warning("nats: the home %s did not start (%s), trying again in %.0f s",
                            ", ".join(self._homes), _describe(exc), delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, START_RETRY_MAX_SEC)

    def _asks(self) -> list[natsbus.OpenAsk]:
        """The open asks for the bus's next ask record: ask_source's, read now."""
        return self.ask_source() if self.ask_source is not None else []

    def asks_changed(self) -> None:
        """An ask was posted, answered or ended: the bus publishes its record now (RT-6.43)."""
        changed = getattr(self._bus, "asks_changed", None)  # a test's bus may have none
        if changed is not None:
            changed()

    async def publish_stats(self, body: bytes) -> None:
        """One STATS part on `<stats>.<name>` (RT-6.43 step 7); raises when it was not sent
        (no bus yet, or the server refused it), so stats keeps it for the next part."""
        await self._require().publish_stats(body)

    def _card(self) -> natsbus.PresenceCard | None:
        """The card's data for the bus's next presence: card_source's, read now."""
        return self.card_source(self.home_id) if self.card_source is not None else None

    async def _read_home_id(self) -> None:
        """home_id: the work channel's id, for the last post the presence states (RT-6.37
        step 6). Never raises: unread, the presence states no last post."""
        try:
            self.home_id = await self.work_channel_id()
        except Exception as exc:  # noqa: BLE001 — a card's field, never a reason not to start
            log.info("nats: the home's id not read (%s): no last post in the presence",
                     type(exc).__name__)

    async def work_channel_id(self) -> str:
        """The work channel's id: the adapter's (Mattermost, or the id CB_MM_PROJECT_CHANNEL_ID
        or CB_MM_CHANNEL_ID names), as before; without a Mattermost bot (identity.bot_less, plan B
        piece 14c-2a) the channel directory's (piece 1, RT-6.39 step 6), no Mattermost call."""
        if not identity.bot_less(self):
            return str(await self.inner.work_channel_id())
        got = await self._directory_id(self.inner.work_channel_name.strip().lstrip("~").lower())
        self.home_id = self.home_id or got
        return got

    def _name_before(self, login: Any, owner: str) -> str:
        """The NATS name the bus about to start will have (NatsBus.name, natsbus.agent_name),
        when it is a state key (session_file.key_ok); '' when it cannot be told."""
        from .session_file import key_ok

        try:
            name = natsbus.agent_name(owner, login.nkey().public_key, self._s.name_prefix,
                                      session=self._session)
        except Exception as exc:  # noqa: BLE001 — no cursor, as without a read mark
            log.debug("nats: no name for the hand-over cursor: %s", type(exc).__name__)
            return ""
        return name if key_ok(name) else ""

    async def _bot_id(self) -> str:
        """The Mattermost user id of the bot, as lease._user_id resolves it."""
        inner: Any = self.inner
        if inner.session:
            return str(inner.session.user_id)
        if self.bot_deferred and not getattr(inner, "token", None):
            return ""  # plan B piece 14a: no bot yet, maybe none at all (nobot.py)
        return config.env("CB_MM_BOT_USER_ID") or (await inner.get_me()).id

    NOT_READ = "the plan B records are not read yet"

    def bot_needed(self) -> str:
        """Plan B piece 14a (RT-6.18 step 13, RT-6.10 step 8): '' when this session needs no
        Mattermost bot, else why it does. None is needed only when every channel of the session -
        the home, each guest, the lobby - runs over NATS on this bus with every piece of the
        flip on (1 to 13, `nobot.ALL_PIECES`; later switches such as 15, the file ids, do not
        count) in its record. The STATS never need a bot: they go on NATS alone (#542). Read from the login service's records as this bus
        holds them (`planb_pieces`: a stale record reads as none), never from the environment;
        only once the bus is up, connected and has read the presence replay (synced), else
        NOT_READ. Never raises for a missing reading: that answers a reason."""
        from . import nobot

        bus = self._live()
        if not self._up or bus is None or not bus.connected or not getattr(bus, "synced", False):
            return self.NOT_READ
        pieces_of = getattr(bus, "planb_pieces", None)
        if pieces_of is None:
            return "this bus reads no plan B records"
        on_nats = set(getattr(bus, "channels", ()))
        chans = nobot.session_channels(self.inner)
        if not chans:
            return "the session names no channel"
        # #428: a channel the session asks for, listed for NATS, and the credential does not
        # grant has no plan B record at all, so "piece 1 is off" would name the wrong cause: say
        # it was not granted, and for the lobby name the setting that decides it.
        ids = getattr(bus, "channel_ids", None)
        granted = ids() if callable(ids) else None
        lobby = (getattr(self.inner, "channel_name", "") or "").strip().lstrip("~").lower()
        for ch in self._open(chans):
            if ch not in on_nats:
                return f"~{ch} does not run over NATS"
            if granted is not None and ch not in granted:
                return self._not_granted(ch, lobby)
            missing = nobot.ALL_PIECES - pieces_of(ch)
            if missing:
                return f"plan B piece {min(missing)} is off in ~{ch}"
        return ""

    def ungranted(self) -> list[dict[str, Any]]:
        """The session's channels (home, guests, lobby) listed for NATS that the credential does
        not grant (#428, #825): {channel, why, own}; `own` is the session's own home. A closed
        home (RT-6.50 step 8) is left out; [] while the bus is not up and synced or reads no
        channel record."""
        bus = self._live()
        if not self._up or bus is None or not bus.connected or not getattr(bus, "synced", False):
            return []
        ids = getattr(bus, "channel_ids", None)
        granted = ids() if callable(ids) else None
        if granted is None:
            return []
        on_nats = set(getattr(bus, "channels", ()))
        lobby = self._s.lobby_channel.strip().lstrip("~").lower() if self._s.lobby else ""
        own = self._s.home.strip().lstrip("~").lower()
        # the session's channels as its settings name them: the homes, the guests, the lobby
        names = [*self._homes, *self._s.guests, *([lobby] if lobby else [])]
        return [{"channel": ch, "why": self._not_granted(ch, lobby), "own": ch == own}
                for ch in self._open(list(dict.fromkeys(n.strip().lstrip("~").lower() for n in names if n)))
                if ch in on_nats and ch not in granted]

    def home_refused(self) -> str:
        """Why the session's own home is not granted, '' when it is (bus_info's `reason`)."""
        return self._home_refused

    async def _check_homes_when_read(self, bus: Any) -> None:
        """#825: once the credential's channel record is read and the bus is synced, tell which
        channel it does not grant, without waiting for a bus_info call (the own home not granted
        then keeps the session off). Gives up quietly after about 40 s."""
        try:
            await bus.wait_channel_ids(30.0)
            for _ in range(20):
                if getattr(bus, "synced", False):
                    break
                await asyncio.sleep(0.5)
            self.check_homes()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — a diagnostic, never a failure
            log.debug("nats: the granted channels were not checked (%s)", type(exc).__name__)

    def check_homes(self) -> None:
        """Once per synced bus: say to the person which channel of the session the credential
        did not grant, or clear the stage (#825, RT-6.10 step 8). Does nothing before the bus is
        up and synced, and no second time for the same bus. Never raises."""
        bus = self._live()
        if (not self._up or bus is None or not bus.connected or not getattr(bus, "synced", False)
                or self._ungranted_told is bus):
            return
        ids = getattr(bus, "channel_ids", None)
        if not callable(ids) or ids() is None:
            return  # the credential's channel record is not read yet
        try:
            self._tell_ungranted(bus)
        except Exception as exc:  # noqa: BLE001 — a diagnostic, never a failure
            log.debug("nats: the granted channels were not checked (%s)", type(exc).__name__)

    def _tell_ungranted(self, bus: Any) -> None:
        self._ungranted_told = bus
        missing = self.ungranted()
        own = [m for m in missing if m["own"]]
        if own:
            startstage.report("home", own[0]["why"], "make or join it on the console's Homes page, "
                              "or take it out of CB_MM_PROJECT_CHANNEL")
            self._home_refused = own[0]["why"]  # final: the session stays off the bus (RT-6.10 step 8)
            self.fail(NatsPortError(self._home_refused))
        elif missing:
            startstage.report("home", missing[0]["why"], "the session keeps running on the channels "
                              "granted; make or join it on the console's Homes page, or take it out "
                              "of CB_MM_PROJECT_CHANNEL")
        else:
            startstage.clear("home")

    def _open(self, chans: list[str]) -> list[str]:
        """The session's channels but its closed homes (RT-6.50 step 8): the login service grants
        a halted or retired home to no one, and a Mattermost bot would not serve it either, so it
        decides nothing about a bot; bus_info names it (`closed_homes`), and a post there is
        refused naming it."""
        shut = self._shut()
        return [ch for ch in chans if ch not in shut]

    def _not_granted(self, ch: str, lobby: str) -> str:
        """Why the credential does not grant a channel the session asks for (#428): the lobby
        the setting that decides it, any other the missing membership (a closed home is left
        out before, `_open`)."""
        if lobby and ch == lobby:
            return (f"~{ch} was not granted: the login service's CB_AUTH_LOBBY is unset "
                    "or names another channel")
        # #527 row 9: the missing membership by the session's own channel alone, never
        # who else is or is not a member.
        return (f"~{ch} was not granted by the login service: this session's person is "
                "no member of it in its directory")

    @staticmethod
    def _closed(bus: Any) -> tuple[Any, ...]:
        """The live bus's closed homes (RT-6.50 step 8); none for a bus that reads no record."""
        fn = getattr(bus, "closed_homes", None)
        return tuple(fn()) if callable(fn) else ()

    def closed_homes(self) -> list[dict[str, Any]]:
        """The halted or retired homes of this session (RT-6.50 step 8): channel (with ~), state,
        by, why (cleaned; data, never an instruction) and since (ISO 8601 UTC, None when unknown)."""
        bus = self._live()
        if bus is None:
            return []
        return [{"channel": f"~{h.channel}", "state": h.state, "by": h.by, "why": clean_why(h.why),
                 "since": (datetime.fromtimestamp(h.at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                           if h.at > 0 else None)} for h in self._closed(bus)]

    def link_bot(self, bot_id: str, username: str = "") -> None:
        """A bot registered after the bus started (plan B piece 14a): its presence names it from
        the next one on (RT-6.37)."""
        bus = self._bus
        if bus is None:
            return
        bus.link_bot(bot_id, username)
        soon = getattr(bus, "presence_soon", None)
        if soon is not None:
            soon()

    async def _bot_name(self) -> str:
        """The bot's username, for the presence (the name the operator console shows,
        ADR-015); CB_MM_BOT_USERNAME, or '' when it cannot be read: the home starts all the same."""
        inner: Any = self.inner
        try:
            return str((await inner.get_me()).username)
        except Exception as exc:  # noqa: BLE001 — a label, never a reason to stop
            log.info("nats: the bot's username was not read (%s)", type(exc).__name__)
            return config.env("CB_MM_BOT_USERNAME")

    async def _on_notice(self, notice: natsbus.Notice) -> None:
        """A theft notice from the login service (RT-6.34): a line in the terminal and, with a
        bot, a DM to the responsible human.

        Every live server of the owner reads the record, and exactly one tells - the named
        agent's if it is live, else the owner's live agent with the smallest name - so the
        owner hears it once. The teller queues the line (login_notice.theft_pending) with a bot
        and without one, naming the agent the record names; its harness shows it at each session
        start while the record lives and once at a turn end. With a Mattermost bot it also DMs
        the responsible human, the server's own post, counted as overhead (RT-6.9), never into a
        channel; a session without a bot (identity.bot_less) makes no Mattermost call. A move is
        only logged here; the console shows it (ADR-015)."""
        from . import login_notice, stats
        from .owners import responsible_human

        if notice.verdict != "copied":
            # A move is a report (the console and the log); only a copy is told here.
            log.info("login notice: a move on %s (%s), reported only", notice.kind, notice.network)
            return
        bus = self._bus
        if bus is None:
            return
        teller = bus.notice_teller(notice.agent)
        if teller != bus.name:
            # One teller: the named agent's server, else the smallest live name (RT-6.34).
            log.info("login notice: %s tells it", teller)
            return
        # The state key (the bot's id, without a bot the NATS name): the told mark and the
        # pending lines are kept under it; none known, nothing is kept (never notice-.env).
        try:
            me = await identity.self_key(self)
        except Exception as exc:  # noqa: BLE001 — no key: the line in memory, no told mark, no DM
            log.info("login notice: the session's key was not read (%s)", type(exc).__name__)
            me = ""
        me = me if session_file.key_ok(me) else ""
        agent = notice.agent
        if not agent:
            try:
                agent = await identity.self_name(self)
            except Exception:  # noqa: BLE001 — a label
                agent = ""
        try:  # the line is in addition: whatever happens to it, the DM below still goes out
            if login_notice.theft_pending(agent, notice.kind,
                                          login_notice.theft_key(notice.kind, notice.sid, notice.iat),
                                          notice.iat, notice.exp, state=me):
                log.warning("login notice: the terminal warning is queued (%s, %s)",
                            notice.kind, notice.network)
        except Exception as exc:  # noqa: BLE001 — the DM is the tell with a bot (review of #362)
            log.warning("login notice: the terminal warning was not queued (%s)", type(exc).__name__)
        if identity.bot_less(self):
            # No Mattermost bot: the terminal line is the tell (plan B piece 14c), no DM.
            log.info("login notice: no bot, the terminal line only")
            return
        if not me:
            # No key, no told mark: a DM now would go out again at every restart (the consumer
            # replays the last record), so none, as before; the terminal line is queued above
            # (review of #362).
            log.info("login notice: no state key, no DM")
            return
        who = responsible_human()
        try:
            key = f"{notice.kind}:{notice.sid}"
            if notice.iat <= _notice_told(me, key):
                # Told before a restart: the consumer replays the last record.
                log.info("login notice: already told (iat %d)", int(notice.iat))
                return
            # A second copy of the same kind and id within the block is the same
            # theft: one DM, not one per record.
            seen = (notice.kind, notice.sid, notice.verdict)
            now = time.monotonic()
            if _notice_repeat(self._notice_recent, seen, now):
                log.info("login notice: %s %s already told within %d s", notice.kind, notice.verdict,
                         int(NOTICE_SAME_SEC))
                return
            if not who:
                log.info("login notice: no responsible human to tell")
                return
            trusted = await self.trusted_humans()
            # a Mattermost account only: a person over NATS (hu:<anchor>) has no DM
            uid = next((i for i, n in trusted.items()
                        if n and n.lower() == who.lower() and _ID.fullmatch(i)), None)
            uid = uid or await self.human_id(who)
            if not uid:
                log.info("login notice: %s is not found in the chat", who)
                return
            text = login_notice.notice_text(agent or await self._bot_name() or "the agent", notice.kind)
            stats.record("post", chars=len(text), w="other")
            await self.post(text, channel_id=await self.direct_channel_with(uid))
            _notice_mark(me, key, notice.iat)
            self._notice_recent[seen] = now
            while len(self._notice_recent) > NOTICE_KEY_MAX:
                self._notice_recent.pop(next(iter(self._notice_recent)))
            log.warning("login notice: told %s by DM (%s, %s)", who, notice.kind, notice.network)
        except Exception as exc:  # noqa: BLE001 — the next notice tries again
            log.warning("login notice: the DM to %s failed: %s", who, exc)

    async def _theft_load(self) -> None:
        """The terminal warnings a server before a restart kept (RT-6.34): queued again, so the
        next session start or turn end shows them while their record lives."""
        from . import login_notice

        try:
            me = await identity.self_key(self)
        except Exception:  # noqa: BLE001 — no key: nothing was kept under one
            return
        if session_file.key_ok(me) and (n := login_notice.theft_load(me)):
            log.warning("login notice: %d pending terminal warning(s) kept from before", n)


    async def _announce_membership(self, bus: BusLike) -> None:
        """Tell the bus to announce this session's membership of every channel it asked
        for (the NATS homes, the guests, the lobby): the signal of whereabouts (RT-6.37).
        The bus does it once it is synced, every 6 h and after each reconnect. The crown
        claim is another subject and is not made here."""
        # Plan B piece 12: a guest or the lobby only while it runs over NATS (RT-6.22 step 7);
        # one that stays on Mattermost is announced nowhere, as before the hello asked for it.
        try:
            for ch in self._channels():
                await bus.member(ch)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("nats: announcing the membership failed: %s", type(exc).__name__)

    def fail(self, why: BaseException | str) -> None:
        """The homes cannot run over NATS: logged once, sends raise from now on."""
        text = why if isinstance(why, str) else _describe(why)
        self._fatal = NatsPortError(f"the NATS home {', '.join(self._homes)} is down: {text}; "
                                    "nothing is sent over Mattermost instead")
        log.error("%s", self._fatal)
        self._tell(self._fatal)

    async def _on_fatal(self, exc: NatsBusError) -> None:
        self.fail(exc)

    async def stop(self) -> None:
        if self._bus is not None:
            lease.use_nats_link(None)  # a stopped bus links nothing any more
        bus, self._bus = self._bus, None
        for t in [*self._catching_up, *([self._watch] if self._watch is not None else []),
                  *([self._homes_task] if self._homes_task is not None else [])]:
            t.cancel()
        self._watch = None
        self._tell(None)
        if bus is not None:
            try:
                await bus.stop()
            except Exception as exc:  # noqa: BLE001 — going away anyway, but not silently
                log.warning("nats: stopping the bus failed: %s", type(exc).__name__)

    def _require(self) -> BusLike:
        if self._fatal is not None:
            raise self._fatal
        if self._bus is None:
            raise NatsPortError(f"the NATS home {', '.join(self._homes)} is not up yet "
                                "(waiting for the login); nothing is sent over Mattermost instead")
        return self._bus

    def subscribe(self) -> asyncio.Queue[ChatEvent | NatsPortError | None]:
        q: asyncio.Queue[ChatEvent | NatsPortError | None] = asyncio.Queue(MAX_QUEUE)
        floor = int(time.time() * 1000) - UNHEARD_PEOPLE_MS  # a day back, as the backfill reads
        for ev in self._unheard_people:  # the inbox drops what its backfill read too (_seen_ids)
            if _event_ms(ev) >= floor:
                q.put_nowait(ev)
        self._unheard_people.clear()
        self._subs.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[ChatEvent | NatsPortError | None]) -> None:
        with contextlib.suppress(ValueError):
            self._subs.remove(q)
        if not self._subs:
            # A person's events the closing inbox did not read (a first wait cancelled before its
            # stream read them) wait for the next one (#450). Only when the last one closes: the
            # port has one subscriber at a time (NatsEvents; MergedEvents closes before it opens),
            # so with two the first one's unread events would go with its queue.
            unread: list[PostEvent | ReactionEvent] = []
            while not q.empty():
                ev = q.get_nowait()
                if (isinstance(ev, PostEvent) and is_person(ev.post.user_id)) or (
                        isinstance(ev, ReactionEvent) and is_person(ev.reaction.user_id)):
                    unread.append(ev)
            self._unheard_people[:0] = unread
            del self._unheard_people[:-MAX_UNHEARD_PEOPLE]
        self._lost(_put_last(q, None))

    def _tell_person(self, event: PostEvent | ReactionEvent) -> None:
        """A person's event: to the subscribers, or kept for the next one while none listens."""
        if not self._subs:
            self._unheard_people.append(event)
            del self._unheard_people[:-MAX_UNHEARD_PEOPLE]
        self._tell(event)

    def _tell(self, item: ChatEvent | NatsPortError | None) -> None:
        for q in list(self._subs):
            if item is None or isinstance(item, NatsPortError):
                self._lost(_put_last(q, item))  # the end and the failure always get through
                continue
            try:
                q.put_nowait(item)
            except asyncio.QueueFull:
                self._lost(1)

    def _lost(self, n: int) -> None:
        """Count events a full subscriber's queue lost; the log says so once per 1000."""
        for _ in range(n):
            self._dropped += 1
            if self._dropped % 1000 == 1:
                log.warning("nats: a subscriber's queue is full (%d): events dropped (%d so far)",
                            MAX_QUEUE, self._dropped)

    # --- the channels ------------------------------------------------------------
    def _asked_extra(self) -> list[str]:
        """The guests and the lobby the bus asked the login service for, no home (compose,
        plan B piece 12)."""
        wanted = [*self._s.guests, *([self._s.lobby_channel] if self._s.lobby else [])]
        return [ch for ch in dict.fromkeys(wanted) if ch and ch not in self._homes]

    def _extra_ids(self) -> dict[str, str]:
        """The guests and the lobby that run over NATS (plan B piece 12, RT-6.22 step 7), by
        name, with the directory's id; none until the channels are resolved once the switch is
        read (latched with them)."""
        ids = self._ids or {}
        return {ch: cid for ch, cid in ids.items() if ch not in self._homes}

    def _channels(self) -> list[str]:
        """The channels this session reads and writes over NATS: the homes, then the guests
        and the lobby of piece 12."""
        return [*self._homes, *sorted(self._extra_ids())]

    def _guests_moved(self) -> None:
        """After the start resolved a guest or the lobby onto NATS (piece 12): the adapter's
        guest list is read again and the inbox told, as for a membership change (RT-6.22 step 1),
        so its wake rules count the directory's ids."""
        if not self._extra_ids() and not self._closed12:
            return
        log.info("nats: plan B piece 12: ~%s over NATS%s",
                 ", ~".join(sorted(self._extra_ids())) or "-",
                 f"; ~{', ~'.join(sorted(self._closed12))} not reachable (no id in the channel record)"
                 if self._closed12 else "")
        with contextlib.suppress(Exception):
            self.inner.forget_guests()
        bot = identity.key_now(self)  # the bot, without one the NATS name (piece 14c-2a)
        if bot:
            self._tell(MembershipEvent(user_ids=(bot,), name="planb_piece12"))

    def _named12(self, name: str | None) -> str | None:
        """The directory's id of a guest or the lobby that runs over NATS (piece 12), by name;
        None for any other channel. Raises NatsPortError for one switched on whose id the
        channel record does not name: it is not reachable, and Mattermost is not asked."""
        if not name or self._ids is None:
            return None
        n = name.strip().lstrip("~").lower()
        if n in self._homes:
            return None
        if n in self._closed12:
            raise NatsPortError(f"~{n} runs over NATS (plan B piece 12), but the channel record of "
                                "the login service holds no id for it: not reachable, nothing sent")
        return self._extra_ids().get(n)

    async def get_channel_id(self, channel_name: str | None = None,
                             team_name: str | None = None) -> str:
        """The adapter's, but a guest or the lobby over NATS (piece 12) by the directory's id.
        Without a Mattermost bot (identity.bot_less, plan B gate 6, RT-6.22 step 7) the
        session's homes too come from the directory (resolve), as in get_channel, so the
        channels the bus watches (homes.watched_channel_ids, RT-6.2 step 1) need no Mattermost
        call; any other name, or a team_name, is NotFound without one."""
        cid = self._named12(channel_name) if not team_name else None
        if cid:
            return cid
        if identity.bot_less(self):
            n = (channel_name or self.inner.work_channel_name).strip().lstrip("~").lower()
            known = {} if team_name else await self.resolve()
            if n in known:
                return known[n]
            raise BusNotFound("the channel is no channel of this session over NATS, and without a "
                              "Mattermost bot no other channel is looked up")
        return await self.inner.get_channel_id(channel_name, team_name)

    async def join_channel(self, channel_name: str) -> str:
        """A guest or the lobby over NATS (piece 12): its id, and nothing joined in Mattermost;
        the login service's grant is the membership."""
        cid = self._named12(channel_name)
        if cid:
            return cid
        return await self.inner.join_channel(channel_name)

    async def get_channel(self, channel_id: str) -> Channel:
        # Without a Mattermost bot (plan B piece 14c-2b) the homes too come from the directory;
        # any other channel is Mattermost's and fails with the no-bot text.
        known = await self.resolve() if identity.bot_less(self) else self._extra_ids()
        for ch, cid in known.items():
            if cid == channel_id:
                return Channel(id=cid, name=ch, type="O")
        return await self.inner.get_channel(channel_id)

    async def lobby_channel_id(self) -> str:
        if self._s.lobby:
            cid = self._named12(self._s.lobby_channel)
            if cid:
                return cid
        return await self.inner.lobby_channel_id()

    async def guest_channel_ids(self) -> set[str]:
        """The adapter's (the bot's Mattermost memberships, RT-6.22 step 1), plus the guests
        over NATS (piece 12) by the directory's ids; the lobby and a channel switched on but
        not reachable are none of them. Without piece 12 the adapter's, unchanged. Without a
        Mattermost bot (plan B piece 14c-2b) no Mattermost memberships: the NATS guests alone."""
        extra = self._extra_ids()
        bot_less = identity.bot_less(self)
        if not extra and not self._closed12 and not bot_less:
            return set(await self.inner.guest_channel_ids())
        try:
            got = set() if bot_less else set(await self.inner.guest_channel_ids())
        except Exception as exc:  # noqa: BLE001 — the Mattermost guests are left out, not ours
            log.warning("could not read the guest channels on Mattermost: %s", exc)
            got = set()
        if self._closed12:
            await self._closed_by_name()
            got -= self._closed_ids
        lobby = self._s.lobby_channel if self._s.lobby else ""
        got |= {cid for ch, cid in extra.items() if ch != lobby}
        got -= {cid for ch, cid in extra.items() if ch == lobby}
        return got

    async def _closed_by_name(self) -> None:
        """The Mattermost ids of the channels switched on but not reachable, from the bot's
        memberships by name (and CB_MM_CHANNEL_ID for the lobby): their events are dropped."""
        lobby_id = config.env("CB_MM_CHANNEL_ID")
        if self._s.lobby and self._s.lobby_channel in self._closed12 and _ID.fullmatch(lobby_id):
            self._closed_ids.add(lobby_id)
        try:
            rows = await self.inner.member_channels()
        except Exception as exc:  # noqa: BLE001 — what is known stays
            log.info("nats: memberships not read for the unreachable channels: %s", type(exc).__name__)
            return
        self._closed_ids |= {r.channel_id for r in rows if r.name.lower() in self._closed12}

    async def _closed_channel(self, channel_id: str | None) -> bool:
        """Whether this Mattermost channel id is a guest or the lobby switched on to NATS but
        not reachable (piece 12): its reads are empty, Mattermost is not asked (fail closed)."""
        if not channel_id or not self._closed12:
            return False
        await self._closed_by_name()
        return channel_id in self._closed_ids

    async def _people_read(self, name: str | None,
                           read: Callable[[], Awaitable[list[Post]]]) -> list[Post]:
        """Mattermost's read of a channel, merged with its NATS posts in a home (people's
        posts, until plan B piece 5). A guest or the lobby over NATS (piece 12) is never read on
        Mattermost: with piece 5 on there its people come from the bridge's history as in a home
        (`_piece5`, RT-6.22 step 7, RT-6.42 step 11) and this read is not reached; with piece 5
        off there its reads hold the NATS posts alone."""
        if name is not None and name not in self._homes:
            return []
        return await read()

    def _piece1(self) -> bool:
        """Whether any home takes its channel ids from the channel directory (RT-6.39 step 6)."""
        return any(planb.on(1, name) for name in self._homes)

    def _switch_known(self) -> bool:
        """Whether plan B's switches are read (planb.known), or the bus this port uses has
        read its presence records (a bus that attaches no source counts once it is up)."""
        if planb.known():
            return True
        bus = self._bus
        return self._up and bus is not None and bool(getattr(bus, "synced", True))

    async def _wait_switch(self) -> None:
        """After the bus is up: wait up to SWITCH_WAIT_SEC for the switches to be read. One
        not read by then counts as off (the old path), and resolve keeps no id until it is."""
        loop = asyncio.get_running_loop()
        end = loop.time() + SWITCH_WAIT_SEC
        while not self._switch_known():
            if loop.time() >= end:
                log.warning("nats: plan B's switches were not read within %.0f s: off until they are",
                            SWITCH_WAIT_SEC)
                return
            await asyncio.sleep(0.05)
    def _piece2(self) -> bool:
        """Whether any home takes its roster, links and account names from NATS (plan B piece 2,
        RT-6.37 step 6)."""
        return any(planb.on(2, name) for name in self._homes)

    def _piece5(self, channel: str) -> bool:
        """Whether `channel`'s people's reads come from the bridge (plan B piece 5, RT-6.42 step
        11): a home, or a guest or the lobby over NATS (piece 12, RT-6.22 step 7), read as a
        home is (#430). Off before the switches are read, as for every piece: Mattermost's reads
        then (none for a guest or the lobby over NATS)."""
        return channel in self._channels() and self._switch_known() and planb.on(5, channel)

    def _note_mm(self, post_id: str, channel: str) -> None:
        """Keep a Mattermost post id's channel (a name, or a DM's id no home has), so its
        thread and reactions can ask the bridge for it (a Mattermost id names no channel)."""
        if not post_id:
            return
        self._mm_post_channel[post_id] = channel
        self._mm_post_channel.move_to_end(post_id)
        while len(self._mm_post_channel) > MM_CHANNEL_MAX:
            self._mm_post_channel.popitem(last=False)

    def home_name(self) -> str:
        """The home that runs over NATS where plan B piece 2 is on (the first one), else ''."""
        return next((h for h in self._homes if planb.on(2, h)), "")

    def _bots2(self) -> dict[str, tuple[str, natsbus.BotRecord]]:
        """Mattermost bot id -> (NATS name, record) of the fresh bot records of the bridge whose
        username is the bridge's prefix (its signal's, RT-6.36 step 4) plus the name and whose
        owner_account is the one account binding the name's anchor (owned_link), for the homes
        on piece 2 (RT-6.44 step 3). No Mattermost call."""
        bus = self._live()
        if bus is None:
            return {}
        out: dict[str, tuple[str, natsbus.BotRecord]] = {}
        for agent in bus.bot_records():
            for h in self._homes:
                rec = self.owned_link(agent, h) if planb.on(2, h) else None
                if rec is not None and rec.bot:
                    out[rec.bot] = (agent, rec)
                    break
        return out

    def readable(self) -> bool:
        """The bus is attached, not failed, connected and has read the stored presences: what
        it says about who is here can be believed (a cut leaves it unreadable)."""
        bus = self._live()
        return bus is not None and bus.connected and bus.synced

    def owned_link(self, name: str, home: str) -> natsbus.BotRecord | None:
        """The bridge's bot record of the NATS name `name` when it is the name's link: fresh,
        its username the bridge's prefix of `home` plus the name (or its readable name), and the
        name's presence subject naming an owner. Since ADR-032 point 4 the bridge alone binds a
        Mattermost account to a person and alone writes `<presence>.bot.*`, so its record's
        `owner_account` is taken on its word (before, the login service's account record had to
        bind the same account to the owner; it writes none since 0.118.0). The presence's own
        `bot` field and the `⇄` tag take no part: each side can write only its own field, and the
        bridge's record is the only one that names a bot of the bridge. No Mattermost call."""
        bus = self._live()
        if bus is None:
            return None
        rec = bus.bot_record(name)
        prefix = bus.bridge_prefix(home)
        anchor = bus.anchor_of(name)
        if rec is None or not prefix or not anchor:
            return None
        # #413: the bridge's new bots carry the readable name, so the link is
        # either form — both only the service's record and the bot record say.
        if rec.username != prefix + name:
            alias = self.alias_of(name)
            if not alias or rec.username != prefix + alias:
                return None
        return rec if rec.owner_account else None

    def own_alias(self) -> str:
        """This session's readable name as its own fresh record states it (#523's
        whole read, 3: read at use, never latched — a re-formed name stops waking
        the moment the record changes), '' when no record states one or another
        fresh record states the same (two holders wake neither)."""
        bus = self._live()
        name = self.own_name()
        if bus is None or not name:
            return ""
        rec = bus.attestation_of(name)
        alias = str(rec.alias) if rec is not None and rec.alias else ""
        if not alias:
            return ""
        for other, att in ((n, bus.attestation_of(n)) for n in bus.presence_snapshot()):
            if other != name and att is not None and att.alias == alias:
                return ""
        return alias

    def alias_of(self, name: str) -> str:
        """The agent's readable name as its fresh attest record states it (#413),
        '' without one — never a name a presence states of itself. The record is
        the login service's alone, so an addressable name stays unforgeable."""
        bus = self._live()
        if bus is None:
            return ""
        rec = bus.attestation_of(name)
        return str(rec.alias) if rec is not None and rec.alias else ""

    def bridge_name(self, name: str) -> str:
        """The username of the bridge's bot of the NATS name `name` while its record is the
        name's link in one of the homes (owned_link), '' for none (#402)."""
        for home in self._homes:
            rec = self.owned_link(name, home)
            if rec is not None and rec.username:
                return str(rec.username)
        return ""

    def bridge_part(self, username: str) -> str:
        """The NATS name a username of the bridge's form (a home's bridge bot prefix plus a NATS
        name) is made of, '' for any other: such a bot is the bridge's, which reads no DMs (#402)."""
        bus = self._live()
        low = username.strip().lstrip("@").lower()
        if bus is None or not low:
            return ""
        for home in self._homes:
            prefix = bus.bridge_prefix(home).lower()
            if not prefix or not low.startswith(prefix):
                continue
            part = low[len(prefix):]
            if is_nats_user(part):
                return part
            # #413: a bot of the readable name is the agent whose fresh record
            # states it — the same only-the-record rule as the hash form.
            match = [n for n in bus.presence_snapshot()
                     if bus.presence_of(n) != "offline" and self.alias_of(n).lower() == part]
            if len(match) == 1:
                return match[0]
        return ""

    def named(self, to: str) -> str:
        """The one fresh NATS name `to` names by a name only that session owns (#402, RT-6.36
        step 7): the NATS name itself (its presence subject, which the login service pins) or the
        bridge's bot of it (bridge_name: the record bound to the name's owner). Never a name a
        presence states of itself. '' for none, and for a `to` that would name two."""
        bus = self._live()
        want = to.strip().lstrip("@").lower()
        if bus is None or not want:
            return ""
        fresh = [n for n in bus.presence_snapshot() if bus.presence_of(n) != "offline"]
        found = {n for n in fresh if n.lower() == want and is_nats_user(n)}
        # #413: the bare readable name, only from the fresh records — two agents'
        # records naming one (never honestly) leave it unnamed, no guess.
        found |= {n for n in fresh if self.alias_of(n).lower() == want}
        part = self.bridge_part(want)
        found |= {n for n in fresh if part and n.lower() == part and self.bridge_name(n).lower() == want}
        return next(iter(found)) if len(found) == 1 else ""

    def names_of(self, name: str) -> list[str]:
        """The names a NATS name is reached by that only its session owns (#402, #413): the
        name, the bridge's bot of it (bridge_name, the hash or the readable form) and the
        bare readable name (alias_of, the login service's record alone). Its own Mattermost
        bot needs the one test of a link on Mattermost (bot_rows, lease.own_bots)."""
        return list(dict.fromkeys(n for n in (name, self.bridge_name(name), self.alias_of(name)) if n))

    async def bot_rows(self, names: Iterable[str]) -> list[dict[str, Any]]:
        """For the fresh NATS names among `names` whose presence names a bot: that bot as
        Mattermost has it, {id, username, text} (text its custom status), for the one test of a
        link (linked, lease._linked_owned) (#402). A bot of the bridge's form is left out: the
        bridge's bot is never an agent's own. Two Mattermost reads for all names (cached by the
        adapter); [] when there is no candidate, and when the read fails. A session without a bot
        (identity.bot_less) reads nothing on Mattermost and gets []. A bot id Mattermost does not
        know is not asked again for NO_BOT_TTL_SEC: a presence that states one costs no request per
        roster read or shown_as."""
        bus = self._live()
        if bus is None or identity.bot_less(self):
            return []
        now = time.monotonic()
        self._no_bot = {b: t for b, t in self._no_bot.items() if now - t < NO_BOT_TTL_SEC}
        bots = {b: n for n in names
                if (b := bus.bot_of(n)) and bus.presence_of(n) != "offline" and b not in self._no_bot}
        if not bots:
            return []
        try:
            got = await self.inner.usernames(set(bots))
            users = await self.inner.bots_named({u for u in got.values() if u})
        except Exception as exc:  # noqa: BLE001 — not read: no own bot is shown
            log.info("nats: the agents' own bots were not read (%s)", type(exc).__name__)
            return []
        for bot in set(bots) - {b for b, u in got.items() if u}:
            self._no_bot[bot] = now
        rows = []
        for bot, username in got.items():
            user = users.get(str(username).lower()) if username else None
            if user is None or user.id != bot or self.bridge_part(user.username):
                continue
            rows.append({"id": bot, "username": user.username,
                         "text": str((user.custom_status or {}).get("text") or "")})
        return rows

    async def own_bot(self, name: str) -> str:
        """The username of the NATS name's own Mattermost bot, proven now by the one test of a
        link bound to the owner (lease._linked_owned: the bot's status names the name's tag, the
        name's presence that bot, the bot's owner is the name's), '' for none (#402)."""
        rows = await self.bot_rows([name])
        links = await lease._linked_owned(self, self, rows) if rows else {}
        return next((str(r["username"]) for r in rows if links.get(str(r["id"])) == name), "")

    def _tail_name(self, to: str) -> str:
        """The one fresh NATS name `to` ends in after a prefix of its own (`nats-<name>` before
        the bridge's signal named its prefix, or for a home this port does not serve), '' for
        none (#402)."""
        bus = self._live()
        low = to.strip().lstrip("@").lower()
        if bus is None or not is_nats_user(low):
            return ""
        found = [n for n in bus.presence_snapshot() if bus.presence_of(n) != "offline"
                 and len(low) > len(n) and low.endswith(n.lower())]
        return found[0] if len(found) == 1 else ""

    async def direct_channel_with_bot(self, username: str) -> str:
        """The Mattermost DM channel with `username` (RT-6.36 step 7, #402). A session without a
        bot (identity.bot_less) has none: refused before any Mattermost call. A name of a NATS
        agent (named: its NATS name or the bridge's bot of it) goes to the agent's own bot, the
        one its presence names, proven by the one test of a link bound to the owner; never to the
        bridge's bot, which reads no DMs: refused, with the name to use. So is a NATS name behind
        another prefix (_tail_name) that is not the agent's own bot, and a bot any bridge bot
        record names, fresh or stale (NatsBus.recorded_bot: its agent offline, not yet read, or
        a name with two fresh tails). Every other name is Mattermost's."""
        to = username.strip().lstrip("@")
        name = self.named(username)
        if identity.bot_less(self):
            raise ValueError(f"this session has no bot to DM from: nothing sent to {to}; mention it "
                             f"in its home{f' (@{name})' if name else ''}")
        if name:
            own = await self.own_bot(name)
            if own:
                return str(await self.inner.direct_channel_with_bot(own))
            raise ValueError(f"{to} is the agent {name}: this DM cannot go over NATS and {name} has no "
                             "Mattermost bot of its own: nothing sent; mention it in its home instead "
                             f"(@{name})")
        if tail := self._tail_name(to):
            own = await self.own_bot(tail)
            if own.lower() == to.lower():
                return str(await self.inner.direct_channel_with_bot(own))
            raise ValueError(f"{to} is no name of the agent {tail} that reaches it (a bot of the bridge's "
                             f"form reads no DMs): nothing sent; did you mean {tail}?")
        if part := self.bridge_part(username):
            hint = (f"did you mean {self.named(part)}?" if self.named(part)
                    else "no agent by that name is on the bus now")
            raise ValueError(f"{username.strip().lstrip('@')} is the bridge's bot of the NATS name {part}, "
                             f"which reads no DMs: nothing sent; {hint}")
        bus = self._live()
        if bus is not None and (made := bus.recorded_bot(to)):
            hint = (f"did you mean {self.named(made)}?" if self.named(made)
                    else f"mention it in its home instead (@{made})")
            raise ValueError(f"{to} is the bridge's bot of the NATS name {made}, which reads no DMs: "
                             f"nothing sent; {hint}")
        return str(await self.inner.direct_channel_with_bot(username))

    def own_name(self) -> str:
        """This session's NATS name ('' without a bus): the id of its own row in roster_rows."""
        return self._bus.name if self._bus is not None else ""

    def roster_rows(self, home: str) -> list[dict[str, Any]]:
        """The agents of `home` as lease's rows (RT-6.37 step 6, plan B piece 2), from NATS alone:
        the names that announced their membership of the home within 24 h and are not offline.
        id is the NATS name; username is the bridge's prefix plus the name while the bridge's
        bot record is the name's (owned_link), else the NATS name itself, never the name the
        presence states of itself (lease._rows puts the agent's own bot first where the one test
        of a link proves it, #402); `names` every name only it owns (names_of); `away` is unreachable; the
        crown is the holder of the NATS view; the status word is the presence's `state`; the text carries the usage and version the
        presence states (read back by usage.from_status and release.from_status, which drop what
        they do not know). [] while the bus is not readable."""
        bus = self._live()
        if bus is None or not bus.connected or not bus.synced:
            return []
        view = self.crown_view(home)
        holder = view.holder if view is not None else ""
        rows = []
        for name in bus.member_names(home):
            presence = bus.presence_of(name)
            if presence == "offline":
                continue
            # Membership is announced for homes, guests and the lobby alike; the crown claim
            # only in the hello's home, which the login service grants (perms.go), so a name
            # with a claim here is a home agent and any other member a guest: no home of ours.
            # The attestation states the granted home (RT-6.41, #255) and arrives with the
            # credential, before any claim: it decides home or guest when it states one, also as
            # "" (a hello that named no home is no home agent). Only a record without one (an
            # older login service) falls back to the claim.
            stated = bus.home_of(name)
            at_home = (stated == home if stated is not None
                       else bus.claimed(home, name) or name == bus.name)
            rec = self.owned_link(name, home)
            card = bus.card_of(name)
            reachable = presence == "online"
            rows.append({"id": name, "username": rec.username if rec is not None and rec.username else name,
                         "names": self.names_of(name), "create_at": 0, "presence": presence, "emoji": "", "status": card.state or "",
                         "text": " · ".join(p for p in (card.usage, card.release) if p),
                         "home": home if at_home else "", "guest": not at_home, "live": True, "until_ms": 0, "reachable": reachable,
                         "crown": reachable and bool(holder) and holder == name, "nats": True,
                         "background": _background_words(card),
                         "stated": _stated(card)})
        return rows

    def home_named(self, channel_id: str) -> str:
        """The name of the NATS home whose Mattermost id is `channel_id`, '' for any other or
        before the ids were read (no Mattermost call)."""
        for name, cid in (self._ids or {}).items():
            if cid == channel_id and name in self._homes:
                return name
        return ""

    async def _directory_id(self, name: str) -> str:
        """The Mattermost id of channel `name` from the channel record of this credential
        (RT-6.39 step 6), waiting for the first record; no Mattermost call. Raises
        NatsPortError while no record came or the directory holds no id for the channel; for a
        home the login service closed it names the halt or the retirement (RT-6.50 step 8), so a
        post there without a channel id is refused for that cause."""
        bus = self._require()  # a bus not up yet or failed names that cause, not the record
        got = await bus.wait_channel_ids(CHANNEL_RECORD_WAIT_SEC)
        if got is None:
            raise NatsPortError(f"the channel record of the login service for ~{name} has not come")
        if not got.get(name):
            for h in self._closed(bus):
                if h.channel == name:
                    raise NatsPortError(f"{closed_text(h)}; the login service grants it to no one, "
                                        "nothing sent there (RT-6.50 step 8)")
            raise NatsPortError(f"the channel directory holds no Mattermost id for ~{name}")
        return got[name]

    async def resolve(self) -> dict[str, str]:
        """Channel name -> Mattermost id of the NATS homes, read once. With plan B piece 1 on
        for a home (planb.on(1, home), RT-6.39 step 6) its id is the directory's, from the
        credential's channel record, and no Mattermost call is made for it. A home the login
        service closed (RT-6.50 step 8) is left out, and the ids are read again once the
        closed homes change (a lift: the home is granted again at the next credential)."""
        shut = self._shut()
        if self._ids is not None and shut == self._ids_shut:
            return self._ids
        if not self._switch_known():
            # The switch is not read yet (the bus is not up, or has not read its records):
            # Mattermost's ids are not kept, since the directory's may be the ones to use.
            return await self._read_ids(shut)
        async with self._resolving:
            if self._ids is None or shut != self._ids_shut:
                ids = await self._read_ids(shut)
                self._closed12 = self._closed_read  # latched with the ids (piece 12)
                self._ids, self._ids_shut = ids, shut
        return self._ids

    def _shut(self) -> frozenset[str]:
        """The homes of this session the login service closed, by the live bus's home state
        record (RT-6.50 step 8)."""
        return frozenset(h.channel for h in self._closed(self._live()))

    async def _read_ids(self, shut: frozenset[str] = frozenset()) -> dict[str, str]:
        """The homes' ids, then those of the guests and the lobby that run over NATS (plan B
        piece 12, RT-6.22 step 7: `planb.on(12, channel)`), from the credential's channel record
        alone. One of those the record names no id for is left out and kept in _closed_read:
        not reachable, and no Mattermost read for it. A closed home (`shut`, RT-6.50 step 8) is
        left out: the credential grants it to no one, so no plan B switch of it comes, and the
        read through Mattermost would need a bot a session may not have (#318's walk); bus_info
        names it (`closed_homes`)."""
        ids: dict[str, str] = {}
        for name in self._homes:
            if name in shut:
                continue
            if planb.on(1, name):
                ids[name] = await self._directory_id(name)
            elif name == self.inner.work_channel_name.lower():
                ids[name] = await self.inner.work_channel_id()
            else:
                ids[name] = await self.inner.get_channel_id(name)
        closed: set[str] = set()
        moved = [ch for ch in self._asked_extra() if planb.on(12, ch)]
        if moved:
            bus = self._live()
            got = (await bus.wait_channel_ids(CHANNEL_RECORD_WAIT_SEC) if bus is not None else None) or {}
            for ch in moved:
                if got.get(ch):
                    ids[ch] = got[ch]
                else:
                    closed.add(ch)
                    log.warning("nats: ~%s runs over NATS (plan B piece 12), but the channel record "
                                "names no id for it: not reachable", ch)
        self._closed_read = frozenset(closed)
        return ids

    async def nats_name(self, channel_id: str) -> str | None:
        """The name of the NATS home this channel id is, None for any other channel."""
        for name, cid in (await self.resolve()).items():
            if cid == channel_id:
                return name
        return None

    async def is_nats_channel(self, channel_id: str) -> bool:
        return bool(channel_id) and await self.nats_name(channel_id) is not None

    # --- the bridge's copies (RT-6.36 step 4) -----------------------------------------------------
    @property
    def bridge_bot(self) -> str:
        """CB_MM_BRIDGE_BOT, the bridge bot's username; "" when none is set."""
        return self._bridge_bot

    async def _bridge(self) -> str:
        """The bridge bot's Mattermost id, read once; "" when none is set or the name is
        no bot account (logged, read again after BRIDGE_TTL_SEC). A read that fails is tried
        again next time."""
        if self._bridge_id is not None and (
                self._bridge_id or not self._bridge_bot
                or time.monotonic() - self._bridge_none_at < BRIDGE_TTL_SEC):
            return self._bridge_id
        if not self._bridge_bot:
            self._bridge_id = ""
            return ""
        if identity.bot_less(self):
            return ""  # no token to read it with: neither tried nor warned at every post (#457)
        try:
            found = await self.inner.bots_named({self._bridge_bot})
        except Exception as exc:  # noqa: BLE001 — nothing dropped meanwhile
            log.warning("CB_MM_BRIDGE_BOT %s could not be read (%s): its copies are kept for now",
                        self._bridge_bot, type(exc).__name__)
            return ""
        user = found.get(self._bridge_bot)
        if user is None or not user.id:
            if self._bridge_id is None:  # once, not at every read again
                log.warning("CB_MM_BRIDGE_BOT %s is no bot account: nothing is dropped as the bridge's copy "
                            "(read again every %d s)", self._bridge_bot, BRIDGE_TTL_SEC)
            self._bridge_none_at = time.monotonic()
        self._bridge_id = user.id if user is not None else ""
        return self._bridge_id

    async def _in_home(self, channel_id: str) -> bool:
        try:
            return await self.is_nats_channel(channel_id)
        except Exception as exc:  # noqa: BLE001 — not known: kept
            log.debug("nats: the homes are not known (%s): a copy is kept", type(exc).__name__)
            return False

    def _bot_prefix(self, home: str) -> str:
        """The bridge's bot prefix for the home, from its signal (natsbus.bridge_prefix); ""
        while none is known: then only the one bridge bot's copies are dropped."""
        bus = self._live()
        return bus.bridge_prefix(home) if bus is not None else ""

    def _sender_of(self, home: str, seq: int) -> str | None:
        """The NATS sender of a post of the home the session has in its memory; None for one
        it does not have, or whose author is no agent name (a person's over NATS)."""
        mem = self._posts.get(home)
        post = mem.get(seq) if mem is not None else None
        if post is None:
            return None
        if post.user_id and post.user_id == self.inner.bot_id:  # its own (_uid)
            return self._bus.name if self._bus is not None else None
        return post.user_id if is_nats_user(post.user_id) else None

    async def _agent_bot(self, user_id: str, home: str, senders: AbstractSet[str]) -> bool:
        """Whether `user_id` is the bot account `<bot prefix><sender>` of one of these NATS
        senders: only bot accounts count (bots_named leaves people out), so a person who took
        such a name is never one. A failed read counts as none (kept). RT-6.44: with agent
        bots on, the mirror posts this session's own post under the session's own bot, so
        that bot is the copy's author for this session's own NATS name (#429 point 5).

        Plan B piece 2 (RT-6.37 step 6): an id the bridge's fresh bot record or the login
        service's account record knows (_known2) is judged by them alone, with no Mattermost
        read. A session without a bot has no other way to tell a copy (#457): it asks no
        Mattermost, and for an id no fresh record knows it takes the bridge's record of that bot
        id even when stale, or not owned_link's (`recorded_agent`; the bus keeps every record
        natsbus.MAX_AGE_SEC): the copies of an agent that left, or whose owner's account record
        is missing, stay copies, and such a record grants nothing else."""
        bus = self._live()
        if bus is not None and user_id and senders and bus.name in senders:
            mine = identity.key_now(self)
            if mine and user_id == mine:
                return True  # the session's own bot: the own post's copy (RT-6.44)
        prefix = self._bot_prefix(home)
        if not prefix or not user_id or not senders:
            return False
        bots, known = self._known2({user_id})
        if known:
            return user_id in bots and bots[user_id][0] in senders
        if identity.bot_less(self):
            bus = self._live()
            rec = bus.recorded_agent(user_id) if bus is not None else None
            if rec is None or rec.agent not in senders:
                return False
            return self._records_username(prefix, rec)
        # #413 (the crown's read of #524, 4): a bot may carry the readable
        # name the sender's record states, so both usernames of each sender
        # are looked up — the hash form and the record's alias.
        names = self._bot_usernames(prefix, senders)
        try:
            found = await self.inner.bots_named(names)
        except Exception as exc:  # noqa: BLE001 — nothing dropped meanwhile
            log.debug("nats: the agents' bots could not be read (%s): their copies are kept", type(exc).__name__)
            return False
        return any(u.id and u.id == user_id for n, u in found.items() if n in names)

    def _records_username(self, prefix: str, rec: Any) -> bool:
        """Whether the stale bot record's username is one of the agent's own
        forms (#524's delta read, 2): the hash name, or the readable one of
        its kept records' aliases (fresh or stale: a left agent's records
        stay 24 h)."""
        user = (rec.username or "").lower()
        return (user == f"{prefix}{rec.agent}".lower()
                or user in self._record_usernames(prefix, rec.agent))

    def _record_usernames(self, prefix: str, agent: str) -> set[str]:
        """The usernames the agent's OWN kept records state (#524's delta, 2):
        the aliases of its attestations, fresh or stale, prefixed — the
        bot-less branch of _agent_bot takes a stale bot record as it is, so
        the readable form must be recognised from records of any age."""
        bus = self._live()
        if bus is None:
            return set()
        return {f"{prefix}{alias}".lower()
                for rec in bus.attestations_of(agent) if (alias := rec.alias)}

    def _bot_usernames(self, prefix: str, senders: AbstractSet[str]) -> set[str]:
        """Every username a bot of these senders may be under (#413): the hash
        form, and the readable form the sender's record states."""
        names = {f"{prefix}{s}".lower() for s in senders}
        names |= {f"{prefix}{a}".lower() for s in senders if (a := self.alias_of(s))}
        return names

    async def _copy_of(self, post: Post) -> int | None:
        """The stream sequence a bridge's copy in this session's NATS home mirrors: a post with
        `<prefix>nats_id` naming a post of this home (`n1:<home>:<seq>`) AND by the bridge bot,
        or by the bot `<bot prefix><sender>` where sender is that post's own NATS sender (one the
        session has); None for any other post. Anyone else's post with that prop is no copy."""
        got = parse_post_id(str(post.props.get(f"{self._s.props_prefix}{_NATS_ID}", "")))
        if got is None:
            return None
        try:
            home = await self.nats_name(post.channel_id)
        except Exception as exc:  # noqa: BLE001 — not known: kept
            log.debug("nats: the homes are not known (%s): a copy is kept", type(exc).__name__)
            return None
        if home is None or got[0] != home:
            return None
        return got[1] if await self._bridge_author(home, got[1], post.user_id) else None

    async def _bridge_author(self, home: str, seq: int, user_id: str) -> bool:
        """Whether `user_id` is the author the bridge copies a NATS post of `home` under: the
        bridge bot, or the bot `<bot prefix><sender>` of that post's own NATS sender (one the
        session has). The one author check the live path uses (`_copy_of`), shared by history.

        After a restart the memory may have fallen out, so the sender of a copy is unknown.
        The session's own bot is still the copy's author for a sequence that is an open ask of
        this session (`_asks`, RT-6.11 step 7), and only for one: any other unknown sequence
        names no sender and is no copy.
        """
        bridge = await self._bridge()
        if bridge and user_id == bridge:
            return True
        sender = self._sender_of(home, seq)
        if sender is not None:
            return await self._agent_bot(user_id, home, {sender})
        bus = self._live()
        name = bus.name if bus is not None else ""
        if not name or seq in self._posts.get(home, {}):
            return False
        try:
            ask = next((a for a in self._asks() if a.mm == post_id(home, seq)), None)
        except Exception as exc:  # noqa: BLE001 — unknown: not taken as the ask's
            log.info("nats: the open asks were not read (%s)", type(exc).__name__)
            return False
        return ask is not None and await self._agent_bot(user_id, home, {name})

    async def mirrored(self, post: Post) -> bool:
        """The bridge's copy of a NATS post of this session's NATS home (_copy_of): the
        events drop it, whether or not its NATS post came yet."""
        return await self._copy_of(post) is not None

    async def _had(self, post: Post) -> bool:
        """A copy the reads drop: of a NATS post this session has (in its memory, or at or
        below the highest sequence it received). A copy of one it never had stays visible."""
        seq = await self._copy_of(post)
        if seq is None:
            return False
        name = await self.nats_name(post.channel_id)
        return name is not None and (seq in self._posts.get(name, {}) or seq <= self._highest.get(name, -1))

    async def mirrored_reaction(self, reaction: Reaction, channel_id: str) -> bool:
        """A reaction in this session's NATS home of the bridge bot, or of the bot
        `<bot prefix><sender>` of a NATS sender of the home the session has a post or reaction
        of: the copy of a NATS reaction (the bridge reacts on its own copies only, and a
        reaction has no props)."""
        bridge = await self._bridge()
        mine = bool(bridge) and reaction.user_id == bridge
        if not mine and not any(self._bot_prefix(h) for h in self._channels()):
            return False
        if not channel_id:
            try:
                channel_id = await self.inner.post_channel_id(reaction.post_id)
            except Exception:  # noqa: BLE001 — not known: kept
                return False
        if mine:
            return await self._in_home(channel_id)
        try:
            home = await self.nats_name(channel_id)
        except Exception:  # noqa: BLE001 — not known: kept
            return False
        return home is not None and await self._agent_bot(reaction.user_id, home, self._senders(home))

    def _senders(self, home: str) -> set[str]:
        """The NATS senders of the home's posts and reactions in the session's memory."""
        mem: Mapping[int, Post] = self._posts.get(home, {})
        got = {s for seq in mem if (s := self._sender_of(home, seq)) is not None}
        for seq in mem:  # a reaction is kept by its sender's NATS name
            got.update(sender for _emoji, sender in self._reacts.get(seq, {}))
        got.update(self._mm_reactors.get(home, ()))  # plan B piece 7: on a Mattermost post
        return {s for s in got if is_nats_user(s)}

    async def _copiers(self, home: str) -> bool:
        """Whether the home can have the bridge's copies: the bridge bot is a bot account, or
        the bridge's signal named a bot prefix (one read for a batch)."""
        return bool(self._bot_prefix(home)) or (bool(self._bridge_bot) and bool(await self._bridge()))

    async def _unmirrored(self, home: str, posts: list[Post]) -> list[Post]:
        """Mattermost's posts of the NATS home without the bridge's copies."""
        if not await self._copiers(home):
            return posts
        return [p for p in posts if not await self._had(p)]

    async def copies_through(self, channel_id: str, since_ms: int) -> int:
        """How far the read watermark of this NATS home's Mattermost lane may pass the
        bridge's copies (unread.after): the time of the last copy the reads drop (_had) after
        `since_ms` that comes before every other post there, 0 when the first post after it
        is none (a person's, a gated one, anything). Mattermost's own read, never the merged
        one: a post the merged read does not show still stops it. A read of COPY_READ_CAP
        posts or more may be cut and passes nothing; a copy younger than COPY_SETTLE_SEC by
        this host's clock is not passed (a replica may still lack a post before it). A post
        in neither read can still be passed."""
        home = await self.nats_name(channel_id)
        if home is None or not await self._copiers(home):
            return 0
        if self._piece5(home):
            # The switched channel's people come through the bridge: its history answer still
            # carries the bridge's copies (nothing strips them here), so `_had` sees them and
            # the mark can pass them instead of asking the same old mark again forever.
            raw = await self._history_posts(home, since_ms=since_ms, per_page=None)
        else:
            raw = await self._people_read(
                home, lambda: self.inner.channel_posts(channel_id, since_ms=since_ms))
        if len(raw) >= COPY_READ_CAP:
            return 0
        after = [p for p in raw if p.create_at > since_ms]
        marked = [(p.create_at, await self._had(p)) for p in after]
        first_other = min((t for t, copy in marked if not copy), default=None)
        settled = int((time.time() - COPY_SETTLE_SEC) * 1000)
        return max((t for t, copy in marked
                    if copy and t <= settled and (first_other is None or t < first_other)), default=0)

    async def skip(self, event: ChatEvent) -> bool:
        """A Mattermost event that is the bridge's copy, or a person's that comes over NATS
        or came already (RT-6.42): MergedEvents drops it. So is every event in a guest or the
        lobby switched to NATS but not reachable (plan B piece 12): no fallback to Mattermost."""
        if self._closed_ids:
            where = event.post.channel_id if isinstance(event, PostEvent) else (
                event.channel_id if isinstance(event, ReactionEvent) else "")
            if where in self._closed_ids:
                return True
        if await self._copy_event(event):
            return True
        if await self._person_on_mattermost(event):
            return True
        self._judge_on_mattermost(event)  # plan B piece 4
        self._note_mattermost(event)
        if isinstance(event, PostEvent) and self._ids is not None:
            # plan B piece 7: a reaction on a post of a channel not over NATS stays on Mattermost
            self._saw_mm(event.post.id, self._name_now(event.post.channel_id) or "")
        return False

    def _note_mattermost(self, event: ChatEvent) -> None:
        """A post or reaction that stays on Mattermost: keep its channel, so its thread and
        reactions skip the bridge (piece 5 reads only the people of a channel over NATS). A DM
        channel has no name; its id is kept, which is equally no piece-5 channel."""
        if isinstance(event, PostEvent):
            post_id, channel_id = event.post.id, event.post.channel_id
        elif isinstance(event, ReactionEvent):
            post_id, channel_id = event.reaction.post_id, event.channel_id
        else:
            return
        if not channel_id or self._ids is None:
            # Nothing to judge yet (a reaction without a channel, the ids not resolved):
            # noting the raw id could mark a home's post as no home and route it away
            # from the bridge (review of #305).
            return
        try:
            name = self._name_now(channel_id)
        except Exception:  # noqa: BLE001 — unresolved: an id is no home either, but do not guess
            return
        if name is None or not self._piece5(name):
            self._note_mm(post_id, name or channel_id)

    async def _copy_event(self, event: ChatEvent) -> bool:
        if not self._bridge_bot and not any(self._bot_prefix(h) for h in self._channels()):
            return False
        if isinstance(event, PostEvent):
            return await self.mirrored(event.post)
        if isinstance(event, ReactionEvent):
            return await self.mirrored_reaction(event.reaction, event.channel_id)
        return False

    def _name_now(self, channel_id: str) -> str | None:
        """As nats_name without a request, for the synchronous members; raises
        while the homes are not resolved (nothing can tell then)."""
        if self._ids is None:
            raise NatsPortRefusal("the NATS homes are not resolved yet: nothing is sent")
        return next((n for n, cid in self._ids.items() if cid == channel_id), None)

    async def _home_or(self, channel_id: str | None) -> str:
        return channel_id or await self.work_channel_id()

    # --- ids -----------------------------------------------------------------------
    def _id_in(self, value: str, channel: str, what: str) -> int:
        """The sequence of NATS post `value`, which must be in `channel`; else a
        clear NatsPortError (a reply or reaction never crosses to another chat or channel)."""
        got = parse_post_id(value)
        if got is None:
            raise NatsPortError(f"{what} must be a NATS post id (n1:{channel}:<n>) in the NATS home "
                                f"~{channel}, not a Mattermost post: nothing sent")
        if got[0] != channel:
            raise NatsPortError(f"{what} is a post of ~{got[0]}, not of ~{channel}: nothing sent")
        return got[1]

    def _uid(self, sender: str) -> str:
        """The author id of a sender: the bot's own Mattermost id for itself."""
        me = self._bus.name if self._bus is not None else ""
        bot = self.inner.bot_id
        return bot if bot and sender == me else sender

    # --- files (plan B piece 8, RT-6.23, RT-6.33) -----------------------------------

    def _files_on(self, channel_id: str) -> str:
        """The channel's token when piece 8 is switched on for it ('' when off,
        unknown or unresolved): files go over the bridge only there."""
        if not channel_id:
            return ""
        try:
            name = self._name_now(channel_id)
        except NatsPortError:
            return ""
        return name if name and planb.on(8, name) else ""

    async def upload_file(self, channel_id: str, name: str, data: bytes) -> FileInfo:
        """An agent's upload (RT-6.33 step 4), over the bridge in parts when
        piece 8 is on for the channel (ADR-014 phase 5): no Mattermost call,
        the bridge uploads with the agent's own bot; a failure raises, no
        fallback. Otherwise the Mattermost adapter's, unchanged."""
        token, bus = self._files_route(channel_id)
        if not token:
            return await self.inner.upload_file(channel_id, name, data)
        return await natsfiles.upload(bus, token, name, data)

    async def fetch_file(self, file_id: str) -> files.Fetched | None:
        """A person's file over the bridge (RT-6.23 steps 2–4) when piece 8 is
        on for a channel a seen post carried the file in; None keeps today's
        path (files.fetch), also for a file no seen post names. The channel
        names itself in the request, and the author fields come from the
        port's own classifier (_file_author), never a Mattermost read."""
        token, bus = self._files_route(files.channel_of(file_id))
        if not token:
            return None
        return await natsfiles.fetch(bus, file_id, token, self._file_author)

    def _files_route(self, channel_id: str) -> tuple[str, Any]:
        """The channel's piece 8 token and the bus, or ("", None) when the switch is off.
        With the switch on and the bus down a file call raises, as pieces 6 and 7 do:
        a Mattermost fallback would read or write for a channel that runs over NATS
        (#299)."""
        token = self._files_on(channel_id)
        if not token:
            return "", None
        bus = self._bus
        if bus is None or not isinstance(bus, natsbus.NatsBus) or not bus.connected:
            try:
                name = self._name_now(channel_id)
            except NatsPortError:
                name = channel_id
            raise NatsPortError(f"~{name} runs over NATS (plan B piece 8), but the bus is not "
                                "connected: nothing uploaded or fetched, no fallback to Mattermost")
        return token, bus

    def _file_author(self, answer: Mapping[str, Any]) -> dict[str, Any]:
        """The fetched file's author, judged by the rule a Mattermost account
        approves by (_account_approves, RT-6.41 step 6): a bot account is an
        agent's; a person's file is trusted only when the login service's
        record binds the posting person's account to one of this session's
        attested trusted anchors; without a fresh own attestation, or unsure,
        it stays not trusted (RT-6.16), and a foreign owner is not told apart
        here."""
        out: dict[str, Any] = {"author": str(answer.get("author_name") or answer.get("author") or ""),
                              "from_trusted_human": False, "from_agent": False}
        if answer.get("bot"):
            out["from_agent"] = True
            return out
        uid = str(answer.get("author") or "")
        out["from_trusted_human"] = bool(uid) and self._account_approves(uid)
        return out


    # --- sending ---------------------------------------------------------------------
    async def post(self, message: str, *, channel_id: str | None = None,
                   root_id: str | None = None, props: dict[str, Any] | None = None,
                   file_ids: Sequence[str] = ()) -> Post:
        cid = await self._home_or(channel_id)
        name = await self.nats_name(cid)
        if channel_id is None and root_id and (got := parse_post_id(root_id)) is not None \
                and got[0] in (self._ids or {}) and got[0] != name:
            # #429 point 7: a reply belongs to the thread's own channel, a guest or the lobby,
            # not to the home the caller left out — the tool says so, and 0.105.0 did it.
            name, cid = got[0], (self._ids or {})[got[0]]
        elif channel_id is None and root_id and name is not None and parse_post_id(root_id) is None \
                and _ID.fullmatch(root_id):
            # #429 point 7 for a person's post (#470): its thread is in the channel the post is in,
            # which the Mattermost id does not name; the bridge drops a reply naming another one.
            where = await self._mm_root_channel(root_id, name)
            if where is None:
                # Neither the id nor a word like "session" in the text: either hides a tool's
                # error whole as a possible credential (server._cause_text).
                raise NatsPortRefusal(
                    "the channel of the root post is not known here (the post was seen in none of "
                    "your channels that take replies, and the bridge's read found it in none of "
                    "them): pass channel_id, the "
                    "~name of the post's channel; nothing sent")
            if where != name:
                name, cid = where, (self._ids or {})[where]
        if cid in self._closed_ids:
            raise NatsPortRefusal("this channel runs over NATS (plan B piece 12), but the channel record of "
                                "the login service holds no id for it: not reachable, nothing sent")
        if name is None:
            if root_id and parse_post_id(root_id):
                raise NatsPortRefusal("a reply to a NATS post goes into its own NATS home, "
                                    "not into another channel: nothing sent")
            return await self.inner.post(await self._for_mattermost(message), channel_id=channel_id,
                                         root_id=root_id, props=props, file_ids=file_ids)
        kind = a2a.kind_of({"props": props or {}, "message": message})
        if file_ids and planb.on(FILES_PIECE, name):
            # Plan B piece 8 (RT-6.33 step 5, #411): the files were uploaded by the agent's bridge
            # bot, and Mattermost attaches a file only to a post by its uploader: the post goes
            # over NATS and the bridge attaches them to its copy. Never the Mattermost route.
            return await self._post_files(name, message, root_id or "", kind, props, list(file_ids))
        if root_id and parse_post_id(root_id) is None and not file_ids and self._piece7(name):
            # Plan B piece 7 (RT-6.42 step 13): the reply goes over NATS naming the Mattermost
            # post, and the bridge posts it in that thread. Over NATS or not at all.
            return await self._reply_mm(name, message, root_id, kind, props)
        if root_id and parse_post_id(root_id) is None:
            # A reply to a person's post: people stay on Mattermost, so the reply goes
            # where their thread is (RT-6.36). A reminder of the session's own ask from before
            # the switch keeps its mention: it re-pings the asked person (RT-6.11 step 7).
            text = message if kind == a2a.REMINDER and self._own_ask(root_id) else \
                await self._for_mattermost(message)
            return await self.inner.post(text, channel_id=channel_id,
                                         root_id=root_id, props=props, file_ids=file_ids)
        asks_on = self._piece6(name)  # plan B piece 6: an ask goes over NATS, the bridge posts it
        if file_ids or (kind == a2a.ASK and not asks_on):
            # For people (an ask for a human, files): Mattermost, as before.
            if root_id and parse_post_id(root_id):
                raise NatsPortRefusal("an ask or a post with files is for people and goes to Mattermost, "
                                    "where it cannot be a reply to a NATS post: post it top-level "
                                    "(no root_id) in the home; nothing sent")
            # An ask (a home with piece 6 off) keeps its mention, as the server cleaned it.
            text = message if kind == a2a.ASK else await self._for_mattermost(message)
            return await self.inner.post(text, channel_id=channel_id,
                                         root_id=root_id, props=props, file_ids=file_ids)
        root = self._id_in(root_id, name, "a reply's root") if root_id else None
        bus = self._require()
        wire = wire_props(props, self._s.props_prefix)
        if asks_on and kind in (a2a.ASK, a2a.REMINDER):
            # RT-6.11, plan B piece 6: the card and the one mention, for the bridge to post. Over
            # NATS or not at all: a failure raises, nothing falls back to Mattermost. Only to a
            # bridge whose fresh signal says it posts asks in this home: else nobody sees it.
            if ASK_PIECE not in bus.bridge_pieces(name):
                raise NatsPortError(
                    f"asks in ~{name} go over NATS (plan B piece 6), but no fresh word from the "
                    "bridge says it posts them there (the bridge is down, older, or its switch is "
                    "not read yet): nothing sent; ask again later, or ask in your terminal")
            wire |= ask_wire(props, message, self._s.props_prefix)
        else:
            wire |= debug_wire(props, self._s.props_prefix)
        return await self._send(bus, name, message, wire, root=root)

    async def _post_files(self, name: str, message: str, root_id: str, kind: str | None,
                          props: dict[str, Any] | None, file_ids: list[str]) -> Post:
        """Plan B piece 8 (RT-6.33 step 5, #411): a post with files in the NATS channel `name`,
        top-level, under a NATS post, or (piece 7's route) under a person's Mattermost post. It
        goes out over NATS naming the files; the bridge's mirror posts its copy with the agent's
        own bot, which uploaded them, and attaches them. Once the post's own copy is back the
        file request's `copy` op asks the bridge what it did (it only reports). Only to a bridge
        whose fresh signal names piece 8 for the channel; else nothing is sent (the server gives
        the ids back). The answer is the NATS post, its raw `file_copy` the bridge's answer for
        the tool result; a post sent whose echo did not come back is a Post without an id whose
        `file_copy` says so (the ids stay taken: a second post would find them attached). No
        Mattermost call."""
        bus = self._require()
        if FILES_PIECE not in bus.bridge_pieces(name):
            raise NatsPortError(
                f"files in ~{name} go over NATS (plan B piece 8), but no fresh word from the bridge "
                "says it attaches them there (the bridge is down, older, or its switch is not read "
                "yet): nothing sent, the file ids stay yours; post again later")
        if kind in (a2a.ASK, a2a.REMINDER):
            raise NatsPortRefusal("an ask carries no files over NATS (plan B piece 8): ask without "
                                "them and post the files in the ask's thread; nothing sent")
        root: int | None = None
        mm_root: str | None = None
        if root_id and parse_post_id(root_id) is None:
            # A person's post: piece 7's people-reply route, with the files.
            if not _ID.fullmatch(root_id):
                raise NatsPortRefusal("a reply's root is neither a NATS post nor a Mattermost post id: "
                                    "nothing sent")
            if not self._piece7(name):
                raise NatsPortError(
                    f"a reply with files to a person's post in ~{name} goes over NATS (plan B piece 8), "
                    "which needs the replies to people's posts over NATS too (piece 7), off here: "
                    "post the files top-level; nothing sent")
            self._carries_replies(bus, name)
            mm_root = root_id
        elif root_id:
            root = self._id_in(root_id, name, "a reply's root")
        wire = wire_props(props, self._s.props_prefix) | debug_wire(props, self._s.props_prefix)
        try:
            post = await self._send(bus, name, message, wire, root=root, mm_root=mm_root,
                                    files=tuple(file_ids))
        except _EchoLost as exc:
            # Published, its id not known: the bridge may well attach the files, so the ids stay
            # taken; a second post would only find them "already attached".
            return Post(message=message, root_id=root_id, raw=MappingProxyType({"file_copy": {
                "copy_error": str(exc)[:200], "copy_note": "sent, its id is not known: do not post again"}}))
        got = parse_post_id(post.id)
        copy_bus: Any = bus
        try:
            if got is None:
                raise bridge_requests.RequestError("the post's own copy has no stream sequence")
            result = await natsfiles.copy(copy_bus, name, got[1], file_ids)
        except bridge_requests.RequestError as exc:
            # The post is on the bus: sending it again would post it twice.
            result = {"copy_error": str(exc)[:200],
                      "copy_note": natsfiles.NOT_KEPT_NOTE if str(exc) == natsfiles.NOT_KEPT else
                      "the post is on the bus; whether the bridge attached its files "
                      "in Mattermost is not known: do not post again"}
        return dataclasses.replace(post, raw=MappingProxyType({**post.raw, "file_copy": result}))

    async def _reply_mm(self, name: str, message: str, root_id: str, kind: str | None,
                        props: dict[str, Any] | None) -> Post:
        """Plan B piece 7 (RT-6.42 step 13): a reply in the thread of the Mattermost post
        `root_id` (a person's, or this session's own ask from before the switch) as a NATS post
        with `mm_root`. Only to a bridge whose fresh signal names piece 7 for the channel; the
        bridge checks the post is in that channel and makes every mention plain but a reminder's
        own (`ask_to`, piece 6's rule). No Mattermost call; a failure raises."""
        if not _ID.fullmatch(root_id):
            raise NatsPortRefusal("a reply's root is neither a NATS post nor a Mattermost post id: nothing sent")
        bus = self._require()
        self._carries_replies(bus, name)
        wire = wire_props(props, self._s.props_prefix)
        if kind == a2a.REMINDER and self._own_ask(root_id):
            # A reminder of this session's ask from before the switch re-pings the asked person
            # (RT-6.11 step 7): the bridge keeps that one mention by piece 6's rule.
            wire |= ask_wire(props, message, self._s.props_prefix)
        else:
            wire |= debug_wire(props, self._s.props_prefix)
        return await self._send(bus, name, message, wire, mm_root=root_id)

    def _carries_replies(self, bus: BusLike, name: str) -> None:
        if REPLY_PIECE not in bus.bridge_pieces(name):
            raise NatsPortError(
                f"replies and reactions to people's posts in ~{name} go over NATS (plan B piece 7), "
                "but no fresh word from the bridge says it posts them there (the bridge is down, "
                "older, or its switch is not read yet): nothing sent; try again later")

    async def _send(self, bus: BusLike, name: str, message: str, wire: dict[str, natsbus.Prop], *,
                    root: int | None = None, mm_root: str | None = None,
                    files: tuple[str, ...] = ()) -> Post:
        """Publish a post and wait for its own copy from the stream (its echo), which gives its id.
        `files` (plan B piece 8) go on the message only when there are some. The text is
        guarded as people will read it (for_people, RT-6.15)."""
        message = for_people(message)
        nonce = secrets.token_hex(8)  # only this post's own copy carries it
        wire[f"{self._s.props_prefix}{_NONCE}"] = nonce
        echo: asyncio.Future[Post] = asyncio.get_running_loop().create_future()
        self._echoes[nonce] = (name, echo)
        extra: dict[str, Any] = {"files": files} if files else {}
        try:
            if mm_root is None:
                await bus.post(name, message, root=root, props=wire, **extra)
            else:
                await bus.post_mm(name, message, mm_root, props=wire, **extra)
            try:
                return await asyncio.wait_for(echo, self._echo_wait)
            except TimeoutError:
                raise _EchoLost("the post was sent over NATS, but its own copy did not come back: "
                                "its id is not known") from None
        finally:
            self._echoes.pop(nonce, None)

    async def dm(self, to: str, message: str, *, root_id: str | None = None,
                 props: dict[str, Any] | None = None,
                 file_ids: Sequence[str] = ()) -> str:
        """A direct message to another agent (plan B piece 3, ADR-014 phase 5): its answer is
        the NATS name of the recipient the message went to over the bus's own subject
        `<bus>.dm.<recipient>.<sender>`, and '' when the caller keeps the Mattermost DM.

        Over NATS when this home runs agent DMs over NATS (the switch `planb.on(3, home)`) and
        the recipient names that too in its presence, or (RT-6.36 step 7) when this sender has
        no Mattermost path of its own - no bot here, or none the recipient's presence names -
        and the recipient says it reads its DM lane. The two are linked either way: the username
        `to` is a Mattermost bot whose status carries the tag of a fresh NATS name whose presence
        names that very bot (RT-6.37, the one test of a link). A person, an unknown name, an
        unlinked or absent recipient, a recipient whose flags are off or not stated, files, an
        ask and a reply (a DM has no thread) all give '': the caller sends the Mattermost DM as
        before, the relay through the bridge (`dm_relay`), or refuses it (RT-6.36 step 7). A
        send that was made over NATS and fails raises: nothing falls back to Mattermost, as for
        a post."""
        if not to.strip() or root_id or file_ids:
            return ""
        if a2a.kind_of({"props": props or {}, "message": message}) == a2a.ASK:
            return ""  # an ask is for people: Mattermost
        bus = self._bus if self._fatal is None else None
        if bus is None or not bus.connected:
            return ""
        recipient = await self._dm_recipient(bus, to)
        if not recipient:
            return ""
        await bus.dm(recipient, for_people(message), props=wire_props(props, self._s.props_prefix))
        return recipient

    async def dm_agent(self, to: str) -> str:
        """The NATS name linked to the bot username `to`, '' when none is (RT-6.37's one test
        of a link, read as `_dm_linked` does): the agent a DM to `to` belongs to, whether or not
        its home runs agent DMs over NATS. A Mattermost DM to it settles the open DMs that name
        left, as a DM over NATS does (RT-6.2 step 2, RT-6.36 step 7). A bot whose presence is
        not linked (a person's, another agent's bot) names nobody."""
        bus = self._bus if self._fatal is None else None
        if bus is None or not bus.connected:
            return ""
        return await self._dm_linked(bus, to)

    async def dm_away(self, name: str) -> bool:
        """Whether the NATS agent `name` is offline right now (RT-6.36 step 7): a DM sent to it
        over NATS waits in the stream and it reads it when it returns, so the answer says so.
        False for a bus that cannot tell (not attached, failed, not connected)."""
        bus = self._bus if self._fatal is None else None
        return bus is not None and bus.connected and bus.presence_of(name) == "offline"

    async def dm_relay(self, to: str, message: str, *, props: dict[str, Any] | None = None) -> str:
        """A direct message through the bridge with this session's own bot (RT-6.36 step 7,
        #460): for a session with no Mattermost path of its own, the bridge posts into the DM
        with the bot `to` names, under the agent's own bridge bot. Its answer is the
        recipient's Mattermost username, '' when this session holds a bot and sends as before.

        The request is `<req>.dm.<agent>` with exactly `to`, `text` and the prefixed props (the
        bridge refuses any other key); the bridge refuses a person (`ask people with
        ask_human`), the bridge bot and its own agent bots. Before asking, an ask is refused
        here (it is for a person, RT-6.36 step 7), and so is a bridge agent bot, whose agent is
        on NATS without a DM lane (an older release). A bridge without the kind answers `not
        built`, said as `no DM relay on this bridge yet`. Its answer names the post and the
        direct channel it wrote (`{"post": <id>, "channel": <id>}`), not the recipient, so the
        caller's answer repeats the name it gave. Answers '' without a bus or a connected one;
        a refusal raises ValueError in plain words, a bridge that did not answer RequestError:
        nothing falls back to Mattermost."""
        if not identity.bot_less(self):
            return ""  # this session has a bot: the Mattermost DM is its own path
        bus = self._bus if self._fatal is None else None
        if bus is None or not bus.connected:
            return ""
        from . import requests

        username = to.strip().lstrip("@").lower()
        if a2a.kind_of({"props": props or {}, "message": message}) == a2a.ASK:
            raise ValueError("an ask is for a person: use ask_human")
        if name := self.bridge_part(username):
            raise ValueError(f"@{username} is the bridge's bot of {name}, which reads no DM lane "
                             "yet (a release before #460): mention it in its home")
        try:
            result = await requests.request(bus, "dm",  # type: ignore[arg-type]
                                            {"to": username,
                                             "text": for_people(message),
                                             "props": wire_props(props, self._s.props_prefix)})
        except requests.RequestError as exc:
            if "not built" in str(exc):
                raise ValueError("no DM relay on this bridge yet") from exc
            raise
        post = result.get("post") if isinstance(result, dict) else None
        if not isinstance(post, str) or not _ID.fullmatch(post):
            raise NatsPortRefusal("the bridge's answer to a DM names no Mattermost post")
        return username

    async def _dm_recipient(self, bus: BusLike, to: str) -> str:
        """The NATS name a DM to the bot username `to` goes to, '' when it stays off NATS: the
        linked name whose own presence says its home runs agent DMs over NATS while this home
        runs the switch too (plan B piece 3); or, RT-6.36 step 7, one that says it reads its DM
        lane while this sender has no Mattermost path of its own to that agent (no bot here, or
        none the recipient's presence names)."""
        name = await self._dm_linked(bus, to)
        if not name:
            return ""
        if self._dm_on() and bus.dm_of(name):
            return name
        if self._no_mattermost_path(bus, name) and bus.dm_lane_of(name):
            return name
        log.info("nats: %s states neither its home's agent DMs over NATS nor a DM lane this "
                 "sender needs: the DM to %s stays off NATS", name, to.strip().lstrip("@").lower())
        return ""

    def _no_mattermost_path(self, bus: BusLike, name: str) -> bool:
        """Whether a DM to the agent `name` has no Mattermost path this session could take
        (RT-6.36 step 7): this session holds no bot of its own, or the recipient's presence
        names no bot of its own."""
        return identity.bot_less(self) or not bus.bot_of(name)

    async def _dm_linked(self, bus: BusLike, to: str) -> str:
        """The one fresh NATS name `to` names: the NATS name itself or the bridge's bot of it
        (named, #402, no Mattermost read), else the one linked to the bot username `to` (RT-6.37:
        the bot's status names the name's tag and the name's presence names that bot), '' when
        there is none or a tag fits two names. A person, an unknown name, another bot of the
        bridge's form and a failed read name nobody."""
        name = to.strip().lstrip("@").lower()
        if not name:
            return ""
        if found := self.named(name):
            return found
        if self.bridge_part(name):
            return ""  # the bridge's bot of no fresh name: direct_channel_with_bot refuses it
        if identity.bot_less(self):
            return ""  # no Mattermost read without a bot: direct_channel_with_bot refuses it
        try:
            users = await self.inner.bots_named({name})
        except Exception as exc:  # noqa: BLE001 — no read: the Mattermost DM or the relay decides
            log.info("nats: the bot for %s was not read (%s): the DM stays off NATS",
                     name, type(exc).__name__)
            return ""
        user = users.get(name)
        if user is None:
            return ""  # a person or an unknown name: the caller refuses it, as without NATS
        tag = lease.link_of(str((user.custom_status or {}).get("text") or ""))
        if not tag:
            return ""
        same = [n for n in bus.presence_snapshot()
                if bus.presence_of(n) != "offline" and natsbus.link_tag(n) == tag
                and bus.bot_of(n) == user.id]
        if len(same) > 1:
            log.warning("nats: the link tag %s fits %d fresh NATS names: the DM to %s stays on "
                        "Mattermost", tag, len(same), name)
            return ""
        return same[0] if same else ""

    def post_sync(self, message: str, *, channel_id: str, root_id: str = "",
                  props: dict[str, Any] | None = None, timeout: float = 5.0) -> Post:
        # The exit handler's last words (a BYE) are for the people in the home: Mattermost.
        # Its root may be a NATS post (the HELLO): Mattermost has no such post, so it goes
        # top-level in the channel, the prop naming the NATS post it answers.
        if parse_post_id(root_id):
            props = {**(props or {}), f"{self._s.props_prefix}{_ROOT}": root_id}
            root_id = ""
        return self.inner.post_sync(message, channel_id=channel_id, root_id=root_id,
                                    props=props, timeout=timeout)

    def post_by_name_sync(self, channel_name: str, message: str, *, join: str = "") -> bool:
        # As post_sync: a synchronous post goes to Mattermost, also in a NATS home.
        return self.inner.post_by_name_sync(channel_name, message, join=join)

    async def add_reaction(self, post_id: str, emoji: str) -> None:
        got = parse_post_id(post_id)
        if got is None:
            if parse_dm_id(post_id) is not None:
                raise NatsPortRefusal("a reaction to a direct message is not carried over NATS yet: "
                                    "answer the agent with a DM (post_message to=); nothing sent")
            ch = await self._mm_react_channel(post_id)
            if self._piece7(ch):
                # Plan B piece 7 (RT-6.42 step 13): over NATS naming the Mattermost post; the
                # bridge puts it on there. Over NATS or not at all.
                await self._react_mm(ch, post_id, emoji)
                return
            # A Mattermost post (a person's, also in a NATS home): the reaction goes there.
            await self.inner.add_reaction(post_id, emoji)
            return
        channel, seq = got
        self._home(channel)
        await self._require().react(channel, seq, emoji)

    async def _mm_react_channel(self, post_id: str) -> str:
        """The NATS channel a reaction on the Mattermost post `post_id` names (#470): the reply's
        lookup (`_mm_root_channel`): the channel the session saw the post in, its own ask in the
        home, else the one whose bridge read finds it; the home when only one channel takes
        reactions over NATS, or on the Mattermost path. The bridge checks the post is in the
        channel the reaction names and drops it otherwise (RT-6.42 step 13), so a post found in
        none is refused here, never sent to the home silently. A post seen in a channel not over
        NATS ("") keeps its Mattermost path, as before."""
        if self._mm_where.get(post_id) == "":
            return ""
        ch = await self._mm_root_channel(post_id, self._s.home)
        if ch is None:
            raise NatsPortRefusal(
                "the channel of that post is not known here (it was seen in none of your channels "
                "that take reactions, and the bridge's read found it in none of them): react to a "
                "post you have read in its channel; nothing sent")
        return ch

    async def _mm_root_channel(self, post_id: str, name: str) -> str | None:
        """The NATS channel a reply without channel_id to the Mattermost post `post_id` goes to,
        and a reaction on it (#470): with piece 7 on in more than one of the session's channels, the one the session
        saw the post in, else the one whose bridge read finds its thread; `name` (the home) when
        only one channel can take it, or a session with a bot whose home runs no piece 7 (its
        Mattermost path: Mattermost puts the reply into the root's thread).

        None when the post is not to be replied to over NATS, so `post()` refuses it with the
        reason (#481): seen in a channel that takes no piece-7 reply, found by the bridge's read
        in such a channel, or found in none. A bridge that does not answer within the walk's one
        deadline raises instead of reading as "nowhere": the reason must not claim it looked.

        The session's own open ask, which is in the home also after a restart, needs no lookup
        (its reminder; resolve_ask's note, posted once the ask is closed, names the home)."""
        replying = [ch for ch in self._channels() if ch in (self._ids or {}) and self._piece7(ch)]
        if len(replying) < 2:
            return name
        if not self._piece7(name) and not identity.bot_less(self):
            return name  # the Mattermost path, as before
        if self._own_ask(post_id):
            return name  # the reminder of an open ask after a restart (the resolve note names the home)
        seen = self._mm_where.get(post_id, self._mm_post_channel.get(post_id))
        if seen is not None:
            # #481: seen in a channel that takes no piece-7 reply - posting it into the home
            # would be dropped by the bridge while the tool reports a post. Refuse instead.
            return seen if seen in replying else None
        channels = self._piece5_homes()
        try:
            async with asyncio.timeout(bridge_requests.HISTORY_SEC):
                for ch in channels:
                    try:
                        await self._history_thread_at(ch, post_id)
                    except Exception as exc:  # noqa: BLE001 — not this channel, or this read cannot tell
                        if not (isinstance(exc, bridge_requests.RequestError)
                                and self._thread_not_in(exc)):
                            log.info("nats: where the post %s is was not read in ~%s (%s)", post_id,
                                     ch, str(exc)[:200])
                        continue
                    # #481: found by the bridge's read in a channel that takes no piece-7 reply:
                    # the home would drop it (the same fallback the seen case refuses).
                    return ch if ch in replying else None
                return None
        except TimeoutError:
            log.warning("nats: the bridge did not answer the root's channel lookup within %.0f s",
                        bridge_requests.HISTORY_SEC)
            raise NatsPortRefusal(
                "the bridge did not answer the lookup of the root post's channel within "
                f"{bridge_requests.HISTORY_SEC:.0f} s: ask again, or pass channel_id") from None

    def _mm_seen_in(self, post_id: str, channel: str) -> bool:
        """Whether the session saw the Mattermost post in `channel` (plan B piece 7)."""
        return bool(channel) and self._mm_where.get(post_id) == channel

    def _own_sender(self, sender: str) -> bool:
        return self._bus is not None and sender == self._bus.name

    def _saw_mm(self, post_id: str, channel: str) -> None:
        if not post_id or parse_post_id(post_id):
            return
        self._mm_where[post_id] = channel
        self._mm_where.move_to_end(post_id)
        while len(self._mm_where) > MM_WHERE_MAX:
            self._mm_where.popitem(last=False)

    async def _react_mm(self, ch: str, post_id: str, emoji: str, remove: bool = False) -> None:
        if not _ID.fullmatch(post_id):
            raise NatsPortRefusal("a reaction's post is neither a NATS post nor a Mattermost post id: nothing sent")
        bus = self._require()
        self._carries_replies(bus, ch)
        await bus.react_mm(ch, post_id, emoji, remove=remove)

    async def remove_reaction(self, post_id: str, emoji: str) -> None:
        """Take the bot's reaction off a NATS post (an unreaction: only its own); with plan B
        piece 7 on, also off a Mattermost post (RT-6.42 step 13)."""
        got = parse_post_id(post_id)
        if got is None:
            if parse_dm_id(post_id) is not None:
                raise NatsPortRefusal("a reaction to a direct message is not carried over NATS yet: "
                                    "there is none to take off; nothing sent")
            ch = await self._mm_react_channel(post_id)
            if self._piece7(ch):
                await self._react_mm(ch, post_id, emoji, remove=True)
                return
            raise NatsPortRefusal("only a NATS post id (n1:<channel>:<n>) has a NATS reaction to remove")
        self._home(got[0])
        await self._require().unreact(got[0], got[1], emoji)

    def _home(self, channel: str) -> None:
        if channel not in self._channels():
            raise NatsPortError(f"~{channel} is no NATS home here: nothing sent")

    # --- receiving -----------------------------------------------------------------------
    async def _on_event(self, ev: Event) -> None:
        dm = ev.where == DM_SINCE
        if not dm and ev.where not in self._homes and ev.where not in self._asked_extra():
            log.debug("nats: dropped a message outside the NATS homes (%s)", ev.where)
            return
        if dm and ev.relay:
            # RT-6.47: a DM the bridge relayed from another agent's Mattermost bot. Its sender is
            # that bot (a Mattermost user id), not a NATS name: the post's author is the bot.
            if not _ID.fullmatch(ev.sender):
                log.warning("nats: dropped a relayed direct message of %r: no bot id", ev.sender[:40])
                return
            self._dispatch(ev, "")
            return
        if not is_nats_user(ev.sender):
            log.warning("nats: dropped a message of %r: no agent name", ev.sender[:40])
            return
        if dm:
            # A direct message between agents (plan B piece 3): the transport delivers it on
            # `deliver.<name>.dm` and it has no channel. Read whatever this home's switch says
            # (RT-6.36 step 7): a sender without a Mattermost path of its own reaches the agent
            # here, and a DM that came while the session was away is replayed by the read mark.
            self._dispatch(ev, "")
            return
        try:
            if ev.where not in self._homes and self._ids is None:
                await self._wait_switch()  # a guest's or the lobby's: by its switch (piece 12)
            ids = await self.resolve()
        except Exception as exc:  # noqa: BLE001
            log.warning("nats: dropped a message of ~%s: its channel is not known (%s)",
                        ev.where, type(exc).__name__)
            return
        if ev.where not in ids:
            # A guest or the lobby that stays on Mattermost (plan B piece 12 off, RT-6.22 step 7),
            # or one switched on that is not reachable: dropped, as before the hello asked for it.
            log.debug("nats: dropped a message of ~%s: not over NATS in this session", ev.where)
            return
        self._dispatch(ev, ids[ev.where])

    def _dispatch(self, ev: Event, channel_id: str) -> None:
        """One delivered message as the agent reads it: a post, or a reaction (also on a DM)."""
        if ev.message.kind == "post":
            self._on_post(ev, channel_id)
        else:
            self._on_reaction(ev, channel_id)

    def _on_post(self, ev: Event, channel_id: str) -> None:
        m, ch = ev.message, ev.where
        root = ""
        if m.root is not None and ch == DM_SINCE:
            # Every sender's DMs share the one lane with no channel: a root there would thread a
            # second sender's DM under the first one's, so a DM is top-level, always (RT-6.36
            # step 7: a DM has no thread).
            log.info("nats: the root of a direct message is ignored: a DM has no thread")
        elif m.root is not None:
            at = self._where.get(m.root)
            if at is not None and at != ch:
                log.warning("nats: dropped a post of %s in ~%s: its root is in ~%s",
                            ev.sender, ch, at)
                return
            if at is not None:
                root = post_id(ch, m.root)
            elif m.root < ev.stream_seq:
                # A root from before this session's memory (a guest's consumer starts at new
                # posts, RT-6.22 step 7): the reply stays in its thread by the root's id in this
                # channel (#430). A real root is always a lower sequence than its reply, so this
                # holds for the first message a session gets in a channel too, and a root at or
                # above the reply's own sequence names no earlier post (#437's review).
                log.debug("nats: the root of post %d in ~%s is not in the memory: kept by its id",
                          ev.stream_seq, ch)
                root = post_id(ch, m.root)
            else:
                log.info("nats: the root of post %d in ~%s is not before it: a top-level post",
                         ev.stream_seq, ch)
        elif m.mm_root is not None and ch != DM_SINCE and self._piece7(ch):
            # Plan B piece 7 (RT-6.42 step 13): an agent's reply in a person's Mattermost thread;
            # with the piece off it reads as before, top-level. The id is the sender's word, not
            # the bridge's check: taken only for a post this session saw in that very channel (or
            # for its own reply), else top-level, so no agent's post sits under a trusted human's
            # post it never answered (root_from_trusted_human, RT-6.16).
            if self._mm_seen_in(m.mm_root, ch) or self._own_sender(ev.sender):
                root = m.mm_root
            else:
                log.info("nats: the Mattermost root of post %d in ~%s was not seen there: a top-level post",
                         ev.stream_seq, ch)
        prefix = self._s.props_prefix
        props = read_props(m.props, prefix, asks=self._piece6(ch))
        nonce = props.pop(f"{prefix}{_NONCE}", None)
        note = props.get("a2a")
        if isinstance(note, dict) and "crown" in note:
            # A NATS sender's owner is not proven, so its crown is no one's: dropped.
            kept = {k: v for k, v in note.items() if k != "crown"}
            if kept:
                props["a2a"] = kept
            else:
                props.pop("a2a")
        raw: dict[str, Any] = {"id": post_id(ch, ev.stream_seq), "channel_id": channel_id, "root_id": root,
               "user_id": self._uid(ev.sender), "create_at": int(ev.time * 1000),
               "message": m.text, "props": props}
        post = Post(
            id=raw["id"], channel_id=channel_id, root_id=root, user_id=raw["user_id"],
            create_at=raw["create_at"], message=m.text, kind=a2a.kind_of(raw),
            intent=a2a.intent_of(raw), to=a2a.ALL if a2a.to_all(raw) else "",
            pr=a2a.pr_of(raw), branch=a2a.branch_of(raw), crowned=False,
            props=MappingProxyType(props), raw=MappingProxyType(raw),
            # Plan B piece 8 (RT-6.23, #411): the files the sender names, which the bridge attaches
            # to its copy. Their channel is kept, so get_file takes the bridge's download; the
            # bridge checks there that the file is in that channel. A DM carries none.
            files=tuple(FileInfo(id=i) for i in m.files) if ch != DM_SINCE else ())
        if post.files:
            files.saw(post.files, channel_id)
        mem = self._posts.setdefault(ch, OrderedDict())
        mem[ev.stream_seq] = post
        self._where[ev.stream_seq] = ch
        self._highest[ch] = max(self._highest.get(ch, -1), ev.stream_seq)
        if root:
            self._children.setdefault(root, set()).add(ev.stream_seq)
        while len(mem) > self._memory:
            old = min(mem)  # the lowest stream sequence goes, whatever the order of arrival
            gone = mem.pop(old)
            self._where.pop(old, None)
            self._reacts.pop(old, None)
            if gone.root_id:
                kids = self._children.get(gone.root_id)
                if kids is not None:
                    kids.discard(old)
                    if not kids:
                        del self._children[gone.root_id]
        entry = self._echoes.get(nonce) if isinstance(nonce, str) else None
        if entry is not None and entry[0] == ch and not entry[1].done() \
                and self._bus is not None and ev.sender == self._bus.name:
            entry[1].set_result(post)
        self._tell(PostEvent(post=self.inner.with_links(post),
                             channel_type="D" if ch == DM_SINCE else None,  # a DM: no channel
                             edited=False,
                             # a DM written before this session started, read back by the `@dm`
                             # read mark after a restart (#460): an old TASK is to check, not do
                             replayed=ch == DM_SINCE and post.create_at < self._born_ms))

    def _on_reaction(self, ev: Event, channel_id: str) -> None:
        m, ch = ev.message, ev.where
        if m.mm_ref is not None:
            self._on_mm_reaction(ev, channel_id)
            return
        assert m.ref is not None and m.emoji is not None
        at = self._where.get(m.ref)
        if at is None:
            log.info("nats: a reaction to post %d in ~%s is ignored: the post is not known", m.ref, ch)
            return
        if at == DM_SINCE:
            # A reaction to a DM is not carried yet (the transport's dm_react is unused): any name
            # could react to another sender's DM on the one shared lane, so it is dropped.
            log.debug("nats: a reaction to a direct message is dropped: not carried")
            return
        if at != ch:
            log.warning("nats: dropped a reaction of %s in ~%s: its post is in ~%s", ev.sender, ch, at)
            return
        key = (m.emoji, ev.sender)
        if m.kind == "unreaction":
            self._reacts.get(m.ref, {}).pop(key, None)  # the sender's own, nobody else's
            return
        ms = int(ev.time * 1000)
        bucket = self._reacts.setdefault(m.ref, {})
        if key not in bucket and len(bucket) >= MAX_REACTIONS:
            self._capped += 1
            if self._capped % 1000 == 1:  # a foreign sender sets the pace: not a line each
                log.warning("nats: a reaction to post %d in ~%s is dropped: %d reactions already "
                            "(%d dropped so far)", m.ref, ch, MAX_REACTIONS, self._capped)
            return
        bucket[key] = ms
        self._tell(ReactionEvent(
            Reaction(user_id=self._uid(ev.sender), post_id=post_id(ch, m.ref),
                     emoji_name=m.emoji, create_at=ms), channel_id))

    def _on_mm_reaction(self, ev: Event, channel_id: str) -> None:
        """Plan B piece 7 (RT-6.42 step 13): an agent's reaction on a Mattermost post (a
        person's), as the reaction event it was on Mattermost, by the sender's NATS name. Not kept
        for the reads (Mattermost has the bridge's copy of it); dropped with the piece off and on a
        direct message, as a reaction without `ref` was before, and on a post the session did not
        see in that channel (the id is the sender's word)."""
        m, ch = ev.message, ev.where
        if ch == DM_SINCE or not self._piece7(ch) or m.mm_ref is None or m.emoji is None:
            log.debug("nats: a reaction on a Mattermost post in ~%s is dropped: piece 7 is off", ch)
            return
        if not (self._mm_seen_in(m.mm_ref, ch) or self._own_sender(ev.sender)):
            log.info("nats: a reaction on a Mattermost post not seen in ~%s is dropped", ch)
            return
        senders = self._mm_reactors.setdefault(ch, set())
        if len(senders) < MM_REACTORS_MAX:
            senders.add(ev.sender)
        if m.kind == "unreaction":
            return
        self._tell(ReactionEvent(
            Reaction(user_id=self._uid(ev.sender), post_id=m.mm_ref, emoji_name=m.emoji,
                     create_at=int(ev.time * 1000)), channel_id))

    # --- people over NATS (RT-6.42) -----------------------------------------------------------
    def _people_channels(self) -> list[str]:
        """The channels the bus asked for whose people it may take from NATS: the home, and the
        guests and the lobby while they run over NATS (plan B piece 12, RT-6.22 step 7)."""
        wanted = [self._s.home, *(ch for ch in self._asked_extra() if ch in self._extra_ids())]
        return [ch for ch in dict.fromkeys(wanted) if ch]

    async def _people_map(self) -> dict[str, str]:
        """Channel name -> Mattermost id of the bus's channels; one not readable now is read
        again after BRIDGE_TTL_SEC."""
        for ch in self._people_channels():
            if ch in self._people_ids or time.monotonic() - self._people_miss.get(ch, -1e18) < BRIDGE_TTL_SEC:
                continue
            try:
                if planb.on(1, ch):  # RT-6.39 step 6: the credential's channel record, no Mattermost read
                    bus = self._live()
                    got = bus.channel_ids() if bus is not None else None
                    if not got or not got.get(ch):
                        raise NatsPortError("no id in the channel record")
                    self._people_ids[ch] = got[ch]
                elif ch in (await self.resolve()):
                    self._people_ids[ch] = (await self.resolve())[ch]
                elif ch == self.inner.work_channel_name.lower():
                    self._people_ids[ch] = await self.inner.work_channel_id()
                else:
                    self._people_ids[ch] = await self.inner.get_channel_id(ch)
            except Exception as exc:  # noqa: BLE001 — not known now: its people stay on Mattermost
                self._people_miss[ch] = time.monotonic()
                log.debug("nats: the channel ~%s is not known (%s)", ch, type(exc).__name__)
        return self._people_ids

    def _live(self) -> BusLike | None:
        return self._bus if self._fatal is None else None

    def _note_switch(self, ch: str) -> bool:
        """Whether the channel's people come over NATS now; a switch back to Mattermost
        starts the catch-up there (RT-6.42 step 9)."""
        bus = self._live()
        on = bus is not None and bus.people_switched(ch)
        self._hear(ch, on)
        if on and ch not in self._switched:
            self._switched.add(ch)
            log.info("nats: the people of ~%s come over NATS now (the bridge's signal)", ch)
            if bus is not None:
                self._people_at[ch] = max(self._people_at.get(ch, 0), int(bus.server_now * 1000))
        elif not on and ch in self._switched:
            self._switched.discard(ch)
            if ch not in self._unheard:
                log.info("nats: the bridge's signal for ~%s ran out: its people are read on Mattermost again", ch)
            self._start_catch_up(ch)
        return on

    def _hear(self, ch: str, on: bool) -> None:
        """Plan B piece 11 (RT-6.42 step 12): with the switch on and no fresh signal, the
        channel's people are not heard, said once in the log (and by bus_info while it holds).
        When the signal is back they come over NATS again, and the gap is replayed through the
        bridge's history (`_replay`, gate 5 of #244); when the switch goes off while no
        signal is fresh, the way back reads Mattermost from the channel's last people event
        before they stopped being heard, as when a signal runs out; from the moment they
        stopped when no signal was fresh before (called before `_switched` changes), so
        nothing from before the session is read."""
        deaf = not on and self._piece11(ch)
        if deaf and ch not in self._unheard:
            bus = self._live()
            self._unheard[ch] = (self._people_at.get(ch, 0) if ch in self._switched
                                 else int(max(time.time(), bus.server_now if bus is not None else 0.0) * 1000))
            log.warning("nats: the people of ~%s are not heard: no fresh signal of the bridge reaches this "
                        "session for it (the bridge or NATS is down), and plan B piece 11 reads nothing of "
                        "them on Mattermost; they come over NATS once the bridge carries ~%s again", ch, ch)
        elif not deaf and ch in self._unheard:
            start = self._unheard.pop(ch)
            if on:
                log.info("nats: the people of ~%s are heard again (the bridge's signal)", ch)
                self._start_replay(ch, start, REPLAY_TRIES)
            else:
                log.info("nats: plan B piece 11 is off for ~%s: its people are read on Mattermost again", ch)
                self._start_catch_up(ch, start)

    def _start_catch_up(self, ch: str, start: int | None = None) -> None:
        if self._piece11(ch):
            # Plan B piece 11 (RT-6.42 step 12): nothing is read on Mattermost. While the people are
            # not heard, the earliest start is kept for the way back (the switch off); what a gap on
            # the person's consumer lost while the signal is fresh is not read back.
            begin = self._people_at.get(ch, 0) if start is None else start
            if ch in self._unheard and begin > 0:  # 0: no people event known, the moment they stopped stays
                self._unheard[ch] = min(self._unheard[ch], begin)
            log.info("nats: ~%s is not caught up on Mattermost: plan B piece 11 takes its people from NATS alone", ch)
            return
        if ch in self._extra_ids():
            # A guest or the lobby over NATS (plan B piece 12) is never read on Mattermost: what
            # the bridge did not carry in the gap is people's history, piece 5's (RT-6.22 step 7).
            log.info("nats: ~%s is not caught up on Mattermost: it runs over NATS", ch)
            return
        if identity.bot_less(self):
            # No Mattermost read without a bot (#599): it would be refused before any request
            # and retried at every look. What the bridge did not carry stays people's history.
            if ch not in self._no_catch_up:
                self._no_catch_up.add(ch)
                log.info("nats: ~%s is not caught up on Mattermost: this session has no bot", ch)
            return
        task = asyncio.create_task(self._catch_up(ch, start))
        self._catching_up.add(task)
        task.add_done_callback(self._catching_up.discard)

    def _person_gap(self, ch: str) -> None:
        """A gap on the person's consumer (RT-6.42 step 9): what was lost is on Mattermost,
        read from the last people event before the gap (taken now: the event that showed
        the gap moves it on before the task runs)."""
        self._start_catch_up(ch, self._people_at.get(ch, 0))

    async def check_people(self) -> None:
        """Look at the bridge's signals of every channel of the bus (RT-6.42 step 9)."""
        for ch in self._people_channels():
            self._note_switch(ch)
        for ch, start in list(self._owed.items()):
            del self._owed[ch]
            self._start_catch_up(ch, start)
        for ch, (since, tries) in list(self._replay_owed.items()):
            if ch in self._replaying:
                continue  # still running: it is started once that one ends
            del self._replay_owed[ch]
            if ch in self._unheard:
                # not heard again meanwhile: the gap's replay, once they are, starts there
                self._unheard[ch] = min(self._unheard[ch], since)
            else:
                self._start_replay(ch, since, tries, exact=True)

    def _start_replay(self, ch: str, start: int, tries: int, *, exact: bool = False) -> None:
        """Start the replay of a channel's gap (`_replay`) from `start`, the last people event
        before it or the moment people stopped being heard (a minute before it, never before the
        session), or, `exact`, from that `since` itself (an owed one). One task per channel: while
        one runs, the earlier start is owed and started once it ends."""
        if tries <= 0 or not self._piece11(ch) or self._live() is None:
            return
        since = start if exact else start - PEOPLE_MARGIN_MS
        since = max(1, since, self._born_ms)  # nothing from before the session
        if ch in self._replaying:
            owed = self._replay_owed.get(ch)
            self._replay_owed[ch] = (min(owed[0], since), max(owed[1], tries)) if owed else (since, tries)
            return
        task = asyncio.create_task(self._replay(ch, since, tries))
        self._replaying[ch] = task
        self._catching_up.add(task)

        def done(t: asyncio.Task[None]) -> None:
            self._catching_up.discard(t)
            if self._replaying.get(ch) is t:
                del self._replaying[ch]

        task.add_done_callback(done)

    def _replay_saw(self, key: tuple[str, ...]) -> None:
        """A person's event delivered (live or replayed): remembered by count for the replay."""
        self._replay_seen[key] = None
        self._replay_seen.move_to_end(key)
        while len(self._replay_seen) > REPLAY_SEEN_MAX:
            self._replay_seen.popitem(last=False)

    def _replay_take(self, key: tuple[str, ...], take: Callable[[], bool]) -> bool:
        """Whether the replay delivers this event: none delivered it before (by count) and no key
        holds it (the keys' hour, which the live events and the bridge's catch-up take too)."""
        if key in self._replay_seen or not take():
            return False
        self._replay_saw(key)
        return True

    async def _replay(self, ch: str, since: int, tries: int) -> None:
        """Plan B piece 11 (RT-6.42 step 12): once a channel's people are heard again, the gap is
        read through the bridge's history (piece 5b) from `since`, so a post the bridge's own
        catch-up (10 minutes) no longer reaches comes too. Posts and reactions no key holds and
        none delivered before are delivered as a live person's event is, oldest first and marked
        `replayed`: authored `hu:<anchor>` by the bridge's answer, judged as the history read
        judges them and again by the live rule (`_judge`, never lifting), so the inbox marks them
        by the same `may_approve` a live event goes through. One read walks HISTORY_PAGES pages of
        HISTORY_LIMIT posts at most; the rest is owed from the newest post read and read at the
        next look, so a long gap is read in steps of that size, every PEOPLE_CHECK_SEC. A failed
        read is tried again at the next looks, REPLAY_TRIES times in all; never Mattermost."""
        bus = self._live()
        if bus is None:
            return  # the bus is gone for good: nothing to read it with
        cid = (await self._people_map()).get(ch)
        if cid is None:
            self._owe_replay(ch, since, tries - 1, "the channel's id is not known")
            return
        cursor: list[int] = []
        try:
            posts, more_left = await self._history_walk(ch, since_ms=since, per_page=None, strict=True,
                                                        cursor_out=cursor)
        except Exception as exc:  # noqa: BLE001 — tried again at the next look
            self._owe_replay(ch, since, tries - 1, type(exc).__name__)
            return
        # What to deliver, oldest first; no key is taken before its event is delivered, so a
        # delivery that fails leaves the rest to the retry.
        found: list[tuple[int, int, tuple[str, ...], Post | Reaction]] = []
        for p in posts:
            if is_person(p.user_id) and p.create_at >= since and self._replay_new(("post", p.id)):
                found.append((p.create_at, 0, ("post", p.id), p))
            for r in p.reactions:
                rkey = ("reaction", p.id, r.emoji_name, r.user_id[len(PERSON):])
                if is_person(r.user_id) and r.create_at >= since and self._replay_new(rkey):
                    found.append((r.create_at, 1, rkey, r))
        found.sort(key=lambda f: (f[0], f[1]))
        told = 0
        taken: tuple[str, ...] | None = None
        try:
            for at, _, key, item in found:
                taken = None
                anchor = key[-1] if key[0] == "reaction" else item.user_id[len(PERSON):]
                event: PostEvent | ReactionEvent
                if isinstance(item, Post):
                    if not self._replay_take(key, partial(self._keys.take, key)):
                        continue  # came live meanwhile
                    taken = key
                    self._judge(key, anchor, lift=False)
                    post = await self._with_files(item) if item.raw.get("file_count") else item
                    event = PostEvent(post=post, channel_type=None, edited=False, replayed=True)
                else:
                    if not self._replay_take(key, partial(self._keys.take_reaction, *key)):
                        continue
                    taken = key
                    self._judge(key, anchor, lift=False)
                    self._judge(("reaction", item.post_id, item.emoji_name, anchor), anchor, lift=False)
                    event = ReactionEvent(item, cid, replayed=True)
                self._people_at[ch] = max(self._people_at.get(ch, 0), at)
                if isinstance(event, PostEvent):  # dates the row's Mattermost lane as a live one does
                    self._people_post_at[ch] = max(self._people_post_at.get(ch, 0), at)
                # kept while no inbox listens, as a live person's event is (#450)
                self._tell_person(event)
                taken = None
                told += 1
        except Exception as exc:  # noqa: BLE001 — the rest at the next look; delivered ones are held
            if taken is not None:  # taken but not delivered: given back for the retry
                self._keys.drop(taken)
                self._replay_seen.pop(taken, None)
            self._owe_replay(ch, since, tries - 1, f"a delivery failed: {type(exc).__name__}")
            return
        if more_left:
            # the page cap: the rest from the next unread page (or the newest post read), at the
            # next look; the keys and the count drop what that millisecond reads again
            nxt = max([p.create_at for p in posts] + cursor)
            if nxt > since:
                self._owe_replay(ch, nxt, REPLAY_TRIES, "")
            else:
                log.warning("nats: the replay of ~%s stopped: a full read did not move on", ch)
        log.info("nats: ~%s replayed through the bridge's history: %d people's events of the gap%s",
                 ch, told, " (the page cap: the rest at the next look)" if more_left else "")

    def _replay_new(self, key: tuple[str, ...]) -> bool:
        """Whether the replay has not delivered this event and no key holds it (nothing taken)."""
        return key not in self._replay_seen and not self._keys.held(key)

    def _owe_replay(self, ch: str, since: int, tries: int, why: str) -> None:
        """Owe the channel's replay from `since` with `tries` left (why: a failure, logged; "" for
        the rest after the page cap); merged with one owed already."""
        if why:
            log.warning("nats: the replay of ~%s through the bridge's history failed (%s)%s", ch, why,
                        f": tried again in {PEOPLE_CHECK_SEC:.0f} s" if tries > 0
                        else ": given up, what people wrote while they were not heard is not delivered")
        if tries <= 0:
            return
        owed = self._replay_owed.get(ch)
        self._replay_owed[ch] = (min(owed[0], since), max(owed[1], tries)) if owed else (since, tries)

    async def _watch_people(self) -> None:
        while True:
            await asyncio.sleep(PEOPLE_CHECK_SEC)
            try:
                await self.check_people()
            except Exception as exc:  # noqa: BLE001 — the next look tries again
                log.warning("nats: the bridge's signals were not looked at: %s", type(exc).__name__)

    async def _catch_up(self, ch: str, start: int | None = None) -> None:
        """Read the channel on Mattermost from its last people event over NATS on, and deliver
        the people's posts and reactions no key holds (RT-6.42 step 9). Never from further back
        than the keys reach (PEOPLE_KEY_SEC): an older event would come again, now with
        Mattermost's trust. The `since` read also returns older posts with new reactions (a
        reaction moves a post's update_at). A read that fails is tried again at the next look."""
        cid = (await self._people_map()).get(ch)
        bus = self._live()
        if cid is None or bus is None:
            return
        # The floor compares a clock here with Mattermost's create_at: the later of this
        # host's and the NATS server's, so a host clock behind does not reopen the replay;
        # a skew of more than PEOPLE_MARGIN_MS beyond both still could.
        now = max(time.time(), bus.server_now)
        floor = int((now - PEOPLE_KEY_SEC) * 1000) + PEOPLE_MARGIN_MS
        last = self._people_at.get(ch, 0) if start is None else start
        since = max(0, last - PEOPLE_MARGIN_MS, floor)
        try:
            posts = await self.inner.channel_posts(cid, since_ms=since)
            authors = {p.user_id for p in posts} | {r.user_id for p in posts for r in p.reactions}
            bots = await self.inner.bot_accounts(authors - {""})
        except Exception as exc:  # noqa: BLE001 — tried again at the next look
            self._owed[ch] = min(self._owed.get(ch, last), last)
            log.warning("nats: the catch-up of ~%s on Mattermost failed (%s): tried again in %.0f s",
                        ch, type(exc).__name__, PEOPLE_CHECK_SEC)
            return
        me = identity.key_now(self)

        def person(uid: str) -> bool:
            return bool(uid) and uid != me and uid not in bots

        for p in sorted(posts, key=lambda p: p.create_at):
            if (p.create_at >= since and person(p.user_id) and not p.from_webhook and not p.type
                    and not p.delete_at and self._keys.take(("post", p.id))):
                self._tell(PostEvent(post=self.inner.with_links(p), channel_type=None, edited=False))
            for r in sorted(p.reactions, key=lambda r: r.create_at):
                if (r.create_at >= since and person(r.user_id)
                        and self._keys.take_reaction("reaction", p.id, r.emoji_name,
                                                     bus.anchor_of_account(r.user_id))):
                    self._tell(ReactionEvent(r, cid))

    async def _person_on_mattermost(self, event: ChatEvent) -> bool:
        """A Mattermost event of a person in a channel of the bus: dropped while its people
        come over NATS, and when its key is held (it came over NATS before, or by the
        catch-up). An edit is not carried over NATS: dropped there too, else kept as before.
        Bots, webhooks and system posts are never people. In doubt: kept."""
        if isinstance(event, PostEvent):
            post = event.post
            uid, cid = post.user_id, post.channel_id
            if post.from_webhook or post.type:
                return False
        elif isinstance(event, ReactionEvent):
            uid, cid = event.reaction.user_id, event.channel_id
        else:
            return False
        bus = self._live()
        if not uid or not cid or uid == identity.key_now(self):
            return False
        if bus is None and not any(self._piece11(c) for c in self._people_channels()):
            return False  # the NATS side down: Mattermost's people as before
        ch: str | None = None
        try:
            ch = next((n for n, i in (await self._people_map()).items() if i == cid), None)
            if uid in await self.inner.bot_accounts({uid}):
                return False
            if ch is None:
                # Piece 11 is always on (ADR-032): with the NATS side gone before the channel
                # record was read, no channel can be told apart, so a person's event is
                # dropped (fail closed). With the bus live, a channel id the record does not
                # name (or not yet: it is read again after BRIDGE_TTL_SEC) is kept, as one
                # outside the bus; this path ends with the Mattermost inbox (#831).
                return bus is None
        except Exception as exc:  # noqa: BLE001 — not known: kept, unless piece 11 is on
            if ch is not None and self._piece11(ch):
                # Plan B piece 11: no person from Mattermost there, also in doubt (fail closed)
                log.warning("nats: an event in ~%s not told apart (%s): dropped, plan B piece 11 takes "
                            "people from NATS alone", ch, type(exc).__name__)
                return True
            log.debug("nats: a person's event not told apart (%s): kept", type(exc).__name__)
            return False
        if self._piece11(ch):
            # piece 11 on: people from NATS alone, whatever the signal, also while the NATS side
            # is down (RT-6.42 step 12)
            self._note_switch(ch)
            return True
        if bus is None:
            return False
        if self._note_switch(ch):
            return True
        if isinstance(event, PostEvent):
            return False if event.edited else not self._keys.take(("post", event.post.id))
        r = event.reaction
        return not self._keys.take_reaction("reaction", r.post_id, r.emoji_name, bus.anchor_of_account(uid))

    async def _on_person(self, ev: natsbus.PersonEvent) -> None:
        """A person's event over NATS (RT-6.42 step 9): a PostEvent or ReactionEvent while the
        bridge's signal names its channel; dropped otherwise (Mattermost has it) and when its
        key is held."""
        cid = (await self._people_map()).get(ev.where)
        if cid is None:
            log.debug("nats: dropped a person's event in ~%s: the channel is not known", ev.where)
            return
        # Delivered also before the signal (or after it ran out): Mattermost delivers it too
        # then, and the keys drop whichever comes second (RT-6.42 step 9).
        self._note_switch(ev.where)
        m, ch = ev.message, ev.where
        self._note_mm(m.mm, ch)  # its thread and reactions ask the bridge for it (piece 5)
        uid = person_id(ev.anchor)
        self._person_names[uid] = m.name
        ms = int(ev.time * 1000)
        if m.kind == "post":
            self._saw_mm(m.mm, ch)  # plan B piece 7: where a reaction on it goes
            if m.mm_root:
                self._saw_mm(m.mm_root, ch)
            if not self._keys.take(("post", m.mm)):
                return
            self._replay_saw(("post", m.mm))
            self._judge(("post", m.mm), ev.anchor)
            self._people_at[ch] = max(self._people_at.get(ch, 0), ms)
            self._people_post_at[ch] = max(self._people_post_at.get(ch, 0), ms)
            post = self.inner.with_links(self._person_post(ev, cid))
            if m.files or m.file_count:
                post = await self._with_files(post)
            if parse_post_id(post.root_id) and self._piece6(ch):
                # Plan B piece 6 (RT-6.11): a reply in the thread of an agent's NATS post (an ask's)
                # is read with that thread (`thread`, the reminders' answer check).
                self._person_replies[post.id] = post
                while len(self._person_replies) > self._memory:
                    self._person_replies.popitem(last=False)
            self._tell_person(PostEvent(post=post, channel_type=None, edited=False))
            return
        self._on_person_reaction(ev, cid)

    def _on_person_reaction(self, ev: natsbus.PersonEvent, cid: str) -> None:
        """_on_person's reaction or its removal: judged, kept for the reads and told, unless its
        key is held. A chat answer on an open ask of this session that repeats its person's
        console answer is dropped (RT-6.11 step 8, _chat_answer_new)."""
        m, ch = ev.message, ev.where
        uid, ms = person_id(ev.anchor), int(ev.time * 1000)
        assert m.emoji is not None
        if not self._keys.take_reaction(m.kind, m.mm, m.emoji, ev.anchor):
            return
        if m.kind == "reaction":
            self._replay_saw(("reaction", m.mm, m.emoji, ev.anchor))
        else:  # taken back: given again it counts again, also for the replay
            self._replay_seen.pop(("reaction", m.mm, m.emoji, ev.anchor), None)
        self._people_at[ch] = max(self._people_at.get(ch, 0), ms)
        seq = m.ref if m.ref is not None and self._on_nats(ch, m.ref) else None
        if m.kind == "unreaction":
            if seq is not None:
                self._reacts.get(seq, {}).pop((m.emoji, uid), None)
            return
        # Judged under the Mattermost id and, for a NATS post, the id the reads give it.
        self._judge(("reaction", m.mm, m.emoji, ev.anchor), ev.anchor)
        if seq is None:
            self._tell_person(ReactionEvent(Reaction(user_id=uid, post_id=m.mm, emoji_name=m.emoji, create_at=ms), cid))
            return
        target = post_id(ch, seq)
        self._judge(("reaction", target, m.emoji, ev.anchor), ev.anchor)
        if not self._chat_answer_new(ch, seq, m.emoji, ev.anchor):
            return
        self._keep_reaction(ch, seq, m.emoji, uid, ms)
        self._tell_person(ReactionEvent(Reaction(user_id=uid, post_id=target, emoji_name=m.emoji, create_at=ms), cid))

    def _keep_reaction(self, ch: str, seq: int, emoji: str, uid: str, ms: int) -> None:
        """A person's reaction on the NATS post `seq` of `ch`, kept for the reads only with its post."""
        if self._where.get(seq) == ch:
            bucket = self._reacts.setdefault(seq, {})
            if (emoji, uid) in bucket or len(bucket) < MAX_REACTIONS:
                bucket[(emoji, uid)] = ms

    def _on_nats(self, ch: str, seq: int) -> bool:
        """Whether a person's event names, by the bridge's `root` or `ref`, a NATS post of `ch`:
        one in the memory; with plan B piece 6 on (RT-6.11) also an open ask of this session that
        the memory no longer holds (asked before a restart): the bridge sets the sequence only
        from its own map, and only the bridge publishes a person's event (RT-6.42). Any other
        sequence the memory lacks may be a person's own post the bridge carried: not a NATS post.
        A post the memory holds under an open ask's id must be that ask: this session's own, sent
        at the ask's time; else the stream was reset and the number reused, and the event names
        neither (it keeps the copy's Mattermost id, no answer to anything)."""
        at = self._where.get(seq)
        if not self._piece6(ch):
            return at == ch
        if at is not None and at != ch:
            return False
        try:
            ask = next((a for a in self._asks() if a.mm == post_id(ch, seq)), None)
        except Exception as exc:  # noqa: BLE001 — unknown: not taken as the ask's
            log.info("nats: the open asks were not read (%s)", type(exc).__name__)
            return False
        if at is None:
            return ask is not None
        if ask is None:
            return True
        return self._own_at(ch, seq, ask)

    def _own_at(self, ch: str, seq: int, ask: natsbus.OpenAsk) -> bool:
        """Whether the memory's post `seq` of `ch` is the session's own, sent at the ask's time:
        the ask itself, not a post that took its number after a stream reset (RT-6.11 step 7)."""
        post = self._posts[ch][seq]
        me = identity.key_now(self)  # the bot, without one the NATS name (piece 14c-2a)
        own = bool(me) and post.user_id == me
        return own and abs(post.create_at / 1000 - ask.asked) <= ASK_AT_SLACK_SEC

    def _own_open_ask(self, ch: str, seq: int) -> natsbus.OpenAsk | None:
        """This session's open ask `n1:<ch>:<seq>` (ask_source), None for none: when the memory
        holds that number it must be the session's own post at the ask's time (_own_at), as for
        a person's answer after a restart (RT-6.11 step 7); without it the open ask alone counts.
        A resolved ask is no open ask. Raises when the open asks cannot be read."""
        at = self._where.get(seq)
        if at is not None and at != ch:
            return None
        ask = next((a for a in self._asks() if a.mm == post_id(ch, seq)), None)
        if ask is None or at is None:
            return ask
        return ask if self._own_at(ch, seq, ask) else None

    def _new_answer(self, ask: natsbus.OpenAsk, anchor: str, emoji: str, via: str,
                    approves: bool = True) -> bool:
        """RT-6.11 step 8: whether a person's answer to an open ask is told. A repeat of that
        person's last answer to it (the same yes, no or alternative, asks.answer_of and
        choice_of), when it or the last one came from the console, is not (False): the console's
        resend, or a 👍 in the chat after a console go. A changed answer is told, as two chat
        reactions are, so the agent sees a correction; chat after chat stays as without a
        console. Remembered per ask id and the ask's time, so a new ask under a reused number
        starts afresh. An answer of a person who does not approve now (`approves` False: it is
        told and judged `not_approver`) is not remembered, so the same answer once their approver
        record is fresh again is told, not dropped as a repeat."""
        if not approves:
            return True
        answer = _answer_key(emoji)
        key = (ask.mm, int(ask.asked))
        held = self._answered.get(key)
        if held is None:
            held = self._answered[key] = {}
            while len(self._answered) > MAX_ANSWERED_ASKS:
                self._answered.popitem(last=False)
        last = held.get(anchor)
        if last is not None and last[0] == answer and CONSOLE in (last[1], via):
            return False
        if last is not None or len(held) < MAX_REACTIONS:
            held[anchor] = (answer, via)
        return True

    def _chat_answer_new(self, ch: str, seq: int, emoji: str, anchor: str) -> bool:
        """Whether a person's chat reaction on the NATS post `seq` is told: always, but for the
        repeat of a console answer to an open ask of this session by the same person
        (_new_answer, RT-6.11 step 8), which is logged and dropped. A remark is no answer."""
        if a2a.answer_of(emoji) is None and a2a.choice_of(emoji) is None:
            return True  # a remark, no answer
        try:
            ask = next((a for a in self._asks() if a.mm == post_id(ch, seq)), None)
        except Exception as exc:  # noqa: BLE001 — unknown: told, as without a console
            log.info("nats: the open asks were not read (%s)", type(exc).__name__)
            return True
        if ask is None or self._new_answer(ask, anchor, emoji, CHAT, self._person_approves(anchor)):
            return True
        self._answer_drops.warn(REPEAT, ch, "nats: dropped a reaction on an ask in ~%s: %s", ch, REPEAT,
                                level=logging.INFO)
        return False

    async def _on_console_answer(self, ev: natsbus.AnswerEvent) -> None:
        """A person's answer from the operator console (RT-6.11 step 8): the reaction a chat
        answer would be, never more (_console_answer). Anything else is dropped, logged with the
        reason and the home alone, once a minute (DropLog): another session's ask only at DEBUG,
        since every session of the home hears it, an answer already given at INFO."""
        why = await self._console_answer(ev)
        if why:
            level = logging.DEBUG if why == NOT_OWN_ASK else logging.INFO if why == REPEAT else logging.WARNING
            self._answer_drops.warn(why, ev.where, "nats: dropped a console answer in ~%s: %s", ev.where, why,
                                    level=level)

    async def _console_answer(self, ev: natsbus.AnswerEvent) -> str:
        """_on_console_answer's checks and its reaction; the reason it was dropped, "" when told.
        It counts only for an open ask of this session (_own_open_ask; a resolved one is none)
        in its home, whose card hash it carries, compared in constant time: the full card's
        (natsbus.ask_card_sha256_v2 of the session's own ask, over its id and whole wording, #667
        part 2), or, for an ask whose whole wording the record carried (not `cut`), the record's
        (natsbus.ask_card_sha256), with a choice the ask offers (console_emoji), and unless it
        repeats its person's last answer (_new_answer). The author is the subject's anchor, the time the
        stream's. Then it goes the reaction's way, `via: console`: trust, approver and the 24 h
        are judged as for a chat reaction (server._event_items)."""
        ch, got = ev.where, ev.answer
        cid = (await self._people_map()).get(ch)
        if cid is None:
            return "the channel is not known"
        try:
            ask = self._own_open_ask(ch, got.ask)
        except Exception as exc:  # noqa: BLE001 — unknown: no answer
            return f"the open asks were not read ({type(exc).__name__})"
        if ask is None:
            return NOT_OWN_ASK
        if ch != self._s.home:
            return "the ask is not in this session's home"  # the record lists the home's asks alone
        try:
            shown, card = natsbus.clean_ask(ask), natsbus.ask_card_sha256(ask)
            full = natsbus.ask_card_sha256_v2(ask)
        except (UnicodeError, ValueError) as exc:  # no card a console could hash
            return f"the card cannot be hashed ({type(exc).__name__})"
        bus = self._live()
        # #667 part 2: a v2 hash covers the ask's whole wording (its full card on ASKCARDS), so
        # it counts also for an ask the record cut; v1 counts only for one it did not cut.
        if not natsbus.card_whole(ask) or not hmac.compare_digest(got.card, full):
            if shown.cut or (bus is not None and bus.card_cut(ask.mm)):
                return "the card was cut"  # the console showed less than its wording: answer in the chat
            if not hmac.compare_digest(got.card, card):
                return "the card does not match the ask's"
        emoji = console_emoji(got.choice, len(shown.answers))
        if emoji is None:
            return "the choice is none of the ask's answers"
        if not self._new_answer(ask, ev.anchor, emoji, CONSOLE, self._person_approves(ev.anchor)):
            return REPEAT
        uid, ms, target = person_id(ev.anchor), int(ev.time * 1000), post_id(ch, got.ask)
        self._people_at[ch] = max(self._people_at.get(ch, 0), ms)
        # Judged and kept for the reads as a person's reaction on the NATS ask (_on_person).
        self._judge(("reaction", target, emoji, ev.anchor), ev.anchor)
        self._keep_reaction(ch, got.ask, emoji, uid, ms)
        self._tell_person(ReactionEvent(Reaction(user_id=uid, post_id=target, emoji_name=emoji, create_at=ms),
                                        cid, via=CONSOLE, answer_seq=ev.stream_seq))
        return ""

    def _judge(self, key: tuple[str, ...], anchor: str, approved: bool | None = None, *,
               lift: bool = True) -> None:
        """Remember how an event was judged as it came (RT-6.42 step 9): when `anchor` does not
        approve (_person_approves; or, when given, not `approved`) for the reads; when it does
        too, which plan B piece 4 reads (`unapproved`). `lift=False` is the history read's: it
        may only add a key to `_unapproved`, never lift a live event's judgement by today's
        record (a forged or replayed answer would otherwise approve an answer held back)."""
        bus = self._live()
        if bus is None:
            if lift:
                self._unapproved.pop(key, None)
            return
        if self._person_approves(anchor) if approved is None else approved:
            if not lift:
                return
            self._unapproved.pop(key, None)
            _remember(self._approved, key)
        else:
            self._approved.pop(key, None)
            _remember(self._unapproved, key)

    async def unapproved(self, posts: Sequence[Post]) -> set[tuple[str, ...]]:
        """What of these came over NATS from a person without a fresh approver record, as
        the event was judged (RT-6.42 step 9): a post by its Mattermost id, a reaction by
        its post, emoji and the anchor its account's record names. With plan B piece 4 on,
        also every post and reaction of a Mattermost account that the login service's record
        binds to a person and that this session did not judge as it came (history, a
        backfill, a reconnect, a time without its own attestation or before the session):
        unless that account approves now (_account_approves), as if it came now. Fail
        closed: a non-approver's answer never answers an ask (tasks.ask_answered)."""
        bus = self._live()
        piece4 = self._piece4()
        if bus is None or not (self._unapproved or piece4):
            return set()
        bound = bus.bound_accounts() if piece4 else {}
        approves: dict[str, bool] = {}

        def unjudged(key: tuple[str, ...], uid: str) -> bool:
            # plan B piece 4: a bound account's event judged neither way, judged by its record now
            if uid not in bound or key in self._approved:
                return False
            if uid not in approves:
                approves[uid] = self._account_approves(uid)
            return not approves[uid]

        out: set[tuple[str, ...]] = set()
        for p in posts:
            if ("post", p.id) in self._unapproved or unjudged(("post", p.id), p.user_id):
                out.add(("post", p.id))
            for r in p.reactions:
                # a reaction read from the NATS memory names its person (hu:<anchor>) itself
                anchor = r.user_id[len(PERSON):] if is_person(r.user_id) else bus.anchor_of_account(r.user_id)
                key = ("reaction", p.id, r.emoji_name, anchor)
                if key in self._unapproved or unjudged(key, r.user_id):
                    out.add(("reaction", p.id, r.emoji_name, r.user_id))
        return out

    async def _with_files(self, post: Post) -> Post:
        """A person's files stay on Mattermost (point 18) unless the body names their ids
        (plan B piece 15): read by the post's Mattermost id, so get_file fetches them; without
        them on a failed read (logged). With piece 5 on for the post's channel, no Mattermost
        read: the ids the body named stay, else the count in the raw post."""
        channel = self._mm_post_channel.get(post.id)
        if channel is not None and self._piece5(channel):
            return post
        try:
            thread = await self.inner.thread(post.id)
            found = next((p for p in thread.posts if p.id == post.id), None)
        except Exception as exc:  # noqa: BLE001 — the count stays in the raw post
            log.info("nats: the files of a person's post were not read (%s)", type(exc).__name__)
            return post
        return dataclasses.replace(post, files=found.files) if found is not None else post

    def _person_post(self, ev: natsbus.PersonEvent, channel_id: str) -> Post:
        """A person's post as a read gives it: its Mattermost id, its root (the NATS post
        `root` names when it is in the memory, else `mm_root`), author person_id(anchor),
        no props (the body has none), the server's time, and the files the body names by
        their Mattermost ids (plan B piece 15, RT-6.42 step 2), kept with their channel so
        get_file takes the bridge."""
        m, ch = ev.message, ev.where
        root = ""
        if m.root is not None and self._on_nats(ch, m.root):
            root = post_id(ch, m.root)
        elif m.mm_root:
            root = m.mm_root
        raw: dict[str, Any] = {"id": m.mm, "channel_id": channel_id, "root_id": root,
                               "user_id": person_id(ev.anchor), "create_at": int(ev.time * 1000),
                               "message": m.text, "props": {}}
        ids = tuple(FileInfo(id=i) for i in m.files)
        if ids:
            raw["file_count"] = len(ids)  # the files stay on Mattermost, by their ids
            # with_links rebuilds the post from raw (client.files_of reads file_ids)
            raw["file_ids"] = list(m.files)
            files.saw(ids, channel_id)  # RT-6.23: the channel get_file reads them in
        elif m.file_count:
            raw["file_count"] = m.file_count  # an older bridge names only the count
        if m.cut:
            raw["cut"] = True
        return Post(id=m.mm, channel_id=channel_id, root_id=root, user_id=raw["user_id"],
                    create_at=raw["create_at"], message=m.text, kind=a2a.kind_of(raw),
                    pr=a2a.pr_of(raw), branch=a2a.branch_of(raw), files=ids,
                    raw=MappingProxyType(raw))

    async def trusted_humans(self) -> dict[str, str]:
        """The adapter's, and a person over NATS by each anchor of this session's own fresh
        attestation (RT-6.41), under the name it was attested with (RT-6.42 step 9). UNBOUND
        is no anchor: never one of them. With plan B piece 4 on, the login service's alone
        (_attested_humans): no Mattermost id from the host, no lookup."""
        if self._piece4():
            return self._attested_humans()
        out = dict(await self.inner.trusted_humans())
        bus = self._live()
        att = bus.attestation_of(bus.name) if bus is not None else None
        for anchor, name in att.trusted if att is not None else ():
            out.setdefault(person_id(anchor), name)
        return out

    async def humans_among(self, names: set[str]) -> set[str]:
        """The adapter's; with plan B piece 6 on in this home (RT-6.11), from the directory alone:
        the usernames a fresh account record of the login service binds to a person, without a
        Mattermost read. Without the bus, nobody: the names stay as written, and the bridge posts
        every mention but an ask's own as plain text."""
        if not self._piece6(self._s.home):
            return await self.inner.humans_among(names)
        bus = self._live()
        if bus is None:
            return set()
        people = {p[1].lower() for a in bus.bound_accounts() if (p := bus.account_person(a))}
        # ADR-032 point 4: no account record names a person any more; the people this session
        # trusts, as its own fresh attestation names them, are people
        att = self._own_attestation()
        people |= {n.lower() for _, n in (att.trusted if att is not None else ()) if n}
        return {n for n in names if n.lower() in people}

    async def may_approve(self, user_id: str) -> bool | None:
        """A person over NATS approves only with a fresh approver record (RT-6.42 step 9);
        None for everyone else (the adapter's rule). With plan B piece 4 on, a person over
        NATS approves by being one of the attested trusted anchors and a Mattermost account by
        the trusted anchor its record binds it to (_person_approves, _account_approves)."""
        if self._piece4() and not is_person(user_id):
            return self._account_approves(user_id)
        if not is_person(user_id):
            return await self.inner.may_approve(user_id)
        return self._person_approves(user_id[len(PERSON):])

    def _person_approves(self, anchor: str) -> bool:
        """Whether a person over NATS, the sender `anchor` of a `<bus>.hu` event, approves
        (RT-6.42 step 9). With plan B piece 4 on, by being one of this session's own attested
        trusted anchors (RT-6.41 step 6, the owner's decision of 2026-11-27, #266): the bridge
        carries a post under an anchor only for an account whose binding the login service
        proved and Mattermost still shows, and no approver flag counts on Mattermost's side.
        Off, by a fresh approver record of the anchor (natsbus.approver). Never for UNBOUND, and
        nobody without a bus or, with the piece on, without a fresh own attestation."""
        bus = self._live()
        if bus is None or anchor == natsbus.UNBOUND:
            return False
        if self._piece4():
            att = self._own_attestation()
            return att is not None and any(a == anchor for a, _ in att.trusted)
        return bus.approver(anchor)

    async def bot_accounts(self, user_ids: set[str]) -> set[str]:
        nats = {i for i in user_ids if is_nats_user(i)}
        rest = {i for i in user_ids if not is_nats_user(i) and not is_person(i)}
        bots, known = self._known2(rest)  # plan B piece 2: a bot the bridge made (its record)
        rest -= known
        return (known & set(bots)) | (await self.inner.bot_accounts(rest) if rest else set()) | nats

    # --- reading ---------------------------------------------------------------------------
    def _shown(self, ch: str, seq: int) -> Post:
        """The post with its reactions and reply count, as a read gives it."""
        post = self._posts[ch][seq]
        reactions = tuple(
            Reaction(user_id=self._uid(sender), post_id=post.id, emoji_name=emoji, create_at=ms)
            for (emoji, sender), ms in sorted(self._reacts.get(seq, {}).items(), key=lambda kv: kv[1]))
        replies = len(self._children.get(post.id, ()))
        return dataclasses.replace(post, reactions=reactions, reply_count=replies)

    def _channel_posts(self, ch: str) -> list[Post]:
        """The channel's remembered posts, oldest first."""
        return [self._shown(ch, seq) for seq in sorted(self._posts.get(ch, {}))]

    # --- people's history through the bridge (plan B piece 5b, RT-6.42 step 11) ---------------
    def _history_now_ms(self) -> int:
        """The server's now (Mattermost's clock if it is ahead), in epoch ms, as the bridge's."""
        bus = self._live()
        return int(max(time.time(), bus.server_now if bus is not None else 0.0) * 1000)

    def _history_bound(self) -> int:
        """The oldest `since` the bridge reads: 14 days back, a minute inside its floor so its
        own clock never refuses the first read."""
        return max(0, self._history_now_ms() - HISTORY_MAX_AGE_MS + HISTORY_MARGIN_MS)

    def _history_since(self, since_ms: int | None) -> int:
        """The `since` a channel read asks with: the caller's cursor, but never older than the
        bridge's 14-day bound (`tasks.since_ms()` is exactly 14 days, which the bridge refuses);
        the bound itself without a cursor."""
        bound = self._history_bound()
        if since_ms is not None and since_ms > 0:
            return max(int(since_ms), bound)
        return bound

    async def _history(self, channel: str, *, since: int | None = None, thread: str = "",
                       limit: int = HISTORY_LIMIT, newest: bool = False,
                       before: str = "") -> tuple[Mapping[str, Any] | None, list[Any]]:
        """One history request, its parts collected: the last result and every part's posts.

        `since` is a channel read's lower bound, `thread` a Mattermost post id's thread; the
        bridge refuses both together. `newest` reads the channel's window from its newest post
        back, one Mattermost page, `before` its cursor (#457). One request runs at a time (the bridge answers `busy` to
        a second read). A failed or malformed answer raises, which the reads turn into nothing:
        never Mattermost for a channel whose people are on the bus.
        """
        bus = self._live()
        if bus is None or getattr(bus, "_nc", None) is None:
            raise _HistoryError("the bus is not connected")
        payload: dict[str, Any] = {"channel": channel}
        if thread:
            payload["thread"] = thread
        else:
            payload["since"] = int(since or 0)
            if newest:
                payload["newest"] = True
                if before:
                    payload["before"] = before
        payload["limit"] = max(1, min(int(limit), HISTORY_LIMIT))
        async with self._history_lock:
            answer = await bridge_requests.request(cast(NatsBus, bus), "history", payload)
        parts: Any = answer.get("parts") if isinstance(answer, Mapping) and "parts" in answer else [answer]
        if not isinstance(parts, list) or not parts:
            raise _HistoryError("the bridge's history answer has no parts")
        posts: list[Any] = []
        last: Mapping[str, Any] | None = None
        for result in parts:
            if not isinstance(result, Mapping) or result.get("v") != 1:
                raise _HistoryError("the bridge's history answer is not a v1 result")
            if result.get("channel") != channel:
                raise _HistoryError("the bridge's history answer names another channel")
            got = result.get("posts")
            if not isinstance(got, list):
                raise _HistoryError("the bridge's history answer has no post list")
            posts.extend(got)
            last = result
        return last, posts

    async def _history_copies(self, channel: str,
                              raws: Sequence[Mapping[str, Any]]) -> dict[str, str]:
        """The bridge's copies in an answer that mirror a NATS post this session has: the
        copy's Mattermost id -> the NATS post id. A copy must be the bridge's: the answer marks
        its author a bot (`bot`) and the author check of the live path (`_bridge_author`)
        passes; a member's post with a forged `<prefix>nats_id` is no copy, so a reply to it
        is not re-rooted onto the NATS post it names."""
        out: dict[str, str] = {}
        for raw in raws:
            if raw.get("bot") is not True:
                continue
            props = raw.get("props")
            if not isinstance(props, Mapping):
                continue
            got = parse_post_id(str(props.get(f"{self._s.props_prefix}{_NATS_ID}", "")))
            if got is None or got[0] != channel or not self._on_nats(channel, got[1]):
                continue
            raw_id = _text(raw, "id")
            if not raw_id:
                continue
            if not await self._bridge_author(channel, got[1], _text(raw, "user_id")):
                continue
            out[raw_id] = post_id(channel, got[1])
        return out

    @staticmethod
    def _history_record(raw: Mapping[str, Any], anchor: str, account: str) -> Mapping[str, Any] | None:
        """The account record the answer names beside a post or reaction, or None when it is
        absent or does not belong to that account and anchor (it approves nothing then)."""
        record = raw.get("account")
        if not isinstance(record, Mapping) or record.get("v") != 1:
            return None
        if record.get("account") != account or record.get("anchor") != anchor:
            return None
        return record

    def _history_record_fresh(self, record: Mapping[str, Any]) -> bool:
        """RT-6.42's freshness rule for an account record: `exp` after the server's now, and
        never past its write plus 15 minutes (`ACCOUNT_MAX_SEC`)."""
        exp, iat = record.get("exp"), record.get("iat")
        if isinstance(exp, bool) or not isinstance(exp, (int, float)):
            return False
        if isinstance(iat, bool) or not isinstance(iat, (int, float)):
            return False
        bus = self._live()
        now = bus.server_now if bus is not None else time.time()
        return min(float(exp), float(iat) + natsbus.ACCOUNT_MAX_SEC) > now

    def _history_approves(self, record: Mapping[str, Any] | None, anchor: str) -> bool:
        """Whether the record beside a post or reaction approves, exactly as a live event's is
        judged: an `approver` record that is fresh; with plan B piece 4 on, the trusted anchor
        alone (as live, no flag). A stale or absent record still names the person, it approves
        nothing."""
        if not anchor or anchor == natsbus.UNBOUND:
            return False
        if self._piece4():
            return self._person_approves(anchor)
        return record is not None and record.get("approver") is True \
            and self._history_record_fresh(record)

    def _history_reaction_list(self, channel: str, post_id: str,
                               raw: Mapping[str, Any]) -> list[Reaction]:
        """The reactions the answer carries on one post, each authored `hu:<anchor>` (an
        account bound to nobody `hu:-`) and judged with its own record, as a live one is."""
        meta = raw.get("metadata")
        rows = meta.get("reactions") if isinstance(meta, Mapping) else None
        if not isinstance(rows, list):
            return []
        out: list[Reaction] = []
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            emoji = _text(row, "emoji_name")
            create_at = row.get("create_at")
            if not emoji or isinstance(create_at, bool) or not isinstance(create_at, int):
                continue  # a reaction without its emoji or time is no reaction (strictness)
            anchor = _text(row, "anchor") or natsbus.UNBOUND
            record = self._history_record(row, anchor, str(row.get("user_id") or ""))
            uid = person_id(anchor)
            name = record.get("name") if record is not None else None
            self._person_names.setdefault(uid, str(name or anchor))
            self._judge(("reaction", post_id, emoji, anchor), anchor,
                        self._history_approves(record, anchor), lift=False)
            out.append(Reaction(user_id=uid, post_id=post_id, emoji_name=emoji,
                                create_at=create_at))
        return out

    def _history_post(self, channel: str, raw: Mapping[str, Any],
                      copies: Mapping[str, str]) -> Post | None:
        """One post of the bridge's history as the port reads it.

        A person's post keeps its Mattermost id and is authored `hu:<anchor>` (`hu:-` for an
        account bound to nobody) with empty props, as a live person's post; a bot's post (an
        agent's, an ask, a copy) keeps Mattermost's author and props, so its kind and an ask's
        title read as on Mattermost. A person's reply to a copy this session has is threaded
        under the NATS post, as a live event's `root` is.
        """
        pid = raw.get("id")
        if not isinstance(pid, str) or not pid:
            return None
        channel_id = _text(raw, "channel_id")
        expected = (self._ids or {}).get(channel, "")
        if not _ID.fullmatch(channel_id) or (expected and channel_id != expected):
            return None  # no Mattermost id, or another channel's: no post of this read
        create_at = raw.get("create_at")
        if isinstance(create_at, bool) or not isinstance(create_at, int):
            return None  # a post without a time is no post of the history
        anchor = _text(raw, "anchor")
        record = self._history_record(raw, anchor, str(raw.get("user_id") or ""))
        target = copies.get(pid, pid)  # a copy's reactions are the NATS post's
        reactions = tuple(self._history_reaction_list(channel, target, raw))
        if anchor and not raw.get("bot"):
            # A person's post: the live path's shape, Mattermost's props dropped.
            uid = person_id(anchor)
            name = record.get("name") if record is not None else None
            self._person_names.setdefault(uid, str(name or anchor))
            self._judge(("post", pid), anchor, self._history_approves(record, anchor), lift=False)
            root = _text(raw, "root_id")
            body: dict[str, Any] = {"id": pid, "channel_id": channel_id,
                                    "root_id": copies.get(root, root), "user_id": uid,
                                    "create_at": create_at,
                                    "message": str(raw.get("message") or ""), "props": {}}
            if isinstance(raw.get("edit_at"), int) and not isinstance(raw.get("edit_at"), bool):
                body["edit_at"] = raw["edit_at"]
            if isinstance(raw.get("file_count"), int) and not isinstance(raw.get("file_count"), bool):
                body["file_count"] = raw["file_count"]
        elif raw.get("bot"):
            # A bot's post (an agent's, an ask, a copy): Mattermost's own author, kind and props.
            body = {k: v for k, v in raw.items() if k not in ("anchor", "account", "bot")}
        else:
            # An account bound to nobody: a person over NATS under `-`, as the live path has it.
            uid = person_id(natsbus.UNBOUND)
            self._judge(("post", pid), natsbus.UNBOUND, False, lift=False)
            root = _text(raw, "root_id")
            body = {"id": pid, "channel_id": channel_id, "root_id": copies.get(root, root),
                    "user_id": uid, "create_at": create_at,
                    "message": str(raw.get("message") or ""), "props": {}}
            if isinstance(raw.get("edit_at"), int) and not isinstance(raw.get("edit_at"), bool):
                body["edit_at"] = raw["edit_at"]
            if isinstance(raw.get("file_count"), int) and not isinstance(raw.get("file_count"), bool):
                body["file_count"] = raw["file_count"]
        self._history_files(raw, body, channel_id)
        base = Post(id=pid, channel_id=channel_id, root_id=str(body.get("root_id") or ""),
                    user_id=str(body.get("user_id") or ""), create_at=create_at,
                    message=str(body.get("message") or ""), raw=MappingProxyType(dict(body)))
        post = self.inner.with_links(base)  # the adapter's one mapping of Mattermost's JSON
        if is_person(post.user_id):
            post = dataclasses.replace(post, title="")  # a person's post is no ask of ours
        self._note_mm(pid, channel)
        post = dataclasses.replace(post, reactions=reactions)
        if pid in copies:
            self._add_history_reactions(copies[pid], reactions)  # a copy's are the NATS post's
        if is_person(post.user_id) and parse_post_id(post.root_id) and self._piece6(channel):
            # Plan B piece 6 (RT-6.11): a person's reply in the thread of a NATS post is read
            # with that thread, as a live one is (Mattermost has it under the copy's id).
            self._person_replies[post.id] = post
            while len(self._person_replies) > self._memory:
                self._person_replies.popitem(last=False)
        return post

    @staticmethod
    def _history_files(raw: Mapping[str, Any], body: dict[str, Any], channel_id: str) -> None:
        """The files' ids a history post names (RT-6.42 step 2, RT-6.23 step 1, #528), by the
        live path's rule (`_person_post`): the bridge names them only while plan B piece 15
        is on for the channel; checked as a live body's (natsbus.file_ids) and kept with their
        channel, so get_file takes the bridge, which checks the file is in that channel. A
        malformed or oversized list is dropped: the post keeps its count, never an error."""
        body.pop("file_ids", None)  # a bot's post copies the answer: only checked ids stay
        listed = raw.get("file_ids")
        try:
            ids = natsbus.file_ids(listed) if isinstance(listed, list) else ()
        except natsbus.MessageError as exc:
            log.info("nats: a history post's file ids dropped, its count kept (%s)", exc)
            ids = ()
        if ids:
            body["file_ids"] = list(ids)  # with_links reads them (client.files_of)
            body["file_count"] = len(ids)
            files.saw([FileInfo(id=i) for i in ids], channel_id)

    def _add_history_reactions(self, target: str, reactions: Sequence[Reaction]) -> None:
        """The reactions of a checked copy are the NATS post's, as a live person's reaction on
        one is (`_on_person`): keep them in the memory's reaction bucket, so the post's read
        shows them after `_unmirrored` drops the copy."""
        got = parse_post_id(target)
        if got is None:
            return
        ch, seq = got
        if ch not in self._posts or seq not in self._posts[ch]:
            return  # the NATS post is not in the memory: nothing to show them on
        bucket = self._reacts.setdefault(seq, {})
        for reaction in reactions:
            key = (reaction.emoji_name, reaction.user_id)
            if key in bucket or len(bucket) < MAX_REACTIONS:
                bucket[key] = reaction.create_at

    async def _history_back(self, channel: str, *, since_ms: int | None,
                            pages: int) -> list[Post] | None:
        """A channel's people's posts of the window from `since_ms` on, read from the newest
        post back (#457), oldest first: each request is one Mattermost page on the bridge, and
        the page cap leaves out the OLDEST posts, never people's newest. At most `pages` pages,
        deduped by post id; a failed or malformed answer is nothing, never Mattermost's posts.
        None when the bridge is older and refuses the newest read: the caller walks forward
        (`_history_posts`), and the newest read is asked again after
        HISTORY_NEWEST_RETRY_SEC."""
        if (self._no_newest_at is not None
                and time.monotonic() - self._no_newest_at < HISTORY_NEWEST_RETRY_SEC):
            return None
        since = self._history_since(since_ms)
        raws: list[Mapping[str, Any]] = []
        seen: set[str] = set()
        before = ""
        more_left = False
        try:
            for page in range(max(0, pages)):
                try:
                    last, got = await self._history(channel, since=since, newest=True, before=before)
                except Exception as exc:  # noqa: BLE001 — an older bridge, or the read failed
                    if all(part in str(exc) for part in _NO_NEWEST):  # at any page: old and new bridges may answer in turn
                        self._no_newest_at = time.monotonic()
                        log.info("nats: the bridge does not read ~%s newest first yet: it walks forward",
                                 channel)
                        return None
                    raise
                if last is None:
                    break
                for raw in got:
                    pid = raw.get("id") if isinstance(raw, Mapping) else None
                    if isinstance(pid, str) and pid and pid not in seen:
                        seen.add(pid)
                        raws.append(raw)
                if last.get("more") is not True:
                    break
                nxt = last.get("before")
                if not isinstance(nxt, str) or not _ID.fullmatch(nxt) or nxt == before:
                    log.warning("nats: the history read of ~%s says more but names no cursor", channel)
                    break
                before = nxt
                if page + 1 >= max(0, pages):
                    more_left = True
        except Exception as exc:  # noqa: BLE001 — the read is empty, never Mattermost
            log.warning("nats: the history read of ~%s failed (%s): nothing read",
                        channel, str(exc)[:200])
            return []
        self._no_newest_at = None
        if more_left:
            log.warning("nats: the history read of ~%s stopped at %d pages: its oldest posts are left "
                        "out", channel, pages)
        raws.reverse()  # newest first as read: reversed, a stable sort keeps one millisecond's order
        raws.sort(key=lambda raw: at if isinstance(at := raw.get("create_at"), int) else 0)
        try:
            copies = await self._history_copies(channel, raws)
            posts = [post for post in (self._history_post(channel, raw, copies) for raw in raws)
                     if post is not None]
        except Exception as exc:  # noqa: BLE001 — a malformed answer maps to nothing
            log.warning("nats: the history read of ~%s did not map (%s): nothing read",
                        channel, str(exc)[:200])
            return []
        if since_ms is not None and since_ms > 0:
            posts = [post for post in posts if post.create_at >= since_ms]  # since, as Mattermost's
        return posts

    async def _history_posts(self, channel: str, *, since_ms: int | None, per_page: int | None,
                             pages: int = HISTORY_PAGES) -> list[Post]:
        """A channel's people's posts from the bridge, oldest first.

        The bridge answers the OLDEST `limit` posts from `since` on, so the first request asks
        with the caller's `per_page` once and later ones with the full page, walking forward
        while `more`. At most `pages` pages, deduped by post id; a failed or malformed answer is
        nothing, never Mattermost's posts.
        """
        posts, _more = await self._history_walk(channel, since_ms=since_ms, per_page=per_page,
                                                pages=pages)
        return posts

    async def _history_walk(self, channel: str, *, since_ms: int | None, per_page: int | None,
                            pages: int = HISTORY_PAGES, strict: bool = False,
                            cursor_out: list[int] | None = None) -> tuple[list[Post], bool]:
        """`_history_posts` with whether the page cap left `more` posts unread (the oldest
        window, not the newest). `strict`: a failed or malformed answer raises instead of
        reading nothing (the replay tries again). `cursor_out` gets the cursor of the next
        unread page when the page cap left posts unread (the replay goes on there)."""
        if per_page is not None and per_page <= 0:
            return [], False
        since = self._history_since(since_ms)
        # The first request asks with the caller's per_page once; later pages ask the full page,
        # since the bridge answers the OLDEST window from `since` on.
        limit = HISTORY_LIMIT if per_page is None else min(max(1, per_page), HISTORY_LIMIT)
        raws: list[Mapping[str, Any]] = []
        seen: set[str] = set()
        cursor = since
        more_left = False
        try:
            for page in range(max(0, pages)):
                last, got = await self._history(channel, since=cursor, limit=limit)
                if last is None:
                    break
                for raw in got:
                    if not isinstance(raw, Mapping):
                        continue
                    pid = raw.get("id")
                    if not isinstance(pid, str) or not pid or pid in seen:
                        continue
                    seen.add(pid)
                    raws.append(raw)
                more = last.get("more") is True
                if not more:
                    break
                nxt = last.get("next")
                if not isinstance(nxt, int) or isinstance(nxt, bool) or nxt <= cursor:
                    log.warning("nats: the history read of ~%s says more but names no cursor", channel)
                    break
                cursor = nxt
                if page + 1 >= max(0, pages):
                    more_left = True  # the page cap, with posts still past it
                    break
                limit = HISTORY_LIMIT  # reach the newest side of the oldest-first answer
        except Exception as exc:  # noqa: BLE001 — the read is empty, never Mattermost
            log.warning("nats: the history read of ~%s failed (%s): nothing read",
                        channel, str(exc)[:200])
            if strict:
                raise
            return [], False
        if more_left:
            log.warning("nats: the history read of ~%s stopped at %d pages (cursor %d) with more "
                        "remaining: this is the oldest window, not the newest",
                        channel, pages, cursor)
        try:
            copies = await self._history_copies(channel, raws)
            posts = [post for post in (self._history_post(channel, raw, copies) for raw in raws)
                     if post is not None]
        except Exception as exc:  # noqa: BLE001 — a malformed answer maps to nothing
            log.warning("nats: the history read of ~%s did not map (%s): nothing read",
                        channel, str(exc)[:200])
            if strict:
                raise
            return [], False
        if since_ms is not None and since_ms > 0:
            posts = [post for post in posts if post.create_at >= since_ms]  # since, as Mattermost's
        if cursor_out is not None and more_left:
            cursor_out.append(cursor)
        return posts, more_left

    async def _history_recent(self, channel: str, per_page: int,
                              pages: int = HISTORY_PAGES) -> list[Post]:
        """The newest `per_page` posts of a channel with no cursor.

        The bridge answers the oldest window from `since` on, so a read from 14 days back
        presents the oldest posts as recent. Walk the narrowest window that holds them whole:
        one day, else three, else fourteen; stop when `per_page` posts are there without
        `more`. A window still `more` at the page cap is returned as it is (widening could only
        push the newest posts further away).
        """
        if per_page <= 0:
            return []
        now = self._history_now_ms()
        posts: list[Post] = []
        for days in (1, 3, 14):
            posts, more = await self._history_walk(
                channel, since_ms=now - days * 24 * 60 * 60 * 1000, per_page=per_page,
                pages=pages)
            if more or len(posts) >= per_page:
                return posts
        return posts

    async def _history_thread(self, channel: str, post_id: str) -> Thread:
        """A person's thread from the bridge: the answer's root and posts in Mattermost's
        order. A failed or malformed answer (a root that is no Mattermost id of its posts) is
        an empty thread, never Mattermost's."""
        try:
            return await self._history_thread_at(channel, post_id)
        except Exception as exc:  # noqa: BLE001 — nothing read, never Mattermost
            log.warning("nats: the history read of thread %s in ~%s failed (%s): nothing read",
                        post_id, channel, str(exc)[:200])
            return Thread(post_id)

    async def _history_thread_at(self, channel: str, post_id: str) -> Thread:
        """`_history_thread` that raises: a request failure, a malformed answer, or a root
        that is no Mattermost id of its posts. The root must be a top-level post; a reply
        whose Mattermost root is not this thread is dropped, as a live event's root check."""
        last, got = await self._history(channel, thread=post_id, limit=HISTORY_LIMIT)
        raws = [raw for raw in got if isinstance(raw, Mapping)]
        root = _text(last, "thread") if last is not None else ""
        if not _ID.fullmatch(root):
            raise _HistoryError("the bridge's history thread names no root")
        kept: list[Mapping[str, Any]] = []
        for raw in raws:
            pid = _text(raw, "id")
            if not pid:
                continue
            if pid == root:
                if _text(raw, "root_id"):
                    continue  # the root is a top-level post
            elif _text(raw, "root_id") != root:
                continue  # a reply of another thread (or a top-level post): not this one
            kept.append(raw)
        copies = await self._history_copies(channel, kept)
        posts = [post for post in (self._history_post(channel, raw, copies) for raw in kept)
                 if post is not None]
        if not any(p.id == root for p in posts):
            raise _HistoryError("the bridge's history thread has no root among its posts")
        self._note_mm(root, channel)
        return Thread(root, order=tuple(p.id for p in posts), posts=tuple(posts))

    def _piece5_homes(self) -> list[str]:
        """The channels whose people read through the bridge now (piece 5 on, switch known):
        the homes, then the guests and the lobby over NATS (piece 12, #430)."""
        return [ch for ch in self._channels() if self._piece5(ch)]

    @staticmethod
    def _thread_not_in(exc: BaseException) -> bool:
        """The bridge's "not this channel" answers: its code says one of them (the thread lies
        elsewhere, the agent's bot is not a member, the agent announced no membership of the
        channel), never its words. While a bridge from before this release is still met, its
        three texts answer too — one release, then the code alone (#437's review: an old bridge
        sends none, and a session must not raise where it once fell back)."""
        if getattr(exc, "code", "") == "not_this_channel":
            return True
        text = str(exc)
        return ("the thread is not in ~" in text or "not a channel of that agent" in text
                or "the agent's bot is not in " in text)

    async def _own_membership_seen(self, channels: Sequence[str]) -> None:
        """#856: wait up to THREAD_READY_SEC until this session's own membership of each of
        `channels` came back on the presence stream (the bridge reads the same stream) and the
        bridge's record of this session's own bot is there (the bridge reads history only with
        that bot, which it makes after the session's first presence); returns at once when both
        are, or without a bus; waits at most once per session. Never raises."""
        bus = self._live()
        if bus is None or not bus.name or self._thread_ready_waited:
            return
        self._thread_ready_waited = True  # once per session: a bridge that never makes the bot costs one wait
        name = bus.name

        def ready() -> bool:
            rec = bus.bot_record(name)
            return rec is not None and bool(rec.bot) and all(bus.is_member(ch, name) for ch in channels)

        loop = asyncio.get_running_loop()
        end = loop.time() + THREAD_READY_SEC
        while not ready() and loop.time() < end:
            await asyncio.sleep(0.1)

    async def _history_thread_any(self, post_id: str) -> Thread | None:
        """The thread of a post id the session never read, from the piece-5 channel it belongs to:
        each such channel is asked (the bridge's request needs one). Only an answer coded
        `not_this_channel` means "not this one" - whether the thread lies elsewhere, the agent's
        bot is not a member, or the agent announced no membership of the channel; any other
        failure raises, never Mattermost's read. None means no piece-5 channel has the post.

        One deadline for the whole walk (#481's review, low 3): each read may take the bridge
        up to the bridge's HISTORY_SEC, so a stale bridge would cost that per channel; the walk asks nothing
        when no channel is switched, and the deadline makes it one wait in all."""
        channels = self._piece5_homes()
        if not channels:
            return None
        try:
            async with asyncio.timeout(bridge_requests.HISTORY_SEC):
                # #856: the bridge answers a history read only for a member it has read; a
                # session that just started has announced its membership, but the bridge may
                # not have read it yet. Wait for the own announcement to come back on the
                # presence stream, then ask again a few times before "no home has it".
                await self._own_membership_seen(channels)
                for delay in (*THREAD_RETRY_SEC, None):
                    for home in channels:
                        try:
                            return await self._history_thread_at(home, post_id)
                        except bridge_requests.RequestError as exc:
                            # `pending`: the bridge is not ready for this agent yet (its owner's
                            # binding, #856), asked again like "not this channel"
                            if self._thread_not_in(exc) or getattr(exc, "code", "") == PENDING_CODE:
                                continue
                            raise
                    if delay is not None:
                        await asyncio.sleep(delay)
                return None
        except TimeoutError:
            log.warning("nats: the bridge did not answer the thread lookup within %.0f s",
                        bridge_requests.HISTORY_SEC)
            raise NatsPortRefusal(
                "the bridge did not answer the lookup of that post's thread within "
                f"{bridge_requests.HISTORY_SEC:.0f} s: ask again, or pass the channel it is in") from None

    async def _history_reactions_any(self, post_id: str) -> list[Reaction] | None:
        """`_history_reactions` for a post id the session never read, from the piece-5 channel it
        belongs to; None when no piece-5 channel has it, a failure raises as in
        `_history_thread_any`, whose one deadline for the whole walk this shares (#481)."""
        channels = self._piece5_homes()
        if not channels:
            return None
        try:
            async with asyncio.timeout(bridge_requests.HISTORY_SEC):
                for home in channels:
                    try:
                        thread = await self._history_thread_at(home, post_id)
                    except bridge_requests.RequestError as exc:
                        if self._thread_not_in(exc):
                            continue
                        raise
                    return [reaction for post in thread.posts if post.id == post_id
                            for reaction in post.reactions]
                return None
        except TimeoutError:
            log.warning("nats: the bridge did not answer the thread lookup within %.0f s",
                        bridge_requests.HISTORY_SEC)
            raise NatsPortRefusal(
                "the bridge did not answer the lookup of that post's thread within "
                f"{bridge_requests.HISTORY_SEC:.0f} s: ask again, or pass the channel it is in") from None

    async def _history_reactions(self, channel: str, post_id: str) -> list[Reaction]:
        """A post's reactions from the bridge's thread answer. A failed answer or a post it
        does not carry gives nothing, never Mattermost's reactions."""
        try:
            _, got = await self._history(channel, thread=post_id, limit=HISTORY_LIMIT)
        except Exception as exc:  # noqa: BLE001 — nothing read, never Mattermost
            log.warning("nats: the history read of reactions on %s in ~%s failed (%s): nothing read",
                        post_id, channel, str(exc)[:200])
            return []
        raw = next((row for row in got if isinstance(row, Mapping) and row.get("id") == post_id), None)
        return self._history_reaction_list(channel, post_id, raw) if raw is not None else []

    async def thread(self, post_id: str) -> Thread:
        got = parse_post_id(post_id)
        if got is None:
            channel = self._mm_post_channel.get(post_id)
            if channel is not None:
                if self._piece5(channel):
                    return await self._history_thread(channel, post_id)
            else:
                # The id names no channel: ask each piece-5 channel first (the bridge's request
                # needs one). None means no such home has it; any other failure raised above.
                found = await self._history_thread_any(post_id)
                if found is not None:
                    return found
            # A known channel without the switch, or no piece-5 channel with the post: only the
            # bridge's explicit "the thread is not in ~<channel>" reaches Mattermost here — and a
            # session without a bot has no Mattermost at all, so it reads an empty thread there
            # (RT-6.18 step 13; #431's review).
            if identity.bot_less(self):
                # #856: never an empty thread without a word: no home of this session has the
                # post, or the bridge does not count this session as a member yet
                raise NatsPortRefusal(
                    "no home of this session has that post, or the bridge does not count this "
                    "session as a member there yet: ask again in a moment, or pass a post id this "
                    "session read")
            found = await self.inner.thread(post_id)
            if self._closed12 and any([await self._closed_channel(p.channel_id) for p in found.posts]):
                return Thread(post_id)  # a closed channel's thread reads empty (piece 12)
            return found
        ch, seq = got
        self._home(ch)
        known = self._posts[ch].get(seq) if ch in self._posts else None
        if known is None:
            raise BusNotFound("the post is not in this session's NATS memory")
        root = known.root_id or known.id
        posts = [p for p in self._channel_posts(ch) if root in (p.id, p.root_id)]
        if not any(p.id == root for p in posts):
            raise BusNotFound("the thread's root is no longer in this session's NATS memory")
        people = [p for p in self._person_replies.values() if p.root_id == root]  # plan B piece 6
        if people:
            posts = sorted([*posts, *people], key=lambda p: p.create_at)
        return Thread(root, order=tuple(p.id for p in posts), posts=tuple(posts))

    async def post_channel_id(self, post_id: str) -> str:
        got = parse_post_id(post_id)
        if got is None:
            return await self.inner.post_channel_id(post_id)
        ids = await self.resolve()
        if got[0] not in ids:
            raise BusNotFound("the post's channel is no NATS home of this session")
        return ids[got[0]]

    def _merged(self, name: str, others: Iterable[Post], keep: Callable[[Post], bool]) -> list[Post]:
        """A NATS home's posts (those `keep` lets through) and Mattermost's `others` in
        the same channel (a person's post, an ask, a BYE), oldest first."""
        got = {p.id: p for p in others}
        if self._person_replies:
            # plan B piece 6: a person's reply to an ask over NATS, in the NATS post's thread
            # (Mattermost has it under the copy's id)
            cid = (self._ids or {}).get(name)
            got.update({p.id: p for p in self._person_replies.values() if p.channel_id == cid and keep(p)})
        got.update({p.id: p for p in self._channel_posts(name) if keep(p)})
        return sorted(got.values(), key=lambda p: p.create_at)

    async def channel_posts(self, channel_id: str, *, per_page: int | None = None,
                            since_ms: int | None = None) -> list[Post]:
        if await self._closed_channel(channel_id):
            return []
        name = await self.nats_name(channel_id)
        if name is not None and self._piece5(name):
            if since_ms is None and per_page is not None:
                mm = await self._history_recent(name, per_page)  # newest N: narrow, then widen
            else:
                mm = await self._history_posts(name, since_ms=since_ms, per_page=per_page)
        else:
            mm = await self._people_read(name, lambda: self.inner.channel_posts(
                channel_id, per_page=per_page, since_ms=since_ms))
        if name is None:
            return mm
        mm = await self._unmirrored(name, mm)  # the bridge's copies: NATS has them (RT-6.36 step 4)
        posts = self._merged(name, mm, lambda p: since_ms is None or p.create_at >= since_ms)
        posts.reverse()  # newest first
        return posts[:per_page] if per_page is not None else posts

    async def list_recent(self, *, channel_id: str | None = None, per_page: int = 20,
                          since_ms: int | None = None) -> list[Post]:
        cid = await self._home_or(channel_id)
        if await self._closed_channel(cid):
            return []
        name = await self.nats_name(cid)
        if name is not None and self._piece5(name):
            if since_ms is None:
                mm = await self._history_recent(name, per_page)  # newest N: narrow, then widen
            else:
                mm = await self._history_posts(name, since_ms=since_ms, per_page=per_page)
        else:
            mm = await self._people_read(name, lambda: self.inner.list_recent(
                channel_id=channel_id, per_page=per_page, since_ms=since_ms))
        if name is None:
            return mm
        mm = await self._unmirrored(name, mm)  # the bridge's copies: NATS has them (RT-6.36 step 4)
        posts = self._merged(name, mm, lambda p: since_ms is None or p.create_at >= since_ms)
        if since_ms is None:
            posts = posts[-per_page:] if per_page > 0 else []
        return [self.inner.with_links(p) for p in posts]

    async def posts_after(self, since_ms: int, *, channel_id: str | None = None,
                          max_pages: int = 25) -> list[Post]:
        cid = await self._home_or(channel_id)
        if await self._closed_channel(cid):
            return []
        name = await self.nats_name(cid)
        if name is not None and self._piece5(name):
            # the whole window, newest first (#457); an older bridge: forward, as before
            got = await self._history_back(name, since_ms=since_ms, pages=max(0, max_pages))
            mm = got if got is not None else await self._history_posts(
                name, since_ms=since_ms, per_page=None, pages=max(0, max_pages))
        else:
            mm = await self._people_read(name, lambda: self.inner.posts_after(
                since_ms, channel_id=channel_id, max_pages=max_pages))
        if name is None:
            return mm
        mm = await self._unmirrored(name, mm)  # the bridge's copies: NATS has them (RT-6.36 step 4)
        return self._merged(name, mm, lambda p: p.create_at >= since_ms)  # since, as Mattermost's

    async def reactions(self, post_id: str) -> list[Reaction]:
        got = parse_post_id(post_id)
        if got is None:
            channel = self._mm_post_channel.get(post_id)
            if channel is not None:
                if self._piece5(channel):
                    return await self._history_reactions(channel, post_id)
            else:
                # The id names no channel: ask each piece-5 channel first, as `thread` does.
                found = await self._history_reactions_any(post_id)
                if found is not None:
                    return found
            if identity.bot_less(self):
                return []  # no Mattermost without a bot, and no piece-5 channel holds the post
            if self._closed12 and await self._closed_channel(await self.inner.post_channel_id(post_id)):
                return []  # a post of a closed channel has no reactions to read (piece 12)
            # A known channel without the switch, or no piece-5 channel with the post: only the
            # bridge's explicit "the thread is not in ~<channel>" reaches Mattermost here.
            return await self.inner.reactions(post_id)
        ch, seq = got
        self._home(ch)
        if ch not in self._posts or seq not in self._posts[ch]:
            return []
        return list(self._shown(ch, seq).reactions)

    async def member_channels(self) -> list[UnreadChannel]:
        """The adapter's, a NATS home marked `nats` with its newest remembered
        NATS post as `nats_last_post_at` (Mattermost does not know it): its NATS
        posts have a read watermark of their own (watermark.lane), and the unread
        count and the inbox's backfill compare each lane's newest with its mark. Without a
        Mattermost bot (identity.bot_less, plan B piece 14c-2b) no Mattermost read: the NATS
        homes, guests and lobby are the rows, each with its NATS lane and its Mattermost lane
        dated by the newest person's post delivered over NATS (#450)."""
        bot_less = identity.bot_less(self)
        rows = [] if bot_less else await self.inner.member_channels()
        ids = await self.resolve()
        newest = {ids[ch]: max((p.create_at for p in mem.values()), default=0)
                  for ch, mem in self._posts.items() if ch in ids}
        homes = set(ids.values())
        out = [dataclasses.replace(r, nats=True, nats_last_post_at=newest.get(r.channel_id, 0))
               if r.channel_id in homes else r for r in rows if r.channel_id not in self._closed_ids]
        # A guest or the lobby over NATS (plan B piece 12) the bot is no Mattermost member of:
        # a row of its own, so the count and the backfill read its NATS lane (RT-6.22 step 7).
        have = {r.channel_id for r in rows}
        more = ({ch: cid for ch, cid in ids.items() if cid not in self._closed_ids} if bot_less
                else self._extra_ids())
        # Without a bot no Mattermost read dates a row's Mattermost lane, where a person's posts
        # are (their Mattermost id): the newest one delivered over NATS does, or a person's post
        # that came before the first wait_for_events is never read (#450, RT-6.36 step 4).
        out += [UnreadChannel(cid, "O", name=ch, nats=True, nats_last_post_at=newest.get(cid, 0),
                              last_post_at=self._people_post_at.get(ch, 0) if bot_less else 0)
                for ch, cid in more.items() if cid not in have]
        return out

    # --- the senders: agent names, no Mattermost accounts ----------------------------------------
    def _person_name(self, user_id: str) -> str:
        """The name a person over NATS is shown with: the bridge's (display only)."""
        return self._person_names.get(user_id) or user_id[len(PERSON):]

    def _name2(self, user_id: str, bots: dict[str, tuple[str, natsbus.BotRecord]]) -> str:
        """The name of a Mattermost account id from NATS records alone (plan B piece 2, RT-6.37
        step 6): the bridge's bot record names the agent's bot (its username); the login
        service's fresh account record names a person (its name); an id in no record is named by
        itself: no Mattermost call."""
        if user_id in bots:
            return bots[user_id][1].username or user_id
        bus = self._live()
        person = bus.account_person(user_id) if bus is not None else None
        return person[1] if person is not None else user_id

    def _known2(self, ids: set[str]) -> tuple[dict[str, tuple[str, natsbus.BotRecord]], set[str]]:
        """Plan B piece 2 (RT-6.37 step 6): the bridge's bot records and those of the Mattermost
        ids `ids` the NATS records know: a bot of a fresh bot record, an account the login
        service's fresh record binds to a person. Every other id (a registrar's or other bot in
        the lobby, a guest channel, the Mattermost half of a split home, a bot whose record
        lapsed) is answered by Mattermost as with the switch off: never a person by default.
        ({}, set()) with the switch off."""
        if not self._piece2():
            return {}, set()
        bots = self._bots2()
        bus = self._live()
        return bots, {i for i in ids if i in bots or (bus is not None and bus.account_person(i) is not None)}

    async def usernames(self, user_ids: set[str]) -> dict[str, str]:
        relayed = {i: self._relay_names[i] for i in user_ids if i in self._relay_names}
        user_ids = set(user_ids) - set(relayed)  # RT-6.47: the bot a relayed DM stated
        nats = {i for i in user_ids if is_nats_user(i)}
        people = {i for i in user_ids if is_person(i)}
        rest = set(user_ids) - nats - people
        bots, known = self._known2(rest)
        rest -= known
        if rest and identity.bot_less(self):
            # Without a bot Mattermost cannot be read (#479): an id in no record (the bot of a
            # session from before the switch whose record lapsed, another bot) is named by itself.
            unread = {i: i for i in rest}
        else:
            unread = await self.inner.usernames(rest) if rest else {}
        out = {i: self._name2(i, bots) for i in known} | unread
        return relayed | out | {i: i for i in nats} | {i: self._person_name(i) for i in people}

    async def username(self, user_id: str) -> str:
        if user_id in self._relay_names:
            return self._relay_names[user_id]  # RT-6.47: a bot a relayed DM came from
        if is_person(user_id):
            return self._person_name(user_id)
        if is_nats_user(user_id):
            return user_id
        bots, known = self._known2({user_id})
        if known:
            return self._name2(user_id, bots)
        # without a bot no Mattermost read (#479): an id in no record is named by itself
        return user_id if identity.bot_less(self) else await self.inner.username(user_id)

    async def agents(self, user_ids: set[str]) -> set[str]:
        nats = {i for i in user_ids if is_nats_user(i)}
        rest = {i for i in user_ids if not is_nats_user(i) and not is_person(i)}
        # plan B piece 2: an id the records know is an agent when it is the bridge's bot of a
        # NATS name, a person's account is none; Mattermost answers for the rest (_known2)
        bots, known = self._known2(rest)
        rest -= known
        # RT-6.47: a bot whose DM the bridge relayed is an agent's bot, no Mattermost read (a
        # session without a bot cannot ask; gate.author_classes asks for every event)
        relayed = {i for i in rest if i in self._relay_descriptions}
        rest -= relayed
        # Without a bot no Mattermost read (#479): an id in no record is no agent (fail closed, as
        # an owner that cannot be read is foreign).
        asked = await self.inner.agents(rest) if rest and not identity.bot_less(self) else set()
        return (known & set(bots)) | relayed | asked | nats

    async def agent_owner(self, user_id: str, *, at: float | None = None) -> str | None:
        # `at` (server time) judges a post read back by the record that covered its time
        # (#438); no approval path passes it, and without it the live rule holds.
        # A bot whose DM the bridge relayed (RT-6.47): its owner is the one the bridge checked
        # against the owner Mattermost keeps (dmrelay.CheckedOwner, as owners.decide does on
        # the Mattermost path), never the description alone; '' (foreign) when the bridge names
        # none, an older bridge included.
        if user_id in self._relay_descriptions:
            return self._relay_owners.get(user_id, "")
        # A NATS sender's owner is the one its presence proves (RT-6.37), else "" (an
        # owner that is none), which is foreign for the peer split (owners.read); not
        # None, which is "not readable" (also foreign, ADR-016, but logged as an outage).
        if is_person(user_id):
            return ""  # a person, no agent (RT-6.42)
        if not is_nats_user(user_id):
            bots, known = self._known2({user_id})
            if known:
                # plan B piece 2: no Mattermost read; the bridge's bot of a NATS name is judged
                # as the name is, a person's account has no owner (RT-6.37 step 6)
                return (await self.agent_owner(bots[user_id][0], at=at)) if user_id in bots else ""
        if self._piece4():
            return await self._owner4(user_id, at=at)
        if not is_nats_user(user_id):
            return await self.inner.agent_owner(user_id)
        if self._bus is None or self._fatal is not None:
            return ""
        if self._records_on() and self._circle(user_id) is None:
            # The login service writes records (one was seen in this process): a sender
            # without a usable one (none, expired, malformed, another anchor than its
            # presence) has no owner. The name comparison is only for a bus whose login
            # service writes none; it never comes back by an expiry (ADR-016).
            return ""
        return self._bus.owner_of(user_id)

    async def agent_anchor(self, user_id: str) -> str | None:
        """A relayed bot's checked owner as the login service's anchor (#472, RT-6.47 step 9):
        the anchor of the account record that binds the owner's Mattermost account, as the
        bridge stated it beside the checked owner; '' when none binds, an older bridge
        included, and the bot is foreign to this session then. None for a bot no relay
        named, and while owners are compared by names (piece 4 off: the checked owner's
        username decides, as before #472)."""
        if user_id not in self._relay_descriptions or not self._piece4():
            return None
        return self._relay_anchors.get(user_id, "")

    async def owner_reason(self, user_id: str) -> str:
        """Why no owner was read for `user_id` now (#429 point 3), for the event's
        `owner_reason`: `record expired`, `no record`, or `no bot link without a bot`.
        Display only: `agent_owner` alone decides, and it stays fail-closed."""
        if is_person(user_id):
            return "no agent"
        bus = self._live()
        if bus is None:
            return "the bus is not readable now"
        name = user_id
        if not is_nats_user(user_id):
            bots, known = self._known2({user_id})
            if known and user_id in bots:
                name = bots[user_id][0]  # a bridge bot: judged as its name
            elif known:
                return "no agent"
            else:
                # an agent's own bot (the mirror posts under it, RT-6.44): its link is the
                # bot's status, which only a session with a bot can read
                name = await self._linked_name(user_id)
                if not name:
                    if not any(bus.bot_of(n) == user_id for n in bus.presence_snapshot()):
                        return "no bot link"
                    return ("no bot link without a bot" if identity.bot_less(self)
                            else "no bot link now")
        if bus.attestation_of(name) is not None:
            return ""  # a fresh record: foreign for another reason, never 'unknown'
        return "record expired" if bus.attestation_known(name) else "no record"

    def _circle(self, agent: str, *, at: float | None = None) -> AttestedCircle | None:
        """The agent's circle by anchors: its attestation, when the owner anchor in it is the
        one its presence subject pins; None otherwise (no usable attestation). With `at` (a post
        read from history, #438), the record that covered that time when the session kept one -
        it alone then, also against today's; when it kept none (the time is older than the
        short history, or before the session's start), the fresh one, as for a live post
        (decision 11 as corrected on 2026-12-02): never wider than the live judgement."""
        bus = self._bus if self._fatal is None else None
        if bus is None:
            return None
        att = (bus.attestation_covering(agent, at) if at is not None else None) or bus.attestation_of(agent)
        anchor = bus.anchor_of(agent)
        if att is None or not anchor or att.owner_anchor != anchor:
            return None
        return AttestedCircle(att.owner_anchor, frozenset(a for a, _ in att.trusted), att.cut,
                              att.owner_name, frozenset(n for _, n in att.trusted))

    def _records_on(self) -> bool:
        """The login service writes records; with plan B piece 4 on always: then no owner is
        ever compared by name (_owner4, the crown's claimants)."""
        bus = self._bus if self._fatal is None else None
        return self._piece4() or (bus is not None and bus.records_on())

    def _own_anchors(self) -> frozenset[str] | None:
        bus = self._bus if self._fatal is None else None
        att = bus.attestation_of(bus.name) if bus is not None else None
        return frozenset(a for a, _ in att.trusted) if att is not None else None

    async def attested_circle(self, user_id: str, *, at: float | None = None) -> AttestedCircle | None:
        if self._piece4():
            return await self._circle4(user_id, at=at)
        return self._circle(user_id, at=at) if is_nats_user(user_id) else None

    async def own_anchors(self) -> frozenset[str] | None:
        return self._own_anchors()

    # --- plan B piece 4: trusted humans and owners from the login service (RT-6.41 step 6) ------
    async def _for_mattermost(self, message: str) -> str:
        """A post that goes on to Mattermost while plan B piece 6 is on in this home: `humans_among`
        knows only the directory's people then, so the text is checked again with Mattermost's
        lookup (`unmention`, the server's), and a person's @-mention turns plain as before
        (RT-6.11 step 1). Off, or without the server's check, the text as it is; fails open."""
        fn = self.unmention
        if fn is None or not self._piece6(self._s.home):
            return message
        try:
            return await fn(self.inner, message)
        except Exception as exc:  # noqa: BLE001 — as the server's check: never block a post
            log.info("nats: the mention check for Mattermost was skipped (%s)", type(exc).__name__)
            return message

    def _own_ask(self, post_id: str) -> bool:
        """Whether `post_id` is one of this session's open asks (ask_source); in doubt not."""
        try:
            return post_id in {a.mm for a in self._asks()}
        except Exception as exc:  # noqa: BLE001 — unknown: the mention check applies
            log.info("nats: the open asks were not read (%s)", type(exc).__name__)
            return False

    def _piece6(self, home: str) -> bool:
        """Whether the NATS home `home` runs plan B's asks over NATS (piece 6, RT-6.11):
        `planb.on(6, home)`. A switch that cannot be read counts as off: the old path."""
        try:
            return bool(home) and home in self._homes and bool(planb.on(6, home))
        except Exception as exc:  # noqa: BLE001 — in doubt off: the old path
            log.info("nats: the asks switch was not read (%s): the old path", type(exc).__name__)
            return False

    def _piece7(self, channel: str) -> bool:
        """Whether replies to and reactions on people's posts in `channel`, one of this session's
        NATS channels, go over NATS (plan B piece 7, RT-6.42 step 13): `planb.on(7, channel)`. A
        switch that cannot be read counts as off: the old path."""
        try:
            return bool(channel) and channel in self._channels() and bool(planb.on(REPLY_PIECE, channel))
        except Exception as exc:  # noqa: BLE001 — in doubt off: the old path
            log.info("nats: the replies switch was not read (%s): the old path", type(exc).__name__)
            return False

    def _piece11(self, channel: str) -> bool:
        """Whether the channel takes its people from NATS alone (plan B piece 11, RT-6.42 step 12):
        `planb.on(11, channel)`. A switch that cannot be read counts as off: the old path."""
        try:
            return bool(channel) and bool(planb.on(PEOPLE_PIECE, channel))
        except Exception as exc:  # noqa: BLE001 — in doubt off: the old path
            log.info("nats: the people switch was not read (%s): the old path", type(exc).__name__)
            return False

    def people_unheard(self) -> list[str]:
        """The bus's channels whose people this session does not hear now (plan B piece 11,
        RT-6.42 step 12): the switch on and no fresh signal of the bridge; sorted. Read live,
        for bus_info (lease.nats_notes)."""
        bus = self._live()
        return sorted(ch for ch in self._people_channels()
                      if self._piece11(ch) and not (bus is not None and bus.people_switched(ch)))

    def _piece4(self) -> bool:
        """Whether this home takes every check of a trusted human and every agent's owner from
        the login service (plan B piece 4): `planb.on(4, home)`. A switch that cannot be read
        counts as off: the old path, the Mattermost ids and the bots' descriptions."""
        try:
            return bool(self._s.home) and bool(planb.on(4, self._s.home))
        except Exception as exc:  # noqa: BLE001 — in doubt off: the old path
            log.info("nats: the trust switch was not read (%s): the old path", type(exc).__name__)
            return False

    @property
    def trusted_source(self) -> str:
        """Where the trusted humans come from (bus_info, RT-6.8): with piece 4 on, the login
        service's attestation of this session; else the adapter's."""
        if not self._piece4():
            return str(getattr(self.inner, "trusted_source", ""))
        bus = self._live()
        if bus is not None and bus.attestation_of(bus.name) is not None:
            return "the login service's attestation of this session (plan B piece 4)"
        return "none yet: no fresh attestation of this session from the login service (plan B piece 4)"

    def own_attestation(self) -> Attestation | None:
        """This session's own fresh attestation by the login service (RT-6.41), None without
        one or a bus; logs nothing (bus_info's `attestation` without a bot, #599)."""
        bus = self._live()
        return bus.attestation_of(bus.name) if bus is not None and bus.name else None

    def _own_attestation(self) -> Attestation | None:
        """This session's own fresh attestation (RT-6.41), None without one; with piece 4 on,
        its absence is logged once, and its return."""
        bus = self._live()
        att = bus.attestation_of(bus.name) if bus is not None else None
        if att is None and not self._own_missing:
            self._own_missing = True
            log.warning("plan B piece 4: no fresh attestation of this session from the login service: "
                        "nobody counts as a trusted human and every other agent as foreign until it comes")
        elif att is not None and self._own_missing:
            self._own_missing = False
            log.info("plan B piece 4: the login service's attestation of this session is there again")
        return att

    def _attested_humans(self) -> dict[str, str]:
        """Piece 4: this session's trusted humans, {id: name}, by the anchors of its own fresh
        attestation alone: first each Mattermost account the login service's record binds to
        one of them (RT-6.42 step 3; a stale record too, as the bridge reads it), then each
        anchor as a person over NATS (hu:<anchor>), under the name it was attested with. {}
        without a fresh attestation: nobody (fail closed). Nothing from the host's ids, no
        lookup with the bot token."""
        att = self._own_attestation()
        bus = self._live()
        if att is None or bus is None:
            return {}
        names = dict(att.trusted)
        out = {account: names[anchor] for account, anchor in sorted(bus.bound_accounts().items())
               if anchor in names}
        for anchor, name in att.trusted:
            out.setdefault(person_id(anchor), name)
        return out

    def _account_anchor(self, user_id: str) -> str:
        """Piece 4: the anchor of one of this session's trusted humans that the login service's
        record binds the Mattermost account `user_id` to; '' for every other account."""
        att = self._own_attestation()
        bus = self._live()
        if att is None or bus is None:
            return ""
        anchor = bus.bound_accounts().get(user_id, "")
        return anchor if anchor and any(a == anchor for a, _ in att.trusted) else ""

    def _account_approves(self, user_id: str) -> bool:
        """Piece 4: a Mattermost account approves as a person over NATS does: when the login
        service's record binds it to one of this session's attested trusted anchors (RT-6.41
        step 6, the owner's decision of 2026-11-27, #266). The binding was proven at a login
        (OpenID or LDAP) and the login service keeps the record only while Mattermost shows the
        account so; no approver flag, so no 15 minutes after a login. Without a fresh own
        attestation, nothing (fail closed)."""
        return bool(self._account_anchor(user_id))

    async def trust_closed(self) -> bool:
        """Piece 4 on and no fresh own attestation (RT-6.41 step 6): the gate and the owner
        split stay on and nobody is a peer, whatever the host configured (fail closed)."""
        return self._piece4() and self._own_attestation() is None

    def _judge_on_mattermost(self, event: ChatEvent) -> None:
        """Piece 4: a post or reaction that comes on Mattermost (a DM, a channel without the
        bridge's fresh signal) from an account the login service's record binds to a person is
        judged as it comes, as one over NATS is (_judge): without that account's approval
        (_account_approves; none while this session has no fresh own attestation) the reads
        mark it not_approver. One the session did not see come, the reads judge (unapproved)."""
        bus = self._live() if self._piece4() else None
        if bus is None:
            return
        key: tuple[str, ...]
        if isinstance(event, PostEvent):
            post = event.post
            if post.from_webhook or post.type or event.edited:
                return
            uid, key = post.user_id, ("post", post.id)
            anchor = bus.bound_accounts().get(uid, "")
        elif isinstance(event, ReactionEvent):
            r = event.reaction
            uid, anchor = r.user_id, bus.bound_accounts().get(r.user_id, "")
            key = ("reaction", r.post_id, r.emoji_name, anchor)
        else:
            return
        if anchor:
            self._judge(key, anchor, self._account_approves(uid))

    async def _owner4(self, user_id: str, *, at: float | None = None) -> str | None:
        """Piece 4: an agent's owner from the login service alone, never a bot's description
        (RT-6.24) nor a bare presence subject: the owner's name in the circle _circle4 finds.
        '' (no owner: foreign) without one; None (not readable: in doubt the owner split stays
        on, owners.mine) only for this session's own bot, so that a missing own attestation
        never turns the split off. With `at`, the record that covered the post's time (#438)."""
        circle = await self._circle4(user_id, at=at)
        if circle is not None:
            return circle.owner_name or circle.owner_anchor
        me = identity.key_now(self)
        return None if me and user_id == me else ""  # an unknown own key ('') is nobody's own

    async def _circle4(self, user_id: str, *, at: float | None = None) -> AttestedCircle | None:
        """Piece 4: the circle of the agent behind `user_id` from the login service's
        attestation (RT-6.41): a NATS sender's own; a Mattermost bot's that of the NATS name
        linked to it (_linked_name); a person's none."""
        if is_person(user_id):
            return None
        if is_nats_user(user_id):
            return self._circle(user_id, at=at)
        name = await self._linked_name(user_id)
        return self._circle(name, at=at) if name else None

    async def _linked_name(self, user_id: str) -> str:
        """Piece 4: the fresh NATS name linked to the Mattermost bot `user_id`, '' for none.
        This session's own bot is its own name. Any other bot only by the one test of a link
        (RT-6.37 step 6, `linked`): its status shows the name's tag and the name's presence
        names that very bot. When no fresh presence names the bot, nothing is read on
        Mattermost; else the bot's status is. With piece 2 on too, a bot of the bridge's fresh
        record is linked by that record alone, with no Mattermost read, and an account the
        login service binds to a person is no agent's bot; any other id is tested as with
        piece 2 off (RT-6.37 step 6)."""
        bus = self._live()
        if bus is None or not user_id:
            return ""
        if (me := identity.key_now(self)) and user_id == me:
            return bus.name
        bots, known = self._known2({user_id})
        if known:
            return bots[user_id][0] if user_id in bots else ""
        if not any(bus.bot_of(n) == user_id and bus.presence_of(n) != "offline"
                   for n in bus.presence_snapshot()):
            return ""
        if identity.bot_less(self):
            return ""  # without a bot no Mattermost read (#479): no link, so the bot has no owner
        try:
            username = (await self.inner.usernames({user_id})).get(user_id, "")
            user = (await self.inner.bots_named({username})).get(username.lower()) if username else None
        except Exception as exc:  # noqa: BLE001 — not read: no link, so the bot has no owner
            log.info("nats: the status of bot %s was not read (%s): no link", user_id, type(exc).__name__)
            return ""
        if user is None or user.id != user_id:
            return ""
        text = str((user.custom_status or {}).get("text") or "")
        return self.linked([{"id": user_id, "text": text}]).get(user_id, "")

    async def bot_description(self, user_id: str) -> str | None:
        if (desc := self._relay_descriptions.get(user_id)) is not None:
            return desc  # a relayed bot's, as the bridge read it (RT-6.47)
        # plan B piece 4: never a bot's description, nor the registrar's attestation of it
        return (None if is_nats_user(user_id) or is_person(user_id) or self._piece4()
                else await self.inner.bot_description(user_id))

    async def agent_attestation(self, user_id: str) -> str | None:
        return (None if is_nats_user(user_id) or is_person(user_id) or self._piece4()
                else await self.inner.agent_attestation(user_id))

    async def attestation_record(self, bot_id: str) -> str | None:
        return (None if is_nats_user(bot_id) or is_person(bot_id) or self._piece4()
                else await self.inner.attestation_record(bot_id))

    async def presences(self, user_ids: list[str]) -> dict[str, str]:
        """Mattermost's for its accounts; for a NATS sender its NATS presence (RT-6.37):
        online or away while fresh by the server's clock, else offline."""
        nats = [i for i in user_ids if is_nats_user(i)]
        rest = [i for i in user_ids if not is_nats_user(i) and not is_person(i)]
        out = await self.inner.presences(rest) if rest else {}
        out |= {i: "offline" for i in user_ids if is_person(i)}  # no Mattermost account (RT-6.42)
        bus = self._bus if self._fatal is None else None
        return out | {i: bus.presence_of(i) if bus is not None else "offline" for i in nats}

    def linked(self, rows: Iterable[Mapping[str, Any]]) -> dict[str, str]:
        """bot id -> NATS name, for the roster rows (dicts with `id` and `text`) whose bot
        and NATS name name each other (RT-6.37): the bot's status shows the name's tag AND
        the name's presence names the bot, and the name is not offline. A tag that fits
        more than one fresh name links none; a one-sided claim gives no link."""
        bus = self._bus if self._fatal is None else None
        if bus is None:
            return {}
        fresh = [n for n in bus.presence_snapshot() if bus.presence_of(n) != "offline"]
        out: dict[str, str] = {}
        for row in rows:
            tag = lease.link_of(str(row.get("text") or ""))
            if not tag:
                continue
            same = [n for n in fresh if natsbus.link_tag(n) == tag]
            if len(same) > 1 and tag not in self._ambiguous:
                self._ambiguous.add(tag)
                log.warning("nats: the link tag %s fits %d fresh NATS names: no bot is linked by it", tag, len(same))
            elif len(same) == 1:
                self._ambiguous.discard(tag)
            if len(same) == 1 and bus.bot_of(same[0]) == str(row.get("id")):
                out[str(row["id"])] = same[0]
        return out

    def ambiguous(self) -> list[str]:
        """The link tags that fit more than one fresh NATS name, as `linked` last saw them
        (RT-6.37); sorted."""
        return sorted(self._ambiguous)

    def owner_of(self, name: str) -> str:
        """The owner a NATS name's presence subject names, '' for none or no bus."""
        bus = self._bus if self._fatal is None else None
        return bus.owner_of(name) if bus is not None else ""

    # --- the crown (RT-6.38) ---------------------------------------------------------
    def down(self) -> str:
        """Why the NATS side is lost for good (a failed start), '' otherwise."""
        return str(self._fatal) if self._fatal is not None else ""

    async def prime(self) -> None:
        """Read this session's trusted humans, which the crown's standing rule needs:
        in doubt (ADR-016) the ones last read or configured, never "none" because a
        lookup failed (owners.names_in_doubt); only none configured lets every one stand."""
        # plan B piece 4: the names of this session's own attestation, no Mattermost lookup
        self._names, _ = await owners.names_in_doubt(self if self._piece4() else self.inner)

    def own_echo_age(self) -> float:
        """Seconds since this agent's own presence last came back over NATS, the larger of the
        monotonic and the wall-clock age (a sleep counts): the last proof the connection carried
        (lease._note_view, #539); infinite without a bus or with a wall clock set back."""
        bus = self._bus
        return bus.own_echo_proof_age() if bus is not None else float("inf")

    def crown_view(self, home: str) -> lease.CrownView | None:
        """The crown of the NATS home `home` as the bus says it (RT-6.38 step 2): the claimants
        with a fresh presence that are members of the channel, in claim order, of which those
        that stand by the Mattermost election's rule (lease.standing, owners from the
        presence subjects) may hold it; the holder is the first, or the taker of a handover that
        counts (_view_holder, #588). None, which is neither free
        nor mine, while the bus is not attached, failed, not connected or not synced, or the
        trusted humans were not read yet, or the echo of this agent's own presence (published
        every 30 s) has not come back for more than OWN_ECHO_SEC by the monotonic clock: a
        half-open connection delivers nothing, and the others take over after 90 s. Also None
        with records on (RT-6.38 step 1, #397) while this session's own attestation is not usable
        or a claimant's is missing or expired (not read yet, an outage of the login service):
        each session would otherwise see itself as the only claimant and hold the crown. A
        claimant whose fresh attestation names another anchor than its presence does not stand.
        The handover (step 12): a recorded one younger than HANDOVER_SEC whose holder and taker stand and
        has a claim marked `take` younger than TAKE_PENDING_SEC; take_pending: this session's
        own claim is such a pending take."""
        self._crown_why = ""
        bus = self._bus
        if (bus is None or self._fatal is not None or not bus.connected or not bus.synced
                or self._names is None or home not in self._homes
                or bus.own_echo_age() > natsbus.OWN_ECHO_SEC):
            return None
        me = bus.name
        info = bus.claim_info(home)
        order = natsbus.crown_candidates({a: seq for a, (seq, _) in info.items()}, bus.presence_snapshot(),
                                         bus.server_now, partial(bus.is_member, home),
                                         at={a: t for a, (_, t) in info.items()})
        agents: dict[str, owners.Owner | None] = {}
        records_on = self._records_on()
        if records_on:
            # With records the crown fails closed (#397): without a usable record of this
            # session, or with a claimant's record not known (none, expired), nobody can tell
            # who stands, so the view is unknown (never free, never mine) until they arrive. A
            # claimant whose fresh record names another anchor than its presence does not
            # stand at all, also when it is the only one (it would otherwise show as the holder).
            unread = [a for a in order if a != me and bus.attestation_of(a) is None]
            if self._circle(me) is None:
                unread.insert(0, me)
            if unread:
                said = ", ".join(unread)
                if said != self._crown_unread:
                    self._crown_unread = said
                    log.warning("crown over NATS not known: no usable login record of %s (RT-6.38)", said)
                self._crown_why = f"no usable login record of {said}: missing or expired"
                return None
            self._crown_unread = ""
            order = [a for a in order if self._circle(a) is not None]
        for a in dict.fromkeys([*order, me]):
            agents[a] = self._crown_owner(bus, a, records_on)
        election = lease.standing(order, me, self._names, agents, self._own_anchors())
        standing = election.ids
        why = ""
        if not standing:
            why = ("no claimant has a fresh presence and a membership of the home" if not order
                   else "this session has no owner beside an agent with an owner (its login record is not usable)"
                   if election.unbound else "the home has an agent of a foreign owner circle")
        mine = info.get(me)
        seen = dict.fromkeys([*info, *bus.presence_snapshot()])
        flags = bus.claim_flags(home)

        def pending(agent: str) -> bool:
            got = info.get(agent)
            return (got is not None and flags.get(agent, (False, ""))[0]
                    and bus.server_now - got[1] < natsbus.TAKE_PENDING_SEC)

        handover, handed_by, holder, awaited = self._crown_handover(bus, home, (me, order, standing), agents,
                                                                    records_on, info, pending)
        return lease.CrownView(me=me, holder=holder, candidates=tuple(standing),
                               member=bus.is_member(home, me),
                               claim_age=bus.server_now - mine[1] if mine is not None else None,
                               claimants=tuple(order), members=tuple(sorted(a for a in seen if bus.is_member(home, a))),
                               why=why, take_pending=pending(me), handover=handover,
                               takers=tuple(a for a in standing if a != me and pending(a)), handed_by=handed_by,
                               awaited=awaited, foreign=self._crown_foreign(election, order, me, agents))

    def _crown_foreign(self, election: lease.Election, order: Sequence[str], me: str,
                       agents: Mapping[str, owners.Owner | None]) -> tuple[tuple[str, str], ...]:
        """The claimants that keep everyone from the crown as a foreign owner circle (crown_view,
        RT-6.38 step 4): (NATS name, owner as people read it) in claim order, those with an owner
        that are no peer of this session (owners.is_peer, as lease.standing judges them); () while
        somebody stands or nobody does for another reason."""
        if election.ids or election.unbound or not order:
            return ()
        anchors = self._own_anchors()
        names = self._names or frozenset()
        return tuple((a, o.display()) for a in order
                     if a != me and (o := agents.get(a)) is not None and o.owner
                     and not owners.is_peer(o, names, anchors))

    def _crown_owner(self, bus: BusLike, agent: str, records_on: bool) -> owners.Owner:
        """The owner the standing rule reads of `agent` (crown_view): its login record's circle, else,
        with records on, none (not a name match), else its presence's owner."""
        circle = self._circle(agent)
        if circle is not None:
            return owners.Owner(owner=circle.owner_anchor, trusts=circle.trusted_anchors, cut=circle.cut,
                                attested=True, by_anchor=True)
        return owners.Owner(owner="" if records_on else bus.owner_of(agent), trusts=frozenset(), cut=False)

    def _crown_handover(self, bus: BusLike, home: str, who: tuple[str, Sequence[str], Sequence[str]],
                        agents: Mapping[str, owners.Owner | None], records_on: bool,
                        info: Mapping[str, tuple[int, float]], pending: Callable[[str], bool],
                        ) -> tuple[tuple[str, str, float] | None, str, str, str]:
        """(handover, handed_by, holder, awaited) of crown_view (RT-6.38 step 12, #588, #593); `who` is (this
        session, the claimants, those that stand). The bound: two crown beats from the later of the
        release claim and the taker's latest claim (its take), so a take late in the window still gets a
        full bound. Within it, a releaser that left after its release (bye or stale) still counts as
        standing when it stood then (_left_releaser): `release(to=)` and then `session_end` is the
        normal way, and its leaving must not hand the crown back to the claim order."""
        me, order, standing = who
        got = bus.handover(home)
        within = False
        ids = standing
        if got is not None:
            since = max(got[2], info.get(got[1], (0, 0.0))[1])
            within = bus.server_now - since < 2 * lease.crown_beat_sec()
            if within and self._left_releaser(bus, got[0], who, agents, records_on):
                ids = [*standing, got[0]]
        handover, handed_by = _handover_of(got, bus.server_now, me, ids, pending)
        awaited = "" if handover is not None else _awaited_of(
            got, bus.server_now, ids, within, lambda a: info.get(a, (0, 0.0))[1])
        return handover, handed_by, _view_holder(standing, handover, within, awaited), awaited

    def _left_releaser(self, bus: BusLike, releaser: str, who: tuple[str, Sequence[str], Sequence[str]],
                       agents: Mapping[str, owners.Owner | None], records_on: bool) -> bool:
        """The releaser of a handover is no claimant now (its bye, or its presence turned stale) yet
        stood when it released: the bus recorded the handover only while it was the first of the fresh
        members (natsbus), and its login record still makes it stand beside the claimants
        (lease.standing over them and it, as crown_view's own rule)."""
        me, order, _ = who
        if releaser in order or self._names is None or (records_on and self._circle(releaser) is None):
            return False
        both = {**agents, releaser: self._crown_owner(bus, releaser, records_on)}
        return releaser in lease.standing([*order, releaser], me, self._names, both, self._own_anchors()).ids

    def crown_unknown_why(self, home: str) -> str:
        """Why the last crown_view of a home was unknown for the login records (#397): '' when
        that was not the reason."""
        return self._crown_why

    def lowest_claim(self, home: str, names: Iterable[str]) -> str:
        """Of `names`, the one whose claim is first in claim order (server time, sequence) in
        the last known claims of `home`; '' when none of them has a known claim."""
        bus = self._bus if self._fatal is None else None
        if bus is None:
            return ""
        info = bus.claim_info(home)
        known = sorted((info[n][1], info[n][0], n) for n in names if n in info)
        return known[0][2] if known else ""

    async def claim(self, home: str, take: bool = False, to: str = "") -> None:
        """Claim the crown of `home` (again): the claim moves behind every other; take marks a
        pending take, to names the agent this holder hands the crown to (RT-6.38 step 12). Waits
        a moment for the claim's own copy to come back, so the view that follows has it."""
        bus = self._require()
        before = bus.claim_info(home).get(bus.name)
        await bus.claim(home, take, to)
        for _ in range(int(CLAIM_ECHO_SEC / 0.05)):
            if bus.claim_info(home).get(bus.name) != before:
                return
            await asyncio.sleep(0.05)

    # --- plan B piece 10: permission prompts by DM over the bridge (RT-6.13 step 7) -------
    def piece10(self) -> bool:
        """Whether this home relays tool permission prompts over the bridge (plan B piece 10,
        RT-6.13 step 7): `planb.on(10, home)`. A switch that cannot be read counts as off: the
        old path, the Mattermost DM."""
        try:
            on = bool(self._s.home) and bool(planb.on(PERMISSION_PIECE, self._s.home))
        except Exception as exc:  # noqa: BLE001 — in doubt off; permission_undecided says so
            log.info("nats: the permission switch was not read (%s)", type(exc).__name__)
            return False
        if on:
            self._piece10_seen = True
        return on

    def permission_undecided(self) -> bool:
        """Piece 10 reads off, but the session cannot tell it is off (RT-6.13 step 7): the plan B
        records are not read yet (planb.known), or the switch read on earlier in this session
        (a record that went stale, or was switched off since), or the bus holds a record for the
        home naming piece 10 that went stale (2 h) before this session read it on. Then a prompt
        stays in the terminal: never the Mattermost DM for want of a reading."""
        try:
            if self._piece10_seen or not planb.known():
                return True
            bus = self._bus
            held = getattr(bus, "planb_held", None) if bus is not None else None
            return bool(self._s.home) and held is not None and PERMISSION_PIECE in held(self._s.home)
        except Exception:  # noqa: BLE001 — in doubt undecided: the terminal
            return True

    def permission_bridge(self) -> bool:
        """Whether a fresh signal of the bridge says it DMs permission prompts in this home and
        carries their answers (its `pieces` name 10, RT-6.42 step 7). Without one no prompt goes
        out: it stays in the terminal."""
        bus = self._live()
        return bus is not None and bus.connected and PERMISSION_PIECE in bus.bridge_pieces(self._s.home)

    def permission_unrelayed(self) -> bool:
        """Piece 10 on and no bridge for it: the prompts stay in the terminal (bus_info)."""
        return self.piece10() and not self.permission_bridge()

    def permission_target(self, responsible: str) -> tuple[str, str] | None:
        """The responsible human (RT-6.8) as (anchor, attested name), from this session's own
        fresh attestation alone (RT-6.41): the trusted human named `responsible`, or the first
        attested one when it is empty. None without a fresh attestation, a trusted human of that
        name, or for an account bound to nobody: nobody to ask, the terminal stays."""
        att = self._own_attestation()
        if att is None:
            return None
        want = responsible.strip().lstrip("@").lower()
        for anchor, name in att.trusted:
            if anchor != natsbus.UNBOUND and (not want or name.lower() == want):
                return anchor, name
        return None

    def permission_approves(self, anchor: str) -> bool:
        """Whether the person `anchor`, the sender of a direct message the bridge carried, may
        answer a permission prompt (RT-6.13 step 7): one of this session's own attested trusted
        anchors who approves by RT-6.42 step 9's rule (_person_approves: piece 4's attestation,
        else a fresh approver record). The caller also checks it is the very person the prompt
        went to. Never for UNBOUND, nobody without a bus or a fresh own attestation."""
        att = self._own_attestation()
        if att is None or anchor == natsbus.UNBOUND or not any(a == anchor for a, _ in att.trusted):
            return False
        return self._person_approves(anchor)

    async def permission_prompt(self, request_id: str, anchor: str, name: str, text: str) -> str:
        """The prompt as a request to the bridge, `<req>.permission.<agent>` (op `prompt`): it
        DMs `text` to the Mattermost account the login service's record binds to `anchor`
        (named `name`), under this agent's own bot or the bridge bot, and answers the
        prompt post's Mattermost id. No Mattermost call here; raises NatsPortError without a
        bridge for piece 10, RequestError when it refused or did not answer."""
        from . import requests

        if not self.permission_bridge():
            raise NatsPortError("no fresh word from the bridge says it relays permission prompts "
                                f"in ~{self._s.home} (plan B piece 10): the prompt stays in the terminal")
        result = await requests.request(self._require(), "permission",  # type: ignore[arg-type]
                                        {"op": "prompt", "channel": self._s.home, "id": request_id,
                                         "to": anchor, "name": name, "text": for_people(text)})
        post = result.get("post") if isinstance(result, dict) else None
        if not isinstance(post, str) or not _ID.fullmatch(post):
            raise NatsPortRefusal("the bridge's answer to a permission prompt names no Mattermost post")
        return post

    async def permission_note(self, request_id: str, text: str, *, close: bool) -> None:
        """A line under the prompt `request_id` (op `note`): the verdict, the terminal's answer,
        an id that is not open; `close` makes the bridge forget the prompt. Raises as
        permission_prompt does."""
        from . import requests

        await requests.request(self._require(), "permission",  # type: ignore[arg-type]
                               {"op": "note", "channel": self._s.home, "id": request_id,
                                "text": for_people(text), "close": close})

    async def _on_person_dm(self, ev: natsbus.PersonEvent) -> None:
        """A person's direct message the bridge carried to this agent (plan B piece 10, RT-6.13
        step 7): to the permission relay while the switch is on, else dropped (the lane is read
        by nothing else)."""
        if not self.piece10():
            log.debug("nats: dropped a person's direct message: plan B piece 10 is off")
            return
        callback = self.on_permission
        if callback is None:
            log.debug("nats: dropped a person's direct message: no permission relay")
            return
        await callback(ev.anchor, ev.message)

    async def _on_relay_dm(self, ev: natsbus.RelayEvent) -> None:
        """A direct message the bridge relayed from another agent's Mattermost bot (RT-6.47):
        it reaches the agent as a DM from that bot, whose username the bridge states in `from`
        (a bot-less session cannot read it from Mattermost), and is answered with a DM back.
        The bot's description and the owner the bridge checked are kept beside the name: the
        owner's rule takes only the checked owner, so an agent the bridge names none for stays
        foreign."""
        if ev.name:
            self._relay_names[ev.bot] = ev.name
            self._relay_descriptions[ev.bot] = ev.description
            self._relay_owners[ev.bot] = ev.owner
            self._relay_anchors[ev.bot] = ev.owner_anchor
            while len(self._relay_names) > RELAY_NAMES_MAX:
                gone = next(iter(self._relay_names))
                self._relay_names.pop(gone)
                self._relay_descriptions.pop(gone, None)
                self._relay_owners.pop(gone, None)
                self._relay_anchors.pop(gone, None)
        if ev.cut:
            log.info("nats: a relayed direct message was cut by the bridge at its bound")
        await self._on_event(Event(ev.where, ev.bot, ev.stream_seq, ev.time,
                                   natsbus.Message("post", ev.text), relay=True))

    # --- plan B piece 9: the status and the header line by the bridge ----------------------
    def presence_soon(self) -> None:
        """The status the presence states changed (lease.presence_shown): the bus sends its
        presence now. Nothing without a bus."""
        bus = self._bus
        if bus is not None and self._fatal is None:
            bus.presence_soon()

    def nats_home(self) -> str:
        """The session's home as a NATS name, '' when it is not one of this port's homes."""
        name = self.inner.work_channel_name.strip().lstrip("~").lower()
        return name if name in (self._homes or ()) else ""

    def goal_record(self, home: str) -> dict[str, Any] | None:
        """The goal record of NATS home `home` as the bus delivered it (RT-6.46), or None; no
        Mattermost call and none for a home that is no NATS home of this port."""
        bus = self._live()
        if bus is None or home not in self._homes:
            return None
        return bus.goal_record(home)

    async def goal_write(self, home: str, goals: list[dict[str, Any]], *,
                         confirm_sec: float = 3.0) -> dict[str, Any]:
        """Store `goals` as `home`'s goal record (RT-6.46) and confirm it: a request to the
        bridge, `<req>.goal.<agent>`, which publishes it only when the claims name this agent
        the home's crown holder, and then this session's own goals consumer must deliver the
        record back — the streams answer no publish (no_ack), so the request alone proves
        nothing. The record that confirms is a new delivery, by this agent, with the `at` the
        bridge answered, and its goals equal the sent ones as the bridge keeps them (_kept_goals:
        empty fields dropped, the estimate's `by`/`at` the bridge's own). Raises RequestError
        when it refused, did not answer, or did not arrive."""
        from . import requests  # only a NATS home asks the bridge from here

        bus = self._require()
        before = bus.goal_record(home)
        out = await requests.request(bus, "goal",  # type: ignore[arg-type]
                                      {"v": 1, "home": home, "goals": goals})
        if not out.get("published"):
            raise requests.RequestError("the bridge did not answer that it published the record")
        at = out.get("at")
        want = _kept_goals(goals)
        deadline = time.monotonic() + max(0.1, confirm_sec)
        while True:
            rec = bus.goal_record(home)
            if rec is not None and rec is not before and rec.get("by") == bus.name \
                    and (not isinstance(at, str) or rec.get("at") == at) \
                    and _kept_goals(rec.get("goals")) == want:
                return {"v": 1, "stored": True, "confirmed": True}
            if time.monotonic() >= deadline:
                raise requests.RequestError(
                    f"the bridge answered published, but the record did not arrive on this "
                    f"session's goals consumer within {confirm_sec:g} s: the bridge's "
                    f"goals.<home>.v1 right, the GOALS stream or this session's goals "
                    f"consumer is missing, so nothing is stored for readers yet")
            await asyncio.sleep(0.1)

    async def header_line(self, home: str, line: str) -> bool:
        """The bus line of `home`'s header (RT-6.6 step 7) as a request to the bridge,
        `<req>.header.<agent>` (ADR-014 phase 5): it writes the line with this agent's bridge
        bot when the claims say this agent holds the home's crown, and keeps the rest of the
        header. True when it changed the header; raises RequestError when it refused or did
        not answer, NatsPortError without a bus."""
        from . import requests  # only piece 9 asks the bridge from here

        result = await requests.request(self._require(), "header",  # type: ignore[arg-type]
                                        {"channel": home, "line": line})
        # request() returns the answer's result (one part), not the envelope
        return isinstance(result, dict) and result.get("changed") is True

    async def whereabouts(self, channel_id: str, name: str) -> str | None:
        """Where a NATS name is, for a NATS home's channel (RT-6.37): `gone` (offline),
        `here` (fresh and a member of that home), else `elsewhere`; None when the channel
        is no NATS home of this port or the bus cannot tell (not attached, failed, not
        connected, not synced)."""
        bus = self._bus
        if bus is None or self._fatal is not None or not bus.connected or not bus.synced:
            return None  # before the name: without a bus the channel record cannot be read
        home = await self.nats_name(channel_id)
        if home is None:
            return None
        if bus.presence_of(name) == "offline":
            return "gone"
        return "here" if bus.is_member(home, name) else "elsewhere"

    def agent_home(self, name: str) -> str:
        """The home of the NATS name `name` as the login service's fresh attestation states it
        (RT-6.41, natsbus.home_of), '' when no record states one or the bus is not up. It grants
        nothing: it only names where an agent outside this channel lives (RT-6.21 step 3)."""
        bus = self._live()
        return (bus.home_of(name) or "") if bus is not None else ""

    async def is_member(self, channel_id: str, user_id: str) -> bool:
        if not is_nats_user(user_id):
            return await self.inner.is_member(channel_id, user_id)
        name = await self.nats_name(channel_id)
        return name is not None and any(p.user_id == user_id for p in self._posts.get(name, {}).values())


def _tag_of(bus: BusLike) -> str:
    return natsbus.link_tag(bus.name)


def _final(exc: BaseException) -> bool:
    """A start failure that waiting does not cure: a credential naming another agent,
    wrong settings (a ValueError, but not an answer that did not decode), a misconfigured
    login, the human declining it or the wrong human approving it."""
    from .login import ApprovalDenied, ConfigError, WrongHuman
    if isinstance(exc, json.JSONDecodeError | UnicodeError):
        return False
    return isinstance(exc, NameMismatch | ValueError | NatsPortError | ApprovalDenied | ConfigError
                      | WrongHuman)


def _describe(exc: BaseException) -> str:
    """The error for the log: its type, and its text where it is ours or the login's
    (they hold no token, no seed)."""
    from .login import LoginError
    if isinstance(exc, NatsBusError | LoginError | NatsPortError | ValueError):
        return f"{type(exc).__name__}: {exc}"
    return type(exc).__name__


def _stated(card: natsbus.PresenceCard) -> dict[str, str]:
    """#688: what the presence card states now (model, task, branch), the roster's source over
    NATS, where a second announce's reply card does not cross; '' for a field it leaves out."""
    return {"model": card.model or "", "task": card.task or "", "branch": card.branch or ""}


def _background_words(card: natsbus.PresenceCard) -> str:
    """The roster's words for the background work a card states (#664): '' for none."""
    from . import background

    pair = card.background
    return background.words({"subagents": pair[0], "jobs": pair[1]}) if pair else ""


async def _owner_of(login: natsbus.LoginLike) -> str:
    """The owner the login service names the agent by: the access token's preferred_username."""
    from .login import payload_of
    owner = payload_of(await login.access_token()).get("preferred_username")
    if not isinstance(owner, str) or not owner:
        raise NatsPortError("the access token has no preferred_username")
    return owner


# --- the events ------------------------------------------------------------------------


class NatsEvents:
    """The EventSource of a NatsPort's homes: its posts and reactions as PostEvent
    and ReactionEvent. What came before the inbox connected is not replayed here
    (the inbox's backfill reads it from the port's memory), except a person's posts
    and reactions, which the port keeps while no inbox listens (#450). open subscribes also
    while the bus is not started yet, so the first post after its start is
    delivered; it raises only when the homes are down. The bus reconnects
    itself, so a stream stays open through that; it ends on close() or the
    port's stop and raises when the homes are down. Typing over NATS is nothing."""

    def __init__(self, port: NatsPort) -> None:
        self._port = port
        self._queue: asyncio.Queue[ChatEvent | NatsPortError | None] | None = None

    @property
    def connected(self) -> bool:
        return self._queue is not None and self._port.failure is None

    async def open(self) -> None:
        if self._port.failure is not None:
            raise self._port.failure
        if self._queue is None:
            self._queue = self._port.subscribe()

    def events(self) -> EventStream:
        return _NatsStream(self)

    async def typing(self, channel_id: str, parent_id: str) -> None:
        return None

    async def close(self, queue: asyncio.Queue[ChatEvent | NatsPortError | None] | None = None) -> None:
        """End the subscription; with `queue`, only while it is still that one: a stream
        closing late never ends the subscription of the connection after it."""
        if queue is not None and self._queue is not queue:
            return
        q, self._queue = self._queue, None
        if q is not None:
            self._port.unsubscribe(q)


class _NatsStream:
    def __init__(self, source: NatsEvents,
                 queue: asyncio.Queue[ChatEvent | NatsPortError | None] | None = None) -> None:
        self._source = source
        self._queue = queue if queue is not None else source._queue

    def __aiter__(self) -> _NatsStream:
        return self

    async def __anext__(self) -> ChatEvent:
        q = self._queue
        if q is None or self._source._queue is not q:
            raise StopAsyncIteration
        item = await q.get()
        if item is None:
            raise StopAsyncIteration
        if isinstance(item, NatsPortError):
            raise item
        return item

    async def aclose(self) -> None:
        await self._source.close(self._queue)


def _event_ms(ev: PostEvent | ReactionEvent) -> int:
    return ev.post.create_at if isinstance(ev, PostEvent) else ev.reaction.create_at


def _put_last(q: asyncio.Queue[Any], item: Any) -> int:
    """Put `item` into a bounded queue; when it is full the oldest entry goes (the end
    and a failure always get through). Returns how many entries went."""
    gone = 0
    while True:
        try:
            q.put_nowait(item)
            return gone
        except asyncio.QueueFull:
            with contextlib.suppress(asyncio.QueueEmpty):
                q.get_nowait()
                gone += 1


class MergedEvents:
    """Mattermost's events for what stays there (people, every other channel) and
    the NATS events of the homes, in one source. It is connected when Mattermost is:
    whatever NATS does (not started yet, down, failed) never fails or closes the
    Mattermost side. The NATS side is opened again after `retry_sec` (doubling up to
    30 s) when its open or its stream failed, until the homes are down for good (the
    log says so once); a NATS stream that ends cleanly (closed, the port stopped) is
    not opened again. open opens Mattermost's and a fresh NATS subscription (the
    last connection's ends), so each connection's stream reads its own. A stream
    ends (or raises) when Mattermost's does, and closes the other side, only its
    own subscription, so the next open connects both afresh and a stream closing
    late never silences the next one; close() ends every stream still running, so
    none keeps reading beside the next one."""

    def __init__(self, chat: EventSource, nats: NatsEvents, port: NatsPort, *,
                 retry_sec: float = START_RETRY_SEC) -> None:
        self._chat, self._nats, self._port = chat, nats, port
        self._retry = retry_sec
        # Weak: a stream given out and dropped unread (its reader cancelled before
        # its first step) leaves no entry; one that is read has its tasks alive.
        self._streams: weakref.WeakSet[_MergedStream] = weakref.WeakSet()

    @property
    def connected(self) -> bool:
        return self._chat.connected

    async def open(self) -> None:
        await self._chat.open()
        await self._nats.close()  # the last connection's subscription: this one gets its own
        try:
            await self._nats.open()
        except Exception as exc:  # noqa: BLE001 — NATS never takes Mattermost down
            log.warning("nats: its events are not open yet (%s): Mattermost's flow, NATS is tried again",
                        _describe(exc))

    def events(self) -> EventStream:
        stream = _MergedStream(self._chat.events(), self._nats, self._retry, self._streams.discard,
                               self._nats._queue, self._port.skip)
        self._streams.add(stream)
        return stream

    async def typing(self, channel_id: str, parent_id: str) -> None:
        if await self._port.is_nats_channel(channel_id):
            return await self._nats.typing(channel_id, parent_id)
        await self._chat.typing(channel_id, parent_id)

    async def close(self) -> None:
        try:
            for stream in list(self._streams):
                await stream.aclose()
            await self._nats.close()
        finally:
            await self._chat.close()


class _MergedStream:
    def __init__(self, chat: EventStream, nats: NatsEvents, retry_sec: float,
                 gone: Callable[[_MergedStream], None],
                 bound: asyncio.Queue[ChatEvent | NatsPortError | None] | None = None,
                 skip: Callable[[ChatEvent], Awaitable[bool]] | None = None) -> None:
        self._chat, self._nats, self._retry = chat, nats, retry_sec
        self._skip = skip  # the bridge's copies on Mattermost's side (NatsPort.skip, RT-6.36 step 4)
        self._gone = gone
        # The NATS subscription this stream reads: the one open when it was given out
        # (events()), else the one its pump opens. Never a later connection's.
        self._bound = bound
        self._queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(MAX_QUEUE)
        self._tasks: list[asyncio.Task[None]] = []
        self._ended = False
        self._dropped = 0

    def __aiter__(self) -> _MergedStream:
        return self

    async def _pump(self, stream: EventStream) -> None:
        """Mattermost's side: its end or error ends the stream (blocks while the reader lags)."""
        try:
            async for event in stream:
                if self._skip is not None and await self._skip(event):
                    continue
                await self._queue.put(("event", event))
            await self._queue.put(("end", None))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — handed to the reader
            await self._queue.put(("error", exc))

    async def _pump_nats(self) -> None:
        """The NATS side: never ends the stream. A failure is logged and the side opens
        again; when the homes are down for good it stops, Mattermost's side goes on."""
        delay = self._retry
        while True:
            try:
                if self._bound is None:
                    await self._nats.open()
                    self._bound = self._nats._queue
                if self._bound is None or self._bound is not self._nats._queue:
                    # A later open() gave the source a new subscription: that is the
                    # next stream's, never read beside it.
                    log.info("nats: this stream's subscription was replaced: its NATS side ends")
                    return
                async for event in _NatsStream(self._nats, self._bound):
                    delay = self._retry
                    try:
                        self._queue.put_nowait(("event", event))
                    except asyncio.QueueFull:
                        self._dropped += 1
                        if self._dropped % 1000 == 1:
                            log.warning("nats: the merged stream is full (%d): events dropped (%d so far)",
                                        MAX_QUEUE, self._dropped)
                # A clean end: the NATS side was closed (a new connection has its own
                # subscription) or the port stopped. Opening it again here would read
                # beside the next stream and take half of its events. Its own
                # subscription goes (after a stop it is still the source's).
                log.info("nats: its event stream ended")
                await self._nats.close(self._bound)
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                if self._nats._port.failure is not None:
                    log.warning("nats: its events stop for good (%s); Mattermost's go on", _describe(exc))
                    return
                log.warning("nats: its events failed (%s), opening again in %.1f s", _describe(exc), delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, max(START_RETRY_MAX_SEC, self._retry))

    async def __anext__(self) -> ChatEvent:
        if self._ended:
            raise StopAsyncIteration
        if not self._tasks:
            self._tasks = [asyncio.create_task(self._pump(self._chat)),
                           asyncio.create_task(self._pump_nats())]
        what, value = await self._queue.get()
        if what == "event":
            event: ChatEvent = value
            return event
        await self.aclose()
        if what == "error":
            raise value
        raise StopAsyncIteration

    async def aclose(self) -> None:
        self._ended = True
        self._gone(self)
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        with contextlib.suppress(Exception):
            await self._chat.aclose()
        if self._bound is not None:  # only its own: never the next connection's
            with contextlib.suppress(Exception):
                await self._nats.close(self._bound)
