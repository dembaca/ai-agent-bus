"""The CB_ names in the shell (#169, docs/env-names.md): the reading rule's twin in
bin/mm-agent-lib.sh (mm_env, mm_env_all) since the fallbacks went in 0.106.0 (an old
name set alone refuses, never ignored), the lists of names, and the values the bus
writes for itself, still read under either name."""
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

from conftest import ROOT

LIB = ROOT / "bin" / "mm-agent-lib.sh"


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
    r = _bash(SHOW + '; mm_env CB_MM_CHAT_URL MM_CHAT_URL MATTERMOST_URL',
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


@pytest.mark.parametrize("value", ["v-secret", ""])
@pytest.mark.parametrize(("old", "new"), PROTECTIVE)
def test_a_protective_setting_under_its_old_name_alone_stops_every_script(tmp_path, old, new, value):
    """Ignored, the old name would switch a protection off; set but empty counts too
    (an empty MM_RELEASE_SIGNERS refuses the update, dropped it would not)."""
    r = _bash('source "$1"; echo "ran"', {old: value}, tmp_path)
    assert r.returncode == 2 and "ran" not in r.stdout
    assert f"{old} is no longer read since 0.106.0; set {new} instead" in r.stderr
    assert "v-secret" not in r.stderr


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
    # CB_RELEASE_SIGNERS set but empty refuses the update (mm_release_signers).
    r = _bash('source "$1"; echo "${CB_RELEASE_SIGNERS+set}"; mm_release_signers "$2" || echo "refused: $CB_REL_ERR"',
              {"CB_RELEASE_SIGNERS": ""}, tmp_path, str(tmp_path))
    assert r.stdout.splitlines()[0] == "set"
    assert "refused: CB_RELEASE_SIGNERS" in r.stdout
    # MM_RELEASE_SIGNERS set but empty: refused before any check, never dropped.
    r = _bash('source "$1"; echo ran', {"MM_RELEASE_SIGNERS": ""}, tmp_path)
    assert r.returncode == 2 and "MM_RELEASE_SIGNERS is no longer read since 0.106.0" in r.stderr
    # MM_STATS_CHANNEL="" switched the statistics off: refused, never turned on again.
    r = _bash('source "$1"; echo ran', {"MM_STATS_CHANNEL": ""}, tmp_path)
    assert r.returncode == 2 and "MM_STATS_CHANNEL is no longer read since 0.106.0" in r.stderr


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
    log = (tmp_path / "state" / "mm-agent-bus" / "env-names.log").read_text()
    assert "MM_TEAM is no longer read since 0.106.0 and holds the same value as CB_MM_TEAM" in log
    assert "refused: CB_MM_CHANNEL, MM_CHANNEL" in log and "MM_OWNER is no longer read" in log


def test_a_turn_hook_with_an_old_name_stays_quiet(tmp_path):
    r = subprocess.run(["bash", str(ROOT / "hooks" / "turn-status.sh")], input="{}",
                       env={"HOME": str(tmp_path), "PATH": os.environ["PATH"],
                            "XDG_STATE_HOME": str(tmp_path / "state"), "MM_LISTEN_SEC": "60"},
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0 and r.stdout == "" and r.stderr == ""
    log = (tmp_path / "state" / "mm-agent-bus" / "env-names.log").read_text()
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
    assert why in out["systemMessage"] and out["systemMessage"].startswith("The AI agent bus is off in this session")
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
    assert ("MM_CHAT_URL is no longer read since 0.106.0; set CB_MM_CHAT_URL instead (the host's session hook"
            " wrote it here: it is older than 0.103.0, update the bus on the host)") in r.stderr
    # An old name the hook never writes (an env grant, say) is refused there without that hint.
    r = _bash(SHOW, {marker: "tcp://127.0.0.1:1", "MM_LEASE_SEC": "600"}, tmp_path)
    assert r.returncode == 2 and "session hook" not in r.stderr
    assert "MM_LEASE_SEC is no longer read since 0.106.0; set CB_LEASE_SEC instead" in r.stderr
    r = _bash(SHOW, {marker: "tcp://127.0.0.1:1", "CB_MM_TEAM": "a", "MM_TEAM": "b"}, tmp_path)
    assert r.returncode == 2 and "CB_MM_TEAM, MM_TEAM are set to different values; set only CB_MM_TEAM" in r.stderr


def test_the_session_start_hook_ends_in_no_bus_on_a_conflict(run):
    """Two names of one setting that differ: the corral start hook gives the session
    no bus (CB_BUS_UNAVAILABLE) and says why, naming both names and no value."""
    r = run("adapters/corral/10-mm-session-start.sh", CORRAL_SESSION_ID="sess-conflict",
            CB_MM_BOT_TOKEN=None, MM_REG_SECRET="test-secret", CB_MM_TEAM="team", CB_MM_CHANNEL="agents",
            CB_MM_PROJECT_CHANNEL="proj-new-secret", MM_PROJECT_CHANNEL="proj-old-secret")
    assert r.code == 0, r.stderr
    env = json.loads(r.stdout)["env"]
    why = "CB_MM_PROJECT_CHANNEL, MM_PROJECT_CHANNEL are set to different values; set only CB_MM_PROJECT_CHANNEL"
    assert why in env["CB_BUS_UNAVAILABLE"] and env["MM_BUS_UNAVAILABLE"] == env["CB_BUS_UNAVAILABLE"]
    assert "proj-new-secret" not in r.stdout and "proj-old-secret" not in r.stdout


@pytest.mark.parametrize(("old", "new"), PROTECTIVE)
def test_the_session_start_hook_refuses_the_session_on_an_old_name_alone(run, old, new):
    """After the fallbacks go: an old name set without its new one gives the session no
    bus, and the reason (CB_BUS_UNAVAILABLE, the note the agent reads) names both names
    and no value; no bot is registered."""
    r = run("adapters/corral/10-mm-session-start.sh", CORRAL_SESSION_ID="sess-old-name",
            CB_MM_BOT_TOKEN=None, MM_REG_SECRET="test-secret", CB_MM_TEAM="team", CB_MM_CHANNEL="agents",
            **{old: "old-value-secret"})
    assert r.code == 0, r.stderr
    out = json.loads(r.stdout)
    why = f"{old} is no longer read since 0.106.0; set {new} instead"
    assert why in out["env"]["CB_BUS_UNAVAILABLE"] and why in out["agentNotes"][0]
    assert "CB_BUS_MCP_ENDPOINT" not in out["env"] and "old-value-secret" not in r.stdout


# --- values the bus writes for itself -----------------------------------------------

def test_the_internal_set_is_the_servers():
    """CB_ENV_INTERNAL in the lib is config.INTERNAL of the MCP server, name for name."""
    import ast
    src = (ROOT / "mcp" / "src" / "mattermost_ai_agent_bus" / "config.py").read_text()
    node = next(n for n in ast.parse(src).body if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "INTERNAL" for t in n.targets))
    python = set(ast.literal_eval(node.value.args[0]))
    shell = set(re.search(r'^CB_ENV_INTERNAL="([^"]*)"$', LIB.read_text(), re.M)[1].split())
    assert shell == python


def test_the_hook_written_names_are_the_hooks():
    """The old names whose refusal in a keyless sandbox says the host's hook wrote them:
    CB_ENV_HOOK_WRITTEN in the lib and config.HOOK_WRITTEN of the MCP server are the old
    spellings of the CB_ keys the corral start hook puts into ENV_JSON, name for name."""
    import ast
    hook = (ROOT / "adapters" / "corral" / "10-mm-session-start.sh").read_text()
    block = re.search(r"^ENV_JSON=\"\$\(jq -nc \\\n(.*?)'\)\"$", hook, re.M | re.S)
    assert block, "the hook's ENV_JSON moved"
    keys = set(re.findall(r"\b(CB_[A-Z0-9_]+):", block[1]))
    renamed = _renamed()
    want = {old for k in keys for old in renamed[k]}
    src = (ROOT / "mcp" / "src" / "mattermost_ai_agent_bus" / "config.py").read_text()
    node = next(n for n in ast.parse(src).body if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == "HOOK_WRITTEN" for t in n.targets))
    python = set(ast.literal_eval(node.value.args[0]))
    shell = set(re.search(r'^CB_ENV_HOOK_WRITTEN="([^"]*)"$', LIB.read_text(), re.M)[1].split())
    assert "CB_TRUSTED_HUMANS" in keys and "MATTERMOST_URL" in want
    assert python == want and shell == want


def _renamed() -> dict[str, tuple[str, ...]]:
    """config.RENAMED of the MCP server, parsed from its source."""
    import ast
    src = (ROOT / "mcp" / "src" / "mattermost_ai_agent_bus" / "config.py").read_text()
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


# Reads of an old name in the shell outside the reading rule (mm_env), each with why.
_OLD_READ_ALLOWED = {
    # mm_creds_from_fds runs before mm_env_all: an older caller's fd name.
    ("bin/mm-agent-lib.sh", "MM_BOT_TOKEN_FD"),
}


def test_no_script_reads_an_old_name_directly():
    """Hooks and scripts read a renamed setting under its CB_ name: mm_env_all has
    copied the old name there. A direct ${MM_X} would skip the conflict check."""
    old = {o for olds in _renamed().values() for o in olds}
    found = set()
    for d in ("bin", "hooks", "adapters/corral"):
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


def test_the_session_file_is_written_under_both_names_and_loaded_under_the_new(tmp_path):
    f = tmp_path / "s.env"
    r = _bash('source "$1"; MM_REG_BOT_NAME=x CB_MM_BOT_USERNAME=agent-x CB_MM_BOT_USER_ID=u '
              'CB_MM_BOT_TOKEN=t CB_MM_TEAM=team CB_MM_CHANNEL=lobby mm_write_session_file',
              {"CB_AGENT_SESSION_FILE": str(f), "CB_MM_CHAT_URL": "https://a"}, tmp_path)
    assert r.returncode == 0, r.stderr
    keys = dict(line.split("=", 1) for line in f.read_text().splitlines() if "=" in line)
    for new, old in (("CB_MM_CHAT_URL", "MM_CHAT_URL"), ("CB_MM_BOT_USERNAME", "MM_BOT_USERNAME"),
                     ("CB_MM_BOT_USER_ID", "MM_BOT_USER_ID"), ("CB_MM_BOT_TOKEN", "MM_BOT_TOKEN"),
                     ("CB_MM_TEAM", "MM_TEAM"), ("CB_MM_CHANNEL", "MM_CHANNEL")):
        assert keys[new] == keys[old], new
    assert keys["MATTERMOST_URL"] == "https://a" and keys["MATTERMOST_TOKEN"] == keys["CB_MM_BOT_TOKEN"]
    # An old file (old keys only) and a mixed one: the last line of either spelling
    # wins (a downgraded writer appends under the old key); the new name comes out,
    # the old one goes (none left to disagree with it).
    f.write_text("MM_BOT_USERNAME=old-name\nMM_TEAM=old-team\nCB_MM_TEAM=new-team\nMATTERMOST_URL=https://o\n"
                 "CB_MM_CHANNEL=new-lobby\nMM_CHANNEL=later-lobby\n")
    r = _bash('source "$1"; mm_load_env_file "$2"; echo "$CB_MM_BOT_USERNAME ${MM_BOT_USERNAME-unset} '
              '$CB_MM_TEAM $CB_MM_CHAT_URL ${MATTERMOST_URL-unset} $CB_MM_CHANNEL ${MM_CHANNEL-unset}"',
              {"MM_CHANNEL": "x", "CB_MM_CHANNEL": "x"}, tmp_path, str(f))
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["old-name", "unset", "new-team", "https://o", "unset", "later-lobby", "unset"]


def test_the_export_lines_carry_the_new_names_and_unset_the_old(tmp_path):
    r = _bash('source "$1"; MM_REG_BOT_NAME=x CB_MM_BOT_USER_ID=u CB_MM_BOT_TOKEN=t mm_emit_session_exports',
              {"CB_AGENT_SESSION_FILE": str(tmp_path / "s.env"), "CB_MM_CHAT_URL": "https://a"}, tmp_path)
    names = set(re.findall(r"^export (\w+)=", r.stdout, re.M))
    assert {"CB_MM_CHAT_URL", "CB_MM_BOT_USER_ID", "CB_MM_BOT_TOKEN", "CB_AGENT_SESSION_FILE",
            "MM_REG_BOT_NAME", "MM_AGENT_PREFIX"} <= names
    assert not names & {"MM_CHAT_URL", "MATTERMOST_URL", "MM_BOT_USER_ID", "MM_BOT_TOKEN", "MATTERMOST_TOKEN",
                        "MM_AGENT_SESSION_FILE"}
    unset = set(re.search(r"^unset (.*)$", r.stdout, re.M)[1].split())
    assert {"MM_CHAT_URL", "MATTERMOST_URL", "MM_BOT_TOKEN", "MATTERMOST_TOKEN", "MM_AGENT_SESSION_FILE"} <= unset


def test_a_file_the_bus_wrote_is_read_last_line_first(tmp_path):
    """Either spelling, the last line wins, and keys that differ never refuse: the
    same rule as config.value (mcp/tests/test_env_names.py)."""
    f = tmp_path / "e.env"
    f.write_text("MM_BUS_PID=1\nCB_BUS_PID=2\nMM_SESSION_PID=3\n")
    r = _bash('source "$1"; echo "$(mm_kv "$2" CB_BUS_PID MM_BUS_PID) $(mm_kv "$2" CB_SESSION_PID MM_SESSION_PID)"',
              {}, tmp_path, str(f))
    assert r.stdout.split() == ["2", "3"]
    # A downgrade: the newer version wrote both, the older one appends its old key.
    f.write_text("CB_SESSION_PID=10\nMM_SESSION_PID=10\nMM_SESSION_PID=20\n")
    r = _bash('source "$1"; echo "$(mm_kv "$2" CB_SESSION_PID MM_SESSION_PID) $(mm_kv "$2" MM_SESSION_PID CB_SESSION_PID)"',
              {}, tmp_path, str(f))
    assert r.returncode == 0 and r.stdout.split() == ["20", "20"]


def test_the_token_fd_goes_under_both_names_and_either_is_read(tmp_path):
    r = _bash('source "$1"; CB_MM_BOT_TOKEN=t; mm_with_token bash -c \'echo "$CB_MM_BOT_TOKEN_FD $MM_BOT_TOKEN_FD"\'',
              {}, tmp_path)
    assert r.stdout.split() == ["3", "3"]
    # An older caller names only MM_BOT_TOKEN_FD; the token stays unexported.
    r = _bash('exec 3<<<"tok"; MM_BOT_TOKEN_FD=3 source "$1"; [[ "$CB_MM_BOT_TOKEN" == tok ]] && echo read; '
              'env | grep -c "BOT_TOKEN=" || true', {}, tmp_path)
    assert r.stdout.split() == ["read", "0"]


def test_the_needs_grammar_takes_cb_names(tmp_path):
    r = _bash('source "$1"; for t in "$@"; do mm_release_needs_ok "$t" && echo ok || echo no; done', {}, tmp_path,
              "CB_RELEASE_SIGNERS set.", "MM_PROPS_PREFIX alike on every server", "XX_FOO set")
    assert r.stdout.split()[-3:] == ["ok", "ok", "no"]


# --- lists of names: both spellings ---------------------------------------------------

def test_the_start_line_filter_and_deny_list_carry_both_spellings():
    text = (ROOT / "adapters" / "corral" / "10-mm-session-start.sh").read_text()
    assert '"^(CB|MM|MATTERMOST)_[A-Z0-9_]+$|' in text
    deny = re.search(r"\| del\(([^)]*)\)", text)[1]
    for new, old in (("CB_AGENT_SESSION_FILE", "MM_AGENT_SESSION_FILE"), ("CB_BUS_KEY", "MM_BUS_KEY"),
                     ("CB_MM_BOT_TOKEN", "MM_BOT_TOKEN"), ("CB_BUS_KEPT_SID", "MM_BUS_KEPT_SID"),
                     ("CB_BUS_MCP_ENDPOINT", "MM_BUS_MCP_ENDPOINT"), ("CB_BUS_ENDPOINT", "MM_BUS_ENDPOINT"),
                     ("CB_BUS_UNAVAILABLE", "MM_BUS_UNAVAILABLE")):
        assert f".{new}," in deny + "," and f".{old}," in deny + ",", new
    assert ".MATTERMOST_TOKEN," in deny and ".MM_REG_SECRET," in deny
    for line in ("unset CB_MM_BOT_TOKEN MM_BOT_TOKEN MATTERMOST_TOKEN",
                 "unset CB_BUS_HOOK_DISPATCH MM_BUS_HOOK_DISPATCH"):
        assert line in text
    assert "unset CB_MM_BOT_TOKEN MM_BOT_TOKEN MATTERMOST_TOKEN" in \
        (ROOT / "adapters" / "corral" / "90-mm-session-stop.sh").read_text()


def test_the_pass_lists_carry_the_new_names_only():
    """Since 0.106.0 the old names leave the pass lists (docs/env-names.md, "Lists of
    names"); the registrar's keep theirs."""
    stop = (ROOT / "adapters" / "corral" / "90-mm-session-stop.sh").read_text()
    body = stop[stop.index("self_update() {"):stop.index("trap 'self_update' EXIT")]
    body = "\n".join(line for line in body.splitlines() if not line.lstrip().startswith("#"))
    for n in ("CB_RELEASE_URL", "CB_RELEASE_SIGNERS", "CB_MM_CHAT_URL", "CB_BUS_HOST_DIR", "MM_REGISTRAR_KEYS",
              "MM_REGISTER_URL"):
        assert re.search(rf"\b{n}\b", body), n
    for n in ("MM_RELEASE_URL", "MM_RELEASE_SIGNERS", "MM_CHAT_URL", "MATTERMOST_URL", "MM_BUS_HOST_DIR"):
        assert not re.search(rf"\b{n}\b", body), n
    lib = LIB.read_text()
    body = lib[lib.index("mm_registrar_release() {"):]
    body = body[:body.index("\n}\n")]
    assert re.search(r"for k in MM_REGISTER_URL CB_MM_CHAT_URL SSL_CERT_FILE ", body)


def test_env_json_hands_the_sandbox_each_value_under_both_names(tmp_path):
    # The jq step of 10-mm-session-start.sh that adds the old names to ENV_JSON.
    text = (ROOT / "adapters" / "corral" / "10-mm-session-start.sh").read_text()
    step = re.search(r'\| \. \+ \(to_entries.*?\| from_entries\).*?MATTERMOST_URL.*?end\)', text, re.S)[0]
    step = re.sub(r"^\s*#.*$", "", step, flags=re.M)
    out = subprocess.run(["jq", "-c", "." + step], input=json.dumps(
        {"CB_MM_CHAT_URL": "u", "CB_TRUSTED_HUMANS": "h", "MM_AGENT_PREFIX": "agent-"}),
        capture_output=True, text=True, timeout=30)
    # MATTERMOST_URL too: one an env grant passes in raw cannot disagree.
    assert json.loads(out.stdout) == {"CB_MM_CHAT_URL": "u", "MM_CHAT_URL": "u", "MATTERMOST_URL": "u",
                                      "CB_TRUSTED_HUMANS": "h", "MM_TRUSTED_HUMANS": "h",
                                      "MM_AGENT_PREFIX": "agent-"}


def test_the_host_process_gets_the_settings_under_their_new_names_only():
    """The start line: the host process is of the hook's own version, so ENV_JSON's old
    copies (for an older sandbox) stay out of it; the registrar's names stay in."""
    text = (ROOT / "adapters" / "corral" / "10-mm-session-start.sh").read_text()
    start = text.index("($base | with_entries(")
    end = text.index(")))", start) + 4
    expr = re.sub(r"\s+", " ", text[start + 1:end - 1])
    base = {"CB_MM_CHAT_URL": "u", "MM_CHAT_URL": "u", "MATTERMOST_URL": "u", "CB_OWNER": "o", "MM_OWNER": "o",
            "MM_AGENT_PREFIX": "agent-", "MM_REGISTER_URL": "r"}
    out = subprocess.run(["jq", "-c", "--argjson", "base", json.dumps(base), "-n", expr],
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout) == {"CB_MM_CHAT_URL": "u", "CB_OWNER": "o", "MM_AGENT_PREFIX": "agent-",
                                      "MM_REGISTER_URL": "r"}
