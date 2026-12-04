"""``GET /settings/v1``: the settings a person's host fetches from the console
(RT-6.48; ADR-015, the addition of 2026-12-03, point 1).

Public, without a login, read-only: the answer is built once at the start from
the console's settings and the pin's check, and served from memory, with no
call to NATS or Keycloak per request. Its rate bound is its own, apart from the
login's 16 a minute (RISK-24), so a flood here cannot lock operators out of the
login: one global token bucket (GLOBAL_PER_MIN) for every request, and a
per-client bucket (CLIENT_PER_MIN) only when the request comes through a proxy
listed in ``CB_CONSOLE_TRUSTED_PROXIES``, whose ``X-Forwarded-For`` names the
client as the bridge reads it (``clientIPOf`` in services/bridge): walked from
the right past further trusted proxies, the first address that is not one; an
entry that is no IP, or a chain of nothing but proxies, counts as the proxy
itself. A peer that is no trusted proxy meets the global bucket only, so a
forged header never buys a fresh bucket.
"""
from __future__ import annotations

import ipaddress
import json
import math
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from mattermost_ai_agent_bus import served

from . import config
from .pin import Pin

PATH = served.PATH
GLOBAL_PER_MIN = 300
CLIENT_PER_MIN = 20
CLIENTS_MAX = 4096        # per-client buckets kept; past it the full ones go first

Address = ipaddress.IPv4Address | ipaddress.IPv6Address
Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def body(settings: config.Settings, pin: Pin) -> bytes:
    """The answer, once: the form, the served values in the ADR table's order,
    the pin or the reason there is none. Never anything else."""
    data = {"form": served.FORM, "settings": dict(settings.served)}
    data.update(pin.as_json())
    out = json.dumps(data).encode()
    assert len(out) <= config.SERVED_BODY_MAX, "the settings check bounds the answer"
    return out


def _address(text: str) -> Address | None:
    try:
        addr = ipaddress.ip_address(text.strip())
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped      # a dual-stack socket's IPv4 peer
    return addr


def client_of(peer: str, forwarded: str, proxies: tuple[Network, ...]) -> str | None:
    """The client a per-client bucket counts, or None when the peer is no
    trusted proxy (then only the global bucket counts)."""
    ip = _address(peer)
    if ip is None or not any(ip in p for p in proxies):
        return None
    entries = forwarded.split(",") if forwarded else []
    for entry in reversed(entries):
        addr = _address(entry)
        if addr is None:
            return str(ip)
        if any(addr in p for p in proxies):
            continue
        return str(addr)
    return str(ip)


@dataclass
class _Bucket:
    tokens: float
    at: float


@dataclass
class Bound:
    """The endpoint's rate bound; ``admit`` answers 0 when the request may
    pass, else the seconds until it could (the 429's Retry-After)."""

    proxies: tuple[Network, ...] = ()
    now: Callable[[], float] = time.monotonic
    global_per_min: int = GLOBAL_PER_MIN
    client_per_min: int = CLIENT_PER_MIN
    _global: _Bucket | None = None
    _clients: dict[str, _Bucket] = field(default_factory=dict)

    @staticmethod
    def of(trusted: tuple[str, ...]) -> "Bound":
        return Bound(tuple(ipaddress.ip_network(p) for p in trusted))

    def _fill(self, bucket: _Bucket, per_min: int, now: float) -> float:
        """Refill ``bucket``; the seconds until it holds a token (0: it does)."""
        bucket.tokens = min(float(per_min), bucket.tokens + (now - bucket.at) * per_min / 60.0)
        bucket.at = now
        return 0.0 if bucket.tokens >= 1.0 else (1.0 - bucket.tokens) * 60.0 / per_min

    def _client(self, key: str, now: float) -> _Bucket:
        bucket = self._clients.get(key)
        if bucket is None:
            if len(self._clients) >= CLIENTS_MAX:
                self._evict(now)
            bucket = self._clients[key] = _Bucket(float(self.client_per_min), now)
        return bucket

    def _evict(self, now: float) -> None:
        """Make room: the buckets that refilled go; failing that, the oldest
        half (the global bucket still holds whatever a fresh one admits)."""
        for key in [k for k, b in self._clients.items()
                    if self._fill(b, self.client_per_min, now) == 0.0
                    and b.tokens >= self.client_per_min]:
            del self._clients[key]
        if len(self._clients) >= CLIENTS_MAX:
            for key in list(self._clients)[:CLIENTS_MAX // 2]:
                del self._clients[key]

    def admit(self, peer: str, forwarded: str) -> float:
        now = self.now()
        if self._global is None:
            self._global = _Bucket(float(self.global_per_min), now)
        wait = self._fill(self._global, self.global_per_min, now)
        key = client_of(peer, forwarded, self.proxies)
        bucket = self._client(key, now) if key is not None else None
        if bucket is not None:
            wait = max(wait, self._fill(bucket, self.client_per_min, now))
        if wait > 0.0:
            return wait
        self._global.tokens -= 1.0
        if bucket is not None:
            bucket.tokens -= 1.0
        return 0.0


def retry_after(wait: float) -> str:
    """Whole seconds, at least one."""
    return str(max(1, math.ceil(wait)))
