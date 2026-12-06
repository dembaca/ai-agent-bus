"""``GET /marketplace.json``: Claude Code's marketplace, built from the verified pin
(ADR-015, the addition of 2026-12-06; RT-6.48 steps 15 to 17).

Public, without a login, beside ``/settings/v1`` and under its rate bound. The
answer is built once at the start from the one Pin the console holds, the one
``/settings/v1`` serves, so the two cannot differ. One plugin entry, source
``github`` with the pin's tag as ``ref`` and its commit as ``sha``; no
``version``: the ``plugin.json`` at that commit decides. No verified pin, or one
before v0.111.0 (the plugin was named ``ai-agent-bus`` before it): 503 with a
fixed text, never an older pin, never an entry without ``sha``. No repository
set: no marketplace (404).
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from .pin import Pin

MARKETPLACE_PATH = "/marketplace.json"
PLUGIN = "choirbus"           # the name in plugin.json from 0.111.0 on, fixed
PLUGIN_DESCRIPTION = "Choirbus: coordinate coding agents over a bus"
FIRST = (0, 111, 0)           # the first release whose plugin is named PLUGIN
NOT_VERIFIED = "pin not verified"
BEFORE_FIRST = "pin before v0.111.0"


@dataclass(frozen=True)
class Answer:
    """The endpoint's one answer: 200 with the catalog, or 503 with a fixed
    text; ``state`` is the health answer's word."""

    status: int
    body: bytes
    content_type: str
    state: str


def _release(tag: str) -> tuple[int, ...]:
    """``v<x.y.z>`` as numbers; the pin's form is checked at the start."""
    return tuple(int(n) for n in tag[1:].split("."))


def catalog(name: str, repo: str, pin: Pin) -> bytes:
    """The marketplace.json for a verified pin, keys in Claude Code's order."""
    data = {
        "name": name,
        "owner": {"name": name},
        "description": f"Choirbus, pinned to {pin.tag} by this installation's console",
        "plugins": [{
            "name": PLUGIN,
            "source": {"source": "github", "repo": repo, "ref": pin.tag, "sha": pin.commit},
            "description": PLUGIN_DESCRIPTION,
        }],
    }
    return (json.dumps(data, indent=2) + "\n").encode("utf-8")


def _refused(why: str) -> Answer:
    return Answer(503, f"marketplace: {why}\n".encode(), "text/plain; charset=utf-8",
                  f"not served: {why}")


def answer(name: str, repo: str, pin: Pin) -> Answer | None:
    """The answer, once at the start; None when no repository is set."""
    if not repo:
        return None
    if not pin.verified:
        return _refused(NOT_VERIFIED)
    if _release(pin.tag) < FIRST:
        return _refused(BEFORE_FIRST)
    return Answer(200, catalog(name, repo, pin), "application/json", "served")


def health(market: Answer | None) -> str:
    """The health answer's line."""
    return f"marketplace: {market.state if market else 'off'}"
