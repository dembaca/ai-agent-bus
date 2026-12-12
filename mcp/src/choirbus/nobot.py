"""Registration ends, all or nothing: the decision (plan B piece 14a, ADR-014; RT-6.18 step 13,
RT-6.10 step 8), now always "no bot" (ADR-032 point 1: plan B is the only plan).

A session with a NATS side (compose built a NatsPort) and no bot handed in holds no Mattermost
bot and no Mattermost token; its STATS go on NATS alone (#542). It no longer waits for the login
service's plan B records: every piece is on. A bot handed in (CB_MM_BOT_TOKEN) still takes the
old path until #831 removes it.

Who decides: the MCP server itself, at its start once its NATS bus runs (`server._nats_start`),
and when `session_start` is called first (`decide` there), inside a corral sandbox too.

The decision is taken once and kept. What still takes the old path fails with `reason()`'s text
(client.MattermostAdapter._auth_headers). The module goes with #831.
"""

from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)

# The flip's "every plan B piece on" (RT-6.18 step 13): pieces 1 to 13, deliberately not
# planb.MAX_PIECE, which also counts later switches (15, the file ids on a person's post,
# RT-6.42 step 2): a home holds no bot whether or not those are on.
ALL_PIECES = frozenset(range(1, 14))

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
    """'' when this session needs no Mattermost bot, else why it does. Plan B is the only plan
    (ADR-032 point 1): a session with a NATS side and no bot handed in holds none, without
    waiting for a record. `timeout` is kept for the callers and unused."""
    if _held:
        return ""
    if _port(client) is None:
        return "no channel runs over NATS"
    if has_bot(client):
        return "a Mattermost bot was handed in"
    hold(client)
    return ""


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
