"""RT-6.14: A2A shapes on the bus — cards, task states, and what they save."""

import inspect
import json
import re
import time
from pathlib import Path

import pytest

from choirbus import a2a, channel, server, tasks
from choirbus.client import post_of
from choirbus.model import RosterEntry

from fakes import FakeChat

ME, LEIT, A, B, HUMAN = "m" * 26, "l" * 26, "a" * 26, "b" * 26, "h" * 26
NAMES = {ME: "agent-me", LEIT: "agent-leit", A: "agent-a", B: "agent-b", HUMAN: "dembaca"}
NOW = 1_800_000_000_000


def P(pid, uid, message, *, root="", at=0, **extra):
    return post_of({"id": pid, "user_id": uid, "message": message, "root_id": root,
                    "create_at": NOW - 3_600_000 + at, "type": "", "delete_at": 0, **extra})


@pytest.mark.parametrize("message,kind", [
    ("ACK", "ACK"), ("\U0001F451 ACK noted, agent-me", "ACK"), ("**DONE** #46 merged", "DONE"),
    ("ACK – on it, ~20 min", "ACK"), ("IDLE · done: x", "IDLE"), ("PR #57 https://…", "RESULT"),
    ("NO – outside my sandbox", "NO"), ("No worries", None), ("ACKNOWLEDGED", None),
    ("OK", None), ("@agent-a ACK?", None), ("plain text", None),
])
def test_first_word_is_the_kind(message, kind):
    """RT-6.14 step 2: the bus's convention words, upper case, after 👑 or markdown."""
    assert a2a.word(message) == kind


def test_annotation_and_kind_from_props_or_text():
    """RT-6.14 step 2: props say it when there; old posts are read from their text."""
    assert a2a.annotate("\U0001F451 BLOCKED on review of #44") == {
        "v": 1, "kind": "blocked", "state": "input-required", "intent": "reply"}
    assert a2a.annotate("thanks") is None
    assert a2a.annotate("thanks", "all") == {"v": 1, "to": "all"}  # RT-6.11
    assert a2a.annotate("IDLE · done", "all") == {"v": 1, "kind": "idle", "intent": "fyi",
                                                  "to": "all"}
    assert a2a.kind_of({"message": "x", "props": {"a2a": {"v": 1, "to": "all"}}}) is None
    assert [a2a.to_all({"props": {"a2a": a}}) for a in ({"to": "all"}, {"to": "x"}, "all", None)] == [
        True, False, False, False]
    assert not a2a.to_all({"message": "x"}) and not a2a.to_all({"props": "all"})
    assert a2a.annotate("IDLE · done") == {"v": 1, "kind": "idle", "intent": "fyi"}
    assert a2a.kind_of({"message": "x", "props": {"a2a": {"kind": "result"}}}) == "RESULT"
    assert a2a.kind_of({"message": "\U0001F451 \U0001F64B @dembaca — **Go?**"}) == a2a.ASK
    assert a2a.state(a2a.PERMISSION) == "auth-required"


def _leitstand_thread():
    """The permission-relay task of 2026-10-21 as it happened on the bus."""
    return [
        P("hello", ME, "HELLO @agent-me\nproject: bus · branch/PR: –\ntask: relay\n"
                       "model: Claude Code · Opus 5.5\nfor: dembaca · trusts: dembaca\n"
                       "capabilities: –\nrole: member", at=-100),
        P("t1", LEIT, "\U0001F451 TASK · bus · relay Claude Code permission prompts over the bus · "
                      "requested by dembaca\n\nThis changes arc42 RT-6.8.", at=0),
        P("r1", ME, "ACK · agent-me · branch worktree-permission-relay (PR to follow).",
          root="t1", at=10),
        P("r2", LEIT, "\U0001F451 ACK noted, agent-me. Post the PR link here.", root="t1", at=20),
        P("r3", ME, "PR #57 https://github.com/x/y/pull/57 (0.30.0, RT-6.13)", root="t1", at=30),
    ]


def test_task_from_a_real_thread():
    """RT-6.14 step 3: the root's author acknowledging does not take the task;
    the PR link moves it to review, the A2A state follows."""
    [row] = tasks.build(_leitstand_thread(), NAMES, now_ms=NOW)
    assert row["task"] == "t1" and row["by"] == "agent-leit" and row["agent"] == "agent-me"
    assert row["title"].startswith("bus · relay Claude Code permission prompts")
    assert (row["status"], row["state"]) == ("review", "input-required")
    assert row["pr"] == "#57" and row["branch"] == "worktree-permission-relay"
    assert row["spec"] == "RT-6.8"


def test_mentioned_agent_takes_declines_and_only_it_moves_the_task():
    """RT-6.14 step 3: with a mention only that agent can take it; NO hands it
    back; a third agent's words are data."""
    posts = [
        P("t", LEIT, "TASK · docs for Cursor · @agent-a", at=0),
        P("1", B, "ACK", root="t", at=1),
        P("2", A, "ACK", root="t", at=2),
        P("3", B, "DONE", root="t", at=3),
        P("4", A, "BLOCKED on review of #44", root="t", at=4),
    ]
    [row] = tasks.build(posts, NAMES, now_ms=NOW)
    assert (row["agent"], row["status"]) == ("agent-a", "blocked")
    posts.append(P("5", A, "NO – outside my sandbox", root="t", at=5))
    [row] = tasks.build(posts, NAMES, now_ms=NOW)
    assert row["status"] == "open" and "agent" not in row


def test_done_is_listed_once_and_cancel_never():
    """RT-6.14 step 3: DONE stays until the next ASSIGNMENTS (at most a day);
    a CANCEL by the coordinator (the roster's crown holder) drops the task."""
    posts = [
        P("t", LEIT, "TASK · x · @agent-a", at=0),
        P("1", A, "ACK", root="t", at=1),
        P("2", LEIT, "DONE #46 merged", root="t", at=2),
        P("u", LEIT, "TASK · y", at=3),
        P("3", B, "\U0001F451 CANCEL – not needed", root="u", at=4),
    ]
    crown = {"agent-b"}
    assert [(r["task"], r["status"])
            for r in tasks.build(posts, NAMES, now_ms=NOW, coordinators=crown)] == [("t", "done")]
    posts.append(P("as", LEIT, "ASSIGNMENTS · x done", at=5))
    assert tasks.build(posts, NAMES, now_ms=NOW, coordinators=crown) == []
    assert tasks.build(posts[:3], NAMES, now_ms=NOW + 2 * 86_400_000) == []


def test_the_mention_follows_the_registrar_prefix(monkeypatch):
    """RT-6.14 step 3, arc42 §7.1: with prefix bot- a @bot-… mention names the
    assignee, so another agent's ACK does not take the task."""
    monkeypatch.setenv("MM_AGENT_PREFIX", "bot-")
    names = {LEIT: "bot-leit", A: "bot-a", B: "bot-b"}
    posts = [
        P("t", LEIT, "TASK · docs for Cursor · @bot-a", at=0),
        P("1", B, "ACK", root="t", at=1),
        P("2", A, "ACK", root="t", at=2),
    ]
    [row] = tasks.build(posts, names, now_ms=NOW)
    assert row["agent"] == "bot-a"


def test_only_the_task_thread_moves_the_task():
    """RT-6.14 step 3: what an agent posts in its HELLO thread may be about
    its next work (found live: a PROGRESS on new work reopened a task in
    review), so only the task's own thread counts."""
    posts = _leitstand_thread() + [
        P("p", ME, "PROGRESS · next work on branch a2a-shapes (stacked on #57)",
          root="hello", at=40),
        P("q", ME, "DONE", root="hello", at=50),
    ]
    [row] = tasks.build(posts, NAMES, now_ms=NOW)
    assert (row["status"], row["pr"], row["branch"]) == ("review", "#57", "worktree-permission-relay")


def test_open_asks_need_no_answer_yet():
    """RT-6.14 step 3, RT-6.11: an ask with a yes/no reaction or the human's
    reply is answered; the rest is what needs the human."""
    posts = [
        P("q1", A, "\U0001F451 \U0001F64B @dembaca — **Go to install 02dadca on hogan?**", at=0),
        P("q2", B, "\U0001F64B @dembaca — **Merge #44?**", at=1,
          metadata={"reactions": [{"emoji_name": "+1", "user_id": HUMAN}]}),
        P("q3", B, "\U0001F64B @dembaca — **Rename the module?**", at=2),
        P("r", HUMAN, "yes, rename it", root="q3", at=3),
    ]
    assert tasks.open_asks(posts, NAMES) == [{
        "ask": "q1", "by": "agent-a", "human": "dembaca",
        "need": "Go to install 02dadca on hogan?", "at": tasks._when(NOW - 3_600_000)}]


def test_roster_merges_lease_and_card():
    """RT-6.14 step 4: status from the lease, the rest from the newest HELLO
    (props first, else its text)."""
    card = a2a.card(name="agent-a", task="docs", version="0.31.0", capabilities="gh push",
                    model="Claude Code · Sonnet 5.5", branch="feat/docs")
    posts = [P("ha", A, "HELLO @agent-a", props={"agent_card": card}, at=0),
             P("hb", B, "HELLO @agent-b\nproject: bus · branch/PR: #9\ntask: review\n"
                        "model: Cursor · GPT\nfor: dembaca · trusts: –\ncapabilities: –\n"
                        "role: member", at=1)]
    rows = [RosterEntry("agent-b", "working", coordinator=True, crown=True),
            RosterEntry("agent-a", "listening")]
    assert tasks.roster(rows, posts, NAMES) == [
        {"agent": "agent-b", "status": "working", "coordinator": True, "model": "Cursor · GPT",
         "role": "member", "task": "review", "branch": "#9"},
        {"agent": "agent-a", "status": "listening", "model": "Claude Code · Sonnet 5.5",
         "role": "member", "task": "docs", "branch": "feat/docs", "skills": ["gh push"],
         "version": "0.31.0"},  # RT-6.30: the card's, the status names none
    ]


def test_table_names_agents_without_mentions():
    """RT-6.14 step 5: a table is no request — no @, so nobody is woken by it."""
    text = tasks.table([{"agent": "agent-a", "title": "a | b", "status": "review",
                         "spec": "RT-6.5", "pr": "#24"}])
    assert "| agent-a | a / b | review | RT-6.5 | #24 |" in text and "@" not in text
    assert "no open tasks" in tasks.table([])


def test_compact_cuts_status_posts_only():
    """RT-6.14 step 6: other agents' status posts shrink to their first line."""
    idle = "IDLE · done: " + "x" * 300 + "\nmore"
    assert len(tasks.compact(idle)) == tasks.LINE and tasks.compact(idle).endswith("…")
    assert tasks.compact("ASSIGNMENTS · a took x\n| Agent |\n|---|") == "ASSIGNMENTS · a took x…"
    for whole in ("TASK · " + "y" * 300, "HELLO @a\nproject: x", "please look at #46\nthanks"):
        assert tasks.compact(whole) == whole


def test_digest_lines_use_the_compact_view():
    """RT-6.14 step 6, RT-6.12 step 3: a digest line of a status post is its first line."""
    item = {"post": {"id": "p", "author": "agent-a", "at": "09:00",
                     "message": "IDLE · done: x\nopen: " + "y" * 400}}
    line = channel.digest([item], time.time())["content"].splitlines()[1]
    assert line.endswith("IDLE · done: x…")


def _Client(posts):  # noqa: N802
    return FakeChat(uid=ME, posts=posts, names=NAMES)


def _note(**a2a_props):
    return {"props": {"a2a": {"v": 1, **a2a_props}}}


def test_pr_and_branch_from_props_else_text():
    """RT-6.14 step 3: PR and branch come from props.a2a; a post without
    (older, a person's) is read from its text; props win over the text."""
    root = P("t", LEIT, "TASK · x · @agent-a", at=0)
    props_only = [root, P("1", A, "ACK · on it", root="t", at=1,
                          **_note(kind="ack", pr=61, branch="feat/x"))]
    [row] = tasks.build(props_only, NAMES, now_ms=NOW)
    assert (row["pr"], row["branch"]) == ("#61", "feat/x")
    text_only = [root, P("1", A, "RESULT PR #62 on branch feat/y", root="t", at=1)]
    [row] = tasks.build(text_only, NAMES, now_ms=NOW)
    assert (row["pr"], row["branch"]) == ("#62", "feat/y")
    both = [root, P("1", A, "RESULT PR #62 on branch feat/y", root="t", at=1,
                    **_note(kind="result", pr=63, branch="feat/z"))]
    [row] = tasks.build(both, NAMES, now_ms=NOW)
    assert (row["pr"], row["branch"]) == ("#63", "feat/z")


def test_the_crown_to_close_comes_from_roster_or_props_not_text():
    """RT-6.14 step 3: a CANCEL by someone other than the task's author
    counts from the roster's crown holder, or from an agent's post the server
    wrote while it held the crown; a 👑 typed in the text counts for nothing."""
    root = P("t", LEIT, "TASK · x", at=0)

    def rows(close, **kw):
        return tasks.build([root, close], NAMES, now_ms=NOW, **kw)

    typed = P("1", B, "\U0001F451 CANCEL – not needed", root="t", at=1)
    assert [r["status"] for r in rows(typed)] == ["open"]
    assert rows(typed, coordinators={"agent-b"}) == []
    assert rows(typed, coordinators={"agent-a"}) != []
    crowned = P("1", B, "\U0001F451 CANCEL", root="t", at=1, **_note(kind="cancel", crown=True))
    assert rows(crowned) == []  # crowned when it posted; the crown moved on since
    by_person = P("1", HUMAN, "CANCEL", root="t", at=1, **_note(kind="cancel", crown=True))
    assert [r["status"] for r in rows(by_person)] == ["open"]


def test_a_typed_crown_from_before_the_cutover_still_closes():
    """RT-6.14 step 3: an agent's 👑 CANCEL from before 0.46.0 (no crown props)
    keeps its task closed; a person's, or one after the cutover, does not."""
    cut = tasks.LEGACY_CROWN_BEFORE_MS
    root = P("t", LEIT, "TASK · x", create_at=cut - 10)

    def rows(uid, message, at):
        close = P("1", uid, message, root="t", create_at=at)
        return tasks.build([root, close], NAMES, now_ms=cut + 1000)

    assert rows(B, "\U0001F451 CANCEL – not needed", cut - 1) == []
    assert [r["status"] for r in rows(B, "\U0001F451 CANCEL", cut)] == ["open"]
    assert [r["status"] for r in rows(HUMAN, "\U0001F451 CANCEL", cut - 1)] == ["open"]


def test_annotate_names_pr_branch_and_crown():
    """RT-6.14 step 2: the server writes what the text names into props."""
    assert a2a.annotate("RESULT PR #57 on branch feat/a", crown=True) == {
        "v": 1, "kind": "result", "state": "input-required", "intent": "fyi",
        "pr": 57, "branch": "feat/a", "crown": True}
    assert a2a.annotate("see https://github.com/o/r/pull/9") == {"v": 1, "pr": 9}
    assert a2a.annotate("thanks", crown=False) is None


T26 = "t" * 26  # a valid post id: the server refuses others (#81)


@pytest.fixture
def bus(monkeypatch):
    def make(posts, crown=False):
        c = _Client(posts)
        monkeypatch.setattr(server, "_get_client", lambda: c)
        monkeypatch.setattr(server, "_inbox", None)
        monkeypatch.setattr(server, "_my_threads", set())
        monkeypatch.setattr(server.lease, "crown_held", lambda uid: crown)

        async def my_id(_client):
            return ME
        monkeypatch.setattr(server, "_my_id", my_id)
        return c
    return make


@pytest.mark.asyncio
async def test_posts_carry_their_kind(bus):
    """RT-6.14 step 2: the server writes props.a2a; a plain message gets none."""
    c = bus([])
    await server.reply_in_thread(root_id=T26, message="ACK – on it")
    await server.post_message(message="anyone seen #46?")
    assert c.posted[0]["props"] == {"a2a": {"v": 1, "kind": "ack", "state": "working",
                                            "intent": "fyi"}}
    assert c.posted[1]["props"] is None


@pytest.mark.asyncio
async def test_a_status_post_gets_its_word_in_backticks_and_a_blank_line(bus):
    """RT-6.14 step 2: post_message and reply_in_thread write the bus word in
    backticks, after the 👑, and a blank line after the headline; the props
    are the same as for the plain word, and other text stays as it is."""
    c = bus([], crown=True)
    await server.reply_in_thread(root_id=T26, message="IDLE · waiting\n**done:** x\n**next:** y")
    await server.post_message(message="all green\nsee CI", kind="")
    assert c.posted[0]["message"] == "\U0001F451 `IDLE` · waiting\n\n**done:** x\n**next:** y"
    assert c.posted[0]["props"]["a2a"]["kind"] == "idle"
    assert c.posted[1]["message"] == "\U0001F451 all green\nsee CI"


@pytest.mark.asyncio
async def test_posts_carry_pr_branch_and_crown(bus):
    """RT-6.14 step 2: post_message and reply_in_thread write pr, branch and,
    while the author holds the crown, crown into props.a2a."""
    c = bus([], crown=True)
    await server.reply_in_thread(root_id=T26, message="RESULT PR #57 on branch feat/a")
    await server.post_message(message="CANCEL · not needed")
    assert c.posted[0]["props"]["a2a"] == {
        "v": 1, "kind": "result", "state": "input-required", "intent": "fyi",
        "pr": 57, "branch": "feat/a", "crown": True}
    assert c.posted[1]["props"]["a2a"]["crown"] is True


@pytest.mark.asyncio
async def test_coordinator_reads_tasks_and_asks_not_history(bus):
    """RT-6.14 step 5: one compact row per task instead of the channel."""
    bus(_leitstand_thread() + [P("q", A, "\U0001F64B @dembaca — **Merge #57?**", at=40)])
    out = json.loads(await server.coordinator("tasks"))
    assert [r["task"] for r in out["tasks"]] == ["t1"] and out["asks"][0]["ask"] == "q"
    assert len(json.dumps(out)) < len(json.dumps([p.json() for p in _leitstand_thread()])) / 2


@pytest.mark.asyncio
async def test_a_gone_agents_expired_ask_is_counted_not_listed(bus, monkeypatch):
    """#520 (RT-6.19 step 2, as the stall reads it since #651): coordinator("tasks") leaves out
    an ask whose 24 h are over and whose agent is no longer on the roster, and counts it in
    `gone_asks`; the same ask of an agent still on the roster stays listed."""
    bus([P("q", A, "\U0001F64B @dembaca — **Merge #57?**", at=40)])
    monkeypatch.setattr(server.time, "time", lambda: (NOW + 2 * 86_400_000) / 1000)
    roster: list[RosterEntry] = []

    async def rows(_client):
        return roster
    monkeypatch.setattr(server.lease, "roster", rows)
    # an empty roster is unknown (a failed read, a session not mirrored), never "nobody live":
    # every ask stays listed (7jy3's review)
    unknown = json.loads(await server.coordinator("tasks"))
    assert [a["ask"] for a in unknown["asks"]] == ["q"] and "gone_asks" not in unknown
    roster.append(RosterEntry("agent-someone-else", "idle"))
    out = json.loads(await server.coordinator("tasks"))
    assert out["asks"] == [] and out["gone_asks"] == 1
    monkeypatch.setattr(server.time, "time", lambda: NOW / 1000)  # within its 24 h: listed
    live = json.loads(await server.coordinator("tasks"))
    assert [a["ask"] for a in live["asks"]] == ["q"] and "gone_asks" not in live
    roster.append(RosterEntry(live["asks"][0]["by"], "idle"))  # its agent back on the roster
    monkeypatch.setattr(server.time, "time", lambda: (NOW + 2 * 86_400_000) / 1000)
    back = json.loads(await server.coordinator("tasks"))
    assert [a["ask"] for a in back["asks"]] == ["q"] and "gone_asks" not in back


@pytest.mark.asyncio
async def test_over_nats_an_expired_mattermost_ask_is_counted_not_listed(bus, monkeypatch):
    """#769 (RT-6.19 step 2): in a home over NATS an expired ask with a Mattermost id is left out
    and counted in `gone_asks` though its agent is on the roster, as the stall check does:
    resolve_ask refuses that id there. Within its 24 h it stays listed."""
    bus([P("q", A, "\U0001F64B @dembaca — **Merge #57?**", at=40)])
    first = json.loads(await server.coordinator("tasks"))
    roster = [RosterEntry(first["asks"][0]["by"], "idle")]

    async def rows(_client):
        return roster
    monkeypatch.setattr(server.lease, "roster", rows)
    monkeypatch.setattr(server.lease, "nats_visibility", lambda: "the home runs over NATS")
    assert [a["ask"] for a in json.loads(await server.coordinator("tasks"))["asks"]] == ["q"]
    monkeypatch.setattr(server.time, "time", lambda: (NOW + 2 * 86_400_000) / 1000)
    out = json.loads(await server.coordinator("tasks"))
    assert out["asks"] == [] and out["gone_asks"] == 1
    monkeypatch.setattr(server.lease, "nats_visibility", lambda: "")  # on Mattermost: listed
    on_mm = json.loads(await server.coordinator("tasks"))
    assert [a["ask"] for a in on_mm["asks"]] == ["q"] and "gone_asks" not in on_mm


@pytest.mark.asyncio
async def test_coordinator_roster(bus, monkeypatch):
    """RT-6.14 step 4: lease rows from lease.roster (RT-6.6), cards from HELLO."""
    bus(_leitstand_thread())

    async def rows(_client):
        return [RosterEntry("agent-me", "working")]
    monkeypatch.setattr(server.lease, "roster", rows)
    out = json.loads(await server.coordinator("roster"))
    assert out == {"roster": [{"agent": "agent-me", "status": "working",
                               "model": "Claude Code · Opus 5.5", "role": "member",
                               "task": "relay"}]}


@pytest.mark.asyncio
async def test_assignments_table_comes_from_the_server(bus):
    """RT-6.14 step 5: the coordinator names what changed, the server adds
    the table; a table of its own, or no crown, is left alone."""
    c = bus(_leitstand_thread(), crown=True)
    await server.post_message(message="ASSIGNMENTS · #57 in review")
    text = c.posted[0]["message"]
    assert text.startswith("\U0001F451 `ASSIGNMENTS` · #57 in review\n\n| Agent | Task |")
    assert "| agent-me | bus · relay Claude Code" in text and "| review | RT-6.8 | #57 |" in text
    assert c.posted[0]["props"]["a2a"]["kind"] == "assignments"
    own = "ASSIGNMENTS · mine\n| Agent | Task |\n|---|---|\n| a | b |"
    await server.post_message(message=own)
    assert c.posted[1]["message"] == "\U0001F451 " + a2a.styled(own)
    c = bus(_leitstand_thread(), crown=False)
    await server.post_message(message="ASSIGNMENTS · x")
    assert c.posted[0]["message"] == "`ASSIGNMENTS` · x"


@pytest.mark.asyncio
async def test_assignments_go_out_when_the_channel_cannot_be_read(bus):
    """RT-6.14 step 5: no table rather than no post."""
    c = bus([], crown=True)

    async def broken(*a, **kw):
        raise RuntimeError("HTTP 500")
    c.posts_after = broken
    await server.post_message(message="ASSIGNMENTS · x")
    assert c.posted[0]["message"] == "\U0001F451 `ASSIGNMENTS` · x"


@pytest.mark.asyncio
async def test_bystander_gets_status_posts_cut(bus):
    """RT-6.14 step 6: in wait_for_events a status post of another agent is
    cut to its first line — not in my own thread, not for the coordinator."""
    long = "IDLE · done: x\nopen: " + "y" * 400
    c = bus([P("mine", ME, "TASK · z", at=0)])
    items = [{"kind": "watched_channel", "post": {"id": "1", "message": long}},
             {"kind": "watched_channel", "post": {"id": "2", "root_id": "mine", "message": long}},
             {"kind": "mention", "post": {"id": "3", "message": long}}]
    await server._compact_bystander(items)
    assert [i["post"]["message"] for i in items] == ["IDLE · done: x…", long, long]
    bus([], crown=True)
    items = [{"kind": "watched_channel", "post": {"id": "1", "message": long}}]
    await server._compact_bystander(items)
    assert items[0]["post"]["message"] == long
    assert c.posted == []


_SKILL = Path(server.__file__).resolve().parents[3] / "skills" / "choirbus"
# Per-load budgets, about 10 % over the 0.57.0 size (in brackets): SKILL.md is
# the core every agent loads; the files next to it are read only when they apply.
_SKILL_BUDGET = {
    "SKILL.md": 21_230,                # − 330: the crown holder's election, receipt timings, for_crown and status lines moved to coordinator.md (#806, text only); + 350: a refusal by auto mode is told to the human with an ask, never retried or worked around (RT-6.13, #650); + 40: a join URL, never set by the agent (RT-6.51, ADR-028); + 20: `tls-only` too, never proposed (RT-6.48 step 19, ADR-028); + 140: announce again for a new task, capabilities or an unreported model switch, a reply in the HELLO thread (#688); + 90: a waiting login's link and code shown in the reply when the human cannot see the machine (#670, RT-6.34); + 107: an answer from the operator console is the same reaction with `via: console` (RT-6.11 step 8, #285, merged after #620); + 57: nor an edit of `extraKnownMarketplaces` or `enabledPlugins` for the bus (RISK-33, the Fable read of #620); + 56: no `/plugin` or `claude plugin` for the bus, not even proposed, beside the release line (RT-6.30, RT-6.48 step 15); + 130: a waiting login's link and code are never posted, only the human runs /choirbus:login (#511, RT-6.34); + 230: with CB_SETTINGS_URL, off the bus by a fingerprint: never propose a change to CB_SETTINGS_FINGERPRINT or copy the computed value, tell the human (RT-6.48 step 10); + 100: OpenCode and pi shell scripts exit 3, no binary attachment there (RT-6.17 step 2, #469, #474); + 250: a DM without a bot goes over NATS or through the bridge, an offline one waits, a replayed one is checked (RT-6.47, #460); + 120 (#429): a foreign agent's `owner` is `unknown` with an `owner_reason` (RT-6.41 step 4), the old 19_680 below; + 20 (#474): `attach`'s `path` takes a plain name in the outbox; + 20 (#474, the delta read): the copy into the outbox taught;                # + 120: what a post with files over NATS answers (RT-6.33 step 5, #411); + 120: a `replayed` item: read its thread first (RT-6.42 step 12); + 140: a "Bus warning" line is the human's, no task (RT-6.34); + 40: the old corral host hooks named instead of a host-held token, and the sandbox decides (RT-6.18 step 15); + 80: a reply in an agent's thread wakes only it (RT-6.6 step 5, #207); (16726) was 22,144 before the runtime split; + RT-6.26, + go / no-go (RT-6.11), + 100: no BLOCKED on a human (RT-6.11), + 120: end the turn after an ask (RT-6.11), + 80: only_human (RT-6.25), + 160: the fields of ask_human (RT-6.11), + 120: the 👑's receipts (RT-6.12 step 7), + 80: `debug` grants nothing (RT-6.31), + 60: which fields the floor reads (RT-6.25 step 1), + 90: for_crown (RT-6.6 step 5), + 80: never answer only in the terminal (RT-6.2 step 2), + 220: how to attach a file, headless and offline (RT-6.33), + 180: never self-register in a corral sandbox (RT-6.18), + 310: one terminal sentence once the result is on the bus (RT-6.2 step 2) and the skill back after a compaction (RT-6.7), + 30: people see a NATS home only via a bridge (RT-6.36 step 6), + 30: a `not_approver` yes approves nothing (RT-6.42 step 9), + 120: one OpenCode session per process under corral (RT-6.20 step 1); + 150: a move of the crown is told, the line never acted on (ADR-007 amendment 2 point 2, RT-6.6 step 11); + 100: OpenCode and pi shell scripts exit 3, no binary attachment there (RT-6.17 step 2, #469, #474); + 250: a DM without a bot goes over NATS or through the bridge, an offline one waits, a replayed one is checked (RT-6.47, #460); + 120 (#429): a foreign agent's `owner` is `unknown` with an `owner_reason` (RT-6.41 step 4), the old 19_680 below; + 20 (#474): `attach`'s `path` takes a plain name in the outbox; + 20 (#474, the delta read): the copy into the outbox taught;                # + 120: what a post with files over NATS answers (RT-6.33 step 5, #411); + 120: a `replayed` item: read its thread first (RT-6.42 step 12); + 140: a "Bus warning" line is the human's, no task (RT-6.34); + 40: the old corral host hooks named instead of a host-held token, and the sandbox decides (RT-6.18 step 15); + 80: a reply in an agent's thread wakes only it (RT-6.6 step 5, #207); (16726) was 22,144 before the runtime split; + RT-6.26, + go / no-go (RT-6.11), + 100: no BLOCKED on a human (RT-6.11), + 120: end the turn after an ask (RT-6.11), + 80: only_human (RT-6.25), + 160: the fields of ask_human (RT-6.11), + 120: the 👑's receipts (RT-6.12 step 7), + 80: `debug` grants nothing (RT-6.31), + 60: which fields the floor reads (RT-6.25 step 1), + 90: for_crown (RT-6.6 step 5), + 80: never answer only in the terminal (RT-6.2 step 2), + 220: how to attach a file, headless and offline (RT-6.33), + 180: never self-register in a corral sandbox (RT-6.18), + 310: one terminal sentence once the result is on the bus (RT-6.2 step 2) and the skill back after a compaction (RT-6.7), + 30: people see a NATS home only via a bridge (RT-6.36 step 6), + 30: a `not_approver` yes approves nothing (RT-6.42 step 9), + 120: one OpenCode session per process under corral (RT-6.20 step 1)
    "runtime-claude-code.md": 5_300,    # (4417) + 300: the PermissionDenied hook and the turn-end check (RT-6.13, #650) + 150: the hooks hand a cloud session the login line (#670, RT-6.34)
    "runtime-no-hooks.md": 3_100,       # (2381) + 180: show the login link and code where the human sees only the replies (#670, RT-6.34); + 160: no ⏳ without turn hooks (RT-6.6 step 10); + 160: Vibe named, its 50 s per wait_for_events call and polling after ask_human (#532)
    "self-registration.md": 2_460,      # (2234) + 10: never in a corral sandbox (RT-6.18)
    "channels.md": 2_200,               # RT-6.22: home, guests, lobby
}


@pytest.mark.parametrize("name", sorted(_SKILL_BUDGET))
def test_skill_file_budget(name):
    """RT-6.9, RT-6.14 acceptance: the per-load text does not grow. SKILL.md
    holds what every agent needs on every runtime; runtime-specific text lives
    in the file for that runtime, read on top, once."""
    assert len((_SKILL / name).read_text()) <= _SKILL_BUDGET[name]


def test_skill_pointers_name_existing_files():
    """RT-6.9: every file SKILL.md points to lies next to it, and both
    runtime files are pointed to, so an agent on any runtime finds its part."""
    import re

    text = (_SKILL / "SKILL.md").read_text()
    linked = set(re.findall(r"\]\(([\w.-]+\.md)\)", text))
    assert {"runtime-claude-code.md", "runtime-no-hooks.md", "coordinator.md", "self-registration.md",
            "channels.md"} <= linked
    assert [f for f in linked if not (_SKILL / f).is_file()] == []
    for f in ("runtime-claude-code.md", "runtime-no-hooks.md"):  # read on top of the core
        assert "[SKILL.md](SKILL.md)" in (_SKILL / f).read_text()


def test_static_budget():
    """RT-6.14 acceptance, RT-6.9: coordinator.md (the crown holder, per
    load) stays within its 0.30.0 size; the coordinator tool doc grows by its
    two new actions only. SKILL.md and its files have their budgets above; the
    per-turn text, the MCP instructions, has its own budget below."""
    skill = _SKILL
    # + RT-6.16: posts not trusted; + RT-6.19: stall; + RT-6.21: departed, not here;
    # + RT-6.6: crown per home; + RT-6.25: questions to the 👑, escalated, never approved;
    # + RT-6.25 step 8: the mode set in the console once keys are pinned
    # + RT-6.14 step 9: scope="all" across homes (#141); + RT-6.26: a mandate's TASKs
    # + ADR-008: the line on ctx and limits in the roster (the other lines shortened first)
    # + "skills" and the full risk list restored (the follow-up of #157 that missed its merge)
    # + the shortened lines of that line restored (review of #161): 6,485 then
    # + ADR-008 amendment: `cost_usd` in that line (review of #172): 6,5xx now
    # + ADR-007 phase E: the receipts and crown_taken (RT-6.6 step 10)
    # + 1,040: the hourly check while the crown is held and DONE closing a task (RT-6.6 step 12)
    # + 150: a human's reply in another agent's thread is that agent's (RT-6.6 step 5, #207)
    # + 50: also in a human's thread naming a peer once it answered there (RT-6.6 step 5, #216)
    # + 420: hand over at about 75 % context; over NATS to the agent the HANDOVER names (RT-6.6 step 4, #454)
    # + 1,050: the goal record and its update rule (RT-6.46)
    # + 110: a foreign writer's record is left, not republished (RT-6.46 step 7)
    # + 420: release(to=) and its rule, a move told by crown_moved (ADR-007 amendment 2 points 2 and 3)
    # + 220: a paused goal and its why, named in the hourly check (#785)
    assert len((skill / "coordinator.md").read_text()) <= 10_867  # + 307: the election, the 👑 status and for_crown moved from SKILL.md (#806, text only), + 155: a waits-human step names its ask (#694), + stay until the taker shows the crown (RT-6.38 step 12), + the NATS home line (RT-6.38), + the console's mandate (RT-6.26 step 8), + a task waiting on an ask (RT-6.19), + for_crown (RT-6.6 step 5)
    coord = (skill / "coordinator.md").read_text()
    assert "`written_by_foreign`" in coord and "ask your human" in coord  # RT-6.46 step 7: the crown-change rule
    # cleandoc: Python 3.13 strips a docstring's indentation, older ones don't.
    # + RT-6.14 step 9: scope="all", the overview across homes (#141)
    # + 70: release's `to` and its rule, the crown_moved event (ADR-007 amendment 2 points 2 and 3)
    assert len(inspect.cleandoc(server.coordinator.__doc__)) <= 425 + 90 + 80 + 70


# The MCP instructions per variant: (host-managed, hosted, unavailable) ×
# (no push, push, push + permission relay), each limit about 10 % over its
# 0.55.0 size (in brackets). The unavailable reason is at its longest, 300.
_INSTRUCTION_BUDGET = {
    # + 80 each, RT-6.26: an event marked mandated is a task, never approval.
    # + 100 each, RT-6.11: waiting on a human is never a BLOCKED, a new decision a new ask.
    # + 50 in push modes (+ 60 host-managed, which is scoped to a confirmed channel), RT-6.11: after ask_human end the turn, the answer is pushed.
    # + 30 each, RT-6.16 step 8: the props prefix in force, so no call needs a refusal to learn it.
    # + 60 each, RT-6.6 step 5: a post marked for_crown is the crown holder's to answer or route.
    # + 80 each, RT-6.2 step 2: a post from the bus is answered in its thread, never only in the terminal.
    # + 70 each, RT-6.33: how to send a file (attach, choirbus-post.sh --file).
    # + 110 each, RT-6.2 step 2: with the result on the bus, one sentence in the terminal.
    # + 120 each, RT-6.34: the host's login-approval ask is not the agent's, a reaction approves nothing.
    # + 60 each, RT-6.6 step 5 (#207): a reply in another agent's thread is that agent's, not the crown's.
    # + 90 each (+ 100 host-managed), RT-6.34: a 'Bus warning' line on a copied login key is the human's, no task.
    # The host process, the relay and the host's "bus off" variant went with the cutover's
    # host side (plan B piece 14d); a corral sandbox is a variant of its own.
    # + 40 each, RT-6.11 step 8: a console answer (via) is a reaction, judged alike (#285).
    # + 90 each, RT-6.13 (#650): a refusal by auto mode is told to the human with an ask, never worked around.
    "self-registering": (2980, 3330, 3480),   # (1860, 2128, 2267)
    "host-managed": (2820, 3150, 3300),       # (1680, 1948, 2087); + get_file (RT-6.23)
    "sandbox": (2870, 3210, 3350),            # session_start refuses inside, RT-6.18
}


@pytest.mark.parametrize("variant", sorted(_INSTRUCTION_BUDGET))
@pytest.mark.parametrize("mode", [0, 1, 2], ids=["no-push", "push", "push+relay"])
def test_instructions_budget(monkeypatch, variant, mode):
    """RT-6.9: the MCP instructions are the per-turn text, in the context of
    every request whether the skill is loaded or not: no variant grows past
    its budget without the budget changing here, with a reason."""
    monkeypatch.setattr(server, "HOST_MANAGED", variant == "host-managed")
    monkeypatch.setattr(server, "SANDBOX", "CORRAL_SANDBOX" if variant == "sandbox" else "")
    monkeypatch.setattr(server, "PUSH", mode >= 1)
    monkeypatch.setattr(server, "RELAY", mode == 2)
    assert len(server._instructions()) <= _INSTRUCTION_BUDGET[variant][mode]


# What the model reads of the bus, hashed (RT-6.9, the token split's first stage): the MCP
# instructions in every variant; the tool names, docstrings and argument schemas; the
# skill and its side files; the hooks' description (hooks.json); the turn-end, wake and
# handoff texts (turnend.py); the lines the hooks' reasons are built of and those the
# listener prints; the lines the clients the agent runs print (choirbus-post.sh, -poll,
# -status); the string literals of the OpenCode plugin and the pi extension that hold a
# sentence (their block, wake, banner and notice texts, renamedText among them); the
# channel check, a digest, pushed tags with each conditional attribute, ASK_PUSH_HINT and
# the more_pending item of wait_for_events. Counting what the bus costs must not cost
# tokens itself: a change here is a deliberate one, with this hash updated in the same PR
# and a reason in its body. The plugin version and a digest's clock time are left out.
# Recomputed in the merge of the flip (plan B piece 14c-2c): its get_me docstring (the NATS name
# without a bot) on top of this branch's instructions without the host process; recomputed
# again in #407's merge of cutover/plan-b: the old setting names refused (#169) on top.
# #411 (PR 414): SKILL.md names what a post with files over NATS answers (files_attached,
# files_refused; copy_pending, copy_error: do not post again).
# #460 (PR 465): SKILL.md names a DM without a bot (over NATS or through the bridge, an
# offline recipient, a replayed DM to check), RT-6.47.
# #454 part 1: coordinator.md says to hand over at about 75 % context and that over NATS the
# crown goes to the agent the HANDOVER names once its take is marked (RT-6.6 step 4, RT-6.38).
# #478 review: coordinator.md says to stay on the bus until the taker shows the crown.
# #469: SKILL.md says OpenCode and pi shell scripts exit 3 (no binary attachment there,
# #474) and one OpenCode session per location; the plugin's NO_BUS and HOST_REFUSED name a
# checkout or worktree, not only corral (RT-6.17 step 2, RT-6.20 step 1).
# #326 (RT-6.46): the new goal tool (its name, docstring and arguments) and coordinator.md's rule.
# #364, decision 6: the goal tool says written_by_foreign and the waiting step's bare login; coordinator.md leaves a foreign writer's record.
# #539 (ADR-007 amendment 2 points 2 and 3): coordinator's `to` and docstring, the crown_moved event's
# tag attributes, SKILL.md's and coordinator.md's lines on a move told and release(to=).
# RT-6.48 (the host's side of the served settings): SKILL.md says to propose no change to
# CB_SETTINGS_FINGERPRINT and tell the human; bus_info's docstring names `settings`.
# #511 (RT-6.34 steps 9 to 11): bus_info's doc names `login`; SKILL.md's line on the login's link
# and code and the login command.
# #464 (RT-6.20 and RT-6.27 step 1, package mode): the plugin's and the extension's new
# sentences are lines for the person (OpenCode's log, pi's UI notice) on a refused package
# start, and code comments; none reaches the model. The read of #557 and the owner's
# decision of 2026-12-03 (bus ask n1:ai-agent-bus-dev:8036, an own environment with hashes):
# the same kind of lines and comments, reworded.
# The read of #557 (n1:ai-agent-bus-dev:8098): the same lines, the interpreter found by uv.
# #542 (RT-6.9 step 3): the stats_report tool is removed, its name, docstring and argument with
# it (the owner's answer of 2026-12-04: the console's stats page replaces it); shorter.
# #532 (Mistral Vibe at the basic level): SKILL.md's and runtime-no-hooks.md's no-hooks lists
# name Vibe; runtime-no-hooks.md says a wait_for_events call there waits at most 50 s and to
# keep polling after ask_human.
# The typed code (the owner's go of 2026-12-04, RT-6.34 step 4): the OpenCode plugin's and the pi
# extension's own login line, a line for the person, says to open the plain link, log in and type
# the code shown there, instead of "the page shows the code, approve only if it matches".
# The rename to Choirbus, second step (#356): the scripts, the plugin, the skill and the tools
# under their new names in the texts the model reads.
# The rename's fourth step (#356): the instructions start "Choirbus <version>, agent bus";
# the skill's description and headings say Choirbus, NATS and a bridge to Mattermost; the
# hooks', the listener's and turnend.py's lines say "bus" where they said Mattermost or "AI
# agent bus"; hooks.json's first sentence and the turn plugins' notice titles say Choirbus;
# SKILL.md no longer names the gone host hooks' MM_REGISTER=always.
# The console as marketplace (ADR-015, the addition of 2026-12-06): SKILL.md says an agent
# proposes and runs no `/plugin` or `claude plugin` command for the bus, with or without a
# console (RT-6.30, RT-6.48), and edits no `extraKnownMarketplaces` or `enabledPlugins` for
# it (RISK-33).
# #285 (RT-6.11 step 8): SKILL.md and the instructions say an answer from the operator console is
# the same reaction with `via: console`, judged alike; a pushed tag carries `via`.
# The login command for OpenCode and pi (#555): the skill says only the person runs the login
# command, in every harness, without naming one.
# merged #602 with #620 and #623.
# merged #285 (console answers, #598) with them.
# #635: the OpenCode plugin's and pi's "no Python" note names Python 3.11 to 3.14.
# #653 (RT-6.49): SKILL.md's console bullet names `CB_HOST` beside `CB_SETTINGS_URL`.
# #658 (RT-6.36 step 1): bus_info's description names `nats_proxy`.
# #622: the OpenCode plugin no longer puts the login line or the login command's lines into
# the session (they go to its TUI entry), so its sentences for them are gone.
# #673: the shell clients moved to cli/; the instructions and SKILL.md name bus_info.cli for their folder, runtime-claude-code.md the listen path the hook names.
# #664: hooks.json's description names the background work's counts (the SubagentStop hook).
# #670 (RT-6.34 step 9): SKILL.md, the instructions' `login` line and both runtime files say to
# show a waiting login's link and code in the agent's own reply when the human cannot see the
# machine (a cloud or remote session), never on the bus; runtime-claude-code.md says the hooks
# hand it to the agent in a Claude Code cloud session.
# #694: coordinator.md says a waits-human step names its ask in its name, which the console links.
# #688: SKILL.md and announce's doc say a second announce replies in the HELLO thread and updates the card.
# ADR-028 (RT-6.48 steps 18 and 19): SKILL.md and the instructions name `tls-only` beside
# CB_SETTINGS_FINGERPRINT as never proposed.
# RT-6.51: SKILL.md and the instructions say an agent never sets or changes a join URL.
# RT-6.49 (removed in 0.114.0): SKILL.md's console bullet says `CB_HOST` is refused.
# RT-6.50 step 8: bus_info's docstring names closed_homes, whose why is data.
# ADR-029 (#745): SKILL.md and coordinator.md say the home's owner sets the ask mode and the mandate in the
# console, no slash command.
# RT-6.38 step 4: coordinator's docstring says no_coordinator names why nobody may take a crown
# (a foreign owner circle in the home), in place of "takes it on its own", at the same length.
# Both of the above together (#761 merged with #763):
# ADR-028's amendment of 2026-12-11 (#772 part B, RT-6.34 step 9): bus_info's docstring says
# its login's link and code are given only where the harness has no other way, shorter than before:
# #772 part C (RT-6.34 step 10): hooks.json's description says the prompt hook answers
# /choirbus:join to the person alone, before the model sees it.
# Both together (#783 merged with #784):
# #788: runtime-no-hooks.md says "no UI of yours shows it" for when bus_info.login holds the link
# and code (OpenCode and pi without a UI join Cursor, Codex, Vibe and cloud), shorter than the list:
# #650 (RT-6.13): the instructions, SKILL.md and runtime-claude-code.md say a refusal by auto mode is
# told to the human with an ask, hooks.json's description and the Stop hook's reason name it, and
# hooks/permission-denied.sh is one more hook file:
# Both together (#792 merged with #791):
# #785 (RT-6.46): coordinator.md names the goal state paused, its why, and when to pause.
# #806 (text only): the crown holder's election, receipt timings, for_crown and 👑 status lines
# moved from SKILL.md to coordinator.md; members keep the short crown block.
# 0.117.1 (RT-6.51, RT-6.34 step 10): the OpenCode and pi "Join: none yet..." literals name no line any more,
# the line is its own "Join with, in your own shell on this host: ..." line:
# 0.118.0 (#838, ADR-032, #832): choirbus-status.sh lost its Mattermost path and its comment and error lines
# (the model reads that script's lines); the hash had not moved with #838 (the review ran two test files).
# #844 (#812) changes no text the model reads.
# #831 (B1, ADR-032 point 1): the instructions' corral sentence drops "and plan B piece" (every piece is on).
_MODEL_TEXT_SHA256 = "b93697310dff8cf79cc712792ff43a849f98fd59744ca0aae62b23598b63a8d8"
_ROOT = Path(__file__).resolve().parents[2]
# A one-line string literal of TypeScript, or a comment (skipped, so a quote in a comment is none).
_TS_TOKEN = re.compile(r'//[^\n]*|/\*.*?\*/|"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)*\'|`(?:[^`\\\n]|\\.)*`', re.S)


def _sentences(source: str) -> list[str]:
    """The string literals of a TypeScript source that hold a sentence (a space, 20 or more
    characters): what a plugin can put into the model's context."""
    return [m[0] for m in _TS_TOKEN.finditer(source)
            if m[0][0] in "\"'`" and len(m[0]) >= 22 and " " in m[0]]


def _model_text(monkeypatch) -> bytes:
    import asyncio
    import hashlib

    parts: list[str] = []
    names = ("HOST_MANAGED", "SANDBOX", "PUSH", "RELAY")
    before = {name: getattr(server, name) for name in names}
    for host, sandbox in ((False, ""), (True, ""), (False, "CORRAL_SANDBOX")):
        for push, relay in ((False, False), (True, False), (True, True)):
            for name, value in (("HOST_MANAGED", host), ("SANDBOX", sandbox),
                                ("PUSH", push), ("RELAY", relay)):
                monkeypatch.setattr(server, name, value)
            parts.append(server._instructions())
    for name, value in before.items():
        monkeypatch.setattr(server, name, value)
    tools = asyncio.run(server.mcp.list_tools())
    parts += [json.dumps([t.name, t.description, t.input_schema], sort_keys=True)
              for t in sorted(tools, key=lambda t: t.name)]
    files = sorted((_ROOT / "skills").rglob("*.md")) + [
        _ROOT / "hooks" / "hooks.json", _ROOT / "mcp" / "src" / "choirbus" / "turnend.py"]
    parts += [f.read_text() for f in files]
    # Pushed tags: the channel check, a digest, and one tag per conditional attribute.
    parts.append(json.dumps(channel.check("0" * 8), sort_keys=True))
    post = {"id": "p" * 26, "root_id": "r" * 26, "channel": "c", "author": "a", "shown_as": "A",
            "at": "12:00", "message": "TASK x", "files": [{"id": "f" * 26, "name": "n.txt"}], "edited": True}
    base = {"kind": "mention", "from_agent": True, "from_trusted_human": False, "post": post}
    extras = [{}, {"trusted_human": "h", "from_trusted_human": True}, {"ask": "q", "emoji": "+1", "answer": "yes"},
              {"to": "all", "intent": "fyi"}, {"departed": "x", "not_here": "y"},
              {"foreign": True, "owner": "o", "root_from_trusted_human": "h"}, {"advice": "a"},
              {"mandated": "m", "mandated_by": "b"}, {"choice": "c", "chosen": "d"}, {"guest": True},
              {"lobby": True}, {"expired": True}, {"not_approver": True}, {"for_crown": True},
              {"debug": "d"}, {"kind": "reaction"}, {"via": "console"}]
    parts += [json.dumps(channel.notification(base | x), sort_keys=True) for x in extras]
    held = [base, base | {"intent": "fyi"}, base | {"gated": "untrusted"}, {"kind": "stall", "post": {"message": "s"}}]
    parts.append(re.sub(r"\d\d:\d\d", "<t>", json.dumps(channel.digest(held * 6, 0.0), sort_keys=True)))
    parts.append(server.ASK_PUSH_HINT)
    parts += [line.strip() for line in (_ROOT / "mcp" / "src" / "choirbus" / "server.py")
              .read_text().splitlines() if '"kind": "more_pending"' in line]
    # The hooks' and the listener's sentences: what a hook's reason is built of, what the
    # listener prints; the lines the agent's clients print.
    for f in sorted((_ROOT / "hooks").glob("*.sh")) + [_ROOT / "cli" / "choirbus-listen.sh"]:
        for line in f.read_text().splitlines():
            if m := re.match(r"\s*((?:answer_)?reason\+?=.*)", line):
                parts.append(m[1])
            parts += re.findall(r'(?:echo|say [a-z]+) ("[^"]*")', line)
    for name in ("choirbus-post.sh", "choirbus-poll.sh", "choirbus-status.sh"):
        parts += [line.strip() for line in (_ROOT / "cli" / name).read_text().splitlines()
                  if re.search(r"\b(echo|printf)\b", line)]
    # The plugins' sentences.
    for f in (_ROOT / "opencode" / "plugin" / "choirbus.ts", _ROOT / "pi" / "choirbus.ts"):
        parts += _sentences(f.read_text())
    text = "\x00".join(parts).replace(server.VERSION, "<version>")
    return hashlib.sha256(text.encode()).hexdigest().encode()


def test_counting_costs_no_model_tokens(monkeypatch):
    """RT-6.9 (the token split's first stage): what the model reads of the bus is
    byte-identical to what _MODEL_TEXT_SHA256 pins, so the measurement runs in code only:
    the instructions, the tool docs and schemas, the skill, hooks.json, turnend.py, the
    hooks' reasons and the listener's lines, the lines of choirbus-post.sh, -poll and
    -status, the OpenCode plugin's and the pi extension's sentences, the channel check, a
    digest, pushed tags with each conditional attribute, ASK_PUSH_HINT and more_pending."""
    got = _model_text(monkeypatch).decode()
    assert got == _MODEL_TEXT_SHA256, (
        f"the text the model reads changed ({got}): on purpose? update _MODEL_TEXT_SHA256 "
        "and say why in the PR (RT-6.9: counting adds no tokens)")


@pytest.mark.parametrize("message,kind,out", [
    ("on it", "ack", "ACK · on it"), ("ACK – on it", "ACK", "ACK – on it"),
    ("**DONE** #46 merged", "done", "**DONE** #46 merged"), ("PR #57", "RESULT", "PR #57"),
    ("PR #57 merged", "DONE", "DONE · PR #57 merged"), ("", "IDLE", "IDLE"),
    ("No worries", "ACK", "ACK · No worries"), ("on it", "", "on it"),
])
def test_kind_leads_the_text(message, kind, out):
    """RT-6.14 step 2: kind is put first unless the text starts with it, so
    text and props say the same; any case."""
    assert a2a.lead(message, kind) == out
    assert a2a.word(out) == (kind.upper() or None)


@pytest.mark.parametrize("message,kind,error", [
    ("on it", "OK", "kind must be one of TASK, DELEGATE, ACK"),
    ("DONE · merged", "ACK", "kind is ACK but the message starts with DONE"),
])
def test_kind_is_a_bus_word_and_agrees_with_the_text(message, kind, error):
    """RT-6.14 step 2: an unknown kind, or one the first word contradicts, is refused."""
    with pytest.raises(ValueError, match=error):
        a2a.lead(message, kind)


def test_intent_follows_the_kind():
    """RT-6.14 step 2: action, reply or fyi from the kind; nothing for a plain
    post. Read from props only, never from the text."""
    by = {w: a2a.intent(w) for w in a2a.WORDS}
    assert {w for w, i in by.items() if i == a2a.ACTION} == {"TASK", "DELEGATE", "HANDOVER", "CANCEL"}
    assert {w for w, i in by.items() if i == a2a.REPLY} == {"BLOCKED", "NO"}
    assert a2a.intent(a2a.ASK) == a2a.intent(a2a.PERMISSION) == a2a.REPLY
    assert a2a.annotate(kind=a2a.ASK) == {"v": 1, "kind": "ask", "state": "input-required",
                                          "intent": "reply"}
    assert a2a.intent("plain") is None and a2a.annotate("plain") is None
    assert a2a.intent_of({"props": {"a2a": {"intent": "fyi"}}}) == a2a.FYI
    for odd in ({"a2a": {"intent": "later"}}, {"a2a": "fyi"}, "fyi", None):
        assert a2a.intent_of({"message": "DONE", "props": odd}) is None


@pytest.mark.asyncio
async def test_kind_is_written_to_text_and_props(bus):
    """RT-6.14 step 2: post_message and reply_in_thread take kind; a refused
    kind posts nothing."""
    c = bus([])
    await server.reply_in_thread(root_id=T26, message="merged", kind="done")
    await server.post_message(message="relay · @agent-a", kind="TASK")
    assert [p["message"] for p in c.posted] == ["`DONE` · merged", "`TASK` · relay · @agent-a"]  # step 2: in backticks
    assert [p["props"]["a2a"]["intent"] for p in c.posted] == ["fyi", "action"]
    out = json.loads(await server.reply_in_thread(root_id=T26, message="DONE", kind="ACK"))
    assert "kind is ACK" in out["refused"] and "ACK" in out["kinds"]
    assert len(c.posted) == 2


@pytest.mark.asyncio
async def test_a_late_claim_learns_who_has_the_task(bus, monkeypatch):
    """RT-6.14 step 3: the first ACK, PROGRESS or RESULT in thread order takes
    the task; a later one gets taken_by back. Once the bot holds a task, its
    next claims there read no thread."""
    monkeypatch.setattr(server, "_my_tasks", set())
    root = P(T26, LEIT, "TASK · relay", at=0)
    c = bus([root, P("a1", A, "ACK", root=T26, at=10), P("m1", ME, "ACK", root=T26, at=20)])
    out = json.loads(await server.reply_in_thread(root_id=T26, message="on it", kind="ACK"))
    assert out["taken_by"] == "agent-a"
    out = json.loads(await server.reply_in_thread(root_id=T26, message="BLOCKED on #44"))
    assert "taken_by" not in out  # no claim: no thread read
    c = bus([root, P("m1", ME, "ACK", root=T26, at=10), P("a1", A, "ACK", root=T26, at=20)])
    reads = []
    orig = c.thread

    async def thread(r):
        reads.append(r)
        return await orig(r)
    c.thread = thread
    for _ in range(2):
        out = json.loads(await server.reply_in_thread(root_id=T26, message="PROGRESS · half"))
        assert "taken_by" not in out
    assert reads == [T26]


@pytest.mark.asyncio
async def test_an_fyi_reply_wakes_the_threads_starter(bus, monkeypatch):
    """RT-6.14, RT-6.12 step 3: the delegator waits for the RESULT in its TASK
    thread, so it is pushed; an agent that only posted in a thread gets it in
    the digest."""
    monkeypatch.setattr(server, "_my_roots", set())
    monkeypatch.setenv("CB_MM_BOT_USER_ID", ME)
    bus([P("t", ME, "TASK · x"), P("a1", A, "ACK", root="t"),
         P("t2", LEIT, "TASK · y"), P("m1", ME, "ACK", root="t2")])

    def item(root):
        return {"kind": "watched_channel", "from_agent": True, "intent": "fyi",
                "post": {"id": "n", "root_id": root, "message": "RESULT · PR #5"}}
    assert await server._push_addressed(item("t"))
    assert not await server._push_addressed(item("t2"))
    assert server._my_roots == {"t"}


def test_an_ask_an_agent_resolved_is_not_open():
    """RT-6.11, RT-6.19: resolve_ask's ✅ closes the ask, also one of an earlier
    session of another bot; a ✅ by a human not asked or trusted does not."""
    posts = [P("q1", A, "\U0001F64B @dembaca — **Merge #44?**", at=0,
               metadata={"reactions": [{"emoji_name": "white_check_mark", "user_id": B}]}),
             P("q2", A, "\U0001F64B @dembaca — **Rename it?**", at=1,
               metadata={"reactions": [{"emoji_name": "white_check_mark", "user_id": "x" * 26}]})]
    assert [a["ask"] for a in tasks.open_asks(posts, {**NAMES, "x" * 26: "someone"})] == ["q2"]


def test_a_foreign_agents_check_mark_keeps_the_ask_open():
    """RT-6.11, ADR-001: another owner's agent cannot close an ask with ✅;
    tasks.ask_closers names whom to sort into peer and foreign."""
    posts = [P("q1", A, "\U0001F64B @dembaca — **Merge #44?**", at=0,
               metadata={"reactions": [{"emoji_name": "white_check_mark", "user_id": B}]})]
    assert tasks.ask_closers(posts) == {B}
    assert [a["ask"] for a in tasks.open_asks(posts, NAMES, foreign={B})] == ["q1"]
    assert tasks.open_asks(posts, NAMES, foreign=set()) == []


def test_the_askers_own_check_mark_closes_its_ask_even_when_it_counts_as_foreign():
    """#730, RT-6.19: an agent that signed off counts as foreign once its owner can no longer
    be read (owners.foreign), and its own resolve_ask kept its ask open in the stall check
    for good. The asker's own ✅ closes its ask; another foreign agent's still does not."""
    posts = [P("q1", A, "\U0001F64B @dembaca — **Merge #731?**", at=0,
               metadata={"reactions": [{"emoji_name": "white_check_mark", "user_id": A}]}),
             P("q2", A, "\U0001F64B @dembaca — **Merge #732?**", at=1,
               metadata={"reactions": [{"emoji_name": "white_check_mark", "user_id": B}]})]
    assert [a["ask"] for a in tasks.open_asks(posts, NAMES, foreign={A, B})] == ["q2"]


@pytest.mark.parametrize("prefix", ["", "bgl_"])
def test_the_bridges_copy_of_a_nats_ask_is_no_ask(monkeypatch, prefix):
    """#730, RT-6.19: the bridge's Mattermost copy of a NATS ask (or of its `🙋 ask <id>` line)
    names the NATS post it mirrors; after a restart the session no longer knows its sender, so
    the read keeps it. It is never an ask of its own: the NATS original is judged by its own
    answer and close, and a copy that only looks like a 🙋 post is skipped as well."""
    if prefix:
        monkeypatch.setenv("CB_PROPS_PREFIX", prefix)
    else:
        monkeypatch.delenv("CB_PROPS_PREFIX", raising=False)
    key = (prefix or "x_") + "nats_id"
    posts = [P("c" * 26, A, "\U0001F64B @dembaca — **Merge #731?**", at=0,
               props={key: "n1:web-app:12666"}),
             P("d" * 26, A, "\U0001F64B Merge #731?", at=1, root="t" * 26,
               props={key: "n1:web-app:12667"}),
             P("e" * 26, A, "\U0001F64B @dembaca — **Rename it?**", at=2,
               props={key: "not a NATS id"})]
    assert [a["ask"] for a in tasks.open_asks(posts, NAMES)] == ["e" * 26]
    native = P("n1:web-app:12666", A, "\U0001F64B @dembaca — **Merge #731?**", at=3,
               props={key: "n1:web-app:1"})
    assert [a["ask"] for a in tasks.open_asks([native], NAMES)] == ["n1:web-app:12666"]


@pytest.mark.asyncio
async def test_every_tool_refuses_an_unknown_argument_and_names_the_valid_ones():
    """RT-6.11, IF-04: no bus tool drops an argument it does not have: the schema
    says additionalProperties false and the call fails with the field's name and
    the tool's arguments (`ask_human(need=..., question=...)` once posted a card
    without its question)."""
    from mcp.server.mcpserver.exceptions import ToolError

    tools = await server.mcp.list_tools()
    assert len(tools) > 10
    for tool in tools:
        assert tool.input_schema.get("additionalProperties") is False, tool.name
        with pytest.raises(ToolError) as err:
            await server.mcp.call_tool(tool.name, {"no_such_argument": "x"})
        text = str(err.value)
        assert "no argument no_such_argument" in text, (tool.name, text)
        assert all(name in text for name in tool.input_schema.get("properties", {})), tool.name
    with pytest.raises(ToolError) as err:  # a missing argument is named in the same answer
        await server.mcp.call_tool("ask_human", {"question": "x"})
    assert "no argument question" in str(err.value) and "also wrong: need (field required)" in str(err.value)


def test_the_instructions_name_the_props_prefix_in_force(monkeypatch):
    """RT-6.16 step 8: an agent reads the prefix with the instructions, not from a refusal."""
    monkeypatch.delenv("CB_PROPS_PREFIX", raising=False)
    assert "props keys start with x_." in server._instructions()
    monkeypatch.setenv("CB_PROPS_PREFIX", "bgl_")
    assert "props keys start with bgl_." in server._instructions()


@pytest.mark.asyncio
async def test_a_crashing_tool_names_its_cause():
    """The SDK answers a crash with a bare "Error executing tool <name>"
    (`mcp/server/mcpserver/tools/base.py`) and keeps the cause on the server: the NATS
    pilot saw exactly that, and the reason stood only in the host log. Through the
    **real** handler (no fake), so the type the SDK logs with a traceback is the one
    that carries the cause to the client."""
    from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

    from choirbus import server as srv

    test_server = srv._StrictServer("crash-test")

    @test_server.tool()
    async def zz_crash() -> str:
        raise RuntimeError("boom")

    with pytest.raises(ToolError) as err:
        await test_server.call_tool("zz_crash", {})
    assert "RuntimeError: boom" in str(err.value), str(err.value)
    # `UnexpectedToolError` is what makes the SDK write the traceback to the host log
    # (`mcp/server/mcpserver/server.py`: `logger.exception` only for that type), so the
    # cause is never lost on both sides.
    assert isinstance(err.value, UnexpectedToolError), type(err.value)


def test_a_cause_that_may_hold_a_credential_names_the_type_only():
    from choirbus import server as srv

    # #408: a secret's word hides the text, a value without one is redacted (secret_scan.error_text;
    # the full corpus in test_secret_scan, the bus's own refusals in test_bus_error)
    for text, value in (("posting failed token=SECRETSECRET", "SECRETSECRET"),
                        ('{"token": "abc123xyz"}', "abc123xyz"), ("nats://bot:hunter2@host:4222", "hunter2"),
                        ("api_key=abcdefgh", "abcdefgh"), ("Bearer abcdef", "abcdef"),
                        ("passwd=hunter22", "hunter22"), ("pwd=hunter2", "hunter2"),
                        ("credentials=a:b1234567", "b1234567"), ("session_id=abcdefgh", "abcdefgh"),
                        ("sig=abcdefgh", "abcdefgh"), ("invalid password 'hunter2'", "hunter2"),
                        ("password=abc", "=abc"), ("Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
                        ("X-Enrollment-Secret abc123", "abc123"), ("a" * 20, "a" * 20)):
        got = srv._cause_text(RuntimeError(text))
        assert value not in got and ("[redacted]" in got or "details hidden" in got), (text, got)
    # a text is judged whole (the crown's read of #530); one over secret_scan.MAX_LINE hides
    assert "details hidden" in srv._cause_text(RuntimeError("x" * 5000))
    assert srv._cause_text(RuntimeError("boom")) == "RuntimeError: boom"
    # what must stay readable: a path without a secret word or a long run
    for text in ("post failed with 403", "the thread is gone"):
        assert "details hidden" not in srv._cause_text(RuntimeError(text)), text


def test_an_id_in_a_cause_is_no_credential():
    """#429 point 2: a plain NotFound was hidden because the post id in it matched the
    long-run guard. The bus's own ids are shown with their message; a key-like run is not."""
    from choirbus import server as srv

    not_found = type("NotFound", (Exception,), {})  # the type decides, not the message
    for text in ("NotFound: post 9qftuuwr6tdm5gzfjjx3x1wu6r",
                 "NotFound: n1:ai-agent-bus-dev:4144"):
        got = srv._cause_text(not_found(text))
        assert "details hidden" not in got and text in got, got
    got = srv._cause_text(RuntimeError("the agent nats-zaw46q5xueykrszja7mp3tu47 is gone"))
    assert "details hidden" not in got, got
    # a run that only looks like an id is redacted, and so is a named secret's value (#408)
    for text, value in (("abcdefghijklmnopqrstuvwx", "abcdefghijklmnopqrstuvwx"), ("A1b2C3d4" * 4, "A1b2C3d4"),
                        ("a" * 33, "a" * 33), ("token=abcdefgh", "abcdefgh")):
        got = srv._cause_text(RuntimeError(text))
        assert value not in got and ("[redacted]" in got or "details hidden" in got), (text, got)
    # #441's review: a bare 26-character run is a Mattermost token's shape, not an id — it is
    # shown only in a NotFound that names it, never bare and never in another cause.
    bare = "z" * 26
    assert bare not in srv._cause_text(RuntimeError(f"login failed for {bare}"))
    assert bare not in srv._cause_text(type("NotFound", (Exception,), {})(bare))
    assert bare in srv._cause_text(type("NotFound", (Exception,), {})("post " + bare))


def test_a_http_status_error_names_the_status_and_hides_the_query_and_body(monkeypatch):
    """RT-6.11 step 1, #263: the parts of an httpx error that are never a credential stay
    readable - the status, the method, the URL's scheme, host and path - so a 403 from the
    registrar reads as one. The query, the userinfo and the body stay out; the method, the
    path (also decoded) and the reason phrase are guarded like any other message."""
    import httpx

    from choirbus import server as srv

    monkeypatch.setenv("CB_MM_CHAT_URL", "https://chat.example.org")
    monkeypatch.delenv("MM_REGISTER_URL", raising=False)
    req = httpx.Request("POST", "https://chat.example.org/register/v1/agents?token=SECRETSECRET",
                        headers={"Authorization": "Bearer SECRETSECRET"})
    exc = httpx.HTTPStatusError("Client error '403 Forbidden'", request=req,
                                response=httpx.Response(403, request=req))
    got = srv._cause_text(exc)
    assert got.startswith("HTTPStatusError 403 Forbidden (POST https://chat.example.org/register/v1/agents)")
    assert "SECRETSECRET" not in got and "?token" not in got
    assert "registration secret was refused" in got and "MM_REG_SECRET" in got

    # another host or path: no registrar hint, and userinfo and query stay out
    other = httpx.Request("GET", "https://bot:hunter2@chat.example.org/api/v4/posts?k=v")
    got = srv._cause_text(httpx.HTTPStatusError("x", request=other,
                                                response=httpx.Response(404, request=other)))
    assert got == "HTTPStatusError 404 Not Found (GET https://chat.example.org/api/v4/posts)"
    assert "hunter2" not in got and "?k=v" not in got
    # a 403 elsewhere is no registrar 403, and another host's /register/ is none either
    for url in ("https://chat.example.org/api/v4/posts", "https://evil.example/register/v1/agents"):
        req = httpx.Request("POST", url)
        got = srv._cause_text(httpx.HTTPStatusError("x", request=req,
                                                    response=httpx.Response(403, request=req)))
        assert "registration secret" not in got, got
    # MM_REGISTER_URL names the registrar, whatever its path
    monkeypatch.setenv("MM_REGISTER_URL", "https://reg.example/agents")
    req = httpx.Request("POST", "https://reg.example/agents")
    got = srv._cause_text(httpx.HTTPStatusError("x", request=req,
                                                response=httpx.Response(403, request=req)))
    assert "registration secret" in got


def test_a_token_in_the_path_method_or_reason_hides_the_whole_line(monkeypatch):
    """#263: a path can carry a token (`/hooks/<token>`, also URL-encoded), and the method
    and the reason phrase are free text: any of them hides all of it but status and host."""
    from types import SimpleNamespace

    import httpx

    from choirbus import server as srv

    monkeypatch.setenv("CB_MM_CHAT_URL", "https://chat.example.org")
    for path in ("/hooks/SECRETSECRET", "/hooks/SECRET%53ECRET"):
        req = httpx.Request("GET", "https://chat.example.org" + path)
        got = srv._cause_text(httpx.HTTPStatusError("x", request=req,
                                                    response=httpx.Response(404, request=req)))
        assert got == "HTTPStatusError 404 https://chat.example.org", got
    for method, reason in (("POST token=SECRETSECRET", "Not Found"), ("GET", "token=SECRETSECRET")):
        req = httpx.Request("GET", "https://chat.example.org/x")
        cause = httpx.HTTPStatusError("x", request=req, response=httpx.Response(404, request=req))
        cause.request = SimpleNamespace(method=method, url="https://chat.example.org/x")
        cause.response = SimpleNamespace(status_code=404, reason_phrase=reason)
        got = srv._cause_text(cause)
        assert got == "HTTPStatusError 404 https://chat.example.org", got
    # a 3xx shows the status, the reason and the path, never the body or a Location header
    req = httpx.Request("GET", "https://chat.example.org/x")
    got = srv._cause_text(httpx.HTTPStatusError("x", request=req, response=httpx.Response(
        302, request=req, headers={"Location": "https://chat.example.org/?token=SECRETSECRET"})))
    assert got == "HTTPStatusError 302 Found (GET https://chat.example.org/x)"
    assert "SECRETSECRET" not in got


def test_a_class_merely_named_http_status_error_is_no_http_cause():
    """#263: the class is httpx's, checked with `isinstance` - a look-alike keeps the old path."""
    from choirbus import server as srv

    class HTTPStatusError(Exception):
        request = type("R", (), {"method": "GET", "url": "https://chat.example.org/x"})()
        response = type("P", (), {"status_code": 403, "reason_phrase": "Forbidden"})()

    got = srv._cause_text(HTTPStatusError("boom"))
    assert got == "HTTPStatusError: boom"


def test_a_cause_is_one_bounded_line():
    from choirbus import server as srv

    got = srv._cause_text(RuntimeError("word " * 200))
    assert len(got) <= srv.CAUSE_MAX + 1, len(got)
    assert got.endswith("…")


@pytest.mark.asyncio
async def test_a_wrong_argument_is_no_crash(caplog):
    """Fable's regression: a missing or wrongly typed argument must keep the plain
    `ToolError` path (field names, INFO line), not become `UnexpectedToolError` with a
    traceback and a cut or hidden text."""
    from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

    from choirbus import server as srv

    # a *missing* argument: this is the case that took the crash path before
    with pytest.raises(ToolError) as err:
        await srv.mcp.call_tool("post_message", {})
    assert not isinstance(err.value, UnexpectedToolError), type(err.value)
    assert "message" in str(err.value) and "Field required" in str(err.value), str(err.value)
