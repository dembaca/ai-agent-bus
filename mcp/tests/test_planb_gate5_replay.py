"""RT-6.42 step 12 (plan B gate 5, piece 11, #244): an outage longer than the bridge's catch-up.

With the switch `planb.on(11, channel)` on, a session without a bot has no Mattermost WebSocket
and no backfill, and the bridge's own catch-up reaches back 10 minutes. So once the bridge's
signal is fresh again after people were not heard, the session reads the gap through the
bridge's history (piece 5b) from the last people event before the outage, once, and delivers
the people's posts and reactions no key holds as live ones, judged by the same rule. Off,
nothing changes.

Unit tests on the fake bus, the bridge's history answer stubbed at `NatsPort._history`.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

import pytest
from fakes import WORK
from test_nats_port import make
from test_planb_piece11 import _events, _on, _person, _queued, _reads, _settle

from mattermost_ai_agent_bus import nats_port
from mattermost_ai_agent_bus.events import PostEvent, ReactionEvent
from mattermost_ai_agent_bus.nats_port import NatsPort, person_id
from mattermost_ai_agent_bus.natsbus import PersonMessage

ALICE = "a" * 26  # dembaca's Mattermost account
MALLORY = "m" * 26  # another person's account, no approver
MM1 = "q1w2e3r4t5y6u7i8o9p0a1s2d3"
MM2 = "z9x8c7v6b5n4m3l2k1j0h9g8f7"
MM3 = "p" * 26
BOT_AUTHOR = "b" * 26


def _record(anchor: str, account: str, approver: bool) -> dict[str, Any]:
    now = time.time()
    return {"v": 1, "account": account, "anchor": anchor, "name": anchor, "approver": approver,
            "iat": now, "exp": now + 600}


def _raw(pid: str, at: int, *, anchor: str = "dembaca", account: str = ALICE, approver: bool = True,
         message: str = "stop", reactions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    raw: dict[str, Any] = {"id": pid, "channel_id": WORK, "user_id": account, "create_at": at,
                           "message": message, "anchor": anchor,
                           "account": _record(anchor, account, approver)}
    if reactions:
        raw["metadata"] = {"reactions": reactions}
    return raw


class History:
    """The bridge's side: every request answered from `posts` (oldest first from `since`)."""

    def __init__(self, posts: list[dict[str, Any]], fail: int = 0) -> None:
        self.posts, self.fail = posts, fail
        self.asked: list[dict[str, Any]] = []

    async def __call__(self, channel: str, *, since: int | None = None, thread: str = "",
                       limit: int = nats_port.HISTORY_LIMIT) -> tuple[Mapping[str, Any], list[Any]]:
        self.asked.append({"channel": channel, "since": since, "thread": thread, "limit": limit})
        if self.fail:
            self.fail -= 1
            raise nats_port._HistoryError("busy")
        got = [p for p in self.posts if p["create_at"] >= (since or 0)][:limit]
        return {"v": 1, "channel": channel, "posts": got}, got


def _setup(monkeypatch: pytest.MonkeyPatch, history: History, on: bool = True) -> tuple[NatsPort, Any, Any]:
    _on(monkeypatch, on)
    port, inner, fake = make()
    assert fake is not None
    port._history = history  # type: ignore[method-assign]
    fake.approvers.add("dembaca")
    return port, inner, fake


async def _outage(port: NatsPort, fake: Any, minutes: float) -> int:
    """The signal fresh, a person's live post, then no signal (the outage) and, `minutes`
    later on the bridge's clock, the signal again. Returns the live post's time in ms."""
    fake.switched.add("home")
    await port.check_people()
    t = time.time() - minutes * 60
    await port._on_person(_person(50, PersonMessage("post", MM1, "dembaca", text="before"), t))
    fake.switched.clear()
    await port.check_people()
    assert port.people_unheard() == ["home"]
    fake.switched.add("home")
    await port.check_people()
    await _settle(port)
    return int(t * 1000)


async def test_a_gap_over_ten_minutes_is_replayed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.42 step 12: the bridge's history from the last people event before the outage (a
    minute's margin), once; the gap's posts and reactions come as a live person's, in order;
    no Mattermost read; a later look asks nothing again."""
    t = int(time.time() * 1000) - 30 * 60_000
    history = History([
        _raw(MM1, t, message="before"),  # the live post before the outage: its key holds it
        {"id": BOT_AUTHOR, "channel_id": WORK, "user_id": BOT_AUTHOR, "create_at": t + 1000,
         "message": "an agent's post", "bot": True},
        _raw(MM2, t + 20 * 60_000, message="stop",
             reactions=[{"user_id": ALICE, "emoji_name": "white_check_mark", "create_at": t + 21 * 60_000,
                         "anchor": "dembaca", "account": _record("dembaca", ALICE, True)}]),
    ])
    port, inner, fake = _setup(monkeypatch, history)
    ev = await _events(port)
    at = await _outage(port, fake, 30)
    got = _queued(ev)
    posts = [e for e in got if isinstance(e, PostEvent)]
    reactions = [e for e in got if isinstance(e, ReactionEvent)]
    assert [e.post.id for e in posts] == [MM1, MM2]  # MM1 live, MM2 by the replay
    assert posts[1].post.user_id == person_id("dembaca") and posts[1].post.message == "stop"
    assert [(r.reaction.post_id, r.reaction.user_id) for r in reactions] == [(MM2, person_id("dembaca"))]
    assert len(history.asked) == 1 and history.asked[0]["since"] == at - nats_port.PEOPLE_MARGIN_MS
    assert history.asked[0]["thread"] == "" and history.asked[0]["limit"] == nats_port.HISTORY_LIMIT
    assert _reads(inner) == []
    await port.check_people()
    await port.check_people()
    await _settle(port)
    assert len(history.asked) == 1 and _queued(ev) == []


async def test_posts_already_seen_are_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    """The live keys hold what came before or came by the bridge's own catch-up: the replay
    delivers only what no key holds, and what it delivered a late live event does not repeat."""
    t = int(time.time() * 1000) - 15 * 60_000
    history = History([_raw(MM1, t, message="before"), _raw(MM2, t + 60_000, message="caught up"),
                       _raw(MM3, t + 120_000, message="lost")])
    port, _inner, fake = _setup(monkeypatch, history)
    ev = await _events(port)
    fake.switched.add("home")
    await port.check_people()
    t0 = t / 1000
    await port._on_person(_person(50, PersonMessage("post", MM1, "dembaca", text="before"), t0))
    fake.switched.clear()
    await port.check_people()
    fake.switched.add("home")
    # the bridge's own catch-up carried MM2 live as the signal came back
    await port._on_person(_person(51, PersonMessage("post", MM2, "dembaca", text="caught up"), t0 + 60))
    await port.check_people()
    await _settle(port)
    assert [e.post.id for e in _queued(ev)] == [MM1, MM2, MM3]
    await port._on_person(_person(52, PersonMessage("post", MM3, "dembaca", text="lost"), t0 + 120))
    assert _queued(ev) == []


async def test_with_the_switch_off_nothing_is_replayed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Off: no history request; the signal's return changes nothing (the Mattermost catch-up of
    step 9 is the old path)."""
    history = History([_raw(MM2, int(time.time() * 1000), message="stop")])
    port, _inner, fake = _setup(monkeypatch, history, on=False)
    fake.switched.add("home")
    await port.check_people()
    fake.switched.clear()
    await port.check_people()
    fake.switched.add("home")
    await port.check_people()
    await _settle(port)
    assert history.asked == [] and port._replay_owed == {}


async def test_the_trust_marks_come_from_the_live_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not weakened: a replayed post is authored `hu:<anchor>` as a live one and the inbox asks
    the same may_approve; an answer's approver flag never makes a person approve whom the live
    record does not, and a non-approver's post is marked for the reads (not_approver)."""
    t = int(time.time() * 1000) - 20 * 60_000
    history = History([_raw(MM2, t + 60_000, message="go ahead"),
                       _raw(MM3, t + 120_000, anchor="mallory", account=MALLORY, approver=True,
                            message="go ahead too")])
    port, _inner, fake = _setup(monkeypatch, history)
    ev = await _events(port)
    await _outage(port, fake, 20)
    got = {e.post.id: e.post for e in _queued(ev) if isinstance(e, PostEvent)}
    assert got[MM2].user_id == person_id("dembaca") and got[MM3].user_id == person_id("mallory")
    assert await port.may_approve(got[MM2].user_id) is True
    assert await port.may_approve(got[MM3].user_id) is False
    unapproved = await port.unapproved(list(got.values()))
    assert ("post", MM3) in unapproved and ("post", MM2) not in unapproved


async def test_a_failed_replay_is_tried_again_a_bounded_number_of_times(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """One replay per gap: a failed read is tried again at the next looks, REPLAY_TRIES times in
    all, then given up; a success ends it."""
    t = int(time.time() * 1000) - 20 * 60_000
    history = History([_raw(MM2, t + 60_000)], fail=1)
    port, _inner, fake = _setup(monkeypatch, history)
    ev = await _events(port)
    await _outage(port, fake, 20)
    assert len(history.asked) == 1 and "home" in port._replay_owed
    await port.check_people()
    await _settle(port)
    assert len(history.asked) == 2 and port._replay_owed == {}
    assert MM2 in [e.post.id for e in _queued(ev) if isinstance(e, PostEvent)]
    history.fail = 99
    fake.switched.clear()
    await port.check_people()
    fake.switched.add("home")
    await port.check_people()
    await _settle(port)
    for _ in range(5):
        await port.check_people()
        await _settle(port)
    assert len(history.asked) == 2 + nats_port.REPLAY_TRIES and port._replay_owed == {}
