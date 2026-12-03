"""What in a text looks like a credential's value (#408): one set of patterns for every place
that must not carry one out of the server - a tool's error line (RT-6.11 step 1, redacted in
place) and, once #508 moves onto it, a file `attach` refuses (by line number, never content).

A value counts, never a name: `CB_MM_BOT_TOKEN` or "the session" in a text stay readable, while
`MM_REG_SECRET=s3cr3t-Value` loses its value. What counts:

- a private key block (`-----BEGIN … PRIVATE KEY-----` to its end), a PGP private key block,
  an NKey seed (`S` and a type letter, then 56 base32 characters);
- a JWT, an AWS access key id, a GitHub, Slack or `sk-` API token;
- the credential after `Bearer` or `Basic`, the userinfo of a URL (`scheme://user:pw@`; `git`
  alone as the user passes, a remote's), and a `.netrc` line (two tokens on their own, or after
  its `machine`/`account`/`macdef`/`default` word);
- the value of an assignment whose key names a secret (`k=v`, `k: v`, `"k": "v"`), unless the
  value is a state word (`auth: none`, `token: expired`) or prose (`cookie: chocolate chip`, a
  lower-case word with more words after it); after a key and only a space (`password 'x'`,
  `X-Enrollment-Secret abc123`) only a credential-looking value (a digit, mixed case, a sign
  or 16 characters and more) counts, so `MM_REG_SECRET is required` stays whole;
- any other run of 20 or more key characters that is no id: a NATS name (`nats-…`) never is
  one, a 26-character Mattermost id only where a word naming an id stands before it
  (`post 9qftu…`, #429, #441), and a name-shaped run (`CB_BRIDGE_MM_ADMIN_TOKEN_FILE`, words
  joined by `_`, `-`, `.` or `/`) is no value either.

Every pattern is anchored at a fixed token or has bounded repeats, so a scan runs in time
linear in the text (#508's third read: an unbounded `[a-z]*://` was quadratic). A line longer
than MAX_LINE is not judged: `redact` gives None (the caller hides the whole text) and
`secret_lines` names the line (the caller refuses it as unscannable)."""

from __future__ import annotations

import re
from collections.abc import Iterator

MAX_LINE = 4096
REDACTED = "[redacted]"

_KEY_BLOCK = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----"  # PEM, OPENSSH, PGP
    r"(?:[A-Za-z0-9+/=\s:,.-]{0,16384}?-----END [A-Z0-9 ]{0,40}-----)?")
_TOKENS = re.compile(
    r"\bS[UAONCPX][A-Z2-7]{54,56}\b"                                 # NKey seed
    r"|(?<![A-Za-z0-9_-])ey[A-Za-z0-9_-]{8,2048}\.[A-Za-z0-9_-]{8,2048}\.[A-Za-z0-9_-]{8,2048}"  # JWT
    r"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"                                # AWS access key id
    r"|\bgh[pousr]_[A-Za-z0-9]{30,255}|\bgithub_pat_[A-Za-z0-9_]{20,255}"  # GitHub
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,255}"                            # Slack
    # sk- keys (also sk-ant-…): never inside a word, so `task-…` or `risk-…` slugs pass (#521)
    r"|(?<![A-Za-z0-9])sk-[A-Za-z0-9][A-Za-z0-9_-]{19,255}")
_AUTH_HEADER = re.compile(r"(?i)\b(?:bearer|basic)[ \t]{1,8}([A-Za-z0-9._~+/=-]{1,4096})")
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
_USERINFO = re.compile(r"://([^\s/@]{1,256})@")
_GIT_USER = "git"
# `auth` and `cookie` are not keys here (GLM's ruling on #408): `auth: none` and `cookie:
# chocolate chip` are pinned false positives of the file scan; an Authorization header's
# credential is the Bearer/Basic pattern's.
_SECRET_KEY = (r"(?:token|secret|password|passwd|pwd|passphrase|credential|key"
               r"|session|seed|sig|signature|code|jwt|enrollment)")
# The key word (anywhere in a name: only the value is redacted, so the name's start is never
# needed, and starting at the key word keeps the scan linear), the rest of the name, then `=` or
# `:` (an assignment) or only blanks (`password 'x'`), then the value.
_ASSIGNED = re.compile(
    r"(?i)" + _SECRET_KEY + r"[A-Za-z0-9_.-]{0,40}"
    r"[\"']?([ \t]{0,3}[:=]|[ \t]{1,3})[ \t]{0,3}[\"']?([^\s\"',;)\]}]{1,512})")
_STATE_WORDS = frozenset({"none", "null", "nil", "true", "false", "yes", "no", "on", "off", "empty",
                          "unset", "missing", "required", "invalid", "expired", "ok", "set",
                          "given", "refused", "denied", "unknown", "absent", "present"})
_WORD = re.compile(r"[a-z]{1,40}")
_PROSE_NEXT = re.compile(r"[ \t]{1,3}[a-z]{2,}")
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


def _credential_like(value: str) -> bool:
    """A value that looks like a credential, not a word: a digit, mixed case, a sign, or long."""
    return (any(c.isdigit() for c in value) or (value.lower() != value and value.upper() != value)
            or not value.isalnum() or len(value) >= 16)


def _a_value(text: str, m: re.Match[str]) -> bool:
    """Whether an assignment's match holds a value to redact (see the module's list)."""
    value = m.group(2)
    if value.lower() in _STATE_WORDS:
        return False
    if _WORD.fullmatch(value) and _PROSE_NEXT.match(text, m.end()):
        return False  # prose: `cookie: chocolate chip`
    if m.group(1).strip() in (":", "="):
        return True
    return _credential_like(value)  # only blanks after the key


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
    for m in _KEY_BLOCK.finditer(text):
        yield m.span()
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
    for m in _ASSIGNED.finditer(text):
        if _a_value(text, m):
            yield m.span(2)
    if not file:
        yield from _runs(text, named_ids)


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
    """`text` with every credential-shaped value replaced by REDACTED, the rest unchanged;
    None when it cannot be judged (a line over MAX_LINE): the caller hides it whole."""
    spans = findings(text, named_ids=named_ids)
    if spans is None:
        return None
    out, at = [], 0
    for start, end in spans:
        out += [text[at:start], REDACTED]
        at = end
    out.append(text[at:])
    return "".join(out)


def http_gate(text: str) -> bool:
    """Whether an HTTP error's path, method or reason may not be shown (`server._http_cause`,
    #263, unchanged by #408): a word that names a credential, or any value `findings` takes (a
    token in a path, also URL-encoded, is a 26-character run)."""
    return bool(_SECRETISH.search(text) or findings(text))


def secret_lines(text: str) -> list[int]:
    """The 1-based numbers of the lines that hold a credential-shaped value or are too long to
    judge (over MAX_LINE): what `attach` refuses, by number, never by content. A key block
    counts on its first line. The long-run rule is left out (see `findings`)."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        if _too_long(line) or findings(line, file=True):
            out.append(n)
    return out
