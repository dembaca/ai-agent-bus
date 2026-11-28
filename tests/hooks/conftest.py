"""Run the shell hooks against an in-process fake Mattermost + registrar.

Each test gets a fresh server (random port), a private XDG state dir and a
minimal environment, so nothing from the developer's machine leaks in. The turn hooks and the scripts an agent runs (listen, post, poll, status) hold
no token: they ask the MCP server's hook API (RT-6.17), which runs here for each
of their runs, in-process, with the run's environment and a real client against
the fake. The server's module is loaded, as in the real process: its tools'
code answers POST /v1/post and /v1/reply.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

# Inside a corral session the temporary directory is corral's own
# (/private/tmp/corral-*), which the host scripts refuse as sandbox-writable
# (arc42 §7.1): the tests' trees and PATH entries go next to this checkout.
if os.path.realpath(tempfile.gettempdir()).lower().startswith("/private/tmp/corral-"):
    os.environ.setdefault("PYTEST_DEBUG_TEMPROOT", str(ROOT / ".pytest-tmp"))
    (ROOT / ".pytest-tmp").mkdir(exist_ok=True)
sys.path.insert(0, str(ROOT / "mcp" / "src"))
# A corral sandbox's markers would make the in-process server refuse
# self-registration (RT-6.18), read when it is imported below.
for _name in ("CORRAL_SANDBOX", "MM_BUS_MCP_ENDPOINT", "MM_BUS_ENDPOINT", "MM_BUS_KEY",
              "CB_BUS_MCP_ENDPOINT", "CB_BUS_ENDPOINT", "CB_BUS_KEY"):
    os.environ.pop(_name, None)

from mattermost_ai_agent_bus import compose, gate, hookapi, release, server  # noqa: E402,F401

# Scripts that ask the hook API instead of Mattermost: no token in their environment.
API_USERS = ("hooks/", "bin/mm-agent-listen.sh", "bin/mm-agent-post.sh", "bin/mm-agent-poll.sh",
             "bin/mm-agent-status.sh")
ME = "a" * 26
# The version segment every server puts last in its status text (RT-6.30):
# this checkout has no SOURCE: `plugin`.
VSEG = f" · {release.segment()}" if release.segment() else ""
TEAM = "t" * 26
CHANNEL = "c" * 26
PROJECT = "p" * 26
GUEST = "g" * 26
OWNER = "h" * 26          # the human the registration PAT belongs to
PAT = "pat-for-tests"


@dataclass
class FakeMattermost:
    posts: list[dict] = field(default_factory=list)  # newest first
    # Posts beyond the channel's pages (older than the last 200): only a thread read sees them.
    older: list[dict] = field(default_factory=list)
    dm_posts: list[dict] = field(default_factory=list)  # unread_dm's
    members: list[dict] = field(default_factory=list)
    channels: list[dict] = field(default_factory=list)
    writes: list[tuple[str, str, dict]] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)  # the paths of every GET, in order
    users: list[dict] = field(default_factory=list)  # channel members (roster)
    presence: dict[str, str] = field(default_factory=dict)
    deny: set[str] = field(default_factory=set)  # write paths answered with 403
    reactions: dict[str, list] = field(default_factory=dict)  # post id → reactions
    bot_description: str | None = None  # the bot's profile; None: not in its user object
    prefix: str = "agent-"  # the registrar's BOT_USERNAME_PREFIX (arc42 §7.1)
    register_reply: dict | None = None  # the registrar's answer instead of a bot
    register_error: tuple[int, str] | None = None  # the registrar's refusal: status, plain text
    # DELETE /register/v1/agents/<name> by its bearer credential: (status, plain text);
    # "{auth}" in the text is the Authorization header (a proxy echoing it)
    unregister_error: dict[str, tuple[int, str]] = field(default_factory=dict)
    missing: set[str] = field(default_factory=set)  # channel names answered with 404
    user_props: dict | None = None  # the bot's user props (custom status)
    registrar_keys: dict | None = None  # GET /register/v1/keys (RT-6.24); None: 404
    # GET /register/v1/release (RT-6.32): (status, JSON body); None: no such route
    registrar_release: tuple[int, object] | None = None
    uploads: list[dict] = field(default_factory=list)  # POST /api/v4/files (RT-6.33)
    # GET /api/v4/channels/<id>: channel id -> name; any other id answers 404
    channel_names: dict[str, str] = field(default_factory=dict)
    url: str = ""

    def agent(self, uid: str, username: str, create_at: int, emoji: str = "",
              expires_in: int | None = 600, presence: str = "online") -> None:
        """A bot in the work channel; expires_in=None: a status without expiry."""
        status: dict = {}
        if emoji:
            status = {"emoji": emoji, "text": emoji}
            if expires_in is not None:
                status |= {"duration": "date_and_time",
                           "expires_at": time.strftime(
                               "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + expires_in))}
        self.users = [u for u in self.users if u["id"] != uid] + [{
            "id": uid, "username": username, "create_at": create_at, "delete_at": 0,
            "props": {"customStatus": json.dumps(status)} if status else {}}]
        self.presence[uid] = presence

    def own_post(self, message: str, create_at_ms: int | None = None) -> None:
        at = create_at_ms if create_at_ms is not None else int(time.time() * 1000)
        self.posts.insert(0, {"id": f"p{len(self.posts)}", "user_id": ME,
                              "create_at": at, "message": message})

    def unread_dm(self, n: int) -> None:
        """n posts by the owner in a DM, after the read watermark (RT-6.2)."""
        dm, at = "d" * 26, int(time.time() * 1000)
        self.members = [m for m in self.members if m["channel_id"] != dm]
        self.channels = [c for c in self.channels if c["id"] != dm]
        self.members.append({"channel_id": dm, "msg_count": 0, "mention_count": 0})
        self.channels.append({"id": dm, "type": "D", "total_msg_count": n,
                              "last_post_at": at + n})
        self.dm_posts = [{"id": f"dm{i}", "user_id": OWNER, "channel_id": dm,
                           "create_at": at + i + 1, "message": f"hi {i}"} for i in range(n)]

    def custom_status(self) -> dict | None:
        for method, path, body in reversed(self.writes):
            if path == "/api/v4/users/me/status/custom":
                return body if method == "PUT" else None
        return None


def _handler(fake: FakeMattermost):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, obj, code=200):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            p = self.path.split("?")[0]
            fake.reads.append(p)
            if p == "/api/v4/users/me":
                if self.headers.get("Authorization") == f"Bearer {PAT}":
                    return self._send({"id": OWNER, "username": "dembaca", "is_bot": False})
                if self.headers.get("Authorization") != "Bearer bot-token-for-tests":
                    return self._send({"message": "invalid token"}, 401)
                return self._send({"id": ME, "username": "agent-test", "is_bot": True})
            if p == f"/api/v4/bots/{ME}":  # the registrar's admin owns the bot
                return self._send({"message": "no permission"}, 403)
            if p == f"/api/v4/users/{ME}":
                props = {"props": fake.user_props} if fake.user_props is not None else {}
                if fake.bot_description is None:
                    return self._send({"id": ME, "is_bot": True, **props})
                return self._send({"id": ME, "is_bot": True, "bot_description": fake.bot_description,
                                   **props})
            if p == "/register/v1/release" and fake.registrar_release is not None:
                return self._send(fake.registrar_release[1], fake.registrar_release[0])
            if p == "/register/v1/keys" and fake.registrar_keys is not None:
                return self._send(fake.registrar_keys)
            if p.startswith("/api/v4/teams/name/"):
                return self._send({"id": TEAM})
            if p.startswith(f"/api/v4/teams/{TEAM}/channels/name/"):
                name = p.rsplit("/", 1)[1]
                if name in fake.missing:
                    return self._send({"message": "not found"}, 404)
                if name.startswith("guest"):  # a guest channel (RT-6.22)
                    return self._send({"id": GUEST})
                return self._send({"id": PROJECT if name.startswith("proj") else CHANNEL})
            if (m := re.fullmatch(r"/api/v4/channels/([a-z0-9]{26})", p)) and m[1] in fake.channel_names:
                return self._send({"id": m[1], "name": fake.channel_names[m[1]], "type": "O"})
            if p.startswith("/api/v4/posts/") and p.endswith("/reactions"):
                return self._send(fake.reactions.get(p.split("/")[4], []))
            if m := re.fullmatch(r"/api/v4/posts/([a-z0-9]{26})/thread", p):
                posts = [x for x in fake.posts + fake.older if m[1] in (x["id"], x.get("root_id"))]
                return self._send({"order": [x["id"] for x in posts],
                                   "posts": {x["id"]: x for x in posts}})
            if re.fullmatch(r"/api/v4/posts/[a-z0-9]{26}", p):  # a reply's root
                return self._send({"id": p.rsplit("/", 1)[1], "channel_id": CHANNEL})
            if p.endswith("/posts"):
                posts = fake.dm_posts if p == f"/api/v4/channels/{'d' * 26}/posts" else fake.posts
                return self._send({"order": [x["id"] for x in posts],
                                   "posts": {x["id"]: x for x in posts}})
            if p.endswith("/channels/members"):
                return self._send(fake.members)
            if p == "/api/v4/users/me/channels":
                return self._send(fake.channels)
            if p == "/api/v4/users":
                return self._send(fake.users)
            if p.startswith("/api/v4/users/username/"):
                known = {"dembaca": OWNER, "kollegin": "k" * 26}
                name = p.rsplit("/", 1)[1]
                if name in known:
                    return self._send({"id": known[name], "username": name, "is_bot": False})
                if name.startswith(fake.prefix):
                    return self._send({"id": "b" * 26, "username": name, "is_bot": True})
                return self._send({"message": "not found"}, 404)
            return self._send({}, 404)

        def _write(self):
            n = int(self.headers.get("Content-Length") or 0)
            p = self.path.split("?")[0]
            if p == "/api/v4/files" and self.command == "POST":  # multipart (RT-6.33)
                data = self.rfile.read(n) if n else b""
                cid = re.search(rb'name="channel_id"\r\n\r\n([a-z0-9]+)', data)
                name = re.search(rb'filename="([^"]*)"', data)
                info = {"id": f"{len(fake.uploads):0>26}", "name": name[1].decode() if name else "",
                        "channel_id": cid[1].decode() if cid else "", "size": n}
                fake.uploads.append(info | {"body": data})
                return self._send({"file_infos": [info]}, 201)
            raw = self.rfile.read(n).decode() if n else ""
            body = json.loads(raw) if raw else {}
            fake.writes.append((self.command, p, body))
            auth = self.headers.get("Authorization") or ""
            if (p.startswith("/register/v1/agents/") and self.command == "DELETE"
                    and auth.removeprefix("Bearer ") in fake.unregister_error):
                code, text = fake.unregister_error[auth.removeprefix("Bearer ")]
                b = text.replace("{auth}", auth).encode()
                self.send_response(code)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                return self.wfile.write(b)
            if p in fake.deny:
                return self._send({"message": "no permission"}, 403)
            if p == "/api/v4/users/usernames":  # people, for the mention check (RT-6.11)
                return self._send([{"username": n, "is_bot": False} for n in body
                                   if n in ("dembaca", "kollegin")])
            if p == "/api/v4/users/ids":
                return self._send([u for u in fake.users if u["id"] in body])
            if p == "/api/v4/users/status/ids":
                return self._send([{"user_id": u, "status": fake.presence.get(u, "offline")}
                                   for u in body])
            if (p.startswith("/register/v1/agents/") and self.command == "DELETE"
                    and auth not in ("Bearer bot-token-for-tests", "Bearer reg-secret-for-tests")):
                return self._send({"message": "unauthorized"}, 401)
            if p == "/register/v1/agents" and self.command == "POST" and fake.register_error:
                code, text = fake.register_error
                b = text.encode()
                self.send_response(code)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                return self.wfile.write(b)
            if p == "/register/v1/agents" and self.command == "POST" and fake.register_reply:
                return self._send(fake.register_reply)
            if p == "/register/v1/agents" and self.command == "POST":
                return self._send({"username": f"{fake.prefix}{body['name']}",
                                   "bot_token": "bot-token-for-tests", "user_id": ME})
            if p == "/api/v4/posts" and self.command == "POST":
                return self._send({"id": "n" * 26, "user_id": ME, "create_at": 5000, **body})
            self._send({}, 201 if p.endswith("/members") else 200)

        do_PUT = do_POST = do_DELETE = _write

    return H


@pytest.fixture
def mm():
    fake = FakeMattermost()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _handler(fake))
    fake.url = f"http://127.0.0.1:{srv.server_address[1]}"
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield fake
    srv.shutdown()


@contextlib.contextmanager
def hook_api(env: dict[str, str], *, write_file: bool = False):
    """The MCP server's hook API (RT-6.17) as it runs under this environment:
    yields MM_BUS_ENDPOINT / MM_BUS_KEY for the hook. The server side reads
    os.environ (state dir, channel ids), so it is the run's for the duration."""
    saved = dict(os.environ)
    os.environ.clear()
    os.environ.update(env)
    # A fresh server's thread records (RT-6.6 step 5): none of an earlier run.
    gate._roots.clear()
    gate._failed.clear()
    gate._reach = None
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        # As the server builds it (#255): the wrapper keeps the bus's own-post
        # record, which the harness reads back after a CLI post.
        client = compose.client_from_env()
    except RuntimeError:
        client = None

    async def get_client():
        return client

    api = hookapi.HookAPI(get_client)
    try:
        asyncio.run_coroutine_threadsafe(api.start(write_file=write_file), loop).result(5)
        yield {"MM_BUS_ENDPOINT": api.endpoint, "MM_BUS_KEY": api.key}
    finally:
        asyncio.run_coroutine_threadsafe(api.close(), loop).result(5)
        if client is not None:
            asyncio.run_coroutine_threadsafe(client.close(), loop).result(5)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        loop.close()
        os.environ.clear()
        os.environ.update(saved)


@dataclass
class Result:
    code: int
    stdout: str
    stderr: str

    @property
    def decision(self) -> dict:
        """The hook's JSON output on stdout ({} when it lets the stop through)."""
        try:
            return json.loads(self.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {}

    @property
    def blocked(self) -> bool:
        return self.code == 0 and self.decision.get("decision") == "block"

    @property
    def passed(self) -> bool:
        """Exited cleanly and let the stop through."""
        return self.code == 0 and not self.blocked

    @property
    def reason(self) -> str:
        return self.decision.get("reason", "")

    @property
    def banner(self) -> str:
        return self.decision.get("systemMessage", "")


@pytest.fixture
def run(mm, tmp_path):
    """run(script, *args, stdin=..., **env) → Result. Bot session env is set by default;
    pass key=None to drop a variable. Hooks and the agent's scripts get the hook
    API (RT-6.17) by env (bus="env"), by its file (bus="file") or none (bus=None).
    fd_token=True: the token on fd 3 instead (MM_BOT_TOKEN_FD), as the corral
    host hooks hand it to mm-agent-status.sh. with_api=True: a script outside API_USERS gets
    the hook API and no token too (plan B piece 13: mm-agent-stats.sh)."""
    state = tmp_path / "state"

    def _run(script: str, *args: str, stdin: str = "{}", bus: str | None = "env",
             cwd: str | None = None, fd_token: bool = False, with_api: bool = False, **env) -> Result:
        base = {
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "XDG_STATE_HOME": str(state),
            "MM_CHAT_URL": mm.url,
            "MM_BOT_TOKEN": "bot-token-for-tests",
            "MM_BOT_USER_ID": ME,
            "MM_TEAM_ID": TEAM,
            "MM_CHANNEL_ID": CHANNEL,
        }
        base.update({k: v for k, v in env.items() if v is not None})
        for k, v in env.items():
            if v is None:
                base.pop(k, None)
        argv = ["bash", str(ROOT / script), *args]
        if fd_token:
            base["CB_MM_TEST_FD_TOKEN"] = base.pop("CB_MM_BOT_TOKEN", "") or base.pop("MM_BOT_TOKEN", "")
            argv = ["bash", "-c", 'exec 3<<<"$CB_MM_TEST_FD_TOKEN"; unset CB_MM_TEST_FD_TOKEN; '
                    'CB_MM_BOT_TOKEN_FD=3 exec bash "$@"', "_", *argv[1:]]
        with contextlib.ExitStack() as stack:
            if (script.startswith(API_USERS) or with_api) and not fd_token:
                if bus:
                    found = stack.enter_context(hook_api(base, write_file=bus == "file"))
                    if bus == "env":
                        base |= found
                # The token is the MCP server's alone: hooks and listener never see it.
                base = {k: v for k, v in base.items() if k not in ("CB_MM_BOT_TOKEN", "MM_BOT_TOKEN", "MATTERMOST_TOKEN")}
            p = subprocess.run(argv, input=stdin, env=base,
                               capture_output=True, text=True, timeout=60, cwd=cwd)
        return Result(p.returncode, p.stdout, p.stderr)

    _run.state_dir = state / "mm-agent-bus"
    yield _run
    kill_host_processes(_run.state_dir)


def kill_host_processes(state_dir: Path) -> None:
    """The MCP servers corral's preStart started on the host (RT-6.18) end
    with the test: their watchdog would wait for pytest to end."""
    pids = set()
    for f in [*state_dir.glob("*.env"), *state_dir.glob("*.host.json")]:
        try:
            text = f.read_text()
        except OSError:
            continue
        pids |= {int(p) for p in re.findall(r"(?:MM_BUS_HOST_PID=|\"pid\": ?)(\d+)", text)}
    for pid in pids - {0, 1, os.getpid()}:
        try:
            cmd = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True,
                                 text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):  # a sandbox may deny ps
            cmd = "mattermost_ai_agent_bus --host"   # recorded by this test's own preStart
        if "mattermost_ai_agent_bus --host" in cmd:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)


# Plan B piece 14d, step 3: the MCP server has no host process any more (`--host` exits 1,
# RT-6.18 step 15), so the tests that drive corral's preStart through it, and the turn-end
# banner from the host's release.env, cannot pass. They go with the hooks, the installer and
# the release check in the next step (the shell); until then they are skipped, by name.
HOST_SIDE_GONE = {
    "test_attestation.py": {"test_corral_hands_it_to_the_host_process_which_checks_it_and_writes_nothing"},
    "test_host_hardening.py": {"test_hooks_run_no_command_from_the_workdir"},
    "test_keyless_session.py": "*",
    "test_planb_piece14_hooks.py": {
        "test_until_14c_every_channel_listed_registers_in_prestart_as_before",
        "test_every_channel_listed_starts_the_host_without_a_bot",
        "test_a_channel_not_listed_registers_in_prestart_as_before",
        "test_a_deferred_session_takes_its_trusted_humans_as_configured",
        "test_a_failed_unregister_leaves_the_token_for_the_sweep"},
    "test_release_check.py": {"test_the_turn_end_banner_names_a_newer_release_once",
                              "test_an_older_newest_names_the_check_and_no_install"},
    "test_session_lifecycle.py": {
        "test_project_channel_registers_and_contributes_no_secret", "test_register_always_without_project_channel",
        "test_trusted_humans_come_from_the_host_list_only", "test_a_home_over_nats_keeps_the_hooks_lookup_and_ids",
        "test_no_list_no_trusted_human", "test_registration_says_whom_the_agent_answers_to",
        "test_an_unbound_bot_is_warned_about", "test_autonomous_agent", "test_channel_push_reaches_the_sandbox",
        "test_stats_channel_reaches_the_sandbox", "test_agent_note_names_humans_without_mentioning_them",
        "test_agent_note_names_guest_channels_with_a_tilde", "test_the_registrar_prefix_reaches_the_sandbox"},
}


def pytest_collection_modifyitems(config, items):
    import pytest

    skip = pytest.mark.skip(reason="the host process is gone (plan B piece 14d step 3); "
                                   "these go with corral's hooks in the next step")
    for item in items:
        names = HOST_SIDE_GONE.get(item.path.name)
        if names == "*" or (names and item.originalname in names):
            item.add_marker(skip)
