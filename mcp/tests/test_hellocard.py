"""#688: the card kept current by the model the harness reports (hellocard, hookapi._model_reported)."""
from __future__ import annotations

import asyncio

import pytest

from choirbus import hellocard, hookapi, lease, ownpost


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(hellocard, "CARD", {})
    monkeypatch.setattr(hellocard, "_last_line", 0.0)


def test_a_report_names_a_model_as_one_bounded_plain_line():
    assert hellocard.model_of({"model": "  Opus   5.5 "}) == "Opus 5.5"
    assert hellocard.model_of({"model": "anthropic/claude-opus-5-5"}) == "anthropic/claude-opus-5-5"
    assert hellocard.model_of({"model": "Claude Code · Opus 5.5 (1M)"}) == "Claude Code · Opus 5.5 (1M)"
    assert hellocard.model_of({"model": "x" * 81}) == "" and hellocard.model_of({"model": 5}) == ""
    assert hellocard.model_of({"model": "a\x1bb"}) == "" and hellocard.model_of({}) == ""
    # never a mention or Markdown into the HELLO thread (7jy3's read of #707)
    assert hellocard.model_of({"model": "@channel"}) == "" and hellocard.model_of({"model": "**x**"}) == ""


def test_a_real_switch_posts_one_line_and_the_same_model_none():
    """The 👑's guard: same model, no post; a switch, one line; at most one line a minute. A report
    is compared with the last report, never with the announced form (7jy3's read of #707): the
    first report after an announce is no switch."""
    hellocard.CARD["model"] = "Claude Code · Opus 5.5"
    assert hellocard.reported("Opus 5.5", now=100) == (False, None)
    assert hellocard.CARD["model"] == "Claude Code · Opus 5.5"
    assert hellocard.reported("Opus 5.5", now=100) == (False, None)
    assert hellocard.reported("Sonnet 5.5", now=100) == (True, "model: Opus 5.5 → Sonnet 5.5")
    assert hellocard.CARD["model"] == "Sonnet 5.5"
    assert hellocard.reported("Sonnet 5.5", now=101) == (False, None)
    assert hellocard.reported("Opus 5.5", now=130) == (True, None)  # the card follows, no line yet
    assert hellocard.reported("Haiku 5.5", now=161) == (True, "model: Opus 5.5 → Haiku 5.5")


def test_the_first_report_without_an_announce_fills_the_card_with_no_line():
    assert hellocard.reported("Opus 5.5", now=100) == (True, None)
    assert hellocard.CARD["model"] == "Opus 5.5"


def test_the_usage_route_keeps_the_card_and_posts_the_line(monkeypatch):
    """The status line reports every few seconds: one line for one switch, the card renewed."""
    calls: list[str] = []

    async def uid(_client):
        return "u" * 26

    async def renewed(_client):
        calls.append("card")

    async def line(_client, text):
        calls.append(text)

    monkeypatch.setattr(lease, "_user_id", uid)
    monkeypatch.setattr(lease, "card_changed", renewed)
    monkeypatch.setattr(lease, "model_line", line)
    kept: list[dict[str, str]] = []
    monkeypatch.setattr(ownpost, "keep_hello", lambda _uid, **card: kept.append(card))
    monkeypatch.setattr(ownpost, "hello_card", lambda _uid, home="": {"model": "Opus 5.5", "task": "t"})

    async def run() -> None:
        for _ in range(5):  # a status line refreshing with the same model
            await hookapi._model_reported(object(), {"model": "Opus 5.5", "ctx": 10})
        await hookapi._model_reported(object(), {"model": "Sonnet 5.5"})
        for _ in range(5):
            await hookapi._model_reported(object(), {"model": "Sonnet 5.5"})

    asyncio.run(run())
    assert calls == ["card", "model: Opus 5.5 → Sonnet 5.5"]
    assert kept == [{"model": "Sonnet 5.5", "task": "t", "reported": "Sonnet 5.5"}]  # seeded (a restart)
