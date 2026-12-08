"""Bus types for what Mattermost keeps in its state carriers (arc42 §5.1).

Post props, custom status, channel activity (unread counters, last post) and the profile description are
read and written in client.py, a2a.py and lease.py only; the rest of the
server gets these values instead. A post is a Post, built by client.post_of
from Mattermost's JSON: the fields the bus reads, typed. The bot account, a
channel, a channel's accounts and reactions come through the port the same
way (Me, Channel, ChannelUser, Reaction), built in client.py.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any

from .buserror import BusError

# The empty mapping the models default to. A frozen dataclass's default must be
# hashable on Python 3.11 (a mappingproxy is only from 3.12 on), so the fields
# take it through default_factory; the value is still the one shared, immutable
# object.
_EMPTY: Mapping[str, Any] = MappingProxyType({})


class Mark(Enum):
    """What a symbol in a post or a hook text means. Which characters show it
    is the adapter's (symbols.py); the core only names the meaning."""

    CROWN = "crown"
    ASK = "ask"
    QUESTION = "question"
    REMINDER = "reminder"
    HEADER = "header"
    INBOX = "inbox"
    SIGNOFF = "signoff"
    ANSWER = "answer"
    LOCK = "lock"
    DESKTOP = "desktop"
    ALLOWED = "allowed"
    DENIED = "denied"
    # ADR-007 step 3, amendment step 2: the 👑's server gave the post to its agent
    # (seen), or has it while a turn runs: the agent gets it with the next (waits).
    SEEN = "seen"
    WAITS = "waits"


# The most alternatives an ask offers (RT-6.11 step 1): Answer.ONE to FOUR.
MAX_CHOICES = 4


class Answer(Enum):
    """What a reaction on an ask answers (RT-6.11): yes or no, or the choice of
    one of up to four alternatives (`Answer.choice(n)`)."""

    YES = "yes"
    NO = "no"
    ONE = "one"
    TWO = "two"
    THREE = "three"
    FOUR = "four"

    @classmethod
    def choice(cls, n: int) -> Answer:
        """The answer that picks the n-th alternative, 1 to MAX_CHOICES."""
        if not 1 <= n <= MAX_CHOICES:
            raise ValueError(f"a choice is 1 to {MAX_CHOICES}, not {n}")
        return (cls.ONE, cls.TWO, cls.THREE, cls.FOUR)[n - 1]


class StatusMark(Enum):
    """The state a custom status shows (lease.py)."""

    WORKING = "working"
    LISTENING = "listening"
    IDLE = "idle"
    BUS = "bus"
    COORDINATOR = "coordinator"


@dataclass(frozen=True)
class Head:
    """What a post's text opens with, as parse_head reads it: body is the text
    without the crown, crowned says it had one (the text's, no authority),
    ask a leading ask mark, ask_at that mark with an @, ask_link the line that
    points at an ask (RT-6.15)."""

    body: str = ""
    crowned: bool = False
    ask: bool = False
    ask_at: bool = False
    ask_link: bool = False


@dataclass(frozen=True)
class Reaction:
    """A reaction on a post, from the post's metadata, port.reactions or the
    WebSocket (client.reaction_of)."""

    user_id: str = ""
    post_id: str = ""
    emoji_name: str = ""
    create_at: int = 0


@dataclass(frozen=True)
class FileInfo:
    """A file attached to a post (RT-6.23), from the post's metadata or
    port.file_info: what Mattermost keeps about it. extension is lower case
    without the dot; size in bytes; width and height for an image (0 else).
    user_id is who uploaded it, which Mattermost makes the post's author."""

    id: str = ""
    name: str = ""
    extension: str = ""
    size: int = 0
    mime_type: str = ""
    width: int = 0
    height: int = 0
    has_preview_image: bool = False
    post_id: str = ""
    user_id: str = ""


@dataclass(frozen=True)
class Me:
    """The bot account (users/me), as port.get_me gives it. raw is the JSON,
    for the get_me tool asked for raw=true."""

    id: str = ""
    username: str = ""
    raw: Mapping[str, Any] = field(default_factory=lambda: _EMPTY, compare=False, repr=False)

    def json(self) -> dict[str, Any]:
        return dict(self.raw)


@dataclass(frozen=True)
class Channel:
    """A channel as port.get_channel gives it: its name and Mattermost's type
    (D, G, O or P). raw is the JSON, for wait_for_events asked for raw=true."""

    id: str = ""
    name: str = ""
    type: str = ""
    raw: Mapping[str, Any] = field(default_factory=lambda: _EMPTY, compare=False, repr=False)

    def json(self) -> dict[str, Any]:
        return dict(self.raw)


@dataclass(frozen=True)
class ChannelUser:
    """An account in a channel (port.channel_users), for the roster (lease.py):
    deleted is Mattermost's delete_at set; custom_status the status the
    account set, as Mattermost keeps it ({} without one)."""

    id: str = ""
    username: str = ""
    create_at: int = 0
    deleted: bool = False
    custom_status: Mapping[str, Any] = field(default_factory=lambda: _EMPTY, compare=False)


@dataclass(frozen=True)
class Post:
    """A post as the bus reads it (arc42 §5.1). Built by client.post_of, from
    Mattermost's JSON or a post the server makes up (a reaction, a stall); the
    rest of the server reads these fields, never the JSON's keys.

    kind, intent and to come from the bus's props (a2a.py), kind from the text
    when there are none. Anyone can write props: from_webhook says who did not
    write the post, intent and to say what it is for, never who wrote it.
    props and raw are read-only escape hatches: raw is the whole JSON, for
    tools asked for it (raw=true); props for the adapter modules."""

    id: str = ""
    channel_id: str = ""
    root_id: str = ""
    user_id: str = ""
    create_at: int = 0
    edit_at: int = 0
    delete_at: int = 0
    message: str = ""
    type: str = ""  # Mattermost's system post types; "" for an ordinary post
    reply_count: int = 0
    from_webhook: bool = False
    kind: str | None = None
    intent: str | None = None
    to: str = ""  # "all" (a2a.ALL), else ""
    pr: int | None = None  # the PR it names: props, else its text (RT-6.14)
    branch: str | None = None
    crowned: bool = False  # the server wrote it while its author held the crown
    title: str = ""  # an ask's question (RT-6.11 step 1); "" for no ask
    reactions: tuple[Reaction, ...] = field(default=(), compare=False)
    files: tuple[FileInfo, ...] = field(default=(), compare=False)  # RT-6.23
    props: Mapping[str, Any] = field(default_factory=lambda: _EMPTY, compare=False, repr=False)
    raw: Mapping[str, Any] = field(default_factory=lambda: _EMPTY, compare=False, repr=False)

    @property
    def text(self) -> str:
        """The message as an agent reads it: an ask's question stands in its
        card (since 0.71.27), which slim posts leave out, so it follows the
        mention as it did in the text (RT-6.11 step 1)."""
        return (f"{self.message} — **{self.title}**" if self.title and self.title not in self.message
                else self.message)

    @property
    def thread(self) -> str:
        """The thread the post is in: its root, or itself when it is one."""
        return self.root_id or self.id

    def json(self) -> dict[str, Any]:
        """The JSON it was built from, for a tool asked for raw=true."""
        return dict(self.raw)


@dataclass(frozen=True)
class Thread:
    """A thread as client.thread reads it: its root, the post ids in
    Mattermost's order and the posts in that order."""

    root_id: str
    order: tuple[str, ...] = ()
    posts: tuple[Post, ...] = ()

    def json(self) -> dict[str, Any]:
        """The JSON get_thread returns with raw=true."""
        return {"root_id": self.root_id, "order": list(self.order),
                "posts": [p.json() for p in self.posts]}


@dataclass(frozen=True)
class RosterEntry:
    """A reachable agent of the home (RT-6.6). status is a word: working,
    listening, idle, bus, or what the agent's status text says. crown_of: the
    other home whose crown it holds, when it is here as a guest (ADR-002)."""

    username: str
    status: str = ""
    coordinator: bool = False
    crown: bool = False
    crown_of: str = ""
    # Its bot's id, to read its description by (ADR-001); not the row's identity.
    user_id: str = field(default="", compare=False)
    # The numbers its status text carries (usage.from_status, ADR-008 step 3).
    usage: dict[str, Any] = field(default_factory=dict, compare=False)
    # The version its status text names: {version[, source]} (release.from_status, RT-6.30).
    release: dict[str, str] = field(default_factory=dict, compare=False)
    # Background work its presence states (#664, background.words): "2 subagents, 1 background
    # job", '' for none; on NATS rows only.
    background: str = field(default="", compare=False)
    # What its presence card states now (#688: a second announce, a reported model): model, task
    # and branch, {} without; on NATS rows only, where a reply's card does not cross.
    stated: dict[str, str] = field(default_factory=dict, compare=False)


@dataclass(frozen=True)
class UnreadChannel:
    """A channel of this bot, with when its newest post came (ms; 0 when
    Mattermost does not say) and Mattermost's counters. Which of its posts
    wait is the bus's own read watermark's to say (watermark.py, RT-6.2).
    channel_type is Mattermost's, as the WebSocket names it too: D, G, O or P."""

    channel_id: str
    channel_type: str = "O"
    # Not the channel's identity, so comparisons leave them out. The counters:
    # mentions (in a DM or group: unread messages) and unread posts.
    last_post_at: int = field(default=0, compare=False)
    pending: int = field(default=0, compare=False)
    unread: int = field(default=0, compare=False)
    # Its name (town-square, …), where Mattermost gives it (RT-6.22 step 1).
    name: str = field(default="", compare=False)
    # A home over NATS (RT-6.36): its NATS posts have a read watermark of their
    # own (watermark.lane), since they carry the NATS server's time; the newest
    # of them is nats_last_post_at (last_post_at stays Mattermost's).
    nats: bool = field(default=False, compare=False)
    nats_last_post_at: int = field(default=0, compare=False)


class Refused(Exception):
    """Mattermost refused a request; the text says why, for the agent. `status`
    is its HTTP status (0: unknown): a 4xx is the request's own fault and comes
    back the same, a 5xx may pass."""

    def __init__(self, message: str = "", status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class NotFound(LookupError):
    """What was asked for is not there (`get_channel_id`, `get_channel`). The
    adapter turns a Mattermost 404, and its 400 for an invalid id or name,
    into this over the port, so a later adapter without HTTP statuses raises
    it too."""


class BusNotFound(NotFound, BusError):
    """A NotFound whose text the bus wrote (`buserror`): shown as written (#408). Its text names
    no id: the caller knows what it asked for."""


class NotAllowed(PermissionError):
    """What was asked for is there, but not for this bot to see: Mattermost's
    401 and 403 on the port's channel reads, turned into this by the adapter."""


class NoAttestationEndpoint(ValueError):
    """A 404 on the registrar's attestation route that is not its own `no
    attestation` (RT-6.24 step 5): that registrar does not serve attestations
    (yet), so the read failed: the description decides. Raised by the port's
    attestation_record."""


class NoDebugEndpoint(ValueError):
    """A 404 on the registrar's debug route that is not exactly its own
    `{"error":"no debug set"}` (RT-6.31 step 2): that registrar (before 0.8.0)
    serves no debug records, which is no `off`. Raised by the port's debug_record."""


class CrownNotKnown(ValueError):
    """The bridge's 503 on a crown record (RT-6.26 step 10): it has not read the crown
    claims yet, so it knows no holder - which is no `nobody`. Raised by the port's
    crown_record."""


class NoMandateEndpoint(ValueError):
    """A 404 on the registrar's mandate route that is not its own `no mandate
    set` (RT-6.26 step 8): that registrar does not serve mandates (yet), which
    is no `off`. Raised by the port's mandate_record."""
