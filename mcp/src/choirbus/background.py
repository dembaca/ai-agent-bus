"""Background work that outlives a turn, as counts (#664, RT-6.6 step 14).

A session counts as working only during a turn (the turn hooks, RT-6.2). Work that goes
on after it, a background subagent or a background shell job, was invisible: the
presence said idle. The harness reports how much runs: Claude Code's `Stop` and
`SubagentStop` hooks read the `background_tasks` list their input carries and post the
counts (`POST /v1/background`), the OpenCode plugin counts the running child sessions of
its bound session. Numbers only: no description, command or prompt reaches the server.

The count is true as of its last report. It expires one renewal before a lease is over
(max_age: CB_LEASE_SEC less CB_HEARTBEAT_SEC) without a new one, so a card, written at a
renewal and read until the next, never shows an old "2 subagents"; a new turn clears it (the turn's own `working` says more), and the
`Stop` at its end reports it again.
"""
from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

MAX = 99  # each count is capped here (natsbus.CARD_BACKGROUND_MAX)

_counts: tuple[int, int] | None = None
_at = 0.0


def _count(v: object) -> int | None:
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        return None
    return min(v, MAX)


def parse(body: Mapping[str, Any]) -> tuple[int, int] | None:
    """`{"subagents": n, "jobs": m}` as two counts, each 0 to MAX (capped); None for a body
    that holds anything else (a negative, a non-int, a missing count)."""
    subagents, jobs = _count(body.get("subagents")), _count(body.get("jobs"))
    if subagents is None or jobs is None:
        return None
    return subagents, jobs


def record(counts: tuple[int, int], now: float | None = None) -> bool:
    """Keep this report; True when the card changes (the counts differ from what it showed)."""
    global _counts, _at
    before = current(now)
    _counts, _at = counts, time.time() if now is None else now
    return before != current(now)


def clear() -> bool:
    """A new turn: the counts go. True when the card showed some."""
    global _counts
    shown = current() is not None
    _counts = None
    return shown


def max_age() -> float:
    """How old a report may be on a card: one lease less one renewal (lease.heartbeat_sec,
    at least one renewal). The card is written at a renewal and read until the next one, so
    no card ever shows a count older than a lease (6ksh's review)."""
    from . import lease

    beat = lease.heartbeat_sec()
    return max(beat, lease.lease_sec() - beat)


def current(now: float | None = None) -> dict[str, int] | None:
    """The card's `background` (`{"subagents": n, "jobs": m}`), or None: no report, both
    counts 0, or the last report older than one lease."""
    from . import lease  # the lease's length is a setting of its own (CB_LEASE_SEC)

    if _counts is None or _counts == (0, 0):
        return None
    if (time.time() if now is None else now) - _at > max_age():
        return None
    return {"subagents": _counts[0], "jobs": _counts[1]}


def words(card: Mapping[str, int] | None) -> str:
    """The roster's words for a card's `background`: "2 subagents, 1 background job"; ''
    without any."""
    if not card:
        return ""
    parts = []
    s, j = card.get("subagents", 0), card.get("jobs", 0)
    if s:
        parts.append(f"{s} subagent{'s' if s != 1 else ''}")
    if j:
        parts.append(f"{j} background job{'s' if j != 1 else ''}")
    return ", ".join(parts)
