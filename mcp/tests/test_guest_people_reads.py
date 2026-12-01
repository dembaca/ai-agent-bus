"""RT-6.22 step 7 and RT-6.42 step 11 (#430): a session without a Mattermost bot reads people's
posts in a guest channel and the lobby over NATS exactly as in its home - from the bridge's
history (plan B piece 5) - and a reply whose NATS root is not in its memory (a guest's consumer
starts at new posts) stays in that root's thread.

Unit tests on the bot-less world of test_planb_piece14c2b.py (every plan B piece on, every
Mattermost call of the adapter failing the test), with the bridge's history request answered
in place of the bridge."""

from __future__ import annotations

import dataclasses
import time
from typing import Any

import pytest
from test_crown_nats import HOME, NAME_ME
from test_nats_port import arrive
from test_planb_piece14c2b import HOME_ID, BotLess

import test_planb_piece14c2b as p14c2b
from mattermost_ai_agent_bus import nats_port
from mattermost_ai_agent_bus.natsbus import Message

_clean = p14c2b._clean  # the clean state (autouse)

GUEST, GUEST_ID = "guest", "g" * 26
LOBBY, LOBBY_ID = "lobby", "l" * 26
IDS = {HOME: HOME_ID, GUEST: GUEST_ID, LOBBY: LOBBY_ID}
ALICE_ACCOUNT, ALICE = "a" * 26, "alice"


def _person_post(channel: str, pid: str, message: str) -> dict[str, Any]:
    """A person's post as the bridge's history answer carries it."""
    at = int(time.time() * 1000) - 1000
    return {"id": pid, "user_id": ALICE_ACCOUNT, "channel_id": IDS[channel], "root_id": "",
            "type": "", "message": message, "props": {}, "create_at": at, "update_at": at,
            "edit_at": 0, "anchor": ALICE, "bot": False}


async def _world(monkeypatch: pytest.MonkeyPatch) -> tuple[BotLess, list[dict[str, Any]]]:
    """The bot-less world with home, a guest and the lobby over NATS (piece 12) and the
    bridge's history (piece 5) answering one person's post per channel; returns the requests."""
    b = BotLess(monkeypatch)
    b.port._s = dataclasses.replace(b.port._s, guests=(GUEST,), lobby=True, lobby_channel=LOBBY)

    async def channel_ids(_timeout: float) -> dict[str, str]:
        return dict(IDS)

    monkeypatch.setattr(b.fake, "wait_channel_ids", channel_ids, raising=False)
    monkeypatch.setattr(b.fake, "_nc", object(), raising=False)  # a live connection
    asked: list[dict[str, Any]] = []
    people = {HOME: "p" * 26, GUEST: "q" * 26, LOBBY: "r" * 26}

    async def request(_bus: Any, kind: str, payload: dict[str, Any], **_kw: Any) -> Any:
        assert kind == "history"
        asked.append(dict(payload))
        ch = payload["channel"]
        return {"v": 1, "channel": ch, "channel_id": IDS[ch],
                "posts": [_person_post(ch, people[ch], f"hello from a person in ~{ch}")]}

    monkeypatch.setattr(nats_port.bridge_requests, "request", request)
    await b.ready()
    await b.port.resolve()
    return b, asked


@pytest.mark.parametrize("channel", [GUEST, LOBBY])
async def test_a_guest_and_the_lobby_read_peoples_posts_as_a_home(
        monkeypatch: pytest.MonkeyPatch, channel: str) -> None:
    """RT-6.22 step 7, RT-6.42 step 11 (#430): with pieces 5 and 12 on, `list_recent`,
    `channel_posts` and `posts_after` of a guest or the lobby hold people's posts from the
    bridge's history, as the home's do; no Mattermost call."""
    b, asked = await _world(monkeypatch)
    cid = IDS[channel]
    recent = await b.port.list_recent(channel_id=cid)
    assert [p.user_id for p in recent] == [f"hu:{ALICE}"], recent
    assert recent[0].message == f"hello from a person in ~{channel}"
    assert any(a["channel"] == channel for a in asked)
    assert [p.user_id for p in await b.port.channel_posts(cid, per_page=20)] == [f"hu:{ALICE}"]
    since = int(time.time() * 1000) - 60_000
    assert [p.user_id for p in await b.port.posts_after(since, channel_id=cid)] == [f"hu:{ALICE}"]
    # the home reads alike, as before
    assert [p.user_id for p in await b.port.list_recent(channel_id=HOME_ID)] == [f"hu:{ALICE}"]
    assert b.calls == []


async def test_with_piece_5_off_a_guest_reads_its_nats_posts_alone(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.22 step 7: piece 5 off (12 on), the guest's reads hold its NATS posts alone, without
    a history request and without a Mattermost call."""
    pieces = ",".join(str(p) for p in range(1, 14) if p != 5)
    b, asked = await _world(monkeypatch)
    monkeypatch.setenv("CB_PLANB_TEST", pieces)  # BotLess sets every piece on: off again
    assert await b.port.list_recent(channel_id=GUEST_ID) == []
    assert asked == [] and b.calls == []


async def test_a_reply_whose_root_is_not_in_the_memory_stays_in_its_thread(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.22 step 7 (#430): the own reply's echo in a guest names a root from before this
    session's memory (its consumer starts at new posts): it keeps `n1:<guest>:<seq>` as its
    root, no top-level post."""
    b, _ = await _world(monkeypatch)
    await arrive(b.port, GUEST, NAME_ME, 42, Message("post", "a reply", root=7))
    mem = b.port._posts[GUEST]
    assert mem[42].root_id == f"n1:{GUEST}:7"
    assert b.calls == []
