"""RT-6.12: bus events pushed into the session as a Claude Code channel."""

import asyncio
import time

import anyio
import pytest
from mcp.server.mcpserver import MCPServer
from mcp.shared.memory import create_client_server_memory_streams
from mcp.shared.message import SessionMessage
from mcp_types import INVALID_REQUEST, JSONRPCNotification, JSONRPCRequest
from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS

from mattermost_ai_agent_bus import channel, life, server, slim
from mattermost_ai_agent_bus.client import post_of
from mattermost_ai_agent_bus.model import Thread

MENTION = {
    "kind": "mention",
    "from_trusted_human": True,
    "trusted_human": "dembaca",
    "post": {"id": "p1", "root_id": "r1", "channel": "agents", "author": "dembaca",
             "at": "2026-10-20 09:00", "message": "@agent please look at #46"},
}


def test_enabled_by_the_start_flag_or_the_override(monkeypatch):
    """RT-6.12 trigger: Claude Code's command line decides; MM_CHANNEL_PUSH
    overrides it either way."""
    monkeypatch.delenv("MM_CHANNEL_PUSH", raising=False)
    monkeypatch.setattr(channel, "started_as_channel", lambda: True)
    assert channel.enabled()
    monkeypatch.setenv("MM_CHANNEL_PUSH", "0")
    assert not channel.enabled()
    monkeypatch.setattr(channel, "started_as_channel", lambda: False)
    monkeypatch.setenv("MM_CHANNEL_PUSH", "1")
    assert channel.enabled()
    monkeypatch.delenv("MM_CHANNEL_PUSH")
    assert not channel.enabled()

    def unreadable():
        raise PermissionError("sandbox")

    monkeypatch.setattr(channel, "started_as_channel", unreadable)
    assert not channel.enabled()


ENTRY = "plugin:ai-agent-bus@ai-agent-bus"


@pytest.mark.parametrize("argv, on", [
    (["claude", "--continue", "--channels", ENTRY], True),
    (["claude", "--dangerously-load-development-channels", ENTRY, "fix it"], True),
    (["claude", f"--channels={ENTRY}"], True),
    (["claude", "--channels", "plugin:other@x", ENTRY], True),
    (["claude", "--channels", f"plugin:other@x,{ENTRY}"], True),
    (["claude", "--channels", "plugin:other@x", "--model", ENTRY], False),
    (["claude", "--continue"], False),
    (["claude", ENTRY], False),
])
def test_start_flag_names_this_plugin(argv, on):
    assert channel.names_this_plugin(argv) is on


def test_nearest_claude_ancestor_decides():
    """uv, python and shells sit between the server and Claude Code."""
    procs = {10: (["python", "-m", "x"], 9), 9: (["uv", "run"], 8),
             8: (["/opt/homebrew/bin/claude", "--channels", ENTRY], 7),
             7: (["corral", "run", "--", "--channels", ENTRY], 1)}

    def found(pid, procs=procs):
        return channel.started_as_channel(
            pid, argv_of=lambda p: procs[p][0], parent_of=lambda p: procs[p][1])

    assert found(10)
    assert not found(10, procs | {8: (["/opt/homebrew/bin/claude"], 7)})
    assert not found(10, procs | {8: (["zsh"], 1)})


def test_notification_carries_message_and_routing():
    params = channel.notification(MENTION)
    assert params["content"] == "@agent please look at #46"
    meta = params["meta"]
    assert meta == {"kind": "mention", "post_id": "p1", "root_id": "r1", "channel": "agents",
                    "author": "dembaca", "at": "2026-10-20 09:00",
                    "from_trusted_human": "true", "from_agent": "false",
                    "trusted_human": "dembaca"}
    # Claude Code drops attributes whose key is not an identifier, and wants strings.
    assert all(k.isidentifier() and isinstance(v, str) for k, v in meta.items())


def test_a_long_push_is_cut_with_a_pointer_to_get_thread():
    """RT-6.12 step 3: a body over slim.BODY_MAX is cut at a line end and says
    where the rest is; a short one is pushed as it is."""
    para = "word " * 99 + "end\n"  # 499 chars a line
    long = MENTION | {"post": MENTION["post"] | {"message": para * 10}}
    content = channel.notification(long)["content"]
    body, pointer = content.rsplit("\n", 1)
    assert pointer == f"… (cut, {len(para) * 10} chars in all; get_thread p1)"
    assert len(body) <= slim.BODY_MAX and body.endswith("end")
    # One long line: cut at a word end, not inside a word.
    one = MENTION | {"post": MENTION["post"] | {"message": "abcdefghi " * 300}}
    assert channel.notification(one)["content"].split("\n")[0].endswith("abcdefghi")
    assert channel.notification(MENTION)["content"] == "@agent please look at #46"


def test_a_long_digest_ends_with_where_the_rest_is():
    """RT-6.12 step 3: a digest lists DIGEST_LINES posts, then one line with
    how many more and the list_recent call per channel that shows them."""
    items = [_post(f"note {n}") | {channel.CHANNEL_ID: "c" * 26, channel.CREATE_AT: 1000 + n}
             for n in range(channel.DIGEST_LINES + 3)]
    items[-1] |= {"intent": "fyi"}
    lines = channel.digest(items, time.time())["content"].splitlines()
    assert lines[0].startswith(f"Digest: {len(items)} post(s)")
    assert len(lines) == 1 + channel.DIGEST_LINES + 1
    cid, first = "c" * 26, 1000 + channel.DIGEST_LINES  # the oldest left out: note 20
    assert lines[-1] == f"+3 more (1 fyi): list_recent(channel_id={cid}, since_ms={first})"
    assert not channel.digest(items[:channel.DIGEST_LINES], time.time())["content"].endswith(")")


def test_reaction_keeps_its_answer():
    item = {"kind": "reaction", "from_trusted_human": False, "ask": "a1", "emoji": "+1",
            "answer": "yes", "post": {"id": "a1:u:+1", "message": ":+1:"}}
    meta = channel.notification(item)["meta"]
    assert meta["from_trusted_human"] == "false"
    assert (meta["ask"], meta["emoji"], meta["answer"]) == ("a1", "+1", "yes")


async def _send(stream, msg):
    await stream.send(SessionMessage(message=msg))


async def _recv(stream):
    with anyio.fail_after(5):
        while True:
            item = await stream.receive()
            if isinstance(item, SessionMessage):
                return item.message.model_dump(by_alias=True, exclude_none=True)


@pytest.mark.anyio
async def test_handshake_era_channel_pushes_events():
    """A 2026-07-28 probe is refused, so the client falls back to initialize —
    the only era Claude Code registers a channel on — and events then arrive
    as notifications/claude/channel."""
    low = MCPServer("t")._lowlevel_server
    opts = low.create_initialization_options(experimental_capabilities={channel.CAPABILITY: {}})
    pusher = channel.Pusher()
    lost: list[int] = []
    pusher.on_lost = lambda: lost.append(1)
    queued = [MENTION]

    async def wait(timeout):
        if queued:
            return [queued.pop()]
        await asyncio.sleep(3600)
        return []

    async with create_client_server_memory_streams() as ((c_read, c_write), (s_read, s_write)):
        async with anyio.create_task_group() as tg:
            async def serve():
                await channel.serve_handshake_only(
                    low, s_read, s_write, lifespan_state={}, init_options=opts,
                    pusher=pusher, on_connected=lambda: pusher.run(wait, check_after=(0.01,)))
            tg.start_soon(serve)

            await _send(c_write, JSONRPCRequest(jsonrpc="2.0", id=1, method="server/discover", params={
                "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}))
            refused = await _recv(c_read)
            assert refused["error"]["code"] == INVALID_REQUEST

            await _send(c_write, JSONRPCRequest(jsonrpc="2.0", id=2, method="initialize", params={
                "protocolVersion": HANDSHAKE_PROTOCOL_VERSIONS[-1], "capabilities": {},
                "clientInfo": {"name": "claude-code", "version": "test"}}))
            init = (await _recv(c_read))["result"]
            assert init["protocolVersion"] in HANDSHAKE_PROTOCOL_VERSIONS
            assert init["capabilities"]["experimental"] == {channel.CAPABILITY: {}}

            # Nothing is pushed before the client says it is ready; then the
            # check, and the inbox only once the agent confirmed it.
            await _send(c_write, JSONRPCNotification(jsonrpc="2.0", method="notifications/initialized"))
            pushed = await _recv(c_read)
            assert pushed["method"] == channel.METHOD
            assert pushed["params"] == channel.check(pusher.code)
            assert queued == [MENTION]
            assert pusher.confirm(pusher.code)
            pushed = await _recv(c_read)
            assert pushed["params"] == channel.notification(MENTION)
            confirmed_code = pusher.code
            tg.cancel_scope.cancel()
    # the crown's read of 6bf1cb90 (#539): the connection's end ends the confirmation too, and
    # its code confirms nothing any more
    assert lost == [1] and not pusher.confirmed.is_set() and pusher.connection is None
    assert not pusher.confirm(confirmed_code)


class Conn:
    def __init__(self):
        self.initialized = anyio.Event()
        self.initialized.set()
        self.sent = []

    async def notify(self, method, params):
        self.sent.append(params)


def _pusher(**kw):
    pusher = channel.Pusher(**kw)
    pusher.connection = Conn()
    return pusher


async def _run_answered(pusher, *args, **kw):
    """pusher.run with the session answering the check at once, as a live Claude Code does."""
    async def answer():
        while not pusher.connection.sent:
            await asyncio.sleep(0.005)
        pusher.confirm(pusher.code)

    async with anyio.create_task_group() as tg:
        tg.start_soon(answer)
        await pusher.run(*args, check_after=(0.01,), **kw)


@pytest.mark.anyio
async def test_pusher_waits_for_the_bus():
    """No bus yet (before session_start, or a dropped socket): retry, don't die."""
    pusher = _pusher()
    calls = prepared = 0

    async def prepare():
        nonlocal prepared
        prepared += 1
        if prepared == 1:
            raise RuntimeError("no bot token")

    async def wait(timeout):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("no bot token")
        if calls == 2:
            return [MENTION]
        await asyncio.sleep(3600)

    with anyio.move_on_after(0.5):
        await _run_answered(pusher, wait, prepare=prepare, retry_sec=0.01)
    assert calls >= 2
    assert pusher.connection.sent == [channel.check(pusher.code), channel.notification(MENTION)]


@pytest.mark.anyio
async def test_unconfirmed_channel_reads_nothing():
    """RT-6.12 step 1: a session that never received the check never confirms
    it, so the inbox stays with wait_for_events and the listener — nothing is
    marked read unseen."""
    pusher = _pusher()
    calls = 0

    async def wait(timeout):
        nonlocal calls
        calls += 1
        return [MENTION]

    with anyio.move_on_after(0.2):
        await pusher.run(wait, check_after=(0.01,), check_every=10)
    assert calls == 0
    assert pusher.connection.sent == [channel.check(pusher.code)]
    assert not pusher.confirm("deadbeef") and not pusher.confirmed.is_set()


@pytest.mark.anyio
async def test_a_push_waits_to_be_taken_up_the_check_does_not():
    """RT-6.12 step 3, RT-6.6 step 1 (ADR-007 amendment step 1): a push or a
    digest that went out waits until a turn or a tool call takes it up; the
    channel check is no event, and a push that did not go out counts not."""
    pusher = _pusher()
    assert await pusher.send(channel.check(pusher.code), wakes=False)
    assert not life._untaken
    pusher.connection = None
    assert not await pusher.send(channel.notification(MENTION))
    assert not life._untaken
    pusher.connection = Conn()
    assert await pusher.send(channel.notification(MENTION))
    assert life._untaken


@pytest.mark.anyio
async def test_a_tool_call_takes_the_push_up():
    """RT-6.12 step 4, RT-6.6 step 1: any call of the server's tools is a sign
    of the agent and takes up what was pushed, a refused one too."""
    from mcp.server.mcpserver.exceptions import ToolError

    life.pushed()
    sign = life._sign = 0.0
    with pytest.raises(ToolError):
        await server.mcp.call_tool("get_me", {"no_such_argument": "x"})
    assert not life._untaken and life._sign > sign


@pytest.mark.anyio
async def test_check_comes_late_and_again_until_confirmed():
    """RT-6.12 step 2: Claude Code drops a push sent before it registered the
    channel, so the check waits a moment and repeats with growing gaps; once
    confirmed it stops and the inbox is read."""
    pusher = _pusher()
    reads = 0

    async def wait(timeout):
        nonlocal reads
        reads += 1
        await asyncio.sleep(3600)

    async def confirm_later():
        await asyncio.sleep(0.25)
        pusher.confirm(pusher.code)

    with anyio.move_on_after(0.5):
        async with anyio.create_task_group() as tg:
            tg.start_soon(confirm_later)
            await pusher.run(wait, check_after=(0.05, 0.1), check_every=1)
    checks = [p for p in pusher.connection.sent if p["meta"]["kind"] == "channel_check"]
    assert len(checks) == 2  # at 0.05 s and 0.15 s; confirmed before the next
    assert reads == 1


@pytest.mark.anyio
async def test_a_reconnect_is_checked_again_and_confirmed_anew():
    """RT-6.12 steps 1 and 2, RT-6.18: a connection of a process that lived on
    (a relay reconnect after /reload-plugins) forgets the confirmation file,
    so it needs its own check: a new code, no read of the inbox before it is
    confirmed, and the confirmation (which writes the file) comes again."""
    pusher = _pusher()
    pusher.confirm(pusher.code)  # the first connection's confirmation stays set in the process
    first = pusher.code
    forgotten = reads = 0

    async def prepare():
        nonlocal forgotten
        forgotten += 1  # _push_prepare: the confirmation file goes

    async def wait(timeout):
        nonlocal reads
        reads += 1
        await asyncio.sleep(3600)

    with anyio.move_on_after(0.2):
        await pusher.run(wait, prepare=prepare, check_after=(0.01,), check_every=10)
    assert forgotten == 1 and reads == 0 and not pusher.confirmed.is_set()
    assert pusher.code != first and not pusher.confirm(first)
    assert pusher.connection.sent == [channel.check(pusher.code)]
    assert pusher.confirm(pusher.code) and pusher.confirmed.is_set()


@pytest.mark.anyio
async def test_the_old_code_confirms_nothing_while_prepare_waits():
    """RT-6.12 step 2: prepare waits for the network and forgets the file; in
    that time the confirmation is already reset, so channel_ok with the old code
    cannot write the file beside an unconfirmed pusher."""
    pusher = _pusher()
    pusher.confirm(pusher.code)
    old = pusher.code
    in_prepare = asyncio.Event()
    release = asyncio.Event()

    async def prepare():
        in_prepare.set()
        await release.wait()

    async def wait(timeout):
        await asyncio.sleep(3600)

    async def during():
        await in_prepare.wait()
        assert not pusher.confirmed.is_set() and not pusher.confirm(old)
        assert not pusher.confirmed.is_set()
        release.set()

    with anyio.move_on_after(0.3):
        async with anyio.create_task_group() as tg:
            tg.start_soon(during)
            await pusher.run(wait, prepare=prepare, check_after=(0.01,), check_every=10)
    assert pusher.connection.sent == [channel.check(pusher.code)] and pusher.code != old


@pytest.mark.anyio
async def test_the_crown_back_pushes_nothing_while_unconfirmed():
    """RT-6.12 step 3: held posts of a reconnect that is not confirmed yet stay
    held (they would go to a session that may not see them, already marked
    read); once it is confirmed the crown's return pushes them."""
    pusher = _pusher()
    pusher.held = [_post("IDLE a"), _post("hello", kind="mention")]

    async def wakes(item):
        return item["kind"] == "mention"

    assert await pusher.recheck(wakes) == 0 and len(pusher.held) == 2 and pusher.connection.sent == []
    pusher.confirm(pusher.code)
    assert await pusher.recheck(wakes) == 1 and len(pusher.held) == 1


def _post(message, kind="watched_channel", trusted=False, root=""):
    return {"kind": kind, "from_trusted_human": trusted,
            "post": {"id": "p", "root_id": root, "author": "agent-x", "at": "09:00",
                     "message": message}}


def test_a_post_for_all_agents_says_so_in_the_push():
    """RT-6.11 step 3: the tag tells the agent the post was for everyone."""
    meta = channel.notification(_post("main is red") | {"to": "all"})["meta"]
    assert meta["to"] == "all"
    assert "to" not in channel.notification(_post("main is red"))["meta"]
    # RT-6.14 step 8: an fyi post that does wake (a mention, a DM) says it needs no answer.
    assert channel.notification(_post("DONE", kind="dm") | {"intent": "fyi"})["meta"]["intent"] == "fyi"


def test_wake_rules_match_the_listener():
    """RT-6.12 step 2: the listener's rules (RT-6.2) decide what wakes at once."""
    def wakes(item, coordinator=False, in_my_thread=False):
        return channel.wakes(item, coordinator=coordinator, in_my_thread=in_my_thread)

    assert wakes(_post("hi", kind="mention"))
    assert wakes(_post("hi", kind="dm"))
    assert wakes(_post(":+1:", kind="reaction"))
    # A trusted human's plain post is for the coordinator to route (RT-6.6).
    assert not wakes(_post("deploy now?", trusted=True))
    assert wakes(_post("deploy now?", trusted=True), coordinator=True)
    assert wakes(_post("Heads up @channel: main is red."))
    # What agents write instead (RT-6.11): props.a2a.to = "all", no @ in the text.
    assert wakes(_post("main is red") | {"to": "all"})
    assert not wakes(_post("main is red") | {"to": "all", "gated": "from x"})
    assert wakes(_post("done", root="r"), in_my_thread=True)
    assert wakes(_post("IDLE done x"), coordinator=True)
    assert not wakes(_post("IDLE done x"))
    assert not wakes(_post("mail me at a@all.example"))


def test_the_crown_leaves_a_post_to_another_agent_to_it():
    """RT-6.6 step 5, RT-6.2 step 4: the coordinator wakes for a plain post,
    not for one that names another agent (that agent's task, in its digest);
    its own thread and an absent agent its server answers (RT-6.21) still wake it."""
    def wakes(item, coordinator=True, in_my_thread=False):
        return channel.wakes(item, coordinator=coordinator, in_my_thread=in_my_thread)

    assert wakes(_post("deploy now?", trusted=True))
    to_other = _post("@agent-hogan please deploy", trusted=True)
    assert not wakes(to_other)
    assert not wakes(_post("TASK · @agent-hogan deploy") | {"from_agent": True})
    assert wakes(to_other, in_my_thread=True)
    assert wakes(to_other | {"not_here": "agent-hogan (~ops)"})
    assert wakes(to_other | {"departed": "agent-hogan"})
    assert wakes(_post("@agent-hogan and @channel: main is red"))
    # Mentioning the crown too is a mention of it: kind mention wins.
    assert wakes(_post("@agent-x @agent-hogan deploy", kind="mention"))
    # Also from someone not trusted, gated at the agent it names (RT-6.16): digest.
    assert not wakes(_post("@agent-hogan deploy now"))
    # Read as RT-6.21 reads a mention: any case, no address (a@agent-x.example).
    assert not wakes(_post("@Agent-Hogan deploy", trusted=True))
    assert wakes(_post("mail the log to ops@agent-infra.example", trusted=True))


def test_the_push_says_when_only_the_crown_woke_the_agent():
    """RT-6.6 step 5, RT-6.12 step 3: a plain post wakes the crown holder to
    answer or route it, and its tag says so (for_crown="true"); a mention, its own
    thread or a post for all is addressed to it and carries no crown mark."""
    def why(item, coordinator=True, in_my_thread=False):
        return channel.wake_reason(item, coordinator=coordinator, in_my_thread=in_my_thread)

    plain = _post("can someone look at the build?", trusted=True)
    assert why(plain) == channel.CROWN
    assert why(plain, coordinator=False) == ""
    assert why(plain, in_my_thread=True) == channel.ADDRESSED
    assert why(_post("hi", kind="mention")) == channel.ADDRESSED
    assert why(_post("main is red") | {"to": "all"}) == channel.ADDRESSED
    assert why(_post("DONE x") | {"intent": "fyi", "from_agent": True}) == ""
    assert channel.notification(plain | {"for_crown": True})["meta"]["for_crown"] == "true"
    assert "for_crown" not in channel.notification(plain)["meta"]


def test_the_crown_leaves_a_reply_in_another_agents_thread_to_it():
    """RT-6.6 step 5 (#207): a human's plain reply in a thread that belongs to
    another agent (agent_thread: its root is by that agent or names it) wakes
    that agent, the thread's starter, and not the crown: neither as
    coordinator nor where it posted in that thread. A reply naming the crown,
    a stall, a DM and a departed or absent agent still wake it; unsure of the
    root (agent_thread False) and a human's plain post elsewhere stay the crown's."""
    def why(item, coordinator=True, in_my_thread=False, **kw):
        return channel.wake_reason(item, coordinator=coordinator, in_my_thread=in_my_thread, **kw)

    reply = _post("postgres, please", trusted=True, root="r")
    assert why(reply) == channel.CROWN  # a human's root naming no agent, or unsure
    assert why(reply, agent_thread=True) == ""
    assert why(reply, agent_thread=True, in_my_thread=True) == ""  # the 👑 posted in it
    # The starter (no crown) and another participant wake as before.
    assert why(reply, coordinator=False, in_my_thread=True, my_root=True) == channel.ADDRESSED
    assert why(reply, coordinator=False, in_my_thread=True, agent_thread=True) == channel.ADDRESSED
    assert why(_post("what is open?", trusted=True)) == channel.CROWN
    for item in (_post("thoughts?", kind="mention", root="r"), _post("stuck", kind="stall", root="r"),
                 _post("hi", kind="dm", root="r"), reply | {"departed": "agent-hogan"},
                 reply | {"not_here": "agent-hogan (~ops)"}):
        assert why(item, agent_thread=True) == channel.ADDRESSED, item


def test_an_fyi_post_wakes_only_whom_it_names():
    """RT-6.14, RT-6.12 step 3: an agent's fyi post (DONE, RESULT, IDLE…) wakes
    no coordinator and no one who only posted in the thread; it does wake
    whom it names (mention, DM, to all) and the author of the thread's root."""
    fyi = {"intent": "fyi", "from_agent": True}

    def wakes(item, **kw):
        return channel.wakes(item, coordinator=kw.get("coordinator", False),
                             in_my_thread=kw.get("in_my_thread", False), my_root=kw.get("my_root", False))
    assert not wakes(_post("IDLE · done") | fyi, coordinator=True)
    assert not wakes(_post("DONE", root="r") | fyi, in_my_thread=True)
    assert wakes(_post("DONE", root="r") | fyi, in_my_thread=True, my_root=True)
    assert wakes(_post("DONE", root="r") | fyi, coordinator=True, in_my_thread=True, my_root=True)
    for item in (_post("DONE", kind="mention"), _post("DONE", kind="dm"), _post("DONE") | {"to": "all"}):
        assert wakes(item | fyi)
    assert not wakes(_post("DONE", kind="dm") | fyi | {"gated": "from x"})
    # Without an fyi intent (a person's post, older versions) nothing changes.
    assert wakes(_post("DONE", root="r"), in_my_thread=True)
    assert wakes(_post("IDLE · done"), coordinator=True)


def test_the_digest_lists_fyi_posts_last():
    """RT-6.14, RT-6.12 step 3: the digest says how many posts are fyi and
    lists them after the ones that may need the agent."""
    items = [_post("DONE · merged") | {"intent": "fyi"}, _post("who knows the CI token rules?")]
    lines = channel.digest(items, time.time())["content"].splitlines()
    assert "none addressed to you, the last 1 fyi." in lines[0]
    assert "who knows" in lines[1] and "DONE" in lines[2]
    assert "fyi" not in channel.digest(items[1:], time.time())["content"].splitlines()[0]


@pytest.mark.anyio
async def test_other_posts_come_as_one_digest(monkeypatch):
    """RT-6.12 step 2: posts not for the agent are held, then pushed together
    once the oldest is MM_LISTEN_DIGEST_SEC old: one wake-up, not one each.
    System posts ("… joined the channel") are dropped: their author is the
    human who added the bot, so a pusher that wakes for that human would wake."""
    pusher = _pusher(digest_sec=0.3)
    recorded = []
    monkeypatch.setattr(channel.stats, "record", lambda kind, **values: recorded.append((kind, values)))
    joined = _post("agent-y joined the channel.", trusted=True)
    joined["post"]["type"] = "system_join_channel"
    batches = [[_post("IDLE a"), joined], [_post("IDLE b", root="r1")], [MENTION]]
    timeouts = []

    async def wait(timeout):
        timeouts.append(timeout)
        if batches:
            return batches.pop(0)
        await asyncio.sleep(timeout)
        return []

    async def addressed(item):
        return item["kind"] == "mention" or item["from_trusted_human"]

    with anyio.move_on_after(1.0):
        await _run_answered(pusher, wait, addressed=addressed, wait_cap=5)
    sent = pusher.connection.sent[1:]  # after the check
    assert sent[0] == channel.notification(MENTION)  # at once, while two are held
    assert len(sent) == 2 and sent[1]["meta"] == {"kind": "digest", "count": "2"}
    assert "IDLE a" in sent[1]["content"] and "thread r1" in sent[1]["content"]
    # RT-6.2 step 2: only the pushed one reached the agent and may wait for an answer.
    assert MENTION.pop(channel.PUSHED) is True and channel.PUSHED not in joined
    # While posts are held the wait ends when the digest is due, not at the cap.
    assert timeouts[0] == 5 and all(t <= 0.3 for t in timeouts[1:4])
    # RT-6.9 step 2: the check and the digest as texts put into the context, length only.
    check = pusher.connection.sent[0]
    assert recorded == [("inject", {"name": "check", "chars": len(check["content"])}),
                        ("inject", {"name": "digest", "chars": len(sent[1]["content"])})]


@pytest.mark.anyio
async def test_channel_ok_tells_the_hooks(monkeypatch, tmp_path):
    """RT-6.12 step 1: only the pushed code confirms; then channel-<uid>.env
    tells the Stop hook to skip the listen window, until the server ends."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    pusher = channel.Pusher()
    monkeypatch.setattr(server, "_pusher", pusher)
    monkeypatch.setattr(server, "_confirmed", None)
    monkeypatch.setattr(server, "_get_client", lambda: None)

    async def my_id(_client):
        return "u" * 26

    monkeypatch.setattr(server, "_my_id", my_id)
    f = channel.confirmed_file("u" * 26)
    assert '"ok":false' in (await server.channel_ok("nope")).replace(" ", "")
    assert not f.exists()
    assert '"ok":true' in (await server.channel_ok(pusher.code)).replace(" ", "")
    assert pusher.confirmed.is_set() and f.read_text().startswith("CONFIRMED=")
    monkeypatch.setattr(server, "_client", None)
    server._cleanup_on_exit()
    assert not f.exists()


@pytest.mark.anyio
async def test_reply_in_own_thread_wakes(monkeypatch, tmp_path):
    """RT-6.12 step 2: a reply in a thread this bot posted in is for it — also
    a thread its Stop hook signed off in, so the thread itself is asked."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("CB_MM_BOT_USER_ID", "u" * 26)
    monkeypatch.setattr(server, "_my_threads", set())

    class Client:
        async def thread(self, root):
            return Thread(root, posts=(post_of({"user_id": "u" * 26 if root == "mine" else "o" * 26}),))

    monkeypatch.setattr(server, "_get_client", lambda: Client())
    assert await server._push_addressed(_post("thanks", root="mine"))
    assert not await server._push_addressed(_post("thanks", root="theirs"))
    assert not await server._push_addressed(_post("IDLE done"))


def test_reads_real_processes():
    """The lookups work on this OS (sysctl/libproc on macOS, /proc on Linux)."""
    import os

    assert channel._parent(os.getpid()) == os.getppid()
    assert channel._argv(os.getpid())


@pytest.mark.anyio
async def test_a_failed_push_ends_the_confirmation_and_the_channel_is_checked_again():
    """ADR-007 amendment 2 point 1 (#539) and fcae45's read of 6bf1cb90: a push that fails ends
    the confirmation (on_lost: server._channel_lost removes the file), the event goes back to the
    inbox, and the run checks the channel again with a new code before it pushes anything else;
    once the session confirms that code, the push goes out. One transient failure costs a check,
    not the session's channel until its restart."""
    lost: list[int] = []
    pusher = _pusher()
    pusher.on_lost = lambda: lost.append(1)
    pusher.confirm(pusher.code)  # the channel was confirmed earlier in this process
    first = pusher.code
    conn = pusher.connection
    sent_ok = conn.notify
    failed = [False]

    async def notify(method, params):
        if not failed[0] and params["meta"]["kind"] != "channel_check":
            failed[0] = True
            raise ConnectionError("dropped")
        await sent_ok(method, params)
    conn.notify = notify
    inbox = [[MENTION], [MENTION]]
    given_back: list[list[dict]] = []

    async def wait(timeout):
        if inbox:
            return inbox.pop(0)
        await asyncio.sleep(3600)

    codes: list[str] = []

    async def answer():  # the session answers every check it gets, as a live Claude Code does
        while True:
            checks = [p for p in conn.sent if p["meta"]["kind"] == "channel_check"]
            if len(checks) > len(codes):
                codes.append(pusher.code)
                pusher.confirm(pusher.code)
            await asyncio.sleep(0.005)

    with anyio.move_on_after(0.5):
        async with anyio.create_task_group() as tg:
            tg.start_soon(answer)
            await pusher.run(wait, give_back=given_back.append, retry_sec=0.01,
                             check_after=(0.01,), check_every=10)
    assert lost == [1] and given_back == [[MENTION]]
    # the run's own check, then after the failure a second one with a new code, then the push
    assert len(codes) == 2 and first not in codes and codes[0] != codes[1] and pusher.confirmed.is_set()
    assert conn.sent == [channel.check(codes[0]), channel.check(codes[1]), channel.notification(MENTION)]


@pytest.mark.anyio
async def test_a_failed_push_retires_the_old_code_at_once():
    """The crown's read of 6bf1cb90 (#539): between a failed push and the next check the old code
    must confirm nothing, or a late channel_ok would write the confirmation file again."""
    pusher = _pusher()
    lost: list[int] = []
    pusher.on_lost = lambda: lost.append(1)
    pusher.confirm(pusher.code)
    old = pusher.code

    async def broken(method, params):
        raise ConnectionError("dropped")
    pusher.connection.notify = broken
    assert not await pusher.send(channel.notification(MENTION))
    assert lost == [1] and not pusher.confirmed.is_set()
    assert pusher.code != old and not pusher.confirm(old)
