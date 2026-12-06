"""Registration ends, all or nothing: the decision (plan B piece 14a, ADR-014; RT-6.18 step 13,
RT-6.10 step 8).

A session whose every channel - the home, each guest channel and the lobby - runs over NATS
with every plan B piece on registers no Mattermost bot and holds no Mattermost token (its STATS
go on NATS alone, #542). With any channel or piece off it registers as before. The answer comes from the login
service's records alone, as this session's NATS bus read them (`NatsPort.bot_needed`): never
from the environment, CB_PLANB_TEST included.

Who decides: the MCP server itself, at its start once its NATS bus runs (`server._nats_start`),
and when `session_start` is called first (`decide` there), inside a corral sandbox too: there it
holds no bot when all is on, and refuses the registration otherwise (sandbox.py, RT-6.18). Nobody
calls `session_start` for a corral session by itself (the host process that decided there went
with plan B piece 14d), so the start's decision is the one such a session gets.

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

log = logging.getLogger(__name__)

# The flip's "every plan B piece on" (RT-6.18 step 13): pieces 1 to 13, deliberately not
# planb.MAX_PIECE, which also counts later switches (15, the file ids on a person's post,
# RT-6.42 step 2): a home holds no bot whether or not those are on.
ALL_PIECES = frozenset(range(1, 14))
# How long a session that may be fully switched waits for its NATS read before it registers as
# before: the login connects within seconds of the start, and a stored login needs no approval.
DECIDE_SEC = 60.0
POLL_SEC = 0.1

# The decision once taken without a bot: why (the error text of what needs Mattermost).
_held = ""
# What bus_info and session_start say of a session decided without a bot (#637): its state,
# not the refusal above, which is for what still takes the old path.
STATE = ("no Mattermost bot needed: every channel and plan B piece of this session ran over "
         "NATS when it started (plan B piece 14, RT-6.18 step 13)")
# Why a bot is needed, once the decision said so: bus_info names it (#427).
_needed = ""
def reason() -> str:
    """Why this session holds no Mattermost bot; '' when it registered or has not decided."""
    return _held


def needed() -> str:
    """Why this session needs a Mattermost bot, once the decision said so; '' before."""
    return _needed


def held() -> bool:
    return bool(_held)


def status() -> str:
    """Why this session has no Mattermost bot now: decided without one (`reason`); '' with a
    bot, and before `session_start` decided (bus_info's no_bot)."""
    return _held


def state() -> str:
    """What bus_info and session_start say of this session's bot: STATE once decided without
    one (#637), '' with a bot or before the decision."""
    return STATE if _held else ""


def reset() -> None:
    """Tests only."""
    global _held, _needed
    _held = ""
    _needed = ""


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
    never raises. Keeps a decision without a bot (`hold`)."""
    global _needed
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
            # Checked again right before hold, with no await between: while this call polled,
            # session_start may have registered a bot or a second decide (the server's start and
            # session_start both run one) may have held already.
            if _held:
                return ""
            if has_bot(client):
                return "a Mattermost bot was registered meanwhile"
            hold(client)
            return ""
        if why != port.NOT_READ or loop.time() >= end:
            # Kept for bus_info (#427): the decision's reason, so a session that needs a bot can
            # say why instead of the generic "bot token required". A bot that appeared while this
            # call polled needs none, so it sets no reason.
            if not has_bot(client):
                _needed = why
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
        # An earlier session with a bot may have left its login ask open (RT-6.34): no
        # DMNotifier settles it now, so the bus record does, without a Mattermost call.
        from . import login_notice, session_file

        if why := session_file.latch_refused():
            # The name is another live server's (the latch was refused, RT-6.2 step 9): its
            # asks-<name>.env is that process's, whose own login ask may be running; leave it
            # (review of #369).
            log.info("registration: the open login asks are left alone, the latch was refused (%s)", why)
        else:
            try:
                login_notice.settle_without_bot(name)
            except Exception as exc:  # noqa: BLE001 — a kept file: the decision stands
                log.warning("registration: the open login asks were not resolved (%s)",
                            type(exc).__name__)
    log.info("registration: no Mattermost bot for this session, every channel and piece runs over NATS")
