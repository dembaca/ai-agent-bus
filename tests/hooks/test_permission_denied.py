"""RT-6.13 step 8 (#650): auto mode refuses a tool call, the PermissionDenied hook tells the
MCP server, and the Stop hook asks the agent once to tell its human with an ask."""

from __future__ import annotations

import json
import time

import pytest
from conftest import ME

from choirbus import asks, denials

DENIED = "hooks/permission-denied.sh"
STOP = "hooks/stop-inbox-check.sh"
PROMPT = "hooks/turn-status.sh"


@pytest.fixture(autouse=True)
def fresh_denials():
    denials.turn_started()
    yield
    denials.turn_started()


def payload(tool="Bash", tool_input=None, reason="classifier: not asked for"):
    return json.dumps({"session_id": "s", "hook_event_name": "PermissionDenied", "tool_name": tool,
                       "tool_input": tool_input or {}, "tool_use_id": "t1", "reason": reason})


def test_a_bash_denial_is_posted_bounded_and_nothing_is_printed(run):
    """RT-6.13 step 8, #650: control characters dropped, newlines folded, cut at 300."""
    cmd = "rm -rf x\n\x1b[31mecho " + "y " * 200
    r = run(DENIED, stdin=payload(tool_input={"command": cmd}, reason="no\x00 way " + "z " * 200))
    assert r.code == 0 and r.stdout == ""
    (d,) = denials.pending()
    assert d["tool"] == "Bash" and d["preview"].startswith("rm -rf x [31mecho ")
    assert "\x1b" not in d["preview"] and "\n" not in d["preview"] and len(d["preview"]) == 300
    assert d["reason"].startswith("no way ") and len(d["reason"]) == 300


def test_a_write_denial_previews_the_path_not_the_content(run):
    """RT-6.13 step 8, #650: for other tools the file, path, url or pattern."""
    r = run(DENIED, stdin=payload("Write", {"file_path": "/etc/hosts", "content": "secret"}))
    assert r.stdout == ""
    (d,) = denials.pending()
    assert (d["tool"], d["preview"]) == ("Write", "/etc/hosts")


def test_the_denial_hook_fails_open_without_a_server(run):
    """RT-6.13 step 8, #650: no server, no bus session, no JSON: exit 0, nothing printed."""
    r = run(DENIED, stdin=payload(tool_input={"command": "x"}), bus=None)
    assert r.code == 0 and r.stdout == ""
    r = run(DENIED, stdin="not json")
    assert r.code == 0 and r.stdout == "" and denials.pending() == []


def test_the_stop_hook_blocks_once_and_names_the_refusal(run):
    """RT-6.13 step 8, #650: one block with the tool, the preview, the reason and RT-6.13; not
    again in the same turn."""
    run(DENIED, stdin=payload(tool_input={"command": "git push --force"}, reason="force push"))
    r = run(STOP)
    assert r.blocked
    assert "auto mode refused Bash: git push --force (force push)" in r.reason
    assert "ask_human" in r.reason and "RT-6.13" in r.reason and "Never work around" in r.reason
    # not again in this turn, even when the server's mark is lost: the turn state holds it
    denials.turn_started()
    run(DENIED, stdin=payload(tool_input={"command": "again"}))
    assert run(STOP, stdin='{"stop_hook_active": true}').passed


def test_a_stop_after_another_checks_block_still_names_the_refusal(run):
    """RT-6.13 step 8, #650: a stop that follows another check's block in this turn
    (`stop_hook_active`) still gets the refusal's block once, where that block saved the turn
    state: the turn state, not the flag, keeps it to one. Without a saved turn state such a
    stop is passed over, so nothing can loop."""
    run(DENIED, stdin=payload(tool_input={"command": "git push --force"}, reason="force push"))
    assert run(STOP, stdin='{"stop_hook_active": true}').passed  # no turn state saved: passed over
    denials.turn_started()
    run(DENIED, stdin=payload(tool_input={"command": "git push --force"}, reason="force push"))
    run.state_dir.mkdir(parents=True, exist_ok=True)
    (run.state_dir / f"turn-{ME}.env").write_text("DRAINS=1\nSIGNOFF_ASKED=1\nBY_BUS=0\n")  # another block saved it
    r = run(STOP, stdin='{"stop_hook_active": true}')
    assert r.blocked and "auto mode refused Bash: git push --force" in r.reason
    assert run(STOP, stdin='{"stop_hook_active": true}').passed


def test_two_refusals_say_how_many_more(run):
    """RT-6.13 step 8, #650: the newest is named, the others counted."""
    run(DENIED, stdin=payload(tool_input={"command": "one"}))
    run(DENIED, stdin=payload("Write", {"file_path": "/two"}))
    assert "refused Write: /two" in run(STOP).reason


def test_no_block_when_an_ask_came_after_the_refusal(run, monkeypatch):
    """RT-6.13 step 8, #650: the agent told its human already."""
    monkeypatch.setenv("XDG_STATE_HOME", str(run.state_dir.parent))
    run(DENIED, stdin=payload(tool_input={"command": "rm x"}))
    asks.add(ME, "c" * 26, "dembaca", at=time.time() + 5)
    assert run(STOP).passed


def test_a_new_turn_clears_the_refusals(run):
    """RT-6.13 step 8, #650: the prompt hook (state working) begins a turn."""
    run(DENIED, stdin=payload(tool_input={"command": "rm x"}))
    assert run(PROMPT).code == 0
    assert denials.pending() == []
    assert run(STOP).passed
