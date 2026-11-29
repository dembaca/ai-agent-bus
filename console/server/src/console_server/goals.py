"""The Progress page's goals (#326, RT-6.43 step 13): the goal records of the homes the
operator may see, as the coordinators estimate them, with their history for the trend.

A home's goal record lies on ``<goals>.<home>.v1`` in the stream ``GOALS`` (the bridge is
its only writer, the record of #364): ``{"v":1,"home","by","at","goals":[…]}``, each goal
``{"id","title","repo"?,"state","start"?,"estimate"?,"steps":[…]}``. The newest record of
a home is its state, the older ones are the trend. The records reach a session only through
that login's own goals consumer, on ``deliver.person.<login>.goals``; the console reads them
with a strict decoder (a record outside the bridge's bounds is dropped whole) and computes
no number of its own: percent and end are the coordinator's estimate, and a goal without
one says n/a, never 0.

Who sees a goal: the homes this login's presence consumer delivers, the same channels the
login service grants the person (members of the home, public homes and the channels of
agents that trust the person; ``Fleet.channels``). A record of any other home is not shown,
whatever a consumer delivered. The scopes are the agents list's (``groups.scope_agents``):
"mine" the homes of the operator's own agents, "trusting" those of the agents that name the
operator as owner or trusted, "everyone" every home in view.
"""
from __future__ import annotations

import json
import logging
import re
import unicodedata
from collections import deque
from collections.abc import Callable, Collection, Mapping
from datetime import date, datetime
from typing import Any
from urllib.parse import urlsplit

from mattermost_ai_agent_bus.natsbus import NO_OWNER, owner_token, parse_ack

log = logging.getLogger("console.goals")

GOALS_STREAM = "GOALS"
BY = ("home", "repo", "owner", "none")
GOAL_STATES = ("proposed", "active", "done", "dropped")
STEP_STATES = ("open", "in-progress", "in-check", "waits-human", "done")
FINISHED = ("done", "dropped")
STALE_SEC = 2 * 3600.0      # an estimate older than two hours shows as stale
PACE_SEC = 24 * 3600.0      # the pace counts the steps done over the last day
HISTORY_MAX = 200           # records kept per home (one an hour: over a week)
TREND_MAX = 48              # points of a goal's trend
HOMES_MAX = 500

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
_HOME_RE = re.compile(r"[^.*>\s]{1,64}")   # one subject token
_BIDI = set(range(0x202A, 0x202F)) | set(range(0x2066, 0x206A))

_RECORD_KEYS = {"v", "home", "by", "at", "goals"}
_GOAL_KEYS = {"id", "title", "repo", "state", "start", "estimate", "steps"}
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


def _text(value: Any, where: str, most: int = TEXT_MAX, empty: bool = False) -> str:
    if not isinstance(value, str) or (not value and not empty) or len(value) > most \
            or not _printable(value):
        raise Refused(f"{where} is no text of at most {most} printable characters")
    return value


def _day(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _DATE_RE.fullmatch(value):
        raise Refused(f"{where} is no YYYY-MM-DD date")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise Refused(f"{where} is no real date") from exc
    return value


def _time(value: Any, where: str) -> float:
    """An RFC 3339 time, as seconds since the epoch."""
    if not isinstance(value, str) or "T" not in value.upper():
        raise Refused(f"{where} is no RFC 3339 time")
    try:
        at = datetime.fromisoformat(value.replace("z", "Z"))
    except ValueError as exc:
        raise Refused(f"{where} is no RFC 3339 time") from exc
    if at.tzinfo is None:
        raise Refused(f"{where} names no offset")
    return at.timestamp()


def _int(value: Any, low: int, high: int, where: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise Refused(f"{where} is no whole number from {low} to {high}")
    return value


def _link(value: Any) -> str:
    if not isinstance(value, str) or len(value.encode()) > LINK_MAX or not _printable(value):
        raise Refused("a link is no text of at most 300 bytes")
    parts = urlsplit(value)
    if parts.scheme != "https" or not parts.hostname or "@" in parts.netloc:
        raise Refused("a link is no https URL with a host")
    return value


def decode_record(data: bytes) -> dict[str, Any]:
    """One goal record, strictly: every key known, every value within the bridge's bounds
    (the record of #364); raises Refused, with no part of the record in its reason."""
    if len(data) > RECORD_MAX:
        raise Refused("the record is over 32 KiB")
    try:
        raw = json.loads(data, object_pairs_hook=_no_dupes)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise Refused("the record is no JSON") from exc
    rec = _keys(raw, _RECORD_KEYS, _RECORD_KEYS, "the record")
    if rec["v"] != 1 or isinstance(rec["v"], bool):
        raise Refused("the record is not format v1")
    home = rec["home"]
    if not isinstance(home, str) or not _HOME_RE.fullmatch(home):
        raise Refused("the home is no channel name")
    by = _text(rec["by"], "the record's by", WHO_MAX)
    at = _time(rec["at"], "the record's at")
    goals = rec["goals"]
    if not isinstance(goals, list) or not 1 <= len(goals) <= GOALS_MAX:
        raise Refused(f"the record carries 1 to {GOALS_MAX} goals")
    out, ids = [], set()
    for i, g in enumerate(goals, 1):
        where = f"goal {i}"
        g = _keys(g, _GOAL_KEYS, {"id", "title", "state"}, where)
        if not isinstance(g["id"], str) or not _ID_RE.fullmatch(g["id"]) or g["id"] in ids:
            raise Refused(f"{where}: no id, or one given twice")
        ids.add(g["id"])
        repo = g.get("repo", "")
        if repo and (not isinstance(repo, str) or len(repo) > REPO_MAX or not _REPO_RE.fullmatch(repo)):
            raise Refused(f"{where}: the repo is no owner/name")
        if g["state"] not in GOAL_STATES:
            raise Refused(f"{where}: an unknown state")
        est = None
        if g.get("estimate") is not None:
            e = _keys(g["estimate"], _ESTIMATE_KEYS, {"percent"}, f"{where}'s estimate")
            est = {"percent": _int(e["percent"], 0, 100, "the percent"),
                   "end": _day(e["end"], "the end") if e.get("end") else None,
                   # unset, the record's by and at are the estimate's (RT-6.43 step 13)
                   "by": _text(e["by"], "the estimate's by", WHO_MAX) if e.get("by") else by,
                   "at": _time(e["at"], "the estimate's at") if e.get("at") else at}
        steps = g.get("steps") or []
        if not isinstance(steps, list) or len(steps) > STEPS_MAX:
            raise Refused(f"{where}: at most {STEPS_MAX} steps")
        out_steps = []
        for s in steps:
            s = _keys(s, _STEP_KEYS, {"name", "state"}, f"{where}'s step")
            if s["state"] not in STEP_STATES:
                raise Refused(f"{where}: a step's state is unknown")
            links = s.get("links") or []
            if not isinstance(links, list) or len(links) > LINKS_MAX:
                raise Refused(f"{where}: a step has at most {LINKS_MAX} links")
            weight = _int(s["weight"], 0, WEIGHT_MAX, "a weight") if "weight" in s else 0
            out_steps.append({
                "name": _text(s["name"], "a step's name"),
                "state": s["state"],
                "weight": weight or 1,
                "who": _text(s["who"], "who", WHO_MAX) if s.get("who") else None,
                "links": [_link(k) for k in links],
            })
        out.append({
            "id": g["id"],
            "title": _text(g["title"], f"{where}'s title"),
            "repo": repo or None,
            "state": g["state"],
            "start": _day(g["start"], f"{where}'s start") if g.get("start") else None,
            "estimate": est,
            "steps": out_steps,
        })
    return {"home": home, "by": by, "at": at, "goals": out}


class GoalBook:
    """One session's goal records, by home, oldest first: the newest is the home's state."""

    def __init__(self, stream: str = GOALS_STREAM,
                 count: Callable[[], None] | None = None) -> None:
        self.stream = stream
        self.count = count
        self._homes: dict[str, deque[tuple[int, dict[str, Any]]]] = {}
        self._seqs: set[int] = set()
        self.records = 0     # records taken
        self.refused = 0     # records the strict decoder dropped

    def on_delivery(self, subject: str, data: bytes, reply: str | None, consumer: str) -> bool:
        """One delivery of this login's goals consumer; True when a record was taken."""
        ack = parse_ack(reply, self.stream, consumer)
        if ack is None or ack.stream_seq in self._seqs:
            return False
        t = subject.split(".")
        try:
            if len(t) != 3 or t[2] != "v1":
                raise Refused("not a goal record's subject")
            rec = decode_record(data)
            if rec["home"] != t[1]:
                raise Refused("the record names another home than its subject")
        except Refused as exc:
            self.refused += 1
            if self.count is not None:
                self.count()
            log.warning("console: a goal record dropped: %s", exc)
            return False
        if t[1] not in self._homes and len(self._homes) >= HOMES_MAX:
            return False
        rows = self._homes.setdefault(t[1], deque(maxlen=HISTORY_MAX))
        if len(rows) == rows.maxlen:
            self._seqs.discard(rows[0][0])
        rows.append((ack.stream_seq, rec))
        if len(rows) > 1 and rows[-2][0] > ack.stream_seq:   # out of order: put it in place
            ordered = sorted(rows, key=lambda r: r[0])
            rows.clear()
            rows.extend(ordered)
        self._seqs.add(ack.stream_seq)
        self.records += 1
        return True

    def homes(self) -> list[str]:
        return sorted(self._homes)

    def history(self, home: str) -> list[dict[str, Any]]:
        return [rec for _seq, rec in self._homes.get(home, ())]


def _ms(sec: float) -> int:
    return int(sec * 1000)


def _pace(goal_id: str, history: list[dict[str, Any]], now: float) -> dict[str, Any] | None:
    """How many steps turned done since the newest record a day old (else the oldest one):
    a count of the stated step states, no estimate of the console's."""
    rows = [(r["at"], g) for r in history for g in r["goals"] if g["id"] == goal_id]
    if len(rows) < 2:
        return None
    base_at, base = rows[0]
    for at, g in rows:
        if at <= now - PACE_SEC:
            base_at, base = at, g
    if base is rows[-1][1]:
        return None
    was = {s["name"] for s in base["steps"] if s["state"] == "done"}
    done = sum(1 for s in rows[-1][1]["steps"] if s["state"] == "done" and s["name"] not in was)
    return {"steps": done, "since": _ms(base_at)}


def _goal(home: str, rec: dict[str, Any], g: dict[str, Any], history: list[dict[str, Any]],
          now: float, anchor: str | None, owners: Mapping[str, str],
          name: Callable[[str], str]) -> dict[str, Any]:
    est = g["estimate"]
    seen_at = est["at"] if est else rec["at"]
    waits = [s for s in g["steps"] if s["state"] == "waits-human"]
    trend = [{"at": _ms(r["at"]),
              "percent": x["estimate"]["percent"] if x["estimate"] else None,
              "end": x["estimate"]["end"] if x["estimate"] else None}
             for r in history for x in r["goals"] if x["id"] == g["id"]][-TREND_MAX:]
    return {
        "key": f"{home}/{g['id']}",
        "id": g["id"],
        "home": home,
        "repo": g["repo"],
        "owner": owners.get(rec["by"]) or None,
        "title": g["title"],
        "state": g["state"],
        "start": g["start"],
        # the coordinator's estimate, never the console's: null is n/a
        "estimate": None if est is None else {
            "percent": est["percent"], "end": est["end"],
            "by": est["by"], "byName": name(est["by"]), "at": _ms(est["at"])},
        "writtenBy": rec["by"],
        "writtenByName": name(rec["by"]),
        "writtenAt": _ms(rec["at"]),
        "stale": now - seen_at > STALE_SEC,
        # a step that waits on a human named as the operator's anchor; n/a without it
        "waitsOnYou": (sum(1 for s in waits if s["who"] and owner_token(s["who"]) == anchor)
                       if anchor and anchor != NO_OWNER else None),
        "steps": g["steps"],
        "trend": trend,
        "pace": _pace(g["id"], history, now),
    }


def _key(goal: dict[str, Any], by: str) -> tuple[str, str]:
    if by == "home":
        return goal["home"], goal["home"]
    if by == "repo":
        return goal["repo"] or "", goal["repo"] or "no repo"
    if by == "owner":
        return goal["owner"] or "", goal["owner"] or "no owner"
    return "all", "All goals"


_STATE_ORDER = {"active": 0, "proposed": 1}


def answer(book: GoalBook, *, visible: Collection[str],
           scope_homes: Mapping[str, Collection[str] | None], by: str, scope: str,
           anchor: str | None, owners: Mapping[str, str], name: Callable[[str], str],
           now: float) -> dict[str, Any]:
    """`/v1/goals`: the goals of the homes in view, grouped by `by` over the homes of
    `scope` (each scope's homes, None for every home in view), the finished ones apart.
    `visible`: the homes this login may see (Fleet.channels); a record of any other is left
    out. The browser groups and computes nothing."""
    if by not in BY:
        raise ValueError(f"by is one of {', '.join(BY)}")
    if scope not in scope_homes:
        raise ValueError(f"scope is one of {', '.join(scope_homes)}")
    shown: list[dict[str, Any]] = []
    for home in book.homes():
        if home not in visible:
            continue
        history = book.history(home)
        rec = history[-1]
        shown.extend(_goal(home, rec, g, history, now, anchor, owners, name) for g in rec["goals"])

    def within(s: str) -> list[dict[str, Any]]:
        homes = scope_homes[s]
        return [g for g in shown if homes is None or g["home"] in homes]

    counts = {s: sum(1 for g in within(s) if g["state"] not in FINISHED) for s in scope_homes}
    keyed: dict[str, tuple[str, list[dict[str, Any]]]] = {}
    finished = []
    for g in within(scope):
        if g["state"] in FINISHED:
            finished.append(g)
            continue
        key, label = _key(g, by)
        keyed.setdefault(key, (label, []))[1].append(g)
    groups: list[dict[str, Any]] = []
    for key, (label, goals) in keyed.items():
        goals.sort(key=lambda g: (_STATE_ORDER.get(g["state"], 2), g["title"].lower()))
        groups.append({"key": key, "label": label, "goals": goals})
    # the groups with a step that waits on the operator first, then by name
    groups.sort(key=lambda gr: (not any(g["waitsOnYou"] for g in gr["goals"]), gr["label"].lower()))
    finished.sort(key=lambda g: -g["writtenAt"])
    reason = None
    if book.records == 0:
        reason = ("no goal record has reached this login: the login service makes no goals"
                  " consumer for a person yet, or no home in view keeps one")
    return {"by": by, "scope": scope, "counts": counts, "groups": groups, "finished": finished,
            "reading": {"records": book.records, "refused": book.refused, "reason": reason}}
