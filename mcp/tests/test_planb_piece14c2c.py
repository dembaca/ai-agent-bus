"""Plan B piece 14c-2c, its first PR (inert): what a session decided to run without a bot still
got wrong before the flip. An unknown channel name is a 400 at the hook API, not a 502, and the
home's own name resolves over NATS (RT-6.17); the login ask an earlier session with a bot left
open is resolved in the bus record when this session decides without one (RT-6.34). With a bot
every answer is as before. Inert until piece 14c-2c flips nobot.CROWN_NEEDS_BOT.

Unit tests on the bot-less world of test_planb_piece14c2b.py: every Mattermost call of the
adapter fails the test."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from test_crown_nats import HOME, NAME_ME
from test_planb_piece14c2b import HOME_ID, BotLess, forbid

import test_planb_piece14c2b as p14c2b
from mattermost_ai_agent_bus import asks, identity, login_notice, model, nobot, server, stats

# test_planb_piece14c2b's fixtures: the bot-less world, the hook API, the clean state (autouse)
bl, serve, _clean = p14c2b.bl, p14c2b.serve, p14c2b._clean

GUEST, GUEST_ID = "guest", "g" * 26
LOGIN_ASK, OTHER_ASK = "a" * 26, "b" * 26


async def _with_guest(monkeypatch: pytest.MonkeyPatch) -> BotLess:
    """The bot-less world with a guest channel over NATS (plan B piece 12) in the record."""
    b = BotLess(monkeypatch)
    b.port._s = dataclasses.replace(b.port._s, guests=(GUEST,))

    async def channel_ids(_timeout: float) -> dict[str, str]:
        return {HOME: HOME_ID, GUEST: GUEST_ID}

    monkeypatch.setattr(b.fake, "wait_channel_ids", channel_ids, raising=False)
    return await b.ready()


# --- an unknown channel name without a bot: a 400 (RT-6.17) --------------------------------------

async def test_an_unknown_channel_name_without_a_bot_is_a_400(bl: BotLess, serve: Any) -> None:
    """RT-6.17: without a token Mattermost is not asked, so a name that is none of this session's
    channels over NATS is NotFound, the route's 400, never the 502 'bus unreachable'."""
    _, h = await serve(bl.port)
    r = await h.post("/v1/files?name=a.txt&channel=nope", content=b"hi")
    assert r.status_code == 400 and "no channel nope" in r.json()["error"], r.text
    r = await h.post("/v1/post", json={"message": "hi", "channel": "nope"})
    assert r.status_code == 400 and "no channel nope" in r.json()["error"], r.text
    r = await h.get("/v1/posts?channel=nope")
    assert r.status_code == 400 and "no channel nope" in r.json()["error"], r.text
    assert (await h.get(f"/v1/posts?channel={HOME}")).status_code == 200
    with pytest.raises(model.NotFound):
        await bl.port.get_channel_id(HOME, "other-team")  # another team: not looked up either
    assert bl.calls == []


async def test_the_home_by_name_without_a_bot_resolves_over_nats(bl: BotLess, serve: Any) -> None:
    """RT-6.17: the home's own name (and no name, the work channel) is the id resolved over
    NATS, so posting to it by name goes as without one; no Mattermost call."""
    assert await bl.port.get_channel_id(HOME) == HOME_ID
    assert await bl.port.get_channel_id(f"~{HOME.upper()}") == HOME_ID
    assert await bl.port.get_channel_id() == HOME_ID
    _, h = await serve(bl.port)
    r = await h.post("/v1/post", json={"message": "hi", "channel": HOME})
    assert r.status_code == 200 and r.json()["id"].startswith("n1:home:"), r.text
    assert bl.calls == []


async def test_a_guest_by_name_without_a_bot_is_its_nats_id(
        monkeypatch: pytest.MonkeyPatch, serve: Any) -> None:
    """RT-6.17, RT-6.22 step 7: a guest over NATS by name is the directory's id."""
    b = await _with_guest(monkeypatch)
    assert await b.port.get_channel_id(GUEST) == GUEST_ID
    _, h = await serve(b.port)
    r = await h.post("/v1/post", json={"message": "hi", "channel": GUEST})
    assert r.status_code == 200, r.text
    assert b.calls == []


async def test_with_a_bot_a_channel_name_is_the_adapters(bl: BotLess) -> None:
    """With a bot the name goes to the adapter as before (its NotFound or its id)."""
    nobot.reset()
    asked: list[Any] = []

    async def adapter(name: Any = None, team: Any = None) -> str:
        asked.append((name, team))
        return "c" * 26

    bl.inner.get_channel_id = adapter
    assert not identity.bot_less(bl.port)
    assert await bl.port.get_channel_id("nope") == "c" * 26
    assert asked == [("nope", None)]


# --- the open login ask of an earlier session with a bot (RT-6.34) -------------------------------

def _two_asks(key: str) -> None:
    asks.add(key, LOGIN_ASK, "boss", LOGIN_ASK, title=login_notice.ASK_TITLE)
    asks.add(key, OTHER_ASK, "boss", OTHER_ASK, title="Merge the PR?")


async def test_deciding_without_a_bot_resolves_the_old_login_ask_in_the_record(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.34: an earlier session with a bot left its login ask open (copied to the NATS name at
    the latch); no DMNotifier settles it now, so nobot.hold resolves it in the bus record, with
    no reaction and no Mattermost call. Any other ask stays, and the record published no longer
    carries the login ask."""
    _two_asks(NAME_ME)
    changed: list[int] = []
    monkeypatch.setattr(asks, "on_change", lambda: changed.append(1))
    b = await BotLess(monkeypatch).ready()  # forbid() then nobot.hold()
    assert asks.open_asks(NAME_ME) == [OTHER_ASK]
    assert changed  # the record on NATS is published again (NatsPort.asks_changed)
    assert stats.bot_id() == NAME_ME
    assert [a.mm for a in server._open_asks()] == [OTHER_ASK]
    assert b.calls == []
    assert login_notice.settle_without_bot(NAME_ME) == 0  # once: nothing left to resolve


async def test_no_key_or_a_bot_resolves_no_login_ask(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.34: no key resolves nothing, and another key's file is never touched; with a bot
    (hold is not reached then, but if it were) nothing is resolved either."""
    other = "other-agent-1"
    _two_asks(other)
    assert login_notice.settle_without_bot("") == 0
    b = BotLess(monkeypatch)
    await b.world.prime()
    forbid(b.inner)
    nobot.hold(b.port)  # a token and a session still there: not bot-less
    assert not identity.bot_less(b.port)
    assert sorted(asks.open_asks(other)) == sorted([LOGIN_ASK, OTHER_ASK])
    _two_asks(NAME_ME)
    nobot.reset()
    await b.ready()
    assert asks.open_asks(NAME_ME) == [OTHER_ASK]
    assert sorted(asks.open_asks(other)) == sorted([LOGIN_ASK, OTHER_ASK])  # another key: untouched


async def test_a_refused_latch_leaves_the_names_login_ask_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.34, RT-6.2 step 9 (review of #369): when the latch was refused because another live
    server holds the same name, asks-<name>.env is that process's; its running login ask must not
    vanish, and its file is not rewritten under it."""
    from mattermost_ai_agent_bus import session_file

    _two_asks(NAME_ME)
    monkeypatch.setattr(session_file, "_refused", "the name's lock is another live server's")
    await BotLess(monkeypatch).ready()
    assert sorted(asks.open_asks(NAME_ME)) == sorted([LOGIN_ASK, OTHER_ASK])

