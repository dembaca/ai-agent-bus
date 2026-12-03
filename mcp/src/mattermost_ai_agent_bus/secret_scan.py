"""One detector for what looks like a credential (#408), the patterns once
and two uses: refusing a file and redacting an error line.

- `secret_lines(text)`: the numbers of the lines that hold what looks like
  a credential — `attach` refuses a file's read by them (RT-6.33, ADR-012,
  #474; the cases of #508 and #521 are its spec, `mcp/tests/test_attach.py`);
- `redact(text)`: the same text with every credential VALUE replaced by
  `[redacted]` — a tool's error line shows what went wrong while no value
  leaves the server (RT-6.11 step 1, #408: the issue's two startup messages
  name a setting, not a value, and read whole; `MM_REG_SECRET is required
  for session_start` stays visible, `token=…` shows its key and
  `[redacted]`). `None` when a line is over `SCAN_LINE_MAX` bytes, too long
  to judge: the caller hides the whole message then, as before — never a
  guess;
- `http_gate(text)`: the HTTP parts' gate, a word that names one or any
  value `findings` takes — `server._http_cause` builds its line by it,
  unchanged by #408 (the whole-line hiding of `_cause_text` is gone, the
  gate of the HTTP pretty line is not).

A word that names a concept is not a credential: `auth: none`, prose like
"the design of the page uses a token bucket" and a `cookie: chocolate chip`
line pass (the file scan's pinned false positives); a line that assigns one
does not. Binary types are not scanned: their magic bytes decide them.
"""

from __future__ import annotations

import re

# Each line is scanned at this many bytes (one bound, both uses): a longer
# line is refused as unscannable rather than passed or ground the scan to a
# halt (#508's third read, 2; redact answers None for the same fail-closed
# rule, #408).
SCAN_LINE_MAX = 4096

# The HTTP parts' gate (the old `_SECRETISH` of server.py, unchanged): a
# word that names one. `_cause_text` no longer hides by it — it redacts
# (#408) — but `_http_cause` still guards its pretty line by the words, so
# a reason phrase or a path that names a credential hides it as before
# (#263).
_SECRETISH = re.compile(
    r"(?i)(?:token|secret|password|passwd|pwd|credential|session|authorization|auth|cookie"
    r"|bearer|basic|mmauth|enrollment|sig|code|key|seed|jwt)"
    r"|://[^\s/@]+@")

# A private or PGP key block and an NKey seed (#508's third read, 3; the
# server's error-line detector has no need of the block, a file's content
# does — #508's review, point 6).
_KEY_BLOCK = re.compile(r"-----BEGIN (?:[A-Z0-9 ]*PRIVATE KEY|PGP PRIVATE KEY BLOCK)-----")
_NKEY_SEED = re.compile(r"^SU[A-Za-z0-9]{54}")
# Credentials a word need not name: a JWT, an AWS key id, a GitHub token,
# a Slack token, an `sk-` key, a bearer.
# The JWT with a left boundary (the crown's delta read, 1): without it the
# pattern restarts at every `ey` and 10 MiB of 4 KiB lines costs a minute.
_JWT = re.compile(r"(?<![A-Za-z0-9_-])ey[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
_AWS_KEY = re.compile(r"(?:AKIA|ASIA)[0-9A-Z]{16}")
_GH_TOKEN = re.compile(r"(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{20,}")
_SLACK = re.compile(r"xox[abprs]-[A-Za-z0-9-]{10,}"
                    r"|(?<![A-Za-z0-9])sk-[A-Za-z0-9][A-Za-z0-9-]{19,}")
# The file scan's bearer (#508's tested bound): a 16+ character body. The
# error line reaches shorter bodies (#408, otys6zey's plan: "Bearer/Basic
# and what follows") — `Bearer abcdef` was hidden whole by the word gate
# before, so a redaction that missed it would be a leak, while a file's
# prose that says "basic designs" keeps passing (the quoted-value rules
# below are the error side's alone too).
_BEARER = re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/-]{16,}")
_BEARER_WORD = re.compile(r"(?i)\b(?:bearer|basic)\s+(?P<val>[A-Za-z0-9._~+/=-]{6,})")
# A .netrc line on its own is exactly two tokens (fcae45's read: a plain
# sentence beginning with one of the words is no credential); inline, the
# machine/account/macdef/default context carries the password word.
_NETRC = re.compile(r"(?i)^\s*(?:password|login)\s+\S+\s*$"
                    r"|^\s*(?:machine|account|macdef|default)\b.*\b(?:password|login)\s+\S")
# An assignment whose key names a secret — `k=v`, `k: v`, JSON — where only
# the VALUE is a finding: the key stays visible (#408's plan; the file
# scan's word list, #508's third read, tuned to assignments so prose that
# names a concept passes; `session_id`, `session`, `sig` and `credentials`
# joined for the error line, whose old word gate hid them whole).
_ASSIGNED = re.compile(
    r"(?i)(?P<key>(?:token|secret|secret_key|refresh_token|password|passwd|pwd|credential"
    r"|credentials|authorization|api_key|apikey|access_key|private_key|client_secret|mm_auth"
    r"|enrollment|session_id|session|sig)\s*[:=]\s*)(?P<val>[\x21-\x7e]+)"
    r"|(?P<jkey>\"(?:password|secret|token|refresh_token|credential|credentials|api_key"
    r"|client_secret|access_key|secret_key|session|session_id)\"\s*:\s*\")(?P<jval>[^\"]*)")
# The error side's shorter value shapes, hidden whole by the old word gate
# (#408): a quoted value after a word that names one (`invalid password
# 'hunter2'`), and a hyphenated name that carries one with a bare value
# after it (`X-Enrollment-Secret abc123`) — underscored settings
# (MM_REG_SECRET) and plain words ("bot token required") match neither, so
# the issue's two messages read whole. A file's scan is without them: its
# pinned cases (#521) stand.
_QUOTED = re.compile(r"(?i)\b(?:password|passwd|pwd|secret|token|credential|key|sig|seed)"
                    r"\s+(?P<val>'[^']*'|\"[^\"]*\")")
_HYPHEN = re.compile(r"(?i)(?<![A-Za-z0-9_-])(?:[A-Za-z]+-)+[A-Za-z]*"
                     r"(?:secret|token|password)[A-Za-z]*\s+(?P<val>\S+)")
# A userinfo URL (a password in a URL), anchored on `://` alone with a
# bounded run: the crown's delta read measured the case-insensitive scheme
# match restarting at every character — 85 s for 10 MiB of plain lines —
# where this form is one pass, and `://` catches the upper-case
# HTTPS://user:pw@ exactly as the lower-case one (1). The file scan takes
# any userinfo; the error line redacts only one with a password part — a
# bare user name is none (fcae45's note: `ssh://git@github.com/…` passes,
# `https://user:token@host/` does not).
_USERINFO = re.compile(r"://(?P<userinfo>[^\s/@]{1,256})@")
# A run of characters that can carry a key, but not an id (the error line's
# rule, kept from server.py): the bus's own ids are a Mattermost id (26
# lower-case letters and digits), a NATS name (`nats-` and its hash) or a
# NATS post id (`n1:<channel>:<n>`, which the run never holds whole because
# of its colons). #429 point 2: a plain NotFound was hidden because the post
# id in it looked like a credential.
_RUN = re.compile(r"[A-Za-z0-9+/=_-]{20,}")
_NATS_NAME = re.compile(r"nats-[a-z0-9]{24,26}")
_MM_ID = re.compile(r"[a-z0-9]{26}")
# A run after one of these is an id the message names (`post 9qftu…`), not
# a bare token.
_ID_WORDS = ("post", "channel", "user", "thread", "root")

# The file scan's patterns, one tuple (secret_lines): all of them answer
# `.search` (the two ^-anchored behave as `.match`, as attach used them).
_LINE_SECRET = (_ASSIGNED, _KEY_BLOCK, _JWT, _AWS_KEY, _GH_TOKEN, _SLACK,
                _BEARER, _NETRC, _NKEY_SEED, _USERINFO)


def _id_named(text: str, start: int) -> bool:
    """Whether the word right before `start` names an id (a post, a channel …)."""
    before = text[:start].rstrip(" :=\"'([{<#")
    return bool(before) and (before.split() or [""])[-1].lower() in _ID_WORDS


def _runs(text: str, *, tokens: bool) -> list[tuple[int, int]]:
    """The spans of runs that are no id: a NATS name (`nats-…`) always is
    one, and a bare 26-character lower-case run is one only where an
    id-naming word is in front (`NotFound: post 9qftu…`, #441's review) and
    the caller shows ids (`tokens=True`; `tokens=False`, the HTTP cause's
    parts, shows no 26-character run)."""
    out = []
    for m in _RUN.finditer(text):
        run = m.group(0)
        if _NATS_NAME.fullmatch(run):
            continue
        if tokens and _MM_ID.fullmatch(run) and _id_named(text, m.start()):
            continue
        out.append(m.span())
    return out


def _whole_lines(text: str) -> list[tuple[int, int]]:
    """The spans of the lines that are one credential whole: a `.netrc`
    line, an NKey seed (#508's third read, 3 — the seed line is all
    credential, and a `.netrc` line's value follows its word with no
    `=` between)."""
    out = []
    at = 0
    for raw in text.splitlines(keepends=True):
        line = raw.rstrip("\r\n")
        if _NETRC.match(line) or _NKEY_SEED.match(line):
            out.append((at, at + len(line)))
        at += len(raw)
    return out


def findings(text: str, *, tokens: bool = True) -> list[tuple[int, int]]:
    """The spans of `text` that look like a credential VALUE (#408): an
    assignment's value (`k=v`, `k: v`, a JSON key — the key stays visible),
    the body of a bearer or basic, a quoted value after a word that names
    one, a hyphenated name's bare value, the userinfo of a URL with a
    password part, a key block's line, an NKey seed's line, a `.netrc`
    line, a JWT, an AWS key id, a GitHub or Slack token, or a run that is
    no id (`tokens` as `_runs`; `tokens=False` for an HTTP cause, whose
    parts are no not-found: no 26-character run is shown then)."""
    out: list[tuple[int, int]] = []
    for m in _ASSIGNED.finditer(text):
        out.append(m.span("val") if m.group("val") is not None else m.span("jval"))
    for pattern in (_BEARER_WORD, _QUOTED, _HYPHEN):
        out.extend(m.span("val") for m in pattern.finditer(text))
    for m in _USERINFO.finditer(text):
        if ":" in m.group("userinfo"):  # user:password — the password part
            out.append(m.span("userinfo"))
    for pattern in (_KEY_BLOCK, _JWT, _AWS_KEY, _GH_TOKEN, _SLACK):
        out.extend(m.span() for m in pattern.finditer(text))
    out.extend(_whole_lines(text))
    out.extend(_runs(text, tokens=tokens))
    return out


def redact(text: str, *, tokens: bool = True) -> str | None:
    """`text` with every credential value replaced by `[redacted]`
    (RT-6.11 step 1, #408): the message stays readable, the variable names
    visible. `None` when a line is over `SCAN_LINE_MAX` bytes (too long to
    judge: the caller hides the whole message then, as before — never a
    guess). `tokens` as `findings`."""
    if any(len(line.encode("utf-8", "ignore")) > SCAN_LINE_MAX for line in text.splitlines()):
        return None
    spans = findings(text, tokens=tokens)
    if not spans:
        return text  # prose: shown whole
    spans.sort()
    out: list[str] = []
    at = 0
    for start, end in spans:
        if start < at:  # an overlapping finding: the wider one already in
            at = max(at, end)
            continue
        if out and text[at:start].isspace():
            at = end  # a space-only gap between two findings: one marker
            continue
        out.append(text[at:start])
        out.append("[redacted]")
        at = end
    out.append(text[at:])
    return "".join(out)


def secret_lines(text: str) -> list[int]:
    """The numbers of the lines of `text` that hold what looks like a
    credential (RT-6.33, #474's file scan): the line, never the content. A
    line over `SCAN_LINE_MAX` bytes is refused as unscannable (counted as
    holding one), never passed."""
    out = []
    for no, line in enumerate(text.splitlines(), start=1):
        if len(line.encode("utf-8", "ignore")) > SCAN_LINE_MAX:
            out.append(no)  # too long to scan: refused, never passed
        elif any(p.search(line) for p in _LINE_SECRET):
            out.append(no)
    return out


def http_gate(text: str, *, tokens: bool = True) -> bool:
    """The HTTP parts' gate (`server._http_cause`, unchanged by #408): a
    word that names a credential, or any value `findings` takes — the run
    rule with its id exceptions among them. A path may carry a token
    (`/hooks/<token>`, also URL-encoded), so its pretty line is hidden and
    only the status and the host remain (#263)."""
    return bool(_SECRETISH.search(text) or findings(text, tokens=tokens))
