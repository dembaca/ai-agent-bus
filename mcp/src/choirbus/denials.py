"""The refusals of Claude Code's auto mode in this process's current turn (#650, RT-6.13 step 8).

The PermissionDenied hook posts each one (POST /v1/denied); the Stop hook reads them
(GET /v1/denied) and asks the agent once to tell its human. In memory only: a refusal
is the turn's, a new turn (the prompt hook's `working`) forgets it. Every field is
bounded again here, whatever the hook sent.
"""

from __future__ import annotations

from . import asks

MAX_KEPT = 10    # refusals kept, the oldest dropped
FIELD_MAX = 300  # characters of tool, preview and reason

_kept: list[dict[str, str | int]] = []
_reminded = False


def _bound(value: object) -> str:
    """A string without control characters, at most FIELD_MAX long; anything else is empty."""
    if not isinstance(value, str):
        return ""
    return "".join(c for c in value if c >= " " and c != "\x7f")[:FIELD_MAX]


def add(tool: object, preview: object, reason: object, now_ms: int) -> None:
    """Keep one refusal of this turn."""
    _kept.append({"tool": _bound(tool), "preview": _bound(preview), "reason": _bound(reason),
                  "at_ms": int(now_ms)})
    del _kept[:-MAX_KEPT]


def turn_started() -> None:
    """A new turn: no refusal and no reminder of the last one."""
    global _reminded
    _kept.clear()
    _reminded = False


def pending() -> list[dict[str, str | int]]:
    """The refusals of this turn, oldest first; none once the Stop hook asked."""
    return [] if _reminded else [dict(d) for d in _kept]


def reminded() -> None:
    """The Stop hook asked the agent once this turn."""
    global _reminded
    _reminded = True


def asked_since(uid: str, ms: int) -> bool:
    """Whether this session opened an ask after `ms` (epoch ms): an open ask or one queued
    behind another, each with the time asks.add / asks.enqueue recorded. The asks file keeps
    whole seconds, so one in the refusal's own second counts as after it: no nag, never a
    second block."""
    when = ms // 1000
    return (any(at >= when for at in asks._read(uid)[0].values())
            or any(float(q.get("at", 0)) >= when for q in asks.queued(uid)))
