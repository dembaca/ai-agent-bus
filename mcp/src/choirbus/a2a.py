"""A2A data shapes on the bus: agent cards and task states (RT-6.14).

The bus takes A2A 1.0's shapes, not its transport (as Cotal does): an agent's
identity is a subset of an A2A AgentCard, a task's state an A2A TaskState.
Both live in Mattermost post props, which only the MCP server writes and
reads; slim posts never carry them, so no model reads them unasked.

    props.agent_card  on the HELLO post (announce); its `attestation` is the
                      registrar's signed owner claim (RT-6.24)
    props.a2a         {"v": 1, "kind": <word>?, "state": <TaskState>?,
                       "intent": "action" | "reply" | "fyi"?, "to": "all"?,
                       "pr": <number>?, "branch": <name>?, "crown": true?}

Ids are Mattermost's: messageId = post id, contextId = thread root,
taskId = the root of a TASK thread. Posts without props (older versions,
people, hand-written) are read from their text with the same rules.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from . import symbols as _symbols
from . import config
from .model import Head

if TYPE_CHECKING:
    from .model import Post

V = 1

# What a post asks of its readers (RT-6.14): to do something, to answer, or
# nothing. An fyi post wakes only whom it names and the thread's starter.
ACTION, REPLY, FYI = "action", "reply", "fyi"

# The bus's convention words (protocol.md) → (bus status, A2A TaskState, intent).
# Status is what ASSIGNMENTS shows; None: the word moves no task.
WORDS: dict[str, tuple[str | None, str | None, str]] = {
    "TASK": ("open", "submitted", ACTION),
    "DELEGATE": ("open", "submitted", ACTION),
    "ACK": ("active", "working", FYI),
    "PROGRESS": ("active", "working", FYI),
    "BLOCKED": ("blocked", "input-required", REPLY),
    "WAITING": ("blocked", "input-required", FYI),
    "RESULT": ("review", "input-required", FYI),
    "DONE": ("done", "completed", FYI),
    "NO": ("open", "rejected", REPLY),
    "CANCEL": ("canceled", "canceled", ACTION),
    "HELLO": (None, None, FYI),
    "IDLE": (None, None, FYI),
    "BYE": (None, None, FYI),
    "HANDOVER": (None, None, ACTION),
    "ASSIGNMENTS": (None, None, FYI),
}
_NONE = (None, None, None)
# Kinds the server sets itself, not read from a word; both ask for an answer.
ASK = "ask"
PERMISSION = "permission"
# The server's reminder of an open ask (RT-6.19): fyi for agents, no activity.
REMINDER = "reminder"
# The line `🙋 ask <ask id>` ask_human posts in the thread it came from, which
# humans read as `🙋 <headline>` linked (RT-6.15 step 2): a pointer to the ask,
# never an ask itself (RT-6.11 step 1, RT-6.19).
ASK_LINK = "ask_link"
# The 👑's acknowledgement of an ask mode switch (RT-6.25 step 2): fyi.
ASK_MODE = "ask_mode"
# The coordinator's one hint under a pinned mandate post when the registrar's keys are
# pinned and the post mandates nothing (RT-6.26 step 8): fyi.
MANDATE = "mandate"
# The server's one line in the agent's HELLO thread when its context reaches
# usage.CTX_LINE_AT (ADR-008 step 4, RT-6.6 step 9): fyi, not the agent's post.
USAGE = "usage"
# The server's line in the home when it took the crown over (ADR-007 step 4, RT-6.6
# step 10): fyi, for people; props.a2a.holder names the holder it took it from.
CROWN_TAKEN = "crown_taken"
# The server's line in the home when the crown moved to its agent without a take or a
# handover (ADR-007 amendment 2 point 2, RT-6.6 step 11): fyi, for people; props.a2a.from,
# to and why. Told, never believed: no server acts on one (crownmove.py).
CROWN_MOVED = "crown_moved"
_OWN = (ASK, PERMISSION, REMINDER, ASK_LINK, ASK_MODE, MANDATE, USAGE, CROWN_TAKEN, CROWN_MOVED)
# Posts the server sends on its own: no post of the agent's, so they neither undo
# a sign-off (ownpost.py) nor count as its activity (stall.py).
SERVER_OWN = (REMINDER, USAGE, CROWN_TAKEN, CROWN_MOVED)
# An agent's posts no other agent needs a turn for: they wake nobody and enter no
# digest (the roster carries the number, RT-6.6 steps 9 and 10). Only an agent's
# props count.
QUIET = (USAGE, CROWN_TAKEN, CROWN_MOVED)
# The wire door of the core (arc42 §5.1): the meanings the core speaks in
# (model.Mark, Answer, StatusMark) and what they look like in Mattermost
# (symbols.py, the one place that knows the characters and shortcodes).
symbol = _symbols.symbol
custom_emoji = _symbols.custom_emoji
custom_symbol = _symbols.custom_symbol
answer_symbol = _symbols.answer_symbol
strip_crown = _symbols.strip_crown
with_crown = _symbols.with_crown
ask_head = _symbols.ask_head
answer_of = _symbols.answer_of
choice_of = _symbols.choice_of
console_reaction = _symbols.console_reaction
clean_answer_mark = _symbols.clean_answer_mark
answer_marks = _symbols.answer_marks
status_emoji = _symbols.status_emoji
status_of = _symbols.status_of
done_reaction = _symbols.done_reaction
is_done = _symbols.is_done
receipt_reaction = _symbols.receipt_reaction
receipt_of = _symbols.receipt_of
mandate_crown = _symbols.mandate_crown


def head(message: str) -> Head:
    """What a post's text opens with: the crown, an ask mark, an ask link line."""
    return _symbols.parse_head(message)


def status_word(message: str) -> str | None:
    """The bus word a status post starts with, after an optional crown, plain
    or in backticks (RT-6.14 step 2); None when it starts with none."""
    m = _symbols.status_head(message or "")
    return m[3] if m else None
# props.a2a.to: the post is for every agent in the channel (RT-6.11, RT-6.2).
ALL = "all"

# The debug categories a home's registrar record may hold (RT-6.31, ADR-010), in
# the registrar's canonical order; here, beside the props, since one is named
# after them. Calls and props describe the post itself (RT-6.31 step 6).
DEBUG_CALLS, DEBUG_PROPS = "calls", "props"
# `crown` (#243) is no line of an event: it logs the NATS crown's view at each tick (RT-6.38 step 9).
DEBUG_CROWN = "crown"
DEBUG_CATEGORIES = ("wake", "identity", "sig", "asks", DEBUG_CALLS, DEBUG_PROPS, DEBUG_CROWN)

# The first word after an optional 👑, emoji or markdown; upper case only, so
# "No worries" is no NO. `PR #57` (or a PR link) is a RESULT.
# What a post names, read at write time into props.a2a and from the text of
# posts without (RT-6.14 step 3): its PR (PR #n, MR !n, a pull or merge
# request URL; the last one) and its branch.
_PR = re.compile(r"(?:\bPR\s*#|\bMR\s*!|/pull/|/merge_requests/)(\d+)", re.I)
_BRANCH = re.compile(r"\bbranch(?:/PR)?:?\s+([\w.]*[-/][\w./-]*\w)")
_FIRST = re.compile(r"^[^\w@#]*([A-Z]{2,11})(?![A-Za-z])")
_PR_FIRST = re.compile(r"^[^\w@#]*PR\s*#\d+", re.I)


def word(message: str) -> str | None:
    """The convention word a message starts with, or None."""
    text = message or ""
    if _PR_FIRST.match(text):
        return "RESULT"
    m = _FIRST.match(text)
    return m[1] if m and m[1] in WORDS else None


def styled(message: str) -> str:
    """A status post as the server writes it (RT-6.14 step 2): its bus word
    in backticks, and a blank line after the headline when more lines
    follow. Any other text stays as it is; a styled one too."""
    m = _symbols.status_head(message or "")
    if not m or m[3] not in WORDS or m[2] != m[4]:
        return message
    out = message if m[2] else f"{m[1] or ''}`{m[3]}`{message[m.end():]}"
    head, sep, rest = out.partition("\n")
    if sep and rest.strip() and rest.split("\n", 1)[0].strip():
        out = f"{head}\n\n{rest}"
    return out


def lead(message: str, kind: str = "") -> str:
    """The message with `kind` as its first word (RT-6.14): props come from the
    text, so both say the same. A text that starts with it stays as it is;
    an unknown kind, or a text that starts with another word, is refused."""
    k = kind.strip().upper()
    if not k or word(message) == k:
        return message
    if k not in WORDS:
        raise ValueError(f"kind must be one of {', '.join(WORDS)}")
    m = _FIRST.match(message or "")
    if m and m[1] in WORDS:
        raise ValueError(f"kind is {k} but the message starts with {m[1]}: drop one")
    if not message.strip():
        return k
    body = message.lstrip()
    # a table or list on the headline would not render: it starts below it
    return f"{k}\n\n{body}" if _symbols.opens_with_block(body) else f"{k} · {body}"


def status(kind: str | None) -> str | None:
    return WORDS.get((kind or "").upper(), _NONE)[0]


def state(kind: str | None) -> str | None:
    if kind == ASK:
        return "input-required"
    if kind == PERMISSION:
        return "auth-required"
    return WORDS.get((kind or "").upper(), _NONE)[1]


def intent(kind: str | None) -> str | None:
    if kind in (ASK, PERMISSION):
        return REPLY
    if kind in (REMINDER, ASK_MODE, MANDATE, USAGE, CROWN_TAKEN, CROWN_MOVED):
        return FYI
    return WORDS.get((kind or "").upper(), _NONE)[2]


def pr(message: str) -> int | None:
    """The PR a text names, the last one (RT-6.14 step 3)."""
    found = _PR.findall(message or "")
    return int(found[-1]) if found else None


def branch(message: str) -> str | None:
    """The branch a text names, the last one (RT-6.14 step 3)."""
    found = _BRANCH.findall(message or "")
    return str(found[-1]) if found else None


def annotate(message: str = "", to: str = "", kind: str = "",
             crown: bool = False, home: str = "") -> dict[str, Any] | None:
    """props.a2a for a post the server writes, or None for a plain message.
    kind: one the server sets itself (ask, permission, reminder); else the first word.
    pr, branch: what the text names. crown: the author held the crown when it
    posted (RT-6.14 step 3). home: the author's home, on a post in a guest
    channel (RT-6.22)."""
    w = kind or word(message)
    named = {"pr": pr(message), "branch": branch(message), "crown": crown or None,
             "home": home or None}
    if w is None and not to and not any(named.values()):
        return None
    out: dict[str, Any] = {"v": V}
    if w is not None:
        out["kind"] = w if w in _OWN else w.lower()
        for key, value in (("state", state(w)), ("intent", intent(w))):
            if value:
                out[key] = value
    if to:
        out["to"] = to
    out.update((k, v) for k, v in named.items() if v)
    return out


def props(message: str = "", to: str = "", kind: str = "",
          card: dict[str, Any] | None = None, crown: bool = False,
          home: str = "") -> dict[str, Any] | None:
    """The props of a post the server writes: the agent's card on its HELLO,
    props.a2a (annotate); None for a plain message."""
    out: dict[str, Any] = {"agent_card": card} if card else {}
    note = annotate(message, to, kind, crown, home)
    if note:
        out["a2a"] = note
    return out or None


def crown_moved_props(old: str, new: str, why: str) -> dict[str, Any]:
    """The props of the server's `crown_moved` line (ADR-007 amendment 2 point 2, #539): the kind
    and who had it, who has it, why; told, never believed (no server acts on them)."""
    out = props(kind=CROWN_MOVED) or {}
    out["a2a"] = {**out.get("a2a", {}), "from": old, "to": new, "why": why}
    return out


# RT-6.16 step 8: the props an agent may add to its own posts (post_message,
# reply_in_thread): only keys with the configured prefix, for what a caller outside
# the bus (a bridge) reads from them. The bus's own keys (a2a, agent_card, ...) never
# start with it (a prefix that one of them, or a Mattermost key, starts with is
# refused at start), so no caller can overwrite them; `<prefix>system` is the bus's
# alone. The prefix is one setting of the whole bus: CB_PROPS_PREFIX, the same on
# every server, default `x_`.
PREFIX_ENV = "CB_PROPS_PREFIX"
DEFAULT_PREFIX = "x_"
_PREFIX = re.compile(r"[a-z][a-z0-9]*_")
# The per-turn instructions name the prefix ("props keys start with <prefix>"),
# so an absurd one would grow the text every turn; 16 characters are far more
# than a prefix needs (x_, bgl_, abc1_).
PREFIX_MAX = 16
# The first `_`-segment of the keys the bus or Mattermost writes into post props
# (a prefix is one segment ending in `_`, so it clashes exactly when it names the
# first segment of one of them); `a2a_` stays the bus's namespace.
_RESERVED_SEGMENTS = frozenset({
    "a2a_", "agent_", "from_", "override_", "webhook_", "channel_", "disable_", "icon_",
    "ai_", "add_", "new_", "old_", "remove_", "previewed_", "unsafe_", "requested_",
    "persistent_", "app_", "message_", "mention_", "attachments_", "username_"})


def user_prefix(environ: Mapping[str, str] | None = None) -> str:
    """The props prefix: CB_PROPS_PREFIX, else `x_`. Raises ValueError for one
    that is not `[a-z][a-z0-9]*_` or that a key of the bus or of Mattermost
    starts with (the server checks it when it starts)."""
    raw = config.env(PREFIX_ENV, environ=environ).strip()
    prefix = raw or DEFAULT_PREFIX
    if not _PREFIX.fullmatch(prefix):
        raise ValueError(f"{PREFIX_ENV}={raw!r} is no props prefix: lower-case letters and digits, "
                         "starting with a letter, ending with _ (for example x_ or abc_)")
    if len(prefix) > PREFIX_MAX:
        raise ValueError(f"{PREFIX_ENV}={prefix!r} is longer than {PREFIX_MAX} characters; "
                         "the instructions name it on every turn")
    if prefix in _RESERVED_SEGMENTS:
        raise ValueError(f"{PREFIX_ENV}={prefix!r} could clash with a key of the bus or of "
                         "Mattermost: choose another")
    return prefix


def system_key() -> str:
    """The prop that marks a system reply of the bus (RT-6.16 step 9)."""
    return f"{user_prefix()}system"


USER_PROPS_MAX = 2000  # serialised characters


# The keys the bridge sets on its copies (`services/bridge/internal/mirror`): a caller may not
# claim one. A forged `<prefix>nats_id` would make a session take another agent's post for a copy
# of its own and drop it, or re-root a person's reply onto its ask (#441's Fable read).
BRIDGE_KEYS = frozenset({"nats_id", "nats_root", "shown_as", "ask_card", "ask_answers", "ask_to",
                         "a2a_kind"})


def user_props(raw: object) -> tuple[dict[str, Any], str]:
    """The caller's props and "", or {} and why they are refused: not an
    object, a key without the prefix, the bus's own `<prefix>system` or a key the bridge
    sets on its copies (`BRIDGE_KEYS`), or too long."""
    if raw is None or raw == {}:
        return {}, ""
    if not isinstance(raw, Mapping):
        return {}, "props must be an object"
    prefix, system = user_prefix(), system_key()
    bad = sorted(str(k) for k in raw
                 if not str(k).startswith(prefix) or k == system
                 or str(k)[len(prefix):] in BRIDGE_KEYS)
    if bad:
        return {}, (f"props: only keys starting with {prefix} are allowed, and {system} "
                    f"is the bus's own; so are the keys the bridge sets on copies "
                    f"({', '.join(sorted(BRIDGE_KEYS))}) (refused: {', '.join(bad)})")
    try:
        size = len(json.dumps(raw, ensure_ascii=False))
    except (TypeError, ValueError):
        return {}, "props must be JSON"
    if size > USER_PROPS_MAX:
        return {}, f"props are {size} characters, at most {USER_PROPS_MAX}"
    return dict(raw), ""


def with_user(bus: dict[str, Any] | None, user: Mapping[str, Any]) -> dict[str, Any] | None:
    """The bus's props with the caller's beside them: the bus's keys win."""
    out = {**user, **(bus or {})}
    return out or None


def system(post: Post) -> bool:
    """A post the bus wrote as a system reply (props.<prefix>system, RT-6.16 step 9).
    Anyone can write props: callers honour it only for a bus agent's post."""
    return post.props.get(system_key()) is True


def intent_of(post: Mapping[str, Any]) -> str | None:
    """A post's intent, from its props only: older posts and people's have
    none. Anyone can write props through the API, so callers honour it only
    for an agent's post (server.py), and never for the wake gate (gate.py)."""
    props = post.get("props")
    a2a = props.get("a2a") if isinstance(props, Mapping) else None
    value = a2a.get("intent") if isinstance(a2a, Mapping) else None
    return value if value in (ACTION, REPLY, FYI) else None


def to_all(post: Mapping[str, Any]) -> bool:
    """The post says it is for every agent. Anyone can write props through the
    API, so this tells who it is for, never who wrote it (gate.py)."""
    props = post.get("props")
    a2a = props.get("a2a") if isinstance(props, Mapping) else None
    return isinstance(a2a, Mapping) and a2a.get("to") == ALL


def _note(post: Mapping[str, Any]) -> Mapping[str, Any]:
    props = post.get("props")
    a2a = props.get("a2a") if isinstance(props, Mapping) else None
    return a2a if isinstance(a2a, Mapping) else {}


def pr_of(post: Mapping[str, Any]) -> int | None:
    """A post's PR: from its props, else from its text (old posts, people's)."""
    value = _note(post).get("pr")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return pr(str(post.get("message", "")))


def branch_of(post: Mapping[str, Any]) -> str | None:
    """A post's branch: from its props, else from its text."""
    value = _note(post).get("branch")
    return value if isinstance(value, str) and value else branch(str(post.get("message", "")))


def crowned(post: Mapping[str, Any]) -> bool:
    """The server wrote the post while its author held the crown. Anyone can
    write props through the API, so callers honour it only for an agent's post
    (tasks.py); a 👑 in the text counts for nothing."""
    return _note(post).get("crown") is True


def kind_of(post: Mapping[str, Any]) -> str | None:
    """A post's kind: from its props, else from its text (upper case)."""
    a2a = (post.get("props") or {}).get("a2a")
    if isinstance(a2a, Mapping) and a2a.get("kind"):
        k = str(a2a["kind"])
        return k if k in _OWN else k.upper()
    message = str(post.get("message", ""))
    opening = _symbols.parse_head(message)
    if opening.ask_link:
        return ASK_LINK
    if opening.ask:
        return ASK
    return word(message)


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:40] or "skill"


def skills(capabilities: str) -> list[dict[str, str]]:
    """AgentSkill subset ({id, name}) from announce's capabilities (names only)."""
    names = [c.strip() for c in re.split(r"[,;]", capabilities or "") if c.strip()]
    return [{"id": _slug(n), "name": n} for n in names if n not in ("–", "-")]


def card(
    *,
    name: str,
    task: str,
    version: str,
    capabilities: str = "",
    project: str = "",
    branch: str = "",
    model: str = "",
    role: str = "member",
    kind: str = "session",
    responsible: str | None = None,
    trusted: list[str] | None = None,
    push: bool = False,
    relay: bool = False,
    attestation: str = "",
) -> dict[str, Any]:
    """The agent's card: A2A field names where A2A has them, the rest in meta;
    `attestation`, the registrar's signed owner claim, beside them (RT-6.24)."""
    caps: dict[str, Any] = {"pushNotifications": push}
    if relay:
        caps["extensions"] = [{"uri": "urn:mm-agent-bus:permission-relay"}]
    meta = {"project": project, "branch": branch, "model": model, "role": role,
            "kind": kind, "for": responsible or "", "trusts": trusted or []}
    return {"v": V, "name": name, "description": task, "version": version,
            "skills": skills(capabilities), "capabilities": caps,
            "meta": {k: v for k, v in meta.items() if v},
            **({"attestation": attestation} if attestation else {})}


# The HELLO announce writes (RT-6.14 step 1): `` `HELLO` · **<task>** ``, a
# blank line, project · branch · model · role, then
# `for <who> · trusts <names> · can: <caps>` (before the backticks and the
# blank line came in, the same three lines without them).
_HELLO_HEAD = re.compile(r"\bHELLO`?\s+·\s+(.*)$")
_HELLO_WHO = re.compile(r"^for\s+(.*?)\s+·\s+trusts\s+(.*?)\s+·\s+can:\s*(.*)$")
# Before 0.65.4: `HELLO @<name>`, then one `key: value` line per field.
_HELLO_FIELDS = re.compile(r"^(task|model|capabilities|role):\s*(.*)$")
_HELLO_PAIR = re.compile(r"^(project|for):\s*(.*?)\s+·\s+(branch/PR|trusts):\s*(.*)$")


def _compact_hello(lines: list[str]) -> dict[str, str] | None:
    """The three-line HELLO's fields, under the old names; None for another form."""
    head = _HELLO_HEAD.search(lines[0]) if lines else None
    who = _HELLO_WHO.match(lines[2]) if len(lines) > 2 else None
    if not (head and who):
        return None
    # The model may hold " · " itself: project and branch lead, the role ends.
    parts = [p.strip() for p in lines[1].split(" · ")]
    role = parts.pop() if len(parts) > 2 and parts[-1] in ("coordinator", "member") else "member"
    project, branch = ([p.strip("`") for p in parts[:2]] + ["", ""])[:2]
    return {"task": head[1].strip().removeprefix("**").removesuffix("**").strip(),
            "project": project, "branch/PR": branch, "model": " · ".join(parts[2:]),
            "role": role, "for": who[1], "trusts": who[2], "capabilities": who[3]}


def card_of(post: Post, name: str = "") -> dict[str, Any] | None:
    """A HELLO post's card: props.agent_card, else read from the HELLO text
    (the three lines announce writes, or the seven before 0.65.4); None for
    any other post. `name` is the post's author: the three lines name none."""
    stored = post.props.get("agent_card")
    if isinstance(stored, Mapping) and stored.get("name"):
        return dict(stored)
    message = post.message
    if word(message) != "HELLO":
        return None
    lines = [x.strip() for x in message.splitlines() if x.strip()]  # blank lines aside
    compact = _compact_hello(lines)
    fields: dict[str, str] = compact or {}
    for line in [] if compact else lines[1:]:
        # Two lines hold two fields each; values may contain " · " themselves.
        pair = _HELLO_PAIR.match(line)
        if pair:
            fields[pair[1]], fields[pair[3]] = pair[2].strip(), pair[4].strip()
            continue
        m = _HELLO_FIELDS.match(line)
        if m:
            fields[m[1]] = m[2].strip()
    m = None if compact or not lines else re.search(r"@([\w.-]+)", lines[0])
    found = card(
        name=name or (m[1] if m else ""), task=fields.get("task", ""), version="",
        capabilities=fields.get("capabilities", ""), project=fields.get("project", ""),
        branch="" if fields.get("branch/PR") in (None, "–") else fields["branch/PR"],
        model=fields.get("model", ""), role=fields.get("role", "member"),
        responsible=(fields.get("for") or "").split(" (")[0].strip("– ") or None,
        trusted=[t.strip() for t in fields.get("trusts", "").split(",") if t.strip("– ")],
    )
    found.pop("version", None)
    return found


def attachment_props(fields: list[tuple[str, str, bool]], *, fallback: str,
                     urgent: bool, title: str = "") -> dict[str, Any]:
    """Props for a message attachment: a card with an optional title and
    (title, value, short) fields, red when urgent, else amber."""
    return {"attachments": [{
        "color": "#d24b4e" if urgent else "#e8a317",
        "fallback": fallback,
        **({"title": title} if title else {}),
        "fields": [{"title": t, "value": v, "short": s} for t, v, s in fields],
    }]}


ASK_CARD_FIELDS = ("Decision", "Answer")  # the two a reader needs (RT-6.11)


def ask_card(post: Any) -> dict[str, str]:
    """The fields of an ask's card that a reading agent needs (RT-6.11): the
    `Decision` that a 👍 approves and the `Answer` line naming the offered
    alternatives; {} for a post without such a card. Takes a Post (its props)
    or a raw post mapping. Data only: anyone may write a post's props, so a
    caller must check that the post is an ask from an agent before showing
    them (slim.post).

    Two `Answer` fields are no answer: a card with two would have the last win,
    and the reader may well have read the first (`\"\"` for the field then, so
    the caller offers no alternatives at all)."""
    props = post.props if hasattr(post, "props") else (
        post.get("props") if isinstance(post, Mapping) else None)
    cards = props.get("attachments") if isinstance(props, Mapping) else None
    card = cards[0] if isinstance(cards, list) and cards else None
    fields = card.get("fields") if isinstance(card, Mapping) else None
    out: dict[str, str] = {}
    seen: dict[str, int] = {}
    for f in fields if isinstance(fields, list) else []:
        if not isinstance(f, Mapping):
            continue
        title, value = f.get("title"), f.get("value")
        if not isinstance(title, str) or title not in ASK_CARD_FIELDS:
            continue
        key = title.lower()
        seen[key] = seen.get(key, 0) + 1
        if isinstance(value, str) and value.strip() and seen[key] == 1:
            out[key] = value
        elif seen[key] > 1:
            out[key] = ""  # ambiguous: the reader cannot know which one was seen
    return out


def ask_answer_list(post: Any) -> list[str]:
    """The alternatives an ask offers, by position (RT-6.11, issue #30).

    The `Answer` line is what the human saw, so it is the authority: `props.ask_answers`
    is only an abbreviation of it, taken when it says the same thing. A prop that
    disagrees is ignored — a foreign agent could otherwise show "👍 = go" and write
    ["no-go", "go"] into props, and the human's 👍 would read as the opposite. The
    prop is checked like `ask_human` accepts answers: two to four non-empty lines
    without a line break."""
    shown = ask_answers(ask_card(post).get("answer", ""))
    props = post.props if hasattr(post, "props") else (
        post.get("props") if isinstance(post, Mapping) else None)
    kept = props.get("ask_answers") if isinstance(props, Mapping) else None
    if (isinstance(kept, list) and 2 <= len(kept) <= 4
            and all(isinstance(a, str) and a.strip() and "\n" not in a for a in kept)
            and [a for a in kept] == shown):
        return [str(a) for a in kept]
    return shown


def ask_answers(answer_line: str) -> list[str]:
    """The alternatives an ask's `Answer` field offers, by position (RT-6.11):
    `👍 = A · 👎 = B · or reply in this thread` gives ["A", "B"]; [] when the
    line offers only yes/no (`👍 = yes to the decision · 👎 = no`), which is
    the same as an ask without alternatives (asks.answer_line([], …))."""
    head, _, _ = answer_line.partition(" · or reply in this thread")
    found: list[str] = []
    for part in head.split(" · "):
        _, sep, text = part.partition(" = ")
        if not sep:
            continue
        text = text.strip()
        if text in ("yes", "no", "yes to the decision"):
            return []  # the plain yes/no line: no alternatives
        found.append(text)
    return found if 2 <= len(found) <= 4 else []


# RT-6.31: the grey attachment the server adds to its agent's post while debug is
# on, after any other (an ask's card); known by its title and fallback together.
DEBUG_TITLE, _DEBUG_FALLBACK, _DEBUG_COLOR = "debug", "MCP debug", "#8b8b8b"
# RT-6.31 step 4: a value under a key naming a secret shows as its length, at
# any depth, and so does a text that looks like a compact JWS, whatever its key;
# any other text over PROP_VALUE_MAX characters is cut.
_SECRET_KEY = re.compile(r"token|key|secret|passw|auth|bearer|credential|jwt|private|signature", re.I)
_JWS = re.compile(r"(?<![A-Za-z0-9_.-])[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}(?![A-Za-z0-9_.-])")
JWS_MIN = 40  # a shorter dotted word (a host name, a version) stays
PROP_VALUE_MAX = 500


def _is_debug(card: object) -> bool:
    return (isinstance(card, Mapping) and card.get("title") == DEBUG_TITLE
            and card.get("fallback") == _DEBUG_FALLBACK)


def with_debug(props: Mapping[str, Any] | None, text: str) -> dict[str, Any]:
    """The server's own props with the `debug` attachment holding text added
    last, after any card the post has (an ask's) (RT-6.31 step 5)."""
    out = dict(props or {})
    cards = out.get("attachments")
    kept = [c for c in cards if not _is_debug(c)] if isinstance(cards, list) else []
    out["attachments"] = [*kept, {"color": _DEBUG_COLOR, "title": DEBUG_TITLE,
                                  "fallback": _DEBUG_FALLBACK, "text": text}]
    return out


def _unjws(text: str) -> str:
    """A text with each compact-JWS look-alike as its length (RT-6.31 step 4)."""
    return _JWS.sub(lambda m: f"<{len(m[0])} chars>" if len(m[0]) >= JWS_MIN else m[0], text)


def props_view(props: Mapping[str, Any] | None, *, own: bool = False) -> dict[str, Any]:
    """A post's props as debug shows them (RT-6.31 step 4): `attachments` as one
    line with their count and titles, no text or fallback; a value under a key
    naming a secret (token, key, secret, passw, auth, bearer, credential, jwt,
    private, signature; any case, any depth) and a compact-JWS look-alike as
    their length; every other text over PROP_VALUE_MAX characters cut. `own`:
    the server's own props (`props out`), whose `debug` attachment is left out;
    in anyone else's (`props in`) a card titled `debug` counts like any other,
    so a post cannot hide a card behind that title."""
    def length(value: object) -> str:
        n = len(value) if isinstance(value, str) else len(json.dumps(value, default=str))
        return f"<{n} chars>"

    def counted(card: object) -> bool:
        return not (own and _is_debug(card))

    def cards(value: list[Any]) -> str:
        shown = [c for c in value if counted(c)]
        titles = [_unjws(" ".join(str(c.get("title"))[:100].split())) for c in shown
                  if isinstance(c, Mapping) and c.get("title")]
        return (f"[{len(shown)} card{'' if len(shown) == 1 else 's'}"
                + (f", title: {'; '.join(titles)}" if titles else "") + "]")

    def shown(key: object, value: object) -> object:
        if isinstance(key, str) and _SECRET_KEY.search(key):
            return length(value)
        if isinstance(value, Mapping):
            return {str(k): shown(k, v) for k, v in value.items()
                    if not (k == "attachments" and isinstance(v, list) and not any(map(counted, v)))}
        if isinstance(value, list):
            return cards(value) if key == "attachments" else [shown("", v) for v in value]
        if isinstance(value, str):
            value = _unjws(value)
            return value[:PROP_VALUE_MAX] + "…" if len(value) > PROP_VALUE_MAX else value
        return value

    out = shown("", dict(props or {}))
    return out if isinstance(out, dict) else {}
