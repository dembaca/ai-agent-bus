"""The full ask cards the console reads (#667 part 2, RT-6.43 steps 6 and 14).

An asking agent publishes the whole wording of each open ask on ``askcards.<home>.<agent>.<seq>``
in the stream ``ASKCARDS`` (``natsbus.ask_card_bytes_v2``: the ten keys of v 2, sorted, no
spaces). The login's own consumer delivers them on ``deliver.person.<login>.askcards``. The
console reads them with a strict decoder, and a card only counts for an ask its record (the
ask record of the same agent) lists too (``Fleet.asks``): it is the wording, never the list.

The body must re-encode to exactly the bytes received, so the console hashes what the agent
hashed. Kept: the newest delivery of each (home, agent, seq); at most ``PER_AGENT_MAX`` cards
per agent and ``CARDS_MAX`` overall, the lowest stream sequence dropped first.
"""
from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from typing import Any

from choirbus import natsbus
from choirbus.natsbus import parse_ack

log = logging.getLogger("console.askcards")

ASKCARDS_STREAM = "ASKCARDS"
ASKCARDS_PREFIX = "askcards"     # the login service's default; the console reads no other
PER_AGENT_MAX = 20
CARDS_MAX = 2000
_KEYS = frozenset({"v", "mm", "kind", "title", "asked", "context", "recommendation",
                   "decision", "where", "answers"})
_TEXTS = ("title", "context", "recommendation", "decision", "where")


def warn_prefix(environ: Mapping[str, str]) -> bool:
    """Logs once when the login service's setting names another ask cards prefix than the
    default (the console and the agents read only the default); True when it did."""
    prefix = environ.get("CB_AUTH_ASKCARDS_PREFIX")
    if prefix is None or prefix == ASKCARDS_PREFIX:
        return False
    log.warning("console: CB_AUTH_ASKCARDS_PREFIX is %r: the console and the agents read only "
                "%r, so no ask card will be shown", prefix, ASKCARDS_PREFIX)
    return True


class Refused(ValueError):
    """A delivery outside the rules; the text names the rule, never the body."""


def _no_constant(_name: str) -> Any:
    raise Refused("not a JSON number")


def _texts_ok(obj: dict[str, Any]) -> None:
    total = 0
    for key in _TEXTS:
        if not isinstance(obj[key], str):
            raise Refused(f"{key} is no text")
        total += len(obj[key])
    answers = obj["answers"]
    if not isinstance(answers, list) or len(answers) not in (0, 2, 3, 4):
        raise Refused("answers are none or two to four")
    for a in answers:
        if not isinstance(a, str) or not a or len(a) > natsbus.ASK_ANSWER_MAX:
            raise Refused("an answer is no text of 1 to 120 characters")
        total += len(a)
    if total > natsbus.ASK_CARD_TEXT_MAX:
        raise Refused("the texts are over their bound")


def _subject(subject: str) -> tuple[str, str, str]:
    t = subject.split(".")
    if (len(t) != 4 or t[0] != ASKCARDS_PREFIX or not natsbus.CHANNEL_RE.fullmatch(t[1])
            or not natsbus.agent_ok(t[2]) or not t[3].isascii() or not t[3].isdigit()
            or len(t[3]) > 18):
        raise Refused("not an ask card's subject")
    return t[1], t[2], t[3]


def decode_card(subject: str, data: bytes) -> tuple[str, str, int, natsbus.OpenAsk]:
    """(home, agent, seq, the ask) of one delivery, or Refused."""
    home, agent, seq = _subject(subject)
    if len(data) > natsbus.ASK_CARD_MAX_BYTES:
        raise Refused("over the card's byte bound")
    try:
        obj = json.loads(data.decode("utf-8"), parse_constant=_no_constant)
    except (ValueError, RecursionError):
        raise Refused("not JSON") from None
    if not isinstance(obj, dict) or set(obj) != _KEYS:
        raise Refused("not the ten keys")
    if type(obj["v"]) is not int or obj["v"] != 2:
        raise Refused("not v 2")
    if obj["mm"] != f"n1:{home}:{seq}":
        raise Refused("names another ask than its subject")
    if obj["kind"] not in natsbus.ASK_KINDS:
        raise Refused("kind is none the ask has")
    if type(obj["asked"]) is not int or obj["asked"] < 0:
        raise Refused("asked is no time")
    _texts_ok(obj)
    if json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                  ).encode("utf-8") != data:
        raise Refused("not the canonical bytes")
    ask = natsbus.OpenAsk(
        mm=obj["mm"], kind=obj["kind"], human=natsbus.NO_OWNER, title=obj["title"],
        asked=obj["asked"], answered=False, context=obj["context"],
        recommendation=obj["recommendation"], decision=obj["decision"], where=obj["where"],
        answers=tuple(obj["answers"]), chosen="", full=True)
    if natsbus.ask_card_bytes_v2(ask) != data:   # what the agent hashes is what we hash
        raise Refused("not what the agent's own card encodes to")
    return home, agent, int(seq), ask


class CardBook:
    """One session's full ask cards by (home, agent, ask sequence)."""

    def __init__(self, stream: str = ASKCARDS_STREAM,
                 count: Callable[[], None] | None = None) -> None:
        self.stream = stream
        self.count = count
        self._cards: dict[tuple[str, str, int], tuple[int, natsbus.OpenAsk]] = {}
        self._seqs: set[int] = set()
        self.refused = 0     # deliveries the strict decoder dropped

    def on_delivery(self, subject: str, data: bytes, reply: str | None, consumer: str) -> bool:
        """One delivery of this login's askcards consumer; True when a card was taken."""
        ack = parse_ack(reply, self.stream, consumer)
        if ack is None or ack.stream_seq in self._seqs:
            return False
        try:
            home, agent, seq, ask = decode_card(subject, data)
        except Refused as exc:
            self.refused += 1
            if self.count is not None:
                self.count()
            log.warning("console: an ask card dropped: %s", exc)
            return False
        key = (home, agent, seq)
        old = self._cards.get(key)
        if old is not None:
            if old[0] >= ack.stream_seq:
                return False
            self._seqs.discard(old[0])
        self._cards[key] = (ack.stream_seq, ask)
        self._seqs.add(ack.stream_seq)
        self._trim(home, agent)
        return key in self._cards

    def _drop(self, key: tuple[str, str, int]) -> None:
        self._seqs.discard(self._cards.pop(key)[0])

    def _trim(self, home: str, agent: str) -> None:
        mine = [k for k in self._cards if k[0] == home and k[1] == agent]
        while len(mine) > PER_AGENT_MAX:
            low = min(mine, key=lambda k: self._cards[k][0])
            mine.remove(low)
            self._drop(low)
        while len(self._cards) > CARDS_MAX:
            self._drop(min(self._cards, key=lambda k: self._cards[k][0]))

    def card(self, home: str, agent: str, seq: int) -> natsbus.OpenAsk | None:
        got = self._cards.get((home, agent, seq))
        return None if got is None else got[1]

    def __len__(self) -> int:
        return len(self._cards)
