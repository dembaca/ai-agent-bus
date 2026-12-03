"""#408: one detector for credential-shaped values (secret_scan): a tool's error line keeps its
words and loses only the value (RT-6.11 step 1); a text it cannot judge is hidden whole.
The values below are made up and built at runtime, so no file of the repo holds a
credential-shaped string."""

from __future__ import annotations

import re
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
    "auth: none", "token: expired", "the design of the page", "post failed with 403",
    "see /usr/local/share/mm-agent-bus/state/file.env",
    "the agent nats-zaw46q5xueykrszja7mp3tu47 is gone",
]


def _no_part(got: str | None, value: str) -> bool:
    """No part of `value` survives: the text is hidden (None), or every word of the value is gone
    and the line says where it was."""
    return got is None or (R in got and not any(
        re.search(rf"(?<![A-Za-z0-9]){re.escape(w)}(?![A-Za-z0-9])", got) for w in value.split() if len(w) > 2))


@pytest.mark.parametrize(("text", "value"), VALUES, ids=[f"v{i}" for i in range(len(VALUES))])
def test_a_credential_value_is_redacted_in_place(text: str, value: str) -> None:
    got = secret_scan.redact(text)
    assert _no_part(got, value), (text, got)


@pytest.mark.parametrize("text", WHOLE)
def test_names_states_prose_and_ids_stay_whole(text: str) -> None:
    assert secret_scan.redact(text) == text


def test_the_tool_error_line_keeps_its_words_and_loses_the_value() -> None:
    """#408: the issue's two messages reach the agent whole; a value is redacted in place."""
    for text in WHOLE[:2]:
        assert srv._cause_text(RuntimeError(text)) == f"RuntimeError: {text}"
    assert srv._cause_text(RuntimeError("MM_REG_SECRET=s3cr3t-Value")) == f"RuntimeError: {R}"
    # a state after the redacted value reads; anything else after it hides the line (fail closed)
    assert srv._cause_text(RuntimeError("MM_REG_SECRET=s3cr3t-Value was refused")) == f"RuntimeError: {R}"
    assert srv._cause_text(RuntimeError("MM_REG_SECRET=s3cr3t-Value for host x")) == f"RuntimeError: {R}"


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
ERROR_WHOLE = ["exit code 1", "exit code: 1", "HTTP status code 500", "assigned: 3",
               "author: alice", "keyword: value", "monkey: banana"]
FILE_PASSES = ["keyword: value", "monkey: banana", "exit code: 1", '"code": 200', "status_code: 404", "key: name",
               "design: v2", "auth: none", "cookie: chocolate chip"]
FILE_CAUGHT = ["authorization: abcdef", "mm_auth=abcdef", "password: two words", '"password": "two words"',
               "password:    hunter2", "password:\u00a0hunter2", "token\t=\thunter2"]  # H6: aligned blanks


@pytest.mark.parametrize(("text", "value"), ERROR_LEAKS, ids=[f"e{i}" for i in range(len(ERROR_LEAKS))])
def test_an_error_lines_lower_case_or_quoted_secret_goes(text: str, value: str) -> None:
    got = secret_scan.redact(text)
    assert _no_part(got, value), (text, got)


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


# The crown's read of #530: each made-up value that leaked at a79d9fdb; no part may survive, the
# line redacted or hidden whole (fail closed).
LEAKED = [
    ("password=swordfish for user bob", "swordfish"), ("passphrase: correct horse battery staple",
                                                       "correct horse battery staple"),
    ('password="my secret phrase 9"', "my secret phrase 9"), ("invalid password 'swordfish'", "swordfish"),
    ("password is hunter2", "hunter2"), ("auth=abcdef", "abcdef"), ("Authorization: hunter2", "hunter2"),
    ("Cookie: sid=abcdef", "abcdef"), ("mm_auth=abcdef", "abcdef"), ("password=abc,def123", "abc,def123"),
    ("https://bob:p@ss12@host/x", "p@ss12"), ('{\\"token\\": \\"hunter2\\"}', "hunter2"),
    ("('password', 'hunter2')", "hunter2"), ("password => 'xsecret'", "xsecret"), ("password := hunter2", "hunter2"),
    ("password == hunter2", "hunter2"), ("key_AKIA" + "Z" * 16, "Z" * 16), ("x_xoxb-1234567890-abc", "1234567890"),
    ("cookie: chocolate chip", "chocolate"),
]


@pytest.mark.parametrize(("text", "value"), LEAKED, ids=[f"l{i}" for i in range(len(LEAKED))])
def test_no_part_of_a_value_survives(text: str, value: str) -> None:
    assert _no_part(secret_scan.redact(text), value), text


def test_a_key_blocks_body_goes_whatever_lies_between() -> None:
    """M3: a `Comment:` line or quotes inside the block end nothing; the block goes to its END."""
    block = ("-----" + "BEGIN OPENSSH " + "PRIVATE" + " KEY-----\nComment: \"me\"\n" + "b3Bl" * 4
             + "\n-----" + "END OPENSSH " + "PRIVATE" + " KEY----- after")
    got = secret_scan.redact(block)
    assert got is None or ("b3Bl" not in got and "Comment" not in got)


@pytest.mark.parametrize(("text", "shown"), [
    ("session_start failed: no home channel", "session_start failed: no home channel"),
    ("MM_REG_SECRET is required for session_start", "MM_REG_SECRET is required for session_start"),
    ("session_id=abcdef", R), ("MM_REG_SECRET=abcdef", R),  # the stem's word goes with its value
])
def test_the_bus_names_with_a_key_word_are_names(text: str, shown: str) -> None:
    """fcae45's four rows: a name that holds a key word reads whole; a value after it goes."""
    assert secret_scan.redact(text) == shown


def test_a_long_cause_is_judged_whole_not_cut_first() -> None:
    """M1: a value past what is shown is judged in the whole text; a text too long to judge hides."""
    text = "x " * 140 + "https://bob:hunter2@host/" + "y" * 20
    got = srv._cause_text(RuntimeError(text))
    assert "hunter2" not in got
    assert "details hidden" in srv._cause_text(RuntimeError("z" * (secret_scan.MAX_LINE + 5)))


# fcae45's read of 5043f923: the three ways a value still showed; no part may survive.
STILL_SHOWN = [
    ("Authorization: Token abcdef123", "abcdef123"), ("Authorization: Digest username=bob, response=abc123", "abc123"),
    ("Cookie: theme=dark; sid=abc123", "abc123"), ("Set-Cookie: a=b; sid=abc123; Path=/", "abc123"),
    ("token: part1 part2", "part1 part2"), ("verification code 482913", "482913"),
    ("the enrollment code was 99x", "99x"), ("your code is 482913", "482913"),
    ("session_id is abc123", "abc123"), ("password_hash was abc123", "abc123"), ("token_value is abc123", "abc123"),
]


@pytest.mark.parametrize(("text", "value"), STILL_SHOWN, ids=[f"s{i}" for i in range(len(STILL_SHOWN))])
def test_a_value_after_a_header_a_code_or_a_name_goes(text: str, value: str) -> None:
    assert _no_part(secret_scan.redact(text), value), text


@pytest.mark.parametrize("text", [
    "exit code 1", "status code: 500", "HTTP status code 500", "session_start failed: no home channel",
    "MM_REG_SECRET is required for session_start", "CB_BRIDGE_MM_ADMIN_TOKEN_FILE is unset",
    "bot token required (session_start or CB_MM_BOT_TOKEN)",
])
def test_a_short_code_a_bus_name_and_an_environment_name_read_whole(text: str) -> None:
    """A code of at most three digits; the bus's own session_start/session_end; an environment
    name whose last part is no secret's word (or whose state follows)."""
    assert secret_scan.redact(text) == text


# The crown's design call on #530 (n1:ai-agent-bus-dev:7150, 7152, 7154) with fcae45's conditions
# (n1:ai-agent-bus-dev:7156): the contract table. Each row: the line, what is shown, and why.
STEM_TABLE = [
    # the stem decides, the words before it stay
    ('password="hunter" 2two', R, "passw: from the stem's word to the end"),
    ("('password', 'hunter2', 'hunter3')", f"('{R}", "passw"),
    ('auth="admin" hunter2', R, "auth at a word's start"),
    ('{"password": "a\\"b c9"}', '{"' + R, "passw; the escaped quote judges nothing"),
    ("token expired: abc123", R, "token; `abc123` is not on the closed list"),
    ("secret set to hunter2", R, "secret"),
    ("password invalid: hunter2", R, "passw"),
    ("token: none abc123", R, "token"),
    ("PGPASSWORD=hunter2", R, "passw anywhere in a word"),
    ("dbpassword=hunter2", R, "passw anywhere"),
    ("authtoken=abc123", R, "token anywhere"),
    ("sessionid is abc123", R, "sess at a part's start"),
    ("TOKEN_VALUE is abc123", R, "token"),
    ("SMTP_PASS=hunter2", R, "pass as a whole part"),
    ("pw=hunter2", R, "pw as a whole part"),
    ("creds=abc123", R, "cred"),
    ("signature mismatch: got ab12cd", R, "signat"),
    ("failed to read config: password invalid: x", f"failed to read config: {R}", "the words before stay"),
    ("verification code 482913", f"verification {R}", "code before a value: a digit and 4 characters"),
    ("your code is 482913", f"your {R}", "code, looking past `is`"),
    ("key=abcd1234", R, "key before a value"),
    ("mmauth=xyz", R, "mmauth"),
    ("the session is closed", f"the {R}", "sess; `closed` is not on the closed list, the value wins"),
    ("auth failed", R, "auth; accepted cost (the crown)"),
    # a value before a stem goes, also before one that reads
    ("'hunter2' is not a valid password", f"{R} is not a valid password", "quoted before a stem (fcae45 2)"),
    ("hunter2X was refused as token", f"{R} was refused as token", "credential-like before a stem"),
    ("curl -u admin:hunter2 https://x", f"curl -u {R} https://x", "curl -u user:password"),
    # read whole
    ("bot token required (session_start or CB_MM_BOT_TOKEN)", None, "only closed words, the bus's names, CB_ names follow"),
    ("MM_REG_SECRET is required for session_start", None, "is, required, for, session_start: all closed"),
    ("session_start failed: no home channel", None, "the bus's own name"),
    ("CB_BRIDGE_MM_ADMIN_TOKEN_FILE is unset", None, "is unset: closed"),
    ("token: expired", None, "expired: a state"),
    ("auth: none", None, "none: a state"),
    ("3 tests passed", None, "pass only as a whole part"),
    ("author: alice", None, "author is no auth"),
    ("assigned to", None, "sig only as a whole part"),
    ("design", None, "no stem"),
    ("signal 9", None, "sig whole only, signat anywhere"),
    ("assess", None, "sess only at a start"),
    ("compass", None, "pass whole only"),
    ("SMTP_PASS=hunter2", R, "pass as a longer name's part"),
    ("pass=hunter2", R, "pass before `=`"),
    ("no agent name; pass name or call session_start first", None, "pass the verb: the bus's own error"),
    ("no human to ask: pass human, or set CB_RESPONSIBLE_HUMAN / CB_TRUSTED_HUMANS", None, "pass the verb"),
    ("the channel of the root post is not known here: pass channel_id, the ~name of the post's channel; "
     "nothing sent", None, "pass the verb (#470's refusal, piece 7)"),
    ("bypass mode is off", None, "pass whole only"),
    ("missing key: channel_id", f"missing {R}", "key is a stem; the cost the old gate paid (fcae45)"),
    ("exit code 1", None, "code directly before at most three digits"),
    ("status code: 500", None, "code directly before at most three digits"),
    ("status code: 500 from upstream", None, "the short code reads whatever follows"),
    # fcae45's read of 65360205: the weak stems count whatever follows; auth anywhere
    ("the code you entered, 482913, is wrong", f"the {R}", "code before a long number"),
    ("key for user bob is hunter", R, "key a stem: no value judged"),
    ("seed phrase given was abc", R, "seed"),
    ("key: word", R, "key"),
    ("code: word", R, "code before a word"),
    ("oauth=abc", R, "auth anywhere in a word"),
    ("OAuth abc", R, "auth anywhere"),
    ("Authorization: abc", R, "authoriz… is auth"),
    ("keyword: value", None, "key only as a whole part"),
    ("monkey: banana", None, "no stem"),
]


@pytest.mark.parametrize(("text", "shown", "why"), STEM_TABLE, ids=[f"t{i}" for i in range(len(STEM_TABLE))])
def test_the_stem_rules_table(text: str, shown: str | None, why: str) -> None:
    assert secret_scan.redact(text) == (text if shown is None else shown), why


@pytest.mark.parametrize("word", sorted(secret_scan._CLOSED_WORDS))
def test_each_closed_word_lets_a_stem_read(word: str) -> None:
    """The closed list (the crown: each word a row): a stem's word followed by it alone reads."""
    assert secret_scan.redact(f"token {word}") == f"token {word}"


def test_a_bare_name_is_only_a_cb_or_mm_name() -> None:
    """The crown: any upper-case word is no name; a value shaped like `ABC_DEF123` goes."""
    assert secret_scan.redact("token ABC_DEF123") == R
    assert secret_scan.redact("token CB_MM_BOT_TOKEN") == "token CB_MM_BOT_TOKEN"


def test_a_megabyte_of_key_block_headers_is_judged_in_linear_time() -> None:
    """The crown's read: 1 MB of BEGIN headers took 5.3 s; one pass now, under half a second."""
    headers = ("-----" + "BEGIN RSA " + "PRIVATE" + " KEY-----\n") * 30000
    started = time.perf_counter()
    secret_scan.findings(headers)
    assert time.perf_counter() - started < 0.5
