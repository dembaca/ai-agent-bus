"""Settings, from the environment, checked on start (fail closed)."""
from __future__ import annotations

import logging
import re
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

log = logging.getLogger("console")

_PLACEHOLDER_RE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")
_WARNED: set[str] = set()

# The release that stopped reading the old names (docs/env-names.md, the
# reading rule's rule 4).
REMOVAL = "0.106.0"
# The console's old names and their new ones (docs/env-names.md, table "The
# console"): no longer read, and refused when set (`_old_names`).
RENAMED: dict[str, str] = {old: "CB_" + old for old in (
    "CONSOLE_ADDR", "CONSOLE_CLIENT_ID", "CONSOLE_ISSUER", "CONSOLE_LOGIN_OFF",
    "CONSOLE_NATS_CA_FILE", "CONSOLE_NATS_SEED_FILE", "CONSOLE_NATS_URL",
    "CONSOLE_OPERATOR_GROUP", "CONSOLE_PRESENCE_STREAM",
    "CONSOLE_METRICS_LISTEN_ADDR", "CONSOLE_METRICS_NKEY_SEED_FILE",
    "CONSOLE_METRICS_TOKEN_FILE", "CONSOLE_PRESENCE_SUBJECT",
    "CONSOLE_PUBLIC_URL", "CONSOLE_SESSION_SEC", "CONSOLE_STATS_STREAM",
    "CONSOLE_STATS_SUBJECT", "CONSOLE_TOKEN_ALGS", "CONSOLE_WEB_DIR",
)}


class ConfigError(Exception):
    """A setting is missing or wrong: the server does not start."""


def _old_names() -> None:
    """docs/env-names.md, "After the fallbacks go: refuse, never ignore":
    an old name is never read. Set without its new name it refuses the start
    and names both; both set with different values refuse as before (compared
    as given, unstripped; empty counts as set); equal values pass with one
    warning per process that the old name can go. Names only, never a value."""
    for old, new in RENAMED.items():
        if old not in os.environ:
            continue
        if new not in os.environ:
            raise ConfigError(f"{old} is no longer read since {REMOVAL};"
                              f" set {new} instead")
        if os.environ[new] != os.environ[old]:
            raise ConfigError(f"{new} and {old} are both set and"
                              " differ (values are never shown)")
        if old not in _WARNED:
            _WARNED.add(old)                  # once per process
            log.warning("console: %s is no longer read since %s and can go:"
                        " %s holds the same value", old, REMOVAL, new)


def _url(value: str, name: str) -> str:
    parts = urlsplit(value)
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise ConfigError(f"{name}: http(s) URL, got {value!r}")
    return value


@dataclass(frozen=True)
class Settings:
    """Everything from ``CB_CONSOLE_*`` (the login service keeps its
    ``CB_AUTH_*``)."""

    # where the browser reaches the console (its own redirect URI)
    public_url: str
    # Keycloak: issuer and the console's own client; the operators group
    issuer: str = ""
    client_id: str = ""
    operator_group: str = ""
    login_off: bool = False            # tests and the mock only, never the lab
    token_algs: tuple[str, ...] = ("RS256",)
    session_sec: float = 8 * 3600.0

    # where to listen (default: loopback; the lab fronts it with TLS)
    listen_host: str = "127.0.0.1"
    listen_port: int = 8747

    # the read-only NATS side: one connection per logged-in operator, with a
    # credential the login service issues for that person (RT-6.43); no
    # static account, no seed
    nats_url: str = ""
    nats_ca_file: str = ""
    presence_subject: str = "presence"
    presence_stream: str = "PRESENCE"
    # the STATS lines (RT-6.43 step 7): the login service's STATS stream, which the
    # login's own stats consumer delivers; each line lies on <stats>.<agent>
    stats_subject: str = "stats"
    stats_stream: str = "STATS"
    # the bot username prefixes the agent list strips for its short names (#467);
    # none by default: names are shown whole
    name_prefixes: tuple[str, ...] = ()

    # the built browser app (console/web/dist)
    web_dir: str = ""
    health_path: str = "/healthz"
    # The unattended metrics page (#158, both or neither): the seed of the
    # service's subscribe-only nkey (a file only the console reads) and the
    # scrape token (Bearer) that gates it, beside the operator's login.
    metrics_nkey_file: str = ""
    metrics_token_file: str = ""
    # the unattended page's listener of its own (#158): loopback by default,
    # never the operators' network unless the operator names it
    metrics_listen_host: str = "127.0.0.1"
    metrics_listen_port: int = 8748
    extra: tuple[tuple[str, str], ...] = field(default_factory=tuple)


def find() -> Settings:
    """From the environment; absent optional settings become their
    defaults, required ones raise ``ConfigError`` with their names."""
    _old_names()

    def given(name: str) -> str:
        """A `CB_CONSOLE_…` setting, stripped, as this service always read
        it; "" when unset. A value that is exactly an unexpanded `${NAME}`
        refuses: the console has no plugin manifest that would expand it,
        and read as unset it would silently drop the setting (a pinned CA
        file, say) — the rule the Go services follow, not the MCP server's.
        The old names were refused before (`_old_names`)."""
        if name not in os.environ:
            return ""
        value = os.environ[name]
        if _PLACEHOLDER_RE.match(value):
            raise ConfigError(f"{name} holds an unexpanded ${{...}}"
                              " placeholder: set it to a value or unset it")
        return value.strip()

    listen = given("CB_CONSOLE_ADDR")
    host, port = "127.0.0.1", 8747
    if listen:
        if ":" not in listen:
            raise ConfigError("CB_CONSOLE_ADDR: host:port")
        h, _, p = listen.rpartition(":")
        host = h or host
        if not p.isdigit() or not (0 < int(p) < 65536):
            raise ConfigError("CB_CONSOLE_ADDR: host:port")
        port = int(p)

    # the unattended page's listener of its own (#158): loopback by
    # default; the owner's ask, not the operators' network unless named
    mhost, mport = "127.0.0.1", 8748
    if listen_addr := given("CB_CONSOLE_METRICS_LISTEN_ADDR"):
        if ":" not in listen_addr:
            raise ConfigError("CB_CONSOLE_METRICS_LISTEN_ADDR: host:port")
        mh, _, mp = listen_addr.rpartition(":")
        mhost = mh or mhost
        if not mp.isdigit() or not (0 < int(mp) < 65536):
            raise ConfigError("CB_CONSOLE_METRICS_LISTEN_ADDR: host:port")
        mport = int(mp)
    settings = Settings(
        public_url=_required(given, "CB_CONSOLE_PUBLIC_URL"),
        issuer=given("CB_CONSOLE_ISSUER"),
        client_id=given("CB_CONSOLE_CLIENT_ID"),
        operator_group=given("CB_CONSOLE_OPERATOR_GROUP"),
        login_off=(given("CB_CONSOLE_LOGIN_OFF") == "1"),
        token_algs=tuple(a.strip() for a in given("CB_CONSOLE_TOKEN_ALGS").split(",") if a.strip())
        or ("RS256",),
        session_sec=float(given("CB_CONSOLE_SESSION_SEC") or 8 * 3600),
        listen_host=host,
        listen_port=port,
        nats_url=given("CB_CONSOLE_NATS_URL"),
        nats_ca_file=given("CB_CONSOLE_NATS_CA_FILE"),
        presence_subject=given("CB_CONSOLE_PRESENCE_SUBJECT") or "presence",
        presence_stream=given("CB_CONSOLE_PRESENCE_STREAM") or "PRESENCE",
        stats_subject=given("CB_CONSOLE_STATS_SUBJECT") or "stats",
        stats_stream=given("CB_CONSOLE_STATS_STREAM") or "STATS",
        name_prefixes=_listed(given("CB_CONSOLE_NAME_PREFIXES")),
        web_dir=given("CB_CONSOLE_WEB_DIR"),
        metrics_nkey_file=given("CB_CONSOLE_METRICS_NKEY_SEED_FILE"),
        metrics_token_file=given("CB_CONSOLE_METRICS_TOKEN_FILE"),
        metrics_listen_host=mhost,
        metrics_listen_port=mport,
    )
    if bool(settings.metrics_nkey_file) != bool(settings.metrics_token_file):
        # a half-configured feature reads nothing and lets nobody scrape:
        # it refuses to start, exactly like every other pairing here
        raise ConfigError("CB_CONSOLE_METRICS_NKEY_SEED_FILE and"
                          " CB_CONSOLE_METRICS_TOKEN_FILE: both or neither")
    if given("CB_CONSOLE_NATS_SEED_FILE"):
        # the static account is gone (RT-6.43): a leftover setting points at a
        # secret that must go too, so the start refuses; the file is never read
        raise ConfigError("CB_CONSOLE_NATS_SEED_FILE: the console's static NATS"
                          " account is gone, every operator reads with a"
                          " credential of their own; remove the setting, the"
                          " secret and the account's user")
    _check(settings)
    return _https(settings)


def _listed(value: str) -> tuple[str, ...]:
    """A comma-separated setting's entries, stripped, the blank ones dropped."""
    return tuple(p.strip() for p in value.split(",") if p.strip())


def _required(given: Callable[[str], str], name: str) -> str:
    value = given(name)
    if not value:
        raise ConfigError(f"{name} is required")
    return _url(value, name)


def _check(s: Settings) -> None:
    if not s.login_off and (not s.issuer or not s.client_id):
        raise ConfigError("CB_CONSOLE_ISSUER and CB_CONSOLE_CLIENT_ID are required"
                          " (or CB_CONSOLE_LOGIN_OFF=1 for tests)")
    if not s.login_off and not s.operator_group:
        # fail closed (the reviews' blocker): an unset group would admit
        # every user of the realm
        raise ConfigError("CB_CONSOLE_OPERATOR_GROUP is required: only its"
                          " members may log in")
    if s.login_off and s.listen_host not in ("127.0.0.1", "::1", "localhost"):
        raise ConfigError("CB_CONSOLE_LOGIN_OFF=1 refuses a non-loopback"
                          " CB_CONSOLE_ADDR: it would serve without a login")
    if not s.login_off:
        _url(s.issuer, "CB_CONSOLE_ISSUER")
    _url(s.public_url, "CB_CONSOLE_PUBLIC_URL")
    if not s.nats_url:
        raise ConfigError("CB_CONSOLE_NATS_URL is required")
    parts = urlsplit(s.nats_url)
    if parts.scheme not in ("tls", "nats"):
        raise ConfigError("CB_CONSOLE_NATS_URL: tls:// or nats:// URL")
    if parts.scheme == "nats" and parts.hostname not in ("127.0.0.1", "::1", "localhost"):
        raise ConfigError("CB_CONSOLE_NATS_URL: nats:// only to a loopback host"
                          " (a token to anywhere else would go in the clear); use tls://")
    for name in (s.presence_subject, s.presence_stream):
        if not name or any(c in name for c in ". *>"):
            raise ConfigError("CB_CONSOLE_PRESENCE_SUBJECT/STREAM: one plain token")
    for name in (s.stats_subject, s.stats_stream):
        if not name or any(c in name for c in ". *>"):
            raise ConfigError("CB_CONSOLE_STATS_SUBJECT/STREAM: one plain token")
    if s.stats_subject in (s.presence_subject, "deliver"):
        raise ConfigError("CB_CONSOLE_STATS_SUBJECT: not the presence prefix, not deliver")


def _https(s: Settings) -> Settings:
    """The cookie is Secure unless the console runs plain http on loopback."""
    host = urlsplit(s.public_url).hostname or ""
    if urlsplit(s.public_url).scheme == "http" and host in ("127.0.0.1", "::1", "localhost"):
        return s
    if not urlsplit(s.public_url).scheme == "https":
        raise ConfigError("CB_CONSOLE_PUBLIC_URL: https, or http on loopback")
    return s


def secure_cookie(s: Settings) -> bool:
    return urlsplit(s.public_url).scheme == "https"
