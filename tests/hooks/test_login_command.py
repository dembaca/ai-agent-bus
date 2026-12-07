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


def _run(tmp_path: Path, endpoint: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "XDG_STATE_HOME": str(tmp_path / "state"),
           "CB_BUS_ENDPOINT": endpoint, "CB_BUS_KEY": "k" * 32}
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


def test_an_answer_without_a_state_is_an_error(tmp_path):
    p, _ = _with(tmp_path, {("GET", "/v1/login/state"): (200, {"access_token": EXTRA["access_token"]})})
    assert p.returncode == 1 and p.stdout == ""
    assert EXTRA["access_token"] not in p.stderr


def test_a_wrong_argument_is_a_usage_error(tmp_path):
    p = _run(tmp_path, "http://127.0.0.1:1", "now")
    assert p.returncode == 2 and "usage" in p.stderr


def test_the_command_runs_the_script_and_keeps_the_link_off_the_bus():
    """RT-6.34 step 10: the plugin command is the only way the docs teach to ask again; the
    model may not run it on its own, shows the lines as they are and never posts them."""
    text = COMMAND.read_text()
    head, _, body = text.removeprefix("---\n").partition("\n---\n")
    keys = {line.split(":", 1)[0] for line in head.splitlines() if ":" in line}
    assert {"description", "argument-hint", "allowed-tools", "disable-model-invocation"} <= keys
    assert "disable-model-invocation: true" in head
    # the two exact forms, no wildcard: the model cannot run anything else in the command's
    # turn (the crown's read of c2685467)
    allowed = next(line for line in head.splitlines() if line.startswith("allowed-tools:"))
    assert "*" not in allowed and allowed.count("choirbus-login.sh") == 2
    assert '"${CLAUDE_PLUGIN_ROOT}/cli/choirbus-login.sh" $ARGUMENTS' in body
    assert "Never" in body and "post them" in body and "RT-6.34" in body
    assert "/choirbus:login again" in body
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
