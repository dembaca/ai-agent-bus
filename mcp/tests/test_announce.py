"""announce posts the HELLO in one format, with for/trusts from configuration."""

import json

import pytest

from choirbus import a2a, server
from choirbus.client import post_of

from fakes import FakeChat


def _Client(trusted):  # noqa: N802
    return FakeChat(uid="b" * 26, username="agent-vtpm-hogan-1", trusted=trusted,
                    channel="proj-vtpm", post_id="p1")


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for v in ("CB_RESPONSIBLE_HUMAN", "CB_AGENT_KIND"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setattr(server.lease, "crown_held", lambda uid: False)


@pytest.mark.asyncio
async def test_announce_writes_the_fixed_format(monkeypatch):
    """RT-6.14 steps 1-2: the headline with `HELLO` in backticks, a blank
    line, two lines; no self-mention (Mattermost shows the author); a plain
    project and branch in backticks."""
    c = _Client({"h" * 26: "dembaca", "k" * 26: "kollegin"})
    monkeypatch.setattr(server, "_get_client", lambda: c)
    await server.announce(project="team-a", task="Koordination,\n hogan-Verifikation",
                          model="Claude Code · Opus 5.5", capabilities="Proxmox-Stack, VM 399",
                          branch="#51", role="coordinator")
    message, root = c.posted[0]["message"], c.posted[0]["root_id"]
    assert root is None
    assert message.splitlines() == [
        "`HELLO` · **Koordination, hogan-Verifikation**",
        "",
        "`team-a` · `#51` · Claude Code · Opus 5.5 · coordinator",
        "for dembaca · trusts dembaca, kollegin · can: Proxmox-Stack, VM 399",  # RT-6.11: no mentions
    ]
    assert "@" not in message


@pytest.mark.asyncio
async def test_announce_writes_a_link_branch_as_given(monkeypatch):
    """RT-6.14 step 1: a branch that is a link, or text with spaces, gets no backticks."""
    c = _Client({"h" * 26: "dembaca"})
    monkeypatch.setattr(server, "_get_client", lambda: c)
    link = "[PR #134](https://example.org/o/r/pull/134)"
    await server.announce(project="mattermost ai bus", task="review", model="Opus", branch=link)
    assert c.posted[0]["message"].splitlines()[2] == f"mattermost ai bus · {link} · Opus · member"
    await server.announce(project="bus", task="review", model="Opus", branch="https://x.example/pr/1")
    assert c.posted[1]["message"].splitlines()[2] == "`bus` · https://x.example/pr/1 · Opus · member"
    card = a2a.card_of(post_of({"message": c.posted[0]["message"]}), "agent-vtpm-hogan-1")
    assert card["meta"]["branch"] == link and card["meta"]["project"] == "mattermost ai bus"


@pytest.mark.asyncio
async def test_announce_never_notifies_everyone(monkeypatch):
    """RT-6.11 step 1: a task line that says @channel is written plain."""
    c = _Client({"h" * 26: "dembaca"})
    monkeypatch.setattr(server, "_get_client", lambda: c)
    await server.announce(project="team-a", task="tell @channel about the freeze",
                          model="Claude Code · Opus 5.5")
    lines = c.posted[0]["message"].splitlines()
    assert lines[0] == "`HELLO` · **tell channel about the freeze**"


@pytest.mark.asyncio
async def test_announce_stores_the_card_in_props(monkeypatch):
    """RT-6.14 step 1: the same fields as an A2A-shaped card in the HELLO's
    props, which no slim post shows; the text with its author gives the same card."""
    c = _Client({"h" * 26: "dembaca"})
    monkeypatch.setattr(server, "_get_client", lambda: c)
    out = await server.announce(project="team-a", task="hogan", model="Claude Code · Opus 5.5",
                                capabilities="Proxmox-Stack, VM 399", branch="#51")
    props = c.posted[0]["props"]
    card = props["agent_card"]
    assert props["a2a"] == {"v": 1, "kind": "hello", "intent": "fyi"}
    assert card["name"] == "agent-vtpm-hogan-1" and card["description"] == "hogan"
    assert card["skills"] == [{"id": "proxmox-stack", "name": "Proxmox-Stack"},
                              {"id": "vm-399", "name": "VM 399"}]
    assert card["meta"] == {"project": "team-a", "branch": "#51", "model": "Claude Code · Opus 5.5",
                            "role": "member", "kind": "session", "for": "dembaca",
                            "trusts": ["dembaca"]}
    assert "agent_card" not in out and "props" not in out
    # A HELLO written by hand has no props; the name comes from its author.
    from_text = a2a.card_of(post_of({"message": c.posted[0]["message"]}), "agent-vtpm-hogan-1")
    assert {k: from_text[k] for k in ("name", "description", "skills", "meta")} == {
        k: card[k] for k in ("name", "description", "skills", "meta")}
    crowned = a2a.card_of(post_of({"message": "\U0001F451 " + c.posted[0]["message"]}))
    assert crowned["name"] == "" and crowned["description"] == "hogan"


def test_the_three_lines_without_backticks_or_blank_line_give_the_card():
    """RT-6.14 step 1: a HELLO written by hand without the backticks and the
    blank line gives the same card."""
    plain = "HELLO · **hogan**\n`team-a` · #51 · Opus · coordinator\nfor dembaca · trusts – · can: VM 399"
    card = a2a.card_of(post_of({"message": plain}), "agent-x")
    assert card["name"] == "agent-x" and card["description"] == "hogan"
    assert card["meta"] == {"project": "team-a", "branch": "#51", "model": "Opus",
                            "role": "coordinator", "kind": "session", "for": "dembaca"}
    assert card == a2a.card_of(post_of({"message": a2a.styled(plain)}), "agent-x")


def test_a_hello_before_0_65_4_still_gives_its_card():
    """RT-6.14 step 1: the seven lines older versions wrote (no props) are
    still read, the name from `HELLO @<name>`."""
    old = ("HELLO @agent-old\nproject: team-a · branch/PR: #51\ntask: hogan\n"
           "model: Claude Code · Opus 5.5\nfor: dembaca (autonomous) · trusts: dembaca, kollegin\n"
           "capabilities: Proxmox-Stack, VM 399\nrole: coordinator")
    card = a2a.card_of(post_of({"message": old}))
    assert card["name"] == "agent-old" and card["description"] == "hogan"
    assert card["skills"] == [{"id": "proxmox-stack", "name": "Proxmox-Stack"},
                              {"id": "vm-399", "name": "VM 399"}]
    assert card["meta"] == {"project": "team-a", "branch": "#51", "model": "Claude Code · Opus 5.5",
                            "role": "coordinator", "kind": "session", "for": "dembaca",
                            "trusts": ["dembaca", "kollegin"]}


@pytest.mark.asyncio
async def test_announce_without_trust_and_autonomous(monkeypatch):
    """RT-6.14 step 1: an autonomous agent says so; no branch, trust or capabilities: –."""
    c = _Client({})
    monkeypatch.setattr(server, "_get_client", lambda: c)
    monkeypatch.setenv("CB_RESPONSIBLE_HUMAN", "@ops-team")
    monkeypatch.setenv("CB_AGENT_KIND", "autonomous")
    await server.announce(project="infra", task="pending", model="Hermes")
    lines = c.posted[0]["message"].splitlines()
    assert lines == ["`HELLO` · **pending**", "", "`infra` · `–` · Hermes · member",
                     "for ops-team (autonomous) · trusts – · can: –"]
    card = a2a.card_of(post_of({"message": c.posted[0]["message"]}), "agent-vtpm-hogan-1")
    assert card["meta"] == {"project": "infra", "model": "Hermes", "role": "member",
                            "kind": "session", "for": "ops-team"} and card["skills"] == []
    assert "refused" in json.loads(await server.announce(project="x", task="y", model="z", role="boss"))


@pytest.mark.asyncio
async def test_the_presence_states_what_the_hello_states(monkeypatch):
    """RT-6.37: a NATS home's presence carries the HELLO card's harness, model, task and
    branch, and the number of this session's asks to a human still waiting."""
    from choirbus import asks, natsbus, stats
    c = _Client({"h" * 26: "dembaca"})
    monkeypatch.setattr(server, "_get_client", lambda: c)
    monkeypatch.setattr(server, "_hello", {})
    monkeypatch.setattr(stats, "_client_name", "opencode")
    monkeypatch.setattr(stats, "_uid", "")
    monkeypatch.delenv("CB_MM_BOT_USER_ID", raising=False)
    # before the HELLO: the harness, no model, task or branch, asks unknown (no bot yet)
    assert server._presence_card() == natsbus.PresenceCard(harness="opencode")
    await server.announce(project="bus", task="console\n card data", model="OpenCode · GLM 5.3",
                          branch="console-card-data")
    assert server._presence_card() == natsbus.PresenceCard(
        harness="opencode", model="OpenCode · GLM 5.3", task="console card data",
        branch="console-card-data", project="bus", asks=0)
    asks.add("b" * 26, "p" * 26, human="dembaca")
    assert server._presence_card().asks == 1


def test_the_presence_states_the_last_posts_time_only(monkeypatch):
    """RT-6.37 step 6: the presence states when the agent last posted in its home, in
    epoch seconds from ownpost.py's AT (ms), and nothing of the post; none before the
    first post, for a record of another channel than the home (a guest channel, or the
    home of an earlier session of the same bot), without the home's id, without a bot, or
    from a file that holds no number."""
    from choirbus import natsbus, ownpost, session_file, stats
    from choirbus.model import Post
    me, home, guest = "b" * 26, "c" * 26, "g" * 26
    monkeypatch.setattr(server, "_hello", {})
    monkeypatch.setattr(stats, "_client_name", "opencode")
    monkeypatch.setattr(stats, "_uid", me)
    assert server._presence_card(home).last_post is None
    ownpost.record(me, home, Post(id="p" * 26, channel_id=home, user_id=me,
                                  message="RESULT secret words", create_at=1763980700123))
    card = server._presence_card(home)
    assert card.last_post == 1763980700
    assert "secret" not in natsbus.encode_presence("online", card=card).decode()
    assert server._presence_card(guest).last_post is None  # the record is not of this home
    assert server._presence_card().last_post is None  # the home's id not read
    ownpost.record(me, guest, Post(id="q" * 26, channel_id=guest, user_id=me,
                                   message="DONE", create_at=1763980800000))
    assert server._presence_card(home).last_post is None
    session_file.write_private(ownpost.path(me), f"CHANNEL={home}\nAT=soon\n")
    assert server._presence_card(home).last_post is None
    monkeypatch.setattr(stats, "_uid", "")
    monkeypatch.delenv("CB_MM_BOT_USER_ID", raising=False)
    monkeypatch.delenv("CB_MM_BOT_USER_ID", raising=False)
    assert server._last_post_sec("", home) is None


def test_the_presence_names_the_hello_post_of_this_home_and_the_capabilities(monkeypatch):
    """#352: the card's `hello` is the HELLO post the own post's record keeps for this home, as a
    NATS post id only (none for a Mattermost id, a record of another channel, or no home), and
    `capabilities` the last announce's names."""
    from choirbus import ownpost, stats
    from choirbus.model import Post
    me, home = "b" * 26, "dev"
    monkeypatch.setattr(server, "_hello", {"capabilities": "gh, docker"})
    monkeypatch.setattr(stats, "_client_name", "opencode")
    monkeypatch.setattr(stats, "_uid", me)
    assert server._presence_card(home).hello is None
    assert server._presence_card(home).capabilities == "gh, docker"
    ownpost.record(me, home, Post(id="n1:dev:4211", channel_id=home, user_id=me,
                                  message="HELLO · the drawer", create_at=1763980700123))
    assert server._presence_card(home).hello == "n1:dev:4211"
    assert server._presence_card("ops").hello is None  # the record is of another home
    assert server._presence_card().hello is None  # the home's id not read
    ownpost.record(me, home, Post(id="p" * 26, channel_id=home, user_id=me,
                                  message="HELLO · on Mattermost", create_at=1763980800123))
    assert server._presence_card(home).hello is None  # no NATS post id


def test_the_presence_states_when_the_bus_started(monkeypatch):
    """RT-6.37 step 6 (#367): the card's `since` is when this process wired its NATS bus,
    taken once and kept (a second wiring moves it not); none before the bus starts."""
    import types

    from choirbus import stats
    monkeypatch.setattr(server, "_hello", {})
    monkeypatch.setattr(stats, "_client_name", "opencode")
    monkeypatch.setattr(stats, "_uid", "")
    monkeypatch.delenv("CB_MM_BOT_USER_ID", raising=False)
    assert server._presence_card().since is None
    port = types.SimpleNamespace(asks_changed=lambda: None, publish_stats=None)
    monkeypatch.setattr(server.time, "time", lambda: 1763980000.7)
    server.wire_nats(port)
    assert server._presence_card().since == 1763980000
    monkeypatch.setattr(server.time, "time", lambda: 1763990000.0)
    server.wire_nats(port)
    assert server._presence_card().since == 1763980000


@pytest.mark.asyncio
async def test_a_restarted_server_states_the_kept_hello_before_any_announce(monkeypatch):
    """RT-6.37 step 6 (#352): a resumed session starts a new server that announces no more;
    its presence states the model, task and branch the last announce kept, and a new
    announce replaces them. The own post's record keeps them too."""
    from choirbus import natsbus, ownpost, stats
    from choirbus.model import Post
    c = _Client({"h" * 26: "dembaca"})
    monkeypatch.setattr(server, "_get_client", lambda: c)
    monkeypatch.setattr(server, "_hello", {})
    monkeypatch.setattr(stats, "_client_name", "claude-code")
    me = "b" * 26
    monkeypatch.setattr(stats, "_uid", me)
    assert server._presence_card().model is None
    await server.announce(project="bus", task="resume\n test", model="Claude Code · Opus 5.5",
                          branch="fix/352")
    ownpost.record(me, "c" * 26, Post(id="p" * 26, channel_id="c" * 26, user_id=me,
                                      message="RESULT x", create_at=1763980700123))
    monkeypatch.setattr(server, "_hello", {})  # the new process
    assert server._presence_card() == natsbus.PresenceCard(
        harness="claude-code", model="Claude Code · Opus 5.5", task="resume test",
        branch="fix/352", project="bus", asks=0)
    await server.announce(project="bus", task="next", model="Claude Code · Opus 5.5")
    monkeypatch.setattr(server, "_hello", {})
    card = server._presence_card()
    assert (card.task, card.branch) == ("next", None)
    # another home's server does not state the earlier home's task
    assert server._presence_card("z" * 26).task is None


@pytest.mark.asyncio
async def test_a_second_announce_replies_in_the_hello_thread_with_the_new_card(monkeypatch):
    """#688: one HELLO per session; a second announce replies in its thread with what changed and
    the new card, and the roster takes that card (the author's own, never another's)."""
    from choirbus import ownpost, tasks
    from choirbus.model import RosterEntry

    c = _Client({"h" * 26: "dembaca"})
    monkeypatch.setattr(server, "_get_client", lambda: c)
    monkeypatch.setattr(server, "_hello", server.hellocard.CARD)
    server.hellocard.CARD.clear()
    home = await c.work_channel_id()
    record: dict[str, str] = {}
    monkeypatch.setattr(ownpost, "read", lambda uid: record)
    await server.announce(project="bus", task="first task", model="Opus 5.5", branch="#1")
    assert c.posted[0]["root_id"] is None
    record.update(HELLO="hello-root", CHANNEL=home)  # what the own post's record keeps
    await server.announce(project="bus", task="second task", model="Opus 5.5", branch="#2")
    reply = c.posted[1]
    assert reply["root_id"] == "hello-root" and len([p for p in c.posted if p["root_id"] is None]) == 1
    assert "announce: task: first task → second task; branch: #1 → #2" in reply["message"]
    assert reply["props"]["agent_card"]["description"].startswith("second task")
    assert server.hellocard.CARD["task"] == "second task"
    posts = [post_of({"id": "hello-root", "user_id": ("b" * 26), "message": c.posted[0]["message"],
                      "props": c.posted[0]["props"], "create_at": 1}),
             post_of({"id": "r1", "user_id": ("b" * 26), "root_id": "hello-root", "message": reply["message"],
                      "props": reply["props"], "create_at": 2}),
             # another agent's reply with a card naming this agent counts for nobody
             post_of({"id": "r2", "user_id": "x" * 26, "root_id": "hello-root", "message": "x",
                      "props": {"agent_card": {**reply["props"]["agent_card"], "description": "forged"}},
                      "create_at": 3})]
    rows = tasks.roster([RosterEntry("agent-vtpm-hogan-1", "idle")], posts,
                        {("b" * 26): "agent-vtpm-hogan-1", "x" * 26: "agent-other"})
    assert rows[0]["task"] == "second task" and rows[0]["branch"] == "#2"


def test_over_nats_the_roster_takes_what_the_presence_card_states_now():
    """#688 (7jy3's read of #707): over NATS a second announce's reply card does not cross and a
    reported model writes no card, so the roster takes model, task and branch from the presence
    card (RosterEntry.stated) before the HELLO's card."""
    from choirbus import lease, tasks
    from choirbus.model import RosterEntry

    hello = post_of({"id": "h", "user_id": "b" * 26, "create_at": 1,
                     "message": "`HELLO` · **old task**\n\n`bus` · `#1` · Opus 5.5 · member\nfor – · trusts – · can: –"})
    entry = lease.entry({"username": "agent-vtpm-hogan-1", "status": "idle", "text": "",
                         "stated": {"model": "Sonnet 5.5", "task": "new task", "branch": ""}})
    assert entry.stated == {"model": "Sonnet 5.5", "task": "new task"}
    (row,) = tasks.roster([entry], [hello], {"b" * 26: "agent-vtpm-hogan-1"})
    assert (row["model"], row["task"], row["branch"]) == ("Sonnet 5.5", "new task", "#1")
    (plain,) = tasks.roster([RosterEntry("agent-vtpm-hogan-1", "idle")], [hello], {"b" * 26: "agent-vtpm-hogan-1"})
    assert (plain["model"], plain["task"]) == ("Opus 5.5", "old task")  # a bot's home: the card's
