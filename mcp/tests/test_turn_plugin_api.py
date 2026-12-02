"""RT-6.20 a turn plugin (OpenCode) asks the hook API what the Stop hook,
the listener and the compaction hook decide (docs/arc42/06-runtime-view.md)."""

import hashlib
import os
import time

import httpx
import pytest

from mattermost_ai_agent_bus import hookapi, lease, ownpost, release, session_file, stall, turnend, unread
from mattermost_ai_agent_bus.client import post_of
from mattermost_ai_agent_bus.model import UnreadChannel

from fakes import HookClient

UID = "u" * 26
OTHER = "o" * 26
ASK = "k" * 26
PERSON = "q" * 26


def FakeClient(posts=(), agents=(), reactions=None):  # noqa: N802 — the class it was
    """The hook API's client: posts newest first."""
    return HookClient(uid=UID, posts=posts, agents=agents, reactions=reactions)


def post(pid, message, user=OTHER, at=1000, root="", props=None, type_=""):
    return {"id": pid, "user_id": user, "message": message, "create_at": at,
            "root_id": root, "type": type_, "props": props or {}}


@pytest.fixture
async def api():
    # Keyed by id(client): a client of an earlier test may leave its id to a new one.
    hookapi._own_cache.clear()
    made = []

    async def serve(client):
        async def get():
            return client

        a = hookapi.HookAPI(get)
        await a.start(write_file=False)
        h = httpx.AsyncClient(base_url=a.endpoint, headers={"Authorization": f"Bearer {a.key}"})
        made.append((a, h))
        return h

    yield serve
    for a, h in made:
        await h.aclose()
        await a.close()


@pytest.fixture
def unread_rows(monkeypatch):
    rows = []

    async def channels(client, watched):
        return [unread.Pending(UnreadChannel(cid), n, []) for cid, n in rows]

    async def detail(client, got):
        return [{"id": r.channel.channel_id, "type": "O", "pending": r.waiting,
                 "fyi": 1 if r.channel.channel_id == "chan" else 0} for r in got]

    monkeypatch.setattr(unread, "channels", channels)
    monkeypatch.setattr(unread, "detail", detail)
    return rows


async def test_turn_end_drains_signs_off_then_goes_idle(api, unread_rows):
    """RT-6.20 (RT-6.2 steps 1–2): the Stop hook's words, with the caller's
    turn state: drain while counters say so, at most MAX_DRAIN rounds, then
    one sign-off, then idle."""
    client = FakeClient(posts=[post("b", "WORKING · on #94", user=UID, at=2000)])
    h = await api(client)
    unread_rows[:] = [("dm", 2), ("chan", 1)]
    got = (await h.get("/v1/turn-end?push=1")).json()
    assert got["action"] == "drain" and got["pending"] == 3
    assert got["reason"].startswith("You have 3 unread message(s) on the AI agent bus, "
                                    "2 needing action, the rest fyi. Call wait_for_events")
    assert "Pending per channel:\ndm\tO\tpending=2\nchan\tO\tpending=1\tfyi=1" in got["reason"]
    assert got["banner"] == "\U0001F4E8 Collecting 3 unread Mattermost message(s)"
    # Stale counters: after MAX_DRAIN rounds the drain lets go.
    got = (await h.get(f"/v1/turn-end?push=1&drains={turnend.MAX_DRAIN}")).json()
    assert got["action"] == "signoff"
    assert got["reason"].startswith("Before this turn ends: bus messages still wake you")
    # RT-6.2 step 2: a headline, then a line each.
    assert "a headline `IDLE · <gist>`, then a line each for `**done:**`" in got["reason"]
    assert (await h.get("/v1/turn-end?push=0&drains=3")).json()["reason"].startswith(
        "Before this turn ends: once you are idle")
    unread_rows.clear()
    assert (await h.get("/v1/turn-end?push=1&signoff_asked=1")).json() == {"action": "idle"}
    # A turn the bus started needs no sign-off where the plugin wakes the agent.
    assert (await h.get("/v1/turn-end?push=1&by_bus=1")).json() == {"action": "idle"}
    assert (await h.get("/v1/turn-end?push=0&by_bus=1")).json()["action"] == "signoff"
    client.posts = [post("b", "IDLE · done: x", user=UID)]
    assert (await h.get("/v1/turn-end?push=1")).json() == {"action": "idle"}
    client.posts = [post("a", "hi")]  # never posted there: not part of the coordination
    assert (await h.get("/v1/turn-end?push=1")).json() == {"action": "idle"}
    for bad in ("drains=x", "push=yes", "by_bus=2"):
        assert (await h.get(f"/v1/turn-end?{bad}")).status_code == 400


async def test_wake_says_what_the_listener_would(api, unread_rows, monkeypatch):
    """RT-6.20 (RT-6.2 step 4): unread counters, reactions to open asks, then
    the work channel's new posts — named, in an own thread, not an agent's fyi
    elsewhere, never gated — and a digest once the oldest other post is old."""
    now = int(time.time() * 1000)
    fyi = {"a2a": {"v": 1, "kind": "done", "intent": "fyi"}}
    mine = post("h", "HELLO · agent-me", user=UID, at=now - 60_000)
    client = FakeClient(agents={OTHER}, posts=[mine])
    client.project_channel_name = "proj"
    h = await api(client)
    since, until = now - 30_000, int(time.time()) + 600
    assert (await h.get("/v1/wake")).status_code == 400
    assert (await h.get(f"/v1/wake?since={since}&until={until}")).json() == {
        "wake": False, "reason": "", "count": 0, "text": ""}
    unread_rows[:] = [("dm", 1)]
    got = (await h.get(f"/v1/wake?since={since}&until={until}")).json()
    assert got["reason"] == "dm" and got["text"].startswith(
        "Mattermost: 1 unread mention(s) or DM(s) for you. Collect them with wait_for_events")
    unread_rows.clear()
    d = session_file.state_dir()
    d.mkdir(parents=True, exist_ok=True)
    (d / f"asks-{UID}.env").write_text(f"ASK={ASK} {int(time.time())}\n")
    client.reacts = {ASK: [{"user_id": PERSON, "emoji_name": "+1"}]}
    assert (await h.get(f"/v1/wake?since={since}&until={until}")).json()["reason"] == "reaction"
    client.reacts = {}
    # An agent's fyi reply in my thread wakes me: I started it.
    client.posts = [post("r1", "DONE · merged", root="h", at=now - 1000, props=fyi), mine]
    assert (await h.get(f"/v1/wake?since={since}&until={until}")).json()["reason"] == "addressed"
    # A plain post nobody names: not at once, a digest once it is old.
    client.posts = [post("p", "anyone?", at=now - 1000), mine]
    assert (await h.get(f"/v1/wake?since={since}&until={until}")).json()["wake"] is False
    monkeypatch.setenv("CB_LISTEN_DIGEST_SEC", "0")
    got = (await h.get(f"/v1/wake?since={since}&until={until}")).json()
    assert got["reason"] == "digest" and "1 post(s) in the work channel since" in got["text"]
    monkeypatch.setenv("CB_LISTEN_DIGEST_SEC", "1800")
    # Named, or for all agents: at once; gated: never at once.
    client.posts = [post("n", "@agent-me. please look", at=now - 1000), mine]
    assert (await h.get(f"/v1/wake?since={since}&until={until}")).json()["reason"] == "addressed"
    (d / f"gate-{UID}.env").write_text(f"GATED=n {int(time.time())}\n")
    assert (await h.get(f"/v1/wake?since={since}&until={until}")).json()["wake"] is False
    # The coordinator sees every post (RT-6.6).
    client.posts = [post("p", "what is next?", at=now - 1000), mine]
    monkeypatch.setattr(lease, "crown_until", lambda uid: int(time.time()) + 600)
    assert (await h.get(f"/v1/wake?since={since}&until={until}")).json()["reason"] == "addressed"


async def test_a_stall_event_drains_and_wakes_like_a_message(api, unread_rows, monkeypatch):
    """RT-6.20 with RT-6.19: a stall event waiting in the inbox counts as
    /v1/pending counts it — the turn end drains it, an idle session wakes for it."""
    client = FakeClient(posts=[post("b", "IDLE · done: x", user=UID)])
    client.project_channel_name = "proj"
    h = await api(client)
    monkeypatch.setattr(stall, "waiting", lambda: True)
    got = (await h.get("/v1/turn-end?push=1")).json()
    assert got["action"] == "drain" and got["pending"] == 1 and "Pending per channel" not in got["reason"]
    assert (await h.get(f"/v1/turn-end?push=1&drains={turnend.MAX_DRAIN}")).json()["action"] == "idle"
    since, until = int(time.time() * 1000), int(time.time()) + 600
    got = (await h.get(f"/v1/wake?since={since}&until={until}")).json()
    assert got["wake"] is True and got["reason"] == "stall" and "wait_for_events" in got["text"]
    unread_rows[:] = [("dm", 2)]
    got = (await h.get(f"/v1/wake?since={since}&until={until}")).json()
    assert got["reason"] == "dm" and got["count"] == 3
    monkeypatch.setattr(stall, "waiting", lambda: False)
    unread_rows.clear()
    assert (await h.get(f"/v1/wake?since={since}&until={until}")).json()["wake"] is False


async def test_wake_only_in_the_listen_window_and_its_gates(api, unread_rows, monkeypatch):
    """RT-6.20 (RT-6.2 step 3): the turn end opens the Stop hook's listen
    window — a project channel, an own post in the work channel, not BYE,
    CB_LISTEN_SEC (the 👑 CB_LISTEN_COORD_SEC) — and /v1/wake wakes only inside it."""
    now = int(time.time())
    client = FakeClient(posts=[post("b", "IDLE · done: x", user=UID, at=(now - 100) * 1000)])
    h = await api(client)
    unread_rows[:] = [("dm", 1)]
    q = f"since={now * 1000}&until={now + 600}"
    # Not a project channel: no window, no wake, even for a DM.
    assert (await h.get(f"/v1/turn-end?push=1&drains={turnend.MAX_DRAIN}")).json() == {"action": "idle"}
    assert (await h.get(f"/v1/wake?{q}")).json()["wake"] is False
    client.project_channel_name = "proj"
    got = (await h.get(f"/v1/turn-end?push=1&drains={turnend.MAX_DRAIN}")).json()
    assert got["listen_since"] >= now and got["listen_until"] - got["listen_since"] == turnend.LISTEN_SEC
    assert (await h.get(f"/v1/wake?{q}")).json()["reason"] == "dm"
    # The window is over: nothing wakes.
    assert (await h.get(f"/v1/wake?since={now * 1000}&until={now - 1}")).json()["wake"] is False
    # A running window goes on unless the agent posted since it started.
    start = now - 50
    got = (await h.get(f"/v1/turn-end?push=1&drains=3&listen_since={start}")).json()
    assert (got["listen_since"], got["listen_until"]) == (start, start + turnend.LISTEN_SEC)
    got = (await h.get(f"/v1/turn-end?push=1&drains=3&listen_since={now - 200}")).json()
    assert got["listen_since"] >= now
    got = (await h.get(f"/v1/turn-end?push=1&drains=3&listen_since={now - turnend.LISTEN_SEC - 1}")).json()
    assert got["listen_since"] >= now  # it posted after that one started: a new one
    monkeypatch.setattr(lease, "crown_until", lambda uid: now + 600)
    got = (await h.get("/v1/turn-end?push=1&drains=3")).json()
    assert got["listen_until"] - got["listen_since"] == turnend.LISTEN_COORD_SEC
    monkeypatch.setattr(lease, "crown_until", lambda uid: 0)
    monkeypatch.setenv("CB_LISTEN_SEC", "0")
    assert (await h.get("/v1/turn-end?push=1&drains=3")).json() == {"action": "idle"}
    monkeypatch.setenv("CB_LISTEN_SEC", "99999")
    got = (await h.get("/v1/turn-end?push=1&drains=3")).json()
    assert got["listen_until"] - got["listen_since"] == turnend.MAX_LISTEN_SEC
    # BYE ends the session's part: no window, no wake; never posted: neither.
    client.posts = [post("b", "BYE · done", user=UID)]
    assert (await h.get("/v1/turn-end?push=1&drains=3")).json() == {"action": "idle"}
    assert (await h.get(f"/v1/wake?{q}")).json()["wake"] is False
    client.posts = [post("a", "hi")]
    assert (await h.get(f"/v1/wake?{q}")).json()["wake"] is False
    for bad in ("since=1", "since=1&until=x", "until=1"):
        assert (await h.get(f"/v1/wake?{bad}")).status_code == 400
    assert (await h.get("/v1/turn-end?listen_since=x")).status_code == 400


async def test_wake_reads_the_own_threads_once_until_the_agent_posts(api, unread_rows):
    """RT-6.20: an idle session asks every few seconds; its own threads are
    read again only once it posted (ownpost.py) or after OWN_TTL_SEC."""
    now = int(time.time())
    client = FakeClient(posts=[post("h", "HELLO · agent-me", user=UID, at=(now - 100) * 1000)])
    client.project_channel_name = "proj"
    h = await api(client)
    q = f"since={now * 1000}&until={now + 600}"
    for _ in range(3):
        assert (await h.get(f"/v1/wake?{q}")).json()["wake"] is False
    assert client.calls.count(("posts", hookapi.MAX_POSTS, None)) == 1
    ownpost.record(UID, "c" * 26, post_of(post("n", "IDLE · done: y", user=UID, at=now * 1000)))
    assert (await h.get(f"/v1/wake?{q}")).json()["wake"] is False
    assert client.calls.count(("posts", hookapi.MAX_POSTS, None)) == 2


def test_empty_session_variables_count_as_unset(monkeypatch, tmp_path):
    """RT-6.20: the OpenCode plugin blanks CLAUDE_CODE_SESSION_ID and
    CLAUDE_PROJECT_DIR a Claude Code shell passed on, and names CB_WORKSPACE:
    the server keys its endpoint file on that workspace, where the plugin looks."""
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", " ")
    monkeypatch.setenv("CB_WORKSPACE", str(ws))
    key = hashlib.sha1(os.path.realpath(ws).encode()).hexdigest()[:16]
    assert session_file.session_id() == ""
    assert session_file.workspace() == (os.path.realpath(ws), "CB_WORKSPACE")
    assert session_file.keyed_path("endpoint") == session_file.state_dir() / f"endpoint-{key}.env"


def test_pi_keys_on_the_workspace_the_extension_looks_at(monkeypatch, tmp_path):
    """RT-6.27 step 1: the server the pi extension registers names CB_WORKSPACE
    (the session's real directory); one in pi's mcp.json without it keys on the
    root pi names, the same directory (a symlink resolved), where the extension
    looks. pi's MCP client names itself "pi" (RT-6.9)."""
    from pathlib import Path
    from mattermost_ai_agent_bus import stats

    ws = tmp_path / "ws"
    ws.mkdir()
    link = tmp_path / "link"
    link.symlink_to(ws)
    key = hashlib.sha1(os.path.realpath(ws).encode()).hexdigest()[:16]
    expected = session_file.state_dir() / f"endpoint-{key}.env"
    monkeypatch.setattr(session_file, "_roots_dir", None)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", "")
    monkeypatch.setenv("CB_WORKSPACE", str(link))
    assert session_file.keyed_path("endpoint") == expected
    monkeypatch.delenv("CB_WORKSPACE")
    monkeypatch.chdir(tmp_path)
    root = session_file.root_path(Path(link).as_uri())
    assert root == os.path.realpath(ws)
    assert session_file.set_roots_dir(root)
    assert session_file.workspace() == (os.path.realpath(ws), "roots")
    assert session_file.keyed_path("endpoint") == expected
    assert stats.harness("pi") == "pi"


def test_wake_rules_match_the_listener():
    """RT-6.20: the listener's jq rules — @channel/@all/@here and to=all name
    everyone; an agent's fyi post in someone else's thread waits for the digest."""
    fyi = {"fyi": True}
    recent = [{"id": "x", "user_id": UID, "root_id": "t"}]  # I replied in thread t
    base = {"user_id": OTHER, "type": "", "create_at": 5, "message": "", "to": "", "gated": False}
    for p, woken in [({"message": "@here build is red"}, True), ({"to": "all"}, True),
                     ({"message": "@agent-meow hi"}, False),
                     ({"root_id": "t", **fyi}, False), ({"root_id": "t"}, True)]:
        got = turnend.wake([{**base, **p}], recent, me=UID, username="agent-me", since_ms=0,
                           coordinator=False, digest_sec=3600, now=10)
        assert got["wake"] is woken, p
    # RT-6.6 step 5: the 👑 wakes for a post naming no agent, not for one to
    # another agent; an absent agent its server answers wakes it (RT-6.21).
    for p, woken in [({"message": "deploy?"}, True),
                     ({"message": "@agent-hogan deploy", "names_agent": True}, False),
                     ({"message": "@agent-hogan deploy", "names_agent": True, "absent": True}, True)]:
        got = turnend.wake([{**base, **p}], recent, me=UID, username="agent-me", since_ms=0,
                           coordinator=True, digest_sec=3600, now=10)
        assert got["wake"] is woken, p
    # RT-6.6 step 5 (#207): a human's reply in another agent's thread (agent_thread)
    # is that agent's: not the 👑's to route, not even in thread t it posted in;
    # a name still wakes it, and an agent without the crown wakes in its thread.
    for p, coord, woken in [({"root_id": "u", "agent_thread": True}, True, False),
                            ({"root_id": "t", "agent_thread": True}, True, False),
                            ({"root_id": "t", "agent_thread": True, "message": "@agent-me look"}, True, True),
                            ({"root_id": "t", "agent_thread": True}, False, True)]:
        got = turnend.wake([{**base, **p}], recent, me=UID, username="agent-me", since_ms=0,
                           coordinator=coord, digest_sec=3600, now=10)
        assert got["wake"] is woken, (p, coord)
    # RT-6.2 step 4, RT-6.6 step 5 (#216): the server's whole-thread marks add to
    # the own recent posts: a thread beyond them (z) wakes it, an fyi only its starter.
    for p, woken in [({"root_id": "z"}, False), ({"root_id": "z", "my_thread": True}, True),
                     ({"root_id": "z", "my_thread": True, **fyi}, False),
                     ({"root_id": "z", "my_thread": True, "my_root": True, **fyi}, True)]:
        got = turnend.wake([{**base, **p}], recent, me=UID, username="agent-me", since_ms=0,
                           coordinator=False, digest_sec=3600, now=10)
        assert got["wake"] is woken, p


async def test_handoff_hands_back_the_own_posts(api, monkeypatch, tmp_path):
    """RT-6.20 (RT-6.7): the compaction hook's context, from the server; a
    server without SKILL.md beside it (a host copy may lack it) leaves the
    skill out and still hands back the posts."""
    monkeypatch.setattr(release, "SKILL_FILE", tmp_path / "missing" / "SKILL.md")
    client = FakeClient(posts=[post("a", "IDLE · done: x\nnext: y", user=UID, at=3000, root="h"),
                               post("o", "other", at=2500),
                               post("j", "joined", user=UID, type_="system_join_channel"),
                               post("h", "HELLO · agent-me", user=UID, at=2000)])
    h = await api(client)
    text = (await h.get("/v1/handoff")).json()["context"]
    assert text.startswith("Your conversation was just compacted.")
    assert "] IDLE · done: x next: y\n- [" in text and "other" not in text and "joined" not in text
    assert "Your HELLO thread: root h; read it with get_thread for more." in text
    assert "skill" not in text
    client.posts = [post("o", "other")]
    assert (await h.get("/v1/handoff")).json() == {"context": ""}
    monkeypatch.setattr(release, "SKILL_FILE", tmp_path)  # a directory: unreadable, left out
    assert (await h.get("/v1/handoff?runtime=pi")).json() == {"context": ""}


SKILL = "---\nname: ai-agent-bus\ndescription: x\n---\n\n# Mattermost AI agent bus\n\nRule one.\n"


async def test_handoff_hands_back_the_skill_verbatim(api, monkeypatch, tmp_path):
    """RT-6.7 step 1: after the posts, the bus skill as the agent loaded it
    (without its front matter), verbatim, for a runtime without a cap
    (OpenCode, pi, no runtime named); the check of the bus comes last. Without
    own posts the skill still comes back."""
    (tmp_path / "SKILL.md").write_text(SKILL)
    monkeypatch.setattr(release, "SKILL_FILE", tmp_path / "SKILL.md")
    client = FakeClient(posts=[post("a", "IDLE · done: x", user=UID, at=3000)])
    h = await api(client)
    for q in ("", "?runtime=opencode", "?runtime=pi", "?runtime=claude-code"):
        text = (await h.get(f"/v1/handoff{q}")).json()["context"]
        assert text.index("] IDLE · done: x") < text.index("# Mattermost AI agent bus\n\nRule one.\n"), q
        assert "name: mattermost" not in text and "Skill tool" not in text, q
        assert text.endswith("\nBefore you continue, check the bus with wait_for_events(timeout_sec=1)."), q
    client.posts = []
    text = (await h.get("/v1/handoff?runtime=pi")).json()["context"]
    assert text.startswith("Your conversation was just compacted.\n\n") and "Rule one." in text
    assert "handoff state" not in text


async def test_handoff_reloads_a_skill_the_cap_would_cut(api, monkeypatch):
    """RT-6.7 step 1: Claude Code saves an additionalContext over 10,000
    characters to a file and shows a preview; the real SKILL.md is longer, so
    the hook gets the call to load the skill with the Skill tool and the rules
    most often broken instead, never a cut skill, within the cap; so it does
    when the server has no SKILL.md beside it."""
    assert len(release.SKILL_FILE.read_text()) > turnend.CAPPED["claude-code"][0]
    client = FakeClient(posts=[post(f"p{i}", "RESULT · " + "x" * 900, user=UID, at=3000 - i,
                                    props=None) for i in range(5)])
    h = await api(client)
    text = (await h.get("/v1/handoff?runtime=claude-code")).json()["context"]
    assert len(text) <= turnend.CAPPED["claude-code"][0]
    assert "Load the skill `ai-agent-bus:ai-agent-bus` with the Skill tool" in text
    assert "there is no `question` argument" in text and "one question per ask" in text
    assert "reply_in_thread" in text and "`**done:**`" in text and "one sentence" in text
    assert "## Contract" not in text and text.count("] RESULT · ") == 3
    full = (await h.get("/v1/handoff?runtime=opencode")).json()["context"]
    assert "## Contract" in full and "Skill tool" not in full
    assert (await h.get("/v1/handoff?runtime=cursor")).status_code == 400
    # Neither the reload line nor the rules need SKILL.md here: Claude Code loads its own.
    monkeypatch.setattr(release, "SKILL_FILE", release.SKILL_FILE.parent / "missing.md")
    client.posts = []
    text = (await h.get("/v1/handoff?runtime=claude-code")).json()["context"]
    assert "with the Skill tool" in text and "there is no `question` argument" in text
    assert (await h.get("/v1/handoff?runtime=opencode")).json() == {"context": ""}


def test_handoff_finds_a_coordinators_hello():
    """RT-6.7 step 1: a coordinator's HELLO starts with 👑 (RT-6.6 step 3);
    its thread is still named."""
    posts = [{"id": "a", "user_id": UID, "root_id": "h", "message": "IDLE · waiting", "create_at": 3000},
             {"id": "h", "user_id": UID, "root_id": "", "create_at": 2000,
              "message": "\U0001F451 HELLO · **coordinate**\n`bus` · `–` · Opus · coordinator\nfor h · trusts – · can: –"}]
    assert "Your HELLO thread: root h; read it with get_thread for more." in turnend.handoff(posts, UID)


async def test_a_block_counts_its_kind(api):
    """RT-6.20 (RT-6.9): the plugin and the Stop hook count a block with its
    kind= (drain, signoff); the field must not collide with stats.record's own
    argument, which made the route answer 502."""
    from mattermost_ai_agent_bus import stats

    h = await api(FakeClient())
    assert (await h.post("/v1/stat", json={"k": "block", "kind": "drain"})).json() == {"ok": True}
    rows = []
    for path in session_file.state_dir().glob("stats-*.jsonl"):
        rows += [line for line in path.read_text().splitlines() if '"block"' in line]
    assert rows and '"kind": "drain"' in rows[-1]
    stats.record("block", kind="signoff")  # no TypeError


async def test_turn_end_asks_only_when_the_bus_changed_since_the_idle(api, unread_rows):
    """RT-6.20, RT-6.2 step 2 (0.65.1): after an IDLE and nothing on the bus
    since, the turn ends without a sign-off, however long the agent worked in
    its terminal; an addressed event delivered since asks for one."""
    from mattermost_ai_agent_bus import ownpost
    from mattermost_ai_agent_bus.client import post_of

    h = await api(FakeClient(posts=[]))
    ownpost.record(UID, "c", post_of({"id": "i" * 26, "message": "IDLE · done: x", "create_at": 2000}))
    assert (await h.get("/v1/turn-end?push=0")).json() == {"action": "idle"}
    ownpost.delivered(UID)
    assert (await h.get("/v1/turn-end?push=0")).json()["action"] == "signoff"


async def test_hooks_of_another_opencode_session_are_refused(api, monkeypatch):
    """RT-6.18 step 6, RT-6.20 step 1 (#119): a server started for one OpenCode
    session serves that one (OPENCODE_SESSION_ID); a hook call naming
    another one gets 403, marked for the plugin, and changes nothing; since #469
    one naming none too, but for POST /v1/waiting. The same session is served;
    without OPENCODE_SESSION_ID nothing is compared."""
    client = FakeClient()
    h = await api(client)
    monkeypatch.setenv("OPENCODE_SESSION_ID", "ses_a")
    other = await h.post("/v1/presence", json={"state": "working", "label": "x"},
                         headers={"X-Bus-Client-Session": "ses_b"})
    assert other.status_code == 403
    assert other.json()["client_session"] == "refused"
    assert "another OpenCode session" in other.json()["error"] and "ses_" not in other.json()["error"]
    assert (await h.get("/v1/wake", params={"since": "0"}, headers={"X-Bus-Client-Session": "ses_b"})).status_code == 403
    assert (await h.get("/v1/me", headers={"X-Bus-Client-Session": "ses_a"})).status_code == 200
    # #469: a call naming no session (another session's shell script, a corral relay's
    # endpoint) is refused too; only POST /v1/waiting, sent before a session is bound, is not.
    unnamed = await h.get("/v1/me")
    assert unnamed.status_code == 403 and unnamed.json()["client_session"] == "refused"
    assert (await h.post("/v1/waiting", json={})).status_code == 200
    monkeypatch.delenv("OPENCODE_SESSION_ID")
    assert (await h.get("/v1/me", headers={"X-Bus-Client-Session": "ses_b"})).status_code == 200
    assert (await h.get("/v1/me")).status_code == 200
    assert hookapi.client_session_refusal("ses_b", {"OPENCODE_SESSION_ID": "ses_a"})
    assert hookapi.client_session_refusal("", {"OPENCODE_SESSION_ID": "ses_a"})
    assert hookapi.client_session_refusal("", {"OPENCODE_SESSION_ID": "ses_a"}, unnamed_ok=True) == ""


async def test_a_waiting_plugin_is_answered(api):
    """RT-6.18 step 15, RT-6.20 step 1: POST /v1/waiting, which a plugin under the old
    host hooks' variables still sends, is answered and does nothing."""
    h = await api(FakeClient())
    assert (await h.post("/v1/waiting", json={})).json() == {"ok": True}
