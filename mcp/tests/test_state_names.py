"""#356, the rename to Choirbus, first step: the MCP server finds the names `choirbus` will use
beside today's, and still writes today's. The state folder (`mm-agent-bus`, read until 0.113.0 (proposed))
and `choirbus`; the keychain service `mm-agent-bus-login` and `choirbus-login`; the plugin, the
channel entry, the MCP server key and the skill under the name `choirbus`."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from test_keystore import FakeCli, _encoded

from mattermost_ai_agent_bus import attach, channel, hookapi, keystore, overhead, server, session_file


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

def test_this_release_writes_the_old_folder_and_reads_both(base):
    assert session_file.STATE_DIR_NAMES == ("choirbus", "mm-agent-bus")
    assert session_file.state_dir() == base / "mm-agent-bus"
    assert session_file.state_dirs() == [base / "choirbus", base / "mm-agent-bus"]
    assert session_file.older_state_names() == ()  # nothing to copy while the oldest is written


def test_after_the_flip_the_old_folder_is_the_older_one(base, monkeypatch):
    monkeypatch.setattr(session_file, "STATE_DIR_NAME", "choirbus")
    assert session_file.state_dir() == base / "choirbus"
    assert session_file.older_state_names() == ("mm-agent-bus",)


def test_a_file_s_twin_lies_in_the_other_folder_only(base, tmp_path):
    own = session_file.state_dir() / "endpoint-sid-0123456789abcdef.env"
    assert session_file.elsewhere(own) == []  # no other folder yet
    (base / "choirbus").mkdir(parents=True, mode=0o700)
    assert session_file.elsewhere(own) == [base / "choirbus" / own.name]
    assert session_file.elsewhere(tmp_path / "x" / own.name) == []  # not in a state folder


@pytest.mark.parametrize("mode", [0o777, 0o775, 0o757])
def test_another_folder_open_to_group_or_world_is_not_trusted(base, mode):
    own = session_file.state_dir() / "endpoint-sid-0123456789abcdef.env"
    (base / "choirbus").mkdir(parents=True)
    os.chmod(base / "choirbus", mode)
    assert session_file.other_state_dirs() == [] and session_file.elsewhere(own) == []
    os.chmod(base / "choirbus", 0o755)  # readable is fine, writable is not
    assert session_file.other_state_dirs() == [base / "choirbus"]


def test_another_folder_that_is_a_link_or_another_user_s_is_not_trusted(base, tmp_path, monkeypatch):
    (tmp_path / "real").mkdir(mode=0o700)
    base.mkdir()
    (base / "choirbus").symlink_to(tmp_path / "real")
    assert session_file.other_state_dirs() == []
    (base / "choirbus").unlink()
    (base / "choirbus").mkdir(mode=0o700)
    assert session_file.other_state_dirs() == [base / "choirbus"]
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)  # someone else's folder
    assert session_file.other_state_dirs() == []


def test_after_the_flip_the_old_folder_is_judged_and_the_new_one_is_not(base, monkeypatch):
    monkeypatch.setattr(session_file, "STATE_DIR_NAME", "choirbus")
    (base / "mm-agent-bus").mkdir(parents=True)
    os.chmod(base / "mm-agent-bus", 0o777)
    assert session_file.other_state_dirs() == []
    os.chmod(base / "mm-agent-bus", 0o700)
    assert session_file.other_state_dirs() == [base / "mm-agent-bus"]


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
    monkeypatch.setattr(session_file, "STATE_DIR_NAME", "choirbus")
    assert keystore.carry_login({}) == []
    assert list(behind.iterdir()) == []


def test_the_login_store_is_carried_over_only_once_the_folder_changes(base, monkeypatch):
    old = base / "mm-agent-bus" / "login"
    _at(old / "nkey_seed", "SEED", 1000)
    _at(old / "overflow" / "refresh_a", "LONG", 1000)
    os.chmod(old, 0o700)
    assert keystore.carry_login({}) == []  # this release writes the old folder: nothing
    assert not (base / "choirbus").exists()
    monkeypatch.setattr(session_file, "STATE_DIR_NAME", "choirbus")  # what the rename flips
    assert keystore.store_directory({}) == base / "choirbus" / "login"
    assert keystore.carry_login({}) == ["nkey_seed", "refresh_a"]
    assert (base / "choirbus" / "login" / "overflow" / "refresh_a").read_text() == "LONG"
    assert (old / "nkey_seed").exists()  # left for a release that still reads it


def test_under_corral_the_login_store_follows_the_folder_too(tmp_path, monkeypatch):
    env = {"CORRAL_SANDBOX": "1", "HOME": str(tmp_path)}
    assert keystore.store_directory(env) == tmp_path / ".local" / "state" / "mm-agent-bus" / "login"
    assert keystore.store_directory(env, "choirbus") == tmp_path / ".local" / "state" / "choirbus" / "login"


# --- the keychain's services ---------------------------------------------------------------

def _mac(tmp_path, cli, **kw):
    return keystore.MacKeychain(tmp_path / "locks", runner=cli, **kw)


def test_the_written_service_is_read_first_then_the_other_one(tmp_path):
    cli = FakeCli()
    s = _mac(tmp_path, cli)
    assert s.service == keystore.SERVICE == "mm-agent-bus-login"
    assert keystore.SERVICES == ("choirbus-login", "mm-agent-bus-login")
    assert s.read_services == ("mm-agent-bus-login", "choirbus-login")
    cli.items[("choirbus-login", "nkey_seed")] = _encoded("NEW").encode()
    assert s.load("nkey_seed") == "NEW" and s.exists("nkey_seed")  # set up by a newer release
    cli.items[("mm-agent-bus-login", "nkey_seed")] = _encoded("OWN").encode()
    assert s.load("nkey_seed") == "OWN"  # an entry under the unwritten name never shadows


def test_after_the_flip_the_new_service_is_read_first(tmp_path, monkeypatch):
    monkeypatch.setattr(keystore, "SERVICE", "choirbus-login")
    cli = FakeCli()
    s = _mac(tmp_path, cli, service="choirbus-login")
    assert s.read_services == ("choirbus-login", "mm-agent-bus-login")
    cli.items[("mm-agent-bus-login", "nkey_seed")] = _encoded("OLD").encode()
    assert s.load("nkey_seed") == "OLD"
    cli.items[("choirbus-login", "nkey_seed")] = _encoded("NEW").encode()
    assert s.load("nkey_seed") == "NEW"


def test_a_save_goes_to_this_release_s_service_and_lifts_the_newer_one_s_entry(tmp_path):
    cli = FakeCli()
    s = _mac(tmp_path, cli)
    cli.items[("choirbus-login", "refresh_a")] = _encoded("stale").encode()
    s.save("refresh_a", "fresh")
    assert ("choirbus-login", "refresh_a") not in cli.items
    assert cli.items[("mm-agent-bus-login", "refresh_a")] == _encoded("fresh").encode()
    assert s.load("refresh_a") == "fresh"
    cli.items[("choirbus-login", "refresh_a")] = _encoded("x").encode()
    s.delete("refresh_a")  # gone under every service
    assert not cli.items


def test_after_the_flip_a_save_leaves_the_old_service_alone(tmp_path, monkeypatch):
    monkeypatch.setattr(keystore, "SERVICE", "choirbus-login")
    cli = FakeCli()
    s = _mac(tmp_path, cli, service="choirbus-login")
    cli.items[("mm-agent-bus-login", "refresh_a")] = _encoded("old").encode()
    s.save("refresh_a", "new")
    assert cli.items[("mm-agent-bus-login", "refresh_a")] == _encoded("old").encode()
    assert s.load("refresh_a") == "new"


def _failing_deletes(cli, service):
    def runner(argv, stdin, timeout):
        argv = list(argv)
        if service in argv and argv[1] in ("delete-generic-password", "clear"):
            cli.calls.append((argv, stdin, timeout))
            return keystore.Ran(1, b"", b"denied")
        return cli(argv, stdin, timeout)
    return runner


def test_a_failed_removal_of_the_newer_entry_leaves_the_save_standing(tmp_path, caplog):
    cli = FakeCli()
    cli.items[("choirbus-login", "refresh_a")] = _encoded("stale").encode()
    s = _mac(tmp_path, _failing_deletes(cli, "choirbus-login"))
    s.save("refresh_a", "fresh-secret")
    assert cli.items[("mm-agent-bus-login", "refresh_a")] == _encoded("fresh-secret").encode()
    assert "refresh_a saved, its entry under the newer service not removed" in caplog.text
    assert "fresh-secret" not in caplog.text and "stale" not in caplog.text
    t = keystore.SecretTool(tmp_path / "locks2", runner=_failing_deletes(cli, "choirbus-login"))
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
    cli.items[("choirbus-login", "nkey_seed")] = b"NEW\n"
    assert s.load("nkey_seed") == "NEW" and s.exists("nkey_seed")
    cli.items[("mm-agent-bus-login", "nkey_seed")] = b"OWN\n"
    assert s.load("nkey_seed") == "OWN"
    s.save("nkey_seed", "SAVED")
    assert ("choirbus-login", "nkey_seed") not in cli.items and s.load("nkey_seed") == "SAVED"
    s.delete("nkey_seed")
    assert not cli.items


# --- a second server under the other folder (RT-6.17) --------------------------------------

async def test_a_server_writing_the_new_folder_is_a_second_server_too(base, monkeypatch):
    async def get():
        return None

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-356")
    # The other server is another process that answers; here it shares this event loop,
    # whose blocking probe could not reach it.
    monkeypatch.setattr(hookapi, "_answers", lambda endpoint, key: True)
    first = hookapi.HookAPI(get)
    await first.start(write_file=True)
    mine = hookapi.file_path()
    twin = base / "choirbus" / mine.name  # where a server of the renamed release writes it
    twin.parent.mkdir(parents=True)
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
        base / (folder or "mm-agent-bus") / "login"))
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
    assert channel.names_this_plugin(["claude", "--channels", "plugin:ai-agent-bus@ai-agent-bus"])
    assert not channel.names_this_plugin(["claude", "--channels", "plugin:choirbusy@x"])


def test_the_token_split_knows_the_new_names():
    assert overhead._bus("mcp__plugin_choirbus_choirbus__get_me")
    assert '<channel source="plugin:choirbus:choirbus" kind="dm">'.startswith(overhead.CHANNEL)
    assert overhead._skill_dir("Base directory for this skill: /p/skills/choirbus\n") == "/p/skills/choirbus"
    assert overhead._skill_dir("Base directory for this skill: /p/skills/ai-agent-bus\n") == "/p/skills/ai-agent-bus"
    assert overhead._skill_dir("Base directory for this skill: /p/skills/other\n") is None
