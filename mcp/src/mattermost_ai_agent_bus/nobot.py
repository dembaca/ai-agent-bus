"""Registration ends, all or nothing: the decision (plan B piece 14a, ADR-014; RT-6.18 step 13,
RT-6.10 step 8).

A session whose every channel - the home, each guest channel, the lobby and the stats channel -
runs over NATS with every plan B piece on registers no Mattermost bot and holds no Mattermost
token. With any channel or piece off it registers as before. The answer comes from the login
service's records alone, as this session's NATS bus read them (`NatsPort.bot_needed`): never
from the environment, CB_PLANB_TEST included. Until piece 14c the predicate always names a
reason (CROWN_NEEDS_BOT, RT-6.6 step 13): the crown still needs the bot's token.

Who decides: the MCP server itself, when `session_start` is called (`decide` there), inside a
corral sandbox too: there it holds no bot when all is on, and refuses the registration otherwise
(sandbox.py, RT-6.18). Nobody calls `session_start` for a corral session by itself (the host
process that decided there went with plan B piece 14d), so the flip (14c-2c) may decide at the
server's start instead.

Fail safe in one direction only: what cannot be decided - no NATS side, no login within
DECIDE_SEC, the bus not synced, a stale or missing record, any error - registers as before.
Never the other way: a doubtful read never skips the registration.

The decision is taken once and kept. A session started without a bot never registers one later:
a record that goes stale or is switched off while it runs leaves it without Mattermost, and what
then takes the old path fails with `reason()`'s text (client.MattermostAdapter._auth_headers).

Only a session that may be fully switched waits for the decision at all (`deferrable`): one whose
every channel is listed in CB_NATS_HOMES, the opt-in for "this channel runs over NATS". Any
other registers at once, as before 14a.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from . import planb

log = logging.getLogger(__name__)

ALL_PIECES = frozenset(range(1, planb.MAX_PIECE + 1))
# How long a session that may be fully switched waits for its NATS read before it registers as
# before: the login connects within seconds of the start, and a stored login needs no approval.
DECIDE_SEC = 60.0
POLL_SEC = 0.1

# Fail closed toward registering until plan B piece 14c: the crown (RT-6.6, RT-6.38) still needs
# the bot until piece 14c-2c switches the decision on (the claim itself names no bot, the identity
# is the NATS name without one since 14c-2a, identity.py, and the hook API, the status and the
# heartbeat run without a token where the status is mirrored since 14c-2b, lease._beats). While
# this is True, `NatsPort.bot_needed`
# names CROWN_REASON even when every channel and piece runs over NATS: the decision logic is
# built and tested, but every session still registers, and `decide` answers CROWN_REASON at once
# instead of waiting up to DECIDE_SEC for a read whose answer is known. Piece 14c (the identity on
# the NATS name) deletes this constant and its checks.
CROWN_NEEDS_BOT = True
CROWN_REASON = "the crown needs the bot's identity until piece 14c"

# The decision once taken without a bot: why (the error text of what needs Mattermost).
_held = ""
def reason() -> str:
    """Why this session holds no Mattermost bot; '' when it registered or has not decided."""
    return _held


def held() -> bool:
    return bool(_held)


def status() -> str:
    """Why this session has no Mattermost bot now: decided without one (`reason`); '' with a
    bot, and before `session_start` decided (bus_info's no_bot)."""
    return _held


def reset() -> None:
    """Tests only."""
    global _held
    _held = ""


def _show(client: Any, text: str) -> None:
    try:
        _inner(client).no_bot = text
    except AttributeError:  # a fake without the field
        pass


def _port(client: Any) -> Any:
    from . import compose

    return compose.nats_port_of(client)


def _inner(client: Any) -> Any:
    """The Mattermost adapter inside the wrappers compose builds (Remembered, NatsPort)."""
    from .compose import Remembered
    from .nats_port import NatsPort

    if isinstance(client, Remembered):
        client = client.port
    if isinstance(client, NatsPort):
        client = client.inner
    return client


def has_bot(client: Any) -> bool:
    """A bot is there already: handed in (a token) or registered or taken over (a session)."""
    inner = _inner(client)
    return getattr(inner, "session", None) is not None or bool(getattr(inner, "token", None))


def session_channels(client: Any) -> list[str]:
    """The session's channels by name, lower case: the home, the guests, the lobby."""
    inner = _inner(client)
    names = [getattr(inner, "work_channel_name", ""), *getattr(inner, "guest_channel_names", ()),
             getattr(inner, "channel_name", "")]
    return list(dict.fromkeys(n.strip().lstrip("~").lower() for n in names if n and n.strip()))


def deferrable(client: Any, environ: Any = None) -> bool:
    """Whether this session may be fully switched, so that its registration waits for the
    decision: a NATS side (compose built a NatsPort), no bot yet, and every channel of the session
    listed in CB_NATS_HOMES. Only a pre-filter, read from the host's settings: it can only make a
    session wait, never skip a registration (that takes `NatsPort.bot_needed`)."""
    from . import compose

    if _port(client) is None or has_bot(client):
        return False
    listed = compose.nats_homes_from_env(environ)
    chans = session_channels(client)
    return bool(chans) and all(c in listed for c in chans)


async def decide(client: Any, timeout: float | None = None) -> str:
    """'' when this session needs no Mattermost bot, else why it does (it then registers as
    before). Waits up to `timeout` for the NATS bus to be up and to have read the plan B records;
    never raises. Keeps a decision without a bot (`hold`). Until piece 14c it answers
    CROWN_REASON at once: nothing waits for a read that could only end in a registration."""
    if CROWN_NEEDS_BOT:  # piece 14c deletes this check with the constant
        return CROWN_REASON
    if _held:
        return ""
    port = _port(client)
    if port is None:
        return "no channel runs over NATS"
    loop = asyncio.get_running_loop()
    end = loop.time() + max(0.0, DECIDE_SEC if timeout is None else timeout)
    why = "the plan B records are not read"
    while True:
        try:
            why = port.bot_needed()
        except Exception as exc:  # noqa: BLE001 — in doubt a bot, as before
            why = f"the decision failed ({type(exc).__name__})"
        if not why:
            hold(client)
            return ""
        if why != port.NOT_READ or loop.time() >= end:
            return why
        await asyncio.sleep(POLL_SEC)


def hold(client: Any) -> None:
    """Keep the decision: no bot for the rest of this session. What still takes the old path
    fails with `reason()`'s text."""
    global _held
    _held = ("no Mattermost bot in this session: every channel and plan B piece ran over NATS when "
             "it started (plan B piece 14, RT-6.18 step 13, RT-6.10 step 8); this needs Mattermost, "
             "so a switch went off or its record went stale since: restart the session to register one")
    _show(client, _held)
    from . import identity, stats

    # The counters and the presence card's asks are keyed by the session's own key: the NATS
    # name now (identity.self_key, plan B piece 14c-2a), as a bot's id was set at its registration.
    if identity.bot_less(client) and (name := identity.nats_name(client)):
        stats.set_user(name)
    log.info("registration: no Mattermost bot for this session, every channel and piece runs over NATS")
