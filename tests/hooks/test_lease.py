"""RT-6.6 the status by hand: choirbus-status.sh
(docs/arc42/06-runtime-view.md). The lease and the crown are the MCP server's
(mcp/tests/test_lease.py). The script is the server's client (RT-6.17) and writes no status itself."""

from __future__ import annotations

import asyncio
import os
import time

import pytest
from conftest import CHANNEL, ME, TEAM, VSEG, hook_api
from choirbus import lease

STATUS = "cli/choirbus-status.sh"


def live_crown(run) -> None:
    run.state_dir.mkdir(parents=True, exist_ok=True)
    (run.state_dir / f"coord-{ME}.env").write_text(
        f"CROWN_UNTIL={int(time.time()) + 600}\nPENDING=0\nYIELD_UNTIL=0\n")


def server_env(mm, run) -> dict[str, str]:
    """The environment the MCP server of this session runs with."""
    return {"PATH": os.environ["PATH"], "HOME": str(run.state_dir.parents[1]),
            "XDG_STATE_HOME": str(run.state_dir.parent), "CB_MM_CHAT_URL": mm.url,
            "CB_MM_BOT_TOKEN": "bot-token-for-tests", "CB_MM_BOT_USER_ID": ME, "CB_MM_TEAM_ID": TEAM,
            "CB_MM_CHANNEL_ID": CHANNEL}


@pytest.mark.parametrize("failure", ["error", "slow"])
def test_a_failed_hand_over_writes_nothing(mm, run, monkeypatch, failure):
    """RT-6.6, RT-6.17: the session's server answers /v1/me but its presence
    fails (502) or times out: the script writes no status itself, so it cannot
    clobber the crown the server holds; it exits 1 and says so."""
    live_crown(run)

    async def set_status(client, state, label=""):
        if failure == "slow":
            await asyncio.sleep(1.5)
        raise RuntimeError("Mattermost down")

    monkeypatch.setattr(lease, "set_status", set_status)
    with hook_api(server_env(mm, run)) as bus:
        by_hand = run(STATUS, "working", "proj", CB_BUS_MAX_TIME="1", bus=None, **bus)
        time.sleep(1)  # the slow route ends before the server closes
    assert by_hand.code == 1 and "mm-bus:" in by_hand.stderr
    assert not [w for w in mm.writes if w[0] in ("PUT", "DELETE")]


def test_with_the_server_it_keeps_the_crown(mm, run):
    """RT-6.6, RT-6.17: by hand (runtimes without turn hooks) the state goes to
    the session's MCP server, which shows the 👑 it holds; no token needed."""
    live_crown(run)
    with hook_api(server_env(mm, run)) as bus:
        r = run(STATUS, "working", "proj", bus=None, **bus)
        assert r.code == 0
        until = str(int(time.time()) + 300)
        run(STATUS, "listening", until, bus=None, **bus)
    statuses = [b for m, p, b in mm.writes if p == "/api/v4/users/me/status/custom"]
    # RT-6.6 step 10: the server's crown text carries the receipt marker.
    assert statuses[0]["emoji"] == "crown" and statuses[0]["text"] == f"coordinator · working · \U0001F440 · proj{VSEG} · ~agents"
    assert statuses[1]["text"].startswith("coordinator · listening · until")


def test_another_sessions_server_is_not_asked(mm, run):
    """RT-6.6, RT-6.17: a server that serves another bot than MM_BOT_USER_ID
    names is never asked: nothing changes (exit 1)."""
    live_crown(run)
    with hook_api(server_env(mm, run)) as bus:
        r = run(STATUS, "working", "proj", CB_MM_BOT_USER_ID="z" * 26, bus=None, **bus)
        assert r.code == 1 and "another bot" in r.stderr and mm.writes == []


def test_by_hand_without_a_server_it_says_what_to_do(mm, run):
    """RT-6.17 error handling: no token in an agent's shell, so without its
    session's MCP server the script changes nothing, names what to start
    (exit 3), and leaves offline to the server."""
    r = run(STATUS, "working", "proj", bus=None)
    assert r.code == 3 and "start the MCP server of this session" in r.stderr
    assert run(STATUS, "offline", bus=None).code == 2
    assert mm.writes == []


def test_a_wrong_call_says_how(run):
    assert run(STATUS, "listening", "soon").code == 2
    assert run(STATUS, "renew").code == 2
