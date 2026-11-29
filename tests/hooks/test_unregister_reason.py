"""RT-6.1 step 7, RT-6.18 step 7: a postEnd that cannot unregister the bot says why, for each
credential, and names neither (docs/arc42/06-runtime-view.md)."""

from __future__ import annotations

import re

START = "adapters/corral/10-mm-session-start.sh"
STOP = "adapters/corral/90-mm-session-stop.sh"
TOKEN = "bot-token-for-tests"
SECRET = "reg-secret-for-tests"


def _session(run, sid: str, name: str = "mac-proj-eee555", token: str = TOKEN) -> None:
    d = run.state_dir
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{sid}.env").write_text(
        f"MM_REG_BOT_NAME={name}\nMM_BOT_USERNAME=agent-{name}\nMM_BOT_TOKEN={token}\n")


def test_a_bot_its_server_unregistered_is_gone_not_a_warning(mm, run):
    """RT-6.1 step 7, RT-6.18 step 7: the MCP server's exit work unregistered the
    bot, so the registrar and Mattermost reject its token (401 on the DELETE and
    on /users/me): postEnd says so, without a WARNING, and removes the file."""
    _session(run, "sess-gone", token="revoked-with-its-bot")
    r = run(STOP, CORRAL_SESSION_ID="sess-gone", CB_MM_BOT_TOKEN=None, MM_REG_SECRET=None)
    assert r.code == 0, r.stderr
    assert "mac-proj-eee555 unregistered already (by its MCP server)" in r.stderr, r.stderr
    assert "WARNING" not in r.stderr and "retry: " not in r.stderr, r.stderr
    assert not (run.state_dir / "sess-gone.env").exists()


def test_a_failing_registrar_keeps_the_warning_even_for_a_dead_token(mm, run):
    """RT-6.1 step 7: gone already needs the registrar's own 401 (or 404) for the
    token; a registrar that fails (502) proves nothing, whatever /users/me says."""
    _session(run, "sess-502", token="revoked-with-its-bot")
    mm.unregister_error = {"revoked-with-its-bot": (502, '{"message": "bad gateway"}')}
    r = run(STOP, CORRAL_SESSION_ID="sess-502", CB_MM_BOT_TOKEN=None, MM_REG_SECRET=None)
    assert "WARNING: could not unregister mac-proj-eee555: token: unregister failed http=502" in r.stderr, \
        r.stderr
    assert "unregistered already" not in r.stderr
    assert (run.state_dir / "sess-502.env").exists()


def test_a_live_token_the_registrar_refuses_keeps_the_warning(mm, run):
    """RT-6.1 step 7: the token still works on /users/me, so the bot is there and
    the failure is real (500): the WARNING stays, and the file for the retry."""
    _session(run, "sess-live")
    mm.unregister_error = {TOKEN: (500, '{"message": "registrar down"}')}
    r = run(STOP, CORRAL_SESSION_ID="sess-live", CB_MM_BOT_TOKEN=None, MM_REG_SECRET=None)
    assert "WARNING: could not unregister mac-proj-eee555" in r.stderr, r.stderr
    assert "unregistered already" not in r.stderr
    assert (run.state_dir / "sess-live.env").exists()


def test_a_failed_unregister_says_why_for_token_and_secret(mm, run):
    _session(run, "sess-why")
    # A JSON reason that echoes the credential (a proxy echoing headers) is
    # withheld; plain text is never shown, only the status.
    mm.unregister_error = {TOKEN: (500, '{"message": "upstream said: {auth}"}'),
                           SECRET: (403, "not your bot, {auth}")}
    r = run(STOP, CORRAL_SESSION_ID="sess-why", CB_MM_BOT_TOKEN=None, MM_REG_SECRET=SECRET)
    assert r.code == 0, r.stderr
    assert ("WARNING: could not unregister mac-proj-eee555: "
            "token: unregister failed http=500: (the answer is not shown: it holds the credential); "
            "secret: unregister failed http=403\n") in r.stderr, r.stderr
    assert "retry: " in r.stderr
    assert TOKEN not in r.stderr and SECRET not in r.stderr and "not your bot" not in r.stderr
    assert (run.state_dir / "sess-why.env").exists(), "kept for the retry"


def test_without_a_secret_the_reason_says_so(mm, run):
    _session(run, "sess-why2")
    mm.unregister_error = {TOKEN: (500, '{"message": "registrar down"}')}
    r = run(STOP, CORRAL_SESSION_ID="sess-why2", CB_MM_BOT_TOKEN=None, MM_REG_SECRET=None)
    assert ("could not unregister mac-proj-eee555: token: unregister failed http=500: "
            "registrar down; secret: no secret") in r.stderr, r.stderr
    assert TOKEN not in r.stderr


def test_the_secret_unregisters_when_the_token_fails(mm, run):
    _session(run, "sess-why3")
    mm.unregister_error = {TOKEN: (403, "no")}
    r = run(STOP, CORRAL_SESSION_ID="sess-why3", CB_MM_BOT_TOKEN=None, MM_REG_SECRET=SECRET)
    assert "unregistered mac-proj-eee555" in r.stderr and "WARNING" not in r.stderr, r.stderr
    assert not (run.state_dir / "sess-why3.env").exists()


def test_the_start_hook_says_why_it_could_not_unregister_again(mm, run):
    """RT-6.1 step 4 error handling: the project channel is missing, so the bot
    goes again; when that fails too, the log says why and its session file
    stays for postEnd and the sweep (RT-6.18 error handling)."""
    mm.missing.add("proj-gone")
    mm.unregister_error = {TOKEN: (500, '{"message": "registrar down"}'),
                           SECRET: (403, '{"error": "not yours"}')}
    r = run(START, CB_MM_BOT_TOKEN=None, CB_MM_BOT_USER_ID=None, CB_MM_TEAM_ID=None, CB_MM_CHANNEL_ID=None,
            CB_MM_TEAM="team", CB_MM_CHANNEL="agents", CORRAL_SESSION_ID="sess-cf",
            MM_REG_SECRET=SECRET, CB_MM_PROJECT_CHANNEL="proj-gone")
    assert r.code == 1, r.stderr
    assert re.search(r"WARNING: could not unregister [a-z0-9-]+ again: token: unregister failed "
                     r"http=500: registrar down; secret: unregister failed http=403: not yours; "
                     r"postEnd retries\n", r.stderr), r.stderr
    assert "unregistered" not in r.stderr
    assert TOKEN not in r.stderr + r.stdout and SECRET not in r.stderr + r.stdout
    assert (run.state_dir / "sess-cf.env").exists(), "kept: it holds the only token for the bot"
