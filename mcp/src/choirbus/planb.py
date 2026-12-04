"""Plan B's switches (ADR-014 phase 5, RT-6.39 step 5).

A switch is one per plan B piece (1 to 15; 14, "registration ends", has none) and channel, off
by default. An administrator sets
it in the channel directory; the login service writes the pieces that are on for a channel on
the presence stream, `<presence>.planb.<channel>.v1`, at each credential. A running NatsBus
attaches its reading of those records as the source; `on` asks it. `known` says whether that
reading is complete: the bus has read the presence stream's records once (RT-6.39 step 6 asks it
before it decides or keeps anything by a switch).

Absent means off: a piece that is not switched on takes the old path, over the agent's
registrar bot. A home that is not over NATS has no source, so every piece is off there.

CB_PLANB_TEST lists piece numbers (comma separated) that are on in every channel, without a
source. It counts only while pytest runs a test; set anywhere else it is ignored.

This module imports nothing from natsbus: natsbus imports it.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Collection

from . import config

log = logging.getLogger(__name__)

MAX_PIECE = 15  # plan B's highest switch: 14, "registration ends", has none; 15 gates the
# file ids on a person's post (RT-6.42 step 2). The flip's "every piece on" stays 1 to 13
# (nobot.ALL_PIECES): a home holds no bot whether or not 15 is on.
TEST_ENV = "CB_PLANB_TEST"

_source: Callable[[str], frozenset[int]] | None = None
_known: Callable[[], bool] | None = None
_held: Callable[[str], frozenset[int]] | None = None
_warned: set[str] = set()


def attach(source: Callable[[str], frozenset[int]], known: Callable[[], bool] | None = None,
           held: Callable[[str], frozenset[int]] | None = None) -> None:
    """`known` says whether the source has read the records (none: `known` stays false); `held`
    gives the pieces of the record the source holds for a channel, stale or not (none: none)."""
    global _source, _known, _held
    _source = source
    _known = known
    _held = held


def detach(source: Callable[[str], frozenset[int]]) -> None:
    """Clears the source only when it is the attached one (bound methods of one object match)."""
    global _source, _known, _held
    if _source is not None and _source == source:
        _source = None
        _known = None
        _held = None


def _warn_once(key: str, text: str, *args: object) -> None:
    if key not in _warned:
        _warned.add(key)
        log.warning(text, *args)


def _test_pieces() -> frozenset[int]:
    raw = config.env(TEST_ENV)
    if not raw:
        return frozenset()
    if "PYTEST_CURRENT_TEST" not in os.environ:
        _warn_once("outside", "%s is for tests only; ignored", TEST_ENV)
        return frozenset()
    out: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            n = int(part)
        except ValueError:
            n = 0
        if 1 <= n <= MAX_PIECE and n != 14:  # 14 is the registration sequence, no switch (#447)
            out.add(n)
        else:
            _warn_once(f"bad:{part}", "%s: %r is not a piece number from 1 to %d; ignored",
                       TEST_ENV, part, MAX_PIECE)
    return frozenset(out)


def on(piece: int, channel: str) -> bool:
    """True when `piece` is switched on for `channel`."""
    if (not isinstance(piece, int) or isinstance(piece, bool) or not 1 <= piece <= MAX_PIECE
            or piece == 14):  # 14 is the registration sequence, no switch (#447)
        return False
    if piece in _test_pieces():
        return True
    source = _source
    if source is None:
        return False
    try:
        return piece in source(channel)
    except Exception as exc:
        log.debug("plan B source failed for %s: %s", channel, exc)
        return False


def known() -> bool:
    """True once `on` answers from the records read, not for want of them: a source is attached
    and has read the presence stream's records (the bus is synced). Before that a switch that is
    on reads as off, so nothing may be decided or kept by it (RT-6.39 step 6)."""
    fn = _known
    if _source is None or fn is None:
        return False
    try:
        return bool(fn())
    except Exception as exc:
        log.debug("plan B known failed: %s", exc)
        return False


def forced(pieces: Collection[int]) -> bool:
    """True while CB_PLANB_TEST names every one of `pieces` (and `PYTEST_CURRENT_TEST` is
    set): they stand in for a source's records, so those switches count as read without one.
    A list that names only some of them leaves them not read (#385)."""
    asked = frozenset(pieces)
    return bool(asked) and asked <= _test_pieces()


def attached() -> bool:
    """True while a source is attached: a NATS bus of this process reads the switches. Without
    one every piece is off for good (a session not over NATS), never merely not read yet."""
    return _source is not None


def undecided(channel: str, pieces: Collection[int]) -> bool:
    """True when a source is attached but cannot say whether all of `pieces` are on for
    `channel`: the records are not read yet (`known`), or the record the source holds names
    them all while `on` reads one of them off, since that record went stale (a stale record is
    not known off, as RT-6.13 step 7 has it for piece 10). False without a source."""
    if _source is None:
        return False
    if not known():
        return True
    want = frozenset(pieces)
    if all(on(p, channel) for p in want):
        return False
    fn = _held
    if fn is None:
        return False
    try:
        return want <= fn(channel)
    except Exception as exc:
        log.debug("plan B held failed for %s: %s", channel, exc)
        return True
