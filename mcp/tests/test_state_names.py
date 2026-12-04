"""#356, the rename to Choirbus: the first step made the MCP server find the names `choirbus`
beside the old ones, the second flipped what it writes. The state folder `choirbus` (and
`mm-agent-bus`, read until 0.113.0 (proposed)); the keychain service `choirbus-login` (and
`mm-agent-bus-login`); the plugin, the channel entry, the MCP server key and the skill under the
name `choirbus`. The folder written is judged for this user only, the login store is copied
once under each entry's lock (RT-6.17, RT-6.34)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from test_keystore import FakeCli, _encoded

from choirbus import attach, channel, hookapi, keystore, overhead, server, session_file


@pytest.fixture
def base(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(d))
    return d


def _at(path: Path, text: str, mtime: int) -> Path:
    """A private file (0600) in a private directory (0700), as the stores keep them."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    path.write_text(text)
    os.chmod(path, 0o600)
    os.utime(path, (mtime, mtime))
    return path


# --- the state folders --------------------------------------------------------------------

def test_this_release_writes_the_new_folder_and_reads_both(base):
    assert session_file.STATE_DIR_NAMES == ("choirbus", "mm-agent-bus")
    assert session_file.state_dir() == base / "choirbus"
    assert session_file.state_dirs() == [base / "choirbus", base / "mm-agent-bus"]
    assert session_file.older_state_names() == ("mm-agent-bus",)


def test_a_file_s_twin_lies_in_the_other_folder_only(base, tmp_path):
    own = session_file.state_dir() / "endpoint-sid-0123456789abcdef.env"
    assert session_file.elsewhere(own) == []  # no other folder yet
    (base / "mm-agent-bus").mkdir(parents=True, mode=0o700)
    assert session_file.elsewhere(own) == [base / "mm-agent-bus" / own.name]
    assert session_file.elsewhere(tmp_path / "x" / own.name) == []  # not in a state folder


@pytest.mark.parametrize("mode", [0o777, 0o775, 0o757])
def test_another_folder_open_to_group_or_world_is_not_trusted(base, mode):
    own = session_file.state_dir() / "endpoint-sid-0123456789abcdef.env"
    (base / "mm-agent-bus").mkdir(parents=True)
    os.chmod(base / "mm-agent-bus", mode)
    assert session_file.other_state_dirs() == [] and session_file.elsewhere(own) == []
    os.chmod(base / "mm-agent-bus", 0o755)  # readable is fine, writable is not
    assert session_file.other_state_dirs() == [base / "mm-agent-bus"]


def test_another_folder_that_is_a_link_or_another_user_s_is_not_trusted(base, tmp_path, monkeypatch):
    (tmp_path / "real").mkdir(mode=0o700)
    base.mkdir()
    (base / "mm-agent-bus").symlink_to(tmp_path / "real")
    assert session_file.other_state_dirs() == []
    (base / "mm-agent-bus").unlink()
    (base / "mm-agent-bus").mkdir(mode=0o700)
    assert session_file.other_state_dirs() == [base / "mm-agent-bus"]
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)  # someone else's folder
    assert session_file.other_state_dirs() == []


def test_the_written_folder_may_be_open_to_the_group_but_must_be_this_user_s_real_one(base, tmp_path, monkeypatch):
    """Owner only (session_file.written_dir_problem): a shell's 0775 passes; a link or another
    user's folder is never written into, so one made first by someone else is not taken."""
    own = base / "choirbus"
    own.mkdir(parents=True)
    os.chmod(own, 0o775)
    assert session_file.written_dir_problem(own) == ""
    session_file.write_private(own / "a.env", "A=1\n")
    os.chmod(own, 0o777)
    assert session_file.written_dir_problem(own) == ""  # the mode is not judged, the owner is
    os.chmod(own, 0o700)
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)  # someone else made it first
    assert session_file.written_dir_problem(own) == "is not owned by this user"
    with pytest.raises(OSError, match="not owned by this user"):
        session_file.write_private(own / "b.env", "B=1\n")
    with pytest.raises(keystore.KeyStoreError, match="not owned by this user"):
        keystore.HostFile(own / "login").save("nkey_seed", "SEED")
    assert not (own / "b.env").exists() and not (own / "login").exists()
    monkeypatch.undo()
    monkeypatch.setenv("XDG_STATE_HOME", str(base))
    own.rename(tmp_path / "real")
    own.symlink_to(tmp_path / "real")
    assert session_file.written_dir_problem(own) == "is a link or not a directory"
    with pytest.raises(OSError, match="link"):
        session_file.write_private(own / "b.env", "B=1\n")


def test_the_server_makes_the_written_folder_private_and_never_tightens_one_found(base):
    """make_state_dir, at the server's start: 0700 even under umask 002; one a shell made
    first (0775) is left as it is and named, the login store then not copied."""
    old = os.umask(0o002)
    try:
        assert session_file.make_state_dir() == ""
    finally:
        os.umask(old)
    assert oct((base / "choirbus").stat().st_mode & 0o777) == "0o700"
    os.chmod(base / "choirbus", 0o775)
    assert session_file.make_state_dir() == "writable by others"
    assert oct((base / "choirbus").stat().st_mode & 0o777) == "0o775"


# --- the copy, once ------------------------------------------------------------------------

def test_the_copy_leaves_the_source_and_marks_what_it_copied(tmp_path):
    src, dst = tmp_path / "old" / "login", tmp_path / "new" / "login"
    _at(src / "nkey_seed", "SEED", 1000)
    _at(src / ".nkey_seed.lock", "", 1000)  # a lock: not copied
    assert session_file.copy_dir_once(src, dst) == ["nkey_seed"]
    assert (dst / "nkey_seed").read_text() == "SEED" and (src / "nkey_seed").read_text() == "SEED"
    assert not (dst / ".nkey_seed.lock").exists()
    assert oct(dst.stat().st_mode & 0o777) == "0o700"
    assert oct((dst / "nkey_seed").stat().st_mode & 0o777) == "0o600"
    marker = (dst / session_file.COPIED_MARK).read_text().splitlines()
    assert marker == [f"CB_COPIED_FROM={src}", f"nkey_seed={1000 * 10**9}"]
    assert session_file.copy_dir_once(src, dst) == []  # once


def test_a_deleted_copy_comes_back_only_from_a_newer_source(tmp_path):
    src, dst = tmp_path / "old", tmp_path / "new"
    _at(src / "refresh_a", "one", 1000)
    session_file.copy_dir_once(src, dst)
    (dst / "refresh_a").unlink()  # the store deleted it (a logout)
    assert session_file.copy_dir_once(src, dst) == []
    _at(src / "refresh_a", "two", 2000)  # an older release wrote it since
    assert session_file.copy_dir_once(src, dst) == ["refresh_a"]
    assert (dst / "refresh_a").read_text() == "two"


def test_only_a_newer_source_replaces_a_target(tmp_path):
    src, dst = tmp_path / "old", tmp_path / "new"
    _at(src / "refresh_a", "older", 1000)
    _at(dst / "refresh_a", "kept", 2000)
    os.chmod(dst, 0o700)
    assert session_file.copy_dir_once(src, dst) == []
    assert (dst / "refresh_a").read_text() == "kept"
    _at(src / "refresh_a", "newer", 3000)
    assert session_file.copy_dir_once(src, dst) == ["refresh_a"]
    assert (dst / "refresh_a").read_text() == "newer"


def test_symlinks_are_refused(tmp_path):
    secret = _at(tmp_path / "elsewhere" / "secret", "S", 1000)
    src, dst = tmp_path / "old", tmp_path / "new"
    src.mkdir()
    (src / "nkey_seed").symlink_to(secret)  # a link as source file
    assert session_file.copy_dir_once(src, dst) == [] and not dst.exists()
    link_src = tmp_path / "linked"
    link_src.symlink_to(tmp_path / "elsewhere")  # a link as source directory
    assert session_file.copy_dir_once(link_src, dst) == []
    _at(src / "refresh_a", "R", 1000)
    (tmp_path / "target").mkdir()
    link_dst = tmp_path / "link-dst"
    link_dst.symlink_to(tmp_path / "target")  # a link as target directory
    assert session_file.copy_dir_once(src, link_dst) == [] and not (tmp_path / "target" / "refresh_a").exists()
    dst.mkdir(mode=0o700)
    (dst / "refresh_a").symlink_to(tmp_path / "target" / "planted")  # a link as target file
    assert session_file.copy_dir_once(src, dst) == [] and not (tmp_path / "target" / "planted").exists()


@pytest.mark.parametrize("bad", ["dir", "file", "link"])
def test_a_source_the_store_would_refuse_is_not_copied(tmp_path, bad):
    src, dst = tmp_path / "old", tmp_path / "new"
    f = _at(src / "nkey_seed", "SEED", 1000)
    if bad == "dir":
        os.chmod(src, 0o777)
    elif bad == "file":
        os.chmod(f, 0o666)
    else:
        f.unlink()
        f.symlink_to(_at(tmp_path / "elsewhere" / "s", "S", 1000))
    assert session_file.copy_dir_once(src, dst) == [] and not (dst / "nkey_seed").exists()


def test_another_user_s_source_is_not_copied(tmp_path, monkeypatch):
    src, dst = tmp_path / "old", tmp_path / "new"
    _at(src / "nkey_seed", "SEED", 1000)
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    assert session_file.copy_dir_once(src, dst) == []


def test_a_target_open_to_others_takes_nothing(tmp_path):
    src, dst = tmp_path / "old", tmp_path / "new"
    _at(src / "nkey_seed", "SEED", 1000)
    dst.mkdir()
    os.chmod(dst, 0o777)
    assert session_file.copy_dir_once(src, dst) == [] and not (dst / "nkey_seed").exists()


def test_a_linked_target_login_takes_neither_the_store_nor_its_overflow(base, tmp_path, monkeypatch):
    old = base / "mm-agent-bus" / "login"
    _at(old / "nkey_seed", "SEED", 1000)
    _at(old / "overflow" / "refresh_a", "LONG", 1000)
    os.chmod(old, 0o700)
    behind = tmp_path / "behind"
    behind.mkdir(mode=0o700)
    (base / "choirbus").mkdir(mode=0o700)
    (base / "choirbus" / "login").symlink_to(behind)
    assert keystore.carry_login({}) == []
    assert list(behind.iterdir()) == []


def test_the_login_store_is_carried_over_only_once_the_folder_changes(base, monkeypatch):
    old = base / "mm-agent-bus" / "login"
    _at(old / "nkey_seed", "SEED", 1000)
    _at(old / "overflow" / "refresh_a", "LONG", 1000)
    os.chmod(old, 0o700)
    with monkeypatch.context() as m:  # a release before the flip: nothing
        m.setattr(session_file, "STATE_DIR_NAME", "mm-agent-bus")
        assert keystore.carry_login({}) == []
    assert not (base / "choirbus").exists()
    assert keystore.store_directory({}) == base / "choirbus" / "login"
    assert keystore.carry_login({}) == ["nkey_seed", "refresh_a"]
    assert (base / "choirbus" / "login" / "overflow" / "refresh_a").read_text() == "LONG"
    assert (old / "nkey_seed").exists()  # left for a release that still reads it


def test_under_corral_the_login_store_follows_the_folder_too(tmp_path, monkeypatch):
    env = {"CORRAL_SANDBOX": "1", "HOME": str(tmp_path)}
    assert keystore.store_directory(env) == tmp_path / ".local" / "state" / "choirbus" / "login"
    assert keystore.store_directory(env, "mm-agent-bus") == tmp_path / ".local" / "state" / "mm-agent-bus" / "login"


@pytest.mark.parametrize("bad", ["foreign", "link"])
def test_the_state_folder_is_judged_before_login_is_made_in_it(base, tmp_path, monkeypatch, bad):
    """keystore._login_target: nothing is made in a target state folder it would refuse."""
    _at(base / "mm-agent-bus" / "login" / "nkey_seed", "SEED", 1000)
    if bad == "foreign":
        inside = base / "choirbus"
        inside.mkdir(mode=0o700)
        monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)  # someone else made it first
    else:
        inside = tmp_path / "behind"
        inside.mkdir(mode=0o700)
        (base / "choirbus").symlink_to(inside)
    assert keystore._login_target(base / "choirbus" / "login") is False
    assert keystore.carry_login({}) == []
    assert list(inside.iterdir()) == []


def test_a_written_folder_a_shell_made_0775_still_takes_the_login(base):
    """A shell's `mkdir -p` under umask 002 made `choirbus/` before the server: the copy still
    runs (the folder written is judged for this user only); `login/` itself is made 0700."""
    _at(base / "mm-agent-bus" / "login" / "nkey_seed", "SEED", 1000)
    (base / "choirbus").mkdir()
    os.chmod(base / "choirbus", 0o775)
    assert keystore.carry_login({}) == ["nkey_seed"]
    assert oct((base / "choirbus" / "login").stat().st_mode & 0o777) == "0o700"


def test_an_entry_whose_lock_another_holds_is_left_for_later(base):
    """Each entry's copy holds that entry's lock (keystore._entry_lock): while a refresh
    holds it, that entry is not copied; the others are."""
    old = base / "mm-agent-bus" / "login"
    _at(old / "nkey_seed", "SEED", 1000)
    _at(old / "refresh_a", "R", 1000)
    _at(old / "overflow" / "refresh_a", "LONG", 1000)
    os.chmod(old, 0o700)
    new = keystore.store_directory({})
    new.mkdir(parents=True, mode=0o700)
    os.chmod(new.parent, 0o700)
    locks = keystore.HostFile(new)
    held = locks.try_lock("refresh_a")
    assert held is not None
    try:
        assert keystore.carry_login({}) == ["nkey_seed"]  # refresh_a and its overflow wait
    finally:
        locks.unlock(held)
    assert keystore.carry_login({}) == ["refresh_a", "refresh_a"]
    assert (new / "overflow" / "refresh_a").read_text() == "LONG"


# --- the keychain's services ---------------------------------------------------------------

def _mac(tmp_path, cli, **kw):
    return keystore.MacKeychain(tmp_path / "locks", runner=cli, **kw)


def test_the_written_service_is_read_first_then_the_other_one(tmp_path):
    cli = FakeCli()
    s = _mac(tmp_path, cli)
    assert s.service == keystore.SERVICE == "choirbus-login"
    assert keystore.SERVICES == ("choirbus-login", "mm-agent-bus-login")
    assert s.read_services == ("choirbus-login", "mm-agent-bus-login")
    cli.items[("mm-agent-bus-login", "nkey_seed")] = _encoded("OLD").encode()
    assert s.load("nkey_seed") == "OLD" and s.exists("nkey_seed")  # written by an older release
    cli.items[("choirbus-login", "nkey_seed")] = _encoded("NEW").encode()
    assert s.load("nkey_seed") == "NEW"


def test_before_the_flip_a_save_lifts_the_newer_service_s_entry(tmp_path, monkeypatch):
    """What a release that writes the old service does (kept while older ones run)."""
    monkeypatch.setattr(keystore, "SERVICE", "mm-agent-bus-login")
    cli = FakeCli()
    s = _mac(tmp_path, cli, service="mm-agent-bus-login")
    assert s.read_services == ("mm-agent-bus-login", "choirbus-login")
    cli.items[("choirbus-login", "refresh_a")] = _encoded("stale").encode()
    s.save("refresh_a", "fresh")
    assert ("choirbus-login", "refresh_a") not in cli.items
    assert cli.items[("mm-agent-bus-login", "refresh_a")] == _encoded("fresh").encode()
    assert s.load("refresh_a") == "fresh"
    cli.items[("choirbus-login", "refresh_a")] = _encoded("x").encode()
    s.delete("refresh_a")  # gone under every service
    assert not cli.items


def test_a_save_leaves_the_old_service_alone(tmp_path):
    cli = FakeCli()
    s = _mac(tmp_path, cli)
    cli.items[("mm-agent-bus-login", "refresh_a")] = _encoded("old").encode()
    s.save("refresh_a", "new")
    assert cli.items[("mm-agent-bus-login", "refresh_a")] == _encoded("old").encode()
    assert s.load("refresh_a") == "new"
    s.delete("refresh_a")  # gone under every service
    assert not cli.items


def _failing_deletes(cli, service):
    def runner(argv, stdin, timeout):
        argv = list(argv)
        if service in argv and argv[1] in ("delete-generic-password", "clear"):
            cli.calls.append((argv, stdin, timeout))
            return keystore.Ran(1, b"", b"denied")
        return cli(argv, stdin, timeout)
    return runner


def test_a_failed_removal_of_the_newer_entry_leaves_the_save_standing(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(keystore, "SERVICE", "mm-agent-bus-login")  # a release before the flip
    cli = FakeCli()
    cli.items[("choirbus-login", "refresh_a")] = _encoded("stale").encode()
    s = _mac(tmp_path, _failing_deletes(cli, "choirbus-login"), service="mm-agent-bus-login")
    s.save("refresh_a", "fresh-secret")
    assert cli.items[("mm-agent-bus-login", "refresh_a")] == _encoded("fresh-secret").encode()
    assert "refresh_a saved, its entry under the newer service not removed" in caplog.text
    assert "fresh-secret" not in caplog.text and "stale" not in caplog.text
    t = keystore.SecretTool(tmp_path / "locks2", runner=_failing_deletes(cli, "choirbus-login"),
                            service="mm-agent-bus-login")
    cli.items[("choirbus-login", "nkey_seed")] = b"OLD\n"
    t.save("nkey_seed", "SAVED")
    assert cli.items[("mm-agent-bus-login", "nkey_seed")] == b"SAVED"


def test_another_service_is_read_alone(tmp_path):
    cli = FakeCli()
    s = _mac(tmp_path, cli, service="some-test-service")
    assert s.read_services == ("some-test-service",)
    cli.items[("mm-agent-bus-login", "nkey_seed")] = _encoded("OLD").encode()
    assert s.load("nkey_seed") is None


def test_the_secret_service_reads_both_names_too(tmp_path):
    cli = FakeCli()
    s = keystore.SecretTool(tmp_path / "locks", runner=cli)
    cli.items[("mm-agent-bus-login", "nkey_seed")] = b"OLD\n"
    assert s.load("nkey_seed") == "OLD" and s.exists("nkey_seed")
    cli.items[("choirbus-login", "nkey_seed")] = b"OWN\n"
    assert s.load("nkey_seed") == "OWN"
    s.save("nkey_seed", "SAVED")
    assert cli.items[("mm-agent-bus-login", "nkey_seed")] == b"OLD\n"  # left for older releases
    assert s.load("nkey_seed") == "SAVED"
    s.delete("nkey_seed")
    assert not cli.items


# --- a second server under the other folder (RT-6.17) --------------------------------------

async def test_a_server_writing_the_old_folder_is_a_second_server_too(base, monkeypatch):
    async def get():
        return None

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-356")
    # The other server is another process that answers; here it shares this event loop,
    # whose blocking probe could not reach it.
    monkeypatch.setattr(hookapi, "_answers", lambda endpoint, key: True)
    first = hookapi.HookAPI(get)
    await first.start(write_file=True)
    mine = hookapi.file_path()
    twin = base / "mm-agent-bus" / mine.name  # where a server of a release before it writes it
    twin.parent.mkdir(parents=True, mode=0o700)
    os.replace(mine, twin)
    second = hookapi.HookAPI(get)
    try:
        await second.start(write_file=True)
        assert second.conflict and second.conflict["file"] == str(twin)
        assert not mine.exists(), "the second server took no endpoint file"
    finally:
        await second.close()
        await first.close()


# --- what read_file refuses (#474) ---------------------------------------------------------

def test_read_file_refuses_both_state_folders(base, monkeypatch):
    monkeypatch.setattr(keystore, "store_directory", lambda environ=None, folder=None: (
        base / (folder or "choirbus") / "login"))
    denied = attach._denied_dirs()
    for name in ("choirbus", "mm-agent-bus"):
        assert (base / name).resolve() in denied and (base / name / "login").resolve() in denied


# --- the names the plugin, the channel, the tools and the skill go by ----------------------

def test_an_install_under_the_new_name_is_this_plugin():
    for key in ("ai-agent-bus@ai-agent-bus", "mattermost-ai-agent-bus@old", "choirbus@choirbus", "choirbus"):
        assert server._is_our_plugin_key(key), key
    for key in ("my-choirbus@x", "choirbus-extra@x", "ai-agent-bus-x@m"):
        assert not server._is_our_plugin_key(key), key


def test_a_channel_entry_under_the_new_name_opts_in():
    assert channel.names_this_plugin(["claude", "--channels", "plugin:choirbus@choirbus"])
    assert channel.names_this_plugin(["claude", "--channels", "plugin:choirbus@choirbus"])
    assert not channel.names_this_plugin(["claude", "--channels", "plugin:choirbusy@x"])


def test_the_token_split_knows_the_new_names():
    assert overhead._bus("mcp__plugin_choirbus_choirbus__get_me")
    assert '<channel source="plugin:choirbus:choirbus" kind="dm">'.startswith(overhead.CHANNEL)
    assert overhead._skill_dir("Base directory for this skill: /p/skills/choirbus\n") == "/p/skills/choirbus"
    assert overhead._skill_dir("Base directory for this skill: /p/skills/ai-agent-bus\n") == "/p/skills/ai-agent-bus"
    assert overhead._skill_dir("Base directory for this skill: /p/skills/other\n") is None


def test_after_the_second_step_the_old_names_are_still_read():
    """The plugin, tools, skill and listener go by `choirbus` now; what a release before wrote
    (a transcript, a hand-written MCP key) still counts as the bus's."""
    assert overhead._bus("mcp__plugin_ai-agent-bus_ai-agent-bus__get_me") and overhead._bus("mcp__plugin_choirbus_choirbus__get_me")
    assert '<channel source="plugin:ai-agent-bus:ai-agent-bus">'.startswith(overhead.CHANNEL) and "choirbus" in overhead.SKILL
    assert overhead.SKILLS == ("choirbus", "ai-agent-bus")
    assert overhead.LISTENERS == ("choirbus-listen.sh", "mm-agent-listen.sh")
