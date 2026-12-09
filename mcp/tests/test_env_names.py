"""The CB_ rename (issue #169, docs/env-names.md): the reading rule since the
fallbacks went in 0.106.0 (an old name set alone refuses, never ignored), the
lists of names, and the values the bus writes for itself, still read under
either name."""

import logging
import os

import pytest

from choirbus import config, entry, hookapi, owners, sandbox, session_file, stats

SECRET = "s3cret-value-never-shown"


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == config.__name__ and r.levelno == logging.WARNING]


# --- the reading rule ----------------------------------------------------------------


def test_the_new_name_alone_is_read_without_a_warning(monkeypatch, caplog):
    monkeypatch.setenv("CB_LEASE_SEC", "600")
    assert config.env("CB_LEASE_SEC") == "600"
    assert _warnings(caplog) == []


def test_the_old_name_alone_is_refused_never_read(monkeypatch, caplog):
    """After the fallbacks go: refuse, never ignore. Either name asks for the one setting."""
    monkeypatch.setenv("MM_LEASE_SEC", "600")
    for name in ("CB_LEASE_SEC", "MM_LEASE_SEC"):
        with pytest.raises(config.EnvRefused) as exc:
            config.env(name)
        assert str(exc.value) == "MM_LEASE_SEC is no longer read since 0.106.0; set CB_LEASE_SEC instead"
    with pytest.raises(config.EnvRefused):
        config.check()
    assert _warnings(caplog) == []


def test_both_names_agreeing_read_the_value_with_one_warning_that_the_old_can_go(monkeypatch, caplog):
    monkeypatch.setenv("CB_LEASE_SEC", "600")
    monkeypatch.setenv("MM_LEASE_SEC", "600")
    assert config.env("CB_LEASE_SEC") == "600"
    config.check()
    assert _warnings(caplog) == [
        "MM_LEASE_SEC is no longer read since 0.106.0 and holds the same value as CB_LEASE_SEC: remove MM_LEASE_SEC"]


def test_both_names_differing_refuse_and_name_both_never_a_value(monkeypatch):
    monkeypatch.setenv("CB_MM_BOT_TOKEN", SECRET)
    monkeypatch.setenv("MM_BOT_TOKEN", SECRET + "-other")
    with pytest.raises(config.EnvConflict) as exc:
        config.env("CB_MM_BOT_TOKEN")
    assert "CB_MM_BOT_TOKEN" in str(exc.value) and "MM_BOT_TOKEN" in str(exc.value)
    assert SECRET not in str(exc.value)
    with pytest.raises(config.EnvConflict) as exc:
        config.check()
    assert SECRET not in str(exc.value)


def test_empty_counts_as_set_both_ways(monkeypatch):
    """An empty new name never falls back to a set old one: they differ. An empty
    old name next to a set new one differs too. Both empty agree."""
    monkeypatch.setenv("CB_OWNER", "")
    monkeypatch.setenv("MM_OWNER", "alice")
    with pytest.raises(config.EnvConflict):
        config.lookup("CB_OWNER")
    monkeypatch.setenv("CB_OWNER", "alice")
    monkeypatch.setenv("MM_OWNER", "")
    with pytest.raises(config.EnvConflict):
        config.lookup("CB_OWNER")
    monkeypatch.setenv("CB_OWNER", "")
    assert config.lookup("CB_OWNER") == "" and config.env("CB_OWNER", "dflt") == "dflt"
    monkeypatch.delenv("MM_OWNER")
    assert config.lookup("CB_OWNER") == ""
    # An empty old name alone is set, so it refuses too.
    monkeypatch.delenv("CB_OWNER")
    monkeypatch.setenv("MM_OWNER", "")
    with pytest.raises(config.EnvRefused, match="MM_OWNER is no longer read"):
        config.lookup("CB_OWNER")


def test_an_unexpanded_placeholder_counts_as_unset(monkeypatch, caplog):
    monkeypatch.setenv("CB_MM_PROJECT_CHANNEL", "${CB_MM_PROJECT_CHANNEL}")
    assert config.lookup("CB_MM_PROJECT_CHANNEL") is None and config.env("CB_MM_PROJECT_CHANNEL") == ""
    config.check()
    monkeypatch.setenv("MM_PROJECT_CHANNEL", "proj")
    with pytest.raises(config.EnvRefused):  # the placeholder is no value: the old name stands alone
        config.env("CB_MM_PROJECT_CHANNEL")


@pytest.mark.parametrize(("new", "old", "alias"), [
    ("CB_MM_CHAT_URL", "MM_CHAT_URL", "MATTERMOST_URL"),
    ("CB_MM_BOT_TOKEN", "MM_BOT_TOKEN", "MATTERMOST_TOKEN"),
])
def test_three_names_of_one_setting(monkeypatch, caplog, new, old, alias):
    monkeypatch.setenv(alias, SECRET)
    with pytest.raises(config.EnvRefused) as exc:
        config.env(new)
    assert str(exc.value) == f"{alias} is no longer read since 0.106.0; set {new} instead"
    monkeypatch.setenv(old, SECRET)
    with pytest.raises(config.EnvRefused) as exc:
        config.env(new)
    assert str(exc.value).startswith(f"{old} is no longer read since 0.106.0; set {new} instead")
    assert SECRET not in str(exc.value)
    monkeypatch.setenv(new, SECRET)
    assert config.env(new) == SECRET
    assert [w.split()[0] for w in _warnings(caplog)] == [old, alias]
    monkeypatch.setenv(alias, "other")
    with pytest.raises(config.EnvConflict) as exc:
        config.env(new)
    assert all(n in str(exc.value) for n in (new, old, alias)) and SECRET not in str(exc.value)
    monkeypatch.delenv(new)
    monkeypatch.delenv(old)
    with pytest.raises(config.EnvRefused):
        config.env(new)


def test_the_start_is_refused_on_a_disagreement(monkeypatch, capsys):
    monkeypatch.setenv("CB_TRUSTED_HUMANS", "alice")
    monkeypatch.setenv("MM_TRUSTED_HUMANS", "mallory")
    with pytest.raises(SystemExit) as exc:
        entry.main([])
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "CB_TRUSTED_HUMANS, MM_TRUSTED_HUMANS are set to different values" in err
    assert "alice" not in err and "mallory" not in err


# The settings a protection hangs on (docs/env-names.md, "After the fallbacks go"):
# an old name of one of them ignored would switch the protection off.
PROTECTIVE = [("MM_RELEASE_SIGNERS", "CB_RELEASE_SIGNERS"), ("MM_TRUSTED_HUMANS", "CB_TRUSTED_HUMANS"),
              ("MM_TRUSTED_HUMAN_USER_IDS", "CB_MM_TRUSTED_HUMAN_USER_IDS"), ("MM_OWNER", "CB_OWNER"),
              ("MM_OWNER_USER_ID", "CB_MM_OWNER_USER_ID"), ("MM_RESPONSIBLE_HUMAN", "CB_RESPONSIBLE_HUMAN"),
              ("MM_NATS_CA_FILE", "CB_NATS_CA_FILE")]
# New names nothing on a host reads (config.UNREAD): their old names' refusal says to remove
# them, since setting the new name would do nothing.
UNREAD = {"CB_RELEASE_SIGNERS", "CB_RELEASE_URL"}


def _refused(old: str, new: str) -> str:
    if new in UNREAD:
        return f"{old} is no longer read since 0.106.0, and nothing on a host replaces it: remove it"
    return f"{old} is no longer read since 0.106.0; set {new} instead"


@pytest.mark.parametrize(("old", "new"), PROTECTIVE)
def test_a_protective_setting_under_its_old_name_alone_refuses_the_start(monkeypatch, capsys, old, new):
    monkeypatch.setenv(old, SECRET)
    with pytest.raises(SystemExit) as exc:
        entry.main([])
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert _refused(old, new) in err and SECRET not in err


@pytest.mark.parametrize(("old", "new"), PROTECTIVE)
def test_a_protective_setting_empty_under_its_old_name_refuses_too(monkeypatch, old, new):
    """Empty counts as set: an empty MM_RELEASE_SIGNERS refused the update in the shell
    check, so dropping it would have installed without a signature check; refuse instead."""
    monkeypatch.setenv(old, "")
    with pytest.raises(config.EnvRefused) as exc:
        config.check()
    assert str(exc.value) == _refused(old, new)


@pytest.mark.parametrize("old", ["MM_RELEASE_SIGNERS", "MM_RELEASE_URL"])
def test_an_old_name_nothing_replaces_says_remove_it_and_still_refuses(monkeypatch, capsys, old):
    """The release settings' new names are read by nothing since 0.106.0: the refusal says to
    remove the old name instead of pointing to a new one that would do nothing, and it still
    stops the start. Every other name keeps the plain text."""
    assert config.UNREAD == UNREAD
    monkeypatch.setenv(old, SECRET)
    with pytest.raises(SystemExit) as exc:
        entry.main([])
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert f"{old} is no longer read since 0.106.0, and nothing on a host replaces it: remove it" in err
    assert "set CB_RELEASE" not in err and SECRET not in err
    assert config.refusal("MM_OWNER", "CB_OWNER") == "MM_OWNER is no longer read since 0.106.0; set CB_OWNER instead"


@pytest.mark.parametrize(("old", "new"), PROTECTIVE)
def test_a_protective_setting_under_both_names_reads_the_new_one(monkeypatch, caplog, old, new):
    monkeypatch.setenv(new, "v")
    monkeypatch.setenv(old, "v")
    config.check()
    assert config.lookup(new) == "v" and len(_warnings(caplog)) == 1


def test_several_old_names_are_named_in_one_refusal(monkeypatch):
    monkeypatch.setenv("MM_OWNER", "alice")
    monkeypatch.setenv("MM_NATS_CA_FILE", "/ca.pem")
    with pytest.raises(config.EnvRefused) as exc:
        config.check()
    assert "MM_OWNER is no longer read since 0.106.0; set CB_OWNER instead" in str(exc.value)
    assert "MM_NATS_CA_FILE is no longer read since 0.106.0; set CB_NATS_CA_FILE instead" in str(exc.value)
    assert "alice" not in str(exc.value)


def test_a_value_the_bus_writes_for_itself_is_still_read_under_its_old_name(monkeypatch, caplog):
    """INTERNAL: an older writer of the bus may hand it over under the old name only;
    no person set it, so it is read, quietly. Names that differ still refuse."""
    monkeypatch.setenv("MM_BUS_KEY", SECRET)
    monkeypatch.setenv("MM_BUS_DEADLINE", "1700000000")
    assert config.env("CB_BUS_KEY") == SECRET and config.env("CB_BUS_DEADLINE") == "1700000000"
    config.check()
    assert _warnings(caplog) == []
    monkeypatch.setenv("CB_BUS_KEY", SECRET + "-other")
    with pytest.raises(config.EnvConflict) as exc:
        config.check()
    assert not isinstance(exc.value, config.EnvRefused) and SECRET not in str(exc.value)


def test_a_mapping_the_bus_wrote_is_read_quietly(caplog):
    """quiet: a session file's keys are the bus's record, never an operator's setting."""
    assert config.lookup("CB_MM_BOT_USERNAME", {"MM_BOT_USERNAME": "agent-x"}, quiet=True) == "agent-x"
    assert session_file.agent_prefix({"MM_BOT_USERNAME": "team-x", "MM_REG_BOT_NAME": "x"}) == "team-"
    assert _warnings(caplog) == []


@pytest.mark.parametrize("marker", ["CB_BUS_MCP_ENDPOINT", "MM_BUS_MCP_ENDPOINT"])
def test_a_keyless_sandbox_refuses_old_names_and_says_the_hook_wrote_them(monkeypatch, caplog, marker):
    """An old corral host hook wrote the settings there: one of 0.103.0 to 0.105.0
    under both names, equal (no warning); one before 0.103.0 under the old names
    only, which refuses like anywhere, and the reason says who wrote them (the guard
    names the hooks, RT-6.18 step 15). Names that differ still refuse."""
    monkeypatch.setenv(marker, "tcp://127.0.0.1:1")
    monkeypatch.setenv("CB_LEASE_SEC", "600")
    monkeypatch.setenv("MM_LEASE_SEC", "600")
    assert config.env("CB_LEASE_SEC") == "600"
    assert _warnings(caplog) == []
    monkeypatch.delenv("CB_LEASE_SEC")
    with pytest.raises(config.EnvRefused) as exc:  # no hook writes it: no hint
        config.env("CB_LEASE_SEC")
    assert str(exc.value) == "MM_LEASE_SEC is no longer read since 0.106.0; set CB_LEASE_SEC instead"
    monkeypatch.setenv("MM_TEAM", "team")  # one the old host hook writes
    with pytest.raises(config.EnvRefused) as exc:
        config.env("CB_MM_TEAM")
    assert str(exc.value) == ("MM_TEAM is no longer read since 0.106.0; set CB_MM_TEAM instead"
                              " (an old corral host hook wrote it here, from a release before 0.103.0:"
                              " remove the mm-bus entries under preStart and postEnd in"
                              " ~/.config/corral/config.yml)")
    monkeypatch.setenv("CB_OWNER", "alice")
    monkeypatch.setenv("MM_OWNER", "mallory")
    with pytest.raises(config.EnvConflict):
        config.lookup("CB_OWNER")


def test_no_module_reads_a_renamed_setting_past_config():
    """Every name of a renamed setting, new or old, is read through config (lookup,
    env, value): a direct os.environ or os.getenv read would skip the refusal of an
    old name, the conflict check or the "can go" warning."""
    import re
    from pathlib import Path

    names = {n for new in config.RENAMED for n in config.spellings(new)}
    q = r"""["']([A-Z][A-Z0-9_]*)["']"""
    reads = re.compile(rf"(?:os\.environ|os\.getenv|\benviron)\s*(?:\.get\(|\[|\()\s*{q}"
                       rf"|{q}\s+(?:not\s+)?in\s+(?:os\.)?environ\b")
    src = Path(config.__file__).parent
    found = []
    for path in sorted(src.rglob("*.py")):
        if path.name == "config.py":
            continue
        for no, line in enumerate(path.read_text().splitlines(), 1):
            found += [f"{path.name}:{no} {n}" for m in reads.finditer(line) for n in m.groups() if n in names]
    assert found == []


def test_the_registrar_names_are_not_renamed():
    for name in ("MM_REG_SECRET", "MM_REG_SECRET_GOPASS", "MM_REGISTER_URL", "MM_REG_BOT_NAME",
                 "MM_AGENT_PREFIX", "MM_BOT_ATTESTATION"):
        assert config.spellings(name) == (name,)
        assert name not in config.NEW_NAME


# --- #671: MM_REGISTRAR_KEYS became CB_RECORD_SIGNERS, its old name refused since 0.114.0 --

KEYS_A, KEYS_B = "kid1.AAAA", "kid2.BBBB"


def test_record_signers_is_the_new_name_of_the_registrar_keys():
    assert config.spellings("CB_RECORD_SIGNERS") == ("CB_RECORD_SIGNERS", "MM_REGISTRAR_KEYS")
    assert config.NEW_NAME["MM_REGISTRAR_KEYS"] == "CB_RECORD_SIGNERS"
    assert config.GRACE == frozenset() and config.REMOVED_SINCE == {"CB_RECORD_SIGNERS": "0.114.0"}


def test_the_new_name_alone_is_read_without_a_word(monkeypatch, caplog):
    monkeypatch.setenv("CB_RECORD_SIGNERS", KEYS_A)
    monkeypatch.setattr(config, "_warned", set())
    assert config.env("CB_RECORD_SIGNERS") == KEYS_A
    assert not caplog.records


@pytest.mark.parametrize("given", [KEYS_A, ""])
def test_the_old_name_alone_is_refused_since_0_114_0(monkeypatch, given):
    """#671: the grace release is over; the old name set alone (also empty) refuses the start,
    naming both names and no value; an unexpanded placeholder counts as unset."""
    monkeypatch.setenv("MM_REGISTRAR_KEYS", given)
    monkeypatch.setattr(config, "_warned", set())
    for call in (config.check, lambda: config.env("CB_RECORD_SIGNERS")):
        with pytest.raises(config.EnvRefused) as exc:
            call()
        assert str(exc.value) == "MM_REGISTRAR_KEYS is no longer read since 0.114.0; set CB_RECORD_SIGNERS instead"
    monkeypatch.setenv("MM_REGISTRAR_KEYS", "${MM_REGISTRAR_KEYS}")
    config.check()
    assert config.env("CB_RECORD_SIGNERS") == ""


def test_both_names_equal_say_the_old_one_can_go(monkeypatch, caplog):
    monkeypatch.setenv("CB_RECORD_SIGNERS", KEYS_A)
    monkeypatch.setenv("MM_REGISTRAR_KEYS", KEYS_A)
    monkeypatch.setattr(config, "_warned", set())
    assert config.env("CB_RECORD_SIGNERS") == KEYS_A
    assert config.env("CB_RECORD_SIGNERS") == KEYS_A
    assert [r.getMessage() for r in caplog.records] == [
        "MM_REGISTRAR_KEYS is no longer read since 0.114.0 and holds the same value as CB_RECORD_SIGNERS:"
        " remove MM_REGISTRAR_KEYS"]


def test_both_names_different_refuse_the_start_naming_no_value(monkeypatch, capsys):
    """#671: two different key lists would leave it open whose signatures count: refused,
    as every renamed setting's names that differ."""
    monkeypatch.setenv("CB_RECORD_SIGNERS", KEYS_A)
    monkeypatch.setenv("MM_REGISTRAR_KEYS", KEYS_B)
    with pytest.raises(config.EnvConflict) as exc:
        config.check()
    assert str(exc.value) == ("CB_RECORD_SIGNERS, MM_REGISTRAR_KEYS are set to different values;"
                              " set only CB_RECORD_SIGNERS")
    with pytest.raises(SystemExit) as stop:
        entry.main([])
    assert stop.value.code == 1
    err = capsys.readouterr().err
    assert "set only CB_RECORD_SIGNERS" in err and KEYS_A not in err and KEYS_B not in err


# --- the two settings whose emptiness means something ----------------------------------


def test_an_empty_stats_channel_switches_the_statistics_off(monkeypatch):
    assert stats.channel() == stats.DEFAULT_CHANNEL
    monkeypatch.setenv("CB_MM_STATS_CHANNEL", "")
    assert stats.channel() == ""


def test_an_empty_old_stats_channel_is_refused_not_turned_on(monkeypatch):
    """MM_STATS_CHANNEL="" switched the statistics off: ignored, they would post again."""
    monkeypatch.setenv("MM_STATS_CHANNEL", "")
    with pytest.raises(config.EnvRefused, match="MM_STATS_CHANNEL is no longer read since 0.106.0"):
        stats.channel()


def test_an_empty_new_stats_channel_beside_an_old_one_is_refused(monkeypatch):
    monkeypatch.setenv("CB_MM_STATS_CHANNEL", "")
    monkeypatch.setenv("MM_STATS_CHANNEL", "agents-stats")
    with pytest.raises(config.EnvConflict):
        stats.channel()


# --- lists of names --------------------------------------------------------------------


def test_the_lists_carry_the_spellings_they_need():
    """Lists read through the reading rule name the new name only (docs/env-names.md,
    "Lists of names")."""
    # Lists read through config.env name the new name only; env reads the old one too.
    assert set(owners.TRUSTED_VARS) == {"CB_MM_TRUSTED_HUMAN_USER_IDS", "CB_TRUSTED_HUMANS",
                                        "CB_MM_OWNER_USER_ID", "CB_OWNER"}
    assert set(sandbox.SANDBOX_MARKERS) == {"CORRAL_SANDBOX", "CB_BUS_MCP_ENDPOINT", "CB_BUS_ENDPOINT"}
    assert "CB_WORKSPACE" in session_file.WORKSPACE_VARS and "MM_WORKSPACE" not in session_file.WORKSPACE_VARS
    assert set(sandbox.OLD_HOST_ENV) == {"CB_BUS_MCP_ENDPOINT", "CB_BUS_UNAVAILABLE"}


@pytest.mark.parametrize(("marker", "seen"), [
    ("CB_BUS_MCP_ENDPOINT", "CB_BUS_MCP_ENDPOINT"), ("CB_BUS_ENDPOINT", "CB_BUS_ENDPOINT"),
    ("MM_BUS_MCP_ENDPOINT", "CB_BUS_MCP_ENDPOINT"), ("MM_BUS_ENDPOINT", "CB_BUS_ENDPOINT")])
def test_a_sandbox_marker_is_seen_under_either_name(monkeypatch, marker, seen):
    monkeypatch.setenv(marker, "tcp://127.0.0.1:1")
    assert sandbox.corral_sandbox() == seen


# --- values the bus writes for itself ---------------------------------------------------


def test_the_session_file_holds_both_names_and_reads_either(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sid-1")
    info = session_file.SessionInfo(url="https://mm.example", name="proj", username="agent-proj",
                                    user_id="u" * 26, bot_token=SECRET)
    path = session_file.write(info, "agents", "lobby", "home")
    data = session_file.parse(path)
    for new, value in (("CB_MM_CHAT_URL", info.url), ("CB_MM_BOT_TOKEN", SECRET),
                       ("CB_MM_BOT_USERNAME", "agent-proj"), ("CB_MM_BOT_USER_ID", "u" * 26),
                       ("CB_MM_TEAM", "agents"), ("CB_MM_CHANNEL", "lobby"),
                       ("CB_MM_PROJECT_CHANNEL", "home"), ("CB_SESSION_PID", str(os.getppid()))):
        for name in config.spellings(new):
            assert data[name] == value, name
    assert "MATTERMOST_URL" in data and "MATTERMOST_TOKEN" in data
    assert data["MM_REG_BOT_NAME"] == "proj"
    assert session_file.read()["CB_MM_BOT_TOKEN"] == SECRET
    # A file of the version before: old keys only.
    path.write_text(f"MM_CHAT_URL={info.url}\nMM_REG_BOT_NAME=proj\nMM_BOT_TOKEN={SECRET}\n")
    data = session_file.read()
    assert data and config.value(data, "CB_MM_BOT_TOKEN") == SECRET
    assert config.value(data, "CB_MM_CHAT_URL") == info.url


def test_an_end_mark_is_written_under_both_names_and_read_under_either(monkeypatch, tmp_path):
    p = tmp_path / "f"
    p.write_text("MM_SERVER_ENDED=1700000000\n")
    assert session_file.ended_at(session_file.parse(p)) == 1700000000.0
    p.write_text("CB_SERVER_ENDED=1700000001\n")
    assert session_file.ended_at(session_file.parse(p)) == 1700000001.0
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sid-2")
    info = session_file.SessionInfo(url="u", name="n", username="agent-n", user_id="i", bot_token=SECRET)
    path = session_file.write(info, "agents", "agents")
    assert session_file.mark_ended(SECRET)
    data = session_file.parse(path)
    assert data["CB_SERVER_ENDED"] == data["MM_SERVER_ENDED"]


def test_the_endpoint_file_is_read_under_either_name():
    data = {"MM_BUS_ENDPOINT": "http://127.0.0.1:1", "MM_BUS_KEY": "k", "MM_BUS_PID": "1"}
    assert config.value(data, "CB_BUS_KEY") == "k" and config.value(data, "CB_BUS_PID") == "1"
    # Keys that differ never refuse in a file the bus wrote: the later one wins.
    data |= {"CB_BUS_KEY": "k2"}
    assert config.value(data, "CB_BUS_KEY") == config.value(data, "MM_BUS_KEY") == "k2"
    assert hookapi.FILE_PREFIX  # the writer is covered in test_hook_api


def test_a_file_the_bus_wrote_is_read_last_line_first(tmp_path):
    """A downgrade: the newer version wrote both keys, the older one appends its
    old key later. The last line of either spelling wins, for both twins, as
    cb_kv in cli/choirbus-lib.sh reads it (tests/hooks/test_env_names.py)."""
    p = tmp_path / "s.env"
    p.write_text("CB_SESSION_PID=10\nMM_SESSION_PID=10\nMM_SESSION_PID=20\n")
    data = session_file.parse(p)
    assert config.value(data, "CB_SESSION_PID") == config.value(data, "MM_SESSION_PID") == "20"
    p.write_text("MM_BUS_PID=1\nCB_BUS_PID=2\nMM_SESSION_PID=3\n")
    data = session_file.parse(p)
    assert config.value(data, "CB_BUS_PID") == "2" and config.value(data, "CB_SESSION_PID") == "3"
    p.write_text("CB_SERVER_ENDED=1700000000\nMM_SERVER_ENDED=1700000005\n")
    assert session_file.ended_at(session_file.parse(p)) == 1700000005.0


def test_put_sets_the_new_name_and_drop_covers_every_name():
    """put: a child of this version reads the new name only, and an old one left
    beside it would disagree with it."""
    env = {"MM_BOT_TOKEN": "stale", "MATTERMOST_TOKEN": "stale"}
    config.put("CB_MM_BOT_TOKEN", SECRET, env)
    assert env == {"CB_MM_BOT_TOKEN": SECRET}
    config.check(env)
    env |= config.both("CB_MM_BOT_TOKEN", SECRET)
    config.drop("MM_BOT_TOKEN", env)
    assert env == {}
