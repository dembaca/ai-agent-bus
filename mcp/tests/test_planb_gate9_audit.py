"""Gate 9 of the cutover checklist (docs/plan-b-piece-14.md section 3, ADR-014 "every piece
alike"): in a fully switched session - every plan B piece on in every channel, no Mattermost
bot - every MCP tool, every hook API route and every shell client makes zero Mattermost calls.

The session of a row is the state after the flip (plan B piece 14c-2c, which deleted
`nobot.CROWN_NEEDS_BOT`, so `nobot.hold` is a decision the session may take): a real nats-server
(CB_TEST_NATS=1, CB_NATS_SERVER or on PATH, as the rig of test_natsbus.py) whose presence
records carry every piece for the home, the guest channel and the lobby, and a chat side that
is the real MattermostAdapter - any method that would leave the process records the attempt
and raises what the token-less adapter raises - behind two wire guards: every httpx request
to the chat URL and the WebSocket dial are recorded and refused, so a path that bypasses the
adapter's own methods (adopt_sync, the stale-session reap, a WebSocket) cannot pass unheard.

Every row asserts `sorted(attempts) == KNOWN[row]` - the adapter methods (and wire requests)
the row's work still reaches today, each naming the gate or piece that removes them - or, for
a green row, that nothing was reached at all. The shell clients run as their own processes
against a local recording chat server, so their direct api/v4 paths fail their rows too. When
a gate lands, its rows fail with the exact difference and the KNOWN entry comes off; a new
site fails its row at once. Guard tests keep the rows in step with `server._tools()`,
`hookapi._ROUTES` and the shell clients of `cli/`.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import inspect
import json
import os
import subprocess
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from test_natsbus import (
    _api,
    _consumer_specs,
    _free_port,
    _server_binary,
    live_nats,
    until,
)
from test_planb_piece12 import Rig

from choirbus import (
    a2a,
    asks,
    attach,
    compose,
    files,
    hookapi,
    identity,
    lease,
    mandate,
    mattermost_ws,
    nobot,
    ownpost,
    server,
    stats,
)
from choirbus.client import MattermostAdapter
from choirbus.model import FileInfo
from choirbus.nats_port import NatsPort
from choirbus.natsbus import Message, NatsSettings, encode

HOME, GUEST, LOBBY = "home", "guest", "lobby"
CHANNELS = (HOME, GUEST, LOBBY)
# every piece on in every channel: planb.on reads this before any source (planb.py)
PIECES = "1,2,3,4,5,6,7,8,9,10,11,12,13"
HOME_ID, GUEST_ID, LOBBY_ID = "h" * 26, "g" * 26, "l" * 26
FILE_ID, OTHER_FILE_ID = "f" * 26, "z" * 26
OTHER_AGENT = "m" * 25  # another agent's NATS name, for the hand_over row
STATS_CHANNEL = "agents-stats"
CHAT = "https://chat.invalid"
ROOT = Path(__file__).resolve().parents[2]  # the repo, for cli/'s shell clients

# The shell clients of a session's shell, derived from cli/'s scripts (the guard below fails
# when one appears without a row, or a row goes stale): the token-free clients of the hook API
# (cb_bus) and the one baseline client that reads Mattermost directly (cb_api). lib defines
# the helpers; the sweep is the registration side, which goes with the shutdown.
SHELL_EXCLUDE = frozenset(
    {"choirbus-lib.sh", "choirbus-sweep.sh"}
)


def shell_clients() -> list[str]:
    """cli/'s shell clients a session's shell runs: the cb_bus and cb_api users, minus lib
    itself and the registration side's scripts."""
    out = []
    for path in sorted((ROOT / "cli").glob("choirbus-*.sh")):
        text = path.read_text()
        if (
            "cb_bus " in text or "cb_bus(" in text or "cb_api " in text
        ) and path.name not in SHELL_EXCLUDE:
            out.append(path.name)
    return out


# --- the chat of the audit: the real adapter, every wire call recorded and refused ------------


# What the audit leaves as the adapter's own: the local guards of a session without a bot
# (they raise or short-circuit without a request, exactly as at run time: session_end's
# nobot text, shutdown and keep without a token), the pure helpers and the reads from
# configuration. Everything else would leave the process with a token and is wrapped: the
# attempt is recorded, then the token-less adapter's own error is raised. adopt_sync and
# reap_stale_sessions stay real (their own httpx clients are caught by the wire guard below,
# so their session-file reads run as at a real start).
_LOCAL = frozenset(
    {
        "from_env",
        "close",
        "session_end",
        "shutdown_sync",
        "keep_sync",
        "adopt_sync",
        "reap_stale_sessions",
        "trusted_humans",
        "with_links",
        "dm_partner",
        "attestations_url",
        "modes_url",
        "mandates_url",
        "debug_url",
        "forget_guests",
    }
)


class AuditChat(MattermostAdapter):
    """Mattermost as the audit needs it: the real adapter - a session without a bot behaves
    byte for byte as at run time, the same local guards, the same errors - with every request
    that would leave the process recorded in `attempts` and refused with the error the
    token-less adapter raises (client.MattermostAdapter._auth_headers). A row fails when its
    work reaches Mattermost at all; `attempts` names the methods and wire requests that did."""

    def __post_init__(self) -> None:
        super().__post_init__()
        self.attempts: list[str] = []

    def refused(self, name: str, async_: bool) -> Callable[..., Any]:
        if async_:

            async def fn(self: AuditChat, *args: Any, **kwargs: Any) -> Any:
                self.attempts.append(name)
                raise RuntimeError(
                    self.no_bot
                    or "bot token required (outside a corral sandbox: session_start or CB_MM_BOT_TOKEN)"
                )
        else:

            def fn(self: AuditChat, *args: Any, **kwargs: Any) -> Any:
                self.attempts.append(name)
                raise RuntimeError(
                    self.no_bot
                    or "bot token required (outside a corral sandbox: session_start or CB_MM_BOT_TOKEN)"
                )

        fn.__name__ = name
        return fn


for _name, _member in list(vars(MattermostAdapter).items()):
    if (
        _name.startswith("_")
        or _name in _LOCAL
        or isinstance(_member, property)
        or not callable(_member)
    ):
        continue
    setattr(
        AuditChat,
        _name,
        AuditChat.refused(AuditChat, _name, inspect.iscoroutinefunction(_member)),
    )


@pytest.fixture
async def rig(tmp_path: Path, request: pytest.FixtureRequest) -> Any:
    """test_natsbus's rig as test_planb_piece12 shapes it (a home, a guest, the lobby), with
    the STATS subject (RT-6.43) added to alice's publish rights: the audit's rows publish
    their own presence, crown and STATS on it. A test may ask for more agents (indirect
    parametrization, worker -> owner: test_planb_flip_nats.py), each with the same rights."""
    if not live_nats():
        pytest.skip("CB_TEST_NATS=1 runs the tests against a real nats-server")
    binary = _server_binary()
    if not binary or not Path(binary).exists():
        pytest.fail(
            "nats-server 2.15.3 not found: set CB_NATS_SERVER=<path> or put it on PATH"
        )
    from nats.aio.client import Client as NatsClient

    from choirbus.natsbus import agent_name
    from test_natsbus import BUS_STREAM, PRESENCE_STREAM
    from test_planb_piece12 import FakeLogin

    owners: dict[str, str] = getattr(request, "param", None) or {"alice": "alice"}
    logins = {w: FakeLogin() for w in owners}
    names = {w: agent_name(owners[w], lg.nkey().public_key) for w, lg in logins.items()}
    admin_pw = os.urandom(8).hex()
    users = [f'{{user: admin, password: "{admin_pw}"}}']
    for w, lg in logins.items():
        n = names[w]
        pub = [f'"bus.ch.{c}.{n}", "presence.member.{c}.{n}"' for c in CHANNELS]
        users.append(
            f'{{nkey: "{lg.nkey().public_key}", permissions: {{publish: {{allow: [{", ".join(pub)}, '
            f'"presence.crown.home.{n}", "bus.dm.*.{n}", "req.*.{n}", "stats.{n}", '
            f'"presence.{owners[w]}.{n}"]}}, '
            f'subscribe: {{allow: ["deliver.{n}.>"]}}}}}}'
        )
    port = _free_port()
    conf = tmp_path / "nats.conf"
    conf.write_text(
        f'port: {port}\nhost: 127.0.0.1\njetstream {{ store_dir: "{tmp_path / "js"}" }}\n'
        f"accounts {{ BUS {{ jetstream: enabled\n users: [{', '.join(users)}] }} }}\n"
    )
    proc = subprocess.Popen(
        [binary, "-c", str(conf)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    admin = NatsClient()
    try:
        url = f"nats://127.0.0.1:{port}"
        for _ in range(100):
            try:
                await admin.connect(
                    url, user="admin", password=admin_pw, allow_reconnect=False
                )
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

    async def _send(
        self, agent: str, body: dict[str, Any], *answers: dict[str, Any]
    ) -> None:
        for i, result in enumerate(answers):
            part = {
                "v": 1,
                "request": body["request"],
                "kind": body["kind"],
                "result": result,
                "part": i + 1,
                "last": i == len(answers) - 1,
            }
            await self.admin.publish(
                f"deliver.{agent}.req.{body['request']}", json.dumps(part).encode()
            )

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
        if payload.get("op") == "copy":  # the file kind: a post's files attached (#411)
            return {"post_id": "c" * 26, "attached": [FILE_ID], "refused": [], "pending": False}
        if payload.get("op") in ("put", "get"):  # the file kind: an upload or a fetch
            data = self.data
            if payload["op"] == "put":
                return (
                    {"ok": True, "part": payload["part"]}
                    if not payload.get("last")
                    else {
                        "file_id": FILE_ID,
                        "name": payload.get("name", "file"),
                        "size": payload.get("length", len(data)),
                    }
                )
            return [
                {
                    "v": 1,
                    "id": payload.get("id"),
                    "name": "note.txt",
                    "extension": "txt",
                    "size": len(data),
                    "mime_type": "text/plain",
                    "post_id": "p" * 26,
                    "author": "u-person",
                    "author_name": "person",
                    "length": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "kind": "text",
                },
                {"data": base64.b64encode(data).decode("ascii")},
            ]
        if (
            "thread" in payload or "since" in payload
        ):  # the history kind: nothing happened
            return {"v": 1, "channel": payload.get("channel", ""), "posts": []}
        if "line" in payload:  # the header kind: the bridge says it wrote the line
            return {"changed": True}
        if payload.get("op") == "prompt":  # the permission kind: the prompt's post id
            return {"post": "p" * 26}
        if set(payload) == {"to", "text", "props"}:
            # the dm kind, exactly {to, text, props} (#461): the post and the direct channel
            return {"v": 1, "post": "p" * 26, "channel": "d" * 26}
        return {}


# --- the session of a row -------------------------------------------------------------------------


@dataclass
class Audit:
    """One fully switched session: the strict chat inside a NatsPort, the server wired to it,
    its hook API served on loopback, the lab's bridge, and the recording chat server the shell
    clients' own processes would talk to (`direct` names what reached it)."""

    port: NatsPort
    chat: AuditChat
    bridge: Bridge
    api: hookapi.HookAPI
    http: httpx.AsyncClient
    direct: list[str]
    started: list[str]  # the attempts the start itself made (piece 14c-2b's row)

    @property
    def client(self) -> Any:
        return server._client

    async def call(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, str] | None = None,
        body: Any = None,
        raw: bytes | None = None,
    ) -> httpx.Response:
        content = (
            raw
            if raw is not None
            else (json.dumps(body).encode() if body is not None else b"")
        )
        r = await self.http.request(method, path, params=query or {}, content=content)
        return r

    def shell(self, script: str, args: list[str]) -> subprocess.CompletedProcess[bytes]:
        """Run a shell client of this session in a process of its own: the hook API on
        loopback answers (the row's event loop stays live), and every request to the chat -
        the hook API's 503 makes some clients try Mattermost directly - lands on the
        recording server and fails the row."""
        env = dict(os.environ)
        env.update(CB_BUS_ENDPOINT=self.api.endpoint, CB_BUS_KEY=self.api.key)
        return subprocess.run(
            ["bash", str(ROOT / "cli" / script), *args],
            env=env,
            capture_output=True,
            timeout=60,
            check=False,
        )


async def _record_chat(
    audit_direct: list[str], reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    """One request of a shell client to the recording chat server: the path is kept (the
    row fails on it), the answer is a bare 401."""
    try:
        line = await asyncio.wait_for(reader.readline(), 10)
        method, path = line.decode("latin1").split(" ")[0:2]
        audit_direct.append(f"{method} {path}")
        while await asyncio.wait_for(reader.readline(), 10) not in (
            b"\r\n",
            b"\n",
            b"",
        ):
            pass
        body = b'{"error": "the audit refuses every Mattermost request"}'
        writer.write(
            f"HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
            + body
        )
        await writer.drain()
    except (OSError, asyncio.TimeoutError, ValueError):
        pass
    finally:
        try:
            writer.close()
        except OSError:
            pass


@pytest.fixture
async def audit(rig: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """The fully switched session of one row, against a real nats-server whose records carry
    every piece for every channel. Nothing registers, no token exists, and any attempt to
    reach Mattermost lands in `chat.attempts` (adapter methods, wire requests) or `direct`
    (a shell client's own process)."""
    async with switched(rig, monkeypatch) as a:
        yield a


@contextlib.asynccontextmanager
async def switched(
    rig: Any,
    monkeypatch: pytest.MonkeyPatch,
    who: str = "alice",
    owner: str = "alice",
    before_start: Callable[[str], Awaitable[None]] | None = None,
    filters: tuple[str, ...] = (),
) -> AsyncIterator[Audit]:
    """`audit`'s session, as `who` (a login of the rig) of `owner`: `filters` are added to its
    presence consumer, and `before_start` runs with the agent's name once its consumers exist,
    before its bus starts (test_planb_flip_nats.py adds what its rows read). One at a time:
    the server's module state is the session's."""
    for name, value in (
        ("CB_PLANB_TEST", PIECES),
        ("CB_NATS_HOMES", " ".join(CHANNELS)),
        ("CB_MM_CHAT_URL", CHAT),
        ("CB_MM_CHANNEL", LOBBY),
        ("CB_MM_TEAM", "agents"),
        ("CB_RESPONSIBLE_HUMAN", "dembaca"),
        ("CB_TRUSTED_HUMANS", "dembaca"),
        ("CB_MM_TRUSTED_HUMAN_USER_IDS", "u" * 26),
        ("CB_MM_STATS_CHANNEL", STATS_CHANNEL),
    ):
        monkeypatch.setenv(name, value)
    # The audit session is its own, not this harness's: the hook API's OpenCode session
    # check (hosted.client_session_refusal, RT-6.18 step 6) must not refuse its calls.
    monkeypatch.delenv("OPENCODE_SESSION_ID", raising=False)
    for name, value in (
        ("STALE", ""),
        ("_client", None),
        ("_inbox", None),
        ("_client_named", True),
        ("_adopt_tried", False),
        ("_roots_pending", False),
        ("_exit_handled", False),
    ):
        monkeypatch.setattr(server, name, value)
    monkeypatch.setattr(stats, "_uid", "")
    monkeypatch.setattr(stats, "final_nats", None)
    stats._unpublished.clear()
    server._hello.clear()
    # Module state no other fixture resets: the file ids a seen post named and the uploads
    # still owed (the unknown-id row would take the NATS path on another row's id else).
    files._seen.clear()
    attach._pending.clear()

    # the lab's records: every piece in every channel, the directory's channel ids (piece 1),
    # and the bridge's signal naming piece 6 (asks, RT-6.42 step 7) - published once the
    # consumers exist, as consumers/manager.go shapes them, so the bus reads them at its start
    name = rig.names[who]
    for stream, cname, cfg in _consumer_specs(name, list(CHANNELS), {}):
        if cname.endswith("_presence"):
            cfg = {
                **cfg,
                "filter_subjects": [
                    *cfg["filter_subjects"],
                    *(f"presence.bridge.{c}.v1" for c in CHANNELS),
                    *filters,
                ],
            }
        await _api(
            rig.admin,
            f"$JS.API.CONSUMER.CREATE.{stream}.{cname}",
            {"stream_name": stream, "config": cfg},
        )
    for ch in CHANNELS:
        await rig.admin.publish(
            f"presence.planb.{ch}.v1",
            json.dumps({"v": 1, "channel": ch, "pieces": list(range(1, 14))}).encode(),
        )
    await rig.admin.publish(
        f"presence.directory.{name}.v1",
        json.dumps(
            {
                "v": 1,
                "agent": name,
                "channels": {HOME: HOME_ID, GUEST: GUEST_ID, LOBBY: LOBBY_ID},
                "iat": 1,
                "exp": 2**40,
            }
        ).encode(),
    )
    now = int(time.time())
    for ch in CHANNELS:
        await rig.admin.publish(
            f"presence.bridge.{ch}.v1",
            json.dumps(
                {
                    "v": 1,
                    "home": ch,
                    "people": True,
                    "iat": now,
                    "exp": now + 3600,
                    "pieces": [6, 8],  # asks, and files (#411: a post with files)
                }
            ).encode(),
        )
    await rig.admin.flush()
    if before_start is not None:
        await before_start(name)
    bridge = Bridge(rig.admin)
    await bridge.start()

    chat = AuditChat(
        base_url=CHAT,
        token=None,
        register_url=f"{CHAT}/register/v1/agents",
        team_name="agents",
        channel_name=LOBBY,
        project_channel_name=HOME,
        guest_channel_names=(GUEST,),
    )
    direct: list[str] = []
    rec_server = await asyncio.start_server(
        lambda r, w: _record_chat(direct, r, w), "127.0.0.1", 0
    )
    rec_port = rec_server.sockets[0].getsockname()[1]

    # The wire guards: every httpx request to the chat (the adapter's own client, the sync
    # clients of adopt_sync and the stale-session reap, a shell client that ran in-process)
    # and the WebSocket dial are recorded and refused, whatever path built them.
    refused_urls = (CHAT, f"http://127.0.0.1:{rec_port}")
    sync_send, asend_send = httpx.Client.send, httpx.AsyncClient.send

    def _wire(request: Any) -> bool:
        return any(str(request.url).startswith(u) for u in refused_urls)

    def send(self: httpx.Client, request: Any, *args: Any, **kwargs: Any) -> Any:
        if _wire(request):
            chat.attempts.append(f"wire:{request.method} {request.url.path}")
            raise httpx.ConnectError("the audit refuses every Mattermost request")
        return sync_send(self, request, *args, **kwargs)

    async def async_send(
        self: httpx.AsyncClient, request: Any, *args: Any, **kwargs: Any
    ) -> Any:
        if _wire(request):
            chat.attempts.append(f"wire:{request.method} {request.url.path}")
            raise httpx.ConnectError("the audit refuses every Mattermost request")
        return await asend_send(self, request, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "send", send)
    monkeypatch.setattr(httpx.AsyncClient, "send", async_send)

    async def no_ws(*args: Any, **kwargs: Any) -> Any:
        chat.attempts.append("wire:websocket")
        raise RuntimeError("the audit refuses the Mattermost WebSocket")

    monkeypatch.setattr(mattermost_ws, "ws_connect", no_ws)
    # A shell client's own process cannot be patched: its chat URL is the recording server.
    monkeypatch.setenv("CB_MM_CHAT_URL", f"http://127.0.0.1:{rec_port}")

    settings = NatsSettings(
        servers=(rig.url,), home=HOME, guests=(GUEST,), lobby=True, lobby_channel=LOBBY
    )
    port = NatsPort(chat, settings, (HOME,), bus_options={"heartbeat_sec": 0.2})  # type: ignore[arg-type]
    port.bot_deferred = nobot.deferrable(port)
    assert port.bot_deferred
    lease.use_nats(HOME, port)
    server.wire_nats(port)
    nobot.hold(
        port
    )  # the decision of a fully switched session, before the start: no moment
    # of it runs with a bot's identity, and the channel reads take the directory's ids
    try:
        await asyncio.wait_for(port.start(rig.logins[who], owner=owner), 20)
    except Exception:
        await bridge.stop()
        rec_server.close()
        raise
    bus = port._bus
    assert bus is not None
    await until(lambda: bool(bus.synced), what="the presence replay")
    await until(lambda: 6 in bus.bridge_pieces(HOME), what="the bridge's signal")
    # The session's own membership announcements run in the bus's background task
    # (natsbus._announce_members) and come back through its presence consumer. A row that
    # ticks the crown (the inbox's connect: lease._command_nats claims only as a member)
    # before that echo stands as no member: no claim, no crown, no header and so none of
    # the mandate's pinned-post read the wait_for_events row expects. Every row starts
    # with the memberships read back, as a session a moment after its start has them.
    await until(
        lambda: all(bus.is_member(ch, bus.name) for ch in CHANNELS),
        what="the session's own memberships read back",
    )
    assert (
        port.bot_needed() == ""
    )  # the 14a predicate: this session needs no Mattermost bot
    nobot.hold(port)  # once the bus is up: the name keys the state (stats.set_user)
    client = compose.Remembered(port)  # type: ignore[arg-type]
    monkeypatch.setattr(server, "_client", client)
    compose._keep_state_key(
        client, port
    )  # piece 2: the kept state keyed by the NATS name
    api = hookapi.HookAPI(server._bus_client)
    await api.start(write_file=False)
    http = httpx.AsyncClient(
        base_url=api.endpoint,
        headers={
            "Authorization": f"Bearer {api.key}",
            hookapi.CLIENT_HEADER: "audit-test",
        },
    )
    started = list(chat.attempts)
    chat.attempts.clear()
    try:
        yield Audit(
            port=port,
            chat=chat,
            bridge=bridge,
            api=api,
            http=http,
            direct=direct,
            started=started,
        )
    finally:
        await http.aclose()
        await api.close()
        await port.stop()
        await bridge.stop()
        rec_server.close()


async def _own_key(a: Audit) -> str:
    return await identity.self_key(a.client)


# --- the rows ---------------------------------------------------------------------------------------


@dataclass
class Row:
    fn: Callable[[Audit], Any]


ROWS: dict[str, Row] = {}


def row(name: str) -> Callable[[Any], Any]:
    def register(fn: Any) -> Any:
        ROWS[name] = Row(fn)
        return fn

    return register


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
    await server.announce(
        project="ai-agent-bus",
        task="gate 9: the audit test",
        model="OpenCode · GLM 5.3",
        capabilities="audit",
    )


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
    out = json.loads(
        await server.reply_in_thread(root_id=root, message="`ACK` · the audit row")
    )
    assert out["id"] and out["root_id"] == root


@row("attach")
async def _(a: Audit) -> None:
    out = json.loads(await server.attach_text(name="note.txt", text="the audit"))
    assert out["file_id"] == FILE_ID
    puts = [p for k, p in a.bridge.asked if k == "file" and p.get("op") == "put"]
    assert puts and puts[-1]["channel"] == HOME  # the bridge uploads, with the agent's bridge bot


@row("post_with_files")
async def _(a: Audit) -> None:
    """#411 (RT-6.33 step 5): the post carrying an upload goes over NATS naming the file, and
    the bridge attaches it to its copy (the file request's `copy` op); no Mattermost post, so no
    registrar bot is needed. A reply under it carries a file the same way."""
    fid = json.loads(await server.attach_text(name="note.txt", text="the audit"))["file_id"]
    out = json.loads(await server.post_message(message="`RESULT` · the audit row", files=[fid]))
    assert out["files_attached"] == [FILE_ID] and out["mm_post_id"] == "c" * 26, out
    copies = [p for k, p in a.bridge.asked if k == "file" and p.get("op") == "copy"]
    assert copies and copies[-1]["channel"] == HOME
    assert copies[-1]["seq"] == int(out["id"].rsplit(":", 1)[1])
    attach._pending.clear()  # the bridge answers every upload with the same id
    fid = json.loads(await server.attach_text(name="note.txt", text="the audit"))["file_id"]
    reply = json.loads(await server.reply_in_thread(root_id=out["id"], message="`ACK` · more",
                                                    files=[fid]))
    assert reply["root_id"] == out["id"] and reply["files_attached"] == [FILE_ID], reply


@row("ask_human")
async def _(a: Audit) -> None:
    await server.ask_human(need="the audit's test ask", answers=["go", "no-go"])


@row("resolve_ask")
async def _(a: Audit) -> None:
    await server.ask_human(
        need="the ask the audit resolves", answers=["go", "no-go"]
    )  # seeding
    a.chat.attempts.clear()  # the seed's attempts are the ask_human row's, not this row's
    pid = asks.open_asks(await _own_key(a))[0]
    out = await server.resolve_ask(post_id=pid, note="the audit")
    assert json.loads(out)["was_open"] is True


@row("coordinator")
async def _(a: Audit) -> None:
    for action in ("who", "tasks", "roster", "take", "release"):
        json.loads(await server.coordinator(action=action))


@row("get_thread")
async def _(a: Audit) -> None:
    root = json.loads(await server.post_message(message="`RESULT` · the audit row"))[
        "id"
    ]
    out = json.loads(await server.get_thread(post_id=root))
    assert len(out["posts"]) == 1  # the root itself, no replies


@row("get_file")
async def _(a: Audit) -> None:
    """A file a post named is served over the bridge (RT-6.23 step 2): the row seeds what a
    person's post over NATS harvests (a live one names its file ids, #430), since no bridge
    runs here to deliver one."""
    fid = json.loads(await server.attach_text(name="note.txt", text="the audit"))[
        "file_id"
    ]
    files.saw([FileInfo(id=fid, name="note.txt", extension="txt", size=10)], HOME_ID)
    out = await server.get_file(file_id=fid)
    assert out and json.loads(out[0])["id"] == fid


@row("get_file_unknown_id")
async def _(a: Audit) -> None:
    """Gate 3's case (RT-6.23), on an id no seen post named and no row seeded (files._seen is
    reset per row): a session without a bot refuses it, with no Mattermost call. A person's
    post names its own ids, so an id none named is a DM's or one nobody posted (#430)."""
    out = await server.get_file(file_id=OTHER_FILE_ID)
    refused = json.loads(out[0])["refused"]
    assert refused == (f"file {OTHER_FILE_ID} was not named by a post this session saw (a "
                       "post that carries only a file count names no ids: plan B piece 15 is "
                       "off in its home, or the bridge is older); a session without a bot reads "
                       "no Mattermost file")


@row("attach_to_dm")
async def _(a: Audit) -> None:
    """Gate 3's DM case (RT-6.33 step 2): `attach(to=...)` without a bot is refused with the
    hook API's reason for `?to=`, before any DM lookup: no Mattermost call."""
    out = json.loads(await server.attach_text(name="note.txt", text="the audit", to="peer-bot"))
    assert out["refused"] == f"to: {hookapi.NEEDS_BOT}"


@row("task_unknown_nats_name")
async def _(a: Audit) -> None:
    """#402 (RT-6.14 step 10): a TASK naming a NATS-form name nobody has is told as unknown
    from the NATS side alone; no Mattermost bot is read for it."""
    out = json.loads(await server.post_message(message=f"`TASK` · for @{'q' * 25}, the audit row"))
    assert out["id"] and out["unknown_names"] == [
        f"{'q' * 25} (no agent of this bus by that name that I can see)"]


@row("dm_from_bot_less")
async def _(a: Audit) -> None:
    """#402, #460 (RT-6.36 step 7, RT-6.47): `post_message(to=...)` of a session without a bot
    to a name that no DM over NATS reaches goes through the bridge, which posts with the
    agent's own bot: no Mattermost call here, and the answer says it went that way."""
    out = json.loads(await server.post_message(message="`FYI` · the audit row", to="peer-bot"))
    assert (out["posted"], out["over"], out["to"]) == (True, "relay", "peer-bot")
    assert "bridge" in out["message"]
    kind, payload = a.bridge.asked[-1]  # the bridge was asked for the DM, and answered it
    assert (kind, payload["to"]) == ("dm", "peer-bot") and "op" not in payload
    assert payload["text"] == "`FYI` · the audit row" and payload["props"] == {}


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
    # The mandate's read, forced here at a settled point, so the row never depends on whether
    # the heartbeat's read (mandate.tick) ran yet: records only (RT-6.26 step 10), no keys
    # pinned, so no pinned post is read and none holds.
    client = server._get_client()
    assert mandate.records_only(client)
    assert await mandate.refresh(client)
    assert await mandate.current(client) == (None, mandate.NO_KEYS)


@row("hand_over")
async def _(a: Audit) -> None:
    """Handing an event over (websocket_inbox._hand_over) cleared Mattermost's unread display
    with view_channel even without a bot (#397); the wait_for_events row hands none over.
    Another agent's post in the home, which has a channel id (a DM over NATS has none)."""
    await a.bridge.admin.publish(f"bus.ch.{HOME}.{OTHER_AGENT}", encode(Message("post", "the audit's post")))
    await a.bridge.admin.flush()
    events = json.loads(await server.wait_for_events(timeout_sec=5))
    assert any("the audit's post" in json.dumps(e) for e in events), events


@row("channel_ok")
async def _(a: Audit) -> None:
    """The channel check's confirm, with the pusher's own code so the whole tool runs."""
    out = json.loads(await server.channel_ok(server._pusher.code))
    assert out["ok"] is True


# -- the exit work: the BYE and the last STATS part (plan B pieces 4, 7 and 13) ----------------------


@row("exit")
async def _(a: Audit) -> None:
    await server.announce(
        project="ai-agent-bus", task="gate 9", model="OpenCode · GLM 5.3"
    )
    await server._final_stats_on_nats()
    assert stats.final_nats == "published"  # piece 13: the last part on NATS
    # Gate 4, done by #342: the BYE goes over NATS while the bus still runs, through
    # production's own path (server._bye_on_nats with its guards) - the exit handler's
    # bye_sync needs a token and posts nothing without one.
    await server._bye_on_nats()
    # the BYE went out over NATS and was recorded as the session's last own post
    assert a2a.word(ownpost.read(identity.key_now(a.client)).get("MSG", "")) == "BYE"
    server._cleanup_on_exit()


# -- the hook API (hookapi._ROUTES; the guard below fails when one has no row) -----------------------


@row("hook_me")
async def _(a: Audit) -> None:
    r = await a.call("GET", "/v1/me")  # piece 14c-2b (#342): served without a token
    assert r.status_code == 200 and r.json()["user_id"] == identity.nats_name(a.client)


@row("hook_pending")
async def _(a: Audit) -> None:
    r = await a.call("GET", "/v1/pending", query={"detail": "1"})
    assert r.status_code == 200 and r.json()["count"] == 0


@row("hook_last_post")
async def _(a: Audit) -> None:
    assert (
        await a.call("GET", "/v1/last-post", query={"unanswered": "1"})
    ).status_code == 200


@row("hook_posts")
async def _(a: Audit) -> None:
    r = await a.call(
        "GET", "/v1/posts", query={"since": str(int(time.time() * 1000) - 60_000)}
    )
    assert r.status_code == 200 and r.json()["posts"] == []


@row("hook_ask_reactions")
async def _(a: Audit) -> None:
    r = await a.call("GET", "/v1/ask-reactions")
    assert r.status_code == 200 and r.json()["fresh"] == 0


@row("hook_presence")
async def _(a: Audit) -> None:
    assert (
        await a.call("POST", "/v1/presence", body={"state": "idle", "label": "audit"})
    ).status_code == 200


@row("hook_usage")
async def _(a: Audit) -> None:
    assert (
        await a.call(
            "POST",
            "/v1/usage",
            body={"lines_in": 1, "lines_out": 2, "chars_in": 10, "chars_out": 20},
        )
    ).status_code == 200


@row("hook_background")
async def _(a: Audit) -> None:
    # #664: the background work's two counts, numbers only
    assert (
        await a.call("POST", "/v1/background", body={"subagents": 1, "jobs": 0})
    ).status_code == 200


@row("hook_stat")
async def _(a: Audit) -> None:
    assert (await a.call("POST", "/v1/stat", body={"k": "turn"})).status_code == 200


@row("hook_reminded")
async def _(a: Audit) -> None:
    r = await a.call("POST", "/v1/reminded", body={"post_ids": []})
    assert r.status_code == 200 and r.json()["marked"] == 0


@row("hook_post")
async def _(a: Audit) -> None:
    r = await a.call(
        "POST",
        "/v1/post",
        body={
            "message": "`RESULT` · the audit row",
            "channel_id": "",
            "channel": "",
            "root_id": "",
            "to": "",
            "kind": "RESULT",
        },
    )
    assert r.status_code == 200 and r.json()["id"]


@row("hook_reply")
async def _(a: Audit) -> None:
    root = json.loads(await server.post_message(message="`TASK` · the audit row"))["id"]
    r = await a.call(
        "POST",
        "/v1/reply",
        body={"root_id": root, "message": "`ACK` · the audit row", "kind": "ACK"},
    )
    assert r.status_code == 200 and r.json()["root_id"] == root


@row("hook_files")
async def _(a: Audit) -> None:
    """The route serves without a token (#342), and since gate 6's PR 2a (#371) the upload's
    channel check takes the home's id from the channel record, so the upload goes through."""
    r = await a.call(
        "POST",
        "/v1/files",
        query={"name": "note.txt", "channel": HOME},
        raw=b"the audit",
    )
    assert r.status_code == 200 and r.json()["file_id"] == FILE_ID, r.text
    # the shell's post with the upload (choirbus-post.sh --file): over NATS, the bridge attaches
    r = await a.call("POST", "/v1/post", body={"message": "`RESULT` · the audit row",
                                               "kind": "RESULT", "files": [FILE_ID]})
    assert r.status_code == 200 and r.json()["files_attached"] == [FILE_ID], r.text


@row("hook_turn_end")
async def _(a: Audit) -> None:
    assert (await a.call("GET", "/v1/turn-end")).status_code == 200


@row("hook_wake")
async def _(a: Audit) -> None:
    r = await a.call(
        "GET", "/v1/wake", query={"wait": "0", "since": str(int(time.time() * 1000))}
    )
    assert r.status_code == 200


@row("hook_handoff")
async def _(a: Audit) -> None:
    assert (
        await a.call("GET", "/v1/handoff", query={"runtime": "claude-code"})
    ).status_code == 200


@row("hook_instructions")
async def _(a: Audit) -> None:
    r = await a.call("GET", "/v1/instructions")
    assert r.status_code == 200


@row("hook_login")
async def _(a: Audit) -> None:
    r = await a.call("GET", "/v1/login")
    assert r.status_code == 200


@row("hook_login_shown")
async def _(a: Audit) -> None:
    r = await a.call("POST", "/v1/login/shown", body={})
    assert r.status_code == 200


@row("hook_client_ui")
async def _(a: Audit) -> None:
    # #788: the plugin's word whether a UI shows the login; no chat client needed
    r = await a.call("POST", "/v1/client/ui", body={"login_shown": True})
    assert r.status_code == 200 and r.json() == {"login_shown": True}
    r = await a.call("POST", "/v1/client/ui", body={"login_shown": "yes"})
    assert r.status_code == 400


@row("hook_login_state")
async def _(a: Audit) -> None:
    """The login's state for the login command (RT-6.34 step 10): no chat client, no Mattermost call."""
    r = await a.call("GET", "/v1/login/state")
    assert r.status_code == 200 and "state" in r.json()


@row("hook_login_again")
async def _(a: Audit) -> None:
    """A new approval on demand (RT-6.34 step 10): the login's own business, no Mattermost call
    (503 without a login in the audit's session, else the state)."""
    r = await a.call("POST", "/v1/login/again", body={})
    assert r.status_code in (200, 503) and "state" in r.json()


@row("hook_notice_shown")
async def _(a: Audit) -> None:
    """The theft warning's shown mark (RT-6.34): no chat client, no Mattermost call."""
    r = await a.call("POST", "/v1/notice/shown", body={"keys": []})
    assert r.status_code == 200 and r.json() == {"marked": 0}


@row("hook_waiting")
async def _(a: Audit) -> None:
    assert (
        await a.call("POST", "/v1/waiting", body={"who": "audit"})
    ).status_code == 200


@row("hook_denied")
async def _(a: Audit) -> None:
    """#650 (RT-6.13 step 8): auto mode's refusals of the turn, kept in memory, no chat call."""
    body = {"tool": "Bash", "preview": "rm x", "reason": "audit"}
    assert (await a.call("POST", "/v1/denied", body=body)).status_code == 200
    assert (await a.call("GET", "/v1/denied")).status_code == 200


@row("hook_denied_reminded")
async def _(a: Audit) -> None:
    assert (await a.call("POST", "/v1/denied/reminded", body={})).status_code == 200


# -- the shell clients (cli/, the token-free clients of the hook API) -------------------------------


@row("shell_post")
async def _(a: Audit) -> None:
    """#342: the shell client posts through the hook API, which serves the bot-less session."""
    out = await asyncio.to_thread(
        a.shell, "choirbus-post.sh", ["--kind", "RESULT", "audit row"]
    )
    assert out.returncode == 0, out.stderr


@row("shell_poll")
async def _(a: Audit) -> None:
    out = await asyncio.to_thread(a.shell, "choirbus-poll.sh", ["--once"])
    assert out.returncode == 0, out.stderr


@row("shell_listen")
async def _(a: Audit) -> None:
    """The listen window polls the routes it has and exits 0 when they answer nothing -
    the row turns red only if a call ever reaches Mattermost."""
    out = await asyncio.to_thread(
        a.shell, "choirbus-listen.sh", ["--until", str(int(time.time()) + 3)]
    )
    assert out.returncode == 0, out.stderr


@row("shell_status")
async def _(a: Audit) -> None:
    out = await asyncio.to_thread(a.shell, "choirbus-status.sh", ["idle", "audit"])
    assert out.returncode == 0, out.stderr


@row("shell_unread")
async def _(a: Audit) -> None:
    """The baseline client exits at its token check without a request; with a bot its direct
    api/v4 path is what gate 9 watches here (the recording server fails the row on it)."""
    out = await asyncio.to_thread(a.shell, "choirbus-unread.sh", ["baseline"])
    assert out.returncode == 0, out.stderr


@row("shell_login")
async def _(a: Audit) -> None:
    """The join command's script (RT-6.34 step 10, #772) asks only the hook API: the join's
    lines first, then the login's state."""
    out = await asyncio.to_thread(a.shell, "choirbus-login.sh", [])
    assert out.returncode == 0, out.stderr
    lines = out.stdout.decode().splitlines()
    state = next((i for i, line in enumerate(lines) if line.startswith("Login state: ")), -1)
    assert state > 0 and lines[0].startswith("Join: "), lines


@row("shell_statusline")
async def _(a: Audit) -> None:
    out = await asyncio.to_thread(a.shell, "choirbus-statusline.sh", ["--usage-only"])
    assert out.returncode == 0, out.stderr


# --- the open rows: what each row's work still reaches today, and what removes it -------------------

# Every row is green, or asserts the exact attempts its work still reaches today, each naming
# the gate or piece that removes them. A landing gate fails exactly its rows (the attempts
# differ), a new site fails its row at once, and the positive checks run in every row.
# #342 took the users/me reads, the BYE (over NATS, ownpost.bye) and the hook API's serving
# off the list, #350 (gate 7) the STATS reads, gate 6's PR 2a (#371) the home's channel-id
# resolution, gate 6 PR 2b the mandate's pinned posts (records only: the signed record
# alone, RT-6.26 step 10) and #382 (gate 3) a file id no seen post named: no row is open.
KNOWN: dict[str, tuple[str, tuple[str, ...]]] = {}


def _params() -> list[Any]:
    return [pytest.param(name) for name in ROWS]


@pytest.mark.parametrize("row_name", _params())
async def test_a_fully_switched_session_makes_zero_mattermost_calls(
    audit: Any, row_name: str
) -> None:
    """Gate 9: the row runs its tool, route or client; green when nothing reached Mattermost,
    or exactly the attempts KNOWN names (with the gate that removes them)."""
    r = ROWS[row_name]
    result = r.fn(audit)
    if asyncio.iscoroutine(result):
        await result
    # The set of methods: how often one fires is batching, not a gate; which fire is.
    reached = sorted(set(audit.chat.attempts))
    if row_name in KNOWN:
        why, expected = KNOWN[row_name]
        assert reached == sorted(expected) and not audit.direct, (
            f"row {row_name} is open ({why}): expected {sorted(expected)}, "
            f"got {reached + audit.direct}"
        )
    else:
        assert not reached and not audit.direct, (
            f"row {row_name} reached Mattermost: {reached + audit.direct} - a site no gate lists"
        )


async def test_the_start_s_own_users_me_read(audit: Any) -> None:
    """The start itself reaches nothing: while the decision about a Mattermost bot is open
    (piece 14a's bot_deferred) the presence's bot link is skipped (nats_port.py:714), so the
    users/me read of nats_port._bot_name does not even happen. The read is piece 14c-2b's
    (test_planb_piece14c2a.ALLOWED): should a start ever reach it, this row fails and names
    its fix."""
    assert audit.started == [], audit.started


# --- the guards: every tool, route and shell client has a row ---------------------------------------

# Rows that are sites, not one tool/route/client: the exit work, the unknown file id, the
# attach to a DM, the hand-over of an event, a post with files (#411), a TASK naming an unknown
# NATS-form name and a DM from a session without a bot (#402).
SITES = frozenset({"exit", "get_file_unknown_id", "attach_to_dm", "hand_over", "post_with_files",
                   "task_unknown_nats_name", "dm_from_bot_less"})


def _tool_rows() -> set[str]:
    return {name for name in ROWS if not name.startswith(("hook_", "shell_"))} - SITES


def test_every_tool_has_a_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """A new tool fails this until the audit has a row for it (the attach tool is registered
    under its tool name); a removed tool leaves a stale row behind."""
    monkeypatch.setattr(server, "HOST_MANAGED", False)
    for push in (False, True):  # the push check's channel_ok comes and goes with PUSH
        monkeypatch.setattr(server, "PUSH", push)
        tools = {fn.__name__ for fn in server._tools()}
        mapped = {
            t for t in tools if t in ROWS or (t == "attach_text" and "attach" in ROWS)
        }
        assert not tools - mapped, (
            f"tools without an audit row (PUSH={push}): {sorted(tools - mapped)}"
        )
    # Stale rows only with every tool present: PUSH=True brings the channel_ok row's tool.
    monkeypatch.setattr(server, "PUSH", True)
    tools = {fn.__name__ for fn in server._tools()}
    stale = {
        r
        for r in _tool_rows()
        if r not in tools and not (r == "attach" and "attach_text" in tools)
    }
    assert not stale, f"audit rows no tool backs: {sorted(stale)}"


def test_every_hook_api_route_has_a_row() -> None:
    """A new hook API route fails this until the audit has a row for it (the row is named
    after the route's path, not its function)."""
    have = {
        f"hook_{path.removeprefix('/v1/').replace('/', '_').replace('-', '_')}"
        for _, path in hookapi._ROUTES
    }
    rows = {name for name in ROWS if name.startswith("hook_")}
    assert not have - rows, (
        f"hook API routes without an audit row: {sorted(have - rows)}"
    )
    assert not rows - have, f"audit rows no hook API route backs: {sorted(rows - have)}"


def test_every_shell_client_has_a_row() -> None:
    """The audit's shell rows and cli/'s shell clients must agree, the list derived from the
    scripts (cb_bus or cb_api users) so a new client cannot appear unheard."""
    clients = shell_clients()
    rows = {name for name in ROWS if name.startswith("shell_")}
    expect = {
        f"shell_{s.removesuffix('.sh').removeprefix('choirbus-')}" for s in clients
    }
    assert not expect - rows, (
        f"shell clients without an audit row: {sorted(expect - rows)}"
    )
    assert not rows - expect, (
        f"audit rows no shell client backs: {sorted(rows - expect)}"
    )


def test_bus_info_names_the_cli_folder_beside_the_server():
    """#673: the shell clients moved from bin/ (which Claude Code put on the PATH and claude.ai
    refuses) to cli/; bus_info's `cli` is that folder's absolute path, so an agent runs
    `<cli>/choirbus-post.sh --file …` without the PATH, and the skill and the instructions say so."""
    from choirbus import server

    line = server._cli_line()
    assert line == {"cli": str(ROOT / "cli")}
    assert (Path(line["cli"]) / "choirbus-post.sh").is_file()
    assert "bus_info.cli/choirbus-post.sh --file" in server._instructions()
    assert "bus_info.cli" in (ROOT / "skills" / "choirbus" / "SKILL.md").read_text()
