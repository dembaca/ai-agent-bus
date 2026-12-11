"""Presence lease, coordinator crown and roster (RT-6.6 in docs/arc42/06-runtime-view.md).

The MCP server keeps them. Mattermost carries them as the bot's user status and
custom status (emoji, text, expiry), read and written here and in client.py
only. Two files in the state dir hold the local side: presence-<uid>.env (the
state and label last reported, STATE / LABEL) and coord-<uid>.env (the crown
lease CROWN_UNTIL, the home it was claimed in CROWN_HOME, a pending take,
YIELD_UNTIL after a release); the status line (cli/choirbus-statusline.sh)
reads CROWN_UNTIL. The crown is its home's (ADR-002, RT-6.6 step 5): held
only while CROWN_HOME is this server's home (crown_held).

Every status is a lease of CB_LEASE_SEC (default 900 s). heartbeat() renews it
every CB_HEARTBEAT_SEC (default 300 s) while the session lives, faster while a
take is pending, and claims or yields the crown on the way (tick). A session
that dies stops renewing, so its status, and a crown, run out on their own.
The crown is short (ADR-007 phase 1, RT-6.6 steps 2 and 6): its holder renews
it every CB_CROWN_BEAT_SEC (default 60 s) and it ends after CB_CROWN_LEASE_SEC
(default 150 s); the others look again when it would end, each after its slot
(SLOT_SEC times its place among those that stand), and the first that finds
it gone claims it.
Everything here fails open: presence is cosmetic and must never disturb a
session.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import time
import weakref
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from . import a2a, channel, crownlog, crownmove, identity, life, owners, ownpost, planb, release, session_file, stats, usage
from . import config
from .model import ChannelUser, Mark, Post, Refused, RosterEntry, StatusMark

if TYPE_CHECKING:
    from .port import ChatPort

log = logging.getLogger(__name__)

PENDING_POLL_SEC = 30.0
# ADR-007 step 2: the n-th agent that stands looks for a free crown n slots
# after the holder's status would end.
SLOT_SEC = 10.0
STATES = ("working", "listening", "idle", "bus", "offline")
# The status text's first word for an agent without a sign (ADR-007 amendment step 1).
SILENT = "silent"
# Also after `coordinator · `: a silent holder within its last crown lease (#64).
_SILENT_SINCE = re.compile(rf"(?:coordinator · )?{SILENT} · no sign since (\d\d:\d\dZ)")
# A segment of a holder's status text: its server sets the receipts (👀, ⏳) on the
# posts that wake it (ADR-007 amendment, decided 2026-11-12; RT-6.6 step 10). A
# holder without it (an older plugin) is judged as before: nobody claims over it.
RECEIPT_MARK = a2a.symbol(Mark.SEEN)
# A segment of an agent's status text while its coordinator("take") waits (RT-6.6 step 4,
# #64): `take pending until HH:MM:SSZ`. Its peers in the same home leave a free crown to
# it until then. Only the server writes it, renewed at each of the taker's checks
# (PENDING_POLL_SEC) for two of them; a label never carries the words (_NO_TAKE_WORDS).
TAKE_PENDING = "take pending"
TAKE_MARK_SEC = 60
_TAKE_SKEW_SEC = 15  # the clocks of two hosts may differ a little
_TAKE_PENDING = re.compile(rf"(?:^| · ){TAKE_PENDING} until (\d\d):(\d\d):(\d\d)Z(?: · |$)")
_NO_TAKE_WORDS = re.compile(r"take\W*pending|handed\W*to", re.IGNORECASE)
# A segment of a releasing holder's status text in a Mattermost home (ADR-007 amendment 2 point
# 3): `handed to <username> until HH:MM:SSZ`, the agent its release hands the crown back to (the
# one it held before the move). Only the server writes it, for one heartbeat and a crown beat
# (_hand_mark_sec), and that agent's server takes it on it only from the agent its own record says
# the crown moved to; that server ticks every crown beat while it waits for a hand-back
# (_hand_back_watch), so it takes within one. Its peers leave a free crown to that agent only for
# the mark's first crown beat (from its start, until − _hand_mark_sec, _handed_fresh), and only
# when the mark's writer is the holder their own view saw last (fcae45's read of 8fef8d30): a
# named agent that does not take holds a free crown back no longer than that.
_HANDED = re.compile(r"(?:^| · )handed to ([\w.-]+) until (\d\d):(\d\d):(\d\d)Z(?: · |$)")


def _take_mark(now: float) -> str:
    return f"{TAKE_PENDING} until {time.strftime('%H:%M:%SZ', time.gmtime(now + TAKE_MARK_SEC))}"


def _mark_at(m: re.Match[str] | None, now: float, *, first: int = 1) -> float:
    """The epoch of a mark's `HH:MM:SSZ` (groups first..first+2) nearest to now; 0 without one."""
    if not m:
        return 0.0
    day = now - now % 86400
    at = day + int(m[first]) * 3600 + int(m[first + 1]) * 60 + int(m[first + 2])
    if at - now > 43200:
        at -= 86400  # written before midnight, read after it
    elif now - at > 43200:
        at += 86400
    return at


def _take_at(text: str, now: float) -> float:
    """When a waiting take's mark in the status text runs out (epoch s): 0 when there is none, or
    its time has run out or lies far ahead. Marks renewed alike: the earlier, the earlier take."""
    at = _mark_at(_TAKE_PENDING.search(text), now)
    return at if 0 < at - now <= TAKE_MARK_SEC + _TAKE_SKEW_SEC else 0.0


def _take_shown(text: str, now: float) -> bool:
    """The status text shows a waiting take whose time has not run out (nor lies far ahead)."""
    return bool(_take_at(text, now))


def _handed_shown(text: str, now: float) -> str:
    """The username a releasing holder's status hands the crown back to (`handed to <name>
    until HH:MM:SSZ`, ADR-007 amendment 2 point 3) while its time runs; '' none."""
    m = _HANDED.search(text)
    at = _mark_at(m, now, first=2)
    return m[1].lower() if m and 0 < at - now <= _hand_mark_sec() + _TAKE_SKEW_SEC else ""


def _handed_fresh(text: str, now: float) -> str:
    """_handed_shown, but only within the mark's first crown beat (and the clocks' skew): what a
    peer leaves a free crown to (the crown's review of 8fef8d30, finding 5)."""
    name = _handed_shown(text, now)
    start = _mark_at(_HANDED.search(text), now, first=2) - _hand_mark_sec()
    return name if name and now <= start + crown_beat_sec() + _TAKE_SKEW_SEC else ""


def _hand_mark_sec() -> float:
    """How long a releasing holder's `handed to` mark runs: one tick of the agent named and a crown
    beat, so a named agent that does not take (restarted, its record gone) holds a free crown back
    no longer than that (fcae45's read of 8fef8d30)."""
    return heartbeat_sec() + crown_beat_sec()


async def _taker_waits(client: ChatPort, rows: list[dict[str, Any]], uid: str) -> bool:
    """Another reachable agent of this home, a peer that stands (_election), shows a
    waiting take in time, or a releasing holder's hand-back names it (ADR-007 amendment 2
    point 3): a free crown is its (#64). A guest, a foreign agent or a mark past its time
    counts for nothing."""
    now = time.time()
    home = client.work_channel_name
    # The home exactly: _at_home also lets in a status that names no home (a plugin before
    # 0.59.0), which cannot have written a mark; one that shows it anyway counts for nothing.
    waiting = [r["id"] for r in rows if r["reachable"] and not is_me(r, uid) and r["home"] == home
               and _take_shown(str(r["text"]), now)]
    handed = _handed_pairs(rows, uid, home, now)
    if not waiting and not handed:
        return False
    ids = (await _election(client, rows)).ids
    # a hand-back counts only when its writer stands for the crown too, not by a crown emoji alone
    return any(i in ids for i in waiting) or any(w in ids and n in ids for w, n in handed)
ACTIONS = ("who", "take", "release", "tick")
_UID = re.compile(r"[a-z0-9]{26}")
# One lock per event loop: a status, take, release or tick reads and writes
# coord-<uid>.env around awaits, so they never interleave (a release during a
# tick's renewal would otherwise be undone by the tick's stale reading).
_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = weakref.WeakKeyDictionary()


def _lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _LOCKS.get(loop)
    if lock is None:
        lock = _LOCKS[loop] = asyncio.Lock()
    return lock


def _state_word(emoji: str) -> str:
    """The lease's status emoji as a word, for a status without text (the
    crown's is none)."""
    mark = a2a.status_of(emoji)
    return mark.value if mark and mark is not StatusMark.COORDINATOR else ""


def heartbeat_sec() -> float:
    try:
        return max(30.0, float(config.env("CB_HEARTBEAT_SEC", "300")))
    except ValueError:
        return 300.0


def lease_sec() -> int:
    """How long a status lives without renewal (CB_LEASE_SEC, default 900 s),
    also the window of the agent's sign of life (life.window_sec)."""
    return life.window_sec()


def crown_beat_sec() -> int:
    """How often the holder renews its crown (ADR-007 step 1:
    CB_CROWN_BEAT_SEC, default 60 s, at least 15)."""
    s = config.env("CB_CROWN_BEAT_SEC")
    return max(15, int(s)) if s.isdigit() else 60


def crown_lease_sec() -> int:
    """How long a crown lives without its beat (ADR-007 step 1:
    CB_CROWN_LEASE_SEC, default 150 s, never below two beats)."""
    s = config.env("CB_CROWN_LEASE_SEC")
    return max(2 * crown_beat_sec(), int(s) if s.isdigit() else 150)


# --- local state ----------------------------------------------------------------

def _file(kind: str, user_id: str) -> Path | None:
    """presence-<uid>.env or coord-<uid>.env; None for an id that is none. The key is a bot
    id, or a NATS name (session_file.key_ok, RT-6.2: the kept state since plan B piece 2b)."""
    key = session_file.state_key(user_id)
    return session_file.state_dir() / f"{kind}-{key}.env" if session_file.key_ok(key) else None


def _read(path: Path | None) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        for line in path.read_text().splitlines() if path else ():
            k, sep, v = line.partition("=")
            if sep and k not in out:
                out[k] = v
    except OSError:
        pass
    return out


def _write(path: Path | None, text: str) -> None:
    if path is None:
        return
    try:
        session_file.write_private(path, text)
    except OSError:
        pass


def _bot_coord(user_id: str) -> Path | None:
    """coord-<bot id>.env while the state is keyed by the NATS name (RT-6.2 step 9): the server
    writes the crown lease there too, so a hook from before piece 14c-1 (the status line)
    still finds it. None while the key is the bot id, or without one."""
    if not _UID.fullmatch(user_id) or session_file.state_key(user_id) == user_id:
        return None
    return session_file.state_dir() / f"coord-{user_id}.env"


def _write_coord(user_id: str, text: str) -> None:
    _write(_file("coord", user_id), text)
    if (bot := _bot_coord(user_id)) is not None:
        session_file.write_mirror(bot, text)  # never over another server's own file


def _coord(user_id: str) -> dict[str, int]:
    return {k: int(v) for k, v in _read(_file("coord", user_id)).items() if v.isdigit()}


def _save_coord(user_id: str, crown_until: int, pending: int, yield_until: int,
                home: str | None = None) -> None:
    """home: the home the crown is claimed in (CROWN_HOME); None keeps the
    recorded one. Written only with a crown."""
    if home is None:
        home = crown_home(user_id)
    _write_coord(user_id,
           f"CROWN_UNTIL={crown_until}\nPENDING={pending}\nYIELD_UNTIL={yield_until}\n"
           + (f"CROWN_HOME={home}\n" if crown_until and _UID.fullmatch(home) else ""))


# The home's id as this server resolved it last (home_id): what CROWN_HOME is
# held against; empty until it was resolved once.
_home: list[str] = [""]


async def home_id(client: ChatPort) -> str:
    """client.work_channel_id, kept for crown_held (ADR-002); raises as it does."""
    cid = await client.work_channel_id()
    _home[0] = cid
    return cid


def crown_home(user_id: str) -> str:
    """The home the crown was claimed in (CROWN_HOME); '' when none is recorded."""
    return _read(_file("coord", user_id)).get("CROWN_HOME", "")


def _at_this_home(user_id: str, home: str | None = None) -> bool:
    """The recorded CROWN_HOME is `home` (None: this server's, home_id).
    Before the home is known, or for a file without CROWN_HOME (a server
    before #258 wrote it; the next beat records it), the lease alone counts."""
    want, got = _home[0] if home is None else home, crown_home(user_id)
    return not want or not got or want == got


# --- a home over NATS (RT-6.38, ADR-014 point 16) ----------------------------------------

# A claim older than this (by the NATS server's time, never the local clock) is renewed:
# the presence stream keeps one for 24 h.
CLAIM_RENEW_SEC = 23 * 3600
# After a release or a self-yield the file lease is not armed again for this long: the
# claim's copy takes a moment to come back, and until then the view still names this agent.
NATS_YIELD_SEC = 10
# How long a holder's server keeps the agent its HANDOVER named, for the release that follows
# (RT-6.38 step 12, #454).
HANDOVER_KEEP_SEC = 1800
HINT_NATS_DOWN = "crown over NATS not reachable"


@dataclass(frozen=True)
class CrownView:
    """What the NATS bus says about the crown of this session's home (RT-6.38). me: this
    session's NATS name; holder: the NATS name that holds it ('' none; while a handover counts,
    its taker, #588); candidates: the
    names that may hold it, in claim order (fresh presence, a member, a standing peer);
    member: this session announced its membership of the home; claim_age: how old its own
    claim is by the server's clock, None without one; claimants: the claims with a fresh
    presence of a member, in claim order, before the standing rule; members: the names among
    the claimants and the fresh presences that announced their membership; why: why nobody
    stands ('' while somebody does), for `take` and the `crown` debug lines (#243);
    take_pending: this session's own claim is a pending take; handover: (holder, taker, server
    time) of a recorded handover that still counts (step 12: young enough, the taker stands
    with a pending take), None otherwise; takers: the other candidates whose take is pending, in
    claim order (the earliest take first: a take claim moves behind); handed_by: the standing
    holder of a young handover naming this session, pending take or not ('' none; ADR-007
    amendment 2 point 3, the hand-back); awaited: the holder is the taker a release named whose
    take has not landed yet (#618: it holds the view for at most two crown beats, its own server
    arms no 👑 until it takes), '' otherwise; foreign: where a foreign owner circle keeps
    everyone from the crown, the claimants of it, (NATS name, owner as people read it) in claim
    order, so that `who`, `roster` and `take` can name them (RT-6.38 step 4)."""

    me: str
    holder: str = ""
    candidates: tuple[str, ...] = ()
    member: bool = False
    claim_age: float | None = None
    claimants: tuple[str, ...] = ()
    members: tuple[str, ...] = ()
    why: str = ""
    take_pending: bool = False
    handover: tuple[str, str, float] | None = None
    takers: tuple[str, ...] = ()
    handed_by: str = ""
    awaited: str = ""
    foreign: tuple[tuple[str, str], ...] = ()

    @property
    def mine(self) -> bool:
        return bool(self.me) and self.holder == self.me

    @property
    def held(self) -> bool:
        """This session holds the crown and may wear it: the view names it, and not only as the
        taker a release named whose take has not landed (#618: its take arms the 👑)."""
        return self.mine and self.awaited != self.me


class NatsSource(Protocol):
    """What lease needs of the NATS side (nats_port.NatsPort)."""

    def down(self) -> str:
        """Why the NATS side cannot work for good (failed), '' while it can."""
        ...

    def crown_view(self, home: str) -> CrownView | None:
        """The view of the home's crown, None while unknown (bus not attached, not
        connected, not synced)."""
        ...

    async def prime(self) -> None:
        """Read what the view needs from Mattermost (the trusted humans)."""
        ...

    async def claim(self, home: str, take: bool = False, to: str = "") -> None: ...

    def own_echo_age(self) -> float:
        """Seconds since this agent's own presence last came back over NATS (#539)."""
        ...

    def named(self, to: str) -> str:
        """The one fresh NATS name `to` names by a name only that session owns, '' for none."""
        ...

    def linked(self, rows: Iterable[Mapping[str, Any]]) -> dict[str, str]: ...

    def roster_rows(self, home: str) -> list[dict[str, Any]]:
        """The home's agents from NATS alone (plan B piece 2)."""
        ...

    def own_name(self) -> str:
        """This session's NATS name, '' without a bus."""
        ...

    def owned_link(self, name: str, home: str) -> Any:
        """The bridge's bot record that is the name's link (username, bot), None for none."""
        ...

    async def bot_rows(self, names: Iterable[str]) -> list[dict[str, Any]]:
        """The bots the fresh presences of `names` name, as Mattermost has them (#402)."""
        ...

    def names_of(self, name: str) -> list[str]:
        """The names a NATS name is reached by that only its session owns (#402)."""
        ...

    def readable(self) -> bool:
        """The bus is connected and has read the stored presences."""
        ...

    def owner_of(self, name: str) -> str: ...

    def lowest_claim(self, home: str, names: Iterable[str]) -> str: ...

    @property
    def bridge_bot(self) -> str:
        """CB_MM_BRIDGE_BOT, the bot the bridge mirrors the home into Mattermost with
        (RT-6.36 step 6); "" when none is set."""
        ...

    def ambiguous(self) -> list[str]: ...

    def people_unheard(self) -> list[str]:
        """Plan B piece 11 (RT-6.42 step 12): the channels whose people this session does not
        hear now, the switch on and no fresh signal of the bridge; sorted."""
        ...

    def closed_homes(self) -> list[dict[str, Any]]:
        """This session's halted or retired homes (RT-6.50 step 8): dicts with channel (with ~),
        state, by, why (cleaned, data) and since (ISO 8601 UTC or None)."""
        ...

    def permission_unrelayed(self) -> bool:
        """Plan B piece 10 (RT-6.13 step 7): the switch on and no fresh signal of the bridge
        that relays permission prompts: they stay in the terminal."""
        ...

    def presence_soon(self) -> None:
        """Plan B piece 9: the next presence goes out now, not at the next heartbeat."""
        ...

    async def header_line(self, home: str, line: str) -> bool:
        """Plan B piece 9: the bus line sent to the bridge for the home's header
        (`<req>.header.<agent>`); True when the bridge changed the header. Raises when the
        bridge refused it or did not answer."""
        ...


@dataclass(frozen=True)
class NatsState:
    """kind: `none` (this session's home does not run over NATS), `down` (it does, and the
    NATS side is not built or failed: no crown, no election), `unknown` (not readable now:
    never free, never mine), `ok` (view). why: why it is down, or why unknown where the
    source says (the login records missing or expired, #397), else ''."""

    kind: str
    view: CrownView | None = None
    why: str = ""


_nats_home = ""
_nats_source: NatsSource | None = None
_nats_why = ""
_left_out = ""
_nats_warned: set[str] = set()


def use_nats(home: str, source: NatsSource | None, why: str = "") -> None:
    """Register this session's NATS home (a channel named in CB_NATS_HOMES) and its NATS
    side; `source` None where none was built (no login, no URL): the home then has no crown
    and no Mattermost election, logged once. use_nats("", None) clears it."""
    global _nats_home, _nats_source, _nats_why, _left_out
    _nats_home = home.lstrip("~").lower()
    _nats_source, _nats_why, _left_out = source, why, ""
    if _nats_home and source is None:
        _warn_down(why or "no NATS side was built")


def left_out(home: str, homes: Iterable[str]) -> None:
    """CB_NATS_HOMES is set but names not this session's home (#261): the session stays on
    Mattermost and starts no NATS login. bus_info and the start line say so."""
    global _left_out
    _left_out = (f"home ~{home} is not in CB_NATS_HOMES ({', '.join(sorted(homes))}): this session "
                 "stays on Mattermost and starts no NATS login")


def left_out_note() -> str:
    return _left_out


def is_nats_home(name: str) -> bool:
    """The channel `name` is this session's home and it runs over NATS."""
    return bool(_nats_home) and name.lower() == _nats_home


def _warn_down(why: str) -> None:
    if why not in _nats_warned:
        _nats_warned.add(why)
        log.warning("the home ~%s runs its crown over NATS (CB_NATS_HOMES), but the NATS side is not "
                    "reachable (%s): no crown and no Mattermost election there (RT-6.38)", _nats_home, why)


def nats_state() -> NatsState:
    """This session's home as the crown sees it (RT-6.38): see NatsState."""
    if not _nats_home:
        return NatsState("none")
    source = _nats_source
    why = (_nats_why or "no NATS side was built") if source is None else source.down()
    if why:
        _warn_down(why)
        return NatsState("down", why=why)
    assert source is not None
    view = source.crown_view(_nats_home)
    if view is not None:
        return NatsState("ok", view)
    # why it is unknown, where the source says (NatsPort: the login records, #397)
    unread = getattr(source, "crown_unknown_why", None)
    return NatsState("unknown", why=unread(_nats_home) if callable(unread) else "")


def crown_view_line(view: CrownView) -> str:
    """The `crown` debug line (RT-6.31, RT-6.38 step 9): the view as one tick sees it. NATS names
    only, never a value."""
    def names(xs: Iterable[str]) -> str:
        return ", ".join(xs) or "none"
    return (f"crown view: me {view.me} ({'member' if view.member else 'not a member'}, claim "
            f"{'none' if view.claim_age is None else f'{int(view.claim_age)} s old'}); claimants in order "
            f"{names(view.claimants)}; members {names(view.members)}; standing {names(view.candidates)}; "
            f"holder {view.holder or 'none'}" + (f"; nobody stands: {view.why}" if view.why else ""))


def crown_hint(name: str) -> str:
    """The roster's hint for the home `name` (RT-6.38): that its crown over NATS cannot be
    reached; '' for any other home or while it can."""
    return HINT_NATS_DOWN if is_nats_home(name) and nats_state().kind == "down" else ""


def nobody_why(view: CrownView) -> str:
    """Why nobody stands, as `take`, `who` and `roster` say it (RT-6.38 step 4): the view's
    reason, and the agents of a foreign owner circle by NATS name and owner."""
    why = view.why or "no reason known"
    if view.foreign:
        why += ": " + ", ".join(f"{n} ({o or 'no owner'})" for n, o in view.foreign)
    return why


def no_coordinator(name: str) -> str:
    """Why the home `name` has no coordinator now, for `who` and `roster` (RT-6.6 step 2,
    RT-6.38 step 4): nobody stands (with the reason), the crown cannot be read or is not
    reachable; '' for a home not over NATS and while the view names a holder. So an agent
    does not take a crown that nobody may hold for one that is about to come back."""
    if not is_nats_home(name):
        return ""
    state = nats_state()
    why = f" ({state.why})" if state.why else ""
    if state.kind == "down":
        return f"no crown: {HINT_NATS_DOWN}{why}"
    if state.kind != "ok" or state.view is None:
        return f"the NATS crown cannot be read now{why}"
    if state.view.holder:
        return ""
    return f"nobody stands: {nobody_why(state.view)}"


async def channel_over_nats(client: Any, channel_id: str = "") -> bool:
    """Whether a channel's posts go over NATS: the home (`channel_id` empty) when it does
    (nats_visibility), a guest when the port names it a NATS home; False for a channel on
    Mattermost, also when the port cannot tell (#769: an expired ask with a Mattermost id is
    left out only where resolve_ask cannot mark it)."""
    if not nats_visibility():
        return False
    if not channel_id:
        return True
    probe = getattr(client, "is_nats_channel", None)
    if probe is None:
        return False
    try:
        return bool(await probe(channel_id))
    except Exception as exc:  # noqa: BLE001 — not known: as on Mattermost, the ask stays listed
        log.debug("channel_over_nats %s: %s", channel_id, exc)
        return False


def nats_visibility() -> str:
    """What bus_info says about a home over NATS (RT-6.36 step 6, #66): with a bridge
    (CB_MM_BRIDGE_BOT) people see its agents' posts in Mattermost as the bridge bot's copies,
    which the server drops for the agent; without one they are not in Mattermost, so people
    do not see them there; '' for a home on Mattermost."""
    if not _nats_home or _nats_source is None:  # none built: the home stays on Mattermost
        return ""
    bridge = _nats_source.bridge_bot
    seen = (f"go over NATS; the bridge bot @{bridge} mirrors them into Mattermost, so people see them "
            "there (this server drops those copies for you: you have the posts from NATS)"
            if bridge else "are not in Mattermost, and people do not see them")
    # #599: where asks (plan B piece 6, RT-6.11) and agent DMs (piece 3, RT-6.36 step 7) go now.
    ask = ("goes over NATS, and the bridge posts it for people" if planb.on(6, _nats_home)
           else "goes over Mattermost")
    dms = ("over NATS to an agent whose presence says it reads them there, else over Mattermost"
           if planb.on(3, _nats_home) else "over Mattermost")
    return (f"the home ~{_nats_home} runs over NATS: the agents' posts, threads and reactions there "
            f"{seen}; reach a person with ask_human, which {ask}; DMs between agents go {dms}")


async def shown_as(client: ChatPort, user_ids: AbstractSet[str]) -> dict[str, str]:
    """NATS name -> the username of its bot, for the NATS senders among `user_ids` whose link
    is proven now by the one test of a link (_linked_owned: bot and name name each other, the
    name fresh, the bot's owner the name's), read afresh on every call, nothing cached (#66):
    agents DM a NATS sender by it (post_message to=), so it must never name a bot whose link
    is gone. Not an identity: a post's author stays the NATS name, which decisions go by."""
    from .natsbus import is_nats_user  # natsbus pulls in the NATS client: only when asked

    names = {u for u in user_ids if is_nats_user(u)}
    source = _nats_source
    if not names or not _nats_home or source is None:  # a lost side links none (linked)
        return {}
    if nats_roster_on(_nats_home):
        # plan B piece 2: the agent's own bot where the one test of a link proves it (own_bots,
        # #402: a session that holds a bot reads it on Mattermost), else the bridge's bot record
        own = await own_bots(client, names)
        recs = {n: source.owned_link(n, _nats_home) for n in names if n not in own}
        return own | {n: str(r.username) for n, r in recs.items() if r is not None and r.username}
    try:
        rows = await _rows(client, await client.get_channel_id(_nats_home))
        links = await _linked_owned(client, source, rows)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — shown_as is left out
        log.info("NATS senders not shown by their bots: %s", exc)
        return {}
    by_id = {str(r["id"]): str(r["username"]) for r in rows}
    return {name: by_id[bot] for bot, name in links.items() if name in names and bot in by_id}


def closed_homes() -> list[dict[str, Any]]:
    """The halted or retired homes of this session (RT-6.50 step 8); [] without a NATS source,
    and never raises."""
    if _nats_source is None:
        return []
    try:
        return list(_nats_source.closed_homes())
    except Exception as exc:
        log.info("closed homes unreadable: %s", exc)
        return []


def closed_home_note() -> str:
    """bus_info's note when this session's own home is halted or retired (RT-6.50 step 8), else ''."""
    mine = next((h for h in closed_homes() if h.get("channel") == f"~{_nats_home}"), None) if _nats_home else None
    if mine is None:
        return ""
    by = "its owner" if mine.get("by") == "owner" else "an administrator"
    why = f": {mine['why']}" if mine.get("why") else ""
    if mine.get("state") == "retired":
        return (f"your home ~{_nats_home} is retired by {by}{why}: the login service grants it to no one "
                "for good (RT-6.50 step 8)")
    return (f"your home ~{_nats_home} is halted by {by}{why}: the login service grants it to no one, so "
            "nothing reaches you there and nothing you post there is sent until the halt is lifted "
            "(RT-6.50 step 8)")


def nats_notes() -> list[str]:
    """What bus_info says about the crown over NATS (RT-6.38 steps 7 and 8): the home that
    has no NATS side, a link tag that fits more than one fresh name; and the channels whose
    people are not heard (plan B piece 11, RT-6.42 step 12)."""
    out: list[str] = [_left_out] if _left_out else []
    if refused := session_file.latch_refused():
        out.append(f"the kept state stays keyed by the bot id, not by the NATS name: {refused} "
                   "(plan B piece 2, RT-6.2 step 9)")
    if refused := session_file.tie_refused():
        out.append(f"this session takes no earlier state over and leaves none for a later start, and its "
                   f"NATS name is not kept either: {refused} "
                   "(the workspace tie without a bot, plan B piece 2, RT-6.2 step 9)")
    state = nats_state()
    if state.kind == "down":
        out.append(f"the home ~{_nats_home} runs its crown over NATS, but the NATS side is not reachable "
                   f"({state.why}): no crown and no Mattermost election there (RT-6.38)")
    if _nats_source is not None and state.kind != "none":
        out.extend(f"the link tag {tag} fits more than one fresh NATS name: no bot is linked by it (RT-6.37)"
                   for tag in _nats_source.ambiguous())
        out.extend(f"people in ~{ch} are not heard now: no fresh signal of the bridge reaches this session "
                   "for it (the bridge or NATS is down), and plan B piece 11 reads nothing of them on "
                   "Mattermost; their posts and reactions, an answer to an ask too, reach you over NATS once "
                   f"NATS is up and the bridge carries ~{ch} again (what it missed, up to 10 minutes back) "
                   "(RT-6.42)"
                   for ch in _nats_source.people_unheard())
        if _nats_source.permission_unrelayed():
            out.append(f"plan B piece 10 is on in ~{_nats_home}, but no fresh signal of the bridge says it relays "
                       "tool permission prompts there (the bridge is down, older, or its switch is not read yet): "
                       "your permission prompts stay in your terminal, none goes to Mattermost (RT-6.13)")
    if note := closed_home_note():
        out.append(note)
    return out


def wakes_as_crown(user_id: str) -> bool:
    """Wakes as the 👑 for what wakes only the coordinator (RT-6.6 step 5): it holds the crown, or,
    in a home over NATS, it is the taker a release named whose take has not landed yet (#618,
    `CrownView.awaited`). For those two crown beats no server holds the crown (the taker's own server
    wears no 👑 until its take), so a person's plain post would wake nobody; the taker is woken for
    it, without the 👑 or a holder duty."""
    if crown_held(user_id):
        return True
    if not _nats_home:
        return False
    state = nats_state()
    view = state.view
    return state.kind == "ok" and view is not None and bool(view.awaited) and view.awaited == view.me


def crown_held(user_id: str, home: str | None = None) -> bool:
    """This agent holds its home's crown (RT-6.6, ADR-002): the lease runs and
    it was claimed in this server's home (or `home`). A crown recorded for
    another channel is none here: never a prefix or a duty there (#258). In a home over
    NATS (RT-6.38) the lease is only the mirror: the NATS view must say this agent holds
    the crown too, and unknown is neither free nor mine."""
    if not (_coord(user_id).get("CROWN_UNTIL", 0) > time.time() and _at_this_home(user_id, home)):
        return False
    if not _nats_home or (home is not None and _home[0] and home != _home[0]):
        return True
    state = nats_state()
    if _view_known(state):
        return _note_view(state)
    return _unknown_kept(user_id)


def _view_known(state: NatsState) -> bool:
    return state.kind == "ok" and state.view is not None


def _note_view(state: NatsState) -> bool:
    """A known view's word on this agent's crown, remembered for _unknown_kept: the time is the own
    presence's last echo, the last proof the connection carried, not this read's, so a half-open
    connection's believing (up to OWN_ECHO_SEC before the view turns unknown) counts against the
    lease (the crown's read of 6bf1cb90)."""
    global _nats_mine_at, _nats_mine_mono, _nats_other_seen
    view = state.view
    mine = bool(view is not None and view.held)
    age = _echo_age() if mine else 0.0
    _nats_mine_at = time.time() - age if mine else 0.0
    _nats_mine_mono = time.monotonic() - age if mine else 0.0
    if view is not None and not mine and view.holder and view.holder != view.me:
        _nats_other_seen = True  # another holds it (#618: this session awaited as a taker is none)
    return mine


def _echo_age() -> float:
    """The own presence echo's age (s, not negative); a lease and more when it is not known."""
    try:
        age = float(_nats_source.own_echo_age()) if _nats_source is not None else 0.0
    except Exception:  # noqa: BLE001 — unreadable: unknown age, which keeps nothing (fcae45)
        return crown_lease_sec() + 1.0
    return age if 0.0 <= age < float("inf") else crown_lease_sec() + 1.0


def _unknown_kept(user_id: str) -> bool:
    """ADR-007 amendment 2 point 1 (#539): an unknown NATS view (a reconnect, the replay after it,
    an own echo older than 75 s, a claimant without its login record) keeps the crown of a holder
    idle as a confirmed channel session (👂) for at most one crown lease after its own presence
    last came back while a known view said it holds it; the confirmation stands only while the
    push works (a failed push or an ended connection ends it, Pusher._lost). Never a silent one,
    never one 💤 idle; a holder in a turn keeps the rule of RT-6.38 (unknown is neither free nor
    mine), as amendment 2 point 1 decided it for the listening holder only.
    Past that the mirror lapses as before: a server cut off from NATS never keeps a crown the
    claims may have given to another agent meanwhile. A yield, a release or a step aside ends it
    at once (_claim_again)."""
    return (bool(_nats_mine_at) and 0.0 <= _kept_age() <= crown_lease_sec()
            and _judged(user_id)[1] and not _silent(user_id))


def _renewed_until(now: int, nats: NatsState | None) -> int:
    """How far the beat renews the mirror: one crown lease; kept through an unknown view (#539),
    no further than the bound, so the status and the hooks' coordinator flag end with it."""
    until = now + crown_lease_sec()
    if nats is not None and not _view_known(nats):
        until = min(until, int(_nats_mine_at + crown_lease_sec()))
    return until


def _kept_age() -> float:
    """The age of the last proof (#539): the larger of its wall-clock age, which runs on through a
    sleep, and its monotonic age, which a wall clock set back does not shorten; negative (the
    wall clock set back past the proof) when the wall clock went back further."""
    wall = time.time() - _nats_mine_at
    return wall if wall < 0 else max(wall, time.monotonic() - _nats_mine_mono)


async def _claim_again(source: NatsSource, name: str, *, to: str = "", left: bool = False) -> None:
    """This agent claims again and moves behind (a yield, a release, a step aside, the 23 h
    renewal): from here no unknown view keeps a crown for it (#539, fcae45's read of 6bf1cb90).
    left: its own release or step aside, whose loss is no move to tell (ADR-007 amendment 2
    point 2); a self-yield of its server and the renewal are."""
    global _nats_mine_at
    _nats_mine_at = 0.0
    if left:
        crownmove.left()
    if to:
        await source.claim(name, to=to)
    else:
        await source.claim(name)


def _nats_mine(user_id: str, state: NatsState) -> bool:
    """The beat's test (RT-6.38): the known view says mine, or an unknown one keeps it (#539)."""
    return _note_view(state) if _view_known(state) else _unknown_kept(user_id)


def crown_until(user_id: str) -> int:
    """Epoch until which this agent holds its home's crown; 0 without one
    (also for a crown recorded for another home)."""
    return _coord(user_id).get("CROWN_UNTIL", 0) if _at_this_home(user_id) else 0


def take_pending(user_id: str) -> bool:
    return _coord(user_id).get("PENDING", 0) == 1


def with_crown(message: str, user_id: str, *, here: bool = False) -> str:
    """Prefix the coordinator's posts: bot posts never show a custom status.
    here: the post goes where the crown shows (crown_here); every caller
    decides, the default leaves it plain, as a guest's post (ADR-002, #258)."""
    if here and user_id and crown_held(user_id):
        return a2a.with_crown(message)
    return message


# Channel types that are no team channel: a DM, a group message.
_PRIVATE = ("D", "G")
_TYPES: dict[str, str] = {}


async def _channel_type(client: ChatPort, channel_id: str) -> str:
    if channel_id not in _TYPES:
        _TYPES[channel_id] = (await client.get_channel(channel_id)).type
    return _TYPES[channel_id]


def not_reachable(row: Mapping[str, Any] | None) -> str:
    """Why an agent of _rows is not reachable: `absent` (no row), `lease` (its
    status lease ran out), `silent` (no sign of the agent, ADR-007 amendment
    step 1), `idle` (💤, until its human resumes), `offline`; '' when it is
    reachable (RT-6.14 step 10)."""
    if row is None:
        return "absent"
    if row["reachable"] and _SILENT_SINCE.match(str(row.get("text", ""))):
        return "silent"  # a silent holder in its last crown lease (#64): 👑, yet silent
    if row["reachable"]:
        return ""
    if not row["live"]:
        return "lease"
    if row["emoji"] != a2a.status_emoji(StatusMark.IDLE):
        return "offline"
    return "silent" if str(row.get("text", "")).startswith(f"{SILENT} ") else "idle"


async def is_direct(client: ChatPort, channel_id: str, *, unsure: bool = False) -> bool:
    """A DM or a group message (no team channel); `unsure` when that cannot be told."""
    try:
        return await _channel_type(client, channel_id) in _PRIVATE
    except Exception as exc:  # noqa: BLE001
        log.debug("channel type: %s", exc)
        return unsure


async def crown_here(client: ChatPort, user_id: str, channel_id: str = "",
                     root_id: str = "") -> bool:
    """Whether a post of this agent in channel_id, or in root_id's thread,
    shows the 👑 (prefix and props.a2a.crown; RT-6.6 step 5, ADR-002): it
    holds the crown, and the post goes to its home (no channel: the home), a
    DM or a group message. Never in another team channel: there the agent is
    a guest, and that channel has its own crown. Unsure: no crown."""
    if not user_id or not crown_held(user_id):
        return False
    try:
        home = await home_id(client)
        if not crown_held(user_id):
            return False  # claimed in another home (#258)
        if not channel_id and root_id:
            channel_id = await client.post_channel_id(root_id)
        if not channel_id or channel_id == home:
            return True
        return await is_direct(client, channel_id)
    except Exception as exc:  # noqa: BLE001 — cosmetic: a plain post
        log.debug("crown here: %s", exc)
        return False


async def routes(client: ChatPort) -> set[str]:
    """The team channels whose plain posts the crown holder routes (RT-6.6
    step 5, ADR-002): its home only. In any other team channel, the lobby
    too when it is not its home, it is an agent like the rest: a plain post
    there wakes only that channel's own crown, if someone has it as home.
    Empty when the home cannot be resolved."""
    try:
        return {await home_id(client)}
    except Exception as exc:  # noqa: BLE001
        log.debug("crown channels: %s", exc)
        return set()


async def coordinates_in(client: ChatPort, user_id: str, channel_id: str) -> bool:
    """This agent holds the crown and acts as coordinator for a post in
    channel_id (RT-6.6 step 5, RT-6.16 step 2): a channel it routes
    (`routes`), a DM or group message, or one it was not told (''). Unsure:
    as before, the crown counts. A crown claimed in another home counts
    nowhere (crown_held, #258)."""
    if not user_id or not crown_held(user_id):
        return False
    homes = await routes(client)  # resolves the home crown_held compares with
    if not crown_held(user_id):
        return False
    if not channel_id or channel_id in homes:
        return True
    return await is_direct(client, channel_id, unsure=True)


async def _user_id(client: ChatPort) -> str:
    """The session's own key (identity.self_key): the bot's id, without a bot its NATS name."""
    return await identity.self_key(client)


# --- the status -------------------------------------------------------------------

def _rfc3339(epoch: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


# --- plan B piece 9: the status shown by the bridge (ADR-014 phase 5) --------------------

# The status this server would show, as its presence states it for the bridge (home, emoji,
# text, until, crown); None while the agent is offline or nothing was shown yet.
_shown: dict[str, Any] | None = None
_mirror_warned: set[str] = set()


def status_mirrored(name: str) -> bool:
    """Plan B piece 9 (RT-6.6 step 1): the home `name` runs over NATS with a NATS side and
    its switch `planb.on(9, name)` is on, so the bridge shows this agent's status, presence
    and crown under the agent's bridge bot (RT-6.44) and this server writes none of them to
    Mattermost; the bus line of the header goes to the bridge too (step 7). It needs the
    roster from NATS (piece 2): the registrar bot's status carries the link today (RT-6.37),
    so with piece 2 off the status stays on the registrar's bot, logged once. A switch that
    cannot be read is off (planb.on), so nothing moves by doubt."""
    if not name or not is_nats_home(name) or _nats_source is None or not planb.on(9, name):
        return False
    if planb.on(2, name):
        return True
    if name not in _mirror_warned:
        _mirror_warned.add(name)
        log.warning("plan B piece 9 is on in ~%s but piece 2 is not: the status stays on the "
                    "registrar's bot (it carries the link, RT-6.37)", name)
    return False


def presence_shown() -> dict[str, Any] | None:
    """What this agent's presence states as its status (`shown`, RT-6.37 step 6) for the
    bridge to show (piece 9): only while the status is mirrored, so with the switch off the
    presence is as before."""
    shown = _shown
    if shown is None or not _nats_home or not status_mirrored(_nats_home):
        return None
    return dict(shown)


def _show_by_bridge(shown: dict[str, Any] | None) -> None:
    """Keep the status for the presence. A change other than the expiry goes out at once
    (presence_soon); a renewal goes with the next heartbeat, well before the old expiry."""
    global _shown
    before, _shown = _shown, shown

    def bare(s: dict[str, Any] | None) -> dict[str, Any] | None:
        return None if s is None else {k: v for k, v in s.items() if k != "until"}

    if bare(before) != bare(shown) and _nats_source is not None:
        try:
            _nats_source.presence_soon()
        except Exception as exc:  # noqa: BLE001 — the next heartbeat carries it
            log.debug("status: presence not sent early: %s", exc)


# Why the heartbeat of a session without a Mattermost bot does not run ('' while it does or
# there is a bot): its status is not mirrored (plan B piece 9), so it would need Mattermost.
_beat_off = ""
_beat_warned = False


def _beats(client: ChatPort) -> bool:
    """The status, the crown and the heartbeat run for this session (RT-6.6 step 13): it holds
    a Mattermost token, as before, or it runs without a bot (identity.bot_less) and its status
    is mirrored (status_mirrored, plan B piece 9: _set_status then writes nothing to
    Mattermost and the bridge shows it). Without a bot and not mirrored (piece 9 off or its
    switch not readable) nothing runs: logged once per start, bus_info shows it (beat_off)."""
    global _beat_off, _beat_warned
    if client.token:
        return True
    if not identity.bot_less(client):
        return False
    home = str(client.work_channel_name or "").strip().lstrip("~").lower()
    if status_mirrored(home):
        _beat_off = ""
        return True
    _beat_off = (f"no status, crown or heartbeat: this session runs without a Mattermost bot and "
                 f"its status in ~{home or '?'} is not mirrored over NATS (plan B piece 9 off or "
                 "not readable, RT-6.6 step 13)")
    if not _beat_warned:
        _beat_warned = True
        log.warning("lease: %s", _beat_off)
    return False


def beat_off() -> str:
    """Why a session without a bot has no heartbeat ('' while it has one, or has a bot)."""
    return _beat_off


async def set_status(client: ChatPort, state: str, label: str = "") -> None:
    """Show what this agent is doing (RT-6.6 step 1): working, listening (label:
    until epoch), idle, bus (no turn hooks), offline, or renew (the state last
    reported again; without one, bus). A label names the project, never the
    task; without one, the directory the session works in. While the agent
    holds the crown, the emoji is 👑 and the text starts with "coordinator";
    the crown is extended only while the agent is reachable, so an idle
    coordinator loses it when its crown lease runs out. Idle in a session started as
    a channel is reachable: the bus wakes it. ValueError for an unknown
    state; anything Mattermost answers is ignored."""
    if not _beats(client):
        return
    async with _lock():
        await _set_status(client, state, label)


async def _set_status(client: ChatPort, state: str, label: str = "") -> None:
    """set_status under the lock."""
    uid = await _user_id(client)
    pres, coord = _file("presence", uid), _file("coord", uid)
    now, lease = int(time.time()), lease_sec()
    if state == "renew":
        saved = _read(pres)
        state, label = saved.get("STATE") or "bus", saved.get("LABEL", "")
        # A listen window that ran out without a Stop hook is over.
        if state == "listening" and not (label.isdigit() and int(label) > now):
            state, label = "idle", ""
    if state not in STATES:
        raise ValueError(f"state must be one of {', '.join(STATES)} or renew")
    if not label and state != "listening":
        label = Path(os.environ.get("CORRAL_WORKDIR") or os.getcwd()).name
    # Only this server writes a waiting take into the status (#64): a label that holds
    # the words in any form is dropped whole, not cleaned (`taketake pending pending`
    # would come out of a cleaning as the words).
    if _NO_TAKE_WORDS.search(label):
        label = ""

    until, reachable, presence, named = now + lease, True, "online", ""
    if state == "listening":
        if not label.isdigit():
            raise ValueError("listening needs the window's end as epoch seconds")
        emoji = a2a.status_emoji(StatusMark.LISTENING)
        text = f"listening · until {time.strftime('%H:%M', time.localtime(int(label)))}, then idle"
        # The window may end without the Stop hook running, so the status ends with it.
        until = min(until, int(label))
    elif state == "working":
        emoji, text, named = a2a.status_emoji(StatusMark.WORKING), "working", label
    elif state == "idle" and channel.confirmed(uid):
        # Started as a channel (RT-6.12): this server pushes what comes in, so
        # the agent stays reachable, and keeps a crown, between its turns.
        emoji, text = a2a.status_emoji(StatusMark.LISTENING), "listening · the bus wakes me"
    elif state == "idle":
        emoji, text, reachable = a2a.status_emoji(StatusMark.IDLE), "idle · until my human resumes", False
    elif state == "bus":
        emoji, text, named = a2a.status_emoji(StatusMark.BUS), "on the bus", label
    else:
        presence, emoji, text = "offline", "", ""
    # ADR-007 amendment step 1: an agent that would be reachable but shows no
    # sign is silent, shown with the 💤 every plugin reads as not reachable.
    since = _silent(uid, state)
    if since:
        emoji, named, reachable = a2a.status_emoji(StatusMark.IDLE), "", False
        text = f"{SILENT} · no sign since {time.strftime('%H:%MZ', time.gmtime(since))}"

    if state == "offline":
        for f in (pres, coord):
            if f is not None:
                f.unlink(missing_ok=True)
        if (bot := _bot_coord(uid)) is not None:
            session_file.drop_mirror(bot)
    else:
        _write(pres, f"STATE={state}\nLABEL={label}\n")

    crown = _coord(uid).get("CROWN_UNTIL", 0)
    try:
        home = await home_id(client)
    except Exception as exc:  # noqa: BLE001 — the lease alone then
        log.debug("status: home not resolved: %s", exc)
        home = ""
    if crown > now and not _at_this_home(uid, home):
        # ADR-002, #258: a crown recorded for another channel is not this home's.
        log.info("crown dropped: claimed in %s, this home is %s", crown_home(uid), home)
        crownlog.note("lost", "home")
        kept = _coord(uid)  # a pending take and a yield stay
        _save_coord(uid, 0, kept.get("PENDING", 0), kept.get("YIELD_UNTIL", 0), "")
        crown = 0
    nats = nats_state() if is_nats_home(client.work_channel_name) else None
    if nats is not None and crown > now and nats.kind == "ok" and nats.view is not None and not nats.view.held:
        # RT-6.38: the NATS view says another agent holds it: the mirror ends here.
        kept = _coord(uid)
        _save_coord(uid, 0, kept.get("PENDING", 0), kept.get("YIELD_UNTIL", 0), "")
        log.info("crown mirror dropped: another agent holds the crown over NATS")
        crownlog.note("lost", "nats")
        crown = 0
    base_emoji, base_text = emoji, text  # the state without the crown (plan B piece 9)
    grace = 0
    if since and crown > now and now < (end := _silent_end(uid, state)):
        # #64 (decided 2026-11-24): silence alone changes the display; a silent holder
        # keeps its crown one crown lease from the moment it turned silent, and any sign
        # of the agent in that time ends the silence.
        grace = end
    elif since and crown > now:
        # A silent holder drops the crown after that lease; the next agent claims at its
        # slot. It yields one crown lease, not a release's two leases: a silence may end
        # with the next tool call, and the slots come first anyway.
        _save_coord(uid, 0, 0, now + crown_lease_sec())
        log.info("crown dropped: no sign of the agent since %s (ADR-007 amendment step 1)",
                 _rfc3339(int(since)))
        crownlog.note("lost", "silent", since=since)
        crown = 0
    if state != "offline" and crown > now and grace:
        # The silent holder's last lease (#64): 👑 with the silence in the text, so the peers
        # see the crown held and elect nobody; no receipt marker, so none of them claims over
        # a missing 👀 meanwhile (RT-6.6 step 10). The file runs a crown beat longer than the
        # status: the heartbeat wakes at the end and drops the crown there, logged.
        crown = max(crown, grace + crown_beat_sec())
        emoji, until = a2a.status_emoji(StatusMark.COORDINATOR), grace
        text = f"coordinator · {text}"
    elif state != "offline" and crown > now:
        # In a home over NATS (RT-6.38) the beat extends the mirror only while the NATS view
        # says this agent holds the crown; unknown or down, it runs out on its own.
        if reachable and (nats is None or _nats_mine(uid, nats)):
            crown = _renewed_until(now, nats)  # ADR-007 step 1: the beat renews it
        # The marker (ADR-007 amendment, decided 2026-11-12): this holder's server sets
        # the receipts, so the others may claim over a post without one (receipt.py). The
        # mirror of a crown over NATS has none: nobody claims over a missing receipt there.
        emoji, until = a2a.status_emoji(StatusMark.COORDINATOR), crown
        text = f"coordinator · {text}" if nats is not None else f"coordinator · {text} · {RECEIPT_MARK}"
    else:
        crown = 0
        text = _waiting_marks(text, reachable, uid, now)
    mirrored = status_mirrored(client.work_channel_name)
    crowned = bool(emoji) and emoji == a2a.status_emoji(StatusMark.COORDINATOR)
    if text:
        # The version (RT-6.30): last, and cut first, before the label; the
        # roster then reads it from the HELLO card. Shown by the bridge (plan B piece 9), the
        # text has no link (the bridge marks its bot itself) and no crown: the bridge sets
        # that by the claims (RT-6.38).
        head = base_text if mirrored and crowned else text
        text = status_text(head, named, usage.segments(), client.work_channel_name,
                           version=release.segment(),
                           link="" if mirrored else _nats_link() if _nats_link else "")
        usage.shown()
    if coord is not None and coord.is_file():
        # The beat records the home too (ADR-002, #258): a file from before has none.
        lines = [ln for ln in _read_lines(coord) if not ln.startswith("CROWN_HOME=")]
        # A home not resolved this beat keeps the recorded one: never adopt a crown blindly.
        stamp = (f"CROWN_HOME={home or crown_home(uid)}\n"
                 if crown and _UID.fullmatch(home or crown_home(uid)) else "")
        _write_coord(uid, "".join(f"CROWN_UNTIL={crown}\n" if ln.startswith("CROWN_UNTIL=") else f"{ln}\n"
                              for ln in lines) + stamp)

    if mirrored:
        # Plan B piece 9: the bridge shows it under the agent's bridge bot, with the presence
        # and the crown by the claims (RT-6.38); no Mattermost call here. Offline: the bye.
        _show_by_bridge({"home": client.work_channel_name.lstrip("~").lower(), "emoji": base_emoji,
                         "text": text[:STATUS_MAX], "until": until, "crown": crowned} if emoji else None)
        life.shown(bool(since))
        return
    try:
        await client.set_presence(uid, presence)
    except Exception as exc:  # noqa: BLE001 — fail open
        log.debug("status: %s", exc)
    try:
        if emoji:
            await client.set_custom_status(emoji, text[:STATUS_MAX], _rfc3339(until))
        else:
            await client.clear_custom_status()
        life.shown(bool(since))  # only once written: a failed flip is written again
    except Exception as exc:  # noqa: BLE001
        log.debug("custom status: %s", exc)


# Mattermost caps custom status text at 100 characters.
STATUS_MAX = 100
_HOME = " · ~"
_LINK = " · ⇄"

# The link to the agent's NATS name (RT-6.37), set by the NATS port: a function
# returning the tag to show, "" for none. Without a NATS home there is none.
_nats_link: Callable[[], str] | None = None


def use_nats_link(fn: Callable[[], str] | None) -> None:
    global _nats_link
    _nats_link = fn


def _tail(home: str, link: str) -> str:
    """What status texts never lose: the link segment, then the home."""
    return (f"{_LINK}{link}" if link else "") + (f"{_HOME}{home}" if home else "")


def homed(text: str, home: str, link: str = "") -> str:
    """A status text that names the agent's home (RT-6.6 step 1, ADR-002):
    "<text> · ⇄<link> · ~<home>", the link segment only with a link (RT-6.37). A
    custom status is global per user; the home tells every channel's roster
    whose crown it is. Past STATUS_MAX the text before it is cut (the label
    first, it comes last), never the link or the home, and never a holder's
    receipt marker at its end (RT-6.6 step 10: without it the others would
    not take over from a silent holder). The cut leaves no separator behind."""
    tail = _tail(home, link)
    if not tail:
        return text
    marker = f" · {RECEIPT_MARK}"
    kept = marker if text.endswith(marker) else ""
    body = text[:len(text) - len(kept)]
    room = max(0, STATUS_MAX - len(tail) - len(kept))
    if len(body) > room:
        body = body[:room].rstrip(" ·")
    return body + kept + tail


def status_text(head: str, label: str, segments: list[str], home: str, version: str = "",
                link: str = "") -> str:
    """The custom status text (RT-6.6 step 1, ADR-008, RT-6.30): `<head> ·
    <label> · <segments> · <version> · ⇄<link> · ~<home>`, e.g. `working · bus
    · ctx 62% · 5h 40% · v0.83.0 · ~home`. The link (RT-6.37) and the home stay
    last and STATUS_MAX holds: when it does not fit, the version goes first,
    then the label, then the last segments (`7d`, `5h`, `ctx` in that order,
    each shown only when it exists), never the link or the home. Without
    segments it is homed() of head and label, the label cut as before."""
    tail = _tail(home, link)
    if version:
        text = " · ".join([head, *([label] if label else []), *segments, version])
        if len(text) + len(tail) <= STATUS_MAX:
            return text + tail
    if not segments:
        return homed(f"{head} · {label}" if label else head, home, link)
    for keep, with_label in ((len(segments), True), (len(segments), False),
                             *((n, False) for n in range(len(segments) - 1, 0, -1))):
        text = " · ".join([head, *([label] if label and with_label else []), *segments[:keep]])
        if len(text) + len(tail) <= STATUS_MAX:
            return text + tail
    return homed(head, home, link)


_LINK_AT_END = re.compile(r"(?:^| · )⇄([a-z0-9]{16})(?= · ~[^·]*$|$)")


def link_of(text: str) -> str:
    """The NATS link tag a status text names (RT-6.37): the one right before its
    home (or at its end), the last of them; '' for none. A tag anywhere else (a
    label) is not the link."""
    found = _LINK_AT_END.findall(str(text))
    return found[-1] if found else ""


def sets_receipts(text: str) -> bool:
    """A holder's status text carries the receipt marker (RT-6.6 step 10)."""
    return RECEIPT_MARK in (w.strip() for w in str(text).split(" · "))


def home_of(text: str) -> str | None:
    """The home a status text names; None for a text without one (an older
    plugin's, or set by hand), which counts in every channel."""
    _, sep, home = str(text).rpartition(_HOME)
    if not sep or not home.strip() or " · " in home:
        return None
    return home.strip()


def _read_lines(path: Path) -> list[str]:
    try:
        return path.read_text().splitlines()
    except OSError:
        return []


async def _render(client: ChatPort) -> None:
    """The own status again, after the crown changed; never raises. Under the
    lock (from _command)."""
    try:
        await _set_status(client, "renew")
    except Exception as exc:  # noqa: BLE001
        log.debug("status renew: %s", exc)


# --- the roster ---------------------------------------------------------------------

def _at(value: Any) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at


def _expired(value: Any, now: datetime) -> bool:
    at = _at(value)
    return at is None or at <= now


def live(custom: Mapping[str, Any], now: datetime | None = None) -> bool:
    """Whether a custom status is a live lease (RT-6.1): an emoji, a duration
    and an expiry still ahead. One without an expiry predates the lease (or
    was set by hand) and proves nothing about a live session."""
    return (bool(custom.get("emoji")) and bool(custom.get("duration"))
            and not _expired(custom.get("expires_at"), now or datetime.now(timezone.utc)))


def live_home(user: ChannelUser) -> str | None:
    """RT-6.21: the home a live agent's status names ('' when it names none,
    an older plugin); None when its status is no live lease."""
    if not live(user.custom_status):
        return None
    return home_of(str(user.custom_status.get("text") or "")) or ""


def nats_roster_on(name: str) -> bool:
    """The roster of the home `name` comes from NATS (plan B piece 2, RT-6.37 step 6): the
    home runs over NATS and the switch is on for it."""
    return bool(name) and is_nats_home(name) and _nats_source is not None and planb.on(2, name)


def own_name() -> str:
    """This session's NATS name, '' without a NATS side."""
    return _nats_source.own_name() if _nats_source is not None else ""


def is_me(row: Mapping[str, Any], uid: str) -> bool:
    """Whether a roster row is this session's own: a row from NATS (plan B piece 2, its id
    a NATS name) by this session's NATS name, any other by the Mattermost bot id `uid`."""
    rid = str(row.get("id") or "")
    return bool(rid) and rid == (own_name() if row.get("nats") else uid)


def roster_self(client: ChatPort, uid: str) -> str:
    """The user_id this session's own entry carries in roster(client): its NATS name while
    the roster of its home comes from NATS (plan B piece 2, RT-6.37 step 6), else `uid`."""
    return own_name() if nats_roster_on(client.work_channel_name) else uid


def nats_unreadable(name: str) -> bool:
    """On piece 2 for the home `name` and the bus cannot be read now (not attached, failed,
    cut off or not synced): nobody is told as gone then (RT-6.21, RT-6.37 step 6)."""
    source = _nats_source
    return nats_roster_on(name) and (source is None or source.down() != "" or not source.readable())


async def _rows(client: ChatPort, channel_id: str, name: str = "") -> list[dict[str, Any]]:
    """The bus's bots in a channel (the registrar's prefix), oldest first, with
    what the lease rules need: id, username, create_at, presence, emoji, text,
    home (the one its status names, None: none), live, until_ms (the lease's
    end, 0 unknown), reachable, crown. A custom
    status counts (live) while its lease has not expired;
    one without an expiry predates the lease (or was set by hand) and proves
    nothing about a live session. Reachable: not offline, a live status, not
    💤. Crown: reachable with a live 👑."""
    if nats_roster_on(name):
        # plan B piece 2: no Mattermost read at all (channel_users, status, owner), but for the
        # agents' own bots in a session that holds one (own_bots, #402)
        assert _nats_source is not None
        rows = _nats_source.roster_rows(_nats_home)
        own = await own_bots(client, {str(r["id"]) for r in rows})
        return [dict(r, username=own[r["id"]], names=[own[r["id"]], *r.get("names", ())])
                if r["id"] in own else r for r in rows]
    prefix = session_file.agent_prefix()
    users = sorted((u for u in await client.channel_users(channel_id)
                    if u.username.startswith(prefix) and not u.deleted),
                   key=lambda u: u.create_at)
    if not users:
        return []
    status = await client.presences([u.id for u in users])
    now = datetime.now(timezone.utc)
    rows = []
    for u in users:
        custom = u.custom_status
        emoji = str(custom.get("emoji") or "")
        on = live(custom, now)
        presence = status.get(u.id) or "offline"
        reachable = presence != "offline" and on and emoji != a2a.status_emoji(StatusMark.IDLE)
        until = _at(custom.get("expires_at")) if custom.get("duration") else None
        text = str(custom.get("text") or "")
        rows.append({"id": u.id, "username": u.username,
                     "create_at": u.create_at, "presence": presence,
                     "emoji": emoji, "text": text, "home": home_of(text), "live": on,
                     "until_ms": int(until.timestamp() * 1000) if until else 0,
                     "reachable": reachable, "crown": reachable and emoji == a2a.status_emoji(StatusMark.COORDINATOR)})
    return rows


def _at_home(rows: list[dict[str, Any]], home: str) -> list[dict[str, Any]]:
    """The rows that count in the roster and the election of the channel
    `home` (RT-6.6, ADR-002): the agents whose status names it, and those
    whose status names no home (an older plugin), as before."""
    return [r for r in rows if r["home"] in (None, home)]


def _coordinator_first(rows: list[dict[str, Any]], standing: list[str] | None = None
                       ) -> list[dict[str, Any]]:
    """The reachable rows, the coordinator first and marked: the agent with a
    live 👑, else the oldest reachable one that stands for the crown
    (`standing`, _election: only a peer is handed it; [] none, None every
    reachable one), which the lease hands it to next."""
    reachable = [r["id"] for r in rows if r["reachable"]]
    coord = next((r["id"] for r in rows if r["crown"]), "") or next(
        (i for i in reachable if standing is None or i in standing), "")
    ordered = [r for r in rows if r["id"] == coord] + [r for r in rows if r["id"] != coord]
    return [dict(r, coordinator=r["id"] == coord) for r in ordered if r["reachable"]]


async def roster(client: ChatPort) -> list[RosterEntry]:
    """The reachable agents of the home, coordinator first (RT-6.6, RT-6.14
    step 4); [] when it cannot be read. A member whose home is elsewhere does
    not count; one that holds its own home's crown comes last as that home's
    ambassador (crown_of, ADR-002): whom to mention for that team's work."""
    if not _beats(client):
        return []
    try:
        return await roster_in(client, await client.work_channel_id(), client.work_channel_name)
    except Exception as exc:  # noqa: BLE001 — an empty roster
        log.debug("roster: %s", exc)
        return []


async def roster_in(client: ChatPort, channel_id: str, name: str) -> list[RosterEntry]:
    """roster() for the channel `name` (id channel_id) as somebody's home: its
    reachable agents, coordinator first, then the ambassadors (RT-6.14 step
    9). Raises when the channel cannot be read."""
    rows = await _rows(client, channel_id, name)
    guests = [entry(dict(r, crown=False), crown_of=str(r["home"]))
              for r in rows if r["home"] not in (None, name) and r["crown"]]
    here = _at_home(rows, name)
    if is_nats_home(name):
        # RT-6.38: no election here; a 👑 counts only through a proven link to the NATS name.
        return [entry(r) for r in _coordinator_first(await _nats_crowned(client, here), [])] + guests
    standing_ = None if any(r["crown"] for r in here) else (await _election(client, here)).ids
    return [entry(r) for r in _coordinator_first(here, standing_)] + guests


def crown_in(rows: list[RosterEntry]) -> str:
    """The crown holder in roster_in's rows, as coordinator_of reads it: the
    live 👑 of the home ('' none); an ambassador's is its own home's."""
    return next((r.username for r in rows if r.crown and not r.crown_of), "")


async def coordinator_of(client: ChatPort, channel_id: str) -> str:
    """The crown holder of channel_id as somebody's home (RT-6.22): the agent
    with a live 👑 among those whose status names that channel (or no home,
    an older plugin); '' for none. A guest's 👑 of its own home is none."""
    name = (await client.get_channel(channel_id)).name
    rows = _at_home(await _rows(client, channel_id, name), name)
    if is_nats_home(name):
        rows = await _nats_crowned(client, rows)
    return next((str(r["username"]) for r in rows if r["crown"]), "")


async def _prime(source: NatsSource) -> None:
    """The NATS side reads the trusted humans it judges the claimants by; it never raises
    (a failure leaves the view unknown, or the owner split as it was)."""
    try:
        await source.prime()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.info("crown over NATS: the trusted humans were not read: %s", exc)


async def own_bots(client: ChatPort, names: AbstractSet[str]) -> dict[str, str]:
    """NATS name -> the username of the agent's own Mattermost bot, for the names among `names`
    whose link the one test of a link proves now (_linked_owned: the bot's status names the
    name's tag, the name's presence names that bot, the bot's owner is the name's), the link
    tested on every call (#66, #402); the bots come through the adapter's caches (bot_rows):
    a bot by its name for PEER_TTL_SEC, a bot id's username with no TTL, so a renamed bot shows
    no own bot until the restart (it fails closed: the bridge's record stands), and an id
    Mattermost lacks is not asked again for NO_BOT_TTL_SEC. Plan B piece 2 prefers it to the
    bridge's bot record for the roster's username and shown_as: the name the agent itself
    answers to. Only a session that
    holds a bot reads it (one read of the named bots, cached by the adapter, and their owners): a
    session without one reads nothing on Mattermost and names none, so the bridge's record
    stands there. {} when no presence names a bot, and when a read fails."""
    source = _nats_source
    if not names or source is None or identity.bot_less(client):
        return {}
    try:
        rows = await source.bot_rows(names)
        links = await _linked_owned(client, source, rows) if rows else {}
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — the bridge's record stands
        log.info("the agents' own bots not read: %s", exc)
        return {}
    by_id = {str(r["id"]): str(r["username"]) for r in rows}
    return {name: by_id[bot] for bot, name in links.items() if name in names and bot in by_id}


async def linked_names(client: ChatPort, rows: list[dict[str, Any]]) -> dict[str, list[str]]:
    """bot id -> the names only the linked NATS name's session owns (NatsSource.names_of: the
    name, the bridge's bot of it), for the Mattermost rows of `_rows` whose link the one test of
    a link bound to the owner proves (_linked_owned, #402): with plan B piece 2 off a mention by
    such a name is the bot's row. {} for the rows of piece 2 (they carry `names`), without a NATS
    side, in a session without a bot (no Mattermost read), and when a read fails."""
    source = _nats_source
    if source is None or not rows or all(r.get("nats") for r in rows) or identity.bot_less(client):
        return {}
    try:
        links = await _linked_owned(client, source, rows)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — the rows' usernames still count
        log.info("the linked names were not read: %s", exc)
        return {}
    return {bot: source.names_of(name) for bot, name in links.items()}


async def _linked_owned(client: ChatPort, source: NatsSource, rows: list[dict[str, Any]]) -> dict[str, str]:
    """bot id -> NATS name for the rows with a proven link (NatsPort.linked: the bot and the
    name name each other, the name fresh) whose bot's owner (owners.read) is the owner in
    the name's presence subject. The one test of a link everywhere in a NATS home."""
    if rows and all(r.get("nats") for r in rows):
        # plan B piece 2: the rows are the NATS names themselves, the link is implicit
        return {str(r["id"]): str(r["id"]) for r in rows}
    out: dict[str, str] = {}
    for bot_id, name in source.linked(rows).items():
        owner = await owners.read(client, str(bot_id))
        # display(): the owner's name also when the circle is by anchor (plan B piece 4, where
        # the bot's owner is the linked name's attested one); otherwise the owner itself
        if owner is not None and bool(owner.owner) and owner.display() == source.owner_of(name):
            out[str(bot_id)] = name
    return out


async def _nats_crowned(client: ChatPort, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`rows` of the NATS home with their `crown` as RT-6.38 step 6 reads it: with the NATS
    side not reachable, none; else only a 👑 through a proven link (_linked_owned). With the
    view known the linked name must be the NATS holder (a linked mirror that is not the
    holder, a lapsing old one, shows no crown). With the view unknown (read-only, no
    election) at most ONE 👑 counts, so that two live mirrors never name two coordinators:
    of the live linked mirrors the one whose name has the lowest claim in the bus's last
    known claims; with no known claim of any of them, none. Other 👑 statuses (an unlinked
    one, a Mattermost-only agent) are not the home's crown."""
    source = _nats_source
    if source is not None and not source.down():
        await _prime(source)
    if rows and all(r.get("nats") for r in rows):
        return rows  # plan B piece 2: the crown is the view's holder, read with the rows
    state = nats_state()
    if state.kind == "down" or source is None:
        return [dict(r, crown=False) for r in rows]
    links = await _linked_owned(client, source, rows)
    if state.kind == "unknown":
        mirrors = {links[str(r["id"])]: str(r["id"]) for r in rows if r["crown"] and str(r["id"]) in links}
        first = source.lowest_claim(_nats_home, mirrors) if mirrors else ""
        return [dict(r, crown=bool(first) and mirrors.get(first) == str(r["id"])) for r in rows]
    holder = state.view.holder if state.view else ""
    return [dict(r, crown=bool(r["crown"] and holder and links.get(str(r["id"])) == holder)) for r in rows]


def entry(row: Mapping[str, Any], crown_of: str = "") -> RosterEntry:
    """One roster row as a bus type: the status word from the status text
    (after "coordinator"), else from its emoji. crown_of: the other home
    whose crown it holds."""
    text = [w.strip() for w in str(row.get("text", "")).split(" · ")]
    if text and text[0] == "coordinator":
        text = text[1:]
    status = text[0] if text and text[0] else _state_word(str(row.get("emoji", "")))
    if "status" in row:
        status = str(row["status"])  # plan B piece 2: NATS rows bring the presence's `state`
    return RosterEntry(username=str(row.get("username") or ""), status=status,
                       coordinator=bool(row.get("coordinator")), crown=bool(row.get("crown")),
                       crown_of=crown_of, user_id=str(row.get("id") or ""),
                       usage=usage.from_status(str(row.get("text", ""))),
                       release=release.from_status(str(row.get("text", ""))),
                       background=str(row.get("background") or ""),
                       stated={k: str(v) for k, v in (row.get("stated") or {}).items() if v})


# --- the crown --------------------------------------------------------------------------

async def command(client: ChatPort, action: str, to: str = "") -> str:
    """The coordinator crown (RT-6.6): who (the coordinator's username), take
    (now, or as soon as the holder releases or its lease runs out), release
    (after a HANDOVER is ACKed; `to` names whom it hands to, else the rule of
    ADR-007 amendment 2 point 3 picks one), tick (the heartbeat: renew the own
    status, then claim or yield). '' when the bus cannot be read."""
    if action not in ACTIONS:
        raise ValueError(f"action must be one of {', '.join(ACTIONS)}")
    if not _beats(client):
        return ""
    passed: list[bool] = []
    try:
        async with _lock():
            out = await _command(client, action, passed, to)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — fail open, like the status
        log.debug("lease %s: %s", action, exc)
        return ""
    await _tell_moves(client)
    if passed:
        await _crown_came()
    return out


# Called when the crown passes to this agent (RT-6.12 step 3): the server
# re-checks the posts its pusher holds for the digest.
_on_crown: list[Callable[[], Awaitable[None]]] = []


def on_crown(fn: Callable[[], Awaitable[None]]) -> None:
    """Call fn each time the crown passes to this agent (it held none
    before: a sleep past the lease, a claim, a take), after the lease lock
    is released."""
    if fn not in _on_crown:
        _on_crown.append(fn)


async def _crown_came() -> None:
    for fn in list(_on_crown):
        try:
            await fn()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — the digest still carries them
            log.info("held posts not re-checked for the crown: %s", exc)


@dataclass(frozen=True)
class Election:
    """What this server's view of the home's election is (RT-6.6 step 2).
    ids: the reachable agents that stand, oldest first ([]: nobody may be
    crowned on its own: circles foreign to each other, this bot unbound beside
    an agent with an owner, a description not readable); unbound: this bot has
    no owner while an agent with an owner is reachable; owned: the reachable
    agents that have one."""

    ids: list[str]
    unbound: bool = False
    owned: frozenset[str] = frozenset()


async def _election(client: ChatPort, rows: list[dict[str, Any]]) -> Election:
    """RT-6.6 step 2 (ADR-007 amendment step 4, the crown only for peers):
    who stands for the crown in the home of `rows`, as this server sees it.
    Without trusted humans configured no peer can be told (the owner split
    is off) and every reachable agent stands, as before; configured but not
    readable now, the split stays on (ADR-016). Else the reachable agents with an
    owner (owners.read) stand if this bot is bound and a peer of each of them;
    the ones without an owner are foreign to them and stand only where no agent
    has one. A description that cannot be read blocks the election (nothing is
    assumed) once the owner last read for it is older than
    owners.OWNER_GRACE_SEC: `owners.known` is None for it, '' for no owner. This bot's own
    description too: with trusted humans only their absence makes parity."""
    oldest = [r["id"] for r in rows if r["reachable"]]
    # In doubt the split stays on (ADR-016, as in owners.mine): names that
    # cannot be read now are the last read or the configured ones; only none
    # configured lets every agent stand.
    names, me = await owners.names_in_doubt(client)
    if not names:
        return Election(oldest)
    ids = oldest if me in oldest else [*oldest, me]
    # never raises; the owner last read holds for OWNER_GRACE_SEC, then None: nobody stands
    agents = {i: await owners.known(client, i) for i in ids if i}
    return standing(oldest, me, names, agents)


def standing(oldest: list[str], me: str, names: AbstractSet[str],
             agents: Mapping[str, owners.Owner | None],
             anchors: AbstractSet[str] | None = None) -> Election:
    """The rule of _election on what it read, so that the home over NATS (RT-6.38) applies
    exactly the same one: `oldest` the reachable agents in their order (the oldest, or by
    claim), `me` this agent, `names` its trusted humans (empty: the owner split is off, every
    one stands), `agents` each one's owner (`oldest` and `me`; None: not readable, nobody
    stands), `anchors` my own trusted humans' anchors (over NATS; an owner by anchor is compared
    with them, none: it is foreign). The agents with an owner stand if `me` has one and is a peer of each; those
    without are foreign and stand only where nobody has one."""
    if not names:
        return Election(oldest)
    if any(a is None for a in agents.values()):
        log.info("crown: a description is not readable, nobody stands")
        return Election([])
    owned = {i: a for i, a in agents.items() if a is not None and a.owner and (i in oldest or i == me)}
    held = frozenset(i for i in owned if i in oldest)
    if not held:
        return Election(oldest)  # no owners: every agent is a peer
    if me not in owned:
        return Election([], unbound=True, owned=held)
    if any(not owners.is_peer(a, names, anchors) for i, a in owned.items() if i != me and i in oldest):
        log.info("crown: the home has an agent of a foreign owner circle: nobody stands")
        return Election([], owned=held)
    return Election([i for i in oldest if i in owned], owned=held)


async def _elected(client: ChatPort, uid: str, rows: list[dict[str, Any]]) -> bool:
    """This agent is the oldest reachable one that stands (_election): it may claim."""
    ids = (await _election(client, rows)).ids
    return bool(ids) and ids[0] == uid


async def _command(client: ChatPort, action: str, passed: list[bool] | None = None, to: str = "") -> str:
    uid = await _user_id(client)
    if not session_file.key_ok(uid):  # a bot id or, without a bot, the NATS name (piece 14c-2a)
        return ""
    now = int(time.time())
    state = _coord(uid)
    crown, pending, yield_until = (state.get(k, 0) for k in ("CROWN_UNTIL", "PENDING", "YIELD_UNTIL"))
    cid = await home_id(client)
    if is_nats_home(client.work_channel_name):
        return await _command_nats(client, action, passed, uid, cid, to)
    if action == "tick":
        await _render(client)
        # Re-read: the renewal may have let an idle crown run out.
        crown = _coord(uid).get("CROWN_UNTIL", crown)

    # A crown per home (ADR-002): only the agents whose home this is count.
    rows = _at_home(await _rows(client, cid, client.work_channel_name), client.work_channel_name)
    others = [r for r in rows if r["crown"] and not is_me(r, uid)]  # oldest first
    _mm_saw(uid, rows, crown > now)  # ADR-007 amendment 2 point 2: a move from this agent is told
    pending = max(pending, _hand_back_due(client, rows, uid, action))  # point 3: a hand-back is a take
    global _took_from, _crown_since, _ousted
    if crown <= now:
        _took_from, _crown_since, _ousted = "", 0.0, None
    elif _took_from and now < _crown_since + heartbeat_sec() + crown_lease_sec():
        # ADR-007 step 4: the holder this agent took the crown over from does
        # not get it back by being older; it yields when it sees crown_taken.
        # Bounded (RT-6.6 step 10): a holder that did not yield within its
        # next tick and a crown lease is judged by the two-crown rule again.
        others = [r for r in others if r["id"] != _took_from]

    async def take_now(way: str) -> None:
        global _crown_since
        _save_coord(uid, now + crown_lease_sec(), 0, 0, cid)
        _crown_since = now
        await _render(client)
        if crown <= now:
            crownlog.note("gained", way)
            _gain_mm(uid, rows, way)  # ADR-007 amendment 2 point 2: an election is a move
            # The crown passed to this agent: is the header's bus part there (step 7)?
            if passed is not None:
                passed.append(True)
            await _header(client, cid, uid)

    if action == "who":
        first = [r for r in rows if r["crown"]] + [r for r in rows if r["reachable"]]
        return first[0]["username"] if first else ""
    if action == "take":
        if not others:
            await take_now("take")
            return "taken"
        _save_coord(uid, crown, 1, yield_until)
        await _render(client)  # the status shows the waiting take at once
        _nudge().set()  # the heartbeat checks it from now on, every PENDING_POLL_SEC
        return (f"pending: @{others[0]['username']} still holds the crown; "
                "it passes to you once released or expired")
    if action == "release":
        return await _release_mm(client, uid, rows, crown, now, to)

    holding = crown > now
    by, posts = await _taken_from_me(client, cid, uid, rows) if holding else ("", None)
    if by:
        # ADR-007 step 4: an agent took the crown over from this one (no 👀 in
        # time): it yields, and does not claim for one crown lease, as after the
        # silent drop (decided 2026-11-12): a release's two leases would leave a
        # small home without a crown if the new holder fails in turn.
        _save_coord(uid, 0, 0, now + crown_lease_sec())
        _took_from, _crown_since, _ousted = "", 0.0, None
        await _render(client)
        log.info("crown yielded: %s took it over (crown_taken, ADR-007 step 4)", by)
        crownlog.note("lost", "taken_over", by=by)
        _plan(uid, rows)
        return ""
    if (holding and _took_from and posts is not None
            and any(r["id"] == _took_from and r["crown"] for r in rows)
            and not any(p.kind == a2a.CROWN_TAKEN and p.user_id == uid and a2a_holder(p.props) == _took_from
                        for p in posts)):
        # RT-6.6 step 10: the old holder still wears its crown and the home holds
        # no crown_taken of this agent naming it (the post failed): post it again.
        await _crown_taken(client, cid, uid, _took_from, _took_why)
    if holding and others:
        # Two crowns in one home (a race): the older agent keeps it, among
        # peers; a holder that does not stand yields to one that does (an
        # unbound one to a bound one, ADR-007 amendment step 4).
        mine = next((r["create_at"] for r in rows if is_me(r, uid)), None)
        el = await _election(client, rows)
        other = others[0]["id"]
        if el.unbound and other in el.owned:
            yields = True
        elif el.ids and uid in el.ids and other not in el.ids:
            yields = False
        elif el.ids and other in el.ids and uid not in el.ids:
            yields = True
        else:
            yields = mine is not None and others[0]["create_at"] < mine
        if yields:
            crownlog.note("lost", "two_crowns")
            _save_coord(uid, 0, pending, yield_until)
            await _render(client)
    elif not holding and not others and (yield_until <= now or pending == 1):
        # An explicit take is not held back by this agent's own yield after a release (#64):
        # its mark keeps the others off the crown, so only it may claim.
        me_reachable = any(is_me(r, uid) and r["reachable"] for r in rows) and not _silent(uid)
        # An explicit take (pending) is allowed; the election only among peers.
        # A take that shows in another agent's status wins a free crown (#64).
        if me_reachable and (pending == 1 or (not await _taker_waits(client, rows, uid)
                                              and await _elected(client, uid, rows))):
            await take_now("take" if pending == 1 else "election")
    if cid not in _header_line and _coord(uid).get("CROWN_UNTIL", 0) > now:
        # Once per process while holding: an upgrade finds an older header (step 7).
        await _header(client, cid, uid)
    _plan(uid, rows)
    return ""


# --- the crown of a home over NATS (RT-6.38) ---------------------------------------------

# This agent claimed again as a holder that is not reachable (the self-yield): once per hold.
_nats_yielded = False
# The view said this agent holds the crown at the last look: a hold begins when it turns true.
_nats_hold = False
# When the connection last proved itself (the own presence's echo, epoch s) while a known NATS view
# said this agent holds the crown; 0 when the last known view said another or nobody. Bounds how
# long an unknown view keeps a holder's crown (#539).
_nats_mine_at = 0.0
_nats_mine_mono = 0.0  # the same moment by the monotonic clock: a wall clock set back does not stretch it
# A known view named another holder since this agent's mirror was armed: a late re-arm then logs
# the loss and the gain (#539, the crown's read of 6bf1cb90).
_nats_other_seen = False
# Set by receipt.py: forget the posts owed a receipt (those of an earlier hold).
hold_began: Callable[[], None] = lambda: None  # noqa: E731

# Set by receipt.py: a post that needs this holder has had neither 👀 nor ⏳ for CB_ACK_WAIT_SEC
# (the detection of the peer takeover, carried out by the holder itself in a NATS home).
unreceipted: Callable[[ChatPort, str], Awaitable[bool]] = lambda client, uid: _never()  # noqa: E731


async def _never() -> bool:
    return False


def _no_look() -> None:
    """No Mattermost election here: no slot is planned, no holder watched."""
    global _look_at, _vacant_at, _holder_id, _holder_name, _holder_marked
    _look_at, _vacant_at, _holder_id, _holder_name, _holder_marked = 0.0, 0.0, "", "", False


def _nats_hold_track(view: CrownView) -> None:
    """A new hold (the view turned mine) starts clean: no self-yield done, no post still owed
    a receipt from an earlier hold (an old entry would trigger a late yield)."""
    global _nats_hold, _nats_yielded
    if view.held and not _nats_hold:
        _nats_yielded = False
        hold_began()
    _nats_hold = view.held
    if not view.held:
        _nats_yielded = False


def _nats_reachable(rows: list[dict[str, Any]], uid: str) -> bool:
    # The own state decides too: an idle holder's mirror still shows 👑 until its lease ends.
    # A silent holder within its last crown lease (#64) still holds: its mirror shows 👑.
    return (any(is_me(r, uid) and r["reachable"] for r in rows) and _judged(uid)[0]
            and (not _silent(uid) or _in_grace(uid)))


async def _nats_holder_checks(client: ChatPort, source: NatsSource, uid: str, name: str,
                              view: CrownView, rows: list[dict[str, Any]],
                              links: Mapping[str, str]) -> None:
    """What the holder checks of itself, at its tick and at each crown beat (RT-6.38 step 5):
    a holder that is not reachable (silent, idle) while another linked reachable member
    stands, or whose post that needs it has no 👀/⏳ for CB_ACK_WAIT_SEC, claims again, once
    per hold: it moves behind and the next one holds."""
    global _nats_yielded
    if _nats_yielded:
        return
    if not _nats_reachable(rows, uid):
        peers = {links[str(r["id"])] for r in rows if r["reachable"] and not is_me(r, uid)
                 and links.get(str(r["id"])) in view.candidates}
        if peers - {view.me}:
            _nats_yielded = True
            await _claim_again(source, name)
            log.info("crown yielded: this holder is not reachable, another member stands (RT-6.38)")
            await _render(client)
    elif (any(c != view.me for c in view.candidates) and not _in_grace(uid)
          and await unreceipted(client, uid)):
        # A post that needs the holder got neither 👀 nor ⏳ in time (RT-6.6 step 10, the
        # promise of coordinator.md): the holder's own server claims again, once.
        _nats_yielded = True
        await _claim_again(source, name)
        log.info("crown yielded: a post that needs this holder has no receipt (RT-6.38)")
        await _render(client)


async def nats_beat(client: ChatPort) -> None:
    """The holder's checks on each crown beat (CB_CROWN_BEAT_SEC), not only at the tick: the
    self-yield comes within the wait plus one crown beat (RT-6.38 step 5). Never raises."""
    if not _beats(client) or not is_nats_home(client.work_channel_name):
        return
    try:
        async with _lock():
            uid = await _user_id(client)
            state = nats_state()
            source = _nats_source
            if not session_file.key_ok(uid) or state.kind != "ok" or state.view is None or source is None:
                return
            view = state.view
            await _nats_moves(client, uid, view)  # ADR-007 amendment 2 point 2, before the hold resets
            _nats_hold_track(view)
            if not view.held:
                return
            rows = _at_home(await _rows(client, await home_id(client), client.work_channel_name), client.work_channel_name)
            links = await _linked_owned(client, source, rows)
            await _nats_holder_checks(client, source, uid, client.work_channel_name.lower(), view, rows, links)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — cosmetic, like the status
        log.debug("lease nats beat: %s", exc)
    await _tell_moves(client)  # ADR-007 amendment 2 point 2: after the lock, never raises


async def _command_nats(client: ChatPort, action: str, passed: list[bool] | None,
                        uid: str, cid: str, to: str = "") -> str:
    """_command in a home over NATS (RT-6.38): the crown is the claim order on the NATS bus,
    this agent's 👑 status only its mirror. who names the bot linked to the NATS holder; take
    is `taken` when this agent holds it and pending otherwise (the claim order cannot be
    overtaken); release claims again and moves behind; the tick claims once the bus is
    synced and this agent is a member (and again after CLAIM_RENEW_SEC), arms or drops the
    mirror, and yields once when the holder is not reachable while another linked reachable
    member stands. Nothing is decided while the view is unknown."""
    _no_look()
    name = client.work_channel_name.lower()
    now = int(time.time())
    if action == "tick":
        await _render(client)
    source = _nats_source
    if source is not None and not source.down():
        await _prime(source)
    state = nats_state()
    if state.kind != "ok" or state.view is None or source is None:
        if state.kind == "down":
            return {"take": f"no crown: {HINT_NATS_DOWN}",
                    "release": f"not released: {HINT_NATS_DOWN}"}.get(action, "")
        why = f" ({state.why})" if state.why else ""
        return {"take": f"pending: the NATS crown cannot be read now{why}",
                "release": f"not released: the NATS crown cannot be read now{why}"}.get(action, "")
    view = state.view
    _note_view(state)  # the tick's read counts too: a peer seen holding it between (#539)
    rows = _at_home(await _rows(client, cid, client.work_channel_name), client.work_channel_name)
    links = await _linked_owned(client, source, rows)
    await _nats_moves(client, uid, view, rows, links)  # ADR-007 amendment 2 point 2
    _nats_hold_track(view)
    if action == "tick":
        from . import debug  # here: debug imports modules that import lease (receipt sets hold_began)

        if debug.category_on(a2a.DEBUG_CROWN):
            log.info("%s", crown_view_line(view))

    async def arm() -> None:
        global _crown_since
        before = _coord(uid).get("CROWN_UNTIL", 0)
        _save_coord(uid, now + crown_lease_sec(), 0, 0, cid)
        _crown_since = now
        await _render(client)
        if before <= now:
            global _nats_other_seen
            if crownlog.holding() and _nats_other_seen:
                crownlog.note("lost", "nats")  # another held it between: a real loss, then a gain
            if not crownlog.holding():  # a mirror armed again for a crown still held: no gain (#539)
                crownlog.note("gained", "nats")
            _nats_other_seen = False
            if passed is not None:
                passed.append(True)
            await _header(client, cid, uid)

    if action == "who":
        holder = next((r for r in rows if links.get(str(r["id"])) == view.holder), None) if view.holder else None
        return str(holder["username"]) if holder else ""
    if action == "take":
        return await _take_nats(source, name, view, rows, links, arm)
    if action == "release":
        return await _release_nats(client, source, uid, view, rows, links, now, to)

    # tick: claim, then arm or drop the mirror.
    if view.member and (view.claim_age is None or view.claim_age > CLAIM_RENEW_SEC):
        await _claim_again(source, name)
        state = nats_state()
        if state.kind != "ok" or state.view is None:
            return ""
        view = state.view
        _nats_hold_track(view)
    await _nats_hand_back(source, name, view)  # ADR-007 amendment 2 point 3: a hand-back is a take
    if view.handover is not None and _step_aside_due(view):
        # step 12: a claim ahead of the agent a holder's release named, whose take is pending,
        # moves behind it, once per handover; no mirror is armed for the crown meanwhile
        if len(_stepped_aside) >= 64:
            _stepped_aside.discard(min(_stepped_aside, key=lambda h: h[2]))
        await _claim_again(source, name, left=True)
        _stepped_aside.add(view.handover)  # only once the claim is out: a failed one is tried again
        if view.held or _coord(uid).get("CROWN_UNTIL", 0) > now:
            _save_coord(uid, 0, 0, now + NATS_YIELD_SEC)
            await _render(client)
        log.info("crown: stepped aside for the handover to %s (RT-6.38)", view.handover[1])
        return ""
    state_file = _coord(uid)
    crown, yield_until = state_file.get("CROWN_UNTIL", 0), state_file.get("YIELD_UNTIL", 0)
    if view.held:
        if _nats_reachable(rows, uid) and yield_until <= now and crown <= now:
            await arm()
        await _nats_holder_checks(client, source, uid, name, view, rows, links)
    elif _coord(uid).get("CROWN_UNTIL", 0) > now:
        await _render(client)  # the mirror ends
    if cid not in _header_line and crown_held(uid):
        await _header(client, cid, uid)  # once per process while holding (step 7)
    return ""


# --- the handover over NATS (RT-6.38 step 12, #454) ---------------------------------------

# The agent this holder's HANDOVER named: (NATS name, the name the post used, epoch s).
_handover_to: tuple[str, str, float] | None = None
# The handovers (holder, taker, server time) this session stepped aside for: once each.
_stepped_aside: set[tuple[str, str, float]] = set()


def _handover_target(me: str) -> tuple[str, str] | None:
    """(NATS name, name the post used) of the agent this holder's last HANDOVER named, younger
    than HANDOVER_KEEP_SEC; None for none."""
    got = _handover_to
    if got is None or time.time() - got[2] >= HANDOVER_KEEP_SEC or got[0] == me:
        return None
    return got[0], got[1]


def _forget_handover() -> None:
    global _handover_to
    _handover_to = None


def _step_aside_due(view: CrownView) -> bool:
    """This agent's claim stands ahead of the taker of a handover that counts (CrownView.handover:
    the holder's release named it, its take is pending) and it has not stepped aside for that
    handover yet (RT-6.38 step 12)."""
    got = view.handover
    if got is None or got in _stepped_aside or not view.member:
        return False
    taker, order = got[1], view.candidates
    return (taker != view.me and view.me in order and taker in order
            and order.index(view.me) < order.index(taker))


async def note_handover(client: ChatPort, names: Sequence[str], channel_id: str) -> str:
    """A HANDOVER this session posted (RT-6.38 step 12): while it holds the crown of its home over
    NATS and the post is in the home, remember the agent it names when the names (`names`, the
    agents it @-mentions) all resolve to one NATS name: the name itself, the bridge's bot of it
    or a bot with a proven link. Zero or several agents: nothing is remembered (an earlier one is
    forgotten). The release that follows names it. Returns the NATS name, '' for none; never
    raises."""
    global _handover_to
    try:
        source = _nats_source
        if source is None or not is_nats_home(client.work_channel_name):
            return ""
        cid = await home_id(client)
        if channel_id and channel_id != cid:
            return ""
        state = nats_state()
        if state.kind != "ok" or state.view is None or not state.view.held:
            return ""
        _handover_to = None
        if not names:
            return ""
        rows = _at_home(await _rows(client, cid, client.work_channel_name), client.work_channel_name)
        links = await _linked_owned(client, source, rows)
        by_user = {str(r.get("username") or "").lower(): links.get(str(r["id"]), "") for r in rows}
        got = {source.named(n) or by_user.get(n.lower(), "") for n in names}
        if len(got) != 1 or "" in got or state.view.me in got:
            return ""
        _handover_to = (got.pop(), names[0], time.time())
        return _handover_to[0]
    except Exception as exc:  # noqa: BLE001 — the post is out; the claim order decides
        log.info("handover not noted: %s", type(exc).__name__)
        return ""


# --- every move told, release names whom it hands to (ADR-007 amendment 2 points 2 and 3) ------

# The moves this server's view showed since the last flush: (post the line, to_me, old, new, why).
# Told after the lease lock (_tell_moves): a line in the home and the agent's event.
_to_tell: list[tuple[bool, bool, crownmove.Agent, crownmove.Agent, str]] = []
# The agent a release in a Mattermost home hands the crown back to (username, until epoch s): its
# status shows `handed to <username> until …` while it runs (_waiting_marks).
_hand: tuple[str, int] | None = None
# What a hand-back's answer says of the agent it names, by how it was picked.
_TAIL_HANDOVER = "it holds the crown once its take is marked, otherwise the claim order decides"
_TAIL_TAKE = "its take is pending, so the crown passes to it"
_TAIL_BACK = "it held the crown before it moved to you and takes it back"
# A Mattermost release that cannot name the agent that gets the crown (point 3): several takes.
_SEVERAL = "; more than one take is pending: the crown goes to the election, the first take that claims it"


def _waiting_marks(text: str, reachable: bool, uid: str, now: int) -> str:
    """The marks a status without the crown carries: a waiting take (RT-6.6 step 4, #64: the
    take waits in this server's file only; the status says so, and no peer of this home claims
    a free crown while it shows, _taker_waits) and a release's hand-back (ADR-007 amendment 2
    point 3)."""
    if not (text and reachable):
        return text
    if take_pending(uid):
        text = f"{text} · {_take_mark(now)}"
    if _hand is not None and _hand[1] > now:
        text = f"{text} · handed to {_hand[0]} until {time.strftime('%H:%M:%SZ', time.gmtime(_hand[1]))}"
    return text


def _handed_ids(rows: list[dict[str, Any]], uid: str, home: str, now: float) -> list[str]:
    """The agent the holder this server's own view saw last hands the crown back to by its status
    (point 3), by id, this agent left out: the peers leave a free crown to it while the mark runs.
    A mark written by any other agent is left out here; one whose writer does not stand for the
    crown is left out by _taker_waits, which has the election (fcae45's reads of 8fef8d30 and
    0d9aa031): a crown emoji alone makes an agent the holder seen last, not one that hands back."""
    return [named for _, named in _handed_pairs(rows, uid, home, now)]


def _handed_pairs(rows: list[dict[str, Any]], uid: str, home: str, now: float) -> list[tuple[str, str]]:
    """(writer, named) by id for _handed_ids: the writer must also stand for the crown, which
    _taker_waits checks with the election it has in hand (fcae45's read of 0d9aa031: a crown emoji
    alone made an agent "seen")."""
    last = crownmove.seen()
    marks = [(str(r["id"]), n) for r in rows if r["reachable"] and not is_me(r, uid) and r["home"] == home
             and last is not None and str(r["id"]) == last.key
             and (n := _handed_fresh(str(r["text"]), now))]
    by_name = {str(r.get("username") or "").lower(): r for r in rows if r["reachable"] and not is_me(r, uid)}
    return [(w, str(by_name[n]["id"])) for w, n in marks if n in by_name]


def _hand_back_due(client: ChatPort, rows: list[dict[str, Any]], uid: str, action: str = "tick") -> int:
    """1 when the agent this server's record says the crown moved to (crownmove.went_to) is a
    reachable member of this Mattermost home whose status hands the crown back to this agent
    (point 3): the tick takes it as a take of its own (RT-6.6 step 4). Once, at a tick; 0
    otherwise."""
    back, me = crownmove.went_to(), next((r for r in rows if is_me(r, uid)), None)
    if back is None or me is None or action != "tick":
        return 0
    row = next((r for r in rows if str(r["id"]) == back.key and r["reachable"]
                and r["home"] == client.work_channel_name), None)
    if row is None or _handed_shown(str(row["text"]), time.time()) != str(me["username"]).lower():
        return 0
    crownmove.handed_back()
    log.info("crown: %s hands it back (ADR-007 amendment 2 point 3)", back.name)
    return 1


def _mm_agent(row: Mapping[str, Any]) -> crownmove.Agent:
    return crownmove.Agent(str(row["id"]), str(row.get("username") or row["id"]))


def _mm_saw(uid: str, rows: list[dict[str, Any]], holding: bool) -> None:
    """A Mattermost home's holder as this server sees it (point 2): this agent while it holds,
    else the first live crown; another one after this agent held it is a move from it, told
    unless this agent released."""
    me = next((r for r in rows if is_me(r, uid)), None)
    if holding:
        if me is not None:
            crownmove.saw(_mm_agent(me))
        return
    other = next((r for r in rows if r["crown"] and not is_me(r, uid)), None)
    if other is not None and me is not None and crownmove.lost(uid, _mm_agent(other)):
        _to_tell.append((False, False, _mm_agent(me), _mm_agent(other), _why_mine(uid)))


def _why_mine(uid: str, view: CrownView | None = None) -> str:
    """Why the crown moved from this agent, as its own view shows it (point 2): silent, idle (💤),
    a self-yield over a missing receipt (yielded over NATS, silent on Mattermost where a peer
    took it over), no longer a candidate over NATS (lapsed), the claims (claim order: the 23 h
    renewal, a race of two crowns); on Mattermost a crown that ran out otherwise: lapsed."""
    lost = crownlog.last_lost()
    if _silent(uid) or (view is None and lost == "taken_over"):
        return "silent"
    if not _judged(uid)[0]:
        return "idle"
    if view is None:
        return "claim order" if lost == "two_crowns" else "lapsed"
    if _nats_yielded:
        return "yielded"
    return "lapsed" if view.me not in view.candidates else "claim order"


def _why_left(row: Mapping[str, Any] | None, view: CrownView | None = None, key: str = "") -> str:
    """Why the crown moved from the agent of `row` (its roster row, None: it has none), as this
    new holder's view shows it (point 2). Over NATS (`view`, `key` its NATS name): no longer a
    candidate → lapsed, else its row silent → silent, 💤 → idle, else claim order. On Mattermost:
    no live status → lapsed, silent → silent, 💤 → idle, reachable without the crown → yielded."""
    if (view is not None and key not in view.candidates) or (view is None and (row is None or not row["live"])):
        return "lapsed"
    if row is not None and _SILENT_SINCE.match(str(row["text"])):
        return "silent"
    if row is not None and not row["reachable"]:
        return "idle"
    return "claim order" if view is not None else "yielded"


def _gain_mm(uid: str, rows: list[dict[str, Any]], way: str, *, posted: bool = False,
             old_id: str = "") -> None:
    """This agent gained the crown in a Mattermost home by `way` (point 2): a take is no move;
    an election or a slot is one, told by a line unless a crown_taken already says it (posted:
    the slot over a silent holder, the takeover over a missing receipt, whose why is silent)."""
    old_row = next((r for r in rows if str(r["id"]) == old_id), None) if old_id else None
    if old_row is not None:
        crownmove.saw(_mm_agent(old_row))
    me = next((r for r in rows if is_me(r, uid)), None)
    if me is None:
        return
    old = crownmove.gained(_mm_agent(me), own=way == "take", fresh=True)
    if old is None:
        return
    row = next((r for r in rows if str(r["id"]) == old.key), None)
    why = "silent" if way == "receipt" else _why_left(row)
    _to_tell.append((not posted, True, old, _mm_agent(me), why))


async def _nats_moves(client: ChatPort, uid: str, view: CrownView,
                      rows: list[dict[str, Any]] | None = None, links: Mapping[str, str] | None = None) -> None:
    """A known NATS view's holder (point 2, RT-6.38): this agent named after another one, by no
    take of its own, is a move to it (a line and its event); another one named after this agent
    held it, by no release or step aside of its own, is a move from it (its event only). A view
    with no holder changes nothing; an unknown one is never read here."""
    if not view.holder or _handover_elsewhere(view):
        return  # none, or a handover to another one pending: the claims have not settled (#539)
    me = crownmove.Agent(view.me, view.me)
    if not view.held:
        holder = crownmove.Agent(view.holder, view.holder)
        if crownmove.lost(view.me, holder):
            _to_tell.append((False, False, me, holder, _why_mine(uid, view)))
        return
    # A take of its own, a handover naming it, a hand-back (handed_by: the holder's release named
    # it): no move, and the agent that gave it up is no previous holder to hand back to.
    old = crownmove.gained(me, own=view.take_pending or view.handover is not None or bool(view.handed_by))
    if old is None:
        return
    row = None
    if _nats_source is not None:
        if rows is None or links is None:
            rows = _at_home(await _rows(client, await home_id(client), client.work_channel_name),
                            client.work_channel_name)
            links = await _linked_owned(client, _nats_source, rows)
        row = next((r for r in rows if links.get(str(r["id"])) == old.key or str(r["id"]) == old.key), None)
    _to_tell.append((True, True, old, me, _why_left(row, view, old.key)))


def _handover_elsewhere(view: CrownView) -> bool:
    """A handover to another agent counts: no move to tell. Once its taker holds, that taker is the
    holder this server saw last, so a later move names it, not the agent that released (the
    crown's read of 0d9aa031); this agent's own record of a hold it gave up stays as it is."""
    if view.handover is None or view.handover[1] == view.me:
        return False
    last = crownmove.seen()
    if view.holder == view.handover[1] and (last is None or last.key != view.me):
        crownmove.saw(crownmove.Agent(view.holder, view.holder))
    return True


async def _tell_moves(client: ChatPort) -> None:
    """Tell the moves seen (point 2): the line in the home for a move to this agent (fyi, wakes
    nobody: a2a.QUIET; it mentions neither agent), and this agent's event. Never raises."""
    while _to_tell:
        post, to_me, old, new, why = _to_tell.pop(0)
        if post:
            await _post_moved(client, old, new, why)
        crownmove.tell(to_me=to_me, old=old, new=new, why=why)


async def _post_moved(client: ChatPort, old: crownmove.Agent, new: crownmove.Agent, why: str) -> None:
    try:
        message = crownmove.line(old, new, why)
        stats.record("post", chars=len(message), w="other")
        await client.post(message, channel_id=await home_id(client), props=crownmove.props(old, new, why))
        log.info("crown moved from %s to %s: %s (ADR-007 amendment 2 point 2)", old.name, new.name, why)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — the crown moved all the same
        log.info("crown_moved not posted: %s", exc)


async def _release_mm(client: ChatPort, uid: str, rows: list[dict[str, Any]], crown: int, now: int,
                      to: str) -> str:
    """`release` in a Mattermost home (RT-6.6 step 4, ADR-007 amendment 2 point 3): the crown
    ends here and this agent does not claim for two status leases; the agent it hands to is
    `to`, else the one pending take (several: none named, the election), else the one that held it
    before this agent got it by a move. A pending take takes it by its own mark; the agent it held before takes it back by
    the hand-back in this status. No agent that fits: the election decides."""
    global _hand
    _hand = None
    target, tail, note = (await _mm_target(client, uid, rows, to)) if crown > now else (None, "", "")
    if crown > now:
        crownlog.note("lost", "release")
        crownmove.left()
    if target is not None and tail == _TAIL_BACK:
        _hand = (str(target["username"]), int(now + _hand_mark_sec()))
    _save_coord(uid, 0, 0, now + 2 * lease_sec())
    await _render(client)
    if target is None:
        return "released" + note
    return f"released, handed to @{target['username']}: {tail}"


async def _mm_target(client: ChatPort, uid: str, rows: list[dict[str, Any]],
                     to: str) -> tuple[dict[str, Any] | None, str, str]:
    """(the row of the agent a release hands to, what the answer says of it, a note when `to`
    does not fit) by point 3's rule. It fits as a HANDOVER's agent does: a reachable member of
    this home that stands for the crown (a peer by ADR-001, _election), not this agent."""
    now = time.time()
    ids = (await _election(client, rows)).ids
    fits = [r for r in rows if r["reachable"] and r["home"] == client.work_channel_name
            and not is_me(r, uid) and r["id"] in ids]
    back = crownmove.came_from()
    # A take mark's time is when its server last wrote it, not when the take came: of several,
    # none can be named (the crown's review of 8fef8d30, finding 4).
    takers = [r for r in fits if _take_shown(str(r["text"]), now)]
    if to:
        return _mm_named(fits, to, back, now, takers)
    if len(takers) > 1:
        return None, "", _SEVERAL
    if takers:
        return takers[0], _TAIL_TAKE, ""
    got = next((r for r in fits if back is not None and str(r["id"]) == back.key), None)
    return (got, _TAIL_BACK, "") if got is not None else (None, "", "")


def _mm_named(fits: list[dict[str, Any]], to: str, back: crownmove.Agent | None, now: float,
              takers: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, str, str]:
    """_mm_target for `to`: the agent of that username among those that fit, and how it takes it;
    none named when another agent's take is pending, which may take it first."""
    got = next((r for r in fits if str(r["username"]).lower() == to.lstrip("@").lower()), None)
    if got is None:
        return None, "", f"; {to} is no reachable member of this home that stands: the election decides"
    if any(r["id"] != got["id"] for r in takers):
        return None, "", _SEVERAL
    tail = (_TAIL_TAKE if _take_shown(str(got["text"]), now)
            else _TAIL_BACK if back is not None and back.key == str(got["id"])
            else "it holds the crown once it takes it, otherwise the election decides")
    return got, tail, ""


async def _take_nats(source: NatsSource, name: str, view: CrownView, rows: list[dict[str, Any]],
                     links: Mapping[str, str], arm: Callable[[], Awaitable[None]]) -> str:
    """`take` in a home over NATS (RT-6.38 step 12, RT-6.6): `taken` (the 👑 mirror armed) when the
    view says this agent holds the crown, also when its take, marked here, makes it the taker of a
    handover a release already named it in (#588); pending otherwise: the claim order cannot be
    overtaken. While a handover to another agent counts, that taker holds the view (#588): the
    answer names it as the one the crown is being handed to, and no 👑 is set."""
    if view.held:
        await arm()
        return "taken"
    holder = next((r for r in rows if links.get(str(r["id"])) == view.holder), None) if view.holder else None
    if not view.holder:
        if not view.member:
            return ("no claim: this session is not a member of the home yet; its tick claims "
                    "the crown once it is")
        return f"no holder: nobody stands ({nobody_why(view)})"
    who = _take_who(view, holder)
    if not view.member:
        return f"pending: {who}; the claim order decides, so take waits for it to pass"
    if not view.take_pending:
        # step 12: a claim marked take (it moves behind); the others step aside for this
        # agent once the holder's release names it
        await source.claim(name, take=True)
        now = nats_state()
        if now.kind == "ok" and now.view is not None and now.view.held:  # a release named it before
            await arm()
            return "taken"
    return (f"pending: {who}; your take is marked: the crown comes to you once the holder releases "
            "naming you in its HANDOVER, otherwise the claim order decides")


def _take_who(view: CrownView, holder: Mapping[str, Any] | None) -> str:
    """Who `take` waits for: the view's holder (its linked bot `holder`, None without one), or,
    while a handover to another agent counts and the view names its taker as the holder (within two
    crown beats of the release, #588, #593), that taker."""
    shown = f"@{holder['username']}" if holder else ""
    if view.handover is not None and view.handover[1] != view.me and view.holder == view.handover[1]:
        return f"the crown is being handed to {shown or view.holder} over NATS"
    return (f"{shown} holds the crown over NATS" if shown
            else f"a NATS agent without a linked bot holds it ({view.holder})")


async def _release_nats(client: ChatPort, source: NatsSource, uid: str, view: CrownView,
                        rows: list[dict[str, Any]], links: Mapping[str, str], now: int, to: str) -> str:
    """`release` in a home over NATS (RT-6.38 steps 4 and 12, ADR-007 amendment 2 point 3): a new
    claim moves behind every other; one naming an agent (`to`, the HANDOVER's, the earliest pending
    take, the one that held it before a move) makes the claims ahead of it step aside while its
    take is pending; the agent it held it before marks its take on seeing it (_nats_hand_back)."""
    if not view.held:
        return "not held by you: nothing to release"
    others = [c for c in view.candidates if c != view.me]
    target, note = _nats_target(source, view, rows, links, to)
    _forget_handover()
    if view.member:
        await _claim_again(source, client.work_channel_name.lower(), to=target[0] if target else "",
                           left=bool(others))
    if not others:
        return "released; no other fresh claim here, the crown stays with you"
    # #618: the crown leaves here, as on the Mattermost path; without the line the log still held
    # it, so a crown that came back before the beat noted it lapsed wrote no `gained` (crownlog)
    crownlog.note("lost", "release")
    _save_coord(uid, 0, 0, now + NATS_YIELD_SEC)
    await _render(client)
    if target and view.member:
        return f"released, handed to {target[1]}: {target[2]}"
    return "released" + note


def _nats_target(source: NatsSource, view: CrownView, rows: list[dict[str, Any]], links: Mapping[str, str],
                 to: str) -> tuple[tuple[str, str, str] | None, str]:
    """((NATS name, name shown, what the answer says), note) of the agent a release hands to (point
    3): `to`, else the agent the HANDOVER named (step 12), else the earliest pending take (claim
    order), else the one that held the crown before this agent got it by a move. It fits as a
    HANDOVER's agent does: a candidate (a member with a fresh presence that stands, a peer by
    ADR-001), reachable by its linked bot's status where it has one, not this agent."""
    shown = {links.get(str(r["id"]), str(r["id"])): r for r in rows}

    def fits(name: str) -> bool:
        row = shown.get(name)
        return bool(name) and name != view.me and name in view.candidates and (row is None or bool(row["reachable"]))

    def named(name: str) -> str:
        row = shown.get(name)
        return str(row["username"]) if row is not None else name

    back = crownmove.came_from()
    if to:
        by_user = {str(r["username"]).lower(): links.get(str(r["id"]), "") for r in rows}
        got = source.named(to.lstrip("@")) or by_user.get(to.lstrip("@").lower(), "")
        if not fits(got):
            return None, f"; {to} is no reachable member of this home that stands: the claim order decides"
        return (got, to.lstrip("@"), _TAIL_BACK if back is not None and back.key == got else _TAIL_HANDOVER), ""
    handover = _handover_target(view.me)
    if handover is not None:
        return (handover[0], handover[1], _TAIL_HANDOVER), ""
    takers = [t for t in view.takers if fits(t)]
    if takers:
        return (takers[0], named(takers[0]), _TAIL_TAKE), ""
    if back is not None and fits(back.key):
        return (back.key, named(back.key), _TAIL_BACK), ""
    return None, ""


def _hand_back_due_nats(view: CrownView) -> bool:
    """A young handover naming this session comes from the agent its own record says the crown
    moved to (crownmove.went_to): it takes the crown back (point 3)."""
    back = crownmove.went_to()
    return bool(view.handed_by and back is not None and back.key == view.handed_by
                and view.member and not view.take_pending and not view.held)


async def _nats_hand_back(source: NatsSource, name: str, view: CrownView) -> None:
    """Point 3 over NATS: the hand-back of _hand_back_due_nats is taken as a take of this agent's
    own (step 12 (a)), once: the claims ahead of it then step aside as for any handover."""
    if not _hand_back_due_nats(view):
        return
    crownmove.handed_back()
    await source.claim(name, take=True)
    log.info("crown: %s hands it back, take marked (ADR-007 amendment 2 point 3)", view.handed_by)


# --- the slot (ADR-007 step 2) -----------------------------------------------------------

# When this server looks again for a free crown (epoch s; 0: no look planned);
# the holder it last saw, and the end of that holder's status: the one time
# every server of the home shares, so the slots keep their order.
_look_at = 0.0
_vacant_at = 0.0
_holder_id = ""
# The holder's name and whether its status shows the receipt marker (receipt.py).
_holder_name = ""
_holder_marked = False
# ADR-007 step 4: the holder this agent took the crown over from (no yield to it),
# since when this agent holds its crown (epoch s; 0 unknown), and the agent a
# crown_taken naming this one came from, with when (until the next tick judges it).
_took_from = ""
_took_why = ""  # the reason its crown_taken gave, for a post again
_crown_since = 0.0
_ousted: tuple[str, float] | None = None
# Wakes the heartbeat when a crown_taken naming this agent is heard (one per loop).
_NUDGES: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Event] = weakref.WeakKeyDictionary()


def _nudge() -> asyncio.Event:
    loop = asyncio.get_running_loop()
    if loop not in _NUDGES:
        _NUDGES[loop] = asyncio.Event()
    return _NUDGES[loop]


def holder() -> tuple[str, str, bool]:
    """The home's crown holder this server last saw (id, username, whether it
    sets receipts); ('', '', False) while it saw none or holds the crown itself."""
    return (_holder_id, _holder_name, _holder_marked) if _holder_name else ("", "", False)


def ousted(by: str, at: float) -> None:
    """A crown_taken post naming this agent came from `by` (ADR-007 step 4): the
    next tick yields if `by` wears a live crown in the home and stands. The
    heartbeat is woken for that tick at once."""
    global _ousted
    _ousted = (by, at)
    with contextlib.suppress(RuntimeError):  # no loop: the next beat ticks
        _nudge().set()


def ousted_pending() -> bool:
    return _ousted is not None


async def _taken_from_me(client: ChatPort, cid: str, uid: str,
                         rows: list[dict[str, Any]]) -> tuple[str, list[Post] | None]:
    """The agent that took this holder's crown over (ADR-007 step 4): one with a
    live crown in the home that stands for this server (ADR-001: a foreign or
    unbound crown ousts no one) and whose crown_taken names this agent; '' for
    none. Heard on the WebSocket (ousted), or, while a second crown shows, read
    from the home's posts since this agent holds the crown: a holder whose
    WebSocket is dead hears nothing. A heard one is judged once. Also the posts
    read ([] none, None not read), which a claimer checks for its own line."""
    global _ousted
    heard, _ousted = (_ousted[0] if _ousted else ""), None
    crowned = {str(r["id"]) for r in rows if r["crown"] and not is_me(r, uid)}
    if not crowned:
        return "", None
    standing = crowned & set((await _election(client, rows)).ids)
    if heard in standing:
        return heard, None
    since = _crown_since or time.time() - lease_sec()
    try:
        posts = await client.channel_posts(cid, since_ms=int(since * 1000))
    except Exception as exc:  # noqa: BLE001 — unread: the rules of two crowns, as before
        log.info("crown_taken not read: %s", exc)
        return "", None
    return next((p.user_id for p in posts if p.kind == a2a.CROWN_TAKEN and p.user_id in standing
                 and a2a_holder(p.props) == uid), ""), posts


def a2a_holder(props: Mapping[str, Any]) -> str:
    """props.a2a.holder of a crown_taken post: the holder it was taken from."""
    note = props.get("a2a") if isinstance(props, Mapping) else None
    return str(note.get("holder") or "") if isinstance(note, Mapping) else ""


def look_due() -> float:
    """When the next look (ADR-007 step 2) is due, epoch seconds; 0 none."""
    return _look_at


def _plan(uid: str, rows: list[dict[str, Any]]) -> None:
    """ADR-007 step 2: when this agent looks again for a free crown: the end
    of the holder's status plus this agent's slot (SLOT_SEC times its place
    among the reachable agents, the holder left out, oldest first), not before
    a release's YIELD_UNTIL. Whether it stands (_election, descriptions read)
    is asked only at the claim (look), so a plan costs no read. Never while it
    holds the crown or is not reachable, nor for a crown without an end (its
    lease rules, as before). With no holder seen yet only the oldest plans, a
    slot from now; the others wait for a holder."""
    global _look_at, _vacant_at, _holder_id, _holder_name, _holder_marked
    now = time.time()
    state = _coord(uid)
    holder = next((r for r in rows if r["crown"] and not is_me(r, uid)), None)
    if holder is not None:
        _vacant_at, _holder_id = holder["until_ms"] / 1000, str(holder["id"])
        _holder_name, _holder_marked = str(holder["username"]), sets_receipts(holder["text"])
    elif not any(r["id"] == _holder_id and r["crown"] for r in rows):
        _holder_name, _holder_marked = "", False  # no live crown: nothing to watch
    _look_at = 0.0
    ids = [str(r["id"]) for r in rows if r["reachable"] and (holder is None or r["id"] != holder["id"])]
    if (state.get("CROWN_UNTIL", 0) > now or uid not in ids
            or (holder is not None and not _vacant_at)):
        return
    slot = SLOT_SEC * (ids.index(uid) + 1)
    if _vacant_at:
        _look_at = max(_vacant_at + slot, float(state.get("YIELD_UNTIL", 0)))
    elif ids[0] == uid:
        _look_at = max(now + slot, float(state.get("YIELD_UNTIL", 0)))


async def look(client: ChatPort) -> bool:
    """ADR-007 step 2: at this agent's slot, read the roster; the crown still
    free because its holder is gone (its status ended, idle or offline),
    claim it by the rules of RT-6.6 step 2 save the oldest-first one: the
    agents before this one had their slots. A holder still reachable without
    the 👑 released or yielded it: that is the tick's election and a pending
    take's (RT-6.6 step 4), not a slot's. Plans the next look; a look that
    could not claim plans none until the next tick. True when it claimed (the
    next tick re-checks for a second crown soon). Before its time it reads
    nothing. Never raises."""
    global _look_at, _crown_since
    if not client.token or not 0 < _look_at <= time.time() or is_nats_home(client.work_channel_name):
        return False  # a home over NATS has no Mattermost election (RT-6.38)
    claimed: list[bool] = []
    silent = None
    try:
        async with _lock():
            uid = await _user_id(client)
            if not _UID.fullmatch(uid):
                return False
            now = int(time.time())
            state = _coord(uid)
            cid = await home_id(client)
            rows = _at_home(await _rows(client, cid, client.work_channel_name), client.work_channel_name)
            _mm_saw(uid, rows, state.get("CROWN_UNTIL", 0) > now)  # ADR-007 amendment 2 point 2
            free = not any(r["crown"] for r in rows)
            gone = not any(r["id"] == _holder_id and r["reachable"] for r in rows)
            mine = any(is_me(r, uid) and r["reachable"] for r in rows) and not _silent(uid)
            if (free and gone and mine and state.get("CROWN_UNTIL", 0) <= now
                    and state.get("YIELD_UNTIL", 0) <= now and not await _taker_waits(client, rows, uid)
                    and uid in (await _election(client, rows)).ids):
                _save_coord(uid, now + crown_lease_sec(), 0, 0, cid)
                await _render(client)
                claimed.append(_coord(uid).get("CROWN_UNTIL", 0) > now)
                log.info("crown claimed at this agent's slot (ADR-007 step 2)")
                if any(claimed):
                    crownlog.note("gained", "slot")  # only a claim that was written
                    _crown_since = now
                    old = next((r for r in rows if r["id"] == _holder_id), None)
                    silent = (old, m) if old and (m := _SILENT_SINCE.match(str(old["text"]))) else None
                    # point 2: a move; a silent holder's crown_taken below says it, no second line
                    _gain_mm(uid, rows, "slot", posted=silent is not None, old_id=_holder_id)
                await _header(client, cid, uid)
            _plan(uid, rows)
            if free and not any(claimed):
                _look_at = 0.0  # nothing to claim here now: the tick plans again
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — fail open, like the tick
        log.debug("lease look: %s", exc)
        return False
    if silent is not None:
        # The amendment's step 1: the dropped crown was a silent holder's; the
        # line names the silence (RT-6.6 step 10).
        old, m = silent
        await _crown_taken(client, cid, uid, str(old["id"]), f"`{old['username']}` silent since {m[1]}")
    await _tell_moves(client)
    if any(claimed):
        await _crown_came()
    return any(claimed)


# --- the claim over a missing receipt (ADR-007 steps 3 and 4) ---------------------------

async def slot_over(client: ChatPort, holder_id: str) -> int:
    """ADR-007 step 3: this agent's place (1 the oldest) among the reachable
    agents of the home that stand, the holder left out, for a claim over the
    holder `holder_id`; 0 when it has none or the holder wears no crown that
    sets receipts any more. Raises when the roster cannot be read."""
    if is_nats_home(client.work_channel_name):
        return 0  # nobody takes a crown over NATS by receipts (RT-6.38)
    uid = await _user_id(client)
    cid = await client.work_channel_id()
    rows = _at_home(await _rows(client, cid, client.work_channel_name), client.work_channel_name)
    held = next((r for r in rows if r["id"] == holder_id), None)
    if held is None or not held["crown"] or not sets_receipts(held["text"]) or _silent(uid):
        return 0
    ids = (await _election(client, [r for r in rows if r["id"] != holder_id])).ids
    return ids.index(uid) + 1 if uid in ids else 0


async def take_over(client: ChatPort, holder_id: str, post_id: str) -> bool:
    """ADR-007 steps 3 and 4: no receipt of the holder for `post_id` in time, so
    this agent claims as if the holder's status had ended: when the holder
    still wears its crown with the marker, no other crown is live in the home
    (an earlier slot took it), this agent is reachable, not silent, not
    yielding, and stands. Then the crown is this agent's, it does not yield to
    that holder (_took_from) and posts crown_taken. A race of two such claims
    ends at the next tick: the younger yields. Never raises."""
    global _took_from, _took_why, _crown_since
    if is_nats_home(client.work_channel_name):
        return False  # RT-6.38
    why = f"no {a2a.symbol(Mark.SEEN)} for `{post_id}` within {life.ack_wait_sec()} s"
    try:
        async with _lock():
            uid = await _user_id(client)
            if not _UID.fullmatch(uid):
                return False
            now = int(time.time())
            state = _coord(uid)
            cid = await home_id(client)
            rows = _at_home(await _rows(client, cid, client.work_channel_name), client.work_channel_name)
            held = next((r for r in rows if r["id"] == holder_id), None)
            if (held is None or not held["crown"] or not sets_receipts(held["text"])
                    or any(r["crown"] for r in rows if r["id"] != holder_id)
                    or not any(is_me(r, uid) and r["reachable"] for r in rows) or _silent(uid)
                    or state.get("CROWN_UNTIL", 0) > now or state.get("YIELD_UNTIL", 0) > now
                    or uid not in (await _election(client, [r for r in rows if r["id"] != holder_id])).ids):
                return False
            _save_coord(uid, now + crown_lease_sec(), 0, 0, cid)
            await _render(client)
            if _coord(uid).get("CROWN_UNTIL", 0) <= now:
                return False
            _took_from, _took_why, _crown_since = holder_id, why, now
            log.info("crown taken over from %s: no receipt for %s (ADR-007 step 3)", held["username"], post_id)
            crownlog.note("gained", "receipt")
            _gain_mm(uid, rows, "receipt", posted=True, old_id=holder_id)  # crown_taken says it
            await _header(client, cid, uid)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — fail open, like the tick
        log.info("crown not taken over: %s", exc)
        return False
    await _crown_taken(client, cid, uid, holder_id, why)
    await _tell_moves(client)
    await _crown_came()
    return True


async def _crown_taken(client: ChatPort, cid: str, uid: str, holder_id: str, why: str) -> None:
    """The one line in the home after a takeover (ADR-007 step 4, RT-6.6 step 10):
    `👑 taken over by <bot>: <why>`, kind crown_taken, intent fyi (it wakes
    nobody, no digest: a2a.QUIET), props.a2a.holder the holder it came from,
    which yields when it reads it. Never raises."""
    try:
        me = (await client.get_me()).username
        message = with_crown(f"taken over by `{me}`: {why}", uid, here=crown_held(uid))
        props = a2a.props(kind=a2a.CROWN_TAKEN) or {}
        props["a2a"] = {**props.get("a2a", {}), "holder": holder_id}
        stats.record("post", chars=len(message), w="other")
        await client.post(message, channel_id=cid, props=props)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — the crown is taken all the same
        log.info("crown_taken not posted: %s", exc)


async def receipt_holder(client: ChatPort, username: str) -> tuple[str, str]:
    """RT-6.25 step 6 (ADR-007 step 5): the home's agent `username` as a question's
    👑: (its id, 'marked') when it wears a crown that sets receipts, (its id,
    'silent') when it turned silent, ('', '') else (an older plugin, gone: judged
    as before). Raises when the roster cannot be read."""
    if is_nats_home(client.work_channel_name):
        return "", ""  # no receipts over NATS: nothing to take over (RT-6.38)
    cid = await client.work_channel_id()
    rows = _at_home(await _rows(client, cid, client.work_channel_name), client.work_channel_name)
    row = next((r for r in rows if str(r["username"]).lower() == username.lower()), None)
    if row is None:
        return "", ""
    if row["crown"] and sets_receipts(row["text"]):
        return str(row["id"]), "marked"
    if _SILENT_SINCE.match(str(row["text"])):
        return str(row["id"]), "silent"
    return "", ""


# --- the work channel's header (RT-6.6 step 7) ---------------------------------------

HEADER_MAX = 1024  # Mattermost's limit, in characters
# The bus part since #541 (the owner's request of 2026-12-03 on the bus): one line,
# `<mark> <words>. Ask mode: <direct|coordinator>, Delegation: <none | crown of ~<home>
# [until <YYYY-MM-DD HH:MMZ>]>`. The mark is the custom emoji `:choirbus:` where the
# installation has it, else the bus symbol; on the direct path the words are a link to
# the console's Agents page with this home unfolded, from the MCP server's own
# CB_SETTINGS_URL (over the bridge the bridge sets the mark and the link, from its own
# settings). It names no holder, so a crown change leaves it alone.
HEADER_WORDS = "Choirbus enabled Channel"
ASK_MODES = ("direct", "coordinator")
# The form before #541, still recognised and, to a bridge before it, still sent for one
# release (the next release drops it): the mark, the rule how to address the agents,
# then the rare facts (old_bus_line).
OLD_HEADER_MARK = f"{a2a.symbol(Mark.HEADER)} agent bus"
OLD_HEADER_RULE = (f"plain post → {a2a.symbol(Mark.CROWN)} routes it · @agent → that agent · "
                   f"{a2a.symbol(Mark.ASK)} = a question for you")
OLD_BUS_HEADER = f"{OLD_HEADER_MARK} · {OLD_HEADER_RULE}"
_MARKS = (a2a.custom_symbol(Mark.HEADER), a2a.symbol(Mark.HEADER))
# The bus part as found, every form any writer put there: the old mark's line (with any
# suffix) and a rule's line after it (before 0.65.4 the mark's line named the holder and
# the time, the rule followed), or the new line, its words plain or a link.
_BUS_PART = re.compile(
    rf"\n*(?:{re.escape(OLD_HEADER_MARK)}[^\n]*(?:\n{re.escape(OLD_HEADER_RULE[:12])}[^\n]*)?"
    rf"|(?:{'|'.join(map(re.escape, _MARKS))}) \[?{re.escape(HEADER_WORDS)}[^\n]*)")
# The facts of a line bus_line wrote without a link, for the old form (old_line_of).
_NEW_LINE = re.compile(
    rf"(?:{'|'.join(map(re.escape, _MARKS))}) {re.escape(HEADER_WORDS)}\. Ask mode: ({'|'.join(ASK_MODES)}), "
    rf"Delegation: (?:none|{re.escape(a2a.symbol(Mark.CROWN))} of ~([^ ]+)(?: until (.+)Z)?)")
EMOJI_RECHECK_SEC = 3600  # a missing custom emoji is looked up again at most hourly
_header_logged = False
# home -> the bus line this process last put there or found there, or was
# refused (403): the header is read again only when the line would change, or
# the crown passes to this agent. Any other failure leaves it, so the next
# heartbeat tries again.
_header_line: dict[str, str] = {}
# The custom emoji's lookup: whether it was found, and when it was last looked up.
_emoji_found = False
_emoji_looked = 0.0
_link_logged = ""
_old_bridge_logged = False
# home -> when the bridge last took this line in the new form (piece 9): the line goes to it
# again at most every BRIDGE_RESEND_SEC though unchanged, so the bridge's own mark (its
# emoji check) and link show without a change of the line. Not for a bridge before #541.
_bridge_took: dict[str, float] = {}
BRIDGE_RESEND_SEC = 3600


def _mandate_end(end_ms: int) -> str:
    return time.strftime('%Y-%m-%d %H:%MZ', time.gmtime(end_ms / 1000))


def bus_line(coordinator: bool = False, mandate: tuple[str, int] | None = None, *,
             custom: bool = True, link: str = "") -> str:
    """The bus part (RT-6.6 step 7): the mark (`custom`: the custom emoji, else the bus
    symbol), the words (a link to `link` when one is given), the ask mode (RT-6.25) and
    the mandate that holds here, as (named home, end in epoch ms; RT-6.26 step 3), or
    `none`. Both facts are always shown. Display only: no server reads it for a decision."""
    mark = a2a.custom_symbol(Mark.HEADER) if custom else a2a.symbol(Mark.HEADER)
    words = f"[{HEADER_WORDS}]({link})" if link else HEADER_WORDS
    delegation = "none"
    if mandate is not None:
        home, end_ms = mandate
        delegation = f"{a2a.symbol(Mark.CROWN)} of ~{home}" + (f" until {_mandate_end(end_ms)}" if end_ms else "")
    return f"{mark} {words}. Ask mode: {ASK_MODES[coordinator]}, Delegation: {delegation}"


def old_bus_line(asks_first: bool = False, mandate: tuple[str, int] | None = None) -> str:
    """The bus part as releases before #541 wrote it, for a bridge that knows no other
    (one release only): OLD_BUS_HEADER, the ask mode when it is not `direct`, the mandate."""
    crown = a2a.symbol(Mark.CROWN)
    parts = [OLD_BUS_HEADER]
    if asks_first:
        parts.append(f"asks → {crown} first")
    if mandate is not None:
        home, end_ms = mandate
        ends = f" ends {_mandate_end(end_ms)}" if end_ms else ""
        parts.append(f"tasks here from {crown} of ~{home}{ends}")
    return " · ".join(parts)


def old_line_of(line: str) -> str | None:
    """The old form of a line bus_line wrote without a link, for the same facts; None for
    any other line."""
    m = _NEW_LINE.fullmatch(line)
    if m is None:
        return None
    asks_first = m.group(1) == "coordinator"
    if m.group(2) is None:
        return old_bus_line(asks_first)
    crown = a2a.symbol(Mark.CROWN)
    ends = f" ends {m.group(3)}Z" if m.group(3) else ""
    return " · ".join([OLD_BUS_HEADER] + ([f"asks → {crown} first"] if asks_first else [])
                      + [f"tasks here from {crown} of ~{m.group(2)}{ends}"])


def _over_bridge(client: ChatPort) -> bool:
    """Plan B piece 9: the bridge writes this home's header (it sets the mark and the link)."""
    return status_mirrored(client.work_channel_name) and _nats_source is not None


async def custom_emoji(client: ChatPort, now: float | None = None) -> bool:
    """Whether the custom emoji `:choirbus:` exists (RT-6.6 step 7), asked with the bot
    this server writes the header with: once, then at most every EMOJI_RECHECK_SEC, found
    or missing, so an emoji removed later falls back to the bus symbol. A refusal (403,
    404), a 5xx or any other failure counts as missing. Never raises."""
    global _emoji_found, _emoji_looked
    now = time.time() if now is None else now
    if _emoji_looked and now - _emoji_looked < EMOJI_RECHECK_SEC:
        return _emoji_found
    _emoji_looked = now
    try:
        _emoji_found = await client.custom_emoji(a2a.custom_emoji(Mark.HEADER))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — missing, shown as the bus symbol
        _emoji_found = False
        log.debug("custom emoji: %s", exc)
    return _emoji_found


def console_link(home: str) -> str:
    """The link of the header's words on the direct path (RT-6.6 step 7): the console's
    origin from this server's CB_SETTINGS_URL (served.console_origin, the bridge's rule)
    and the deep link to `home`; '' without the setting, and for one the rule refuses,
    logged once per value."""
    global _link_logged
    from . import hostsettings, served  # the console's address rule lives beside its settings URL
    raw = hostsettings.console_address()  # the join URL's console, else CB_SETTINGS_URL (RT-6.51)
    if not raw:
        return ""
    origin = served.console_origin(raw)
    if origin is None:
        if _link_logged != raw:
            _link_logged = raw
            log.warning("the console's address (the join URL's or CB_SETTINGS_URL) is none for "
                        "the header's link (https://, a host, no path, user, query or fragment): "
                        "the header has no link")
        return ""
    return served.console_link(origin, home)


async def _bus_line(client: ChatPort, uid: str, now: float | None = None) -> str | None:
    """bus_line for the home as this server knows it now: the kept ask mode
    and the mandate, from what askroute and mandate read anyway (RT-6.25 step
    8, RT-6.26 step 1); an expired mandate is none. Over the bridge (piece 9) the
    custom mark and no link: the bridge sets both from its own settings. None while
    the keys are pinned and this server has no signed ask mode to go by (#728): its
    own default would overwrite the home's mode in the header."""
    from . import askroute, mandate  # both import this module
    found, _ = await askroute.mode(client, uid)
    if not askroute.known(uid, await client.work_channel_id()):
        return None
    m, _ = await mandate.current(client, now)
    facts = (found == askroute.COORDINATOR, (m.home, m.until_ms) if m else None)
    if _over_bridge(client):
        return bus_line(*facts)
    return bus_line(*facts, custom=await custom_emoji(client, now),
                    link=console_link(client.work_channel_name.lower()))


def _cut(text: str, room: int) -> str:
    if len(text) <= room:
        return text
    return text[:room - 1].rstrip() + "…" if room > 1 else ""


def with_bus_header(header: str, bus: str) -> str:
    """`header` with its bus part replaced by `bus`, or `bus` appended. Every bus
    part found goes (an older holder's line beside a newer one), `bus` stands where
    the first stood. What people wrote stays; past HEADER_MAX it is cut, never the
    bus part."""
    m = _BUS_PART.search(header)
    before, after = (header[:m.start()], _BUS_PART.sub("", header[m.end():])) if m else (header, "")
    before = before.rstrip()
    before = _cut(before, HEADER_MAX - len(bus) - len(after) - 2)
    sep = "\n\n" if before else ""
    after = _cut(after, HEADER_MAX - len(before) - len(sep) - len(bus))
    return (before + sep + bus + after)[:HEADER_MAX]


def _not_a_bus_line(exc: Exception) -> bool:
    """The bridge refused the line's form (a bridge before #541 knows only the old one)."""
    return getattr(exc, "code", "") == "not_a_bus_line" or "not a bus line" in str(exc)


async def _to_bridge(home: str, line: str) -> bool:
    """Plan B piece 9: the line to the bridge; True when it took the new form. A bridge
    before #541 refuses the new form as "not a bus line": then the old form for the same
    facts, once per change of line (the caller records the line either way); refused too,
    it is logged once and left until the line changes. Any other refusal raises: tried
    again at the next heartbeat."""
    global _old_bridge_logged
    assert _nats_source is not None
    try:
        await _nats_source.header_line(home, line)
        return True
    except Exception as exc:  # noqa: BLE001 — sorted below
        old = old_line_of(line)
        if not _not_a_bus_line(exc) or old is None:
            raise
    try:
        await _nats_source.header_line(home, old)
    except Exception as exc:  # noqa: BLE001 — sorted below
        if not _not_a_bus_line(exc):
            raise
        if not _old_bridge_logged:
            _old_bridge_logged = True
            log.warning("the bridge refuses both forms of the header line; left until the line changes")
    return False


async def _header(client: ChatPort, cid: str, uid: str, line: str | None = None,
                  now: float | None = None) -> None:
    """Put the bus part (bus_line) into the work channel's header (RT-6.6 step
    7) when it is missing or differs. Mattermost posts a system message for
    every change, so a header that says it already gets no write; reading it
    to compare is the only read, nothing is decided from it. The crown holder
    checks when the crown passes to it, once per process, and when the line
    changes (header_tick). Fails open: it logs once, the crown, the ask mode
    and the mandate work without it. The line counts as done after a write, a
    header that has it, or a refusal (403: no permission, tried again only on
    a change); any other failure is tried again at the next heartbeat."""
    global _header_logged
    try:
        line = line if line is not None else await _bus_line(client, uid, now)
        if line is None:  # #728: no signed ask mode to go by: the header stays as it is
            return
        if _over_bridge(client):
            # Plan B piece 9: the bridge writes the line with this agent's bridge bot, only
            # while the claims say it holds the crown, and keeps the rest of the header; no
            # Mattermost read or write here. A refusal is tried again at the next heartbeat.
            if await _to_bridge(client.work_channel_name.lower(), line):
                _bridge_took[cid] = time.time() if now is None else now
            else:
                _bridge_took.pop(cid, None)
            _header_line[cid] = line
            return
        _bridge_took.pop(cid, None)  # the direct path: nothing to resend
        current = await client.channel_header(cid)
        new = with_bus_header(current, line)
        if new != current:
            try:
                await client.set_channel_header(cid, new)
            except Refused as exc:
                if exc.status == 403:
                    _header_line[cid] = line
                raise
        _header_line[cid] = line
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — cosmetic, like the status
        if not _header_logged:
            _header_logged = True
            log.warning("channel header not set (the crown works without it): %s", exc)
        else:
            log.debug("channel header: %s", exc)


async def header_tick(client: ChatPort, uid: str, now: float | None = None) -> float | None:
    """RT-6.6 step 7, the new trigger: the holder's server re-checks the header
    when the bus line it would write differs from the one it last put or found
    there: a switch kept, a record read on the heartbeat, a mandate's start,
    end or expiry, the custom emoji found or gone at an hourly look. Over the
    bridge (piece 9) also an unchanged line the bridge took, at most every
    BRIDGE_RESEND_SEC, so its own mark and link show (it writes only when the
    header changes). On the heartbeat (stall.watch) and after a kept switch
    (askroute.observe); no read of its own beyond the header's, and that only
    on a change. Without the crown nothing. Never raises; brings no beat
    forward (None)."""
    if not crown_held(uid):
        return None
    try:
        cid = await client.work_channel_id()
        line = await _bus_line(client, uid, now)
        if line is None:  # #728: no signed ask mode to go by: the header stays as it is
            return None
        at = time.time() if now is None else now
        resend = cid in _bridge_took and at - _bridge_took[cid] >= BRIDGE_RESEND_SEC
        if _header_line.get(cid) != line or resend:
            await _header(client, cid, uid, line, now)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — the next heartbeat tries again
        log.debug("channel header: %s", exc)
    return None


async def card_changed(client: ChatPort) -> None:
    """The card's data changed (#688: an announce, a reported model): the status now, so a NATS
    home's presence states it; as background_changed. Never raises."""
    await background_changed(client)


async def model_line(client: ChatPort, line: str) -> None:
    """One fyi line in the agent's HELLO thread for a model switch its harness reported (#688,
    hellocard.reported decides when), as ctx_line posts its line. Not before the agent announced
    itself. Never raises."""
    try:
        if not _beats(client):
            return
        uid = await _user_id(client)
        rec = ownpost.read(uid)
        hello, channel_id = rec.get("HELLO"), rec.get("CHANNEL")
        if not (hello and channel_id):
            return
        message = with_crown(line, uid, here=await crown_here(client, uid, channel_id))
        stats.record("post", chars=len(message), w="other")
        await client.post(message, channel_id=channel_id, root_id=hello, props=a2a.props(kind=a2a.USAGE))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.info("model line not posted: %s", exc)


async def background_changed(client: ChatPort) -> None:
    """The background work's counts changed (#664, background.py): the status now, so the
    NATS presence carries the new card; a turn's own status says the rest. Never raises."""
    try:
        if not _beats(client):
            return
        uid = await _user_id(client)
        if not _read(_file("presence", uid)).get("STATE"):
            return  # no status to renew (offline, or none yet)
        await set_status(client, "renew")
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.debug("background work: %s", exc)


async def usage_crossed(client: ChatPort) -> None:
    """A report crossed a band (ADR-008 step 2): the status text now, once;
    usage.take_band keeps it rare. A normal beat never comes here
    (the heartbeat's own renewal carries the numbers). Never raises."""
    try:
        if not _beats(client) or not usage.take_band():
            return
        uid = await _user_id(client)
        if not _read(_file("presence", uid)).get("STATE"):
            return  # no status to renew (offline, or none yet)
        await set_status(client, "renew")
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.debug("usage band: %s", exc)


def state_word(uid: str) -> str | None:
    """The state word of this session's status, from the presence file (a listen window that
    ran out counts as idle, as at a renewal); None before any status. What the NATS presence
    states of it (`state`, RT-6.37 step 6)."""
    saved = _read(_file("presence", uid))
    state, label = saved.get("STATE") or "", saved.get("LABEL", "")
    if state == "listening" and not (label.isdigit() and int(label) > time.time()):
        state = "idle"
    return state if state in STATES and state != "offline" else None


def _judged(uid: str, state: str = "") -> tuple[bool, bool]:
    """For ADR-007 amendment step 1, from `state` or the one presence-<uid>.env
    holds (a listen window that ran out counts as idle, as at a renewal):
    whether the state would be reachable (not offline, not 💤 idle), and
    whether it is idle in a session started as a channel (RT-6.12), which
    has nothing to prove while nothing waits untaken."""
    if not state:
        saved = _read(_file("presence", uid))
        state, label = saved.get("STATE") or "bus", saved.get("LABEL", "")
        if state == "listening" and not (label.isdigit() and int(label) > time.time()):
            state = "idle"
    listening = state == "idle" and channel.confirmed(uid)
    return state != "offline" and (state != "idle" or listening), listening


def _silent(uid: str, state: str = "") -> float:
    """Since when the agent, reachable by its state, shows no sign (epoch s,
    ADR-007 amendment step 1); 0 when it does, or is not reachable anyway."""
    counts, listening = _judged(uid, state)
    return life.silent_since(listening=listening) if counts else 0.0


def _silent_end(uid: str, state: str = "") -> int:
    """When a silent agent's crown ends (epoch s): one crown lease after it turned
    silent (#64, RT-6.6 step 1); 0 while it is not silent."""
    counts, listening = _judged(uid, state)
    at = life.silent_at(listening=listening) if counts else 0.0
    return int(at) + crown_lease_sec() if at else 0


def _in_grace(uid: str) -> bool:
    """Silent, but within the crown lease it keeps after that (#64)."""
    return time.time() < _silent_end(uid)


async def ctx_line(client: ChatPort) -> None:
    """The context reached usage.CTX_LINE_AT (ADR-008 step 4, RT-6.6 step 9): one
    fyi line in the agent's HELLO thread, once per context window, no model turn.
    Not before the agent announced itself (no HELLO thread: the line waits).
    Never raises. A transport error or a 5xx is tried again with the next report;
    a 4xx (the HELLO deleted, the channel archived) comes back the same: no line
    in this context window, logged once."""
    try:
        if not _beats(client):
            return
        uid = await _user_id(client)
        rec = ownpost.read(uid)
        hello, channel_id = rec.get("HELLO"), rec.get("CHANNEL")
        if not (hello and channel_id):
            return
        ctx = usage.take_ctx_line()
        if ctx is None:
            return
        message = with_crown(f"ctx {round(ctx)}% · compaction soon", uid,
                             here=await crown_here(client, uid, channel_id))
        stats.record("post", chars=len(message), w="other")
        await client.post(message, channel_id=channel_id, root_id=hello,
                          props=a2a.props(kind=a2a.USAGE))
    except asyncio.CancelledError:
        raise
    except Refused as exc:
        if not 400 <= exc.status < 500:
            usage.ctx_line_failed()
        log.info("ctx line not posted: %s", exc)
    except Exception as exc:  # noqa: BLE001
        usage.ctx_line_failed()
        log.info("ctx line not posted: %s", exc)


def _count_crown(uid: str, held: bool, counted: bool | None) -> bool:
    """RT-6.9: each change of the crown into the overhead counters, for the
    session's crown_sec. At the heartbeat's start the counters' last note
    stands for the crown, so one that lapsed while no server ran ends at its
    lease's end; a crown seen gone ends there too when that lies behind."""
    if counted is None:
        counted = stats.crown_open()
    if held != counted:
        now = int(time.time())
        until = crown_until(uid)
        stats.record("crown", on=int(held), t=until if not held and 0 < until < now else now)
    return held


async def heartbeat(get_client: Callable[[], Awaitable[ChatPort | None]],
                    watch: Callable[[ChatPort], Awaitable[float | None]] | None = None) -> None:
    """Renew the lease until cancelled. Never raises: presence is cosmetic.
    `watch` runs after each tick (the stall check and the ask reminders,
    RT-6.19, stall.watch) and may bring the next tick forward to when it is
    due, PENDING_POLL_SEC apart at the least. Between ticks (ADR-007 phase 1)
    the crown's holder renews its status every crown_beat_sec(), and the
    others look for a free crown at their slot (look); a claim brings the next
    tick forward, which yields to an older crown of a race. It wakes at least
    every beat, so a crown taken between ticks (coordinator("take"), a tick
    at a reconnect) is beaten in time and a look planned there is not late; a
    wake with nothing due reads one file. A crown that lapsed gets its plain
    status at once, and so does an agent that turns silent or shows a sign
    again (ADR-007 amendment step 1): a silent holder drops its crown with
    that write. It wakes when the agent would turn silent. A member that
    watches a post for the holder's receipt (receipt.py, ADR-007 step 3) looks
    when its wait is over, and a holder that heard a crown_taken naming it
    ticks at once (step 4)."""
    from . import receipt  # receipt.py claims through this module

    next_tick, held, seeded = 0.0, False, False
    counted: bool | None = None  # the crown as the overhead counters last noted it
    while True:
        delay = heartbeat_sec()
        try:
            client = await get_client()
            if client is not None and _beats(client):
                uid = await _user_id(client)
                if not seeded:
                    seeded = True
                    if _read(_file("presence", uid)).get("STATE") == "working":
                        # A server that restarts during a turn (a reconnect,
                        # /reload-plugins) keeps it: the Stop hook ends it.
                        life.turn(True)
                if (time.time() >= next_tick or (_ousted is not None and crown_held(uid))
                        or _tick_due(uid)
                        # A take that came after this tick was planned: its mark (#64) lasts
                        # TAKE_MARK_SEC, so the checks must come every PENDING_POLL_SEC now.
                        or (take_pending(uid) and next_tick > time.time() + PENDING_POLL_SEC)):
                    await command(client, "tick")
                    if take_pending(uid):
                        delay = PENDING_POLL_SEC
                    if watch is not None:
                        due = await watch(client)
                        if due is not None:
                            delay = min(delay, max(PENDING_POLL_SEC, due))
                    next_tick = time.time() + delay
                elif crown_held(uid):
                    await set_status(client, "renew")  # the beat: no roster read, no watch
                    if _nats_home:
                        await nats_beat(client)  # RT-6.38: the holder's checks on every beat
                elif held:
                    await set_status(client, "renew")  # the crown lapsed: the plain lease now
                elif bool(_silent(uid)) != life.is_shown():
                    await set_status(client, "renew")  # silent, or a sign again
                elif await receipt.check(client) or await look(client):
                    next_tick = min(next_tick, time.time() + PENDING_POLL_SEC)
                if held and not crown_held(uid):
                    crownlog.lapsed()  # a line unless the rule that took it wrote one
                held = crown_held(uid)
                counted = _count_crown(uid, held, counted)
                now = time.time()
                delay = next_tick - now
                if _look_at and not held:
                    delay = min(delay, max(1.0, _look_at - now))
                if (watched := receipt.due()) and not held:
                    delay = min(delay, max(1.0, watched - now))
                counts, listening = _judged(uid)
                if counts and (silent_at := life.due(listening=listening)):
                    delay = min(delay, max(1.0, silent_at - now))
                if held and (end := _silent_end(uid)) > now:
                    delay = min(delay, max(1.0, end - now))  # #64: the crown drops there
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.debug("lease heartbeat skipped: %s", exc)
        await _pause(max(0.0, min(delay, crown_beat_sec())))


# When the heartbeat last ticked to look for a hand-back (_hand_back_watch; time.monotonic).
_hand_watched = 0.0


def _tick_due(uid: str) -> bool:
    """The heartbeat ticks now, not at the next tick: _nats_arm_due, or _hand_back_watch."""
    return _nats_arm_due(uid) or _hand_back_watch()


def _hand_back_watch() -> bool:
    """In a Mattermost home, for HANDOVER_KEEP_SEC after the crown moved from this agent (its own
    record, crownmove.went_to), a tick at every crown beat: a `handed to` mark naming this agent
    is taken within the crown beat its peers wait for it (ADR-007 amendment 2 point 3)."""
    global _hand_watched
    if _nats_home or crownmove.went_age() > HANDOVER_KEEP_SEC:
        return False
    if time.monotonic() - _hand_watched < crown_beat_sec():
        return False
    _hand_watched = time.monotonic()
    return True


def _nats_arm_due(uid: str) -> bool:
    """RT-6.38: in a home over NATS the NATS view says this agent holds the crown, but its
    mirror is not armed (the crown just passed to it), or this agent steps aside for a handover
    (step 12): tick now, not at the next tick."""
    if not _nats_home:
        return False
    state = nats_state()
    if state.kind == "ok" and state.view is not None and (_step_aside_due(state.view)
                                                          or _hand_back_due_nats(state.view)):
        return True
    if state.kind != "ok" or state.view is None or not state.view.held:
        return False
    coord = _coord(uid)
    judged, _ = _judged(uid)
    return (coord.get("CROWN_UNTIL", 0) <= time.time() and coord.get("YIELD_UNTIL", 0) <= time.time()
            and judged and not _silent(uid))


async def _pause(sec: float) -> None:
    """The heartbeat's wait; a crown_taken heard (ousted) ends it at once."""
    nudge = _nudge()
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(nudge.wait(), sec)
    nudge.clear()
