"""Gate 9 of the cutover checklist (docs/plan-b-piece-14.md section 3, ADR-014 "every piece
alike"): in a fully switched session - every plan B piece on in every channel, no Mattermost
bot - every MCP tool, every hook API route and every shell client makes zero Mattermost calls.

The session of a row is built as the cutover will run it: a real nats-server (MM_TEST_NATS=1,
CB_NATS_SERVER or on PATH, as the rig of test_natsbus.py) whose presence records carry every
piece for the home, the guest channel and the lobby, and a chat adapter that is the real
MattermostAdapter with its transport replaced: any method that would leave the process
records the attempt and raises exactly what the token-less adapter raises. A row is green
when its work reaches the adapter not at all; a row that still does is marked
``xfail(strict=True)`` naming the gate or the piece that removes the call, so the mark
fails the audit again when its gate lands and must be taken off. The sites the plan already
knows are in the XFAIL table; a row that reaches Mattermost outside it is a finding.

The bridge of the lab (req.history, req.file, req.header, req.permission) is scripted: it
answers every request with the smallest valid answer, so the NATS paths that ask it stay
green; what the bridge was asked is kept for the rows' positive assertions.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import inspect
import json
import os
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from test_natsbus import (
    _api, _consumer_specs, _free_port, _server_binary, until,
)
from test_planb_piece12 import Rig

from mattermost_ai_agent_bus import (
    asks, compose, files, hookapi, identity, lease, nobot, ownpost, server, stats,
)
from mattermost_ai_agent_bus.client import MattermostAdapter
from mattermost_ai_agent_bus.model import FileInfo
from mattermost_ai_agent_bus.nats_port import NatsPort
from mattermost_ai_agent_bus.natsbus import NatsSettings

HOME, GUEST, LOBBY = "home", "guest", "lobby"
CHANNELS = (HOME, GUEST, LOBBY)
# every piece on in every channel: planb.on reads this before any source (planb.py)
PIECES = "1,2,3,4,5,6,7,8,9,10,11,12,13"
HOME_ID, GUEST_ID, LOBBY_ID = "h" * 26, "g" * 26, "l" * 26
FILE_ID = "f" * 26
STATS_CHANNEL = "agents-stats"
ROOT = Path(__file__).resolve().parents[2]  # the repo, for bin/'s shell clients

# The shell clients of a session's shell: bin/'s token-free clients of the hook API.
SHELL: dict[str, list[str]] = {
    "mm-agent-post.sh": ["--kind", "RESULT", "audit row"],
    "mm-agent-poll.sh": ["--once"],
    "mm-agent-listen.sh": ["--until", str(int(time.time()) + 2)],
    "mm-agent-status.sh": ["idle", "audit"],
    "mm-agent-unread.sh": ["baseline"],
    "mm-agent-stats.sh": ["report", "--json"],
    "mm-agent-statusline.sh": ["--usage-only"],
}


# --- the chat of the audit: the real adapter, every wire call recorded and refused ------------


# What the audit leaves as the adapter's own: the local guards of a session without a bot
# (they raise or short-circuit without a request, exactly as at run time), the pure helpers
# and the reads from configuration. Everything else would leave the process with a token and
# is wrapped: the attempt is recorded, then the token-less adapter's own error is raised.
_LOCAL = frozenset({
    "from_env", "close", "session_end", "shutdown_sync", "keep_sync", "adopt_sync",
    "reap_stale_sessions", "trusted_humans", "with_links", "dm_partner", "attestations_url",
    "modes_url", "mandates_url", "debug_url", "forget_guests",
})


class AuditChat(MattermostAdapter):
    """Mattermost as the audit needs it: the real adapter - a session without a bot behaves
    byte for byte as at run time, the same local guards, the same errors - with every request
    that would leave the process recorded in `attempts` and refused with the error the
    token-less adapter raises (client.MattermostAdapter._auth_headers). A row fails when its
    work reaches Mattermost at all; `attempts` names the methods that did."""

    def __post_init__(self) -> None:
        super().__post_init__()
        self.attempts: list[str] = []

    def refused(self, name: str, async_: bool) -> Callable[..., Any]:
        if async_:
            async def fn(self: AuditChat, *args: Any, **kwargs: Any) -> Any:
                self.attempts.append(name)
                raise RuntimeError(self.no_bot or
                                   "bot token required (session_start or CB_MM_BOT_TOKEN)")
        else:
            def fn(self: AuditChat, *args: Any, **kwargs: Any) -> Any:
                self.attempts.append(name)
                raise RuntimeError(self.no_bot or
                                   "bot token required (session_start or CB_MM_BOT_TOKEN)")
        fn.__name__ = name
        return fn


for _name, _member in list(vars(MattermostAdapter).items()):
    if (_name.startswith("_") or _name in _LOCAL or isinstance(_member, property)
            or not callable(_member)):
        continue
    setattr(AuditChat, _name, AuditChat.refused(AuditChat, _name, inspect.iscoroutinefunction(_member)))


@pytest.fixture
async def rig(tmp_path: Path) -> Any:
    """test_natsbus's rig as test_planb_piece12 shapes it (a home, a guest, the lobby), with
    the STATS subject (RT-6.43) added to alice's publish rights: the lab's bridge publishes
    the bridge signal, the login service's records carry every piece."""
    if os.environ.get("MM_TEST_NATS") != "1":
        pytest.skip("MM_TEST_NATS=1 runs the tests against a real nats-server")
    binary = _server_binary()
    if not binary or not Path(binary).exists():
        pytest.fail("nats-server 2.15.3 not found: set CB_NATS_SERVER=<path> or put it on PATH")
    from nats.aio.client import Client as NatsClient

    from mattermost_ai_agent_bus.natsbus import agent_name
    from test_natsbus import BUS_STREAM, PRESENCE_STREAM
    from test_planb_piece12 import FakeLogin

    logins = {"alice": FakeLogin()}
    names = {"alice": agent_name("alice", logins["alice"].nkey().public_key)}
    admin_pw = os.urandom(8).hex()
    users = [f'{{user: admin, password: "{admin_pw}"}}']
    for w, lg in logins.items():
        n = names[w]
        pub = [f'"bus.ch.{c}.{n}", "presence.member.{c}.{n}"' for c in CHANNELS]
        users.append(f'{{nkey: "{lg.nkey().public_key}", permissions: {{publish: {{allow: [{", ".join(pub)}, '
                     f'"presence.crown.home.{n}", "bus.dm.*.{n}", "req.*.{n}", "stats.{n}", '
                     f'"presence.{w}.{n}"]}}, '
                     f'subscribe: {{allow: ["deliver.{n}.>"]}}}}}}')
    port = _free_port()
    conf = tmp_path / "nats.conf"
    conf.write_text(f'port: {port}\nhost: 127.0.0.1\njetstream {{ store_dir: "{tmp_path / "js"}" }}\n'
                    f'accounts {{ BUS {{ jetstream: enabled\n users: [{", ".join(users)}] }} }}\n')
    proc = subprocess.Popen([binary, "-c", str(conf)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    admin = NatsClient()
    try:
        url = f"nats://127.0.0.1:{port}"
        for _ in range(100):
            try:
                await admin.connect(url, user="admin", password=admin_pw, allow_reconnect=False)
                break
            except Exception:
                await asyncio.sleep(0.1)
        else:
            pytest.fail("nats-server did not start")
        for name, cfg in (("BUS", BUS_STREAM), ("PRESENCE", PRESENCE_STREAM)):
            await _api(admin, f"$JS.API.STREAM.CREATE.{name}", cfg)
        r = Rig(url, admin, names, logins)
        yield r
        for b in r.buses:
            await b.stop()
        await admin.close()
    finally:
        proc.terminate()
        proc.wait(10)


# --- the bridge of the lab: what the real bridge serves, scripted --------------------------------


@dataclass
class Bridge:
    """Answers every request the agent's NATS paths send (req.<kind>.<agent>) with the
    smallest valid answer, and keeps what was asked. A row may replace one kind's answer."""

    admin: Any
    asked: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    answers: dict[str, Callable[[dict[str, Any]], Any]] = field(default_factory=dict)
    data: bytes = b"the audit\n"
    sub: Any = None

    async def start(self) -> None:
        self.sub = await self.admin.subscribe("req.>", cb=self._on)

    async def stop(self) -> None:
        if self.sub is not None:
            await self.sub.unsubscribe()

    async def _send(self, agent: str, body: dict[str, Any], *answers: dict[str, Any]) -> None:
        for i, result in enumerate(answers):
            part = {"v": 1, "request": body["request"], "kind": body["kind"], "result": result,
                    "part": i + 1, "last": i == len(answers) - 1}
            await self.admin.publish(f"deliver.{agent}.req.{body['request']}", json.dumps(part).encode())

    async def _on(self, msg: Any) -> None:
        body = json.loads(msg.data)
        agent = msg.subject.split(".")[-1]
        payload = body.get("payload") or {}
        self.asked.append((body["kind"], dict(payload)))
        answer = self.answers.get(body["kind"], self._default)(payload)
        if isinstance(answer, dict):
            answer = [answer]
        await self._send(agent, body, *answer)

    def _default(self, payload: dict[str, Any]) -> Any:
        if payload.get("op") in ("put", "get"):  # the file kind: an upload or a fetch
            data = self.data
            if payload["op"] == "put":
                return ({"ok": True, "part": payload["part"]} if not payload.get("last")
                        else {"file_id": FILE_ID, "name": payload.get("name", "file"),
                              "size": payload.get("length", len(data))})
            return [{"v": 1, "id": payload.get("id"), "name": "note.txt", "extension": "txt",
                     "size": len(data), "mime_type": "text/plain", "post_id": "p" * 26,
                     "author": "u-person", "author_name": "person", "length": len(data),
                     "sha256": hashlib.sha256(data).hexdigest(), "kind": "text"},
                    {"data": base64.b64encode(data).decode("ascii")}]
        if "thread" in payload or "since" in payload:  # the history kind: nothing happened
            return {"v": 1, "channel": payload.get("channel", ""), "posts": []}
        if "line" in payload:  # the header kind: the bridge says it wrote the line
            return {"changed": True}
        if payload.get("op") == "prompt":  # the permission kind: the prompt's post id
            return {"post": "p" * 26}
        return {}


# --- the session of a row -------------------------------------------------------------------------


@dataclass
class Audit:
    """One fully switched session: the strict chat inside a NatsPort, the server wired to it,
    its hook API served on loopback, and the lab's bridge."""

    port: NatsPort
    chat: AuditChat
    bridge: Bridge
    api: hookapi.HookAPI
    http: httpx.AsyncClient

    @property
    def client(self) -> Any:
        return server._client

    async def call(self, method: str, path: str, *, query: dict[str, str] | None = None,
                   body: Any = None, raw: bytes | None = None) -> httpx.Response:
        content = raw if raw is not None else (json.dumps(body).encode() if body is not None else b"")
        return await self.http.request(method, path, params=query or {}, content=content)

    def shell(self, script: str, args: list[str]) -> subprocess.CompletedProcess[bytes]:
        """Run a shell client of this session against the row's hook API, in a process of its
        own (the hook API answers while the row waits)."""
        env = dict(os.environ)
        env.update(CB_BUS_ENDPOINT=self.api.endpoint, CB_BUS_KEY=self.api.key)
        return subprocess.run(["bash", str(ROOT / "bin" / script), *args], env=env,
                              capture_output=True, timeout=30, check=False)


@pytest.fixture
async def audit(rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """The fully switched session of one row, against a real nats-server whose records carry
    every piece for every channel. Nothing registers, no token exists, and any attempt to
    reach Mattermost lands in `chat.attempts`."""
    for name, value in (("CB_PLANB_TEST", PIECES), ("CB_NATS_HOMES", " ".join(CHANNELS)),
                        ("CB_MM_CHAT_URL", "https://chat.invalid"),
                        ("CB_MM_CHANNEL", LOBBY), ("CB_MM_TEAM", "agents"),
                        ("CB_RESPONSIBLE_HUMAN", "dembaca"), ("CB_TRUSTED_HUMANS", "dembaca"),
                        ("CB_MM_TRUSTED_HUMAN_USER_IDS", "u" * 26),
                        ("CB_MM_STATS_CHANNEL", STATS_CHANNEL)):
        monkeypatch.setenv(name, value)
    # The audit session is its own, not this harness's: the hook API's OpenCode session
    # check (hosted.client_session_refusal, RT-6.18 step 6) must not refuse its calls.
    monkeypatch.delenv("OPENCODE_SESSION_ID", raising=False)
    for name, value in (("STALE", ""), ("_client", None), ("_inbox", None), ("_client_named", True),
                        ("_adopt_tried", True), ("_roots_pending", False), ("_exit_handled", False)):
        monkeypatch.setattr(server, name, value)
    monkeypatch.setattr(stats, "_uid", "")
    monkeypatch.setattr(nobot, "CROWN_NEEDS_BOT", False)
    monkeypatch.setattr(stats, "final_nats", None)
    stats._unpublished.clear()
    server._hello.clear()

    # the lab's records: every piece in every channel, the directory's channel ids (piece 1),
    # and the bridge's signal naming piece 6 (asks, RT-6.42 step 7) - published once the
    # consumers exist, as consumers/manager.go shapes them, so the bus reads them at its start
    name = rig.names["alice"]
    for stream, cname, cfg in _consumer_specs(name, list(CHANNELS), {}):
        if cname.endswith("_presence"):
            cfg = {**cfg, "filter_subjects": [*cfg["filter_subjects"], *(f"presence.bridge.{c}.v1"
                                                                           for c in CHANNELS)]}
        await _api(rig.admin, f"$JS.API.CONSUMER.CREATE.{stream}.{cname}",
                   {"stream_name": stream, "config": cfg})
    for ch in CHANNELS:
        await rig.admin.publish(f"presence.planb.{ch}.v1", json.dumps(
            {"v": 1, "channel": ch, "pieces": list(range(1, 14))}).encode())
    await rig.admin.publish(f"presence.directory.{name}.v1", json.dumps(
        {"v": 1, "agent": name,
         "channels": {HOME: HOME_ID, GUEST: GUEST_ID, LOBBY: LOBBY_ID},
         "iat": 1, "exp": 2 ** 40}).encode())
    now = int(time.time())
    for ch in CHANNELS:
        await rig.admin.publish(f"presence.bridge.{ch}.v1", json.dumps(
            {"v": 1, "home": ch, "people": True, "iat": now, "exp": now + 3600,
             "pieces": [6]}).encode())
    await rig.admin.flush()
    bridge = Bridge(rig.admin)
    await bridge.start()

    chat = AuditChat(base_url="https://chat.invalid", token=None,
                     register_url="https://chat.invalid/register/v1/agents", team_name="agents",
                     channel_name=LOBBY, project_channel_name=HOME, guest_channel_names=(GUEST,))
    settings = NatsSettings(servers=(rig.url,), home=HOME, guests=(GUEST,), lobby=True,
                            lobby_channel=LOBBY)
    port = NatsPort(chat, settings, (HOME,), bus_options={"heartbeat_sec": 0.2})  # type: ignore[arg-type]
    port.bot_deferred = nobot.deferrable(port)
    assert port.bot_deferred
    lease.use_nats(HOME, port)
    server.wire_nats(port)
    nobot.hold(port)  # the decision of a fully switched session, before the start: no moment
    # of it runs with a bot's identity, and the channel reads take the directory's ids
    try:
        await asyncio.wait_for(port.start(rig.logins["alice"], owner="alice"), 20)
    except Exception:
        await bridge.stop()
        raise
    bus = port._bus
    assert bus is not None
    await until(lambda: bool(bus.synced), what="the presence replay")
    await until(lambda: 6 in bus.bridge_pieces(HOME), what="the bridge's signal")
    assert port.bot_needed() == ""  # the 14a predicate: this session needs no Mattermost bot
    nobot.hold(port)  # once the bus is up: the name keys the state (stats.set_user)
    client = compose.Remembered(port)  # type: ignore[arg-type]
    monkeypatch.setattr(server, "_client", client)
    compose._keep_state_key(client, port)  # piece 2: the kept state keyed by the NATS name
    api = hookapi.HookAPI(server._bus_client)
    await api.start(write_file=False)
    http = httpx.AsyncClient(base_url=api.endpoint,
                             headers={"Authorization": f"Bearer {api.key}",
                                      hookapi.CLIENT_HEADER: "audit-test"})
    # The presence card's _bot_name reads users/me and falls back to the configured name
    # (nats_port._bot_name; test_planb_piece14c2a.ALLOWED, piece 14c-2b): the one attempt the
    # start itself makes today. Everything else the start does must stay on NATS.
    assert chat.attempts in ([], ["get_me"]), chat.attempts
    chat.attempts.clear()
    try:
        yield Audit(port=port, chat=chat, bridge=bridge, api=api, http=http)
    finally:
        await http.aclose()
        await api.close()
        await port.stop()
        await bridge.stop()


# --- the rows ---------------------------------------------------------------------------------------


@dataclass
class Row:
    fn: Callable[[Audit], Any]
    # the adapter methods the row's *seeding* may reach; their gate is another row's
    allowed: frozenset[str] = frozenset()


ROWS: dict[str, Row] = {}


def row(name: str, allowed: frozenset[str] = frozenset()) -> Callable[[Any], Any]:
    def register(fn: Any) -> Any:
        ROWS[name] = Row(fn, allowed)
        return fn
    return register


async def _own_key(a: Audit) -> str:
    return await identity.self_key(a.client)


# -- the tools (server._tools(); the guard below fails when one has no row) -------------------------


@row("session_start")
async def _(a: Audit) -> None:
    out = json.loads(await server.session_start("audit"))
    assert out["registered"] is False and "no Mattermost bot" in out["no_bot"]


@row("session_end")
async def _(a: Audit) -> None:
    """Without a bot there is nothing to unregister: no Mattermost call (the adapter's own
    local guard raises the nobot text; the tool's graceful answer is piece 14c's)."""
    with pytest.raises(RuntimeError, match="no Mattermost bot"):
        await server.session_end()


@row("bus_info")
async def _(a: Audit) -> None:
    out = json.loads(await server.bus_info())
    assert out["on_bus"] is True and out["bot"] is None and out["home"] == HOME


@row("announce")
async def _(a: Audit) -> None:
    await server.announce(project="ai-agent-bus", task="gate 9: the audit test",
                          model="OpenCode · GLM 5.3", capabilities="audit")


@row("get_me")
async def _(a: Audit) -> None:
    out = json.loads(await server.get_me())
    assert out["id"] == identity.nats_name(a.client) and out["username"]


@row("post_message")
async def _(a: Audit) -> None:
    out = json.loads(await server.post_message(message="`RESULT` · the audit row"))
    assert out["id"]


@row("reply_in_thread")
async def _(a: Audit) -> None:
    root = json.loads(await server.post_message(message="`TASK` · the audit row"))["id"]
    out = json.loads(await server.reply_in_thread(root_id=root, message="`ACK` · the audit row"))
    assert out["id"] and out["root_id"] == root


@row("attach")
async def _(a: Audit) -> None:
    out = json.loads(await server.attach_text(name="note.txt", text="the audit"))
    assert out["file_id"] == FILE_ID


@row("ask_human")
async def _(a: Audit) -> None:
    await server.ask_human(need="the audit's test ask", answers=["go", "no-go"])


@row("resolve_ask", allowed=frozenset({"get_channel"}))
async def _(a: Audit) -> None:
    """The seeding ask's slim output resolves the channel name (the finding the ask_human row
    tracks); resolving itself - the ✅ reaction over NATS, the asks state - stays on NATS."""
    await server.ask_human(need="the ask the audit resolves", answers=["go", "no-go"])  # seeding
    pid = asks.open_asks(await _own_key(a))[0]
    out = await server.resolve_ask(post_id=pid, note="the audit")
    assert json.loads(out)["was_open"] is True


@row("coordinator")
async def _(a: Audit) -> None:
    for action in ("who", "tasks", "roster"):
        json.loads(await server.coordinator(action=action))


@row("get_thread")
async def _(a: Audit) -> None:
    root = json.loads(await server.post_message(message="`RESULT` · the audit row"))["id"]
    get_thread_out = json.loads(await server.get_thread(post_id=root))
    assert len(get_thread_out["posts"]) == 1  # the root itself, no replies


@row("get_file")
async def _(a: Audit) -> None:
    fid = json.loads(await server.attach_text(name="note.txt", text="the audit"))["file_id"]
    files.saw([FileInfo(id=fid, name="note.txt", extension="txt", size=10)], HOME_ID)
    out = await server.get_file(file_id=fid)
    assert out and json.loads(out[0])["id"] == fid


@row("get_file_unknown_id")
async def _(a: Audit) -> None:
    """A file id no seen post named: gate 3's case, today still today's Mattermost path."""
    await server.get_file(file_id=FILE_ID)


@row("list_recent")
async def _(a: Audit) -> None:
    rows = json.loads(await server.list_recent())
    assert isinstance(rows, list)


@row("wait_for_events")
async def _(a: Audit) -> None:
    events = json.loads(await server.wait_for_events(timeout_sec=1))
    assert isinstance(events, list)
    inbox = server._inbox
    assert inbox is not None and inbox.connected  # over NATS: no Mattermost WebSocket


@row("stats_report")
async def _(a: Audit) -> None:
    out = json.loads(await server.stats_report())
    assert isinstance(out, dict)


# -- the exit work: the BYE and the last STATS part (plan B pieces 4, 7 and 13) ----------------------


@row("exit")
async def _(a: Audit) -> None:
    await server.announce(project="ai-agent-bus", task="gate 9", model="OpenCode · GLM 5.3")
    await server._final_stats_on_nats()
    assert stats.final_nats == "published"  # piece 13: the last part on NATS
    server._cleanup_on_exit()
    assert ownpost.bye_sync(a.client, a.client.bot_id) == "BYE posted"  # gate 4: over NATS too


# -- the hook API (hookapi._ROUTES; the guard below fails when one has no row) -----------------------


@row("hook_me")
async def _(a: Audit) -> None:
    r = await a.call("GET", "/v1/me")
    assert r.status_code == 200 and r.json()["user_id"] == identity.nats_name(a.client)


@row("hook_pending")
async def _(a: Audit) -> None:
    r = await a.call("GET", "/v1/pending", query={"detail": "1"})
    assert r.status_code == 200


@row("hook_last_post")
async def _(a: Audit) -> None:
    r = await a.call("GET", "/v1/last-post", query={"unanswered": "1"})
    assert r.status_code == 200


@row("hook_stats_lines")
async def _(a: Audit) -> None:
    r = await a.call("GET", "/v1/stats-lines")
    assert r.status_code == 200 and r.json()["channel"] == STATS_CHANNEL


@row("hook_posts")
async def _(a: Audit) -> None:
    r = await a.call("GET", "/v1/posts", query={"since": str(int(time.time() * 1000) - 60_000)})
    assert r.status_code == 200


@row("hook_ask_reactions")
async def _(a: Audit) -> None:
    r = await a.call("GET", "/v1/ask-reactions")
    assert r.status_code == 200


@row("hook_presence")
async def _(a: Audit) -> None:
    r = await a.call("POST", "/v1/presence", body={"state": "idle", "label": "audit"})
    assert r.status_code == 200


@row("hook_usage")
async def _(a: Audit) -> None:
    r = await a.call("POST", "/v1/usage", body={"lines_in": 1, "lines_out": 2, "chars_in": 10,
                                                "chars_out": 20})
    assert r.status_code == 200


@row("hook_stat")
async def _(a: Audit) -> None:
    r = await a.call("POST", "/v1/stat", body={"k": "turn"})
    assert r.status_code == 200


@row("hook_reminded")
async def _(a: Audit) -> None:
    r = await a.call("POST", "/v1/reminded", body={"post_ids": []})
    assert r.status_code == 200


@row("hook_post")
async def _(a: Audit) -> None:
    r = await a.call("POST", "/v1/post", body={"message": "`RESULT` · the audit row",
                                              "channel_id": "", "channel_name": "", "root_id": "",
                                              "to": "", "kind": "RESULT"})
    assert r.status_code == 200


@row("hook_reply")
async def _(a: Audit) -> None:
    root = json.loads(await server.post_message(message="`TASK` · the audit row"))["id"]
    r = await a.call("POST", "/v1/reply", body={"root_id": root, "message": "`ACK` · the audit row",
                                                "kind": "ACK"})
    assert r.status_code == 200


@row("hook_files")
async def _(a: Audit) -> None:
    r = await a.call("POST", "/v1/files", query={"name": "note.txt", "channel": HOME},
                     raw=b"the audit")
    assert r.status_code == 200


@row("hook_turn_end")
async def _(a: Audit) -> None:
    r = await a.call("GET", "/v1/turn-end")
    assert r.status_code == 200


@row("hook_wake")
async def _(a: Audit) -> None:
    r = await a.call("GET", "/v1/wake", query={"wait": "0"})
    assert r.status_code == 200


@row("hook_handoff")
async def _(a: Audit) -> None:
    r = await a.call("GET", "/v1/handoff", query={"runtime": "claude-code"})
    assert r.status_code == 200


@row("hook_instructions")
async def _(a: Audit) -> None:
    r = await a.call("GET", "/v1/instructions")
    assert r.status_code == 200


@row("hook_login")
async def _(a: Audit) -> None:
    r = await a.call("GET", "/v1/login")
    assert r.status_code in (200, 404, 409)


@row("hook_login_shown")
async def _(a: Audit) -> None:
    r = await a.call("POST", "/v1/login/shown", body={})
    assert r.status_code in (200, 404, 409)


@row("hook_waiting")
async def _(a: Audit) -> None:
    r = await a.call("POST", "/v1/waiting", body={"who": "audit"})
    assert r.status_code == 200


# -- the shell clients (bin/, the token-free clients of the hook API) -------------------------------


@row("shell_post")
async def _(a: Audit) -> None:
    out = await asyncio.to_thread(a.shell, "mm-agent-post.sh", SHELL["mm-agent-post.sh"])
    assert out.returncode == 0, out.stderr


@row("shell_poll")
async def _(a: Audit) -> None:
    out = await asyncio.to_thread(a.shell, "mm-agent-poll.sh", SHELL["mm-agent-poll.sh"])
    assert out.returncode == 0, out.stderr


@row("shell_listen")
async def _(a: Audit) -> None:
    """The listen window stays green even while the hook API refuses a session without a bot
    (piece 14c-2b): the script polls with the routes it has and exits 0 when they answer
    nothing - the row turns red only if a call ever reaches Mattermost."""
    out = await asyncio.to_thread(a.shell, "mm-agent-listen.sh", SHELL["mm-agent-listen.sh"])
    assert out.returncode == 0, out.stderr


@row("shell_status")
async def _(a: Audit) -> None:
    out = await asyncio.to_thread(a.shell, "mm-agent-status.sh", SHELL["mm-agent-status.sh"])
    assert out.returncode == 0, out.stderr


@row("shell_unread")
async def _(a: Audit) -> None:
    out = await asyncio.to_thread(a.shell, "mm-agent-unread.sh", SHELL["mm-agent-unread.sh"])
    assert out.returncode == 0, out.stderr


@row("shell_stats")
async def _(a: Audit) -> None:
    out = await asyncio.to_thread(a.shell, "mm-agent-stats.sh", SHELL["mm-agent-stats.sh"])
    assert out.returncode == 0, out.stderr


@row("shell_statusline")
async def _(a: Audit) -> None:
    out = await asyncio.to_thread(a.shell, "mm-agent-statusline.sh", SHELL["mm-agent-statusline.sh"])
    assert out.returncode == 0, out.stderr


# --- the marks: every row green, or red naming the gate that removes it ------------------------------

# The known sites, each with the gate or piece that removes the call; the reasons name the
# site so the row can be taken off when its gate lands (strict: an xfail that goes green
# fails the audit, so its mark is never forgotten).
_HOOK_API = ("piece 14c-2b (#342): the hook API serves a session without a bot only after it; "
             "on main every route but instructions, login and login/shown answers 503 first")
_HOME_NAME = ("audit finding of this PR: the NATS side resolves the home's own name and id over "
              "Mattermost - slim._names' get_channel (slim.py:179, nats_port.get_channel:1065), "
              "watched_channel_ids' get_channel_id of the home (homes.py:27, nats_port:1060) and "
              "guest_channel_ids' inner read even without a bot (nats_port.py:1086); a fix serves "
              "the home's directory record as piece 12 does the guests'")

XFAIL: dict[str, str] = {
    # tools
    "bus_info": ("piece 14c-2b: bus_info's users/me read (server.py:1163, "
                 "test_planb_piece14c2a.ALLOWED); after it the ask-mode, mandate and debug "
                 "reads are gate 6"),
    "announce": _HOME_NAME,
    "post_message": _HOME_NAME,
    "reply_in_thread": _HOME_NAME,
    "attach": _HOME_NAME,
    "ask_human": _HOME_NAME,
    "get_thread": _HOME_NAME,
    "get_file": _HOME_NAME,
    "wait_for_events": ("gate 5: the inbox's backfill at connect still reads Mattermost "
                        "(websocket_inbox._backfill -> unread.after: account_created, "
                        "member_channels); the WebSocket itself is already not opened"),
    "stats_report": ("gate 7: the STATS read (stats.read_lines -> join_channel) still runs "
                     "before the refusal; decided: no STATS read at all, the console's stats "
                     "page replaces it"),
    "exit": ("gate 4 (#342): the BYE still goes through ownpost.bye_sync's post_sync "
             "(ownpost.py:190) and is not posted at all without a bot; #342 posts it over NATS"),
    # the hook API
    "hook_me": _HOOK_API,
    "hook_pending": _HOOK_API,
    "hook_last_post": _HOOK_API,
    "hook_stats_lines": _HOOK_API,
    "hook_posts": _HOOK_API,
    "hook_ask_reactions": _HOOK_API,
    "hook_presence": _HOOK_API,
    "hook_usage": _HOOK_API,
    "hook_stat": _HOOK_API,
    "hook_reminded": _HOOK_API,
    "hook_post": _HOOK_API,
    "hook_reply": _HOOK_API,
    "hook_files": _HOOK_API,
    "hook_turn_end": _HOOK_API,
    "hook_wake": _HOOK_API,
    "hook_handoff": _HOOK_API,
    "hook_waiting": _HOOK_API,
    # the shell clients (the hook API's 503 fails them until #342 lands)
    "shell_post": _HOOK_API,
    "shell_poll": _HOOK_API,
    "shell_status": _HOOK_API,
    "shell_stats": _HOOK_API,
}


def _params() -> list[Any]:
    return [pytest.param(name, marks=[pytest.mark.xfail(reason=why, strict=True)])
            if (why := XFAIL.get(name)) else pytest.param(name)
            for name in ROWS]


@pytest.mark.parametrize("row_name", _params())
async def test_a_fully_switched_session_makes_zero_mattermost_calls(audit: Any,
                                                                   row_name: str) -> None:
    """Gate 9: the row runs its tool, route or client; green when no adapter method was
    reached, xfail (strict) while its gate is open."""
    r = ROWS[row_name]
    result = r.fn(audit)
    if asyncio.iscoroutine(result):
        await result
    reached = set(audit.chat.attempts)
    assert reached <= set(r.allowed), (
        f"row {row_name} reached Mattermost: {sorted(reached - set(r.allowed))}"
        + (f" (allowed as seeding: {sorted(r.allowed)})" if r.allowed else ""))


# --- the guards: every tool, route and shell client has a row ---------------------------------------


def test_every_tool_has_a_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """A new tool fails this until the audit has a row for it (the attach tool is registered
    under its tool name, "attach"); a removed tool leaves a stale row behind."""
    monkeypatch.setattr(server, "HOST_MANAGED", False)
    monkeypatch.setattr(server, "UNAVAILABLE", False)
    monkeypatch.setattr(server, "PUSH", False)
    tools = {fn.__name__ for fn in server._tools()}
    rows = {name for name in ROWS if not name.startswith(("hook_", "shell_"))}
    missing = sorted(t for t in tools if t not in rows and not (t == "attach_text" and "attach" in rows))
    assert not missing, f"tools without an audit row: {missing}"


def test_every_hook_api_route_has_a_row() -> None:
    """A new hook API route fails this until the audit has a row for it (the row is named
    after the route's path, not its function)."""
    have = {f"hook_{path.removeprefix('/v1/').replace('/', '_').replace('-', '_')}"
            for _, path in hookapi._ROUTES}
    rows = {name for name in ROWS if name.startswith("hook_")}
    missing = sorted(have - rows)
    assert not missing, f"hook API routes without an audit row: {missing}"


def test_every_shell_client_has_a_row() -> None:
    """The audit's shell rows and bin/'s token-free clients must agree."""
    rows = {name for name in ROWS if name.startswith("shell_")}
    expect = {f"shell_{s.removesuffix('.sh').removeprefix('mm-agent-')}" for s in SHELL}
    assert rows == expect, "the audit's shell rows and bin/'s token-free clients must agree"
