"""Background work in the presence (#664, RT-6.6 step 14): the Stop and SubagentStop hooks count
Claude Code's `background_tasks` and hand the session's server two numbers, never a task's
description or command; without jq, without the list or with input jq cannot read they send
nothing, and they never block or fail a turn's end."""

from __future__ import annotations

import json
import subprocess

import pytest
from conftest import ROOT

from choirbus import background

LIB = ROOT / "cli" / "choirbus-lib.sh"
SUBAGENT_STOP = "hooks/subagent-stop.sh"
SECRET = "curl https://secret.example/token=abc123"
TASKS = [
    {"id": "b1", "type": "shell", "status": "running", "description": "watch CI", "command": SECRET},
    {"id": "b2", "type": "subagent", "status": "running", "description": "review the diff",
     "agent_type": "general-purpose"},
    {"id": "b3", "type": "subagent", "status": "running", "description": "search", "agent_type": "Explore"},
    {"id": "b4", "type": "monitor", "status": "running", "description": "tail log", "command": "tail -f x"},
    {"id": "b5", "type": "shell", "status": "completed", "description": "done", "command": "make"},
]


def _report(hook_input: str, *, path: str | None = None) -> list[str]:
    """cb_background_report with cb_bus stubbed: the calls it made, one line each."""
    script = ('source "$1"; OUT="$2"; cb_bus() { printf "%s\\n" "$*" >> "$OUT"; return 0; }; '
              f'{"PATH=" + path + "; " if path is not None else ""}'
              'CB_HOOK_INPUT="$3" cb_background_report; echo "rc=$?" >> "$OUT"')
    import tempfile

    (ROOT / ".pytest-tmp").mkdir(exist_ok=True)
    out = tempfile.NamedTemporaryFile(dir=ROOT / ".pytest-tmp", delete=False).name
    r = subprocess.run(["bash", "-c", script, "_", str(LIB), out, hook_input],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    with open(out) as f:
        return f.read().splitlines()


def test_the_counts_from_background_tasks_numbers_only():
    """RT-6.6 step 14, #664: two subagents, two jobs (a shell and a monitor); the ended one does not
    count; nothing of a description, command or agent type leaves the hook."""
    calls = _report(json.dumps({"session_id": "s", "background_tasks": TASKS}))
    assert calls[-1] == "rc=0"
    posted = [c for c in calls if c.startswith("POST /v1/background ")]
    assert len(posted) == 1
    body = json.loads(posted[0].split(" ", 2)[2])
    assert body == {"subagents": 2, "jobs": 2}
    text = "\n".join(calls)
    for leak in ("secret.example", "abc123", "watch CI", "review the diff", "general-purpose", "tail -f"):
        assert leak not in text


def test_empty_list_is_zero_and_a_count_is_capped():
    assert json.loads(_report('{"background_tasks": []}')[0].split(" ", 2)[2]) == {"subagents": 0, "jobs": 0}
    many = [{"id": str(i), "type": "shell", "status": "running"} for i in range(150)]
    body = json.loads(_report(json.dumps({"background_tasks": many}))[0].split(" ", 2)[2])
    assert body == {"subagents": 0, "jobs": 99}


@pytest.mark.parametrize("hook_input", ["{}", '{"background_tasks": null}', '{"background_tasks": "x"}',
                                        "not json at all", ""])
def test_no_list_or_unreadable_input_sends_nothing(hook_input):
    assert _report(hook_input) == ["rc=0"]


def test_without_jq_nothing_is_sent_and_nothing_fails():
    """#664 (the crown's guard): no jq on the PATH, the hook sends nothing and goes on."""
    assert _report(json.dumps({"background_tasks": TASKS}), path="/nonexistent") == ["rc=0"]


def test_the_report_has_a_time_limit_of_its_own():
    """#664, the crown's point from 6ksh's review: the count is informative, so its POST gets
    1 s, not CB_BUS_MAX_TIME's 3 s; a slow server never holds a turn's end for it."""
    import tempfile

    (ROOT / ".pytest-tmp").mkdir(exist_ok=True)
    out = tempfile.NamedTemporaryFile(dir=ROOT / ".pytest-tmp", delete=False).name
    script = ('source "$1"; OUT="$2"; CB_BUS_MAX_TIME=3; '
              'cb_bus() { printf "max=%s\\n" "$CB_BUS_MAX_TIME" >> "$OUT"; }; '
              'CB_HOOK_INPUT="$3" cb_background_report; printf "after=%s\\n" "$CB_BUS_MAX_TIME" >> "$OUT"')
    r = subprocess.run(["bash", "-c", script, "_", str(LIB), out, json.dumps({"background_tasks": TASKS})],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    with open(out) as f:
        assert f.read().splitlines() == ["max=1", "after=3"]  # the hook's own setting is kept


@pytest.fixture
def fresh_counts(monkeypatch):
    monkeypatch.setattr(background, "_counts", None)
    monkeypatch.setattr(background, "_at", 0.0)


def test_the_subagent_stop_hook_hands_the_server_the_counts(run, fresh_counts):
    """RT-6.6 step 14, #664: the SubagentStop hook, against the session's real hook API: the server
    keeps the counts, the hook prints nothing and blocks nothing."""
    r = run(SUBAGENT_STOP, stdin=json.dumps({"session_id": "s", "hook_event_name": "SubagentStop",
                                              "agent_type": "Explore", "background_tasks": TASKS}))
    assert r.code == 0 and r.stdout.strip() == "" and not r.blocked
    assert background._counts == (2, 2)


def test_the_subagent_stop_hook_without_a_server_fails_open(run, fresh_counts):
    r = run(SUBAGENT_STOP, stdin=json.dumps({"background_tasks": TASKS}), bus=None)
    assert r.code == 0 and r.stdout.strip() == ""
    assert background._counts is None


def test_hooks_json_runs_it_on_subagent_stop():
    hooks = json.loads((ROOT / "hooks" / "hooks.json").read_text())
    entry = hooks["hooks"]["SubagentStop"][0]["hooks"][0]
    assert entry["command"] == 'bash "${CLAUDE_PLUGIN_ROOT}/hooks/subagent-stop.sh"' and entry["timeout"] == 5
    assert "background_tasks" in hooks["description"] and "never a task's description or command" in hooks["description"]
