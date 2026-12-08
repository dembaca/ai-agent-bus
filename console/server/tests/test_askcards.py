"""The full ask cards the console reads (#667 part 2, RT-6.43 steps 6 and 14): the strict
decoder, the book's caps, the rows `/v1/asks` hands with a card, and the answer check over
the v2 hash. The cards are the bytes an asking MCP server publishes
(`natsbus.ask_card_bytes_v2`); the records come from `natsbus.encode_ask_record`."""
from __future__ import annotations

import json
import logging
from typing import Any

import pytest

from choirbus.natsbus import (ASK_CARD_MAX_BYTES, OpenAsk, ask_card_bytes_v2, ask_card_sha256,
                              ask_card_sha256_v2)

from console_server import askcards
from console_server.askcards import CardBook
from console_server.fleet import Fleet
from console_server.nats_read import View
from test_answers import A, B, GO_ASK, NOW, fleet_of, go_ask, req, view_of

HOME = "dev"
LONG = ("Merge the whole release train into main, step by step. " * 60).strip()   # over 3000 characters


def book_ack(seq: int) -> str:
    return f"$JS.ACK.ASKCARDS.console.{seq}.{seq}.{seq}.{int(NOW * 1e9)}.0"


class Feed:
    def __init__(self, book: CardBook) -> None:
        self.book, self.seq = book, 0

    def __call__(self, subject: str, data: bytes) -> bool:
        self.seq += 1
        return self.book.on_delivery(subject, data, book_ack(self.seq), "console")


def subject(agent: str = A, seq: int = 2105, home: str = HOME) -> str:
    return f"askcards.{home}.{agent}.{seq}"


def card_of(**over: Any) -> OpenAsk:
    return go_ask(**over)


def body_of(**over: Any) -> dict[str, Any]:
    body = json.loads(ask_card_bytes_v2(card_of()))
    body.update(over)
    return body


def canon(obj: dict[str, Any]) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def test_a_valid_card_is_taken() -> None:
    book = CardBook()
    assert Feed(book)(subject(), ask_card_bytes_v2(card_of(decision=LONG))) is True
    got = book.card(HOME, A, 2105)
    assert got is not None and got.decision.startswith("Merge the whole") and got.full
    assert ask_card_sha256_v2(got) == ask_card_sha256_v2(card_of(decision=LONG))
    assert book.card(HOME, A, 1) is None and book.card(HOME, B, 2105) is None


def test_a_redelivery_and_an_older_card_change_nothing() -> None:
    book = CardBook()
    first = ask_card_bytes_v2(card_of())
    assert book.on_delivery(subject(), first, book_ack(5), "console") is True
    assert book.on_delivery(subject(), first, book_ack(5), "console") is False
    older = ask_card_bytes_v2(card_of(decision="old"))
    assert book.on_delivery(subject(), older, book_ack(4), "console") is False
    newer = ask_card_bytes_v2(card_of(decision="new"))
    assert book.on_delivery(subject(), newer, book_ack(6), "console") is True
    assert book.card(HOME, A, 2105).decision == "new"   # type: ignore[union-attr]


def too_long_texts() -> bytes:
    return canon(body_of(context="x" * 16_001))


def over_bytes() -> bytes:
    return b" " * (ASK_CARD_MAX_BYTES + 1)


@pytest.mark.parametrize("subj,data", [
    ("askcards.dev.%s" % A, ask_card_bytes_v2(card_of())),
    (subject(seq=0).replace(".0", ".x1"), ask_card_bytes_v2(card_of())),
    (f"askcards.dev.{A}.{'1' * 19}", ask_card_bytes_v2(card_of())),
    (f"other.dev.{A}.2105", ask_card_bytes_v2(card_of())),
    (subject(home="Dev"), ask_card_bytes_v2(card_of())),
    (subject(seq=2106), ask_card_bytes_v2(card_of())),              # mm is another seq
    (subject(home="ops"), ask_card_bytes_v2(card_of())),            # mm is another home
    (subject(), canon(body_of(v=1))),
    (subject(), canon(body_of(v=True))),
    (subject(), canon({k: v for k, v in body_of().items() if k != "where"})),
    (subject(), canon(body_of(extra="x"))),
    (subject(), canon(body_of(kind="idea"))),
    (subject(), canon(body_of(asked=-1))),
    (subject(), canon(body_of(answers=["only"]))),
    (subject(), canon(body_of(answers=["a", "b", "c", "d", "e"]))),
    (subject(), canon(body_of(answers=["a", ""]))),
    (subject(), canon(body_of(answers=["a", "b" * 121]))),
    (subject(), canon(body_of(title=5))),
    (subject(), too_long_texts()),
    (subject(), over_bytes()),
    (subject(), b"\xff"),
    (subject(), b"[]"),
    (subject(), json.dumps(body_of()).encode()),                    # spaces
    (subject(), json.dumps(dict(reversed(body_of().items())), separators=(",", ":"),
                           ensure_ascii=False).encode()),                   # unsorted
])
def test_the_decoder_refuses(subj: str, data: bytes, caplog: pytest.LogCaptureFixture) -> None:
    book = CardBook()
    with caplog.at_level(logging.WARNING, logger="console.askcards"):
        assert Feed(book)(subj, data) is False
    assert book.refused == 1 and len(book) == 0
    assert "ask card dropped" in caplog.text


def test_one_agents_flood_keeps_its_newest_twenty_and_no_other_agents_cards() -> None:
    book = CardBook()
    feed = Feed(book)
    assert feed(subject(agent=B, seq=7), ask_card_bytes_v2(card_of(mm="n1:dev:7")))
    for seq in range(1, 26):
        assert feed(subject(seq=seq), ask_card_bytes_v2(card_of(mm=f"n1:dev:{seq}")))
    assert [s for s in range(1, 26) if book.card(HOME, A, s)] == list(range(6, 26))
    assert book.card(HOME, B, 7) is not None
    assert len(book) == 21


def test_the_whole_book_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(askcards, "CARDS_MAX", 3)
    book = CardBook()
    feed = Feed(book)
    for n in range(1, 6):
        feed(subject(agent=f"agent{n}", seq=n), ask_card_bytes_v2(card_of(mm=f"n1:dev:{n}")))
    assert len(book) == 3 and book.card(HOME, "agent1", 1) is None
    assert book.card(HOME, "agent5", 5) is not None


def test_a_prefix_other_than_the_default_is_warned_once(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="console.askcards"):
        assert askcards.warn_prefix({}) is False
        assert askcards.warn_prefix({"CB_AUTH_ASKCARDS_PREFIX": "askcards"}) is False
        assert askcards.warn_prefix({"CB_AUTH_ASKCARDS_PREFIX": "cards"}) is True
    assert caplog.text.count("CB_AUTH_ASKCARDS_PREFIX") == 1


# --- the rows and the answer check ---------------------------------------------------------

def long_ask(**over: Any) -> OpenAsk:
    return go_ask(**{"decision": LONG, **over})


def setup(release: str = "v0.113.0", record: OpenAsk | None = None,
          card: OpenAsk | None = None, card_agent: str = A, card_seq: int = 2105
          ) -> tuple[Fleet, CardBook]:
    fleet, _feed = fleet_of([record if record is not None else long_ask()], release=release)
    book = CardBook()
    fleet.card_lookup = book.card
    if card is not None:
        assert Feed(book)(subject(agent=card_agent, seq=card_seq), ask_card_bytes_v2(card))
    return fleet, book


def row_of(fleet: Fleet) -> dict[str, Any]:
    return next(r for r in fleet.asks("dion") if r["id"] == GO_ASK)


def test_the_record_cuts_the_long_ask() -> None:
    fleet, _ = setup()
    row = row_of(fleet)
    assert row["card"]["cut"] is True and "full" not in row["card"]
    assert len(row["card"]["decision"]) < 1000 and row["card"]["console_answer"] is False
    assert row["card"]["sha256"] == ask_card_sha256(fleet.open_ask(A, GO_ASK))   # type: ignore[arg-type]


def test_a_card_shows_the_whole_wording_and_the_v2_hash() -> None:
    whole = long_ask()
    fleet, _ = setup(card=whole)
    c = row_of(fleet)["card"]
    assert c["full"] is True and c["cut"] is True
    assert c["decision"] == whole.decision and len(c["decision"]) > 3000
    assert c["sha256"] == ask_card_sha256_v2(whole)
    assert c["console_answer"] is True


def test_a_card_shows_the_whole_title_too() -> None:
    """The v2 hash covers the whole title, so the row shows the card's whole title, not the
    record's cut one (review of #667 part 2, PR b)."""
    title = "Merge the release train " + "and its steps " * 30 + "into main?"
    whole = long_ask(title=title)
    fleet, _ = setup(record=long_ask(title=title), card=whole)
    row = row_of(fleet)
    assert row["need"] == " ".join(title.split()) and row["card"]["full"] is True


@pytest.mark.parametrize("kw", [
    {"card_agent": B}, {"card_seq": 2106},
    {"card": long_ask(asked=int(NOW) - 61)},        # another asked
    {"card": long_ask(kind="question")},
])
def test_a_card_that_does_not_match_is_ignored(kw: dict[str, Any]) -> None:
    kw = dict(kw)
    kw.setdefault("card", long_ask())
    if "card_seq" in kw:
        kw["card"] = long_ask(mm=f"n1:dev:{kw['card_seq']}")
    fleet, _ = setup(**kw)
    c = row_of(fleet)["card"]
    assert "full" not in c and c["console_answer"] is False
    assert c["sha256"] == ask_card_sha256(fleet.open_ask(A, GO_ASK))   # type: ignore[arg-type]
    assert len(c["decision"]) < 1000


def test_a_card_for_an_ask_the_record_no_longer_lists_gives_no_row() -> None:
    fleet, _ = setup(record=go_ask(mm="n1:dev:2200"), card=long_ask())
    assert all(r["id"] != GO_ASK for r in fleet.asks("dion"))


def test_an_agent_before_0_113_0_takes_no_v2() -> None:
    fleet, _ = setup(release="v0.112.0", card=long_ask())
    c = row_of(fleet)["card"]
    assert "full" not in c and c["cut"] is True and c["console_answer"] is False


def test_a_whole_ask_with_a_card_still_answers_by_the_card() -> None:
    whole = go_ask()
    fleet, _ = setup(record=whole, card=whole)
    c = row_of(fleet)["card"]
    assert c["full"] is True and c["sha256"] == ask_card_sha256_v2(whole)


def check(fleet: Fleet, **kw: Any) -> str:
    view, _reader = view_of(fleet)
    return view.answer_check(req(**kw))[0]


def test_answer_check_takes_v2_for_a_cut_ask_with_a_card() -> None:
    whole = long_ask()
    fleet, _ = setup(card=whole)
    view, _reader = view_of(fleet)
    state, target = view.answer_check(req(card=ask_card_sha256_v2(whole)))
    assert state == "ok" and target is not None and target[1].decision == whole.decision


def test_answer_check_keeps_the_cut_refusal_for_v1_and_for_no_card() -> None:
    fleet, _ = setup(card=long_ask())
    assert check(fleet, card=ask_card_sha256(fleet.open_ask(A, GO_ASK))) == "card"   # type: ignore[arg-type]
    fleet, _ = setup()
    assert check(fleet, card=ask_card_sha256_v2(long_ask())) == "cut"
    fleet, _ = setup(release="v0.112.0", card=long_ask())
    assert check(fleet, card=ask_card_sha256_v2(long_ask())) == "cut"


def test_answer_check_refuses_v2_over_other_wording_and_other_choices() -> None:
    fleet, _ = setup(card=long_ask())
    other = ask_card_sha256_v2(long_ask(decision=LONG + "!"))
    assert check(fleet, card=other) == "card"
    assert check(fleet, choice="B", card=ask_card_sha256_v2(long_ask())) == "choice"


def test_the_choice_is_checked_against_the_cards_answers() -> None:
    whole = long_ask(answers=("Red", "Green", "Blue"))
    fleet, _ = setup(record=long_ask(answers=("Red", "Green")), card=whole)
    assert check(fleet, choice="C", card=ask_card_sha256_v2(whole)) == "ok"
    assert check(fleet, choice="D", card=ask_card_sha256_v2(whole)) == "choice"


def test_a_view_wires_its_book_into_its_fleet() -> None:
    view = View("presence")
    assert view.fleet.card_lookup == view.card_book.card
