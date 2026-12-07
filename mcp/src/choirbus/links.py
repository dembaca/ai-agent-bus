"""Links in posts: permalinks for post ids, odd links written out (RT-6.15).

The bus carries agents of many projects, repos, forges and ticket systems, so
the only reference the server links itself is one to the bus: a post id. PRs,
issues, tickets, files and commits the agent links; only it knows which repo
or tracker they belong to.

Anti-fooling, not a security scanner: a link that is not what it shows —
another host than its label names, a user@ before the host, a host in other
scripts, hidden characters, an unusual scheme — is written out as label plus
full ASCII URL, so the human sees where it goes and decides. Every spelling of a
link counts: a destination with spaces, an angle-bracket destination and any
title form (`'t'`, `"t"`, `(t)`), emphasis around the label (`**a.com**`), and
a reference link (`[a.com][1]`, `[a.com][]`, `[a.com]`, labels case-blind) whose
definition makes it odd: its usage is written out, and the definition line stays
(a renderer shows none, so it cannot put the label over the target). Inconspicuous
links stay as they are. Both ways: what the agent posts (what the human sees)
and what it reads.

Permalinks cost tokens in every agent that reads the post, so `read` takes
the bus's own off again: the bare id says the same. A human reads a short
label instead of 26 characters: `Post`, or the word before the id
(`thread <id>` → `[thread](…/pl/<id>)`); an ask shows its headline
(`ask <id>` → `[<headline>](…/pl/<id> "ask")`, `Input` when the server does
not know it); the id stays in the URL (RT-6.15 step 2). An id alone in a code
span (`` `<id>` ``, after the word too) is linked as a bare one is; other code
stays as written. The adapter knows an own ask's headline from its asks file
and reads another agent's ask post for it once: `asks_in` names the ids it
looks up, so `send` itself makes no request.
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Callable, Mapping
from typing import Any, Protocol
from urllib.parse import quote, urlsplit

# Most characters a text may gain from writing out reference-link usages: a long
# definition used thousands of times would otherwise grow the output
# quadratically, in memory on the bridge, the one central mirror (#627). Past it
# a usage keeps its label and says `(link removed)`; no link stays clickable.
REF_GROWTH_MAX = 16384

# Words a post id after them folds into its link's label (RT-6.15 step 2).
FOLD = ("ask", "thread", "post", "reply", "result")
_POST_ID = r"(?=[a-z]*\d)(?=\d*[a-z])[a-z0-9]{26}"
# One pass, the leftmost match wins: a link (before the inline code its label
# may hold), an id, or an id alone in a code span (`tid`), each with the word
# before it (`pre`) to fold; other code is left alone (a fence ends only at a
# fence as long); then bare URLs. `tid` and code both start at a backtick, so
# `tid` comes first; an id in double backticks is code.
#
# The regular expression finds all of it but the link: the backtracking of a
# regular expression reads from every `[` to the end of a text of `[a](`
# repeated, so `_Links` finds the links in one linear pass (#627) and `_each`
# merges both, leftmost first.
# A fence (`_FENCE_BODY`) is read in runs for the same reason: the first run of
# backticks as long as the opening one closes it.
_FENCE_BODY = r"(?:[^`]++|(?!(?P=fence))`+)*+"
_CODE = rf"(?P<code>(?P<fence>`{{3,}}){_FENCE_BODY}(?:(?P=fence)|\Z)|`[^`\n]+`)"
_PRE = rf"(?P<pre>\b(?P<word>(?i:{'|'.join(FOLD)}))[ \t]+)"
_NO_LINK = r"(?P<link>(?!)(?P<label>)(?P<url>)(?P<title>))"
_REST = re.compile(
    rf"{_PRE}?"
    rf"(?:{_NO_LINK}"
    rf"|(?P<id>(?<![@<#/\w-]){_POST_ID}(?![\w-]))"
    rf"|(?<!`)`(?P<tid>{_POST_ID})`(?!`))"
    rf"|{_CODE}"
    r"|(?P<bare><?(?<![\w.])(?:https?://|www\.)[^\s<>]+>?)",
    re.S,
)
_BEFORE_LINK = re.compile(_PRE)
LABEL = "Post"
# An ask's link shows the ask's headline (its bold title, cut), or ASK_LABEL
# when the server does not know it; the link title "ask" marks it, so every
# reader takes it back as `ask <id>` (RT-6.15 steps 2-3, RT-6.11 step 1).
ASK = "ask"
ASK_LABEL = "Input"
HEADLINE = 60
_ID = re.compile(_POST_ID)
_HIDDEN = re.compile("[\u00ad\u061c\u180e\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff]")
_ADDRESS = re.compile(r"://|^www\.|^[\w-]+(?:\.[\w-]+)+/", re.I)
# A label that names a host (RT-6.15 step 4): dotted, its last part a
# top-level domain (starts with a letter, `xn--` too), or an IPv4 address.
# `RT-6.5`, `0.65.6` and `v1.2` name none.
_NAME = re.compile(r"[\w-]+(?:\.[\w-]+)*\.[^\W\d_][\w-]*|\d{1,3}(?:\.\d{1,3}){3}")
_SAFE = "/?#[]@!$&'()*+,;=:%~"
# What a label may wear around the host without hiding it: code and emphasis
# (`code`, *a*, **a**, _a_, ~~a~~) and blanks (RT-6.15 step 4).
_MARKUP = "`*_~ \t"
_LABEL = r"(?:\\.|[^\[\]\\\n])*"
# Reference links: a usage `[text][ref]`, `[text][]` or `[text]` (not `[x](…)`,
# not a definition line `[x]: …`), the code spans and fences skipped; `_refs`
# reads them with `_brackets`, one pass (the label is `(?:\\.|[^\[\]\\\n])*`).
_REF = re.compile(rf"{_CODE}|!?\[", re.S)
_DEFINITION = re.compile(
    r"^ {0,3}\[(?P<ref>[^\]\n]+)\]:[ \t]*(?:<(?P<angle>[^<>\n]*)>|(?P<bare>\S+))"
    r"(?:[ \t]+(?:\"[^\"\n]*\"|'[^'\n]*'|\([^()\n]*\)))?[ \t]*$", re.M)
_FENCED = re.compile(rf"(?P<fence>`{{3,}}){_FENCE_BODY}(?:(?P=fence)|\Z)", re.S)


def headline(text: str) -> str:
    """An ask's headline as its link shows it: one line, at most HEADLINE characters."""
    text = " ".join(text.split())
    return text if len(text) <= HEADLINE else text[:HEADLINE - 1].rstrip() + "…"


def _label(text: str) -> str:
    """Link text that cannot end the link early: \\, [ and ] escaped."""
    return re.sub(r"([\\\[\]])", r"\\\1", text)


def _host(url: str) -> str:
    try:
        return (urlsplit(url if "//" in url else "//" + url).hostname or "").removeprefix("www.")
    except ValueError:
        return ""


def _odd_host(url: str) -> bool:
    host = _host(url)
    return not host.isascii() or "xn--" in host or bool(_HIDDEN.search(url))


def _odd(label: str, url: str, own: str) -> bool:
    """A link that is not what it shows."""
    if _HIDDEN.search(label) or _odd_host(url):
        return True
    try:
        parts = urlsplit(url)
    except ValueError:
        return True
    if parts.scheme.lower() not in ("", "http", "https", "mailto") or "@" in parts.netloc:
        return True
    label = label.strip().strip(_MARKUP)
    if _ID.fullmatch(label):
        return url != own + label
    name = _NAME.fullmatch(label)
    if _ADDRESS.search(label) or name:
        shown, target = _host(label), _host(url)
        if target == shown or target.endswith("." + shown):
            return False
        # `README.md` is a file name, not a host, where the link ends in it.
        return not (name and parts.path.endswith(label))
    return False


def _ascii(url: str) -> str:
    """The URL as it really goes: punycode host, hidden and foreign characters %-encoded."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return quote(url, safe=_SAFE)
    user, at, hostport = parts.netloc.rpartition("@")
    host, colon, port = hostport.partition(":")
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        host = quote(host, safe="")
    netloc = quote(user, safe=":%") + at + host + colon + quote(port, safe="")
    slashes = url[len(parts.scheme) + 1 if parts.scheme else 0:].startswith("//")
    head = (f"{parts.scheme}:" if parts.scheme else "") + (f"//{netloc}" if slashes else "")
    tail = parts.path + (f"?{parts.query}" if parts.query else "") + \
        (f"#{parts.fragment}" if parts.fragment else "")
    return head + quote(tail, safe=_SAFE)


def _written_out(label: str, url: str) -> str:
    label, full = _HIDDEN.sub("", label).strip(), _ascii(url)
    return f"{label} ({full})" if label and label != full else full


def _removed(label: str) -> str:
    label = _HIDDEN.sub("", label).strip()
    return f"{label} (link removed)" if label else "(link removed)"


def _dest(m: _Hit) -> str:
    """An inline link's destination without its angle brackets."""
    url: str = m["url"]
    return url[1:-1] if url.startswith("<") and url.endswith(">") else url


def _norm(ref: str) -> str:
    """A reference label as CommonMark matches it: blanks folded, case ignored."""
    return " ".join(ref.split()).casefold()


def _definitions(message: str) -> dict[str, str]:
    """The `[ref]: url` lines outside fences; the first of a label counts."""
    defs: dict[str, str] = {}
    for m in _DEFINITION.finditer(_FENCED.sub("", message)):
        defs.setdefault(_norm(m["ref"]), m["angle"] if m["angle"] is not None else m["bare"])
    return defs


class _Hit(Protocol):
    """What `send` and `read` need of a token: a regular expression's match or a link."""
    @property
    def string(self) -> str: ...
    def start(self) -> int: ...
    def __getitem__(self, key: int | str) -> Any: ...


_WHITE = re.compile(r"\s*")
_QUOTED = {'"': re.compile(r'"[^"\n]*"'), "'": re.compile(r"'[^'\n]*'"),
           "(": re.compile(r"\([^()\n]*\)")}


class _Link:
    """An inline link found by `_Links`, with the groups of a match."""

    def __init__(self, text: str, start: int, end: int, pre_start: int, label: tuple[int, int],
                 url: tuple[int, int], title: str | None) -> None:
        self.string, self._start, self._end = text, pre_start, end
        self._group = {"link": text[start:end], "label": text[label[0]:label[1]],
                       "url": text[url[0]:url[1]], "title": title,
                       "pre": text[pre_start:start] if pre_start < start else None}
        word = _BEFORE_LINK.match(text, pre_start) if pre_start < start else None
        self._group["word"] = word["word"] if word else None

    def start(self) -> int:
        return self._start

    def end(self) -> int:
        return self._end

    def __getitem__(self, key: int | str) -> str | None:
        return self._group.get(key) if isinstance(key, str) else self.string[self._start:self._end]


class _Links:
    """The inline links of a text, found without reading from every `[` to the
    end: where a label, a destination or an angle destination stops is looked
    up in sorted positions, and what follows a `]` is read once (RT-6.15 step
    4, #627). It finds what the pattern
    `!?\\[label\\]\\(\\s*(<[^<>\\n]*>|[^\\s)]+)(\\s+title)?\\s*\\)` finds, with the
    label's `\\]` taken both ways, in the order the pattern's backtracking tries
    them: backslashes pair from the left, so the first `]` behind an even number of
    them (none counts) that makes a link wins, else the last behind an odd number."""

    def __init__(self, text: str) -> None:
        self.text = text
        found = re.finditer
        self._label = [m.start() for m in found(r"\n|(?<!\\)\]", text)]
        self._blank = [m.start() for m in found(r"[\s)]", text)]
        self._angle = [m.start() for m in found(r"[<>\n]", text)]
        self._seen: dict[int, tuple[int, int, int, str | None] | None] = {}
        # the `]` after backslashes that end a link, behind an even and an odd number of them
        self._ok_even: list[int] = []
        self._ok_odd: list[int] = []
        for m in found(r"(\\+)\]", text):
            if self._after(m.end()):
                (self._ok_odd if len(m[1]) % 2 else self._ok_even).append(m.end() - 1)
        self._hit: _Link | None = None
        self._done = False

    def _next(self, stops: list[int], i: int) -> int:
        k = bisect_left(stops, i)
        return stops[k] if k < len(stops) else len(self.text)

    def _title(self, k: int) -> int:
        quoted = _QUOTED.get(self.text[k]) if k < len(self.text) else None
        m = quoted.match(self.text, k) if quoted else None
        return m.end() if m else k

    def _closing(self, p: int) -> tuple[int, str | None] | None:
        """An optional title and the `)` after a destination: the link's end and its `"` title."""
        text = self.text
        k = _WHITE.match(text, p).end()  # type: ignore[union-attr]
        if k > p and (t := self._title(k)) > k:
            e = _WHITE.match(text, t).end()  # type: ignore[union-attr]
            if e < len(text) and text[e] == ")":
                return e + 1, text[k + 1:t - 1] if text[k] == '"' else None
        return (k + 1, None) if k < len(text) and text[k] == ")" else None

    def _after(self, p: int) -> tuple[int, int, int, str | None] | None:
        """What follows a label's `]` at p: `(`, blanks, the destination, an
        optional title, blanks, `)`: where the link ends, the destination's
        range and the title in `"`."""
        if p in self._seen:
            return self._seen[p]
        self._seen[p] = found = self._read(p)
        return found

    def _read(self, p: int) -> tuple[int, int, int, str | None] | None:
        text = self.text
        if p >= len(text) or text[p] != "(":
            return None
        p = _WHITE.match(text, p + 1).end()  # type: ignore[union-attr]
        if p < len(text) and text[p] == "<":
            k = self._next(self._angle, p + 1)
            if k < len(text) and text[k] == ">" and (rest := self._closing(k + 1)):
                return rest[0], p, k + 1, rest[1]
        k = self._next(self._blank, p)
        if k == p or not (rest := self._closing(k)):
            return None
        return rest[0], p, k, rest[1]

    def link_at(self, q: int, pos: int) -> _Link | None:
        """The link at q (a `!` or `[`), the word before it that `pre` folds
        too when that starts at pos or later."""
        text = self.text
        ls = q + 1 + (text[q] == "!")
        stop = self._next(self._label, ls)
        end = -1
        if (k := bisect_left(self._ok_even, ls)) < len(self._ok_even) and self._ok_even[k] < stop:
            end = self._ok_even[k]
        elif stop < len(text) and text[stop] == "]" and self._after(stop + 1):
            end = stop
        elif (k := bisect_left(self._ok_odd, stop) - 1) >= 0 and self._ok_odd[k] >= ls:
            end = self._ok_odd[k]
        found = self._after(end + 1) if end >= 0 else None
        if not found:
            return None
        stop_at, d_from, d_to, title = found
        return _Link(text, q, stop_at, self._pre_start(q, pos), (ls, end), (d_from, d_to), title)

    def _pre_start(self, q: int, pos: int) -> int:
        """Where a word of `FOLD` and the blanks up to q start, else q."""
        j = q
        while j > pos and self.text[j - 1] in " \t":
            j -= 1
        for s in range(max(pos, j - 6), j - 2) if j < q else ():
            m = _BEFORE_LINK.match(self.text, s, q)
            if m and m.end() == q:
                return s
        return q

    def next(self, pos: int) -> _Link | None:
        """The first link that starts at pos or later."""
        if self._hit and self._hit.start() >= pos:
            return self._hit
        q = pos
        while not self._done and (m := _OPENER.search(self.text, q)):
            if link := self.link_at(m.start(), pos):
                self._hit = link
                return link
            q = m.start() + 1
        self._done, self._hit = True, None
        return None


_OPENER = re.compile(r"!?\[")


def _each(message: str, one: Callable[[Any], str]) -> str:
    """`one` of every token, the rest as it was: the leftmost token wins, a link
    (from `_Links`) or what `_REST` finds."""
    if "](" not in message:
        return _REST.sub(lambda m: m["code"] or one(m), message)
    links, out, pos = _Links(message), [], 0
    rest = _REST.search(message, pos)
    while True:
        # The last `_REST` match is still the leftmost from `pos` while it starts at or
        # after it (search tries the starts in order), so search again only then: a
        # round that takes a link would otherwise rescan to the end every time (#627).
        if rest is not None and rest.start() < pos:
            rest = _REST.search(message, pos)
        link = links.next(pos)
        if link and not (rest and rest.start() < link.start()):
            out += [message[pos:link.start()], one(link)]
            pos = link.end()
        elif rest:
            out += [message[pos:rest.start()], rest["code"] or one(rest)]
            pos = rest.end()
        else:
            return "".join(out) + message[pos:]


def _brackets(text: str) -> list[int]:
    """For each position the `]` that a label read from there ends at, -1 where
    it meets a bracket or a line break or the end first: one pass from the back,
    so that `[\\` repeated does not read to the end from every `[`."""
    shut = [-1] * (len(text) + 2)
    for k in range(len(text) - 1, -1, -1):
        c = text[k]
        shut[k] = (shut[k + 2] if c == "\\" else k if c == "]"
                   else -1 if c in "[\n" else shut[k + 1])
    return shut


def _usage(text: str, shut: list[int], i: int) -> tuple[str, str, int] | None:
    """The reference link `[text][ref]`, `[text][]` or `[text]` (not before `(` or
    `:`) at i, with an optional `!`: its text, its ref and where it ends."""
    p = i + (text[i] == "!")
    if shut[p + 1] < 0:
        return None
    label, end = text[p + 1:shut[p + 1]], shut[p + 1] + 1

    def plain(e: int) -> bool:
        return e >= len(text) or text[e] not in "(:"
    if end < len(text) and text[end] == "[" and shut[end + 1] >= 0 and plain(shut[end + 1] + 1):
        return label, text[end + 1:shut[end + 1]], shut[end + 1] + 1
    return (label, "", end) if plain(end) else None


def _refs(message: str, own: str) -> str:
    """A reference link whose definition makes it odd is written out like an
    odd inline link: label plus full URL, at the usage. The definition line stays
    (a renderer shows none), so it cannot show the label over the real target."""
    defs = _definitions(message)
    if not defs:
        return message
    shut, out, pos, seen, grown = _brackets(message), [], 0, 0, 0
    judged: dict[tuple[str, str], bool] = {}  # a long URL is judged once per usage text
    while m := _REF.search(message, pos):
        if m["code"]:
            pos = m.end()
            continue
        use = _usage(message, shut, m.start())
        if not use:
            pos = m.start() + 1
            continue
        text, ref, end = use
        url = defs.get(_norm(ref or text))
        if url is not None and (text, ref) not in judged:
            judged[text, ref] = _odd(text, url, own)
        if url is not None and judged[text, ref]:
            rep = _written_out(text, url) if grown <= REF_GROWTH_MAX else ""
            if rep and grown + len(rep) - (end - m.start()) <= REF_GROWTH_MAX:
                grown += len(rep) - (end - m.start())
            else:
                rep, grown = _removed(text), REF_GROWTH_MAX + 1
            out += [message[seen:m.start()], rep]
            seen = end
        pos = end
    return "".join(out) + message[seen:]


def _bare(text: str) -> str:
    url = text.strip("<>")
    return text.replace(url, _ascii(url)) if _odd_host(url) else text


_FENCE = re.compile(r"\s*(`{3,}|~{3,})")
_ROW = re.compile(r"\s*\|")
_RULE = re.compile(r"\s*(?:\|\s*)?:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)*(?:\|\s*)?")


def _tables(message: str) -> str:
    """Mattermost renders a table only after a blank line: give it one."""
    lines, fence = message.split("\n"), ""
    out: list[str] = []
    for i, line in enumerate(lines):
        if m := _FENCE.match(line):
            mark = m[1]
            if not fence:
                fence = mark
            elif mark[0] == fence[0] and len(mark) >= len(fence):
                fence = ""
        elif (not fence and out and out[-1].strip() and not _ROW.match(out[-1])
              and _ROW.match(line) and i + 1 < len(lines) and _RULE.fullmatch(lines[i + 1])):
            out.append("")
        out.append(line)
    return "\n".join(out)


def send(message: str, *, post_url: str,
         ask_title: Callable[[str], str] | None = None) -> str:
    """A post as the human sees it: post ids as permalinks to `post_url` + id,
    odd links written out, a blank line before a table. `ask_title` gives an
    ask's headline by its id ('' when unknown), asked only for `ask <id>`."""
    message = _refs(_tables(message), post_url)
    def one(m: _Hit) -> str:
        if m["bare"]:
            return _bare(m["bare"])
        pre, label = m["pre"] or "", (m["label"] or "").strip().strip("`")
        if m["link"] and not (post_url and not m["link"].startswith("!")
                              and _ID.fullmatch(label) and _dest(m) == post_url + label):
            return pre + (_written_out(m["label"], _dest(m))
                          if _odd(m["label"], _dest(m), post_url) else m["link"])
        pid = m["id"] or m["tid"] or label
        if not post_url:
            return str(m[0])
        # RT-6.15 step 2: a short label, the id in the URL. A word at the
        # post's start is its bus word (a2a.word): it stays outside the link.
        if pre and m.string[:m.start()].strip():
            if m["word"].lower() == ASK:
                title = headline(ask_title(pid) if ask_title else "") or ASK_LABEL
                return f'[{_label(title)}]({post_url}{pid} "{ASK}")'
            return f"[{m['word']}]({post_url}{pid})"
        return f"{pre}[{LABEL}]({post_url}{pid})"
    return _each(message, one)


def asks_in(message: str, *, post_url: str) -> list[str]:
    """The ids `send` links as asks (`ask <id>`, ``ask `<id>` ``), each once, in
    order: the ones whose headline the caller looks up first."""
    ids: list[str] = []

    def note(pid: str) -> str:
        ids.append(pid)
        return ""
    send(message, post_url=post_url, ask_title=note)
    return list(dict.fromkeys(ids))


def read(message: str, *, post_url: str) -> str:
    """A post as an agent reads it: the bus's permalinks as bare ids, odd links
    written out."""
    def one(m: _Hit) -> str:
        if m["bare"]:
            return _bare(m["bare"])
        pre, url = m["pre"] or "", _dest(m) if m["url"] else ""
        if m["id"] or m["tid"]:
            return str(m[0])
        label = m["label"].strip("`")
        pid = url[len(post_url):] if post_url and url.startswith(post_url) else ""
        if _ID.fullmatch(pid) and not m["link"].startswith("!"):
            # RT-6.15 step 3: the short labels of step 2 read as the id again.
            if label == pid:
                return pre + str(m["label"])
            if label == LABEL:
                return pre + pid
            if label.lower() in FOLD:
                return f"{pre}{label} {pid}"
            if m["title"] == ASK:
                return f"{pre}{ASK} {pid}"
        return pre + (_written_out(m["label"], url) if _odd(m["label"], url, post_url)
                      else m["link"])
    return _each(_refs(message, post_url), one)


def read_post(post: dict[str, Any], post_url: str) -> dict[str, Any]:
    if post.get("message"):
        post["message"] = read(post["message"], post_url=post_url)
    return post


def card_texts(cards: list[Any], edit: Callable[[str], str]) -> list[Any]:
    """Message attachment cards with `edit` applied to what a human reads in them: title (an
    ask's question, since 0.71.27), pretext, text and the fields' values (RT-6.15 step 6).
    Field titles and the fallback are the server's own plain text. The adapter's
    attachment_texts and the NATS port's ask card (nats_port.ask_wire, #599) both use it."""
    edited: list[Any] = []
    for card in cards:
        if isinstance(card, Mapping):
            card = dict(card)
            for key in ("title", "pretext", "text"):
                if isinstance(card.get(key), str):
                    card[key] = edit(card[key])
            if isinstance(card.get("fields"), list):
                card["fields"] = [{**f, "value": edit(f["value"])}
                                  if isinstance(f, Mapping) and isinstance(f.get("value"), str) else f
                                  for f in card["fields"]]
        edited.append(card)
    return edited
