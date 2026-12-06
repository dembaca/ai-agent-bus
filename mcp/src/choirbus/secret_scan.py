"""What in a text looks like a credential (#408): one set of patterns for every place that must
not carry one out of the server - a tool's error line (RT-6.11 step 1) and a file `attach` refuses
(by line number, never content, #521).

A tool's error line takes two steps (`error_text`). Text the bus did not write is judged by a word
gate first: a secret's word anywhere in it, also inside a longer word (`--password`, `oauth`,
`PGPASSWORD`, `passcode`, `unauthorized`, `nkey`), hides it whole, as before #408 (the crown's cut
on #530, n1:ai-agent-bus-dev:7236: six rounds of patterns showed that a redactor for text we do
not control cannot be complete). The bus's own refusals pass that gate by where they come from,
not by their words (`buserror.BusError`, shown as written by `server._cause_text`). A text
without such a word still loses every value the detectors find:

- a private key block (`-----BEGIN … PRIVATE KEY-----` to its end), a PGP private key block,
  an NKey seed (`S` and a type letter, then 56 base32 characters);
- a JWT, an AWS access key id, a GitHub, Slack or `sk-` API token;
- the credential after `Bearer` or `Basic`, the userinfo of a URL (`scheme://user:pw@`; `git`
  alone as the user passes, a remote's), and a `.netrc` line (two tokens on their own, or after
  its `machine`/`account`/`macdef`/`default` word);
- any other run of 20 or more key characters that is no id: a NATS name (`nats-…`) never is
  one, a 26-character Mattermost id only where a word naming an id stands before it
  (`post 9qftu…`, #429, #441), and a name-shaped run (`CB_BRIDGE_MM_ADMIN_TOKEN_FILE`, words
  joined by `_`, `-`, `.` or `/`) is no value either;
- `curl -u <user>:<password>`, `-p <password>` and `-p<password>`, and on an error line a
  userinfo with a `/` in it or without a scheme (`admin:pw@db:5432`).

Named limits (RT-6.11 step 1): a value after a word that is not on the gate's list
(`invalid value: hunter2`) is shown when the detectors do not know its shape, and so is a gate
word spelled with lookalike or zero-width characters; `-P <password>`, a `login <user> <password>`
inside a line, and the tail of `-p'two words'` are shown.

A file's line takes #521's rule instead (its key list, any value after `=`/`:`, a JSON key).

Every pattern is anchored at a fixed token or has bounded repeats, so a scan runs in time
linear in the text (#508's third read: an unbounded `[a-z]*://` was quadratic). A line longer
than MAX_LINE is not judged: `redact` gives None (the caller hides the whole text) and
`secret_lines` names the line (the caller refuses it as unscannable)."""

from __future__ import annotations

import re
from collections.abc import Iterator

MAX_LINE = 4096
REDACTED = "[redacted]"

# A key block (PEM, OPENSSH, PGP) runs from its BEGIN to its END, whatever lies between, or to the
# text's end; found in one pass (`_key_blocks`), not by a lazy pattern per header.
_KEY_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_KEY_END = re.compile(r"-----END [A-Z0-9 ]{0,40}-----")
_TOKENS = re.compile(
    r"(?<![A-Za-z0-9])S[UAONCPX][A-Z2-7]{54,56}(?![A-Za-z0-9])"       # NKey seed
    r"|(?<![A-Za-z0-9_-])ey[A-Za-z0-9_-]{8,2048}\.[A-Za-z0-9_-]{8,2048}\.[A-Za-z0-9_-]{8,2048}"  # JWT
    r"|(?<![A-Za-z0-9])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9])"     # AWS access key id
    r"|(?<![A-Za-z0-9])(?:gh[pousr]_[A-Za-z0-9]{30,255}|github_pat_[A-Za-z0-9_]{20,255})"  # GitHub
    r"|(?<![A-Za-z0-9])xox[abprs]-[A-Za-z0-9-]{10,255}"              # Slack
    # sk- keys (also sk-ant-…): never inside a word, so `task-…` or `risk-…` slugs pass (#521)
    r"|(?<![A-Za-z0-9])sk-[A-Za-z0-9][A-Za-z0-9_-]{19,255}")
_AUTH_HEADER = re.compile(r"(?i)\b(?:bearer|basic)[ \t]{1,8}(\S{1,4096})")  # to the next blank
_FILE_BEARER_MIN = 16  # a file's "bearer of bad news" is prose; an error line's `Bearer abcdef` is not
# The old word gate, kept for the HTTP parts alone (`http_gate`, #263): a path, a method or a
# reason that names a credential hides the pretty line, as before #408.
_SECRETISH = re.compile(
    r"(?i)(?:token|secret|password|passwd|pwd|credential|session|authorization|auth|cookie"
    r"|bearer|basic|mmauth|enrollment|sig|code|key|seed|jwt)"
    r"|://[^\s/@]+@")
# A .netrc line on its own is exactly two tokens, so a sentence that begins with one of the words
# passes; inline, the machine/account/macdef/default context carries the password word (#521).
_NETRC = re.compile(r"(?im)^[ \t]*(?:password|login)[ \t]+\S{1,512}[ \t]*$"
                    r"|^[ \t]*(?:machine|account|macdef|default)\b.{0,512}?\b(?:password|login)[ \t]+\S{1,512}")
_NETRC_WORD = re.compile(r"(?i)\b(?:password|login)\b")
# A URL's userinfo, anchored on `://` alone (a case-insensitive scheme match restarted at every
# character: #521's 85 s for 10 MiB); `git` alone as the user is a remote's, not a credential.
_USERINFO = re.compile(r"://([^\s/]{1,256})@")  # to the last `@` before a `/` or a blank
_GIT_USER = "git"
_CURL_USER = re.compile(r"(?<!\S)-u[ \t]{1,8}(\S{1,256}:\S{1,256})")  # curl -u user:password
# A file's assignment (#521's rule, kept whole for the file scan): its own key list, any value after
# `=`/`:`, and a JSON key; `auth: none` and `cookie: chocolate chip` pass, `code`/`key` are no key.
_FILE_ASSIGNED = re.compile(
    r"(?i)(?:token|secret|secret_key|refresh_token|password|passwd|pwd|credential|authorization"
    r"|api_key|apikey|access_key|private_key|client_secret|mm_auth|enrollment)\s*[:=]\s*[\x21-\x7e]"
    r"|\"(?:password|secret|token|refresh_token|credential|api_key|client_secret|access_key"
    r"|secret_key)\"\s*:\s*\"")
_RUN = re.compile(r"[A-Za-z0-9+/_.-]{20,}={0,2}")  # `=` only as base64's padding: `K=v` is two
_NATS_NAME = re.compile(r"nats-[a-z0-9]{24,26}")
_MM_ID = re.compile(r"[a-z0-9]{26}")
_ENV_NAME = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+")
_ID_WORDS = ("post", "channel", "user", "thread", "root")


def _too_long(line: str) -> bool:
    """A line longer than MAX_LINE bytes (UTF-8): not judged."""
    return len(line) > MAX_LINE or len(line.encode("utf-8", "ignore")) > MAX_LINE


def _id_named(text: str, start: int) -> bool:
    """Whether the word right before `start` names an id (a post, a channel, a user …)."""
    before = text[max(0, start - 64):start].rstrip(" :=\"'([{<#")
    return bool(before) and (before.split() or [""])[-1].lower() in _ID_WORDS


def _name_shaped(run: str) -> bool:
    """A run that names something rather than holds a value: an environment name, or words
    (letters alone or digits alone, at most 12 each) joined by `_`, `-`, `.` or `/`."""
    if _ENV_NAME.fullmatch(run.strip("._-/")):
        return True
    parts = [p for p in re.split(r"[_./-]", run) if p]
    return len(parts) > 1 and all(len(p) <= 12 and (p.isalpha() or p.isdigit()) for p in parts)


# The word gate of an error line not written by the bus (`error_text`): the old gate's words
# (`_SECRETISH`) and the finds of the reads of #530 (`passw`, `passphrase`, `passcode`; `auth`
# covers `oauth`, `unauthorized`; `key` covers `nkey`; `kennwort`, `geheim`, `schlüssel`), matched
# anywhere in a word and in any case. `pass` counts only as a word or a name's part of its own
# (`pass <v>`, `pass=`, `SMTP_PASS`, `smtpPass`), so `3 tests passed`, `bypass` and `compass` read
# as in 0.108.0 (fcae45's pre-read of dc602158); `pw`, `pin`, `otp` and `psk` only as words of
# their own. Hiding whole is cheap here: it is what 0.108.0 did with every such line. `key` is not
# the product name Keycloak (`key(?!cloak)`): the login's own errors ("Keycloak's discovery document
# not read") were hidden by it; a key, secret or token beside the name still hides.
_GATE = re.compile(
    r"(?i)passw|passphrase|passcode|pwd|secret|token|cred|auth|cookie|bearer|basic|jwt|sess|sig"
    r"|code|key(?!cloak)|seed|enroll|priv|kennwort|geheim|schl(?:ue|\u00fc)ssel"
    r"|(?:(?<![A-Za-z0-9])|(?-i:(?<=[a-z])(?=P)))pass(?![a-z])"
    r"|(?<![A-Za-z0-9])(?:pw|pin|otp|psk)(?![A-Za-z0-9])"
    r"|://[^\s/@]+@")
# A client's `-p <password>` or `-p<password>` (mysql's), and a userinfo on an error line that a
# file's URL never has: one with a `/` in the password, or one without a scheme
# (`admin:pw@db:5432`). Error lines only: a file's `@scope/pkg` path is no credential.
# glued only when the token holds a digit or a symbol, so `-path` and `-print` read (the crown)
_DASH_P = re.compile(r"(?<!\S)-p(?:[ \t]{1,8}(\S{1,256})|(?=\S{0,256}[^A-Za-z\s])(\S{1,256}))")
_USERINFO_SLASH = re.compile(r"://([^\s@/]{0,256}:[^\s@]{1,256})@")
_USERINFO_BARE = re.compile(r"(?<![\w/:.@%+-])([A-Za-z0-9._%+-]{1,64}:[^\s@/]{1,256})@[A-Za-z0-9.-]{1,253}")


def _key_blocks(text: str) -> Iterator[tuple[int, int]]:
    """Each key block from its BEGIN to its END, or to the text's end: one pass."""
    pos = 0
    for m in _KEY_BEGIN.finditer(text):
        if m.start() < pos:
            continue
        end = _KEY_END.search(text, m.end())
        if end is None:
            yield m.start(), len(text)
            return
        yield m.start(), end.end()
        pos = end.end()


def _runs(text: str, named_ids: bool) -> Iterator[tuple[int, int]]:
    for m in _RUN.finditer(text):
        run = m.group(0)
        if _NATS_NAME.fullmatch(run) or _name_shaped(run):
            continue
        if named_ids and _MM_ID.fullmatch(run) and _id_named(text, m.start()):
            continue
        yield m.span()


def _line_end(text: str, at: int) -> int:
    nl = text.find("\n", at)
    return len(text) if nl < 0 else nl


def _spans(text: str, named_ids: bool, file: bool) -> Iterator[tuple[int, int]]:
    yield from _key_blocks(text)
    for m in _TOKENS.finditer(text):
        yield m.span()
    for m in _AUTH_HEADER.finditer(text):
        if not file or len(m.group(1)) >= _FILE_BEARER_MIN:
            yield m.span(1)
    for m in _USERINFO.finditer(text):
        if m.group(1) != _GIT_USER:
            yield m.span(1)
    for m in _NETRC.finditer(text):
        # from its first login or password word to the line's end; `machine <host>` stays
        word = _NETRC_WORD.search(text, m.start(), m.end())
        yield (word.start() if word else m.start()), _line_end(text, m.start())
    if file:
        for m in _FILE_ASSIGNED.finditer(text):
            yield m.span()  # the file scan names the line; nothing of it is shown
        return
    yield from _error_line_spans(text)
    yield from _runs(text, named_ids)


def _error_line_spans(text: str) -> Iterator[tuple[int, int]]:
    """The detectors an error line has and a file's line has not: `curl -u`, `-p`, a userinfo
    with a `/` or without a scheme."""
    for m in _CURL_USER.finditer(text):
        yield m.span(1)
    for m in _DASH_P.finditer(text):
        yield m.span(1) if m.group(1) is not None else m.span(2)
    for pattern in (_USERINFO_SLASH, _USERINFO_BARE):
        for m in pattern.finditer(text):
            yield m.span(1)


def findings(text: str, *, named_ids: bool = False, file: bool = False) -> list[tuple[int, int]] | None:
    """The spans of `text` that look like a credential's value, merged and in order; None when
    a line is longer than MAX_LINE (not judged). `named_ids`: a 26-character run after a word
    naming an id is an id (a not-found's post id), else a bare one counts (a bot token has
    exactly that shape). `file=True` judges a file's line (the file scan, #521): no long-run
    rule (a file's hashes, slugs and embedded data are no credential by length alone), and a
    Bearer or Basic credential of 16 characters and more. Two findings with only blanks between
    them are one (`Authorization: Bearer abcdef` → `Authorization: [redacted]`, GLM's ruling)."""
    if any(_too_long(line) for line in text.splitlines()):
        return None
    merged: list[tuple[int, int]] = []
    for start, end in sorted(_spans(text, named_ids, file)):
        if merged and (start <= merged[-1][1] or not text[merged[-1][1]:start].strip(" \t")):
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def redact(text: str, *, named_ids: bool = False) -> str | None:
    """`text` with every value the detectors find replaced by REDACTED, the rest unchanged; None
    when it cannot be judged (a line over MAX_LINE). No word gate: see `error_text`."""
    spans = findings(text, named_ids=named_ids)
    if spans is None:
        return None
    out, at = [], 0
    for start, end in spans:
        out += [text[at:start], REDACTED]
        at = end
    out.append(text[at:])
    return "".join(out)


def error_text(text: str, *, named_ids: bool = False) -> str | None:
    """What a tool's error line may show of a text the bus did not write: None (the caller shows
    only the type) when a secret's word stands anywhere in it (`_GATE`) or a line is too long to
    judge, else the text with every value the detectors find redacted. A refusal the bus wrote
    itself does not come here (`buserror.BusError`)."""
    if _GATE.search(text):
        return None
    return redact(text, named_ids=named_ids)


def http_gate(text: str) -> bool:
    """Whether an HTTP error's path, method or reason may not be shown (`server._http_cause`,
    #263, unchanged by #408): a word that names a credential, or any value `findings` takes (a
    token in a path, also URL-encoded, is a 26-character run)."""
    found = findings(text)
    return bool(_SECRETISH.search(text)) or found is None or bool(found)  # not judged: gated


def secret_lines(text: str) -> list[int]:
    """The 1-based numbers of the lines that hold a credential-shaped value or are too long to
    judge (over MAX_LINE): what `attach` refuses, by number, never by content. A key block
    counts on its first line. The long-run rule is left out (see `findings`)."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        if _too_long(line) or findings(line, file=True):
            out.append(n)
    return out
