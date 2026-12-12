"""RT-6.34 step 10: the login command (`commands/login.md`) and its script, cli/choirbus-login.sh.

What counts is what the script prints: the named fields of the server's answer, never the
answer itself, so a token or a device code the answer might carry never reaches the terminal."""

from __future__ import annotations

import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "cli" / "choirbus-login.sh"
COMMAND = ROOT / "commands" / "login.md"
JOIN = ROOT / "commands" / "join.md"

WAITING = {"state": "waiting", "reason": "waiting for the device login: the link and the code are at this machine",
           "by": "link", "link": "https://kc.example/realms/bus/device",
           "code": "BCDF-GHJK", "expires_in": 500}
# Keys a server must never send, and the script must never print even if one did.
EXTRA = {"access_token": "acc-" + "x" * 40, "refresh_token": "ref-" + "y" * 40,
         "device_code": "dev-" + "z" * 40, "token": "tok-" + "w" * 40}


def _serve(answers: dict[tuple[str, str], tuple[int, dict]], seen: list[tuple[str, str]]) -> HTTPServer:
    class Stub(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            seen.append((self.command, self.path))
            status, body = answers.get((self.command, self.path), (404, {"error": "no such route"}))
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802 - http.server's name
            self._answer()

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            self._answer()

        def log_message(self, *_args: object) -> None:
            pass

    srv = HTTPServer(("127.0.0.1", 0), Stub)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _run(tmp_path: Path, endpoint: str, *args: str, sid: str = "") -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state"),
           "CB_BUS_ENDPOINT": endpoint, "CB_BUS_KEY": "k" * 32}
    if sid:
        env["CLAUDE_CODE_SESSION_ID"] = sid
    return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True,
                          timeout=30)


def _with(tmp_path: Path, answers: dict, *args: str) -> tuple[subprocess.CompletedProcess[str], list]:
    seen: list[tuple[str, str]] = []
    srv = _serve(answers, seen)
    try:
        return _run(tmp_path, f"http://127.0.0.1:{srv.server_port}", *args), seen
    finally:
        srv.shutdown()


def test_without_a_server_it_exits_3_with_a_plain_sentence(tmp_path):
    p = _run(tmp_path, "http://127.0.0.1:1")
    assert p.returncode == 3
    assert p.stdout.strip() == "No MCP server of this session answers, so its login state is not known here."


def test_it_prints_only_the_named_fields(tmp_path):
    p, seen = _with(tmp_path, {("GET", "/v1/login/state"): (200, {**WAITING, **EXTRA})})
    assert p.returncode == 0, p.stderr
    assert seen == [("GET", "/v1/login/state")]
    assert p.stdout.splitlines() == [
        "Login state: waiting",
        "Reason: waiting for the device login: the link and the code are at this machine",
        "Approve at: this machine (the device login)",
        "Link: https://kc.example/realms/bus/device",
        "Code: BCDF-GHJK",
        "To approve: open the link, log in and type the code.",
        "Good for: 500 s",
    ]
    for value in EXTRA.values():
        assert value not in p.stdout + p.stderr


def test_again_posts_and_prints_the_state_after_it(tmp_path):
    answer = {"state": "cooling", "reason": "the last approval was declined; a new one can start in 61 s",
              "again_in": 61, **EXTRA}
    p, seen = _with(tmp_path, {("POST", "/v1/login/again"): (200, answer)}, "again")
    assert p.returncode == 0, p.stderr
    assert seen == [("POST", "/v1/login/again")]
    assert p.stdout.splitlines() == [
        "Login state: cooling",
        "Reason: the last approval was declined; a new one can start in 61 s",
        "New approval possible in: 61 s",
    ]
    assert not any(v in p.stdout for v in EXTRA.values())


def test_again_without_a_login_says_so_and_fails(tmp_path):
    answer = {"error": "no NATS login in this session", "state": "none",
              "reason": "no NATS login runs in this session"}
    p, _ = _with(tmp_path, {("POST", "/v1/login/again"): (503, answer)}, "again")
    assert p.returncode == 1
    assert p.stdout.splitlines() == ["Login state: none", "Reason: no NATS login runs in this session"]


def test_a_link_or_code_that_fails_the_check_is_left_out(tmp_path):
    odd = {**WAITING, "link": "javascript:alert(1)", "code": "BCDF GHJK\nrm -rf", "reason": "a\u0007b\nc"}
    p, _ = _with(tmp_path, {("GET", "/v1/login/state"): (200, odd)})
    assert p.returncode == 0
    assert "Link:" not in p.stdout and "Code:" not in p.stdout and "\x07" not in p.stdout
    assert "Reason: abc" in p.stdout


@pytest.mark.parametrize("sends_line", [True, False])
def test_a_refused_join_prints_the_join_line_on_a_line_of_its_own(tmp_path, sends_line):
    """RT-6.51, RT-6.34 step 10: /choirbus:join with a refused join (a reason set) prints the
    "Join refused" line and, after it, the join line; an older server sends no `line`, then the
    script builds it from the note's version, else the plugin's."""
    version = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text())["version"]
    line = (f"uvx --from 'git+https://github.com/dembaca/choirbus@v{version}"
            "#subdirectory=mcp' choirbus join '<url>'")
    join = {"source": "file", "reason": "the join file's owner is not the responsible human"}
    if sends_line:
        join["line"] = line
    p, _ = _with(tmp_path, {("GET", "/v1/login/state"): (200, {"state": "none", "join": join})})
    assert p.returncode == 0
    out = p.stdout.splitlines()
    refused = [i for i, ln in enumerate(out) if ln.startswith("Join refused: ")]
    assert len(refused) == 1
    nxt = out[refused[0] + 1]
    assert nxt.startswith("Join with, in your own shell on this host: "
                          "uvx --from 'git+https://github.com/dembaca/choirbus@v")
    assert nxt.endswith("#subdirectory=mcp' choirbus join '<url>'")
    assert sum(ln.startswith("Join with") for ln in out) == 1


def test_an_answer_without_a_state_is_an_error(tmp_path):
    p, _ = _with(tmp_path, {("GET", "/v1/login/state"): (200, {"access_token": EXTRA["access_token"]})})
    assert p.returncode == 1 and p.stdout == ""
    assert EXTRA["access_token"] not in p.stderr


def test_a_wrong_argument_is_a_usage_error(tmp_path):
    p = _run(tmp_path, "http://127.0.0.1:1", "now")
    assert p.returncode == 2 and "usage" in p.stderr


def test_the_commands_run_nothing_and_leave_the_answer_to_the_hook():
    """#772 (ADR-028's amendment, RT-6.34 step 10): /choirbus:join and its old name are answered
    by the prompt hook (hooks/join-command.sh), to the person alone. The command files run
    nothing: no allowed tool, no `!` expansion, no script, so a model that reads them (the hook
    did not answer) cannot bring the link or the code into its context; the model may not start
    them on its own either."""
    for command in (JOIN, COMMAND):
        text = command.read_text()
        head, _, body = text.removeprefix("---\n").partition("\n---\n")
        keys = {line.split(":", 1)[0] for line in head.splitlines() if ":" in line}
        assert {"description", "argument-hint", "disable-model-invocation"} <= keys, command
        assert "allowed-tools" not in keys and "disable-model-invocation: true" in head
        assert "!`" not in text and "$ARGUMENTS" not in body and "choirbus-login.sh\"" not in body
        assert "Run nothing" in body and "RT-6.34" in body and "Never" in body
    assert "/choirbus:join" in COMMAND.read_text()  # the old name points to the new one
    assert os.access(SCRIPT, os.X_OK)

VECTORS = ROOT / "tests" / "vectors" / "login-lines.json"
CASES = json.loads(VECTORS.read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_the_script_prints_the_shared_lines(tmp_path, case):
    """RT-6.34 step 10, #555: the script, the OpenCode plugin and the pi extension print the
    same lines for the same answer (tests/vectors/login-lines.json)."""
    status = case.get("status", 200)
    p, _seen = _with(tmp_path, {("GET", "/v1/login/state"): (status, case["body"])})
    if case["lines"] is None:
        assert p.returncode == 1 and p.stdout == "", (p.stdout, p.stderr)
    else:
        # A 503 prints the state all the same and exits 1, as the server has no login running.
        assert p.returncode == (0 if status == 200 else 1), p.stderr
        assert p.stdout.splitlines() == case["lines"]


def _start_file(tmp_path: Path, rows: list[dict], sid: str = "") -> None:
    import hashlib
    import json as _json

    d = tmp_path / "state" / "choirbus"
    d.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha1(sid.encode()).hexdigest()[:16]
    (d / f"start-stage-sid-{key}.json").write_text(_json.dumps(rows))


def test_without_a_server_it_prints_the_last_start_from_the_file(tmp_path):
    """RT-6.34, RT-6.48: no server answers, the last start's failure is read as data (#825)."""
    import time

    _start_file(tmp_path, [
        {"stage": "settings", "why": "the lookup failed\x1b[31m (no answer)", "step": "restart the session",
         "at": int(time.time()) - 120, "count": 1, "key": ""},
        {"stage": "name", "why": "old", "step": "old", "at": int(time.time()) - 5 * 86400, "count": 1, "key": ""},
    ], sid="sess-1")
    p = _run(tmp_path, "http://127.0.0.1:1", sid="sess-1")
    assert p.returncode == 3
    lines = p.stdout.splitlines()
    assert lines[0].startswith("No MCP server of this session answers")
    assert "Last start (2 min ago): settings: the lookup failed[31m (no answer). Next: restart the session." in lines
    assert "\x1b" not in p.stdout
    assert "old" not in p.stdout


def test_it_reads_only_its_own_sessions_start_file(tmp_path):
    """RT-6.34: another session's file is not this session's last start (#825)."""
    import time

    row = {"stage": "login", "why": "the other one", "step": "restart", "at": int(time.time()), "count": 1, "key": ""}
    _start_file(tmp_path, [row], sid="other")
    mine = _run(tmp_path, "http://127.0.0.1:1", sid="mine")
    assert mine.returncode == 3 and "Last start" not in mine.stdout
    assert "Last start" in _run(tmp_path, "http://127.0.0.1:1", sid="other").stdout


def test_the_state_prints_start_lines(tmp_path):
    """RT-6.34: /choirbus:join prints what failed at the start with its next step (#825)."""
    start = [{"stage": "login", "why": "no login is set up", "step": "join a console", "at": 1, "count": 1}]
    p, _ = _with(tmp_path, {("GET", "/v1/login/state"): (200, {**WAITING, "start": start})})
    assert p.returncode == 0, p.stderr
    assert "Start: login: no login is set up. Next: join a console." in p.stdout.splitlines()
