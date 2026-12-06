"""Is anyone waiting on this agent? The pending count for the turn hooks and
the listener (RT-6.2 step 1, RT-6.17 in docs/arc42/06-runtime-view.md), and
what the inbox's backfill reads.

What waits is what came after the bus's read watermark (watermark.py), at
most a day back and never before the bot existed. A channel is read only when
its newest post is newer than that; Mattermost's counters decide nothing, and
only stand in for a channel whose newest post's time Mattermost leaves out.
Of those posts, a DM or group counts someone else's; any other channel the
posts that mention this agent (or @channel, @all, @here) and the posts for all
agents (``to: all``, RT-6.11). Only what wait_for_events can hand over counts
(RT-6.2 step 1): outside a DM and the channels the server watches, only a post
naming this agent; a group post, an @channel or a post for all agents in a
channel the bot is merely in counts nowhere. In a guest channel (RT-6.22)
only a post naming this agent or a reply in one of its threads there counts,
never an @channel or a post for all agents. Posts the wake gate held back
(RT-6.16) count nowhere. Per channel, the detail says how many of them are an agent's fyi
posts (RT-6.14), which need no answer. Reading marks nothing handled, except a
run of the bot's own, system and gated posts right after the mark: nothing
there is for the agent, and passing it saves the next read.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Collection
from typing import TYPE_CHECKING, Any, NamedTuple

from . import a2a, gate, identity, watermark

if TYPE_CHECKING:
    from .port import ChatPort
    from .model import Post, UnreadChannel

log = logging.getLogger(__name__)

DETAIL_CHANNELS = 5
DAY_MS = 86_400_000
_MENTION = re.compile(r"@[a-z0-9_.-]+")
_EVERYONE = ("@channel", "@all", "@here")


class After(NamedTuple):
    """A channel's posts after its watermark, oldest first."""

    channel: UnreadChannel
    posts: list[Post]


class Pending(NamedTuple):
    """A channel with `waiting` posts waiting for this agent among `posts`."""

    channel: UnreadChannel
    waiting: int
    posts: list[Post]


def _at(post: Post) -> int:
    return post.create_at


def _passed(post: Post, uid: str, gated: set[str]) -> bool:
    """Nothing in it for the agent: its own, a system post, deleted, gated."""
    return bool(post.user_id == uid or post.type or post.delete_at or post.id in gated)


def _direct(channel: UnreadChannel) -> bool:
    return channel.channel_type in ("D", "G")


async def after(client: ChatPort, unread: set[str] | None = None) -> list[After]:
    """Every channel with posts after its watermark. One request for the
    channels, then one per channel whose newest post is past its mark.
    `unread`, when given, takes the ids of the channels whose read failed:
    their posts are missing from the result (#238)."""
    uid = (await identity.self_me(client)).id
    # Without a Mattermost bot (plan B piece 14c-2b) there is no account to date: a day back
    # alone. The NATS lane, the one such a session reads, never takes the floor (below).
    day = int(time.time() * 1000) - DAY_MS
    floor = day if identity.bot_less(client) else max(await client.account_created(), day)
    marks = watermark.read(uid)
    gated = gate.gated(uid)
    out: list[After] = []
    for ch in await client.member_channels():
        # A home over NATS: its NATS posts after their own mark (watermark.lane).
        keys = [ch.channel_id, *([f"{ch.channel_id}{watermark.NATS_LANE}"] if ch.nats else [])]
        # The floor (the bot's creation, a day back) is Mattermost's and this host's
        # time: never laid on the NATS lane, whose posts carry the NATS server's. That
        # lane reads the port's memory, which holds only what this session received.
        sinces = {k: (marks[k].at if k in marks else 0) if k.endswith(watermark.NATS_LANE)
                  else max(marks[k].at if k in marks else 0, floor) for k in keys}
        since = min(sinces.values())
        newest = {ch.channel_id: ch.last_post_at}
        if ch.nats:
            newest[keys[-1]] = ch.nats_last_post_at
        if ch.last_post_at or ch.nats:
            if all(newest[k] <= sinces[k] for k in keys):  # each lane by its own clock
                continue
        elif not (ch.pending or ch.unread):
            continue
        try:
            got = await client.channel_posts(ch.channel_id, since_ms=since)
        except Exception as exc:  # noqa: BLE001 — read again next time
            log.debug("posts after the watermark in %s: %s", ch.channel_id, exc)
            if unread is not None:
                unread.add(ch.channel_id)
            continue
        posts = sorted((p for p in got if _at(p) > sinces.get(watermark.lane(ch.channel_id, p.id), floor)),
                       key=_at)
        if ch.nats and newest[ch.channel_id] > sinces[ch.channel_id] and not any(
                watermark.lane(ch.channel_id, p.id) == ch.channel_id for p in posts):
            # A NATS home's Mattermost lane past its mark with nothing in the read: the port
            # drops the bridge's copies (RT-6.36 step 4), so the mark passes the copies it
            # identified, up to the first post that is none, or every count would read them
            # again. Never to the lane's newest: a post the read did not show stops it.
            try:
                through = await client.copies_through(ch.channel_id, sinces[ch.channel_id])
            except Exception as exc:  # noqa: BLE001 — read again next time
                log.debug("the bridge's copies in %s: %s", ch.channel_id, exc)
                through = 0
            if through:
                watermark.advance(uid, ch.channel_id, "", through)
        skip = 0
        while skip < len(posts) and _passed(posts[skip], uid, gated):
            skip += 1
        passed: dict[str, Post] = {}
        for p in posts[:skip]:
            passed[watermark.lane(ch.channel_id, p.id)] = p  # the newest per lane
        for key, last in passed.items():
            watermark.advance(uid, key, last.id, _at(last))
        if posts[skip:]:
            out.append(After(ch, posts[skip:]))
    return out


def _for_me(post: Post, channel: UnreadChannel, name: str, also: Collection[str] = ()) -> bool:
    """Addressed to this agent: in a DM or group, for all agents, or naming it by
    `name` or one of its own names `also` (identity.own_names, #402) (or @channel,
    @all, @here)."""
    if _direct(channel) or post.to == a2a.ALL:
        return True
    names = {m.removesuffix(".") for m in _MENTION.findall(post.message.lower())}
    return (any(f"@{n.lower()}" in names for n in (name, *also) if n)
            or any(e in names for e in _EVERYONE))


def everyone(message: str) -> bool:
    """The text names everyone: @channel, @all or @here, as the count reads it."""
    names = {m.removesuffix(".") for m in _MENTION.findall(message.lower())}
    return any(e in names for e in _EVERYONE)


def names_me(message: str, uid: str, username: str, also: Collection[str] = ()) -> bool:
    """The text names this agent: <@uid>, @username or @ one of `also`, the
    session's other own names (identity.own_names: its NATS name and the
    bridge's bot of it, #402, RT-6.36 step 8), the way the inbox reads a
    mention (websocket_inbox.classify_post) and the count."""
    if uid and f"<@{uid}>" in message:
        return True
    for each in (username, *also):
        name = each.lstrip("@")
        if name and re.search(rf"(?<![\w-])@{re.escape(name)}(?![\w-])", message, re.I) is not None:
            return True
    return False


def _deliverable(post: Post, channel: UnreadChannel, uid: str, name: str,
                 watched: Collection[str], also: Collection[str] = ()) -> bool:
    """wait_for_events can hand it over: a DM, a watched channel, or a post
    naming this agent (websocket_inbox.classify_post, RT-6.2 step 1)."""
    return (channel.channel_type == "D" or channel.channel_id in watched
            or names_me(post.message, uid, name, also))


def _guest_for_me(post: Post, uid: str, name: str, threads: Collection[str],
                  also: Collection[str] = ()) -> bool:
    """In a guest channel (RT-6.22): it names this agent, or answers in a thread
    the agent took part in there."""
    return names_me(post.message, uid, name, also) or (bool(post.root_id) and post.root_id in threads)


async def channels(client: ChatPort, watched: Collection[str], guests: Collection[str] = (),
                   threads: Collection[str] = ()) -> list[Pending]:
    """The channels with something for this agent, each with how much is
    pending there and the posts it was counted from. `watched`: the channels
    the server watches; elsewhere only what names the agent counts. `guests`:
    the guest channels among them, where only a post naming the agent or a
    reply in one of its `threads` counts (RT-6.22)."""
    me = await identity.self_me(client)
    uid, name = me.id, me.username
    also = identity.own_names(client)  # its NATS name and the bridge's bot of it (#402)
    gated = gate.gated(uid)
    out: list[Pending] = []
    for ch, posts in await after(client):
        if ch.channel_id in guests:
            mine = [p for p in posts if not _passed(p, uid, gated)
                    and _guest_for_me(p, uid, name, threads, also)]
        else:
            mine = [p for p in posts if not _passed(p, uid, gated) and _for_me(p, ch, name, also)
                    and _deliverable(p, ch, uid, name, watched, also)]
        if mine:
            out.append(Pending(ch, len(mine), mine))
    return out


async def detail(client: ChatPort, rows: list[Pending]) -> list[dict[str, Any]]:
    """The first DETAIL_CHANNELS of channels(): {id, type, pending, fyi}, fyi
    how many of the posts for this agent are an agent's fyi posts (props anyone
    can write count only from an agent). One user lookup, no more."""
    fyi = [(row.channel.channel_id, p.user_id) for row in rows[:DETAIL_CHANNELS]
           for p in row.posts if p.intent == a2a.FYI]
    agents: set[str] = set()
    if fyi:
        try:
            agents = await client.agents({u for _, u in fyi})
        except Exception as exc:  # noqa: BLE001 — nobody counts as an agent then
            log.debug("fyi authors: %s", exc)
    return [{"id": row.channel.channel_id, "type": row.channel.channel_type,
             "pending": row.waiting,
             "fyi": sum(1 for c, u in fyi if c == row.channel.channel_id and u in agents)}
            for row in rows[:DETAIL_CHANNELS]]
