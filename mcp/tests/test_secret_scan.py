"""#408: one detector for credentials (secret_scan). A tool's error line from text the bus did not
write is hidden whole when a secret's word stands anywhere in it, else it loses every
credential-shaped value in place (`error_text`, RT-6.11 step 1); the bus's own refusals are shown
as written (test_bus_error). A file's line takes #521's rule (`secret_lines`).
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

# Every line of the six reads of #530 (fcae45's and the crown's), as text the bus did not write:
# hidden whole, or no character of the value survives. Values are made up.
CORPUS = [
    # the first rounds
    ("posting failed token=SECRETSECRET", "SECRETSECRET"), ('{"token": "abc123xyz"}', "abc123xyz"),
    ('{"password":"hunter2"}', "hunter2"), ("nats://bot:hunter2@host:4222", "bot:hunter2"),
    ("api_key=abcdefgh", "abcdefgh"), ("Bearer abcdef", "abcdef"), ("Authorization: Basic " + "dXNl" * 3, "dXNl" * 3),
    ("passwd=hunter22", "hunter22"), ("credentials=a:b1234567", "a:b1234567"), ("session_id=abcdefgh", "abcdefgh"),
    ("sig=abcdefgh", "abcdefgh"), ("invalid password 'hunter2'", "hunter2"), ("X-Enrollment-Secret abc123", "abc123"),
    ("MM_REG_SECRET=s3cr3t-Value was refused", "s3cr3t-Value"), ("machine example.org login bob password pw", "pw"),
    ("invalid password 'hunter'", "hunter"), ("password: hunter rejected by host", "hunter"),
    ('{"password": "three word pass"}', "three word pass"), ('password="with some blanks"', "with some blanks"),
    ("auth=abcdef", "abcdef"), ("x-auth: abcdef", "abcdef"), ("Cookie: sid=abcdef", "abcdef"),
    ("SECRET_KEY=abc", "abc"), ('{"refresh_token": "abc"}', "abc"), ("apiKey=abcdefgh", "abcdefgh"),
    ("password=swordfish for user bob", "swordfish"),
    ("passphrase: correct horse battery staple", "correct horse battery staple"),
    ('password="my secret phrase 9"', "my secret phrase 9"), ("password is hunter2", "hunter2"),
    ("Authorization: hunter2", "hunter2"), ("mm_auth=abcdef", "abcdef"), ("password=abc,def123", "abc,def123"),
    ("https://bob:p@ss12@host/x", "p@ss12"), ('{\\"token\\": \\"hunter2\\"}', "hunter2"),
    ("('password', 'hunter2')", "hunter2"), ("password => 'xsecret'", "xsecret"), ("password := hunter2", "hunter2"),
    ("password == hunter2", "hunter2"), ("key_AKIA" + "Z" * 16, "Z" * 16), ("x_xoxb-1234567890-abc", "1234567890"),
    ("cookie: chocolate chip", "chocolate"),
    ("Authorization: Token abcdef123", "abcdef123"), ("Authorization: Digest username=bob, response=abc123", "abc123"),
    ("Cookie: theme=dark; sid=abc123", "abc123"), ("Set-Cookie: a=b; sid=abc123; Path=/", "abc123"),
    ("token: part1 part2", "part1 part2"), ("verification code 482913", "482913"),
    ("the enrollment code was 99x", "99x"), ("your code is 482913", "482913"),
    ("session_id is abc123", "abc123"), ("password_hash was abc123", "abc123"), ("token_value is abc123", "abc123"),
    ("Authorization: 'Bearer' abc123", "abc123"),
    # the crown's read of 5a34b656
    ('password="hunter" 2two', "2two"), ("('password', 'hunter2', 'hunter3')", "hunter3"),
    ('auth="admin" hunter2', "hunter2"), ('{"password": "a\\"b c9"}', "c9"), ("token expired: abc123", "abc123"),
    ("secret set to hunter2", "hunter2"), ("password invalid: hunter2", "hunter2"), ("token: none abc123", "abc123"),
    ("PGPASSWORD=hunter2", "hunter2"), ("dbpassword=hunter2", "hunter2"), ("authtoken=abc123", "abc123"),
    ("sessionid is abc123", "abc123"), ("TOKEN_VALUE is abc123", "abc123"), ("SMTP_PASS=hunter2", "hunter2"),
    ("pw=hunter2", "hunter2"), ("creds=abc123", "abc123"), ("signature mismatch: got ab12cd", "ab12cd"),
    ("'hunter2' is not a valid password", "hunter2"), ("curl -u admin:hunter2 https://x", "admin:hunter2"),
    # fcae45's read of 65360205
    ("the code you entered, 482913, is wrong", "482913"), ("key for user bob is hunter", "hunter"),
    ("seed phrase given was abc", "abc"), ("key: word", "word"), ("code: word", "word"), ("oauth=abc", "abc"),
    ("hunter is not a valid password", "hunter"), ("password:\nhunter2", "hunter2"),
    # the crown's read of 65360205: seven new forms
    ("--password hunter2 --user bob", "hunter2"), ("--token=abc123", "abc123"),
    ("Command '['psql', '--password', 'hunter2']' returned non-zero exit status 2", "hunter2"),
    ("token/abc123", "abc123"), ("password.hunter2", "hunter2"), ("token_abc123 is invalid", "abc123"),
    ("key=hunter", "hunter"), ("seed: correct horse battery", "correct horse battery"),
    ("pass hunter2", "hunter2"), ("passcode 1234", "1234"), ("unauthorized: hunter2", "hunter2"), ("nkey: abc", "abc"),
    ("token: CB_HUNTER2", "CB_HUNTER2"), ("password = to be or not to be", "to be or not to be"),
    ("pin: 4711", "4711"), ("-p hunter2", "hunter2"),
    # values without a secret's word: the detectors
    ("jwt " + _FAKE_JWT, _FAKE_JWT), ("aws " + _FAKE_AWS + " used", _FAKE_AWS),
    ("gh ghp_" + "a1B2" * 9 + " used", "ghp_" + "a1B2" * 9), ("pat github_pat_" + "x1Y2" * 10, "github_pat_" + "x1Y2" * 10),
    ("slack xoxb-" + "1234567890-abcdefghij", "xoxb-" + "1234567890-abcdefghij"), ("api sk-" + "Q9w8" * 6, "sk-" + "Q9w8" * 6),
    ("seed " + _FAKE_SEED + " in it", _FAKE_SEED), (_KEY_BLOCK + " x", "b3Bl" * 6), ("a " + _PGP_BLOCK + " pasted", "lQOY" * 2),
    ("login failed for " + "z" * 26, "z" * 26), ("a run " + "A1b2C3d4" * 4, "A1b2C3d4" * 4),
    ("mysql -u root -p hunter2 db", "hunter2"),
    # the crown's read of af2c5c43: the cheap ones
    ("otp 123456", "123456"), ("psk=hunter2", "hunter2"), ("Kennwort: hunter2", "hunter2"),
    ("mysql -u root -phunter2", "hunter2"), ("connect admin:hunter2@db:5432 failed", "admin:hunter2"),
    ("https://user:pa/ss9@host/x", "pa/ss9"),
    # fcae45's pre-read of dc602158
    ("Geheimnis: hunter2", "hunter2"), ("Schlüssel: hunter2", "hunter2"), ("smtpPass=hunter2", "hunter2"),
]


def _no_char(got: str | None, value: str) -> bool:
    """Hidden (None), or no word of the value survives where it stood."""
    return got is None or not any(
        re.search(rf"(?<![A-Za-z0-9]){re.escape(w)}(?![A-Za-z0-9])", got) for w in value.split() if len(w) > 1)


@pytest.mark.parametrize(("text", "value"), CORPUS, ids=[f"c{i}" for i in range(len(CORPUS))])
def test_no_value_of_the_reads_survives_in_a_foreign_error_line(text: str, value: str) -> None:
    got = secret_scan.error_text(text)
    assert _no_char(got, value), (text, got)
    assert _no_char(srv._cause_text(RuntimeError(text)).removeprefix("RuntimeError"), value), text


def test_a_value_without_a_secret_s_word_is_redacted_in_place() -> None:
    """The detectors still work where the gate does not hide: the line stays, the value goes."""
    rows = [(t, v) for t, v in CORPUS if not secret_scan._GATE.search(t)]
    assert len(rows) >= 8, rows
    for text, value in rows:
        got = secret_scan.error_text(text)
        assert got is not None and R in got and _no_char(got, value), (text, got)


# What a foreign error line keeps whole: no secret's word, no credential-shaped value.
READABLE = [
    "post failed with 403", "the thread is gone", "connection refused", "timeout after 30 s",
    "the agent nats-zaw46q5xueykrszja7mp3tu47 is gone", "see /usr/local/share/mm-agent-bus/state/file.env",
    "3 tests failed", "no such channel: ~web-app", "see https://www.npmjs.com/package/@scope/x",
    "3 tests passed", "bypass mode is off", "the compass points north", "passing 2 of 3",  # read in 0.108.0
    "find . -path ./x -print failed", "tar -pxf a.tar failed",  # a glued -p without a digit or symbol
    # the login's own errors: Keycloak's name is no key (it hid them whole before)
    "Keycloak's discovery document not read (ConnectError)", "Keycloak not reachable (ConnectError)",
    "KEYCLOAK's discovery document names another issuer",
]
# What it hides now, by the gate's words inside a word: the cost, as in 0.108.0 (the crown's cut).
HIDDEN_COST = [
    ("exit code 1", "code"), ("missing key: channel_id", "key"), ("author: alice", "auth"),
    ("the design of the page", "sig"), ("session_start failed: no home channel", "sess"),
    ("MM_REG_SECRET is required for session_start", "secret: only a BusError reads whole"),
    ("origin ssh://" + "git" + "@github.com/org/repo.git", "userinfo, as the old gate"),
    # Keycloak's name is no key, but a key, secret or token beside it still hides the line
    ("Keycloak key: abc", "key"), ("Keycloak's client secret is wrong", "secret"),
    ("keycloakkey=xyz", "key after the name"), ("Keycloak's discovery document has no token_endpoint", "token"),
]


@pytest.mark.parametrize("text", READABLE)
def test_a_foreign_line_without_a_secret_s_word_reads_whole(text: str) -> None:
    assert secret_scan.error_text(text) == text
    assert srv._cause_text(RuntimeError(text)) == f"RuntimeError: {text}"


@pytest.mark.parametrize(("text", "why"), HIDDEN_COST)
def test_a_foreign_line_with_a_secret_s_word_hides_whole(text: str, why: str) -> None:
    assert secret_scan.error_text(text) is None, why
    assert srv._cause_text(RuntimeError(text)) == "RuntimeError (details hidden: the message may carry a credential)"


def test_a_credential_beside_keycloaks_name_is_still_redacted() -> None:
    """The gate reads past Keycloak's name; the detectors still take a value beside it."""
    value = "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiJhbGljZSJ9" + ".c2lnbmF0dXJlLXZhbHVl"
    got = secret_scan.error_text(f"Keycloak's answer was {value}")
    assert got is not None and R in got and _no_char(got, value), got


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
    bound, each a worst case for one pattern, are judged within two seconds, by the file scan and
    by the error line; a 10 MiB line is refused at once."""
    text = "\n".join([line] * 256)
    started = time.perf_counter()
    secret_scan.secret_lines(text)
    secret_scan.error_text(line)
    secret_scan.redact(line)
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


def test_a_file_scan_leaves_out_the_long_run_rule_and_dash_p() -> None:
    """A file's hashes, slugs and embedded data are no credential by length alone (#521's tests:
    10 MiB of plain lines attach), and `-p 8080` in a file is no password; an error line still
    loses such a run."""
    for line in ("x" * 4000, "sha256 " + "0123456789abcdef" * 4, "a risk-based-authentication-model",
                 "docker run -p 8080:80 nginx"):
        assert secret_scan.secret_lines(line) == [], line
    assert secret_scan.redact("x" * 40) == R


def test_a_text_that_cannot_be_judged_is_hidden_whole() -> None:
    """A line over MAX_LINE is not judged: redact gives None, secret_lines names it."""
    long = "x" * (secret_scan.MAX_LINE + 1)
    assert secret_scan.redact(long) is None and secret_scan.findings(long) is None
    assert secret_scan.secret_lines("ok\n" + long + "\nfine") == [2]
    assert secret_scan.secret_lines("a\npassword=hunter2\nb") == [2]


FILE_PASSES = ["keyword: value", "monkey: banana", "exit code: 1", '"code": 200', "status_code: 404", "key: name",
               "design: v2", "auth: none", "cookie: chocolate chip"]
FILE_CAUGHT = ["authorization: abcdef", "mm_auth=abcdef", "password: two words", '"password": "two words"',
               "password:    hunter2", "password:\u00a0hunter2", "token\t=\thunter2"]  # H6: aligned blanks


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


def test_a_key_blocks_body_goes_whatever_lies_between() -> None:
    """M3: a `Comment:` line or quotes inside the block end nothing; the block goes to its END."""
    block = ("-----" + "BEGIN OPENSSH " + "PRIVATE" + " KEY-----\nComment: \"me\"\n" + "b3Bl" * 4
             + "\n-----" + "END OPENSSH " + "PRIVATE" + " KEY----- after")
    got = secret_scan.redact(block)
    assert got is None or ("b3Bl" not in got and "Comment" not in got)


def test_a_long_cause_is_judged_whole_not_cut_first() -> None:
    """M1: a value past what is shown is judged in the whole text; a text too long to judge hides."""
    text = "x " * 140 + "https://bob:hunter2@host/" + "y" * 20
    got = srv._cause_text(RuntimeError(text))
    assert "hunter2" not in got
    assert "details hidden" in srv._cause_text(RuntimeError("z" * (secret_scan.MAX_LINE + 5)))


def test_a_megabyte_of_key_block_headers_is_judged_in_linear_time() -> None:
    """The crown's read: 1 MB of BEGIN headers took 5.3 s; one pass now, under half a second."""
    headers = ("-----" + "BEGIN RSA " + "PRIVATE" + " KEY-----\n") * 30000
    started = time.perf_counter()
    secret_scan.findings(headers)
    assert time.perf_counter() - started < 0.5
