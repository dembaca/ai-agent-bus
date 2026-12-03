"""#408: one detector for credential-shaped values (secret_scan): a tool's error line keeps its
words and loses only the value (RT-6.11 step 1); a text it cannot judge is hidden whole.
The values below are made up and built at runtime, so no file of the repo holds a
credential-shaped string."""

from __future__ import annotations

import time

import pytest

from mattermost_ai_agent_bus import secret_scan
from mattermost_ai_agent_bus import server as srv

R = secret_scan.REDACTED
_PK = "PRIVATE" + " KEY"
_FAKE_JWT = ".".join(["ey" + "J" * 12, "ey" + "Q" * 20, "s" * 24])
_FAKE_SEED = "SU" + "A" * 56
_FAKE_AWS = "AKIA" + "Z" * 16
_KEY_BLOCK = ("-----" + "BEGIN " + "OPENSSH " + _PK + "----- " + "b3Bl" * 6 + " " + "-----" + "END " + "OPENSSH " + _PK + "-----")
_PGP_BLOCK = ("-----" + "BEGIN " + "PGP " + _PK + " BLOCK----- " + "lQOY" * 2 + " " + "-----" + "END " + "PGP " + _PK + " BLOCK-----")

# (text, the value that must go): each redacted in place, the rest readable
VALUES = [
    ("posting failed token=SECRETSECRET", "SECRETSECRET"),
    ('{"token": "abc123xyz"}', "abc123xyz"),
    ('{"password":"hunter2"}', "hunter2"),
    ("nats://bot:hunter2@host:4222", "bot:hunter2"),
    ("api_key=abcdefgh", "abcdefgh"),
    ("Bearer abcdef", "abcdef"),
    ("Authorization: Basic " + "dXNl" * 3, "dXNl" * 3),
    ("passwd=hunter22", "hunter22"),
    ("credentials=a:b1234567", "a:b1234567"),
    ("session_id=abcdefgh", "abcdefgh"),
    ("sig=abcdefgh", "abcdefgh"),
    ("invalid password 'hunter2'", "hunter2"),
    ("X-Enrollment-Secret abc123", "abc123"),
    ("MM_REG_SECRET=s3cr3t-Value was refused", "s3cr3t-Value"),
    ("machine example.org login bob password pw", "pw"),
    ("jwt " + _FAKE_JWT, _FAKE_JWT),
    ("aws " + _FAKE_AWS + " used", _FAKE_AWS),
    ("gh ghp_" + "a1B2" * 9 + " used", "ghp_" + "a1B2" * 9),
    ("pat github_pat_" + "x1Y2" * 10, "github_pat_" + "x1Y2" * 10),
    ("slack xoxb-" + "1234567890-abcdefghij", "xoxb-" + "1234567890-abcdefghij"),
    ("api sk-" + "Q9w8" * 6, "sk-" + "Q9w8" * 6),
    ("seed " + _FAKE_SEED + " in it", _FAKE_SEED),
    (_KEY_BLOCK + " x", "b3Bl" * 6),
    ("key " + _PGP_BLOCK + " pasted", "lQOY" * 2),
    ("login failed for " + "z" * 26, "z" * 26),   # a bare 26-character run: a bot token's shape
    ("a key " + "A1b2C3d4" * 4, "A1b2C3d4" * 4),
]

# readable whole: names, states, prose, ids
WHOLE = [
    "bot token required (session_start or CB_MM_BOT_TOKEN)",   # the issue's two messages
    "MM_REG_SECRET is required for session_start",
    "CB_BRIDGE_MM_ADMIN_TOKEN_FILE is unset",
    "auth: none", "token: expired", "cookie: chocolate chip", "the design of the page",
    "the key was rotated", "session started for the agent", "post failed with 403",
    "see /usr/local/share/mm-agent-bus/state/file.env",
    "the agent nats-zaw46q5xueykrszja7mp3tu47 is gone",
]


@pytest.mark.parametrize(("text", "value"), VALUES, ids=[f"v{i}" for i in range(len(VALUES))])
def test_a_credential_value_is_redacted_in_place(text: str, value: str) -> None:
    got = secret_scan.redact(text)
    assert got is not None and value not in got and R in got, (text, got)
    assert got.replace(R, "").strip() != "", got


@pytest.mark.parametrize("text", WHOLE)
def test_names_states_prose_and_ids_stay_whole(text: str) -> None:
    assert secret_scan.redact(text) == text


def test_the_tool_error_line_keeps_its_words_and_loses_the_value() -> None:
    """#408: the issue's two messages reach the agent whole; a value is redacted in place."""
    for text in WHOLE[:2]:
        assert srv._cause_text(RuntimeError(text)) == f"RuntimeError: {text}"
    assert srv._cause_text(RuntimeError("MM_REG_SECRET=s3cr3t-Value was refused")) == (
        f"RuntimeError: MM_REG_SECRET={R} was refused")


def test_a_text_that_cannot_be_judged_is_hidden_whole() -> None:
    """A line over MAX_LINE is not judged: redact gives None, secret_lines names it."""
    long = "x" * (secret_scan.MAX_LINE + 1)
    assert secret_scan.redact(long) is None and secret_scan.findings(long) is None
    assert secret_scan.secret_lines("ok\n" + long + "\nfine") == [2]
    assert secret_scan.secret_lines("a\npassword=hunter2\nb") == [2]


def test_a_named_id_in_a_not_found_is_shown() -> None:
    """#429, #441: a NotFound's post id is an id; the same bare run anywhere else is a token."""
    not_found = type("NotFound", (Exception,), {})
    assert srv._cause_text(not_found("post " + "q" * 26)) == "NotFound: post " + "q" * 26
    assert "q" * 26 not in srv._cause_text(not_found("q" * 26))
    assert "q" * 26 not in srv._cause_text(RuntimeError("post " + "q" * 26))


@pytest.mark.parametrize("line", [
    "a" * secret_scan.MAX_LINE,
    "a." * (secret_scan.MAX_LINE // 2),
    "x://" * (secret_scan.MAX_LINE // 4),
    "token" * (secret_scan.MAX_LINE // 5),
    "password=" * (secret_scan.MAX_LINE // 9),
    ("ab" * 20 + " ") * (secret_scan.MAX_LINE // 41),
], ids=["one-run", "dotted", "schemes", "key-words", "assignments", "words"])
def test_a_long_pathological_text_is_judged_in_linear_time(line: str) -> None:
    """#508's lesson (a quadratic userinfo pattern held the GIL for minutes): 256 lines at the
    bound, each a worst case for one pattern, are judged within two seconds; a 10 MiB line is
    refused at once."""
    text = "\n".join([line] * 256)
    started = time.perf_counter()
    secret_scan.secret_lines(text)
    assert time.perf_counter() - started < 2.0
    started = time.perf_counter()
    assert secret_scan.findings("y" * (10 * 1024 * 1024)) is None
    assert time.perf_counter() - started < 1.0


def test_a_git_remote_passes_and_a_token_as_the_user_does_not() -> None:
    """fcae45's note on #521: `git` alone as the userinfo is a remote's (`git remote -v`), not a
    credential; any other userinfo, a token among them, is redacted."""
    remote = "origin ssh://" + "git" + "@github.com/org/repo.git (fetch)"
    assert secret_scan.redact(remote) == remote and secret_scan.secret_lines(remote) == []
    assert secret_scan.redact("ssh://deploy:t0ken@host/x") == f"ssh://{R}@host/x"


@pytest.mark.parametrize(("line", "found"), [
    ("login alice", True), ("  password s3cret", True), ("default login anonymous password x", True),
    ("machine example.org login bob password pw", True),
    ("Default timeout is 30 seconds.", False), ("Login page shows the roster after the redirect.", False),
    ("Password rotation is done by the operator.", False),
])
def test_a_netrc_line_is_found_and_a_sentence_is_not(line: str, found: bool) -> None:
    """#521's two-token .netrc rule, now in the one detector: a line on its own is two tokens;
    inline, the machine/account/macdef/default word carries it; a sentence passes."""
    assert bool(secret_scan.secret_lines(line)) is found


def test_a_file_scan_leaves_out_the_long_run_rule() -> None:
    """A file's hashes, slugs and embedded data are no credential by length alone (#521's tests:
    10 MiB of plain lines attach), while an error line still loses such a run."""
    for line in ("x" * 4000, "sha256 " + "0123456789abcdef" * 4, "a risk-based-authentication-model"):
        assert secret_scan.secret_lines(line) == [], line
    assert secret_scan.redact("x" * 40) == R


# fcae45's read of #530: the error line and the file each by their own rule, both directions.
ERROR_LEAKS = [  # (text, the value that must go)
    ("invalid password 'hunter'", "hunter"), ("password: hunter rejected by host", "hunter"),
    ('{"password": "three word pass"}', "three word pass"), ('password="with some blanks"', "with some blanks"),
    ("auth=abcdef", "abcdef"), ("x-auth: abcdef", "abcdef"), ("Cookie: sid=abcdef", "abcdef"),
    ("SECRET_KEY=abc", "=abc"), ('{"refresh_token": "abc"}', '"abc"'), ("apiKey=abcdefgh", "abcdefgh"),
]
ERROR_WHOLE = ["exit code 1", "exit code: 1", "HTTP status code 500", "missing key: channel_id", "assigned: 3",
               "author: alice", "keyword: value", "monkey: banana"]
FILE_PASSES = ["keyword: value", "monkey: banana", "exit code: 1", '"code": 200', "status_code: 404", "key: name",
               "design: v2", "auth: none", "cookie: chocolate chip"]
FILE_CAUGHT = ["authorization: abcdef", "mm_auth=abcdef", "password: two words", '"password": "two words"']


@pytest.mark.parametrize(("text", "value"), ERROR_LEAKS, ids=[f"e{i}" for i in range(len(ERROR_LEAKS))])
def test_an_error_lines_lower_case_or_quoted_secret_goes(text: str, value: str) -> None:
    got = secret_scan.redact(text)
    assert got is not None and value not in got and R in got, (text, got)


@pytest.mark.parametrize("text", ERROR_WHOLE)
def test_an_ordinary_error_line_keeps_its_value(text: str) -> None:
    assert secret_scan.redact(text) == text


@pytest.mark.parametrize("line", FILE_PASSES)
def test_an_ordinary_file_line_passes(line: str) -> None:
    assert secret_scan.secret_lines(line) == []


@pytest.mark.parametrize("line", FILE_CAUGHT)
def test_a_files_assignment_is_caught_with_any_value(line: str) -> None:
    """#521's rule for a file, kept whole: its key list and any value."""
    assert secret_scan.secret_lines(line) == [1]


def test_an_http_part_too_long_to_judge_is_gated() -> None:
    """fcae45: `findings` answers None over MAX_LINE; the HTTP gate must close on it."""
    assert secret_scan.http_gate("/hooks/" + "q" * 26)
    assert secret_scan.http_gate("/x/" + "a" * (secret_scan.MAX_LINE + 10))
    assert not secret_scan.http_gate("/api/v4/posts")
