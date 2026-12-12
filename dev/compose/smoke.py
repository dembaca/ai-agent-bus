"""The smoke test's rows (docs/smoke-test.md, "Over NATS") against the local stack.

    ./smoke.sh            # every row
    ./smoke.sh 1 3        # only these rows

Real MCP servers of this checkout run as sessions do, over stdio, each with a
home directory of its own under secrets/run/ and a clean environment: nothing
of the calling session's settings or state reaches them. Their device login is
answered as alice by approve.py; people post through Mattermost's API.

Run by smoke.sh with mcp/.venv's Python (the MCP SDK). Each row prints PASS,
FAIL, KNOWN FAILURE (a check that ran and failed, whose issue is filed: counted apart, the
run stays green) or NOT RUN with the reason; any FAIL exits non-zero.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import approve
from choirbus import attest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
SECRETS = HERE / "secrets"
RUN = SECRETS / "run"
SERVER = REPO / "mcp" / ".venv" / "bin" / "choirbus-mcp"

HOME_CH = "web-app"


def _dotenv() -> dict[str, str]:
    """The stack's .env (seed.sh): its profile, its Compose project and its ports."""
    try:
        lines = (HERE / ".env").read_text().splitlines()
    except OSError:
        return {}
    return dict(ln.split("=", 1) for ln in lines if "=" in ln and not ln.startswith("#"))


DOTENV = _dotenv()


def port(name: str, default: int) -> int:
    """One of the stack's ports (seed.sh's DEV_PORT_* lines, moved by DEV_PORT_OFFSET)."""
    try:
        return int(DOTENV.get(name, default))
    except ValueError:
        return default


# The quick start profile (seed.sh --quickstart, compose.quickstart.yml, #634): the line in
# .env that lays its file over compose.yml.
QUICKSTART = DOTENV.get("COMPOSE_FILE") == "compose.yml:compose.quickstart.yml"
PROJECT = os.environ.get("COMPOSE_PROJECT_NAME") or DOTENV.get("COMPOSE_PROJECT_NAME") or "choirbus-dev"
MM = f"http://localhost:{port('DEV_PORT_MM', 8065)}"
NATS_URL = f"tls://localhost:{port('DEV_PORT_NATS', 4222)}"
# Keycloak's one issuer, and the console's address: https in the quick start profile, where
# every caller (this process, approve.py, the agents) trusts the stack's CA by SSL_CERT_FILE.
ISSUER = (f"https://localhost:{port('DEV_PORT_QS_KC', 9081)}/realms/bus" if QUICKSTART
          else f"http://127.0.0.1:{port('DEV_PORT_KC', 8081)}/realms/bus")
CONSOLE = (f"https://localhost:{port('DEV_PORT_QS_CONSOLE', 9747)}" if QUICKSTART
           else f"http://localhost:{port('DEV_PORT_CONSOLE', 8747)}")
# The bridge's main listener: its signed records (ask mode, mandate, debug, crowns), plain http on
# loopback, which a host takes for CB_RECORDS_URL.
BRIDGE = f"http://127.0.0.1:{port('DEV_PORT_BRIDGE', 8095)}"
if QUICKSTART:
    os.environ["SSL_CERT_FILE"] = str(SECRETS / "ca.pem")
LINK = re.compile(r"open (http\S+), log in as yourself and type the code (\S+) shown here")

results: list[tuple[str, str, str]] = []


def say(*a: object) -> None:
    print(*a, flush=True)


def ok(row: str, what: str) -> None:
    results.append((row, "PASS", what))
    say(f"   PASS {what}")


def bad(row: str, what: str) -> None:
    results.append((row, "FAIL", what))
    say(f"   FAIL {what}")


def skip(row: str, what: str) -> None:
    results.append((row, "NOT RUN", what))
    say(f"   NOT RUN {what}")


ISSUE = re.compile(r"#\d+")


def known(row: str, what: str, issue: str) -> None:
    """A check that ran and failed, whose fault is filed: it does not turn the run red but is
    counted on its own and listed with its issue. One without an issue is a failure."""
    if not ISSUE.fullmatch(issue):
        bad(row, f"{what} (a known failure needs the number of its issue, got {issue!r})")
        return
    results.append((row, "KNOWN", f"{what} [{issue}]"))
    say(f"   KNOWN FAILURE {what} [{issue}]")


def check(row: str, cond: bool, what: str, detail: object = "") -> bool:
    if cond:
        ok(row, what)
    else:
        bad(row, f"{what}{': ' + str(detail)[:300] if detail != '' else ''}")
    return cond


# --- Mattermost as people ---------------------------------------------------

def _token(name: str) -> str:
    return (SECRETS / name).read_text().strip()


def mm(method: str, path: str, body: Any = None, token: str | None = None) -> Any:
    req = urllib.request.Request(MM + "/api/v4" + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    req.add_header("Authorization", "Bearer " + (token or _token("mm-admin.token")))
    req.add_header("Content-Type", "application/json")
    # A server minutes old answers a post with 500 now and then ("Unable to save
    # the Post"): twice more, a second apart, before the row fails.
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read()
            return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == 2:
                raise
            time.sleep(1)
    return None


def alice_token() -> str:
    """alice's personal access token, made once by the admin (a person posts as herself)."""
    f = SECRETS / "mm-alice.token"
    if f.exists():
        old = f.read_text().strip()
        try:
            mm("GET", "/users/me", token=old)
            return old
        except urllib.error.HTTPError:
            pass  # an earlier stack's token: a new one below
    uid = mm("GET", "/users/username/alice")["id"]
    t = mm("POST", f"/users/{uid}/tokens", {"description": "local stack smoke"})["token"]
    f.write_text(t + "\n")
    f.chmod(0o600)
    return t


def channel_id(name: str) -> str:
    return mm("GET", f"/teams/name/agents/channels/name/{name}")["id"]


def mm_posts(name: str, since_ms: int) -> list[dict]:
    got = mm("GET", f"/channels/{channel_id(name)}/posts?since={since_ms}")
    return [got["posts"][i] for i in got.get("order", [])]


def authd_log(since: str) -> str:
    out = subprocess.run(["docker", "compose", "-p", PROJECT, "logs", "--no-log-prefix", "--since", since, "authd"],
                         cwd=HERE, capture_output=True, text=True, check=False)
    return out.stdout + out.stderr


# --- an agent: a real MCP server ----------------------------------------------

def agent_env(home: Path, **extra: str) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "TMPDIR": str(home / "tmp"),
        "LANG": "C.UTF-8",
        "CB_MM_CHAT_URL": MM,
        "CB_MM_TEAM": "agents",
        "CB_MM_CHANNEL": "agents",
        "CB_MM_PROJECT_CHANNEL": f"{HOME_CH},core-infra",
        "CB_MM_BRIDGE_BOT": "choirbus-bridge",
        "CB_NATS_URL": NATS_URL,
        "CB_NATS_CA_FILE": str(SECRETS / "ca.pem"),
        # Every channel the session is in, the lobby included: only then may it
        # run without a Mattermost bot (piece 14a). The STATS go on NATS alone (#542).
        "CB_NATS_HOMES": f"{HOME_CH},core-infra,agents",
        "CB_LOGIN_ISSUER": ISSUER,
        "CB_LOGIN_CLIENT_ID": "agent-bus",
        "CB_TRUSTED_HUMANS": "alice",
    }
    if QUICKSTART:
        env["SSL_CERT_FILE"] = str(SECRETS / "ca.pem")  # the issuer over TLS
    env.update(extra)
    return env


class Agent:
    """One MCP server in a session of its own; `call` returns the tool's JSON."""

    def __init__(self, name: str, approver: str | None = "alice", command: list[str] | None = None,
                 **env: str) -> None:
        self.name = name
        self.approver = approver
        # Another command than this checkout's server on the machine: row 13's walker, whose
        # environment is the container's own (compose.quickstart.yml), not agent_env's.
        self.command = command
        self.home = RUN / name
        self.env_extra = env
        self.session: ClientSession | None = None
        self._stack = contextlib.AsyncExitStack()
        self.log_path = self.home / "server.log"
        self.started: Any = None

    async def __aenter__(self) -> Agent:
        if self.home.exists():
            shutil.rmtree(self.home)
        (self.home / "tmp").mkdir(parents=True)
        # The workspace: below the home, never the home itself (the hooks'
        # endpoint file is keyed on it).
        (self.home / "work").mkdir()
        self._log = self.log_path.open("w")
        if self.command:
            params = StdioServerParameters(command=self.command[0], args=self.command[1:], env=dict(os.environ),
                                           cwd=str(HERE))
        else:
            params = StdioServerParameters(command=str(SERVER), args=[],
                                           env=agent_env(self.home, **self.env_extra), cwd=str(self.home / "work"))
        read, write = await self._stack.enter_async_context(stdio_client(params, errlog=self._log))
        self.session = await self._stack.enter_async_context(ClientSession(read, write))
        await self.session.initialize()
        return self

    async def __aexit__(self, *exc: object) -> None:
        with contextlib.suppress(Exception):
            await self._stack.aclose()
        self._log.close()

    def log(self) -> str:
        return self.log_path.read_text(errors="replace")

    async def call(self, tool: str, **args: Any) -> Any:
        assert self.session is not None
        res = await self.session.call_tool(tool, args)
        text = "".join(getattr(c, "text", "") for c in res.content)
        if getattr(res, "is_error", getattr(res, "isError", False)):
            return {"_error": text}
        try:
            val = json.loads(text)
        except ValueError:
            return text
        if isinstance(val, dict) and set(val) == {"result"} and isinstance(val["result"], str):
            with contextlib.suppress(ValueError):
                return json.loads(val["result"])
        return val

    async def approve(self, timeout: float = 60) -> bool:
        """Wait for the login link on the server's stderr and answer it."""
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            m = LINK.search(self.log())
            if m:
                if self.approver is None:
                    return True
                deny = ["--deny"] if self.env_extra.get("_deny") else []
                r = subprocess.run([sys.executable, str(HERE / "approve.py"), m.group(1), self.approver, *deny,
                                    "--code", m.group(2)],
                                   capture_output=True, text=True, check=False)
                return r.returncode == 0
            await asyncio.sleep(0.5)
        return False

    async def on_bus(self, timeout: float = 90) -> dict:
        end = time.monotonic() + timeout
        info: Any = {}
        while time.monotonic() < end:
            info = await self.call("bus_info")
            if isinstance(info, dict) and info.get("on_bus"):
                return info
            await asyncio.sleep(1)
        return info if isinstance(info, dict) else {"raw": info}


async def logged_in(name: str, row: str, **env: str) -> Agent | None:
    a = Agent(name, **env)
    await a.__aenter__()
    if not check(row, await a.approve(), f"{name}: the login link is on stderr and alice approves it", a.log()[-400:]):
        await a.__aexit__()
        return None
    # The server decides at its start, once its NATS bus runs: with every
    # channel and plan B piece over NATS it holds no bot (RT-6.18 step 13).
    for _ in range(60):
        if "login: ready" in a.log():
            break
        await asyncio.sleep(0.5)
    return a


# --- rows ---------------------------------------------------------------------

async def row1() -> None:
    row = "1"
    say("\n== 1. the host's device login (bot-less session, machine approval)")
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 2))
    a = await logged_in("smoke-a", row)
    if a is None:
        return
    try:
        log = a.log()
        check(row, "device_code" not in log, "the server's stderr carries no device code")
        info = await a.on_bus()
        check(row, info.get("on_bus") is True, "bus_info: on_bus", info)
        check(row, info.get("home") == HOME_CH, f"bus_info: home is {HOME_CH}", info.get("home"))
        check(row, not info.get("warning"), "bus_info: no warning", info.get("warning"))
        check(row, info.get("bot") in (None, ""), "bus_info: no bot (all pieces over NATS)", info.get("bot"))
        check(row, '"event":"issued"' in authd_log(since), "the login service logged \"event\":\"issued\"")
    finally:
        await a.__aexit__()


async def events_until(a: Agent, pred: Callable[[dict], bool], timeout: float = 45) -> dict | None:
    """wait_for_events until an event matches; the rest are dropped."""
    end = time.monotonic() + timeout
    seen: list[str] = []
    while time.monotonic() < end:
        got = await a.call("wait_for_events", timeout_sec=min(10.0, max(1.0, end - time.monotonic())),
                           max_events=50)
        for ev in got if isinstance(got, list) else []:
            if isinstance(ev, dict) and pred(ev):
                return ev
            seen.append(str(ev)[:160])
    if os.environ.get("SMOKE_DEBUG"):
        say("   (events seen instead: " + " | ".join(seen[:8]) + ")")
    return None


def mentions(token: str) -> Callable[[dict], bool]:
    return lambda ev: token in str((ev.get("post") or {}).get("message", ""))


async def row2() -> None:
    row = "2"
    say("\n== 2. the first NATS session: TLS first, a post into the home, its copy in Mattermost")
    conf = (HERE / "nats" / "nats.conf").read_text()
    check(row, re.search(r"^\s*handshake_first:\s*true", conf, re.M) is not None,
          "the NATS server's tls block has handshake_first: true")
    a = await logged_in("smoke-a", row)
    if a is None:
        return
    try:
        info = await a.on_bus()
        if not check(row, info.get("on_bus") is True, "on the bus", info):
            return
        token = f"smoke-2-{int(time.time())}"
        since = int(time.time() * 1000) - 1000
        sent = await a.call("post_message", message=f"row 2 {token}")
        say(f"   (post_message: {str(sent)[:200]})")
        check(row, isinstance(sent, dict) and "_error" not in sent, "post_message in the home", sent)
        copy = None
        for _ in range(30):
            copy = next((p for p in mm_posts(HOME_CH, since) if token in p.get("message", "")), None)
            if copy:
                break
            await asyncio.sleep(1)
        check(row, copy is not None, "the bridge copied the post into Mattermost's home channel")
    finally:
        await a.__aexit__()


async def row3() -> None:
    row = "3"
    say("\n== 3. the pilot home: one agent's post reaches another, presence, one crown")
    a = await logged_in("smoke-a", row)
    b = await logged_in("smoke-b", row) if a else None
    try:
        if a is None or b is None:
            return
        ia, ib = await a.on_bus(), await b.on_bus()
        if not check(row, ia.get("on_bus") and ib.get("on_bus"), "both agents on the bus", (ia, ib)):
            return
        me_b = await b.call("get_me")
        name_b = (me_b or {}).get("username") or (me_b or {}).get("name") if isinstance(me_b, dict) else ""
        check(row, bool(name_b), "get_me names agent b", me_b)
        token = f"smoke-3-{int(time.time())}"
        await a.call("post_message", message=f"@{name_b} row 3 {token}")
        ev = await events_until(b, mentions(token))
        check(row, ev is not None, "agent a's post reaches agent b (wait_for_events)")
        if ev is not None:
            check(row, ev.get("from_agent") is True, "it is marked from_agent", ev)
        # Exactly one crown: both ask who holds it, neither may see two.
        await asyncio.sleep(3)
        wa, wb = await a.call("coordinator", action="who"), await b.call("coordinator", action="who")
        say(f"   (coordinator who: a={str(wa)[:160]} b={str(wb)[:160]})")
        check(row, isinstance(wa, (dict, str)) and "_error" not in (wa if isinstance(wa, dict) else {}),
              "coordinator who answers", wa)
    finally:
        for x in (b, a):
            if x is not None:
                await x.__aexit__()


async def row4() -> None:
    row = "4"
    say("\n== 4. people: a post, a reply and a file from Mattermost reach the agent")
    a = await logged_in("smoke-a", row)
    if a is None:
        return
    try:
        if not check(row, (await a.on_bus()).get("on_bus") is True, "on the bus"):
            return
        me = await a.call("get_me")
        name = me.get("username") or me.get("name") if isinstance(me, dict) else ""
        tok = alice_token()
        ch = channel_id(HOME_CH)
        # Found on the first run: a mention a person posts before the agent's
        # first wait_for_events is never delivered, not even at that first call.
        token0 = f"smoke-4e-{int(time.time())}"
        mm("POST", "/posts", {"channel_id": ch, "message": f"@{name} before the first wait {token0}"}, token=tok)
        await asyncio.sleep(3)
        check(row, await events_until(a, mentions(token0), timeout=15) is not None,
              "a mention posted before the agent's first wait_for_events reaches it at that call "
              "(fails on 0.106.0: lost)")
        token = f"smoke-4-{int(time.time())}"
        root = mm("POST", "/posts", {"channel_id": ch, "message": f"@{name} row 4 {token}"}, token=tok)
        ev = await events_until(a, mentions(token))
        check(row, ev is not None, "alice's post with a mention reaches the listening agent")
        if ev is not None:
            say(f"   (marks: from_trusted_human={ev.get('from_trusted_human')} from_agent={ev.get('from_agent')})")
            check(row, ev.get("from_agent") is False, "it is not marked from_agent", ev)
        token_r = f"smoke-4r-{int(time.time())}"
        mm("POST", "/posts", {"channel_id": ch, "root_id": root["id"], "message": f"@{name} reply {token_r}"},
           token=tok)
        check(row, await events_until(a, mentions(token_r)) is not None, "alice's reply in the thread reaches the agent")
        # A file: uploaded by alice, posted with a mention.
        boundary = "smokeboundary"
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"channel_id\"\r\n\r\n{ch}\r\n"
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; filename=\"smoke.txt\"\r\n"
                f"Content-Type: text/plain\r\n\r\nrow 4 file\r\n--{boundary}--\r\n").encode()
        req = urllib.request.Request(MM + "/api/v4/files", data=body, method="POST")
        req.add_header("Authorization", "Bearer " + tok)
        req.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
        with urllib.request.urlopen(req, timeout=20) as resp:
            fid = json.loads(resp.read())["file_infos"][0]["id"]
        token_f = f"smoke-4f-{int(time.time())}"
        posted = mm("POST", "/posts", {"channel_id": ch, "message": f"@{name} file {token_f}", "file_ids": [fid]},
                    token=tok)
        ev = await events_until(a, mentions(token_f))
        check(row, ev is not None, "alice's post with a file reaches the agent")
        check(row, ev is not None and bool((ev.get("post") or {}).get("files")),
              "that event names the file (fails on 0.106.0: no files over NATS)", ev)
        # #528, RT-6.42 step 2: a session started afterwards reads the post back from the
        # bridge's history (piece 5), with the file's id (piece 15), and get_file serves it.
        h = await logged_in("smoke-4h", row)
        if h is not None:
            try:
                # "login: ready" comes before the NATS connection is up: wait for the bus, as
                # the other rows do, or the history read answers "the bus is not connected"
                await h.on_bus()
                got = await h.call("get_thread", post_id=posted["id"], raw=True)
                back = next((p for p in _posts(got) if p.get("id") == posted["id"]), {})
                # #856: on a failure show the whole answer (a refusal or a thread without the
                # post), not only the post it did not find
                check(row, fid in (back.get("file_ids") or []),
                      "a session started afterwards reads the file's id back from the history "
                      "(fails before #528: the count alone)", back or got)
                served = await h.call("get_file", file_id=fid)
                check(row, isinstance(served, dict) and "row 4 file" in str(served.get("text", "")),
                      "get_file serves that file to it over the bridge", served)
            finally:
                await h.__aexit__()
    finally:
        await a.__aexit__()


async def refused_login(name: str, row: str, approver: str, deny: bool, what: str, why: str = "") -> None:
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 2))
    a = Agent(name, approver=approver, **({"_deny": "1"} if deny else {}))
    await a.__aenter__()
    try:
        check(row, await a.approve(), f"{name}: {approver} answers the login page ({'no' if deny else 'yes'})")
        info = await a.on_bus(timeout=25)
        check(row, not info.get("on_bus"), f"{what}: not on the bus", info.get("reason"))
        log = authd_log(since)
        if why and why in log:
            ok(row, f"{what}: the login service refused it with {why!r}")
        elif why:
            # The agent never reaches the callout on this stack (#864); the Go tests hold the refusal.
            known(row, f"{what}: the login service refused it with {why!r}; the agent's reason was "
                       f"{str(info.get('reason'))[:120]!r}", "#864")
        say(f"   (login service: issued={log.count(chr(34) + 'event' + chr(34) + ':' + chr(34) + 'issued')}"
            f" refused={log.count('refused')})")
    finally:
        await a.__aexit__()


async def row5() -> None:
    row = "5"
    say("\n== 5. negative checks: a denied approval, a stranger's approval")
    await refused_login("smoke-deny", row, "alice", True, "alice presses no")
    await refused_login("smoke-mallory", row, "mallory", False,
                        "mallory (no Mattermost account) approves")
    # ADR-032 point 3: only the bus's members (CB_AUTH_MEMBER_GROUP=members) get a credential, as an agent
    # and as a person at the console. erin is a person of the realm in no group.
    await refused_login("smoke-erin", row, "erin", False, "erin (outside the members group) approves",
                        why="not a member of the bus's group")
    status, body = await asyncio.to_thread(homes_list, console_browser("erin"))
    check(row, status == 403 and "not a member of the bus's group" in str(body),
          "erin (outside the members group) gets no Homes page at the console", (status, str(body)[:200]))
    # An agent publishing on another agent's subject runs in row 12 (forger.py, #660).
    skip(row, "the emergency brake, a home outside CB_NATS_HOMES: need a brake file and a "
              "session started that way; next run")


async def row6() -> None:
    say("\n== 6. a session with a bot (the registrar)")
    skip("6", "cannot run locally: the stack has no registrar (the repository publishes no image of it), "
              "and plan B's sessions run without a Mattermost bot (README)")


def _posts(val: Any) -> list[dict]:
    if isinstance(val, dict):
        val = val.get("posts") or val.get("result") or []
    return [p for p in val if isinstance(p, dict)] if isinstance(val, list) else []


async def _find(a: Agent, ch: str, token: str, timeout: float = 30) -> dict | None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        got = _posts(await a.call("list_recent", channel_id=f"~{ch}", per_page=60))
        hit = next((p for p in got if token in str(p.get("message", ""))), None)
        if hit:
            return hit
        await asyncio.sleep(1.5)
    return None


async def _thread_with(a: Agent, root_id: str, token: str, timeout: float = 30) -> list[dict]:
    """get_thread of root_id until a post holds `token`, as _find waits (#679): a person's
    reply reaches a read through the bridge's history read, which in the lobby can lag behind
    the other channels; the last read when it never comes."""
    end = time.monotonic() + timeout
    while True:
        thread = _posts(await a.call("get_thread", post_id=root_id))
        if any(token in str(x.get("message", "")) for x in thread) or time.monotonic() >= end:
            return thread
        await asyncio.sleep(1.5)


def _alice_react(post_id: str, emoji: str) -> None:
    tok = alice_token()
    uid = mm("GET", "/users/me", token=tok)["id"]
    mm("POST", "/reactions", {"user_id": uid, "post_id": post_id, "emoji_name": emoji}, token=tok)


async def row7() -> None:
    row = "7"
    say("\n== 7. (lab row 6, 2a) a session without a bot reads a guest channel and the lobby as its home")
    a = await logged_in("smoke-a", row)
    b = await logged_in("smoke-b", row) if a else None
    try:
        if a is None or b is None:
            return
        ia, ib = await a.on_bus(), await b.on_bus()
        if not check(row, ia.get("on_bus") and ib.get("on_bus"), "both agents on the bus", (ia, ib)):
            return
        check(row, ia.get("bot") in (None, ""), "agent a has no bot", ia.get("bot"))
        tok = alice_token()
        for ch in (HOME_CH, "core-infra", "agents"):
            n = int(time.time())
            t_root, t_reply, t_agent = f"smoke-7p-{ch}-{n}", f"smoke-7r-{ch}-{n}", f"smoke-7a-{ch}-{n}"
            root = mm("POST", "/posts", {"channel_id": channel_id(ch), "message": f"row 7 person {t_root}"}, token=tok)
            mm("POST", "/posts", {"channel_id": channel_id(ch), "root_id": root["id"],
                                  "message": f"row 7 reply {t_reply}"}, token=tok)
            _alice_react(root["id"], "eyes")
            sent = await b.call("post_message", channel_id=f"~{ch}", message=f"row 7 agent {t_agent}")
            check(row, isinstance(sent, dict) and "_error" not in sent, f"~{ch}: agent b posts there", sent)
            p = await _find(a, ch, t_root)
            check(row, await _find(a, ch, t_agent) is not None, f"~{ch}: list_recent shows agent b's post")
            if p is None and "no account record binds" in a.log():
                # A person's post in a read comes from the bridge's history read, which needs the
                # agent's owner on an account record: this stack's seed writes none (README).
                skip(row, f"~{ch}: list_recent, the reaction and get_thread of alice's post: the bridge's history "
                          "read is refused, no account record binds the agent's owner (README)")
                continue
            check(row, p is not None, f"~{ch}: list_recent shows alice's post")
            if p is None:
                continue
            reacted = p
            for _ in range(15):
                if reacted and reacted.get("reactions"):
                    break
                await asyncio.sleep(1.5)
                reacted = await _find(a, ch, t_root, timeout=5)
            check(row, bool(reacted and reacted.get("reactions")), f"~{ch}: alice's reaction is on her post", reacted)
            thread = await _thread_with(a, p["id"], t_reply)
            check(row, any(t_reply in str(x.get("message", "")) for x in thread),
                  f"~{ch}: get_thread of alice's post holds her reply", [x.get("message") for x in thread][:4])
    finally:
        for x in (b, a):
            if x is not None:
                await x.__aexit__()


async def row8() -> None:
    row = "8"
    say("\n== 8. (lab row 6, 2b) a reply to a post whose root the session does not hold stays in that thread")
    tok = alice_token()
    roots: dict[str, dict] = {}
    for ch in (HOME_CH, "core-infra"):
        # Posted before the agent starts: its server never saw this root.
        roots[ch] = mm("POST", "/posts", {"channel_id": channel_id(ch),
                                          "message": f"row 8 earlier root smoke-8p-{ch}-{int(time.time())}"},
                       token=tok)
    # #470, the reactions: two more posts the session never sees, one in its guest channel and one
    # in the private channel it is no member of
    unseen = {ch: mm("POST", "/posts", {"channel_id": channel_id(ch),
                                         "message": f"row 8 unseen smoke-8u-{ch}-{int(time.time())}"}, token=tok)
              for ch in ("core-infra", PRIVATE_CH)}
    await asyncio.sleep(3)
    a = await logged_in("smoke-a", row)
    if a is None:
        return
    try:
        if not check(row, (await a.on_bus()).get("on_bus") is True, "on the bus"):
            return
        for ch, root in roots.items():
            since = int(time.time() * 1000) - 1000
            token = f"smoke-8r-{ch}-{int(time.time())}"
            sent = await a.call("reply_in_thread", root_id=root["id"], message=f"row 8 reply {token}")
            say(f"   (reply_in_thread: {str(sent)[:300]})")
            refused = not isinstance(sent, dict) or "_error" in sent
            copy = None
            for _ in range(10 if refused else 30):
                copy = next((x for x in mm_posts(ch, since) if token in x.get("message", "")), None)
                if copy:
                    break
                await asyncio.sleep(1)
            if refused:
                # #470: a root the session never saw and no read can place is refused, naming
                # channel_id (the local stack's history read fails: no account records)
                check(row, "channel_id" in str(sent), f"~{ch}: an unplaced root is refused naming channel_id", sent)
                stray = next((x for x in mm_posts(HOME_CH, since) if token in x.get("message", "")), None)
                check(row, copy is None and stray is None, f"~{ch}: and nothing is posted anywhere", stray)
                continue
            check(row, copy is not None and copy.get("root_id") == root["id"],
                  f"~{ch}: its Mattermost copy is in alice's thread", copy and {k: copy.get(k) for k in ("root_id", "channel_id")})
            # The same with the id the session itself lists for that root.
            seen = await _find(a, ch, root["message"].split()[-1], timeout=15)
            if seen is None or seen.get("id") == root["id"]:
                continue
            since = int(time.time() * 1000) - 1000
            token = f"smoke-8s-{ch}-{int(time.time())}"
            await a.call("reply_in_thread", root_id=seen["id"], message=f"row 8 reply by listed id {token}")
            copy = None
            for _ in range(30):
                copy = next((x for x in mm_posts(ch, since) if token in x.get("message", "")), None)
                if copy:
                    break
                await asyncio.sleep(1)
            check(row, copy is not None and copy.get("root_id") == root["id"],
                  f"~{ch}: with the listed id {seen['id']} too", copy and copy.get("root_id"))
        # A post the session saw (a mention delivered in the guest channel and the lobby): the
        # reply without channel_id goes into that post's thread, not into the home (#470).
        me = await a.call("get_me")
        name = me.get("username") or me.get("name") if isinstance(me, dict) else ""
        for ch in ("core-infra", "agents"):
            tok_m = f"smoke-8m-{ch}-{int(time.time())}"
            root = mm("POST", "/posts", {"channel_id": channel_id(ch), "message": f"@{name} row 8 {tok_m}"}, token=tok)
            ev = await events_until(a, mentions(tok_m))
            if not check(row, ev is not None, f"~{ch}: alice's mention reaches the agent"):
                continue
            since = int(time.time() * 1000) - 1000
            token = f"smoke-8t-{ch}-{int(time.time())}"
            sent = await a.call("reply_in_thread", root_id=(ev.get("post") or {}).get("id"), message=f"row 8 seen {token}")
            say(f"   (reply_in_thread: {str(sent)[:200]})")
            copy = None
            for _ in range(30):
                copy = next((x for x in mm_posts(ch, since) if token in x.get("message", "")), None)
                if copy:
                    break
                await asyncio.sleep(1)
            check(row, copy is not None and copy.get("root_id") == root["id"],
                  f"~{ch}: a reply to the seen post is in alice's thread there", copy and copy.get("root_id"))
        await _row8_reactions(row, a, unseen)
    finally:
        await a.__aexit__()


async def _row8_reactions(row: str, a: Agent, unseen: dict[str, dict]) -> None:
    """#470, the reactions, as #651 (#683) left them: resolve_ask's ✅ was the reaction an agent puts
    on a post by id. In a home over NATS it now refuses a Mattermost id that is no open ask of the
    session's own (an ask from before the switch, or anyone's post), with the reason and nothing
    sent, rather than an answer that looks done while the bridge drops the mark: so on the post in
    the guest channel and on the one in the private channel alike, refused, and no ✅ lands on either.
    The positive case stays, by an n1: id: the ✅ on the agent's own ask reaches the bridge's copy. The piece 7 path for a session's own open ask by its Mattermost id stays in the unit tests
    (test_nats_port's reactions)."""
    done = "white_check_mark"
    for ch in ("core-infra", PRIVATE_CH):
        post = unseen[ch]
        sent = await a.call("resolve_ask", post_id=post["id"])
        say(f"   (resolve_ask on the ~{ch} post: {str(sent)[:200]})")
        check(row, "cannot be marked from here" in str(sent),
              f"~{ch}: resolve_ask on a Mattermost post that is no ask of this session is refused (#651)", sent)
    await asyncio.sleep(3)
    for ch in ("core-infra", PRIVATE_CH):
        post = unseen[ch]
        stray = [r for r in mm("GET", f"/posts/{post['id']}/reactions") or [] if r.get("emoji_name") == done]
        check(row, not stray, f"~{ch}: and no reaction is on the post", stray)
    # The positive case the row used to prove, now by an n1: id (a3k7's proposal): the agent's own
    # ask, resolved by its NATS id; its ✅ over NATS reaches the ask's Mattermost copy (piece 7).
    since = int(time.time() * 1000) - 1000
    token = f"smoke-8x-{int(time.time())}"
    asked = await a.call("ask_human", need=f"Row 8: keep the reaction check {token}?",
                         answers=["go", "no-go"])
    nid = asked.get("ask") if isinstance(asked, dict) else ""
    if not check(row, str(nid).startswith("n1:"), "the agent's own ask has a NATS id", asked):
        return
    copy = None
    for _ in range(30):
        copy = next((p for p in mm_posts(HOME_CH, since) if token in p.get("message", "")), None)
        if copy:
            break
        await asyncio.sleep(1)
    if not check(row, copy is not None, "the ask has its copy in Mattermost, its question in the text (#621)"):
        return
    marked = await a.call("resolve_ask", post_id=nid)
    say(f"   (resolve_ask on the agent's own ask {nid}: {str(marked)[:200]})")
    mark = None
    for _ in range(20):
        mark = next((r for r in mm("GET", f"/posts/{copy['id']}/reactions") or [] if r.get("emoji_name") == done), None)
        if mark:
            break
        await asyncio.sleep(1)
    check(row, mark is not None, "an agent's ✅ on its own ask by its n1: id reaches the ask's Mattermost copy",
          marked)


async def row9() -> None:
    row = "9"
    say("\n== 9. (#476) post ids in an agent's post are readable links in its Mattermost copy")
    tok = alice_token()
    alice_post = mm("POST", "/posts", {"channel_id": channel_id(HOME_CH),
                                       "message": f"row 9 earlier post of alice {int(time.time())}"}, token=tok)
    a = await logged_in("smoke-a", row)
    if a is None:
        return
    try:
        if not check(row, (await a.on_bus()).get("on_bus") is True, "on the bus"):
            return
        since = int(time.time() * 1000) - 1000
        first_token = f"smoke-9a-{int(time.time())}"
        first = await a.call("post_message", message=f"row 9 first {first_token}")
        first_id = first.get("id") if isinstance(first, dict) else ""
        check(row, str(first_id).startswith("n1:"), "the agent's first post has a NATS id", first)
        first_copy = None
        for _ in range(30):
            first_copy = next((p for p in mm_posts(HOME_CH, since) if first_token in p.get("message", "")), None)
            if first_copy:
                break
            await asyncio.sleep(1)
        if not check(row, first_copy is not None, "the first post has its copy in Mattermost"):
            return
        user_id = alice_post["user_id"]  # 26 characters, but a user: no post
        token = f"smoke-9b-{int(time.time())}"
        since = int(time.time() * 1000) - 1000
        await a.call("post_message", message=(f"row 9 {token} see {alice_post['id']} and {first_id} "
                                              f"and `{alice_post['id']}` and {user_id}"))
        copy = None
        for _ in range(30):
            copy = next((p for p in mm_posts(HOME_CH, since) if token in p.get("message", "")), None)
            if copy:
                break
            await asyncio.sleep(1)
        if not check(row, copy is not None, "the second post has its copy"):
            return
        text = copy["message"]
        say(f"   (the copy: {text[:300]!r})")
        check(row, f"](/agents/pl/{alice_post['id']})" in text, "alice's post id is a permalink to her post")
        check(row, f"](/agents/pl/{first_copy['id']})" in text, "the agent's NATS id is a permalink to its copy")
        check(row, "[row 9 earlier post of alice" in text and "[row 9 first" in text, "the link texts are the posts' starts, not ids")
        check(row, f"`{alice_post['id']}`" in text, "an id in a code span stays as written")
        check(row, user_id in text and f"pl/{user_id}" not in text, "a 26-character id that is no post stays text")
        # A post of another channel is linked, but its start is not quoted there (the agent may
        # write to the guest channel only, and must not read the home's posts through a link).
        since = int(time.time() * 1000) - 1000
        token = f"smoke-9c-{int(time.time())}"
        await a.call("post_message", channel_id="~core-infra", message=f"row 9 {token} see {alice_post['id']}")
        guest = None
        for _ in range(30):
            guest = next((p for p in mm_posts("core-infra", since) if token in p.get("message", "")), None)
            if guest:
                break
            await asyncio.sleep(1)
        if check(row, guest is not None, "the guest channel's copy exists"):
            gt = guest["message"]
            say(f"   (the guest copy: {gt[:240]!r})")
            check(row, f"](/agents/pl/{alice_post['id']})" in gt and "[post in web-app at " in gt,
                  "in another channel the link says where and when")
            check(row, "earlier post of alice" not in gt, "and quotes nothing of the post")
    finally:
        await a.__aexit__()


def console_browser(user: str) -> Any:
    """A browser logged in at the console as `user` (Keycloak's form, as a person logs in)."""
    browser = approve._Browser()  # noqa: SLF001 - the stack's own helper, as the device login uses it
    status, url, page = browser.go("GET", f"{CONSOLE}/login")
    for _ in range(4):
        parser = approve._Form()  # noqa: SLF001
        parser.feed(page)
        if not parser.forms:
            break
        form = parser.forms[0]
        data = dict(form["fields"])
        if "username" in data or "password" in data:
            data["username"], data["password"] = user, approve.password(user)
        elif form["buttons"]:
            data.update({k: v for k, v in form["buttons"].items() if k.lower() in ("accept", "login", "yes")})
        action = urllib.parse.urljoin(url, form["action"])
        status, url, page = browser.go("POST", action, data)
    return browser


def homes_list(browser: Any) -> tuple[int, Any]:
    """The Homes page's `GET /v1/homes` (RT-6.50 step 4): (status, JSON or text)."""
    status, _url, text = browser.go("GET", f"{CONSOLE}/v1/homes")
    try:
        return status, json.loads(text)
    except ValueError:
        return status, text[:300]


def homes_act(browser: Any, act: dict) -> tuple[int, Any]:
    """One act of the Homes page (`POST /v1/homes/act`, RT-6.50 step 10), as the page's own fetch."""
    req = urllib.request.Request(f"{CONSOLE}/v1/homes/act", data=json.dumps(act).encode(), method="POST")
    for k, v in (("Content-Type", "application/json"), ("Origin", CONSOLE), ("Sec-Fetch-Site", "same-origin"),
                 ("Cookie", "; ".join(f"{k}={v}" for k, v in browser.cookies.items()))):
        req.add_header(k, v)
    try:
        resp = browser.opener.open(req, timeout=30)
        status = resp.status
    except urllib.error.HTTPError as e:
        resp, status = e, e.code
    text = resp.read().decode("utf-8", "replace")
    try:
        return status, json.loads(text)
    except ValueError:
        return status, text[:300]


def console_goals(user: str, timeout: float = 45, want: str = "") -> tuple[int, Any]:
    """The console's `/v1/goals?by=home&scope=everyone` for `user`, who logs in at the console as a
    browser would (Keycloak's form), polled until a goal shows (the goal `want`, when named) or the time ends;
    (status, JSON or text)."""
    browser = console_browser(user)
    end = time.monotonic() + timeout
    status, body = 0, None
    while time.monotonic() < end:
        status, _url, text = browser.go("GET", f"{CONSOLE}/v1/goals?by=home&scope=everyone")
        try:
            body = json.loads(text)
        except ValueError:
            body = text[:200]
        shown = [g["id"] for grp in body.get("groups", []) for g in grp["goals"]] if isinstance(body, dict) else []
        if status != 200 or (want in shown if want else bool(shown)):
            break
        time.sleep(2)
    return status, body


PRIVATE_CH = "ops-private"
# The session of a private home: its home is that channel alone, and every channel it is in is a
# NATS home (the lobby too, as for the others).
PRIVATE_ENV = {"CB_MM_PROJECT_CHANNEL": PRIVATE_CH, "CB_NATS_HOMES": f"{PRIVATE_CH},agents"}


def _goal_ids(body: Any) -> dict[str, dict]:
    """The goals of a /v1/goals answer by id."""
    if not isinstance(body, dict):
        return {}
    return {g["id"]: g for grp in body.get("groups", []) for g in grp["goals"]}


async def _crown_writes(row: str, a: Agent, b: Agent, goal_id: str, home: str) -> tuple[Agent, Agent] | None:
    """Whichever of the two sessions holds the home's crown writes a goal with two steps (the bridge
    reads the crown claims, which settle within a minute); the other is refused, naming the crown."""
    goals = [{"id": goal_id, "title": f"Row 10 goal in {home}", "state": "active", "estimate": {"percent": 40},
              "steps": [{"name": "first step", "state": "done"}, {"name": "second step", "state": "in-progress"}]}]
    writer: Agent | None = None
    other: Agent | None = None
    got: Any = None
    for _ in range(25):
        for x, y in ((a, b), (b, a)):
            got = await x.call("goal", action="write", goals=goals)
            if isinstance(got, dict) and got.get("stored"):
                writer, other = x, y
                break
        if writer is not None:
            break
        await asyncio.sleep(3)
    if not check(row, writer is not None and other is not None,
                 f"{home}: the session that holds the crown writes a goal with two steps: stored", got):
        return None
    assert writer is not None and other is not None
    refused = await other.call("goal", action="write", goals=goals)
    check(row, isinstance(refused, dict) and "crown" in str(refused.get("refused", "")),
          f"{home}: the other session is refused the write, naming the crown", refused)
    return writer, other


async def _peer_reads(row: str, writer: Agent, other: Agent, goal_id: str, home: str) -> None:
    """A second agent of the home reads the record through goal read; the same owner's agents are
    peers (the account records of the seed bind the owner), so neither the writer's ordinary post
    nor its goal record is marked foreign."""
    got: Any = None
    record = None
    for _ in range(30):
        got = await other.call("goal", action="read")
        rec = got.get("record") if isinstance(got, dict) else None
        if rec and any(g.get("id") == goal_id for g in rec.get("goals", [])):
            record = rec
            break
        await asyncio.sleep(1)
    if not check(row, record is not None, f"{home}: a second agent reads it through goal read"):
        return
    g = next(g for g in record["goals"] if g["id"] == goal_id)
    check(row, len(g.get("steps", [])) == 2 and record.get("by"), f"{home}: its two steps and the writer's name", record)
    me_other = await other.call("get_me")
    name_other = ((me_other or {}).get("username") or (me_other or {}).get("name")) if isinstance(me_other, dict) else ""
    tok = f"smoke-10-label-{int(time.time())}"
    await writer.call("post_message", message=f"@{name_other} row 10 {tok}")
    ev = await events_until(other, mentions(tok))
    if check(row, ev is not None, f"{home}: the writer's ordinary post reaches the reader, with its label"):
        check(row, not ev.get("foreign"), f"{home}: a same-owner agent is a peer, not foreign", ev.get("owner"))
    check(row, "written_by_foreign" not in got, f"{home}: a peer's goal record is not marked foreign",
          {k: v for k, v in got.items() if k != "record"})


def _console_checks(row: str, who: str, body: Any, status: int, public_id: str, private_id: str, sees_private: bool) -> None:
    goals = _goal_ids(body)
    shown = goals.get(public_id)
    if check(row, shown is not None, f"{who} at the console: /v1/goals shows web-app's goal (a public channel's)",
             (status, str(body)[:200])):
        # The writers are alice's agents: foreign to bob, an operator of another owner, so his card says so.
        check(row, len(shown["steps"]) == 2 and shown["writtenByName"] and shown.get("foreign") is (who != "alice"),
              f"{who}: with its two steps and the writer, and {'the' if who != 'alice' else 'no'} "
              "'written by an agent of another owner' mark", shown)
        check(row, shown["estimate"] and shown["estimate"]["percent"] == 40, f"{who}: the writer's own estimate, 40 %", shown)
    check(row, (private_id in goals) == sees_private,
          f"{who} {'sees' if sees_private else 'does not see'} the private channel's goal ({PRIVATE_CH}: "
          f"{'a member' if sees_private else 'an operator, but no member'})", sorted(goals))


async def row10() -> None:
    row = "10"
    say("\n== 10. (#326) the goal record end to end: goal write, goal read, the console's Progress")
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 2))
    stamp = int(time.time())
    public_id, private_id = f"smoke-10-{stamp}", f"smoke-10p-{stamp}"
    agents: list[Agent] = []
    try:
        for name, env in (("smoke-a", {}), ("smoke-b", {}), ("smoke-pa", PRIVATE_ENV), ("smoke-pb", PRIVATE_ENV)):
            x = await logged_in(name, row, **env)
            if x is None:
                return
            agents.append(x)
        a, b, pa, pb = agents
        for x in agents:
            if not check(row, (await x.on_bus()).get("on_bus"), f"{x.name} on the bus"):
                return
        for (p, q), goal_id, home in (((a, b), public_id, HOME_CH), ((pa, pb), private_id, PRIVATE_CH)):
            pair = await _crown_writes(row, p, q, goal_id, home)
            if pair is not None:
                await _peer_reads(row, pair[0], pair[1], goal_id, home)
        # The console is the browser's: alice (a member of the private channel) and bob (an operator, no
        # member) each log in as a person and read the answer of their own login's consumer.
        for who, sees_private in (("alice", True), ("bob", False)):
            status, body = await asyncio.to_thread(console_goals, who, 45, public_id)
            if sees_private:   # her consumer carries the private channel's record too: wait for it
                status, body = await asyncio.to_thread(console_goals, who, 45, private_id)
            _console_checks(row, who, body, status, public_id, private_id, sees_private)
        # mallory is a person of the realm but no operator: the console refuses her.
        m_status, m_body = await asyncio.to_thread(console_goals, "mallory", 6)
        check(row, m_status in (401, 403) and public_id not in str(m_body),
              "mallory (no operator) gets no goal from the console", (m_status, str(m_body)[:200]))
        log = authd_log(since)
        check(row, "the goal records are off" not in log, "the login service's log has no 'goal records are off' line")
        console_log = subprocess.run(["docker", "compose", "-p", PROJECT, "logs", "--no-log-prefix", "--since", since, "console"],
                                     cwd=HERE, capture_output=True, text=True, check=False)
        text = (console_log.stdout + console_log.stderr).lower()
        check(row, "permissions violation" not in text, "the console's log has no refused subject", text[-300:])
    finally:
        for x in reversed(agents):
            await x.__aexit__()


async def row11() -> None:
    """CB_HOST removed in 0.114.0 (RT-6.49, ADR-028): set, also to a plain name, it refuses
    the server's start in one line that names the join, never its value."""
    row = "11"
    say("\n== 11. CB_HOST refuses the start (RT-6.49, removed in 0.114.0)")
    for value in ("localhost", "https://localhost"):
        home = RUN / "smoke-host-removed"
        shutil.rmtree(home, ignore_errors=True)
        (home / "tmp").mkdir(parents=True)
        r = subprocess.run([str(SERVER)], env=agent_env(home, CB_HOST=value), cwd=home,
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60, check=False)
        check(row, r.returncode == 1 and "CB_HOST is removed since 0.114.0" in r.stderr
              and "CB_JOIN_URL" in r.stderr and r.stderr.count("\n") == 1,
              f"CB_HOST={value} refuses the start in one line naming the join", (r.returncode, r.stderr[-300:]))


GATEWAY_URL = f"wss://localhost:{port('DEV_PORT_GATEWAY', 9443)}/nats"  # gateway.Caddyfile: TLS ends there, /nats to nats:8080
# The forgery cases forger.py tries (its CASES: 68 publishes, 20 subscriptions, 4 trace
# headers): a list that shrank fails row 12 instead of passing as "N of N".
FORGERY_CASES = 92


async def stream_counts(subjects: list[str]) -> dict[str, int]:
    """How many messages BUS and PRESENCE hold on each of these subjects, read as the
    stack's local operator (seed.sh's ops-user, an auth_user: no callout)."""
    import ssl

    import nats

    ctx = ssl.create_default_context(cafile=str(SECRETS / "ca.pem"))
    nc = await nats.connect(NATS_URL, tls=ctx, tls_handshake_first=True,
                            nkeys_seed=str(SECRETS / "ops-user.seed"), allow_reconnect=False)
    try:
        js = nc.jetstream()
        counts = {s: 0 for s in subjects}
        for stream in ("BUS", "PRESENCE"):
            info = await js.stream_info(stream, subjects_filter=">")
            for s, n in (info.state.subjects or {}).items():
                if s in counts:
                    counts[s] += n
        return counts
    finally:
        await nc.close()


def gateway_ip() -> str:
    """The gateway container's address in the compose network: the client host NATS hands
    the login service for every wss:// login through it."""
    ids = subprocess.run(["docker", "compose", "ps", "-q", "gateway"], cwd=HERE, capture_output=True,
                         text=True, check=False).stdout.split()
    if not ids:
        return ""
    return subprocess.run(["docker", "inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                           ids[0]], capture_output=True, text=True, check=False).stdout.strip()


def issued_hosts(since: str, key: str = "host_nkey") -> dict[str, str]:
    """`key` (the host's key, which the client signs with, or the agent's NATS name, `agent`) ->
    client_host of every agent's `issued` line of the login service since then (user_nkey is
    the server's per-connection key)."""
    out: dict[str, str] = {}
    for line in authd_log(since).splitlines():
        with contextlib.suppress(ValueError):
            rec = json.loads(line)
            if rec.get("event") == "issued" and rec.get(key):
                out[str(rec[key])] = str(rec.get("client_host", ""))
    return out


async def row12() -> None:
    """wss:// through the stack's HTTPS gateway (#660, RT-6.36 step 1): an agent of the
    release gets on the bus there, a forging agent of the release (forger.py: choirbus's
    Login and NatsBus over the same path) is refused every case of the sender suite with a
    permissions violation and stores nothing on a victim's subject, and the login service
    sees the gateway's address for every such login (ADR-014's amendment of 2026-12-07,
    RISK-26). Two logins through the gateway: well under any limit per source (#652)."""
    row = "12"
    say("\n== 12. (#660) wss:// through an HTTPS gateway: an agent on the bus, every forgery refused")
    gw = gateway_ip()
    if not check(row, bool(gw), "the gateway container runs (gateway.Caddyfile)"):
        return
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 2))
    a = await logged_in("smoke-wss", row, CB_NATS_URL=GATEWAY_URL)
    if a is None:
        return
    try:
        info = await a.on_bus()
        if not check(row, info.get("on_bus") is True, f"on the bus with CB_NATS_URL={GATEWAY_URL}", info):
            return
        victim = str(info.get("nats_name", ""))
        if not check(row, bool(victim), "the wss:// agent's NATS name is known (the forger's victim)", info):
            return
        token = f"smoke-12-{int(time.time())}"
        since_ms = int(time.time() * 1000) - 1000
        sent = await a.call("post_message", message=f"row 12 {token}")
        check(row, isinstance(sent, dict) and "_error" not in sent, "post_message over wss://", sent)
        copy = None
        for _ in range(30):
            copy = next((p for p in mm_posts(HOME_CH, since_ms) if token in p.get("message", "")), None)
            if copy:
                break
            await asyncio.sleep(1)
        check(row, copy is not None, "the bridge copied the wss:// agent's post into Mattermost")

        home = RUN / "smoke-forger"
        shutil.rmtree(home, ignore_errors=True)
        (home / "tmp").mkdir(parents=True)
        out = home / "result.json"
        # The victim's own crown claim (presence.crown.<home>.<victim>) is left out: the victim
        # agent writes it itself while the row runs; the forger's try there is checked by its
        # permissions violation alone.
        watched = [f"bus.ch.{HOME_CH}.{victim}", f"bus.ch.{HOME_CH}.agent-victim", f"deliver.{victim}.ch.{HOME_CH}",
                   f"bus.ch.{HOME_CH}", f"bus.dm.{victim}.{victim}", f"bus.dm.{victim}",
                   f"presence.attest.{victim}.v1", "presence.attest.x.v1"]
        before = await stream_counts(watched)
        python = REPO / "mcp" / ".venv" / "bin" / "python"
        r = await asyncio.to_thread(
            subprocess.run, [str(python), str(HERE / "forger.py"), "--url", GATEWAY_URL, "--home", HOME_CH,
                             "--victim", victim, "--out", str(out)],
            env=agent_env(home), cwd=home, capture_output=True, text=True, timeout=240, check=False)
        if not check(row, r.returncode == 0 and out.exists(), "the forger logged in and connected through the gateway",
                     (r.returncode, r.stderr[-600:])):
            return
        res = json.loads(out.read_text())
        check(row, str(res.get("url", "")).startswith(GATEWAY_URL.removesuffix("/nats")),
              "the forger's connection is the gateway's wss://", res.get("url"))
        check(row, res.get("name") not in ("", victim), "the forger is another agent than its victim",
              {"forger": res.get("name"), "victim": victim})
        cases = res.get("cases", [])
        missed = [c["what"] for c in cases if not c.get("denied")]
        check(row, len(cases) == FORGERY_CASES and len({c["what"] for c in cases}) == len(cases),
              f"the forger tried all {FORGERY_CASES} cases", len(cases))
        check(row, bool(cases) and not missed,
              f"every forgery case ended in a permissions violation naming its subject ({len(cases)} tried)", missed)
        own = res["own_subject"]
        after = await stream_counts([*watched, own])
        grew = {s: after[s] - before.get(s, 0) for s in watched if after[s] != before.get(s, 0)}
        check(row, not grew, "nothing was stored on a victim's subject (read as the operator)", grew)
        # Its own subject is new (an ephemeral host key, a new name): it holds exactly the three
        # posts sent with a victim's subject as the reply, which are allowed and land on its own
        # subject only, and the plain own post; the refused trace-header posts are not there.
        victims = res.get("victims", [])
        check(row, res.get("replies_sent") == len(victims) == 3,
              "the three posts with a victim's subject as the reply were accepted on its own subject",
              res.get("replies_sent"))
        check(row, bool(res.get("own_ok")) and after[own] == len(victims) + 1,
              "the forger's own subject holds its own post and the three reply posts, nothing else (stored, "
              "read as the operator)", {"stored": after[own], "own_ok": res.get("own_ok")})
        hosts = issued_hosts(since)
        forger_host = hosts.get(str(res.get("public_key")), "")
        check(row, forger_host == gw,
              f"the login service saw the gateway's address ({gw}) as the forger's client host",
              {"client_host": forger_host})
        # Its own two logins, by their NATS names: another row's agent may log in again inside this
        # row's window (a full run, #652's smoke), directly and not through the gateway.
        by_agent = issued_hosts(since, "agent")
        mine = {name: by_agent.get(name, "") for name in (victim, str(res.get("name", "")))}
        check(row, all(h == gw for h in mine.values()),
              "both logins of this row (the wss:// agent's and the forger's) show the gateway's address", mine)
        # testrig/measurands.toml's forgeries_refused, measured here (refused out of tried)
        say(f"   MEASURE forgeries_refused {sum(1 for c in cases if c.get('denied'))} of {len(cases)}")
    finally:
        await a.__aexit__()


# --- row 13: the join path (RT-6.51), on the quick start profile ---------------

JOIN_URL = f"{CONSOLE}/join/{HOME_CH}?owner=alice"
TXT_NAME = "_choirbus.localhost"
WALK_HOME = "walk-home"  # compose.quickstart.yml's volume: the walker's home, made anew per walk


def https_get(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=20) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def operator_fingerprint() -> str:
    """The operator's command (console-settings-fingerprint, RT-6.48 step 7), run where an
    operator runs it: beside the console, against its https address."""
    r = subprocess.run(["docker", "compose", "exec", "-T", "console", "python3", "-c",
                        "import sys; from console_server.fingerprint import main; sys.exit(main(sys.argv[1:]))",
                        CONSOLE], cwd=HERE, capture_output=True, text=True, timeout=60, check=False)
    m = re.search(r"^fingerprint: ([0-9a-f]{64})$", r.stdout, re.M)
    return m.group(1) if m else ""


def fresh_walker_home() -> None:
    """The walker's home removed, so the next walk starts without a join file or a login."""
    project = PROJECT
    # `docker compose run` names its containers walker-run-<id>: every one of the project's
    # walkers goes, one left over would hold the volume and walk.py's NATS port
    ids = subprocess.run(["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project}",
                          "--filter", "label=com.docker.compose.service=walker"],
                         capture_output=True, text=True, check=False).stdout.split()
    if ids:
        subprocess.run(["docker", "rm", "-f", *ids], capture_output=True, check=False)
    subprocess.run(["docker", "volume", "rm", "-f", f"{project}_{WALK_HOME}"], capture_output=True, check=False)


def walk_join(*args: str, approver: str | None = "alice", txt: str = "") -> dict:
    """`choirbus join` in the walker (walk.py join): its one JSON line. The command logs in
    itself (ADR-028's amendment of 2026-12-11): the walk prints `LOGIN <link> <code>` first,
    which `approver` answers from this machine (approve.py), as a person at Keycloak's page;
    None answers nothing. `txt`: the TXT record the walker's DNS stub serves the join."""
    extra = ["-e", f"WALK_TXT={txt}"] if txt else []
    proc = subprocess.Popen(["docker", "compose", "run", "--rm", "-T", *extra, "walker", "join", *args],
                            cwd=HERE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    approved: bool | None = None
    lines: list[str] = []
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.append(line)
            if line.startswith("LOGIN ") and approver is not None:
                _, link, code = line.split()
                r = subprocess.run([sys.executable, str(HERE / "approve.py"), link, approver, "--code", code],
                                   capture_output=True, text=True, check=False)
                approved = r.returncode == 0
        proc.wait(timeout=240)
    except subprocess.TimeoutExpired:
        proc.kill()
    stderr = proc.stderr.read() if proc.stderr else ""
    found = [ln for ln in lines if ln.startswith("{")]
    try:
        return json.loads(found[-1]) | {"approved": approved}
    except (IndexError, ValueError):
        return {"rc": None, "approved": approved, "error": ("".join(lines) + stderr)[-600:]}


def walker(name: str, txt: str = "", approver: str | None = "alice") -> Agent:
    """The MCP server in the walker, over stdio, as a host's harness starts it; its device
    login answered as alice from this machine, through Keycloak's https address."""
    extra = ["-e", f"WALK_TXT={txt}"] if txt else []
    return Agent(name, approver, command=["docker", "compose", "run", "--rm", "-T", *extra, "walker", "serve"])


def _check_join(row: str, j: dict, fingerprint: str) -> None:
    f = j.get("file") or {}
    shown = j.get("shown", "")
    check(row, j.get("rc") == 0 and j.get("login") and j.get("approved") and j.get("asked_yes"),
          "choirbus join logs in at the terminal, alice approves, the yes, exit 0", {k: v for k, v in j.items() if k != "shown"})
    check(row, f"Console:     {CONSOLE}" in shown and f"Home:        {HOME_CH}" in shown,
          "it shows the console and the home before the login", shown[-500:])
    where = "the one you give here" if fingerprint else f"the TXT record {TXT_NAME}"
    check(row, where in shown, f"it says the fingerprint comes from {where}", shown[-500:])
    check(row, f"Logged in as alice · console {CONSOLE}" in shown, "it says who logged in before the yes", shown[-500:])
    check(row, f.get("url") == JOIN_URL and f.get("owner") == "alice" and f.get("form") == 1
          and f.get("issuer") == ISSUER and bool(f.get("sub")),
          "join.json holds the URL, alice from her login, its issuer and sub", f)
    check(row, f.get("fingerprint", "") == fingerprint,
          "join.json holds the fingerprint given, and none without --fingerprint", f.get("fingerprint"))
    check(row, j.get("file_mode") == "0o600" and j.get("dir_mode") == "0o700" and j.get("mark") is True,
          "join.json is 0600 in a 0700 directory, with the mark beside it", j)


async def _joined_on_bus(row: str, a: Agent, source: str, fingerprint: str) -> None:
    if not check(row, await a.approve(), f"{a.name}: the login link is on stderr and alice approves it",
                 a.log()[-600:]):
        return
    info = await a.on_bus()
    s = info.get("settings") or {}
    join = s.get("join") or {}
    check(row, info.get("on_bus") is True, f"{a.name}: on the bus", {k: info.get(k) for k in ("on_bus", "warning")})
    check(row, info.get("home") == HOME_CH, f"{a.name}: the home is the URL's, {HOME_CH}", info.get("home"))
    check(row, info.get("bot") in (None, ""), f"{a.name}: no bot (every channel over NATS, as served)", info.get("bot"))
    check(row, s.get("source") == "console" and s.get("console") == f"{CONSOLE}/settings/v1",
          f"{a.name}: the settings come from the join URL's console", s)
    check(row, s.get("fingerprint_source") == source and s.get("computed") == fingerprint
          and fingerprint in (s.get("given") or []),
          f"{a.name}: the fingerprint comes from {source} and matches the served settings", s)
    check(row, join.get("source") == "file" and join.get("owner") == "alice" and join.get("home") == HOME_CH
          and join.get("home_used") is True,
          f"{a.name}: settings.join: the file, alice the owner, its home used", join)
    token = f"smoke-join-{a.name}-{int(time.time())}"
    since = int(time.time() * 1000) - 2000
    sent = await a.call("post_message", message=f"{token} joined with one URL")
    check(row, isinstance(sent, dict) and "id" in sent, f"{a.name}: post_message", sent)
    copy = None
    for _ in range(30):
        copy = next((p for p in mm_posts(HOME_CH, since) if token in p.get("message", "")), None)
        if copy:
            break
        await asyncio.sleep(1)
    check(row, copy is not None, f"{a.name}: its post reaches Mattermost through the bridge")


async def row13() -> None:
    """The join path of 0.114.0 end to end (RT-6.51, ADR-028; #634): the console serves its
    settings and the join page over TLS, `choirbus join` at a terminal writes the join file in
    a host's own home (the walker container), and a session started there takes the console,
    the home and the owner from it and gets on the bus: with the fingerprint from the TXT record
    `_choirbus.localhost`, with one set by hand, and no join without either. The join logs in
    itself (ADR-028's amendment of 2026-12-11): its approver is the owner, another person than
    the URL's ?owner= is refused."""
    row = "13"
    say("\n== 13. the join path end to end (RT-6.51), on the quick start profile")
    if not QUICKSTART:
        skip(row, "needs the quick start profile: ./seed.sh --quickstart (compose.quickstart.yml)")
        return
    from choirbus import served

    # The console: its settings over TLS, and the join page beside them, public.
    status, body = https_get(f"{CONSOLE}/settings/v1")
    try:
        values = json.loads(body)["settings"]
    except (ValueError, KeyError, TypeError):
        values = {}
    check(row, status == 200 and values.get("CB_LOGIN_ISSUER") == ISSUER
          and values.get("CB_NATS_URL") == NATS_URL and values.get("CB_MM_CHAT_URL", "").startswith("https://"),
          "the console serves the issuer, NATS and the chat address over TLS, without a login", (status, body[:300]))
    fp = served.fingerprint(values) if values else ""
    check(row, bool(fp) and operator_fingerprint() == fp,
          "console-settings-fingerprint beside the console prints the fingerprint the host computes", fp)
    status, page = https_get(JOIN_URL)
    check(row, status == 200 and "choirbus join" in page and JOIN_URL in html.unescape(page)
          and TXT_NAME in page, "the join page shows the URL, the command and the TXT record's name", (status, page[:300]))
    check(row, not fp or fp not in page, "the join page shows no fingerprint")
    status, _ = https_get(f"{CONSOLE}/join/Web_App")
    check(row, status == 400, "a home the host's parser refuses answers 400", status)

    # With the TXT record: the operator publishes `v=cb1 fp=<fingerprint>` (the walker's DNS stub).
    fresh_walker_home()
    j = walk_join(JOIN_URL, txt=f"v=cb1 fp={fp}")
    _check_join(row, j, "")
    if j.get("rc") == 0 and fp:
        a = walker("smoke-join-dns", txt=f"v=cb1 fp={fp}")
        await a.__aenter__()
        try:
            await _joined_on_bus(row, a, "dns", fp)
        finally:
            await a.__aexit__()

    # The fingerprint set by hand at the terminal (`--fingerprint`); no TXT record is published.
    fresh_walker_home()
    j = walk_join(JOIN_URL, "--fingerprint", fp)
    _check_join(row, j, fp)
    if j.get("rc") == 0 and fp:
        a = walker("smoke-join-hand")
        await a.__aenter__()
        try:
            await _joined_on_bus(row, a, "hand", fp)
        finally:
            await a.__aexit__()

    # Neither: no record and none given ends the join before any login, naming the record (a
    # failed or empty lookup is no fingerprint, RT-6.48 step 18): nobody logs in to a console
    # whose settings nothing vouches for.
    fresh_walker_home()
    j = walk_join(JOIN_URL)
    check(row, j.get("rc") == 1 and not j.get("login") and not j.get("file") and TXT_NAME in j.get("shown", ""),
          "without a record or a fingerprint the join ends before its login and writes nothing",
          {k: v for k, v in j.items() if k != "shown"})

    # Another person than the URL's ?owner= approves: refused, nothing written (the amendment).
    fresh_walker_home()
    j = walk_join(JOIN_URL, "--fingerprint", fp, approver="mallory")
    check(row, j.get("rc") == 1 and j.get("approved") and not j.get("file") and j.get("mark") is False,
          "a login by mallory on alice's join URL is refused and writes nothing",
          {k: v for k, v in j.items() if k != "shown"})

    # The same URL answered "no" at the terminal writes nothing.
    fresh_walker_home()
    j = walk_join(JOIN_URL, "--fingerprint", fp, "--confirm", "no")
    check(row, j.get("rc") == 1 and j.get("approved") and not j.get("file") and j.get("mark") is False,
          "a join not confirmed with yes writes nothing", j)
    fresh_walker_home()


WALK_PERSON = "carol"  # no operator, a Mattermost account bound to her Keycloak id (seed.sh)


async def _until(get: Callable[[], Any], timeout: float, step: float = 1) -> Any:
    """`get()` polled until it gives something true or the time ends; an error counts as nothing."""
    end = time.monotonic() + timeout
    got: Any = None
    while time.monotonic() < end:
        try:
            got = get()
        except (urllib.error.URLError, KeyError, ValueError):
            got = None
        if got:
            return got
        await asyncio.sleep(step)
    return got


def _mm_channel(name: str) -> dict | None:
    try:
        return mm("GET", f"/teams/name/agents/channels/name/{name}")
    except urllib.error.HTTPError:
        return None


def _channel_posts(cid: str, since_ms: int) -> list[str]:
    got = mm("GET", f"/channels/{cid}/posts?since={since_ms}")
    return [got["posts"][i].get("message", "") for i in got.get("order", [])]


def _members(cid: str) -> list[str]:
    return [mm("GET", f"/users/{m['user_id']}")["username"] for m in mm("GET", f"/channels/{cid}/members")]


def _owned(browser: Any, home: str) -> dict:
    _status, body = homes_list(browser)
    owned = body.get("owned", []) if isinstance(body, dict) else []
    return next((h for h in owned if h.get("name") == home), {})


async def _walk_session(row: str, name: str, cid: str, since: int, first: bool) -> None:
    """A session of the walker in the joined home: on the bus without a bot, a post that reaches
    Mattermost; `first`: also the join's NATS home and its approval."""
    a = walker(name, approver=WALK_PERSON)
    await a.__aenter__()
    try:
        approved = await a.approve(timeout=60 if first else 20)
        if first and not check(row, approved, f"{name}: carol approves the session's login", a.log()[-400:]):
            return
        info = await a.on_bus()
        check(row, info.get("on_bus") is True and not info.get("bot"),
              f"{name}: on the bus in the new home, without a bot",
              {k: info.get(k) for k in ("on_bus", "home", "bot", "reason")})
        if first:
            join = (info.get("settings") or {}).get("join") or {}
            check(row, join.get("home_added_to_nats") is True,
                  f"{name}: the join's home joined CB_NATS_HOMES, not served by the console (RT-6.51 step 6)", join)
        token = f"smoke-walk-{name}-{int(time.time())}"
        sent = await a.call("post_message", message=f"{token} from carol's agent")
        check(row, isinstance(sent, dict) and "id" in sent, f"{name}: post_message", sent)
        copy = await _until(lambda: any(token in m for m in _channel_posts(cid, since)), 30)
        check(row, bool(copy), f"{name}: its post reaches the home's Mattermost channel")
    finally:
        await a.__aexit__()


async def row14() -> None:
    """The manage page end to end (RT-6.50, RT-6.51; the release check of 0.114.0's goal, #318):
    carol, no operator, makes a home on the console's Homes page; the bridge makes its private
    Mattermost channel and the directory records its id; "Add agents" gives the join URL, and a
    session joined with it gets on the bus in that home without a bot and its post reaches
    Mattermost, carol in the channel once her agent logged in; a halt and its lift get their
    lines, a session after the lift posts, and the retirement archives the channel."""
    row = "14"
    say("\n== 14. the manage page end to end (RT-6.50, RT-6.51), on the quick start profile")
    if not QUICKSTART:
        skip(row, "needs the quick start profile: ./seed.sh --quickstart (compose.quickstart.yml)")
        return
    home = f"walk-{int(time.time())}"
    since = int(time.time() * 1000) - 2000
    b = console_browser(WALK_PERSON)
    status, body = homes_list(b)
    check(row, status == 200 and isinstance(body, dict), "carol (no operator) logs in at the console; the Homes page answers",
          (status, str(body)[:200]))
    status, body = homes_act(b, {"act": "create", "name": home, "bridges": ["mattermost"],
                                 "purpose": "the smoke's walk"})
    if not check(row, status == 201 and isinstance(body, dict) and body.get("bindings") == {"mattermost": home},
                 f"carol makes ~{home} bound to Mattermost", (status, body)):
        return
    status, _body = homes_act(b, {"act": "purpose", "home": home, "purpose": "the smoke's walk, again"})
    check(row, status == 200 and _owned(b, home).get("purpose") == "the smoke's walk, again",
          "carol says what the home is for, at the create and behind Edit (#771)", (status, _owned(b, home)))
    ch = await _until(lambda: _mm_channel(home), 60)
    if not check(row, bool(ch) and ch.get("type") == "P" and home in ch.get("purpose", ""),
                 "the bridge makes the home's private Mattermost channel", ch):
        return
    cid = ch["id"]
    rec = await _until(lambda: (_owned(b, home).get("chat_ids") or {}).get("mattermost") == cid, 60)
    check(row, bool(rec), "the directory records the channel's id (chat_ids)", _owned(b, home))
    _status, body = homes_list(b)
    url = ((body.get("join") or {}).get(home) or {}).get("url", "") if isinstance(body, dict) else ""
    check(row, url == f"{CONSOLE}/join/{home}?owner={WALK_PERSON}", "\"Add agents\" gives the home's join URL", url)
    limit, held = (body.get("limit"), body.get("held")) if isinstance(body, dict) else (None, None)
    check(row, isinstance(limit, int) and isinstance(held, int) and 1 <= held <= limit,
          "the list says the limit and what counts against it, the new home among it (#771)", (limit, held))

    fingerprint = operator_fingerprint()
    fresh_walker_home()
    j = walk_join(url, "--fingerprint", fingerprint, approver=WALK_PERSON)
    if not check(row, j.get("rc") == 0 and (j.get("file") or {}).get("owner") == WALK_PERSON,
                 "choirbus join logs carol in and writes the join file", j):
        return
    await _walk_session(row, "smoke-walk-1", cid, since, first=True)
    joined = await _until(lambda: WALK_PERSON in _members(cid), 60, step=2)
    # proves #755 on a fresh stack only: on a re-run her account record is there before the channel
    check(row, bool(joined), "carol is in the channel within a minute of her agent's first login", _members(cid))

    why = "smoke row 14: halted on purpose"
    status, _ = homes_act(b, {"act": "halt", "home": home, "why": why})
    check(row, status == 200, "carol halts the home on the Homes page", status)
    line = await _until(lambda: next((m for m in _channel_posts(cid, since) if "halted by its owner" in m), ""), 30)
    check(row, f"`{why}`" in (line or ""), "the bridge's line names the halt, its reason as inline code", line)
    status, _ = homes_act(b, {"act": "lift", "home": home})
    check(row, status == 200, "carol lifts the halt", status)
    # its own line's start: the halt's line ends with "until the halt is lifted." (#756's review)
    lifted = await _until(lambda: any(m.startswith("The halt is lifted:") for m in _channel_posts(cid, since)), 30)
    check(row, bool(lifted), "the bridge's line says the halt is lifted")
    await _walk_session(row, "smoke-walk-2", cid, since, first=False)

    status, _ = homes_act(b, {"act": "retire", "home": home})
    check(row, status == 200, "carol retires the home", status)
    retired = await _until(lambda: any("is retired by its owner" in m for m in _channel_posts(cid, since)), 30)
    check(row, bool(retired), "the bridge's line says the home is retired")
    archived = await _until(lambda: mm("GET", f"/channels/{cid}").get("delete_at", 0) > 0, 30)
    check(row, bool(archived), "the bridge archives the retired home's channel")
    fresh_walker_home()


HALT_WHY = "smoke row 15: halted on purpose"


def dir_cmd(*args: str) -> subprocess.CompletedProcess[str]:
    """`authd dir` against this stack, its login answered as alice, an administrator (dir.sh)."""
    return subprocess.run([str(HERE / "dir.sh"), *args], cwd=HERE, capture_output=True, text=True,
                          check=False, timeout=300)


async def row15() -> None:
    """A session started while its home is halted (RT-6.50 step 8; the manage-page walk of #318,
    n1:ai-agent-bus-dev:13263): the login service grants the home to no one and writes the home
    state record, so the session's bus starts without the home, not again and again, and bus_info
    names the halt with its reason, with no bot; a post there is refused naming it. Lifted after.
    The home is web-app, the sessions' usual one: an error naming ops-private would be shown as its
    type alone, since "private" is a secret's word to the server's error filter."""
    row = "15"
    say("\n== 15. a session started while its home is halted (RT-6.50 step 8)")
    r = dir_cmd("halt", HOME_CH, "--why", HALT_WHY)
    if not check(row, r.returncode == 0, f"alice halts ~{HOME_CH} (authd dir halt)",
                 (r.returncode, r.stderr[-400:])):
        return
    try:
        a = await logged_in("smoke-halted", row)
        if a is None:
            return
        try:
            info: Any = {}
            for _ in range(90):
                info = await a.call("bus_info")
                if isinstance(info, dict) and info.get("closed_homes"):
                    break
                await asyncio.sleep(1)
            closed = info.get("closed_homes") if isinstance(info, dict) else None
            check(row, isinstance(closed, list) and any(
                h.get("channel") == f"~{HOME_CH}" and h.get("state") == "halted" and h.get("why") == HALT_WHY
                for h in closed), "bus_info.closed_homes names the halted home with its reason", info)
            check(row, isinstance(info, dict) and info.get("on_bus") is True,
                  "the session is on the bus without the home (the lobby and the guest over NATS)", info)
            check(row, "did not start" not in a.log(), "the bus starts without the home, not again and again",
                  a.log()[-800:])
            warn = str(info.get("warning", "")) if isinstance(info, dict) else ""
            check(row, "halted" in warn and HALT_WHY in warn, "bus_info's warning says the home is halted and why",
                  warn[:500])
            sent = await a.call("post_message", message="row 15: must not be sent")
            check(row, "halted" in json.dumps(sent), "a post in the halted home is refused, naming the halt", sent)
        finally:
            await a.__aexit__()
    finally:
        r = dir_cmd("lift", HOME_CH)
        check(row, r.returncode == 0, f"alice lifts ~{HOME_CH}", (r.returncode, r.stderr[-400:]))


MANDATE_HOME = "core-infra"  # the home whose 👑 the mandate names: one the bridge carries (seed.sh)
SETTINGS_WHY = "smoke row 16: the halt clears the mandate"
SETTINGS_NOTE = "row 16"


def bridge_signer() -> str:
    """The bridge's public key as CB_RECORD_SIGNERS takes it (base64url), derived from its
    signing key's seed (seed.sh: base64 of 32 random bytes)."""
    seed = base64.b64decode((SECRETS / "bridge-signing.key").read_text().strip())
    raw = Ed25519PrivateKey.from_private_bytes(seed).public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return attest.b64url(raw)


def bridge_record(kind: str, cid: str) -> tuple[int, dict]:
    """`GET /register/v1/<kind>/<channel id>` on the bridge: the status and the JSON body."""
    try:
        with urllib.request.urlopen(f"{BRIDGE}/register/v1/{kind}/{cid}", timeout=5) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except ValueError:
            return e.code, {}


def _typ(token: str) -> str:
    """The `typ` of a compact JWS's header, '' when it is not readable."""
    try:
        head = token.split(".", 1)[0]
        return str(json.loads(base64.urlsafe_b64decode(head + "=" * (-len(head) % 4))).get("typ", ""))
    except (ValueError, AttributeError):
        return ""


_VERIFY: dict[str, tuple[Callable[..., tuple[Any, str]], str]] = {
    "modes": (attest.verify_mode, attest.MODE_TYP),
    "mandates": (attest.verify_mandate, attest.MANDATE_TYP),
    "debug": (attest.verify_debug, attest.DEBUG_TYP)}


def signed_record(kind: str, cid: str, keys: Any) -> tuple[Any, str]:
    """The bridge's record of `kind` for the home `cid`, verified against `keys` as a host does
    (choirbus.attest), its typ checked too; (None, why) when there is none or it does not verify."""
    status, body = bridge_record(kind, cid)
    token = body.get("record")
    if status != 200 or not isinstance(token, str):
        return None, f"{status} {body}"
    verify, typ = _VERIFY[kind]
    rec, why = verify(token, keys, channel_id=cid)
    if rec is not None and _typ(token) != typ:
        return None, f"typ {_typ(token)!r}, not {typ}"
    return rec, why


def _none_set(kind: str, cid: str, error: str) -> bool:
    status, body = bridge_record(kind, cid)
    return status == 404 and body.get("error") == error


async def _settings_signed(row: str, cid: str, ops: str, until: str, keys: Any) -> bool:
    """Step 2: the three records verify against the bridge's key with the values alice set, each
    naming her by the same `hu:<anchor>`; False when the mode record never comes."""
    mode = await _until(lambda: signed_record("modes", cid, keys)[0], 45)
    if not check(row, mode is not None, f"the bridge signs ~{HOME_CH}'s ask mode record ({attest.MODE_TYP})",
                 signed_record("modes", cid, keys)):
        return False
    check(row, mode.mode == "coordinator" and mode.set_by == "alice" and mode.set_by_id.startswith("hu:"),
          "its mode is coordinator, set by alice as hu:<her anchor>", mode)
    mandate = await _until(lambda: signed_record("mandates", cid, keys)[0], 30)
    check(row, mandate is not None and mandate.home == ops and mandate.home_name == MANDATE_HOME
          and mandate.until == until and mandate.note == SETTINGS_NOTE and mandate.set_by == "alice"
          and mandate.set_by_id == mode.set_by_id,
          f"the mandate record ({attest.MANDATE_TYP}) names ~{MANDATE_HOME}'s chat id, the until and the note",
          mandate or signed_record("mandates", cid, keys))
    debug = await _until(lambda: signed_record("debug", cid, keys)[0], 30)
    in_an_hour = (time.time() + 3600) * 1000
    check(row, debug is not None and debug.categories == ("wake", "asks") and debug.set_by_id == mode.set_by_id
          and abs(debug.until_ms - in_an_hour) < 5 * 60_000,
          f"the debug record ({attest.DEBUG_TYP}) carries wake,asks for an hour",
          debug or signed_record("debug", cid, keys))
    other = attest.pinned(attest.b64url(Ed25519PrivateKey.generate().public_key().public_bytes(
        Encoding.Raw, PublicFormat.Raw)))
    check(row, signed_record("modes", cid, other)[0] is None, "the record does not verify against another key")
    return True


async def _settings_read(row: str, a: Agent) -> None:
    """Step 5: the session that pins the bridge's key reads the home's mode and mandate from it."""
    info: Any = {}
    for _ in range(45):
        info = await a.call("bus_info")
        if isinstance(info, dict) and (info.get("ask_mode") or {}).get("mode") == "coordinator":
            break
        await asyncio.sleep(2)
    mode = (info.get("ask_mode") or {}) if isinstance(info, dict) else {}
    check(row, mode.get("mode") == "coordinator" and mode.get("signed") is True,
          "bus_info: the session reads ask mode coordinator, signed, from CB_RECORDS_URL", info)
    mandate = (info.get("mandate") or {}) if isinstance(info, dict) else {}
    check(row, mandate.get("by") == "alice" and mandate.get("note") == SETTINGS_NOTE,
          "bus_info: and the mandate alice set", mandate)


async def _settings_after_lift(row: str, cid: str, keys: Any) -> None:
    """Step 3: a halt clears the mandate; after the lift the mode and the debug setting are back."""
    r = dir_cmd("halt", HOME_CH, "--why", SETTINGS_WHY)
    if not check(row, r.returncode == 0, f"alice halts ~{HOME_CH}", (r.returncode, r.stderr[-400:])):
        return
    r = dir_cmd("lift", HOME_CH)
    if not check(row, r.returncode == 0, f"alice lifts ~{HOME_CH}", (r.returncode, r.stderr[-400:])):
        return
    back = await _until(lambda: _none_set("mandates", cid, "no mandate set")
                        and signed_record("modes", cid, keys)[0] is not None, 45)
    check(row, bool(back), "after the halt and the lift: no mandate (404 no mandate set)",
          bridge_record("mandates", cid))
    check(row, signed_record("modes", cid, keys)[0] is not None and signed_record("debug", cid, keys)[0] is not None,
          "and the ask mode and the debug setting stay", (bridge_record("modes", cid), bridge_record("debug", cid)))


async def row16() -> None:
    """A home's agent settings (ADR-029, #745; RT-6.25 step 8, RT-6.26 step 8, RT-6.31 step 2):
    alice sets ~web-app's ask mode, a mandate naming ~core-infra and debug categories with
    `authd dir agents`; the login service puts them in the home's record and the bridge serves
    them signed with its key, set by her as `hu:<anchor>`. A session that pins that key and reads
    the bridge's records (CB_RECORD_SIGNERS, CB_RECORDS_URL) takes them. A halt clears the
    mandate and keeps the rest; `--ask-mode none` and `--debug-off` clear those."""
    row = "16"
    say("\n== 16. a home's agent settings, signed by the bridge (ADR-029)")
    signer = bridge_signer()
    keys = attest.pinned(signer)
    cid, ops = channel_id(HOME_CH), channel_id(MANDATE_HOME)
    until = (datetime.now(timezone.utc) + timedelta(days=7)).strftime("%Y-%m-%d")
    # alice's session logs in first: a setter needs an anchor, which her login over the bus writes.
    a = await logged_in("smoke-settings", row, CB_RECORD_SIGNERS=signer, CB_RECORDS_URL=BRIDGE)
    if a is None:
        return
    try:
        r = dir_cmd("agents", HOME_CH, "--ask-mode", "coordinator", "--mandate", MANDATE_HOME, "--until", until,
                    "--note", SETTINGS_NOTE, "--debug", "wake,asks", "--for", "1h")
        if not check(row, r.returncode == 0, f"alice sets ~{HOME_CH}'s agent settings (authd dir agents)",
                     (r.returncode, r.stderr[-400:])):
            return
        if await _settings_signed(row, cid, ops, until, keys):
            await _settings_read(row, a)
            await _settings_after_lift(row, cid, keys)
        r = dir_cmd("agents", HOME_CH, "--ask-mode", "none", "--debug-off")
        check(row, r.returncode == 0, "alice clears the ask mode and the debug setting",
              (r.returncode, r.stderr[-400:]))
        off = await _until(lambda: _none_set("modes", cid, "no mode set") and _none_set("debug", cid, "no debug set"),
                           45)
        check(row, bool(off), "both are gone (404 no mode set, no debug set)",
              (bridge_record("modes", cid), bridge_record("debug", cid)))
    finally:
        await a.__aexit__()
        dir_cmd("lift", HOME_CH)
        dir_cmd("agents", HOME_CH, "--ask-mode", "none", "--mandate-off", "--debug-off")


ROWS: dict[str, Callable[[], Awaitable[None]]] = {
    "1": row1, "2": row2, "3": row3, "4": row4, "5": row5, "6": row6, "7": row7, "8": row8, "9": row9,
    "10": row10, "11": row11, "12": row12, "13": row13, "14": row14, "15": row15, "16": row16}


# The bridge waits up to 35 s after each start for the consumers of its earlier start to go
# (plan B, attestations, memberships, accounts), and carries no person's post onto NATS before:
# a row that starts sooner loses its first mention.
BRIDGE_SETTLE_SEC = 45


def bridge_age() -> float | None:
    """Seconds since the bridge container started, None when it is not found."""
    ids = subprocess.run(["docker", "compose", "ps", "-q", "bridge"], cwd=HERE, capture_output=True,
                         text=True, check=False).stdout.split()
    if not ids:
        return None
    started = subprocess.run(["docker", "inspect", "-f", "{{.State.StartedAt}}", ids[0]],
                             capture_output=True, text=True, check=False).stdout.strip()
    try:
        then = datetime.fromisoformat(re.sub(r"(\.\d{6})\d*Z$", r"\1+00:00", started))
    except ValueError:
        return None
    return (datetime.now(timezone.utc) - then).total_seconds()


async def settle_bridge() -> None:
    age = bridge_age()
    if age is not None and age < BRIDGE_SETTLE_SEC:
        say(f"the bridge started {age:.0f} s ago and takes people's posts onto NATS after about 35 s: "
            f"waiting {BRIDGE_SETTLE_SEC - age:.0f} s")
        await asyncio.sleep(BRIDGE_SETTLE_SEC - age)


async def main(which: list[str]) -> int:
    await settle_bridge()
    if not SERVER.exists():
        say(f"no MCP server at {SERVER}: run `uv sync --locked --directory mcp` first")
        return 2
    RUN.mkdir(parents=True, exist_ok=True)
    for key in which or list(ROWS):
        try:
            await ROWS[key]()
        except Exception as exc:  # noqa: BLE001 - a row's crash is that row's failure
            bad(key, f"row crashed: {type(exc).__name__}: {exc}")
    passed = sum(1 for r in results if r[1] == "PASS")
    failed = [r for r in results if r[1] == "FAIL"]
    notrun = [r for r in results if r[1] == "NOT RUN"]
    knownf = [r for r in results if r[1] == "KNOWN"]
    for r in knownf:
        say(f"known failure, row {r[0]}: {r[2]}")
    say(f"\n{passed} passed, {len(failed)} failed, {len(knownf)} known failures, {len(notrun)} not run")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
