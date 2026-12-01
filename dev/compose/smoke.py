"""The smoke test's rows (docs/smoke-test.md, "Over NATS") against the local stack.

    ./smoke.sh            # every row
    ./smoke.sh 1 3        # only these rows

Real MCP servers of this checkout run as sessions do, over stdio, each with a
home directory of its own under secrets/run/ and a clean environment: nothing
of the calling session's settings or state reaches them. Their device login is
answered as alice by approve.py; people post through Mattermost's API.

Run by smoke.sh with mcp/.venv's Python (the MCP SDK). Each row prints PASS,
FAIL or NOT RUN with the reason; any FAIL exits non-zero.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
SECRETS = HERE / "secrets"
RUN = SECRETS / "run"
SERVER = REPO / "mcp" / ".venv" / "bin" / "mattermost-ai-agent-bus-mcp"

HOME_CH = "ai-agent-bus-dev"
MM = "http://localhost:8065"
ISSUER = "http://127.0.0.1:8081/realms/bus"
LINK = re.compile(r"open (http\S+) and log in as yourself")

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
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read()
    return json.loads(raw) if raw else None


def alice_token() -> str:
    """alice's personal access token, made once by the admin (a person posts as herself)."""
    f = SECRETS / "mm-alice.token"
    if f.exists():
        return f.read_text().strip()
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
    out = subprocess.run(["docker", "compose", "logs", "--no-log-prefix", "--since", since, "authd"],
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
        "CB_MM_PROJECT_CHANNEL": f"{HOME_CH},bgl-infra",
        "CB_MM_BRIDGE_BOT": "agent-bus-bridge",
        "CB_NATS_URL": "tls://localhost:4222",
        "CB_NATS_CA_FILE": str(SECRETS / "ca.pem"),
        # Every channel the session is in, the lobby and the stats channel
        # included: only then may it run without a Mattermost bot (piece 14a).
        "CB_NATS_HOMES": f"{HOME_CH},bgl-infra,agents,agents-stats",
        "CB_LOGIN_ISSUER": ISSUER,
        "CB_LOGIN_CLIENT_ID": "agent-bus",
        "CB_TRUSTED_HUMANS": "alice",
    }
    env.update(extra)
    return env


class Agent:
    """One MCP server in a session of its own; `call` returns the tool's JSON."""

    def __init__(self, name: str, approver: str | None = "alice", **env: str) -> None:
        self.name = name
        self.approver = approver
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
        params = StdioServerParameters(command=str(SERVER), args=[], env=agent_env(self.home, **self.env_extra),
                                       cwd=str(self.home / "work"))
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
                r = subprocess.run([sys.executable, str(HERE / "approve.py"), m.group(1), self.approver, *deny],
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


async def logged_in(name: str, row: str) -> Agent | None:
    a = Agent(name)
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
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - 2))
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


ROWS: dict[str, Callable[[], Awaitable[None]]] = {"1": row1}


async def main(which: list[str]) -> int:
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
    say(f"\n{passed} passed, {len(failed)} failed, {len(notrun)} not run")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
