"""The Mattermost adapter (arc42 §5.1): MattermostAdapter implements the
chat port (port.ChatPort) over Mattermost's REST API, and holds the registrar
session helpers, which stay outside the port."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import quote, urlparse, urlunparse

import httpx

from . import a2a, asks, attest, links, owners, ownpost, profile, release, session_file, unanswered
from . import watermark
from .buserror import BusRuntimeError
# Neutral helpers that lived here, re-exported: client.X is the moved X.
from .a2a import DEBUG_TITLE as DEBUG_TITLE, JWS_MIN as JWS_MIN, PROP_VALUE_MAX as PROP_VALUE_MAX
from .a2a import attachment_props as attachment_props, props_view as props_view, with_debug as with_debug
from . import config
from .config import env as env
from .homes import guest_ids as guest_ids, lobby_ids as lobby_ids
from .homes import watched_channel_ids as watched_channel_ids
from .ids import _ID, _NAME, InvalidId as InvalidId, mm_id as mm_id, mm_name as mm_name
from .model import (Channel, ChannelUser, CrownNotKnown, FileInfo, Me, NoAttestationEndpoint, NoDebugEndpoint, NoMandateEndpoint,
                    NotAllowed, NotFound,
                    Post,
                    Reaction, Refused, Thread, UnreadChannel)
from .owners import _trusted_names, responsible_human as responsible_human
from .sandbox import SANDBOX_MARKERS as SANDBOX_MARKERS, corral_sandbox as corral_sandbox
from .sandbox import sandbox_refusal as sandbox_refusal
from .session_file import SessionInfo as SessionInfo, _pid_alive as _pid_alive

if TYPE_CHECKING:
    from .port import AttestedCircle, ChatPort
    from .registration import RegistrationPort

log = logging.getLogger(__name__)


def from_webhook(post: Mapping[str, Any]) -> bool:
    """Anyone with a hook's URL posts as the account that made the hook."""
    return str((post.get("props") or {}).get("from_webhook", "")) == "true"


def _int(value: object) -> int:
    if isinstance(value, int | float):
        return int(value)
    try:
        return int(str(value or 0))
    except ValueError:
        return 0


def post_of(raw: Mapping[str, Any]) -> Post:
    """The bus's Post from Mattermost's post JSON (arc42 §5.1): the adapter
    reads the keys and props here, nobody else."""
    props = raw.get("props")
    props = MappingProxyType(dict(props)) if isinstance(props, Mapping) else MappingProxyType({})
    meta = raw.get("metadata")
    reactions = meta.get("reactions") if isinstance(meta, Mapping) else None
    return Post(
        id=str(raw.get("id") or ""),
        channel_id=str(raw.get("channel_id") or ""),
        root_id=str(raw.get("root_id") or ""),
        user_id=str(raw.get("user_id") or ""),
        create_at=_int(raw.get("create_at")),
        edit_at=_int(raw.get("edit_at")),
        delete_at=_int(raw.get("delete_at")),
        message=str(raw.get("message") or ""),
        type=str(raw.get("type") or ""),
        reply_count=_int(raw.get("reply_count")),
        from_webhook=from_webhook(raw),
        kind=a2a.kind_of(raw),
        intent=a2a.intent_of(raw),
        to=a2a.ALL if a2a.to_all(raw) else "",
        pr=a2a.pr_of(raw),
        branch=a2a.branch_of(raw),
        crowned=a2a.crowned(raw),
        title=ask_title(raw) if a2a.kind_of(raw) == a2a.ASK else "",
        reactions=tuple(reaction_of(r) for r in reactions or () if isinstance(r, Mapping)),
        files=files_of(raw),
        props=props,
        raw=MappingProxyType(dict(raw)),
    )


def file_of(raw: Mapping[str, Any]) -> FileInfo:
    """The bus's FileInfo from Mattermost's file info JSON (RT-6.23)."""
    return FileInfo(
        id=str(raw.get("id") or ""),
        name=str(raw.get("name") or ""),
        extension=str(raw.get("extension") or "").lower().lstrip("."),
        size=_int(raw.get("size")),
        mime_type=str(raw.get("mime_type") or ""),
        width=_int(raw.get("width")),
        height=_int(raw.get("height")),
        has_preview_image=bool(raw.get("has_preview_image")),
        post_id=str(raw.get("post_id") or ""),
        user_id=str(raw.get("user_id") or ""),
    )


def files_of(raw: Mapping[str, Any]) -> tuple[FileInfo, ...]:
    """A post's attachments (RT-6.23): metadata.files where Mattermost sends
    them, else bare ids from file_ids (a WebSocket post may come without)."""
    meta = raw.get("metadata")
    rows = meta.get("files") if isinstance(meta, Mapping) else None
    if isinstance(rows, list) and rows:
        return tuple(file_of(r) for r in rows if isinstance(r, Mapping))
    ids = raw.get("file_ids")
    return tuple(FileInfo(id=str(i)) for i in ids if i) if isinstance(ids, list) else ()


def reaction_of(raw: Mapping[str, Any]) -> Reaction:
    """The bus's Reaction from Mattermost's reaction JSON."""
    return Reaction(user_id=str(raw.get("user_id") or ""), post_id=str(raw.get("post_id") or ""),
                    emoji_name=str(raw.get("emoji_name") or ""), create_at=_int(raw.get("create_at")))


def me_of(raw: Mapping[str, Any]) -> Me:
    """The bus's Me from users/me."""
    return Me(id=str(raw.get("id") or ""), username=str(raw.get("username") or ""),
              raw=MappingProxyType(dict(raw)))


def channel_of(raw: Mapping[str, Any]) -> Channel:
    """The bus's Channel from Mattermost's channel JSON."""
    return Channel(id=str(raw.get("id") or ""), name=str(raw.get("name") or ""),
                   type=str(raw.get("type") or ""), raw=MappingProxyType(dict(raw)))


def _custom_status(user: Mapping[str, Any]) -> dict[str, Any]:
    """The custom status a user JSON carries in its props, {} without one."""
    props = user.get("props")
    raw = props.get("customStatus") if isinstance(props, Mapping) else None
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def channel_user_of(raw: Mapping[str, Any]) -> ChannelUser:
    """The bus's ChannelUser from Mattermost's user JSON. Deleted unless
    delete_at is 0, as the roster has always read it."""
    return ChannelUser(id=str(raw.get("id") or ""), username=str(raw.get("username") or ""),
                       create_at=_int(raw.get("create_at")), deleted=raw.get("delete_at") != 0,
                       custom_status=MappingProxyType(_custom_status(raw)))


def with_links(post: Post, post_url: str) -> Post:
    """The post with the bus's permalinks as bare ids and odd links written
    out (RT-6.15), as the client's read calls give it.

    The post is read again from its JSON (the port makes a post from a bare Post and has its
    kind, title, reply count and files read that way), and what the port attached beside the
    JSON stays: its reactions (a history read's), its reply count (a NATS post's) and its
    files (a person's, from a thread read), each when the post has one, else the JSON's; the
    new reading cannot know what the port attached (#503).

    A reaction that comes back from the JSON carries Mattermost's own user id, as any
    Mattermost read gives it, never the bus's `hu:<anchor>` name of a person over NATS; the
    trusted humans of a session over NATS (plan B piece 4: the login service's attested
    anchors) are named by `hu:<anchor>`, so such a reaction is shown but is never read as a
    trusted human's (test_with_links_keeps_what_the_port_attached_beside_the_json)."""
    out = post_of(read_links(dict(post.raw), post_url))
    return dataclasses.replace(out, reactions=post.reactions or out.reactions, files=post.files or out.files,
                               reply_count=post.reply_count or out.reply_count)


def read_links(post: dict[str, Any], post_url: str) -> dict[str, Any]:
    """links.read_post on a post's JSON, its attachments' text included (RT-6.15)."""
    post = links.read_post(post, post_url)
    if isinstance(post.get("props"), Mapping):
        post["props"] = attachment_texts(post["props"], lambda s: links.read(s, post_url=post_url))
    return post


# RT-6.15 step 2: another agent's ask is read for its headline, at most
# ASK_READS requests per post; a definite answer is remembered for the
# process (the newest ASK_HEADS), an error that may pass is not.
ASK_READS = 5
ASK_HEADS = 500
_BOLD = re.compile(r"\*\*(.+?)\*\*", re.S)
_AT = re.compile(r"@(?=[a-z0-9])", re.I)


def ask_title(post: Mapping[str, Any]) -> str:
    """An ask's question as its post holds it: the title of its card (since
    0.71.27), else the first bold text of an older one (`🙋 @<human> — **<need>**`),
    whitespace collapsed (RT-6.11 step 1)."""
    props = post.get("props")
    cards = props.get("attachments") if isinstance(props, Mapping) else None
    card = cards[0] if isinstance(cards, list) and cards else None
    if isinstance(card, Mapping) and isinstance(card.get("title"), str) and card["title"].strip():
        return " ".join(card["title"].split())
    bold = _BOLD.search(str(post.get("message") or ""))
    return " ".join(bold[1].split()) if bold else ""


def ask_headline(post: Mapping[str, Any]) -> str:
    """An ask post's headline, its question (ask_title); '' for a post that is
    no ask: props a2a kind `ask`, or `🙋 @` at the start after an optional 👑
    (RT-6.15 step 2). Its @ dropped (`@dembaca` → `dembaca`, `@channel` →
    `channel`): it comes from someone else's post and goes into ours after its
    mentions were checked (RT-6.11 step 1)."""
    props = post.get("props")
    note = props.get("a2a") if isinstance(props, Mapping) else None
    asked = (isinstance(note, Mapping) and note.get("kind") == a2a.ASK) \
        or a2a.head(str(post.get("message") or "")).ask_at
    return _AT.sub("", ask_title(post)).strip() if asked else ""


def attachment_texts(props: Mapping[str, Any], edit: Callable[[str], str]) -> dict[str, Any]:
    """props with `edit` applied to what a human reads in its message
    attachments: title (an ask's question, since 0.71.27), pretext, text and
    the fields' values (RT-6.15). Field titles and the fallback are the
    server's own plain text."""
    out = dict(props)
    cards = out.get("attachments")
    if not isinstance(cards, list):
        return out
    out["attachments"] = links.card_texts(cards, edit)
    return out


class Account(NamedTuple):
    """What the client keeps of an account: its name, whether it is a bot and
    whether it was deleted (`delete_at`). Kept apart: a deleted bot is still no
    human owner (`_native_owner`), but no live agent either (`agents`)."""
    username: str
    bot: bool
    deleted: bool


def _account_of(user: Mapping[str, Any]) -> Account:
    return Account(str(user.get("username") or ""), user.get("is_bot") is True,
                   bool(user.get("delete_at")))


def dm_partner(channel: Channel, me: str) -> str:
    """The other account of a DM (Mattermost names it `<id>__<id>`), '' for
    any other channel or a DM with oneself."""
    if channel.type != "D":
        return ""
    a, sep, b = channel.name.partition("__")
    return (b if a == me else a if b == me else "") if sep and a != b else ""


_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$")
# A bot description (its owner and trusted list, ADR-003) is read again after this.
DESCRIPTION_TTL_SEC = 600.0
# How long a failed lookup of CB_TRUSTED_HUMANS waits before it asks again (ADR-016).
TRUSTED_RETRY_SEC = 60
# The most a registrar's answer with a signed record may hold (an ask mode, a
# mandate, an attestation: RT-6.25 step 8, RT-6.26 step 8, RT-6.24 step 5).
MODE_RECORD_MAX = 8192
# The registrar's own 404 for a home without a mandate (RT-6.26 step 8).
NO_MANDATE_ERROR = "no mandate set"
# The registrar's own 404 for a bot without an attestation (RT-6.24 step 5).
NO_ATTESTATION_ERROR = "no attestation"
# The registrar's own 404 for a home without debug (RT-6.31 step 2): only this
# exact body means off.
NO_DEBUG_ERROR = "no debug set"
# How long an attestation is kept at most; a failed read for a tenth of it.
ATTESTATION_TTL_SEC = 600.0


def _json_object(body: bytes) -> object:
    """A registrar's answer as JSON, None when it is none."""
    try:
        return json.loads(body[:MODE_RECORD_MAX].decode("utf-8"))
    except ValueError:
        return None


def _error_of(body: bytes) -> str:
    """The `error` of a registrar's JSON answer, '' when it has none."""
    try:
        data = json.loads(body[:MODE_RECORD_MAX].decode("utf-8"))
    except ValueError:
        return ""
    value = data.get("error") if isinstance(data, dict) else ""
    return value if isinstance(value, str) else ""
# Three base64url segments, as the registrar sends it (attest.py checks the rest).
_ATTESTATION_RE = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")


def _refused(exc: httpx.HTTPStatusError, what: str = "post") -> Refused:
    try:
        why = str(exc.response.json().get("message") or "")
    except (ValueError, httpx.ResponseNotRead):
        why = ""
    return Refused(f"Mattermost refused the {what} ({exc.response.status_code})" + (f": {why}" if why else ""),
                   status=exc.response.status_code)


def _status_of(exc: BaseException) -> int:
    """The HTTP status behind a refusal, 0 when there is none: the httpx error
    itself, or the port's NotFound/NotAllowed, which keep it as their cause."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code
    cause = exc.__cause__
    return cause.response.status_code if isinstance(cause, httpx.HTTPStatusError) else 0


def _channel_error(exc: httpx.HTTPStatusError, what: str) -> Exception:
    """Mattermost's refusal of a channel read, as the port's own exception: a 404
    (no such channel) and a 400 (Mattermost's answer to an invalid id or name)
    are NotFound, a 401 or 403 NotAllowed. Any other status stays as it is, so
    a 5xx still reads as a failed request."""
    status = exc.response.status_code
    if status in (400, 404):
        return NotFound(f"{what}: not there ({status})")
    if status in (401, 403):
        return NotAllowed(f"{what}: the bot may not see it ({status})")
    return exc


def channel_list(value: str) -> list[str]:
    """CB_MM_PROJECT_CHANNEL as a list (ADR-002, RT-6.22): comma-separated names,
    each trimmed of blanks and a leading ~, empty and repeated ones dropped.
    The first is the home, the others guest channels joined at start."""
    names = (n.strip().lstrip("~").strip() for n in value.split(","))
    return list(dict.fromkeys(n for n in names if n))


# The channels Mattermost puts every member into on joining the team: the bot
# is in them only because the registrar added it to the team, so they are
# guests only when CB_MM_PROJECT_CHANNEL names them (RT-6.22 step 1).
TEAM_DEFAULT_CHANNELS = frozenset({"town-square", "off-topic"})

# How long the guest channels (memberships) are kept before they are read
# again; a WebSocket membership event forgets them at once (RT-6.22).
GUEST_TTL_SEC = 60.0
# How long an agent found by its name, and whether it is in a channel, is kept
# (RT-6.21): mentioned again within that, an agent not here costs no read.
PEER_TTL_SEC = 60.0


def _registration_fields(name: str, display: str) -> dict[str, Any]:
    """Registration body: who the agent answers to goes along (RT-6.8), so the
    registrar can put it into the bot's profile. Unknown fields are ignored."""
    trusted = _trusted_names()
    responsible = responsible_human()
    body: dict[str, Any] = {
        "name": name, "display_name": display,
        "kind": "autonomous" if env("CB_AGENT_KIND") == "autonomous" else "session",
    }
    if responsible:
        body["responsible"] = responsible
    if trusted:
        body["trusted"] = trusted
    return body


def unique_name(base: str) -> str:
    """Append a registration suffix to a bot name.

    The registrar is not idempotent: a live name answers 409 and its token cannot
    be fetched again, and a name stays taken after the bot is removed. Without a
    suffix a second session on the host is locked out; with a suffix that only
    depends on the session, so is a restart within the same session. Hence: a
    few characters of the Claude Code session id (to trace it back) plus a random
    part (so every registration is new).
    """
    raw = env("CLAUDE_CODE_SESSION_ID") or env("CLAUDE_SESSION_ID")
    sid = re.sub(r"[^a-z0-9]", "", raw.lower())[:5]
    suffix = f"{sid}{secrets.token_hex(2)}"
    return f"{base[: 32 - 1 - len(suffix)].rstrip('-')}-{suffix}"


class NoChatURL(httpx.HTTPError):
    """A Mattermost request in a session without a chat URL (#612): refused before it is made."""


def ws_url_from_http(http_url: str) -> str:
    """Convert an HTTP(S) Mattermost base URL to a WebSocket API URL."""
    parsed = urlparse(http_url.strip().rstrip("/"))
    scheme = "wss" if parsed.scheme == "https" else "ws"
    path = (parsed.path or "").rstrip("/")
    if path.endswith("/api/v4"):
        ws_path = f"{path}/websocket"
    else:
        ws_path = f"{path}/api/v4/websocket"
    return urlunparse((scheme, parsed.netloc, ws_path, "", "", ""))


@dataclass
class MattermostAdapter:
    """The chat port for Mattermost (API v4), plus the registrar session:
    registering, adopting and ending the bot, which is no chat operation
    (registration.RegistrationPort)."""

    base_url: str
    token: str | None = None
    register_url: str | None = None
    reg_secret: str | None = None
    team_name: str = "agents"
    channel_name: str = "agents"
    project_channel_name: str = ""
    # CB_MM_PROJECT_CHANNEL entries 2..n (RT-6.22); a list given as
    # project_channel_name is split into the home and these.
    guest_channel_names: list[str] = field(default_factory=list)
    # Plan B piece 14a (nobot.py, RT-6.18 step 13): why this session holds no bot, kept for its
    # whole run; what still needs Mattermost fails with it, and nothing registers one later.
    no_bot: str = field(default="", repr=False, init=False)
    _client: httpx.AsyncClient | None = field(default=None, repr=False, init=False)
    # (when read, the guest channel ids): the bot's memberships (RT-6.22).
    _guests: tuple[float, frozenset[str]] | None = field(default=None, repr=False, init=False)
    # Guest entries the session start could not join: name -> why (RT-6.22).
    guest_join_failures: dict[str, str] = field(default_factory=dict, repr=False, init=False)
    # The lobby's id as the port around this adapter knows it (a NatsPort: the channel
    # directory's for a lobby over NATS, plan B piece 12, RT-6.22 step 7); None: lobby_channel_id.
    lobby_lookup: Callable[[], Awaitable[str]] | None = field(default=None, repr=False, init=False)
    _me: Me | None = field(default=None, repr=False, init=False)
    # Bumped whenever the identity changes (_take, session_end): a get_me that
    # started before must not cache the old bot's answer.
    _me_gen: int = field(default=0, repr=False, init=False)
    _team_id: str | None = field(default=None, repr=False, init=False)
    _channel_ids: dict[str, str] = field(
        default_factory=dict, repr=False, init=False
    )
    _channels: dict[str, Channel] = field(
        default_factory=dict, repr=False, init=False
    )
    # CB_MM_PROJECT_CHANNEL_ID values that are not the project channel (#258), logged once.
    _not_home: set[str] = field(default_factory=set, repr=False, init=False)
    # user id -> its name, bot mark and deletion: one read fills all (RT-6.16 step 1).
    _accounts: dict[str, Account] = field(default_factory=dict, repr=False, init=False)
    # post id -> (its channel, its root): a post never moves.
    _roots: dict[str, tuple[str, str]] = field(default_factory=dict, repr=False, init=False)
    # ask id -> its headline, '' for no ask or not readable (RT-6.15 step 2).
    _ask_heads: dict[str, str] = field(default_factory=dict, repr=False, init=False)
    _is_human: dict[str, bool] = field(default_factory=dict, repr=False, init=False)
    # user id -> (when read, its bot description; None: not readable), ADR-003.
    _descriptions: dict[str, tuple[float, str | None]] = field(
        default_factory=dict, repr=False, init=False)
    # user id -> (when read, its owner as agent_owner gives it), ADR-003, WP3.
    _owners: dict[str, tuple[float, str | None]] = field(
        default_factory=dict, repr=False, init=False)
    # user id -> (when it stops counting, monotonic; the registrar's attestation
    # for it, '' none, None not readable), RT-6.24 step 5.
    _attestations: dict[str, tuple[float, str | None]] = field(
        default_factory=dict, repr=False, init=False)
    # RT-6.21: lower-case username -> (when read, its bot account; None: none),
    # and (channel id, user id) -> (when read, a member).
    _named: dict[str, tuple[float, ChannelUser | None]] = field(
        default_factory=dict, repr=False, init=False)
    _membership: dict[tuple[str, str], tuple[float, bool]] = field(
        default_factory=dict, repr=False, init=False)
    session: SessionInfo | None = field(default=None, repr=False, init=False)
    _trusted: dict[str, str] | None = field(default=None, repr=False, init=False)
    # After a failed lookup: (monotonic time to ask again, what resolved), ADR-016.
    _trusted_retry: tuple[float, dict[str, str]] | None = field(default=None, repr=False, init=False)
    profile_warning: str = field(default="", repr=False, init=False)
    trusted_source: str = field(default="", repr=False, init=False)
    session_file_status: dict[str, Any] = field(
        default_factory=dict, repr=False, init=False
    )
    # The bot was taken over from this session's file, not registered here.
    adopted: bool = field(default=False, repr=False, init=False)
    # Set by session_start: an existing bot was returned instead of a new one;
    # bots of long-ended sessions it unregistered first.
    reused: bool = field(default=False, repr=False, init=False)
    reaped: list[str] = field(default_factory=list, repr=False, init=False)

    def __post_init__(self) -> None:
        if "," in self.project_channel_name or "~" in self.project_channel_name:
            names = channel_list(self.project_channel_name)
            self.project_channel_name = names[0] if names else ""
            self.guest_channel_names = [*names[1:], *self.guest_channel_names]
        self.guest_channel_names = list(dict.fromkeys(
            n for n in self.guest_channel_names if n and n != self.project_channel_name))

    @property
    def project_channels(self) -> str:
        """CB_MM_PROJECT_CHANNEL as configured, the home first: for the session file."""
        return ",".join(n for n in (self.project_channel_name, *self.guest_channel_names) if n)

    @property
    def keeps_bot_on_exit(self) -> bool:
        """A bot of our own, kept for `claude --continue` (same session id) or,
        without one, for the workspace's next server unless the agent's last
        post signed off with BYE (RT-6.10)."""
        if self.session is None:
            return False
        if session_file.session_id():
            return True
        return (session_file.keyed_on_workspace()
                and bool(self.token)
                and config.value(session_file.parse(session_file.session_file_path()), "CB_MM_BOT_TOKEN")
                == self.token
                and a2a.word(ownpost.read(self.session.user_id).get("MSG", "")) != "BYE")

    @property
    def bot_id(self) -> str:
        """The bot's user id as far as it is known without a request."""
        if self.session:
            return self.session.user_id
        return (self._me.id if self._me else "") or env("CB_MM_BOT_USER_ID")

    def _chat(self, path: str) -> str:
        """Mattermost's address for `path` (`/api/v4/…`). Without a chat URL (#612: a session
        that runs without a bot) it raises NoChatURL, an httpx.HTTPError, before any request:
        no Mattermost request goes out, and a caller that takes a failed request takes it."""
        if not self.base_url:
            raise NoChatURL(f"no chat URL (CB_MM_CHAT_URL) in a session without a bot: {path.split('?')[0]} "
                            "is not requested (#612)")
        return f"{self.base_url}{path}"

    @property
    def work_channel_name(self) -> str:
        """The agent's home (ADR-002), the channel it posts to: the project
        channel when set, else the default."""
        return self.project_channel_name or self.channel_name

    @classmethod
    def from_env(cls) -> MattermostAdapter:
        from . import login

        base = env("CB_MM_CHAT_URL").rstrip("/")
        # #612: a session that may run without a bot (every channel over NATS, no token)
        # needs no chat URL; without one no Mattermost request can go out (_chat).
        if not base and not login.botless_expected():
            raise RuntimeError("CB_MM_CHAT_URL is required")
        token = env("CB_MM_BOT_TOKEN") or None
        reg = env("MM_REGISTER_URL") or (f"{base}/register/v1/agents" if base else "")
        return cls(
            base_url=base,
            token=token,
            register_url=reg.rstrip("/"),
            reg_secret=env("MM_REG_SECRET") or None,
            team_name=env("CB_MM_TEAM", "agents"),
            channel_name=env("CB_MM_CHANNEL", "agents"),
            project_channel_name=env("CB_MM_PROJECT_CHANNEL"),
        )

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=30.0)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _auth_headers(self, bearer: str | None = None) -> dict[str, str]:
        tok = bearer if bearer is not None else self.token
        if not tok:
            if self.no_bot:
                raise RuntimeError(self.no_bot)
            raise BusRuntimeError("bot token required (outside a corral sandbox: session_start or CB_MM_BOT_TOKEN)")
        return {"Authorization": f"Bearer {tok}"}

    async def _api(
        self,
        method: str,
        path: str,
        *,
        bearer: str | None = None,
        json: dict[str, Any] | list[str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any:
        url = self._chat(path)
        resp = await self._http().request(
            method,
            url,
            headers=self._auth_headers(bearer),
            json=json,
            params=params,
        )
        resp.raise_for_status()
        if resp.status_code == 204 or not resp.content:
            return None
        return resp.json()

    async def session_start(
        self, name: str, display_name: str | None = None, *, unique: bool = True
    ) -> SessionInfo:
        """POST registrar → set token / session fields.

        With ``unique`` (default) a session suffix is appended to ``name``.
        Never inside a corral sandbox (RT-6.18): refused before anything is sent.
        """
        if marker := corral_sandbox():
            raise RuntimeError(sandbox_refusal(marker))
        if self.no_bot:  # plan B piece 14a: decided at the start, kept (nobot.py)
            raise RuntimeError(self.no_bot)
        if not self.reg_secret:
            raise BusRuntimeError("MM_REG_SECRET is required for session_start")
        if not self.register_url:
            raise BusRuntimeError("MM_REGISTER_URL is required for session_start")
        # Already this session's bot (taken over after `claude --continue`, or a
        # second call): registering again would abandon it (RT-6.10).
        if self.session is not None and self.token:
            try:
                await self._api("GET", "/api/v4/users/me")  # uncached: still alive?
                self.reused = True
                return self.session
            except httpx.HTTPStatusError:
                pass  # deleted meanwhile: register a new one
        self.reused = False
        self.reaped = await self.reap_stale_sessions()
        name = name.strip().lower()
        if unique and _NAME_RE.match(name) and len(name) >= 3:
            name = unique_name(name)
        if not _NAME_RE.match(name) or not (3 <= len(name) <= 32):
            raise ValueError("name must be 3–32 lowercase alnum/hyphen")
        display = (display_name or name).strip()
        fields = _registration_fields(name, display)
        resp = await self._http().post(
            self.register_url,
            headers={
                "Authorization": f"Bearer {self.reg_secret}",
                "Content-Type": "application/json",
            },
            json=fields,
        )
        resp.raise_for_status()
        data = resp.json()
        signed = data.get("attestation")
        info = SessionInfo(
            url=(data.get("url") or self.base_url).rstrip("/"),
            name=name,
            username=data["username"],
            user_id=data["user_id"],
            bot_token=data["bot_token"],
            attestation=(signed if isinstance(signed, str) and len(signed) <= attest.MAX_LEN
                         and _ATTESTATION_RE.fullmatch(signed) else ""),
        )
        self._take(info)
        self.profile_warning = await self._profile_warning(info, fields.get("trusted", []))
        return info

    async def _profile_warning(self, info: SessionInfo, sent: list[str]) -> str:
        """Does the profile the registrar wrote carry every trusted name sent
        (RT-6.8), is the bot bound to an owner (RT-6.16 step 1), and is that
        owner the responsible human (agent_owner, ADR-003)? '' when all hold,
        or when it cannot be read; never fails. Only a warning: nothing else
        changes. A valid attestation replaces this read-back: its claims are
        compared instead (RT-6.24 step 2); an invalid one is warned about."""
        own = attest.check_own(info.attestation, bot_id=info.user_id, username=info.username)
        if own.status == attest.VALID:
            return "; ".join(own.warnings)
        texts: list[str] = list(own.warnings)
        mismatch = profile.owner_warning(info.username, await self.agent_owner(info.user_id) or "",
                                         responsible_human())
        if mismatch:
            log.warning("owner vs responsible human: %s", mismatch)
            texts.append(mismatch)
        description = await self.bot_description(info.user_id)
        if description is None:
            log.info("profile not readable: trusted names not compared")
            return "; ".join(texts)
        if profile.unbound(description):
            texts.insert(0, profile.unbound_warning(info.username))
        text = profile.warning(info.username, sent, description) if sent else ""
        if text:
            log.warning("trusted list vs profile: %s", text)
            texts.append(text)
        return "; ".join(texts)

    async def agent_owner(self, user_id: str, *, at: float | None = None) -> str | None:
        """Whose agent the bot is (ADR-003, WP3; owners.decide): its native
        owner from `/api/v4/bots/<id>` (`owner_id`), readable only with
        `read_others_bots` (arc42 §7.3), else `for @…` from its description.
        Cached like the description; never fails."""
        now = time.monotonic()
        hit = self._owners.get(user_id)
        if hit and now - hit[0] < (DESCRIPTION_TTL_SEC if hit[1] is not None
                                   else DESCRIPTION_TTL_SEC / 10):
            return hit[1]
        description = await self.bot_description(user_id)
        claim = await owners.attested(self, user_id)
        native = (None if claim is not None and claim.via == attest.ENROLLMENT
                  else await self._native_owner(user_id))
        owner = owners.decide(native, description, user_id, claim)
        self._owners[user_id] = (now, owner)
        return owner

    async def _native_owner(self, user_id: str) -> str | None:
        """The username of the human Mattermost keeps as the bot's owner; None
        when it cannot be read (403 without `read_others_bots`) or the owner is
        no human (a plugin id, a bot)."""
        try:
            data = await self._api("GET", f"/api/v4/bots/{mm_id(user_id, 'user')}")
            owner_id = data.get("owner_id") if isinstance(data, dict) else None
            if not isinstance(owner_id, str) or not owner_id:
                return None
            name = (await self.usernames({owner_id})).get(owner_id)
        except Exception as exc:  # noqa: BLE001 — not readable: the description decides
            log.debug("native owner of %s not readable: %s", user_id, exc)
            return None
        return name.lower() if name and not self._accounts[owner_id].bot else None

    async def bot_description(self, user_id: str) -> str | None:
        """A bot's description (ADR-003), None when it cannot be read; never
        fails. A bot's user object carries it as `bot_description`, which
        Mattermost leaves out when it is empty; `/bots/<id>` is the second try
        for an object that does not say it is a bot, which only an account
        allowed to read others' bots may read (arc42 §7.3). Cached for
        DESCRIPTION_TTL_SEC, an unreadable one for a tenth of it."""
        now = time.monotonic()
        hit = self._descriptions.get(user_id)
        if hit and now - hit[0] < (DESCRIPTION_TTL_SEC if hit[1] is not None
                                   else DESCRIPTION_TTL_SEC / 10):
            return hit[1]
        description: str | None = None
        try:
            mm_id(user_id, "user")
        except InvalidId:
            return None
        for path, key in ((f"/api/v4/users/{user_id}", "bot_description"),
                          (f"/api/v4/bots/{user_id}", "description")):
            try:
                data = await self._api("GET", path)
            except Exception:  # noqa: BLE001 — not readable: try the next
                continue
            if isinstance(data, dict) and path.startswith("/api/v4/users/"):
                self._read_account(user_id, data)
            if isinstance(data, dict) and isinstance(data.get(key), str):
                description = data[key]
                break
            if isinstance(data, dict) and data.get("is_bot") is True:
                description = ""  # an empty description is left out
                break
        self._descriptions[user_id] = (now, description)
        return description

    def _read_account(self, user_id: str, user: Mapping[str, Any]) -> None:
        """What a bot's user object says besides its description: its username
        and whether it is a bot. Both go into the cache `usernames` fills:
        a name cached here is not read again there, and without the bot mark
        `agents` would take a bus agent for a person (RT-6.16 step 1)."""
        if isinstance(user.get("username"), str):
            self._accounts[user_id] = _account_of(user)

    async def attested_circle(self, user_id: str, *, at: float | None = None) -> AttestedCircle | None:
        return None

    async def agent_anchor(self, user_id: str) -> str | None:
        return None  # nothing is relayed to a session with a Mattermost bot (RT-6.47)

    async def own_anchors(self) -> frozenset[str] | None:
        return None

    async def trust_closed(self) -> bool:
        return False  # the chat's trust decides here (RT-6.16); closed only over NATS (RT-6.41)

    async def may_approve(self, user_id: str) -> bool | None:
        return None  # Mattermost: the trusted list alone (RT-6.8); over NATS see RT-6.42

    async def unapproved(self, posts: Sequence[Post]) -> set[tuple[str, ...]]:
        return set()  # nothing comes over NATS here (RT-6.42)

    async def bot_accounts(self, user_ids: set[str]) -> set[str]:
        names = await self.usernames(user_ids)
        return {i for i in names if self._accounts[i].bot}

    async def agent_attestation(self, user_id: str) -> str | None:
        """The registrar's signed attestation of a bot (RT-6.24 step 5), read
        from the registrar when its keys are pinned (CB_RECORD_SIGNERS), else
        '': without keys there is nothing to check it with. '' when the registrar
        has none, None when it cannot be read (then the description decides). Cached
        for the smaller of ATTESTATION_TTL_SEC and the record's own `exp`; an
        unreadable one for a tenth of that."""
        if not attest.configured():
            return ""
        now = time.monotonic()
        hit = self._attestations.get(user_id)
        if hit and now < hit[0]:
            return hit[1]
        try:
            mm_id(user_id, "user")
            token = await self.attestation_record(user_id)
        except Exception as exc:  # noqa: BLE001 — not readable: the description decides
            if not isinstance(exc, InvalidId):
                log.info("attestation of %s not readable: %s", user_id, exc)
            self._attestations[user_id] = (now + ATTESTATION_TTL_SEC / 10, None)
            return None
        ttl = ATTESTATION_TTL_SEC if token is None else min(
            ATTESTATION_TTL_SEC, max(ATTESTATION_TTL_SEC / 10, attest.expires_in(token)))
        self._attestations[user_id] = (now + ttl, token or "")
        return token or ""

    def attestations_url(self, bot_id: str) -> str:
        """Where the registrar publishes a bot's attestation (RT-6.24 step 5),
        found like modes_url without CB_RECORDS_URL (the bridge serves none):
        `…/attestations/<bot id>`."""
        return f"{self._registrar_root()}/attestations/{mm_id(bot_id, 'channel')}"

    async def attestation_record(self, bot_id: str) -> str | None:
        """The registrar's signed attestation of a bot, unverified
        (owners.attested checks it): `GET …/attestations/<id>`, read like
        mandate_record: only a 404 with the registrar's own body `{"error":"no
        attestation"}` means none; any other 404 raises NoAttestationEndpoint."""
        return await self._registrar_record(self.attestations_url(bot_id),
                                            name="attestation", none_error=NO_ATTESTATION_ERROR,
                                            missing=NoAttestationEndpoint)

    def _registrar_root(self) -> str:
        """The registrar's `…/register/v1`, found the way the keys helper used to
        find its keys: MM_REGISTER_URL without `/agents`, else CB_MM_CHAT_URL +
        `/register/v1`."""
        if not self.register_url and not self.base_url:
            # #612: a session without a bot and without a chat URL: no registrar to read
            raise ValueError("no registrar address: neither MM_REGISTER_URL nor CB_MM_CHAT_URL is set")
        reg = (self.register_url or f"{self.base_url}/register/v1/agents").rstrip("/")
        return reg.removesuffix("/agents")

    def _records_root(self) -> str:
        """Where a home's signed records (ask mode, mandate, debug) are read:
        with CB_RECORDS_URL set (plan B gate 6) the bridge's `…/register/v1`,
        parsed as the release notice parses it (release.records_url), else the
        registrar's. A setting that is set but refused there (http to a host
        that is not loopback, credentials, a query) reads nothing, as the
        release notice does: ValueError, and no request goes anywhere."""
        if not release.records_configured():
            return self._registrar_root()
        url = release.records_url()
        if url is None:
            raise ValueError(f"{release.RECORDS_ENV} is not an https address (http only on "
                             "loopback), or carries credentials, a query or a fragment: no record is read")
        return url.removesuffix("/release")

    def modes_url(self, channel_id: str) -> str:
        """Where a home's ask mode is published (RT-6.25 step 8): `…/modes/<id>`
        below _records_root, the bridge's with CB_RECORDS_URL, else the
        registrar's (MM_REGISTER_URL `/agents` → `/modes/<id>`, else
        CB_MM_CHAT_URL + `/register/v1/modes/<id>`)."""
        return f"{self._records_root()}/modes/{mm_id(channel_id, 'channel')}"

    def mandates_url(self, channel_id: str) -> str:
        """Where a home's mandate is published (RT-6.26 step 8), found like
        modes_url: `…/mandates/<id>`."""
        return f"{self._records_root()}/mandates/{mm_id(channel_id, 'channel')}"

    async def ask_mode_record(self, channel_id: str) -> str | None:
        """The registrar's signed ask-mode record of a home (RT-6.25 step 8):
        `GET …/modes/<id>` → `{"record": "<JWS>"}`, None on 404. No
        Authorization header (the bot's token never goes there), 5 s, at
        most MODE_RECORD_MAX bytes; anything else raises."""
        return await self._registrar_record(self.modes_url(channel_id), name="ask mode record",
                                            signer=release.records_signer())

    async def mandate_record(self, channel_id: str) -> str | None:
        """The registrar's signed mandate record of a home (RT-6.26 step 8):
        `GET …/mandates/<id>`, read like ask_mode_record, except that only a 404
        with the registrar's own body `{"error":"no mandate set"}` means none:
        any other 404 (a registrar without the endpoint, before 0.6.0, or a proxy
        in front of it) raises NoMandateEndpoint, so that a rollout never reads
        it as `off`."""
        return await self._registrar_record(self.mandates_url(channel_id),
                                            name="mandate", none_error=NO_MANDATE_ERROR,
                                            signer=release.records_signer())

    def crowns_url(self, channel_id: str) -> str:
        """Where the bridge publishes a bridged home's crown record (RT-6.26 step
        10): `…/crowns/<id>` below _records_root."""
        return f"{self._records_root()}/crowns/{mm_id(channel_id, 'channel')}"

    async def crown_record(self, channel_id: str) -> str | None:
        """The bridge's signed crown record of a home (RT-6.26 step 10, RT-6.38):
        `GET …/crowns/<id>`, read like ask_mode_record (no Authorization, 5 s, at
        most MODE_RECORD_MAX bytes), None on a 404 (`no crown record`: not bridged); a
        503 (`not known yet`) raises CrownNotKnown. Only the bridge signs it: without
        CB_RECORDS_URL it raises and nothing is read (never the registrar)."""
        if not release.records_configured():
            raise ValueError(f"{release.RECORDS_ENV} is not set: only the bridge signs crown records")
        try:
            return await self._registrar_record(self.crowns_url(channel_id), name="crown record",
                                                signer=release.records_signer())
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 503:  # the bridge has not read the crown claims yet
                raise CrownNotKnown("the bridge does not know the crown yet") from exc
            raise

    def debug_url(self, channel_id: str) -> str:
        """Where a home's debug setting is published (RT-6.31 step 2), found
        like modes_url: `…/debug/<id>`."""
        return f"{self._records_root()}/debug/{mm_id(channel_id, 'channel')}"

    async def debug_record(self, channel_id: str) -> str | None:
        """The registrar's signed debug record of a home (RT-6.31 step 2):
        `GET …/debug/<id>`, read like mandate_record, except that only a 404
        whose body is exactly `{"error":"no debug set"}` means off: any other
        404 (a registrar before 0.8.0, a proxy) raises NoDebugEndpoint."""
        return await self._registrar_record(self.debug_url(channel_id), name="debug",
                                            none_error=NO_DEBUG_ERROR, missing=NoDebugEndpoint,
                                            exact=True, signer=release.records_signer())

    async def _registrar_record(self, url: str, *, name: str, none_error: str = "",
                                missing: type[ValueError] = NoMandateEndpoint,
                                exact: bool = False, signer: str = "the registrar") -> str | None:
        """GET one signed record from `url`. `signer` names who serves it in the
        errors: the registrar (the attestation always, the home's records without
        CB_RECORDS_URL) or the bridge (plan B gate 6)."""
        who = signer.removeprefix("the ")
        out = bytearray()
        async with self._http().stream("GET", url, timeout=5.0,
                                       headers={"Accept": "application/json"}) as resp:
            if resp.status_code == 404:
                body = bytearray()
                if none_error:  # read at most MODE_RECORD_MAX, as a record
                    async for chunk in resp.aiter_bytes():
                        body += chunk
                        if len(body) > MODE_RECORD_MAX:
                            raise missing(f"{who} has no {name} endpoint: its 404 is too long")
                if none_error and (_error_of(bytes(body)) != none_error
                                   or (exact and _json_object(bytes(body)) != {"error": none_error})):
                    raise missing(f"{who} has no {name} endpoint")
                return None
            resp.raise_for_status()
            async for chunk in resp.aiter_bytes():
                out += chunk
                if len(out) > MODE_RECORD_MAX:
                    raise ValueError(f"{name} over {MODE_RECORD_MAX} bytes")
        data = json.loads(out.decode("utf-8"))
        record = data.get("record") if isinstance(data, dict) else None
        if not isinstance(record, str) or not record:
            raise ValueError(f"{signer}'s answer holds no record")
        return record


    def _take(self, info: SessionInfo) -> None:
        """Make ``info`` this process's bot and hand it to the hooks."""
        self._descriptions.clear()
        self._owners.clear()
        self._attestations.clear()
        self.base_url = info.url
        self.token = info.bot_token
        self.session = info
        self._me = None
        self._me_gen += 1
        self._team_id = None
        self._channel_ids.clear()
        self._guests = None
        # Under the new name, its old ones removed, so none the harness set disagrees (docs/env-names.md).
        config.put("CB_MM_CHAT_URL", info.url)
        os.environ["MM_REG_BOT_NAME"] = info.name
        config.put("CB_MM_BOT_USERNAME", info.username)
        os.environ["MM_AGENT_PREFIX"] = info.prefix
        config.put("CB_MM_BOT_USER_ID", info.user_id)
        config.put("CB_MM_BOT_TOKEN", info.bot_token)
        if info.attestation:  # RT-6.24: the server checks and logs it
            os.environ[attest.ENV] = info.attestation
        else:
            os.environ.pop(attest.ENV, None)
        self.session_file_status: dict[str, Any]
        try:
            path = session_file.write(info, self.team_name, self.channel_name,
                                      self.project_channels)
            self.session_file_status = {"path": str(path), "written": True}
        except OSError as exc:
            # The MCP tools do not need the file, but the hooks do — say so
            # instead of leaving them silently inert.
            self.session_file_status = {
                "path": str(session_file.session_file_path()),
                "written": False,
                "error": f"{type(exc).__name__}: {exc.strerror or exc}",
            }
        self.session_file_status["project_dir"] = session_file.project_dir()

    def adopt_sync(self) -> SessionInfo | None:
        """Take over the bot of the server that ended (RT-6.10): this Claude
        Code session's after `claude --continue`, else this workspace's after
        a harness restarted its server (session_file.read).

        Taken over only while its token is still accepted; a rejected one
        means the bot is gone, so the file goes.
        """
        if self.token:
            return None
        data = session_file.read()
        if not data:
            return None
        url = (config.value(data, "CB_MM_CHAT_URL") or self.base_url).rstrip("/")
        if not url:
            return None  # #612: no chat URL, no bot to take over
        try:
            with httpx.Client(timeout=5.0) as http:
                me = http.get(f"{url}/api/v4/users/me",
                              headers={"Authorization": f"Bearer {config.value(data, 'CB_MM_BOT_TOKEN')}"})
            if me.status_code == 401:
                session_file.remove()
                return None
        except httpx.HTTPError:
            pass  # unreachable now; the token is most likely still good
        info = SessionInfo(url=url, name=data["MM_REG_BOT_NAME"],
                           username=config.value(data, "CB_MM_BOT_USERNAME"),
                           user_id=config.value(data, "CB_MM_BOT_USER_ID"),
                           bot_token=config.value(data, "CB_MM_BOT_TOKEN"),
                           attestation=data.get(attest.ENV, ""))
        self._take(info)  # rewrites the file: CB_SESSION_PID is this server's parent now
        self.adopted = True
        return info

    async def reap_stale_sessions(self) -> list[str]:
        """Unregister bots whose MCP-registered session ended long ago (RT-6.10).

        A server keeps its bot when it ends, for `claude --continue` or the
        workspace's next server; nothing tells a resume from a real end. A
        session file whose Claude process is gone and that was untouched for
        CB_SESSION_KEEP_SEC (default 24 h) is taken as ended, and so is one
        whose server marked its end that long ago (its harness may live on):
        its bot is deleted with its own token, the file removed. So is the bot
        this workspace's ended server left, which a new registration here
        would otherwise orphan.
        """
        keep = session_file.keep_sec()
        reaped: list[str] = []
        now = time.time()
        own = session_file.session_file_path()
        paths = session_file.others()
        if session_file.keyed_on_workspace() and session_file.ended_at(session_file.parse(own)) is not None:
            paths.append(own)
        for path in paths:
            data = session_file.parse(path)
            name, token = data.get("MM_REG_BOT_NAME"), config.value(data, "CB_MM_BOT_TOKEN")
            ended = session_file.ended_at(data)
            if not name or not token:
                continue
            if path != own and (now - ended < keep if ended is not None
                                else _pid_alive(config.value(data, "CB_SESSION_PID"))):
                continue
            try:
                if path != own and ended is None and now - path.stat().st_mtime < keep:
                    continue
                short = mm_name(name.removeprefix(session_file.agent_prefix(data)), "agent")
                resp = await self._http().delete(
                    f"{self.register_url}/{short}",
                    headers={"Authorization": f"Bearer {token}"},
                )
            except (OSError, httpx.HTTPError, InvalidId) as exc:
                log.info("stale session %s left: %s", name, exc)
                continue
            # 401: the token is dead, so the bot is gone already.
            if resp.status_code in (200, 204, 401, 404):
                path.unlink(missing_ok=True)
                reaped.append(name)
        return reaped

    async def _join_named(self, name: str, user_id: str) -> dict[str, Any]:
        """Join the team's channel `name`: {name, id, joined: true} or {name,
        joined: false, error}. Never raises for a channel it cannot join."""
        try:
            cid = await self.get_channel_id(name)
            # No membership pre-check: a non-member cannot read the member
            # list (403, not 404). Joining twice is harmless.
            await self._api(
                "POST",
                f"/api/v4/channels/{mm_id(cid, 'channel')}/members",
                json={"user_id": user_id},
            )
            return {"name": name, "id": cid, "joined": True}
        except InvalidId as exc:
            return {"name": name, "joined": False, "error": str(exc)}
        except (NotAllowed, NotFound, httpx.HTTPStatusError) as exc:
            code = _status_of(exc)  # a 400 and a 401 still read as they did before
            reason = {
                404: f"channel '{name}' does not exist in team '{self.team_name}' "
                "(check the name; this server never creates channels)",
                403: f"cannot join '{name}': private channel (a human must add "
                "the bot) or joining is denied on this instance",
            }.get(code, f"HTTP {code}")
            return {"name": name, "joined": False, "error": reason}

    async def finish_session_setup(self) -> dict[str, Any]:
        """What session_start leaves undone: join the home and the guest
        channels (CB_MM_PROJECT_CHANNEL, RT-6.22), empty the inbox.

        Best effort — the bot is already registered, so a failure is reported,
        never raised. The registrar only makes the bot a member of CB_MM_CHANNEL;
        without the join, posting to the project channel is a 403 even though
        reading it works. A guest channel that cannot be joined is reported
        once, here (guest_channels, guest_warning), and the session goes on.
        """
        result: dict[str, Any] = {}
        name = self.project_channel_name
        if name and self.session:
            result["project_channel"] = await self._join_named(name, self.session.user_id)
        if self.guest_channel_names and self.session:
            joined = [await self._join_named(g, self.session.user_id)
                      for g in self.guest_channel_names]
            self.guest_join_failures = {j["name"]: j["error"] for j in joined if not j["joined"]}
            self._guests = None
            result["guest_channels"] = joined
            if self.guest_join_failures:
                result["guest_warning"] = ("guest channel(s) not joined, the session goes on: "
                                           + "; ".join(f"~{n}: {why}" for n, why
                                                       in self.guest_join_failures.items()))
        # A fresh bot is born with a welcome DM from itself, which Mattermost's
        # UI shows unread. The bus never counts it: an own post (RT-6.2).
        try:
            for ch in await self.member_channels():
                if ch.pending or ch.unread:
                    await self.view_channel(ch.channel_id)
        except (httpx.HTTPError, KeyError, InvalidId):
            pass
        return result

    async def session_end(self, name: str | None = None) -> None:
        """DELETE registrar agent. Uses reg secret or bot token."""
        if self.no_bot and self.session is None and not self.token:
            # plan B piece 14a: no bot by decision, not decided yet, or its registration failed
            # (nobot.py): say that, not "call session_start first".
            raise RuntimeError(self.no_bot)
        short = name or (self.session.name if self.session else os.environ.get("MM_REG_BOT_NAME"))
        if not short:
            raise BusRuntimeError("no agent name; pass name or call session_start first")
        short = mm_name(short.removeprefix(session_file.agent_prefix()), "agent")
        uid = self.bot_id
        if not self.register_url:
            raise BusRuntimeError("MM_REGISTER_URL is required for session_end")
        bearer = self.reg_secret or self.token
        if not bearer:
            raise BusRuntimeError("MM_REG_SECRET or bot token required for session_end")
        resp = await self._http().delete(
            f"{self.register_url}/{short}",
            headers={"Authorization": f"Bearer {bearer}"},
        )
        if resp.status_code not in (200, 204, 404):
            resp.raise_for_status()
        self.session = None
        self.token = None
        self._me = None
        self._me_gen += 1
        session_file.remove()
        ownpost.remove(uid)
        unanswered.remove(uid)
        watermark.remove(uid)
        os.environ.pop("MM_REG_BOT_NAME", None)
        for key in ("CB_MM_BOT_USERNAME", "CB_MM_BOT_USER_ID", "CB_MM_BOT_TOKEN"):
            config.drop(key)

    def shutdown_sync(self) -> str:
        """Unregister the bot this process is responsible for, synchronously.

        Runs from the process exit handler, where no event loop is available.
        Session bots are ephemeral by design, so this covers both our own
        ``session_start`` and a bot the host registered and handed over via
        CB_MM_BOT_TOKEN; only ``agent-*`` bots (the registrar's prefix,
        session_file.agent_prefix) are touched, never a human. Best
        effort, never raises; returns a short outcome for the log.
        """
        if not self.token or not self.register_url:
            return "no session"
        headers = {"Authorization": f"Bearer {self.token}"}
        uid = self.bot_id
        if self.keeps_bot_on_exit and self.session is not None and (
                session_file.session_id() or session_file.mark_ended(self.token)):
            # Kept for `claude --continue`, which reuses the session id, or for
            # the workspace's next server (the mark): it takes the bot over
            # (adopt_sync). The file's mtime starts the grace period after
            # which another session's start reaps it. Claude Code kills the
            # server ~0.5 s after asking it to stop, so only the quick, local
            # part is certain; going offline is best effort.
            session_file.touch()
            name = self.session.name
            how = "claude --continue" if session_file.session_id() else "the workspace's next server"
            try:
                with httpx.Client(timeout=0.3) as http:
                    http.put(self._chat(f"/api/v4/users/{mm_id(self.session.user_id, 'user')}/status"),
                             headers=headers,
                             json={"user_id": self.session.user_id, "status": "offline"})
            except (httpx.HTTPError, InvalidId):
                pass
            self.session = None
            self.token = None
            return f"kept {name} for {how}"
        try:
            with httpx.Client(timeout=5.0) as http:
                if self.session:
                    short = self.session.name
                else:
                    me = http.get(self._chat("/api/v4/users/me"), headers=headers)
                    me.raise_for_status()
                    user = me.json()
                    username = user.get("username", "")
                    prefix = session_file.agent_prefix()
                    if not username.startswith(prefix):
                        return f"{username!r} is not an agent bot; left alone"
                    short = username.removeprefix(prefix)
                    # Gone before unregistered, so a failed delete does not
                    # leave a bot that looks available.
                    http.put(
                        self._chat(f"/api/v4/users/{mm_id(user['id'], 'user')}/status"),
                        headers=headers,
                        json={"user_id": user["id"], "status": "offline"},
                    )
                resp = http.delete(
                    f"{self.register_url}/{mm_name(short, 'agent')}",
                    headers={"Authorization": f"Bearer {self.reg_secret or self.token}"},
                )
                ok = resp.status_code in (200, 204, 404)
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            return f"unregister failed: {type(exc).__name__}"
        finally:
            self.session = None
            self.token = None
        if ok:
            session_file.remove()
            ownpost.remove(uid)
            unanswered.remove(uid)
            watermark.remove(uid)
            return f"unregistered {short}"
        return f"unregister failed: HTTP {resp.status_code}"

    async def trusted_humans(self) -> dict[str, str]:
        """The humans whose posts may approve actions (RT-6.8): {user_id: username}.

        CB_MM_TRUSTED_HUMAN_USER_IDS with CB_TRUSTED_HUMANS (set by host hooks), else
        the usernames in CB_TRUSTED_HUMANS looked up with the bot token. CB_OWNER
        and CB_MM_OWNER_USER_ID (one human) are read as well. Nothing is inferred:
        MM_REG_SECRET is the registrar's shared secret, nobody's personal token.
        Cached; {} when none.
        """
        if self._trusted is not None:
            return self._trusted
        if self._trusted_retry is not None and time.monotonic() < self._trusted_retry[0]:
            return dict(self._trusted_retry[1])

        def names(var: str) -> list[str]:
            return [n.strip().lstrip("@") for n in env(var).split(",") if n.strip()]

        trusted: dict[str, str] = {}
        source = ""
        failed = False  # a lookup failed: not cached, the next call asks again (ADR-016)
        missing: list[str] = []  # configured names with no human account (404, invalid, a bot)
        ids = names("CB_MM_TRUSTED_HUMAN_USER_IDS") or names("CB_MM_OWNER_USER_ID")
        wanted = names("CB_TRUSTED_HUMANS") or names("CB_OWNER")
        try:
            if ids:
                trusted = {i: (wanted[k] if k < len(wanted) else "") for k, i in enumerate(ids)}
                source = "host"
            elif wanted:
                for n in wanted:
                    try:
                        u = await self._api("GET", f"/api/v4/users/username/{mm_name(n, 'user')}")
                    except httpx.HTTPStatusError as exc:
                        if getattr(exc.response, "status_code", None) == 404:
                            missing.append(n)
                        else:
                            failed = True
                        continue
                    except InvalidId:
                        missing.append(n)
                        continue
                    except httpx.HTTPError:
                        failed = True
                        continue
                    if not u.get("is_bot"):
                        trusted[u["id"]] = n
                    else:
                        missing.append(n)
                source = "CB_TRUSTED_HUMANS"
        except (httpx.HTTPError, KeyError, ValueError):
            trusted, failed = {}, True
        if failed:
            log.info("trusted humans: a lookup failed, %d of %d resolved; asked again in %d s",
                     len(trusted), len(wanted), TRUSTED_RETRY_SEC)
            self._trusted_retry = (time.monotonic() + TRUSTED_RETRY_SEC, dict(trusted))
        else:
            self._trusted, self._trusted_retry = trusted, None
        self.trusted_source = source if trusted else (
            f"not resolved: a lookup failed, asked again in {TRUSTED_RETRY_SEC} s" if failed
            else f"configured, no account found for: {', '.join(missing)}" if missing
            else "none: set CB_TRUSTED_HUMANS")
        return trusted

    @property
    def permalink_base(self) -> str:
        """A post's permalink is this plus its id (RT-6.15); '' without a chat URL (#612: a
        session without a bot), so ids stay plain text (links.send)."""
        return f"{self.base_url}/{self.team_name}/pl/" if self.base_url else ""

    def with_links(self, post: Post) -> Post:
        """A post read with channel_posts or posts_after, its links read as
        the bus reads them (RT-6.15)."""
        return with_links(post, self.permalink_base)  # the module's function

    async def get_me(self) -> Me:
        while self._me is None:
            gen = self._me_gen
            me = me_of(await self._api("GET", "/api/v4/users/me"))
            if gen == self._me_gen:  # else the bot changed meanwhile: ask again as the new one
                self._me = me
                return me
        return self._me

    async def get_team_id(self, team_name: str | None = None) -> str:
        name = team_name or self.team_name
        if self._team_id and name == self.team_name:
            return self._team_id
        data = await self._api("GET", f"/api/v4/teams/name/{mm_name(name, 'team')}")
        tid: str = data["id"]
        if name == self.team_name:
            self._team_id = tid
        return tid

    async def get_channel_id(
        self, channel_name: str | None = None, team_name: str | None = None
    ) -> str:
        """Resolve a channel name to its id.

        Defaults to the work channel (project channel when set, else CB_MM_CHANNEL).
        Never creates a channel: a missing one is NotFound (Mattermost's 404, as
        an invalid name is its 400); one the bot may not see is NotAllowed.
        """
        cname = mm_name(channel_name or self.work_channel_name, "channel")
        key = f"{team_name or self.team_name}/{cname}"
        cached = self._channel_ids.get(key)
        if cached:
            return cached
        tid = await self.get_team_id(team_name)
        try:
            data = await self._api(
                "GET", f"/api/v4/teams/{mm_id(tid, 'team')}/channels/name/{cname}"
            )
        except httpx.HTTPStatusError as exc:
            raise _channel_error(exc, f"channel {channel_name or cname}") from exc
        cid: str = data["id"]
        self._channel_ids[key] = cid
        return cid

    async def account_created(self) -> int:
        """When Mattermost created the bot's account, epoch ms; 0 unknown."""
        return _int((await self.get_me()).raw.get("create_at"))

    async def get_channel(self, channel_id: str) -> Channel:
        """The channel, read once and kept; NotFound for one that does not exist
        (Mattermost's 404, or its 400 for an invalid id), NotAllowed for one the
        bot may not see."""
        if channel_id not in self._channels:
            try:
                raw = await self._api("GET", f"/api/v4/channels/{mm_id(channel_id, 'channel')}")
            except httpx.HTTPStatusError as exc:
                raise _channel_error(exc, f"channel {channel_id}") from exc
            self._channels[channel_id] = channel_of(raw)
        return self._channels[channel_id]

    async def channel_header(self, channel_id: str) -> str:
        """The channel's header as it is now: read fresh, a human may have
        changed it (RT-6.6 step 7)."""
        raw = await self._api("GET", f"/api/v4/channels/{mm_id(channel_id, 'channel')}")
        self._channels[channel_id] = channel_of(raw)
        return str(raw.get("header") or "")

    async def set_channel_header(self, channel_id: str, header: str) -> None:
        """Set the channel's header; Mattermost posts a system message for it.
        Refused (with its status, 403 without permission) when Mattermost refuses."""
        try:
            raw = await self._api("PUT", f"/api/v4/channels/{mm_id(channel_id, 'channel')}/patch",
                                  json={"header": header})
        except httpx.HTTPStatusError as exc:
            raise _refused(exc, "header change") from exc
        if isinstance(raw, Mapping) and raw.get("id"):
            self._channels[channel_id] = channel_of(raw)

    async def custom_emoji(self, name: str) -> bool:
        """Whether Mattermost has a custom emoji of that name (`GET
        /api/v4/emoji/name/<name>`, RT-6.6 step 7): a 403, a 404, a 5xx or a failure
        is False."""
        try:
            raw = await self._api("GET", f"/api/v4/emoji/name/{quote(name, safe='')}")
        except httpx.HTTPError:
            return False
        return isinstance(raw, Mapping) and raw.get("name") == name

    async def usernames(self, user_ids: set[str]) -> dict[str, str]:
        """{user_id: username}, cached; one request for all unknown ids."""
        missing = sorted(set(user_ids) - set(self._accounts))
        for i in missing:
            mm_id(i, "user")
        if missing:
            for u in await self._api("POST", "/api/v4/users/ids", json=missing):
                self._accounts[u["id"]] = _account_of(u)
        return {i: self._accounts[i].username for i in user_ids if i in self._accounts}

    async def username(self, user_id: str) -> str:
        """One account's username, uncached; raises when it cannot be read."""
        name: str = (await self._api("GET", f"/api/v4/users/{mm_id(user_id, 'user')}"))["username"]
        return name

    async def agents(self, user_ids: set[str]) -> set[str]:
        """The ids among ``user_ids`` of bus agents: bot accounts with the
        registrar's prefix, agent-* by default (RT-6.16, arc42 §7.1). A person
        may name their account agent-x; it stays a person."""
        names = await self.usernames(user_ids)
        prefix = session_file.agent_prefix()
        found = {i for i, n in names.items() if self._accounts[i].bot and not self._accounts[i].deleted
                 and n.startswith(prefix)}
        # RT-6.16 step 10: a bot of another name (a bridge's) the registrar attests
        # counts too; the attestation is read for no one else, and only with its
        # keys pinned.
        if attest.pinned():
            for i, n in names.items():
                if i not in found and self._accounts[i].bot and not self._accounts[i].deleted \
                        and await self._attested_bot(i, n):
                    found.add(i)
        return found

    async def _attested_bot(self, user_id: str, username: str) -> bool:
        """Whether the registrar's attestation of this bot holds (RT-6.24) and
        rests on an enrollment: a claim the caller only made with the shared
        secret (via secret) makes no agent (RT-6.16 step 10)."""
        token = await self.agent_attestation(user_id)  # never raises: None when unreadable
        claim, _ = attest.verify(token, attest.pinned(), bot_id=user_id, username=username)
        return claim is not None and claim.via == attest.ENROLLMENT

    async def bots_named(self, usernames: set[str]) -> dict[str, ChannelUser]:
        """The bot accounts among these usernames, by lower-case username,
        with their custom status (RT-6.21); people, unknown, deleted and
        invalid names are left out. One request for the names not read in the
        last PEER_TTL_SEC, none for the rest."""
        now = time.monotonic()
        names = {n.lower() for n in usernames if _NAME.fullmatch(n) and ".." not in n}
        missing = sorted(n for n in names
                         if n not in self._named or now - self._named[n][0] >= PEER_TTL_SEC)
        if missing:
            found = await self._api("POST", "/api/v4/users/usernames", json=missing) or []
            for n in missing:
                self._named[n] = (now, None)
            for u in found:
                if isinstance(u, Mapping) and (acc := _account_of(u)).bot and not acc.deleted:
                    self._named[acc.username.lower()] = (now, channel_user_of(u))
        return {n: user for n in names if (user := self._named.get(n, (0.0, None))[1]) is not None}

    async def direct_channel_with_bot(self, username: str) -> str:
        """The DM channel id between this bot and another bot. Refuses people
        (they are asked with ask_human) and unknown names."""
        name = mm_name(username.strip().lstrip("@").lower(), "user")
        found = await self._api("POST", "/api/v4/users/usernames", json=[name]) or []
        if not found:
            raise ValueError(f"no user {name}")
        if not found[0].get("is_bot", False):
            raise ValueError(f"{name} is a person: ask people with ask_human")
        return await self.direct_channel_with(found[0]["id"])

    def dm_partner(self, channel: Channel, me: str) -> str:
        return dm_partner(channel, me)

    async def direct_channel_with(self, user_id: str) -> str:
        """The DM channel id between this bot and a user id; no checks."""
        me = await self.get_me()
        ch = await self._api("POST", "/api/v4/channels/direct",
                             json=[mm_id(me.id, "user"), mm_id(user_id, "user")])
        cid: str = ch["id"]
        return cid

    async def human_id(self, username: str) -> str | None:
        """A person's user id by username; None for a bot, an unknown or an
        invalid name."""
        try:
            name = mm_name(username.strip().lstrip("@").lower(), "user")
        except InvalidId:
            return None
        found = await self._api("POST", "/api/v4/users/usernames", json=[name]) or []
        user = found[0] if found else None
        if isinstance(user, Mapping) and not user.get("is_bot", False) and user.get("id"):
            return str(user["id"])
        return None

    async def humans_among(self, names: set[str]) -> set[str]:
        """The usernames among ``names`` that belong to people, not bots; cached.
        Unknown names count as no one."""
        missing = sorted({n.lower() for n in names} - set(self._is_human))
        if missing:
            found = await self._api("POST", "/api/v4/users/usernames", json=missing) or []
            for n in missing:
                self._is_human[n] = False
            for u in found:
                self._is_human[(u.get("username") or "").lower()] = not u.get("is_bot", False)
        return {n for n in names if self._is_human.get(n.lower())}

    async def member_channels(self) -> list[UnreadChannel]:
        """This bot's channels in its team, DMs and groups included, each with
        when its newest post came and Mattermost's counters. What is pending
        there is the read watermark's to say (unread.py, RT-6.2): the counters
        only tell about a channel whose time Mattermost does not report.

        A DM counts unread messages (total minus `member.msg_count`, the
        counter's own watermark, no count itself); elsewhere mentions.
        """
        tid = await self.get_team_id()
        members = await self._api(
            "GET", f"/api/v4/users/me/teams/{mm_id(tid, 'team')}/channels/members"
        )
        channels = await self._api("GET", "/api/v4/users/me/channels")
        by_id = {c["id"]: c for c in (channels or [])}
        out: list[UnreadChannel] = []
        for member in members or []:
            cid = member.get("channel_id")
            if not cid:
                continue
            channel = by_id.get(cid) or {}
            ctype = channel.get("type") or "O"
            unread = (channel.get("total_msg_count") or 0) - (member.get("msg_count") or 0)
            pending = unread if ctype in ("D", "G") else member.get("mention_count") or 0
            out.append(UnreadChannel(
                channel_id=cid, channel_type=ctype,
                last_post_at=int(channel.get("last_post_at") or 0),
                pending=max(pending, 0), unread=max(unread, 0),
                name=channel.get("name") or ""))
        return out

    async def view_channel(self, channel_id: str) -> None:
        """Mark a channel read in Mattermost, for its UI: best-effort cleanup.
        The bus counts what waits by its own watermark (watermark.py, RT-6.2)."""
        await self._api(
            "POST",
            "/api/v4/channels/members/me/view",
            json={"channel_id": mm_id(channel_id, "channel")},
        )

    async def post(
        self,
        message: str,
        *,
        channel_id: str | None = None,
        root_id: str | None = None,
        props: dict[str, Any] | None = None,
        file_ids: Sequence[str] = (),
    ) -> Post:
        """Post; Refused when Mattermost will not take it (a root it does not
        find, no permission, no home channel): the MCP SDK would hide the
        error's text. The home channel is looked up here, so its typed
        NotFound or NotAllowed becomes the same Refused a 404 or 403 was.
        file_ids: files uploaded to the post's channel (RT-6.33)."""
        try:
            return await self._post(message, channel_id=channel_id, root_id=root_id, props=props,
                                    file_ids=file_ids)
        except httpx.HTTPStatusError as exc:
            raise _refused(exc) from exc
        except (NotAllowed, NotFound) as exc:
            # The cause is Mattermost's own error, so the text and the status
            # stay those of the status this used to surface.
            cause = exc.__cause__
            if isinstance(cause, httpx.HTTPStatusError):
                raise _refused(cause) from exc
            raise Refused(str(exc)) from exc

    async def upload_file(self, channel_id: str, name: str, data: bytes) -> FileInfo:
        """POST /api/v4/files (multipart) into the channel, as the bot (RT-6.33);
        Refused when Mattermost will not take it (over its MaxFileSize, file
        attachments off, no permission)."""
        try:
            resp = await self._http().post(
                self._chat("/api/v4/files"), headers=self._auth_headers(),
                data={"channel_id": mm_id(channel_id, "channel")},
                files={"files": (name, data, "application/octet-stream")}, timeout=120.0)
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise _refused(exc, "file") from exc
        infos = resp.json().get("file_infos") or []
        if not infos or not isinstance(infos[0], Mapping) or not infos[0].get("id"):
            raise Refused("Mattermost answered the upload without a file id")
        return file_of(infos[0])

    async def _post(self, message: str, *, channel_id: str | None, root_id: str | None,
                    props: dict[str, Any] | None, file_ids: Sequence[str] = ()) -> Post:
        if root_id:
            # A reply belongs where its root is: a DM, or another channel. A
            # reply's id names its thread: Mattermost refuses it as root_id.
            in_channel, of_root = await self._root(root_id)
            root_id = mm_id(of_root or root_id, "post")
            channel_id = channel_id or in_channel or None
        cid = mm_id(channel_id or await self.get_channel_id(), "channel")
        # RT-6.15: post ids as permalinks labelled `Post` (step 2), an ask's by
        # its headline: an own ask's from asks-<uid>.env without a request,
        # another's read from its post (_ask_headlines); odd links written out.
        # The same for an attachment's text (an ask's card), so no caller forgets it.
        base = self.permalink_base
        wanted = links.asks_in(message, post_url=base)
        if props:
            def collect(text: str) -> str:
                wanted.extend(links.asks_in(text, post_url=base))
                return text
            attachment_texts(props, collect)
        own = asks.titles(self.bot_id) if wanted and self.bot_id else {}
        heads = await self._ask_headlines([p for p in dict.fromkeys(wanted) if p not in own])

        def ask_title(pid: str) -> str:
            return own.get(pid) or heads.get(pid, "")
        message = links.send(message, post_url=base, ask_title=ask_title)
        body: dict[str, Any] = {"channel_id": cid, "message": message}
        if root_id:
            body["root_id"] = root_id
        if file_ids:
            body["file_ids"] = [mm_id(f, "file") for f in file_ids]
        if props:
            body["props"] = attachment_texts(
                props, lambda s: links.send(s, post_url=base, ask_title=ask_title))
        return post_of(read_links(await self._api("POST", "/api/v4/posts", json=body),
                                  self.permalink_base))

    async def _ask_headlines(self, ids: list[str]) -> dict[str, str]:
        """Other agents' asks by their headline (RT-6.15 step 2), at most
        ASK_READS reads per call. A definite answer is remembered, so that
        post is read once per process; an error that may pass is read again
        in a later post. Fail open: an id missing here reads `Input`."""
        out: dict[str, str] = {}
        reads = 0
        for pid in ids:
            hit = self._ask_heads.get(pid)
            if hit is None and reads < ASK_READS:
                reads += 1
                hit = await self._ask_headline(pid)
                if hit is not None:
                    if len(self._ask_heads) >= ASK_HEADS:
                        del self._ask_heads[next(iter(self._ask_heads))]
                    self._ask_heads[pid] = hit
            if hit is not None:
                out[pid] = hit
        return out

    async def _ask_headline(self, pid: str) -> str | None:
        """The ask's headline; '' for a post that is no ask, gone or not
        visible (403/404); None for an error that may pass (5xx, timeout, no
        connection, bad JSON). Never raises: a label never fails the post."""
        try:
            data = await self._api("GET", f"/api/v4/posts/{pid}")
            return ask_headline(read_links(data, self.permalink_base)) \
                if isinstance(data, dict) else None
        except httpx.HTTPStatusError as exc:
            return "" if exc.response.status_code in (403, 404) else None
        except Exception:  # noqa: BLE001 — may pass: read again next post
            return None

    async def _root(self, post_id: str) -> tuple[str, str]:
        """A post's channel and thread root ('' for a root), cached."""
        pid = mm_id(post_id, "post")
        hit = self._roots.get(pid)
        if hit is None:
            data = await self._api("GET", f"/api/v4/posts/{pid}")
            hit = (str(data.get("channel_id") or ""), str(data.get("root_id") or ""))
            if len(self._roots) >= 2000:
                self._roots.clear()
            self._roots[pid] = hit
        return hit

    async def post_channel_id(self, post_id: str) -> str:
        return (await self._root(post_id))[0]

    def post_sync(self, message: str, *, channel_id: str, root_id: str = "",
                  props: dict[str, Any] | None = None, timeout: float = 5.0) -> Post:
        """Post without an event loop, for the exit handler: one bounded request,
        raises when it fails. The raw post: no permalinks, not remembered."""
        body: dict[str, Any] = {"channel_id": channel_id, "message": message}
        if root_id:
            body["root_id"] = root_id
        if props:
            body["props"] = props
        with httpx.Client(timeout=timeout) as http:
            resp = http.post(self._chat("/api/v4/posts"), json=body,
                             headers=self._auth_headers())
            resp.raise_for_status()
            return post_of(resp.json())

    def post_by_name_sync(self, channel_name: str, message: str, *, join: str = "") -> bool:
        """Post to the team's channel `channel_name` without an event loop, for
        the exit handler, joining it as user `join` first: joining twice is
        harmless, a non-member cannot post. False when there is no such
        channel; raises when a request fails."""
        headers = self._auth_headers()
        api = self._chat("/api/v4")
        with httpx.Client(timeout=5.0) as http:
            team = http.get(f"{api}/teams/name/{mm_name(self.team_name, 'team')}", headers=headers)
            team.raise_for_status()
            tid = mm_id(team.json()["id"], "team")
            ch = http.get(f"{api}/teams/{tid}/channels/name/{mm_name(channel_name, 'channel')}",
                          headers=headers)
            if ch.status_code == 404:
                return False
            ch.raise_for_status()
            cid = mm_id(ch.json()["id"], "channel")
            if join:
                http.post(f"{api}/channels/{cid}/members", headers=headers,
                          json={"user_id": mm_id(join, "user")})
            resp = http.post(f"{api}/posts", headers=headers,
                             json={"channel_id": cid, "message": message})
            resp.raise_for_status()
        return True

    # --- presence: status, custom status, a channel's accounts (lease.py, RT-6.6)

    async def channel_users(self, channel_id: str) -> list[ChannelUser]:
        """The accounts in a channel, at most 200, in Mattermost's order."""
        rows = await self._api("GET", "/api/v4/users",
                               params={"in_channel": mm_id(channel_id, "channel"),
                                       "per_page": 200}) or []
        return [channel_user_of(u) for u in rows if isinstance(u, Mapping)]

    async def is_member(self, channel_id: str, user_id: str) -> bool:
        """Whether the account is a member of the channel (RT-6.21): its
        channel member, none on a 404. Kept PEER_TTL_SEC."""
        key, now = (channel_id, user_id), time.monotonic()
        hit = self._membership.get(key)
        if hit and now - hit[0] < PEER_TTL_SEC:
            return hit[1]
        try:
            await self._api("GET", f"/api/v4/channels/{mm_id(channel_id, 'channel')}"
                                   f"/members/{mm_id(user_id, 'user')}")
            member = True
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            member = False
        self._membership[key] = (now, member)
        return member

    async def presences(self, user_ids: list[str]) -> dict[str, str]:
        """{user_id: online | away | dnd | offline}, in one request."""
        rows = await self._api("POST", "/api/v4/users/status/ids",
                               json=[mm_id(i, "user") for i in user_ids]) or []
        return {str(r["user_id"]): str(r.get("status") or "") for r in rows
                if isinstance(r, dict) and r.get("user_id")}

    async def set_presence(self, user_id: str, status: str) -> None:
        await self._api("PUT", f"/api/v4/users/{mm_id(user_id, 'user')}/status",
                        json={"user_id": user_id, "status": status})

    async def set_custom_status(self, emoji: str, text: str, expires_at: str) -> None:
        """The bot's own custom status, until an RFC 3339 time."""
        await self._api("PUT", "/api/v4/users/me/status/custom", json={
            "emoji": emoji, "text": text, "duration": "date_and_time", "expires_at": expires_at})

    async def clear_custom_status(self) -> None:
        await self._api("DELETE", "/api/v4/users/me/status/custom")

    async def add_reaction(self, post_id: str, emoji: str) -> None:
        me = await self.get_me()
        await self._api("POST", "/api/v4/reactions", json={
            "user_id": me.id, "post_id": mm_id(post_id, "post"), "emoji_name": emoji})

    async def reactions(self, post_id: str) -> list[Reaction]:
        rows = await self._api("GET", f"/api/v4/posts/{mm_id(post_id, 'post')}/reactions") or []
        return [reaction_of(r) for r in rows if isinstance(r, Mapping)]

    async def file_info(self, file_id: str) -> FileInfo:
        """What Mattermost keeps about a file (RT-6.23); Refused for one the bot
        may not read (403, 404): Mattermost decides."""
        try:
            return file_of(await self._api("GET", f"/api/v4/files/{mm_id(file_id, 'file')}/info") or {})
        except httpx.HTTPStatusError as exc:
            raise _refused(exc, "file") from exc

    async def file_bytes(self, file_id: str, *, preview: bool = False, limit: int) -> bytes:
        """A file's content, or its preview (a JPEG Mattermost makes of an
        image), read through the bot's token on this server, never written
        anywhere (RT-6.23). At most limit + 1 bytes: more says it is longer."""
        path = f"/api/v4/files/{mm_id(file_id, 'file')}" + ("/preview" if preview else "")
        async with self._http().stream("GET", self._chat(path),
                                       headers=self._auth_headers()) as resp:
            if resp.is_error:
                await resp.aread()  # its message says why
                try:
                    resp.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    raise _refused(exc, "file") from exc
            out = bytearray()
            async for chunk in resp.aiter_bytes():
                out += chunk
                if len(out) > limit:
                    break
        return bytes(out[:limit + 1])

    async def thread(self, post_id: str) -> Thread:
        """Return post + ordered replies for a thread root (or any post id)."""
        data = await self._api("GET", f"/api/v4/posts/{mm_id(post_id, 'post')}/thread")
        posts = data.get("posts") or {}
        order = data.get("order") or sorted(
            posts.keys(), key=lambda pid: posts[pid].get("create_at", 0)
        )
        return Thread(
            root_id=str(data.get("root_id") or post_id),
            order=tuple(order),
            posts=tuple(post_of(read_links(posts[pid], self.permalink_base))
                        for pid in order if pid in posts),
        )

    async def work_channel_id(self) -> str:
        """The work channel's id, resolved in the shell CLI's order
        (cb_work_channel_id): CB_MM_PROJECT_CHANNEL_ID, the project channel's name,
        CB_MM_CHANNEL_ID, the default channel's name. One home (ADR-002, #258):
        CB_MM_PROJECT_CHANNEL_ID counts only while it is the project channel's
        (no name configured, or the id's channel has that name); an id of
        another channel, or of one the chat refuses (gone, not allowed), is
        passed over for the name, logged once. A read that fails otherwise
        keeps the id, as the shell CLI does (fail-open)."""
        pid = env("CB_MM_PROJECT_CHANNEL_ID")
        if pid and (not self.project_channel_name or await self._is_home(pid)):
            return pid
        if pid:
            return await self.get_channel_id()
        if not self.project_channel_name and env("CB_MM_CHANNEL_ID"):
            return env("CB_MM_CHANNEL_ID")
        return await self.get_channel_id()

    async def _is_home(self, channel_id: str) -> bool:
        """Whether channel_id is the project channel's by its name (#258). A
        definite answer is kept for the process: no read per call."""
        if channel_id in self._not_home:
            return False
        try:
            name = (await self.get_channel(channel_id)).name
        except (NotFound, NotAllowed) as exc:
            why = f"is refused: {exc}"
        except Exception as exc:  # noqa: BLE001 — fail-open, as the shell CLI: the id stays
            log.info("CB_MM_PROJECT_CHANNEL_ID %s not read now, kept: %s", channel_id, exc)
            return True
        else:
            if name.lower() == self.project_channel_name.lstrip("~").lower():
                return True
            why = f"is ~{name}"
        self._not_home.add(channel_id)
        log.warning("CB_MM_PROJECT_CHANNEL_ID %s %s, not ~%s: the home is resolved by its name",
                    channel_id, why, self.project_channel_name)
        return False

    async def lobby_channel_id(self) -> str:
        """CB_MM_CHANNEL's id (ADR-002: the lobby), by the id the host passed or by name."""
        if _ID.fullmatch(env("CB_MM_CHANNEL_ID")):
            return env("CB_MM_CHANNEL_ID")
        return await self.get_channel_id(self.channel_name)

    def forget_guests(self) -> None:
        """The bot's channel memberships changed (RT-6.22): read them again."""
        self._guests = None

    async def guest_channel_ids(self) -> set[str]:
        """The bot's guest channels (ADR-002, RT-6.22): every team channel it
        is a member of (open or private) other than its home, the lobby
        (CB_MM_CHANNEL, lobby_ids), and other than the
        team's default channels (TEAM_DEFAULT_CHANNELS) unless CB_MM_PROJECT_CHANNEL
        names them. The CB_MM_PROJECT_CHANNEL entries 2..n are among them once joined. Kept GUEST_TTL_SEC and
        forgotten on a membership event (forget_guests); raises when the
        memberships cannot be read."""
        now = time.monotonic()
        if self._guests is not None and now - self._guests[0] < GUEST_TTL_SEC:
            return set(self._guests[1])
        named = set(self.guest_channel_names)
        team = {c.channel_id for c in await self.member_channels()
                if c.channel_type in ("O", "P")
                and (c.name not in TEAM_DEFAULT_CHANNELS or c.name in named)}
        if team:
            team.discard(await self.work_channel_id())
            try:  # #542: no bot joins the stats channel any more, so it needs no exception here
                team.discard(await (self.lobby_lookup or self.lobby_channel_id)())
            except Exception as exc:  # noqa: BLE001 — not there: nothing to leave out
                log.debug("channel left out of the guests: %s", exc)
        self._guests = (now, frozenset(team))
        return set(team)

    async def join_channel(self, channel_name: str) -> str:
        cid = mm_id(await self.get_channel_id(channel_name), "channel")
        me = await self.get_me()
        try:
            await self._api("POST", f"/api/v4/channels/{cid}/members",
                            json={"user_id": mm_id(me.id, "user")})
        except httpx.HTTPStatusError as exc:  # a private channel it is in reads anyway
            log.info("join ~%s: HTTP %s", channel_name, exc.response.status_code)
        return cid

    async def channel_posts(self, channel_id: str, *, per_page: int | None = None,
                            since_ms: int | None = None) -> list[Post]:
        """A channel's posts with their text as Mattermost returns it (no
        link rewriting, with_links), newest first: the last `per_page`, or
        those created or edited since `since_ms`."""
        params: dict[str, Any] = {}
        if per_page is not None:
            params["per_page"] = per_page
        if since_ms is not None:
            params["since"] = since_ms
        data = await self._api("GET", f"/api/v4/channels/{mm_id(channel_id, 'channel')}/posts",
                               params=params) or {}
        posts = data.get("posts") or {}
        order = [i for i in data.get("order") or [] if i in posts]
        listed = set(order)
        rest = sorted((i for i in posts if i not in listed),
                      key=lambda i: posts[i].get("create_at", 0), reverse=True)
        return [post_of(posts[i]) for i in order + rest]

    async def pinned_posts(self, channel_id: str) -> list[Post]:
        """A channel's pinned posts, `GET /api/v4/channels/<id>/pinned`
        (RT-6.26 step 1): one read, newest first."""
        data = await self._api("GET", f"/api/v4/channels/{mm_id(channel_id, 'channel')}/pinned") or {}
        posts = data.get("posts") or {}
        return sorted((post_of(p) for p in posts.values() if isinstance(p, Mapping)),
                      key=lambda p: p.create_at, reverse=True)

    async def list_recent(
        self,
        *,
        channel_id: str | None = None,
        per_page: int = 20,
        since_ms: int | None = None,
    ) -> list[Post]:
        cid = channel_id or await self.get_channel_id()
        params: dict[str, Any] = {"per_page": per_page}
        if since_ms is not None:
            params["since"] = since_ms
        data = await self._api(
            "GET", f"/api/v4/channels/{mm_id(cid, 'channel')}/posts", params=params
        )
        posts = data.get("posts") or {}
        return sorted((post_of(read_links(p, self.permalink_base)) for p in posts.values()),
                      key=lambda p: p.create_at)

    async def copies_through(self, channel_id: str, since_ms: int) -> int:
        """No NATS home here, so no bridge's copies to pass (RT-6.36 step 4): 0."""
        return 0

    async def posts_after(self, since_ms: int, *, channel_id: str | None = None,
                          max_pages: int = 25) -> list[Post]:
        """A channel's posts created since `since_ms`, oldest first, as
        list_recent gives them. Pages back from the newest: with `since`,
        Mattermost answers at most 1000 posts in no set order, and in a busy
        channel the newest are the ones missing."""
        cid = mm_id(channel_id or await self.get_channel_id(), "channel")
        found: dict[str, dict[str, Any]] = {}
        for page in range(max_pages):
            data = await self._api("GET", f"/api/v4/channels/{cid}/posts",
                                   params={"page": page, "per_page": 200}) or {}
            posts = data.get("posts") or {}
            found |= {i: p for i, p in posts.items() if int(p.get("create_at") or 0) >= since_ms}
            # The page is `order`; `posts` may add older thread roots besides.
            page_posts = [posts[i] for i in data.get("order") or posts if i in posts]
            if len(page_posts) < 200 or any(
                    int(p.get("create_at") or 0) < since_ms for p in page_posts):
                break
        return sorted((post_of(read_links(p, self.permalink_base)) for p in found.values()),
                      key=lambda p: p.create_at)


if TYPE_CHECKING:
    def _implements_the_port(adapter: MattermostAdapter) -> ChatPort:
        """mypy checks that the adapter satisfies the port, structurally."""
        return adapter

    def _implements_registration(adapter: MattermostAdapter) -> RegistrationPort:
        """And the registration port, the same way."""
        return adapter
