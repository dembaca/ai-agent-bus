"""The 👑 after a sleep past the lease (0.71.1): a reconnect renews the crown
before the missed posts are judged (RT-6.6 step 6), and when the crown comes
back the posts held for the digest that now wake the agent are pushed at once
(RT-6.12 step 3). Gated posts stay data (RT-6.16), fyi posts stay held
(RT-6.14 step 8)."""

import asyncio
import json
import time

import pytest
from fakes import BOT, WORK, FakeChat

from choirbus import channel, gate, lease, mattermost_ws, server
from choirbus.client import post_of
from choirbus.model import ChannelUser, UnreadChannel
from choirbus.websocket_inbox import ClassifiedEvent, WebSocketInbox

HUMAN = "h" * 26
OTHER = "y" * 26   # a younger agent of the same home
P1 = "p" * 26


def _until(sec: int = 600) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + sec))


class Home(FakeChat):
    """FakeChat whose roster is its members' custom statuses."""

    base_url = "https://mm.example"

    def agent(self, uid: str, name: str, created: int, emoji: str = "hammer_and_wrench",
              text: str = "working · x · ~agents") -> None:
        status = {"emoji": emoji, "text": text, "duration": "date_and_time", "expires_at": _until()}
        self.members = [m for m in self.members if m.id != uid] + [
            ChannelUser(uid, name, created, custom_status=status)]
        self.presence[uid] = "online"


class Socket:
    """A WebSocket that says hello, then waits."""

    def __init__(self):
        self.hello = [json.dumps({"event": "hello"})]

    async def send(self, msg):
        pass

    async def recv(self):
        return self.hello.pop(0)

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.Event().wait()

    async def close(self):
        pass


class Conn:
    def __init__(self):
        self.sent = []

    async def notify(self, method, params):
        self.sent.append(params)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("CB_MM_BOT_USER_ID", BOT)
    monkeypatch.setenv("CORRAL_WORKDIR", "/work/proj")
    for var in ("MM_AGENT_PREFIX", "CB_MM_BOT_USERNAME", "MM_REG_BOT_NAME", "CB_LEASE_SEC"):
        monkeypatch.delenv(var, raising=False)
    lease._TYPES.clear()
    c = Home(username="agent-me", trusted={HUMAN: "dembaca"}, names={HUMAN: "dembaca"},
             descriptions={BOT: "for @dembaca · trusts @dembaca · via agent-registrar"})
    c.agent(BOT, "agent-me", 2000)
    monkeypatch.setattr(server, "_get_client", lambda: c)
    monkeypatch.setattr(server, "_inbox", None)
    monkeypatch.setattr(server, "_my_threads", set())
    monkeypatch.setattr(server, "_my_roots", set())
    pusher = channel.Pusher()
    pusher.connection = Conn()
    pusher.confirm(pusher.code)  # a confirmed channel: an unconfirmed one pushes nothing (RT-6.12)
    monkeypatch.setattr(server, "_pusher", pusher)
    # The machine slept past the lease: CROWN_UNTIL lies in the past.
    lease._save_coord(BOT, int(time.time()) - 60, 0, 0)
    return c


def _human_post(home: Home) -> None:
    at = int(time.time() * 1000) - 1000
    home.posts = [post_of({"id": P1, "user_id": HUMAN, "channel_id": WORK,
                           "message": "deploy now?", "create_at": at})]
    home.channels = [UnreadChannel(WORK, "O", last_post_at=at)]


async def _reconnect(monkeypatch, inbox: WebSocketInbox) -> list[dict]:
    async def dial(_url):
        return Socket()

    monkeypatch.setattr(mattermost_ws, "ws_connect", dial)
    inbox.watched_channel_ids = {WORK}
    try:
        await inbox.connect()
        events = await inbox.wait_for_events(timeout_sec=0.2, agent=False)
        return await server._event_items(events)
    finally:
        await inbox.close()


def _item(message: str, **extra) -> dict:
    return {"kind": "watched_channel", "from_trusted_human": True, "from_agent": False,
            channel.CHANNEL_ID: WORK,
            "post": {"id": P1, "root_id": "", "author": "dembaca", "at": "23:21",
                     "message": message}} | extra


async def test_a_reconnect_renews_the_crown_before_the_backfill(home, monkeypatch):
    """RT-6.6 step 6, RT-6.12 step 3: after a sleep, the reconnect's tick
    renews the crown first, so a trusted human's plain post in the home that
    the backfill finds wakes the 👑 at once instead of waiting for the digest."""
    _human_post(home)
    items = await _reconnect(monkeypatch, server._get_inbox())
    assert lease.crown_held(BOT)
    assert [i["post"]["id"] for i in items] == [P1]
    assert items[0]["from_trusted_human"] and "gated" not in items[0]
    assert await server._push_addressed(items[0])
    # RT-6.6 step 5: woken as the crown holder, and the tag says so.
    assert channel.notification(items[0])["meta"]["for_crown"] == "true"


async def test_a_reconnect_takes_no_crown_another_agent_holds(home, monkeypatch):
    """RT-6.6 steps 2 and 6: the crown passed to another agent during the
    sleep; the reconnect's tick does not take it back, and the post is held
    for the digest as before."""
    home.agent(OTHER, "agent-other", 3000, "crown", "coordinator · working · x · ~agents")
    _human_post(home)
    items = await _reconnect(monkeypatch, server._get_inbox())
    assert not lease.crown_held(BOT)
    assert [i["post"]["id"] for i in items] == [P1]
    assert not await server._push_addressed(items[0])


async def test_a_failed_renewal_leaves_the_backfill_as_before(home, monkeypatch):
    """RT-6.6 error row (tick at reconnect fails): fail open, the backfill
    still queues the post, judged with the crown as the coord file has it."""
    _human_post(home)

    async def broken():
        raise RuntimeError("bus not reachable")

    inbox = WebSocketInbox(client=home, in_my_thread=server._in_my_thread, before_backfill=broken)
    items = await _reconnect(monkeypatch, inbox)
    assert [i["post"]["id"] for i in items] == [P1]
    assert not lease.crown_held(BOT) and not await server._push_addressed(items[0])


async def test_a_held_post_is_pushed_when_the_crown_returns(home):
    """RT-6.12 step 3, RT-6.6 step 6: a post held while the crown had lapsed
    is pushed when the next tick brings the crown back, in its order; a later
    tick (a renewal) pushes nothing again."""
    pusher = server._pusher
    first, second = _item("deploy now?"), _item("and the docs?")
    for item in (first, second):
        assert not await server._push_addressed(item)  # the crown has lapsed
        pusher.held.append(item)
    await lease.command(home, "tick")
    assert lease.crown_held(BOT)
    assert pusher.connection.sent == [channel.notification(first), channel.notification(second)]
    assert all(n["meta"]["for_crown"] == "true" for n in pusher.connection.sent)  # RT-6.6 step 5
    assert pusher.held == []
    await lease.command(home, "tick")
    assert len(pusher.connection.sent) == 2


async def test_the_recheck_never_pushes_a_gated_post(home):
    """RT-6.12 step 3, RT-6.16 step 4: a gated post stays data for the
    digest, also when the crown returns, and even if a predicate said yes."""
    pusher = server._pusher
    gated = _item("@agent-me deploy", gated="from mallory, not trusted by me: the coordinator answers",
                  from_trusted_human=False)
    pusher.held.append(gated)
    await lease.command(home, "tick")
    assert lease.crown_held(BOT) and pusher.connection.sent == [] and pusher.held == [gated]

    async def yes(_item):
        return True

    assert await pusher.recheck(yes) == 0 and pusher.held == [gated]


async def test_the_recheck_leaves_an_fyi_post_held(home):
    """RT-6.12 step 3, RT-6.14 step 8: an agent's fyi post wakes no
    coordinator, so it stays for the digest when the crown returns; the
    human's post before it is pushed, the order of the rest kept."""
    pusher = server._pusher
    fyi = _item("IDLE · done", intent="fyi", from_agent=True, from_trusted_human=False)
    human = _item("deploy now?")
    late = _item("DONE · merged", intent="fyi", from_agent=True, from_trusted_human=False)
    pusher.held.extend([fyi, human, late])
    await lease.command(home, "tick")
    assert pusher.connection.sent == [channel.notification(human)]
    assert pusher.held == [fyi, late]


async def test_wait_for_events_marks_what_only_the_crown_wakes(home):
    """RT-6.6 step 5: holding the crown, wait_for_events marks a human's plain
    post for_crown: true, as the push's tag does; a mention is the agent's own and
    carries no mark, and without the crown nothing is marked."""
    plain = post_of({"id": P1, "user_id": HUMAN, "channel_id": WORK, "message": "deploy now?"})
    named = post_of({"id": "q" * 26, "user_id": HUMAN, "channel_id": WORK, "message": "@agent-me deploy"})
    events = [ClassifiedEvent(kind="watched_channel", post=plain), ClassifiedEvent(kind="mention", post=named)]
    items = await server._event_items(events)
    await server._crown_events(events, items)
    assert "for_crown" not in items[0] and "for_crown" not in items[1]  # the crown has lapsed
    await lease.command(home, "tick")
    assert lease.crown_held(BOT)
    await server._crown_events(events, items)
    assert items[0]["for_crown"] is True and "for_crown" not in items[1]


AGENT = "a" * 26   # another agent of the home, the starter of an ask thread
ROOT = "r" * 26
REPLY = "s" * 26


MALLORY = "v" * 26  # a person not on the trusted list
GONE = "g" * 26     # an agent no longer on the roster
FOREIGN = "w" * 26  # another owner's agent in the home (ADR-001)


def _peer(home: Home) -> None:
    """AGENT: a younger reachable peer of the home (same owner), on the roster."""
    home._agents.add(AGENT)
    home.descriptions[AGENT] = home.descriptions[BOT]
    home.agent(AGENT, "agent-other", 3000)


async def _judge_reply(home: Home, root_user: str, root_text: str, *, posted: bool = False,
                       author: str = HUMAN, webhook: bool = False,
                       answered: str = "") -> tuple[bool, bool]:
    """A plain reply by `author` (a trusted human) under a root by root_user:
    (wait_for_events marks it for_crown, the push wakes the agent). posted:
    this agent replied in the thread before; webhook: the reply came by one;
    answered: the id of another agent that replied in the thread before."""
    server._my_threads.clear()
    server._my_roots.clear()
    gate._roots.clear()
    gate._failed.clear()
    gate._reach = None
    root = {"id": ROOT, "user_id": root_user, "channel_id": WORK, "message": root_text, "create_at": 1}
    mine = [{"id": "m" * 26, "user_id": BOT, "channel_id": WORK, "root_id": ROOT,
             "message": "see the ADR", "create_at": 2}] if posted else []
    if answered:
        mine.append({"id": "n" * 26, "user_id": answered, "channel_id": WORK, "root_id": ROOT,
                     "message": "on it", "create_at": 2})
    reply = post_of({"id": REPLY, "user_id": author, "channel_id": WORK, "root_id": ROOT,
                     "message": "postgres, please", "create_at": 3,
                     "props": {"from_webhook": "true"} if webhook else {}})
    home.posts = [post_of(root), *(post_of(p) for p in mine), reply]
    events = [ClassifiedEvent(kind="watched_channel", post=reply)]
    items = await server._event_items(events)
    await server._crown_events(events, items)
    marked = bool(items[0].get("for_crown"))
    return marked, await server._push_addressed(dict(items[0]))


async def test_a_humans_reply_in_another_agents_thread_is_not_the_crowns(home, monkeypatch):
    """RT-6.6 step 5 (#207): holding the crown, a trusted human's plain reply
    in a thread a reachable agent of the home started is that agent's:
    wait_for_events marks no for_crown and the push does not wake the 👑, also
    where it posted in that thread. Under a human's root, also one that names
    an agent, it is the crown's as before; under its own root it is its own
    thread; under a root by an agent gone from the roster the 👑 wakes."""
    monkeypatch.setattr(gate, "_roots", {})
    monkeypatch.setattr(gate, "_reach", None)
    _peer(home)
    home._agents.add(GONE)
    await lease.command(home, "tick")
    assert lease.crown_held(BOT)
    assert await _judge_reply(home, AGENT, "ASK · which db?") == (False, False)
    assert await _judge_reply(home, AGENT, "ASK · which db?", posted=True) == (False, False)
    assert await _judge_reply(home, HUMAN, "@agent-other please rebase") == (True, True)
    assert await _judge_reply(home, HUMAN, "what is open?") == (True, True)
    assert await _judge_reply(home, BOT, "ASK · which db?") == (False, True)  # its own: addressed
    assert await _judge_reply(home, GONE, "ASK · which db?") == (True, True)  # not reachable


async def test_the_crown_defers_only_to_a_peer(home, monkeypatch):
    """RT-6.6 step 5 (#207), ADR-001: a trusted human's reply in a thread a
    reachable peer started is that peer's; in one a reachable foreign agent
    (another owner's) started it wakes the 👑 as before."""
    monkeypatch.setattr(gate, "_roots", {})
    monkeypatch.setattr(gate, "_reach", None)
    _peer(home)
    await lease.command(home, "tick")
    assert lease.crown_held(BOT)
    # It joins after the election (one with it present would crown nobody here).
    home._agents.add(FOREIGN)
    home.descriptions[FOREIGN] = "for @mallory · trusts @mallory · via agent-registrar"
    home.agent(FOREIGN, "agent-guest", 4000)
    assert {r.user_id for r in await lease.roster(home)} >= {AGENT, FOREIGN}  # both reachable
    assert await _judge_reply(home, AGENT, "ASK · which db?") == (False, False)
    assert await _judge_reply(home, FOREIGN, "ASK · which db?") == (True, True)


async def test_a_humans_thread_naming_a_peer_is_its_once_it_answered(home, monkeypatch):
    """RT-6.6 step 5 (#216): a human's thread whose root names agent B is B's
    once B, a reachable peer of the home, has posted in it: a trusted human's
    reply there wakes B as a participant, not the 👑, also where the 👑 posted.
    Before B has posted the 👑 wakes; so it does when B has gone from the
    roster, is foreign (the 👑 cannot know its gate), or the root names the 👑
    too; an untrusted person's or a webhook's reply stays the 👑's."""
    monkeypatch.setattr(gate, "_roots", {})
    monkeypatch.setattr(gate, "_reach", None)
    _peer(home)
    await lease.command(home, "tick")
    assert lease.crown_held(BOT)
    ask = "@agent-other please rebase"
    assert await _judge_reply(home, HUMAN, ask) == (True, True)  # B has not answered yet
    assert await _judge_reply(home, HUMAN, ask, answered=AGENT) == (False, False)
    assert await _judge_reply(home, HUMAN, ask, answered=AGENT, posted=True) == (False, False)
    assert await _judge_reply(home, HUMAN, "@agent-me @agent-other rebase", answered=AGENT) == (True, True)
    assert await _judge_reply(home, HUMAN, ask, answered=AGENT, author=MALLORY) == (True, True)
    assert await _judge_reply(home, HUMAN, ask, answered=AGENT, webhook=True) == (True, True)
    # B answers after the first read: within ROOT_TTL_SEC the record stands (the
    # 👑 wakes: two answers), then the thread is read again and the reply is B's.
    gate._roots.clear()
    home.posts = [post_of({"id": ROOT, "user_id": HUMAN, "channel_id": WORK, "message": ask})]
    reads = []
    thread = home.thread

    async def counted(root_id):
        reads.append(root_id)
        return await thread(root_id)

    monkeypatch.setattr(home, "thread", counted)
    assert await gate.other_agents_thread(home, ROOT, BOT) is False
    home.posts.append(post_of({"id": "n" * 26, "user_id": AGENT, "channel_id": WORK,
                               "root_id": ROOT, "message": "on it", "create_at": 4}))
    assert await gate.other_agents_thread(home, ROOT, BOT) is False
    assert len(reads) == 1  # not read again on every evaluation
    gate._roots[ROOT].read_at -= gate.ROOT_TTL_SEC + 1
    assert await gate.other_agents_thread(home, ROOT, BOT) is True
    assert len(reads) == 2
    monkeypatch.setattr(home, "thread", thread)
    # B gone from the roster: the 👑's again.
    home.members = [m for m in home.members if m.id != AGENT]
    assert await _judge_reply(home, HUMAN, ask, answered=AGENT) == (True, True)


async def test_a_root_naming_two_peers_is_the_thread_of_the_one_that_answered(home, monkeypatch):
    """RT-6.6 step 5 (#216): a human's root names two reachable peers and only
    one has posted: the thread is that one's (the 👑 does not wake, it wakes as
    a participant), not the other's (not in the thread, it does not wake by
    it). Names are the roster's usernames now: a root naming an agent by a name
    it no longer has (renamed) names nobody here, and the 👑 wakes."""
    third = "b" * 26
    monkeypatch.setattr(gate, "_roots", {})
    monkeypatch.setattr(gate, "_reach", None)
    _peer(home)
    home._agents.add(third)
    home.descriptions[third] = home.descriptions[BOT]
    home.agent(third, "agent-third", 3500)
    await lease.command(home, "tick")
    assert lease.crown_held(BOT)
    both = "@agent-other @agent-third please rebase"
    assert await _judge_reply(home, HUMAN, both, answered=AGENT) == (False, False)
    assert await gate.in_thread(home, ROOT, AGENT) == (True, False)
    assert await gate.in_thread(home, ROOT, third) == (False, False)
    assert await _judge_reply(home, HUMAN, both) == (True, True)  # neither has answered
    assert await _judge_reply(home, HUMAN, "@agent-old please rebase", answered=AGENT) == (True, True)


async def test_a_renamed_agent_no_longer_owns_the_thread_its_old_name_names(home, monkeypatch):
    """RT-6.6 step 5 (#223): the root names B by the username B had then; B
    answered there, so the thread is B's. B's account is renamed: the roster,
    read again, knows B by the new name only, the root's name names nobody,
    and a reply wakes the 👑 again."""
    monkeypatch.setattr(gate, "_roots", {})
    monkeypatch.setattr(gate, "_reach", None)
    _peer(home)
    await lease.command(home, "tick")
    assert lease.crown_held(BOT)
    ask = "@agent-other please rebase"
    assert await _judge_reply(home, HUMAN, ask, answered=AGENT) == (False, False)
    home.agent(AGENT, "agent-renamed", 3000)  # the same account, a new username
    assert await _judge_reply(home, HUMAN, ask, answered=AGENT) == (True, True)


async def test_an_unreadable_thread_is_tried_again_after_a_minute(home, monkeypatch):
    """RT-6.6 step 5 (#223): a thread that cannot be read is not read again on
    every evaluation, for ROOT_TTL_SEC, first read and re-read alike; until
    then it counts as unreadable (the 👑 wakes). An own post the agent makes
    counts in a record at once (gate.saw)."""
    monkeypatch.setattr(gate, "_roots", {})
    monkeypatch.setattr(gate, "_failed", {})
    monkeypatch.setattr(gate, "_reach", None)
    _peer(home)
    await lease.command(home, "tick")
    reads, broken = [], [True]
    thread = home.thread

    async def counted(root_id):
        reads.append(root_id)
        if broken[0]:
            raise RuntimeError("thread not readable")
        return await thread(root_id)

    monkeypatch.setattr(home, "thread", counted)
    home.posts = [post_of({"id": ROOT, "user_id": HUMAN, "channel_id": WORK,
                           "message": "@agent-other please rebase"})]
    assert await gate.other_agents_thread(home, ROOT, BOT) is None
    assert await gate.other_agents_thread(home, ROOT, BOT) is None
    assert await gate.in_thread(home, ROOT, BOT) is None
    assert len(reads) == 1
    gate._failed[ROOT] -= gate.ROOT_TTL_SEC + 1
    broken[0] = False
    assert await gate.other_agents_thread(home, ROOT, BOT) is False  # read: B has not answered
    assert len(reads) == 2
    # The re-read for B fails: not tried again within the minute either.
    broken[0] = True
    gate._roots[ROOT].read_at -= gate.ROOT_TTL_SEC + 1
    assert await gate.other_agents_thread(home, ROOT, BOT) is False
    assert await gate.other_agents_thread(home, ROOT, BOT) is False
    assert len(reads) == 3
    # The agent's own post counts at once, without a read.
    assert await gate.in_thread(home, ROOT, BOT) == (False, False)
    gate.saw(post_of({"id": "m" * 26, "user_id": BOT, "root_id": ROOT, "message": "on it"}))
    assert await gate.in_thread(home, ROOT, BOT) == (True, False)
    assert len(reads) == 3


async def test_a_humans_thread_naming_a_foreign_agent_stays_the_crowns(home, monkeypatch):
    """RT-6.6 step 5 (#216), ADR-001: B foreign (another owner's), reachable
    and answered in the thread: its own gate may hold the reply back, which
    the 👑 cannot know, so the 👑 wakes."""
    monkeypatch.setattr(gate, "_roots", {})
    monkeypatch.setattr(gate, "_reach", None)
    _peer(home)
    await lease.command(home, "tick")
    assert lease.crown_held(BOT)
    home._agents.add(FOREIGN)
    home.descriptions[FOREIGN] = "for @mallory · trusts @mallory · via agent-registrar"
    home.agent(FOREIGN, "agent-guest", 4000)
    assert await _judge_reply(home, HUMAN, "@agent-guest please rebase", answered=FOREIGN) == (True, True)
    assert await _judge_reply(home, HUMAN, "@agent-other please rebase", answered=AGENT) == (False, False)


async def test_what_the_gate_holds_back_stays_the_crowns(home, monkeypatch):
    """RT-6.6 step 5 (#207), RT-6.16: with trusted humans set, a reply in an
    agent's thread by someone not trusted, or by a webhook, is held back from
    that agent by its gate, so it stays the 👑's: it wakes it as before. With
    the gate off anyone's reply but an agent's is that agent's."""
    monkeypatch.setattr(gate, "_roots", {})
    monkeypatch.setattr(gate, "_reach", None)
    _peer(home)
    await lease.command(home, "tick")
    assert lease.crown_held(BOT)
    assert await _judge_reply(home, AGENT, "ASK · which db?", author=MALLORY) == (True, True)
    assert await _judge_reply(home, AGENT, "ASK · which db?", webhook=True) == (True, True)
    for var in gate.TRUSTED_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(home, "trusted", {})
    assert not await gate.active(home)
    assert await _judge_reply(home, AGENT, "ASK · which db?", author=MALLORY) == (False, False)


async def test_an_unreadable_root_leaves_the_reply_to_the_crown(home, monkeypatch):
    """RT-6.6 step 5 (#207): when the root cannot be read, the reply wakes the
    👑 as before: two answers beat none."""
    monkeypatch.setattr(gate, "_roots", {})
    await lease.command(home, "tick")

    async def broken(_root):
        raise RuntimeError("thread not readable")

    monkeypatch.setattr(home, "thread", broken)
    item = _item("postgres, please")
    item["post"]["root_id"] = ROOT
    assert await server._push_addressed(item)
    assert await gate.other_agents_thread(home, ROOT, BOT) is None


async def test_the_awaited_taker_marks_and_counts_what_only_the_crown_wakes(home, monkeypatch):
    """#618 (a3k7's points): the taker a release named, its take not landed, holds no crown yet but
    is woken as it (lease.wakes_as_crown): wait_for_events marks a human's plain post for_crown and
    the delivery counts (ownpost.delivered), as for a holder."""
    from choirbus import ownpost

    monkeypatch.setattr(lease, "crown_held", lambda *a, **k: False)
    monkeypatch.setattr(lease, "wakes_as_crown", lambda uid: True)
    delivered: list[str] = []
    monkeypatch.setattr(ownpost, "delivered", lambda uid: delivered.append(uid))
    plain = post_of({"id": P1, "user_id": HUMAN, "channel_id": WORK, "message": "deploy now?"})
    events = [ClassifiedEvent(kind="watched_channel", post=plain)]
    items = await server._event_items(events)
    await server._crown_events(events, items)
    assert items[0]["for_crown"] is True
    await server._note_delivered(events, items)
    assert delivered == [BOT]
