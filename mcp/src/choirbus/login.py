"""The host's Keycloak login and its NATS user key (RT-6.34, ADR-014 points 6, 7, 9).

A building block for the NATS adapter that follows; nothing uses it yet, and
without `CB_LOGIN_ISSUER` and `CB_LOGIN_CLIENT_ID` it is off and changes
nothing. It delivers

* `access_token()`: a Keycloak access token with at least 60 s left, from the
  OAuth 2.0 device authorization grant (RFC 8628) on the first login and the
  refresh token grant afterwards. The client is public, no secret. Each
  refresh token is used once: the new one from every response is stored as
  soon as the token's issuer, client and person have been checked, and never
  sent again (Keycloak's reuse detection is off by decision, ADR-014 point 7).
* `nkey()`: the host's NATS user key, its public key and a `sign(nonce)`; the
  seed stays here (the login service's auth callout, services/auth/README.md,
  checks the signature over the server's nonce).

The MCP server the plugin starts over stdio logs in itself, with and without
corral (the one operating model, #154, the ADR-014 amendment of 2026-11-26): its
store is `keystore.default()` (the system keychain, else a 0600 file; under
corral that file is in the sandbox's own home).

After every approval and every refresh the token's issuer and client are
checked and its `preferred_username` must be the session's responsible human
(`owners.responsible_human`): only that human can approve the login. Another
person's token (or any, should no responsible human be set) is refused: its
refresh token is revoked in Keycloak, the tokens are dropped here, the refusal
is logged and told to the human, and `WrongHuman` is raised. Without a
responsible human no approval starts in the first place (`LoginError`). The refresh token is stored per (issuer, client,
human) under a file lock, so sessions of one OS user take turns. The host does not check the token's
signature; the login service does.

The approval link goes to the human at this machine (a browser, else the address
and code on this server's stderr) and to the responsible human as a direct
message (`login_notice`), never into a channel; never the device code. Secrets (tokens, seed) are never in a
log line, an exception, the environment or an argument vector; every object
here hides them in its repr.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import html
import ipaddress
import json
import logging
import math
import os
import re
import threading
import time
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, TypeVar
from urllib.parse import SplitResult, unquote_plus, urlsplit

import httpx
import nkeys

from . import keystore, owners, session_file, startstage
from .config import env
from .sandbox import corral_sandbox

if TYPE_CHECKING:
    from .port import ChatPort

log = logging.getLogger(__name__)
_T = TypeVar("_T")

SCOPE = "offline_access"  # no ID token (ADR-014); the role of the same name is checked on every token
ROLE = "offline_access"
MIN_LEFT_SEC = 60  # an access token handed out has at least this long to live
SLOW_DOWN_SEC = 5  # RFC 8628 3.5
DEFAULT_INTERVAL_SEC = 5
HTTP_TIMEOUT_SEC = 20.0
MAX_BACKOFF_SEC = 60  # growing wait after a network error or a 5xx while polling
COOLDOWN_SEC = 60  # after any approval that failed, no new approval for this long
MAX_TIME_SEC = 2 ** 34  # a token's times lie below this (the year 2514), far below what a float holds
MAX_LIFETIME_SEC = 86_400  # a token is held at most this long, whatever its times say
MAX_CAUSE_CHARS = 120  # the error text a cooldown reports, on one line
# The reasons a cooldown may carry. A mark is a file, so its reason is data, and only
# these are ever reported: anything else says "failed".
COOLDOWN_WHY = ("was declined", "expired", "was refused", "lacked the realm role", "failed")
# RT-6.34 step 10: after a declined approval the cooldown grows with each decline in a row - 1, 5,
# 15, then 60 min, the last the cap. Expiry, a refusal and a failure keep COOLDOWN_SEC; only an
# approval (or a refresh that works) resets the count, which the host's mark keeps across restarts.
DECLINE_COOLDOWN_SEC = (60, 300, 900, 3600)
# The mark's optional count: "<deadline> <why> declines=<n>"; a mark without it, as every one
# before 0.110.0, counts one decline when its reason is a decline and none otherwise.
_MARK_DECLINES = re.compile(r"(.*?) declines=(\d{1,4})")
# RT-6.34 step 10: new approvals a person may start on demand (the login command, `again`) per
# rolling hour; kept in memory, so a restart resets it.
AGAIN_MAX = 4
AGAIN_WINDOW_SEC = 3600.0
AGAIN_CAP_REASON = "too many new approvals this hour; restart the session"
# RT-6.34 step 11: the server's answer to a post, a file or a label that carries the waiting
# approval's code or link. Fixed: it never repeats what it found.
OUTBOUND_REFUSAL = ("refused: the text carries this session's waiting login approval code or link "
                    "(RT-6.34); they are for the responsible human at the machine, never for the bus")
LOCK_POLL_SEC = 0.2
# How long the login waits for another process's store lock before it stops with an error and the
# next reconnect tries again; a store that cannot lock at all goes on, as before (#427).
LOCK_WAIT_SEC = 30.0
NKEY_ENV = "CB_LOGIN_NKEY"


def shared_key() -> bool:
    """True when every session of this host uses one NATS key (`CB_LOGIN_NKEY=host`,
    decision 10, or its default for a session that may run without a bot): the agent's name
    then carries the session's own part (#163)."""
    return nkey_store() == "host"


def botless_expected(environ: Mapping[str, str] | None = None) -> bool:
    """Whether this session may run without a Mattermost bot, read from its settings alone,
    before any login: no bot token handed in, and its home, every guest channel and the lobby
    listed in CB_NATS_HOMES (the pre-filter of nobot.deferrable; the decision itself needs the
    login and comes later, nobot.decide)."""
    from . import compose

    if env("CB_MM_BOT_TOKEN", environ=environ).strip():
        return False
    # CB_MM_PROJECT_CHANNEL as client.channel_list reads it (comma-separated, a leading ~
    # dropped; the adapter is the composition root's alone, test_adapter_boundary)
    project = (n.strip().lstrip("~").strip() for n in env("CB_MM_PROJECT_CHANNEL", environ=environ).split(","))
    chans = [*(n for n in project if n), env("CB_MM_CHANNEL", "agents", environ=environ).strip().lstrip("~")]
    names = [c.lower() for c in chans if c]
    listed = compose.nats_homes_from_env(environ)
    return bool(names) and all(c in listed for c in names)


def nkey_store(environ: Mapping[str, str] | None = None) -> str:
    """Where the NATS user key lives: CB_LOGIN_NKEY when set (`ephemeral` or `host`, lower
    case; anything else is returned as given and refused by settings_from_env). Unset: `host`
    for a session that may run without a bot (botless_expected), so a restart keeps its NATS
    name and the state keyed by it (RT-6.34 step 7; the owner's go of 2026-11-29); `ephemeral`
    otherwise, as before: a session with a bot keys its state by the bot."""
    raw = env(NKEY_ENV, environ=environ).strip().lower()
    if raw:
        return raw
    return "host" if botless_expected(environ) else "ephemeral"


NKEY_STORES = ("ephemeral", "host")


class LoginError(Exception):
    """The login failed. Messages never carry a token or a seed."""


class ConfigError(LoginError):
    """CB_LOGIN_* is set wrongly."""


class ApprovalDenied(LoginError):
    """The human declined the device approval."""


class ApprovalExpired(LoginError):
    """The device code ran out before it was approved."""


class NoRole(LoginError):
    """The access token does not carry the realm role the NATS login needs."""


class WrongHuman(LoginError):
    """The approving person is not the session's responsible human; the tokens are dropped."""


class NotifyError(LoginError):
    """The approval link could not be delivered to the human."""


class NoBot(NotifyError):
    """No Mattermost bot in this session: the DM is not a way to the human just now, and its
    absence is no failure (the approval is the machine's, piece 14c-3, #427)."""


class CoolingDown(LoginError):
    """No new approval yet: the cooldown runs (RT-6.34 step 10)."""


class _Unreachable(LoginError):
    """Keycloak did not answer (network error); a poll tries again."""


@dataclass(frozen=True)
class Settings:
    issuer: str
    client_id: str
    nkey_store: str = "ephemeral"


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


# A device flow's user code as Keycloak prints it: 4-10 alphanumerics, optionally a
# second group after a hyphen (#198: never shown unchecked).
_USER_CODE = re.compile(r"[A-Za-z0-9]{4,10}(?:-[A-Za-z0-9]{4,10})?")


def _plain_grant(body: Mapping[str, Any]) -> tuple[str, str, str]:
    """The plain link, the complete one and the code of a device answer (the owner's go of
    2026-12-04): a code the person can type (`_USER_CODE`) and a plain `verification_uri`, with no
    query and without the code in it, else LoginError. Never the complete link instead: it carries
    the code, and Keycloak skips its code page (RISK-29). The hosts are checked by the caller."""
    uri, complete = str(body.get("verification_uri", "")), str(body.get("verification_uri_complete", ""))
    code = str(body.get("user_code", ""))
    if not _USER_CODE.fullmatch(code):
        raise LoginError("Keycloak gave no usable user_code: the approval needs a code the person types")
    folded = _SEPARATORS.sub("", unquote_plus(uri).casefold())
    if not uri or "?" in uri or _SEPARATORS.sub("", code.casefold()) in folded:
        raise LoginError("Keycloak gave no plain verification_uri: the approval needs the plain link, "
                         "where the person types the code")
    return uri, complete, code


def check_url(url: str, what: str) -> str:
    """https, or http on a loopback host only; no credentials, no fragment."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        raise ConfigError(f"{what} is not a URL") from None
    if parts.scheme == "https" and host:
        pass
    elif parts.scheme == "http" and _loopback(host):
        pass
    else:
        raise ConfigError(f"{what} must be https (http only on a loopback host)")
    if parts.username or parts.password or parts.fragment:
        raise ConfigError(f"{what} must not carry credentials or a fragment")
    return url


def _port(parts: SplitResult) -> int | None:
    try:
        return parts.port or {"https": 443, "http": 80}.get(parts.scheme)
    except ValueError:
        return None


def same_site(issuer: str, url: str) -> bool:
    """`url` has the issuer's scheme, host and port (so http only when the
    issuer itself is on loopback)."""
    try:
        mine, theirs = urlsplit(issuer), urlsplit(url)
    except ValueError:
        return False
    return (theirs.scheme == mine.scheme and (theirs.hostname or "") == (mine.hostname or "")
            and _port(mine) is not None and _port(theirs) == _port(mine))


class Deferred:
    """A store chosen on its first use, so that the choice (a keychain probe runs a
    subprocess) happens in the thread the first call runs in, never on the event loop."""

    def __init__(self, pick: Callable[[], keystore.KeyStore]) -> None:
        self._pick = pick
        self._store: keystore.KeyStore | None = None
        self._guard = threading.Lock()

    def __repr__(self) -> str:
        return f"Deferred({self._store!r})"

    def resolve(self) -> keystore.KeyStore:
        with self._guard:
            if self._store is None:
                self._store = self._pick()
            return self._store

    def load(self, name: str) -> str | None:
        return self.resolve().load(name)

    def save(self, name: str, value: str) -> None:
        self.resolve().save(name, value)

    def delete(self, name: str) -> None:
        self.resolve().delete(name)

    def try_lock(self, name: str) -> object | None:
        return self.resolve().try_lock(name)

    def unlock(self, handle: object) -> None:
        self.resolve().unlock(handle)


def default_store() -> keystore.KeyStore:
    """The store this process keeps the refresh token in: `keystore.default()`
    (the system keychain where there is one, else the 0600 file; under corral in
    the sandbox's own home, #154), chosen on first use off the event loop."""
    return Deferred(keystore.default)


def settings_from_env() -> Settings | None:
    """The settings, or None when the login is off. Both variables unset: off,
    with a warning. One without the other, or a wrong value: off, with the reason in
    the log. Each reason is also a failed start stage the person is told (#825)."""
    issuer, client = env("CB_LOGIN_ISSUER").strip(), env("CB_LOGIN_CLIENT_ID").strip()
    if not issuer and not client:
        log.warning("login is off: CB_LOGIN_ISSUER and CB_LOGIN_CLIENT_ID are not set (the console "
                    "serves them once a join URL is in place)")
        startstage.report("login", "no login is set up: the issuer and client id are not set",
                          "join a console: /choirbus:join (a join URL from the console's Add agent)")
        return None
    try:
        if not issuer or not client:
            raise ConfigError("CB_LOGIN_ISSUER and CB_LOGIN_CLIENT_ID must both be set")
        check_url(issuer, "CB_LOGIN_ISSUER")
        store = nkey_store()
        if store not in NKEY_STORES:
            raise ConfigError(f"{NKEY_ENV} must be one of: {', '.join(NKEY_STORES)}")
    except ConfigError as exc:
        log.error("login is off: %s", exc)
        startstage.report("login", f"the login is off: {exc}",
                          "correct the login settings as the text says, then restart the session")
        return None
    startstage.clear("login")  # a set-up login: an earlier refusal of its settings is over
    return Settings(issuer=issuer.rstrip("/"), client_id=client, nkey_store=store)


@dataclass(frozen=True, repr=False)
class DeviceGrant:
    """What the human needs to approve: link and code, no secret. A person is shown only the plain
    `verification_uri` and the code to type there (the owner's go of 2026-12-04): opened with the
    complete link, Keycloak skips its code page, so the code a person types, which only their own
    machine shows, is the device flow's defence against a link someone else sends (RISK-29).
    `verification_uri_complete` is kept for the outbound check alone (RT-6.34 step 11)."""
    verification_uri: str
    verification_uri_complete: str
    user_code: str
    expires_in: int

    def __repr__(self) -> str:
        return f"DeviceGrant(expires_in={self.expires_in})"


class Notifier(Protocol):
    """Tells the responsible human; the DM and ask texts are in login_notice."""

    async def start(self) -> None:
        """At the start of the login: settle an ask an earlier session left open."""
        ...

    async def waiting(self, grant: DeviceGrant) -> str | None:
        """The approval link and code to the human, in a DM only; the ask in the home. Raises NotifyError.
        "approval" when the responsible human was asked by DM (RT-6.34 step 9's `by`), else None."""
        ...

    async def settled(self, outcome: str) -> None:
        """The approval ended: approved, denied, expired, refused (another person), failed."""
        ...

    async def refused(self) -> None:
        """Another person than the human approved: tell the human, no token content."""
        ...


@dataclass(frozen=True)
class LoginState:
    """The login as `bus_info.login` and the login command show it (RT-6.34 step 9): never a token.

    `state` is one of `token` (the last token request gave a token; never called `on_bus`, which is
    `bus_info`'s word for the whole session, a home granted and the bus up), `waiting` (a grant waits;
    `by` is "link" for the device link at this machine or "approval" when the responsible human
    was asked by DM; `left` its seconds, `link` and `code` only when they pass `pending_line`'s
    check), `cooling` (no approval before `again_in` s; `why` one of COOLDOWN_WHY, `declines` in a
    row), `error` (the last failure), `starting` (a request is under way, or none ended yet) or
    `none` (no login in this session, `describe(None)`). `error` is the exception behind a
    cooldown or an error, for the caller's cause rule (`server._cause_text`), never shown raw."""
    state: str
    by: str = ""
    left: int = 0
    link: str = field(default="", repr=False)
    code: str = field(default="", repr=False)
    why: str = ""
    again_in: int = 0
    declines: int = 0
    error: BaseException | None = field(default=None, repr=False)
    # `token`: who the token's person is, its `preferred_username` as checked (#772: the "logged in
    # as" line of /choirbus:join, for the person's terminal through the hook API)
    user: str = ""


@dataclass(frozen=True)
class NKey:
    public_key: str
    sign: Callable[[bytes], bytes] = field(repr=False)

    def __repr__(self) -> str:
        return f"NKey(public_key={self.public_key!r})"


@dataclass(repr=False)
class _Tokens:
    access: str = ""
    expires_at: float = 0.0  # monotonic clock
    # The same end on this host's wall clock: the monotonic one stands still while the
    # machine sleeps. Time received plus the token's lifetime, never its exp as such,
    # since this host's clock may run apart from the issuer's (RT-6.34 step 3).
    wall_until: float = 0.0

    def __repr__(self) -> str:
        return "_Tokens(<hidden>)"


def payload_of(token: str) -> dict[str, Any]:
    """A JWT's payload, unverified (the login service verifies the token)."""
    try:
        seg = token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(seg + "=" * (-len(seg) % 4)))
    except (IndexError, ValueError, binascii.Error):
        raise LoginError("the access token is not a JWT") from None
    if not isinstance(data, dict):
        raise LoginError("the access token's payload is not an object")
    return data


class Login:
    def __init__(self, settings: Settings, *, store: keystore.KeyStore | None = None,
                 nkey_store: keystore.KeyStore | None = None,
                 notifier: Notifier | None = None,
                 human: Callable[[], str] = owners.responsible_human,
                 http: httpx.AsyncClient | None = None,
                 now: Callable[[], float] = time.monotonic,
                 wall: Callable[[], float] = time.time,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 migrate: bool = False) -> None:
        self.settings = settings
        # keystore.default() is chosen on first use, which is off the event loop (_io).
        self._store: keystore.KeyStore = store if store is not None else Deferred(keystore.default)
        self._migrate = migrate
        if nkey_store is None:
            nkey_store = self._store if settings.nkey_store == "host" else keystore.Ephemeral()
        self._nkey_store = nkey_store
        self._notifier = notifier
        self._human = human
        self._http = http
        self._now = now
        self._wall = wall
        self._sleep = sleep
        self._tokens = _Tokens()
        # The approval the human must give right now, for the harness to show in
        # its own TUI (#198): link and code only, never a token; None outside the
        # wait. `_shown` keeps the line to once per login.
        self._pending: DeviceGrant | None = None
        self._pending_until = 0.0
        self._pending_by = ""  # "link" or "approval": how the human was told (RT-6.34 step 9)
        self._shown = False
        # RT-6.34 step 9: what the last token request ended in, for `state()`.
        self._ok = False
        self._user = ""  # the last accepted token's preferred_username (#772)
        self._last_error: BaseException | None = None
        self._busy = 0  # token requests (and an `again` about to start one) under way
        # RT-6.34 step 10: when `again` started an approval, for the hourly bound; and its task.
        self._again_at: list[float] = []
        self._again_task: asyncio.Task[None] | None = None
        self._endpoints: dict[str, str] | None = None
        self._lock = asyncio.Lock()
        self._cooldown_until = 0.0
        self._cooldown_why = ""
        self._cooldown_cause = ""  # the error behind this object's own "failed" cooldown
        self._cooldown_exc: BaseException | None = None  # ... as the exception, for state()
        self._declines = 0  # declined approvals in a row, from the host's mark (RT-6.34 step 10)
        self._mark_seen = 0.0  # the stored deadline this object has taken in, 0 for none
        self._mark_until = 0.0  # ... and the effective (capped) deadline that gave
        self._nkey: nkeys.KeyPair | None = None
        self._nkey_guard = threading.Lock()

    def __repr__(self) -> str:
        return (f"Login(issuer={self.settings.issuer!r}, client_id={self.settings.client_id!r}, "
                f"token={'held' if self._tokens.access else 'none'})")

    # --- the user nkey --------------------------------------------------------
    def nkey(self) -> NKey:
        """The host's NATS user key: loaded from its store (`CB_LOGIN_NKEY=host`)
        or new for this process. The seed stays here."""
        with self._nkey_guard:  # one key, whichever thread asks first
            if self._nkey is None:
                seed: str | None = None
                try:
                    seed = self._nkey_store.load(keystore.NKEY_SEED)
                except (keystore.KeyStoreError, OSError) as exc:
                    log.warning("stored nkey not used: %s", type(exc).__name__ if isinstance(exc, OSError) else exc)
                kp = None
                if seed:
                    try:
                        kp = nkeys.from_seed(seed.encode("ascii"))
                    except (nkeys.NkeysError, UnicodeEncodeError, ValueError):
                        log.warning("stored nkey seed is not valid: a new one is made")
                if kp is None:
                    new_seed = nkeys.encode_seed(os.urandom(32), nkeys.PREFIX_BYTE_USER)
                    kp = nkeys.from_seed(new_seed)
                    try:
                        self._nkey_store.save(keystore.NKEY_SEED, bytes(new_seed).decode("ascii"))
                    except (keystore.KeyStoreError, OSError) as exc:
                        log.warning("nkey seed not stored: %s", type(exc).__name__)
                self._nkey = kp
        kp = self._nkey

        def sign(nonce: bytes) -> bytes:
            return bytes(kp.sign(nonce))

        return NKey(public_key=bytes(kp.public_key).decode("ascii"), sign=sign)

    # --- the access token -----------------------------------------------------
    async def access_token(self) -> str:
        """An access token with at least 60 s left: the held one, a refresh,
        or (the first time, or after invalid_grant) a new device approval.
        Callers wait for the one running approval and share its result. What it
        ended in is kept for `state()` (RT-6.34 step 9); a refusal inside the
        cooldown leaves the error behind the cooldown as the one to show."""
        self._busy += 1
        try:
            token = await self._access_token()
        except CoolingDown:
            raise
        except Exception as exc:
            self._ok, self._last_error = False, exc
            raise
        finally:
            self._busy -= 1
        self._ok, self._last_error = True, None
        return token

    async def _access_token(self) -> str:
        async with self._lock:
            if self._fresh():
                return self._tokens.access
            self._tokens = _Tokens()
            human = self._human().strip()
            if self._migrate:  # first, so a stored seed moves rather than being replaced
                self._migrate = False
                await self._io(self._migrate_old, human)
            await self._io(self.nkey)  # loaded off the event loop: a keychain call blocks
            if not human:
                raise LoginError("no responsible human to approve a login "
                                 "(set CB_RESPONSIBLE_HUMAN or CB_TRUSTED_HUMANS)")
            entry = keystore.refresh_entry(self.settings.issuer, self.settings.client_id, human)
            async with self._file_lock(entry):
                # The mark on the host, whoever left it: a cooldown another process set
                # while this one was running counts too, so it is read before every
                # decision to start an approval, not once per object (measured in the
                # lab: three Keycloak links in two minutes for what the human saw as one
                # agent).
                await self._io(self._load_cooldown, human)
                # Loaded only now: another process may have refreshed meanwhile,
                # and its stored token is the one to use, never the old one.
                refresh = await self._io(self._stored_refresh, human)
                if refresh:
                    try:
                        await self._refresh(refresh, human)
                        await self._io(self._clear_cooldown, human)
                        return self._tokens.access
                    except _InvalidGrant:
                        log.info("login: the refresh token is no longer valid, asking for a new approval")
                        await self._io(self._drop_refresh, human)
                wait = self._cooldown_until - self._now()
                if wait > 0:
                    # The first error, where this process saw it: "failed" alone hides
                    # whether Keycloak was down or no DM could go out.
                    cause = f" ({self._cooldown_cause})" if self._cooldown_cause else ""
                    raise CoolingDown(f"the last approval {self._cooldown_why}{cause}; "
                                      f"a new one starts in {int(wait) + 1} s")
                try:
                    await self._approve(human)
                except LoginError as exc:
                    # Any failure, not only a denial: else every call would
                    # send a new DM and leave a new session open in Keycloak.
                    if self._cooldown_until <= self._now():
                        if isinstance(exc, NoRole):
                            await self._io(self._cool_down, "lacked the realm role", human, "", exc)
                        else:
                            await self._io(self._cool_down, "failed", human, str(exc), exc)
                    raise
                await self._io(self._clear_cooldown, human)
                return self._tokens.access

    def _fresh(self) -> bool:
        t = self._tokens
        return bool(t.access) and t.expires_at - self._now() >= MIN_LEFT_SEC \
            and t.wall_until - self._wall() >= MIN_LEFT_SEC

    @contextlib.asynccontextmanager
    async def _file_lock(self, entry: str) -> AsyncIterator[None]:
        """The store's lock for this token's entry (flock for a HostFile), taken
        without blocking the event loop. When the store itself cannot lock (`try_lock` raises
        `KeyStoreError` or `OSError`: there is no lock to take), the login goes on as before;
        when another process holds the lock for LOCK_WAIT_SEC, a LoginError names it and the login
        stops — an approval that waits for the device (it holds the lock for `expires_in`) or a
        stopped server makes the wait, and the session's next NATS reconnect tries again (#427)."""
        handle: object | None = None
        deadline = time.monotonic() + LOCK_WAIT_SEC
        try:
            while (handle := await self._io(self._store.try_lock, entry)) is None:
                if time.monotonic() >= deadline:
                    # Never refresh or approve without the lock: two processes would ask twice,
                    # and the later refresh would drop the other's token (#427).
                    raise LoginError(
                        f"the store's lock for {entry} is held by another process of this user "
                        f"after {LOCK_WAIT_SEC:.0f} s (an approval waiting for the device, or a "
                        f"server that did not end); the login stops, the next reconnect tries again")
                await asyncio.sleep(LOCK_POLL_SEC)
        except (keystore.KeyStoreError, OSError) as exc:
            log.warning("login: the store's lock is not taken (%s)", type(exc).__name__)
        try:
            yield
        finally:
            if handle is not None:
                try:
                    await self._io(self._store.unlock, handle)
                except OSError:
                    pass

    @staticmethod
    async def _io(fn: Callable[..., _T], *args: Any) -> _T:
        """A store call off the event loop: a keychain answers through a
        subprocess, and the MCP handshake must not wait for it."""
        return await asyncio.to_thread(fn, *args)

    def _migrate_old(self, human: str) -> None:
        """Once, under each entry's lock (migrate_from's), outside corral only: the token, its cooldown and the
        nkey seed an earlier version kept in the host's state directory move to this
        store (keystore.migrate_from). Under corral that directory is not reachable."""
        old = keystore.HostFile(session_file.host_state_dir() / "login")
        names = [keystore.NKEY_SEED]
        if human:
            names[:0] = [self._entry(human),
                         keystore.cooldown_entry(self.settings.issuer, self.settings.client_id, human)]
        try:
            # The store itself, never the Deferred wrapper: migrate_from leaves a store
            # at the old place alone only when it sees what it is (else it wipes it).
            new = self._store.resolve() if isinstance(self._store, Deferred) else self._store
            keystore.migrate_from(old, new, names)
        except (keystore.KeyStoreError, OSError) as exc:
            log.warning("login: the earlier store was not taken over (%s)", type(exc).__name__)

    async def forget(self) -> None:
        """Drop every token, in memory and in the store (off the event loop)."""
        self._tokens = _Tokens()
        await self._io(self._drop_refresh, self._human().strip())

    def _entry(self, human: str) -> str:
        return keystore.refresh_entry(self.settings.issuer, self.settings.client_id, human)

    def _stored_refresh(self, human: str) -> str | None:
        """The refresh token stored for (issuer, client, human); a file whose
        recorded three values differ is treated as missing."""
        try:
            raw = self._store.load(self._entry(human))
            if not raw:
                return None
            data = json.loads(raw)
        except keystore.KeyStoreError as exc:
            log.warning("stored refresh token not used: %s", exc)
            return None
        except OSError as exc:  # the store's choice or a keychain call failed
            log.warning("stored refresh token not used: %s", type(exc).__name__)
            return None
        except ValueError:
            log.warning("stored refresh token not used: not readable")
            return None
        if (not isinstance(data, dict) or data.get("issuer") != self.settings.issuer
                or data.get("client_id") != self.settings.client_id
                or str(data.get("human", "")).casefold() != human.casefold()):
            log.warning("stored refresh token not used: it belongs to another issuer, client or person")
            return None
        token = data.get("token")
        return token if isinstance(token, str) and token else None

    def _store_refresh(self, token: str, human: str) -> None:
        value = json.dumps({"issuer": self.settings.issuer, "client_id": self.settings.client_id,
                            "human": human.casefold(), "token": token})
        try:
            self._store.save(self._entry(human), value)
        except (keystore.KeyStoreError, OSError) as exc:
            log.warning("refresh token not stored: %s", type(exc).__name__)

    def _drop_refresh(self, human: str) -> None:
        if not human:
            return
        try:
            self._store.delete(self._entry(human))
        except (keystore.KeyStoreError, OSError) as exc:
            log.warning("stored refresh token not removed: %s", type(exc).__name__)

    # --- Keycloak ---------------------------------------------------------------
    async def _post(self, url: str, data: dict[str, str]) -> httpx.Response:
        try:
            if self._http is not None:
                return await self._http.post(url, data=data)
            async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SEC) as client:
                return await client.post(url, data=data)
        except httpx.HTTPError as exc:
            raise _Unreachable(f"Keycloak not reachable ({type(exc).__name__})") from None

    async def _discover(self) -> dict[str, str]:
        if self._endpoints is None:
            url = f"{self.settings.issuer}/.well-known/openid-configuration"
            try:
                if self._http is not None:
                    resp = await self._http.get(url)
                else:
                    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SEC) as client:
                        resp = await client.get(url)
                resp.raise_for_status()
                doc = resp.json()
            except (httpx.HTTPError, ValueError) as exc:
                raise LoginError(f"Keycloak's discovery document not read ({type(exc).__name__})") from None
            if not isinstance(doc, dict) or str(doc.get("issuer", "")).rstrip("/") != self.settings.issuer:
                raise LoginError("Keycloak's discovery document names another issuer")
            found: dict[str, str] = {}
            for key in ("device_authorization_endpoint", "token_endpoint", "revocation_endpoint"):
                value = doc.get(key)
                if value is None and key == "revocation_endpoint":
                    continue  # optional: without it a wrong person's token is only dropped here
                if not isinstance(value, str):
                    raise LoginError(f"Keycloak's discovery document has no {key}")
                found[key] = self._same_site(check_url(value, key), key)
            self._endpoints = found
        return self._endpoints

    def _same_site(self, url: str, what: str) -> str:
        """The URL has the issuer's scheme, host and port (same_site)."""
        if not same_site(self.settings.issuer, url):
            raise LoginError(f"{what} is not on the issuer's host")
        return url

    async def _approve(self, human: str) -> None:
        if self._notifier is None:
            raise NotifyError("no way to tell the human about the approval")
        endpoints = await self._discover()
        resp = await self._post(endpoints["device_authorization_endpoint"],
                                {"client_id": self.settings.client_id, "scope": SCOPE})
        body = _json(resp)
        if resp.status_code != 200 or not isinstance(body.get("device_code"), str):
            raise LoginError(f"the device authorization was refused ({_error_of(body, resp)})")
        device_code = str(body["device_code"])
        uri, complete, code = _plain_grant(body)
        try:
            self._same_site(check_url(uri, "verification_uri"), "verification_uri")
            if complete:
                self._same_site(check_url(complete, "verification_uri_complete"), "verification_uri_complete")
        except ConfigError as exc:
            raise LoginError(f"the approval link is not usable ({exc})") from None
        grant = DeviceGrant(
            verification_uri=uri, verification_uri_complete=complete,
            user_code=code,
            expires_in=_int(body.get("expires_in"), 600))
        self._pending, self._shown, self._pending_by = grant, False, "link"
        self._pending_until = self._now() + grant.expires_in
        interval = max(1, _int(body.get("interval"), DEFAULT_INTERVAL_SEC))
        deadline = self._now() + grant.expires_in
        outcome = "failed"
        try:
            try:
                by = await self._notifier.waiting(grant)
            except NotifyError:
                raise
            except Exception as exc:  # noqa: BLE001 - nothing was delivered: fail closed
                raise NotifyError(f"the approval link was not delivered ({type(exc).__name__})") from None
            # RT-6.34 step 9: asked by DM, the human approves from there; else the link at this machine.
            self._pending_by = "approval" if by == "approval" else "link"
            outcome = await self._poll(endpoints["token_endpoint"], device_code, interval, deadline, human)
        except ApprovalDenied as exc:
            outcome = "denied"
            await self._io(self._cool_down, "was declined", human, "", exc)
            raise
        except ApprovalExpired as exc:
            outcome = "expired"
            await self._io(self._cool_down, "expired", human, "", exc)
            raise
        except WrongHuman as exc:
            outcome = "refused"
            await self._io(self._cool_down, "was refused", human, "", exc)
            raise
        finally:
            self._pending, self._pending_until, self._pending_by = None, 0.0, ""
            await self._settle(outcome)

    def pending(self) -> DeviceGrant | None:
        """The approval waiting right now, for the harness to show in its terminal
        (#198): link and code only, and None once it was shown or the wait ended."""
        return None if self._shown else self._pending

    def shown(self) -> None:
        """The line went out (a hook's notice or a plugin's): never a second one."""
        self._shown = True

    def pending_line(self) -> tuple[str, str, int] | None:
        """The waiting approval as (link, code, seconds left) for a terminal (#198),
        checked: an https link on the issuer's own host and port, a code in the
        device flow's alphabet, nothing unprintable. None when nothing waits, it was
        shown, the grant would not survive the check, or its time is over."""
        return None if self._shown else self._checked_grant()

    def _checked_grant(self) -> tuple[str, str, int] | None:
        """`pending_line`'s check, whether or not the line was shown: for `state()`."""
        grant = self._pending
        if grant is None:
            return None
        link = grant.verification_uri  # never the complete one: the person types the code (RISK-29)
        try:
            check_url(link, "verification_uri")
        except ConfigError:
            return None
        if not same_site(self.settings.issuer, link):
            return None
        code = "".join(ch for ch in grant.user_code if ch.isprintable()).strip()
        if not _USER_CODE.fullmatch(code):
            return None
        # The time it has left, not the grant's original span: a harness says so.
        left = int(self._pending_until - self._now())
        return (link, code, left) if left > 0 else None

    def _cool_down(self, why: str, human: str = "", cause: str = "",
                   exc: BaseException | None = None) -> None:
        """`cause` is the error's own text, kept in this object only: the mark on the
        host carries one of the fixed reasons, never a text. A decline counts one more
        in a row and cools down longer (RT-6.34 step 10)."""
        if why == "was declined":
            self._declines += 1
        span = cooldown_span(why, self._declines)
        self._cooldown_until = self._now() + span
        self._cooldown_why = why
        self._cooldown_cause = " ".join(cause.split())[:MAX_CAUSE_CHARS]
        self._cooldown_exc = exc
        self._save_cooldown(human, span)

    def _load_cooldown(self, human: str) -> None:
        """The cooldown the host recorded, if it still runs, with the reason recorded.

        The deadline is a wall-clock one: the monotonic clock stands still while the
        machine sleeps, and a stored one of those would mean nothing in the next
        process. A mark is taken in once - the raw deadline and the capped one that
        gave - so a second read arms nothing, while a later mark, from another session,
        still wins over it.
        """
        if not human:
            return
        try:
            raw = self._store.load(keystore.cooldown_entry(
                self.settings.issuer, self.settings.client_id, human))
            if not raw:
                # No mark: the count this process holds stays; only an approval resets it
                # (_clear_cooldown), so a removed mark resets it only across a restart (the
                # crown's read of c2685467, RT-6.34 step 10)
                return
            until, why, declines = _parse_mark(raw)
        except (keystore.KeyStoreError, OSError, ValueError):
            return
        # also from a mark whose deadline is over: the count lasts; never lower than this
        # process's own count, which an edited mark cannot take back
        self._declines = max(self._declines, declines)
        if not math.isfinite(until) or until == self._mark_seen:
            return  # no deadline, or the mark this object has already taken in
        # Nothing writes a mark further ahead than the cooldown itself, so a later
        # deadline is a wall clock that moved backwards: it must not hold approvals off
        # for the length of the jump, since nothing would clear the mark before then.
        # The deadline is capped, not the remainder: capped per call, every call would
        # arm another span and the lock would last the whole jump. The cap is the mark's own
        # span, the decline backoff's included (RT-6.34 step 10).
        effective = min(until, self._wall() + cooldown_span(why, declines))
        if effective <= self._mark_until:
            return  # a mark this object already has, or one that ends no later
        self._mark_seen, self._mark_until = until, effective
        left = effective - self._wall()
        if left > 0:
            self._cooldown_until = self._now() + left
            self._cooldown_why = why
            self._cooldown_cause = ""  # another process's failure: its error is not known here
            self._cooldown_exc = None

    def _save_cooldown(self, human: str, span: int = COOLDOWN_SEC) -> None:
        """The mark beside the token: the deadline and why, so the next process says
        what happened and not only how long is left; and the declines in a row when the
        reason does not imply them (RT-6.34 step 10: `<deadline> <why>[ declines=<n>]`)."""
        if not human:
            return
        until = self._wall() + span
        self._mark_seen = self._mark_until = until
        implied = 1 if self._cooldown_why == "was declined" else 0
        count = f" declines={self._declines}" if self._declines != implied else ""
        try:
            self._store.save(keystore.cooldown_entry(
                self.settings.issuer, self.settings.client_id, human),
                f"{until} {self._cooldown_why}{count}")
        except (keystore.KeyStoreError, OSError) as exc:
            log.warning("login cooldown not stored: %s", type(exc).__name__)

    def _clear_cooldown(self, human: str) -> None:
        """A login that worked leaves no mark: the next process starts clean."""
        self._cooldown_until = 0.0
        self._cooldown_why = ""
        self._cooldown_cause = ""
        self._cooldown_exc = None
        self._declines = 0  # an approval (or a refresh that works) ends the declines in a row
        self._mark_seen = 0.0
        self._mark_until = 0.0
        if not human:
            return
        try:
            self._store.delete(keystore.cooldown_entry(
                self.settings.issuer, self.settings.client_id, human))
        except (keystore.KeyStoreError, OSError) as exc:
            log.warning("login cooldown not cleared: %s", type(exc).__name__)

    async def _settle(self, outcome: str) -> None:
        if self._notifier is None:
            return
        try:
            await self._notifier.settled(outcome)
        except Exception as exc:  # noqa: BLE001 - the login's result stands
            log.warning("login: the ask was not settled (%s)", type(exc).__name__)

    async def _poll(self, token_url: str, device_code: str, interval: int, deadline: float,
                    human: str) -> str:
        delay = interval
        while True:
            await self._sleep(delay)
            if self._now() > deadline:
                raise ApprovalExpired("the device code expired")
            try:
                sent = (self._now(), self._wall())
                resp = await self._post(token_url, {
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "device_code": device_code, "client_id": self.settings.client_id})
            except _Unreachable as exc:
                log.info("login: %s; trying again", exc)
                delay = min(delay * 2, MAX_BACKOFF_SEC)
                continue
            if resp.status_code >= 500:
                log.info("login: Keycloak answered HTTP %s; trying again", resp.status_code)
                delay = min(delay * 2, MAX_BACKOFF_SEC)
                continue
            delay = interval
            body = _json(resp)
            if resp.status_code == 200:
                await self._accept(body, human, sent)
                return "approved"
            code = body.get("error")
            if code == "authorization_pending":
                continue
            if code == "slow_down":
                interval += SLOW_DOWN_SEC
                delay = interval
            elif code == "access_denied":
                raise ApprovalDenied("the approval was declined")
            elif code == "expired_token":
                raise ApprovalExpired("the device code expired")
            else:
                raise LoginError(f"the token request failed ({_error_of(body, resp)})")

    async def _refresh(self, refresh_token: str, human: str) -> None:
        endpoints = await self._discover()
        sent = (self._now(), self._wall())
        resp = await self._post(endpoints["token_endpoint"], {
            "grant_type": "refresh_token", "refresh_token": refresh_token,
            "client_id": self.settings.client_id})
        body = _json(resp)
        if resp.status_code == 200:
            await self._accept(body, human, sent)
            return
        if body.get("error") == "invalid_grant":
            raise _InvalidGrant
        raise LoginError(f"the refresh failed ({_error_of(body, resp)})")

    async def _accept(self, body: dict[str, Any], human: str, sent: tuple[float, float]) -> None:
        """A token response: the token's issuer, client and person are checked
        first; only then is the new refresh token stored. `sent` is the monotonic
        and the wall time the request went out: the lifetime counts from there,
        never from the answer, so a slow answer only shortens it."""
        access, refresh = body.get("access_token"), body.get("refresh_token")
        if not isinstance(access, str) or not access:
            raise LoginError("the token response has no access token")
        if not isinstance(refresh, str) or not refresh:
            raise LoginError("the token response has no refresh token (is the offline_access scope allowed?)")
        claims = payload_of(access)
        who = claims.get("preferred_username")
        if not human or not isinstance(who, str) or who.casefold() != human.casefold():
            await self._revoke(refresh)
            self._tokens = _Tokens()
            await self._io(self._drop_refresh, human)
            log.error("login refused: the approving person is not the responsible human; tokens dropped")
            if self._notifier is not None:
                try:
                    await self._notifier.refused()
                except Exception as exc:  # noqa: BLE001
                    log.warning("login: the human was not told (%s)", type(exc).__name__)
            raise WrongHuman("the approving person is not the responsible human")
        try:
            if str(claims.get("iss", "")).rstrip("/") != self.settings.issuer:
                raise LoginError("the access token comes from another issuer")
            if claims.get("azp") != self.settings.client_id:
                raise LoginError("the access token was issued to another client")
            access_info = claims.get("realm_access")
            roles = access_info.get("roles") if isinstance(access_info, dict) else None
            if not isinstance(roles, list) or ROLE not in roles:
                raise NoRole(f"the access token does not carry the realm role {ROLE}")
            lifetime = _lifetime(body, claims, sent[1])
        except LoginError:
            # Never stored, so never used: revoked, or its session stays open in Keycloak.
            await self._revoke(refresh)
            raise
        await self._io(self._store_refresh, refresh, human)
        self._tokens = _Tokens(access=access, expires_at=sent[0] + lifetime,
                               wall_until=sent[1] + lifetime)
        self._user = who

    async def _revoke(self, refresh_token: str) -> None:
        """A refresh token that is not kept (another person's, or a token that
        failed its checks) is revoked in Keycloak, best effort."""
        try:
            url = (await self._discover()).get("revocation_endpoint")
            if not url:
                log.warning("login: Keycloak offers no revocation endpoint; the token is only dropped here")
                return
            resp = await self._post(url, {"token": refresh_token, "token_type_hint": "refresh_token",
                                          "client_id": self.settings.client_id})
            if resp.status_code != 200:
                log.warning("login: the dropped token was not revoked (HTTP %s)", resp.status_code)
        except LoginError as exc:
            log.warning("login: the dropped token was not revoked (%s)", exc)

    async def run(self) -> None:
        """Background task: log in once at start (a stored refresh token needs
        no approval); never raises, the session does not wait for it. What it
        ended in stays for `state()` (RT-6.34 step 9)."""
        if self._notifier is not None:
            try:
                await self._notifier.start()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - an orphaned ask stays open, no more
                log.warning("login: an earlier ask was not settled (%s)", type(exc).__name__)
        await self._attempt()

    async def _attempt(self) -> None:
        """One token request that never raises: the start's, or one `again` asked for."""
        try:
            await self.access_token()
            # Warning: Claude Code's MCP log keeps warnings and errors, and the login coming
            # up is exactly what the human waits for (#427).
            log.warning("login: ready")
            startstage.clear("login")
        except asyncio.CancelledError:
            raise
        except LoginError as exc:
            log.warning("login: %s", exc)
        except Exception as exc:  # noqa: BLE001
            log.warning("login failed (%s)", type(exc).__name__)

    # --- the state, a new approval on demand, the outbound check (RT-6.34 steps 9-11) ---
    def state(self) -> LoginState:
        """The login now, for `bus_info.login` and the login command (RT-6.34 step 9).
        In this order: a grant that waits, a cooldown that runs, a request under way,
        the last request's token or error. Never a token."""
        now = self._now()
        if self._pending is not None and self._pending_until > now:
            line = self._checked_grant()
            link, code = (line[0], line[1]) if line else ("", "")
            return LoginState("waiting", by=self._pending_by or "link",
                              left=int(self._pending_until - now), link=link, code=code)
        wait = self._cooldown_until - now
        if wait > 0:
            return LoginState("cooling", why=self._cooldown_why or "failed", again_in=int(wait) + 1,
                              declines=self._declines, error=self._cooldown_exc)
        if self._busy:
            return LoginState("starting")
        if self._ok:
            return LoginState("token", user=self._user)
        if self._last_error is not None:
            return LoginState("error", error=self._last_error)
        return LoginState("starting")

    def again(self) -> str:
        """A new approval now, on the person's demand (the login command, RT-6.34 step 10),
        instead of at the next NATS reconnect; in the background, as `run` does. Nothing
        while a grant waits, a cooldown runs (never shortened: the request reads the host's
        mark again), a request is under way or the last one gave a token. '' when started
        or refused by the state, which says why; AGAIN_CAP_REASON over AGAIN_MAX an hour."""
        if self.state().state in ("waiting", "cooling", "token") or self._busy or self._fresh():
            return ""
        now = self._now()
        self._again_at = [t for t in self._again_at if now - t < AGAIN_WINDOW_SEC]
        if len(self._again_at) >= AGAIN_MAX:
            return AGAIN_CAP_REASON
        self._again_at.append(now)
        self._busy += 1  # "starting" from now on, not only once the task runs

        async def attempt() -> None:
            try:
                await self._attempt()
            finally:
                self._busy -= 1

        self._again_task = asyncio.create_task(attempt())
        return ""

    def cancel(self) -> None:
        """The server stops: a request `again` started ends with it."""
        if self._again_task is not None:
            self._again_task.cancel()
            self._again_task = None

    def carries(self, text: str) -> bool:
        """Whether `text` holds the waiting grant's user code or its verification link in
        any spelling (RT-6.34 step 11): case, blanks, hyphens and other separators inside
        the code ignored; percent-encoded once or twice; the link with or without its
        scheme. Not caught by design: the code split over two texts, and the link cut
        after its host (the issuer's host alone would stop ordinary posts)."""
        grant = self._pending
        return bool(text) and grant is not None and grant_in(grant, text)


class _InvalidGrant(Exception):
    pass


def _json(resp: httpx.Response) -> dict[str, Any]:
    try:
        body = resp.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _error_of(body: dict[str, Any], resp: httpx.Response) -> str:
    code = body.get("error")
    if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,39}", code):
        return code
    return f"HTTP {resp.status_code}"


def _time_claim(claims: dict[str, Any], name: str) -> float | None:
    """A token's `exp` or `iat`: absent is None; anything but a positive number below
    MAX_TIME_SEC is a LoginError. A NaN made no token fresh, and an integer too large
    for a float raised OverflowError after the token was stored; both need a hostile
    issuer."""
    value = claims.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 < value < MAX_TIME_SEC:
        raise LoginError(f"the access token's {name} is not a usable time")
    return float(value)


def _lifetime(body: dict[str, Any], claims: dict[str, Any], wall: float) -> float:
    """How long a token lives from `wall`, the time its request went out, in seconds:
    the shorter of the response's `expires_in` and the token's own `exp - iat`, and
    never more than MAX_LIFETIME_SEC. Both are durations, so a host clock that runs
    ahead of the issuer's does not make every token stale (RT-6.34 step 3). Only a
    token without `iat` is measured against this host's clock; one with no lifetime
    at all gets 60 s, as before."""
    exp, iat = _time_claim(claims, "exp"), _time_claim(claims, "iat")
    spans: list[float] = []
    expires_in = body.get("expires_in")
    # A number, int or float (not a bool); NaN and infinity fail the range check.
    if isinstance(expires_in, int | float) and not isinstance(expires_in, bool) \
            and 0 < expires_in < MAX_TIME_SEC:
        spans.append(float(expires_in))
    if exp is not None and iat is not None:
        if exp <= iat:
            raise LoginError("the access token expires before it was issued")
        spans.append(exp - iat)
    elif exp is not None:
        spans.append(exp - wall)
    return min(*spans, MAX_LIFETIME_SEC) if spans else 60.0


def _int(value: object, default: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else default


def cooldown_span(why: str, declines: int) -> int:
    """How long a cooldown for `why` lasts (RT-6.34 step 10): the decline backoff after
    the n-th decline in a row, else COOLDOWN_SEC."""
    if why == "was declined" and declines > 0:
        return DECLINE_COOLDOWN_SEC[min(declines, len(DECLINE_COOLDOWN_SEC)) - 1]
    return COOLDOWN_SEC


def _parse_mark(raw: str) -> tuple[float, str, int]:
    """A cooldown mark as (deadline, reason, declines in a row); raises ValueError. A reason
    not in COOLDOWN_WHY reads "failed"; a mark without its count counts one decline when
    its reason is one (the form before 0.110.0)."""
    until_text, _, rest = raw.partition(" ")
    until = float(until_text)
    m = _MARK_DECLINES.fullmatch(rest)
    why, count = (m[1], int(m[2])) if m else (rest, -1)
    if why not in COOLDOWN_WHY:
        why = "failed"
    if count < 0:
        count = 1 if why == "was declined" else 0
    return until, why, count


def span_text(seconds: int) -> str:
    """How long a grant is good for, as the login lines say it: whole minutes, or the seconds
    under a minute (a realm's short device-code lifespan, #638), never "1 min" for 30 s."""
    seconds = max(0, int(seconds))
    return f"{seconds} s" if seconds < 60 else f"{seconds // 60} min"


# --- the outbound check (RT-6.34 step 11) ---

_SEPARATORS = re.compile(r"[\W_]+")
MAX_SCAN_DEPTH = 8  # how deep `texts_in` follows nested arguments
# The shortest user code the check looks for (Keycloak issues 8): a shorter one would refuse
# ordinary text holding those letters in a row, so it is not checked (RT-6.34 step 11).
MIN_CODE_CHARS = 8


MAX_MARK_RUN = 64  # combining marks in a row: Unicode normalisation is quadratic on longer runs
_NON_ASCII = re.compile(r"[^\x00-\x7f]+")  # no ASCII character decomposes into a mark


def _marks_of(c: str) -> tuple[int, int, int]:
    """One character's compatibility decomposition (NFKD, as NFKC starts) as (its length, the
    combining marks it starts with, those it ends with); a character that is all marks
    (U+0F73 is U+0F71 U+0F72) starts and ends with all of them."""
    d = unicodedata.normalize("NFKD", c)
    marks = [bool(unicodedata.combining(x)) for x in d]
    lead = marks.index(False) if False in marks else len(d)
    trail = marks[::-1].index(False) if False in marks else len(d)
    return len(d), lead, trail


def _mark_run(text: str) -> bool:
    """Whether `text`, decomposed, holds more than MAX_MARK_RUN combining marks in a row. NFKC
    (and NFD alike) takes quadratic time on such a run (a 1 MB attachment would stall the server
    for minutes), so such a text counts as carrying the waiting grant, unread (RT-6.34 step 11).
    Counted over each character's own decomposition, which is linear, not over the text's
    (its reordering is the quadratic part); one pass over the non-ASCII stretches."""
    known: dict[str, tuple[int, int, int]] = {}
    for m in _NON_ASCII.finditer(text):
        run = 0
        for c in m.group():
            size, lead, trail = known.get(c) or known.setdefault(c, _marks_of(c))
            if run + lead > MAX_MARK_RUN:
                return True
            run = run + size if lead == size else trail
    return False


def _spellings(text: str) -> list[str] | None:
    """The text folded (NFKC, case) as written, and decoded once and twice: HTML character
    references (`&#45;`, `&Tab;`, which the chat renders) and percent-encoding. Each round
    decodes the unfolded text, since reference names are case-sensitive (`&ZeroWidthSpace;`).
    None when the text or a round's decoding holds a long run of marks (`_mark_run`), checked
    before NFKC reads it: marks may appear only once decoded (`&#769;`, `%CC%81`)."""
    out: list[str] = []
    raw = text
    for _ in range(3):
        if _mark_run(raw):
            return None
        raw = unicodedata.normalize("NFKC", raw)
        folded = raw.casefold()
        if out and folded == out[-1]:
            break
        out.append(folded)
        raw = unquote_plus(html.unescape(raw))
    return out


def _unmarked(text: str) -> str:
    """`text` without the characters a reader does not see: Unicode format characters
    (zero-width, bidi, soft hyphen: category Cf) and nonspacing marks (U+034F, variation
    selectors: Mn)."""
    if text.isascii():
        return text
    return "".join(c for c in text if unicodedata.category(c) not in ("Cf", "Mn"))


def _host_forms(host: str) -> set[str]:
    """A link's host folded, without its trailing dot, with its other IDN form (`xn--…` or
    Unicode, IDNA 2003 as Python's codec has it) when it has one; an IPv6 address in brackets,
    as a link writes it."""
    host = _unmarked(unicodedata.normalize("NFKC", host).casefold()).rstrip(".")
    if ":" in host:
        return {f"[{host}]"}
    forms = {host} if host else set()
    try:
        other = host.encode("idna").decode("ascii") if not host.isascii() else host.encode("ascii").decode("idna")
    except (UnicodeError, ValueError):
        other = ""
    if other:
        forms.add(_unmarked(unicodedata.normalize("NFKC", other).casefold()))
    return forms


def _path_words(path: str) -> list[str]:
    """A link's path as its segments, dot segments resolved and empty ones dropped."""
    words: list[str] = []
    for seg in path.casefold().split("/"):
        if seg == "..":
            if words:
                words.pop()
        elif seg not in ("", "."):
            words.append(seg)
    return words


def _link_keys(grant: DeviceGrant) -> set[tuple[str, ...]]:
    """The grant's links as (host, path segment, …) without scheme, user info, port, query or
    trailing dot; none for a link without a path, since the issuer's host alone would stop
    ordinary posts. An IDN host gives one key per form."""
    keys: set[tuple[str, ...]] = set()
    for link in (grant.verification_uri, grant.verification_uri_complete):
        try:
            parts = urlsplit(link.strip())
        except ValueError:
            continue
        words = _path_words(parts.path)
        if not parts.hostname or not words:
            continue
        keys.update((host, *words) for host in _host_forms(parts.hostname))
    return keys


# A name in a link: a host or a path segment (letters, digits, `-._~`), or an IPv6 host in brackets.
_LINK_NAME = re.compile(r"\[[0-9a-f:.]+\]|[\w~.-]+")
_LINK_CHARS = str.maketrans({"\u3002": ".", "\uff61": "."})  # ideographic dots, read as dots
_URL_BLANKS = str.maketrans("", "", "\t\n\r")  # a browser drops them inside a link


def _link_texts(spelled: str) -> set[str]:
    """A spelling as a link reader sees it: the unseen characters dropped (`_unmarked`), the
    ideographic dots read as dots; once with tabs and line breaks kept (they may end a link)
    and once without them (a browser drops them inside one). A backslash before a dot is read
    both ways: as a Markdown escape that renders the plain dot (`kc\\.example\\.test`), and as
    written, a separator, as a browser reads `\\` in a link (`…/bus\\.x/../device`), so neither
    reading gets a link past (the Fable read of 35990652)."""
    text = _unmarked(spelled).translate(_LINK_CHARS)
    texts = {text, text.replace("\\.", ".")}
    return texts | {t.translate(_URL_BLANKS) for t in texts}


def _in_order(text: str, keys: set[tuple[str, ...]]) -> bool:
    """Whether `text` holds a key's host as a whole name and after it, anywhere, the key's
    path segments in order, each a whole name (RT-6.34 step 11, #586; the crown's decision
    after the Fable read of #631). What stands between them (a scheme, user info, a port,
    slashes of any kind, dot segments, other segments, blanks, brackets) does not matter, so
    every way a browser could resolve the link is covered without resolving it. One pass over
    the names, linear in the text."""
    done = dict.fromkeys(keys, 0)
    for m in _LINK_NAME.finditer(text):
        name = m.group().strip(".")
        for key in done:
            if name == key[0]:
                done[key] = max(done[key], 1)
            elif done[key] and name == key[done[key]]:
                done[key] += 1
                if done[key] == len(key):
                    return True
    return False


def _link_in(spelled: str, keys: set[tuple[str, ...]]) -> bool:
    """Whether one spelling of a text carries one of the grant's links in a common URL form
    (RT-6.34 step 11, #586): `_in_order` on `_link_texts`."""
    for text in _link_texts(spelled):
        found = {key for key in keys if key[0] in text}
        if found and _in_order(text, found):
            return True
    return False


def grant_in(grant: DeviceGrant, text: str) -> bool:
    """`Login.carries` for one grant (RT-6.34 step 11)."""
    spellings = _spellings(text)
    if spellings is None:  # a long run of marks: unread, counted as carrying the grant
        return True
    code = _SEPARATORS.sub("", unicodedata.normalize("NFKC", grant.user_code).casefold())
    links = _link_keys(grant)
    for spelled in spellings:
        if len(code) >= MIN_CODE_CHARS and code in _SEPARATORS.sub("", spelled):
            return True
        if links and _link_in(spelled, links):
            return True
    return False


def texts_in(value: Any, depth: int = 0, *, keys: bool = True) -> list[str]:
    """Every string in a tool's arguments or a hook API body, keys included unless `keys` is
    false; bytes as UTF-8."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, bytes | bytearray):
        return [bytes(value).decode("utf-8", errors="replace")]
    if depth >= MAX_SCAN_DEPTH:
        return [json.dumps(value, default=str)]
    if isinstance(value, Mapping):
        return [t for k, v in value.items()
                for t in (*(texts_in(k, depth + 1) if keys else ()), *texts_in(v, depth + 1, keys=keys))]
    if isinstance(value, list | tuple | set | frozenset):
        return [t for v in value for t in texts_in(v, depth + 1, keys=keys)]
    return []


def outbound_refusal(*texts: str) -> str:
    """OUTBOUND_REFUSAL when one of `texts` carries the running login's waiting code or
    link, else '' (RT-6.34 step 11). Nothing waits, or no login: ''."""
    running = _current
    if running is None:
        return ""
    return OUTBOUND_REFUSAL if any(running.carries(t) for t in texts) else ""


def refusal_in(*values: Any) -> str:
    """outbound_refusal for one call's arguments or one request's body and query: every text,
    keys included, and the values' texts joined in their order, so a code split over two fields
    of one call (a post's text and a prop, an ask's options) is caught as well (the crown's
    read of c2685467, RT-6.34 step 11)."""
    if _current is None:
        return ""
    return outbound_refusal(*texts_in(values), " ".join(texts_in(values, keys=False)))


# --- the state as `bus_info.login` and the hook API show it (RT-6.34 step 9) ---

NONE_REASON = "no NATS login runs in this session"
# A URL's query and fragment never reach a reason, whatever the cause rule left of them.
_URL_QUERY = re.compile(r"(\b[A-Za-z][A-Za-z0-9+.-]*://[^\s?#]*)[?#]\S*")
_REASONS = {
    "starting": "the NATS login is under way",
    "token": "the NATS login holds a token (whether the session is on the bus is bus_info's on_bus)",
}
_WAITING = {
    "link": "waiting for the device login: the link and the code are at this machine",
    "approval": "waiting for the responsible human's approval: the link went to them by direct message",
}


# #670 (RT-6.34 step 9): what the agent does with a waiting link and code. In a cloud or
# remote session the person sees only the agent's replies: no browser, no MCP log, and the
# harness's login line may not show there.
TELL_HUMAN = ("your human's: if they cannot see this machine (a cloud or remote session) or ask, "
              "show the link and the code in your own reply; never on the bus. They open the link, "
              "log in and type the code")


def describe(snap: LoginState | None, cause_text: Callable[[BaseException], str] | None = None,
             reason: str = "") -> dict[str, Any]:
    """The login state as a JSON object: `state`, `reason`, while waiting `by`, `expires_in`
    and the checked `link` and `code` with `tell_human` (#670), while cooling `again_in`. An error's text only through
    `cause_text` (the server's rule, `server._cause_text`), bounded, else its type. `reason`,
    when given, replaces the state's own (AGAIN_CAP_REASON)."""
    if snap is None:
        return {"state": "none", "reason": reason or NONE_REASON}
    out: dict[str, Any] = {"state": snap.state, "reason": reason or _reason(snap, cause_text)}
    if snap.state == "waiting":
        out["by"] = snap.by
        if snap.link and snap.code:
            out |= {"link": snap.link, "code": snap.code, "tell_human": TELL_HUMAN}
        out["expires_in"] = snap.left
    if snap.again_in:
        out["again_in"] = snap.again_in
    return out


def _reason(snap: LoginState, cause_text: Callable[[BaseException], str] | None) -> str:
    if snap.state == "waiting":
        return _WAITING.get(snap.by, _WAITING["link"])
    cause = ""
    if snap.error is not None:
        shown = cause_text(snap.error) if cause_text is not None else type(snap.error).__name__
        cause = " ".join(_URL_QUERY.sub(r"\1", shown).split())[:MAX_CAUSE_CHARS]
    if snap.state == "cooling":
        row = f", {snap.declines} times in a row" if snap.why == "was declined" and snap.declines > 1 else ""
        because = f" ({cause})" if cause and snap.why == "failed" else ""
        return f"the last approval {snap.why}{row}{because}; a new one can start in {snap.again_in} s"
    if snap.state == "error":
        return f"the last login failed: {cause}" if cause else "the last login failed"
    return _REASONS.get(snap.state, NONE_REASON)


# --- the running login: one per process, started by the server ---

class Running(Protocol):
    """What the adapter needs of the running login (`Login`)."""

    settings: Settings

    async def access_token(self) -> str: ...

    def nkey(self) -> NKey: ...

    async def run(self) -> None: ...

    def pending(self) -> DeviceGrant | None: ...

    def pending_line(self) -> tuple[str, str, int] | None: ...

    def shown(self) -> None: ...

    def state(self) -> LoginState: ...

    def again(self) -> str: ...

    def carries(self, text: str) -> bool: ...


_current: Running | None = None
_task: asyncio.Task[None] | None = None


def current() -> Running | None:
    """The running login, for the adapter that needs a token or the nkey; None when off."""
    return _current


def start(get_client: Callable[[], Awaitable[ChatPort | None]]) -> asyncio.Task[None] | None:
    """Start the login in the background when configured; the session never
    waits for it. One per process: a second call returns the running task.
    None when the login is off. The human sees the approval at this machine
    (a browser, else stderr) and, while this session has a bot, in a DM with its ask
    in the home (#154, RT-6.34); a session decided to hold no bot has the machine only
    (piece 14c-3)."""
    global _current, _task
    if _current is not None:
        return _task
    from . import hostsettings

    if why := hostsettings.gate():  # served settings not confirmed: no login (RT-6.48 step 11)
        log.warning("login not started: %s", why)
        return None
    settings = settings_from_env()
    if settings is None:
        return None
    for stage in startstage.STAGES:  # the same refusal three times in 5 minutes: no new try (#825)
        if stage != "home" and (stop := startstage.stopped(stage)):
            log.warning("login not started: %s: %s", stage, stop)
            startstage.note_stop(stage, f"login not started: {stop}")
            return None
    from . import nobot
    from .login_notice import Combined, DMNotifier, Shown

    shown = Shown(settings.issuer)
    # The DM and its ask stay while a bot is there or not yet decided (RT-6.34); a session
    # that decided to hold no bot (piece 14a, `nobot.held`) has neither - the owner's
    # decision is the approval at this machine only once no agent has a bot (piece 14c-3).
    notifier = shown if nobot.held() else Combined(shown, DMNotifier(get_client, owners.responsible_human))
    # Outside corral an earlier version's token and key move over once (#154);
    # under corral the host's state directory is not reachable.
    _current = Login(settings, store=default_store(), notifier=notifier, migrate=not corral_sandbox())
    _task = asyncio.create_task(_current.run())
    return _task


def stop() -> None:
    global _current, _task
    if isinstance(_current, Login):
        _current.cancel()
    if _task is not None:
        _task.cancel()
    _current, _task = None, None
