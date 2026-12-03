"""The shared credential detector (#408): the patterns once, two uses —
`secret_lines` refuses a file's read by line number (RT-6.33, the cases of
#508 and #521 pinned in test_attach.py), `redact` replaces every credential
VALUE of a tool's error line (RT-6.11 step 1), and `http_gate` keeps the
HTTP parts' word gate for `server._http_cause` (#263)."""

import time

from mattermost_ai_agent_bus import secret_scan

# Fake credential shapes, built so no scanner takes the test data for a
# real one (the patterns need them whole; none is a real credential).
_JWT = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc123def456'
_KEY_BLOCK = '-----BEGIN PRIVATE KEY-----'


def test_a_message_that_names_a_setting_reads_whole() -> None:
    """The issue's two (#408): a word that names a setting is not a value —
    the old gate hid both and cost an hour; prose passes too."""
    for text in ("bot token required (session_start or CB_MM_BOT_TOKEN)",
                 "MM_REG_SECRET is required for session_start",
                 "the design of the page uses a token bucket",
                 "auth: none", "cookie: chocolate chip"):
        assert secret_scan.redact(text) == text, text


def test_each_value_shape_is_redacted_with_the_rest_readable() -> None:
    """A credential VALUE becomes `[redacted]`, the variable name stays
    visible (#408's plan): an assignment's value, a JSON value, a bearer's
    or basic's body, a quoted value, a hyphenated name's value, a userinfo
    with a password part, a key block, a JWT, an AWS key id, a GitHub
    token, a Slack token, an NKey seed, a `.netrc` line."""
    got = secret_scan.redact("posting failed token=SECRETSECRET")
    assert got == "posting failed token=[redacted]", got
    got = secret_scan.redact('{"password": "hunter2"}')
    assert got == '{"password": "[redacted]"}', got
    got = secret_scan.redact("Authorization: Bearer abcdef")
    assert got == "Authorization: [redacted]", got
    got = secret_scan.redact("Basic dXNlcjpwYXNz")
    assert got == "Basic [redacted]", got
    got = secret_scan.redact("invalid password 'hunter2'")
    assert got == "invalid password [redacted]", got
    got = secret_scan.redact("X-Enrollment-Secret abc123")
    assert got == "X-Enrollment-Secret [redacted]", got  # the name stays visible
    got = secret_scan.redact("go to https://bob:hunter2@example.com/x")
    assert "hunter2" not in got and got.endswith("@example.com/x"), got
    got = secret_scan.redact("ssh://git@host/x.git")
    assert got == "ssh://git@host/x.git", got  # fcae45's note: a bare user name
    # a 20+ run is the kept rule (#441), a URL's long path included: redacted,
    # where the old gate hid the whole message
    got = secret_scan.redact("clone ssh://git@host/" + "a" * 30 + "/x.git")
    assert "[redacted]" in got and "a" * 30 not in got, got
    assert secret_scan.redact(_KEY_BLOCK) == "[redacted]", "a key block"
    for token in (_JWT, "AKIA" + "A" * 16, "ghp_" + "x" * 36, "xoxb-" + "y" * 12):
        got = secret_scan.redact(f"failed with {token}")
        assert "[redacted]" in got and token not in got, (token, got)
    assert secret_scan.redact("password hunter2") == "[redacted]", "a .netrc line"
    assert secret_scan.redact("SU" + "A" * 54) == "[redacted]", "an NKey seed"


def test_a_line_too_long_to_judge_is_none_never_a_guess() -> None:
    """The fail-closed rule, one bound for both uses (#408's plan, #508's
    third read, 2): over SCAN_LINE_MAX bytes the answer is None, so the
    caller hides the whole message as before."""
    assert secret_scan.redact("x" * (secret_scan.SCAN_LINE_MAX + 1)) is None
    assert secret_scan.redact("ok\n" + "y" * (secret_scan.SCAN_LINE_MAX + 100)) is None


def test_an_id_is_no_credential_the_run_rule_with_its_exceptions() -> None:
    """#429 point 2 and #441's review, kept: a NATS name always shows, a
    26-character id shows where an id-naming word is in front (tokens=True,
    a NotFound) and is redacted without one or with tokens=False (an HTTP
    cause's parts show no id)."""
    mm = "9qftuuwr6tdm5gzfjjx3x1wu6r"
    nats = "nats-zaw46q5xueykrszja7mp3tu47"
    assert secret_scan.redact(f"the agent {nats} is gone") == f"the agent {nats} is gone"
    assert secret_scan.redact(f"post {mm}", tokens=True) == f"post {mm}"
    got = secret_scan.redact(f"login failed for {mm}", tokens=True)
    assert "[redacted]" in got and mm not in got, got
    got = secret_scan.redact(f"post {mm}", tokens=False)
    assert "[redacted]" in got and mm not in got, got


def test_secret_lines_numbers_the_lines_never_the_content() -> None:
    """RT-6.33, #474's file scan (the spec's cases live in test_attach.py):
    the line numbers of what looks like a credential, an overlong line
    refused as unscannable, never passed; the pinned false positives pass."""
    assert secret_scan.secret_lines("hello\ntoken = ghp_" + "x" * 36 + "\n") == [2]
    assert secret_scan.secret_lines("machine example.com\npassword hunter2\n") == [2]
    assert secret_scan.secret_lines("auth: none\ncookie: chocolate chip\n") == []
    assert secret_scan.secret_lines("ok\n" + "z" * (secret_scan.SCAN_LINE_MAX + 100)) == [2]


def test_the_http_gate_keeps_the_word_rule_and_takes_values_too() -> None:
    """`server._http_cause`'s gate, unchanged by #408 (#263): a word that
    names one hides the pretty line, and so does any value findings takes
    (a token in a path, also URL-encoded)."""
    assert secret_scan.http_gate("Unauthorized")
    assert secret_scan.http_gate("/api/v4/hooks/abcdefghijklmnopqrstuvwx", tokens=False)
    assert not secret_scan.http_gate("post failed with 403", tokens=False)
    assert not secret_scan.http_gate("the thread is gone", tokens=False)


def test_the_scan_stays_linear_on_a_huge_text() -> None:
    """The quadratic lesson of #508 (the crown's delta read, 1: the
    case-insensitive scheme match restarted at every character): every
    pattern anchored, the same text costs one pass — and a single huge
    line is refused by its length before any pattern runs."""
    lines = ("a" * 100 + "\n") * 20_000  # 2 MB of plain lines
    t0 = time.monotonic()
    assert secret_scan.secret_lines(lines) == []
    # redact's run rule takes a 20+ run (the error side's rule, #441), so
    # its huge text is short lines: 200k of them, also 2 MB
    short = ("a" * 10 + "\n") * 200_000
    assert secret_scan.redact(short) == short
    huge = "a" * 1_000_000
    t1 = time.monotonic()
    assert secret_scan.redact(huge) is None
    took = max(time.monotonic() - t0, time.monotonic() - t1)
    assert took < 5, f"the scan took {took:.1f}s on a huge text"
