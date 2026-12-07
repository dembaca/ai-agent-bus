"""The host's addresses from one name, ``CB_HOST`` (RT-6.49; issue #653).

``CB_HOST=<name>[:<port>]`` gives ``CB_NATS_URL=tls://<name>:4222`` and
``CB_RECORDS_URL=https://<name>[:<port>]``, and the console's address
``CB_SETTINGS_URL=https://<name>[:<port>]``. A value set by hand wins, then one a
console served (RT-6.48 step 10), then the derived one: ``CB_HOST`` only fills the
names still unset. The derived console address is fetched only with a
``CB_SETTINGS_FINGERPRINT`` (``hostsettings._start``); without one nothing is
fetched and the gate stays open, so a host that cannot reach a console still runs.

The name is checked at the start by the console address rule (``served.console_origin``):
a host name or an IP literal, an optional port, no scheme, path, user, query or fragment;
anything else refuses the start (``entry.main``). The login's issuer is never derived
from it: a name would then pick the identity provider (a separate trust decision).
"""
from __future__ import annotations

import os
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass, field

from . import config, served

ENV = "CB_HOST"
NATS_PORT = 4222
NATS = "CB_NATS_URL"
RECORDS = "CB_RECORDS_URL"
CONSOLE = "CB_SETTINGS_URL"
FILLED = (NATS, RECORDS)


class Refused(ValueError):
    """CB_HOST is not a bare host name: the start is refused with the reason."""


@dataclass(frozen=True)
class Derived:
    """The three addresses one CB_HOST gives."""

    host: str                     # as checked: the name lowercased, with its port if any
    nats_url: str
    records_url: str
    console_url: str

    def value(self, name: str) -> str:
        return {NATS: self.nats_url, RECORDS: self.records_url, CONSOLE: self.console_url}[name]


def parse(raw: str) -> Derived:
    """The addresses for one CB_HOST value; Refused names why, never the value."""
    text = raw.strip()
    if not text or any(c in text for c in "/@?#") or "://" in text:
        raise Refused(f"{ENV} is a bare host name, optionally with a port (bus.example.org or "
                      "bus.example.org:8443): no scheme, path, user, query or fragment")
    origin = served.console_origin(f"https://{text}")
    if origin is None:
        raise Refused(f"{ENV} is no host name: letters, digits, dots and hyphens, or an IP "
                      "literal in brackets, optionally with a port from 1 to 65535")
    host = origin.removeprefix("https://")
    name = host.rsplit(":", 1)[0] if not host.endswith("]") else host
    return Derived(host=host, nats_url=f"tls://{name}:{NATS_PORT}",
                   records_url=origin, console_url=origin)


def derived(environ: Mapping[str, str] | None = None) -> Derived | None:
    """The addresses CB_HOST gives, None when it is unset; Refused for a bad value."""
    raw = config.env(ENV, environ=os.environ if environ is None else environ)
    return parse(raw) if raw.strip() else None


@dataclass
class State:
    """Where each address came from at this start: hand, console, host or unset."""

    host: str = ""
    hand: frozenset[str] = frozenset()
    sources: dict[str, str] = field(default_factory=dict)


_state = State()


def start(environ: Mapping[str, str] | None = None) -> State:
    """Before the console's settings are read (entry.main): checks CB_HOST (Refused) and
    notes which addresses were set by hand."""
    global _state
    env = os.environ if environ is None else environ
    got = derived(env)
    hand = frozenset(n for n in (NATS, RECORDS, CONSOLE) if config.env(n, environ=env))
    _state = State(host=got.host if got else "", hand=hand)
    return _state


def fill(environ: MutableMapping[str, str] | None = None, *, console: str = "",
         served: str = "console") -> State:
    """After the console's settings (entry.main): the derived NATS and records addresses
    fill the names still unset; `console` is how the console address was used
    (hostsettings.console_source), `served` where a served value came from (`console`
    or `cache`, hostsettings.served_source). Records each address's source for bus_info."""
    env = os.environ if environ is None else environ
    got = derived(env)
    sources: dict[str, str] = {}
    for name in FILLED:
        if name in _state.hand:
            sources[name] = "hand"
        elif config.env(name, environ=env):
            sources[name] = served
        elif got is not None:
            config.put(name, got.value(name), env)
            sources[name] = "host"
        else:
            sources[name] = "unset"
    sources[CONSOLE] = "hand" if CONSOLE in _state.hand else (console or "unset")
    _state.sources = sources
    return _state


def info() -> dict[str, object] | None:
    """bus_info's `settings.host`: the name and where each address came from; None
    without CB_HOST."""
    if not _state.host:
        return None
    return {"name": _state.host, **_state.sources}
