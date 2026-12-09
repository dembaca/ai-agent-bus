"""The plugin's MCP entry point (entry.py): the plain stdio server, with and
without corral; the old host hooks' settings earn one line and are not used
(RT-6.18 step 15)."""

import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from choirbus import entry, sandbox

MCP = Path(__file__).resolve().parents[1]
SRC = MCP / "src" / "choirbus"
OLD = ("CB_BUS_MCP_ENDPOINT", "MM_BUS_MCP_ENDPOINT", "CB_BUS_UNAVAILABLE", "MM_BUS_UNAVAILABLE",
       "CB_MM_BOT_TOKEN", "MM_BOT_TOKEN", "MATTERMOST_TOKEN", "CORRAL_SANDBOX")


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for name in OLD:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sandbox, "_old_host", "")


def test_the_console_script_and_python_m_start_the_entry_point():
    scripts = tomllib.loads((MCP / "pyproject.toml").read_text())["project"]["scripts"]
    # The name before the rename to Choirbus (#356) went in 0.113.0: an MCP configuration written by
    # hand names choirbus-mcp.
    # `choirbus join` is the person's command at the host's terminal (ADR-028, RT-6.51).
    assert scripts == {"choirbus-mcp": "choirbus.entry:main", "choirbus": "choirbus.joincmd:main"}
    main = (SRC / "__main__.py").read_text()
    assert "from .entry import main" in main


def test_the_host_side_is_gone():
    """Plan B piece 14d: no host process, relay, login channel or self-update."""
    for name in ("hosted.py", "login_relay.py", "selfupdate.py"):
        assert not (SRC / name).exists(), name


def test_entry_is_the_only_way_in():
    """RT-6.18 step 15 (review of #365): server.py has no ``__main__`` of its own, so no start
    skips the guard; nothing documented ran ``python -m choirbus.server``."""
    assert '__name__ == "__main__"' not in (SRC / "server.py").read_text()


def test_host_is_refused_in_one_line(capsys):
    """RT-6.18 step 15: an old preStart that still starts ``--host`` gets one line, exit 1."""
    with pytest.raises(SystemExit) as exc:
        entry.main(["--host", "--state-dir", "/x"])
    err = capsys.readouterr().err
    assert exc.value.code == 1 and err.count("\n") == 1
    assert "--host is gone" in err and "~/.config/corral/config.yml" in err


def test_the_plain_path_runs_the_stdio_server(monkeypatch, capsys):
    from choirbus import server

    ran = []
    monkeypatch.setattr(server, "main", lambda: ran.append(True))
    entry.main([])
    assert ran == [True] and capsys.readouterr().err == "" and sandbox.old_host_warning() == ""


@pytest.mark.parametrize("name", ["CB_BUS_MCP_ENDPOINT", "MM_BUS_MCP_ENDPOINT", "CB_BUS_UNAVAILABLE"])
def test_the_old_host_hooks_get_one_line_and_the_server_serves(monkeypatch, capsys, name):
    """RT-6.18 step 15: the relay's endpoint or the host's "bus off" in the environment:
    one stderr line naming the setting and what to do, the same text in bus_info's
    warning, and the server starts all the same (fail soft)."""
    from choirbus import server

    monkeypatch.setenv(name, "tcp://127.0.0.1:1")
    ran = []
    monkeypatch.setattr(server, "main", lambda: ran.append(True))
    entry.main([])
    err = capsys.readouterr().err
    assert ran == [True] and err.count("\n") == 1
    assert "old corral host hooks are still active" in err and "preStart and postEnd" in err
    assert sandbox.old_host_warning() in err and sandbox.old_host_warning()


def test_a_token_from_the_old_hooks_is_dropped(monkeypatch):
    """RT-6.18 step 15: a bot token inside a corral sandbox is the old host side's: named,
    and dropped from the environment under every name, so nothing in this server uses it."""
    env = {"CORRAL_SANDBOX": "1", "CB_MM_BOT_TOKEN": "t", "MM_BOT_TOKEN": "t", "MATTERMOST_TOKEN": "t"}
    line = sandbox.guard_old_host(env)
    assert line == sandbox.TOKEN_LINE and "handed in by hand" in line and "CB_MM_BOT_TOKEN set" in line
    assert not {"CB_MM_BOT_TOKEN", "MM_BOT_TOKEN", "MATTERMOST_TOKEN"} & set(env)
    env = {"CB_BUS_MCP_ENDPOINT": "tcp://x", "CB_MM_BOT_TOKEN": "t"}
    assert "CB_BUS_MCP_ENDPOINT, CB_MM_BOT_TOKEN set" in sandbox.guard_old_host(env)
    assert "CB_MM_BOT_TOKEN" not in env


def test_a_token_is_dropped_under_every_sandbox_marker(monkeypatch):
    """RT-6.18 step 15: CB_BUS_ENDPOINT marks a sandbox (corral_sandbox) as well, so a bot
    token beside it is dropped too."""
    env = {"CB_BUS_ENDPOINT": "/run/bus.sock", "CB_MM_BOT_TOKEN": "t"}
    assert sandbox.guard_old_host(env) == sandbox.TOKEN_LINE
    assert "CB_MM_BOT_TOKEN" not in env


def test_a_bot_made_by_hand_outside_corral_is_kept(monkeypatch):
    """README "Without a registrar": CB_MM_BOT_TOKEN outside a sandbox is no old hook's."""
    env = {"CB_MM_BOT_TOKEN": "t"}
    assert sandbox.guard_old_host(env) == "" and env == {"CB_MM_BOT_TOKEN": "t"}


async def test_bus_info_carries_the_line(monkeypatch):
    """RT-6.18 step 15: bus_info's warning names the old host side."""
    import json

    from choirbus import server

    monkeypatch.setattr(sandbox, "_old_host", sandbox.OLD_HOST_LINE.format(names="CB_BUS_MCP_ENDPOINT"))
    monkeypatch.setattr(server, "_client", None)
    monkeypatch.setattr(server, "_get_client", lambda: (_ for _ in ()).throw(RuntimeError("no bus")))
    out = json.loads(await server.bus_info())
    assert "old corral host hooks are still active" in out["warning"]


def test_a_started_server_logs_the_line_and_serves(tmp_path):
    """RT-6.18 step 15, end to end: ``python -m`` with the relay's endpoint set prints the
    line once on stderr and serves MCP over stdio (an initialize is answered)."""
    env = {k: v for k, v in os.environ.items() if k not in OLD}
    env.update({"CB_BUS_MCP_ENDPOINT": "tcp://127.0.0.1:1", "HOME": str(tmp_path),
                "XDG_STATE_HOME": str(tmp_path / "state")})
    init = ('{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18",'
            '"capabilities":{},"clientInfo":{"name":"t","version":"1"}}}\n')
    out = subprocess.run([sys.executable, "-m", "choirbus"], input=init, env=env,
                         cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert '"id":1' in out.stdout.replace(" ", ""), out.stderr
    assert out.stderr.count("old corral host hooks are still active") == 1, out.stderr
