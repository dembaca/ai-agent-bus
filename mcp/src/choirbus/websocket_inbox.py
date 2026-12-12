"""WebSocket inbox: classify posts and wait for relevant events.

The live events come from an events.EventSource (Mattermost's WebSocket,
mattermost_ws.py, unless the inbox is handed another); the inbox reads no
wire format and talks to the chat through the port.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Awaitable, Callable, Collection
from dataclasses import InitVar, dataclass, field
from types import MappingProxyType
from typing import Any

from . import (a2a, askroute, asks, compose, departed, gate, identity, lease, mandate, ownpost, receipt,
               stats, unread, watermark)
from .compose import BusClient
from .events import ChatEvent, EventSource, MembershipEvent, PostEvent, ReactionEvent
from .homes import guest_ids, lobby_ids, watched_channel_ids
from .model import Channel, Post, Reaction, UnreadChannel

log = logging.getLogger(__name__)


# Events the server raises itself, with no post behind them: a stall (RT-6.19),
# a question passed on to the human (RT-6.25 step 6), a queued ask posted (RT-6.11), the
# crown moved to or from this agent by its server's own view (ADR-007 amendment 2 point 2,
# crownmove.py; never a post's: a crown_moved post is QUIET).
OWN_EVENTS = ("stall", askroute.KIND, askroute.POSTED, a2a.CROWN_MOVED)
# Of these, the ones that only inform (RT-6.14 step 8): a stall wakes the 👑, they do not.
FYI_EVENTS = (askroute.KIND, askroute.POSTED)


@dataclass
class ClassifiedEvent:
    kind: str  # mention | dm | watched_channel | reaction (to an open ask) | OWN_EVENTS
    post: Post
    channel: Channel | None = None
    # A reaction's emoji and ask (RT-6.11); None for a post.
    raw: dict[str, Any] | None = None
    # D, G, O or P as the live event named it (PostEvent.channel_type); None
    # when it named none or the post came from the backfill.
    channel_type: str | None = None
    # RT-6.16: why the post wakes nobody here; "" when it is not gated.
    gated: str = ""
    # RT-6.21: the departed agents it mentions, for the agent that answers.
    departed: str = ""
    # RT-6.21: the live agents it mentions that are not in its channel,
    # `<agent> (~<home>)`, for the agent that answers; its task (RT-6.5).
    not_here: str = ""
    # RT-6.22: the post is in a guest channel (not the home, not the lobby).
    guest: bool = False
    # RT-6.22 step 3: the post is in the lobby (CB_MM_CHANNEL), which is not the home.
    lobby: bool = False
    # RT-6.12 step 3: a post_edited that made the post name this bot. Its post
    # is behind the read watermark: it neither holds the mark nor waits by it;
    # the hooks' count adds it (edits()).
    edited: bool = False
    # RT-6.42 step 12: a person's post or reaction read back through the bridge's history
    # after an outage, late: the agent reads its thread before acting on it.
    replayed: bool = False


# RT-6.12 step 3: an edited post (PostEvent.edited) wakes the bot only when
# the edit made it a mention or DM to it, once per post, and only within a
# day of the post.
ADDRESSED = ("mention", "dm")

# An older ask's question, `🙋 @<human> — **<need>**`, as client.ask_title
# reads it from a post without props (RT-6.11 step 1).
_BOLD = re.compile(r"\*\*(.+?)\*\*", re.S)


def _made_up(raw: dict[str, Any], *, id: str, message: str, create_at: int, root_id: str = "",
             channel_id: str = "", user_id: str = "") -> Post:
    """A post the server makes up (a reaction to an ask, RT-6.11; an event of
    its own, RT-6.19), as client.post_of reads `raw`, which holds these
    values and no props: its kind, PR and branch come from its text."""
    kind = a2a.kind_of(raw)
    bold = _BOLD.search(message) if kind == a2a.ASK else None
    return Post(id=id, channel_id=channel_id, root_id=root_id, user_id=user_id,
                create_at=create_at, message=message, kind=kind, intent=a2a.intent_of(raw),
                to=a2a.ALL if a2a.to_all(raw) else "", pr=a2a.pr_of(raw),
                branch=a2a.branch_of(raw), crowned=a2a.crowned(raw),
                title=" ".join(bold[1].split()) if bold else "",
                props=MappingProxyType({}), raw=MappingProxyType(dict(raw)))


def classify_post(
    post: Post | None,
    *,
    bot_user_id: str,
    bot_username: str,
    channel_type: str | None = None,
    watched_channel_ids: set[str] | frozenset[str] | None = None,
    own_names: Collection[str] = (),
) -> str | None:
    """Return event kind if the post is relevant for this bot, else None.

    Relevance (first match wins):
      - mention: message contains <@bot_user_id>, @bot_username or @ one of
        own_names (identity.own_names: the session's NATS name and the
        bridge's bot of it, #402, RT-6.36 step 8)
      - dm: channel type is D
      - watched_channel: post.channel_id is in watched_channel_ids
    Own posts are ignored.
    """
    if not post:
        return None
    if post.user_id == bot_user_id:
        return None
    if unread.names_me(post.message, bot_user_id or "", bot_username or "", own_names):
        return "mention"
    ctype = (channel_type or "").upper()
    if ctype == "D":
        return "dm"
    watched = watched_channel_ids or set()
    cid = post.channel_id
    if cid and cid in watched:
        return "watched_channel"
    return None


def channel_type(event: ClassifiedEvent) -> str:
    """D, G, O or P, as the channel read or the live event named it; O for neither."""
    return (event.channel.type if event.channel else "") or event.channel_type or "O"


def _lane(post: Post) -> str:
    """The read watermark this post moves (watermark.lane): its channel's, or in a
    home over NATS, for a NATS post, the channel's NATS lane (RT-6.36)."""
    return watermark.lane(post.channel_id, post.id)


@dataclass
class WebSocketInbox:
    client: BusClient
    watched_channel_ids: set[str] = field(default_factory=set)
    # The guest channels among them (RT-6.22): only a mention or a reply in a
    # thread this agent took part in there is queued.
    guest_channel_ids: set[str] = field(default_factory=set)
    # The lobby among them while it is not the home (RT-6.22 step 3): only a
    # mention, a broadcast or a reply in a thread this agent posted in is queued.
    lobby_channel_ids: set[str] = field(default_factory=set)
    # The lists were read here (not handed in): they follow membership changes.
    _derived: bool = field(default=False, repr=False, init=False)
    # Events the channel pusher took and has not acknowledged (take / ack / nack):
    # still unhandled, so they count as waiting for the watermark and the counters.
    _out: list[ClassifiedEvent] = field(default_factory=list, repr=False, init=False)
    # Per channel, the posts handled while an older one there still waited (post
    # id -> create_at): the read watermark passes them once that one is handled.
    _behind: dict[str, dict[str, int]] = field(default_factory=dict, repr=False, init=False)
    # Per channel, the posts of the backfill's snapshot it has not queued or
    # passed yet (post id -> create_at): they hold the read watermark as a
    # queued post does. None while a backfill has not read its snapshot yet:
    # then no mark moves, for the snapshot is read from it.
    _unqueued: dict[str, dict[str, int]] | None = field(default_factory=dict, repr=False,
                                                        init=False)
    # Whether the last backfill read its snapshot, and the channels it could not
    # read: a NATS lane is seeded only from a snapshot really read (#238).
    _snapshot_ok: bool = field(default=False, repr=False, init=False)
    _unread: set[str] = field(default_factory=set, repr=False, init=False)
    # Per channel, the posts handled while the source was down (post id ->
    # create_at): posts may have come meanwhile that nothing saw, so they join
    # _behind only once a backfill has read what came after the mark. Like
    # _behind, it grows only by what is handled, and only after a first connect.
    _down: dict[str, dict[str, int]] = field(default_factory=dict, repr=False, init=False)
    _queue: asyncio.Queue[ClassifiedEvent] = field(
        default_factory=asyncio.Queue, repr=False, init=False
    )
    _reader: asyncio.Task[None] | None = field(default=None, repr=False, init=False)
    # One connect at a time: wait_for_events, the channel push and the wake
    # long poll (ADR-009 phase 2) may all ask for the socket at once.
    _connecting: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, init=False)
    _channel_cache: dict[str, Channel] = field(
        default_factory=dict, repr=False, init=False
    )
    _bot_user_id: str = field(default="", repr=False, init=False)
    _bot_username: str = field(default="", repr=False, init=False)
    # Events still queued after the last wait_for_events returned max_events.
    pending: int = field(default=0, repr=False, init=False)
    # Post ids already queued. Backfill and the live stream overlap around the
    # moment the socket opens, so without this a message can be delivered twice.
    _seen_ids: set[str] = field(default_factory=set, repr=False, init=False)
    # Post ids queued as a mention or DM (RT-6.12 step 3): an edit of one wakes
    # nobody again, a typo fix included. In memory: a new server knows none,
    # so an edit wakes only for a post less than a day old (unread.DAY_MS).
    _addressed: set[str] = field(default_factory=set, repr=False, init=False)
    # The queue read of the wait_for_events call in progress. A runtime that
    # moved an earlier call to the background (Claude Code does after ~120 s)
    # leaves it pending; the newest call takes over, so a forgotten listener
    # cannot swallow events the agent is waiting for in the foreground.
    _getter: asyncio.Future[ClassifiedEvent] | None = field(
        default=None, repr=False, init=False
    )
    # Typing indicator (RT-6.5): after a mention or DM is delivered, show the bot
    # as typing in that thread until it answers, waits again, or typing_sec ends.
    # Mattermost drops the indicator after a few seconds, so it is re-sent.
    typing_sec: float = 60.0
    typing_interval: float = 4.0
    _typing: asyncio.Task[None] | None = field(default=None, repr=False, init=False)
    # The wake gate (RT-6.16) asks the server whether a reply is in a thread
    # this bot posted in, so pusher and gate share one cache; None: never.
    in_my_thread: Callable[[dict[str, Any], str], Awaitable[bool | None]] | None = None
    # Run at every (re)connect before the missed posts are judged: the server
    # renews the crown there (RT-6.6 step 6), so a sleep longer than the lease
    # does not leave them gated or held as if it had none; None: nothing.
    before_backfill: Callable[[], Awaitable[None]] | None = None
    # Called whenever an event is queued, gated or not: the hook API's long
    # poll checks again at once (hookapi.ring, ADR-009 phase 1); None: nothing.
    on_queue: Callable[[], None] | None = None
    _gate_tasks: set[asyncio.Task[None]] = field(default_factory=set, repr=False, init=False)
    # Where the live events come from (events.py); None: the chat's own,
    # compose.event_source(client), built at the first connect.
    source: InitVar[EventSource | None] = None
    _source: EventSource | None = field(default=None, init=False, repr=False)

    def __post_init__(self, source: EventSource | None) -> None:
        self._source = source

    def _events(self) -> EventSource:
        """The event source: the one handed in, else the chat's own, built
        once (compose.event_source)."""
        if self._source is None:
            self._source = compose.event_source(self.client)
        return self._source

    def _live(self) -> bool:
        """Whether the event source is connected; one not built yet is not."""
        return self._source is not None and self._source.connected

    async def ensure_identity(self) -> None:
        # The bot, without one the NATS name and the name it is mentioned by (piece 14c-2a).
        me = await identity.self_me(self.client)
        self._bot_user_id = me.id
        self._bot_username = me.username
        if not self.watched_channel_ids or self._derived:
            # The work, project and default channel (where the agent works and
            # stays addressable) and the guest channels: the same list the
            # hook API counts from. Read again at every connect.
            await self.refresh_channels()

    async def refresh_channels(self) -> None:
        """Read the watched and guest channels again (RT-6.2 step 1, RT-6.22):
        at connect, and when a WebSocket event says the bot joined or left a
        channel. Unreadable memberships leave the guests out, the rest stays."""
        self.client.forget_guests()
        self.guest_channel_ids = await guest_ids(self.client)
        self.lobby_channel_ids = await lobby_ids(self.client)
        self.watched_channel_ids = await watched_channel_ids(self.client)
        self._derived = True

    async def _on_membership(self, event: MembershipEvent) -> None:
        """A membership change naming this bot: someone added it to a
        channel (a guest channel now) or removed it (RT-6.22)."""
        me = self._bot_user_id
        if not self._derived or not me or me not in event.user_ids:
            return
        try:
            await self.refresh_channels()
        except Exception as exc:  # noqa: BLE001 — the old lists stay
            log.warning("channels not read again after %s: %s", event.name, exc)

    def _guest_drop(self, post: Post, kind: str) -> bool:
        """RT-6.22: a post in a guest channel that neither names this agent nor
        answers in a thread it took part in there (threads-<uid>.env, the list
        the count reads): no event, no digest. Its mark moves on."""
        if kind != "watched_channel" or post.channel_id not in self.guest_channel_ids:
            return False
        if post.root_id and post.root_id in ownpost.guest_threads(self._bot_user_id):
            return False
        self.handled(post)
        return True

    async def _lobby_drop(self, post: Post, kind: str) -> bool:
        """RT-6.22 step 3: a post in the lobby (CB_MM_CHANNEL, not the home) that
        neither names this agent, nor names everyone (@channel, @all, @here, or
        to all agents), nor answers in a thread it posted in: no event, no
        digest. Its mark moves on. Unsure about the thread: kept."""
        if kind != "watched_channel" or post.channel_id not in self.lobby_channel_ids:
            return False
        if post.to == a2a.ALL or unread.everyone(post.message):
            return False
        if post.root_id and (self.in_my_thread is None or await self.in_my_thread(
                {"post": {"root_id": post.root_id}}, self._bot_user_id) is not False):
            return False
        self.handled(post)
        return True

    async def _drop(self, post: Post, kind: str) -> bool:
        """Not for this agent where it is a guest or in the lobby (RT-6.22)."""
        return self._guest_drop(post, kind) or await self._lobby_drop(post, kind)

    async def _ask_mode(self, post: Post) -> bool:
        """RT-6.25 step 2: a trusted human's `ask-mode …` post in the home is
        the server's (kept, and acknowledged by the 👑's), for no agent's
        model: handled here. Anyone else's is a post like any other."""
        if not (await askroute.observe(self.client, post, self._bot_user_id)
                or await mandate.observe(self.client, post, self._bot_user_id)):
            return False
        if post.id:
            self._seen_ids.add(post.id)
        self.handled(post)
        return True

    @property
    def connected(self) -> bool:
        """Whether the event source is connected, so a post now reaches this inbox."""
        return self._live()

    async def _channel(self, channel_id: str) -> Channel:
        if channel_id not in self._channel_cache:
            self._channel_cache[channel_id] = await self.client.get_channel(channel_id)
        return self._channel_cache[channel_id]

    async def ensure_connected(self) -> None:
        """The event source, opened if it is not (one connect at a time)."""
        async with self._connecting:
            if not self._live():
                await self.connect()

    async def connect(self) -> None:
        await self.ensure_identity()
        try:
            await self._events().open()  # connected (and authenticated) as the bot
            await self._open()
        except BaseException:
            # Cancelled (a long poll's deadline) or failed half way: nothing is
            # left half open that reads as connected, the next call connects
            # afresh and its backfill runs whole (_seen_ids drops the doubles).
            if self._reader is not None:
                self._reader.cancel()
                self._reader = None
            try:
                await self._events().close()
            except Exception:  # noqa: BLE001 — already gone
                pass
            raise

    async def _open(self) -> None:
        """The source is open: the reader starts before the backfill, so a
        post arriving while the backfill reads is not missed (_seen_ids drops
        the doubles)."""
        self._unqueued = None   # no mark moves until the snapshot is read (_settle)
        self._snapshot_ok = False
        self._unread = set()
        await self._before_backfill()
        self._reader = asyncio.create_task(self._read_loop())
        await self._backfill()

    async def _before_backfill(self) -> None:
        """RT-6.6 step 6: the crown brought up to date before the backfill and
        the first live post are judged. Failing, they are judged as before."""
        if self.before_backfill is None:
            return
        try:
            await self.before_backfill()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — fail open: the crown as the coord file has it
            log.info("crown not renewed before the backfill: %s", exc)

    async def _backfill(self) -> None:
        """Queue anything that arrived before the socket existed.

        The WebSocket is connected lazily on the first wait_for_events and only
        streams from that moment, so a message sent earlier in the session was
        never seen by the reader — permanently invisible to the queue, while
        the pending count still reported it. That mismatch is what made the Stop
        hook block on a message nothing could deliver. Reads what unread.after
        finds past the read watermark, the same posts the count comes from.

        RT-6.2 step 1: the live reader runs meanwhile, and what it or a side
        path hands over moves no mark until the snapshot is read; then each
        snapshot post holds its channel's mark until it is queued or passed
        here, so a restart in between reads it again (#245). Hand-overs while
        the source was down move the mark here, once the snapshot is through;
        a backfill that cannot read keeps them for the next one (#244).
        """
        try:
            failed: set[str] = set()
            unhandled = await unread.after(self.client, failed)
            self._unread = failed
            self._snapshot_ok = True
        except Exception as exc:  # noqa: BLE001
            log.warning("could not look for missed messages: %s", exc)
            self._snapshot_through()
            return
        self._unqueued = {}
        for _, posts in unhandled:
            for p in posts:
                self._unqueued.setdefault(_lane(p), {})[p.id] = p.create_at
        # What came while the source was down is in the snapshot now: the
        # posts handled meanwhile may pass the mark as far as it is queued.
        for cid, handled in self._down.items():
            self._behind.setdefault(cid, {}).update(handled)
        self._down = {}
        # Every channel whose newest post is past the read watermark (RT-6.2),
        # read from the mark: never before the bot existed, at most a day back.
        for entry, posts in unhandled:
            for unlinked in posts:
                post = self.client.with_links(unlinked)
                await self._backfill_one(post, entry.channel_type)
                self._unqueue(post)
        self._snapshot_through()
        # Reactions to open asks given while nothing was listening.
        for pid in asks.open_asks(self._bot_user_id):
            try:
                found = await self.client.reactions(pid)
            except Exception as exc:  # noqa: BLE001
                log.warning("could not read reactions to ask %s: %s", pid, exc)
                continue
            for reaction in found:
                await self._queue_reaction(reaction, "")

    async def _backfill_one(self, post: Post, channel_type: str) -> None:
        """One post of the backfill's snapshot: classified, dropped (RT-6.22),
        or gated (RT-6.16) and queued, unless it was queued before."""
        kind = classify_post(
            post,
            bot_user_id=self._bot_user_id,
            bot_username=self._bot_username,
            channel_type=channel_type,
            watched_channel_ids=self.watched_channel_ids,
            own_names=identity.own_names(self.client),
        )
        if not kind or await self._drop(post, kind):
            return
        if post.id in self._seen_ids or await self._ask_mode(post):
            return
        self._seen_ids.add(post.id)
        if kind in ADDRESSED:
            self._addressed.add(post.id)
        event = ClassifiedEvent(kind=kind, post=post,
                                guest=post.channel_id in self.guest_channel_ids,
                                lobby=post.channel_id in self.lobby_channel_ids)
        await self._gate(event, channel_type)
        await self._departed(event)
        await self._put(event)

    def _seedable(self, lane: str) -> bool:
        """The lane's snapshot was really read: a backfill that raised, or that
        could not read its channel, knows nothing of older posts in the port's
        memory, so no seed may pass them (#238)."""
        return self._snapshot_ok and lane.removesuffix(watermark.NATS_LANE) not in self._unread

    def _snapshot_through(self) -> None:
        """The backfill's snapshot is queued or passed (or could not be read):
        the posts handled meanwhile move the marks as far as no older post
        waits (_settle); those handled while the source was down join them
        only after a snapshot was read (_down)."""
        self._unqueued = {}
        # A NATS lane without a mark whose posts were queued while the snapshot
        # was unread got no seed from _put: seed it now from the oldest post not
        # handed over, or a kill before anything follows loses it (#238).
        seeded: set[str] = set()
        for e in list(self._waiting()):
            if e.gated or e.edited or e.kind == "reaction" or not e.post.channel_id:
                continue
            lane = _lane(e.post)
            if (lane in seeded or not lane.endswith(watermark.NATS_LANE)
                    or not self._seedable(lane)):
                continue
            seeded.add(lane)
            try:
                if lane not in watermark.read(self._bot_user_id):
                    pid, at = self._oldest_unhanded(lane, e.post)
                    watermark.hold(self._bot_user_id, lane, at, pid)
            except Exception as exc:  # noqa: BLE001
                log.warning("read watermark not held: %s", exc)
        for cid in list(self._behind):
            self._settle(cid)

    def _unqueue(self, post: Post) -> None:
        """The backfill is past this snapshot post (queued, dropped, or queued
        before): it holds the mark no longer, the posts handled behind it may
        pass (_settle)."""
        key = _lane(post)
        snapshot = (self._unqueued or {}).get(key)
        if snapshot is not None and snapshot.pop(post.id, None) is not None:
            self._settle(key)

    def start_typing(self, channel_id: str, parent_id: str = "") -> None:
        """Show the bot as typing in channel_id (thread parent_id) for a while."""
        self.stop_typing()
        if self.typing_sec <= 0 or not channel_id or not self._live():
            return
        self._typing = asyncio.create_task(self._typing_loop(channel_id, parent_id))

    def stop_typing(self) -> None:
        if self._typing is not None and not self._typing.done():
            self._typing.cancel()
        self._typing = None

    async def _typing_loop(self, channel_id: str, parent_id: str) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.typing_sec
        # The webapp keys the indicator by channel + thread: the channel view
        # shows only parent "" and the thread view only its own root. Send both,
        # so the sender sees it wherever they are looking.
        parents = [parent_id, ""] if parent_id else [""]
        while loop.time() < deadline:
            if not self._live():
                return
            try:
                for parent in parents:
                    await self._events().typing(channel_id, parent)
            except Exception as exc:  # noqa: BLE001
                # Cosmetic: never let the indicator disturb delivery.
                log.debug("typing indicator stopped: %s", exc)
                return
            await asyncio.sleep(self.typing_interval)

    async def close(self) -> None:
        self.stop_typing()
        if self._reader:
            self._reader.cancel()
            try:
                await self._reader
            except asyncio.CancelledError:
                pass
            self._reader = None
        if self._source is not None:
            await self._source.close()

    async def _read_loop(self) -> None:
        stream = self._events().events()
        try:
            async for event in stream:
                await self._on_event(event)
        except asyncio.CancelledError:
            # close() or a connect cut short cancels us and owns the connection
            # from here on; the stream is closed all the same (finally).
            raise
        except Exception as exc:  # noqa: BLE001
            log.error("websocket reader stopped: %s", exc)
        finally:
            # Reached on a dropped connection, a clean server-side close, an
            # event that failed here, or a cancel. The stream ends, so the
            # source reads as not connected and the next wait_for_events
            # reconnects: otherwise nothing feeds the queue and every later
            # call times out silently — the agent goes deaf with no error
            # anywhere. Closed on a cancel too: a stream left open keeps its
            # own tasks reading (a merged NATS side, RT-6.36) beside the next
            # connection's. The handle goes first, and only while it is this
            # task's: a close that takes a while lets the next read connect
            # meanwhile, and that connection's reader stays.
            if self._reader is asyncio.current_task():
                self._reader = None
            with contextlib.suppress(Exception):
                await stream.aclose()

    async def _on_event(self, event: ChatEvent) -> None:
        if isinstance(event, ReactionEvent):
            await self._on_reaction(event)
        elif isinstance(event, MembershipEvent):
            await self._on_membership(event)
        else:
            await self._on_post(event)

    async def _on_post(self, event: PostEvent) -> None:
        """A post from the stream, new or edited (RT-6.12 step 3):
        classified, dropped (RT-6.22), gated (RT-6.16) and queued alike."""
        post, edited = event.post, event.edited
        if edited and not self._edit_may_wake(post):
            return
        channel_type = event.channel_type
        channel = None
        cid = post.channel_id
        if cid and not channel_type:
            try:
                channel = await self._channel(cid)
                channel_type = channel.type or None
            except Exception:  # noqa: BLE001
                channel = None
        kind = classify_post(
            post,
            bot_user_id=self._bot_user_id,
            bot_username=self._bot_username,
            channel_type=channel_type,
            watched_channel_ids=self.watched_channel_ids,
            own_names=identity.own_names(self.client),
        )
        if not kind or await self._drop(post, kind):
            return
        pid = post.id
        if not edited and await self._ask_mode(post):
            return
        if edited:
            # RT-6.12 step 3: an edit that leaves the post a channel post wakes
            # nobody; one queued as a channel post before may still wake.
            if kind not in ADDRESSED:
                return
        elif pid and pid in self._seen_ids:
            return
        if pid:
            self._seen_ids.add(pid)
            if kind in ADDRESSED:
                self._addressed.add(pid)
        queued = ClassifiedEvent(kind=kind, post=post, channel=channel,
                                 channel_type=event.channel_type, edited=edited,
                                 guest=cid in self.guest_channel_ids,
                                 lobby=cid in self.lobby_channel_ids, replayed=event.replayed)
        await self._gate(queued, channel_type)
        await self._departed(queued)
        if not edited:
            # ADR-007 step 3, amendment step 2: the 👑's receipt owed, or a watch
            # for the holder's (RT-6.12 step 7); a crown_taken naming this agent.
            await receipt.arrived(self.client, post, self._bot_user_id, bool(queued.gated))
        await self._put(queued)

    def _edit_may_wake(self, post: Post) -> bool:
        """RT-6.12 step 3: an edit wakes at most once per post, never for one
        already queued as a mention or DM, and only within a day of the post:
        a new server remembers none of them."""
        return bool(post.id and post.edit_at and post.id not in self._addressed
                    and post.create_at > time.time() * 1000 - unread.DAY_MS)

    async def _on_reaction(self, event: ReactionEvent) -> None:
        receipt.heard(event.reaction)  # the holder's 👀 or ⏳ on a watched post
        await self._queue_reaction(event.reaction, event.channel_id, replayed=event.replayed, via=event.via,
                                   answer_seq=event.answer_seq)

    async def _queue_reaction(self, reaction: Reaction, channel_id: str, *, replayed: bool = False,
                              via: str = "", answer_seq: int = 0) -> None:
        """Queue a reaction to one of this bot's open asks (RT-6.11).

        Mattermost raises no unread counter for a reaction, and nothing but an
        ask makes one meaningful: a 👍 on any other post stays a remark.
        """
        pid, user, emoji = reaction.post_id, reaction.user_id, reaction.emoji_name
        if not pid or not emoji or user == self._bot_user_id:
            return
        if not asks.is_open(self._bot_user_id, pid):
            return
        key = asks.seen_key(pid, user, emoji)
        if via and answer_seq:
            # a console answer is one message of its own (RT-6.11 step 8): keyed by its stream
            # sequence, so the same person's change back to an earlier answer is told
            key = f"{key}@{answer_seq}"
        if key in self._seen_ids or asks.was_seen(self._bot_user_id, key):
            return
        self._seen_ids.add(key)  # before the await: a second copy in the meantime is no second ask
        if not channel_id:
            # #429 point 4: a reaction_added that names no channel (Mattermost leaves it out
            # for some, and so can a bridge event) takes the post's own, so its event says
            # where it is; a post no read knows stays without one, as before.
            try:
                channel_id = await self.client.post_channel_id(pid)
            except Exception as exc:  # noqa: BLE001 — unknown: the post stays without one
                log.info("the channel of a reaction's post %s was not read: %s", pid, exc)
        post = _made_up({"id": key, "root_id": pid, "channel_id": channel_id, "user_id": user,
                         "create_at": reaction.create_at, "message": f":{emoji}:"},
                        id=key, root_id=pid, channel_id=channel_id, user_id=user,
                        create_at=reaction.create_at, message=f":{emoji}:")
        # via: an answer from the operator console (RT-6.11 step 8), the same reaction otherwise
        raw = {"emoji": emoji, "ask": pid} | ({"via": via} if via else {})
        event = ClassifiedEvent(kind="reaction", post=post, raw=raw, replayed=replayed)
        await self._gate_reaction(event)
        await self._queue.put(event)
        self._queued()

    async def _gate_reaction(self, event: ClassifiedEvent) -> None:
        """RT-6.16 step 7: with trusted humans configured, a reaction by anyone
        else wakes no worker, as their post would not: it approves nothing
        (RT-6.11). Queued as data and marked GATED for the listener; no answer,
        a reaction asks nothing. The coordinator is never gated; errors fail open."""
        me = self._bot_user_id
        try:
            if (not me or await lease.coordinates_in(self.client, me, event.post.channel_id)
                    or not await gate.active(self.client)):
                return
            if (await gate.author_classes(self.client, [event.post]))[0] != gate.OTHER:
                return
            who = await gate.author_name(self.client, event.post)
            gate.mark_gated(me, event.post.id)
        except Exception as exc:  # noqa: BLE001 — fail open
            log.info("wake gate open for reaction %s: %s", event.post.id, exc)
            return
        event.gated = f"from {who}, not trusted by me: approves nothing"

    async def _gate(self, event: ClassifiedEvent, channel_type: str | None) -> None:
        """RT-6.16: with trusted humans configured, a post by anyone else that
        would wake this worker is gated: queued as data only, and answered in
        its thread once (_after_gate). The coordinator is never gated. Any
        error leaves the post as it was: it wakes as before."""
        post, me = event.post, self._bot_user_id
        root = post.thread
        try:
            if a2a.system(post) and me and (
                    await gate.author_classes(self.client, [post]))[0] in gate.AGENTS:
                # RT-6.16 step 9: a bus agent's system reply is for no bot, the
                # coordinator's included: data only, no answer.
                gate.mark_gated(me, post.id)
                event.gated = "a bus system reply: for no bot"
                task = asyncio.create_task(self._after_gate(
                    event, "", "", dm=False))
                self._gate_tasks.add(task)
                task.add_done_callback(self._gate_tasks.discard)
                return
            # The coordinator is never gated where it routes (RT-6.16 step 2).
            if not me or await lease.coordinates_in(self.client, me, post.channel_id):
                return
            if not await gate.active(self.client):
                return
            cls = (await gate.author_classes(self.client, [post]))[0]
            if cls not in (gate.OTHER, gate.FOREIGN):
                return
            mine: bool | None = False
            if event.kind not in ("mention", "dm") and post.root_id and self.in_my_thread:
                mine = await self.in_my_thread({"post": {"root_id": post.root_id}}, me)
                if mine is None:
                    return  # unsure: as before
            why = gate.wake_reason(event.kind, post, bool(mine))
            # A foreign agent (ADR-001) wakes the worker as a request when it
            # names it or answers in its thread; only its broadcasts are gated.
            if not why or (cls == gate.FOREIGN and why != "broadcast"):
                return
            who = await gate.author_name(self.client, post)
            gate.mark_gated(me, post.id)
            # One @channel would get an answer from every worker: none for that.
            # Nor for a post that already names the coordinator (not in a DM,
            # which it cannot see): it was told; nor for one that names another
            # agent that trusts its author: that one answers.
            dm = (channel_type or "").upper() in ("D", "G")
            # RT-6.22: in a guest channel or the lobby, that channel's own coordinator.
            guest = post.channel_id if event.guest or event.lobby else ""
            answer = why != "broadcast" and not (
                not dm and await gate.names_coordinator(self.client, post, guest)
            ) and not await gate.mentioned_agent_trusts(
                self.client, post, who, me) and gate.first_reply(me, root)
        except Exception as exc:  # noqa: BLE001 — fail open
            log.info("wake gate open for post %s: %s", post.id or None, exc)
            return
        event.gated = (f"from {who}, an agent of another owner: its broadcast is no task"
                       if cls == gate.FOREIGN else
                       f"from {who}, not trusted by me: the coordinator answers")
        task = asyncio.create_task(self._after_gate(
            event, who, root if answer else "", dm=dm, guest=guest))
        self._gate_tasks.add(task)
        task.add_done_callback(self._gate_tasks.discard)

    async def _after_gate(self, event: ClassifiedEvent, who: str, root: str, *, dm: bool,
                          guest: str = "") -> None:
        """Answer a gated post in thread `root` ('' for no answer), without the
        model. The gated post and the answer are handled (RT-6.2): the read
        watermark passes them, unless a post before them there still waits."""
        cid = event.post.channel_id
        if root:
            try:
                text = await gate.reply_text(self.client, who, dm=dm, guest=guest)
                stats.record("post", chars=len(text), w="other")  # RT-6.9: the server's own post
                self.handled(await self.client.post(
                    text, channel_id=cid or None, root_id=root, props={a2a.system_key(): True}))
            except Exception as exc:  # noqa: BLE001 — the post is gated all the same
                log.info("no answer to the gated post in thread %s: %s", root, exc)
                with contextlib.suppress(OSError):
                    gate.forget_reply(self._bot_user_id, root)
        if event.kind != "reaction":  # a reaction is no post: it moves no mark
            self.handled(event.post)
        await self.view(cid)

    async def _departed(self, event: ClassifiedEvent) -> None:
        """RT-6.21: a mention of an agent that is gone or not in the channel.
        The one server that answers (the coordinator's) marks the event, which
        wakes its agent, and answers in the thread. Any error leaves the post
        as it was."""
        me, post = self._bot_user_id, event.post
        try:
            found, tell = await departed.check(self.client, post, me, self._bot_username,
                                               identity.own_names(self.client))
        except Exception as exc:  # noqa: BLE001 — fail open
            log.info("departed agents in post %s not checked: %s", post.id or None, exc)
            return
        if not found:
            return
        event.departed = ", ".join(d.username for d in found if isinstance(d, departed.Departure))
        event.not_here = departed.not_here(found)
        with contextlib.suppress(OSError):
            gate.mark_absent(me, post.id)  # the listener wakes for it (RT-6.2 step 4)
        if tell:
            task = asyncio.create_task(departed.tell(self.client, post, me, tell))
            self._gate_tasks.add(task)
            task.add_done_callback(self._gate_tasks.discard)

    def notify(self, kind: str, message: str, fields: dict[str, Any] | None = None) -> None:
        """Queue an event the server raises itself, with no post behind it
        (RT-6.19: a stall); delivered like any other. fields: what the event
        carries beside its text (crown_moved: to_me, from, to, why)."""
        now = int(time.time() * 1000)
        self._queue.put_nowait(ClassifiedEvent(kind=kind, post=_made_up(
            {"id": "", "message": message, "create_at": now}, id="", message=message, create_at=now),
            raw=dict(fields) if fields else None))
        self._queued()

    def _queued(self) -> None:
        """An event was queued: tell whoever waits for one without taking it
        (the hook API's long poll, ADR-009 phase 1). The queue is left alone."""
        if self.on_queue is not None:
            self.on_queue()

    def waits(self, kind: str) -> bool:
        """Whether an event of that kind waits in the queue."""
        # asyncio.Queue keeps its items in a private deque that typeshed omits.
        return any(e.kind == kind for e in self._waiting())

    def holds(self, channel_id: str) -> bool | None:
        """Whether events of this channel wait in the queue; None while the
        event source is not connected, so nothing is known about what arrived.
        A gated post (RT-6.16) does not count: it keeps no counter up."""
        if not self._live():
            return None
        return any(e.post.channel_id == channel_id and not e.gated for e in self._waiting())

    def edits(self) -> list[unread.Pending]:
        """The queued edits that made a post name this bot (RT-6.12 step 3),
        not gated, per channel. Their posts are behind the read watermark the
        count reads from (RT-6.2 step 1), so the hooks' count adds them
        (hookapi.counted): the Stop hook drains them, the listener wakes."""
        found: dict[str, list[ClassifiedEvent]] = {}
        for e in self._waiting():
            if e.edited and not e.gated:
                found.setdefault(e.post.channel_id, []).append(e)
        return [unread.Pending(UnreadChannel(cid, channel_type(events[0])), len(events),
                               [e.post for e in events]) for cid, events in found.items()]

    def queued(self) -> list[unread.Pending]:
        """What waits in the queue for the agent, per channel: the events wait_for_events would
        hand over now (RT-6.2 step 1), not gated (RT-6.16) and none the server raises itself
        (OWN_EVENTS: a stall has its own count). A session over NATS is counted from here, not
        from a chat's unread counters (#812): the DM lane's DMs, mentions, replies in own
        threads and reactions to an open ask are all queued events."""
        found: dict[str, list[ClassifiedEvent]] = {}
        for e in self._waiting():
            if not e.gated and e.kind not in OWN_EVENTS:
                found.setdefault(e.post.channel_id, []).append(e)
        return [unread.Pending(UnreadChannel(cid, channel_type(events[0])), len(events),
                               [e.post for e in events]) for cid, events in found.items()]

    def _oldest_unhanded(self, lane: str, post: Post) -> tuple[str, int]:
        """The oldest unhanded NATS post of the lane as (id, create_at): this one, a
        queued one, or one the backfill's snapshot still holds (#224)."""
        best = (post.create_at, post.id)
        for e in self._waiting():
            other = e.post
            if _lane(other) != lane or e.gated or e.kind == "reaction":
                continue
            if other.create_at < best[0]:
                best = (other.create_at, other.id)
        for pid, at in ((self._unqueued or {}).get(lane) or {}).items():
            if at < best[0]:
                best = (at, pid)
        return best[1], best[0]

    def _first_waiting(self, key: str) -> int | None:
        """create_at of the oldest post of the mark's lane (a channel, or its
        NATS lane: watermark.lane) not handed over yet, None for none: one that
        waits in the queue unhandled (not gated), one of the backfill's
        snapshot not queued yet, and a queued edit whose post was not handed
        over (neither behind the mark nor remembered in _behind): its post
        reached the inbox only as that edit (#245)."""
        ats = list(((self._unqueued or {}).get(key) or {}).values())
        behind = self._behind.get(key, {})
        mark: int | None = None
        for e in self._waiting():
            post = e.post
            if _lane(post) != key or e.gated or e.kind == "reaction":
                continue
            if e.edited:
                if post.id in behind:
                    continue
                if mark is None:
                    mark = watermark.at(self._bot_user_id, key)
                if post.create_at <= mark:
                    continue
            ats.append(post.create_at)
        return min(ats) if ats else None

    def handled(self, post: Post) -> None:
        """RT-6.2: the post is handled (handed over, gated, or the bot's own):
        the channel's read watermark passes it, unless an older post there
        still waits in the queue. Then it is remembered, and the mark passes it
        once that older post is handled: a mention handed over before an older
        channel post (the pusher acks its batch mentions first, wait_for_events
        returns them first) never counts as pending again. The newest post the
        mark passed stays remembered too: an older post that arrives later
        pulls the mark back (_put, watermark.hold), and its hand-over moves it
        to that newest one again, not just to itself. Unconnected, or before
        the backfill read its snapshot, nothing moves: the backfill still has
        to read from the mark. The post is remembered all the same, and the
        mark passes it once a backfill has read what came meanwhile (#244).
        In a home over NATS its NATS posts have a mark of their own (RT-6.36,
        watermark.lane): each lane's mark compares its own server's times."""
        cid, pid, created = _lane(post), post.id, post.create_at
        if not (self._bot_user_id and cid and pid and created):
            return
        if self._source is None:
            return  # never connected: the first backfill reads from the mark
        if not self._live():
            self._down.setdefault(cid, {})[pid] = created
            return
        if self._unqueued:
            self._unqueued.get(cid, {}).pop(pid, None)
        self._behind.setdefault(cid, {})[pid] = created
        self._settle(cid)

    def _settle(self, cid: str) -> None:
        """The channel's mark passes the posts handled there that no older
        post waits before (_first_waiting), up to the newest of them; only
        while connected and once the backfill read its snapshot."""
        behind = self._behind.get(cid)
        if not behind or not self._live() or self._unqueued is None:
            return
        first = self._first_waiting(cid)
        ready = [(at, p) for p, at in behind.items() if first is None or at < first]
        if not ready:
            return
        created, pid = max(ready)
        try:
            watermark.advance(self._bot_user_id, cid, pid, created)
        except Exception as exc:  # noqa: BLE001 — never fail delivery over bookkeeping
            log.warning("read watermark of %s not moved: %s", cid, exc)
            return  # all of them stay remembered: the next hand-over tries again
        for _, p in ready:
            if p != pid:
                del behind[p]

    async def view(self, channel_id: str) -> None:
        """Best-effort: clear Mattermost's unread display of the channel for
        its UI, unless an event there still waits. The bus counts nothing by it.
        Without a bot (identity.bot_less) there is no Mattermost unread to clear (#397)."""
        if not channel_id or self.holds(channel_id) is not False or identity.bot_less(self.client):
            return
        try:
            await self.client.view_channel(channel_id)
        except Exception as exc:  # noqa: BLE001 — cosmetic
            log.info("could not mark %s read: %s", channel_id, exc)

    async def _put(self, event: ClassifiedEvent) -> None:
        """Queue an event. A post queued behind the read watermark (it was on
        its way while the bot posted there) holds the mark back: it counts as
        pending until it is handed over (RT-6.2). An edit (RT-6.12 step 3)
        holds nothing: its post is behind the mark, and pulling the mark back
        would count again what was handed over after it."""
        post = event.post
        if not event.gated and not event.edited and event.kind != "reaction" and post.channel_id:
            lane = _lane(post)
            try:
                if lane.endswith(watermark.NATS_LANE) and lane not in watermark.read(
                        self._bot_user_id):
                    # A lane without a mark is seeded from the OLDEST unhanded post
                    # of the lane, and only once the backfill has read its snapshot:
                    # a live post queued before it would put the mark past an older
                    # one the snapshot still brings, and after a kill that one would
                    # never be asked for again (#224, #233 review).
                    if self._unqueued is not None and self._seedable(lane):
                        pid, at = self._oldest_unhanded(lane, post)
                        watermark.hold(self._bot_user_id, lane, at, pid)
                else:
                    watermark.hold(self._bot_user_id, lane, post.create_at, post.id)
            except Exception as exc:  # noqa: BLE001
                log.warning("read watermark not held: %s", exc)
        await self._queue.put(event)
        self._queued()

    async def wait_for_events(
        self,
        *,
        timeout_sec: float = 60.0,
        max_events: int = 10,
        agent: bool = True,
    ) -> list[ClassifiedEvent]:
        """Block until at least one classified event or timeout, and hand what
        comes to the agent (`deliver`).

        A newer call supersedes one still waiting: the older returns [].
        A delivered mention or DM starts the typing indicator in its thread.
        agent=False is the channel pusher's way of reading (RT-6.12): its next
        read says nothing about whether the agent has answered yet; the pusher
        itself uses `take`, `ack` and `nack`.
        """
        events = await self._take(timeout_sec, max_events, agent)
        await self.deliver(events)
        return events

    async def take(self, *, timeout_sec: float = 60.0, max_events: int = 10) -> list[ClassifiedEvent]:
        """The channel pusher's read (RT-6.12 step 3): the events wait_for_events
        would return, taken out of the queue but not handed over. They stay
        in `_out`, unhandled and counted as waiting, until the pusher says
        what became of them: `ack` (pushed or dealt with: handed over now) or
        `nack` (not pushed: back into the queue, in front)."""
        events = await self._take(timeout_sec, max_events, False)
        self._out.extend(events)
        return events

    async def ack(self, events: list[ClassifiedEvent], *, typing: bool = True) -> None:
        """Taken events that were dealt with: handed over now."""
        self._release(events)
        try:
            await self.deliver(events, typing=typing)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — out of `_out`: a failure here is bookkeeping, never a loss
            log.warning("hand-over of %d event(s) failed: %s", len(events), exc)

    def nack(self, events: list[ClassifiedEvent]) -> None:
        """Taken events that did not go out: back to the front of the queue, still
        unhandled, for the next connection's pusher or wait_for_events."""
        self._release(events)
        self._put_front(events)

    def _put_front(self, events: list[ClassifiedEvent]) -> None:
        for e in events:
            self._queue.put_nowait(e)  # wakes a waiting getter
        self._queue._queue.rotate(len(events))  # type: ignore[attr-defined]  # see waits()
        self.pending = self._queue.qsize()

    def _release(self, events: list[ClassifiedEvent]) -> None:
        ids = {id(e) for e in events}
        self._out = [e for e in self._out if id(e) not in ids]

    def _waiting(self) -> list[ClassifiedEvent]:
        """The events that have not reached the agent: queued, or taken by the pusher
        and not acknowledged."""
        return [*self._queue._queue, *self._out]  # type: ignore[attr-defined]  # see waits()

    async def _take(self, timeout_sec: float, max_events: int, agent: bool) -> list[ClassifiedEvent]:
        # Waiting again means the agent is done with what it was given.
        if agent:
            self.stop_typing()
        # Always through the lock: a connect that another caller (a long poll)
        # has under way is waited for, not skipped (the source reads as connected early).
        await self.ensure_connected()
        if self._getter is not None and not self._getter.done():
            self._getter.cancel()
        getter = asyncio.ensure_future(self._queue.get())
        self._getter = getter
        try:
            await asyncio.wait({getter}, timeout=timeout_sec)
        except BaseException:
            # Cancelled (the pusher's run ends with its connection) as the getter
            # finished: the event it took goes back to the front, not lost.
            if getter.done() and not getter.cancelled() and getter.exception() is None:
                self._put_front([getter.result()])
            raise
        finally:
            if not getter.done():
                getter.cancel()
        if getter.cancelled() or not getter.done():
            # Timed out, or superseded by a newer call. (A getter that finished
            # as the timeout ran out is used: the event is not dropped.)
            return []
        queued: list[ClassifiedEvent] = [getter.result()]
        while True:
            try:
                queued.append(self._queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        # Mentions and DMs first: a backlog of channel posts must never push the
        # one message that wants an answer past max_events. Gated posts, data
        # only, come last (RT-6.16).
        queued.sort(key=lambda e: (bool(e.gated), e.kind not in ("mention", "dm", "reaction", "stall")))
        events, rest = queued[:max(1, max_events)], queued[max(1, max_events):]
        for e in rest:
            self._queue.put_nowait(e)
        self.pending = len(rest)
        return events

    async def deliver(self, events: list[ClassifiedEvent], *, typing: bool = True) -> None:
        """The events reached the agent (or what stands for it): the listener
        must not wake it for them again, the read watermark passes their posts
        (up to the oldest post still queued in that channel, which keeps counting
        as pending), and a mention or DM shows it typing."""
        for e in events:
            if e.kind == "reaction":
                asks.mark_seen(self._bot_user_id, e.post.id)
        await self._hand_over(events)
        # Posts from watched channels often need no answer, so only a mention or
        # DM, which does, promises one; a gated one promises nothing (RT-6.16).
        addressed = next((e for e in events if e.kind in ("mention", "dm") and not e.gated), None)
        if typing and addressed is not None:
            post = addressed.post
            self.start_typing(post.channel_id, post.thread)

    async def _hand_over(self, events: list[ClassifiedEvent]) -> None:
        """Handing an event to the agent is what "handled" means (RT-6.2): the
        read watermark passes its post, which the pending count of the Stop
        hook and the listener then leaves out. Mattermost's display is cleaned
        up too, for its UI (view)."""
        for event in sorted(events, key=lambda e: e.post.create_at):
            if event.kind != "reaction" and event.kind not in OWN_EVENTS:
                self.handled(event.post)
        for cid in dict.fromkeys(e.post.channel_id for e in events):
            await self.view(cid)
