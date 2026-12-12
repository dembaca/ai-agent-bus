"""Joining with one URL (RT-6.51; ADR-028 points 1, 3 and 4): the join URL's form, the join
file before CB_JOIN_URL, the recorded owner as the responsible and a trusted human, the home,
the console the settings follow, `choirbus join` at the host's terminal, and the tests per
right the rule against remote control asks (ADR-020): with a post, the console or its manage
page in hand, nobody sets a host's join URL or logs in as another person."""
from __future__ import annotations

import base64
import io
import json
import os
import re
import stat
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
import pytest

from choirbus import (__version__, config, dnsfp, entry, hookapi, hostjoin, hostsettings, joincmd,
                      joinfile, keystore, login, release, served, server, stats)

URL = "https://console.example.org/join/payments-dev?owner=alice"
SIX = {
    "CB_LOGIN_ISSUER": "https://id.example.org/realms/bus",
    "CB_LOGIN_CLIENT_ID": "agent-bus",
    "CB_NATS_URL": "tls://nats.example.org:4222",
    "CB_RECORDS_URL": "https://bridge.example.org",
    "MM_REGISTRAR_KEYS": "kid1:" + "A" * 43,
    "CB_MM_CHAT_URL": "https://chat.example.org",
}
ALL = {**SIX, "CB_MM_PROJECT_CHANNEL": "served-default", "CB_MM_TEAM": "agents"}
FP = served.fingerprint(SIX)


def answering(seen: list[str] | None = None) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(str(request.url))
        return httpx.Response(200, content=json.dumps({
            "form": 1, "settings": ALL,
            "pin": {"tag": f"v{release.VERSION}", "commit": "a" * 40}}).encode())
    return httpx.MockTransport(handle)


def zone(*values: str) -> dnsfp.Resolve:
    def resolve(name: str, timeout: float) -> list[bytes]:
        return [v.encode() for v in values]
    return resolve


def joined(url: str = URL, owner: str = "alice", fingerprint: str = "", issuer: str = "") -> Path:
    """The join file as `choirbus join` writes it, with its mark; with `issuer`, as the
    command writes it since 0.116.0 (the owner from its login)."""
    sub = f"sub-of-{owner}" if issuer else ""
    return joinfile.write(joinfile.record(joinfile.parse_url(url), owner, fingerprint, sub, issuer),
                          mark=fingerprint != "tls-only")


def boot(env: dict[str, str], tmp_path: Path, resolve: dnsfp.Resolve | None = None,
         transport: httpx.BaseTransport | None = None) -> hostsettings.State:
    """entry.main's order: the join, then the console's settings."""
    hostjoin.start(env)
    return hostsettings.start(env, store=keystore.HostFile(tmp_path / "store"),
                              transport=transport or answering(),
                              resolve=resolve or zone(f"v=cb1 fp={FP}"))


# --- the join URL's form --------------------------------------------------------------------

@pytest.mark.parametrize("url,console,home,owner", [
    ("https://Console.Example.org/join", "https://console.example.org", "", ""),
    ("https://example.org:8443/bus/join/payments-dev", "https://example.org:8443/bus", "payments-dev", ""),
    ("https://example.org/join/web_app?owner=a.b-c@x", "https://example.org", "web_app", "a.b-c@x"),
    # a last segment "join" is always the /join itself, never a home
    ("  https://example.org/join/join  ", "https://example.org/join", "", ""),
])
def test_the_console_is_everything_before_join(url, console, home, owner):
    got = joinfile.parse_url(url)
    assert (got.console, got.home, got.owner) == (console, home, owner)
    assert served.settings_url(got.console) == f"{console}/settings/v1"


@pytest.mark.parametrize("url,match", [
    ("https://example.org/join#fp=" + "a" * 64, "no fragment"),
    ("https://example.org/join/x#", "no fragment"),
    ("http://example.org/join", "https://"),
    ("https://alice@example.org/join", "no user"),
    ("https://example.org/", "ends in /join"),
    ("https://example.org/join/a/b", "ends in /join"),
    ("https://example.org/join/", "ends in /join"),
    ("https://example.org/join/payments/", "ends in /join"),
    ("https://example.org/join/Payments", "a home's name"),
    ("https://example.org//join", "empty or odd segment"),
    ("https://example.org/b%2fus/join", "no percent sign"),
    ("https://example.org/join?owner=alice&owner=bob", "?owner=<username> alone"),
    ("https://example.org/join?home=x", "?owner=<username> alone"),
    ("https://example.org/join?owner=", "a login username"),
    ("https://example.org/join?owner=al%2Cice", "a login username"),
    ("https://example.org/join‮", "no blank, backslash or control"),
    # what the person reads is what is fetched (the build's cross-review)
    ("https://\u0441onsole.example.org/join", "ASCII"),           # a Cyrillic letter
    ("https://console\uff0eexample.org/join", "ASCII"),           # a full-width dot
    ("https://b\u00fccher.example/join", "ASCII"),                # IDN: give its xn-- form
    ("https://example.org/../join", "empty or odd segment"),
    ("https://example.org/./join", "empty or odd segment"),
    ("https://example.org:/join", "no empty port"),
    ("https://example.org./join", "no trailing dot"),
    ("https://exa_mple.org/join", "letters, digits, dots and hyphens"),
])
def test_a_join_url_of_another_form_is_refused(url, match):
    with pytest.raises(served.Refused, match=re.escape(match)):
        joinfile.parse_url(url)


# --- the file before the environment, the owner ---------------------------------------------

def test_the_join_file_gives_the_console_the_home_and_the_owner(tmp_path):
    joined()
    env: dict[str, str] = {}
    seen: list[str] = []
    state = boot(env, tmp_path, transport=answering(seen))
    assert state.reason == "" and seen == ["https://console.example.org/settings/v1"]
    assert env["CB_RESPONSIBLE_HUMAN"] == "alice" and env["CB_TRUSTED_HUMANS"] == "alice"
    assert env["CB_MM_PROJECT_CHANNEL"] == "payments-dev"   # ahead of the served default home
    info = hostsettings.info()
    assert info["fingerprint_source"] == "dns" and info["join"]["source"] == "file"
    want = {"owner": "alice", "home": "payments-dev", "home_used": True,
            "console": "https://console.example.org"}
    assert {k: info["join"][k] for k in want} == want


def test_the_urls_owner_decides_nothing_the_recorded_one_does(tmp_path):
    joined("https://console.example.org/join?owner=mallory", owner="alice")
    env: dict[str, str] = {}
    boot(env, tmp_path)
    assert env["CB_RESPONSIBLE_HUMAN"] == "alice" and "mallory" not in env["CB_TRUSTED_HUMANS"]


def test_hand_set_trusted_humans_add_to_the_owner_never_replace_it(tmp_path):
    joined()
    env = {"CB_TRUSTED_HUMANS": "bob, @carol"}
    boot(env, tmp_path)
    assert env["CB_TRUSTED_HUMANS"] == "alice,bob,carol"
    env = {"CB_TRUSTED_HUMANS": "bob,ALICE"}
    boot(env, tmp_path)
    assert env["CB_TRUSTED_HUMANS"] == "bob,ALICE"  # already there, ignoring case


@pytest.mark.parametrize("name", ["CB_RESPONSIBLE_HUMAN", "CB_OWNER"])
def test_a_hand_set_responsible_human_or_owner_that_differs_keeps_the_session_off(tmp_path, name):
    joined()
    env = {name: "bob"}
    state = boot(env, tmp_path)
    assert f"the join file's owner is alice, but {name} is set by hand to bob" in state.reason
    assert hostsettings.gate() == state.reason and "CB_NATS_URL" not in env
    env = {name: "@Alice"}
    assert boot(env, tmp_path).reason == ""  # the same person, as the login compares


def test_a_hand_set_home_wins_over_the_urls(tmp_path):
    joined()
    env = {"CB_MM_PROJECT_CHANNEL": "mine"}
    boot(env, tmp_path)
    assert env["CB_MM_PROJECT_CHANNEL"] == "mine" and hostjoin.info()["home_used"] is False


def serving(**extra: str) -> httpx.MockTransport:
    """The console's answer with more served values (not fingerprinted: CB_NATS_HOMES)."""
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps({
            "form": 1, "settings": {**ALL, **extra},
            "pin": {"tag": f"v{release.VERSION}", "commit": "a" * 40}}).encode())
    return httpx.MockTransport(handle)


@pytest.mark.parametrize("served_homes,want", [
    ("web-app,agents", "web-app,agents,payments-dev"),   # a home made on the Homes page
    ("", "payments-dev"),                                 # none served
    ("agents,~Payments-Dev", "agents,~Payments-Dev"),     # already listed, as compose reads it
])
def test_the_joins_home_runs_over_nats(tmp_path, served_homes, want):
    """#318's walk: the console serves a fixed CB_NATS_HOMES, which a home made on the Homes
    page is not in; the join's home is added after the served values (RT-6.51 step 6)."""
    joined()
    env: dict[str, str] = {}
    extra = {"CB_NATS_HOMES": served_homes} if served_homes else {}
    assert boot(env, tmp_path, transport=serving(**extra)).reason == ""
    assert env["CB_NATS_HOMES"] == want
    assert hostjoin.info()["home_added_to_nats"] is (want != served_homes)


def test_the_environment_paths_home_runs_over_nats_too(tmp_path):
    env = {"CB_JOIN_URL": URL, "CB_RESPONSIBLE_HUMAN": "alice"}
    boot(env, tmp_path, transport=serving(CB_NATS_HOMES="agents"))
    assert env["CB_NATS_HOMES"] == "agents,payments-dev"


def test_a_session_with_a_join_runs_its_home_and_guests_over_nats(tmp_path):
    """RT-6.51 step 6 (#814): with a join, a hand-set or project CB_MM_PROJECT_CHANNEL (the home
    and the guests) joins CB_NATS_HOMES; the lobby does not."""
    joined()
    env = {"CB_MM_PROJECT_CHANNEL": "proj,~guest", "CB_NATS_HOMES": "lobby", "CB_MM_CHANNEL": "other"}
    assert boot(env, tmp_path).reason == ""
    assert env["CB_NATS_HOMES"] == "lobby,proj,guest" and hostjoin.state().nats_home is True


def test_a_home_already_listed_is_not_added_again(tmp_path):
    """RT-6.51 step 6: listed in another case or with a ~, nothing changes."""
    joined()
    env = {"CB_MM_PROJECT_CHANNEL": "~Proj,guest", "CB_NATS_HOMES": "PROJ, ~Guest"}
    boot(env, tmp_path)
    assert env["CB_NATS_HOMES"] == "PROJ, ~Guest" and hostjoin.state().nats_home is False


def test_a_repeated_or_no_channel_name_is_added_once_or_never(tmp_path):
    """RT-6.51 step 6: a name twice (case, ~) is added once; one that is no channel name never."""
    joined()
    env = {"CB_MM_PROJECT_CHANNEL": "a,~A, my home ,b", "CB_NATS_HOMES": "lobby"}
    boot(env, tmp_path)
    assert env["CB_NATS_HOMES"] == "lobby,a,b"


def test_a_host_with_a_bot_keeps_a_project_home_on_mattermost(tmp_path):
    """RT-6.51 step 6 (#814): with a Mattermost bot only the join's own home is added, as before
    0.117.1; a hand-set or project home stays where it was."""
    joined()
    env = {"CB_MM_PROJECT_CHANNEL": "proj,guest", "CB_NATS_HOMES": "lobby", "CB_MM_BOT_TOKEN": "t"}
    boot(env, tmp_path)
    assert env["CB_NATS_HOMES"] == "lobby" and hostjoin.state().nats_home is False


def test_a_closed_join_adds_no_project_home(tmp_path):
    """RT-6.51 step 6: a closed gate adds nothing, a hand-set home neither."""
    joined()
    env = {"CB_RESPONSIBLE_HUMAN": "bob", "CB_NATS_URL": "tls://nats.example.org:4222",
           "CB_MM_PROJECT_CHANNEL": "proj"}
    boot(env, tmp_path)
    assert hostjoin.state().reason and "CB_NATS_HOMES" not in env


@pytest.mark.parametrize("hand", [{"CB_MM_PROJECT_CHANNEL": "mine"},
                                  {"CB_MM_PROJECT_CHANNEL": "mine", "CB_NATS_HOMES": "agents"}])
def test_without_a_join_no_home_is_added(tmp_path, hand):
    """RT-6.51 step 6: no join file and no CB_JOIN_URL, nothing is added."""
    env = {**hand, "CB_NATS_URL": "tls://nats.example.org:4222"}
    boot(env, tmp_path)
    hostjoin.nats_home(env)
    assert env.get("CB_NATS_HOMES") == hand.get("CB_NATS_HOMES") and hostjoin.state().nats_home is False


def test_a_join_without_a_nats_address_adds_nothing(tmp_path):
    """RT-6.51 step 6: a join but no CB_NATS_URL."""
    joined()
    env = {"CB_MM_PROJECT_CHANNEL": "mine"}
    hostjoin.start(env)
    hostjoin.nats_home(env)
    assert "CB_NATS_HOMES" not in env and hostjoin.state().nats_home is False


def test_without_a_nats_address_no_home_is_added(tmp_path):
    joined()
    env = {"CB_NATS_URL": " "}
    hostjoin.start(env)
    env.pop("CB_NATS_URL")
    hostjoin.nats_home(env)  # no served settings read: no NATS address at all
    assert "CB_NATS_HOMES" not in env and hostjoin.state().nats_home is False


def test_a_closed_join_adds_no_home(tmp_path):
    joined()
    env = {"CB_RESPONSIBLE_HUMAN": "bob", "CB_NATS_URL": "tls://nats.example.org:4222"}
    boot(env, tmp_path)
    assert hostjoin.state().reason and "CB_NATS_HOMES" not in env


def test_the_file_wins_over_the_environment_and_says_so(tmp_path):
    joined()
    env = {"CB_JOIN_URL": "https://elsewhere.example.org/join", "CB_RESPONSIBLE_HUMAN": "alice"}
    seen: list[str] = []
    boot(env, tmp_path, transport=answering(seen))
    assert seen == ["https://console.example.org/settings/v1"]
    assert any("CB_JOIN_URL differs from the join file" in n for n in hookapi.start_notes())


def test_the_environment_path_needs_a_responsible_human_set_by_hand(tmp_path):
    bare = "https://console.example.org/join/payments-dev"
    state = boot({"CB_JOIN_URL": bare}, tmp_path)
    assert "is set without an owner" in state.reason
    for hand in ({"CB_RESPONSIBLE_HUMAN": "bob"}, {"CB_OWNER": "bob"}, {"CB_TRUSTED_HUMANS": "bob"}):
        env = {"CB_JOIN_URL": bare, **hand}
        state = boot(env, tmp_path)
        assert state.reason == "" and env["CB_MM_PROJECT_CHANNEL"] == "payments-dev"
        assert "CB_RESPONSIBLE_HUMAN" not in env or env["CB_RESPONSIBLE_HUMAN"] == "bob"
        assert "alice" not in env.get("CB_TRUSTED_HUMANS", "")
    assert hostjoin.info()["source"] == "env" and hostjoin.info()["owner"] is None


def test_the_urls_owner_is_the_expected_owner_on_the_environment_path(tmp_path):
    env = {"CB_JOIN_URL": URL}
    state = boot(env, tmp_path)
    assert state.reason == ""
    assert env["CB_RESPONSIBLE_HUMAN"] == "alice" and env["CB_TRUSTED_HUMANS"] == "alice"
    assert (hostjoin.state().owner, hostjoin.state().owner_from) == ("alice", "url")
    assert hostjoin.info(env)["owner"] == "alice" and hostjoin.info(env)["owner_from"] == "url"


def test_the_urls_owner_goes_first_among_the_trusted_humans(tmp_path):
    env = {"CB_JOIN_URL": URL, "CB_TRUSTED_HUMANS": "bob"}
    assert boot(env, tmp_path).reason == ""
    assert env["CB_RESPONSIBLE_HUMAN"] == "alice" and env["CB_TRUSTED_HUMANS"] == "alice,bob"


def test_a_responsible_human_set_by_hand_beside_the_urls_owner_is_a_preset(tmp_path):
    env = {"CB_JOIN_URL": URL, "CB_RESPONSIBLE_HUMAN": "alice"}
    assert boot(env, tmp_path).reason == ""
    assert hostjoin.state().owner_from == "preset"
    assert hostjoin.info(env)["owner_from"] == "preset"


@pytest.mark.parametrize("hand", ["CB_RESPONSIBLE_HUMAN", "CB_OWNER"])
def test_a_hand_set_human_other_than_the_urls_owner_names_both(tmp_path, hand):
    state = boot({"CB_JOIN_URL": URL, hand: "bob"}, tmp_path)
    assert state.reason.startswith("CB_JOIN_URL's ?owner= is alice")
    assert "bob" in state.reason and hostsettings.gate() == state.reason


@pytest.mark.parametrize("name,remote,expected", [
    ("claude-code", None, True), ("claude-code/2.1", None, True), ("opencode", None, False),
    ("pi", None, False), ("", None, False), ("  ", None, False), ("cursor", None, False),
    ("codex", None, False), ("vibe", None, False), ("something-else", None, False),
    ("claude-code", "true", False), ("claude-code", "TRUE", False),
    ("claude-code", "false", True),
])
def test_only_some_harnesses_show_the_code_outside_the_model(name, remote, expected):
    environ = {} if remote is None else {"CLAUDE_CODE_REMOTE": remote}
    assert hostjoin.keeps_code_out(name, environ) is expected


@pytest.mark.parametrize("name,remote,closed", [
    ("cursor", None, True), ("", None, True), ("claude-code", "true", True),
    ("claude-code", None, False), ("opencode", None, True), ("pi", None, True),
])
def test_a_client_that_hands_the_code_to_the_model_closes_the_gate(tmp_path, name, remote, closed):
    boot({"CB_JOIN_URL": URL}, tmp_path)
    environ = {} if remote is None else {"CLAUDE_CODE_REMOTE": remote}
    reason = hostjoin.client_named(name, environ)
    assert bool(reason) is closed
    assert hostjoin.state().reason == reason and hostsettings.gate() == reason


def test_a_client_is_not_asked_when_the_owner_came_from_a_file_or_a_preset(tmp_path):
    joined()
    boot({}, tmp_path)
    assert hostjoin.client_named("cursor", {}) == "" and hostsettings.gate() == ""
    boot({"CB_JOIN_URL": URL, "CB_RESPONSIBLE_HUMAN": "alice"}, tmp_path)
    assert hostjoin.client_named("cursor", {}) == "" and hostsettings.gate() == ""


def test_a_bad_environment_value_keeps_the_session_off(tmp_path):
    state = boot({"CB_JOIN_URL": URL + "#x", "CB_RESPONSIBLE_HUMAN": "alice"}, tmp_path)
    assert state.reason == "CB_JOIN_URL: a join URL carries no fragment: a fingerprint never comes with it"


def test_the_join_url_comes_before_cb_settings_url_which_is_ignored(tmp_path):
    joined()
    seen: list[str] = []
    boot({"CB_SETTINGS_URL": "https://old.example.org"}, tmp_path, transport=answering(seen))
    assert seen == ["https://console.example.org/settings/v1"]
    assert "CB_SETTINGS_URL is ignored: the join URL names the console" in hookapi.start_notes()


def test_the_recorded_fingerprint_is_set_by_hand_and_must_agree_with_the_environment(tmp_path):
    joined(fingerprint=FP)
    state = boot({}, tmp_path, resolve=zone("v=cb1 fp=" + "b" * 64))
    assert state.reason == "" and hostsettings.info()["fingerprint_source"] == "hand"
    state = boot({"CB_SETTINGS_FINGERPRINT": "c" * 64}, tmp_path)
    assert "CB_SETTINGS_FINGERPRINT and the fingerprint the join file records differ" in state.reason
    assert boot({"CB_SETTINGS_FINGERPRINT": FP.upper()}, tmp_path).reason == ""


def test_joined_with_tls_only_writes_no_mark_and_follows_without_a_comparison(tmp_path):
    joined(fingerprint="tls-only")
    assert not joinfile.mark_path().exists()
    state = boot({}, tmp_path, resolve=zone())
    assert state.reason == "" and hostsettings.info()["fingerprint_source"] == "tls-only"


def test_a_forged_tls_only_in_dns_is_refused_on_a_joined_host(tmp_path):
    joined()
    state = boot({}, tmp_path, resolve=zone("v=cb1 tls-only"))
    assert "says tls-only, but the mark" in state.reason and hostsettings.gate()


def test_a_failed_lookup_on_a_joined_host_is_no_fingerprint(tmp_path):
    joined()
    hostjoin.start({})
    state = hostsettings.start({}, store=keystore.HostFile(tmp_path / "s2"), transport=answering())
    assert "the lookup of _choirbus.console.example.org failed (no DNS in tests)" in state.reason


# --- the join file's guards -----------------------------------------------------------------

def test_the_joins_owner_is_bound_to_its_logins_issuer(tmp_path):
    joined(issuer=SIX["CB_LOGIN_ISSUER"])
    env: dict[str, str] = {}
    assert boot(env, tmp_path).reason == ""
    info = hostjoin.info(env)
    assert info["owner"] == "alice" and info["owner_from"] == "login"


def test_a_session_whose_login_issuer_differs_from_the_joins_stays_off(tmp_path):
    joined(issuer=SIX["CB_LOGIN_ISSUER"])
    env = {"CB_LOGIN_ISSUER": "https://other.example.org/realms/bus"}  # set by hand: it wins
    reason = boot(env, tmp_path).reason
    assert "the join file's owner alice logged in at https://id.example.org/realms/bus" in reason
    assert "the join line `/choirbus:join` shows" in reason and hostsettings.gate() == reason


def test_a_join_file_from_before_the_login_reads_as_a_typed_owner(tmp_path):
    joined()  # no sub, no issuer: written by a command before 0.116.0
    env: dict[str, str] = {"CB_LOGIN_ISSUER": "https://other.example.org/realms/bus"}
    assert boot(env, tmp_path).reason == "" and hostjoin.info(env)["owner_from"] == "typed"


@pytest.mark.parametrize("extra", [{"issuer": 1}, {"sub": "a b"}, {"issuer": "x" * 513},
                                   {"issuer": "https://id.example.org/realms/b\u00fcs"}])
def test_a_sub_or_issuer_that_is_no_plain_text_keeps_the_session_off(tmp_path, extra):
    path = joined()
    path.write_text(json.dumps({**json.loads(path.read_text()), **extra}))
    state = hostjoin.start({})
    assert "join.json" in state.reason and state.url is None


def test_a_join_file_others_may_write_or_a_link_is_refused(tmp_path):
    path = joined()
    path.chmod(0o622)
    assert "is writable by group or others" in boot({}, tmp_path).reason
    path.chmod(0o600)
    path.parent.chmod(0o770)
    assert "is writable by group or others" in boot({}, tmp_path).reason
    path.parent.chmod(0o700)
    real = path.with_name("real.json")
    path.rename(real)
    path.symlink_to(real)
    assert "join.json is a link" in boot({}, tmp_path).reason


@pytest.mark.parametrize("content", [b"{", b"[]", b'{"form": 2}', b'{"form": 1, "url": 1}',
                                     b'{"form": 1, "url": "https://x.org/join#a", "owner": "a"}',
                                     b'{"form": 1, "url": "https://x.org/join", "owner": "a b"}'])
def test_a_join_file_not_of_its_form_keeps_the_session_off(tmp_path, content):
    path = joined()
    path.write_bytes(content)
    state = boot({}, tmp_path)
    assert state.reason.startswith("join.json") and hostsettings.gate()


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every directory")
def test_a_join_file_that_cannot_be_looked_at_is_said_and_the_environment_may_serve(tmp_path):
    folder = joinfile.directory()
    folder.mkdir(parents=True)
    folder.chmod(0)
    try:
        env = {"CB_JOIN_URL": URL.split("?")[0], "CB_RESPONSIBLE_HUMAN": "bob"}
        state = boot(env, tmp_path, resolve=zone(f"v=cb1 fp={FP}"))
    finally:
        folder.chmod(0o700)
    assert state.reason == "" and hostjoin.info()["source"] == "env"
    assert "cannot be read (EACCES); under corral, grant ~/.config/choirbus read-only" in hostjoin.info()["unreadable"]


def test_without_a_join_url_the_start_line_says_where_to_get_one(tmp_path):
    boot({}, tmp_path)
    line = [n for n in hookapi.start_notes() if "no join URL" in n]
    assert line == [f"no join URL is set: {hostjoin.WHERE}"]
    assert "\"Add agent\"" in line[0] and "an agent never sets it" in line[0]
    # the plugin puts no `choirbus` on the PATH: the line needs uv and git, with this version
    assert (f"uvx --from 'git+https://github.com/dembaca/choirbus@v{__version__}"
            "#subdirectory=mcp' choirbus join '<url>'") in line[0]
    assert hostsettings.info()["join"]["note"].startswith("no join URL is set")


def test_info_gives_the_join_line_with_and_without_a_join(tmp_path):
    """RT-6.51 step 9: `line` is the join command for the person, whatever the join's source."""
    want = f"{config.JOIN_LINE} '<url>'"
    boot({}, tmp_path)
    assert hostjoin.info()["source"] == "none" and hostjoin.info()["line"] == want
    boot({"CB_JOIN_URL": "https://console.example.org/join?owner=alice"}, tmp_path)
    assert hostjoin.info()["source"] == "env" and hostjoin.info()["line"] == want
    assert f"@v{__version__}#subdirectory=mcp" in want and "dembaca/choirbus@v" in want


def test_bus_info_says_when_no_sandbox_stands_between_the_agent_and_the_file(monkeypatch):
    assert "could run choirbus join or write the join file itself" in hostjoin.info({})["sandbox"]
    assert "sandbox" not in hostjoin.info({"CORRAL_SANDBOX": "1"})


def test_the_entry_point_joins_before_it_reads_the_settings(monkeypatch, capsys):
    order: list[str] = []
    monkeypatch.setattr(hostjoin, "start", lambda: order.append("join") or hostjoin.State(notices=("n",)))
    monkeypatch.setattr(hostsettings, "start", lambda: order.append("settings") or hostsettings.State())
    monkeypatch.setattr(entry, "serve", lambda: order.append("serve"))
    entry.main([])
    assert order == ["join", "settings", "serve"] and "choirbus: join: n" in capsys.readouterr().err


# --- choirbus join at the host's terminal ---------------------------------------------------

ISSUER = SIX["CB_LOGIN_ISSUER"]


def jwt(user: str = "alice", **over: object) -> str:
    claims = {"iss": ISSUER, "azp": SIX["CB_LOGIN_CLIENT_ID"], "preferred_username": user,
              "sub": f"sub-of-{user}", "realm_access": {"roles": ["offline_access"]},
              "iat": 1, "exp": 4_000_000_000} | over
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"h.{body}.s"


class Keycloak:
    """A realm that answers the join's device flow: `pending` errors first, then a token for
    `user` with `claims` over the defaults; it records the refresh tokens revoked."""

    def __init__(self, user: str = "alice", pending: tuple[str, ...] = (), **claims: object) -> None:
        self.user, self.pending, self.claims = user, list(pending), claims
        self.revoked: list[str] = []
        self.paths: list[str] = []

    def transport(self) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            self.paths.append(path)
            if path.endswith("/.well-known/openid-configuration"):
                return httpx.Response(200, json={
                    "issuer": ISSUER,
                    "device_authorization_endpoint": f"{ISSUER}/protocol/openid-connect/auth/device",
                    "token_endpoint": f"{ISSUER}/protocol/openid-connect/token",
                    "revocation_endpoint": f"{ISSUER}/protocol/openid-connect/revoke"})
            if path.endswith("/auth/device"):
                return httpx.Response(200, json={
                    "device_code": "dc-1", "user_code": "WXYZ-ABCD", "expires_in": 600, "interval": 5,
                    "verification_uri": f"{ISSUER}/device",
                    "verification_uri_complete": f"{ISSUER}/device?user_code=WXYZ-ABCD"})
            if path.endswith("/token"):
                if self.pending:
                    return httpx.Response(400, json={"error": self.pending.pop(0)})
                return httpx.Response(200, json={"access_token": jwt(self.user, **self.claims),
                                                 "refresh_token": "rt-1", "expires_in": 300})
            if path.endswith("/revoke"):
                self.revoked.append(dict(parse_qsl(request.content.decode()))["token"])
                return httpx.Response(200)
            return httpx.Response(404)
        return httpx.MockTransport(handle)


def world(realm: Keycloak | None = None, records: tuple[str, ...] = (f"v=cb1 fp={FP}",),
          opened: list[str] | None = None) -> joincmd.World:
    return joincmd.World(console=answering(), resolve=zone(*records),
                         keycloak=(realm or Keycloak()).transport(), sleep=lambda s: None,
                         browser=lambda u: (opened.append(u) if opened is not None else None) or True)


def command(argv: list[str], answers: str, realm: Keycloak | None = None,
            w: joincmd.World | None = None) -> tuple[int, str, str]:
    tty, out = io.StringIO(answers), io.StringIO()
    tty_out: list[str] = []
    tty.write = lambda s: tty_out.append(s) or len(s)  # type: ignore[method-assign]
    code = joincmd.run(argv, tty, out, w or world(realm))
    return code, "".join(tty_out), out.getvalue()


def test_the_command_logs_in_and_writes_the_approver_as_the_owner_on_yes():
    realm, opened = Keycloak(), []
    code, shown, out = command(["join", URL], "yes\n", w=world(realm, opened=opened))
    assert code == 0, out
    assert "Console:     https://console.example.org" in shown and "Home:        payments-dev" in shown
    assert "TXT record _choirbus.console.example.org" in shown
    # the plain link and the code at the terminal; the browser gets the plain link only
    assert f"open {ISSUER}/device" in shown and "type the code WXYZ-ABCD" in shown
    assert opened == [f"{ISSUER}/device"] and "user_code=" not in shown
    assert "Logged in as alice · console https://console.example.org · home payments-dev" in shown
    assert f"Join URL: {URL}" in shown and "Owner, your login" not in shown
    data = json.loads(joinfile.file_path().read_text())
    assert data["url"] == URL and data["owner"] == "alice" and "fingerprint" not in data
    assert data["sub"] == "sub-of-alice" and data["issuer"] == ISSUER
    assert joinfile.mark_path().exists() and "providers:" in out
    assert stat.S_IMODE(joinfile.file_path().stat().st_mode) == 0o600
    assert stat.S_IMODE(joinfile.directory().stat().st_mode) == 0o700
    # the join keeps no token
    assert realm.revoked == ["rt-1"] and "The join's login is revoked" in out


def test_without_owner_in_the_url_the_login_alone_decides():
    code, shown, _ = command(["join", "https://console.example.org/join"], "yes\n", Keycloak("bob"))
    assert code == 0 and "Logged in as bob" in shown
    assert json.loads(joinfile.file_path().read_text())["owner"] == "bob"


def test_a_login_by_another_person_than_the_urls_owner_is_refused_and_revoked():
    realm = Keycloak("mallory")
    code, shown, out = command(["join", URL], "yes\n", realm)
    assert code == 1 and "this URL is for alice, but mallory approved the login: nothing written" in out
    assert "Logged in as" not in shown and not joinfile.file_path().exists()
    assert not joinfile.mark_path().exists() and realm.revoked == ["rt-1"]


def test_the_urls_owner_is_compared_ignoring_case():
    assert command(["join", URL], "yes\n", Keycloak("Alice"))[0] == 0
    assert json.loads(joinfile.file_path().read_text())["owner"] == "Alice"


@pytest.mark.parametrize("answers", ["no\n", "y\n", "\n", ""])
def test_without_a_typed_yes_nothing_is_written_and_the_login_is_revoked(answers):
    realm = Keycloak()
    code, _, _ = command(["join", URL], answers, realm)
    assert code != 0 and not joinfile.file_path().exists() and not joinfile.mark_path().exists()
    assert realm.revoked == ["rt-1"]


@pytest.mark.parametrize("claims,match", [
    ({"iss": "https://other.example.org/realms/bus"}, "another issuer"),
    ({"azp": "other-client"}, "another client"),
    ({"realm_access": {"roles": []}}, "realm role offline_access"),
    ({"preferred_username": ""}, "names no preferred_username"),
    ({"preferred_username": "no spaces allowed"}, "a login username"),
])
def test_a_token_that_fails_its_checks_writes_nothing_and_is_revoked(claims, match):
    realm = Keycloak(**claims)
    code, _, out = command(["join", URL if "preferred" not in claims else "https://console.example.org/join"],
                           "yes\n", realm)
    assert code == 1 and match in out and not joinfile.file_path().exists()
    assert realm.revoked == ["rt-1"]


@pytest.mark.parametrize("pending,code,match", [
    (("authorization_pending", "slow_down"), 0, ""),
    (("access_denied",), 1, "the approval was declined"),
    (("expired_token",), 1, "the device code expired"),
])
def test_the_poll_waits_and_ends_as_a_sessions_does(pending, code, match):
    got, _, out = command(["join", URL], "yes\n", Keycloak(pending=pending))
    assert got == code and match in out


@pytest.mark.parametrize("records,match", [
    ((f"v=cb1 fp={'0' * 64}",), "do not match the fingerprint"),
    (("v=cb1 tls-only",), "which the join does not take from DNS"),
    ((), "holds no v=cb1 record"),
])
def test_settings_that_do_not_match_end_the_join_before_any_login(records, match):
    realm = Keycloak()
    code, shown, out = command(["join", URL], "yes\n", w=world(realm, records))
    assert code == 1 and match in out and "type the code" not in shown
    assert realm.paths == [] and not joinfile.file_path().exists()


def test_a_console_without_a_login_ends_the_join(monkeypatch):
    def bare(request: httpx.Request) -> httpx.Response:
        settings = {**ALL, "CB_LOGIN_ISSUER": "", "CB_LOGIN_CLIENT_ID": ""}
        return httpx.Response(200, json={"form": 1, "settings": settings,
                                         "pin": {"tag": f"v{release.VERSION}", "commit": "a" * 40}})
    w = joincmd.World(console=httpx.MockTransport(bare), resolve=zone(),
                      keycloak=Keycloak().transport(), sleep=lambda s: None, browser=lambda u: False)
    code, _, out = command(["join", URL, "--fingerprint", "tls-only"], "yes\n", w=w)
    assert code == 1 and "the console serves no login" in out and not joinfile.file_path().exists()


@pytest.mark.parametrize("argv,match", [
    (["join", "https://console.example.org/join#v=cb1"], "no fragment"),
    (["join", URL, "--fingerprint", "abc"], "64 hex characters"),
])
def test_the_command_refuses_a_fragment_or_a_bad_fingerprint_before_it_asks(argv, match):
    realm = Keycloak()
    code, shown, out = command(argv, "yes\n", realm)
    assert code == 2 and match in out and shown == "" and not joinfile.file_path().exists()
    assert realm.paths == []


def test_the_command_records_a_fingerprint_and_tls_only_without_the_mark():
    assert command(["join", URL, "--fingerprint", FP.upper()], "yes\n")[0] == 0
    assert json.loads(joinfile.file_path().read_text())["fingerprint"] == FP
    joinfile.mark_path().unlink()
    assert command(["join", URL, "--fingerprint", "tls-only"], "yes\n",
                   w=world(records=("v=cb1 tls-only",)))[0] == 0
    assert json.loads(joinfile.file_path().read_text())["fingerprint"] == "tls-only"
    assert not joinfile.mark_path().exists()


def test_the_command_writes_the_mark_before_the_file_and_says_so_when_the_file_fails(monkeypatch):
    real_replace = os.replace

    def failing(src, dst):  # noqa: ANN001
        if str(dst).endswith("join.json"):
            raise OSError(28, "No space left on device")
        return real_replace(src, dst)
    monkeypatch.setattr(os, "replace", failing)
    realm = Keycloak()
    code, _, out = command(["join", URL], "yes\n", realm)
    assert code == 1 and "the join file was not written (No space left on device) (the mark was written)" in out
    assert joinfile.mark_path().exists() and not joinfile.file_path().exists()
    assert [p.name for p in joinfile.directory().iterdir()] == [joinfile.MARK]  # no stray temp file
    assert realm.revoked == ["rt-1"]


def test_the_command_refuses_inside_the_sandbox(monkeypatch):
    monkeypatch.setenv("CORRAL_SANDBOX", "1")
    realm = Keycloak()
    code, shown, out = command(["join", URL], "yes\n", realm)
    assert code == 2 and "never inside the sandbox" in out and not joinfile.file_path().exists()
    assert realm.paths == []


def test_the_commands_yes_comes_only_from_the_terminal(monkeypatch, capsys):
    """main() opens /dev/tty; without one it writes nothing, whatever stdin holds."""
    def no_tty(*a, **k):
        raise OSError("no tty")
    monkeypatch.setattr(joincmd, "terminal", no_tty)
    monkeypatch.setattr("sys.stdin", io.StringIO("yes\n"))
    assert joincmd.main(["join", URL]) == 2
    assert "needs your terminal (/dev/tty)" in capsys.readouterr().err
    assert not joinfile.file_path().exists()


def test_the_terminal_needs_no_seek():
    """The terminal is read and written on a real pseudo-terminal: on Linux a terminal cannot
    seek, and `open("/dev/tty", "r+")` refused there, so the command ran on no Linux host
    (found by smoke row 13, #634)."""
    master, slave = os.openpty()
    try:
        tty = joincmd.terminal(os.ttyname(slave))
        with tty:
            tty.write("Type yes: ")
            tty.flush()
            os.write(master, b"yes\n")
            assert tty.readline() == "yes\n"
        assert b"Type yes: " in os.read(master, 1024)
    finally:
        os.close(master)
        os.close(slave)


# --- no right gained (ADR-020): nobody but the person sets the join URL ----------------------

MCP_SRC = Path(__file__).resolve().parents[1] / "src" / "choirbus"


def test_only_the_command_writes_the_join_file():
    """No tool, hook route or other module of the server calls the write (RT-6.51)."""
    writers = sorted(p.name for p in MCP_SRC.glob("*.py")
                     if re.search(r"joinfile\.write\(", p.read_text()))
    assert writers == ["joincmd.py"]


def test_no_module_but_the_start_puts_the_join_url_or_its_owner_into_the_environment():
    """The join's values reach the environment only in hostjoin, at the start: no tool or
    hook route sets CB_JOIN_URL or writes the join file."""
    for path in MCP_SRC.glob("*.py"):
        text = path.read_text()
        assert not re.search(r"""(put|setenv|environ\[)\W*['"]CB_JOIN_URL""", text), path.name
        if path.name not in ("hostjoin.py", "joincmd.py", "joinfile.py"):
            assert "joinfile.write" not in text and "joinfile.record" not in text, path.name


def test_the_instructions_tell_the_agent_never_to_set_a_join_url(tmp_path):
    from choirbus import server

    assert "join URL" not in server._instructions()  # no console followed: nothing to say
    joined()
    boot({}, tmp_path)
    text = server._instructions()
    assert "never set or change a join URL, the join file or CB_JOIN_URL" in text
    assert "tell your human (RT-6.48, RT-6.51)" in text


def test_the_join_url_is_a_known_setting_without_an_old_spelling():
    assert config.RENAMED["CB_JOIN_URL"] == ()


def test_an_xn_host_is_fetched_as_shown():
    got = joinfile.parse_url("https://xn--bcher-kva.example/join")
    assert got.console == "https://xn--bcher-kva.example"
    assert dnsfp.record_name(got.console) == "_choirbus.xn--bcher-kva.example"


def test_an_environment_tls_only_is_refused_where_the_mark_lies(tmp_path):
    """The environment may come from a file an agent writes (a project's .claude/settings.json):
    on a host joined with a fingerprint required only the terminal turns the comparison off."""
    joined()
    state = boot({"CB_SETTINGS_FINGERPRINT": "tls-only"}, tmp_path)
    assert state.reason.startswith("CB_SETTINGS_FINGERPRINT=tls-only is refused here.")
    assert "Why: the mark" in state.reason
    # the person's terminal cuts a join field at 300 characters: the instruction comes first
    assert "add `--fingerprint tls-only` to the join line" in state.reason[:300]
    joined(fingerprint="tls-only")  # the person's choice at the terminal removes the mark
    assert not joinfile.mark_path().exists()
    assert boot({"CB_SETTINGS_FINGERPRINT": "tls-only"}, tmp_path, resolve=zone()).reason == ""


def test_without_the_mark_an_environment_tls_only_still_holds(tmp_path):
    state = boot({"CB_SETTINGS_URL": "https://console.example.org", "CB_SETTINGS_FINGERPRINT": "tls-only"},
                 tmp_path, resolve=zone())
    assert state.reason == "" and hostsettings.info()["fingerprint_source"] == "tls-only"


def test_a_hand_set_owner_list_is_compared_by_its_first_name(tmp_path):
    joined()
    assert boot({"CB_OWNER": "alice,bob"}, tmp_path).reason == ""
    assert "CB_OWNER is set by hand to bob" in boot({"CB_OWNER": "bob,alice"}, tmp_path).reason


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
def test_a_join_file_that_is_there_but_cannot_be_opened_keeps_the_session_off(tmp_path):
    path = joined()
    path.chmod(0)
    try:
        state = boot({"CB_JOIN_URL": URL, "CB_RESPONSIBLE_HUMAN": "bob"}, tmp_path)
    finally:
        path.chmod(0o600)
    assert state.reason.startswith("join.json cannot be opened (EACCES)") and hostsettings.gate()


def test_under_corral_a_join_directory_that_is_not_visible_is_said(tmp_path, monkeypatch):
    """A sandbox that hides an ungranted path may answer "no such file"."""
    monkeypatch.setenv("CORRAL_SANDBOX", "1")
    boot({}, tmp_path)
    assert "its directory is not visible" in hostjoin.info()["unreadable"]
    assert any("cannot be read (its directory is not visible)" in n for n in hookapi.start_notes())


def test_a_host_without_a_home_says_the_join_file_cannot_be_read(tmp_path, monkeypatch):
    """No home in the user database: the join file's place is not known, said, never "none"."""
    def no_home() -> str:
        raise KeyError("uid")
    monkeypatch.setattr(joinfile, "_home", no_home)
    boot({}, tmp_path)
    assert "the user database names no home" in hostjoin.info()["unreadable"]


# --- the single host name, removed (RT-6.49; ADR-028 point 1) --------------------------------

@pytest.mark.parametrize("value", ["bus.example.org", "", "https://bus.example.org"])
def test_cb_host_set_refuses_the_start_in_one_line_naming_the_join(monkeypatch, capsys, value):
    """RT-6.49: CB_HOST is removed in 0.114.0; set, also empty, it refuses the start, as other
    removed names are refused, and names what replaces it. Never its value."""
    monkeypatch.setenv("CB_HOST", value)
    monkeypatch.setattr(entry, "serve", lambda: pytest.fail("served"))
    with pytest.raises(SystemExit) as stop:
        entry.main([])
    err = capsys.readouterr().err
    assert stop.value.code == 1 and err.count("\n") == 1
    assert "CB_HOST is removed since 0.114.0" in err and config.JOIN_LINE in err and "CB_JOIN_URL" in err
    assert (value or "bus.example.org") not in err.replace("CB_HOST", "")


def test_cb_host_is_still_known_so_it_is_refused_not_warned_as_a_typo(monkeypatch):
    monkeypatch.setenv("CB_HOST", "bus.example.org")
    assert config.known("CB_HOST") and config.unknown_names() == []
    with pytest.raises(config.EnvRefused, match="CB_HOST is removed"):
        config.check()


def test_cb_settings_url_alone_is_read_one_more_release_with_a_notice(tmp_path):
    seen: list[str] = []
    state = boot({"CB_SETTINGS_URL": "https://console.example.org"}, tmp_path, transport=answering(seen))
    assert state.reason == "" and seen == ["https://console.example.org/settings/v1"]
    line = ("CB_SETTINGS_URL is read only until 0.115.0, which removes it: run the join line "
            "`/choirbus:join` shows (`/choirbus-join` in OpenCode and pi) in your own shell, or set CB_JOIN_URL (ADR-028)")
    assert line in hookapi.start_notes()
    assert not [n for n in hookapi.start_notes() if "no join URL" in n]


# --- the cross-review of #734 -----------------------------------------------------------------

def test_under_corral_a_mark_that_cannot_be_ruled_out_refuses_an_environment_tls_only(tmp_path, monkeypatch):
    """Without the read-only grant the mark cannot be read; a tls-only from a file an agent
    writes must not pass then."""
    monkeypatch.setenv("CORRAL_SANDBOX", "1")
    state = boot({"CB_SETTINGS_URL": "https://console.example.org", "CB_SETTINGS_FINGERPRINT": "tls-only",
                  "CORRAL_SANDBOX": "1"}, tmp_path, resolve=zone())
    assert state.reason.startswith("CB_SETTINGS_FINGERPRINT=tls-only is refused here.")
    assert "Why: whether the mark" in state.reason


def test_under_corral_a_join_directory_the_sandbox_can_write_is_refused(tmp_path, monkeypatch):
    joined()
    monkeypatch.setenv("CORRAL_SANDBOX", "1")
    state = boot({"CORRAL_SANDBOX": "1"}, tmp_path)  # the test's directory is writable
    assert "is writable from this sandbox, so an agent here could change the join" in state.reason
    assert hostsettings.gate()
    monkeypatch.setattr(os, "access", lambda path, mode: False)  # granted read-only
    assert boot({"CORRAL_SANDBOX": "1"}, tmp_path).reason == ""


def test_a_hand_set_owner_list_alone_stays_trusted_beside_the_joined_owner(tmp_path):
    joined()
    env = {"CB_OWNER": "alice,bob"}
    boot(env, tmp_path)
    assert env["CB_TRUSTED_HUMANS"] == "alice,bob"  # read as owners.py reads it, nobody lost


def test_a_tls_only_join_writes_the_file_before_the_mark_goes(monkeypatch):
    joined()
    assert joinfile.mark_path().exists()
    real_replace = os.replace

    def failing(src, dst):  # noqa: ANN001
        if str(dst).endswith("join.json"):
            raise OSError(28, "No space left on device")
        return real_replace(src, dst)
    monkeypatch.setattr(os, "replace", failing)
    with pytest.raises(OSError):
        joined(fingerprint="tls-only")
    assert joinfile.mark_path().exists()  # the old join keeps its mark
    assert [p.name for p in joinfile.directory().iterdir() if p.name.startswith(".")] == []


def test_the_command_says_what_the_yes_means():
    _, shown, _ = command(["join", URL], "yes\n")
    assert "take their login, NATS address and record keys from this console" in shown


class _Running:
    def state(self) -> login.LoginState:
        return login.LoginState("waiting", by="link", left=300,
                                link="https://id.example.org/device", code="WXYZ-ABCD")


@pytest.fixture
def waiting(monkeypatch):
    monkeypatch.setattr(login, "current", lambda: _Running())
    monkeypatch.setattr(stats, "_client_name", "")
    monkeypatch.delenv("CLAUDE_CODE_REMOTE", raising=False)


def test_bus_info_keeps_the_code_from_the_model_where_the_harness_shows_it(waiting):
    stats.set_client("claude-code")
    out = server.login_info(for_model=True)
    assert not {"link", "code", "tell_human"} & out.keys()
    assert out["shown"] == server.SHOWN_ELSEWHERE
    full = server.login_info()
    assert full["link"] and full["code"] == "WXYZ-ABCD"


@pytest.mark.parametrize("name", ["cursor", ""])
def test_bus_info_keeps_the_code_for_a_harness_that_has_no_other_way(waiting, name):
    stats.set_client(name)
    out = server.login_info(for_model=True)
    assert out["link"] and out["code"] == "WXYZ-ABCD" and out["tell_human"]
    assert "shown" not in out


def test_the_handshake_closes_the_gate_and_ends_a_waiting_login(tmp_path, monkeypatch):
    """RT-6.51 step 5: server._join_client runs at the MCP handshake (_note_client)."""
    stopped: list[bool] = []
    monkeypatch.setattr(login, "stop", lambda: stopped.append(True))
    boot({"CB_JOIN_URL": URL}, tmp_path)
    server._join_client("claude-code")
    assert hostsettings.gate() == "" and stopped == []
    server._join_client("cursor")
    assert "cursor hands them to the model" in hostsettings.gate() and stopped == [True]


@pytest.mark.parametrize("name,closed", [("claude-code", False), ("cursor", True)])
def test_a_join_by_the_urls_owner_starts_its_login_only_once_the_client_named_itself(
        tmp_path, monkeypatch, name, closed):
    """iykn's read of #784: no grant waits, and no hook hands its code on, before the handshake
    says whether the client keeps the code from the model."""
    import asyncio
    seen: list[str] = []
    monkeypatch.setattr(login, "start", lambda get_client: seen.append(hostsettings.gate()) or None)
    monkeypatch.setattr(server, "_client_named", False)
    monkeypatch.setattr(server, "_deferred_login", None)
    boot({"CB_JOIN_URL": URL}, tmp_path)

    async def run() -> None:
        task = server._start_login()
        assert task is not None
        await asyncio.sleep(0.2)
        assert seen == []  # not before the client named itself
        monkeypatch.setattr(server, "_client_named", True)  # as _name_client sets it
        monkeypatch.setattr(stats, "_client_name", name)
        server._join_client(name)
        await asyncio.wait_for(task, 2)
    asyncio.run(run())
    assert len(seen) == 1 and bool(seen[0]) is closed  # login.start reads a closed gate there


def test_a_join_with_a_preset_starts_its_login_at_once(tmp_path, monkeypatch):
    seen: list[bool] = []
    monkeypatch.setattr(login, "start", lambda get_client: seen.append(True) or None)
    boot({"CB_JOIN_URL": URL, "CB_RESPONSIBLE_HUMAN": "alice"}, tmp_path)
    assert server._start_login() is None and seen == [True]


@pytest.mark.parametrize("name", ["opencode", "pi"])
@pytest.mark.parametrize("report,shows", [(None, False), (True, True), (False, False)])
def test_opencode_and_pi_show_the_login_only_where_their_plugin_reports_a_ui(name, report, shows):
    """#788: `opencode run`, the desktop app, a cloud session and pi in print or RPC mode have no UI
    that shows the login; the plugin's report (POST /v1/client/ui) says which it is."""
    hostjoin.start({})
    if report is not None:
        hostjoin.ui_reported(report)
    assert hostjoin.keeps_code_out(name, {}) is shows


def test_the_handshake_leaves_opencode_undecided_until_its_plugin_reports(tmp_path):
    boot({"CB_JOIN_URL": URL}, tmp_path)
    assert hostjoin.awaits_ui("opencode")
    assert hostjoin.client_named("opencode", {}, final=False) == "" and hostsettings.gate() == ""
    hostjoin.ui_reported(True)
    assert not hostjoin.awaits_ui("opencode") and hostjoin.client_named("opencode", {}) == ""
    assert hostsettings.gate() == ""


def test_without_a_report_opencode_fails_closed_and_names_the_missing_ui(tmp_path):
    boot({"CB_JOIN_URL": URL}, tmp_path)
    reason = hostjoin.client_named("pi", {})
    assert "pi without a UI that shows the login (none reported)" in reason and hostsettings.gate() == reason


@pytest.mark.parametrize("report,closed", [(True, False), (None, True), (False, True)])
def test_the_deferred_login_waits_for_the_plugins_report(tmp_path, monkeypatch, report, closed):
    import asyncio
    seen: list[str] = []
    monkeypatch.setattr(login, "start", lambda get_client: seen.append(hostsettings.gate()) or None)
    monkeypatch.setattr(server, "_client_named", False)
    monkeypatch.setattr(server, "_deferred_login", None)
    monkeypatch.setattr(server, "UI_WAIT_SEC", 0.5)
    boot({"CB_JOIN_URL": URL}, tmp_path)

    async def run() -> None:
        task = server._start_login()
        monkeypatch.setattr(stats, "_client_name", "opencode")
        monkeypatch.setattr(server, "_client_named", True)
        server._join_client("opencode")
        assert hostsettings.gate() == ""  # undecided at the handshake
        await asyncio.sleep(0.2)
        assert seen == []  # still waiting for the report
        if report is not None:
            hostjoin.ui_reported(report)
        await asyncio.wait_for(task, 2)
    asyncio.run(run())
    assert len(seen) == 1 and bool(seen[0]) is closed


def test_bus_info_hands_opencode_the_code_until_a_ui_is_reported(waiting):
    hostjoin.start({})
    stats.set_client("opencode")
    assert server.login_info(for_model=True)["code"] == "WXYZ-ABCD"
    hostjoin.ui_reported(True)
    assert "code" not in server.login_info(for_model=True)


@pytest.mark.parametrize("body,status", [({"login_shown": True}, 200), ({"login_shown": False}, 200),
                                         ({"login_shown": "yes"}, 400), ({}, 400)])
def test_the_hook_api_takes_the_plugins_report(body, status):
    import asyncio
    hostjoin.start({})
    got, _ = asyncio.run(hookapi.client_ui(None, {}, body))  # type: ignore[arg-type]
    assert got == status
    if status == 200:
        assert hostjoin.keeps_code_out("opencode", {}) is body["login_shown"]


def test_a_late_false_after_the_decision_changes_nothing(tmp_path):
    """iykn's read of #791: decided open on a UI, a later `false` must not hand the code to the model
    under the URL's owner, nor reopen anything."""
    boot({"CB_JOIN_URL": URL}, tmp_path)
    hostjoin.ui_reported(True)
    assert hostjoin.client_named("pi", {}) == "" and hostsettings.gate() == ""
    hostjoin.ui_reported(False)
    assert hostjoin.keeps_code_out("pi", {}) and hostsettings.gate() == ""


def test_a_late_true_after_a_closed_decision_reopens_nothing(tmp_path):
    boot({"CB_JOIN_URL": URL}, tmp_path)
    reason = hostjoin.client_named("opencode", {})
    hostjoin.ui_reported(True)
    assert hostsettings.gate() == reason and not hostjoin.keeps_code_out("opencode", {})
