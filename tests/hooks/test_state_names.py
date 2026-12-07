"""#356, the rename to Choirbus, its last step (0.113.0): the scripts write and read the state
folder `choirbus` alone; `mm-agent-bus`, read until 0.112.0, is not looked at any more. The folder
counts only as this user's real one (RT-6.17). The plugin's install under the name `choirbus`
alone counts."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

from conftest import ME, ROOT

LIB = ROOT / "cli" / "choirbus-lib.sh"
SID = "sess-356"
KEY = hashlib.sha1(SID.encode()).hexdigest()[:16]


def _lib(script: str, tmp_path: Path, **env: str) -> subprocess.CompletedProcess:
    base = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "XDG_STATE_HOME": str(tmp_path / "s"), **env}
    return subprocess.run(["bash", "-c", f'source "$1"; {script}', "_", str(LIB)],
                          env=base, capture_output=True, text=True, timeout=30)


def _at(path: Path, text: str, mtime: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    os.utime(path, (mtime, mtime))
    return path


def test_the_scripts_write_and_list_the_new_folder_alone(tmp_path):
    r = _lib("cb_state_dir; echo; cb_state_dirs", tmp_path)
    assert r.stdout.splitlines() == [f"{tmp_path}/s/choirbus"]  # no folder there yet: none listed
    (tmp_path / "s" / "choirbus").mkdir(parents=True, mode=0o700)
    (tmp_path / "s" / "mm-agent-bus").mkdir(mode=0o700)  # a folder before 0.111.0: never listed
    r = _lib("cb_state_dirs", tmp_path)
    assert r.stdout.splitlines() == [f"{tmp_path}/s/choirbus"]


def test_the_written_folder_may_be_open_to_the_group_but_not_a_link(tmp_path):
    """session_file.written_dir_problem's rule (`-O`): a `mkdir -p` under umask 002 makes it
    0775, which counts; a link in its place does not."""
    s = tmp_path / "s"
    f = _at(s / "choirbus" / f"endpoint-sid-{KEY}.env", "CB_BUS_KEY=new\n", 2000)
    find = lambda: _lib("cb_bus_file", tmp_path, CLAUDE_CODE_SESSION_ID=SID)  # noqa: E731
    os.chmod(s / "choirbus", 0o775)
    assert find().stdout == str(f)
    (s / "choirbus").rename(tmp_path / "real")
    (s / "choirbus").symlink_to(tmp_path / "real")
    assert find().returncode == 1


def test_the_endpoint_file_is_found_in_the_new_folder_alone(tmp_path):
    """RT-6.17 step 2 (cb_bus_file): a file only in `mm-agent-bus` (a server before 0.111.0) is
    no endpoint since 0.113.0; the one in `choirbus` is, whatever the old one's age."""
    s = tmp_path / "s"
    find = lambda: _lib("cb_bus_file", tmp_path, CLAUDE_CODE_SESSION_ID=SID)  # noqa: E731
    assert find().returncode == 1
    _at(s / "mm-agent-bus" / f"endpoint-sid-{KEY}.env", "CB_BUS_KEY=old\n", 3000)
    assert find().returncode == 1
    new = _at(s / "choirbus" / f"endpoint-sid-{KEY}.env", "CB_BUS_KEY=new\n", 2000)
    assert find().stdout == str(new)


def test_a_workspace_s_endpoint_file_is_found_in_the_new_folder(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    key = hashlib.sha1(str(ws.resolve()).encode()).hexdigest()[:16]
    f = _at(tmp_path / "s" / "choirbus" / f"endpoint-{key}.env", "CB_BUS_KEY=k\nCB_TIE=workspace:x\n", 1000)
    r = _lib("cb_bus_file", tmp_path, CB_WORKSPACE=str(ws))
    assert r.returncode == 0 and r.stdout == str(f)


def test_the_status_line_reads_no_session_file_of_the_old_folder(run):
    d = run.state_dir.parent / "mm-agent-bus"
    d.mkdir(parents=True, mode=0o700)
    (d / f"mcp-sid-{KEY}.env").write_text(f"CB_MM_BOT_USERNAME=agent-new-1\nCB_MM_BOT_USER_ID={ME}\n")
    r = run("cli/choirbus-statusline.sh", stdin=json.dumps({"session_id": SID}),
            CB_MM_BOT_USERNAME=None, CB_MM_BOT_USER_ID=None)
    assert "agent-new-1" not in r.stdout


def _session(d: Path, name: str, pid: str) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.env").write_text(f"MM_REG_BOT_NAME={name}\nMM_BOT_USERNAME=agent-{name}\n"
                                   f"MM_BOT_TOKEN=bot-token-for-tests\nMM_SESSION_PID={pid}\n")


def test_the_sweep_reads_no_session_of_the_old_folder(mm, run):
    """A session file in `mm-agent-bus` (a release before 0.111.0) is not read since 0.113.0: its
    bot counts as one without a session, shown in the dry run (the operator applies it)."""
    (run.state_dir.parent / "mm-agent-bus").mkdir(parents=True, mode=0o700)
    _session(run.state_dir.parent / "mm-agent-bus", "live", str(os.getpid()))
    mm.agent("o" * 26, "agent-live", 1000)
    r = run("cli/choirbus-sweep.sh", MM_REG_SECRET="s")
    assert "ACTIVE  live" not in r.stderr and "would unregister agent-live" in r.stdout


def test_the_sweep_unregisters_a_dead_session_of_the_written_folder(mm, run):
    d = run.state_dir.parent / "choirbus"
    _session(d, "dead", "999999")
    r = run("cli/choirbus-sweep.sh", "--apply", CB_MM_BOT_TOKEN=None)
    assert "unregistered dead" in r.stderr and not (d / "dead.env").exists()


def test_an_install_under_the_new_plugin_name_is_seen(tmp_path):
    """RT-6.2 step 6 (cb_newest_plugin_version): the registry key decides, `choirbus` too."""
    tree = tmp_path / "cache" / "choirbus" / "0.112.0"
    (tree / ".claude-plugin").mkdir(parents=True)
    (tree / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": "0.112.0"}))
    reg = tmp_path / ".claude" / "plugins" / "installed_plugins.json"
    reg.parent.mkdir(parents=True)
    old = tmp_path / "cache" / "ai-agent-bus" / "0.120.0"
    (old / ".claude-plugin").mkdir(parents=True)
    (old / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": "0.120.0"}))
    reg.write_text(json.dumps({"plugins": {"choirbus@choirbus": [{"installPath": str(tree)}],
                                           "choirbus-other@x": [{"installPath": "/nowhere"}],
                                           # the name before 0.111.0: no longer this plugin (#356)
                                           "ai-agent-bus@ai-agent-bus": [{"installPath": str(old)}]}}))
    assert _lib("cb_newest_plugin_version", tmp_path).stdout.strip() == "0.112.0"


def test_the_old_script_names_are_gone_and_the_scripts_live_in_cli():
    """0.113.0 (#673, #356): the `bin/mm-agent-*.sh` forwarders of the rename's second step are
    gone, and the scripts moved from `bin/` to `cli/`, since claude.ai refuses a plugin with a
    `bin/` folder. A status line or permission rule that names the old path now names nothing."""
    assert not (ROOT / "bin").exists()
    tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    assert not [f for f in tracked.splitlines() if f.rsplit("/", 1)[-1].startswith("mm-agent-") and f.endswith(".sh")]
    assert sorted(p.name for p in (ROOT / "cli").glob("*.sh")) == [
        "choirbus-lib.sh", "choirbus-listen.sh", "choirbus-login.sh", "choirbus-poll.sh",
        "choirbus-post.sh", "choirbus-status.sh", "choirbus-statusline.sh", "choirbus-sweep.sh",
        "choirbus-symbols.sh", "choirbus-unread.sh", "choirbus-unregister.sh"]


def test_the_shell_writes_nothing_into_a_written_folder_it_does_not_own(tmp_path):
    """RT-6.17 (cb_state_dir, cb_state_mkdir): the folder this release writes is judged before
    any shell write, as session_file.written_dir_problem; a link in its place takes nothing, a
    folder another user owns neither (the owner check stubbed: no second user here), and the
    group's 0775 passes."""
    s, real = tmp_path / "s", tmp_path / "real"
    s.mkdir()
    real.mkdir()
    (s / "choirbus").symlink_to(real)
    r = _lib("cb_state_dir", tmp_path)
    assert r.returncode == 1 and r.stdout == ""
    assert _lib(f"cb_bot_state_file turn {ME}", tmp_path).returncode == 1
    assert _lib(f'cb_state_mkdir "{s}/choirbus"', tmp_path).returncode == 1
    _lib("cb_env_warn hello", tmp_path, CB_ENV_QUIET="1")
    assert list(real.iterdir()) == []
    (s / "choirbus").unlink()
    (s / "choirbus").mkdir()
    os.chmod(s / "choirbus", 0o775)
    assert _lib("cb_state_dir", tmp_path).stdout == f"{s}/choirbus"
    r = _lib('cb_state_ok() { return 1; }; cb_state_dir || echo refused', tmp_path)
    assert r.stdout == "refused\n"
    assert _lib(f'cb_state_ok() {{ return 1; }}; cb_state_mkdir "{s}/choirbus"', tmp_path).returncode == 1
    assert _lib(f'cb_state_mkdir "{tmp_path}/elsewhere"', tmp_path).returncode == 0  # not the state folder


def test_a_new_written_folder_is_made_private_by_the_shell(tmp_path):
    assert _lib(f'umask 002; cb_state_mkdir "{tmp_path}/s/choirbus"', tmp_path).returncode == 0
    assert oct((tmp_path / "s" / "choirbus").stat().st_mode & 0o777) == "0o700"
