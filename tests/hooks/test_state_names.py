"""#356, the rename to Choirbus: the scripts find another process's files in both state folders,
`choirbus` and `mm-agent-bus` (read until 0.113.0 (proposed)), the newer file where both hold it,
and write `choirbus` since the second step. Each folder counts only as this user's real one, the
other folder also closed to group and others, judged by `stat` that fails closed (RT-6.17). The
plugin's install under the name `choirbus` counts."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

from conftest import ME, ROOT

LIB = ROOT / "bin" / "choirbus-lib.sh"
# The old paths, kept as aliases; the sweep script leaves these lines alone.
OLD_LIB = ROOT / "bin" / "mm-agent-lib.sh"  # rename-choirbus: keep
OLD_STATUSLINE = ROOT / "bin" / "mm-agent-statusline.sh"  # rename-choirbus: keep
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


def test_the_scripts_write_the_new_folder_and_list_both(tmp_path):
    r = _lib("cb_state_dir; echo; cb_state_dirs", tmp_path)
    assert r.stdout.splitlines() == [f"{tmp_path}/s/choirbus"]  # no folder there yet: none listed
    (tmp_path / "s" / "choirbus").mkdir(parents=True, mode=0o700)
    (tmp_path / "s" / "mm-agent-bus").mkdir(mode=0o700)
    r = _lib("cb_state_dirs", tmp_path)
    assert r.stdout.splitlines() == [f"{tmp_path}/s/choirbus", f"{tmp_path}/s/mm-agent-bus"]


def test_another_folder_open_to_others_or_a_link_is_not_read(tmp_path):
    """session_file.other_state_dirs' rule: a folder this release does not write counts only
    as this user's real directory that group and others cannot write."""
    s = tmp_path / "s"
    f = _at(s / "mm-agent-bus" / f"endpoint-sid-{KEY}.env", "CB_BUS_KEY=old\n", 2000)
    find = lambda: _lib("cb_bus_file", tmp_path, CLAUDE_CODE_SESSION_ID=SID)  # noqa: E731
    assert find().stdout == str(f)
    for mode in (0o777, 0o775, 0o757):
        os.chmod(s / "mm-agent-bus", mode)
        assert find().returncode == 1, oct(mode)
    os.chmod(s / "mm-agent-bus", 0o755)
    (s / "mm-agent-bus").rename(tmp_path / "real")
    (s / "mm-agent-bus").symlink_to(tmp_path / "real")
    assert find().returncode == 1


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


def test_a_mode_stat_cannot_tell_counts_as_open(tmp_path):
    """cb_state_dirs fails closed: without a working stat the other folder is not read."""
    (tmp_path / "s" / "mm-agent-bus").mkdir(parents=True, mode=0o700)
    fake = tmp_path / "fakebin"
    fake.mkdir()
    (fake / "stat").write_text("#!/bin/sh\nexit 1\n")
    (fake / "stat").chmod(0o755)
    assert _lib("cb_state_dirs", tmp_path).stdout.splitlines() == [f"{tmp_path}/s/mm-agent-bus"]
    r = _lib("cb_state_dirs", tmp_path, PATH=f"{fake}:{os.environ['PATH']}")
    assert r.stdout == ""


def test_the_endpoint_file_is_found_in_either_folder_the_newer_one_first(tmp_path):
    """RT-6.17 step 2 (cb_bus_file): an old-only host, a new-only one, and both."""
    s = tmp_path / "s"
    find = lambda: _lib("cb_bus_file", tmp_path, CLAUDE_CODE_SESSION_ID=SID)  # noqa: E731
    assert find().returncode == 1
    old = _at(s / "mm-agent-bus" / f"endpoint-sid-{KEY}.env", "CB_BUS_KEY=old\n", 1000)
    assert find().stdout == str(old)
    new = _at(s / "choirbus" / f"endpoint-sid-{KEY}.env", "CB_BUS_KEY=new\n", 2000)
    assert find().stdout == str(new)
    os.utime(old, (3000, 3000))
    assert find().stdout == str(old)
    os.utime(new, (3000, 3000))  # a tie goes to the newer name
    assert find().stdout == str(new)
    old.unlink()
    assert find().stdout == str(new)


def test_a_workspace_s_endpoint_file_is_found_in_the_new_folder(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    key = hashlib.sha1(str(ws.resolve()).encode()).hexdigest()[:16]
    f = _at(tmp_path / "s" / "choirbus" / f"endpoint-{key}.env", "CB_BUS_KEY=k\nCB_TIE=workspace:x\n", 1000)
    r = _lib("cb_bus_file", tmp_path, CB_WORKSPACE=str(ws))
    assert r.returncode == 0 and r.stdout == str(f)


def test_the_status_line_finds_a_session_file_in_the_old_folder(run):
    d = run.state_dir.parent / "mm-agent-bus"
    d.mkdir(parents=True, mode=0o700)
    (d / f"mcp-sid-{KEY}.env").write_text(f"CB_MM_BOT_USERNAME=agent-new-1\nCB_MM_BOT_USER_ID={ME}\n")
    r = run("bin/choirbus-statusline.sh", stdin=json.dumps({"session_id": SID}),
            CB_MM_BOT_USERNAME=None, CB_MM_BOT_USER_ID=None)
    assert r.stdout == "@agent-new-1"


def _session(d: Path, name: str, pid: str) -> None:
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.env").write_text(f"MM_REG_BOT_NAME={name}\nMM_BOT_USERNAME=agent-{name}\n"
                                   f"MM_BOT_TOKEN=bot-token-for-tests\nMM_SESSION_PID={pid}\n")


def test_the_sweep_counts_a_live_session_of_the_old_folder_and_its_bot_is_no_orphan(mm, run):
    """A session of a release that writes `mm-agent-bus` is live: its bot is left alone, not
    unregistered as an orphan with no session file."""
    (run.state_dir.parent / "mm-agent-bus").mkdir(parents=True, mode=0o700)
    _session(run.state_dir.parent / "mm-agent-bus", "live", str(os.getpid()))
    mm.agent("o" * 26, "agent-live", 1000)
    r = run("bin/choirbus-sweep.sh", MM_REG_SECRET="s")
    assert "ACTIVE  live" in r.stderr and "would unregister agent-live" not in r.stdout
    run("bin/choirbus-sweep.sh", "--apply", MM_REG_SECRET="s")
    assert [p for m, p, _ in mm.writes if m == "DELETE"] == []


def test_the_sweep_unregisters_a_dead_session_of_the_written_folder(mm, run):
    d = run.state_dir.parent / "choirbus"
    _session(d, "dead", "999999")
    r = run("bin/choirbus-sweep.sh", "--apply", CB_MM_BOT_TOKEN=None)
    assert "unregistered dead" in r.stderr and not (d / "dead.env").exists()


def test_an_install_under_the_new_plugin_name_is_seen(tmp_path):
    """RT-6.2 step 6 (cb_newest_plugin_version): the registry key decides, `choirbus` too."""
    tree = tmp_path / "cache" / "choirbus" / "0.112.0"
    (tree / ".claude-plugin").mkdir(parents=True)
    (tree / ".claude-plugin" / "plugin.json").write_text(json.dumps({"version": "0.112.0"}))
    reg = tmp_path / ".claude" / "plugins" / "installed_plugins.json"
    reg.parent.mkdir(parents=True)
    reg.write_text(json.dumps({"plugins": {"choirbus@choirbus": [{"installPath": str(tree)}],
                                           "choirbus-other@x": [{"installPath": "/nowhere"}]}}))
    assert _lib("cb_newest_plugin_version", tmp_path).stdout.strip() == "0.112.0"


def test_every_old_script_name_forwards_to_its_choirbus_script(tmp_path):
    """The second step's aliases: `bin/mm-agent-<part>.sh` runs or sources `bin/choirbus-<part>.sh`,
    so permission rules and status-line commands that name the old path keep working."""
    old = sorted(p for p in (ROOT / "bin").glob("mm-agent-*.sh") if "choirbus" not in p.name)
    assert old and all((ROOT / "bin" / p.name.replace("mm-agent-", "choirbus-")).is_file() for p in old)
    r = subprocess.run(["bash", "-c", 'source "$1"; declare -F cb_state_dir', "_", str(OLD_LIB)],
                       capture_output=True, text=True, timeout=30)  # the old lib sources choirbus-lib.sh
    assert r.stdout.strip() == "cb_state_dir"
    r = subprocess.run(["bash", str(OLD_STATUSLINE)], input="{}", capture_output=True,
                       text=True, timeout=30, env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]})  # runs choirbus-statusline.sh
    assert r.returncode == 0


def test_a_script_that_sources_the_old_lib_still_calls_mm_functions(tmp_path):
    """The old library path keeps its functions' old prefix (until 0.113.0, proposed): each
    mm_<name> calls cb_<name>, arguments passed on, so people's own scripts keep working."""
    script = ('source "$1"; [[ "$(mm_state_dir)" == "$(cb_state_dir)" ]] || exit 3; '
              'declare -F | grep -c " mm_" ; declare -F | grep -c " cb_"')
    r = subprocess.run(["bash", "-c", script, "_", str(OLD_LIB)],
                       capture_output=True, text=True, timeout=30,
                       env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]})
    assert r.returncode == 0, r.stderr
    old, new = r.stdout.split()
    assert int(old) == int(new) > 0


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
