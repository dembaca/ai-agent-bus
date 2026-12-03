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
- on an error line, the value of an assignment whose key names a secret (`k=v`, `k: v`,
  `"k": "v"`, `k => v`, `k := v`, `('k', 'v')`, `password 'x'`, `X-Enrollment-Secret abc123`;
  the key word not inside a word, so `monkey:` and `author:` pass): a quoted value to its closing
  (escape-aware) quote, a bare one to the next blank, unless a state word (`auth: none`,
  `token: expired`); after only blanks, a credential-looking value; under `code` or `key` only
  after `=`/`:` and a strong value (`exit code: 1` stays whole). A file's line takes #521's
  rule instead: its key list, any value;
- any other run of 20 or more key characters that is no id: a NATS name (`nats-…`) never is
  one, a 26-character Mattermost id only where a word naming an id stands before it
  (`post 9qftu…`, #429, #441), and a name-shaped run (`CB_BRIDGE_MM_ADMIN_TOKEN_FILE`, words
  joined by `_`, `-`, `.` or `/`) is no value either.

An error line then fails closed (the crown's read of #530): when a secret's word (`password`,
`token`, `auth`, `key`, `session` …, as a word or a name's last part, not inside a longer name
like `session_start` or `CB_MM_BOT_TOKEN_FILE`) is still followed by anything but [redacted], a
state word (also after `is`, `was`, `not` …) or the end, or a password's redacted value runs on
into more words, `redact` gives None and the caller hides the whole text. A pattern's miss then
costs readability, never the value.

Every pattern is anchored at a fixed token or has bounded repeats, so a scan runs in time
linear in the text (#508's third read: an unbounded `[a-z]*://` was quadratic). A line longer
than MAX_LINE is not judged: `redact` gives None (the caller hides the whole text) and
`secret_lines` names the line (the caller refuses it as unscannable)."""

from __future__ import annotations

import re
from collections.abc import Iterator

MAX_LINE = 4096
REDACTED = "[redacted]"

_KEY_BLOCK = re.compile(  # PEM, OPENSSH, PGP: to its END, whatever lies between, or to the end
    r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----"
    r"(?s:.{0,16384}?)(?:-----END [A-Z0-9 ]{0,40}-----|\Z)")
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
# The assignment on an error line (#408, fcae45's read of #530): the key word with a left boundary
# (no letter before it, except a camelCase capital: `apiKey`), so `monkey`, `assigned`, `keyword`
# pass, and a separator, a capital or the end right after it, so `author` passes; then `=`/`:` or
# blanks, then the value, a quoted one to its closing quote.
_STRONG_KEYS = (r"api[_-]?key|access[_-]?key|private[_-]?key|secret[_-]?key|client[_-]?secret"
                r"|refresh[_-]?token|mm[_-]?auth|authorization|passphrase|passwords?|passwd|pwd"
                r"|secrets?|tokens?|credentials?|enrollment|auth|cookies?|session|seed|signature|sig|jwt")
# A weak key needs `=`/`:` and a strong value: `exit code: 1`, `missing key: channel_id` (fcae45)
_WEAK_KEYS = r"code|key"
_PASSWORDS = frozenset({"password", "passwd", "pwd", "passphrase", "secret"})  # no prose exemption
_PUNCT = ".,;:)]}'\"\\"
_ASSIGNED = re.compile(
    r"(?:(?<![A-Za-z])|(?<=[a-z])(?=[A-Z]))"
    r"(?P<key>(?i:" + _STRONG_KEYS + "|" + _WEAK_KEYS + r"))(?![a-z])[A-Za-z0-9_.-]{0,40}"
    r"\\?[\"']?(?P<sep>[ \t]{0,3}(?::=|==|=>|[:=,])|[ \t]{1,3})[ \t]{0,3}"
    r"(?:\\?\"(?P<dq>(?:\\.|[^\"\\\n]){1,512}?)\\?\"|\\?'(?P<sq>(?:\\.|[^'\\\n]){1,512}?)\\?'"
    r"|(?P<bare>\S{1,512}))")
_WEAK = re.compile(r"(?i:" + _WEAK_KEYS + ")")
# A file's assignment (#521's rule, kept whole for the file scan): its own key list, any value after
# `=`/`:`, and a JSON key; `auth: none` and `cookie: chocolate chip` pass, `code`/`key` are no key.
_FILE_ASSIGNED = re.compile(
    r"(?i)(?:token|secret|secret_key|refresh_token|password|passwd|pwd|credential|authorization"
    r"|api_key|apikey|access_key|private_key|client_secret|mm_auth|enrollment)\s*[:=]\s*[\x21-\x7e]"
    r"|\"(?:password|secret|token|refresh_token|credential|api_key|client_secret|access_key"
    r"|secret_key)\"\s*:\s*\"")
_STATE_WORDS = frozenset({"none", "null", "nil", "true", "false", "yes", "no", "on", "off", "empty",
                          "unset", "missing", "required", "invalid", "expired", "ok", "set",
                          "given", "refused", "denied", "unknown", "absent", "present"})
_LETTER, _DIGIT = re.compile(r"[A-Za-z]"), re.compile(r"[0-9]")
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


def _strong_value(value: str) -> bool:
    """A weak key's value that is a credential: 16 characters and more, or 8 with a letter and a
    digit (`exit code: 1`, `status code: 500`, `missing key: channel_id` stay readable)."""
    return len(value) >= 16 or (len(value) >= 8 and bool(_LETTER.search(value))
                                and bool(_DIGIT.search(value)))


def _a_value(text: str, m: re.Match[str]) -> bool:
    """Whether an error line's assignment match holds a value to redact (see the module's list)."""
    if m.group("dq") is not None or m.group("sq") is not None:
        return True  # a quoted value always counts, to its closing quote
    key, value = m.group("key").lower().rstrip("s"), m.group("bare")
    assignment = m.group("sep").strip() != ""
    if value.strip(_PUNCT).lower() in _STATE_WORDS:
        return False
    value = value.rstrip(_PUNCT) or value  # `session_start failed:` - the colon is no part of it
    if _WEAK.fullmatch(key):
        return assignment and _strong_value(value)
    return assignment or _credential_like(value)


_HEADER_KEYS = frozenset({"authorization", "auth", "cookie", "cookies"})


def _assigned(text: str) -> Iterator[tuple[int, int]]:
    """An error line's assignments that hold a value to redact: the value's span, a quoted one's
    inside its quotes; under `authorization`, `auth` or `cookie` a bare value runs to the line's
    end (`Token <v>`, `Digest …, response=<v>`, `theme=dark; sid=<v>`)."""
    for m in _ASSIGNED.finditer(text):
        if _a_value(text, m):
            v = "dq" if m.group("dq") is not None else "sq" if m.group("sq") is not None else "bare"
            start, end = m.span(v)
            if v == "bare" and m.group("key").lower() in _HEADER_KEYS:
                end = _line_end(text, start)
            yield start, end


# The words the residue check looks for: at least the old gate's (`_SECRETISH`), so no line the old
# gate hid shows a value this pass did not judge (fcae45's read of #530, point 2).
_SECRET_PARTS = frozenset({
    "password", "passwords", "passwd", "pwd", "passphrase", "secret", "secrets", "token", "tokens",
    "authorization", "auth", "cookie", "cookies", "key", "keys", "credential", "credentials",
    "session", "sig", "seed", "code", "enrollment", "jwt", "bearer", "basic", "mmauth"})
_BUS_NAMES = frozenset({"session_start", "session_end"})  # the bus's own tools: names, not keys
_NAME_TOKEN = re.compile(r"[A-Za-z0-9_-]{1,128}")
_NAME_PART = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")
_SHORT_NUMBER = re.compile(r"[0-9]{1,3}")  # `exit code 1`, `status code: 500`
_LEAD = re.compile(r"[\s\"'\\:=,()\]{}<>;]*")  # never `[`: that starts [redacted]
_LINKS = frozenset({"is", "was", "are", "were", "be", "been", "not", "has", "had", "now"})


def _secret_name(token: str) -> str | None:
    """The secret's word a name token holds, or None. A lower-case or camelCase name counts by
    any of its parts (`password_hash`, `session_id`, `apiKey`), the bus's own `session_start`
    and `session_end` aside; an environment name only by its last part (`MM_REG_SECRET` counts,
    `CB_MM_BOT_TOKEN_FILE` is a name). A word glued to more letters (`keyword`, `monkey`) is none."""
    if token.lower() in _BUS_NAMES:
        return None
    parts = [w.lower() for piece in re.split(r"[_-]", token) for w in _NAME_PART.findall(piece)]
    if not parts:
        return None
    if _ENV_NAME.fullmatch(token):
        return parts[-1] if parts[-1] in _SECRET_PARTS else None
    return next((w for w in parts if w in _SECRET_PARTS), None)


def _settled(rest: str, word: str) -> bool:
    """Whether what follows a secret's word is settled: the end, [redacted] (a quoted one ended
    at its quote) with nothing after it but a state word or the end, or a state word (also after
    `is`, `was`, `not` …: `MM_REG_SECRET is required`, `the token was refused`); a `code` also by
    a number of at most three digits. Anything else may be a value: not settled."""
    rest = rest[_LEAD.match(rest).end():]  # type: ignore[union-attr]
    if rest.startswith(REDACTED):
        after = rest[len(REDACTED):]
        if after[:1] in ("\"", "'", "\\"):
            return True  # a quoted value ended at its quote
        rest = after[_LEAD.match(after).end():]  # type: ignore[union-attr]
    if not rest:
        return True
    words = [w.strip(_PUNCT).lower() for w in rest.split(None, 2)[:2]]
    if words[0] in _STATE_WORDS or (word == "code" and _SHORT_NUMBER.fullmatch(words[0])):
        return True
    return words[0] in _LINKS and len(words) > 1 and words[1] in _STATE_WORDS


def _residue(text: str) -> bool:
    """A secret's word in the redacted text still followed by something unjudged: hide the line."""
    for m in _NAME_TOKEN.finditer(text):
        word = _secret_name(m.group(0))
        if word is not None and not _settled(text[m.end():m.end() + 160], word):
            return True
    return False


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
    if file:
        for m in _FILE_ASSIGNED.finditer(text):
            yield m.span()  # the file scan names the line; nothing of it is shown
        return
    yield from _assigned(text)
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
    None when it cannot be judged: a line over MAX_LINE, or a secret's word that, after the
    redaction, is still followed by something other than [redacted], a state word or the end
    (fail closed: a pattern's miss then costs readability, never the value). The caller hides
    the whole text then."""
    spans = findings(text, named_ids=named_ids)
    if spans is None:
        return None
    out, at = [], 0
    for start, end in spans:
        out += [text[at:start], REDACTED]
        at = end
    out.append(text[at:])
    shown = "".join(out)
    return None if _residue(shown) else shown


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
