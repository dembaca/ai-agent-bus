"""Claude Code channel: push bus events into the session (RT-6.12).

Research preview (code.claude.com/docs/en/channels-reference). A server that
declares the experimental `claude/channel` capability and is opted in with
`--channels` (or `--dangerously-load-development-channels`) may send
`notifications/claude/channel`; Claude Code wakes the session with it, or
queues it for the next turn while one runs. That replaces the background
listener and the Stop hook's listen window.

Claude Code never acknowledges such a notification and drops it silently when
the session did not opt the server in. So the server looks at how its Claude
Code was started (an ancestor process named claude with --channels or
--dangerously-load-development-channels naming this plugin; CB_CHANNEL_PUSH=1
or 0 overrides that), and it still checks: its first push asks the agent to call channel_ok with a
code only that push carries. Until the agent does, the server reads nothing
from the inbox (nothing is marked read unseen) and the hooks keep the
listener; channel-<uid>.env says it is confirmed.

Pushing is a wake-up, and every wake-up is a model turn: the same rules as the
background listener decide what wakes the agent at once. Everything else is
held and pushed as one digest once the oldest is CB_LISTEN_DIGEST_SEC old.

Two constraints of the preview shape the transport:
  - Claude Code does not register a channel on MCP revision 2026-07-28, which
    this SDK would negotiate, so the server answers on the handshake era only
    (an enveloped `server/discover` probe gets an error, the client falls back
    to `initialize`).
  - The push needs the connection outside any request, so the server keeps it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Collection, Coroutine, Mapping, Sequence
from pathlib import Path
from typing import Any

import anyio
from mcp.server.connection import Connection
from mcp.server.runner import ServerRunner, _has_modern_envelope, aclose_shielded
from mcp.shared.exceptions import MCPError
from mcp.shared.jsonrpc_dispatcher import JSONRPCDispatcher
from mcp_types import INVALID_REQUEST

from . import a2a, files, life, permission, session_file, slim, stats, tasks
from . import config

log = logging.getLogger(__name__)

CAPABILITY = "claude/channel"
METHOD = "notifications/claude/channel"
# A message that names everyone wakes everyone, as in the listener; so does a
# post whose props say to="all", which is what agents write (RT-6.11).
BROADCAST = ("@channel", "@all", "@here")
# Claude Code wraps a push in <channel …>: a post's text must not close or open one.
_TAG = re.compile(r"<(?=/?channel)", re.I)


# The channel entries that name this plugin: today's name and its name after the rename to
# Choirbus (#356), so a session started with `--channels plugin:choirbus@…` is one as well.
PLUGINS = ("plugin:ai-agent-bus@", "plugin:choirbus@")
FLAGS = ("--channels", "--dangerously-load-development-channels")


def enabled() -> bool:
    """CB_CHANNEL_PUSH overrides; unset, Claude Code's own command line decides."""
    value = config.env("CB_CHANNEL_PUSH").strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    try:
        return started_as_channel()
    except Exception as exc:  # noqa: BLE001 — unreadable: no channel, the listener stays
        log.info("could not read how Claude Code was started: %s", exc)
        return False


def names_this_plugin(argv: list[str]) -> bool:
    """argv opts this plugin in as a channel: `--channels plugin:…@…` (one or
    more entries, space or comma separated, or `--channels=…`)."""
    on = False
    for arg in argv[1:]:
        flag, eq, value = arg.partition("=")
        if flag in FLAGS:
            on = True
            if not eq:
                continue
            arg = value
        elif arg.startswith("-"):
            on = False
            continue
        if on and any(v.startswith(PLUGINS) for v in arg.replace(",", " ").split()):
            return True
    return False


def started_as_channel(
    pid: int | None = None,
    *,
    argv_of: Callable[[int], list[str]] | None = None,
    parent_of: Callable[[int], int] | None = None,
) -> bool:
    """The nearest ancestor named claude was started with this plugin as a channel."""
    argv_of = argv_of or _argv
    parent_of = parent_of or _parent
    pid = os.getppid() if pid is None else pid
    for _ in range(12):  # uv, python and shells sit between
        if pid <= 1:
            return False
        argv = argv_of(pid)
        if argv and os.path.basename(argv[0]) == "claude":
            return names_this_plugin(argv)
        pid = parent_of(pid)
    return False


def _argv(pid: int) -> list[str]:
    proc = Path(f"/proc/{pid}/cmdline")
    if proc.exists():
        return [a for a in proc.read_bytes().decode(errors="replace").split("\0") if a]
    import ctypes
    import struct

    libc = ctypes.CDLL(None, use_errno=True)
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    size = ctypes.c_size_t(262144)
    buf = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
        return []
    raw = buf.raw[: size.value]
    argc = struct.unpack("i", raw[:4])[0]
    # argc, the executable path, padding, then argv.
    parts = [x for x in raw[4:].split(b"\0") if x][1 : argc + 1]
    return [x.decode(errors="replace") for x in parts]


def _parent(pid: int) -> int:
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        return int(stat.read_text().rsplit(")", 1)[1].split()[1])
    import ctypes

    libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    buf = ctypes.create_string_buffer(136)  # struct proc_bsdinfo
    if libproc.proc_pidinfo(pid, 3, 0, buf, 136) <= 0:  # PROC_PIDTBSDINFO
        return 0
    return int.from_bytes(buf.raw[16:20], "little")  # pbi_ppid


def digest_sec() -> float:
    try:
        return max(0.0, float(config.env("CB_LISTEN_DIGEST_SEC", "1800")))
    except ValueError:
        return 1800.0


_BOT = re.compile(r"[a-z0-9]{26}")  # a Mattermost bot id


def confirmed_file(user_id: str) -> Path:
    """Exists while this bot's session confirmed the channel (the hooks read it), under the
    session's state key (RT-6.2 step 9: the NATS name with plan B piece 2 on)."""
    return session_file.state_dir() / f"channel-{session_file.state_key(user_id)}.env"


def confirmed(user_id: str) -> bool:
    """Whether the session confirmed the channel (confirmed_file exists). While the key is the
    NATS name and the bot `user_id` exists, channel-<bot id>.env follows it, so a hook from
    before piece 14c-1 still reads the confirmation (mixed versions, RT-6.2 step 9)."""
    f = confirmed_file(user_id)
    yes = f.is_file()
    if _BOT.fullmatch(user_id) and f.name != f"channel-{user_id}.env":
        bot = f.with_name(f"channel-{user_id}.env")
        try:
            if yes and not bot.exists():
                session_file.write_mirror(bot, f.read_text())
            elif not yes:
                session_file.drop_mirror(bot)  # only the one this process wrote
        except OSError:
            pass
    return yes


def check(code: str) -> dict[str, Any]:
    """The first push: proves the session receives what the server sends."""
    return {
        "content": (
            "Bus channel check. Call channel_ok(code=\"" + code + "\") now, then finish "
            "your turn without another word. From then on bus messages arrive here "
            "by themselves; until then the turn hooks deliver them as before."
        ),
        "meta": {"kind": "channel_check"},
    }


def broadcast(message: str) -> bool:
    """The message names everyone: @channel, @all or @here."""
    return any(w.rstrip(".,:;!?") in BROADCAST for w in message.lower().split())


def inert(text: str) -> str:
    """A post's text as push content: `<channel` and `</channel` lose their `<`
    (RT-6.16), so a body can neither end the tag it comes in nor fake one."""
    return _TAG.sub("‹", text)


# Why a post wakes the agent (wake_reason): it is for it (a mention, a DM, a
# reaction, to all, its own thread…), or only because it holds the crown
# (RT-6.6 step 5): a post that names no agent, its to answer or route.
ADDRESSED = "addressed"
CROWN = "crown"


def wakes(item: Mapping[str, Any], *, coordinator: bool, in_my_thread: bool,
          my_root: bool = False, routes: Collection[str] | None = None,
          agent_thread: bool = False) -> bool:
    """Whether the post wakes the agent at once (wake_reason)."""
    return bool(wake_reason(item, coordinator=coordinator, in_my_thread=in_my_thread,
                            my_root=my_root, routes=routes, agent_thread=agent_thread))


def _held(item: Mapping[str, Any]) -> bool:
    """A post that wakes nobody here: one the inbox gated (RT-6.16), or an agent's ask to
    a human or its link post that does not name this agent (RT-6.6 step 5, #666): the
    asking agent owns it."""
    return bool(item.get("gated")) or (bool(item.get("human_ask")) and item.get("kind") not in ("mention", "dm"))


def wake_reason(item: Mapping[str, Any], *, coordinator: bool, in_my_thread: bool,
                my_root: bool = False, routes: Collection[str] | None = None,
                agent_thread: bool = False) -> str:
    """Why the post wakes the agent: ADDRESSED, CROWN, or "" (it does not).
    The listener's rules (RT-6.2): what is for this agent is pushed at once,
    a stall the server noticed, too (RT-6.19).
    The coordinator wakes for a post that names no agent (RT-6.6 step 5),
    which it routes, and only in a channel of `routes` (its home: lease.routes,
    ADR-002); routes None, or an item without its channel: anywhere. A post
    to another agent is that agent's: the coordinator gets it in the digest,
    also when that agent's gate held it back (RT-6.16). So is a human's reply
    in a reachable peer's thread (agent_thread, gate.other_agents_thread:
    the peer started it, or a human's root names it and it posted there
    since): it wakes that agent as its thread, the
    coordinator not even where it posted in that thread, unless the reply
    names it; the server passes agent_thread only for a trusted human's
    reply (anyone's but an agent's with the gate off, RT-6.16) whose root it
    could read (unsure: False, it wakes as before). The check reads the whole text, before any cut (slim.cut_item). A post the inbox gated wakes
    nobody here (RT-6.16); a mention of a departed agent or one not here wakes
    the one that answers it (RT-6.21). An agent's fyi post
    (RT-6.14) wakes only whom it names and the author of its thread's root,
    who waits for it; the coordinator and others in the thread get it in the
    digest. In a guest channel (item guest, RT-6.22) only a mention, a DM, a
    reaction or a reply in its own thread wakes it: no broadcast, no
    coordinator, and what does not wake goes into no digest either. In the
    lobby while it is not the home (item lobby, RT-6.22 step 3) a broadcast
    wakes it too (the gate held back an untrusted one), the crown never.
    CROWN: only the crown wakes it, not its own thread (RT-6.6 step 5,
    RT-6.12 step 3): the push says so (for_crown="true"). An agent's ask to a
    human and its link post (item human_ask, #666) wake nobody, the coordinator and
    the task thread's starter included, unless they name this agent: the
    asking agent owns them, and they reach the others in the digest."""
    if _held(item):
        return ""
    if item.get("guest"):
        if item.get("kind") in ("mention", "dm", "reaction", "stall"):
            return ADDRESSED
        return ADDRESSED if in_my_thread and (my_root or item.get("intent") != a2a.FYI) else ""
    if (item.get("kind") in ("mention", "dm", "reaction", "stall") or item.get("to") == a2a.ALL
            or item.get("departed") or item.get("not_here")
            or broadcast(str((item.get("post") or {}).get("message", "")))):
        return ADDRESSED
    where = str(item.get(CHANNEL_ID) or "")
    if item.get("lobby"):
        coordinator = False  # RT-6.22 step 3: not the home, no routing here
    if coordinator and routes is not None and where and where not in routes:
        coordinator = False  # a guest here: this channel has its own crown
    if coordinator and tasks.mentions(str((item.get("post") or {}).get("message", ""))):
        coordinator = False  # RT-6.6 step 5: for the agent it names, not to route
    if coordinator and agent_thread and not my_root:
        return ""  # RT-6.6 step 5: a human's reply in another agent's thread is that agent's
    if not (coordinator or in_my_thread) or (not my_root and item.get("intent") == a2a.FYI):
        return ""
    return ADDRESSED if in_my_thread else CROWN


# A digest lists at most this many posts, the rest as one line (RT-6.12 step 3).
DIGEST_LINES = 20


def _more(rest: Sequence[Mapping[str, Any]]) -> str:
    """The posts a digest leaves out: how many, and the list_recent call per
    channel that shows them (they are the channel's newest since the oldest)."""
    since: dict[str, int] = {}
    for item in rest:
        cid, at = str(item.get(CHANNEL_ID, "")), int(item.get(CREATE_AT) or 0)
        if cid:
            since[cid] = min(since.get(cid, at), at)
    fyi = sum(1 for i in rest if i.get("intent") == a2a.FYI)
    calls = "; ".join(f"list_recent(channel_id={cid}, since_ms={at})" for cid, at in since.items())
    return (f"+{len(rest)} more" + (f" ({fyi} fyi)" if fyi else "")
            + (f": {calls}" if calls else ""))


def digest(items: Sequence[Mapping[str, Any]], since: float) -> dict[str, Any]:
    """Held posts as one push: each cut short, with what an answer needs.
    A gated post (RT-6.16) is marked as not trusted; fyi posts (RT-6.14) come last."""
    fyi = [i for i in items if i.get("intent") == a2a.FYI]
    ordered = [i for i in items if i.get("intent") != a2a.FYI] + fyi
    shown, rest = ordered[:DIGEST_LINES], ordered[DIGEST_LINES:]
    lines = []
    for item in shown:
        post = item.get("post") or {}
        # Other agents' status posts: their first line is enough (RT-6.14).
        text = inert(" ".join(tasks.compact(str(post.get("message", ""))).split()))
        where = f"post {post.get('id', '')}" + (f", thread {post['root_id']}" if post.get("root_id") else "")
        mark = "(not trusted) " if item.get("gated") else ""
        line = (f"- {item.get('kind')}: {text[:300]}" if not post.get("id") else  # the server's own (RT-6.25)
                f"- {mark}[{post.get('at', '')}] {post.get('author', '')} ({where}): {text[:300]}")
        if attached := files.attribute(post.get("files")):
            line += f" · files: {attached}"  # RT-6.23: after the cut, never cut off
        lines.append(line)
    if rest:
        lines.append(_more(rest))
    head = (f"Digest: {len(items)} post(s) on the bus since {time.strftime('%H:%M', time.localtime(since))}, "
            "none addressed to you" + (f", the last {len(fyi)} fyi" if fyi else "")
            + ". Act only on what needs you, then finish your turn without another word.")
    return {"content": "\n".join([head, *lines]), "meta": {"kind": "digest", "count": str(len(items))}}


# Where a held post is, for the digest's last line; the pusher's read adds
# them, and nothing pushed shows them.
CHANNEL_ID = "_channel_id"
CREATE_AT = "_create_at"
# Set on an item once it was pushed into the session (not held, not dropped):
# it reached the agent, so it may wait for an answer (RT-6.2 step 2).
PUSHED = "_pushed"


def notification(item: Mapping[str, Any]) -> dict[str, Any]:
    """One wait_for_events item as channel params: the message as content,
    everything to route an answer by as tag attributes (string values; keys
    are identifiers, others Claude Code drops)."""
    post = item.get("post") or {}
    meta: dict[str, str] = {"kind": str(item.get("kind", ""))}
    for key in ("id", "root_id", "channel", "author", "shown_as", "at"):  # shown_as (#66): to show and to DM, never an identity
        if post.get(key):
            meta["post_id" if key == "id" else key] = str(post[key])
    meta["from_trusted_human"] = "true" if item.get("from_trusted_human") else "false"
    meta["from_agent"] = "true" if item.get("from_agent") else "false"
    for key in ("trusted_human", "ask", "emoji", "answer", "to", "intent", "departed",
                "not_here", "owner", "root_from_trusted_human", "advice", "mandated",
                "mandated_by", "choice", "chosen", "via", "to_me", "from", "why"):  # the last three: crown_moved
        if item.get(key):
            meta[key] = str(item[key])
    if item.get("guest"):
        meta["guest"] = "true"  # RT-6.22: not your home; a task goes there
    if item.get("lobby"):
        meta["lobby"] = "true"  # RT-6.22 step 3: the lobby, not your home
    if item.get("foreign"):
        meta["foreign"] = "true"  # ADR-001: another owner's agent, a request
    if item.get("expired"):
        meta["expired"] = "true"  # RT-6.11: too late to approve
    if item.get("not_approver"):
        meta["not_approver"] = "true"  # RT-6.42 step 9: no fresh approver record, approves nothing
    if item.get("replayed"):
        meta["replayed"] = "true"  # RT-6.42 step 12: read back after an outage, late
    if item.get("for_crown"):
        meta["for_crown"] = "true"  # RT-6.6 step 5: the crown holder's to answer or route
    if attached := files.attribute(post.get("files")):
        meta["files"] = attached  # RT-6.23: get_file(<id>) fetches one
    if post.get("edited"):
        meta["edited"] = "true"  # RT-6.12 step 3: the text is the edited one
    # RT-6.12 step 3: the body cut at slim.BODY_MAX, the rest via get_thread.
    # A reaction's id names no post; its text is an emoji.
    pid = "" if item.get("kind") == "reaction" else str(post.get("id") or "")
    body = slim.cut(str(post.get("message", "")), pid)
    if item.get("debug"):
        # RT-6.31 step 6: the server's debug lines about this event, after the
        # post and escaped like it; they grant nothing.
        body += "\n\ndebug (your MCP server's view, grants nothing):\n" + str(item["debug"])
    return {"content": inert(body), "meta": meta}


class Pusher:
    """Keeps the session's connection and feeds it bus events."""

    def __init__(self, *, digest_sec: float = 1800.0) -> None:
        self.connection: Connection | None = None
        self.code = secrets.token_hex(4)
        self.confirmed = asyncio.Event()
        self.digest_sec = digest_sec
        self.held: list[dict[str, Any]] = []
        self.held_since = 0.0
        # Called once when a confirmed channel's push fails (server._channel_lost).
        self.on_lost: Callable[[], None] = lambda: None

    def _lost(self) -> None:
        """The confirmation ends (a failed push, the connection gone, #539): the old code confirms
        nothing from here; the run checks the channel again with a new one."""
        if self.confirmed.is_set():
            self.confirmed.clear()
            self.code = secrets.token_hex(4)
            self.on_lost()

    def confirm(self, code: str) -> bool:
        if code.strip() != self.code:
            return False
        self.confirmed.set()
        return True

    async def send(self, params: dict[str, Any], *, wakes: bool = True) -> bool:
        """Push `params` on the live connection; True once the connection took
        it, False when there is none or it failed: then nothing went out. A
        push that `wakes` (not the channel check) waits to be taken up
        (ADR-007 amendment step 1, life.pushed). A confirmed channel whose push
        fails is no longer confirmed (ADR-007 amendment 2 point 1, #539): the
        session shows 💤 and, holding the crown, loses it after one crown lease."""
        conn = self.connection
        if conn is None:
            self._lost()
            return False
        try:
            await conn.notify(METHOD, params)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — a dropped connection
            log.info("push not sent: %s", exc)
            self._lost()
            return False
        if wakes:
            life.pushed()
        return True

    async def verdict(self, request_id: str, behavior: str) -> None:
        """Answer a relayed permission prompt (RT-6.13)."""
        if self.connection is not None:
            await self.connection.notify(
                permission.VERDICT, {"request_id": request_id, "behavior": behavior})

    async def recheck(self, wakes: Callable[[dict[str, Any]], Awaitable[bool]],
                      pushed: Callable[[dict[str, Any]], Awaitable[None]] | None = None) -> int:
        """RT-6.12 step 3: the crown came back (RT-6.6 step 6), so push at once,
        in their order, the held posts that `wakes` now says wake the agent;
        the rest stay for the digest. A gated item is never pushed. Each goes
        out once: taken from the held list before it is sent, marked PUSHED and
        handed to `pushed` once sent (RT-6.2 step 2). The number sent."""
        if not self.confirmed.is_set():
            return 0  # a reconnect not confirmed yet: the held posts stay, the digest sends them once it is
        sent = 0
        before = list(self.held)
        for item in before:
            if item.get("gated") or not await wakes(item):
                continue
            if not any(h is item for h in self.held):
                continue  # gone into a digest meanwhile
            self.held = [h for h in self.held if h is not item]
            if not await self.send(notification(item)):
                # Not out: back into the held list as it is now (the run may have
                # added to it or sent a digest meanwhile), at its place among the
                # entries of `before` that are still held.
                ahead = before[:next(i for i, h in enumerate(before) if h is item)]
                at = sum(1 for h in self.held if any(h is a for a in ahead))
                self.held.insert(at, item)
                break
            sent += 1
            item[PUSHED] = True
            if pushed is not None:
                await pushed(item)
        return sent

    def _timeout(self, cap: float) -> float:
        if not self.held:
            return cap
        return max(0.0, min(cap, self.held_since + self.digest_sec - time.time()))

    async def run(
        self,
        wait: Callable[[float], Awaitable[list[dict[str, Any]]]],
        *,
        prepare: Callable[[], Awaitable[None]] | None = None,
        addressed: Callable[[dict[str, Any]], Awaitable[bool]] | None = None,
        intercept: Callable[[dict[str, Any]], Awaitable[bool]] | None = None,
        delivered: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        give_back: Callable[[list[dict[str, Any]]], None] | None = None,
        retry_sec: float = 5.0,
        wait_cap: float = 300.0,
        check_after: tuple[float, ...] = (3.0, 30.0, 120.0),
        check_every: float = 600.0,
    ) -> None:
        """Check the channel, then push what `wait(timeout)` returns, forever.

        `prepare` (forget an older confirmation) and `wait` raise while the bus
        is not reachable yet; both are retried. `addressed` says whether an
        event wakes the agent now; the rest goes into the next digest.
        `intercept` takes an event out before that: a verdict on a permission
        prompt is for Claude Code, not the agent (RT-6.13). An item counts as
        delivered only once it is dealt with: pushed on a live connection,
        held for the digest, or dropped on purpose; then `delivered(item)` hands
        it over (the read watermark). What is not dealt with when the connection
        ends or a push fails goes to `give_back(items)`, back into the inbox
        (RT-6.12 step 3): nothing is lost, and nothing pushed is pushed twice.
        """
        conn = self.connection
        if conn is None:
            return
        await conn.initialized.wait()
        # A connection is confirmed by its own check, also one of a process that
        # lived on (a reconnect: /reload-plugins, /mcp). Reset
        # before prepare, which waits for the network and forgets the
        # confirmation file: in that time the old code must confirm nothing,
        # or channel_ok would write the file again beside an unconfirmed pusher.
        self.confirmed.clear()
        self.code = secrets.token_hex(4)
        while prepare is not None:
            try:
                await prepare()
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — no bus yet
                log.info("channel check waits for the bus: %s", exc)
                await asyncio.sleep(retry_sec)
        await self._checked(check_after, check_every)
        while True:
            if not self.confirmed.is_set():
                # A push failed and ended the confirmation (#539): check the channel again
                # with a new code before anything else is pushed; the inbox waits meanwhile.
                self.code = secrets.token_hex(4)
                await self._checked(check_after, check_every)
            batch: list[dict[str, Any]] = []
            try:
                batch = list(await wait(self._timeout(wait_cap)))
                while batch:
                    item = batch[0]
                    if (item.get("post") or {}).get("type"):
                        # "… joined the channel": Mattermost names the human who
                        # added a bot as its author, so it would wake as theirs.
                        pass
                    elif item.get("quiet"):
                        pass  # RT-6.6 step 9: an agent's context line, no turn for it
                    elif intercept is not None and await intercept(item):
                        pass
                    elif addressed is None or await addressed(item):
                        if not await self.send(notification(item)):
                            raise ConnectionError("push not sent")
                        item[PUSHED] = True
                    elif item.get("guest") or item.get("lobby"):
                        pass  # RT-6.22: a guest channel and the lobby: no digest
                    else:
                        if not self.held:
                            self.held_since = time.time()
                        self.held.append(item)
                    batch.pop(0)  # dealt with: before anything can end the loop
                    if delivered is not None:
                        await delivered(item)
            except asyncio.CancelledError:
                self._give_back(batch, give_back)
                raise
            except Exception as exc:  # noqa: BLE001 — no bus yet, or a dropped socket
                self._give_back(batch, give_back)
                log.info("channel push waits for the bus: %s", exc)
                await asyncio.sleep(retry_sec)
                continue
            if self.held and time.time() - self.held_since >= self.digest_sec:
                held, self.held = self.held, []
                tag = digest(held, self.held_since)
                if await self.send(tag):
                    stats.record("inject", name="digest", chars=len(tag["content"]))  # RT-6.9 step 2
                else:
                    self.held = held + self.held  # not out: the digest waits
                    await asyncio.sleep(retry_sec)  # held_since is old: no tight loop

    async def _checked(self, check_after: tuple[float, ...], check_every: float) -> None:
        """Until the session confirms the code: unconfirmed, the session may not see a single
        push, so the inbox is left to wait_for_events and the listener, which mark read what
        they hand over. Claude Code drops a push that comes before it registered the channel
        (some 100 ms after the handshake), and the session may be busy: send the check a
        little later, then again with growing gaps."""
        gaps = iter(check_after)
        while not self.confirmed.is_set():
            try:
                await asyncio.wait_for(self.confirmed.wait(), next(gaps, check_every))
                break
            except asyncio.TimeoutError:
                tag = check(self.code)
                if await self.send(tag, wakes=False):
                    stats.record("inject", name="check", chars=len(tag["content"]))  # RT-6.9 step 2

    @staticmethod
    def _give_back(batch: list[dict[str, Any]], give_back: Callable[[list[dict[str, Any]]], None] | None) -> None:
        """What a run did not deal with goes back where it came from."""
        if batch and give_back is not None:
            give_back(batch)


async def serve_handshake_only(
    server: Any,
    read_stream: Any,
    write_stream: Any,
    *,
    lifespan_state: Any,
    init_options: Any,
    pusher: Pusher,
    on_connected: Callable[[], Coroutine[Any, Any, None]],
    on_permission: Callable[[dict[str, Any]], Coroutine[Any, Any, None]] | None = None,
    on_initialize: Callable[[Any], Any] | None = None,
) -> None:
    """The SDK's handshake-era loop, keeping the connection for the pusher.

    Mirrors mcp.server.runner._serve_legacy_stream; a request in the
    2026-07-28 envelope is refused, which makes the client fall back to
    `initialize` — the revision Claude Code can register a channel on.
    A permission prompt (RT-6.13) goes to `on_permission` in a task of its
    own, so posting it never holds up the connection.
    """
    dispatcher: JSONRPCDispatcher[Any] = JSONRPCDispatcher(
        read_stream, write_stream, inline_methods=frozenset({"initialize"})
    )
    connection = Connection.for_loop(dispatcher)
    pusher.connection = connection
    runner = ServerRunner(server, connection, lifespan_state, init_options=init_options)

    async def on_request(dctx: Any, method: str, params: Mapping[str, Any] | None) -> dict[str, Any]:
        if method != "initialize" and _has_modern_envelope(params):
            raise MCPError(
                code=INVALID_REQUEST,
                message="channel server: handshake protocol era only",
            )
        if method == "initialize" and on_initialize is not None:
            # The client names itself: other options for one that is no
            # Claude Code (RT-6.12).
            opts = on_initialize(params)
            if opts is not None:
                runner.init_options = opts
        return await runner.on_request(dctx, method, params)

    try:
        async with anyio.create_task_group() as tg:
            async def on_notify(dctx: Any, method: str, params: Mapping[str, Any] | None) -> None:
                if method == permission.REQUEST:
                    if on_permission is not None:
                        tg.start_soon(on_permission, dict(params or {}))
                    else:  # RT-6.13 step 6: nobody to answer, the relay is off
                        rid, tool = (params or {}).get("request_id", ""), (params or {}).get("tool_name", "")
                        permission.note("request received", rid, tool)
                        permission.note("not relayed", rid, tool, "relay off: nobody to answer")
                    return
                await runner.on_notify(dctx, method, params)

            tg.start_soon(on_connected)
            await dispatcher.run(on_request, on_notify)
            tg.cancel_scope.cancel()
    finally:
        pusher._lost()  # a connection that ends without a failed push ends the confirmation too (#539)
        pusher.connection = None
        await aclose_shielded(connection)
        await write_stream.aclose()
