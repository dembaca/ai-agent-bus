"""The CB_ names in the shell (#169, docs/env-names.md): the reading rule's twin in
cli/choirbus-lib.sh (cb_env, cb_env_all) since the fallbacks went in 0.106.0 (an old
name set alone refuses, never ignored), the lists of names, and the values the bus
writes for itself, still read under either name."""
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from conftest import ROOT

LIB = ROOT / "cli" / "choirbus-lib.sh"


def _bash(script: str, env: dict[str, str], tmp_path: Path, *args: str, stdin: str = ""):
    base = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "XDG_STATE_HOME": str(tmp_path / "state")}
    return subprocess.run(["bash", "-c", script, "_", str(LIB), *args], env={**base, **env},
                          input=stdin, capture_output=True, text=True, timeout=30)


SHOW = 'source "$1"; echo "new=${CB_MM_CHAT_URL-unset} old=${MM_CHAT_URL-unset}"'


def test_the_new_name_alone_is_read_without_a_word(tmp_path):
    r = _bash(SHOW, {"CB_MM_CHAT_URL": "https://a"}, tmp_path)
    assert r.returncode == 0 and r.stderr == ""
    # Under the new name only since 0.106.0: no old twin for a child.
    assert r.stdout.strip() == "new=https://a old=unset"


def test_the_old_name_alone_is_refused_never_read(tmp_path):
    r = _bash(SHOW, {"MM_CHAT_URL": "https://secret-host"}, tmp_path)
    assert r.returncode == 2 and r.stdout == ""
    assert "MM_CHAT_URL is no longer read since 0.106.0; set CB_MM_CHAT_URL instead" in r.stderr
    assert "secret-host" not in r.stderr


def test_both_names_agreeing_pass_with_one_warning_each_that_the_old_can_go(tmp_path):
    r = _bash(SHOW + '; cb_env CB_MM_CHAT_URL MM_CHAT_URL MATTERMOST_URL',
              {"CB_MM_CHAT_URL": "https://a", "MM_CHAT_URL": "https://a", "MATTERMOST_URL": "https://a"}, tmp_path)
    assert r.returncode == 0 and r.stdout.strip() == "new=https://a old=https://a"
    assert r.stderr.splitlines() == [
        "mm-bus: MM_CHAT_URL is no longer read since 0.106.0 and holds the same value as CB_MM_CHAT_URL:"
        " remove MM_CHAT_URL",
        "mm-bus: MATTERMOST_URL is no longer read since 0.106.0 and holds the same value as CB_MM_CHAT_URL:"
        " remove MATTERMOST_URL"]


# The settings a protection hangs on (docs/env-names.md, "After the fallbacks go").
PROTECTIVE = [("MM_RELEASE_SIGNERS", "CB_RELEASE_SIGNERS"), ("MM_TRUSTED_HUMANS", "CB_TRUSTED_HUMANS"),
              ("MM_TRUSTED_HUMAN_USER_IDS", "CB_MM_TRUSTED_HUMAN_USER_IDS"), ("MM_OWNER", "CB_OWNER"),
              ("MM_OWNER_USER_ID", "CB_MM_OWNER_USER_ID"), ("MM_RESPONSIBLE_HUMAN", "CB_RESPONSIBLE_HUMAN"),
              ("MM_NATS_CA_FILE", "CB_NATS_CA_FILE")]
# New names nothing on a host reads (CB_ENV_UNREAD, config.UNREAD): "remove it" instead.
UNREAD = {"CB_RELEASE_SIGNERS", "CB_RELEASE_URL"}


@pytest.mark.parametrize("value", ["v-secret", ""])
@pytest.mark.parametrize(("old", "new"), PROTECTIVE)
def test_a_protective_setting_under_its_old_name_alone_stops_every_script(tmp_path, old, new, value):
    """Ignored, the old name would switch a protection off; set but empty counts too
    (an empty MM_RELEASE_SIGNERS refused the update, dropped it would not)."""
    r = _bash('source "$1"; echo "ran"', {old: value}, tmp_path)
    assert r.returncode == 2 and "ran" not in r.stdout
    if new in UNREAD:
        assert f"{old} is no longer read since 0.106.0, and nothing on a host replaces it: remove it" in r.stderr
        assert f"set {new}" not in r.stderr
    else:
        assert f"{old} is no longer read since 0.106.0; set {new} instead" in r.stderr
    assert "v-secret" not in r.stderr


def test_an_old_release_name_alone_says_remove_it_and_the_sets_agree(tmp_path):
    """MM_RELEASE_URL's new name is read by nothing either: its refusal says to remove it and
    still stops the script. CB_ENV_UNREAD in the lib and config.UNREAD are one set."""
    import ast
    r = _bash('source "$1"; echo "ran"', {"MM_RELEASE_URL": "file:///mirror"}, tmp_path)
    assert r.returncode == 2 and "ran" not in r.stdout
    assert ("MM_RELEASE_URL is no longer read since 0.106.0, and nothing on a host replaces it: "
            "remove it") in r.stderr
    src = (ROOT / "mcp" / "src" / "choirbus" / "config.py").read_text()
    node = next(n for n in ast.parse(src).body if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "UNREAD" for t in n.targets))
    python = set(ast.literal_eval(node.value.args[0]))
    shell = set(re.search(r'^CB_ENV_UNREAD="([^"]*)"$', LIB.read_text(), re.M)[1].split())
    assert python == shell == UNREAD


def test_both_names_differing_refuse_and_name_both_never_a_value(tmp_path):
    r = _bash(SHOW, {"CB_MM_BOT_TOKEN": "tok-new-secret", "MM_BOT_TOKEN": "tok-old-secret"}, tmp_path)
    assert r.returncode == 2 and r.stdout == ""
    assert "CB_MM_BOT_TOKEN, MM_BOT_TOKEN are set to different values" in r.stderr
    assert "secret" not in r.stderr


def test_the_alias_is_a_third_name_of_the_same_setting(tmp_path):
    r = _bash('source "$1"; echo "$CB_MM_BOT_TOKEN" | shasum', {"MATTERMOST_TOKEN": "t"}, tmp_path)
    assert r.returncode == 2 and "MATTERMOST_TOKEN is no longer read since 0.106.0; set CB_MM_BOT_TOKEN instead" in r.stderr
    r = _bash(SHOW, {"MM_CHAT_URL": "https://a", "MATTERMOST_URL": "https://a"}, tmp_path)
    assert r.returncode == 2 and "MM_CHAT_URL is no longer read since 0.106.0; set CB_MM_CHAT_URL instead" in r.stderr
    r = _bash(SHOW, {"MM_CHAT_URL": "https://a", "MATTERMOST_URL": "https://b"}, tmp_path)
    assert r.returncode == 2
    assert "MM_CHAT_URL, MATTERMOST_URL are set to different values; set only CB_MM_CHAT_URL" in r.stderr


def test_empty_counts_as_set(tmp_path):
    # An empty new name never falls back: next to a value it is a disagreement.
    r = _bash(SHOW, {"CB_MM_CHAT_URL": "", "MM_CHAT_URL": "https://a"}, tmp_path)
    assert r.returncode == 2


def test_an_unexpanded_placeholder_counts_as_unset(tmp_path):
    r = _bash(SHOW, {"CB_MM_CHAT_URL": "${CB_MM_CHAT_URL}", "MM_CHAT_URL": "https://a"}, tmp_path)
    assert r.returncode == 2 and "MM_CHAT_URL is no longer read" in r.stderr  # the old name stands alone
    r = _bash(SHOW, {"CB_MM_CHAT_URL": "${CB_MM_CHAT_URL}"}, tmp_path)
    assert r.returncode == 0 and r.stdout.strip() == "new=unset old=unset"


def test_a_quiet_hook_logs_to_its_file_and_decides_itself(tmp_path):
    script = 'CB_ENV_QUIET=1 CB_ENV_DEFER=1 source "$1"; echo "err=$CB_ENV_ERR"'
    r = _bash(script, {"CB_MM_TEAM": "t", "MM_TEAM": "t", "CB_MM_CHANNEL": "a", "MM_CHANNEL": "b",
                       "MM_OWNER": "o"}, tmp_path)
    assert r.returncode == 0 and r.stderr == ""
    assert r.stdout.strip() == ("err=CB_MM_CHANNEL, MM_CHANNEL are set to different values; set only CB_MM_CHANNEL;"
                                " MM_OWNER is no longer read since 0.106.0; set CB_OWNER instead")
    log = (tmp_path / "state" / "choirbus" / "env-names.log").read_text()
    assert "MM_TEAM is no longer read since 0.106.0 and holds the same value as CB_MM_TEAM" in log
    assert "refused: CB_MM_CHANNEL, MM_CHANNEL" in log and "MM_OWNER is no longer read" in log


def test_a_turn_hook_with_an_old_name_stays_quiet(tmp_path):
    r = subprocess.run(["bash", str(ROOT / "hooks" / "turn-status.sh")], input="{}",
                       env={"HOME": str(tmp_path), "PATH": os.environ["PATH"],
                            "XDG_STATE_HOME": str(tmp_path / "state"), "MM_LISTEN_SEC": "60"},
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout == "" and r.stderr == ""
    log = (tmp_path / "state" / "choirbus" / "env-names.log").read_text()
    assert "refused: MM_LISTEN_SEC is no longer read since 0.106.0; set CB_LISTEN_SEC instead" in log


def test_the_session_start_link_hook_says_why_the_bus_is_off(tmp_path):
    """The plugin's SessionStart hook (no corral): the MCP server refuses to start on
    an old name alone, so the hook tells the agent and its human why, names only."""
    r = subprocess.run(["bash", str(ROOT / "hooks" / "session-start-link.sh")], input="{}",
                       env={"HOME": str(tmp_path), "PATH": os.environ["PATH"],
                            "XDG_STATE_HOME": str(tmp_path / "state"), "MM_TRUSTED_HUMANS": "alice-secret"},
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stderr == ""
    out = json.loads(r.stdout)
    why = "MM_TRUSTED_HUMANS is no longer read since 0.106.0; set CB_TRUSTED_HUMANS instead"
    assert why in out["systemMessage"] and out["systemMessage"].startswith("Choirbus is off in this session")
    assert out["hookSpecificOutput"]["additionalContext"] == out["systemMessage"]
    assert "alice-secret" not in r.stdout


@pytest.mark.parametrize("marker", ["CB_BUS_MCP_ENDPOINT", "MM_BUS_MCP_ENDPOINT"])
def test_a_keyless_sandbox_refuses_old_names_and_says_the_host_wrote_them(tmp_path, marker):
    """The host hook wrote the settings there: one of 0.103.0 to 0.105.0 under both
    names, equal (no warning); one before 0.103.0 under the old names only, refused
    with a reason that says so. Names that differ still refuse."""
    r = _bash(SHOW, {marker: "tcp://127.0.0.1:1", "CB_MM_CHAT_URL": "https://a", "MM_CHAT_URL": "https://a"},
              tmp_path)
    assert r.returncode == 0 and r.stderr == ""
    r = _bash(SHOW, {marker: "tcp://127.0.0.1:1", "MM_CHAT_URL": "https://a"}, tmp_path)
    assert r.returncode == 2
    assert ("MM_CHAT_URL is no longer read since 0.106.0; set CB_MM_CHAT_URL instead (an old corral host hook"
            " wrote it here, from a release before 0.103.0: remove the mm-bus entries under preStart and"
            " postEnd in ~/.config/corral/config.yml)") in r.stderr
    # An old name the hook never writes (an env grant, say) is refused there without that hint.
    r = _bash(SHOW, {marker: "tcp://127.0.0.1:1", "MM_LEASE_SEC": "600"}, tmp_path)
    assert r.returncode == 2 and "host hook" not in r.stderr
    assert "MM_LEASE_SEC is no longer read since 0.106.0; set CB_LEASE_SEC instead" in r.stderr
    r = _bash(SHOW, {marker: "tcp://127.0.0.1:1", "CB_MM_TEAM": "a", "MM_TEAM": "b"}, tmp_path)
    assert r.returncode == 2 and "CB_MM_TEAM, MM_TEAM are set to different values; set only CB_MM_TEAM" in r.stderr


# --- values the bus writes for itself -----------------------------------------------

def test_the_internal_set_is_the_servers():
    """CB_ENV_INTERNAL in the lib is config.INTERNAL of the MCP server, name for name."""
    import ast
    src = (ROOT / "mcp" / "src" / "choirbus" / "config.py").read_text()
    node = next(n for n in ast.parse(src).body if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "INTERNAL" for t in n.targets))
    python = set(ast.literal_eval(node.value.args[0]))
    shell = set(re.search(r'^CB_ENV_INTERNAL="([^"]*)"$', LIB.read_text(), re.M)[1].split())
    assert shell == python


# The old spellings of the CB_ keys the corral start hook (adapters/corral/10-mm-session-start.sh)
# put into the sandbox's ENV_JSON. The hook is deleted (plan B piece 14d, #406), so its list
# is pinned here as it was; a host that installed it keeps running it.
HOOK_ENV_JSON_KEYS = {"CB_MM_CHAT_URL", "CB_MM_BOT_USERNAME", "CB_MM_BOT_USER_ID", "CB_MM_TEAM",
                      "CB_MM_TEAM_ID", "CB_MM_CHANNEL", "CB_MM_CHANNEL_ID", "CB_AGENT_KIND",
                      "CB_MM_STATS_CHANNEL", "CB_CHANNEL_PUSH", "CB_RESPONSIBLE_HUMAN", "CB_TRUSTED_HUMANS",
                      "CB_MM_TRUSTED_HUMAN_USER_IDS", "CB_MM_PROJECT_CHANNEL", "CB_MM_PROJECT_CHANNEL_ID"}


def test_the_hook_written_names_are_the_hooks():
    """The old names whose refusal in a keyless sandbox says an old host hook wrote them:
    CB_ENV_HOOK_WRITTEN in the lib and config.HOOK_WRITTEN of the MCP server are the old
    spellings of the CB_ keys the corral start hook put into ENV_JSON, name for name."""
    import ast
    keys = HOOK_ENV_JSON_KEYS
    renamed = _renamed()
    want = {old for k in keys for old in renamed[k]}
    src = (ROOT / "mcp" / "src" / "choirbus" / "config.py").read_text()
    node = next(n for n in ast.parse(src).body if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "HOOK_WRITTEN" for t in n.targets))
    python = set(ast.literal_eval(node.value.args[0]))
    shell = set(re.search(r'^CB_ENV_HOOK_WRITTEN="([^"]*)"$', LIB.read_text(), re.M)[1].split())
    assert "CB_TRUSTED_HUMANS" in keys and "MATTERMOST_URL" in want
    assert python == want and shell == want


def _renamed() -> dict[str, tuple[str, ...]]:
    """config.RENAMED of the MCP server, parsed from its source."""
    import ast
    src = (ROOT / "mcp" / "src" / "choirbus" / "config.py").read_text()
    node = next(n for n in ast.parse(src).body if isinstance(n, ast.AnnAssign)
                and isinstance(n.target, ast.Name) and n.target.id == "RENAMED")
    return ast.literal_eval(node.value)


def test_the_shell_names_are_the_servers():
    """Each entry of CB_ENV_NAMES in the lib is one setting of config.RENAMED: its new
    name, then its old names and alias in the server's order."""
    renamed = _renamed()
    body = re.search(r"^CB_ENV_NAMES=\(\n(.*?)^\)", LIB.read_text(), re.M | re.S)[1]
    entries = [e.split() for e in re.findall(r'"([^"]+)"', body)]
    assert entries and len({e[0] for e in entries}) == len(entries)
    for new, *olds in entries:
        assert new in renamed and tuple(olds) == renamed[new], new
    # Every setting a person may set is there, so an old name of any refuses (0.106.0).
    internal = set(re.search(r'^CB_ENV_INTERNAL="([^"]*)"$', LIB.read_text(), re.M)[1].split())
    assert {n for n, o in renamed.items() if o and n not in internal} <= {e[0] for e in entries}


# Reads of an old name in the shell outside the reading rule (cb_env), each with why.
_OLD_READ_ALLOWED = {
    # cb_creds_from_fds runs before cb_env_all: an older caller's fd name.
    ("cli/choirbus-lib.sh", "MM_BOT_TOKEN_FD"),
}


def test_no_script_reads_an_old_name_directly():
    """Hooks and scripts read a renamed setting under its CB_ name: cb_env_all has
    copied the old name there. A direct ${MM_X} would skip the conflict check."""
    old = {o for olds in _renamed().values() for o in olds}
    found = set()
    for d in ("cli", "hooks"):  # adapters/corral went with the host hooks (14d step 4a)
        for p in sorted((ROOT / d).rglob("*.sh")):
            rel = str(p.relative_to(ROOT))
            for line in p.read_text().splitlines():
                if line.lstrip().startswith("#"):
                    continue
                for name in re.findall(r"\$\{?!?((?:MM|MATTERMOST)_[A-Z0-9_]+)", line):
                    if name in old and (rel, name) not in _OLD_READ_ALLOWED:
                        found.add((rel, name))
    assert not found


def test_an_internal_value_under_its_old_name_is_read_quietly(tmp_path):
    r = _bash('source "$1"; echo "$CB_BUS_ENDPOINT $CB_BUS_DEADLINE"',
              {"MM_BUS_ENDPOINT": "http://127.0.0.1:9", "MM_BUS_DEADLINE": "5"}, tmp_path)
    assert r.returncode == 0 and r.stderr == ""
    assert r.stdout.split() == ["http://127.0.0.1:9", "5"]


def test_a_session_file_is_loaded_under_the_new_names(tmp_path):
    f = tmp_path / "s.env"
    # An old file (old keys only) and a mixed one: the last line of either spelling
    # wins (a downgraded writer appends under the old key); the new name comes out,
    # the old one goes (none left to disagree with it).
    f.write_text("MM_BOT_USERNAME=old-name\nMM_TEAM=old-team\nCB_MM_TEAM=new-team\nMATTERMOST_URL=https://o\n"
                 "CB_MM_CHANNEL=new-lobby\nMM_CHANNEL=later-lobby\n")
    r = _bash('source "$1"; cb_load_env_file "$2"; echo "$CB_MM_BOT_USERNAME ${MM_BOT_USERNAME-unset} '
              '$CB_MM_TEAM $CB_MM_CHAT_URL ${MATTERMOST_URL-unset} $CB_MM_CHANNEL ${MM_CHANNEL-unset}"',
              {"MM_CHANNEL": "x", "CB_MM_CHANNEL": "x"}, tmp_path, str(f))
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["old-name", "unset", "new-team", "https://o", "unset", "later-lobby", "unset"]


def test_a_file_the_bus_wrote_is_read_last_line_first(tmp_path):
    """Either spelling, the last line wins, and keys that differ never refuse: the
    same rule as config.value (mcp/tests/test_env_names.py)."""
    f = tmp_path / "e.env"
    f.write_text("MM_BUS_PID=1\nCB_BUS_PID=2\nMM_SESSION_PID=3\n")
    r = _bash('source "$1"; echo "$(cb_kv "$2" CB_BUS_PID MM_BUS_PID) $(cb_kv "$2" CB_SESSION_PID MM_SESSION_PID)"',
              {}, tmp_path, str(f))
    assert r.stdout.split() == ["2", "3"]
    # A downgrade: the newer version wrote both, the older one appends its old key.
    f.write_text("CB_SESSION_PID=10\nMM_SESSION_PID=10\nMM_SESSION_PID=20\n")
    r = _bash('source "$1"; echo "$(cb_kv "$2" CB_SESSION_PID MM_SESSION_PID) $(cb_kv "$2" MM_SESSION_PID CB_SESSION_PID)"',
              {}, tmp_path, str(f))
    assert r.returncode == 0 and r.stdout.split() == ["20", "20"]


def test_the_token_fd_goes_under_both_names_and_either_is_read(tmp_path):
    r = _bash('source "$1"; CB_MM_BOT_TOKEN=t; cb_with_token bash -c \'echo "$CB_MM_BOT_TOKEN_FD $MM_BOT_TOKEN_FD"\'',
              {}, tmp_path)
    assert r.stdout.split() == ["3", "3"]
    # An older caller names only MM_BOT_TOKEN_FD; the token stays unexported.
    r = _bash('exec 3<<<"tok"; MM_BOT_TOKEN_FD=3 source "$1"; [[ "$CB_MM_BOT_TOKEN" == tok ]] && echo read; '
              'env | grep -c "BOT_TOKEN=" || true', {}, tmp_path)
    assert r.stdout.split() == ["read", "0"]


# --- lists of names -------------------------------------------------------------------


# --- the session file keeps the attestation (RT-6.24) -----------------------------

SHAPED = "aGVhZA.cGF5bG9hZA.c2ln"  # a compact JWS's shape, nothing signed


def test_the_session_file_loader_takes_its_attestation(tmp_path):
    """`cb_load_env_file` brings `MM_BOT_ATTESTATION` into a script's environment
    (cli/choirbus-lib.sh): the shell never mints one, it only carries it."""
    f = tmp_path / "s.env"
    f.write_text(f"MM_BOT_USER_ID={'m' * 26}\nMM_BOT_ATTESTATION={SHAPED}\nMM_OTHER=x\n")
    out = subprocess.run(["bash", "-c", 'source "$1"; cb_load_env_file "$2"; '
                          'printf "%s" "${MM_BOT_ATTESTATION:-}"',
                          "_", str(ROOT / "cli" / "choirbus-lib.sh"), str(f)],
                         capture_output=True, text=True, timeout=30,
                         env={k: v for k, v in os.environ.items() if k != "MM_REGISTRAR_KEYS"})  # refused since 0.114.0
    assert out.stdout == SHAPED


# --- #671: CB_RECORD_SIGNERS, its old name MM_REGISTRAR_KEYS refused since 0.114.0 -------------

SIGNERS = 'source "$1"; echo "ran new=${CB_RECORD_SIGNERS-unset}"'


def test_the_grace_set_and_release_are_config_s(tmp_path):
    """CB_ENV_GRACE, CB_ENV_GRACE_UNTIL and cb_env_removed_since in the lib are config's."""
    import ast
    src = (ROOT / "mcp" / "src" / "choirbus" / "config.py").read_text()
    body = ast.parse(src).body
    grace = next(n for n in body if isinstance(n, ast.AnnAssign)
                 and isinstance(n.target, ast.Name) and n.target.id == "GRACE")
    until = next(n for n in body if isinstance(n, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id == "GRACE_UNTIL" for t in n.targets))
    since = next(n for n in body if isinstance(n, ast.AnnAssign)
                 and isinstance(n.target, ast.Name) and n.target.id == "REMOVED_SINCE")
    lib = LIB.read_text()
    assert not grace.value.args and not re.search(r'^CB_ENV_GRACE="([^"]*)"$', lib, re.M)[1].split()
    assert dict(p.split("=") for p in re.search(r'^cb_env_removed_since="([^"]*)"$', lib, re.M)[1].split()) \
        == ast.literal_eval(since.value) == {"CB_RECORD_SIGNERS": "0.114.0"}
    assert re.search(r'^CB_ENV_GRACE_UNTIL=(\S+)$', lib, re.M)[1] == ast.literal_eval(until.value) == "0.114.0"


def test_record_signers_alone_is_read_without_a_word(tmp_path):
    r = _bash(SIGNERS, {"CB_RECORD_SIGNERS": "kid.key"}, tmp_path)
    assert r.returncode == 0 and r.stderr == "" and r.stdout.strip() == "ran new=kid.key"


def test_the_old_keys_name_alone_is_refused_naming_no_value(tmp_path):
    """#671: the grace release is over; set alone, even empty, it refuses with the 0.114.0 text."""
    for given in ("kid.secretish", ""):
        r = _bash(SIGNERS, {"MM_REGISTRAR_KEYS": given}, tmp_path)
        assert r.returncode == 2 and "ran" not in r.stdout
        assert ("MM_REGISTRAR_KEYS is no longer read since 0.114.0; set CB_RECORD_SIGNERS instead"
                in r.stderr)
        assert "secretish" not in r.stderr


def test_the_keys_under_both_names_equal_say_the_old_can_go(tmp_path):
    r = _bash(SIGNERS, {"CB_RECORD_SIGNERS": "kid.key", "MM_REGISTRAR_KEYS": "kid.key"}, tmp_path)
    assert r.returncode == 0 and r.stdout.strip() == "ran new=kid.key"
    assert r.stderr.splitlines() == [
        "mm-bus: MM_REGISTRAR_KEYS is no longer read since 0.114.0 and holds the same value as CB_RECORD_SIGNERS:"
        " remove MM_REGISTRAR_KEYS"]


def test_the_keys_under_both_names_different_refuse_naming_no_value(tmp_path):
    r = _bash(SIGNERS, {"CB_RECORD_SIGNERS": "kid.one", "MM_REGISTRAR_KEYS": "kid.two"}, tmp_path)
    assert r.returncode == 2 and "ran" not in r.stdout
    assert "CB_RECORD_SIGNERS, MM_REGISTRAR_KEYS are set to different values; set only CB_RECORD_SIGNERS" in r.stderr
    assert "kid.one" not in r.stderr and "kid.two" not in r.stderr
