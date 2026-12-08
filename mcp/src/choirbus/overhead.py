"""Token overhead of the bus in a Claude Code session, from its transcript (RT-6.9).

The transcript books every model request with its exact usage (input, cache
read, cache write, output). Two kinds of cost are the bus's:

- requests that exist only because of the bus: turns an agent's message, the
  listener or the Stop hook started, and rounds whose only input is the
  result of bus tools. Their whole usage counts, exactly.
- the bus's share of every other request: the fixed text (instructions, tool
  docs, skill) and what the bus put into the context since the last
  compaction (bus tool calls and results, loaded tool schemas, pushed
  messages, hook texts). Characters at CHARS_PER_TOKEN, as a share of the
  request's input; output only for the bus tool calls the model wrote.

A turn a trusted human starts over the bus is work, not overhead: it stands for
a prompt typed in the terminal. The totals of all requests come along, since
the transcript has them anyway. Only the main thread counts (no subagents).

The token split (method 1, an estimate; the totals stay exact) puts every token of
a request into one of three categories, per token type: task work, bus overhead and
multi-agent coordination (RT-6.9 step 2). It is by content, not by cause: the same
pass keeps the context's segments since the last compaction, each with its category
and characters; lays the request's exact token types over them by position (cache
read covers the oldest part, then cache write 1 h, 5 min, fresh input); sizes the
tool calls of the output exactly and splits the rest of it (text, thinking) by the
categories of the new input that drove the request (the driver rule, a convention).
Task work is the rest: all minus overhead minus coordination, never below 0.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_left
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from . import a2a, session_file

# In the MCP tool names. The old names stay here alone (#356's last step, the 👑's decision):
# this module counts transcripts, also old ones, where `ai-agent-bus` (before 0.111.0) and
# `mattermost-agent-bus` (before 0.96.0) meant the bus; nothing else reads them since 0.113.0.
BUS = ("ai-agent-bus", "mattermost-agent-bus", "choirbus")
# Transcripts from before 0.96.0 carry the plugin's old name, those after the rename its new one.
CHANNEL = ('<channel source="plugin:ai-agent-bus:', '<channel source="plugin:mattermost-ai-agent-bus:',
           '<channel source="plugin:choirbus:')
TRUSTED = 'from_trusted_human="true"'
SKILL = "choirbus"
# The skill's names: today's and the one before the rename, for old transcripts (#356).
SKILLS = (SKILL, "ai-agent-bus")
# The listener under its name and under its name before the rename, for old transcripts (#356).
LISTENERS = ("choirbus-listen.sh", "mm-agent-listen.sh")
CHARS_PER_TOKEN = 4
KEYS = ("in", "read", "w5m", "w1h", "out")
_FUNCTION = re.compile(r"<function>.*?</function>", re.S)
_TOOL_USE_ID = re.compile(r"<tool-use-id>([^<]+)</tool-use-id>")
_TAG_KIND = re.compile(r'\bkind="([^"]*)"')
# A pushed tag: its head (the attributes) and its body; the body cannot hold another
# tag (channel.inert breaks one up), so several tags in one message split apart.
_TAG = re.compile(r"(<channel\b[^>]*>)(.*?)(</channel>)", re.S)
# The first line of the bus skill's text, naming its directory: the skill's own
# folder in the plugin (`…/skills/choirbus`); its side files lie there.
_SKILL_DIR = re.compile(r"^Base directory for this skill: (\S*/skills/(?:ai-agent-bus|choirbus))/?\s*$")

# The token split (RT-6.9 step 2): its method number on the line, its categories, and
# which bus tool's call and result go where. Own posts go by their bus word: HELLO, IDLE
# and BYE are overhead, every other word and a plain reply coordination. A bus tool not
# named here (a later one) counts as overhead.
METHOD = 1
TASK, OVERHEAD, COORDINATION = 0, 1, 2
# The bus words that are overhead. stats.OVERHEAD_WORDS is this set plus `other` (the
# traffic counts of stage 1) and the console's stats page shows the same, so the
# token split and the traffic map own posts alike (mcp/tests/test_stats.py holds
# stats.CATEGORY_OF to this set).
OVERHEAD_WORDS = frozenset({"HELLO", "IDLE", "BYE"})
_COORDINATING = frozenset({"ask_human", "resolve_ask", "coordinator", "get_file", "attach",
                           "get_thread", "list_recent"})
_POSTING = frozenset({"post_message", "reply_in_thread"})
# Pushed tags that are the bus's own whole: the channel check, a digest (its peers' posts
# included, the issue's default), and a server event (no post id: a stall, an ask's route).
_OWN_TAGS = frozenset({"channel_check", "digest"})


def _bus(text: str) -> bool:
    return any(b in text for b in BUS)


@dataclass
class Fixed:
    """The bus's text in the context of every request, in characters."""

    instructions: int
    tools: int       # tool docs: in every request unless the tools are deferred
    skill: int       # once the skill is loaded


def _ts(entry: dict[str, Any]) -> float:
    try:
        return datetime.fromisoformat(str(entry.get("timestamp", "")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _usage(u: dict[str, Any]) -> dict[str, int]:
    w1h = int((u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0)
    write = int(u.get("cache_creation_input_tokens") or 0)
    return {"in": int(u.get("input_tokens") or 0), "read": int(u.get("cache_read_input_tokens") or 0),
            "w5m": max(0, write - w1h), "w1h": w1h, "out": int(u.get("output_tokens") or 0)}


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(_text(c.get("text", c.get("content", ""))) if isinstance(c, dict) else str(c)
                       for c in content)
    return ""


def _ours(text: str) -> bool:
    """A Stop hook's feedback or a hook text from this plugin."""
    return "Mattermost" in text or "HELLO thread" in text or any(s in text for s in LISTENERS)


def _tool_category(name: str, inp: dict[str, Any]) -> int:
    """A bus tool's call and result: its category (RT-6.9 step 2)."""
    tool = name.rsplit("__", 1)[-1]
    if tool in _POSTING:
        # The word as the agent passed it (`kind`), else the one the message starts with.
        word = str(inp.get("kind", "")).strip().upper()
        if word not in a2a.WORDS:
            word = a2a.word(str(inp.get("message", ""))) or ""
        return OVERHEAD if word in OVERHEAD_WORDS else COORDINATION
    return COORDINATION if tool in _COORDINATING else OVERHEAD


def _tag(text: str) -> list[tuple[int, int]]:
    """Pushed <channel> tags, one or several in a message: each envelope is overhead,
    each body coordination, or task work for a trusted human's prompt, by its own head;
    the bus's own tags are overhead whole, as is everything outside the tags."""
    bodies = {TASK: 0, COORDINATION: 0}
    for m in _TAG.finditer(text):
        head = m[1]
        k = _TAG_KIND.search(head)
        kind = k[1] if k else ""
        if kind in _OWN_TAGS or (kind != "reaction" and "post_id=" not in head):
            continue
        bodies[TASK if TRUSTED in head else COORDINATION] += len(m[2])
    return [(OVERHEAD, len(text) - bodies[TASK] - bodies[COORDINATION]),
            (TASK, bodies[TASK]), (COORDINATION, bodies[COORDINATION])]


def _events(body: str) -> list[tuple[int, int]]:
    """A wait_for_events result (or one of its content blocks, an item each): empty is
    overhead; else the message bodies are coordination (task work from a trusted human),
    the server's own events and the JSON around the bodies overhead. What does not parse
    is overhead, never task work."""
    try:
        items: Any = json.loads(body)
        if isinstance(items, dict) and isinstance(items.get("result"), str):
            items = json.loads(items["result"])
    except ValueError:
        return [(OVERHEAD, len(body))]
    if isinstance(items, dict) and "result" in items:
        items = items["result"]
    if isinstance(items, dict):
        items = [items]                               # one item per content block
    if not isinstance(items, list):
        return [(OVERHEAD, len(body))]
    parts = {TASK: 0, COORDINATION: 0}
    for item in items:
        post = item.get("post") if isinstance(item, dict) else None
        if not isinstance(post, dict) or (not post.get("id") and item.get("kind") != "reaction"):
            continue                                  # the server's own: overhead
        parts[TASK if item.get("from_trusted_human") is True else COORDINATION] += len(str(post.get("message", "")))
    bodies = parts[TASK] + parts[COORDINATION]
    return [(OVERHEAD, max(0, len(body) - bodies)), (TASK, parts[TASK]), (COORDINATION, parts[COORDINATION])]


class _Context:
    """The context's segments since the last compaction, in order: each a category and
    its characters, held as running sums so a request's split is a binary search."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.ends: list[float] = [0.0]                 # characters up to each segment's end
        self.cats: list[int] = [TASK]
        self.sums: list[tuple[float, float, float]] = [(0.0, 0.0, 0.0)]
        self.new = [0.0, 0.0, 0.0]                     # input since the last request, by category

    def add(self, cat: int, chars: float, new: bool = True) -> None:
        if chars <= 0:
            return
        s = list(self.sums[-1])
        s[cat] += chars
        self.ends.append(self.ends[-1] + chars)
        self.cats.append(cat)
        self.sums.append((s[0], s[1], s[2]))
        if new:
            self.new[cat] += chars

    def add_split(self, chars: float, shares: list[float], new: bool = True) -> None:
        for cat in (TASK, OVERHEAD, COORDINATION):
            self.add(cat, chars * shares[cat], new)

    def before(self, q: float) -> list[float]:
        """The characters of each category in the first q characters."""
        if q >= self.ends[-1]:
            return list(self.sums[-1])
        i = bisect_left(self.ends, q)
        out = list(self.sums[i - 1])
        out[self.cats[i]] += q - self.ends[i - 1]
        return out

    def shares(self) -> list[float]:
        total = self.ends[-1]
        return [x / total for x in self.sums[-1]] if total else [1.0, 0.0, 0.0]

    def driver(self) -> list[float]:
        total = sum(self.new)
        return [x / total for x in self.new] if total else [1.0, 0.0, 0.0]


_ORDER = ("read", "w1h", "w5m", "in")         # the input's token types from the front


def _input_split(u: dict[str, int], head: int, ctx: _Context) -> list[dict[str, float]]:
    """RT-6.9 step 2: the request's exact input types laid over its context by position.
    The harness's baseline (its system prompt and tools) is the front, the remainder of
    the input once the bus's fixed text (`head` characters) and the segments are counted
    at CHARS_PER_TOKEN, scaled down when they would exceed the exact input."""
    total = sum(u[k] for k in _ORDER)
    known = (head + ctx.ends[-1]) / CHARS_PER_TOKEN
    scale = min(1.0, total / known) if known else 0.0
    base = total - scale * known

    def at(p: float) -> list[float]:
        if p <= base or scale <= 0:
            return [min(p, base), 0.0, 0.0]
        q = (p - base) / scale * CHARS_PER_TOKEN
        c = [0.0, min(q, head), 0.0] if q <= head else ctx.before(q - head)
        if q > head:
            c[OVERHEAD] += head
        return [base + scale * c[TASK] / CHARS_PER_TOKEN, scale * c[OVERHEAD] / CHARS_PER_TOKEN,
                scale * c[COORDINATION] / CHARS_PER_TOKEN]

    out: list[dict[str, float]] = [{}, {}, {}]
    lo, edge = [0.0, 0.0, 0.0], 0.0
    for k in _ORDER:
        edge += u[k]
        hi = at(edge)
        for cat in (TASK, OVERHEAD, COORDINATION):
            out[cat][k] = max(0.0, hi[cat] - lo[cat])
        lo = hi
    return out


class _Count:
    def __init__(self, since: float, until: float | None = None) -> None:
        self.since, self.until = since, until
        self.reqs = self.bus_reqs = 0
        self.all = dict.fromkeys(KEYS, 0)
        self.bus = dict.fromkeys(KEYS, 0.0)
        # The token split (method 1): overhead and coordination per token type, and the
        # requests whose whole new input was of one category.
        self.ovh = dict.fromkeys(KEYS, 0.0)
        self.coord = dict.fromkeys(KEYS, 0.0)
        self.req_ovh = self.req_coord = 0
        self.broken = False           # the split failed somewhere: left out, the rest kept

    def within(self, ts: float) -> bool:
        return ts >= self.since and (self.until is None or ts < self.until)

    def add(self, r: dict[str, Any] | None) -> None:
        """One request: all of it if the bus caused it, else the bus's share."""
        if (r is None or r["ts"] < self.since or not r["usage"]
                or (self.until is not None and r["ts"] >= self.until)):
            return
        u = _usage(r["usage"])
        self.reqs += 1
        for k in KEYS:
            self.all[k] += u[k]
        if not self.broken:
            try:
                self._split(r, u)
            except Exception:  # noqa: BLE001 — the split is an estimate: without it, tok stays
                self.broken = True
        if r["plugin"]:
            self.bus_reqs += 1
            for k in KEYS:
                self.bus[k] += u[k]
            return
        inputs = u["in"] + u["read"] + u["w5m"] + u["w1h"]
        share = min(1.0, r["context"] / CHARS_PER_TOKEN / inputs) if inputs else 0.0
        for k in ("in", "read", "w5m", "w1h"):
            self.bus[k] += u[k] * share
        self.bus["out"] += min(u["out"], r["out_bus"] / CHARS_PER_TOKEN)

    def _split(self, r: dict[str, Any], u: dict[str, int]) -> None:
        """RT-6.9 step 2: the input by position (laid over the context when the request
        started), the output by block: tool calls by the tool's category, the rest (text,
        thinking) by the driver, the categories of the new input before the request."""
        if not any(u.values()):
            return                    # a synthetic row (an API error): nothing to split
        split = r["split"]
        tools = [c / CHARS_PER_TOKEN for c in r["out_cat"]]
        if sum(tools) > u["out"]:
            tools = [t * u["out"] / sum(tools) for t in tools]
        rest = u["out"] - sum(tools)
        for cat, into in ((OVERHEAD, self.ovh), (COORDINATION, self.coord)):
            for k in _ORDER:
                into[k] += split[cat][k]
            into["out"] += tools[cat] + rest * r["driver"][cat]
        # A request whose new input held no task work: coordination when any of it was
        # (a pushed message's envelope comes with its body), else overhead (an empty poll).
        new = r["new"]
        if not new[TASK] and new[COORDINATION]:
            self.req_coord += 1
        elif not new[TASK] and new[OVERHEAD]:
            self.req_ovh += 1


def _hook_context(c: str) -> list[tuple[int, int]]:
    """A hook's added context: corral's lines about Mattermost and this plugin's texts
    are overhead, the rest task work."""
    if c.startswith("You are running inside corral"):
        ours = sum(len(x) for x in c.splitlines() if "Mattermost" in x)
        return [(OVERHEAD, ours), (TASK, len(c) - ours)]
    return [(OVERHEAD if _ours(c) else TASK, len(c))]


def _skill_dir(text: str) -> str | None:
    """The bus skill's directory when `text` is the skill's text Claude Code put in after
    the Skill tool (or after a compaction), else None."""
    m = _SKILL_DIR.match(text.split("\n", 1)[0])
    return m[1] if m else None


def _try(count: _Count, fn: Any, *args: Any) -> Any:
    """One step of the split; should it fail on an odd row, the split is left out of
    `tok` and the exact counts stay (`count.broken`)."""
    try:
        return fn(*args)
    except Exception:  # noqa: BLE001 — the split is an estimate, the totals are not
        count.broken = True
        return []


class _Scan:
    """The state of one pass over a transcript's rows; each method is one kind of row."""

    def __init__(self, fixed: Fixed, count: _Count) -> None:
        self.fixed = fixed
        self.count = count
        self.resident = 0                 # bus characters in the context since the last compaction
        self.deferred = self.skill = self.by_bus = False
        self.pending: list[bool] = []     # tool results since the last request: bus or not
        self.ids: dict[str, str] = {}     # tool_use id -> "bus" | "search" | "listener" | "wait"
        self.cats: dict[str, int] = {}    # tool_use id -> its category (the split)
        self.ctx = _Context()             # the split's segments since the last compaction
        self.summary: list[float] | None = None  # the shares before a compaction, for its summary
        self.skill_dir = ""               # the bus skill's folder once its text came: side files
        self.skill_due = False            # the bus Skill call came, its text not yet
        self.req: dict[str, Any] | None = None

    def base(self) -> int:
        """The bus's fixed characters: instructions, tools unless deferred, the skill once loaded."""
        return self.fixed.instructions + (0 if self.deferred else self.fixed.tools) + (
            self.fixed.skill if self.skill else 0)

    def head(self) -> int:
        """The bus's fixed text at the front; the skill comes in later, as a segment."""
        return self.fixed.instructions + (0 if self.deferred else self.fixed.tools)

    def compact(self) -> None:
        """A compaction boundary: the context starts over."""
        self.resident, self.pending = 0, []
        self.summary = self.ctx.shares()
        self.ctx.reset()

    def attachment(self, e: dict[str, Any]) -> None:
        """An attachment row: a deferred tools list, a channel command, a hook's context, skills."""
        a = e.get("attachment") or {}
        if a.get("type") == "deferred_tools_delta" and any(_bus(n) for n in a.get("addedNames", [])):
            self.deferred = True
        elif a.get("type") == "queued_command" and str(a.get("prompt", "")).startswith(CHANNEL):
            self._queued(a)
        elif a.get("type") == "hook_additional_context":
            self._hook(a)
        elif a.get("type") == "invoked_skills":       # skills put back after a compaction
            self._skills(a)

    def _queued(self, a: dict[str, Any]) -> None:
        """A channel command that was queued."""
        if TRUSTED not in a["prompt"]:
            self.resident += len(a["prompt"])
        for cat, n in _try(self.count, _tag, a["prompt"]):
            self.ctx.add(cat, n)

    def _hook(self, a: dict[str, Any]) -> None:
        """The context a hook added."""
        for c in a.get("content") or []:
            c = str(c)
            if c.startswith("You are running inside corral"):
                self.resident += sum(len(x) for x in c.splitlines() if "Mattermost" in x)
            elif _ours(c):
                self.resident += len(c)
            for cat, n in _try(self.count, _hook_context, c):
                self.ctx.add(cat, n)

    def _skills(self, a: dict[str, Any]) -> None:
        """Skills put back after a compaction."""
        skills = a.get("skills")
        for sk in skills if isinstance(skills, list) else []:
            if isinstance(sk, dict):
                body = str(sk.get("content", ""))
                found = _skill_dir(body)
                self.skill_dir = found or self.skill_dir
                self.ctx.add(OVERHEAD if found or sk.get("name") in {f"{n}:{n}" for n in SKILLS} else TASK, len(body))

    def user(self, e: dict[str, Any]) -> None:
        """A user row: tool results, or a text by its origin."""
        content = (e.get("message") or {}).get("content")
        if isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "tool_result"
                                             for c in content):
            self._tool_results(content)
            return
        origin = e.get("origin")
        origin = origin.get("kind") if isinstance(origin, dict) else origin
        self._plain(e, origin, _text(content))

    def _tool_results(self, content: list[Any]) -> None:
        """The tool results of a user row."""
        for c in content:
            if not isinstance(c, dict) or c.get("type") != "tool_result":
                continue
            tid = c.get("tool_use_id", "")
            what = self.ids.get(tid)
            self.pending.append(what in ("bus", "wait"))
            raw = c.get("content")
            body = _text(raw)
            if what in ("bus", "wait", "listener"):
                self.resident += len(body)
            elif what == "search":
                self._search(body)
                continue
            if what == "wait":
                self._wait(raw, body)
            else:
                self.ctx.add(self.cats.get(tid, TASK), len(body))

    def _search(self, body: str) -> None:
        """A ToolSearch result: the bus's function entries are overhead."""
        ours = sum(len(f) for f in _FUNCTION.findall(body) if _bus(f))
        self.resident += ours
        self.ctx.add(OVERHEAD, ours)
        self.ctx.add(TASK, len(body) - ours)

    def _wait(self, raw: Any, body: str) -> None:
        """A wait_for_events result."""
        # One block, or one content block per item: each on its own.
        blocks = ([_text([b]) for b in raw] if isinstance(raw, list) and len(raw) > 1
                  else [body])
        for block in blocks:
            for cat, n in _try(self.count, _events, block):
                self.ctx.add(cat, n)

    def _plain(self, e: dict[str, Any], origin: Any, text: str) -> None:
        """A user row's text, by its origin."""
        if e.get("isCompactSummary"):
            self.ctx.add_split(len(text), self.summary or [1.0, 0.0, 0.0])
        elif origin == "human":
            self.by_bus, self.pending = False, []
            self.ctx.add(TASK, len(text))
        elif origin == "channel" or text.startswith(CHANNEL):
            self._channel(text)
        elif origin == "task-notification":
            self._notification(text)
        elif text.startswith("Stop hook feedback") and _ours(text):
            self.by_bus, self.pending = True, []
            self.resident += len(text)
            self.ctx.add(OVERHEAD, len(text))
        else:
            found = _skill_dir(text)
            if found:
                self.skill_dir, self.skill_due = found, False
            self.ctx.add(OVERHEAD if found else TASK, len(text))

    def _channel(self, text: str) -> None:
        """A channel message."""
        self.by_bus, self.pending = TRUSTED not in text, []
        if self.by_bus:
            self.resident += len(text)
        for cat, n in _try(self.count, _tag, text):
            self.ctx.add(cat, n)

    def _notification(self, text: str) -> None:
        """A task notification: the bus's when it is the listener's."""
        m = _TOOL_USE_ID.search(text)
        self.by_bus, self.pending = bool(m and self.ids.get(m[1]) == "listener"), []
        if self.by_bus:
            self.resident += len(text)
        self.ctx.add(OVERHEAD if self.by_bus else TASK, len(text))

    def assistant(self, e: dict[str, Any]) -> None:
        """An assistant row: a new request when its id changed, then its content blocks."""
        msg = e.get("message") or {}
        rid = e.get("requestId") or msg.get("id") or ""
        if self.req is None or self.req["id"] != rid:
            self._open(e, msg, rid)
        req = self.req
        assert req is not None
        for c in msg.get("content") or []:
            if not isinstance(c, dict):
                continue
            if c.get("type") != "tool_use":
                # Text and thinking stay in the context, by the request's driver.
                self.ctx.add_split(len(str(c.get("text") or c.get("thinking") or "")), req["driver"], new=False)
                continue
            self._tool_use(c, req)

    def _open(self, e: dict[str, Any], msg: dict[str, Any], rid: str) -> None:
        """A new request: the one before is counted, this one starts."""
        self.count.add(self.req)
        usage, ts = msg.get("usage"), _ts(e)
        # A synthetic row (an API error, no tokens) drives nothing: the new input
        # stays for the request that follows.
        synthetic = msg.get("model") == "<synthetic>"
        if self.skill_due and not synthetic:
            # The bus Skill call came, its text did not (an older transcript).
            self.ctx.add(OVERHEAD, self.fixed.skill)
            self.skill_due = False
        self.req = {"id": rid, "ts": ts, "usage": usage, "out_bus": 0,
                    "plugin": self.by_bus or (bool(self.pending) and all(self.pending)),
                    "context": self.base() + self.resident, "out_cat": [0, 0, 0],
                    "split": (_try(self.count, _input_split, _usage(usage), self.head(), self.ctx)
                              if isinstance(usage, dict) and self.count.within(ts) else None),
                    "driver": self.ctx.driver(), "new": list(self.ctx.new)}
        self.pending = []
        if not synthetic:
            self.ctx.new = [0.0, 0.0, 0.0]

    def _tool_use(self, c: dict[str, Any], req: dict[str, Any]) -> None:
        """A tool call: its input counts to the request's output, by the tool's category."""
        name, inp = c.get("name", ""), c.get("input") or {}
        size = len(json.dumps(inp, ensure_ascii=False))
        tid = c.get("id", "")
        if _bus(name):
            self.ids[tid] = "wait" if name.endswith("__wait_for_events") else "bus"
            self.cats[tid] = _try(self.count, _tool_category, name, inp if isinstance(inp, dict) else {}) or OVERHEAD
        elif name == "Bash" and any(s in str(inp.get("command", "")) for s in LISTENERS):
            self.ids[tid] = "listener"
            self.cats[tid] = OVERHEAD
        else:
            self._other_tool(tid, name, inp, size, req)
            return
        req["out_cat"][self.cats[tid]] += size
        self.ctx.add(self.cats[tid], size, new=False)
        req["out_bus"] += size
        self.resident += size

    def _other_tool(self, tid: str, name: str, inp: Any, size: int, req: dict[str, Any]) -> None:
        """A tool that is not the bus's: task work, unless it loads the bus skill or reads its files."""
        # Loading the bus skill and reading its side files is overhead.
        cat = TASK
        if name == "ToolSearch":
            self.ids[tid] = "search"
        elif name == "Skill" and any(n in str(inp.get("skill", "")) for n in SKILLS):
            self.skill = self.skill_due = True
            cat = OVERHEAD
        elif (name == "Read" and self.skill_dir
              and str(inp.get("file_path", "")).startswith(self.skill_dir + "/")):
            cat = OVERHEAD
        self.cats[tid] = cat
        req["out_cat"][cat] += size
        self.ctx.add(cat, size, new=False)

    def result(self) -> dict[str, Any] | None:
        """The totals, and the token split when it held; None without a request."""
        count = self.count
        count.add(self.req)
        if not count.reqs:
            return None
        out = {"req": count.reqs, "bus_req": count.bus_reqs, "fixed": round(self.base() / CHARS_PER_TOKEN),
               "skill": int(self.skill), "all": count.all, "bus": {k: round(v) for k, v in count.bus.items()}}
        if count.broken:
            return out                    # the split failed on an odd row: left out, n/a
        return out | self._split_totals()

    def _split_totals(self) -> dict[str, Any]:
        """The overhead and coordination totals per token type."""
        count = self.count
        ovh, coord = {}, {}
        for k in KEYS:  # the invariant: task = all - ovh - coord, never below 0 (RT-6.9 step 2)
            ovh[k] = min(count.all[k], round(count.ovh[k]))
            coord[k] = min(count.all[k] - ovh[k], round(count.coord[k]))
        return {"ovh": ovh, "coord": coord, "req_ovh": count.req_ovh, "req_coord": count.req_coord,
                "m": METHOD}


def measure(path: str | Path, since: float, fixed: Fixed,
            until: float | None = None) -> dict[str, Any] | None:
    """Overhead and totals of the requests after `since` (and before `until`,
    a part's cut, RT-6.9), and the token split by category (method 1), or None
    without a transcript."""
    # Never through a symlink, a FIFO or out of ~/.claude/projects (RT-6.18).
    text = session_file.read_transcript(path)
    if text is None:
        return None
    scan = _Scan(fixed, _Count(since, until))
    for line in text.splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict) or e.get("isSidechain"):
            continue
        kind = e.get("type")
        if kind == "system" and e.get("subtype") == "compact_boundary":
            scan.compact()
        elif kind == "attachment":
            scan.attachment(e)
        elif kind == "user":
            scan.user(e)
        elif kind == "assistant":
            scan.assistant(e)
    return scan.result()
