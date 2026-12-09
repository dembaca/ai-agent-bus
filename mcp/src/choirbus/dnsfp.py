"""The fingerprint of a console's settings from DNS (ADR-028 point 2; RT-6.48 step 8).

The operator publishes a TXT record at ``_choirbus.<the console's host name>``:
``v=cb1 fp=<fingerprint>``, the fingerprint over the six values (served.fingerprint),
or ``v=cb1 tls-only`` for an installation that chose to follow its console without one.
During a change of one of the six there are two ``fp`` records, the current and the
next; either one matching counts. The record puts the anchor into the DNS zone, which a
breach of the console does not reach; no DNSSEC validation is asked of the host.

The name: the console address's host, lowercased, a trailing dot dropped and an
internationalised name in its ASCII form (IDNA, UTS 46), with ``_choirbus.`` in front;
the port and the path are not part of it. An IP literal has no name. A TXT value split
into several strings is joined before it is read; one that does not begin with ``v=cb1 ``
is skipped (a later form has its own tag, ``v=cb2 …``) and counts toward no limit. Three
or more ``v=cb1`` records, one that is neither form, or ``tls-only`` beside an ``fp`` keep
the session off the bus (Refused). A lookup that fails (no answer within its deadline, a
server failure, no resolver) is no fingerprint, never a match.

The lookup is dnspython's stub resolver with the resolvers of ``/etc/resolv.conf``, over
UDP and TCP port 53: under corral it needs no grant (checked with corral 0.26.0 on macOS).
"""
from __future__ import annotations

import ipaddress
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import idna

from .served import Refused

PREFIX = "_choirbus."
TAG = b"v=cb1 "
TLS_ONLY = "tls-only"
MAX_RECORDS = 2             # the current fingerprint and the next
TIMEOUT = 3.0               # the whole lookup, every resolver and retry included
_FP = re.compile(rb"fp=([0-9a-fA-F]{64})")


class NoRecord(Exception):
    """The name does not exist or holds no TXT record."""


class LookupFailed(Exception):
    """No answer: a timeout, a server failure, no resolver; why (no value of the zone)."""


@dataclass(frozen=True)
class Record:
    """What the lookup of one name found."""

    name: str                           # the name looked up; '' when the host has none
    fingerprints: tuple[str, ...] = ()  # lowercased, at most MAX_RECORDS
    tls_only: bool = False
    count: int = 0                      # the v=cb1 records the name held
    failed: str = ""                    # why no answer came (the lookup failed, or no name)

    def info(self) -> dict[str, Any]:
        """bus_info's `settings.dns`: the name, how many v=cb1 records, why it failed."""
        out: dict[str, Any] = {"name": self.name or None, "records": self.count}
        return out | ({"failed": self.failed} if self.failed else {})

    def why_none(self) -> str:
        """Why this lookup gave no fingerprint, for a reason; '' when it gave one."""
        if self.fingerprints or self.tls_only:
            return ""
        if not self.name:
            return f"the console's address has no name for a TXT record ({self.failed})"
        if self.failed:
            return f"the lookup of {self.name} failed ({self.failed})"
        return f"{self.name} holds no v=cb1 record"


def record_name(url: str) -> str:
    """``_choirbus.<host>`` for a console's address or its settings URL; Refused for a host
    that is no name (an IP literal: it needs the fingerprint set by hand)."""
    try:
        host = urlsplit(url.strip()).hostname or ""
    except ValueError:
        host = ""
    host = host.rstrip(".")
    if not host:
        raise Refused("the console's address names no host")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise Refused("an IP literal")
    try:
        ascii_name = idna.encode(host, uts46=True).decode("ascii")
    except (idna.IDNAError, UnicodeError):
        raise Refused("not a host name IDNA can encode") from None
    return PREFIX + ascii_name.lower()


def parse(name: str, values: Iterable[bytes]) -> Record:
    """The v=cb1 records among a name's TXT values (each joined from its strings)."""
    fingerprints: list[str] = []
    tls_only = False
    count = 0
    for value in values:
        if not value.startswith(TAG):
            continue
        count += 1
        rest = value[len(TAG):]
        if rest == TLS_ONLY.encode():
            tls_only = True
        elif m := _FP.fullmatch(rest):
            fingerprints.append(m.group(1).decode("ascii").lower())
        else:
            raise Refused(f"a v=cb1 record at {name} is neither `v=cb1 fp=<64 hex characters>` "
                          f"nor `v=cb1 {TLS_ONLY}`")
    if count > MAX_RECORDS:
        raise Refused(f"{name} holds {count} v=cb1 records: at most {MAX_RECORDS}, the current "
                      "fingerprint and the next")
    if tls_only and fingerprints:
        raise Refused(f"{name} holds both `v=cb1 {TLS_ONLY}` and a fingerprint: one or the other")
    return Record(name, tuple(fingerprints), tls_only, count)


def _real_resolve(name: str, timeout: float) -> list[bytes]:
    """The TXT values of `name`, each joined from its strings; NoRecord or LookupFailed."""
    import dns.exception
    import dns.resolver

    try:
        resolver = dns.resolver.Resolver()  # /etc/resolv.conf
        answer = resolver.resolve(name + ".", "TXT", lifetime=timeout, search=False)
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        raise NoRecord from None
    except dns.exception.Timeout:
        raise LookupFailed(f"no answer within {timeout:g} s") from None
    except dns.resolver.NoNameservers:
        raise LookupFailed("no name server answered it (a server failure)") from None
    except Exception as exc:  # noqa: BLE001 — no resolver, a bad answer: no fingerprint
        raise LookupFailed(type(exc).__name__) from None
    return [b"".join(rdata.strings) for rdata in answer]


Resolve = Callable[[str, float], list[bytes]]
# The lookup used when none is handed in; the tests' conftest replaces it, so no test
# reaches the real DNS.
_resolve: Resolve = _real_resolve


def lookup(url: str, *, timeout: float = TIMEOUT, resolve: Resolve | None = None) -> Record:
    """The record for a console's address. A host without a name, a failed lookup and a
    name without a v=cb1 record give no fingerprint; a record of the wrong form refuses."""
    try:
        name = record_name(url)
    except Refused as exc:
        return Record("", failed=str(exc))
    try:
        values = (resolve or _resolve)(name, timeout)
    except NoRecord:
        return Record(name)
    except LookupFailed as exc:
        return Record(name, failed=str(exc) or "failed")
    return parse(name, values)
