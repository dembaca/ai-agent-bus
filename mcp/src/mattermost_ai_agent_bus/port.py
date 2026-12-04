"""The chat port: what the bus asks of its chat (arc42 §5.1).

The modules that only post, read and set status depend on ChatPort, not on
client.py. client.MattermostAdapter implements it for Mattermost and stays the
only module that talks HTTP. Registration (the registrar, bot and token) is no
chat operation and stays outside the port: registration.RegistrationPort names
it, the adapter does it, server.py drives it.

The members are the ones the port's modules and the entry points call,
nothing more. What comes back is a bus type (model.py), never Mattermost's
JSON: posts and threads, the bot account, a channel, a channel's accounts and
reactions.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from .model import Channel, ChannelUser, FileInfo, Me, Post, Reaction, Thread, UnreadChannel


@dataclass(frozen=True)
class AttestedCircle:
    """An agent's circle as the login service attested it (over NATS): the owner's and the
    trusted humans' anchors (stable ids, not names), and whether the list was cut."""

    owner_anchor: str
    trusted_anchors: frozenset[str]
    cut: bool
    owner_name: str = ""  # the owner's name now, to show; never compared
    trusted_names: frozenset[str] = frozenset()  # the trusted entries' names, to show; never compared


class BotSession(Protocol):
    """The bot this server registered, as the port's modules see it."""

    @property
    def user_id(self) -> str: ...


class ChatPort(Protocol):
    """Chat and carrier operations of the bus (arc42 §5.1)."""

    # --- who and where -------------------------------------------------------
    @property
    def token(self) -> str | None:
        """The bot's token; None while no bot is set up (nothing to post as)."""
        ...

    @property
    def session(self) -> BotSession | None:
        """The bot this server registered or took over; None when it was given one."""
        ...

    @property
    def work_channel_name(self) -> str: ...

    @property
    def channel_name(self) -> str:
        """CB_MM_CHANNEL's name: the lobby while a project channel is the home,
        else the home itself (ADR-002)."""
        ...

    @property
    def project_channel_name(self) -> str:
        """The project channel's name (CB_MM_PROJECT_CHANNEL's first entry); '' without one."""
        ...

    @property
    def permalink_base(self) -> str:
        """A post's permalink is this plus its id (RT-6.15)."""
        ...

    async def get_me(self) -> Me: ...

    async def account_created(self) -> int:
        """When the bot's account was created, epoch ms; 0 unknown."""
        ...

    async def work_channel_id(self) -> str:
        """The home's id (ADR-002): the project channel, else CB_MM_CHANNEL."""
        ...

    async def join_channel(self, channel_name: str) -> str:
        """The team's channel `channel_name`, joined as the bot (a non-member
        cannot read it; joining twice is harmless): its id. Never creates one:
        a missing channel raises model.NotFound, one the bot may not see
        model.NotAllowed; a refused join itself is logged and the id still
        returned."""
        ...

    async def get_channel(self, channel_id: str) -> Channel:
        """The channel by id; raises model.NotFound for one that does not
        exist and model.NotAllowed for one the bot may not see, never a chat
        system's own HTTP status."""
        ...

    async def lobby_channel_id(self) -> str:
        """The lobby's id (ADR-002): CB_MM_CHANNEL's, by the id the host passed or by name."""
        ...

    def forget_guests(self) -> None:
        """The bot's channel memberships changed (RT-6.22): read them again."""
        ...

    @property
    def guest_join_failures(self) -> dict[str, str]:
        """The guest channels the session could not join, by name: why (RT-6.22)."""
        ...

    async def guest_channel_ids(self) -> set[str]:
        """The guest channels (RT-6.22): every channel the bot is a member of
        other than its home, the lobby and the stats channel; raises when the
        memberships cannot be read."""
        ...

    async def get_channel_id(self, channel_name: str | None = None,
                             team_name: str | None = None) -> str:
        """The id of the team's channel `channel_name` (default: the home),
        without joining it (RT-6.26 step 4); raises model.NotFound when the
        team has no such channel and model.NotAllowed when the bot may not
        see it, never a chat system's own HTTP status."""
        ...

    async def channel_header(self, channel_id: str) -> str:
        """The channel's header as it is now, never cached (RT-6.6 step 7)."""
        ...

    async def set_channel_header(self, channel_id: str, header: str) -> None: ...

    async def custom_emoji(self, name: str) -> bool:
        """Whether the chat has a custom emoji of that name (RT-6.6 step 7); False when it
        has none or refuses to say."""
        ...

    # --- people --------------------------------------------------------------
    async def usernames(self, user_ids: set[str]) -> dict[str, str]: ...

    async def username(self, user_id: str) -> str:
        """One account's username, uncached; raises when it cannot be read."""
        ...

    async def agents(self, user_ids: set[str]) -> set[str]: ...

    async def bots_named(self, usernames: set[str]) -> dict[str, ChannelUser]:
        """The bot accounts among these usernames, by lower-case username,
        with their custom status (RT-6.21); people, unknown and deleted
        accounts are left out."""
        ...

    async def trusted_humans(self) -> dict[str, str]: ...

    @property
    def trusted_source(self) -> str:
        """Where trusted_humans found them (RT-6.8), for bus_info; '' before it ran."""
        ...

    async def human_id(self, username: str) -> str | None:
        """A person's user id by username; None for a bot, an unknown or an
        invalid name."""
        ...

    async def humans_among(self, names: set[str]) -> set[str]:
        """The usernames among `names` that belong to people, not bots; unknown
        names count as no one."""
        ...

    def dm_partner(self, channel: Channel, me: str) -> str:
        """The other account of a DM channel, by user id; '' for any other
        channel or a DM with oneself (`me`)."""
        ...

    async def direct_channel_with(self, user_id: str) -> str:
        """The DM channel id between this bot and a user id; no checks."""
        ...

    async def direct_channel_with_bot(self, username: str) -> str:
        """The DM channel id between this bot and another bot. Raises
        ValueError for a person (asked with ask_human) or an unknown name,
        InvalidId for an invalid one."""
        ...

    async def bot_description(self, user_id: str) -> str | None:
        """A bot's profile description, read with the bot's own token, where
        the registrar writes `for @<owner> · trusts @…` (ADR-003); None when
        it cannot be read."""
        ...

    async def agent_owner(self, user_id: str, *, at: float | None = None) -> str | None:
        """Whose agent the bot is (ADR-003, WP3): the username of its native
        owner where the chat system keeps one and lets the bot read it, else
        `for @<owner>` from its description, lower case; '' when it has none
        (unbound, owned by the registrar's account, or the two disagree), None
        when neither can be read. owners.decide has the rule."""
        ...

    async def attested_circle(self, user_id: str, *, at: float | None = None) -> AttestedCircle | None:
        """The login service's attestation of a NATS sender's circle, by anchors, when it
        holds a fresh one that fits the sender's presence; None for every other agent
        (the Mattermost adapter always)."""
        ...

    async def agent_anchor(self, user_id: str) -> str | None:
        """A relayed bot's checked owner as the login service's anchor (#472, RT-6.47
        step 9): the anchor of the account record that binds the owner's Mattermost
        account, as the bridge stated it beside the checked owner ('' when none binds,
        an older bridge included). None for every other agent, and while owners are
        compared by names (plan B piece 4 off: the checked owner's username decides)."""
        ...

    async def bot_accounts(self, user_ids: set[str]) -> set[str]:
        """The ids among ``user_ids`` of bot accounts, bus agents or not; raises when the
        accounts cannot be read. People over NATS (RT-6.42) are none."""
        ...

    async def unapproved(self, posts: Sequence[Post]) -> set[tuple[str, ...]]:
        """Of these posts and their reactions, those that came over NATS from a person
        without a fresh approver record (RT-6.42 step 9), as `("post", id)` and
        `("reaction", post id, emoji, user id)`: a read marks them not_approver as the
        event did. Empty where nothing comes over NATS (the Mattermost adapter always)."""
        ...

    async def may_approve(self, user_id: str) -> bool | None:
        """Whether a trusted human's event may approve an ask (RT-6.42 step 9): for a person
        over NATS, a fresh record of the login service that says `approver`; None where the
        chat's trust alone decides (the Mattermost adapter always)."""
        ...

    async def own_anchors(self) -> frozenset[str] | None:
        """The anchors of this session's own trusted humans as the login service resolved
        them (its own fresh attestation); None where there are none (the Mattermost
        adapter always)."""
        ...

    async def trust_closed(self) -> bool:
        """Whether trust is closed now (RT-6.41 step 6): this session takes its trusted
        humans from the login service alone (plan B piece 4) and holds no fresh own
        attestation. Then the gate and the owner split are on and nobody is a peer,
        whatever the host configured (gate.active, owners.names_in_doubt); False where
        the chat's trust decides (the Mattermost adapter always)."""
        ...

    async def agent_attestation(self, user_id: str) -> str | None:
        """The registrar's signed owner claim for a bot (RT-6.24 step 5), read
        from the registrar when its keys are pinned and cached; '' when it has
        none, None when it cannot be read. owners.attested checks it."""
        ...

    async def attestation_record(self, bot_id: str) -> str | None:
        """The registrar's signed attestation of a bot, unverified: the compact
        JWS, None when the registrar has none (its 404 `no attestation`). Raises
        on any other failure, a 404 without that answer too (a registrar without
        the endpoint), like mandate_record."""
        ...

    # --- channel membership, status and presence -----------------------------
    async def member_channels(self) -> list[UnreadChannel]: ...

    async def view_channel(self, channel_id: str) -> None:
        """Mark a channel read for the chat's own UI: best-effort cleanup; the
        bus counts what waits by its own watermark (RT-6.2)."""
        ...

    async def channel_users(self, channel_id: str) -> list[ChannelUser]: ...

    async def is_member(self, channel_id: str, user_id: str) -> bool:
        """Whether the account is a member of the channel (RT-6.21)."""
        ...

    async def presences(self, user_ids: list[str]) -> dict[str, str]: ...

    async def set_presence(self, user_id: str, status: str) -> None: ...

    async def set_custom_status(self, emoji: str, text: str, expires_at: str) -> None: ...

    async def clear_custom_status(self) -> None: ...

    async def ask_mode_record(self, channel_id: str) -> str | None:
        """The registrar's signed ask-mode record of a home (RT-6.25 step 8),
        unverified (attest.verify_mode checks it): the compact JWS, None when
        no mode is set there. Raises on any other failure. The one registrar
        read on the port: it is about a chat channel, and the tests fake it."""
        ...

    async def debug_record(self, channel_id: str) -> str | None:
        """The registrar's signed debug record of a home (RT-6.31 step 2),
        unverified (attest.verify_debug checks it): the compact JWS, None when
        debug is off there (exactly the registrar's 404 `no debug set`). Raises
        on any other failure; any other 404 raises NoDebugEndpoint."""
        ...

    async def mandate_record(self, channel_id: str) -> str | None:
        """The registrar's signed mandate record of a home (RT-6.26 step 8),
        unverified (attest.verify_mandate checks it): the compact JWS, None when
        no mandate is set there (the registrar's 404 `no mandate set`, also after
        `/agent-mandate off`). Raises on any other failure, a 404 without that
        answer too (a registrar without the endpoint), like ask_mode_record."""
        ...

    async def crown_record(self, channel_id: str) -> str | None:
        """The bridge's signed crown record of a bridged home (RT-6.26 step 10,
        RT-6.38), unverified (attest.verify_crown checks it): the compact JWS, None
        on a 404. Read only with CB_RECORDS_URL set, never from the registrar or the
        chat; raises on any other failure, an unset or refused setting too."""
        ...

    # --- posting and replying ------------------------------------------------
    async def post(self, message: str, *, channel_id: str | None = None,
                   root_id: str | None = None, props: dict[str, Any] | None = None,
                   file_ids: Sequence[str] = ()) -> Post:
        """Post, or reply with root_id; file_ids: files uploaded to its channel
        (upload_file, RT-6.33)."""
        ...

    async def upload_file(self, channel_id: str, name: str, data: bytes) -> FileInfo:
        """Upload a file to a channel as the bot, for a post there (RT-6.33):
        what the chat keeps about it. Raises when the chat refuses it (too
        large, no permission)."""
        ...

    def post_sync(self, message: str, *, channel_id: str, root_id: str = "",
                  props: dict[str, Any] | None = None, timeout: float = 5.0) -> Post:
        """Post without an event loop, for the exit handler."""
        ...

    def post_by_name_sync(self, channel_name: str, message: str, *, join: str = "") -> bool: ...

    # --- reading -------------------------------------------------------------
    async def thread(self, post_id: str) -> Thread: ...

    async def post_channel_id(self, post_id: str) -> str:
        """The channel a post is in."""
        ...

    async def channel_posts(self, channel_id: str, *, per_page: int | None = None,
                            since_ms: int | None = None) -> list[Post]: ...

    async def list_recent(self, *, channel_id: str | None = None, per_page: int = 20,
                          since_ms: int | None = None) -> list[Post]:
        """A channel's newest posts (default: the home), oldest first, their
        links read (RT-6.15): what the list_recent tool shows. channel_posts
        gives them newest first, their links as the chat stores them."""
        ...

    async def posts_after(self, since_ms: int, *, channel_id: str | None = None,
                          max_pages: int = 25) -> list[Post]: ...

    async def copies_through(self, channel_id: str, since_ms: int) -> int:
        """How far the read watermark of a NATS home's chat lane may pass the bridge's
        copies, which the reads drop (RT-6.36 step 4): a time in ms, 0 for nothing. A chat
        without a NATS home has none: 0."""
        ...

    def with_links(self, post: Post) -> Post:
        """A post read with channel_posts or posts_after, its links read as
        the bus reads them (RT-6.15): the bus's permalinks as bare ids, odd
        links written out."""
        ...

    async def reactions(self, post_id: str) -> list[Reaction]: ...

    async def add_reaction(self, post_id: str, emoji: str) -> None:
        """Put the bot's reaction (a shortcode) on a post (RT-6.12 step 7)."""
        ...

    async def pinned_posts(self, channel_id: str) -> list[Post]:
        """A channel's pinned posts, newest first (RT-6.26 step 1); raises
        when they cannot be read."""
        ...

    async def file_info(self, file_id: str) -> FileInfo:
        """A file attached to a post (RT-6.23); raises where the bot may not read it."""
        ...

    async def file_bytes(self, file_id: str, *, preview: bool = False, limit: int) -> bytes:
        """A file's content, or with preview its image preview: at most
        limit + 1 bytes (more than limit: it is longer)."""
        ...
