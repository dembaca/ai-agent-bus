"""Shared test setup."""

import os

import pytest

from choirbus import config

# Every variable from_env() reads. Tests must not inherit these from the shell:
# under a host-managed session the real ones are present, which silently changed
# what from_env() returned and made assertions pass or fail by accident.
_BUS_ENV = (
    "MM_CHAT_URL",
    "MATTERMOST_URL",
    "MM_REGISTER_URL",
    "MM_REG_SECRET",
    "MM_BOT_TOKEN",
    "MATTERMOST_TOKEN",
    "MM_REG_BOT_NAME",
    "MM_BOT_USERNAME",
    "MM_AGENT_PREFIX",
    "MM_BOT_USER_ID",
    "MM_BOT_ATTESTATION",
    "MM_REGISTRAR_KEYS",
    # The trusted humans: gate.active reads them (RT-6.16, ADR-016).
    "MM_TRUSTED_HUMANS",
    "MM_TRUSTED_HUMAN_USER_IDS",
    "MM_OWNER",
    "MM_OWNER_USER_ID",
    "MM_PROPS_PREFIX",
    "MM_TEAM",
    "MM_TEAM_ID",
    "MM_CHANNEL",
    "MM_CHANNEL_ID",
    "MM_PROJECT_CHANNEL",
    "MM_PROJECT_CHANNEL_ID",
    "MM_BUS_ENDPOINT",
    "MM_BUS_MCP_ENDPOINT",
    "MM_BUS_KEY",
    "MM_BUS_UNAVAILABLE",
    "MM_WORKSPACE",
    "MM_LOGIN_ISSUER",
    "MM_LOGIN_CLIENT_ID",
    "MM_LOGIN_NKEY",
    "MM_NATS_HOMES",
    "MM_NATS_URL",
    "MM_NATS_CA_FILE",
    "MM_NATS_MEMORY",
    "CORRAL_SANDBOX",
    "CORRAL_AGENT",
)
# And every name of every renamed setting, new and old (docs/env-names.md): a
# host-managed shell carries the real ones under either name.
_BUS_ENV += tuple(n for new in config.RENAMED for n in config.spellings(new) if n not in _BUS_ENV)
# Run inside a corral sandbox, the tests would inherit its markers before any
# fixture runs, when the server module reads them at import: it would refuse
# self-registration (RT-6.18). CI has none; locally they go, too.
for _name in ("CORRAL_SANDBOX", "MM_BUS_MCP_ENDPOINT", "MM_BUS_ENDPOINT", "MM_BUS_KEY",
              "CB_BUS_MCP_ENDPOINT", "CB_BUS_ENDPOINT", "CB_BUS_KEY"):
    os.environ.pop(_name, None)


# The harness session ids the server's session tie reads (session_file.session_tie,
# #477): a test run inside a Claude Code, OpenCode or pi session inherits the real
# one, and the server it starts then serves that session and refuses the test's
# header-less calls (#491). None of them may reach a test; a test that needs one
# sets it itself.
_HARNESS_SESSION_ENV = ("CLAUDE_CODE_SESSION_ID", "OPENCODE_SESSION_ID", "PI_SESSION_ID")


@pytest.fixture(autouse=True)
def _no_harness_session(monkeypatch):
    """No test inherits the session id of the harness it runs in (#491)."""
    for name in _HARNESS_SESSION_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _isolate_bus_env(monkeypatch, tmp_path, request):
    """Start every test from a clean bus environment and a private state dir."""
    for name in _BUS_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    # And a HOME of its own: a test that hands a store an environment without XDG_STATE_HOME
    # (or reads ~ itself) must never reach the real home, which every session of this host
    # shares (#356: twice a keystore test or check wrote the real login store).
    # Beside the test's own directory, not in it: a workspace above the home is too broad
    # (session_file.too_broad), and tests use tmp_path as their workspace.
    home = tmp_path.parent / f"{tmp_path.name}.home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    # Each test sees the "can go" warning of an old name afresh.
    monkeypatch.setattr(config, "_warned", set())
    # Only the host process of a keyless session sets it (RT-6.18).
    from choirbus import session_file

    # The kept state's key and its lock (RT-6.2 step 9) are per process: none per test.
    monkeypatch.setattr(session_file, "_nats_name", None)
    monkeypatch.setattr(session_file, "_key_fds", {})
    monkeypatch.setattr(session_file, "_refused", "")
    monkeypatch.setattr(session_file, "_tie_fd", None)
    monkeypatch.setattr(session_file, "_tie_refused", "")
    monkeypatch.setattr(session_file, "_claims", set())
    monkeypatch.setattr(session_file, "_stranded", [])
    monkeypatch.setattr(session_file, "_mirrors", {})
    monkeypatch.setattr(session_file, "_key_listener", None)
    # RT-6.6 step 5: the thread records, failed reads and roster of another test.
    from choirbus import gate as _gate

    monkeypatch.setattr(_gate, "_roots", {})
    monkeypatch.setattr(_gate, "_failed", {})
    monkeypatch.setattr(_gate, "_reach", None)
    # The login's store (keystore.default(), #154): a file in the test's own
    # directory, never the real keychain; test_keystore resets it to test the choice.
    from choirbus import keystore as _keystore

    monkeypatch.setattr(_keystore, "_chosen", _keystore.HostFile(tmp_path / "login-store"))
    monkeypatch.setattr(_keystore, "_chosen_info", None)
    monkeypatch.setattr(_keystore, "_file_warned", False)
    # The old login's removal (#356) at a store's choice: never in a test, which could reach the
    # real keychain's items of the old service; test_state_names calls the real one with fakes.
    monkeypatch.setattr(_keystore, "remove_old_login", lambda *a, **k: True)
    # The served settings of this start (RT-6.48): none, the gate open, in every test.
    from choirbus import hostsettings as _hostsettings

    # The fingerprint's TXT lookup and the host's join directory (ADR-028): no test reaches
    # the real DNS or the real ~/.config/choirbus; a test that needs them hands in its own.
    from choirbus import dnsfp as _dnsfp
    from choirbus import joinfile as _joinfile

    def _no_dns(name: str, timeout: float) -> list[bytes]:
        raise _dnsfp.LookupFailed("no DNS in tests")

    monkeypatch.setattr(_dnsfp, "_resolve", _no_dns)
    monkeypatch.setattr(_joinfile, "_home", lambda: str(home))
    # This start's join (RT-6.51): none, in every test.
    from choirbus import hostjoin as _hostjoin

    monkeypatch.setattr(_hostjoin, "_state", _hostjoin.State())

    monkeypatch.setattr(_hostsettings, "_state", _hostsettings.State())
    monkeypatch.setattr(_hostsettings, "LOOKUP_PAUSES", (0.0, 0.0))  # no waiting between tries
    # What failed at this start (#825): none, and its file lies in the test's own state dir.
    from choirbus import startstage as _startstage

    monkeypatch.setattr(_startstage, "_entries", {})
    # The NATS link tag a started port registers for the status (RT-6.37).
    from choirbus import lease as _lease

    monkeypatch.setattr(_lease, "_nats_link", None)
    # The home over NATS and its NATS side that compose registers (RT-6.38).
    monkeypatch.setattr(_lease, "_nats_home", "")
    monkeypatch.setattr(_lease, "_nats_source", None)
    monkeypatch.setattr(_lease, "_nats_why", "")
    monkeypatch.setattr(_lease, "_nats_warned", set())
    monkeypatch.setattr(_lease, "_nats_yielded", False)
    monkeypatch.setattr(_lease, "_nats_mine_at", 0.0)  # the bound of an unknown view (#539)
    monkeypatch.setattr(_lease, "_nats_mine_mono", 0.0)
    monkeypatch.setattr(_lease, "_nats_other_seen", False)
    from choirbus import crownlog as _crownlog

    monkeypatch.setattr(_crownlog, "_explained", True)  # no crown held in the log at a test's start
    monkeypatch.setattr(_crownlog, "_last_lost", "")
    # ADR-007 amendment 2 points 2 and 3 (#539): the moves this server saw and has to tell.
    from choirbus import crownmove as _crownmove

    for _name in ("_seen", "_came_from", "_went_to"):
        monkeypatch.setattr(_crownmove, _name, None)
    monkeypatch.setattr(_crownmove, "_left", False)
    monkeypatch.setattr(_crownmove, "sink", lambda text, fields: None)
    monkeypatch.setattr(_lease, "_to_tell", [])
    monkeypatch.setattr(_lease, "_hand", None)
    monkeypatch.setattr(_lease, "_hand_watched", 0.0)
    monkeypatch.setattr(_crownmove, "_went_at", 0.0)
    # The crown's handover over NATS (RT-6.38 step 12): the named agent, the step-asides done.
    monkeypatch.setattr(_lease, "_handover_to", None)
    monkeypatch.setattr(_lease, "_stepped_aside", set())
    # Plan B piece 9: the status the presence states, and the warning about piece 2.
    monkeypatch.setattr(_lease, "_shown", None)
    monkeypatch.setattr(_lease, "_mirror_warned", set())
    # What the attestation code remembers per process (RT-6.24).
    from choirbus import askroute, attest, debug, lease, life, mandate, owners, receipt, usage

    attest._started.clear()
    debug.reset()  # the debug record read and the events seen (RT-6.31)
    usage.reset()  # the last usage report of the session (ADR-008)
    life.reset()  # the agent's last sign (ADR-007 amendment step 1)
    # ADR-007 phase E: receipts owed and watched, the holder seen, a takeover.
    receipt.reset()
    monkeypatch.setattr(receipt, "pushes", lambda: False)
    askroute._receipt_looked.clear()
    for name, value in (("_holder_id", ""), ("_holder_name", ""), ("_holder_marked", False),
                        ("_took_from", ""), ("_crown_since", 0.0), ("_ousted", None)):
        monkeypatch.setattr(lease, name, value)
    owners._noted.clear()
    owners.reset()  # the last owners read, held for OWNER_GRACE_SEC (RT-6.16)
    # The bus line each home's header was last checked for (RT-6.6 step 7), and
    # what the ask-mode reader keeps per process (RT-6.25).
    monkeypatch.setattr(lease, "_header_line", {})
    # the custom emoji's lookup, the console link's and the old bridge's logged once (#541)
    for name, value in (("_emoji_found", False), ("_emoji_looked", 0.0), ("_link_logged", ""),
                        ("_old_bridge_logged", False)):
        monkeypatch.setattr(lease, name, value)
    monkeypatch.setattr(lease, "_bridge_took", {})
    monkeypatch.delenv("CB_SETTINGS_URL", raising=False)
    # The home crown_held compares CROWN_HOME with (ADR-002, #258).
    monkeypatch.setattr(lease, "_home", [""])
    askroute._looked.clear()
    askroute._fetched.clear()
    # What the mandate reader keeps per process (RT-6.26).
    for kept in (mandate._reads, mandate._fetched, mandate._judged, mandate._noted, mandate._crowns):
        kept.clear()
    # The version segment of the status text (RT-6.30) only where a test asks
    # for it (test_release.py): the others compare whole status texts.
    from choirbus import release

    if "release_segment" not in request.keywords:
        monkeypatch.setattr(release, "segment", lambda: "")
    # What wire_nats hands this process (RT-6.43): the NATS publishers, the STATS lines kept.
    from choirbus import asks as _asks, stats as _stats

    monkeypatch.setattr(_stats, "nats_publish", None)
    monkeypatch.setattr(_stats, "_unpublished", [])
    monkeypatch.setattr(_stats, "_final", None)
    monkeypatch.setattr(_asks, "on_change", None)
    # The theft warnings a teller queued (RT-6.34): per process, so per test.
    from choirbus import login_notice as _login_notice

    _login_notice.theft_reset()
    # The running login and the phase of the NATS bus's start (RT-6.34 steps 9-11, #527 row 9):
    # a test's waiting grant must not refuse the next test's posts.
    from choirbus import login as _login, server as _server

    monkeypatch.setattr(_login, "_current", None)
    monkeypatch.setattr(_login, "_task", None)
    monkeypatch.setattr(_server, "_nats_phase", "")
    monkeypatch.setattr(_server, "_bus_since", None)  # the card's `since` (#367): per process
    yield
    # monkeypatch restores the real environment itself; session_start also writes
    # into os.environ, so make sure nothing leaks into the next test.
    for name in _BUS_ENV:
        os.environ.pop(name, None)


# The real nats-server rig of test_natsbus.py, for the tests of the NATS adapter too
# (test_nats_port.py); skipped without CB_TEST_NATS=1.
from test_natsbus import rig  # noqa: E402, F401
