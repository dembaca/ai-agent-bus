"""Plan B piece 14c-2b: the hook API, the status and the heartbeat without a Mattermost token
(RT-6.17, RT-6.18 step 13, RT-6.6 step 13, RT-6.2 step 9). A session decided to run without a
bot (nobot.held) and with its NATS name is served by the hook API - authenticated by the
server's own key, as every session - and every route keys by the NATS name (identity.py); the
status, the crown and the heartbeat run without a token where the status is mirrored (plan B
piece 9, lease._beats). With a bot every answer is as before. Switched on by plan B piece 14c-2c,
the flip.

Unit tests on the fake NATS bus of test_nats_port.py with every plan B piece on and every
Mattermost call of the adapter failing the test; with CB_TEST_NATS=1 and CB_NATS_SERVER one test
against a real nats-server (the rig of test_planb_piece12.py)."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fakes import WORK, HookClient
from test_crown_nats import HOME, NAME_ME, World, claimant
from test_nats_port import FakeNats, make
from test_natsbus import FakeLogin
from test_planb_gate5_replay import History
from test_planb_piece12 import rig  # noqa: F401 — the real nats-server's fixture
from test_planb_piece14 import _real

from choirbus import (
    channel, hookapi, identity, lease, natsbus, nobot, ownpost, server, session_file, unread, watermark,
)
from choirbus import nats_port
from choirbus.events import PostEvent, ReactionEvent
from choirbus.model import Post, Reaction
from choirbus.natsbus import PersonEvent, PersonMessage

ALL = ",".join(str(p) for p in range(1, 14))
HOME_ID = "h" * 26

# What the Mattermost adapter would read or write: none of it for a session without a bot.
MATTERMOST = ("get_me", "account_created", "member_channels", "set_presence", "set_custom_status",
              "clear_custom_status", "channel_users", "presences", "direct_channel_with_bot",
              "dm_partner", "get_channel", "channel_posts", "list_recent", "post", "post_sync",
              "get_channel_id", "work_channel_id", "guest_channel_ids", "lobby_channel_id",
              "reactions", "upload_file", "post_channel_id", "channel_header", "set_channel_header",
              "get_thread", "add_reaction", "view_channel")


def forbid(inner: Any) -> list[str]:
    """Every Mattermost call of `inner` fails and is logged; returns the log."""
    calls: list[str] = []

    def failing(name: str) -> Any:
        async def call(*_a: Any, **_kw: Any) -> Any:
            calls.append(name)
            raise RuntimeError(f"a Mattermost call without a bot: {name}")
        return call

    for name in MATTERMOST:
        setattr(inner, name, failing(name))
    return calls


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    nobot.reset()
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.delenv("CB_MM_BOT_USER_ID", raising=False)
    monkeypatch.delenv("CB_MM_BOT_USER_ID", raising=False)
    monkeypatch.setattr(lease, "_beat_off", "")
    monkeypatch.setattr(lease, "_beat_warned", False)
    yield
    nobot.reset()


class BotLess:
    """test_crown_nats's world with every plan B piece on, decided without a bot: no token, no
    registrar session, every Mattermost call failing (`calls`)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, pieces: str = ALL) -> None:
        monkeypatch.setenv("CB_PLANB_TEST", pieces)
        self.world = World()
        self.port, self.inner, f = self.world.port, self.world.inner, self.world.fake
        self.fake: FakeNats = f

        async def channel_ids(_timeout: float) -> dict[str, str]:
            return {HOME: HOME_ID}

        monkeypatch.setattr(f, "member_names", lambda ch: sorted(n for c, n in f.members if c == ch),
                            raising=False)
        monkeypatch.setattr(f, "card_of", lambda n: natsbus.PresenceCard(), raising=False)
        monkeypatch.setattr(f, "bot_record", lambda n: None, raising=False)
        monkeypatch.setattr(f, "wait_channel_ids", channel_ids, raising=False)

    async def ready(self) -> BotLess:
        await self.world.prime()
        claimant(self.fake, NAME_ME, 5)  # no bot id: the name alone
        self.inner.registrar.session = None
        self.inner.token = None
        self.calls = forbid(self.inner)
        nobot.hold(self.port)
        assert identity.bot_less(self.port) and identity.key_now(self.port) == NAME_ME
        return self


@pytest.fixture
async def bl(monkeypatch: pytest.MonkeyPatch) -> BotLess:
    return await BotLess(monkeypatch).ready()


@pytest.fixture
async def serve() -> Any:
    """serve(client) -> (HookAPI, httpx client with its key); closed afterwards."""
    made: list[tuple[hookapi.HookAPI, httpx.AsyncClient]] = []

    async def start(client: Any) -> tuple[hookapi.HookAPI, httpx.AsyncClient]:
        async def get() -> Any:
            return client

        a = hookapi.HookAPI(get)
        await a.start(write_file=False)
        h = httpx.AsyncClient(base_url=a.endpoint, headers={"Authorization": f"Bearer {a.key}"})
        made.append((a, h))
        return a, h

    yield start
    for a, h in made:
        await h.aclose()
        await a.close()


# --- every route without a bot: no Mattermost call ---------------------------------------------

ROUTES: list[tuple[str, str, dict[str, Any] | None]] = [
    ("GET", "/v1/me", None),
    ("GET", "/v1/pending?detail=1", None),
    ("GET", "/v1/last-post?unanswered=1", None),
    ("GET", "/v1/posts", None),
    ("GET", "/v1/ask-reactions", None),
    ("POST", "/v1/presence", {"state": "working", "label": "proj"}),
    ("POST", "/v1/usage", {"ctx": 10}),
    ("POST", "/v1/stat", {"k": "turn"}),
    ("POST", "/v1/reminded", {"post_ids": ["n1:home:3"]}),
    ("POST", "/v1/post", {"message": "hi"}),
    ("GET", "/v1/turn-end?drains=0&signoff_asked=0", None),
    ("GET", "/v1/wake?since=0&until=9999999999", None),
    ("GET", "/v1/handoff?runtime=claude-code", None),
    ("POST", "/v1/waiting", {}),
]


async def test_every_route_without_a_bot_answers_over_nats_alone(bl: BotLess, serve: Any) -> None:
    """RT-6.17, RT-6.18 step 13: each route of a session without a bot answers 200 and makes
    no Mattermost call; its own post and its thread are keyed by the NATS name."""
    _, h = await serve(bl.port)
    for method, path, body in ROUTES:
        r = await h.request(method, path, json=body)
        assert r.status_code == 200, (path, r.text)
    posted = (await h.post("/v1/post", json={"message": "root"})).json()
    assert posted["author"] == NAME_ME and posted["id"].startswith("n1:home:")
    r = await h.post("/v1/reply", json={"root_id": posted["id"], "message": "in the thread"})
    assert r.status_code == 200, r.text
    mine = (await h.get("/v1/posts")).json()["posts"]
    assert {p["user_id"] for p in mine} == {NAME_ME}
    assert bl.calls == []


async def test_me_without_a_bot_is_the_nats_name_and_its_channel_check(bl: BotLess, serve: Any) -> None:
    """RT-6.17 step 1, RT-6.12: user_id is the NATS name, the channel flag reads the
    confirmation keyed by it (session_file.key_ok, not the bot id's form)."""
    _, h = await serve(bl.port)
    me = (await h.get("/v1/me")).json()
    assert me["user_id"] == NAME_ME and me["username"] == NAME_ME and me["channel"] is False
    f = channel.confirmed_file(NAME_ME)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("CONFIRMED=1\n")
    assert (await h.get("/v1/me")).json()["channel"] is True
    assert bl.calls == []


async def test_every_route_without_a_bot_needs_the_key(bl: BotLess, serve: Any) -> None:
    """RT-6.17: the server's own key, never the Mattermost token: a wrong or missing key is
    401 on every route, unknown ones too, also for a session without a bot."""
    a, _ = await serve(bl.port)
    paths = [p for _, p in hookapi._ROUTES] + ["/v1/nothing"]
    async with httpx.AsyncClient(base_url=a.endpoint) as anon:
        for (method, path), _route in [*hookapi._ROUTES.items(), (("GET", "/v1/nothing"), None)]:
            assert (await anon.request(method, path)).status_code == 401, path
            got = await anon.request(method, path, headers={"Authorization": "Bearer wrong"})
            assert got.status_code == 401, path
    assert len(paths) == len(hookapi._ROUTES) + 1
    assert bl.calls == []


async def test_without_a_nats_name_every_route_is_a_503(bl: BotLess, serve: Any) -> None:
    """RT-6.17 error handling: decided without a bot, but the bus is down (no name): 503 with
    the reason, never a 502 and never an answer under a wrong key."""
    bl.fake.name = ""
    _, h = await serve(bl.port)
    for method, path, body in ROUTES:
        r = await h.request(method, path, json=body)
        assert r.status_code == 503, path
        assert r.json()["no_bot"] == hookapi.NO_NAME
    assert (await h.get("/v1/instructions")).status_code == 200  # the exempt routes stay
    assert bl.calls == []


async def test_with_a_bot_the_answers_are_as_before(serve: Any) -> None:
    """A token still gets its 200; with none the 503 says no bus session (and, ADR-032, why: no name yet)."""
    client = HookClient()
    client.token = None
    _, h = await serve(client)
    r = await h.get("/v1/me")
    assert r.status_code == 503 and r.json()["error"] == "no bus session"
    client.token = "t"
    assert (await h.get("/v1/me")).json()["user_id"] == client.me.id
    assert hookapi.served(client) and not identity.bot_less(client)


async def test_the_opencode_refusal_stays_for_a_session_without_a_bot(
        bl: BotLess, serve: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.18 step 6: the hooks of another OpenCode session are refused before the client."""
    monkeypatch.setenv("OPENCODE_SESSION_ID", "ses_own")
    _, h = await serve(bl.port)
    r = await h.get("/v1/me", headers={hookapi.CLIENT_HEADER: "ses_other"})
    assert r.status_code == 403 and r.json()["client_session"] == "refused"
    assert (await h.get("/v1/me", headers={hookapi.CLIENT_HEADER: "ses_own"})).status_code == 200


async def test_a_live_server_without_a_bot_keeps_its_endpoint_file(
        bl: BotLess, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.17 error handling: the probe of a second server of the same workspace gets the
    first one's 200 from /v1/me, so it does not take over its file. Before piece 14c-2b a live
    server without a bot answered 503 and counted as gone."""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-14c2b")

    async def get() -> Any:
        return bl.port

    first = hookapi.HookAPI(get)
    await first.start(write_file=True)
    try:
        f = hookapi.file_path()
        assert session_file.parse(f)["CB_BUS_KEY"] == first.key
        assert "CB_MM_BOT_USER_ID" not in session_file.parse(f)  # a NATS name is no bot id
        assert await asyncio.to_thread(hookapi._answers, first.endpoint, first.key)
        second = hookapi.HookAPI(get)
        await asyncio.to_thread(second._write_file)  # the probe needs the loop free
        assert second.conflict is not None and second.conflict["file"] == str(f)
        assert session_file.parse(f)["CB_BUS_KEY"] == first.key
    finally:
        await first.close()


async def test_reminded_takes_a_nats_post_id(serve: Any) -> None:
    """RT-6.2 step 2: the posts that wait in a NATS home have NATS ids (n1:<channel>:<seq>);
    the Stop hook marks them as it marks Mattermost's. Junk stays a 400."""
    _, h = await serve(HookClient())
    for ids in (["n1:home:3"], ["p" * 26, "n1:home:12"]):
        r = await h.post("/v1/reminded", json={"post_ids": ids})
        assert r.status_code == 200, r.text
    for bad in (["n1:home:0"], ["n1:Home:3"], ["n1:home"], ["x" * 25]):
        assert (await h.post("/v1/reminded", json={"post_ids": bad})).status_code == 400


async def test_files_that_need_mattermost_are_refused_without_a_bot(bl: BotLess, serve: Any) -> None:
    """RT-6.33: a DM (to=), a Mattermost post's thread (root=) and a channel the bus does not
    watch need Mattermost: refused with the reason, nothing read there."""
    _, h = await serve(bl.port)
    for query in ("to=agent-x", "root=" + "p" * 26, "channel=" + "z" * 26):
        r = await h.post(f"/v1/files?name=a.txt&{query}", content=b"hi")
        assert r.status_code == 403, (query, r.text)
        assert "needs a Mattermost bot" in r.json()["error"]
    assert bl.calls == []


# --- the status, the crown and the heartbeat without a token -------------------------------------

async def test_the_status_and_the_crown_run_without_a_token_where_mirrored(bl: BotLess) -> None:
    """RT-6.6 steps 1 and 13: with piece 9 the status goes to the presence (the bridge shows
    it); the tick and the holder's beat run; no Mattermost call."""
    await lease.set_status(bl.port, "working", "proj")  # type: ignore[arg-type]
    shown = lease.presence_shown()
    assert shown is not None and shown["home"] == HOME and shown["text"].startswith("working · proj")
    await lease.command(bl.port, "tick")  # type: ignore[arg-type]
    await lease.nats_beat(bl.port)  # type: ignore[arg-type]
    await lease.usage_crossed(bl.port)  # type: ignore[arg-type]
    await lease.ctx_line(bl.port)  # type: ignore[arg-type]
    assert await lease.roster(bl.port) is not None  # type: ignore[arg-type]
    assert lease._beats(bl.port) and lease.beat_off() == ""  # type: ignore[arg-type]
    assert bl.calls == []


async def test_without_the_mirror_nothing_runs_and_bus_info_says_why(
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """RT-6.6 step 13: piece 9 off (or not readable) for a session without a bot: no status,
    no crown, no heartbeat (each would need Mattermost), logged once, and bus_info names it."""
    b = await BotLess(monkeypatch, pieces=",".join(str(p) for p in range(1, 14) if p != 9)).ready()
    with caplog.at_level(logging.WARNING, logger="choirbus.lease"):
        await lease.set_status(b.port, "working", "proj")  # type: ignore[arg-type]
        assert await lease.command(b.port, "tick") == ""  # type: ignore[arg-type]
        await lease.nats_beat(b.port)  # type: ignore[arg-type]
    assert [r.message for r in caplog.records].count(f"lease: {lease.beat_off()}") == 1
    assert "not mirrored over NATS" in lease.beat_off()
    assert lease.presence_shown() is None and b.calls == []
    monkeypatch.setattr(server, "_get_client", lambda: b.port)
    import json
    info = json.loads(await server.bus_info())
    assert info["bot"] is None and info["no_bot"] == nobot.STATE  # #637: the state, not the refusal
    assert info["nats_name"] == NAME_ME and info["heartbeat_off"] == lease.beat_off()
    assert b.calls == []


async def test_bus_info_without_a_bot_shows_the_homes_records(bl: BotLess, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.25, RT-6.26 step 6, RT-6.31 step 8 (#672): bus_info without a bot shows the ask
    mode, the mandate and the debug categories as the bot path does, each with its why when
    none holds, read over NATS alone: no Mattermost call."""
    import json
    monkeypatch.setattr(server, "_get_client", lambda: bl.port)
    monkeypatch.setattr(server, "_hello", {})  # an earlier test's announce stays in the module
    info = json.loads(await server.bus_info())
    assert info["bot"] is None
    for key in ("ask_mode", "mandate", "debug"):
        assert isinstance(info.get(key), dict) and info[key], (key, info.get(key))
        assert not str(info[key].get("why", "")).startswith("not read"), (key, info[key])
    assert "mode" in info["ask_mode"]
    assert info["announced"] is False  # #665: no announce in this session
    assert bl.calls == []


async def test_the_heartbeat_ticks_without_a_token(bl: BotLess, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.6 step 13: the heartbeat's guard is lease._beats, not the token."""
    ticks: list[str] = []

    async def command(client: Any, action: str) -> str:
        ticks.append(action)
        raise asyncio.CancelledError

    async def get() -> Any:
        return bl.port

    monkeypatch.setattr(lease, "command", command)
    with pytest.raises(asyncio.CancelledError):
        await lease.heartbeat(get)
    assert ticks == ["tick"] and bl.calls == []


# --- unread, the cursor, the bye ----------------------------------------------------------------

async def test_the_unread_floor_without_a_bot_is_a_day_back(bl: BotLess) -> None:
    """RT-6.2 step 1: no account to date without a bot; member_channels are the NATS rows."""
    rows = await bl.port.member_channels()
    assert [(r.channel_id, r.nats) for r in rows] == [(HOME_ID, True)]
    assert await unread.after(bl.port) == []  # type: ignore[arg-type]
    assert bl.calls == []


async def test_a_persons_post_before_the_first_wait_is_read_without_a_bot(bl: BotLess) -> None:
    """#450, RT-6.36 step 4: a person's post that comes over NATS before the first wait_for_events
    has no subscriber; the backfill must find it, so the home's row dates its Mattermost lane by
    that post (no Mattermost read does without a bot) and the read goes to the bridge's history."""
    mm_id, at_ms = "m" * 26, int(time.time() * 1000) - 5_000
    raw = {"id": mm_id, "channel_id": HOME_ID, "user_id": "u" * 26, "create_at": at_ms,
           "message": f"@{NAME_ME} look", "anchor": "dembaca", "root_id": ""}
    bl.port._history = History([raw])  # type: ignore[method-assign]
    assert [r.last_post_at for r in await bl.port.member_channels()] == [0]  # before: nothing dated
    bl.fake.approvers.add("dembaca")
    bl.port._people_ids[HOME] = HOME_ID  # the bridge's channel map, as its record gives it
    msg = PersonMessage("post", mm_id, "dembaca", text=f"@{NAME_ME} look")
    await bl.port._on_person(PersonEvent("home", "dembaca", 20, at_ms / 1000, msg))
    (row,) = await bl.port.member_channels()
    assert row.channel_id == HOME_ID and row.last_post_at == at_ms
    got = await unread.after(bl.port)  # type: ignore[arg-type]
    assert [(a.channel.channel_id, [p.id for p in a.posts]) for a in got] == [(HOME_ID, [mm_id])]
    # The history read may be refused (no account record binds the owner): the inbox at the first
    # wait_for_events gets the post the port kept, once; a first wait cancelled before its stream
    # read it hands it back for the next.
    bl.port.unsubscribe(bl.port.subscribe())
    q = bl.port.subscribe()
    assert q.get_nowait().post.id == mm_id  # type: ignore[union-attr]
    assert q.empty() and bl.port.subscribe().empty()
    assert bl.calls == []


async def test_the_start_cursor_without_a_bot_is_the_read_mark_of_the_nats_name(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.2 step 9, #213: a session without a bot (piece 14a's deferred start) restarts its
    consumers after the read mark keyed by its NATS name, as a bot's after its bot id."""
    from choirbus import nats_port

    made: list[dict[str, Any]] = []
    port, inner, _ = make(bus=False)

    def build(*a: Any, **kw: Any) -> FakeNats:
        made.append(kw)
        return FakeNats(port, name=name)

    login = FakeLogin()
    name = port._name_before(login, "alice")
    assert session_file.key_ok(name)
    assert watermark.advance(name, f"{WORK}:nats", "n1:home:7", 5_000)
    inner.registrar.session = None
    inner.token = None
    port.bot_deferred = True
    monkeypatch.setattr(nats_port, "NatsBus", build)
    monkeypatch.setattr(lease, "_nats_link", None)
    await port.start(login, owner="alice")
    try:
        assert made[0]["since"] == {"home": (7, 5_000)}
    finally:
        await port.stop()
        lease.use_nats_link(None)


async def test_the_bye_without_a_bot_goes_over_nats(bl: BotLess, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.2, RT-6.10: the exit handler's BYE needs the token; a session without a bot posts
    it over NATS in the shutdown, and the exit handler names it by its key."""
    hello = await bl.port.post("HELLO · here", channel_id=HOME_ID)
    ownpost.record(NAME_ME, HOME_ID, hello)
    monkeypatch.setattr(server, "_client", bl.port)
    monkeypatch.setattr(server, "_exit_handled", False)
    monkeypatch.setattr(server, "_nats_bye_tried", False)
    monkeypatch.setattr(server, "_loop", None)
    await server._bye_on_nats()
    last = ownpost.read(NAME_ME)
    assert "BYE" in last["MSG"] and last["HELLO"] == hello.id
    assert await ownpost.bye(bl.port, NAME_ME) == "signed off"  # once
    seen: list[str] = []
    monkeypatch.setattr(ownpost, "bye_sync", lambda client, uid: seen.append(uid) or "no announcement")
    monkeypatch.setattr(server, "_hook_api", None)
    monkeypatch.setattr(server, "_confirmed", None)
    monkeypatch.setattr(type(bl.inner), "keeps_bot_on_exit", False, raising=False)
    monkeypatch.setattr(bl.inner, "shutdown_sync", lambda: "no session", raising=False)
    server._cleanup_on_exit()
    assert seen == [NAME_ME] and bl.calls == []


async def test_no_bye_over_nats_with_a_bot(monkeypatch: pytest.MonkeyPatch) -> None:
    """With a bot the exit handler's bye_sync posts, as before: nothing at the shutdown."""
    port, _, _ = make()
    posted: list[Post] = []

    async def bye(*_a: Any) -> str:
        posted.append(None)  # type: ignore[arg-type]
        return "BYE posted"

    monkeypatch.setattr(ownpost, "bye", bye)
    monkeypatch.setattr(server, "_client", port)
    monkeypatch.setattr(server, "_exit_handled", False)
    monkeypatch.setattr(server, "_nats_bye_tried", False)
    await server._bye_on_nats()
    assert posted == []


async def test_a_signal_without_a_bot_says_bye_over_nats(bl: BotLess, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.2, RT-6.10 error handling (review of #365): SIGTERM, SIGHUP and a parent gone run the
    exit work in a thread while the loop still runs; without a bot it posts the BYE over NATS and
    stops the bus (the presence's bye) on that loop, bounded, and the stdin path's BYE is not
    repeated."""
    hello = await bl.port.post("HELLO · here", channel_id=HOME_ID)
    ownpost.record(NAME_ME, HOME_ID, hello)
    stopped: list[object] = []
    byes: list[str] = []
    stats_parts: list[float] = []
    real_bye = ownpost.bye

    async def stop(client: object) -> None:
        stopped.append(client)

    async def bye(client: Any, uid: str, timeout: float = ownpost.BYE_TIMEOUT_SEC) -> str:
        out = await real_bye(client, uid, timeout)
        if out == "BYE posted":
            byes.append(uid)
        return out

    async def last_part(timeout: float = 5.0) -> None:
        stats_parts.append(timeout)

    monkeypatch.setattr(server.compose, "stop_nats", stop)
    monkeypatch.setattr(ownpost, "bye", bye)
    monkeypatch.setattr(server, "_final_stats_on_nats", last_part)
    for name, value in (("_client", bl.port), ("_exit_handled", False), ("_nats_bye_tried", False),
                        ("_loop", asyncio.get_running_loop()), ("_hook_api", None), ("_confirmed", None)):
        monkeypatch.setattr(server, name, value)
    monkeypatch.setattr(ownpost, "bye_sync", lambda client, uid: "no announcement")
    monkeypatch.setattr(type(bl.inner), "keeps_bot_on_exit", False, raising=False)
    monkeypatch.setattr(bl.inner, "shutdown_sync", lambda: "no session", raising=False)
    await asyncio.wait_for(asyncio.to_thread(server._cleanup_on_exit), server.NATS_BYE_SEC + 2)
    assert "BYE" in ownpost.read(NAME_ME)["MSG"] and stopped == [bl.port]
    assert byes == [NAME_ME] and stats_parts == [server.NATS_STATS_SEC]  # the last part first
    assert server.NATS_BYE_POST_SEC < ownpost.BYE_TIMEOUT_SEC  # the stop fits after the post
    assert server._nats_bye_tried and bl.calls == []
    monkeypatch.setattr(server, "_exit_handled", False)
    await server._bye_on_nats()  # the lifespan's end after it: no second BYE
    assert byes == [NAME_ME]


# --- against a real nats-server (CB_TEST_NATS=1) ----------------------------------------------

async def test_real_nats_a_session_without_a_bot_has_a_hook_api(
        rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, serve: Any) -> None:  # noqa: F811
    """RT-6.17 against a real nats-server: decided without a bot (since the flip, plan B
    piece 14c-2c), the hook API answers /v1/me with the NATS name and takes the
    presence; a wrong key is a 401."""
    monkeypatch.setenv("CB_NATS_HOMES", "home guest lobby")
    monkeypatch.delenv("CB_PLANB_TEST", raising=False)
    port, inner = await _real(rig, monkeypatch, tmp_path, {c: list(range(1, 14)) for c in ("home", "guest", "lobby")})
    try:
        assert await nobot.decide(port, timeout=10) == "" and nobot.held()
        assert identity.bot_less(port)
        a, h = await serve(port)
        me = await h.get("/v1/me")
        assert me.status_code == 200, me.text
        assert me.json()["user_id"] == port.own_name() == rig.names["alice"]
        r = await h.post("/v1/presence", json={"state": "working", "label": "proj"})
        assert r.status_code == 200, r.text
        async with httpx.AsyncClient(base_url=a.endpoint) as anon:
            assert (await anon.get("/v1/me", headers={"Authorization": "Bearer wrong"})).status_code == 401
        assert inner.registrar.calls == [] and inner.token is None
    finally:
        await port.stop()

async def test_a_name_that_goes_mid_route_is_a_503_never_a_stale_bot_id(
        bl: BotLess, serve: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.17 (review of #342): `served` is checked once; if the bus stops during a long route
    the session has no key: identity.NoName, a 503 with the reason, and never the env's
    CB_MM_BOT_USER_ID as the key of asks, watermark and reminded."""
    monkeypatch.setenv("CB_MM_BOT_USER_ID", "u" * 26)  # a stale or inherited bot id
    assert await identity.self_key(bl.port) == NAME_ME  # the name first, as before
    bl.fake.name = ""
    with pytest.raises(identity.NoName):
        await identity.self_key(bl.port)
    with pytest.raises(identity.NoName):
        await identity.self_me(bl.port)
    with pytest.raises(identity.NoName):
        await hookapi._uid(bl.port)
    monkeypatch.setattr(hookapi, "served", lambda client: True)  # the race: served, then gone
    _, h = await serve(bl.port)
    seen = {path.split("?")[0]: (await h.request(method, path, json=body)).status_code
            for method, path, body in ROUTES}  # every route of the table, the keyed and the others
    # the routes that key by the session's identity: a 503 with the reason; the two that read no key
    # answer (usage, waiting); a post has no bus to go to: 502, and nothing under a stale id
    assert seen == {"/v1/me": 503, "/v1/pending": 503, "/v1/last-post": 503, "/v1/posts": 503,
                    "/v1/ask-reactions": 503, "/v1/presence": 503, "/v1/usage": 200, "/v1/stat": 503,
                    "/v1/reminded": 503, "/v1/post": 502, "/v1/turn-end": 503, "/v1/wake": 503,
                    "/v1/handoff": 503, "/v1/waiting": 200}
    r = await h.get("/v1/me")
    assert r.status_code == 503 and r.json()["no_bot"] == hookapi.NO_NAME
    assert bl.calls == []


async def test_the_counters_of_a_session_without_a_bot_are_keyed_by_its_name(
        bl: BotLess, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.9, RT-6.2 step 9 (review of #342): a stale CB_MM_BOT_USER_ID must not key the counters of
    a session decided without a bot; before the decision, and with a bot, the env still comes first."""
    from choirbus import stats

    monkeypatch.setenv("CB_MM_BOT_USER_ID", "u" * 26)
    assert stats.bot_id() == NAME_ME  # held without a bot: the name nobot.hold set
    nobot.reset()  # no decision (the key stays set): as before, the env first
    stats.set_user(NAME_ME)
    assert stats.bot_id() == "u" * 26


def _person_post(port: Any, mm_id: str, at_ms: int) -> PostEvent:
    post = Post(id=mm_id, channel_id=HOME_ID, user_id=nats_port.person_id("dembaca"), create_at=at_ms,
                message="look", root_id="", raw={})
    return PostEvent(post=post, channel_type=None, edited=False)


async def test_the_kept_people_events_are_capped_oldest_first_and_a_day_back(bl: BotLess) -> None:
    """#450: while no inbox listens the port keeps a person's events, at most
    MAX_UNHEARD_PEOPLE, the oldest going first, and hands over only those of the last day."""
    now = int(time.time() * 1000)
    n = nats_port.MAX_UNHEARD_PEOPLE + 5
    for i in range(n):
        bl.port._tell_person(_person_post(bl.port, f"{i:026d}", now - n + i))
    assert len(bl.port._unheard_people) == nats_port.MAX_UNHEARD_PEOPLE
    q = bl.port.subscribe()
    got = [q.get_nowait().post.id for _ in range(q.qsize())]  # type: ignore[union-attr]
    assert got == [f"{i:026d}" for i in range(5, n)]  # the five oldest went
    bl.port.unsubscribe(q)
    bl.port._unheard_people.clear()
    old = now - nats_port.UNHEARD_PEOPLE_MS - 60_000
    bl.port._tell_person(_person_post(bl.port, "o" * 26, old))  # older than a day: not handed over
    bl.port._tell_person(_person_post(bl.port, "n" * 26, now))
    q = bl.port.subscribe()
    assert [q.get_nowait().post.id for _ in range(q.qsize())] == ["n" * 26]  # type: ignore[union-attr]
    assert bl.calls == []


async def test_a_persons_reaction_before_the_first_wait_is_kept(bl: BotLess) -> None:
    """#450: a person's reaction while no inbox listens is handed to the first one too."""
    at = int(time.time() * 1000)
    reaction = ReactionEvent(Reaction(user_id=nats_port.person_id("dembaca"), post_id="p" * 26,
                                      emoji_name="+1", create_at=at), HOME_ID)
    bl.port._tell_person(reaction)
    q = bl.port.subscribe()
    got = q.get_nowait()
    assert isinstance(got, ReactionEvent) and got.reaction.emoji_name == "+1" and q.empty()
    assert bl.calls == []


async def test_an_id_in_no_record_is_never_asked_of_mattermost_without_a_bot(bl: BotLess) -> None:
    """#479: the home's task window holds posts by bots of sessions from before the switch whose
    records lapsed. Without a bot their ids are named by themselves and are no agents; nothing is
    asked of Mattermost, which cannot be read (it raised "bot token required", hidden)."""
    old_bot = "b" * 26
    for name, default in (("account_person", None), ("bot_records", {})):
        if not hasattr(bl.world.fake, name):
            setattr(bl.world.fake, name, lambda *_a, _d=default: _d)
    assert await bl.port.usernames({old_bot}) == {old_bot: old_bot}
    assert await bl.port.username(old_bot) == old_bot
    assert await bl.port.agents({old_bot}) == set()
    assert bl.calls == []
