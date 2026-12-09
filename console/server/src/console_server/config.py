"""Settings, from the environment, checked on start (fail closed)."""
from __future__ import annotations

import ipaddress
import json
import logging
import re
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from choirbus import attest, served

from . import pin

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


# Names renamed after the removal release (#671): old -> (new, the release that stopped reading
# the old one; it had one grace release, 0.113.0). Refused like those above.
RENAMED_LATER: dict[str, tuple[str, str]] = {
    "CB_CONSOLE_SERVE_REGISTRAR_KEYS": ("CB_CONSOLE_SERVE_RECORD_SIGNERS", "0.114.0"),
}


class ConfigError(Exception):
    """A setting is missing or wrong: the server does not start."""


def _old_names() -> None:
    """docs/env-names.md, "After the fallbacks go: refuse, never ignore":
    an old name is never read. Set without its new name it refuses the start
    and names both; both set with different values refuse as before (compared
    as given, unstripped; empty counts as set); equal values pass with one
    warning per process that the old name can go. Names only, never a value."""
    olds = {**{old: (new, REMOVAL) for old, new in RENAMED.items()}, **RENAMED_LATER}
    for old, (new, since) in olds.items():
        if old not in os.environ:
            continue
        if new not in os.environ:
            raise ConfigError(f"{old} is no longer read since {since};"
                              f" set {new} instead")
        if os.environ[new] != os.environ[old]:
            raise ConfigError(f"{new} and {old} are both set and"
                              " differ (values are never shown)")
        if old not in _WARNED:
            _WARNED.add(old)                  # once per process
            log.warning("console: %s is no longer read since %s and can go:"
                        " %s holds the same value", old, since, new)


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
    # the bus's subject prefix (the login service's CB_AUTH_SUBJECT_PREFIX): a
    # person's answer to an ask goes out on <bus>.ans.<home>.<anchor> (RT-6.43 step 14)
    bus_subject: str = "bus"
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

    # The settings the console serves to a person's host (RT-6.48; ADR-015, the
    # addition of 2026-12-03): (the host's own name, the value) in the ADR
    # table's order, only those the operator set. Never the console's own
    # issuer, client or NATS address: each is a setting of its own.
    served: tuple[tuple[str, str], ...] = ()
    # the proxies whose X-Forwarded-For names the client of /settings/v1's
    # per-client bucket (IPs or CIDRs, normalised); none: the global bucket only
    trusted_proxies: tuple[str, ...] = ()
    # the version pin (ADR-015 point 4): tag and commit, the tag object's file
    # (`git cat-file tag v<x.y.z>`) and the release keys, checked at the start
    pin_tag: str = ""
    pin_commit: str = ""
    pin_tag_file: str = ""
    release_signers_file: str = ""
    # Claude Code's marketplace (ADR-015, the addition of 2026-12-06): the
    # repository its entry names, "" for none, and the marketplace's name
    marketplace_repo: str = ""
    marketplace_name: str = "choirbus"
    # the login service's admin API (its CB_AUTH_ADMIN_LISTEN_ADDR, as `authd dir`'s
    # CB_AUTHD_DIR_API): the Homes page's calls go there as the person (RT-6.50);
    # "" turns the page off. Its CA when the listener's certificate is not one the
    # system trusts
    directory_api: str = ""
    directory_ca_file: str = ""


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

    def given_or(name: str, default: str) -> str:
        return given(name) or default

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
    market_repo, market_name = marketplace(given)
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
        presence_subject=given_or("CB_CONSOLE_PRESENCE_SUBJECT", "presence"),
        presence_stream=given_or("CB_CONSOLE_PRESENCE_STREAM", "PRESENCE"),
        stats_subject=given_or("CB_CONSOLE_STATS_SUBJECT", "stats"),
        stats_stream=given_or("CB_CONSOLE_STATS_STREAM", "STATS"),
        bus_subject=given_or("CB_CONSOLE_BUS_SUBJECT", "bus"),
        name_prefixes=_listed(given("CB_CONSOLE_NAME_PREFIXES")),
        web_dir=given("CB_CONSOLE_WEB_DIR"),
        metrics_nkey_file=given("CB_CONSOLE_METRICS_NKEY_SEED_FILE"),
        metrics_token_file=given("CB_CONSOLE_METRICS_TOKEN_FILE"),
        metrics_listen_host=mhost,
        metrics_listen_port=mport,
        served=served_settings(given),
        trusted_proxies=proxies(given("CB_CONSOLE_TRUSTED_PROXIES")),
        pin_tag=given("CB_CONSOLE_PIN_TAG"),
        pin_commit=given("CB_CONSOLE_PIN_COMMIT").lower(),
        pin_tag_file=given("CB_CONSOLE_PIN_TAG_FILE"),
        release_signers_file=given("CB_CONSOLE_RELEASE_SIGNERS_FILE"),
        marketplace_repo=market_repo,
        marketplace_name=market_name,
        directory_api=given("CB_CONSOLE_DIRECTORY_API").rstrip("/"),
        directory_ca_file=given("CB_CONSOLE_DIRECTORY_CA_FILE"),
    )
    check_pin(settings)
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


# What the console serves, by the host's name, from the console's own setting
# (RT-6.48): the ADR table's order, which is the answer's.
SERVE: tuple[tuple[str, str], ...] = (
    ("CB_LOGIN_ISSUER", "CB_CONSOLE_SERVE_LOGIN_ISSUER"),
    ("CB_LOGIN_CLIENT_ID", "CB_CONSOLE_SERVE_LOGIN_CLIENT_ID"),
    ("CB_NATS_URL", "CB_CONSOLE_SERVE_NATS_URL"),
    ("CB_RECORDS_URL", "CB_CONSOLE_SERVE_RECORDS_URL"),
    # the form's label stays MM_REGISTRAR_KEYS, so no fingerprint moves; the host applies it as
    # CB_RECORD_SIGNERS (#671, served.HOST_NAME)
    ("MM_REGISTRAR_KEYS", "CB_CONSOLE_SERVE_RECORD_SIGNERS"),
    ("CB_MM_CHAT_URL", "CB_CONSOLE_SERVE_MM_CHAT_URL"),
    ("CB_MM_TEAM", "CB_CONSOLE_SERVE_MM_TEAM"),
    ("CB_MM_CHANNEL", "CB_CONSOLE_SERVE_MM_CHANNEL"),
    ("CB_MM_PROJECT_CHANNEL", "CB_CONSOLE_SERVE_MM_PROJECT_CHANNEL"),
    ("CB_NATS_HOMES", "CB_CONSOLE_SERVE_NATS_HOMES"),
    ("CB_MM_BRIDGE_BOT", "CB_CONSOLE_SERVE_MM_BRIDGE_BOT"),
)
SERVED_VALUE_MAX = 4096        # one served value
SERVED_BODY_MAX = 16 * 1024    # the whole answer, pin included; the fetch's bound
_HTTPS_SERVED = ("CB_LOGIN_ISSUER", "CB_RECORDS_URL", "CB_MM_CHAT_URL")


def served_settings(given: Callable[[str], str]) -> tuple[tuple[str, str], ...]:
    """The served values the operator set, each checked; a bad one stops the
    start, naming the console's setting, never the value."""
    out = []
    for host_name, name in SERVE:
        value = given(name)
        if value:
            check_served(host_name, name, value)
            out.append((host_name, value))
    body = json.dumps({"form": served.FORM, "settings": dict(out),
                       "pin": {"tag": "v000000.000000.000000", "commit": "0" * 40}})
    if len(body.encode()) > SERVED_BODY_MAX:
        raise ConfigError(f"CB_CONSOLE_SERVE_*: the served settings exceed {SERVED_BODY_MAX} bytes")
    return tuple(out)


def check_served(host_name: str, name: str, value: str) -> None:
    """One served value: no control character (the fingerprint refuses one, and
    a host would), bounded, and the form its host setting takes."""
    if len(value) > SERVED_VALUE_MAX or any(_unserved_char(c) for c in value):
        raise ConfigError(f"{name}: no blank, backslash, control or format character (a bidi mark"
                          f" among them), at most {SERVED_VALUE_MAX} characters")
    if host_name in _HTTPS_SERVED:
        _plain_url(value, name, ("https",))
    elif host_name == "CB_NATS_URL":
        # a list, comma-separated (the hosts also read blanks; the console
        # serves none), every item a URL: an empty item is refused
        for url in value.split(","):
            if not url:
                raise ConfigError(f"{name}: an empty item in the list")
            _plain_url(url, name, ("tls",))
    elif host_name == "MM_REGISTRAR_KEYS":
        # parsed as the hosts parse it (attest.pinned): every entry a key
        if not attest.pinned(value) or attest.keys_warning(value):
            raise ConfigError(f"{name}: comma-separated base64url Ed25519 public keys"
                              " (32 bytes each), every entry a key")


def _unserved_char(c: str) -> bool:
    """A character no served value holds: the rule the hosts apply too
    (served.unserved_char, RT-6.48 steps 1 and 9)."""
    return served.unserved_char(c)


def _plain_url(value: str, name: str, schemes: tuple[str, ...]) -> None:
    """A URL a host may be given: the scheme, a host, and nothing that could be a
    secret (no user or password) or steer elsewhere (no query, no fragment)."""
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError:
        raise ConfigError(f"{name}: not a URL") from None
    if (parts.scheme not in schemes or not parts.hostname or "@" in parts.netloc
            or parts.query or parts.fragment or "?" in value or "#" in value):
        raise ConfigError(f"{name}: a {' or '.join(s + '://' for s in schemes)} URL with a"
                          " host and no user, query or fragment")


def proxies(value: str) -> tuple[str, ...]:
    """CB_CONSOLE_TRUSTED_PROXIES: IPs or CIDRs, comma-separated, as the bridge
    reads CB_BRIDGE_TRUSTED_PROXIES (an IP is a /32 or /128, a CIDR's host bits
    are masked); normalised."""
    out = []
    for raw in _listed(value):
        try:
            out.append(str(ipaddress.ip_network(raw, strict=False)))
        except ValueError:
            raise ConfigError(f"CB_CONSOLE_TRUSTED_PROXIES: {raw!r} is no IP or CIDR") from None
    return tuple(out)


def check_pin(s: Settings) -> None:
    """The pin's settings: tag and commit both or neither, each in its form; a
    tag object without a pin is a half-configured pin. Whether the pin verifies
    is the start's check (pin.load), served as the reason, never a stop."""
    if bool(s.pin_tag) != bool(s.pin_commit):
        raise ConfigError("CB_CONSOLE_PIN_TAG and CB_CONSOLE_PIN_COMMIT: both or neither")
    if s.pin_tag_file and not s.pin_tag:
        raise ConfigError("CB_CONSOLE_PIN_TAG_FILE needs CB_CONSOLE_PIN_TAG and"
                          " CB_CONSOLE_PIN_COMMIT")
    if s.pin_tag and not pin.TAG_RE.fullmatch(s.pin_tag):
        raise ConfigError("CB_CONSOLE_PIN_TAG: v<x.y.z>, no leading zeros")
    if s.pin_commit and not pin.COMMIT_RE.fullmatch(s.pin_commit):
        raise ConfigError("CB_CONSOLE_PIN_COMMIT: the commit's 40 hex characters")


# The repositories a marketplace entry may name: a copy of REPOSITORIES in
# scripts/package-start.py, pinned equal by a test. Compared as written.
MARKETPLACE_REPOSITORIES = ("dembaca/ai-agent-bus", "dembaca/choirbus")
MARKETPLACE_NAME = "choirbus"
# Claude Code's rule for a marketplace's name, and the names it keeps for itself
_MARKETPLACE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# Claude Code refuses a name that "impersonates an official Anthropic/Claude
# marketplace" (2.1.332): official next to anthropic or claude, either order
_MARKETPLACE_OFFICIAL_RE = re.compile(
    r"official[^a-z0-9]*(anthropic|claude)|(anthropic|claude)[^a-z0-9]*official")
MARKETPLACE_NAME_MAX = 64
MARKETPLACE_RESERVED = (
    "claude-code-marketplace", "claude-code-plugins", "claude-plugins-official",
    "anthropic-marketplace", "anthropic-plugins", "agent-skills", "anthropic-agent-skills",
    "life-sciences", "knowledge-work-plugins", "claude-for-legal",
    "claude-for-financial-services", "financial-services-plugins", "first-party-plugins",
    "claude-tag-plugins", "claude-community", "claude-plugins-community", "healthcare",
    "anthropic-plugin-directory", "claude-plugin-directory", "inline", "builtin",
    "skills-dir", "synced", "claude-plugin-test",
)


def marketplace(given: Callable[[str], str]) -> tuple[str, str]:
    """CB_CONSOLE_MARKETPLACE_REPO, an entry of MARKETPLACE_REPOSITORIES or
    unset (no marketplace), and CB_CONSOLE_MARKETPLACE_NAME, checked also
    without a repository: a wrong value stops the start."""
    repo = given("CB_CONSOLE_MARKETPLACE_REPO")
    if repo and repo not in MARKETPLACE_REPOSITORIES:
        raise ConfigError("CB_CONSOLE_MARKETPLACE_REPO: one of "
                          + ", ".join(MARKETPLACE_REPOSITORIES) + ", as written")
    name = given("CB_CONSOLE_MARKETPLACE_NAME") or MARKETPLACE_NAME
    if not marketplace_name_ok(name):
        raise ConfigError("CB_CONSOLE_MARKETPLACE_NAME: letters, digits, '.', '_', '-',"
                          f" at most {MARKETPLACE_NAME_MAX}, no '..', none of Claude Code's own")
    return repo, name


def marketplace_name_ok(name: str) -> bool:
    """Claude Code's rule; its own names and prefix compared without case."""
    low = name.lower()
    return (bool(_MARKETPLACE_NAME_RE.fullmatch(name)) and len(name) <= MARKETPLACE_NAME_MAX
            and ".." not in name and not low.startswith("claudeai-")
            and low not in MARKETPLACE_RESERVED
            and not _MARKETPLACE_OFFICIAL_RE.search(low))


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
        # fail closed (the reviews' blocker): every person may log in for their
        # own homes, and today's views would otherwise have no group to stay with
        raise ConfigError("CB_CONSOLE_OPERATOR_GROUP is required: only its"
                          " members see the bus's views")
    _check_directory(s)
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
    _check_subjects(s)


def _check_directory(s: Settings) -> None:
    """CB_CONSOLE_DIRECTORY_API: https://, or http:// to a loopback host only (a person's
    token goes there with every call, RT-6.50), with no user, query or fragment; its CA
    file only beside it."""
    if s.directory_ca_file and not s.directory_api:
        raise ConfigError("CB_CONSOLE_DIRECTORY_CA_FILE without CB_CONSOLE_DIRECTORY_API")
    if not s.directory_api:
        return
    _plain_url(s.directory_api, "CB_CONSOLE_DIRECTORY_API", ("https", "http"))
    parts = urlsplit(s.directory_api)
    if parts.scheme == "http" and parts.hostname not in ("127.0.0.1", "::1", "localhost"):
        raise ConfigError("CB_CONSOLE_DIRECTORY_API: http:// only to a loopback host"
                          " (a person's token to anywhere else would go in the clear);"
                          " use https://")
    if parts.path not in ("", "/"):
        raise ConfigError("CB_CONSOLE_DIRECTORY_API: the login service's address alone,"
                          " without a path")


def _check_subjects(s: Settings) -> None:
    """The subject prefixes and stream names: each one plain token; the STATS and the bus
    prefixes none of the others (the bus prefix carries a person's answer, RT-6.43 step 14)."""
    for names, what in (((s.presence_subject, s.presence_stream), "CB_CONSOLE_PRESENCE_SUBJECT/STREAM"),
                        ((s.stats_subject, s.stats_stream), "CB_CONSOLE_STATS_SUBJECT/STREAM"),
                        ((s.bus_subject,), "CB_CONSOLE_BUS_SUBJECT")):
        if any(not name or any(c in name for c in ". *>") for name in names):
            raise ConfigError(f"{what}: one plain token")
    if s.stats_subject in (s.presence_subject, "deliver"):
        raise ConfigError("CB_CONSOLE_STATS_SUBJECT: not the presence prefix, not deliver")
    if s.bus_subject in (s.presence_subject, s.stats_subject, "deliver", "notice"):
        raise ConfigError("CB_CONSOLE_BUS_SUBJECT: not the presence or stats prefix,"
                          " not deliver or notice")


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
