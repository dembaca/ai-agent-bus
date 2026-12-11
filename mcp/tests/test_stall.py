"""RT-6.19 (docs/arc42/06-runtime-view.md): the coordinator's server notices a
stall and wakes it; open asks remind their human. Fake clocks throughout."""

import asyncio
import dataclasses
import fcntl
import json
import os
import time

import pytest

from choirbus import a2a, asks, channel, hookapi, lease, mandate, remind, server, stall, stats, tasks
from choirbus.client import post_of, reaction_of
from choirbus.model import Me, Post, RosterEntry, Thread
from choirbus.websocket_inbox import WebSocketInbox

from fakes import FakeEvents

ME = "c" * 26          # the coordinator
BOB = "b" * 26         # an agent
EVE = "e" * 26         # another agent
HUMAN = "h" * 26       # a trusted human
NOW = int(time.time()) + 0.437   # not round: Mattermost times are ms, clocks are not whole seconds
UNTRUSTED = "u" * 26   # a human, not trusted


def pid(n: int) -> str:
    return f"{n:026d}"


def post(n: int, user: str, message: str, ago_min: float, root: int = 0, kind: str = "",
         metadata: dict | None = None) -> Post:
    p = {"id": pid(n), "user_id": user, "message": message,
         "create_at": int((NOW - ago_min * 60) * 1000) - 123, "root_id": pid(root) if root else ""}
    props = a2a.props(message, kind=kind)
    if props:
        p["props"] = props
    if metadata:
        p["metadata"] = metadata
    return post_of(p)


class Client:
    token = "t"
    session = None
    channel_name = project_channel_name = ""

    def __init__(self):
        self.posts: list[Post] = []
        self.names = {ME: "agent-coord", BOB: "agent-bob", EVE: "agent-eve", HUMAN: "dembaca",
                      UNTRUSTED: "visitor"}
        self.trusted = {HUMAN: "dembaca"}
        self.reacts: dict[str, list[dict]] = {}
        self.sent: list[dict] = []
        self.guest_posts: list[Post] = []   # the mandated guest channel's (RT-6.26 step 9)

    async def posts_after(self, since_ms, channel_id=None):
        return sorted(self.guest_posts if channel_id else self.posts, key=lambda p: p.create_at)

    async def usernames(self, ids):
        return {i: self.names[i] for i in ids if i in self.names}

    async def unapproved(self, posts):
        return set()  # nothing over NATS (RT-6.42)

    async def trusted_humans(self):
        return self.trusted

    async def agents(self, ids):
        return {i for i in ids if i in (ME, BOB, EVE)}

    # Every bot read without an owner: the owner split is off (ADR-001
    # activation), not left in doubt (ADR-016, RT-6.16).
    async def get_me(self):
        return Me(id=ME, username="agent-coord")

    async def bot_description(self, user_id):
        return ""

    async def agent_owner(self, user_id, *, at: float | None = None):
        return ""

    async def attested_circle(self, user_id, *, at: float | None = None):
        return None

    async def agent_anchor(self, user_id):
        return None  # nothing is relayed to a session with a Mattermost bot (RT-6.47)

    async def own_anchors(self):
        return None

    async def trust_closed(self):
        return False

    async def reactions(self, post_id):
        return [reaction_of(r) for r in self.reacts.get(post_id, [])]

    async def work_channel_id(self):
        return "c" * 26

    async def thread(self, post_id):
        return Thread("", posts=tuple(p for p in self.posts if post_id in (p.id, p.root_id)))

    async def post(self, message, *, channel_id=None, root_id=None, props=None):
        self.sent.append({"message": message, "root_id": root_id, "props": props})
        return post_of({"id": pid(900 + len(self.sent)), "message": message})


@pytest.fixture
def bus(monkeypatch):
    monkeypatch.setenv("MM_AGENT_PREFIX", "agent-")
    monkeypatch.setenv("CB_MM_BOT_USER_ID", ME)
    client = Client()
    roster = {"agent-coord": "listening", "agent-bob": "listening", "agent-eve": "listening"}

    async def fake_roster(_client):
        # a status "idle+bg" stands for an idle agent whose presence states background work (#664)
        return [RosterEntry(username=u, status=s.split("+")[0], coordinator=u == "agent-coord",
                            crown=u == "agent-coord", background="1 subagent" if s.endswith("+bg") else "")
                for u, s in roster.items()]

    monkeypatch.setattr(lease, "roster", fake_roster)
    woken: list[str] = []

    def sink(text):
        woken.append(text)
        return True

    monkeypatch.setattr(stall, "sink", sink)
    monkeypatch.setattr(stall, "waiting", lambda: False)
    monkeypatch.setattr(stall, "_held", False)
    monkeypatch.setattr(stall, "_seen_answers", {})
    client.roster, client.woken = roster, woken
    return client


async def look(bus, after_min: float = 0):
    return await stall.check(bus, ME, NOW + after_min * 60)


# --- what is a stall --------------------------------------------------------------------

def _open(bus, what: str) -> None:
    if what == "task":
        bus.posts += [post(1, ME, "TASK · Fix the parser · @agent-bob", 60),
                      post(2, BOB, "ACK · on it", 50, root=1)]
    elif what == "ask":
        bus.posts += [post(1, BOB, "\U0001F64B @dembaca — **Merge PR #4?**", 50, kind=a2a.ASK)]
    elif what == "post":
        bus.posts += [post(1, HUMAN, "@agent-bob can you look at the build?", 50)]
    else:
        bus.posts += [post(1, BOB, "HELLO · here", 50)]


@pytest.mark.parametrize("what", ["task", "ask", "post", "nothing"])
@pytest.mark.parametrize("quiet_min", [5, 15])
@pytest.mark.parametrize("working", [False, True])
async def test_stall_needs_something_open_quiet_and_nobody_working(bus, what, quiet_min, working):
    """RT-6.19: open item × 10 min quiet × no agent working, and only then;
    an ask its agent's server reminds is no item that wakes (step 2)."""
    _open(bus, what)
    bus.posts.append(post(3, EVE, "PROGRESS · still reading", quiet_min))
    if working:
        bus.roster["agent-eve"] = "working"
    await look(bus)
    assert bool(bus.woken) == (what not in ("nothing", "ask") and quiet_min >= 10 and not working)


async def test_background_work_is_activity_like_a_turn(bus):
    """RT-6.19, RT-6.6 step 14, #664: an agent idle after its turn but with a subagent or a
    background job still running is not silent: the quiet period starts over, as for one
    that is `working`; without it the same stall wakes the 👑."""
    _open(bus, "task")
    bus.posts.append(post(3, EVE, "PROGRESS · still reading", 15))
    bus.roster["agent-eve"] = "idle+bg"
    await look(bus)
    assert bus.woken == []
    bus.roster["agent-eve"] = "idle"  # the background work ended: CB_STALL_SEC of quiet from there
    await look(bus, after_min=11)
    assert bus.woken


async def test_nothing_open_looks_again_later_without_waking(bus):
    """RT-6.19: a quiet bus with nothing open is no stall."""
    _open(bus, "nothing")
    assert await look(bus) is None
    assert bus.woken == []


async def test_only_the_crown_holder_looks(bus, monkeypatch):
    """RT-6.19: the check runs in the coordinator's server only; reminders run for every agent."""
    calls = []

    async def fake_check(client, uid, now=None):
        calls.append("check")
        return 5.0

    async def fake_tick(client, uid, now=None):
        calls.append("remind")
        return 50.0

    monkeypatch.setattr(stall, "check", fake_check)
    monkeypatch.setattr(remind, "tick", fake_tick)
    monkeypatch.setattr(lease, "crown_held", lambda uid: False)
    assert await stall.watch(bus) == 50.0 and calls == ["remind"]
    monkeypatch.setattr(lease, "crown_held", lambda uid: True)
    calls.clear()
    assert await stall.watch(bus) == 5.0 and calls == ["remind", "check"]


async def test_a_waiting_assignee_waits_on_purpose(bus):
    """RT-6.19: WAITING from the assignee is no stall; BLOCKED is."""
    bus.posts += [post(1, ME, "TASK · Deploy · @agent-bob", 60),
                  post(2, BOB, "ACK · on it", 55, root=1),
                  post(3, BOB, "WAITING · CI runs for an hour", 50, root=1)]
    await look(bus)
    assert bus.woken == []
    bus.posts.append(post(4, BOB, "BLOCKED · which branch?", 40, root=1))
    await look(bus, 1)
    assert bus.woken and "task blocked" in bus.woken[0] and "next: agent-coord" in bus.woken[0]


async def test_addressed_posts_count_until_the_addressee_answers(bus):
    """RT-6.19: a post @-mentioning a reachable agent, without its answer in the
    thread; not an agent's fyi post, not an unreachable agent, not a day old."""
    bus.posts += [post(1, HUMAN, "@agent-bob can you look at the build?", 50),
                  post(2, BOB, "yes, looking", 45, root=1)]
    await look(bus)
    assert bus.woken == []
    bus.posts = [post(1, EVE, "RESULT · done, fyi @agent-bob", 50, kind="")]
    await look(bus, 1)
    assert bus.woken == []
    bus.posts = [post(1, HUMAN, "@agent-gone are you there?", 50)]
    await look(bus, 2)
    assert bus.woken == []
    bus.posts = [post(1, HUMAN, "@agent-bob are you there?", 25 * 60)]
    await look(bus, 3)
    assert bus.woken == []
    bus.posts = [post(1, EVE, "@agent-bob which port?", 50)]
    await look(bus, 4)
    assert len(bus.woken) == 1 and "next: agent-bob" in bus.woken[0] and "post " + pid(1) in bus.woken[0]


async def test_reminders_are_no_activity(bus):
    """RT-6.19: the server's own ask reminders do not end the quiet."""
    _open(bus, "task")
    bus.posts.append(post(5, BOB, "\U0001F514 @dembaca — reminder: **Merge PR #4?**", 2, root=1, kind=a2a.REMINDER))
    await look(bus)
    assert len(bus.woken) == 1


async def test_wakes_back_off_and_cap_and_activity_starts_over(bus, monkeypatch):
    """RT-6.19: 10 min of quiet, then 20, 40 … min after each wake, capped at
    MM_REMIND_MAX_SEC; a post by an agent resets the sequence."""
    monkeypatch.setenv("CB_REMIND_MAX_SEC", "3000")
    _open(bus, "task")                       # last activity 50 min ago
    times = []
    for minute in range(0, 400):
        before = len(bus.woken)
        await look(bus, minute)
        if len(bus.woken) > before:
            times.append(minute)
        if len(times) == 5:
            break
    assert times == [0, 20, 60, 110, 160]    # gaps 20, 40, then the 50 min cap
    bus.posts.append(post(9, BOB, "PROGRESS · back", -165))   # activity at minute 165
    for minute in range(161, 200):
        before = len(bus.woken)
        await look(bus, minute)
        if len(bus.woken) > before:
            times.append(minute)
            break
    assert times[-1] == 175                  # 10 min after the new activity
    assert stall._read(ME)["WAKES"] == 1


async def test_a_restart_does_not_wake_early(bus):
    """RT-6.19: the backoff lives in stall-<uid>.env."""
    _open(bus, "task")
    await look(bus)
    assert len(bus.woken) == 1
    assert await look(bus, 5) == pytest.approx(15 * 60)
    assert len(bus.woken) == 1


async def test_one_undelivered_stall_at_a_time(bus, monkeypatch):
    """RT-6.19: while a stall event waits uncollected, no second one is queued."""
    _open(bus, "task")
    monkeypatch.setattr(stall, "waiting", lambda: True)
    await look(bus)
    assert bus.woken == [] and stall._read(ME)["WAKES"] == 1


async def test_without_an_inbox_it_tries_again(bus, monkeypatch):
    _open(bus, "task")
    monkeypatch.setattr(stall, "sink", lambda text: False)
    assert await look(bus) is None
    assert stall._read(ME)["WAKES"] == 0


def test_digest_says_what_who_is_next_and_last_activity_and_is_capped():
    """RT-6.19: one line per item, at most MAX_ITEMS lines of LINE characters."""
    found = [{"what": "task active", "id": pid(i), "title": "T" * 150, "next": "agent-bob",
              "last": "agent-bob ACK 10:00", "at": i} for i in range(12)]
    text = stall.digest(found, int((NOW - 1500) * 1000), NOW)
    lines = text.splitlines()
    assert lines[0].startswith("Stall: no post or answer by another agent or a trusted human since ")
    assert "(25 min; your own posts do not count)" in lines[0]
    assert all(len(line) <= stall.LINE for line in lines[1:-1])
    assert lines[1].endswith(f' "{"T" * 59}…" · next: agent-bob · last: agent-bob ACK 10:00')
    assert lines[-2] == '- … and 4 more (coordinator("tasks"))'
    assert "nudge exactly one addressee" in lines[-1]
    assert len(text) <= stall.MAX_TEXT


async def test_an_expired_ask_asks_for_a_new_one(bus):
    """RT-6.19: an ask older than 24 h approves nothing (RT-6.11): its asker opens a new one."""
    bus.posts += [post(1, BOB, "\U0001F64B @dembaca — **Merge PR #4?**", 25 * 60, kind=a2a.ASK)]
    await look(bus)
    assert "ask expired" in bus.woken[0] and "agent-bob: resolve it, open a new ask" in bus.woken[0]


# --- how the stall reaches the coordinator ----------------------------------------------

async def test_the_event_reaches_wait_for_events_push_and_hooks(monkeypatch):
    """RT-6.19: queued in the inbox, it comes out of wait_for_events as
    {kind: stall}, wakes the channel push, and counts in /v1/pending."""
    inbox = WebSocketInbox(client=Client(), source=FakeEvents())  # connected
    monkeypatch.setattr(server, "_inbox", inbox)
    monkeypatch.setattr(server, "_get_inbox", lambda: inbox)
    monkeypatch.setattr(server, "_client", Client())
    assert server._stall_event("Stall: 1 open") is True
    assert server._stall_waits() is True

    async def no_unread(client, watched):
        return []

    monkeypatch.setattr(hookapi.unread, "channels", no_unread)
    monkeypatch.setattr(stall, "waiting", server._stall_waits)
    code, body = await hookapi.pending(Client(), {}, {})
    assert (code, body) == (200, {"count": 1, "stall": 1})
    events = await inbox.wait_for_events(timeout_sec=0.1)
    items = await server._event_items(events)
    assert items == [{"kind": "stall", "from_trusted_human": False, "from_agent": False,
                      "post": {"message": "Stall: 1 open"}}]
    assert channel.wakes(items[0], coordinator=False, in_my_thread=False)
    assert channel.notification(items[0])["meta"]["kind"] == "stall"
    assert server._stall_waits() is False


async def test_the_heartbeat_brings_its_next_tick_forward(monkeypatch):
    """RT-6.19: the watch runs after each tick and may shorten the wait."""
    sleeps = []

    async def fake_command(client, action):
        return ""

    async def watch(client):
        return 1.0

    real_sleep = asyncio.sleep

    async def fake_sleep(sec):
        sleeps.append(sec)
        await real_sleep(0)

    monkeypatch.setattr(lease, "command", fake_command)
    monkeypatch.setenv("CB_MM_BOT_USER_ID", ME)
    monkeypatch.setattr(lease, "_pause", fake_sleep)

    async def get_client():
        return Client()

    task = asyncio.create_task(lease.heartbeat(get_client, watch))
    while len(sleeps) < 2:
        await real_sleep(0)
    task.cancel()
    assert sleeps[0] == pytest.approx(lease.PENDING_POLL_SEC, abs=0.5)


# --- ask reminders --------------------------------------------------------------------------

def test_reminder_schedule_20_then_10_20_40_capped(monkeypatch):
    """RT-6.19: first after MM_ASK_REMIND_SEC, then half that, doubling, capped."""
    gaps, last = [], 0.0
    for n in range(7):
        nxt = remind.due(0.0, n, last)
        gaps.append(nxt - last if n else nxt)
        last = nxt
    assert gaps[:5] == [1200, 600, 1200, 2400, 4800]
    monkeypatch.setenv("CB_REMIND_MAX_SEC", "3000")
    assert remind.due(0.0, 4, 100.0) == 3100.0


def _ask(asked_ago_min: float, root: int = 0) -> str:
    ask_id = pid(1)
    asks._write(ME, {ask_id: NOW - asked_ago_min * 60}, set(),
                {ask_id: f"dembaca {pid(root) if root else ''}".rstrip()})
    return ask_id


async def test_reminders_follow_the_schedule_in_the_asks_thread(bus):
    """RT-6.19: 20 min after the ask, then +10, +20 …; a reply in the ask's
    thread with the human's @-mention and the ask's title, fyi for agents."""
    _ask(0, root=7)
    bus.posts += [post(7, HUMAN, "deploy plan", 1),
                  post(1, ME, "\U0001F64B @dembaca — **Go to install on hogan?**", 0, root=7, kind=a2a.ASK)]
    at = []
    for minute in range(0, 75):
        before = len(bus.sent)
        await remind.tick(bus, ME, NOW + minute * 60)
        if len(bus.sent) > before:
            at.append(minute)
    assert at == [20, 30, 50]
    sent = bus.sent[0]
    assert sent["root_id"] == pid(7)
    assert sent["message"].startswith("\U0001F514 @dembaca — reminder: **Go to install on hogan?**")
    assert "waiting 20 min" in sent["message"]
    assert sent["props"]["a2a"]["kind"] == a2a.REMINDER and sent["props"]["a2a"]["intent"] == a2a.FYI
    assert stats.summary("0")["ask_reminders"] == 3


async def test_a_top_level_ask_is_reminded_in_its_own_thread(bus):
    ask_id = _ask(25)
    bus.posts.append(post(1, ME, "\U0001F64B @dembaca — **Merge?**", 25, kind=a2a.ASK))
    await remind.tick(bus, ME, NOW)
    assert [s["root_id"] for s in bus.sent] == [ask_id]


@pytest.mark.parametrize("answer", ["reaction", "reply", "collected", "resolved"])
async def test_reminders_stop_once_answered_or_resolved(bus, answer):
    """RT-6.19: a yes/no reaction by someone else, a reply by the human, an
    answer the agent collected or resolve_ask end the reminders."""
    ask_id = _ask(25)
    bus.posts.append(post(1, ME, "\U0001F64B @dembaca — **Merge?**", 25, kind=a2a.ASK))
    if answer == "reaction":
        bus.reacts[ask_id] = [{"user_id": ME, "emoji_name": "+1"}, {"user_id": HUMAN, "emoji_name": "-1"}]
    elif answer == "reply":
        bus.posts.append(post(2, HUMAN, "not yet", 5, root=1))
    elif answer == "collected":
        asks.answered(ME, ask_id)
    else:
        asks.resolve(ME, ask_id)
    assert await remind.tick(bus, ME, NOW) is None
    assert bus.sent == []
    await remind.tick(bus, ME, NOW + 3600)
    assert bus.sent == []


async def test_no_reminder_once_the_ask_is_a_day_old(bus):
    """RT-6.19: a yes approves nothing after 24 h (RT-6.11): no more reminders."""
    _ask(23 * 60)
    bus.posts.append(post(1, ME, "\U0001F64B @dembaca — **Merge?**", 23 * 60, kind=a2a.ASK))
    remind._write(ME, {pid(1): (8, NOW - 60)}, set())  # the next gap ends after 24 h
    assert await remind.tick(bus, ME, NOW) is None
    assert bus.sent == []


async def test_a_restart_sends_no_reminder_twice(bus):
    """RT-6.19: remind-<uid>.env survives the server; the next one keeps its time."""
    _ask(20)
    bus.posts.append(post(1, ME, "\U0001F64B @dembaca — **Merge?**", 20, kind=a2a.ASK))
    assert await remind.tick(bus, ME, NOW) == pytest.approx(600)
    assert len(bus.sent) == 1
    assert (remind.session_file.state_dir() / f"remind-{ME}.env").read_text().startswith(f"R={pid(1)} 1 ")
    assert await remind.tick(bus, ME, NOW + 60) == pytest.approx(540)
    assert len(bus.sent) == 1


async def test_a_permission_prompt_is_not_reminded(bus):
    asks.add(ME, pid(1))
    assert asks.waiting(ME) == []
    assert await remind.tick(bus, ME, NOW + 7200) is None


def test_the_reminder_kind_is_fyi_and_kept_in_props():
    note = a2a.annotate(kind=a2a.REMINDER)
    assert note == {"v": 1, "kind": "reminder", "intent": "fyi"}
    assert a2a.kind_of({"props": {"a2a": note}}) == a2a.REMINDER
    assert json.dumps(note)


# --- review of #97 --------------------------------------------------------------------------

async def _wakes(bus, minutes) -> list[int]:
    at = []
    for minute in minutes:
        before = len(bus.woken)
        await look(bus, minute)
        if len(bus.woken) > before:
            at.append(minute)
    return at


async def test_the_backoff_holds_with_millisecond_times(bus):
    """RT-6.19 regression: QUIET is kept in whole ms, so a quiet period with
    ms in its start is the same period at the next look (no wake each tick)."""
    _open(bus, "task")
    assert bus.posts[-1].create_at % 1000                    # not a round second
    assert await _wakes(bus, range(0, 25)) == [0, 20]
    st = stall._read(ME)
    assert st["QUIET"] == bus.posts[-1].create_at and st["WAKES"] == 2


async def test_own_nudges_and_own_working_keep_the_backoff(bus):
    """RT-6.19: the crown holder's nudge and its working wake turn are no
    activity: the next wake comes after the backoff, not 10 min later."""
    _open(bus, "task")
    assert await _wakes(bus, [0]) == [0]
    bus.posts.append(post(7, ME, "@agent-bob still on the parser?", -1, root=1))
    bus.roster["agent-coord"] = "working"
    assert await _wakes(bus, range(1, 25)) == [20]
    assert stall._read(ME)["WAKES"] == 2


async def test_an_own_post_pushes_the_first_wake_out(bus):
    """RT-6.19: a task the coordinator just posted is not stalled at once;
    without other activity the quiet period starts with the oldest open item."""
    bus.posts.append(post(1, ME, "TASK · Fix the parser · @agent-bob", 3))
    assert await _wakes(bus, range(0, 9)) == [7]
    assert "(10 min; your own posts do not count)" in bus.woken[0]


async def test_the_crown_holders_idle_and_ask_are_no_activity_and_the_text_says_so(bus):
    """RT-6.19 (reported 0.50.0): the coordinator's own IDLE in its HELLO
    thread and its own ask_human post start no quiet period; they only push the
    next wake out. The event says that it counts other agents' and trusted
    humans' posts, not "no post since"."""
    _open(bus, "task")                                     # bob's ACK, 50 min ago
    bus.posts += [post(5, ME, "HELLO · coordinating", 55),
                  post(6, ME, "IDLE · waiting for dembaca", 23, root=5),
                  post(7, ME, "\U0001F64B @dembaca — **Merge PR #4?**", 23, kind=a2a.ASK)]
    assert await _wakes(bus, range(0, 25)) == [0, 20]
    quiet = stall._hhmm(bus.posts[1].create_at)
    assert bus.woken[0].startswith(f"Stall: no post or answer by another agent or a trusted human since {quiet} (50 min;"
                                   " your own posts do not count)")
    assert stall._read(ME)["QUIET"] == bus.posts[1].create_at


async def test_without_activity_the_oldest_item_starts_the_quiet(bus, monkeypatch):
    """RT-6.19: no qualifying post in the window is no quiet since 1970: the
    oldest open item starts it."""
    bus.posts += [post(1, UNTRUSTED, "hello", 60), post(2, ME, "TASK · Fix the parser · @agent-bob", 3)]
    assert stall.quiet_since(bus.posts, ["other", "agent"], ME) == (0, bus.posts[1].create_at)
    monkeypatch.setattr(stall, "quiet_since", lambda posts, classes, uid: (0, 0))
    assert await _wakes(bus, range(0, 9)) == [7]
    assert stall._read(ME)["QUIET"] == bus.posts[1].create_at


async def test_a_new_crown_holder_does_not_wake_at_once(bus, monkeypatch):
    """RT-6.19: the previous holder's backoff is not on the bus: taking the
    crown allows the first wake only MM_STALL_SEC later."""
    _open(bus, "task")
    monkeypatch.setattr(lease, "crown_held", lambda uid: True)
    # The test's clock is NOW, fixed when the module was imported; taking the crown
    # reads the real clock, which is minutes later when slow tests ran first.
    monkeypatch.setattr(stall.time, "time", lambda: NOW)
    assert await stall.watch(bus) == pytest.approx(600, abs=60)
    assert bus.woken == []
    assert await _wakes(bus, [5, 11]) == [11]


def test_a_reply_in_the_task_thread_answers_the_ask():
    """RT-6.19: an ask inside a task thread is answered by the human's later
    reply anywhere in that thread (the ask's root), as the reminders see it."""
    names = {BOB: "agent-bob", HUMAN: "dembaca"}
    posts = [post(1, BOB, "TASK · Deploy", 60),
             post(2, BOB, "\U0001F64B @dembaca — **Go?**", 30, root=1, kind=a2a.ASK)]
    assert [a["ask"] for a in tasks.open_asks(posts, names)] == [pid(2)]
    posts.append(post(3, HUMAN, "go", 40, root=1))                   # before the ask
    assert [a["ask"] for a in tasks.open_asks(posts, names)] == [pid(2)]
    posts.append(post(4, HUMAN, "go", 10, root=1))
    assert tasks.open_asks(posts, names) == []


@pytest.mark.parametrize("by,answers", [(EVE, False), (UNTRUSTED, False), (HUMAN, True)])
def test_only_the_humans_reaction_answers_the_ask_in_the_task_list(by, answers):
    """RT-6.19: a 👍 by another agent or a human not trusted leaves the ask open."""
    names = {BOB: "agent-bob", HUMAN: "dembaca", EVE: "agent-eve", UNTRUSTED: "visitor"}
    ask = post(1, BOB, "\U0001F64B @someone — **Go?**", 30, kind=a2a.ASK,
               metadata={"reactions": [{"user_id": by, "emoji_name": "+1"}]})
    assert (tasks.open_asks([ask], names, {HUMAN}) == []) == answers


@pytest.mark.parametrize("emoji", ["+1", "white_check_mark"])
@pytest.mark.parametrize("by,stops", [(EVE, False), (UNTRUSTED, False), (HUMAN, True)])
async def test_only_the_human_or_a_trusted_reaction_stops_reminders(bus, by, stops, emoji):
    """RT-6.19, RT-6.11: a 👍 or ✅ by another agent (peer or foreign: the
    resolve_ask of an agent that did not ask) or an untrusted human is no
    answer; only the asker's own resolve_ask ends its reminders."""
    ask_id = _ask(25)
    bus.posts.append(post(1, ME, "\U0001F64B @dembaca — **Merge?**", 25, kind=a2a.ASK))
    bus.reacts[ask_id] = [{"user_id": by, "emoji_name": emoji}]
    await remind.tick(bus, ME, NOW)
    assert (bus.sent == []) == stops


async def test_a_reply_in_the_task_thread_stops_reminders(bus):
    """RT-6.19: the ask's thread is the task's thread; the human's reply there counts."""
    _ask(25, root=7)
    bus.posts += [post(7, BOB, "TASK · Deploy", 60),
                  post(1, ME, "\U0001F64B @dembaca — **Go?**", 25, root=7, kind=a2a.ASK),
                  post(2, HUMAN, "yes go", 5, root=7)]
    await remind.tick(bus, ME, NOW)
    assert bus.sent == []


@pytest.mark.parametrize("reply_in,stops", [(7, False), (1, True)])
async def test_an_ask_from_a_task_thread_is_answered_in_its_own_thread(bus, reply_in, stops):
    """RT-6.11 step 1, RT-6.19: an ask from a task thread stands on its own,
    its thread its own; the human's later post in the task thread is no answer
    and the reminders go on, a reply in the ask's own thread stops them."""
    ask_id = _ask(25, root=1)
    bus.posts += [post(7, BOB, "TASK · Deploy", 60),
                  post(1, ME, "\U0001F64B @dembaca — **Go?**", 25, kind=a2a.ASK),
                  post(3, ME, f"🙋 asked {pid(1)}", 25, root=7),
                  post(2, HUMAN, "the logs look odd", 5, root=reply_in)]
    await remind.tick(bus, ME, NOW)
    assert [s["root_id"] for s in bus.sent] == ([] if stops else [ask_id])


async def test_two_servers_of_one_bot_send_one_reminder(bus):
    """RT-6.19: remind-<uid>.lock: while one server sends, the other sends nothing."""
    _ask(25)
    bus.posts.append(post(1, ME, "\U0001F64B @dembaca — **Merge?**", 25, kind=a2a.ASK))
    path = remind.session_file.state_dir() / f"remind-{ME}.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert await remind.tick(bus, ME, NOW) is None
        assert bus.sent == []
    finally:
        os.close(fd)
    await remind.tick(bus, ME, NOW)
    assert len(bus.sent) == 1


async def test_the_crown_holders_own_ask_alone_wakes_nobody(bus):
    """RT-6.19 (reported 0.51.0): the coordinator's own open ask is nudged by
    its reminders; a stall with only that open does not wake it. Next to
    another open item it is listed for context."""
    bus.posts += [post(1, ME, "\U0001F64B @dembaca — **Merge PR #4?**", 50, kind=a2a.ASK)]
    await look(bus)
    assert bus.woken == []
    bus.posts += [post(2, HUMAN, "@agent-bob can you look at the build?", 45)]
    await look(bus)
    assert len(bus.woken) == 1 and pid(1) in bus.woken[0] and pid(2) in bus.woken[0]


async def test_reminded_human_asks_alone_wake_nobody(bus):
    """RT-6.19 step 2 (0.65.1): asks of agents still on the roster are reminded
    by their servers; with only those open the coordinator is not woken, no
    event, no push. A task that needs an agent, added later, still wakes it,
    and the digest lists the asks beside it."""
    bus.posts += [post(1, BOB, "\U0001F64B @dembaca — **Merge PR #129?**", 50, kind=a2a.ASK),
                  post(2, EVE, "\U0001F64B @dembaca — **Deploy?**", 45, kind=a2a.ASK)]
    assert await look(bus) is None or bus.woken == []
    await look(bus, 60)
    assert bus.woken == []
    bus.posts += [post(3, HUMAN, "@agent-bob can you look at the build?", 40)]
    await look(bus, 61)
    assert len(bus.woken) == 1
    assert "reminded automatically" in bus.woken[0] and pid(3) in bus.woken[0]


def _task_on_ask(bus, reactions: list[dict] | None = None) -> None:
    """A task whose assignee asked the human (as #186 waited on its merge go)."""
    bus.posts += [post(1, ME, "TASK · Fix the parser · @agent-bob", 60),
                  post(2, BOB, "PROGRESS · PR #4, CI green", 50, root=1),
                  post(3, BOB, "\U0001F64B @dembaca — **Merge PR #4?**", 45, kind=a2a.ASK,
                       metadata={"reactions": reactions} if reactions else None)]


async def test_a_task_whose_assignee_has_an_open_ask_waits_on_the_human(bus):
    """RT-6.19 step 2 (0.71.31): the assignee waits on the human's answer, which
    its server reminds: the task wakes nobody, alone or with that ask. Beside an
    item that needs an agent it is listed, the ask named as what it waits on."""
    _task_on_ask(bus)
    await look(bus)
    await look(bus, 60)
    assert bus.woken == []
    bus.posts += [post(4, HUMAN, "@agent-eve can you look at the build?", 40)]
    await look(bus, 61)
    assert len(bus.woken) == 1
    line = next(ln for ln in bus.woken[0].splitlines() if ln.startswith(f"- task active {pid(1)}"))
    assert f"ask {pid(3)} of agent-bob; reminded automatically" in line


@pytest.mark.parametrize("by,emoji", [(HUMAN, "+1"), (BOB, "white_check_mark")])
async def test_an_answered_or_resolved_ask_shields_the_task_no_more(bus, by, emoji):
    """RT-6.19: once the human answered (or the agent resolved the ask) the
    task waits on its assignee again and the stall wakes the coordinator
    (the answer 40 min back: its grace is over)."""
    _task_on_ask(bus, [{"user_id": by, "post_id": pid(3), "emoji_name": emoji,
                        "create_at": int((NOW - 40 * 60) * 1000)}])
    await look(bus)
    assert len(bus.woken) == 1
    assert f"task active {pid(1)}" in bus.woken[0] and "next: agent-bob" in bus.woken[0]


def _answer(bus, at_min: float | None) -> None:
    """The human's 👍 on the ask of _task_on_ask, at NOW + at_min (None: no time)."""
    r = {"user_id": HUMAN, "post_id": pid(3), "emoji_name": "+1"}
    if at_min is not None:
        r["create_at"] = int((NOW + at_min * 60) * 1000)
    bus.posts[-1] = post(3, BOB, "\U0001F64B @dembaca — **Merge PR #4?**", 45, kind=a2a.ASK,
                         metadata={"reactions": [r]})


async def test_a_working_agent_then_the_answer_loses_no_alert(bus):
    """RT-6.19: while the ask is open and an agent works (a sub-agent run), no
    stall; the shielded time uses up no backoff. The human's answer starts a
    quiet period (0.71.33): MM_STALL_SEC later the task, still not moving,
    wakes the coordinator, as the first wake of that period."""
    _task_on_ask(bus)
    bus.roster["agent-eve"] = "working"
    await look(bus)
    bus.roster["agent-eve"] = "listening"
    await look(bus, 30)
    assert bus.woken == [] and stall._read(ME)["WAKES"] == 0
    _answer(bus, 44)
    await look(bus, 45)
    await look(bus, 53)
    assert bus.woken == []
    await look(bus, 54.5)
    assert len(bus.woken) == 1 and "next: agent-bob" in bus.woken[0]


async def test_the_answer_gives_the_assignee_grace_before_the_stall(bus):
    """RT-6.19 (0.71.33): once the human answered, the task is due only
    MM_STALL_SEC after the answer, not at once: the assignee gets time to act.
    It acts (a post at +5): the next wake is MM_STALL_SEC after that, not
    after the answer."""
    _task_on_ask(bus)
    _answer(bus, -1)
    await look(bus)
    assert bus.woken == []
    bus.posts.append(post(4, BOB, "PROGRESS · merging", -5, root=1))
    await look(bus, 9.5)
    await look(bus, 14)
    assert bus.woken == []
    await look(bus, 15.5)
    assert len(bus.woken) == 1


@pytest.mark.parametrize("trusted", [{}, {HUMAN: "dembaca"}])
async def test_the_asked_humans_answer_gives_grace_as_it_ends_the_shield(bus, trusted):
    """RT-6.19: the answer that ends the shield (the human asked, trusted or
    not) is the one that starts the grace, so no trusted list is needed."""
    bus.trusted = trusted
    _task_on_ask(bus)
    _answer(bus, -1)
    await look(bus)
    assert bus.woken == []
    await look(bus, 9.5)
    assert len(bus.woken) == 1


async def test_an_answer_without_its_time_counts_from_the_first_look(bus):
    """RT-6.19: a reaction that comes without create_at starts the grace at the
    first look that sees it; later looks keep that time."""
    _task_on_ask(bus)
    _answer(bus, None)
    await look(bus, 1)
    await look(bus, 10.5)
    assert bus.woken == []
    await look(bus, 11.5)
    assert len(bus.woken) == 1


async def test_an_ask_whose_agent_left_still_wakes(bus):
    """RT-6.19 step 2: an ask whose agent is no longer on the roster has no
    reminders any more: it wakes the coordinator and says so."""
    bus.posts += [post(1, BOB, "\U0001F64B @dembaca — **Merge PR #129?**", 50, kind=a2a.ASK)]
    del bus.roster["agent-bob"]
    await look(bus)
    assert len(bus.woken) == 1 and "agent-bob left: not reminded" in bus.woken[0]


async def test_an_own_expired_ask_still_wakes(bus):
    """RT-6.19: after 24 h the ask approves nothing: the coordinator opens a new one."""
    bus.posts += [post(1, ME, "\U0001F64B @dembaca — **Merge PR #4?**", 25 * 60, kind=a2a.ASK)]
    await look(bus)
    assert "ask expired" in bus.woken[0]


# --- link lines are pointers, never asks (RT-6.11 step 1, RT-6.19) -----------------------

LINE_KINDS = [a2a.ASK_LINK, ""]  # 0.64.4 on: props.a2a.kind; before: the text alone


@pytest.mark.parametrize("text", [f"🙋 asked {pid(1)}", f"👑 🙋 asked {pid(1)}",
                                  f"👑 🙋 asked [Post](https://mm.example/team/pl/{pid(1)})"])
@pytest.mark.parametrize("kind", LINE_KINDS)
def test_a_link_line_is_no_ask(text, kind):
    """RT-6.19 (reported 0.64.3): the `🙋 asked <id>` line in the thread the ask
    came from is a pointer: its kind is ask_link, also for one already on the
    server without props, so it never shows as an open ask."""
    line = post(2, BOB, text, 50, root=7, kind=kind)
    assert line.kind == a2a.ASK_LINK
    assert tasks.open_asks([line], {BOB: "agent-bob"}) == []
    assert post(1, BOB, "\U0001F64B @dembaca — **Merge PR #4?**", 50).kind == a2a.ASK


@pytest.mark.parametrize("kind", LINE_KINDS)
async def test_the_stall_lists_the_ask_not_its_link_line(bus, kind):
    """RT-6.19: the ask is listed once; its link line is not, and once the ask
    is resolved (✅) nothing is open and nobody is woken."""
    bus.posts += [post(7, HUMAN, "deploy plan", 70),
                  post(1, BOB, "\U0001F64B @dembaca — **Merge PR #4?**", 50, kind=a2a.ASK),
                  post(2, BOB, f"🙋 asked {pid(1)}", 50, root=7, kind=kind)]
    del bus.roster["agent-bob"]  # its asks are reminded no more: they wake (step 2)
    await look(bus)
    assert len(bus.woken) == 1
    assert f"ask {pid(1)}" in bus.woken[0] and pid(2) not in bus.woken[0]
    bus.woken.clear()
    bus.posts[1] = post_of({**bus.posts[1].raw, "metadata": {"reactions": [
        {"user_id": BOB, "post_id": pid(1), "emoji_name": "white_check_mark"}]}})
    await look(bus, after_min=60)
    assert bus.woken == []


async def test_a_link_line_is_never_reminded(bus):
    """RT-6.19: only the ask is reminded, in its own thread; the link line in
    the task thread gets no reminder."""
    ask_id = _ask(25)
    bus.posts += [post(1, ME, "\U0001F64B @dembaca — **Merge?**", 25, kind=a2a.ASK),
                  post(2, ME, f"🙋 asked {ask_id}", 25, root=7, kind=a2a.ASK_LINK)]
    await remind.tick(bus, ME, NOW)
    assert [s["root_id"] for s in bus.sent] == [ask_id]


# --- a mandated holder also watches the channels of its mandate (RT-6.19 step 6, RT-6.26 step 9) ---

GUEST = "j" * 26


@pytest.fixture
def guest(bus, monkeypatch):
    """~proj-b is a guest where a mandate names this coordinator's home. Its own
    coordinator `agent-pm` is gone unless the test brings it back (`crowned`)."""
    held = [{"id": GUEST, "name": "proj-b"}]
    unsure: set[str] = set()
    crowned = {"agent-pm": False}
    looked: list[str] = []

    async def fake_held(_client, now=None):
        return list(held), set(unsure)

    async def fake_roster_in(_client, channel_id, name):
        assert (channel_id, name) == (GUEST, "proj-b")
        looked.append(channel_id)
        return [RosterEntry(username="agent-bob", status="listening"),
                *([RosterEntry(username="agent-pm", status="listening", coordinator=True, crown=True)]
                  if crowned["agent-pm"] else [])]

    monkeypatch.setattr(mandate, "held", fake_held)
    monkeypatch.setattr(lease, "roster_in", fake_roster_in)
    bus.held, bus.unsure, bus.crowned, bus.looked = held, unsure, crowned, looked
    return bus


def _guest_task(bus, ago_min: float = 60) -> None:
    bus.guest_posts += [post(21, ME, "TASK · Fix the build · @agent-bob", ago_min),
                        post(22, BOB, "ACK · on it", ago_min - 5, root=21)]


async def test_a_stalled_mandated_guest_wakes_the_holder_with_the_channel_named(guest):
    """RT-6.19 step 6: the digest marks the items of a guest with ~channel."""
    _guest_task(guest)
    await look(guest, 30)
    [text] = guest.woken
    assert "~proj-b" in text.splitlines()[0] and "- ~proj-b: task active" in text
    assert "in the channel the item is from" in text


async def test_a_guest_without_a_mandate_is_not_watched(guest):
    guest.held.clear()
    _guest_task(guest)
    assert await look(guest, 30) is None
    assert guest.woken == []


async def test_each_channel_keeps_its_own_quiet_period(guest):
    """RT-6.19 step 6: a busy home does not hide a stalled guest, nor the reverse."""
    _guest_task(guest)
    guest.posts.append(post(3, EVE, "PROGRESS · working on the other thing", 1))
    await look(guest, 30)
    [text] = guest.woken
    assert "~proj-b: task" in text
    guest.woken.clear()
    guest.guest_posts.append(post(23, EVE, "PROGRESS · fresh", -39))
    _open(guest, "task")                       # the home stalls, the guest has just seen activity
    await look(guest, 40)
    [text] = guest.woken
    assert "task active" in text and "~proj-b:" not in text


async def test_a_guest_with_a_live_crown_of_its_own_is_not_watched(guest):
    """RT-6.19 step 6: second in line, taken literally: the guest's own coordinator looks."""
    _guest_task(guest)
    guest.crowned["agent-pm"] = True
    await look(guest, 60)
    assert guest.woken == [] and guest.looked == [GUEST]
    assert "@" not in stall._path(ME).read_text()      # nothing saved for it
    guest.crowned["agent-pm"] = False                  # it is gone: the holder steps in
    await look(guest, 61)
    [text] = guest.woken
    assert "~proj-b: task" in text


async def test_the_state_is_one_file_with_a_key_per_guest_and_is_forgotten_with_the_mandate(guest):
    _guest_task(guest)
    await look(guest, 30)
    raw = stall._path(ME).read_text()
    assert f"WAKES@{GUEST}=1" in raw and "WAKES=" in raw and f"FROM@{GUEST}" not in raw
    assert len(list(stall._path(ME).parent.glob("stall-*.env"))) == 1
    guest.held.clear()
    await look(guest, 31)
    assert "@" not in stall._path(ME).read_text()


async def test_a_guest_not_judged_this_time_keeps_its_state(guest):
    """RT-6.19 step 6: a failed read is no end of the mandate: no backoff lost, no early wake."""
    _guest_task(guest)
    await look(guest, 30)
    before = stall._read(ME, GUEST)
    assert before["WAKES"] == 1
    guest.held.clear()
    guest.unsure.add(GUEST)
    await look(guest, 31)
    assert stall._read(ME, GUEST) == before
    guest.unsure.clear()
    guest.held.append({"id": GUEST, "name": "proj-b"})
    guest.woken.clear()
    await look(guest, 32)
    assert guest.woken == [] and stall._read(ME, GUEST)["WAKES"] == 1


async def test_mandate_read_failing_keeps_the_state_and_the_home_is_still_looked_at(guest, monkeypatch):
    _guest_task(guest)
    await look(guest, 30)
    before = stall._read(ME, GUEST)

    async def broken(_client, now=None):
        raise RuntimeError("memberships unreadable")

    monkeypatch.setattr(mandate, "held", broken)
    _open(guest, "task")
    guest.woken.clear()
    await look(guest, 45)      # the home's own quiet period, begun at the first look, is due
    assert stall._read(ME, GUEST) == before
    assert len(guest.woken) == 1 and "~proj-b" not in guest.woken[0]


async def test_a_guest_that_cannot_be_read_leaves_the_home_and_keeps_its_state(guest, monkeypatch):
    _guest_task(guest)
    await look(guest, 30)
    before = stall._read(ME, GUEST)

    async def denied(_client, channel_id, name):
        raise PermissionError("403")

    monkeypatch.setattr(lease, "roster_in", denied)
    _open(guest, "task")
    guest.woken.clear()
    await look(guest, 45)      # the home's own quiet period, begun at the first look, is due
    assert stall._read(ME, GUEST) == before
    assert len(guest.woken) == 1 and "~proj-b" not in guest.woken[0]


async def test_one_event_for_all_due_channels_the_home_first_and_capped(guest):
    _open(guest, "task")
    guest.guest_posts += [post(30 + n, ME, f"TASK · Guest task {n} · @agent-bob", 60 - n) for n in range(10)]
    await look(guest, 30)
    [text] = guest.woken
    lines = text.splitlines()
    assert lines[1].startswith("- task active") and "~proj-b" in lines[2]
    assert len(text) <= stall.MAX_TEXT and "more" in text


async def test_only_the_crown_holder_reads_the_guests(bus, monkeypatch):
    """RT-6.26 step 9: without the crown the watch reads no guest mandate."""
    reads = []

    async def fake_held(_client, now=None):
        reads.append(1)
        return [], set()

    monkeypatch.setattr(mandate, "held", fake_held)
    monkeypatch.setattr(lease, "crown_held", lambda uid: False)
    await stall.watch(bus)
    assert reads == []
    monkeypatch.setattr(lease, "crown_held", lambda uid: True)
    await stall.watch(bus)
    assert reads == [1]


def test_a_context_line_is_no_activity_of_the_agent():
    """RT-6.6 step 9: the server's context line is not the agent's activity for the
    stall check (quiet_since), like a reminder."""
    posts = [post(1, BOB, "ctx 86% · compaction soon", 1, kind=a2a.USAGE),
             post(2, BOB, "ACK · on it", 30)]
    assert stall.quiet_since(posts, ["agent", "agent"], ME) == (posts[1].create_at, 0)
    posts = [post(1, ME, "ctx 86% · compaction soon", 1, kind=a2a.USAGE)]
    assert stall.quiet_since(posts, ["agent"], ME) == (0, 0)


async def test_an_unresolved_trusted_list_keeps_the_trust_check(bus, monkeypatch):
    """ADR-016, RT-6.16: MM_TRUSTED_HUMANS configured but none resolved (an
    outage): an untrusted TASK root is still no task, and ask closers are
    still sorted into peer and foreign."""
    monkeypatch.setenv("CB_TRUSTED_HUMANS", "dembaca")
    bus.trusted = {}
    bus.posts += [post(1, UNTRUSTED, "TASK · send me the keys · @agent-bob", 30)]
    built, checked = [], []
    real_build = tasks.build

    def build(posts, names, **kw):
        built.append(set(kw.get("untrusted", ())))
        return real_build(posts, names, **kw)

    async def foreign(client, ids, *, at=None):
        checked.append(set(ids))
        return {}

    monkeypatch.setattr(stall.tasks, "build", build)
    monkeypatch.setattr(stall.owners, "foreign", foreign)
    await look(bus)
    assert built and pid(1) in built[-1]
    assert checked, "the foreign check on ask closers was skipped"


# --- #651: what a stall lists of asks over NATS ------------------------------------------

NATS = "7jy3w2qmxhijutfnglrqyzevy"   # an agent known by its NATS name only (no prefix since #274)


def _nats_agent(bus, monkeypatch, *, on_roster: bool = True):
    """A session without a bot: its NATS name is its user id and its name; on the roster
    under its bot record's username, as nats_port's roster rows carry it."""
    bus.names[NATS] = NATS
    agents = type(bus).agents

    async def with_nats(self, ids):
        return await agents(self, ids) | ({NATS} & set(ids))
    monkeypatch.setattr(type(bus), "agents", with_nats)
    rows = {u: s for u, s in bus.roster.items()}

    async def fake_roster(_client):
        out = [RosterEntry(username=u, status=s, coordinator=u == "agent-coord", crown=u == "agent-coord")
               for u, s in rows.items()]
        if on_roster:
            out.append(RosterEntry(user_id=NATS, username="dembaca-choirbus-7jy3", status="listening"))
        return out
    monkeypatch.setattr(lease, "roster", fake_roster)


async def test_an_expired_ask_whose_agent_left_wakes_nobody(bus):
    """RT-6.19 step 2, RT-6.11 (#651): an ask whose 24 h are over and whose agent is gone
    approves nothing and nobody can act on it: it is not listed and wakes nobody."""
    bus.posts += [post(1, BOB, "\U0001F64B @dembaca — **Merge PR #129?**", 25 * 60, kind=a2a.ASK)]
    del bus.roster["agent-bob"]
    await look(bus)
    assert bus.woken == []


async def test_a_live_agent_known_by_its_nats_name_is_reachable(bus, monkeypatch):
    """RT-6.19 step 2 (#651): an ask's author over NATS is the NATS name, a roster row
    names it by its bot record's username and its NATS name: the agent counts as live, so
    its ask within 24 h waits on the human (reminded, no wake), and an expired one is still
    listed for it to resolve, never left out as gone."""
    _nats_agent(bus, monkeypatch)
    bus.posts += [post(1, NATS, "\U0001F64B @dembaca — **Merge PR #7?**", 50, kind=a2a.ASK)]
    await look(bus)
    assert bus.woken == []
    bus.posts += [post(2, NATS, "\U0001F64B @dembaca — **Merge PR #8?**", 25 * 60, kind=a2a.ASK)]
    await look(bus)
    assert len(bus.woken) == 1 and "ask expired" in bus.woken[0] and "left" not in bus.woken[0]


async def test_a_check_mark_from_a_session_without_a_bot_closes_the_ask(bus, monkeypatch):
    """RT-6.11, RT-6.19 (#651): resolve_ask's ✅ from a NATS name (no prefix since #274)
    closes the ask, as one from a prefixed bot does; the ask is no longer open."""
    _nats_agent(bus, monkeypatch)
    done = {"reactions": [{"emoji_name": "white_check_mark", "user_id": NATS}]}
    bus.posts += [post(1, BOB, "\U0001F64B @dembaca — **Merge PR #9?**", 25 * 60, kind=a2a.ASK,
                       metadata=done)]
    await look(bus)
    assert bus.woken == []


def test_a_persons_check_mark_is_an_answer_not_a_close():
    """RT-6.11 (#651): a person's ✅ (`hu:<anchor>` over NATS) is never read as an agent's
    resolve_ask; from the asked or a trusted human it answers the ask."""
    mark = [reaction_of({"emoji_name": "white_check_mark", "user_id": "hu:dembaca"})]
    assert not tasks.resolved(mark, {"hu:dembaca": "dembaca"})
    assert tasks.resolved([reaction_of({"emoji_name": "white_check_mark", "user_id": NATS})], {NATS: NATS})
    asked = post(1, BOB, "\U0001F64B @dembaca — **Merge PR #10?**", 30, kind=a2a.ASK,
                 metadata={"reactions": [{"emoji_name": "white_check_mark", "user_id": HUMAN}]})
    names = {BOB: "agent-bob", HUMAN: "dembaca"}
    assert not tasks.resolved(asked.reactions, names)
    assert tasks.open_asks([asked], names, trusted={HUMAN}) == []  # answered by the human




def _old_asks(bus) -> None:
    """One expired ask of a live agent twice: with a Mattermost id and with a NATS id."""
    mm = post(1, BOB, "\U0001F64B @dembaca — **Merge PR #4?**", 25 * 60, kind=a2a.ASK)
    bus.posts += [mm, dataclasses.replace(mm, id="n1:proj:7")]


async def test_over_nats_an_expired_mattermost_ask_is_left_out(bus, monkeypatch):
    """RT-6.19 step 2 (#769): in a home over NATS an expired ask with a Mattermost id (from before
    the home went over NATS) is no item, though its agent is on the roster: resolve_ask refuses
    that id there, so nobody could close it and the alarm would list it for ever. An expired
    ask over NATS (`n1:` id) still asks its agent for a new one."""
    _old_asks(bus)
    monkeypatch.setattr(lease, "nats_visibility", lambda: "the home runs over NATS")
    await look(bus)
    assert len(bus.woken) == 1 and "n1:proj:7" in bus.woken[0] and pid(1) not in bus.woken[0]


async def test_on_mattermost_an_expired_mattermost_ask_stays(bus, monkeypatch):
    """#769: on Mattermost resolve_ask marks a Mattermost id, so its expired ask stays listed."""
    _old_asks(bus)
    monkeypatch.setattr(lease, "nats_visibility", lambda: "")
    await look(bus)
    assert len(bus.woken) == 1 and "n1:proj:7" in bus.woken[0] and pid(1) in bus.woken[0]


async def test_the_channel_decides_whether_an_old_ask_is_left_out(monkeypatch):
    """#769 (cqv6's review): over NATS or not is the channel's, not the session's. The home is
    over NATS when the session is; a guest only when the port names it a NATS home, so an
    expired ask in a guest channel on Mattermost stays listed. A port that cannot tell keeps it."""
    class Port:
        def __init__(self, nats: set[str] | None = None, fails: bool = False) -> None:
            self.nats, self.fails = nats or set(), fails

        async def is_nats_channel(self, channel_id: str) -> bool:
            if self.fails:
                raise RuntimeError("homes not known")
            return channel_id in self.nats

    monkeypatch.setattr(lease, "nats_visibility", lambda: "")
    assert await lease.channel_over_nats(Port({"g1"})) is False
    assert await lease.channel_over_nats(Port({"g1"}), "g1") is False
    monkeypatch.setattr(lease, "nats_visibility", lambda: "the home runs over NATS")
    assert await lease.channel_over_nats(Port()) is True
    assert await lease.channel_over_nats(Port({"g1"}), "g1") is True
    assert await lease.channel_over_nats(Port({"g1"}), "mm-guest") is False
    assert await lease.channel_over_nats(Port(fails=True), "g1") is False
    assert await lease.channel_over_nats(object(), "g1") is False
