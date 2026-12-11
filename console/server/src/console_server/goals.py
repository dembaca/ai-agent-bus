"""The Progress page's goals (#326, RT-6.43 step 13): the goal records of the homes the
operator may see, as the coordinators estimate them, with their history for the trend.

A home's goal record lies on ``goals.<home>.v1`` in the stream ``GOALS`` (the bridge is
its only writer, the record of #364): ``{"v":1,"home","by","at","goals":[…]}``, each goal
``{"id","title","repo"?,"state","start"?,"estimate"?,"steps":[…]}``. The newest record of
a home is its state, the older ones are the trend. The records reach a session only through
that login's own goals consumer, on ``deliver.person.<login>.goals``; the console reads them
with a strict decoder (a record outside the bridge's bounds is dropped whole). Percent and
end are the coordinator's estimate, never the console's: a goal without one says n/a, never
0. The only numbers the console makes are counts of what the records state — the steps
that wait on the operator, and the pace, the steps stated as done over the last day.

Who sees a goal: the homes this login's presence consumer delivers a membership of in the
last 24 h, the same channels the login service grants the person for presence (members of
the home, public homes and the homes and guest channels of agents that trust the person;
``Fleet.channels``). A record of any other home is not shown, whatever a consumer delivered.
The scopes are the agents list's (``groups.scope_agents``): "mine" the homes of the
operator's own agents, "trusting" those of the agents that name the operator as owner or
trusted, "everyone" every home in view.

The stream (``GOALS``) and the subject prefix (``goals``) are fixed for now, the login
service's and the bridge's defaults.
"""
from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections import deque
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit

from choirbus.natsbus import NO_OWNER, owner_token, parse_ack

log = logging.getLogger("console.goals")

GOALS_STREAM = "GOALS"
GOALS_PREFIX = "goals"
BY = ("home", "repo", "owner", "none")
GOAL_STATES = ("proposed", "active", "paused", "done", "dropped")  # paused: #785, 0.117.0
STEP_STATES = ("open", "in-progress", "in-check", "waits-human", "done")
FINISHED = ("done", "dropped")
STALE_SEC = 2 * 3600.0      # an estimate older than two hours shows as stale
PACE_SEC = 24 * 3600.0      # the pace counts the steps done over the last day
HISTORY_MAX = 200           # updates kept per home (one an hour: over a week)
TREND_MAX = 48              # points of a goal's trend
HOMES_MAX = 500             # a 501st home's records are dropped, silently

# The bridge's bounds (services/bridge/internal/goal, the record of #364).
RECORD_MAX = 32 * 1024
GOALS_MAX = 16
STEPS_MAX = 32
LINKS_MAX = 8
TEXT_MAX = 200
WHO_MAX = 64
REPO_MAX = 140
LINK_MAX = 300
WEIGHT_MAX = 10

_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}/[A-Za-z0-9._-]{1,99}")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2}[Tt]\d{2}:\d{2}:\d{2}(\.\d{1,9})?([Zz]|[+-]\d{2}:\d{2})")
_HOME_RE = re.compile(r"[^.*>\s]{1,64}")   # one subject token
_BIDI = set(range(0x202A, 0x202F)) | set(range(0x2066, 0x206A))

_RECORD_KEYS = {"v", "home", "by", "at", "goals"}
_GOAL_KEYS = {"id", "title", "repo", "state", "why", "start", "estimate", "steps"}
_ESTIMATE_KEYS = {"percent", "end", "by", "at"}
_STEP_KEYS = {"name", "state", "weight", "who", "links"}


class Refused(ValueError):
    """A record outside the rules: dropped whole."""


def _no_dupes(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise Refused(f"the key {k} is given twice")
        out[k] = v
    return out


def _keys(obj: Any, allowed: set[str], required: set[str], where: str) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise Refused(f"{where} is no object")
    if set(obj) - allowed:
        raise Refused(f"{where} has an unknown key")
    if required - set(obj):
        raise Refused(f"{where} lacks a key")
    return obj


def _printable(s: str) -> bool:
    return not any(unicodedata.category(c) == "Cc" or ord(c) in _BIDI for c in s)


def _str(obj: dict[str, Any], key: str, where: str) -> str:
    """An optional string: absent is "", present must be a string (as Go's decoder)."""
    if key not in obj:
        return ""
    if not isinstance(obj[key], str):
        raise Refused(f"{where}: {key} is no string")
    return obj[key]


def _text(value: Any, where: str) -> str:
    """A title or a name: one printable line, not blank, at most 200 characters."""
    if not isinstance(value, str) or not value.strip() or len(value) > TEXT_MAX \
            or not _printable(value):
        raise Refused(f"{where} is no line of 1 to {TEXT_MAX} printable characters")
    return value


def _who(value: str, where: str) -> str:
    if len(value.encode()) > WHO_MAX or not _printable(value):
        raise Refused(f"{where} is no name of at most {WHO_MAX} printable bytes")
    return value


def _day(value: str, where: str) -> str:
    if not _DATE_RE.fullmatch(value):
        raise Refused(f"{where} is no YYYY-MM-DD date")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise Refused(f"{where} is no real date") from exc
    return value


def _time(value: str, where: str) -> float:
    """An RFC 3339 time, as seconds since the epoch."""
    if not _TIME_RE.fullmatch(value):
        raise Refused(f"{where} is no RFC 3339 time")
    try:
        return datetime.fromisoformat(value.upper()).timestamp()
    except ValueError as exc:
        raise Refused(f"{where} is no RFC 3339 time") from exc


def _int(value: Any, low: int, high: int, where: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise Refused(f"{where} is no whole number from {low} to {high}")
    return value


def _link(value: Any) -> str:
    if not isinstance(value, str) or len(value.encode()) > LINK_MAX or not _printable(value) \
            or any(c.isspace() for c in value):
        raise Refused("a link is no text of at most 300 bytes without spaces")
    try:
        parts = urlsplit(value)
        host = parts.hostname
    except ValueError as exc:
        raise Refused("a link is no URL") from exc
    if parts.scheme != "https" or not host or "@" in parts.netloc:
        raise Refused("a link is no https URL with a host")
    return value


def _list(obj: dict[str, Any], key: str, most: int, where: str) -> list[Any]:
    if obj.get(key) is None:      # absent or null: none (Go's nil slice)
        return []
    if not isinstance(obj[key], list) or len(obj[key]) > most:
        raise Refused(f"{where}: {key} is a list of at most {most}")
    return obj[key]


def decode_record(data: bytes) -> dict[str, Any]:
    """One goal record, strictly: every key known, every value within the bridge's bounds
    (the record of #364); raises Refused, with no part of the record in its reason."""
    if len(data) > RECORD_MAX:
        raise Refused("the record is over 32 KiB")
    try:
        raw = json.loads(data.decode("utf-8"), object_pairs_hook=_no_dupes)
    except Refused:
        raise
    except (ValueError, RecursionError) as exc:   # not UTF-8, no JSON, too deep, too long a number
        raise Refused("the record is no JSON") from exc
    rec = _keys(raw, _RECORD_KEYS, _RECORD_KEYS, "the record")
    if type(rec["v"]) is not int or rec["v"] != 1:
        raise Refused("the record is not format v1")
    home = rec["home"]
    if not isinstance(home, str) or not _HOME_RE.fullmatch(home) or not _printable(home):
        raise Refused("the home is no channel name")
    by = _who(_str(rec, "by", "the record"), "the record's by")
    if not by.strip():   # every card names who estimated; empty means absent only for an estimate's by or a step's who
        raise Refused("the record's by is blank")
    at = _time(_str(rec, "at", "the record"), "the record's at")
    goals = rec["goals"]
    if not isinstance(goals, list) or not 1 <= len(goals) <= GOALS_MAX:
        raise Refused(f"the record carries 1 to {GOALS_MAX} goals")
    out: list[dict[str, Any]] = []
    ids: set[str] = set()
    for i, g in enumerate(goals, 1):
        out.append(_decode_goal(g, f"goal {i}", ids, by, at))
    return {"home": home, "by": by, "at": at, "goals": out}


def _decode_goal(g: Any, where: str, ids: set[str], by: str, at: float) -> dict[str, Any]:
    """One goal of a record; `ids` holds the ids already seen, `by`/`at` the record's."""
    g = _keys(g, _GOAL_KEYS, {"id", "title", "state"}, where)
    if not isinstance(g["id"], str) or not _ID_RE.fullmatch(g["id"]) or g["id"] in ids:
        raise Refused(f"{where}: no id, or one given twice")
    ids.add(g["id"])
    repo = _str(g, "repo", where)
    if repo and (len(repo) > REPO_MAX or not _REPO_RE.fullmatch(repo)):
        raise Refused(f"{where}: the repo is no owner/name")
    if g["state"] not in GOAL_STATES:
        raise Refused(f"{where}: an unknown state")
    # #785: a paused goal says why, as the bridge checks it; no other state carries one
    if g["state"] == "paused":
        why: str | None = _text(g.get("why"), f"{where}'s why")
    elif "why" in g:
        raise Refused(f"{where}: only a paused goal has a why")
    else:
        why = None
    start = _str(g, "start", where)
    est = _decode_estimate(g["estimate"], where, by, at) if g.get("estimate") is not None else None
    steps = [_decode_step(s, where) for s in _list(g, "steps", STEPS_MAX, where)]
    return {
        "id": g["id"],
        "title": _text(g["title"], f"{where}'s title"),
        "repo": repo or None,
        "state": g["state"],
        "why": why,
        "start": _day(start, f"{where}'s start") if start else None,
        "estimate": est,
        "steps": steps,
    }


def _decode_estimate(raw: Any, where: str, by: str, at: float) -> dict[str, Any]:
    e = _keys(raw, _ESTIMATE_KEYS, {"percent"}, f"{where}'s estimate")
    end, e_by, e_at = (_str(e, k, f"{where}'s estimate") for k in ("end", "by", "at"))
    return {"percent": _int(e["percent"], 0, 100, "the percent"),
            "end": _day(end, "the end") if end else None,
            # unset, the record's by and at are the estimate's (RT-6.43 step 13)
            "by": _who(e_by, "the estimate's by") if e_by else by,
            "at": _time(e_at, "the estimate's at") if e_at else at}


def _decode_step(raw: Any, where: str) -> dict[str, Any]:
    s = _keys(raw, _STEP_KEYS, {"name", "state"}, f"{where}'s step")
    if s["state"] not in STEP_STATES:
        raise Refused(f"{where}: a step's state is unknown")
    weight = _int(s["weight"], 0, WEIGHT_MAX, "a weight") if "weight" in s else 0
    who = _who(_str(s, "who", f"{where}'s step"), "who")
    return {
        "name": _text(s["name"], "a step's name"),
        "state": s["state"],
        "weight": weight or 1,
        "who": who or None,
        "links": [_link(k) for k in _list(s, "links", LINKS_MAX, f"{where}'s step")],
    }


@dataclass
class _Point:
    """One update of a home, reduced to what the trend and the pace read: per goal id its
    percent, end and the names of its steps stated as done."""
    seq: int
    at: float
    goals: dict[str, tuple[int | None, str | None, frozenset[str]]]


def _point(seq: int, rec: dict[str, Any]) -> _Point:
    return _Point(seq, rec["at"], {
        g["id"]: (g["estimate"]["percent"] if g["estimate"] else None,
                  g["estimate"]["end"] if g["estimate"] else None,
                  frozenset(s["name"] for s in g["steps"] if s["state"] == "done"))
        for g in rec["goals"]})


@dataclass
class _Home:
    newest: tuple[int, dict[str, Any]]     # the full record of the newest update
    points: deque[_Point] = field(default_factory=lambda: deque(maxlen=HISTORY_MAX))


def _record_of(subject: str, data: bytes) -> dict[str, Any]:
    """The record a delivery carries, refused unless its subject is `<goals>.<home>.v1` and the
    record names that home."""
    t = subject.split(".")
    if len(t) != 3 or t[0] != GOALS_PREFIX or t[2] != "v1":
        raise Refused("not a goal record's subject")
    rec = decode_record(data)
    if rec["home"] != t[1]:
        raise Refused("the record names another home than its subject")
    return rec


class GoalBook:
    """One session's goal records by home: the newest in full (the home's state), every
    update reduced to a point of the trend, oldest first."""

    def __init__(self, stream: str = GOALS_STREAM,
                 count: Callable[[], None] | None = None) -> None:
        self.stream = stream
        self.count = count
        self._homes: dict[str, _Home] = {}
        self._seqs: set[int] = set()
        self.refused = 0     # records the strict decoder dropped

    def on_delivery(self, subject: str, data: bytes, reply: str | None, consumer: str) -> bool:
        """One delivery of this login's goals consumer; True when a record was taken."""
        ack = parse_ack(reply, self.stream, consumer)
        if ack is None or ack.stream_seq in self._seqs:
            return False
        try:
            rec = _record_of(subject, data)
        except Refused as exc:
            self.refused += 1
            if self.count is not None:
                self.count()
            log.warning("console: a goal record dropped: %s", exc)
            return False
        return self._keep(ack.stream_seq, rec)

    def _keep(self, seq: int, rec: dict[str, Any]) -> bool:
        """Takes one decoded record of delivery `seq` into its home's newest and trend."""
        home = self._homes.get(rec["home"])
        if home is None:
            if len(self._homes) >= HOMES_MAX:
                return False
            home = self._homes[rec["home"]] = _Home((seq, rec))
        elif seq > home.newest[0]:
            home.newest = (seq, rec)
        points = home.points
        if len(points) == points.maxlen:
            if seq < points[0].seq:
                return False          # older than everything kept
            self._seqs.discard(points.popleft().seq)
        points.append(_point(seq, rec))
        if len(points) > 1 and points[-2].seq > seq:   # out of order: put it in place
            ordered = sorted(points, key=lambda p: p.seq)
            points.clear()
            points.extend(ordered)
        self._seqs.add(seq)
        return True

    def homes(self) -> list[str]:
        return sorted(self._homes)

    def newest(self, home: str) -> dict[str, Any]:
        return self._homes[home].newest[1]

    def points(self, home: str) -> list[_Point]:
        return list(self._homes[home].points) if home in self._homes else []

    def updates(self, home: str) -> int:
        return len(self._homes[home].points) if home in self._homes else 0


def _ms(sec: float) -> int:
    return int(sec * 1000)


def _pace(goal_id: str, points: list[_Point], now: float) -> dict[str, Any] | None:
    """How many steps turned done since the newest update a day old (else the oldest one):
    a count of the stated step states, no estimate of the console's."""
    rows = [(p.at, p.goals[goal_id][2]) for p in points if goal_id in p.goals]
    if len(rows) < 2:
        return None
    base_at, base = rows[0]
    for at, done in rows[:-1]:
        if at <= now - PACE_SEC:
            base_at, base = at, done
    return {"steps": len(rows[-1][1] - base), "since": _ms(base_at)}


def _waits(waits: list[dict[str, Any]], anchor: str | None, foreign: bool | None) -> int | None:
    """How many of `waits` (steps that wait on a human) name the operator, None without an anchor."""
    if not anchor or anchor == NO_OWNER:
        return None
    if foreign:
        return 0
    return sum(1 for s in waits if s["who"] and owner_token(s["who"]) == anchor)


def _goal(home: str, rec: dict[str, Any], g: dict[str, Any], points: list[_Point],
          now: float, anchor: str | None, owners: Mapping[str, tuple[str, str]],
          name: Callable[[str], str], alias: Callable[[str], str]) -> dict[str, Any]:
    est = g["estimate"]
    seen_at = est["at"] if est else rec["at"]
    waits = [s for s in g["steps"] if s["state"] == "waits-human"]
    trend = [{"at": _ms(p.at), "percent": p.goals[g["id"]][0], "end": p.goals[g["id"]][1]}
             for p in points if g["id"] in p.goals][-TREND_MAX:]
    owner_key, owner_name = owners.get(rec["by"], ("", ""))
    foreign = None if not anchor or anchor == NO_OWNER else owner_key != anchor
    return {
        "key": f"{home}/{g['id']}",
        "id": g["id"],
        "home": home,
        "repo": g["repo"],
        # the attested owner of the agent that wrote the newest record: its anchor groups,
        # the name labels
        "owner": owner_name or None,
        "ownerKey": owner_key or None,
        "title": g["title"],
        "state": g["state"],
        # a paused goal's reason (#785), shown on its card; null for every other state
        "why": g["why"],
        "start": g["start"],
        # the coordinator's estimate, never the console's: null is n/a
        "estimate": None if est is None else {
            "percent": est["percent"], "end": est["end"],
            "by": est["by"], "byName": name(est["by"]), "byAlias": alias(est["by"]),
            "at": _ms(est["at"])},
        "writtenBy": rec["by"],
        "writtenByName": name(rec["by"]),
        # the writer's readable name from its attest record (#522, RT-6.43 step 13), "" for none
        "writtenByAlias": alias(rec["by"]),
        "writtenAt": _ms(rec["at"]),
        "stale": now - seen_at > STALE_SEC,
        # the writer's owner is not the operator: "written by an agent of <owner>" (RT-6.43
        # step 13); n/a without the operator's anchor
        "foreign": foreign,
        # a step that waits on a human whose who is the operator's anchor; n/a without it, and
        # none from a record an agent of another owner wrote: it is data, no task
        "waitsOnYou": _waits(waits, anchor, foreign),
        "steps": g["steps"],
        "trend": trend,
        "pace": _pace(g["id"], points, now),
    }


def _key(goal: dict[str, Any], by: str) -> tuple[str, str]:
    if by == "home":
        return goal["home"], goal["home"]
    if by == "repo":
        return goal["repo"] or "", goal["repo"] or "no repo"
    if by == "owner":
        return goal["ownerKey"] or "", goal["owner"] or "no owner"
    return "all", "All goals"


# within a group (#785): active first, then proposed, paused, done, dropped; the page shows them
# in sections of that order
_STATE_ORDER = {"active": 0, "proposed": 1, "paused": 2, "done": 3, "dropped": 4}


def answer(book: GoalBook, *, visible: Collection[str],
           scope_homes: Mapping[str, Collection[str] | None], by: str, scope: str,
           anchor: str | None, owners: Mapping[str, tuple[str, str]],
           name: Callable[[str], str], now: float, reading: str = "reading",
           alias: Callable[[str], str] = lambda _agent: "") -> dict[str, Any]:
    """`/v1/goals`: the goals of the homes in view, grouped by `by` over the homes of
    `scope` (each scope's homes, None for every home in view), every state in its group (#785).
    `visible`: the homes this login may see (Fleet.channels); a record of any other is left
    out. `owners`: agent -> (owner's anchor token, owner's name). `reading`: the state of
    the session's reader (View.bus). `name` and `alias`: an agent's shown and readable
    name (Fleet.shown_name, Fleet.alias_of). The browser groups and computes nothing."""
    if by not in BY:
        raise ValueError(f"by is one of {', '.join(BY)}")
    if scope not in scope_homes:
        raise ValueError(f"scope is one of {', '.join(scope_homes)}")
    shown: list[dict[str, Any]] = []
    records = 0
    for home in book.homes():
        if home not in visible:
            continue
        records += book.updates(home)
        points = book.points(home)
        rec = book.newest(home)
        shown.extend(_goal(home, rec, g, points, now, anchor, owners, name, alias) for g in rec["goals"])

    def within(s: str) -> list[dict[str, Any]]:
        homes = scope_homes[s]
        return [g for g in shown if homes is None or g["home"] in homes]

    counts = {s: sum(1 for g in within(s) if g["state"] not in FINISHED) for s in scope_homes}
    groups = _grouped(within(scope), by)
    return {"by": by, "scope": scope, "counts": counts, "groups": groups,
            "reading": {"records": records, "refused": book.refused,
                        "reason": _why_empty(reading, records, book.refused)}}


def _grouped(goals: list[dict[str, Any]], by: str) -> list[dict[str, Any]]:
    """Every goal in groups of `by` (#785: the finished ones too, the page shows each group's
    goals by state), each group by state, the unfinished by title and the finished newest write
    first; the groups with a step that waits on the operator first, then those with an
    unfinished goal, then by name."""
    keyed: dict[str, tuple[str, list[dict[str, Any]]]] = {}
    for g in goals:
        key, label = _key(g, by)
        keyed.setdefault(key, (label, []))[1].append(g)
    groups: list[dict[str, Any]] = []
    for key, (label, members) in keyed.items():
        members.sort(key=lambda g: (_STATE_ORDER.get(g["state"], 5),
                                    -g["writtenAt"] if g["state"] in FINISHED else 0, g["title"].lower()))
        groups.append({"key": key, "label": label, "goals": members})
    groups.sort(key=lambda gr: (not any(g["waitsOnYou"] for g in gr["goals"]),
                                all(g["state"] in FINISHED for g in gr["goals"]), gr["label"].lower()))
    return groups


def _why_empty(reading: str, records: int, refused: int) -> str | None:
    """Why the page may be empty: the reader is not reading, or no record of a home in view arrived."""
    if reading != "reading":
        return f"the console is not reading the bus for this login ({reading})"
    if records == 0 and refused:
        return f"{refused} goal records arrived and all were refused: not within the rules of the record"
    if records == 0:
        return ("no goal record of a home in view has arrived: the login service has the goal"
                " records off, this person sees no channel, or no home in view keeps one")
    return None
