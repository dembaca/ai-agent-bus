"""Mandate for a role (RT-6.26 in docs/arc42/06-runtime-view.md; ADR-006 phase 1).

A trusted human pins a post in a home whose first line is
`mandate: 👑 of ~<home> [until <YYYY-MM-DD>]` (any case, in backticks too):
in this home the holder of the crown of ~<home> gives tasks and priorities
for them. The pin only finds the post; its author's account id decides,
against this session's own trusted humans (ADR-001). Never a webhook's,
a bot's or an agent's post, never a reply (step 2).

With the registrar's keys pinned (CB_RECORD_SIGNERS, ADR-006 phase 2, step 8)
only the signed record counts, which the home's owner sets in the console since
0.115.0 (the Homes page, ADR-029; earlier `/agent-mandate`): a pinned post mandates nothing, and the
coordinator's server answers a trusted human's one with how it is set (observe).
Without pinned keys, as follows.

Records only (plan B gate 6 PR 2b, step 10): in a home with plan B pieces 4 and 5 on
(records_only) only the signed record counts, also without pinned keys (then none holds),
the pinned posts are never read, and the holder is the NATS name that holds the home's own
crown (lease.nats_state); for another home's crown the bridge's signed crown record of that
home names it (gate 6 PR 2c: read from CB_RECORDS_URL, cached CROWN_CACHE_SEC, never the chat).
While a session configured over NATS does not know the switches (switches is None) no
mandate holds and nothing is read or kept as read; a plain Mattermost session keeps the old path.

Each server reads its home's pinned posts at its first look and then every
REFRESH_SEC on the heartbeat (stall.watch), one read each, kept in memory;
a failed read keeps the last good one, which still ends at its expiry. The
newest qualifying post wins, by its time: its last edit, else its creation.
It ends DEFAULT_DAYS after that time; `until` (the start of that day, UTC)
never later than MAX_DAYS after it. Deleted, edited away or unpinned, it is
gone at the next read; pinned again before its expiry, it is back (step 3).

The role resolves when an event arrives (judge, step 4): the live 👑 of
~<home> (lease.coordinator_of; where that home cannot be read, the
ambassador's status in this home's roster), and only a peer whose owner and
trusted humans are all this session's (owners.is_peer, the split active).
Its TASK root in the home, or its reply in a TASK's thread there, posted
within the mandate's time, is marked with the mandate post's id. It approves
nothing: its author stays an agent, never trusted (RT-6.8, RT-6.11).
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from . import a2a, attest, gate, lease, owners, planb, release, stats
from .ids import _ID, NATS_POST
from .model import CrownNotKnown, Mark, NoMandateEndpoint, Post

if TYPE_CHECKING:
    from .port import ChatPort

log = logging.getLogger(__name__)

REFRESH_SEC = 120
# A registrar's record that could not be read again counts for this many
# refresh periods after the last read that went through (step 8); a pinned
# post's last read holds to its expiry (step 1).
STALE_PERIODS = 5
DEFAULT_DAYS, MAX_DAYS = 7, 30
DAY_MS = 86_400_000
TASK = "TASK"
JUDGED_MAX = 5_000  # task roots judged once (step 5); the oldest go first

_LINE = re.compile(rf"`?mandate:\s*{a2a.mandate_crown()}\s+of\s+~([a-z0-9][a-z0-9_-]{{0,63}})"
                   r"(?:\s+until\s+(\S+?))?`?[.!]?", re.I)
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


SIGNED = "registrar"
POST = "post"


@dataclass(frozen=True)
class Mandate:
    post: str      # the mandate post's id; `registrar-<set_at_ms>` for a signed record
    home: str      # the named home: the role is the crown of ~home
    home_id: str   # its channel id at the last read, '' when not found
    by: str        # the trusted human's username
    by_id: str
    at_ms: int     # its last edit, else its creation; a record's set_at_ms
    until_ms: int  # when it ends
    source: str = POST  # POST (a pinned post) or SIGNED (the registrar's record)
    note: str = ""
    origin: str = ""  # "bridge" when the signed record was read from CB_RECORDS_URL (gate 6)

    @property
    def role(self) -> str:
        if self.source == SIGNED:
            return f"coordinator of ~{self.home}"
        return f"{a2a.symbol(Mark.CROWN)} of ~{self.home}"


@dataclass(frozen=True)
class _Read:
    mandate: Mandate | None
    why: str  # why none holds, '' with one
    at: float = 0.0  # when the registrar's record was last read (step 8), 0 for a post


_reads: dict[str, _Read] = {}     # home id -> the last good read
_fetched: dict[str, float] = {}   # home id -> when this process last tried
_judged: dict[str, str] = {}      # TASK root id -> mandate post id, '' none
_noted: set[tuple[str, ...]] = set()


def _note(key: tuple[str, ...], msg: str, *args: object) -> None:
    if key not in _noted:
        _noted.add(key)
        log.info(msg, *args)


def parse(message: str) -> tuple[str, str] | None:
    """The named home (lower case) and the raw `until` ('' none) of a post
    whose first line is a mandate; None for anything else."""
    first = (message or "").strip().split("\n", 1)[0].strip()
    m = _LINE.fullmatch(first)
    return (m[1].lower(), m[2] or "") if m else None


def until_ms(at_ms: int, until: str) -> int | None:
    """When a mandate of that time ends (step 3): DEFAULT_DAYS later, or at
    the start of `until` (UTC), never past MAX_DAYS; None for no date."""
    if not until:
        return at_ms + DEFAULT_DAYS * DAY_MS
    if not _DATE.fullmatch(until):
        return None
    try:
        day = datetime.strptime(until, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return min(int(day.timestamp() * 1000), at_ms + MAX_DAYS * DAY_MS)


def _iso(ms: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(ms / 1000))


def _at(post: Post) -> int:
    return post.edit_at or post.create_at


async def _newest(client: ChatPort, home: str, pinned: Sequence[Post]) -> _Read:
    """Step 2: the newest pinned post that is a mandate by a trusted human of
    this session (by account id), top-level in the home, no webhook's, no
    bot's, no agent's."""
    trusted = await client.trusted_humans()
    if not trusted:
        return _Read(None, "no trusted humans: no mandate counts")
    found = [(p, got) for p in pinned if (got := parse(p.message)) is not None]
    if not found:
        return _Read(None, "none pinned in this home")
    agents = await client.agents({p.user_id for p, _ in found} - {""})
    named = await client.usernames({p.user_id for p, _ in found if p.user_id in trusted})
    ok: list[tuple[Post, tuple[str, str], str]] = []
    for p, got in found:
        who = trusted.get(p.user_id) or named.get(p.user_id, "")
        if (p.channel_id != home or p.root_id or p.type or p.from_webhook or p.delete_at
                or p.user_id not in trusted or p.user_id in agents or not who
                or await client.bots_named({who})):
            _note(("ignored", p.id), "mandate post %s ignored: not a trusted human's "
                  "top-level post in the home", p.id)
            continue
        ok.append((p, got, who))
    if not ok:
        return _Read(None, "no pinned mandate by a trusted human of this session")
    p, (name, until), who = max(ok, key=lambda o: _at(o[0]))
    end = until_ms(_at(p), until)
    if end is None:
        _note(("until", p.id), "mandate post %s: until %r is no date: none holds", p.id, until)
        return _Read(None, f"mandate post {p.id}: until is no date")
    try:
        home_id = await client.get_channel_id(name)
    except Exception as exc:  # noqa: BLE001 — a renamed or missing home: no holder
        _note(("home", name), "mandate: ~%s not found, nobody holds its crown: %s", name, exc)
        home_id = ""
    return _Read(Mandate(post=p.id, home=name, home_id=home_id, by=who, by_id=p.user_id,
                         at_ms=_at(p), until_ms=end), "")


NO_KEYS = ("no valid signing key in CB_RECORD_SIGNERS (unset or broken) and records only in this home: "
           "a pinned post mandates nothing, so none holds")
OTHER_HOME = ("the crown of ~{home} is another home's: its holder is known here only from the "
              "bridge's signed crown record, and CB_RECORDS_URL is not set or CB_RECORD_SIGNERS "
              "holds no valid key")
CROWN_NONE = "the bridge has no crown record for ~{home}: its holder is not known here"
CROWN_NOT_KNOWN = ("the bridge does not know the crown of ~{home} yet (it has not read the crown "
                   "claims): no holder")
CROWN_NOT_READ = "the bridge's crown record for ~{home} was not read ({why}): no holder"
CROWN_REFUSED = "the bridge's crown record for ~{home} was refused ({why}): no holder"
# Another home's crown by its record and the home's own rule (lease.standing, #390 point 6):
CROWN_FOREIGN = ("the home ~{home} has an agent of a foreign owner circle among its crown's "
                 "candidates: no holder")
CROWN_CUT = ("the bridge's crown record of ~{home} lists only the first {max} candidates, and "
             "the home's rule needs them all: no holder")
CROWN_UNBOUND = ("this session has no owner beside an agent with an owner among the crown's "
                 "candidates of ~{home}: no holder")
CROWN_UNREADABLE = ("an owner among the crown's candidates of ~{home}, or this session's own, is "
                    "not readable: no holder")
CROWN_OWNER_DIFFERS = ("the owner of {name} as this session reads it is not the one the bridge's "
                       "crown record of ~{home} names: no holder")
CROWN_NOT_SYNCED = ("this session's bus is not synced ({why}): the crown of ~{home} is not judged "
                    "here, no holder")
CROWN_CACHE_SEC = 30  # a crown record read is kept at most this long; it lives 120 s
CROWN_RETRY_SEC = 5  # a failed read (not known yet, unreadable) is tried again after this
NOT_KNOWN_YET = "not known yet"
_crowns: dict[str, tuple[float, str | None, str]] = {}  # home id -> (read at, JWS or None, why not read)


NOT_KNOWN = ("the plan B switches of this home are not known (not read yet, or their record "
             "went stale): no mandate until they are")
PIECES = (4, 5)


def switches(client: ChatPort) -> bool | None:
    """Step 10 (plan B gate 6 PR 2b): True when this session's home has plan B pieces 4 and 5
    on (records only: only the signed record mandates, no pinned post is read and the holder is
    a NATS name), False for the old path, None while they are not known. The session's home
    decides, also for a guest's read (as piece 4 does, nats_port._piece4). Not known: the
    client has a NATS port (compose.nats_port_of: a home configured over NATS) and no switch
    source is attached or it has not read the records yet (planb.known: its bus not started,
    waiting for the login, failed, between retries, stopped, not synced); or a source is
    attached and holds a record naming both pieces that went stale (planb.undecided); or the
    home's name cannot be read while a source is expected. A client without a NATS port (a
    plain Mattermost session) takes the old path, unchanged. CB_PLANB_TEST (tests only) stands
    in for the records when it names both pieces (planb.forced)."""
    from .compose import nats_port_of

    expected = False
    try:
        expected = nats_port_of(client) is not None
        if expected and not planb.forced(PIECES) and not (planb.attached() and planb.known()):
            return None
        home = client.work_channel_name.strip().lstrip("~").lower()
        if home and planb.undecided(home, PIECES):
            return None
        return bool(home) and all(planb.on(p, home) for p in PIECES)
    except Exception as exc:  # noqa: BLE001 — in doubt: not known where a source is expected
        log.info("mandate: the plan B switches were not read (%s)", type(exc).__name__)
        return None if expected or planb.attached() else False


def records_only(client: ChatPort) -> bool:
    """Step 10: whether records only hold in this session's home (switches is True)."""
    return switches(client) is True


def signed() -> bool:
    """Whether the registrar's keys are pinned (CB_RECORD_SIGNERS): then only
    its signed record mandates (step 8), else a trusted human's pinned post."""
    return attest.configured()


async def _signed(client: ChatPort, home: str, old: _Read | None, now: float,
                  own: str = "", only: bool = False) -> _Read | None:
    """Step 8: the registrar's record of the home, verified against the pinned
    keys. A record set by a trusted human of this session (by id: authority from
    trust, ADR-001) is the mandate; none set (404, also after `off`) means none;
    one set by someone else, none. None keeps the last good read: a failed fetch,
    a record that does not verify, one older than the kept."""
    origin = "bridge" if release.records_configured() else ""  # where this read goes (gate 6)
    try:
        token = await client.mandate_record(home)
    except NoMandateEndpoint:
        _note(("endpoint", home), "mandate: %s has no mandate endpoint (a 404 without `no mandate "
              "set`: older than 0.6.0?): the last record holds for a while", release.records_signer())
        return None
    except Exception as exc:  # noqa: BLE001 — the last good read holds, for a while
        log.info("mandate: %s's record not read: %s", release.records_signer(), exc)
        return None
    if token is None:
        return _Read(None, "none set in the console (the registrar's keys are pinned: "
                           "a pinned post mandates nothing)", at=now)
    record, why = attest.verify_mandate(token, attest.pinned(), channel_id=home)
    if record is None:
        _note(("refused", home, why), "mandate: %s's record for %s refused: %s", release.records_signer(), home,
              why)
        return None
    trusted = await client.trusted_humans()
    if not trusted:
        return _Read(None, "no trusted humans: no mandate counts", at=now)
    if record.set_by_id not in trusted:
        _note(("untrusted", home, record.set_by_id, str(record.set_at_ms)),
              "mandate by %s ignored: not a trusted human of this session", record.set_by)
        return _Read(None, f"set by {record.set_by}, not a trusted human of this session",
                     at=now)
    if (old is not None and old.mandate is not None and old.mandate.source == SIGNED
            and old.mandate.at_ms > record.set_at_ms):
        return None  # older than the kept record: a replay (it does not renew the kept one)
    end = until_ms(record.set_at_ms, record.until)
    if end is None:  # the record's shape allows a date that is none, `2026-13-01`
        _note(("until", home, record.until), "mandate record: until %r is no date", record.until)
        return _Read(None, f"mandate record: until {record.until!r} is no date", at=now)
    if only:
        # Step 10: no channel read; this session's own home by its name, another by its id.
        name = (client.work_channel_name.strip().lstrip("~").lower()
                if own and record.home == own else record.home_name or record.home)
    else:
        try:
            name = (await client.get_channel(record.home)).name
        except Exception as exc:  # noqa: BLE001 — not readable: the id names it
            _note(("home", record.home), "mandate: the home %s not read: %s",
                  record.home, exc)
            name = record.home
    return _Read(Mandate(post=f"registrar-{record.set_at_ms}", home=name,
                         home_id=record.home, by=record.set_by, by_id=record.set_by_id,
                         at_ms=record.set_at_ms, until_ms=end, source=SIGNED,
                         note=record.note, origin=origin), "", at=now)


async def refresh(client: ChatPort, now: float | None = None, channel: str = "") -> bool:
    """Read the home's mandate once (`channel`: a guest channel's, step 9): the
    registrar's record with keys pinned, else its pinned posts, and keep it (or
    why none holds). Whether the read went through; never raises: a failed one
    keeps the last good result, which still ends at its expiry."""
    now = time.time() if now is None else now
    only = switches(client)
    if only is None:  # step 10: nothing is read and nothing kept as read until they are known
        _note(("not-known",), "mandate: %s", NOT_KNOWN)
        return False
    try:
        home = channel or await client.work_channel_id()
    except Exception as exc:  # noqa: BLE001 — no home: no mandate
        log.info("mandate: no home: %s", exc)
        return False
    _fetched[home] = now
    old = _reads.get(home)
    try:
        if signed():
            got = await _signed(client, home, old, now, "" if channel else home, only)
        elif only:  # step 10: no pinned post is read, none holds
            got = _Read(None, NO_KEYS, at=now)
        else:
            got = await _newest(client, home, await client.pinned_posts(home))
    except Exception as exc:  # noqa: BLE001 — the last good read holds, to its expiry
        log.info("mandate: not read: %s", exc)
        return False
    if got is None:
        return False
    _reads[home] = got
    m = got.mandate
    if m is not None and (old is None or old.mandate != m):
        log.info("mandate %s by %s (post %s) until %s", m.role, m.by, m.post, _iso(m.until_ms))
    elif m is None and old is not None and old.mandate is not None:
        log.info("mandate %s ended: %s", old.mandate.role, got.why)
    return True


async def current(client: ChatPort, now: float | None = None,
                  channel: str = "") -> tuple[Mandate | None, str]:
    """The home's mandate now (`channel`: a guest channel's, step 9), read at
    the first look; else (None, why). An expired one counts as none, logged once."""
    return await _current(client, now, channel, switches(client))


async def _current(client: ChatPort, now: float | None, channel: str,
                   only: bool | None) -> tuple[Mandate | None, str]:
    """current with the switches read once by the caller (`only`, switches)."""
    now = time.time() if now is None else now
    if only is None:  # step 10: none holds, and no Mattermost call is made, until they are known
        return None, NOT_KNOWN
    try:
        home = channel or await client.work_channel_id()
    except Exception as exc:  # noqa: BLE001 — no home: no mandate
        return None, f"no home: {exc}"
    if home not in _fetched:
        await refresh(client, now, channel)
    got = _reads.get(home)
    if got is None:
        return None, "the home's pinned posts not read yet"
    m = got.mandate
    if m is None:
        return None, got.why
    if m.source == POST and only:
        return None, NO_KEYS  # step 10: a post read before the switches came on counts nothing
    if now * 1000 >= m.until_ms:
        _note(("expired", m.post, str(m.until_ms)), "mandate %s by %s (post %s) expired at %s",
              m.role, m.by, m.post, _iso(m.until_ms))
        return None, f"mandate post {m.post} expired at {_iso(m.until_ms)}"
    if m.source == SIGNED and now - got.at > STALE_PERIODS * REFRESH_SEC:
        # Named by where the kept record was read (gate 6), not by the setting now.
        signer = "the bridge" if m.origin == "bridge" else "the registrar"
        _note(("stale", m.post, str(got.at)), "mandate %s by %s: %s's record was not "
              "read for %d min: none holds until it is", m.role, m.by, signer, int((now - got.at) // 60))
        return None, (f"{signer}'s record was not read for "
                      f"{int((now - got.at) // 60)} min: none holds until it is")
    return m, ""


async def held(client: ChatPort, now: float | None = None) -> tuple[list[dict[str, str]], set[str]]:
    """Step 9, the holder's side: the guest channels (`id`, `name`) where a
    mandate names this session's own home, so its coordinator watches them
    (stall.check). Each guest's record is read as that home's server reads its
    own (refresh, REFRESH_SEC apart, kept in memory) and counts under the same
    rules: verified, set by a trusted human of this session, not expired. A
    guest whose mandate names another home, or none, is left out. Second: the
    guests not judged this time (a read that failed, a record gone stale, an
    error): the caller keeps what it knows of them. Raises when the guest
    channels cannot be listed at all (then nothing is judged)."""
    now = time.time() if now is None else now
    try:
        home_id = await client.work_channel_id()
        mine = client.work_channel_name.lower()
        ids = sorted(await client.guest_channel_ids())
    except Exception as exc:
        log.info("mandate: guest channels not read: %s", exc)
        raise
    out: list[dict[str, str]] = []
    unsure: set[str] = set()
    only = switches(client)
    for cid in ids:
        if cid == home_id:
            continue
        if only is None:  # step 10: the switches not known: no guest is judged, each is kept
            unsure.add(cid)
            continue
        try:
            fetched = _fetched.get(cid)
            if fetched is None or now - fetched >= REFRESH_SEC:
                await refresh(client, now, cid)
            got = _reads.get(cid)
            if got is None or (got.mandate is not None and got.mandate.source == SIGNED
                               and now - got.at > STALE_PERIODS * REFRESH_SEC):
                unsure.add(cid)  # never read, or the registrar's record gone stale
                continue
            m, _ = await current(client, now, cid)
            if m is None or not (m.home_id == home_id or (not m.home_id and m.home.lower() == mine)):
                continue
            out.append({"id": cid, "name": (await client.get_channel(cid)).name or cid})
        except Exception as exc:  # noqa: BLE001 — that guest is not judged this time
            log.info("mandate: guest %s not judged: %s", cid, exc)
            unsure.add(cid)
    return out, unsure


async def holder(client: ChatPort, m: Mandate, only: bool | None = None,
                 now: float | None = None) -> tuple[str, str]:
    """Step 4: the username of the live 👑 of ~<home> and '' or why there is
    none: lease.coordinator_of over that home; where it cannot be read, the
    ambassador of ~<home> in this home's roster (its own status). `only`: the switches as
    the caller read them (switches), so one judgement never mixes the two paths; read here
    when not given."""
    if not m.home_id:
        return "", f"~{m.home} not found"
    if only is None:
        only = switches(client)
        if only is None:
            return "", NOT_KNOWN
    if only:
        name, why, _ = await _nats_holder(client, m, now)
        return name, why
    try:
        name = await lease.coordinator_of(client, m.home_id)
    except Exception as exc:  # noqa: BLE001 — that home unreadable: the status counts
        log.info("mandate: ~%s not read, its holder from the roster here: %s", m.home, exc)
        name = next((r.username for r in await lease.roster(client) if r.crown_of == m.home), "")
    return name, "" if name else f"the crown of ~{m.home} is not held"


async def _nats_holder(client: ChatPort, m: Mandate,
                       now: float | None = None) -> tuple[str, str, str | None]:
    """Step 10: the NATS name that holds the crown of the mandate's home, why there is none,
    and the owner anchor the bridge's crown record names (None for this session's own home).
    This home's own crown: the view `coordinator("who")` answers from (RT-6.38). Another
    home's: the bridge's signed crown record of it (gate 6 PR 2c, _crown); without
    CB_RECORDS_URL or pinned keys none (OTHER_HOME), and the holder is the one the home's own
    rule gives for the record's candidates (_record_holder)."""
    if m.home_id != await client.work_channel_id():
        record, why = await _crown(client, m, time.time() if now is None else now)
        if record is None:
            return "", why, None
        return await _record_holder(client, m, record)
    state = lease.nats_state()
    if state.view is None:
        return "", f"the crown of ~{m.home} over NATS is not known ({state.why or state.kind})", None
    if state.view.awaited:
        # #618: a taker a release named holds the view before its take lands, but not the crown:
        # its TASKs carry no mandate until it takes (an ordinary request meanwhile)
        return "", f"the crown of ~{m.home} is being handed to {state.view.awaited}: not taken yet", None
    name = state.view.holder
    return name, "" if name else f"the crown of ~{m.home} is not held", None


async def _record_holder(client: ChatPort, m: Mandate,
                         record: attest.CrownRecord) -> tuple[str, str, str | None]:
    """Step 10, the owner's decision of 2026-11-29 on #390 point 6: the holder of another
    home's crown is the one that home's own sessions elect, `lease.standing` itself (RT-6.38
    step 4) over the record's candidates in their order, with this session's trust in place
    of theirs (its trusted humans in doubt, owners.names_in_doubt as lease._election reads
    them; its own owner; its own anchors, client.own_anchors, None when unreadable, which
    makes every agent compared by anchor foreign as it does there). As the home's own view,
    it judges only while this session's bus is synced (lease.nats_state ok, else
    CROWN_NOT_SYNCED). Each candidate's owner is this session's own read of it
    (owners.known; None: CROWN_UNREADABLE), cross-checked with the record's: where one says
    it has an owner and the other none, or, compared by anchor, the anchors differ, no holder
    (CROWN_OWNER_DIFFERS); owner-less on both sides it is skipped as lease does (owner-less
    agents stand only where nobody has one). So one agent of a
    foreign owner circle among the candidates means no holder (CROWN_FOREIGN), wherever it
    stands in the list. A cut list (`truncated`) gives no holder (CROWN_CUT) whenever the
    rule would read past the cut, which is whenever the owner split is on and the visible
    part does not already give nobody. The holder still passes _nats_peer at its use."""
    if not record.candidates:
        return "", f"the crown of ~{m.home} is not held", None
    state = lease.nats_state()
    if state.kind != "ok" or state.view is None:
        return "", CROWN_NOT_SYNCED.format(why=state.why or state.kind, home=m.home), None
    names, me = await owners.names_in_doubt(client)
    order = [c.name for c in record.candidates]
    agents: dict[str, owners.Owner | None] = {}
    for c in record.candidates:
        agent = await owners.known(client, c.name) if names else None
        if agent is not None and (bool(agent.owner) != bool(c.owner)
                                  or (agent.by_anchor and agent.owner != c.owner)):
            return "", CROWN_OWNER_DIFFERS.format(name=c.name, home=m.home), None
        agents[c.name] = agent
    if names and me and me not in agents:
        agents[me] = await owners.known(client, me)
    try:
        anchors = await client.own_anchors() if names else None
    except Exception as exc:  # noqa: BLE001 — in doubt: none, so foreign (owners._anchors)
        log.info("mandate: my own anchors are not readable: %s", exc)
        anchors = None
    election = lease.standing(order, me, names, agents, anchors)
    if not election.ids:
        if any(a is None for a in agents.values()):
            return "", CROWN_UNREADABLE.format(home=m.home), None
        if election.unbound:
            return "", CROWN_UNBOUND.format(home=m.home), None
        return "", CROWN_FOREIGN.format(home=m.home), None
    if record.truncated and names:
        return "", CROWN_CUT.format(home=m.home, max=attest.CROWN_MAX_CANDIDATES), None
    name = election.ids[0]
    return name, "", next(c.owner for c in record.candidates if c.name == name)


async def _crown(client: ChatPort, m: Mandate, now: float) -> tuple[attest.CrownRecord | None, str]:
    """Step 10: the bridge's crown record of another home (m.home_id), verified against the
    pinned keys for that home, or why none counts. Read from CB_RECORDS_URL only (a refused
    setting reads nothing, as the other records), never from the chat; a read is kept
    CROWN_CACHE_SEC, a failed one (the bridge's 503 `not known yet` included, which is no
    `nobody`) CROWN_RETRY_SEC, and the kept token is verified again at every use, so a record
    that expires counts nothing from then on."""
    keys = attest.pinned()
    if not keys or not release.records_configured():
        return None, OTHER_HOME.format(home=m.home)
    got = _crowns.get(m.home_id)
    if got is None or not 0 <= now - got[0] < (CROWN_RETRY_SEC if got[2] else CROWN_CACHE_SEC):
        try:
            got = (now, await client.crown_record(m.home_id), "")
        except CrownNotKnown:  # the bridge's 503: unknown, never `nobody`
            got = (now, None, NOT_KNOWN_YET)
        except Exception as exc:  # noqa: BLE001 — not read: no holder until the next read
            log.info("mandate: the bridge's crown record of %s not read: %s", m.home_id, exc)
            got = (now, None, type(exc).__name__)
        _crowns[m.home_id] = got
        while len(_crowns) > JUDGED_MAX:
            _crowns.pop(next(iter(_crowns)))
    _, token, failed = got
    if failed == NOT_KNOWN_YET:
        return None, CROWN_NOT_KNOWN.format(home=m.home)
    if failed:
        return None, CROWN_NOT_READ.format(home=m.home, why=failed)
    if token is None:
        return None, CROWN_NONE.format(home=m.home)
    record, why = attest.verify_crown(token, keys, channel_id=m.home_id, now=now)
    if record is None:
        _note(("crown-refused", m.home_id, why), "mandate: the bridge's crown record for %s "
              "refused: %s", m.home_id, why)
        return None, CROWN_REFUSED.format(home=m.home, why=why)
    return record, ""


async def _nats_peer(client: ChatPort, name: str, owner: str | None) -> bool:
    """Step 10: the NATS holder is a peer by this session's own check (owners.peer, never the
    record's word); for another home's crown its owner anchor, where the agent is compared by
    anchor, must also be the one the bridge's crown record names, and a record that names no
    owner ('': none provable) names no peer."""
    if owner is not None and not owner:
        return False
    if not await _peer(client, name):
        return False
    if owner is None:
        return True
    agent = await owners.known(client, name)
    return agent is not None and (not agent.by_anchor or agent.owner == owner)


async def _peer(client: ChatPort, user_id: str) -> bool:
    """The holder is a peer (ADR-001): owners.peer."""
    return await owners.peer(client, user_id)


async def _in_task(client: ChatPort, post: Post, home: str) -> bool:
    """A TASK root, or a reply in the thread of a TASK root in the home that
    is a task (by a trusted human or a peer, RT-6.14 step 3)."""
    if not post.root_id:
        return post.kind == TASK
    root = next((q for q in (await client.thread(post.root_id)).posts if q.id == post.root_id),
                None)
    if (root is None or root.root_id or root.kind != TASK or root.channel_id != home
            or root.delete_at):
        return False
    return (await gate.author_classes(client, [root]))[0] in (gate.TRUSTED, gate.AGENT)


async def _judge(client: ChatPort, posts: Sequence[Post], now: float) -> dict[str, tuple[str, str]]:
    only = switches(client)  # read once: holder and the filter below take the same path
    if only is None:
        return {}
    m, _ = await _current(client, now, "", only)
    if m is None:
        return {}
    home = await client.work_channel_id()
    if only:
        if not m.home_id:
            return {}
        name, _, owner = await _nats_holder(client, m, now)
        if not name:
            return {}
        # Step 10: the holder is a NATS name; only its posts over NATS count. This session's own
        # NATS posts carry its bot's id as author (nats_port._uid): while it holds its own home's
        # crown itself, that id is its name too, and only then.
        ids = {name}
        view = lease.nats_state().view
        bot = getattr(client, "bot_id", "") or ""
        if (owner is None and view is not None and view.mine and view.holder == name
                and _ID.fullmatch(bot)):
            ids.add(bot)
        mine = [p for p in posts if NATS_POST.fullmatch(p.id) and p.user_id in ids]
        if mine and owner is not None and not await _nats_peer(client, name, owner):
            _note(("foreign", m.post, name), "mandate %s: its holder %s is no peer of this "
                  "session, or not the crown record's owner's: never mandated", m.role, name)
            return {}
        return await _marks(client, m, name, home, mine, peer=name)
    name, _ = await holder(client, m, only, now)
    if not name:
        return {}
    # Off records only, nothing over NATS is mandated (RT-6.36 step 5; checked as RT-6.37 step 4
    # has it): a post whose author is no
    # Mattermost account (a NATS sender's agent name) is never the holder's, whatever
    # its name, here explicitly rather than by the names not matching.
    posts = [p for p in posts if _ID.fullmatch(p.user_id) and not NATS_POST.fullmatch(p.id)]
    names = await client.usernames({p.user_id for p in posts} - {""})
    return await _marks(client, m, name, home,
                        [p for p in posts if names.get(p.user_id, "").lower() == name.lower()])


async def _marks(client: ChatPort, m: Mandate, name: str, home: str,
                 mine: Sequence[Post], peer: str = "") -> dict[str, tuple[str, str]]:
    """Step 4: of the holder's posts (`mine`, all by `name`), the ones the mandate covers;
    `peer`: the id the holder is judged a peer by (default: the first post's author)."""
    if not mine:
        return {}
    if not await _peer(client, peer or mine[0].user_id):
        _note(("foreign", m.post, name), "mandate %s: its holder %s is no peer of this "
              "session: never mandated", m.role, name)
        return {}
    out: dict[str, tuple[str, str]] = {}
    for p in mine:
        if (p.channel_id == home and not p.type and not p.from_webhook and not p.delete_at
                and m.at_ms <= p.create_at < m.until_ms and await _in_task(client, p, home)):
            out[p.id] = (m.post, m.by)
    return out


async def judge(client: ChatPort, posts: Sequence[Post],
                now: float | None = None) -> dict[str, tuple[str, str]]:
    """Step 4, when the events arrive: of these posts by peer agents, the
    ones the home's mandate covers now, each with (mandate post id, the
    human's name). A TASK root is judged once and kept so (step 5). Never
    raises: unsure, no marker."""
    if not posts:
        return {}
    now = time.time() if now is None else now
    try:
        out = await _judge(client, posts, now)
    except Exception as exc:  # noqa: BLE001 — unsure: no marker
        log.info("mandate: events not judged: %s", exc)
        return {}
    for p in posts:
        if not p.root_id and p.kind == TASK:
            _judged.setdefault(p.id, out.get(p.id, ("", ""))[0])
    while len(_judged) > JUDGED_MAX:
        _judged.pop(next(iter(_judged)))
    return out


async def task_marks(client: ChatPort, posts: Sequence[Post], untrusted: Collection[str] = (),
                     now: float | None = None) -> dict[str, str]:
    """Step 5: the home's TASK roots marked `mandated`, with the mandate
    post's id. Each is judged once, at first sight (its event, else this
    read) and kept so: a mandate that ends later unmarks nothing, and one
    set later marks nothing older than itself."""
    roots = [p for p in posts if not p.root_id and p.kind == TASK and p.id not in untrusted]
    new = [p for p in roots if p.id not in _judged]
    if new:
        await judge(client, new, now)
    return {p.id: _judged[p.id] for p in roots if _judged.get(p.id)}


async def info(client: ChatPort, now: float | None = None) -> dict[str, Any]:
    """bus_info's mandate (step 6): role, by, until, holder, post; holder
    null with why when nobody may use it; only why when none holds."""
    only = switches(client)
    m, why = await _current(client, now, "", only)
    if m is None:
        return {"why": why}
    out: dict[str, Any] = {"role": m.role, "by": m.by, "until": _iso(m.until_ms),
                           "holder": None, "post": m.post, "source": m.source,
                           **({"note": m.note} if m.note else {}),
                           # plan B gate 6: the signed record was read from CB_RECORDS_URL
                           **({"from": "bridge"} if m.origin == "bridge" else {})}
    try:
        owner: str | None = None
        if only and m.home_id:  # step 10: the holder is a NATS name
            name, why, owner = await _nats_holder(client, m, now)
        else:
            name, why = await holder(client, m, only, now)
        if name and only:
            if await _nats_peer(client, name, owner):
                out["holder"] = name
            else:
                why = f"{name} is foreign, or not shown to be a peer: never mandated"
        elif name:
            bot = (await client.bots_named({name})).get(name.lower())
            if bot is not None and await _peer(client, bot.id):
                out["holder"] = name
            else:
                why = f"{name} is foreign, or not shown to be a peer: never mandated"
    except Exception as exc:  # noqa: BLE001 — diagnostic only
        why = f"holder not read: {exc}"
    return out | ({"why": why} if why else {})


async def holds(client: ChatPort, uid: str, now: float | None = None) -> list[str]:
    """bus_info's `mandate_holds` (step 9): the guest channels, as `~name`,
    this coordinator watches under a mandate; none without the crown."""
    try:
        return [f"~{c['name']}" for c in (await held(client, now))[0]] if lease.crown_held(uid) else []
    except Exception as exc:  # noqa: BLE001 — diagnostic only
        log.info("mandate: holds not read: %s", exc)
        return []


_HINT = ("With the registrar's keys pinned, the home's owner sets a mandate in the console "
         "(the Homes page: {command}), signed by {signer}, so this post mandates nothing.")


async def observe(client: ChatPort, post: Post, uid: str) -> bool:
    """A post the inbox sees, live or in its backfill: True when it is a
    mandate post by a trusted human in the home while the registrar's keys are
    pinned (step 8). It mandates nothing and goes to no agent's model; the
    coordinator's server answers it once in its thread with how a mandate is set. False
    for any other post, without pinned keys (phase 1: a post is the mandate)
    and on any error: the post goes on as any post."""
    try:
        got = parse(post.message) if signed() else None
        if got is None:
            return False
        home = await lease.home_id(client)  # crown_held below: this home's crown only (#258)
        if (post.channel_id != home or post.root_id or post.type or post.from_webhook
                or post.delete_at or not post.user_id
                or post.user_id not in await client.trusted_humans()
                or post.user_id in await client.agents({post.user_id})):
            return False
        if not lease.crown_held(uid):  # this home's crown only (ADR-002, #258)
            _note(("swallowed", post.id), "mandate post %s by a trusted human goes to no agent "
                  "(the registrar's keys are pinned); only the coordinator's server answers it", post.id)
        else:
            name, until = got
            posts = (await client.thread(post.id)).posts
            if not any(p.kind == a2a.MANDATE for p in posts):
                command = f"{a2a.symbol(Mark.CROWN)} of ~{name}" + (f" until {until}" if until else "")
                here = await lease.crown_here(client, uid, post.channel_id)
                text = lease.with_crown(_HINT.format(command=command, signer=release.records_signer()), uid, here=here)
                stats.record("post", chars=len(text), w="other")  # RT-6.9: the server's own post
                await client.post(text, root_id=post.id, props=a2a.props(kind=a2a.MANDATE))
        return True
    except Exception as exc:  # noqa: BLE001 — fail open
        log.info("mandate post %s not read: %s", post.id or None, exc)
        return False


async def tick(client: ChatPort, uid: str = "", now: float | None = None) -> float | None:
    """On the reminders' heartbeat (stall.watch): read the home's pinned
    posts again once REFRESH_SEC have passed, as askroute reads the signed
    mode; it brings no beat forward (None). Never raises."""
    now = time.time() if now is None else now
    try:
        home = await client.work_channel_id()
        last = _fetched.get(home)
        if last is None or now - last >= REFRESH_SEC:
            await refresh(client, now)
    except Exception as exc:  # noqa: BLE001 — the next heartbeat tries again
        log.info("mandate: not refreshed: %s", exc)
    return None
