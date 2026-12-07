"""#356, the rename to Choirbus, its last step (0.113.0): the state folder `choirbus` and the
keychain service `choirbus-login` alone are read; `mm-agent-bus` and `mm-agent-bus-login`, read
until 0.112.0, are not, and their login copies are removed once (keystore.remove_old_login). The
plugin, the channel entry, the MCP server key and the skill go by `choirbus`; only the count of
old transcripts (overhead) still knows the old names. The folder written is judged for this user
only (RT-6.17, RT-6.34)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from choirbus import attach, channel, hookapi, keystore, overhead, server, session_file

# The real removal: conftest replaces keystore.remove_old_login in every test (no real keychain).
REMOVE_OLD_LOGIN = keystore.remove_old_login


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

def test_this_release_writes_and_reads_the_new_folder_alone(base):
    assert session_file.STATE_DIR_NAMES == ("choirbus",)
    assert session_file.state_dir() == base / "choirbus"
    assert session_file.state_dirs() == [base / "choirbus"]
    assert session_file.OLD_STATE_DIR_NAME == "mm-agent-bus"
    assert not hasattr(session_file, "elsewhere") and not hasattr(session_file, "copy_dir_once")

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

def test_under_corral_the_login_store_follows_the_folder_too(tmp_path, monkeypatch):
    env = {"CORRAL_SANDBOX": "1", "HOME": str(tmp_path)}
    assert keystore.store_directory(env) == tmp_path / ".local" / "state" / "choirbus" / "login"
    assert keystore.store_directory(env, "mm-agent-bus") == tmp_path / ".local" / "state" / "mm-agent-bus" / "login"


# --- the old login's copies, removed once (#356) -------------------------------------------

class _Cli:
    """`security` and `secret-tool` for the old service's items: counts deletes per service."""

    def __init__(self, mac_items: int = 0, fail: bool = False) -> None:
        self.mac_items, self.fail = mac_items, fail
        self.calls: list[list[str]] = []

    def __call__(self, argv, stdin, timeout):
        self.calls.append(list(argv))
        if self.fail:
            return keystore.Ran(1, b"", b"boom")
        if argv[1:3] == ["delete-generic-password", "-s"]:
            if self.mac_items:
                self.mac_items -= 1
                return keystore.Ran(0)
            return keystore.Ran(44, b"", b"not found")
        if argv[1] == "clear":
            return keystore.Ran(0)
        raise AssertionError(argv)


def _old_login(base: Path) -> Path:
    old = base / "mm-agent-bus" / "login"
    for f in ("refresh_a", "nkey_seed", "overflow/long_a"):
        _at(old / f, "SECRET", 1000)
    os.chmod(old.parent, 0o700)
    return old


def _remove(cli, platform="darwin"):
    """The removal with its paths from the environment given (the test's XDG_STATE_HOME)."""
    return REMOVE_OLD_LOGIN({"XDG_STATE_HOME": os.environ["XDG_STATE_HOME"]}, platform=platform, runner=cli,
                                     find_tool=lambda n: "/usr/bin/security" if n == "security" else "/usr/bin/secret-tool")


def test_the_old_login_folder_and_keychain_items_are_removed_once(base, caplog):
    old = _old_login(base)
    (base / "mm-agent-bus" / "session.env").write_text("x")  # the rest of the old folder stays
    cli = _Cli(mac_items=3)
    assert _remove(cli) is True
    assert not old.exists() and (base / "mm-agent-bus" / "session.env").exists()
    deletes = [c for c in cli.calls if c[1] == "delete-generic-password"]
    assert len(deletes) == 4 and all(c[2:] == ["-s", "mm-agent-bus-login"] for c in deletes)  # exact service
    assert "SECRET" not in caplog.text and str(old) in caplog.text  # by path, never by content
    # a second start does nothing: the marker in this release's login directory
    _old_login(base)
    cli2 = _Cli(mac_items=1)
    assert _remove(cli2) is True and cli2.calls == [] and (base / "mm-agent-bus" / "login").exists()


def test_a_linked_old_login_is_left_alone_and_logged(base, tmp_path, caplog):
    target = tmp_path / "elsewhere"
    _at(target / "refresh_a", "SECRET", 1000)
    (base / "mm-agent-bus").mkdir(parents=True, mode=0o700)
    (base / "mm-agent-bus" / "login").symlink_to(target)
    assert _remove(_Cli()) is True  # not ours: left, logged once, marked done
    assert (target / "refresh_a").exists() and (base / "mm-agent-bus" / "login").is_symlink()
    assert "left, not removed" in caplog.text
    caplog.clear()
    assert _remove(_Cli()) is True and "left" not in caplog.text  # no warning at every start


def test_a_linked_old_state_folder_is_never_followed(base, tmp_path):
    target = tmp_path / "theirs"
    _at(target / "login" / "refresh_a", "SECRET", 1000)
    base.mkdir(parents=True, exist_ok=True)
    (base / "mm-agent-bus").symlink_to(target)
    assert _remove(_Cli()) is True and (target / "login" / "refresh_a").exists()


def test_a_link_inside_the_old_login_is_removed_never_its_target(base, tmp_path):
    old = _old_login(base)
    keep = _at(tmp_path / "keep" / "file", "KEEP", 1000)
    (old / "linked").symlink_to(keep.parent)
    assert _remove(_Cli()) is True
    assert not old.exists() and keep.read_text() == "KEEP"


def test_a_failed_removal_stops_nothing_and_is_tried_again(base, caplog):
    _old_login(base)
    assert _remove(_Cli(fail=True)) is False  # the keychain failed: no marker
    assert "were not all removed" in caplog.text
    assert _remove(_Cli()) is True


def test_linux_clears_the_old_service_at_once(base):
    cli = _Cli()
    assert _remove(cli, platform="linux") is True
    assert cli.calls == [["/usr/bin/secret-tool", "clear", "service", "mm-agent-bus-login"]]


def test_under_corral_only_the_sandbox_s_old_folder_and_no_keychain(tmp_path):
    env = {"CORRAL_SANDBOX": "1", "HOME": str(tmp_path)}
    old = tmp_path / ".local" / "state" / "mm-agent-bus" / "login"
    _at(old / "refresh_a", "SECRET", 1000)
    os.chmod(old.parent, 0o700)
    cli = _Cli()
    assert REMOVE_OLD_LOGIN(env, platform="darwin", runner=cli, find_tool=lambda n: "/usr/bin/security")
    assert not old.exists() and cli.calls == []


def test_the_store_s_choice_runs_the_removal_and_never_fails_for_it(base, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(keystore, "remove_old_login", boom)
    store, _why = keystore._choose({}, platform="other")
    assert isinstance(store, keystore.HostFile)


# --- the keychain's service ----------------------------------------------------------------

def test_the_old_service_is_read_no_more():
    assert keystore.SERVICES == ("choirbus-login",) and keystore.OLD_SERVICE == "mm-agent-bus-login"
    s = keystore.MacKeychain(Path("/nonexistent-locks"), runner=lambda *a: keystore.Ran(44))
    assert s.read_services == ("choirbus-login",)


# --- the second server --------------------------------------------------------------------

async def test_a_server_writing_the_old_folder_is_no_second_server_any_more(base, monkeypatch):
    async def get():
        return None

    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-356")
    monkeypatch.setattr(hookapi, "_answers", lambda endpoint, key: True)
    first = hookapi.HookAPI(get)
    await first.start(write_file=True)
    mine = hookapi.file_path()
    twin = base / "mm-agent-bus" / mine.name  # where a server before 0.111.0 wrote it
    twin.parent.mkdir(parents=True, mode=0o700)
    os.replace(mine, twin)
    second = hookapi.HookAPI(get)
    try:
        await second.start(write_file=True)
        assert not second.conflict and mine.exists()
    finally:
        await second.close()
        await first.close()


# --- what read_file refuses (#474) ---------------------------------------------------------

def test_read_file_refuses_both_state_folders(base, monkeypatch):
    """The old folder stays denied: a server before 0.111.0, or a login copy whose removal failed."""
    monkeypatch.setattr(keystore, "store_directory", lambda environ=None, folder=None: (
        base / (folder or "choirbus") / "login"))
    denied = attach._denied_dirs()
    for name in ("choirbus", "mm-agent-bus"):
        assert (base / name).resolve() in denied and (base / name / "login").resolve() in denied


# --- the names the plugin, the channel, the tools and the skill go by ----------------------

def test_an_install_under_the_new_name_alone_is_this_plugin():
    for key in ("choirbus@choirbus", "choirbus"):
        assert server._is_our_plugin_key(key), key
    for key in ("ai-agent-bus@ai-agent-bus", "mattermost-ai-agent-bus@old", "my-choirbus@x",
                "choirbus-extra@x", "ai-agent-bus-x@m"):
        assert not server._is_our_plugin_key(key), key


def test_a_channel_entry_under_the_new_name_alone_opts_in():
    assert channel.names_this_plugin(["claude", "--channels", "plugin:choirbus@choirbus"])
    assert not channel.names_this_plugin(["claude", "--channels", "plugin:ai-agent-bus@ai-agent-bus"])
    assert not channel.names_this_plugin(["claude", "--channels", "plugin:choirbusy@x"])


def test_the_token_split_knows_the_new_names():
    assert overhead._bus("mcp__plugin_choirbus_choirbus__get_me")
    assert '<channel source="plugin:choirbus:choirbus" kind="dm">'.startswith(overhead.CHANNEL)
    assert overhead._skill_dir("Base directory for this skill: /p/skills/choirbus\n") == "/p/skills/choirbus"
    assert overhead._skill_dir("Base directory for this skill: /p/skills/other\n") is None


def test_the_count_of_old_transcripts_still_knows_the_old_names():
    """overhead counts transcripts, also old ones: there the old names still mean the bus's
    (the 👑's decision for #356); nothing else reads them."""
    assert overhead._bus("mcp__plugin_ai-agent-bus_ai-agent-bus__get_me")
    assert '<channel source="plugin:ai-agent-bus:ai-agent-bus">'.startswith(overhead.CHANNEL)
    assert overhead.SKILLS == ("choirbus", "ai-agent-bus")
    assert overhead.LISTENERS == ("choirbus-listen.sh", "mm-agent-listen.sh")
    assert overhead._skill_dir("Base directory for this skill: /p/skills/ai-agent-bus\n") == "/p/skills/ai-agent-bus"


def test_the_removal_takes_every_path_from_the_environment_it_is_given(tmp_path, monkeypatch):
    """The crown's trap (#356): the process's own state base (here a stand-in for a person's real
    one) stays untouched when the removal is given another environment; one that names neither
    XDG_STATE_HOME nor HOME removes nothing."""
    real, given = tmp_path / "real-state", tmp_path / "given-state"
    for b in (real, given):
        _at(b / "mm-agent-bus" / "login" / "refresh_a", "SECRET", 1000)
        os.chmod(b / "mm-agent-bus", 0o700)
    monkeypatch.setenv("XDG_STATE_HOME", str(real))
    find = lambda n: "/usr/bin/security"  # noqa: E731
    assert REMOVE_OLD_LOGIN({"XDG_STATE_HOME": str(given)}, platform="darwin", runner=_Cli(), find_tool=find)
    assert not (given / "mm-agent-bus" / "login").exists()
    assert (real / "mm-agent-bus" / "login" / "refresh_a").read_text() == "SECRET"
    assert (given / "choirbus" / "login").is_dir() and not (real / "choirbus").exists()
    cli = _Cli()
    assert REMOVE_OLD_LOGIN({"PATH": "/usr/bin"}, platform="darwin", runner=cli, find_tool=find) is False
    assert cli.calls == [] and (real / "mm-agent-bus" / "login" / "refresh_a").exists()
