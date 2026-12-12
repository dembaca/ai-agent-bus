"""Plan B's switches, all on (ADR-032 point 1; formerly ADR-014 phase 5, RT-6.39 step 5).

Plan B is the only plan: every piece (1 to 15; 14, "registration ends", has none) is on in every
channel, so `on` is true for every valid piece and named channel. The login service still
publishes the per-home record on the presence stream (`<presence>.planb.<channel>.v1`) for hosts
before 0.118.0 until 0.120.0; this host no longer reads it. `attach` and `detach` stay as no-ops
for the bus that still calls them. The module and its callers' checks go with #831 and #832.
"""

from __future__ import annotations

from collections.abc import Callable, Collection

MAX_PIECE = 15  # plan B's highest piece: 14, "registration ends", has none; 15 the file ids on a
# person's post (RT-6.42 step 2).


def attach(source: Callable[[str], frozenset[int]], known: Callable[[], bool] | None = None,
           held: Callable[[str], frozenset[int]] | None = None) -> None:
    """No-op: no record is read (ADR-032 point 1)."""


def detach(source: Callable[[str], frozenset[int]]) -> None:
    """No-op (ADR-032 point 1)."""


def on(piece: int, channel: str) -> bool:
    """True for every plan B piece (1 to 15, 14 excluded) and every named channel: plan B is the
    only plan (ADR-032 point 1). The callers' checks go with #831 and #832."""
    if (not isinstance(piece, int) or isinstance(piece, bool) or not 1 <= piece <= MAX_PIECE
            or piece == 14):  # 14 is the registration sequence, no switch (#447)
        return False
    return bool(channel)


def known() -> bool:
    """Always true: there are no records to wait for (ADR-032 point 1)."""
    return True


def forced(pieces: Collection[int]) -> bool:
    """Always true for a non-empty set: every piece is on (ADR-032 point 1)."""
    return bool(frozenset(pieces))


def attached() -> bool:
    """Always true: every piece is on with or without a source (ADR-032 point 1)."""
    return True


def undecided(channel: str, pieces: Collection[int]) -> bool:
    """Always false: every piece is on (ADR-032 point 1)."""
    return False
