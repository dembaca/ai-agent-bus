"""RT-6.34: the login approval in the terminal (#198) — the start hook's side."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

LINK = "hooks/session-start-link.sh"


def test_no_login_waits_no_line(mm, run):
    """Without a waiting approval the hook prints nothing: the login is off in the
    test server, and a session's start must not carry an empty notice."""
    r = run(LINK)
    assert r.code == 0 and _beside_the_join_note(r.stdout) == ""


def _beside_the_join_note(out: str) -> str:
    """The output without the start's note that no join URL is set (RT-6.51), which a host
    configured by hand, as these tests' are, shows at every start."""
    out = out.strip()
    if out and "no join URL is set" in json.loads(out).get("systemMessage", ""):
        return ""
    return out


def test_a_missing_server_prints_nothing_and_exits_0(run, monkeypatch):
    """The hook never holds a start: no endpoint, no answer, exit 0, no output."""
    monkeypatch.setenv("CB_BUS_ENDPOINT", "http://127.0.0.1:1")
    monkeypatch.setenv("CB_BUS_KEY", "k" * 32)
    monkeypatch.delenv("MM_BUS_ENDPOINT", raising=False)
    monkeypatch.delenv("MM_BUS_KEY", raising=False)
    r = run(LINK)
    assert r.code == 0 and _beside_the_join_note(r.stdout) == ""


def test_the_hook_runs_at_a_sessions_start():
    """The SessionStart entry is what reaches the TUI: startup, resume and clear,
    bounded at 5 s so a slow server never holds the start."""
    page = Path(__file__).resolve().parents[2] / "hooks" / "hooks.json"
    hooks = json.loads(page.read_text())
    entries = [h for h in hooks["hooks"]["SessionStart"] if "session-start-link.sh" in json.dumps(h)]
    assert entries and entries[0]["matcher"] == "startup|resume|clear"
    assert entries[0]["hooks"][0]["timeout"] == 5


def test_the_line_is_printed_and_the_grant_marked(tmp_path):
    """RT-6.34: a waiting grant becomes one systemMessage with the link and the code —
    no token — and the shown mark goes out after it. The hook runs with the stub as its
    hook API, so this pins the display itself, not only its silence."""
    import os
    import subprocess
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from pathlib import Path

    seen: list[str] = []

    class Stub(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server's name
            body = json.dumps({"link": "https://kc.example/device",
                               "user_code": "ABCD-EFGH", "expires_in": 600}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            seen.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_args: object) -> None:
            pass

    srv = HTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    root = Path(__file__).resolve().parents[2]
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state"),
           "CB_MM_CHAT_URL": "http://127.0.0.1:9", "CB_MM_BOT_TOKEN": "t", "CB_MM_BOT_USER_ID": "u",
           "CB_MM_TEAM_ID": "t", "CB_MM_CHANNEL_ID": "c",
           "CB_BUS_ENDPOINT": f"http://127.0.0.1:{srv.server_port}", "CB_BUS_KEY": "k" * 32}
    try:
        p = subprocess.run(["bash", str(root / LINK)], input="{}", env=env,
                           capture_output=True, text=True, timeout=30)
    finally:
        srv.shutdown()
    assert p.stdout.strip(), f"no output: {p.returncode}, {p.stderr[:300]!r}, {seen}"
    out = json.loads(p.stdout)
    # An older server's answer without `line`: the hook's own wording, the plain link and the code
    # to type there (the owner's go of 2026-12-04).
    assert "Bus login: open https://kc.example/device, log in and type the code ABCD-EFGH shown here." \
        in out["systemMessage"]
    assert "matches" not in out["systemMessage"]
    assert "ABCD-EFGH" in out["systemMessage"] and "token" not in out["systemMessage"].lower()
    assert "/v1/login/shown" in seen


def test_the_settings_notes_are_shown_without_a_login(tmp_path):
    """RT-6.34 step 4, #261: unknown CB_ names and a home outside CB_NATS_HOMES reach the
    TUI once at start although no approval waits, and nothing is marked shown."""
    import os
    import subprocess
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen: list[str] = []
    notes = ["unknown setting CB_PROJECT_CHANNEL (did you mean CB_MM_PROJECT_CHANNEL?)",
             "home ~agents is not in CB_NATS_HOMES (team-a, team-b): this session stays on "
             "Mattermost and starts no NATS login"]

    class Stub(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 - http.server's name
            body = json.dumps({"notes": notes}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            seen.append(self.path)
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *_args: object) -> None:
            pass

    srv = HTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    root = Path(__file__).resolve().parents[2]
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state"),
           "CB_MM_CHAT_URL": "http://127.0.0.1:9", "CB_MM_BOT_TOKEN": "t", "CB_MM_BOT_USER_ID": "u",
           "CB_MM_TEAM_ID": "t", "CB_MM_CHANNEL_ID": "c",
           "CB_BUS_ENDPOINT": f"http://127.0.0.1:{srv.server_port}", "CB_BUS_KEY": "k" * 32}
    try:
        p = subprocess.run(["bash", str(root / LINK)], input="{}", env=env,
                           capture_output=True, text=True, timeout=30)
    finally:
        srv.shutdown()
    out = json.loads(p.stdout)
    assert "did you mean CB_MM_PROJECT_CHANNEL?" in out["systemMessage"]
    assert "starts no NATS login" in out["systemMessage"]
    assert "/v1/login/shown" not in seen


THEFT = ("Bus warning: Login of your agent agent-b: its Keycloak session was used from two networks in "
         "turn, so the bus refuses it now.")


def _stubbed(tmp_path, script: str, login: dict, me: dict | None = None,
             env_extra: dict | None = None, stdin: str = "{}"):
    """Run `script` against a stub hook API whose GET /v1/login answers `login`, /v1/me `me`
    and every other GET {}; returns (output, the GET paths, the POSTs as (path, body))."""
    import os
    import subprocess
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    gets: list[str] = []
    posts: list[tuple[str, str]] = []

    class Stub(BaseHTTPRequestHandler):
        def _answer(self, obj: dict) -> None:
            body = json.dumps(obj).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - http.server's name
            gets.append(self.path)
            self._answer(login if self.path.startswith("/v1/login") else
                         (me or {}) if self.path == "/v1/me" else {})

        def do_POST(self) -> None:  # noqa: N802
            n = int(self.headers.get("Content-Length") or 0)
            posts.append((self.path, self.rfile.read(n).decode()))
            self._answer({})

        def log_message(self, *_args: object) -> None:
            pass

    srv = HTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    root = Path(__file__).resolve().parents[2]
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state"),
           "CB_MM_CHAT_URL": "http://127.0.0.1:9", "CB_MM_BOT_TOKEN": "t", "CB_MM_BOT_USER_ID": "u",
           "CB_MM_TEAM_ID": "t", "CB_MM_CHANNEL_ID": "c",
           "CB_BUS_ENDPOINT": f"http://127.0.0.1:{srv.server_port}", "CB_BUS_KEY": "k" * 32,
           **(env_extra or {})}
    try:
        p = subprocess.run(["bash", str(root / script)], input=stdin, env=env,
                           capture_output=True, text=True, timeout=60)
    finally:
        srv.shutdown()
    return p, gets, posts


def test_the_theft_warning_is_shown_at_every_session_start(tmp_path):
    """RT-6.34: the session start asks for every live warning (start=1), shows it to the human
    (systemMessage) and marks it shown with its keys, so the turn end of the process does not."""
    p, gets, posts = _stubbed(tmp_path, LINK, {"theft": THEFT, "theft_keys": ["0123456789abcdef"]})
    out = json.loads(p.stdout)
    assert THEFT in out["systemMessage"]
    assert gets == ["/v1/login?start=1"]
    assert ("/v1/notice/shown", '{"keys":["0123456789abcdef"]}') in posts
    assert all(path != "/v1/login/shown" for path, _ in posts)


@pytest.mark.parametrize("me", [{"user_id": "u" * 26, "username": "bot"}, {}], ids=["bot", "no-bot"])
def test_the_theft_warning_is_shown_at_a_turn_end(tmp_path, me):
    """RT-6.34: the Stop hook appends the warning to the banner the human sees (never to the
    reason the model reads) and marks it shown; also without a bus session (no bot, plan B),
    where /v1/me fails and the turn has nothing else to check."""
    p, gets, posts = _stubbed(tmp_path, "hooks/stop-inbox-check.sh",
                              {"theft": THEFT, "theft_keys": ["0123456789abcdef"]}, me)
    assert p.returncode == 0, p.stderr[:300]
    assert p.stdout.strip(), (gets, posts, p.stderr[-500:])
    out = json.loads(p.stdout.strip().splitlines()[-1])
    assert THEFT in out["systemMessage"]
    assert THEFT not in out.get("reason", "")
    assert "/v1/login" in gets
    assert ("/v1/notice/shown", '{"keys":["0123456789abcdef"]}') in posts


WAITING = {"link": "https://kc.example/realms/r/device", "user_code": "ABCD-EFGH", "expires_in": 600,
           "line": "Bus login: open https://kc.example/realms/r/device, log in and type the code ABCD-EFGH."}
REMOTE = {"CLAUDE_CODE_REMOTE": "true"}


@pytest.mark.parametrize("remote", [True, False], ids=["cloud", "local"])
def test_a_cloud_sessions_start_hands_the_model_the_login_line(tmp_path, remote):
    """#670 (RT-6.34 step 4): in a Claude Code cloud session the person sees only the agent's
    replies, so the session start hands the model the line to show (additionalContext) beside
    the person's systemMessage; elsewhere the model never gets it (#622)."""
    p, _gets, posts = _stubbed(tmp_path, LINK, WAITING, env_extra=REMOTE if remote else None)
    out = json.loads(p.stdout)
    assert WAITING["line"] in out["systemMessage"]
    ctx = out.get("hookSpecificOutput", {}).get("additionalContext", "")
    if remote:
        assert WAITING["line"] in ctx and "in your reply" in ctx and "never on the bus" in ctx
    else:
        assert ctx == ""
    assert ("/v1/login/shown", "{}") in posts


@pytest.mark.parametrize("me", [{"user_id": "u" * 26, "username": "bot"}, {}], ids=["bot", "no-bot"])
def test_a_cloud_sessions_turn_end_hands_the_model_the_login_line(tmp_path, me):
    """#670: the Stop hook blocks once with the line in the reason the model reads, and marks it
    shown only after printing; in a stop its own block caused (no bot) or a second time in a turn
    (bot) it does not block for it again, so a failing mark never loops."""
    p, _gets, posts = _stubbed(tmp_path, "hooks/stop-inbox-check.sh", WAITING, me, env_extra=REMOTE)
    assert p.returncode == 0, p.stderr[:300]
    out = json.loads(p.stdout.strip().splitlines()[-1])
    assert out.get("decision") == "block" and WAITING["line"] in out["reason"], out
    assert "never on the bus" in out["reason"]
    assert ("/v1/login/shown", "{}") in posts
    if not me:
        p, _gets, _posts = _stubbed(tmp_path, "hooks/stop-inbox-check.sh", WAITING, me, env_extra=REMOTE,
                                    stdin='{"stop_hook_active": true}')
        out = json.loads(p.stdout.strip().splitlines()[-1])
        assert "decision" not in out and WAITING["line"] in out["systemMessage"]
    else:
        # the same turn again (the shown mark failed): the turn state holds LOGIN_HANDED
        p, _gets, _posts = _stubbed(tmp_path, "hooks/stop-inbox-check.sh", WAITING, me, env_extra=REMOTE)
        last = json.loads(p.stdout.strip().splitlines()[-1]) if p.stdout.strip() else {}
        assert WAITING["line"] not in last.get("reason", "")


def test_a_local_sessions_turn_end_keeps_the_line_from_the_model(tmp_path):
    """#622 stays: outside a cloud session the line goes to the person alone."""
    p, _gets, posts = _stubbed(tmp_path, "hooks/stop-inbox-check.sh", WAITING, {})
    out = json.loads(p.stdout.strip().splitlines()[-1])
    assert "decision" not in out and WAITING["line"] in out["systemMessage"]
    assert ("/v1/login/shown", "{}") in posts
