"""RT-6.9 coordination overhead counters (docs/arc42/06-runtime-view.md)."""

from __future__ import annotations

import json
import time

from conftest import ME, PROJECT

STOP = "hooks/stop-inbox-check.sh"
PROMPT = "hooks/turn-status.sh"
LISTEN = "bin/mm-agent-listen.sh"
IN_PROJECT = {"MM_PROJECT_CHANNEL_ID": PROJECT}


def events(run) -> list[dict]:
    f = run.state_dir / f"stats-{ME}.jsonl"
    return [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []


def test_hooks_and_listener_count_what_the_plugin_causes(mm, run):
    """RT-6.9 step 1: turns, forced rounds and wake-ups land in the counter file."""
    run(PROMPT)
    mm.unread_dm(1)
    run(STOP)                                           # drain round
    run(LISTEN, "--until", str(int(time.time()) + 5), MM_LISTEN_POLL_SEC="1", **IN_PROJECT)
    kinds = [(e["k"], e.get("kind") or e.get("reason")) for e in events(run)]
    assert ("turn", None) in kinds
    assert ("block", "drain") in kinds
    assert ("wake", "dm") in kinds
    assert all(isinstance(e["t"], int) for e in events(run))


def test_a_turn_ends_at_the_stop_that_lets_go(mm, run):
    """RT-6.9 step 1: the start is noted by the prompt hook, the end by the Stop
    hook that does not block; forced rounds belong to the same turn."""
    run(PROMPT)
    mm.unread_dm(1)
    assert all(run(STOP).blocked for _ in range(3))     # three drain rounds: no end
    assert [e["k"] for e in events(run)] == ["turn", *["block", "inject"] * 3]
    assert run(STOP).passed                              # the count is stale: let go
    kinds = [e["k"] for e in events(run)]
    assert kinds.count("turn") == 1 and kinds[-1] == "turn_end"
    assert kinds.count("turn_end") == 1
    assert events(run)[0]["by"] == "human"


def test_the_bus_starts_a_turn_by_a_listener_that_ended_on_a_message(mm, run):
    """RT-6.9 step 1: a turn the listener's wake-up started is the bus's; a
    prompt with the listener gone, or still waiting, is the human's."""
    f = run.state_dir / f"listen-{ME}.env"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("PID=0\nENDED=event\n")
    run(PROMPT)
    f.write_text("PID=0\nENDED=over\n")               # fresh: the window's end woke it
    run(PROMPT)
    f.write_text("PID=0\nENDED=\n")                   # nothing woke it: the human typed
    run(PROMPT)
    run(PROMPT)                                         # no window at all
    assert [e["by"] for e in events(run) if e["k"] == "turn"] == ["bus", "bus", "human", "human"]
