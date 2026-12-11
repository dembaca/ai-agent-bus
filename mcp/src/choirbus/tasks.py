"""The work channel as tasks and agents, read from its posts (RT-6.14).

Pure functions over the work channel's posts: the coordinator gets the state of
the work in a few hundred characters instead of reading the channel, and
bystanders get other agents' status posts cut short. Nothing is stored; the
posts (and their props, a2a.py) are the record.
"""

from __future__ import annotations

import re
import time
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from . import a2a, asks, ids, session_file
from .model import Mark, Post, Reaction, RosterEntry

WINDOW_DAYS = 14
DONE_KEEP_MS = 24 * 3600 * 1000
TITLE = 90
LINE = 160
# Other agents' status posts: a bystander needs their first line at most.
COMPACT = frozenset({"IDLE", "BYE", "ACK", "PROGRESS", "ASSIGNMENTS"})
# What the assignee may say about its task; the task's author and the
# coordinator only close it.
_ASSIGNEE = frozenset({"ACK", "PROGRESS", "BLOCKED", "WAITING", "RESULT", "DONE", "NO"})
_CLOSERS = frozenset({"DONE", "CANCEL"})
# The words that claim a task (RT-6.14 step 3).
TAKES = frozenset({"ACK", "PROGRESS", "RESULT"})
# Before 0.46.0 the crown was only the 👑 the server put in front of an
# agent's text; an agent's post from before this cutover (2026-10-28T00:00Z)
# still closes a task with it (RT-6.14 step 3). Remove this, and its use in
# _crown, once the date is WINDOW_DAYS (14) behind us: no such post is read then.
LEGACY_CROWN_BEFORE_MS = 1_793_145_600_000

_ISSUE = re.compile(r"(?<![\w/&])#(\d+)\b")
_SPEC = re.compile(r"\bRT-\d+\.\d+\b|\b[A-Z][A-Z0-9]+-\d+\b(?!\.\d)")
_LEAD = re.compile(r"^[^\w@#]*(TASK|DELEGATE)\b[\s·:–`-]*")  # `TASK` too (RT-6.14 step 2)


def mentions(message: str) -> list[str]:
    """Agents a post @-mentions: names with the registrar's prefix (arc42 §7.1),
    lower case, read as departed.mentioned does (no `a@agent-x.example`)."""
    pattern = rf"(?<![\w.-])@({re.escape(session_file.agent_prefix())}[\w.-]*\w)"
    return [m.lower() for m in re.findall(pattern, message, re.I)]


def since_ms(now: float | None = None) -> int:
    return int(((now or time.time()) - WINDOW_DAYS * 86400) * 1000)


def _when(ms: int) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ms / 1000)) if ms else ""


def _first_line(message: str, limit: int) -> str:
    lines = (message or "").strip().splitlines()
    line = " ".join(lines[0].split()) if lines else ""
    if len(line) > limit or len(lines) > 1:
        return line[: limit - 1].rstrip() + "…"
    return line


def compact(message: str) -> str:
    """A bystander's view of a post: other agents' status posts cut to their
    first line (LINE characters), everything else as it is."""
    if a2a.word(message) in COMPACT:
        return _first_line(message, LINE)
    return message


def title(message: str) -> str:
    first = (message or "").strip().splitlines()[0] if (message or "").strip() else ""
    return _first_line(_LEAD.sub("", first), TITLE)


def _live(posts: Sequence[Post]) -> list[Post]:
    """Ordinary posts, oldest first: no deleted or system posts."""
    return sorted((p for p in posts if not p.delete_at and not p.type),
                  key=lambda p: p.create_at)


def build(
    posts: Sequence[Post],
    names: Mapping[str, str],
    *,
    now_ms: int | None = None,
    untrusted: Collection[str] = (),
    coordinators: Collection[str] = (),
    mandated: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """The tasks of the work channel: top-level TASK / DELEGATE posts and
    their threads, newest change last. Only the task's own thread moves it:
    an agent's HELLO thread speaks of whatever it does next, too. Rows leave
    out what is unknown. A root in `untrusted` (post ids by someone the
    agent does not trust, RT-6.16) is no task. `coordinators`: usernames of
    the crown holder now (lease.roster), who may close any task; an agent's
    close written while it held the crown (props.a2a.crown) counts too.
    `mandated`: root id -> the mandate post that covers it (RT-6.26 step 5)."""
    now_ms = now_ms or int(time.time() * 1000)
    order = _live(posts)

    def who(p: Post) -> str:
        return names.get(p.user_id) or p.user_id

    tasks: dict[str, dict[str, Any]] = {}
    last_assignments = 0
    for p in order:
        kind = p.kind
        if p.root_id:
            continue
        if kind == "ASSIGNMENTS":
            last_assignments = p.create_at
        elif kind in ("TASK", "DELEGATE") and p.id not in untrusted:
            msg = p.message
            refs = [*_SPEC.findall(msg), *(f"#{n}" for n in _ISSUE.findall(msg))]
            tasks[p.id] = {
                "task": p.id, "title": title(msg), "by": who(p), "agent": None,
                "status": "open", "spec": ", ".join(dict.fromkeys(refs).keys()) or None,
                "pr": None, "branch": None, "updated": p.create_at,
                "mandated": (mandated or {}).get(p.id),
                "_candidates": [m for m in mentions(msg) if m != who(p)],
            }
    for p in order:
        if p.root_id in tasks:
            _apply(tasks[p.root_id], p, who(p), coordinators)

    out = []
    for t in tasks.values():
        if t["status"] == "canceled":
            continue
        if t["status"] == "done" and (t["updated"] < last_assignments
                                      or now_ms - t["updated"] > DONE_KEEP_MS):
            continue
        row = {k: v for k, v in t.items() if not k.startswith("_") and k != "updated" and v}
        row["state"] = _STATE[t["status"]]
        row["at"] = _when(t["updated"])
        out.append(row)
    return sorted(out, key=lambda r: tasks[r["task"]]["updated"])


# Bus status → A2A TaskState (a2a.WORDS, read the other way round).
_STATE = {"open": "submitted", "active": "working", "blocked": "input-required",
          "review": "input-required", "done": "completed"}


def _crown(p: Post, author: str, coordinators: Collection[str]) -> bool:
    """A close by someone other than the task's author counts when the author
    holds the crown now, or is an agent that held it when it posted: the server
    wrote props.a2a.crown (RT-6.14 step 3). A 👑 in the text is no authority,
    except on an agent's post from before LEGACY_CROWN_BEFORE_MS."""
    if author in coordinators:
        return True
    if not author.startswith(session_file.agent_prefix()):
        return False
    legacy = p.create_at < LEGACY_CROWN_BEFORE_MS and a2a.head(p.message).crowned
    return p.crowned or legacy


def _apply(t: dict[str, Any], p: Post, author: str,
           coordinators: Collection[str] = ()) -> None:
    kind = p.kind or ""
    if t["agent"] is None and kind in TAKES and author != t["by"]:
        if not t["_candidates"] or author in t["_candidates"]:
            t["agent"] = author
    if author == t["agent"]:
        if kind == "NO":
            t["agent"], t["status"] = None, "open"
            t["_candidates"] = [c for c in t["_candidates"] if c != author]
        elif kind in _ASSIGNEE:
            t["status"] = a2a.status(kind)
        if p.pr is not None:
            t["pr"] = f"#{p.pr}"
        if p.branch:
            t["branch"] = p.branch
    elif kind == "NO" and author in t["_candidates"]:
        t["_candidates"] = [c for c in t["_candidates"] if c != author]
    elif kind in _CLOSERS and (author == t["by"] or _crown(p, author, coordinators)):
        t["status"] = a2a.status(kind)
    else:
        return
    t["updated"] = p.create_at


def answering(reactions: Collection[Reaction], names: Mapping[str, str],
              human: str, trusted: Collection[str] = (),
              unapproved: Collection[tuple[str, ...]] = ()) -> list[Reaction]:
    """The reactions that answer an ask to `human` (RT-6.11): a yes, no or
    choice emoji by that human or a trusted human (ids in `trusted`); never one
    in `unapproved` (port.unapproved: over NATS without an approver, RT-6.42)."""
    human = human.lower()
    return [r for r in reactions if asks.is_answer(r.emoji_name)
            and ("reaction", r.post_id, r.emoji_name, r.user_id) not in unapproved
            and ((bool(human) and names.get(r.user_id, "").lower() == human) or r.user_id in trusted)]


def ask_answered(ask: Post, thread: Collection[Post],
                 reactions: Collection[Reaction], names: Mapping[str, str],
                 human: str, trusted: Collection[str] = (),
                 unapproved: Collection[tuple[str, ...]] = ()) -> bool:
    """Whether an ask to `human` is answered on Mattermost (RT-6.11, RT-6.19): a
    yes/no reaction by that human or a trusted human (ids in `trusted`), or a
    reply by that human in the ask's thread after it. A reaction by an agent or
    anyone else changes nothing, nor an answer in `unapproved` (port.unapproved,
    RT-6.42: the human is still waited for). `names` maps user ids, the reacting
    accounts included, to usernames."""
    human = human.lower()

    def by_human(uid: str) -> bool:
        return bool(human) and names.get(uid, "").lower() == human

    if answering(reactions, names, human, trusted, unapproved):
        return True
    root, at = ask.thread, ask.create_at
    return any(p.thread == root and p.create_at > at and ("post", p.id) not in unapproved
               and not p.delete_at and by_human(p.user_id) for p in thread)


def resolved(reactions: Collection[Reaction], names: Mapping[str, str],
             foreign: Collection[str] = (), asker: str = "") -> bool:
    """An agent closed the ask with resolve_ask: its ✅ (RT-6.11). Any peer bus
    agent may, also one that did not ask: a successor session closes its
    predecessor's asks. A foreign agent's ✅ (ids in `foreign`, ADR-001)
    closes nothing, but the asker's own ✅ always closes its ask: an agent whose
    owner can no longer be read (it signed off, its records lapsed) counts as
    foreign, and its own resolve_ask kept its ask open in the scan (#730). It
    answers nothing: no approval comes of it, and the reminders (RT-6.19) stop
    only with the asker's own resolve_ask."""
    from .natsbus import is_nats_user  # natsbus pulls in the NATS client: only when asked

    prefix = session_file.agent_prefix()

    def agent(uid: str) -> bool:
        # A bus agent by the registrar's prefix, or by its NATS name, which has none since
        # #274 (#651, as gate.py's #599): a person's ✅ (`hu:<anchor>` over NATS) is no close.
        return names.get(uid, "").startswith(prefix) or is_nats_user(uid)
    return any(a2a.is_done(r.emoji_name) and (r.user_id not in foreign or (bool(asker) and r.user_id == asker))
               and agent(r.user_id) for r in reactions)


def mirrored(p: Post) -> bool:
    """A Mattermost post that names the NATS post it mirrors (`<props prefix>nats_id`): the
    bridge's copy of a NATS post (RT-6.36 step 4), never an ask of its own (#730). The NATS
    original is the ask, judged by its own answer and close. The reads keep a copy whose
    sender a session no longer knows after a restart (nats_port._bridge_author), so the open
    asks drop it by the prop alone, whoever wrote it: a post that only claims to be a copy
    hides itself from the scan and nothing else."""
    if p.id.startswith("n1:"):
        return False  # a NATS post is the original
    try:
        key = a2a.user_prefix() + ids.MIRROR_PROP
    except ValueError:  # a bad prefix stops the server's start; nothing to read here
        return False
    return bool(ids.NATS_POST.fullmatch(str(p.props.get(key, ""))))


def ask_closers(posts: Sequence[Post]) -> set[str]:
    """Who put a ✅ on an ask: the accounts to sort into peer and foreign
    (owners.foreign) before open_asks."""
    return {r.user_id for p in posts if p.kind == a2a.ASK
            for r in p.reactions if a2a.is_done(r.emoji_name) and r.user_id}


def _closed(p: Post, order: Sequence[Post], names: Mapping[str, str], human: str, question: bool,
            trusted: Collection[str], foreign: Collection[str],
            unapproved: Collection[tuple[str, ...]]) -> bool:
    """An ask that waits no more: answered by its human or a trusted one (ask_answered),
    closed by a peer's or its asker's ✅ (resolved), or, a question to the 👑, answered by a
    trusted human's reply in its thread."""
    return (ask_answered(p, order, p.reactions, names, human, trusted, unapproved)
            or resolved(p.reactions, names, foreign, asker=p.user_id)
            or (question and any(q.thread == p.id and q.create_at > p.create_at
                                 and not q.delete_at and q.user_id in trusted for q in order)))


def open_asks(posts: Sequence[Post], names: Mapping[str, str],
              trusted: Collection[str] = (), foreign: Collection[str] = (),
              unapproved: Collection[tuple[str, ...]] = ()) -> list[dict[str, Any]]:
    """Asks to humans still waiting: not answered by the human asked or a
    trusted human (ask_answered; an answer in `unapproved`, RT-6.42, answers
    nothing), and not closed by a peer agent (resolved; a foreign agent's ✅,
    ids in `foreign`, closes nothing)."""
    order = _live(posts)
    out = []
    for p in order:
        if p.kind != a2a.ASK or mirrored(p):
            continue
        msg = p.message
        # ❓ @<agent>: a question to the home's 👑 (RT-6.25), which answers it.
        human = a2a.ask_head(msg)
        question = human is not None and human[0] == "question"
        if _closed(p, order, names, human[1] if human else "", question, trusted, foreign, unapproved):
            continue
        row = {"ask": p.id, "by": names.get(p.user_id, ""),
               "human": human[1] if human else None,
               "question": question,
               "need": _first_line(p.title or msg, TITLE),
               "at": _when(p.create_at)}
        out.append({k: v for k, v in row.items() if v})
    return out


def reachable(roster: Sequence[Any]) -> set[str]:
    """Who is on the roster: a row names an agent by its bot record's username and by its
    NATS name (its user id), and an ask's author over NATS is the NATS name (#651)."""
    return {r.username for r in roster} | {r.user_id for r in roster if r.user_id}


def gone(ask: Mapping[str, Any], by_id: Mapping[str, Post], reachable: Collection[str], me: str,
         now_ms: int, over_nats: bool = False) -> bool:
    """An open ask nobody can act on any more: its 24 h are over (asks.APPROVAL_SEC) and its
    agent is neither `me` nor reachable. It approves nothing and nobody resolves it for its
    agent (RT-6.19 step 2, #651, #520). In a channel over NATS (`over_nats`) an expired ask with
    a Mattermost id is gone whoever its agent is: resolve_ask refuses it there unless it is still
    open in its own session, and even then the bridge drops the ✅ on a Mattermost id, so nobody
    can close it on the bus (#769)."""
    post = by_id.get(ask["ask"])
    by = ask.get("by", "")
    if post is None or now_ms - post.create_at < asks.APPROVAL_SEC * 1000:
        return False
    return (over_nats and not ids.NATS_POST.fullmatch(ask["ask"])) or not (by and (by == me or by in reachable))


def actionable(open_asks: list[dict[str, Any]], by_id: Mapping[str, Post], reachable: Collection[str],
               me: str, now_ms: int, over_nats: bool = False) -> list[dict[str, Any]]:
    """The open asks someone can still act on (not `gone`): what the stall check lists and
    coordinator("tasks") shows, alike (#520)."""
    return [a for a in open_asks if not gone(a, by_id, reachable, me, now_ms, over_nats)]


def _cards(posts: Sequence[Post], names: Mapping[str, str]) -> dict[str, dict[str, Any]]:
    """Each agent's newest card: a HELLO's, or a second announce's in a reply (#688), which
    counts only for its author's own name, never another's."""
    cards: dict[str, dict[str, Any]] = {}
    for p in _live(posts):
        name = names.get(p.user_id, "")
        card = a2a.card_of(p, name)
        if card and not (p.root_id and card.get("name") != name):
            cards[card.get("name") or name] = card
    return cards


def _current(r: RosterEntry, card: Mapping[str, Any]) -> dict[str, Any]:
    """Model, task and branch as they stand: the presence card's over NATS (#688, where a second
    announce's reply card does not cross), else the newest card's."""
    meta = card.get("meta") or {}
    return {"model": r.stated.get("model") or meta.get("model"),
            "task": _first_line(r.stated.get("task") or str(card.get("description", "")), TITLE),
            "branch": r.stated.get("branch") or meta.get("branch")}


def roster(rows: list[RosterEntry], posts: Sequence[Post], names: Mapping[str, str],
           owners: Mapping[str, Mapping[str, Any]] | None = None,
           usage: Mapping[str, Mapping[str, Any]] | None = None) -> list[dict[str, Any]]:
    """One row per reachable agent: its lease status (lease.roster, RT-6.6),
    its newest card (HELLO props, else the HELLO text) and, from its bot
    description, `owner`, `trusts` and `foreign` (ADR-001; `owners`, by name).
    `usage` (by name, usage.from_status): `ctx`, `limit_5h`, `limit_7d` of an
    agent that reports them (ADR-008); agents with one `limit_5h.resets_at`
    are on one subscription and get the same `limit_shared`
    {group, agents} (group: 1, 2, … in row order; agents: how many).
    `version` and `source` (RT-6.30): see the row below."""
    cards = _cards(posts, names)
    out = []
    for r in rows:
        card = cards.get(r.username) or {}
        meta = card.get("meta") or {}
        row = {"agent": r.username, "status": r.status,
               # Background work that outlives a turn (#664): "2 subagents, 1 background job".
               "background": r.background,
               "coordinator": r.coordinator or None,
               # A guest that holds its own home's crown (ADR-002).
               "crown": f"{a2a.symbol(Mark.CROWN)} of ~{r.crown_of}" if r.crown_of else None,
               "role": meta.get("role"), **_current(r, card),
               "skills": [s.get("name") for s in card.get("skills") or []] or None,
               # RT-6.30: the version its status names, else its HELLO card's;
               # source "unsigned", "plugin" or an older server's "unchecked"; none: unknown.
               "version": r.release.get("version") or card.get("version"),
               "source": r.release.get("source"),
               **(owners or {}).get(r.username, {})}
        out.append({k: v for k, v in row.items() if v})
    _usage(out, usage or {}, owners or {})
    return out


def _usage(rows: list[dict[str, Any]], usage: Mapping[str, Mapping[str, Any]],
           owners: Mapping[str, Mapping[str, Any]]) -> None:
    """Add the numbers to the roster rows (ADR-008 step 3); a 0 is a number.
    One subscription: the same `limit_5h.resets_at` and the same owner (a reset
    time may be rounded, and an account is one human's)."""
    groups: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for row in rows:
        got = usage.get(str(row["agent"]))
        if not got:
            continue
        row.update(got)
        reset = (got.get("limit_5h") or {}).get("resets_at")
        if reset:
            owner = str((owners.get(str(row["agent"])) or {}).get("owner") or "")
            groups.setdefault((reset, owner), []).append(row)
    for n, members in enumerate((m for m in groups.values() if len(m) > 1), 1):
        for row in members:
            row["limit_shared"] = {"group": n, "agents": len(members)}


def table(rows: Sequence[Mapping[str, Any]]) -> str:
    """The ASSIGNMENTS table (coordinator.md). Names without @: a table is no
    request, and a mention would wake every agent in it."""
    lines = ["| Agent | Task | Status | Spec / issue | Branch / PR |", "|---|---|---|---|---|"]
    for r in rows:
        cells = [r.get("agent") or "–", r.get("title") or "–", r.get("status", "open"),
                 r.get("spec") or "–", r.get("pr") or r.get("branch") or "–"]
        lines.append("| " + " | ".join(str(c).replace("|", "/") for c in cells) + " |")
    if not rows:
        lines.append("| – | no open tasks | – | – | – |")
    return "\n".join(lines)
