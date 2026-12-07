"""The settings a console serves to a person's host, and their fingerprint
(ADR-015, the addition of 2026-12-03, points 1 and 2; RT-6.48).

The console answers ``GET /settings/v1`` with ``{"form": 1, "settings": {...},
"pin": ...}``, the settings under the host's own names. Nothing served is
trusted at its first fetch: the person gives the console's address and a
fingerprint over six of the values, which the operator computed from the same
answer and handed out by another way than the console. This module is the one
place that says how the fingerprint is computed, how the console's address
becomes the URL fetched and how an answer is read, so the operator's command
(the console server's ``console-settings-fingerprint``) and the host compute
byte for byte the same.

The canonical form, fixed with the form's version 1: six lines in the order of
FINGERPRINTED, each ``<name>=<value>`` and one line feed, UTF-8, the value as
served after JSON decoding; a value holding a control character is refused, a
value not served counts as empty; the keys (``MM_REGISTRAR_KEYS``) are one
value, each entry trimmed, empty entries and duplicates dropped, sorted by
their UTF-8 bytes and joined by commas. SHA-256 over those bytes, 64 lowercase
hex characters. The names are the form's labels: a later rename of a setting
keeps its label or versions the form. So the label ``MM_REGISTRAR_KEYS`` stayed
when the host's setting became ``CB_RECORD_SIGNERS`` (#671): the host applies it
under HOST_NAME's name, and every fingerprint stayed as it was.
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import ipaddress
import json
import re
import ssl
import time
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote_plus, urlsplit

import httpx

from . import release

FORM = 1
PATH = "/settings/v1"
KEYS = "MM_REGISTRAR_KEYS"  # the form's label (#671: the host's setting is CB_RECORD_SIGNERS)
# A label whose host setting has another name since the label was fixed (#671): the host
# applies the served value under that name; every other label is its host setting's name.
HOST_NAME = {KEYS: "CB_RECORD_SIGNERS"}
# what a console may serve, in the ADR table's order (the answer's order)
SERVED = ("CB_LOGIN_ISSUER", "CB_LOGIN_CLIENT_ID", "CB_NATS_URL", "CB_RECORDS_URL", KEYS,
          "CB_MM_CHAT_URL", "CB_MM_TEAM", "CB_MM_CHANNEL", "CB_MM_PROJECT_CHANNEL",
          "CB_NATS_HOMES", "CB_MM_BRIDGE_BOT")
# the six values under the fingerprint, in the canonical form's order
FINGERPRINTED = ("CB_LOGIN_ISSUER", "CB_LOGIN_CLIENT_ID", "CB_NATS_URL", "CB_RECORDS_URL",
                 "CB_MM_CHAT_URL", KEYS)
# a pin's tag and commit as the console verifies them (console_server.pin): the
# host runs the MCP server by that commit, so nothing else may pass the reader
PIN_TAG_RE = re.compile(r"v(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})\.(0|[1-9][0-9]{0,5})")
PIN_COMMIT_RE = re.compile(r"[0-9a-f]{40}")
ANSWER_MAX = 16 * 1024    # the console bounds its answer to this
TIMEOUT = 5.0
PIN_REASONS = ("unsigned", "bad signature", "unsupported key", "unknown signer",
               "commit mismatch", "tag mismatch", "no pin")


class Refused(ValueError):
    """A value, an address or an answer that is not taken: why (no value)."""


def has_control(value: str) -> bool:
    """A control character: C0, DEL or C1 (Unicode category Cc), or a lone
    surrogate (Cs), which no UTF-8 can carry and JSON can still spell."""
    return any(unicodedata.category(c) in ("Cc", "Cs") for c in value)


def unserved_char(c: str) -> bool:
    """A character no served value holds (the console's rule, RT-6.48 step 1,
    and the host's, step 9): a blank (any whitespace), a backslash, a control
    (Cc), format (Cf: bidi marks, zero-width) or surrogate (Cs) character. They
    could hide or turn a value a person or an operator reads."""
    return c.isspace() or c == "\\" or unicodedata.category(c) in ("Cc", "Cf", "Cs")


def check_values(settings: Mapping[str, str]) -> None:
    """The host's check of a whole answer (RT-6.48 step 9): one value holding a
    character of unserved_char refuses all of them; names the setting, never
    the value."""
    for name, value in settings.items():
        if any(unserved_char(c) for c in value):
            raise Refused(f"{name}: holds a blank, backslash, control or format character")


def shown(value: str) -> str:
    """A value as a person or an operator reads it: every character that is
    not plainly printable (a bidi mark, a zero-width or other format character,
    a blank other than the space) escaped as \\uXXXX, so a console cannot show
    an address other than the one it serves; a backslash doubled."""
    return "".join(c if c.isprintable() and c != "\\" else
                   ("\\\\" if c == "\\" else f"\\u{ord(c):04x}") for c in value)


def canonical_keys(value: str) -> str:
    """The keys as one value: entries trimmed, empty ones and duplicates
    dropped, sorted by their bytes, joined by commas."""
    if has_control(value):
        raise Refused(f"{KEYS}: holds a control character or a lone surrogate")
    entries = {e.strip() for e in value.split(",")} - {""}
    return ",".join(sorted(entries, key=lambda e: e.encode("utf-8")))


def canonical(values: Mapping[str, object]) -> bytes:
    """The six lines the fingerprint hashes; refuses a value that is not a
    string or holds a control character (a line feed included)."""
    lines = []
    for name in FINGERPRINTED:
        value = values.get(name, "")
        if not isinstance(value, str):
            raise Refused(f"{name}: not a string")
        if has_control(value):
            raise Refused(f"{name}: holds a control character or a lone surrogate")
        if name == KEYS:
            value = canonical_keys(value)
        lines.append(f"{name}={value}\n")
    return "".join(lines).encode("utf-8")


def fingerprint(values: Mapping[str, object]) -> str:
    """SHA-256 over the canonical form, 64 lowercase hex characters."""
    return hashlib.sha256(canonical(values)).hexdigest()


def given_fingerprint(text: str) -> str:
    """A fingerprint as a person gives it: trimmed and lowercased, then 64 hex
    characters or refused."""
    value = text.strip().lower()
    if len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise Refused("a fingerprint is 64 hex characters")
    return value


# The console's address in the channel header's link (RT-6.6 step 7, #541): the
# same rule as the bridge's CB_BRIDGE_CONSOLE_URL (netloc.ConsoleOrigin), both
# pinned by services/bridge/internal/header/testdata/console_urls.json. An absolute
# https:// address, http:// only to 127.0.0.1, [::1] or localhost; an ASCII host
# name of letters, digits and hyphens (no trailing dot) or an IPv6 literal; an
# optional port; the path empty or "/"; nothing else: no user, query, fragment,
# percent sign, blank, bracket outside the IPv6 literal, quote or other mark.
CONSOLE_URL_MAX = 200
CONSOLE_LOOPBACK = frozenset({"localhost", "127.0.0.1", "[::1]"})
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_CONSOLE = re.compile(rf"(https?)://(\[[0-9A-Fa-f:.]+\]|{_LABEL}(?:\.{_LABEL})*)(?::([0-9]{{1,5}}))?/?",
                      re.ASCII)
# The console's Agents page grouped by home with one home unfolded (console/web nav.ts).
CONSOLE_LINK_QUERY = "/?group=home&open="


def console_origin(raw: str) -> str | None:
    """The console's origin (`<scheme>://<host>[:<port>]`, the host lowercased)
    when `raw` keeps the rule above, else None."""
    if len(raw) > CONSOLE_URL_MAX:
        return None
    m = _CONSOLE.fullmatch(raw)
    if m is None:
        return None
    scheme, host, port = m.group(1), m.group(2).lower(), m.group(3)
    if host.startswith("["):
        try:
            ipaddress.IPv6Address(host[1:-1])
        except ValueError:
            return None
    if port is not None and not 0 < int(port) < 65536:
        return None
    if scheme == "http" and host not in CONSOLE_LOOPBACK:
        return None
    return f"{scheme}://{host}" + (f":{port}" if port is not None else "")


def console_link(origin: str, home: str) -> str:
    """The deep link to a home on the console's Agents page: the origin (one
    console_origin gave), the fixed path and query, the home URL-encoded."""
    return f"{origin}{CONSOLE_LINK_QUERY}{quote_plus(home)}"


def settings_url(console: str) -> str:
    """The URL fetched for a console's address: https only, a host, no user,
    query or fragment; the host lowercased (a host's name has no case, so the
    cache's key does not either); ``/settings/v1`` after the address's path
    without its trailing slashes."""
    try:
        parts = urlsplit(console.strip())
        _ = parts.port
    except ValueError:
        raise Refused("the console's address is not a URL") from None
    if parts.scheme != "https" or not parts.hostname:
        raise Refused("the console's address must be an https:// URL with a host")
    if "@" in parts.netloc or parts.query or parts.fragment or "?" in console or "#" in console:
        raise Refused("the console's address takes no user, query or fragment")
    return f"https://{parts.netloc.lower()}{parts.path.rstrip('/')}{PATH}"


@dataclass(frozen=True)
class Answer:
    """A console's answer: the settings it serves (known names only), the pin
    as tag and commit, or the reason it serves none."""

    settings: dict[str, str] = field(default_factory=dict)
    pin_tag: str = ""
    pin_commit: str = ""
    pin_status: str = ""


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise Refused("the answer names a key twice")  # never the console's own text
        out[k] = v
    return out


def _pin(data: dict[str, Any]) -> tuple[str, str, str]:
    pin = data.get("pin")
    if pin is None:
        status = data.get("pin_status")
        if status not in PIN_REASONS:
            raise Refused("the answer's pin_status is not one of the known reasons")
        return "", "", str(status)
    if (not isinstance(pin, dict) or set(pin) != {"tag", "commit"}
            or not isinstance(pin["tag"], str) or not isinstance(pin["commit"], str)
            or not PIN_TAG_RE.fullmatch(pin["tag"]) or not PIN_COMMIT_RE.fullmatch(pin["commit"])):
        raise Refused("the answer's pin is not a tag v<x.y.z> and a 40-hex commit")
    return pin["tag"], pin["commit"], ""


def parse_answer(body: bytes) -> Answer:
    """The answer of ``/settings/v1``, form 1. Unknown setting names are left
    out (a later console may serve more); a known one that is not a string, a
    name given twice or another form is refused."""
    if len(body) > ANSWER_MAX:
        raise Refused(f"the answer is over {ANSWER_MAX} bytes")
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError) as exc:
        raise Refused(str(exc) if isinstance(exc, Refused) else "the answer is not JSON") from None
    if not isinstance(data, dict) or data.get("form") != FORM or isinstance(data.get("form"), bool):
        raise Refused(f"the answer is not of form {FORM}")
    settings = data.get("settings")
    if not isinstance(settings, dict):
        raise Refused("the answer holds no settings object")
    known = {k: v for k, v in settings.items() if k in SERVED}
    if not all(isinstance(v, str) for v in known.values()):
        raise Refused("a served setting is not a string")
    if any(has_control(v) for v in known.values()):
        raise Refused("a served setting holds a control character or a lone surrogate")
    tag, commit, status = _pin(data)
    return Answer(known, tag, commit, status)


def _get(url: str, timeout: float, transport: httpx.BaseTransport | None, proxy: Any,
         verify: Any, deadline: float) -> bytes:
    """One GET: ``Accept-Encoding: identity`` and an answer in any other encoding
    refused before its body is read, so the size bound counts the bytes as sent, never
    after a gzip expands them. The worker checks ``deadline`` (``time.monotonic``) at
    every chunk itself, so after fetch() gave up it ends on its own instead of reading
    on from a console that trickles."""
    body = bytearray()
    with httpx.Client(timeout=timeout, follow_redirects=False, transport=transport,
                      trust_env=False, proxy=proxy, verify=verify) as http, \
            http.stream("GET", url, headers={"Accept": "application/json",
                                             "Accept-Encoding": "identity"}) as resp:
        if resp.status_code != 200:
            raise Refused(f"HTTP {resp.status_code}"
                          + (" (a redirect is never followed)" if resp.is_redirect else ""))
        if resp.headers.get("content-encoding", "identity").strip().lower() not in ("", "identity"):
            raise Refused("the answer is encoded (only identity is taken)")
        # an encoding was refused above, so these are the bytes as sent
        for chunk in resp.iter_bytes():
            if time.monotonic() > deadline:
                raise Refused(f"not read within {timeout:g} s")
            body += chunk
            if len(body) > ANSWER_MAX:
                raise Refused(f"answer over {ANSWER_MAX} bytes")
    return bytes(body)


def _tls_cause(exc: BaseException | None) -> str:
    """The TLS reason down an exception's cause chain, bounded, '' for none: a certificate
    the trust store does not know says so (RT-6.48), at most the host the person's own `CB_SETTINGS_URL` names (a name mismatch says it),
    never a path, query or header."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, ssl.SSLCertVerificationError):
            text = exc.verify_message or exc.reason or ""
            return " ".join(f"certificate verify failed: {text}".split())[:100]
        if isinstance(exc, ssl.SSLError):
            return " ".join(str(exc.reason or "").split())[:100]
        exc = exc.__cause__ or exc.__context__
    return ""


def fetch(url: str, timeout: float | None = None, transport: httpx.BaseTransport | None = None,
          environ: Mapping[str, str] | None = None) -> bytes:
    """The answer's bytes from ``url`` (settings_url()): https only, no
    redirect followed, at most ANSWER_MAX bytes as sent, within ``timeout`` for the
    whole request (connection, TLS, headers and body: a console that trickles cannot
    hold a start longer), proxy and trust store only as release.network() takes them
    from ``environ``. Anything else raises Refused."""
    if not url.startswith("https://"):
        raise Refused("https only")
    timeout = TIMEOUT if timeout is None else timeout
    try:
        proxy, verify = release.network(url, {} if environ is None else environ)
    except (OSError, ValueError) as exc:
        raise Refused(f"bad SSL_CERT_FILE or SSL_CERT_DIR ({type(exc).__name__})") from None
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="served-fetch")
    try:
        deadline = time.monotonic() + timeout
        return pool.submit(_get, url, timeout, transport, proxy, verify, deadline).result(timeout=timeout)
    except concurrent.futures.TimeoutError:
        raise Refused(f"not read within {timeout:g} s") from None
    except httpx.HTTPError as exc:
        why = _tls_cause(exc)
        raise Refused(f"not read ({type(exc).__name__}{': ' + why if why else ''})") from None
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
