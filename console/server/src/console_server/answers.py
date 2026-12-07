"""A person's answer to an agent's ask from the console (RT-6.43 step 14, RT-6.11 step 8,
#285; the ADR-015 addition of 2026-12-05 "answering an ask from the console").

The browser posts ``{"ask":"n1:<home>:<n>","choice":"go|no|A|B|C|D","card":"<sha256>"}`` to
``POST /v1/asks/answer``; the server publishes ``{"v":1,"kind":"answer","ask":<n>,
"choice":…,"card":…,"name":…}`` on ``<bus>.ans.<home>.<anchor>`` with the person's own NATS
credential. The anchor comes from the login's own record, never from the browser; the body's
``name`` is display only (the asking MCP server checks its form and drops it).

Pure here: the request's decoder, which choices an ask offers, the body (checked with the MCP
server's own decoder before it goes out), the login's age, and the bounds: six answers a
minute per person, one per ten seconds per person and ask, and a repeat within a minute
answered from the first result without a second publish. The fleet finds the ask, the reader
publishes, the app wires the route.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

from choirbus import ids, natsbus
from choirbus.natsbus import ANSWER_CHOICES, card_text

REQUEST_MAX = 512             # bytes of the browser's body
LOGIN_FRESH_SEC = 600.0       # the person's login (Keycloak's auth_time) at most 10 min old
LOGIN_SKEW_SEC = 60.0         # an auth_time may lie this far ahead of the server's clock
PER_MINUTE = 6                # answers a person publishes within RATE_WINDOW_SEC
RATE_WINDOW_SEC = 60.0
PER_ASK_SEC = 10.0            # one answer per person and ask this often
REPEAT_SEC = 60.0             # the same person, ask and choice: the first result, no publish
PEOPLE_MAX = 1024             # people whose times are kept (a flood clears, never grows)
REPEATS_MAX = 4096            # remembered results
CONFIRM_WAIT_SEC = 5.0        # how long the route waits for the ask record to show the answer
# The first release whose MCP server reads a console answer (#598): an older agent has no
# consumer filter on <bus>.ans, so an answer to it would be lost without a word.
ANSWER_RELEASE = (0, 111, 0)
# The first release whose MCP server takes a console answer over the v2 hash of a full card (#667).
FULL_CARD_RELEASE = (0, 113, 0)
_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_CARD_HASH = re.compile(r"[0-9a-f]{64}")
_KEYS = {"ask", "choice", "card"}
_LETTERS = ("A", "B", "C", "D")


class BadRequest(ValueError):
    """The browser's body is not an answer request; the text names the rule, never the body."""


@dataclass(frozen=True)
class Request:
    ask: str       # n1:<home>:<n>
    home: str
    seq: int
    choice: str    # one of ANSWER_CHOICES
    card: str      # the SHA-256 the browser showed


def decode_request(raw: bytes) -> Request:
    """Strict: a JSON object of exactly ``ask``, ``choice`` and ``card``, at most REQUEST_MAX
    bytes, the ask an ask over NATS (``n1:<home>:<n>``: a Mattermost ask is answered in the
    chat), the choice one of ANSWER_CHOICES, the card 64 lower-case hex characters."""
    if len(raw) > REQUEST_MAX:
        raise BadRequest("the answer's body is larger than 512 bytes")
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicates)
    except (UnicodeDecodeError, ValueError):
        raise BadRequest("the body is no JSON object") from None
    if not isinstance(doc, dict) or set(doc) != _KEYS:
        raise BadRequest("the body takes exactly ask, choice and card")
    ask, choice, card = doc["ask"], doc["choice"], doc["card"]
    m = ids.NATS_POST.fullmatch(ask) if isinstance(ask, str) else None
    if m is None:
        raise BadRequest("ask: an ask over NATS, n1:<home>:<n>")
    if not isinstance(choice, str) or choice not in ANSWER_CHOICES:
        raise BadRequest("choice: one of go, no, A, B, C, D")
    if not isinstance(card, str) or not _CARD_HASH.fullmatch(card):
        raise BadRequest("card: the SHA-256 of the ask's card, 64 lower-case hex")
    return Request(ask=ask, home=m["channel"], seq=int(m["seq"]), choice=choice, card=card)


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("a duplicate key")
        out[key] = value
    return out


def choices(answers: tuple[str, ...]) -> tuple[str, ...]:
    """The choices an ask offers (docs/protocol.md): go and no for no answers or two, A to
    the last letter for three or four."""
    if len(answers) in (3, 4):
        return _LETTERS[:len(answers)]
    return ("go", "no") if len(answers) in (0, 2) else ()


def chosen_text(answers: tuple[str, ...], choice: str) -> str:
    """The answer a choice stands for, as the ask record's ``chosen`` names it once the agent
    took it; "" for an ask without answers (its record shows only ``answered``)."""
    if len(answers) == 2:
        return answers[0] if choice == "go" else answers[1]
    if len(answers) in (3, 4):
        return answers[_LETTERS.index(choice)]
    return ""


def release_answers(version: str) -> bool:
    """Whether an agent's stated release reads console answers (ANSWER_RELEASE or later);
    False for none or an unreadable one."""
    m = _VERSION.fullmatch(version or "")
    return m is not None and tuple(int(x) for x in m.groups()) >= ANSWER_RELEASE


def release_full_cards(version: str) -> bool:
    """Whether an agent's stated release takes the v2 card hash (FULL_CARD_RELEASE or later);
    False for none or an unreadable one."""
    m = _VERSION.fullmatch(version or "")
    return m is not None and tuple(int(x) for x in m.groups()) >= FULL_CARD_RELEASE


def display_name(display: str, username: str) -> str:
    """The body's ``name``: the person's display name as one line the MCP server's decoder
    takes, else the username, else "operator". Display only: no agent trusts it."""
    for text in (display, username):
        line = card_text(text, natsbus.ANSWER_NAME_MAX) or ""
        if line and _encodes(line):
            return line
    return "operator"


def _encodes(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def body(req: Request, name: str) -> bytes:
    """The published body, decoded with the MCP server's own strict decoder before it goes out
    (``natsbus.decode_console_answer``): what an agent would drop is never sent."""
    out = json.dumps({"v": 1, "kind": "answer", "ask": req.seq, "choice": req.choice,
                      "card": req.card, "name": name},
                     ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    natsbus.decode_console_answer(out)
    return out


def login_fresh(auth_time: float, now: float | None = None) -> bool:
    """The person signed in at Keycloak at most LOGIN_FRESH_SEC ago (the token's
    ``auth_time``, which a refresh keeps); 0, a missing one, is never fresh."""
    at = time.time() if now is None else now
    return auth_time > 0 and -LOGIN_SKEW_SEC <= at - auth_time <= LOGIN_FRESH_SEC


def login_fresh_sec(auth_time: float, now: float | None = None) -> int:
    """The whole seconds left until the login is no longer fresh enough to answer
    (login_fresh), 0 when it is not fresh now. `/v1/me` hands it to the page, which
    shows "log in again" in place of the answer buttons once it runs out (RT-6.43
    step 14): a hint the browser counts down; the route checks every answer again,
    `answer_until` included."""
    at = time.time() if now is None else now
    if not login_fresh(auth_time, at):
        return 0
    return int(min(LOGIN_FRESH_SEC, auth_time + LOGIN_FRESH_SEC - at))


@dataclass(frozen=True)
class Result:
    status: int
    doc: dict[str, Any]


class Bounds:
    """The answers' bounds, per person (the token's ``sub``, over all of a person's logins):
    PER_MINUTE published in RATE_WINDOW_SEC, one per ask in PER_ASK_SEC, and a repeat (the
    same person, ask and choice) within REPEAT_SEC answered with the first result, its
    publish not made again; a repeat while the first still waits shares its result."""

    def __init__(self) -> None:
        self._times: dict[str, deque[float]] = {}
        self._per_ask: dict[tuple[str, str], float] = {}
        self._repeats: dict[tuple[str, str, str], tuple[float, asyncio.Future[Result]]] = {}

    def repeat(self, who: str, req: Request, now: float | None = None
               ) -> asyncio.Future[Result] | None:
        at = time.monotonic() if now is None else now
        held = self._repeats.get((who, req.ask, req.choice))
        if held is None or at - held[0] > REPEAT_SEC or held[1].cancelled():
            return None   # a first try that was cancelled (its client went) is no result
        return held[1]

    def take(self, who: str, req: Request, now: float | None = None
             ) -> asyncio.Future[Result] | None:
        """Reserve one publish for `who` on `req`: a future the route settles with its result,
        or None over a bound (nothing is reserved)."""
        at = time.monotonic() if now is None else now
        if who not in self._times and len(self._times) >= PEOPLE_MAX:
            self._times.clear()
            self._per_ask.clear()
        seen = self._times.setdefault(who, deque())
        while seen and at - seen[0] > RATE_WINDOW_SEC:
            seen.popleft()
        last = self._per_ask.get((who, req.ask))
        if len(seen) >= PER_MINUTE or (last is not None and at - last < PER_ASK_SEC):
            return None
        seen.append(at)
        self._per_ask[(who, req.ask)] = at
        if len(self._repeats) >= REPEATS_MAX:
            self._sweep(at)
        future: asyncio.Future[Result] = asyncio.get_running_loop().create_future()
        self._repeats[(who, req.ask, req.choice)] = (at, future)
        return future

    def forget(self, who: str, req: Request) -> None:
        """A reservation whose answer was not sent (refused before the publish): the next try
        is no repeat of it. Its rate slot stays taken."""
        self._repeats.pop((who, req.ask, req.choice), None)

    def _sweep(self, at: float) -> None:
        for key, (when, _f) in list(self._repeats.items()):
            if at - when > REPEAT_SEC:
                del self._repeats[key]
        if len(self._repeats) >= REPEATS_MAX:
            self._repeats.clear()
        for key2, when2 in list(self._per_ask.items()):
            if at - when2 >= PER_ASK_SEC:
                del self._per_ask[key2]
