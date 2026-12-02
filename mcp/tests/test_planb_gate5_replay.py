"""RT-6.42 step 12 (plan B gate 5, piece 11, #244): an outage longer than the bridge's catch-up.

With the switch `planb.on(11, channel)` on, a session without a bot has no Mattermost WebSocket
and no backfill, and the bridge's own catch-up reaches back 10 minutes. So once the bridge's
signal is fresh again after people were not heard, the session reads the gap through the
bridge's history (piece 5b) from the last people event before the outage (a minute before it,
never before the session), one task per channel, the rest after the page cap at the next look,
and delivers the people's posts and reactions none delivered before as live ones, oldest first,
marked `replayed`, judged by the same rule. Off, nothing changes.

Unit tests on the fake bus, the bridge's history answer stubbed at `NatsPort._history`; the
inbox and `server._event_items` for the marks the agent reads.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping
from typing import Any

import pytest
from fakes import BOT, WORK, FakeBus, FakeRegistrar
from test_nats_port import ME, FakeNats, _settings, make
from test_people_over_nats import _att
from test_planb_piece11 import _events, _on, _person, _queued, _reads, _settle

from mattermost_ai_agent_bus import asks, channel, compose, nats_port, server
from mattermost_ai_agent_bus.events import PostEvent
from mattermost_ai_agent_bus.nats_port import NatsEvents, NatsPort, person_id
from mattermost_ai_agent_bus.natsbus import PersonMessage
from mattermost_ai_agent_bus.websocket_inbox import WebSocketInbox

ALICE = "c" * 26  # dembaca's Mattermost account
MALLORY = "m" * 26  # another person's account, no approver
HUMAN = "h" * 26
MM1 = "q1w2e3r4t5y6u7i8o9p0a1s2d3"
MM2 = "z9x8c7v6b5n4m3l2k1j0h9g8f7"
MM3 = "p" * 26
ASK = "k" * 26
AGENT_POST = "b" * 26
HOUR_MS = 3_600_000


def _now() -> int:
    return int(time.time() * 1000)


def _record(anchor: str, account: str, approver: bool) -> dict[str, Any]:
    now = time.time()
    return {"v": 1, "account": account, "anchor": anchor, "name": anchor, "approver": approver,
            "iat": now, "exp": now + 600}


def _reaction(at: int, emoji: str = "white_check_mark", approver: bool = True) -> dict[str, Any]:
    return {"user_id": ALICE, "emoji_name": emoji, "create_at": at, "anchor": "dembaca",
            "account": _record("dembaca", ALICE, approver)}


def _raw(pid: str, at: int, *, anchor: str = "dembaca", account: str = ALICE, approver: bool = True,
         message: str = "stop", root: str = "", reactions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    raw: dict[str, Any] = {"id": pid, "channel_id": WORK, "user_id": account, "create_at": at,
                           "message": message, "anchor": anchor, "root_id": root,
                           "account": _record(anchor, account, approver)}
    if reactions:
        raw["metadata"] = {"reactions": reactions}
    return raw


class History:
    """The bridge's side: the oldest `limit` posts from `since` on, `more` and `next` past them."""

    def __init__(self, posts: list[dict[str, Any]], fail: int = 0) -> None:
        self.posts, self.fail = posts, fail
        self.asked: list[dict[str, Any]] = []
        self.hold: asyncio.Event | None = None

    async def __call__(self, channel: str, *, since: int | None = None, thread: str = "",
                       limit: int = nats_port.HISTORY_LIMIT) -> tuple[Mapping[str, Any], list[Any]]:
        self.asked.append({"channel": channel, "since": since, "thread": thread, "limit": limit})
        if self.hold is not None:
            await self.hold.wait()
        if self.fail:
            self.fail -= 1
            raise nats_port._HistoryError("busy")
        after = sorted((p for p in self.posts if p["create_at"] >= (since or 0)), key=lambda p: p["create_at"])
        got = after[:limit]
        out: dict[str, Any] = {"v": 1, "channel": channel, "posts": got}
        if len(after) > limit:
            out |= {"more": True, "next": got[-1]["create_at"] + 1}
        return out, got


def _setup(monkeypatch: pytest.MonkeyPatch, history: History, on: bool = True) -> tuple[NatsPort, Any, Any]:
    _on(monkeypatch, on)
    port, inner, fake = make()
    assert fake is not None
    port._history = history  # type: ignore[method-assign]
    port._born_ms = _now() - 3 * HOUR_MS  # a session started long before the outage
    fake.approvers.add("dembaca")
    return port, inner, fake


async def _outage(port: NatsPort, fake: Any, minutes: float, *, back: bool = True) -> int:
    """The signal fresh, a person's live post `minutes` ago, then no signal (the outage) and,
    with `back`, the signal again. Returns the live post's time in ms."""
    fake.switched.add("home")
    await port.check_people()
    t = time.time() - minutes * 60
    await port._on_person(_person(50, PersonMessage("post", MM1, "dembaca", text="before"), t))
    fake.switched.clear()
    await port.check_people()
    assert port.people_unheard() == ["home"]
    if back:
        fake.switched.add("home")
        await port.check_people()
        await _settle(port)
    return int(t * 1000)


def _ids(got: list[Any]) -> list[str]:
    return [e.post.id if isinstance(e, PostEvent) else f"r:{e.reaction.post_id}:{e.reaction.emoji_name}"
            for e in got]


async def test_a_gap_over_ten_minutes_is_replayed_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.42 step 12: the bridge's history from a minute before the last people event, once;
    the gap's posts and reactions come as a live person's, oldest first and marked replayed;
    an agent's post is no person's; no Mattermost read; a later look asks nothing again."""
    t = _now() - 30 * 60_000
    history = History([
        _raw(MM1, t, message="before"),  # the live post before the outage
        {"id": AGENT_POST, "channel_id": WORK, "user_id": AGENT_POST, "create_at": t + 1000,
         "message": "an agent's post", "bot": True},
        _raw(MM2, t + 20 * 60_000, reactions=[_reaction(t + 22 * 60_000)]),
        _raw(MM3, t + 21 * 60_000, message="and this"),
    ])
    port, inner, fake = _setup(monkeypatch, history)
    ev = await _events(port)
    at = await _outage(port, fake, 30)
    got = _queued(ev)
    assert _ids(got) == [MM1, MM2, MM3, f"r:{MM2}:white_check_mark"]  # MM1 live, the rest replayed
    assert [e.replayed for e in got] == [False, True, True, True]
    assert got[1].post.user_id == person_id("dembaca") and got[1].post.message == "stop"
    assert got[3].reaction.user_id == person_id("dembaca")
    assert len(history.asked) == 1 and history.asked[0]["since"] == at - nats_port.PEOPLE_MARGIN_MS
    assert history.asked[0]["thread"] == ""
    assert _reads(inner) == []
    for _ in range(3):
        await port.check_people()
    await _settle(port)
    assert len(history.asked) == 1 and _queued(ev) == []


async def test_posts_and_reactions_already_seen_are_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    """What came live before the outage or by the bridge's own catch-up is not delivered again,
    posts and reactions alike, and what the replay delivered a late live event does not repeat."""
    t = _now() - 15 * 60_000
    history = History([_raw(MM1, t, message="before"),
                       _raw(MM2, t + 60_000, message="caught up",
                            reactions=[_reaction(t + 70_000, "+1"), _reaction(t + 80_000, "eyes")]),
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
    # the bridge's own catch-up carried MM2 and its 👍 live as the signal came back
    await port._on_person(_person(51, PersonMessage("post", MM2, "dembaca", text="caught up"), t0 + 60))
    await port._on_person(_person(52, PersonMessage("reaction", MM2, "dembaca", emoji="+1"), t0 + 70))
    await port.check_people()
    await _settle(port)
    assert _ids(_queued(ev)) == [MM1, MM2, f"r:{MM2}:+1", f"r:{MM2}:eyes", MM3]
    await port._on_person(_person(53, PersonMessage("post", MM3, "dembaca", text="lost"), t0 + 120))
    await port._on_person(_person(54, PersonMessage("reaction", MM2, "dembaca", emoji="eyes"), t0 + 80))
    assert _queued(ev) == []


async def test_a_gap_over_an_hour_reads_its_margin_and_repeats_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fable's review: past the keys' hour the replay still reads a minute before the last people
    event (an ack time after the post's own), and the count of delivered events, not the keys,
    keeps that last post from coming twice."""
    t = _now() - 2 * HOUR_MS
    history = History([_raw(MM1, t - 500, message="before"), _raw(MM2, t + 30_000, message="right after"),
                       _raw(MM3, t + HOUR_MS, message="an hour into it")])
    port, _inner, fake = _setup(monkeypatch, history)
    ev = await _events(port)
    at = await _outage(port, fake, 120, back=False)
    port._keys = nats_port._Keys()  # the keys' hour has passed
    fake.switched.add("home")
    await port.check_people()
    await _settle(port)
    assert history.asked[0]["since"] == at - nats_port.PEOPLE_MARGIN_MS
    assert _ids(_queued(ev)) == [MM1, MM2, MM3]  # MM1 once: live


async def test_the_page_cap_owes_the_rest_to_the_next_look(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fable's review: one read walks HISTORY_PAGES pages at most, oldest first; the newest part
    of the gap is read at the next look from the newest post read, never dropped."""
    monkeypatch.setattr(nats_port, "HISTORY_LIMIT", 2)
    t = _now() - 30 * 60_000
    gap = [_raw(f"{i:026d}", t + 60_000 + i * 1000, message=f"m{i}") for i in range(13)]
    history = History(gap)
    port, _inner, fake = _setup(monkeypatch, history)
    ev = await _events(port)
    await _outage(port, fake, 30)
    first = _ids(_queued(ev))
    assert first[1:] == [p["id"] for p in gap[:10]] and "home" in port._replay_owed
    await port.check_people()
    await _settle(port)
    assert _ids(_queued(ev)) == [p["id"] for p in gap[10:]]
    assert port._replay_owed == {}
    assert history.asked[-2]["since"] == gap[9]["create_at"] + 1  # the next look from the cursor


async def test_a_full_read_that_maps_to_nothing_goes_on_from_its_cursor(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """Fable's delta review: a page walk whose posts all fail to map (here another channel's
    malformed id) still moves the replay on, from the walk's cursor, at the next look."""
    monkeypatch.setattr(nats_port, "HISTORY_LIMIT", 2)
    t = _now() - 30 * 60_000
    bad = [_raw(f"{i:026d}", t + 60_000 + i * 1000) | {"channel_id": "bad"} for i in range(12)]
    good = [_raw(MM2, t + 200_000), _raw(MM3, t + 201_000, message="more")]
    history = History(bad + good)
    port, _inner, fake = _setup(monkeypatch, history)
    ev = await _events(port)
    await _outage(port, fake, 30)
    assert _ids(_queued(ev)) == [MM1] and port._replay_owed["home"][0] == bad[9]["create_at"] + 1
    await port.check_people()
    await _settle(port)
    assert _ids(_queued(ev)) == [MM2, MM3] and port._replay_owed == {}


async def test_a_reaction_taken_back_and_given_again_is_replayed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fable's delta review: a live unreaction forgets the reaction for the replay too, so the
    same emoji given again during the outage comes."""
    t = _now() - 20 * 60_000
    history = History([_raw(MM2, t + 60_000, reactions=[_reaction(t + 10 * 60_000, "+1")])])
    port, _inner, fake = _setup(monkeypatch, history)
    ev = await _events(port)
    fake.switched.add("home")
    await port.check_people()
    t0 = t / 1000
    await port._on_person(_person(50, PersonMessage("post", MM2, "dembaca", text="stop"), t0 + 60))
    await port._on_person(_person(51, PersonMessage("reaction", MM2, "dembaca", emoji="+1"), t0 + 70))
    await port._on_person(_person(52, PersonMessage("unreaction", MM2, "dembaca", emoji="+1"), t0 + 80))
    fake.switched.clear()
    await port.check_people()
    fake.switched.add("home")
    await port.check_people()
    await _settle(port)
    got = _queued(ev)
    assert _ids(got) == [MM2, f"r:{MM2}:+1", f"r:{MM2}:+1"] and got[-1].replayed is True


async def test_an_unknown_channel_id_or_a_failed_delivery_owes_a_retry(
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Fable's delta review: a replay without the channel's id, or one whose delivery fails after
    its key was taken, is logged and owed; the retry delivers everything once."""
    t = _now() - 20 * 60_000
    history = History([_raw(MM2, t + 60_000), _raw(MM3, t + 120_000, message="more")])
    port, _inner, fake = _setup(monkeypatch, history)
    ev = await _events(port)
    real_map = port._people_map

    async def no_ids() -> dict[str, str]:
        return {}

    port._people_map = no_ids  # type: ignore[method-assign]
    with caplog.at_level("WARNING", logger="mattermost_ai_agent_bus.nats_port"):
        await _outage(port, fake, 20)
    assert history.asked == [] and "home" in port._replay_owed
    assert any("not known" in r.getMessage() for r in caplog.records)
    port._people_map = real_map  # type: ignore[method-assign]
    real_tell, calls = port._tell, {"n": 0}

    def flaky(item: Any) -> None:
        calls["n"] += 1
        if calls["n"] == 1 and isinstance(item, PostEvent) and item.post.id == MM2:
            raise RuntimeError("queue")
        real_tell(item)

    port._tell = flaky  # type: ignore[method-assign]
    await port.check_people()
    await _settle(port)
    assert _ids(_queued(ev)) == [] and "home" in port._replay_owed  # MM2 given back, not lost
    await port.check_people()
    await _settle(port)
    assert _ids(_queued(ev)) == [MM2, MM3] and port._replay_owed == {}


async def test_a_session_start_reads_nothing_from_before_the_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fable's review: a session that starts while no signal is fresh replays from its own start,
    without the minute's margin: a restarted session holds no keys, and a "go" from before it
    must not come again as a trusted human's."""
    history = History([])
    port, _inner, fake = _setup(monkeypatch, history)
    port._born_ms = _now()
    history.posts = [_raw(MM1, port._born_ms - 30_000, message="go"),
                     _raw(MM2, port._born_ms + 1000, message="stop")]
    ev = await _events(port)
    await port.check_people()  # no signal yet: not heard from the start
    fake.switched.add("home")
    await port.check_people()
    await _settle(port)
    assert history.asked[0]["since"] == port._born_ms
    assert _ids(_queued(ev)) == [MM2]


async def test_a_flap_during_a_read_runs_one_task_per_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fable's review: the signal running out and back while a read runs starts no second task:
    the earlier start is owed and read once that one ends, and nothing comes twice."""
    t = _now() - 20 * 60_000
    history = History([_raw(MM2, t + 60_000), _raw(MM3, t + 120_000, message="more")])
    history.hold = asyncio.Event()
    port, _inner, fake = _setup(monkeypatch, history)
    ev = await _events(port)
    await _outage(port, fake, 20, back=False)
    fake.switched.add("home")
    await port.check_people()
    await asyncio.sleep(0)
    fake.switched.clear()
    await port.check_people()
    fake.switched.add("home")
    await port.check_people()
    assert len(port._replaying) == 1 and len(history.asked) == 1 and "home" in port._replay_owed
    history.hold.set()
    await _settle(port)
    await port.check_people()
    await _settle(port)
    assert len(history.asked) == 2 and port._replay_owed == {} and not port._replaying
    assert _ids(_queued(ev)) == [MM1, MM2, MM3]


async def test_an_owed_retry_survives_a_new_gap(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fable's review: a failed replay owed while the channel goes deaf again (after a live event
    moved the last people event on) is kept as the new gap's start, not dropped."""
    t = _now() - 20 * 60_000
    history = History([_raw(MM2, t + 60_000)], fail=1)
    port, _inner, fake = _setup(monkeypatch, history)
    ev = await _events(port)
    at = await _outage(port, fake, 20)
    since = at - nats_port.PEOPLE_MARGIN_MS
    assert port._replay_owed == {"home": (since, nats_port.REPLAY_TRIES - 1)}
    await port._on_person(_person(60, PersonMessage("post", MM3, "dembaca", text="live"), time.time()))
    fake.switched.clear()
    await port.check_people()
    assert port._replay_owed == {} and port._unheard["home"] == since
    fake.switched.add("home")
    await port.check_people()
    await _settle(port)
    assert history.asked[-1]["since"] <= since and MM2 in _ids(_queued(ev))


async def test_with_the_switch_off_nothing_is_replayed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Off: no history request; the signal's return changes nothing (the Mattermost catch-up of
    step 9 is the old path)."""
    history = History([_raw(MM2, _now(), message="stop")])
    port, _inner, fake = _setup(monkeypatch, history, on=False)
    fake.switched.add("home")
    await port.check_people()
    fake.switched.clear()
    await port.check_people()
    fake.switched.add("home")
    await port.check_people()
    await _settle(port)
    assert history.asked == [] and port._replay_owed == {} and not port._replaying


async def test_a_failed_replay_is_tried_again_a_bounded_number_of_times(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """One replay per gap: a failed read is tried again at the next looks, REPLAY_TRIES times in
    all, then given up."""
    t = _now() - 20 * 60_000
    history = History([_raw(MM2, t + 60_000)], fail=99)
    port, _inner, fake = _setup(monkeypatch, history)
    await _outage(port, fake, 20)
    for _ in range(6):
        await port.check_people()
        await _settle(port)
    assert len(history.asked) == nats_port.REPLAY_TRIES and port._replay_owed == {}


# --- through the inbox and the server's marks -----------------------------------------------------

async def _through_server(monkeypatch: pytest.MonkeyPatch, history: History,
                          approvers: set[str]) -> list[tuple[Any, dict[str, Any]]]:
    _on(monkeypatch)
    inner = FakeBus(FakeRegistrar(), trusted={HUMAN: "dembaca"}, names={HUMAN: "dembaca"})
    inner.registrar.session = inner.registrar.info
    inner.work_channel_name = "home"
    port = NatsPort(inner, _settings(), ("home",), echo_wait=0.5)  # type: ignore[arg-type]
    fake = FakeNats(port)
    port.use_bus(fake)
    port._history = history  # type: ignore[method-assign]
    port._born_ms = _now() - 3 * HOUR_MS
    fake.attestations[ME] = _att()
    fake.approvers |= approvers
    client = compose.Remembered(port)  # type: ignore[arg-type]
    monkeypatch.setattr(server, "_get_client", lambda: client)
    inbox = WebSocketInbox(client=client, watched_channel_ids={WORK}, source=NatsEvents(port))  # type: ignore[arg-type]
    try:
        await inbox.ensure_connected()
        await _outage(port, fake, 30)
        events = await inbox.take(timeout_sec=2, max_events=20)
        return list(zip(events, await server._event_items(events), strict=True))
    finally:
        await inbox.close()


async def test_the_delivered_items_carry_the_live_trust_marks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not weakened: a replayed post reaches the agent marked by the same rule as a live one,
    from_trusted_human by the attested anchor and not_approver without a live approver record,
    whatever approver flag the bridge's answer carries; another person is no trusted human; each
    item says it was replayed, also as a channel tag's attribute."""
    t = _now() - 30 * 60_000
    history = History([_raw(MM2, t + 60_000, message="go ahead", approver=True),
                       _raw(MM3, t + 120_000, anchor="mallory", account=MALLORY, message="go too")])
    items = {e.post.id: i for e, i in await _through_server(monkeypatch, history, set())}
    assert items[MM2]["from_trusted_human"] is True and items[MM2]["not_approver"] is True
    assert items[MM2]["replayed"] is True
    assert items[MM3]["from_trusted_human"] is False and items[MM3]["replayed"] is True
    assert "replayed" not in items[MM1]  # the live post before the outage
    assert channel.notification(items[MM2])["meta"]["replayed"] == "true"
    approved = {e.post.id: i for e, i in await _through_server(monkeypatch, History(history.posts), {"dembaca"})}
    assert approved[MM2]["from_trusted_human"] is True and "not_approver" not in approved[MM2]


async def test_a_late_answer_is_expired_and_a_mention_wakes(monkeypatch: pytest.MonkeyPatch) -> None:
    """A replayed answer in an ask's thread more than 24 h after the ask is marked expired by its
    own time, as a live one; a replayed post that names the bot is a mention."""
    asks.add(BOT, ASK, "dembaca", ASK, title="merge?", at=time.time() - 25 * 3600)
    t = _now() - 30 * 60_000
    history = History([_raw(MM2, t + 60_000, message="yes", root=ASK),
                       _raw(MM3, t + 120_000, message="@agent-agent-x stop")])
    items = {e.post.id: (e, i) for e, i in await _through_server(monkeypatch, history, {"dembaca"})}
    assert items[MM2][1]["expired"] is True and items[MM2][1]["replayed"] is True
    assert items[MM3][0].kind == "mention" and items[MM3][1]["replayed"] is True


async def test_a_gap_replayed_before_the_first_wait_is_kept_for_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """#450 with RT-6.42 step 12: a gap replayed while no inbox listens (the bridge's signal fresh
    again before the first wait_for_events) is kept as a live person's event is, handed to the
    first inbox, and dates the row's Mattermost lane by its newest post."""
    t = _now() - 30 * 60_000
    history = History([_raw(MM1, t, message="before"), _raw(MM2, t + 20 * 60_000),
                       _raw(MM3, t + 21 * 60_000, message="and this")])
    port, _, fake = _setup(monkeypatch, history)
    await _outage(port, fake, 30)  # no inbox yet
    assert port._people_post_at["home"] == t + 21 * 60_000
    q = port.subscribe()
    got = [q.get_nowait() for _ in range(q.qsize())]
    assert _ids(got) == [MM1, MM2, MM3] and [e.replayed for e in got] == [False, True, True]
