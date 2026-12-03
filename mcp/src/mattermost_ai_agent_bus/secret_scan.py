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
- any other run of 20 or more key characters that is no id: a NATS name (`nats-…`) never is
  one, a 26-character Mattermost id only where a word naming an id stands before it
  (`post 9qftu…`, #429, #441), and a name-shaped run (`CB_BRIDGE_MM_ADMIN_TOKEN_FILE`, words
  joined by `_`, `-`, `.` or `/`) is no value either;
- `curl -u <user>:<password>`.

On an error line a secret's stem decides, and nothing judges where a value ends (the crown's
design call on #530): a line holding one is redacted from the stem's word to the line's end, and
a quoted string or a credential-like token before it goes too. The stems, matched in any case:
`passw`, `passphrase`, `pwd`, `secret`, `token`, `cred`, `bearer`, `jwt`, `cookie`, `apikey`,
`signat`, `mmauth`, `auth` (not `author`) anywhere in a word; `sess`, `private`, `enroll` at a
word's or a name part's start; `sig`, `pw`, `basic`, `key`, `code`, `seed` as a whole part, `pass`
as a longer name's part or before `=`/`:` (the verb in `pass channel_id` is none); a `code`
directly before a number of at most three digits reads (`exit code 1`); `missing key: channel_id`
reads `missing [redacted]`, the cost the old gate paid too. One exemption, an allow-list and
no judgement: a stem's word stays when everything after it on the line is a word of the closed
list (`_CLOSED_WORDS`: states, `is`/`was`/`not`, `or`/`for`/`to` …), punctuation, the bus's own
`session_start`/`session_end` or a bare `CB_`/`MM_` name. So `bot token required (session_start or
CB_MM_BOT_TOKEN)` and `MM_REG_SECRET is required for session_start` read whole, while `token
expired: abc123` loses everything from `token` on. A file's line takes #521's rule instead (its
key list, any value after `=`/`:`, a JSON key), and no stem.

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


# The stems (the crown's list on #530, n1:ai-agent-bus-dev:7152/7154, and fcae45's n1:…:7156).
_STEM_ANY = re.compile(r"(?i)passw|passphrase|pwd|secret|token|cred|bearer|jwt|cookie"
                       r"|api[_-]?key|signat|mmauth|auth(?!or(?!iz))")  # `oauth`; never `author`
_STEM_START = ("sess", "private", "enroll")      # at a word's or a name part's start
# `key`, `code`, `seed` are stems like the others (fcae45's read of 65360205: judging their value
# again leaked); a `code` directly before a number of at most three digits reads (`exit code 1`).
_STEM_WHOLE = frozenset({"sig", "pw", "basic", "key", "keys", "code", "codes", "seed", "seeds"})
_SHORT_NUMBER = re.compile(r"[0-9]{1,3}")
# `pass` only as a longer name's part (`SMTP_PASS`) or before `=`/`:` (`pass=`): the verb in the
# bus's own errors (`pass channel_id`, `pass human`) is no secret.
_ASSIGN_NEXT = re.compile(r"[ \t]{0,3}[:=]")
# The closed list a stem's word may be followed by and still read (each word a test row).
_CLOSED_WORDS = _STATE_WORDS | frozenset({
    "is", "was", "are", "were", "be", "been", "not", "has", "had", "now",
    "or", "and", "for", "to", "of", "in", "on", "at", "by", "with", "from", "the", "a", "an"})
_BUS_NAMES = frozenset({"session_start", "session_end"})  # the bus's own tools: names, not keys
_BARE_ENV = re.compile(r"(?:CB|MM)_[A-Z0-9_]+")          # never any upper-case word (the crown)
_LINE_TOKEN = re.compile(r"[A-Za-z0-9_./-]{1,256}|\S")
_NAME_PART = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")
_QUOTED = re.compile(r"'[^'\n]{0,512}'|\"[^\"\n]{0,512}\"")


def _parts(word: str) -> list[str]:
    """A word's name parts, lower case: split at `_`, `.`, `-`, `/` and camelCase humps."""
    return [w.lower() for piece in re.split(r"[_./-]", word) for w in _NAME_PART.findall(piece)]


def _a_stem(word: str, rest: str) -> bool:
    """Whether a word holds a secret's stem (see the module's list)."""
    if word.lower() in _BUS_NAMES:
        return False
    if _STEM_ANY.search(word):
        return True
    parts = _parts(word)
    for part in parts:
        if part in _STEM_WHOLE or part.startswith(_STEM_START):
            return True
        if part == "pass" and (len(parts) > 1 or _ASSIGN_NEXT.match(rest)):
            return True
    return False


def _closed(token: str) -> bool:
    """A token a stem's word may be followed by and still read: punctuation, a word of the closed
    list, the bus's own name, a bare `CB_`/`MM_` name."""
    if len(token) == 1 and not token.isalnum() and token not in ("'", "\""):
        return True
    return token.lower() in _CLOSED_WORDS or token in _BUS_NAMES or bool(_BARE_ENV.fullmatch(token))


def _credential_token(token: str) -> bool:
    """A token before a stem that may be its value: a letter and a digit, a capital after the first
    letter beside lower case, or 16 characters and more; never the bus's names."""
    if token in _BUS_NAMES or _BARE_ENV.fullmatch(token) or not token[0].isalnum():
        return False
    mixed = any(c.isupper() for c in token[1:]) and any(c.islower() for c in token)
    return len(token) >= 16 or mixed or (bool(_LETTER.search(token)) and bool(_DIGIT.search(token)))


def _stem_spans(line: str, offset: int) -> Iterator[tuple[int, int]]:
    """An error line's stem rule: from the first counting stem's word to the line's end, and a
    quoted string or a credential-like token before it."""
    toks = list(_LINE_TOKEN.finditer(line))
    closed_after = [True] * (len(toks) + 1)  # every token from i on is on the closed list
    for i in range(len(toks) - 1, -1, -1):
        closed_after[i] = closed_after[i + 1] and _closed(toks[i].group(0))
    for i, m in enumerate(toks):
        word = m.group(0)
        if not (word[0].isalnum() or word[0] == "_") or not _a_stem(word, line[m.end():]):
            continue
        # a value before a stem goes, also before one that reads (`'hunter2' is not a valid password`)
        yield from _before(line, offset, toks[:i], m.start())
        if not closed_after[i + 1] and not _short_code(word, toks, i):
            yield offset + m.start(), offset + len(line)
            return


def _short_code(word: str, toks: list[re.Match[str]], i: int) -> bool:
    """A `code` directly (punctuation aside) before a number of at most three digits: an exit or
    status code, which reads (`exit code 1`, `status code: 500 from upstream`)."""
    if "code" not in _parts(word) and "codes" not in _parts(word):
        return False
    for m in toks[i + 1:]:
        tok = m.group(0)
        if len(tok) == 1 and not tok.isalnum():
            continue
        return bool(_SHORT_NUMBER.fullmatch(tok))
    return False


def _before(line: str, offset: int, toks: list[re.Match[str]], end: int) -> Iterator[tuple[int, int]]:
    """The quoted strings and credential-like tokens of a line before a stem's word."""
    for q in _QUOTED.finditer(line, 0, end):
        yield offset + q.start(), offset + q.end()
    for b in toks:
        if _credential_token(b.group(0)):
            yield offset + b.start(), offset + b.end()


def _stems(text: str) -> Iterator[tuple[int, int]]:
    at = 0
    for line in text.split("\n"):
        yield from _stem_spans(line, at)
        at += len(line) + 1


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
    for m in _CURL_USER.finditer(text):
        yield m.span(1)
    yield from _stems(text)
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
    """`text` with every credential-shaped value and every line's tail from a secret's stem
    replaced by REDACTED, the rest unchanged; None when it cannot be judged (a line over
    MAX_LINE): the caller hides the whole text then. Named limits: a line is judged alone, so a
    value on the line after a stem's line is not this rule's (`_cause_text` joins a cause's lines
    into one first); an unquoted all-lower-case value before a stem that reads is shown; `pass` as
    a bare word before a value is no stem (the bus's own `pass channel_id`)."""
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
