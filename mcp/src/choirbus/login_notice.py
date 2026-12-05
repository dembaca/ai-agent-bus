"""What the login tells the responsible human (RT-6.34, ADR-014 point 9, #154).

The approval reaches the human two ways, never a channel. Only the agent's own
human (the responsible human) can approve its login; anyone else's approval is
refused and revoked (`login.Login._accept`), so the texts tell the human to
approve only a login they just started themselves.

Every text gives the plain verification link and the code together: the human
opens the link, logs in and types the code shown at their own machine (the
owner's go of 2026-12-04). Never the complete link, which carries the code and
makes Keycloak skip its code page: the typed code is what stops a link someone
else sends (RISK-29).

* At this machine (`Shown`): the MCP server opens the plain verification link in the
  desktop's browser (only an https link on the issuer's scheme, host and port,
  without a shell, never a console browser that would take its stdio) and
  writes the address and the code to its stderr, which the harness keeps in
  its MCP log. Never the device code.
* As a direct message to the responsible human (`DMNotifier`), while the session
  has a bot. The home channel gets an ask that says only that an approval waits
  in the DM. It is registered like an `ask_human` ask, so the reminders and the
  open asks of the bus see it, and is settled when the approval ends. A session
  decided to hold no bot (piece 14a) has neither: its approval is the machine's
  only (piece 14c-3, the owner's decision "once no agent has a bot", RT-6.34).

`Combined` runs both where there is a bot: the approval goes on when at least one
reached the human.

A theft notice of the login service (a copied session or host key) is told two ways too: one
line in the terminal of the agent that tells it (`theft_pending`, with a bot and without one,
handed to the harness by the hook API) and, while the session has a bot, a direct message.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, TextIO
from urllib.parse import urlsplit

from . import a2a, asks, stats

if TYPE_CHECKING:
    from .login import DeviceGrant
    from .port import ChatPort

log = logging.getLogger(__name__)

STDERR_TEXT = (
    "ai-agent-bus: login approval for this agent: {opened}open {link}, log in as yourself and "
    "type the code {code} shown here. Only the agent's own human can approve its login; anyone else's approval is refused and revoked. So approve only a login you "
    "just started yourself: one started elsewhere would run in your name. Valid for {minutes} min."
)
OPENED = "a browser was opened for it; otherwise "
STDERR_REFUSED = ("ai-agent-bus: login refused: the person who approved is not the responsible "
                  "human; the login was dropped.")
BROWSER_TIMEOUT_SEC = 10.0


def open_browser(url: str) -> bool:
    """Open `url` in the desktop's browser: an argument vector, no shell. False
    where there is no desktop browser; never a console one (lynx, w3m), which
    would take this stdio server's terminal."""
    if sys.platform == "win32":
        try:
            os.startfile(url)  # an https link the caller checked
        except OSError:
            return False
        return True
    if sys.platform == "darwin":
        argv = ["/usr/bin/open", url]
    else:
        exe = shutil.which("xdg-open")
        if not exe or not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
            return False
        argv = [exe, url]
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=BROWSER_TIMEOUT_SEC, check=False)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


class _Notifier(Protocol):
    async def start(self) -> None: ...

    async def waiting(self, grant: DeviceGrant) -> str | None: ...

    async def settled(self, outcome: str) -> None: ...

    async def refused(self) -> None: ...


class Shown:
    """The approval at this machine: a browser, and the address and the code on
    stderr. Never the device code, which no DeviceGrant carries."""

    def __init__(self, issuer: str, *, opener: Callable[[str], bool] = open_browser,
                 err: TextIO | None = None) -> None:
        self._issuer = issuer
        self._opener = opener
        self._err = err

    def _browsable(self, link: str) -> bool:
        from .login import same_site
        try:
            parts = urlsplit(link)
        except ValueError:
            return False
        return (parts.scheme == "https" and not parts.username and not parts.password
                and same_site(self._issuer, link))

    def _say(self, text: str) -> None:
        print(text, file=self._err if self._err is not None else sys.stderr, flush=True)

    async def start(self) -> None:
        return None

    async def waiting(self, grant: DeviceGrant) -> None:
        from .login import NotifyError
        link = grant.verification_uri  # the plain link: the person types the code there
        opened = False
        if self._browsable(link):
            try:
                opened = bool(await asyncio.to_thread(self._opener, link))
            except Exception as exc:  # noqa: BLE001 - no browser: the address on stderr
                log.info("login: no browser opened (%s)", type(exc).__name__)
        try:
            self._say(STDERR_TEXT.format(opened=OPENED if opened else "", link=link,
                                         code=grant.user_code, minutes=max(1, grant.expires_in // 60)))
        except (OSError, ValueError):
            if not opened:
                raise NotifyError("neither a browser nor stderr showed the approval") from None

    async def settled(self, outcome: str) -> None:
        return None

    async def refused(self) -> None:
        try:
            self._say(STDERR_REFUSED)
        except (OSError, ValueError):
            pass


class Combined:
    """Several ways to the human: the approval goes on when at least one
    reached them; each failure is logged by its type only."""

    def __init__(self, *parts: _Notifier) -> None:
        self._parts = parts

    async def start(self) -> None:
        for part in self._parts:
            try:
                await part.start()
            except Exception as exc:  # noqa: BLE001
                log.warning("login: an earlier ask was not settled (%s)", type(exc).__name__)

    async def waiting(self, grant: DeviceGrant) -> str | None:
        """"approval" when one way asked the responsible human by DM (RT-6.34 step 9)."""
        from .login import NoBot, NotifyError
        reached = 0
        by: str | None = None
        for part in self._parts:
            try:
                if await part.waiting(grant) == "approval":
                    by = "approval"
                reached += 1
            except NoBot:
                # A way that does not exist now (no bot): not reached, and no warning (#427).
                continue
            except Exception as exc:  # noqa: BLE001 - another way may reach the human
                log.warning("login: the approval did not go out by %s (%s)",
                            type(part).__name__, type(exc).__name__)
        if not reached:
            raise NotifyError("the approval link reached no one")
        return by

    async def settled(self, outcome: str) -> None:
        for part in self._parts:
            try:
                await part.settled(outcome)
            except Exception as exc:  # noqa: BLE001
                log.warning("login: the ask was not settled (%s)", type(exc).__name__)

    async def refused(self) -> None:
        for part in self._parts:
            try:
                await part.refused()
            except Exception as exc:  # noqa: BLE001
                log.warning("login: the human was not told (%s)", type(exc).__name__)

DM_TEXT = (
    "Login approval for your agent {bot}: open {link}, log in and type the code {code} shown here. "
    "Only the agent's own human can approve its login; anyone else's approval is refused and "
    "revoked. So approve only a login you just started yourself: one started elsewhere would run in "
    "your name. Do not forward or share the link or the code: no one else can approve it. It is "
    "valid for {minutes} min."
)
ASK_TEXT = "@{human} A login approval for this agent waits in your direct messages."
ASK_TITLE = "A login approval waits in your direct messages"
REFUSED_TEXT = (
    "Login for your agent {bot} refused: the person who approved is not you. The login was "
    "dropped. Open a new approval yourself, or tell your administrator if you did not expect this."
)


NOTICE_SESSION = (
    "Login of your agent {agent}: its Keycloak session was used from two networks in turn, so the "
    "bus refuses it now. If that was not you, end the session in Keycloak (account page, Sessions, "
    "log out), then start a new login."
)
NOTICE_HOST_KEY = (
    "Login of your agent {agent}: its host key was used from two networks in turn, so a copy may be "
    "in use. The key is not refused (that would lock you out): rotate the host key on that machine "
    "and start the agent again."
)


def settle_without_bot(key: str) -> int:
    """A session decided without a bot (nobot.hold, plan B piece 14, RT-6.34): the login asks
    an earlier session with a bot left open under this session's key (copied with the kept
    state at the latch, RT-6.2 step 9) are resolved in the bus record only, since this
    session's DMNotifier settles none (no token: no reaction, no Mattermost call). Only asks
    titled ASK_TITLE; returns how many. Their Mattermost posts keep no done mark."""
    if not key:
        return 0
    heads = asks.titles(key)
    done = sum(1 for pid in asks.open_asks(key)
               if heads.get(pid) == ASK_TITLE and asks.resolve(key, pid))
    if done:
        log.info("login: %d open login ask(s) of an earlier session with a bot resolved in the "
                 "bus record (no bot now: no mark in Mattermost)", done)
    return done


def notice_text(agent: str, kind: str) -> str:
    """The theft notice to the responsible human (RT-6.34): what was used and what only they can do."""
    return (NOTICE_HOST_KEY if kind == "host_key" else NOTICE_SESSION).format(agent=agent)


class DMNotifier:
    def __init__(self, get_client: Callable[[], Awaitable[ChatPort | None]],
                 human: Callable[[], str]) -> None:
        self._get_client = get_client
        self._human = human
        self._ask: str = ""

    async def _target(self) -> tuple[ChatPort, str, str]:
        from .login import NotifyError
        client = await self._get_client()
        human = self._human().strip().lstrip("@")
        if client is None or not human:
            raise NotifyError("no chat or no responsible human to tell")
        uid = await client.human_id(human)
        if not uid:
            raise NotifyError("the responsible human is not known in the chat")
        return client, human, await client.direct_channel_with(uid)

    async def _with_bot(self) -> ChatPort | None:
        """The client, when this session has a Mattermost bot now; None otherwise. No bot means
        no DM and no ask of its own: the approval is at this machine (piece 14c-3, RT-6.34), and
        a DM attempted without a token would only log a failure (#427)."""
        from . import nobot
        client = await self._get_client()
        if client is None or nobot.held() or not nobot.has_bot(client):
            # Held: the session decided to run without a bot (piece 14a), the DM and its ask
            # stay away as before (piece 14c-3). No bot yet: the same, quietly (#427).
            return None
        return client

    async def waiting(self, grant: DeviceGrant) -> str | None:
        """The DM with link and code, then the ask in the home: "approval" (RT-6.34 step 9)."""
        from .login import NoBot
        client = await self._with_bot()
        if client is None:
            # No bot (yet): no DM, no ask - the approval is the machine's (piece 14c-3, RT-6.34).
            # NoBot says "this way does not exist now": Combined neither counts it as reached nor
            # logs it as a failure (#427).
            raise NoBot("no Mattermost bot in this session: the approval is at this machine only")
        if self._ask:  # an earlier approval's ask is settled, never left open
            await self.settled("replaced")
        client, human, dm = await self._target()
        me = await client.get_me()
        link = grant.verification_uri  # the plain link: the person types the code there
        text = DM_TEXT.format(bot=me.username, link=link, code=grant.user_code,
                              minutes=max(1, grant.expires_in // 60))
        stats.record("post", chars=len(text), w="other")  # RT-6.9: the host's own post, not the agent's
        await client.post(text, channel_id=dm)
        # The home: the ask says nothing but that the approval waits in the DM.
        # The DM is out: a failing ask must not end the approval.
        try:
            text = ASK_TEXT.format(human=human)
            stats.record("post", chars=len(text), w="other")  # RT-6.34: the host's ask, not the agent's
            post = await client.post(text, props=a2a.props(kind=a2a.ASK))
            asks.add(me.id, post.id, human, post.id, title=ASK_TITLE)
            self._ask = post.id
        except Exception as exc:  # noqa: BLE001
            log.warning("login: the ask in the home was not posted (%s)", type(exc).__name__)
        return "approval"

    async def start(self) -> None:
        """An ask left open by a session that ended mid-approval is settled."""
        client = await self._with_bot()
        if client is None:  # no bot: no DM, and no ask of an earlier approval to settle
            return
        me = await client.get_me()
        heads = asks.titles(me.id)
        for post_id in asks.open_asks(me.id):
            if heads.get(post_id) == ASK_TITLE and post_id != self._ask:
                asks.resolve(me.id, post_id)
                try:
                    await client.add_reaction(post_id, a2a.done_reaction())
                except Exception as exc:  # noqa: BLE001
                    log.warning("login: an old ask got no mark (%s)", type(exc).__name__)

    async def settled(self, outcome: str) -> None:
        ask, self._ask = self._ask, ""
        if not ask:
            return
        client = await self._with_bot()
        if client is None:  # the bot is gone: the ask cannot be settled here
            return
        me = await client.get_me()
        asks.resolve(me.id, ask)
        try:  # the ask is closed already: a mark that cannot be set fails nothing (#470's read)
            await client.add_reaction(ask, a2a.done_reaction())
        except Exception as exc:  # noqa: BLE001
            log.warning("login: the ask got no mark (%s)", type(exc).__name__)

    async def refused(self) -> None:
        if await self._with_bot() is None:  # no bot: no DM (piece 14c-3); Shown tells at the machine
            return
        client, _, dm = await self._target()
        me = await client.get_me()
        text = REFUSED_TEXT.format(bot=me.username)
        stats.record("post", chars=len(text), w="other")  # RT-6.9: the host's own post
        await client.post(text, channel_id=dm)


# --- the theft notice as a terminal line (RT-6.34) ------------------------------------------
#
# The teller of a copied login key (NatsPort._on_notice) queues one line per record here, with a
# bot and without one; the hook API hands it to the harness (GET /v1/login, the turn-end
# answers), whose hook or plugin puts it in the human's terminal. A session start shows every
# record while it lives; a turn end shows each once per process (`theft_shown`). The line names
# the agent and what only the human can do, never the session id, the network, the key or a link.

THEFT_PREFIX = "Bus warning: "
THEFT_MAX = 16  # pending records kept, the newest
THEFT_KIND = "theft"  # session_file.STATE_KINDS: theft-<key>.env, beside the told mark (notice-)
_THEFT_KEY_RE = re.compile(r"[0-9a-f]{16}")


@dataclass(frozen=True)
class Theft:
    """One pending theft line: its opaque key (theft_key), the agent the record named, what was
    copied (`session` or `host_key`) and the record's lifetime in server time."""

    key: str
    agent: str
    kind: str
    iat: float
    exp: float

    def line(self) -> str:
        return THEFT_PREFIX + notice_text(self.agent or "the agent", self.kind)


_theft: dict[str, Theft] = {}
_theft_shown: set[str] = set()  # shown at a turn end of this process


def theft_key(kind: str, sid: str, iat: float) -> str:
    """The record's key (`kind:sid:iat`, hashed): what the harness hands back as shown, so no
    session id or host key reaches a hook."""
    return hashlib.sha256(f"{kind}:{sid}:{int(iat)}".encode()).hexdigest()[:16]


def _theft_file(state: str) -> Path:
    from .session_file import state_dir, state_key

    return state_dir() / f"{THEFT_KIND}-{state_key(state)}.env"


def _theft_live(now: float | None = None) -> list[Theft]:
    now = time.time() if now is None else now
    for key in [k for k, t in _theft.items() if t.exp <= now]:
        del _theft[key]
        _theft_shown.discard(key)
    return sorted(_theft.values(), key=lambda t: t.iat)


def _theft_save(state: str) -> None:
    from .session_file import key_ok, write_private

    if not key_ok(state):  # no key (no bot, no name yet): kept in memory only
        return
    text = "".join(f"{t.key}={t.kind} {t.agent or '-'} {int(t.iat)} {int(t.exp)}\n" for t in _theft_live())
    try:
        write_private(_theft_file(state), text)
    except OSError as exc:  # a restart shows it again only after the consumer's replay
        log.warning("login notice: the pending warning was not written: %s", type(exc).__name__)


# The longest life a kept record may claim: the login service's 24 h (NoticeLifetime) plus slack.
THEFT_LIFE_MAX_SEC = 24 * 3600 + 600


def theft_pending(agent: str, kind: str, key: str, iat: float, exp: float, *, state: str = "") -> bool:
    """Queue the terminal line of a copied login key (RT-6.34); False when that record is queued
    already or is expired. `state` is the session's state key (identity.self_key): the pending
    records are kept in `theft-<key>.env` until they expire, so a restarted server shows them."""
    if exp <= time.time() or key in _theft or not _THEFT_KEY_RE.fullmatch(key):
        return False
    if not 0 < exp - iat <= THEFT_LIFE_MAX_SEC:  # a record lives 24 h, as theft_load checks too
        return False
    _theft[key] = Theft(key=key, agent=agent, kind="host_key" if kind == "host_key" else "session",
                        iat=float(iat), exp=float(exp))
    while len(_theft) > THEFT_MAX:
        oldest = min(_theft.values(), key=lambda t: t.iat).key
        del _theft[oldest]
        _theft_shown.discard(oldest)
    _theft_save(state)
    return True




def theft_load(state: str) -> int:
    """The pending records a server before a restart kept under `state`; the live ones are
    queued again (shown at the next session start or turn end). The number queued."""
    from .natsbus import agent_ok
    from .session_file import key_ok

    if not key_ok(state):
        return 0
    try:
        text = _theft_file(state).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    added = 0
    for row in text.splitlines():
        key, _, rest = row.partition("=")
        parts = rest.split(" ")
        if len(parts) != 4 or parts[0] not in ("session", "host_key"):
            continue
        try:
            iat, exp = float(parts[2]), float(parts[3])
        except ValueError:
            continue
        if not 0 < exp - iat <= THEFT_LIFE_MAX_SEC:
            # The login service's record lives 24 h (theft.go NoticeLifetime): a row that claims
            # longer was not written from such a record, so a planted file cannot hold a false
            # alarm for ever (review of #362).
            continue
        agent = "" if parts[1] == "-" else parts[1]
        if agent and not agent_ok(agent):
            continue
        added += theft_pending(agent, parts[0], key, iat, exp)
    return added


def theft_now(*, start: bool = False) -> list[Theft]:
    """The lines to show now: at a session start every live record, at a turn end those not
    shown at a turn end of this process yet."""
    return [t for t in _theft_live() if start or t.key not in _theft_shown]


def theft_line(*, start: bool = False) -> str:
    """The lines to show now as one text, '' for none (shown already, or expired)."""
    return "\n".join(t.line() for t in theft_now(start=start))


def theft_shown(key: str) -> bool:
    """The harness put the record's line into its terminal: no second one at a turn end of this
    process. False for a key that names no pending record."""
    if key not in _theft:
        return False
    _theft_shown.add(key)
    return True


def theft_reset() -> None:
    """Forget every pending line (tests)."""
    _theft.clear()
    _theft_shown.clear()
