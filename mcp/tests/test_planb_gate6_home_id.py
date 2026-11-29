"""Plan B gate 6, PR 2a: a session without a Mattermost bot answers get_channel_id for its own
homes from the channel directory (NatsPort.resolve), so the channels the bus watches (RT-6.2
step 1, RT-6.22 step 7, homes.watched_channel_ids) need no Mattermost call: the home's id at the
inbox's connect, and through it wait_for_events, attach, get_file and the hook API routes. A
guest over NATS keeps the directory's id (piece 12); any other name is NotFound, without a
Mattermost call. With a bot the adapter answers, as before."""

from __future__ import annotations

from typing import Any

import pytest
from test_crown_nats import HOME, World
from test_planb_piece14c2b import ALL, HOME_ID, BotLess, _clean, serve  # noqa: F401 — fixtures

from mattermost_ai_agent_bus import homes, identity
from mattermost_ai_agent_bus.model import NotFound
from mattermost_ai_agent_bus.nats_port import NatsPortError


@pytest.fixture
async def bl(monkeypatch: pytest.MonkeyPatch) -> BotLess:
    return await BotLess(monkeypatch).ready()


async def test_the_home_without_a_bot_is_the_directorys_id(bl: BotLess) -> None:
    """RT-6.2 step 1: the home by name, by default and with a ~, all without Mattermost."""
    for name in (HOME, None, "~" + HOME.upper()):
        assert await bl.port.get_channel_id(name) == HOME_ID
    assert bl.calls == []


async def test_the_watched_channels_without_a_bot_take_no_mattermost_get_channel_id(bl: BotLess) -> None:
    """homes.watched_channel_ids (RT-6.2 step 1): the home's id from the directory."""
    assert HOME_ID in await homes.watched_channel_ids(bl.port)
    assert "get_channel_id" not in bl.calls


async def test_a_guest_over_nats_without_a_bot_is_the_directorys_id(bl: BotLess) -> None:
    """RT-6.22 step 7: a guest the directory names keeps its id (piece 12)."""
    gid = "g" * 26
    bl.port._ids = {**(await bl.port.resolve()), "guest": gid}
    assert await bl.port.get_channel_id("guest") == gid
    assert bl.calls == []


@pytest.mark.parametrize(("name", "team"), [("elsewhere", None), (HOME, "other-team")])
async def test_an_unknown_channel_without_a_bot_is_not_found_without_mattermost(
        bl: BotLess, name: str, team: str | None) -> None:
    with pytest.raises(NotFound, match="without a Mattermost bot"):
        await bl.port.get_channel_id(name, team)
    assert bl.calls == []


async def test_the_default_name_with_a_team_without_a_bot_is_not_found_without_mattermost(
        bl: BotLess) -> None:
    """No name (the home) but a team_name: NotFound, and Mattermost is not asked."""
    with pytest.raises(NotFound, match="without a Mattermost bot"):
        await bl.port.get_channel_id(None, "other-team")
    assert bl.calls == []


async def test_a_closed_guest_without_a_bot_stays_refused(bl: BotLess) -> None:
    """RT-6.22 step 7: a guest switched on whose id the record does not name is not reachable,
    also without a bot: NatsPortError, no Mattermost call."""
    bl.port._ids = await bl.port.resolve()  # latched with the ids, as resolve does
    bl.port._closed12 = frozenset({"guest"})
    with pytest.raises(NatsPortError, match="not reachable"):
        await bl.port.get_channel_id("guest")
    assert bl.calls == []


async def test_the_channel_record_not_come_is_a_nats_failure_not_not_found(
        bl: BotLess, serve: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811 — the fixture
    """The home's id while the channel record has not come: resolve fails with NatsPortError,
    never NotFound, so the hook API answers 502 (the bus failed), not 400 (no such channel)."""
    async def no_record(_timeout: float) -> None:
        return None

    monkeypatch.setattr(bl.fake, "wait_channel_ids", no_record, raising=False)
    bl.port._ids = None
    with pytest.raises(NatsPortError, match="has not come"):
        await bl.port.get_channel_id(HOME)
    _, h = await serve(bl.port)
    r = await h.get("/v1/posts", params={"channel": HOME})
    assert r.status_code == 502, r.text
    assert bl.calls == []


async def test_with_a_bot_the_adapter_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """With a bot nothing changes: a home's name goes to the Mattermost adapter."""
    monkeypatch.setenv("CB_PLANB_TEST", ALL)
    world = World()
    await world.prime()
    asked: list[Any] = []

    async def adapter(name: str | None = None, team: str | None = None) -> str:
        asked.append((name, team))
        return "m" * 26

    monkeypatch.setattr(world.inner, "get_channel_id", adapter)
    assert not identity.bot_less(world.port)
    assert await world.port.get_channel_id(HOME) == "m" * 26
    assert asked == [(HOME, None)]
