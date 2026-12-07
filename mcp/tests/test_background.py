"""Background work in the presence (#664, RT-6.6 step 14): the server keeps the
harness's two counts, the presence card carries them as numbers (left out at 0, dropped once
a lease old, cleared by a new turn), older readers ignore the field, and the roster says
"2 subagents, 1 background job"."""
from __future__ import annotations

import asyncio
import json

import pytest

from choirbus import a2a, background, hookapi, lease, natsbus, nats_port
from choirbus.model import StatusMark
from choirbus.natsbus import PresenceCard, decode_presence_card, encode_presence


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    monkeypatch.setattr(background, "_counts", None)
    monkeypatch.setattr(background, "_at", 0.0)
    monkeypatch.setenv("CB_LEASE_SEC", "900")


# --- background.py ---------------------------------------------------------------------

@pytest.mark.parametrize(("body", "want"), [
    ({"subagents": 2, "jobs": 1}, (2, 1)),
    ({"subagents": 0, "jobs": 0}, (0, 0)),
    ({"subagents": 150, "jobs": 7}, (99, 7)),
    ({"subagents": -1, "jobs": 0}, None),
    ({"subagents": True, "jobs": 0}, None),
    ({"subagents": "2", "jobs": 0}, None),
    ({"subagents": 2}, None),
    ({}, None),
])
def test_parse_takes_two_counts_from_zero(body, want):
    assert background.parse(body) == want


def test_record_says_when_the_card_changes():
    assert background.record((2, 1), now=1000.0) is True
    assert background.record((2, 1), now=1001.0) is False
    assert background.current(now=1002.0) == {"subagents": 2, "jobs": 1}
    assert background.record((0, 0), now=1003.0) is True
    assert background.current(now=1004.0) is None


def test_a_report_older_than_a_lease_less_a_renewal_is_dropped(monkeypatch):
    """The crown's guard: an old "2 subagents" never stays on a card. A card is written at a
    renewal and read until the next one, so the count goes one renewal before the lease ends
    (6ksh's review): 900 s less 300 s by default, never under one renewal."""
    background.record((2, 0), now=1000.0)
    assert background.current(now=1000.0 + 600) == {"subagents": 2, "jobs": 0}
    assert background.current(now=1000.0 + 601) is None
    monkeypatch.setenv("CB_HEARTBEAT_SEC", "600")
    assert background.max_age() == 600.0  # a renewal longer than half a lease: one renewal


def test_a_new_turn_clears_the_counts():
    background.record((1, 1))
    assert background.clear() is True
    assert background.current() is None and background.clear() is False


@pytest.mark.parametrize(("card", "words"), [
    (None, ""), ({"subagents": 0, "jobs": 0}, ""),
    ({"subagents": 1, "jobs": 0}, "1 subagent"), ({"subagents": 2, "jobs": 1}, "2 subagents, 1 background job"),
    ({"subagents": 0, "jobs": 3}, "3 background jobs"),
])
def test_the_roster_words(card, words):
    assert background.words(card) == words


# --- the presence card -----------------------------------------------------------------

def _body(card: PresenceCard) -> dict:
    return json.loads(encode_presence("online", card=card))


def test_the_card_carries_the_counts_as_an_object():
    assert _body(PresenceCard(state="idle", background=(2, 1)))["background"] == {"subagents": 2, "jobs": 1}
    assert "background" not in _body(PresenceCard(state="idle", background=(0, 0)))
    assert "background" not in _body(PresenceCard(state="idle"))
    assert _body(PresenceCard(background=(500, 1)))["background"] == {"subagents": 99, "jobs": 1}


@pytest.mark.parametrize(("raw", "want"), [
    ({"subagents": 2, "jobs": 1}, (2, 1)), ({"subagents": 0, "jobs": 0}, None),
    ({"subagents": -1, "jobs": 1}, None), ({"subagents": "2", "jobs": 1}, None), ([2, 1], None),
    ("2 subagents", None), ({"subagents": 1000, "jobs": 0}, (99, 0)),
])
def test_a_read_card_bounds_the_field_and_a_bad_one_drops_nothing_else(raw, want):
    data = json.dumps({"v": 1, "status": "online", "state": "idle", "model": "m", "background": raw}).encode()
    card = decode_presence_card(data)
    assert card.background == want and card.state == "idle" and card.model == "m"


def test_an_older_reader_ignores_the_field():
    """Older readers take the card by their own key list (decode_presence_card, _CARD_KEYS):
    the new key is one they do not ask for, so the rest of the card reads as before."""
    data = encode_presence("online", card=PresenceCard(state="idle", model="m", background=(2, 1)))
    obj = json.loads(data)
    older_keys = [k for k in natsbus._CARD_KEYS if k != "background"]
    older = natsbus.clean_card(PresenceCard(**{k: obj.get(k) for k in older_keys}))
    assert older.state == "idle" and older.model == "m" and older.background is None


def test_the_server_s_card_states_the_last_report():
    from choirbus import server

    assert server._background_pair() is None
    background.record((1, 2))
    assert server._background_pair() == (1, 2)


# --- the hook API ----------------------------------------------------------------------

def test_the_route_keeps_the_counts_and_renews_the_status_on_a_change(monkeypatch):
    renewed: list[int] = []

    async def changed(client):
        renewed.append(1)

    monkeypatch.setattr(lease, "background_changed", changed)
    assert asyncio.run(hookapi.background_route(object(), {}, {"subagents": 2, "jobs": 0})) == (200, {"ok": True})
    assert asyncio.run(hookapi.background_route(object(), {}, {"subagents": 2, "jobs": 0})) == (200, {"ok": True})
    assert background.current() == {"subagents": 2, "jobs": 0} and renewed == [1]
    with pytest.raises(hookapi.BadRequest):
        asyncio.run(hookapi.background_route(object(), {}, {"subagents": "two", "jobs": 0}))
    assert ("POST", "/v1/background") in hookapi._ROUTES


def test_a_working_status_clears_the_counts(monkeypatch):
    async def set_status(client, state, arg=""):
        return None

    monkeypatch.setattr(lease, "set_status", set_status)
    monkeypatch.setattr(hookapi, "_tools", lambda: None)
    background.record((1, 0))
    asyncio.run(hookapi.presence(object(), {}, {"state": "working", "label": "ws"}))
    assert background.current() is None


# --- the roster ------------------------------------------------------------------------

def test_a_nats_row_names_the_background_work():
    assert nats_port._background_words(PresenceCard(background=(2, 1))) == "2 subagents, 1 background job"
    assert nats_port._background_words(PresenceCard()) == ""
    entry = lease.entry({"username": "a", "status": "idle", "text": "", "background": "1 subagent"})
    assert entry.status == "idle" and entry.background == "1 subagent"


def test_background_work_makes_no_idle_agent_reachable():
    """6ksh's review: the counts are shown, never a reason to reach the agent; an idle row
    with background work is still `idle` for a task (RT-6.14 step 10)."""
    row = {"reachable": False, "live": True, "emoji": a2a.status_emoji(StatusMark.IDLE), "text": "",
           "background": "2 subagents, 1 background job"}
    assert lease.not_reachable(row) == "idle"
