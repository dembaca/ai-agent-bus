"""The agent's own latest post in the work channel (RT-6.2 in docs/arc42/06-runtime-view.md).

Two readers ask what the agent last said there: the Stop hook, whether it signed
off, and the exit handler, whether it left without. Finding it in the channel
cost the hook a 100-post fetch on every turn, so whoever posts as the agent keeps
it in ``last-<uid>.env`` in the state directory (``cb_bot_state_file last``):

    CHANNEL=<channel id>   the work channel
    ID=<post id>           its latest post there, any thread
    AT=<create_at ms>
    MSG=<first words>      one line, without the 👑 (RT-6.6)
    HELLO=<post id>        the agent's announcement: the thread a BYE goes to
    HELLO_MODEL=, HELLO_TASK=, HELLO_BRANCH=
                           what the last announce stated, for the presence card of
                           the next server of the same session (RT-6.37 step 6)
    DELIVERED=1            an addressed event (a mention, a DM, a human's task,
                           a trusted human's answer on an ask) reached the
                           agent after this post: a sign-off no longer covers
                           it (RT-6.2 step 2); the next own post clears it

A reminder the server sends on its own (remind.py, RT-6.19), or its context
line (lease.ctx_line, RT-6.6 step 9), is not the agent's post: it is not
remembered, so it neither undoes a sign-off nor opens a new listen window.

Written by the MCP server (client.post) and cli/choirbus-post.sh; a reader
without a file asks the channel as before.

The threads the agent took part in in guest channels (RT-6.22) live next to
it, in ``threads-<uid>.env``, one line per thread, the latest last:

    <root id> <channel name> <bus word of the agent's latest post there>

A reply there wakes the agent (it is its thread), and a BYE lists those not
ended with DONE or CANCEL. A post by another route leaves it
stale, accepted: the hook asked for a sign-off before it too only saw what the
channel showed it a moment later.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING

from . import a2a, session_file
from .model import Post

if TYPE_CHECKING:
    from .port import ChatPort

log = logging.getLogger("choirbus.ownpost")

# What the Stop hook counts as a sign-off (a HANDOVER is not: the agent is
# still there). Same words as `^(IDLE|BYE)` in hooks/stop-inbox-check.sh.
SIGN_OFFS = ("IDLE", "BYE")
BYE = "BYE · session ended without sign-off"
# An exit handler has little time and the unregistering comes after it.
BYE_TIMEOUT_SEC = 1.5
_MSG_CHARS = 80


def path(uid: str) -> Path:
    """The kept record of the bot `uid`, under the session's state key (RT-6.2): the NATS
    name with plan B piece 2 on, else the bot id."""
    return session_file.state_dir() / f"last-{session_file.state_key(uid)}.env"


def read(uid: str) -> dict[str, str]:
    return session_file.parse(path(uid)) if uid else {}


def record(uid: str, channel_id: str, post: Post) -> None:
    """Remember `post`, the bot's latest in the work channel."""
    if not uid or not post.id or post.kind in a2a.SERVER_OWN:
        return
    message = a2a.strip_crown(post.message).strip()
    prev = read(uid)
    hello = post.id if not post.root_id and a2a.word(message) == "HELLO" else (
        prev.get("HELLO", "") if prev.get("CHANNEL") == channel_id else "")
    lines = [f"CHANNEL={channel_id}", f"ID={post.id}", f"AT={post.create_at}",
             f"MSG={' '.join(message.split())[:_MSG_CHARS]}", f"HELLO={hello}"]
    if not prev.get("CHANNEL") or prev.get("CHANNEL") == channel_id:  # another home's announce is not this one's
        lines += [f"{k}={prev[k]}" for k in HELLO_KEYS.values() if prev.get(k)]
    p = path(uid)
    try:
        session_file.write_private(p, "\n".join(lines) + "\n")
    except OSError as exc:
        log.info("own post not remembered: %s", exc)


# What the last announce stated, kept in the last-<key>.env record (RT-6.37 step 6).
HELLO_KEYS = {"model": "HELLO_MODEL", "task": "HELLO_TASK", "branch": "HELLO_BRANCH",
              "project": "HELLO_PROJECT", "capabilities": "HELLO_CAPABILITIES"}
_HELLO_CHARS = 200


def keep_hello(uid: str, **stated: str) -> None:
    """Keep what the announce stated (model, task, branch, and since 0.108.0 the project,
    `HELLO_PROJECT`) beside the own post's record, so a server restarted in the same session
    states it in its presence again (RT-6.37 step 6, #352, #473). Replaces the earlier ones;
    never raises."""
    if not uid:
        return
    rec = {k: v for k, v in read(uid).items() if k not in HELLO_KEYS.values()}
    for name, key in HELLO_KEYS.items():
        text = " ".join(str(stated.get(name) or "").split())[:_HELLO_CHARS]
        if text:
            rec[key] = text
    try:
        session_file.write_private(path(uid), "".join(f"{k}={v}\n" for k, v in rec.items()))
    except OSError as exc:
        log.info("announce data not remembered: %s", exc)


def hello_card(uid: str, home: str = "") -> dict[str, str]:
    """What the last announce of this session stated, {model, task, branch} as far as kept;
    none when the record is of another channel than `home` (an earlier session's, in another home)."""
    rec = read(uid)
    if home and rec.get("CHANNEL") not in ("", None, home):
        return {}
    return {name: rec[key] for name, key in HELLO_KEYS.items() if rec.get(key)}


def delivered(uid: str) -> None:
    """An addressed event reached the agent: its last sign-off no longer covers
    what happened on the bus (RT-6.2 step 2). Only for an agent that posted
    in the work channel; never raises."""
    rec = read(uid)
    if not rec.get("ID") or rec.get("DELIVERED") == "1":
        return
    rec["DELIVERED"] = "1"
    try:
        session_file.write_private(path(uid), "".join(f"{k}={v}\n" for k, v in rec.items()))
    except OSError as exc:
        log.info("delivery not remembered: %s", exc)


# Plain or in backticks, as the server writes it since 0.65.4 (RT-6.14 step 2).
_SIGNED_OFF = re.compile(r"^`?(IDLE|BYE)([^A-Za-z]|$)")


def signed_off(message: str, rec: dict[str, str] | None = None) -> bool:
    """Nothing changed on the bus since the agent's sign-off (RT-6.2 step 2):
    its latest own post in the work channel is an IDLE or BYE (the 👑 before
    it aside) and no addressed event reached it after that post."""
    return (bool(_SIGNED_OFF.match(a2a.strip_crown(message).strip()))
            and (rec or {}).get("DELIVERED") != "1")


def remove(uid: str) -> None:
    """Forget the bot's records: under the state key and under the bot id (the copy, RT-6.2).
    The marker copied-<name>.env stays (piece 14c-1): it ties the name's other files to the
    bot, which is gone now, so choirbus-sweep.sh removes them by its day rule (RT-6.1 step 7)."""
    if uid:
        path(uid).unlink(missing_ok=True)
        (session_file.state_dir() / f"last-{uid}.env").unlink(missing_ok=True)
        threads_path(uid).unlink(missing_ok=True)
        (session_file.state_dir() / f"threads-{uid}.env").unlink(missing_ok=True)


# Guest threads (RT-6.22): at most this many are kept; a thread whose latest
# own post says one of these is no longer open.
GUEST_THREADS_MAX = 50
CLOSED = ("DONE", "CANCEL", "BYE")


def threads_path(uid: str) -> Path:
    return session_file.state_dir() / f"threads-{session_file.state_key(uid)}.env"


def guest_threads(uid: str) -> dict[str, tuple[str, str]]:
    """root id -> (channel name, latest own word), oldest first."""
    try:
        lines = threads_path(uid).read_text().splitlines() if uid else []
    except OSError:
        return {}
    out: dict[str, tuple[str, str]] = {}
    for line in lines:
        parts = line.split()
        if len(parts) >= 2:
            out.pop(parts[0], None)
            out[parts[0]] = (parts[1], parts[2] if len(parts) > 2 else "")
    return out


def record_guest(uid: str, channel_name: str, post: Post) -> None:
    """The agent posted in a guest channel: its thread is the agent's (RT-6.22)."""
    root = post.root_id or post.id
    if not uid or not root:
        return
    rows = guest_threads(uid)
    rows.pop(root, None)
    rows[root] = (channel_name or "-", a2a.word(a2a.strip_crown(post.message).strip()) or "-")
    kept = list(rows.items())[-GUEST_THREADS_MAX:]
    try:
        session_file.write_private(threads_path(uid), "".join(
            f"{r} {c} {w}\n" for r, (c, w) in kept))
    except OSError as exc:
        log.info("guest thread not remembered: %s", exc)


def open_guest_threads(uid: str) -> list[tuple[str, str]]:
    """(root id, channel name) of the guest threads not ended (RT-6.22)."""
    return [(r, c) for r, (c, w) in guest_threads(uid).items() if w not in CLOSED]


def with_guest_threads(message: str, uid: str) -> str:
    """A BYE with the guest threads still open (RT-6.22): whoever reads the
    home learns where this agent left work in other channels."""
    left = open_guest_threads(uid)
    if not left:
        return message
    return message.rstrip() + "\nOpen in guest channels: " + ", ".join(
        f"~{c} {r}" for r, c in left)


def bye_sync(client: ChatPort, uid: str) -> str:
    """Post BYE in the agent's HELLO thread when its last post in the work
    channel is no sign-off (RT-6.2). Synchronous, for the exit handler: one
    request, bounded, fail-open; returns a short outcome for the log."""
    last = read(uid)
    if not (client.token and last.get("HELLO") and last.get("CHANNEL")):
        return "no announcement"  # never part of the coordination: nothing to end
    if a2a.word(last.get("MSG", "")) in SIGN_OFFS:
        return "signed off"
    try:
        post = client.post_sync(a2a.styled(with_guest_threads(BYE, uid)), channel_id=last["CHANNEL"],
                                root_id=last["HELLO"], props=a2a.props(BYE),
                                timeout=BYE_TIMEOUT_SEC)
        record(uid, last["CHANNEL"], post)
    except Exception as exc:  # noqa: BLE001 — exit handler: fail open
        return f"BYE not posted: {type(exc).__name__}"
    return "BYE posted"


async def bye(client: ChatPort, uid: str, timeout: float = BYE_TIMEOUT_SEC) -> str:
    """bye_sync for a session without a Mattermost bot (plan B piece 14c-2b, RT-6.2): the same
    BYE, posted over NATS while the event loop still runs at the shutdown (its HELLO thread is
    in a NATS home), before the bus says bye in the presence. Bounded by `timeout`, fail-open."""
    last = read(uid)
    if not (uid and last.get("HELLO") and last.get("CHANNEL")):
        return "no announcement"
    if a2a.word(last.get("MSG", "")) in SIGN_OFFS:
        return "signed off"
    from . import stats

    text = a2a.styled(with_guest_threads(BYE, uid))
    try:
        stats.record("post", chars=len(text), w="BYE" if "BYE" in stats.POST_WORDS else "other")  # RT-6.9
        post = await asyncio.wait_for(client.post(
            text, channel_id=last["CHANNEL"],
            root_id=last["HELLO"], props=a2a.props(BYE)), timeout)
        record(uid, last["CHANNEL"], post)
    except Exception as exc:  # noqa: BLE001 — the shutdown: fail open
        return f"BYE not posted: {type(exc).__name__}"
    return "BYE posted"
