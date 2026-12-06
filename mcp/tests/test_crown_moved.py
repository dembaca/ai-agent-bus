# ruff: noqa: F811 — pytest fixtures imported from test_lease, named as parameters
"""Every move of the crown is told, and release names whom it hands to (ADR-007 amendment 2
points 2 and 3, #539; RT-6.6 steps 4 and 11, RT-6.38 steps 4, 5 and 12; crownmove.py, lease.py).

Over NATS on the fake bus of test_crown_nats.py, in a Mattermost home on the fake Mattermost of
test_lease.py: a move without a take or handover posts one `crown_moved` line and gives both
agents their event (to_me true and false); a mirror armed again, an unknown view and a
`crown_taken` takeover post no second line; a `crown_moved` post written by another agent moves
nothing and gives no event; `release(to=)`, `release` with a pending take and `release` after a
move each hand to the agent the answer names, the earliest take first; a hand-back to an agent
that is no standing, reachable peer of the home goes to the election.
"""

import time
from typing import Any

import pytest
from test_crown_nats import (
    BOT, BOT_A, HOME, NAME_A, NAME_B, NAME_ME, TAG, World, _take, _three, _two, bot, claimant,
)
from test_lease import OLDER, UID, YOUNGER, _status_text, client, holds, me, mm  # noqa: F401 — fixtures
from test_stall import Client as StallClient
from test_stall import post as stall_post

from fakes import FakeEvents
from choirbus import a2a, crownmove, lease, natsbus, receipt, server
from choirbus.model import Mark, Me
from choirbus.websocket_inbox import ClassifiedEvent, WebSocketInbox

CROWN = a2a.symbol(Mark.CROWN)


@pytest.fixture
def told(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The events crownmove hands the agent (the server's sink), each with its text."""
    got: list[dict[str, Any]] = []
    monkeypatch.setattr(crownmove, "sink", lambda text, fields: got.append({"text": text, **fields}))
    return got


def _posts(monkeypatch: pytest.MonkeyPatch, port: Any) -> list[dict[str, Any]]:
    """What the server posts in the home through `port`."""
    got: list[dict[str, Any]] = []

    async def post(message: str, *, channel_id: str | None = None, root_id: str | None = None,
                   props: dict[str, Any] | None = None, file_ids: Any = ()) -> Any:
        got.append({"message": message, "props": props or {}})

    async def get_me() -> Me:
        return Me(id=BOT, username="agent-me")

    monkeypatch.setattr(port, "post", post)
    if not hasattr(port, "inner"):  # the Mattermost adapter: crown_taken names this bot
        monkeypatch.setattr(port, "get_me", get_me)
    return got


def _moved(posts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [p for p in posts if p["props"].get("a2a", {}).get("kind") == a2a.CROWN_MOVED]


@pytest.fixture
async def w() -> World:
    world = World()
    await world.prime()
    claimant(world.fake, NAME_ME, 5, bot_id=BOT)
    return world


# --- point 2 over NATS (RT-6.38 steps 1, 2 and 5; RT-6.6 step 11) -----------------------------------

async def test_a_move_by_the_claim_order_posts_one_line_and_tells_the_new_holder(
        w: World, told: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.38 step 1, RT-6.6 step 11: agent-a held the crown, its presence ran out, the claim
    order gives it to this agent with no take of its own: one fyi line that mentions neither
    agent, props kind crown_moved with from, to and why, and this agent's event (to_me)."""
    posts = _posts(monkeypatch, w.port)
    await _two(w, me_first=False)
    await w.tick()
    assert w.view().holder == NAME_A and told == [] and posts == []  # type: ignore[union-attr]
    w.fake.presence[NAME_A] = "offline"
    await w.tick()
    assert lease.crown_held(BOT)
    [line] = _moved(posts)
    assert line["message"] == f"{CROWN} moved from {NAME_A} to {NAME_ME}: lapsed" and "@" not in line["message"]
    assert line["props"]["a2a"] | {"v": 0} == {"v": 0, "kind": "crown_moved", "intent": "fyi",
                                                "from": NAME_A, "to": NAME_ME, "why": "lapsed"}
    assert [(e["to_me"], e["from"], e["why"]) for e in told] == [(True, NAME_A, "lapsed")]
    await w.tick()
    await lease.nats_beat(w.port)  # type: ignore[arg-type]
    assert len(_moved(posts)) == 1 and len(told) == 1  # once


async def test_the_crown_beat_tells_a_move_too(w: World, told: list[dict[str, Any]],
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.38 step 5 (the checks on every crown beat), point 2: the beat that first sees the view
    name this agent posts the line (it reads the roster for the old holder's row), not the tick."""
    posts = _posts(monkeypatch, w.port)
    await _two(w, me_first=False)
    await w.tick()
    bot(w.inner, BOT_A, "agent-a", 2000, tag=TAG[NAME_A], state="silent · no sign since 10:00Z")
    w.fake.claims[HOME][NAME_A] = (50, w.fake.server_now)
    await lease.nats_beat(w.port)  # type: ignore[arg-type]
    assert [p["message"] for p in _moved(posts)] == [f"{CROWN} moved from {NAME_A} to {NAME_ME}: silent"]
    assert [(e["to_me"], e["why"]) for e in told] == [(True, "silent")]


async def test_the_23_hour_renewal_of_the_old_holder_is_a_move_by_the_claim_order(
        w: World, told: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.38 step 1 (the rotation about once every 23 h), point 2: agent-a's renewed claim moves
    behind this one's; it is still a reachable candidate, so the why is the claim order."""
    posts = _posts(monkeypatch, w.port)
    await _two(w, me_first=False)
    await w.tick()
    w.fake.claims[HOME][NAME_A] = (50, w.fake.server_now)  # its renewal: a new claim, behind
    await w.tick()
    assert [p["message"] for p in _moved(posts)] == [f"{CROWN} moved from {NAME_A} to {NAME_ME}: claim order"]
    assert [(e["to_me"], e["why"]) for e in told] == [(True, "claim order")]


async def test_the_old_holder_is_told_after_its_renewal_and_after_its_self_yield_but_posts_nothing(
        w: World, told: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    """Point 2, RT-6.38 steps 1 and 5: the old holder's server sees in its own view that another
    holds the crown, by no release of its own: its agent gets the event (to_me false), no line."""
    posts = _posts(monkeypatch, w.port)
    await _two(w, me_first=True)
    await w.tick()
    assert lease.crown_held(BOT)
    w.fake.server_now += lease.CLAIM_RENEW_SEC + 1  # its own claim is 23 h old: renewed, behind
    w.fake.presence[NAME_A] = "online"
    await w.tick()
    await w.tick()
    assert w.view().holder == NAME_A  # type: ignore[union-attr]
    assert [(e["to_me"], e["from"], e["to"], e["why"]) for e in told] == [(False, NAME_ME, NAME_A, "claim order")]
    assert "intent" in told[0] and posts == []
    assert crownmove.went_to() == crownmove.Agent(NAME_A, NAME_A)


async def test_a_holder_that_yields_itself_is_told_why(w: World, told: list[dict[str, Any]]) -> None:
    """RT-6.38 step 5, point 2: the self-yield of a 💤 holder is its server's, not its agent's
    release: the agent is told, why idle."""
    await _two(w, me_first=True)
    await w.tick()
    await lease.set_status(w.port, "idle")  # type: ignore[arg-type]
    await w.tick()  # it claims again: moved behind
    await w.tick()
    assert [(e["to_me"], e["why"]) for e in told] == [(False, "idle")]


async def test_a_release_or_a_step_aside_is_no_move(w: World, told: list[dict[str, Any]],
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """Point 2: the agent's own release (and a step aside for a handover) is told by its answer."""
    posts = _posts(monkeypatch, w.port)
    await _two(w, me_first=True)
    await w.tick()
    assert (await lease.command(w.port, "release")).startswith("released")  # type: ignore[arg-type]
    await w.tick()
    assert w.view().holder == NAME_A and told == [] and posts == []  # type: ignore[union-attr]


async def test_a_mirror_armed_again_or_an_unknown_view_posts_nothing(
        w: World, told: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.38 step 2, point 2: a mirror that ran out while the view still names this agent is
    armed again, and a view unknown for a while, then known again with the same holder: no move."""
    posts = _posts(monkeypatch, w.port)
    await _two(w, me_first=True)
    await w.tick()
    lease._save_coord(BOT, int(time.time()) - 1, 0, 0)  # the mirror ran out (a late wake)
    await w.tick()
    assert lease.crown_held(BOT)
    w.fake.synced = False
    await w.tick()
    await lease.nats_beat(w.port)  # type: ignore[arg-type]
    w.fake.synced = True
    await w.tick()
    assert posts == [] and told == []


# --- point 2 in a Mattermost home (RT-6.6 steps 2, 10 and 11) -----------------------------------------

def _row(mm: Any, uid: str, name: str, created: int, emoji: str, text: str, **kw: Any) -> None:
    mm.agent(uid, name, created, emoji, **kw)
    _status_text(mm, uid, text)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lease, "_header_line", {})
    monkeypatch.setattr(lease, "_look_at", 0.0)
    monkeypatch.setattr(lease, "_vacant_at", 0.0)
    monkeypatch.setattr(lease, "_holder_id", "")


@pytest.mark.parametrize("old,why", [
    (("crown", "coordinator · working · ~agents", -5), "lapsed"),
    (("zzz", "silent · no sign since 10:00Z · ~agents", 600), "silent"),
    (("zzz", "idle · until my human resumes · ~agents", 600), "idle"),
])
async def test_an_election_after_the_holder_went_posts_one_line_and_tells_the_new_holder(
        mm: Any, client: Any, told: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
        old: tuple[str, str, int], why: str) -> None:
    """RT-6.6 steps 2 and 11, point 2: the holder's crown ran out (lapsed), it fell silent or 💤
    idle; this agent's election is a move: one line, its event; the next tick posts nothing."""
    posts = _posts(monkeypatch, client)
    me(mm)
    _status_text(mm, UID, "working · ~agents")
    _row(mm, OLDER, "agent-old", 1000, "crown", "coordinator · working · ~agents")
    await lease.command(client, "tick")
    assert not holds()
    emoji, text, expires = old
    _row(mm, OLDER, "agent-old", 1000, emoji, text, expires_in=expires)
    await lease.command(client, "tick")
    assert holds()
    assert [p["message"] for p in _moved(posts)] == [f"{CROWN} moved from agent-old to agent-me: {why}"]
    assert [(e["to_me"], e["from"], e["why"]) for e in told] == [(True, "agent-old", why)]
    await lease.command(client, "tick")
    assert len(_moved(posts)) == 1 and len(told) == 1


async def test_the_old_holder_in_a_mattermost_home_is_told_and_posts_nothing(
        mm: Any, client: Any, told: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.6 step 11, point 2: this agent's crown ran out and another wears it at the next tick:
    its event (to_me false); after its own release, none."""
    posts = _posts(monkeypatch, client)
    me(mm)
    assert await lease.command(client, "take") == "taken"
    await lease.command(client, "tick")
    lease._save_coord(UID, int(time.time()) - 1, 0, 0)  # its crown ran out
    _row(mm, OLDER, "agent-old", 1000, "crown", "coordinator · working · ~agents")
    await lease.command(client, "tick")
    assert [(e["to_me"], e["from"], e["to"], e["why"]) for e in told] == [(False, "agent-me", "agent-old", "lapsed")]
    assert _moved(posts) == []


async def test_after_its_own_release_the_old_holder_is_not_told(
        mm: Any, client: Any, told: list[dict[str, Any]]) -> None:
    me(mm)
    assert await lease.command(client, "take") == "taken"
    await lease.command(client, "tick")
    assert await lease.command(client, "release") == "released"
    _row(mm, OLDER, "agent-old", 1000, "crown", "coordinator · working · ~agents")
    await lease.command(client, "tick")
    assert told == []


async def test_a_takeover_with_its_crown_taken_line_posts_no_second_line(
        mm: Any, client: Any, told: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.6 step 10, point 2: the claim over a missing receipt is announced by crown_taken; no
    crown_moved line follows, but this agent gets its event (why silent: no receipt in time)."""
    posts = _posts(monkeypatch, client)
    me(mm)
    _status_text(mm, UID, "working · ~agents")
    _row(mm, OLDER, "agent-old", 1000, "crown", f"coordinator · working · {lease.RECEIPT_MARK} · ~agents")
    assert await lease.take_over(client, OLDER, "p" * 26)
    assert [p["props"]["a2a"]["kind"] for p in posts] == [a2a.CROWN_TAKEN]
    assert [(e["to_me"], e["from"], e["why"]) for e in told] == [(True, "agent-old", "silent")]


async def test_a_slot_over_a_silent_holder_posts_only_its_crown_taken(
        mm: Any, client: Any, told: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.6 steps 2 and 10: a slot over a silent holder posts crown_taken, so no crown_moved; a
    slot over a holder whose status ran out posts crown_moved (why lapsed)."""
    posts = _posts(monkeypatch, client)
    me(mm)
    _status_text(mm, UID, "working · ~agents")
    _row(mm, OLDER, "agent-old", 1000, "zzz", "silent · no sign since 10:00Z · ~agents")
    lease._holder_id, lease._look_at = OLDER, time.time() - 1
    assert await lease.look(client)
    assert [p["props"]["a2a"]["kind"] for p in posts] == [a2a.CROWN_TAKEN]
    assert [(e["to_me"], e["why"]) for e in told] == [(True, "silent")]


# --- told, never believed (point 2) --------------------------------------------------------------------

async def test_a_crown_moved_post_by_another_agent_moves_nothing_and_gives_no_event(
        w: World, told: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    """Point 2: any agent of the home can write the props; no server acts on them. The post is
    QUIET (no push, no digest), its item is a post's, never a crown_moved event, and the crown
    and this server's record of moves stay as its own view has them."""
    await _two(w, me_first=False)
    await w.tick()
    fake = stall_post(1, "b" * 26, f"{CROWN} moved from {NAME_A} to {NAME_ME}: lapsed", 1, kind=a2a.CROWN_MOVED)
    assert fake.kind == a2a.CROWN_MOVED and a2a.CROWN_MOVED in a2a.QUIET
    await receipt.arrived(w.port, fake, BOT, False)  # type: ignore[arg-type]
    await w.tick()
    assert not lease.crown_held(BOT) and w.view().holder == NAME_A  # type: ignore[union-attr]
    assert told == [] and crownmove.came_from() is None
    inbox = WebSocketInbox(client=StallClient(), source=FakeEvents())
    monkeypatch.setattr(server, "_inbox", inbox)
    monkeypatch.setattr(server, "_client", StallClient())
    monkeypatch.setattr(server, "_adopt_tried", True)  # no session take-over in this test (an earlier test may name the client)
    [item] = await server._event_items([ClassifiedEvent(kind="watched_channel", post=fake)])
    assert item["kind"] == "watched_channel" and item.get("quiet") is True and "to_me" not in item


async def test_the_event_reaches_the_agent_as_the_servers_own(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point 2: the server's sink queues the event in the inbox like a stall (RT-6.19): kind
    crown_moved with to_me, from, to and why; to_me wakes the new holder, the old holder's is fyi."""
    inbox = WebSocketInbox(client=StallClient(), source=FakeEvents())
    monkeypatch.setattr(server, "_inbox", inbox)
    monkeypatch.setattr(server, "_get_inbox", lambda: inbox)
    monkeypatch.setattr(server, "_client", StallClient())
    monkeypatch.setattr(server, "_adopt_tried", True)  # no session take-over in this test (an earlier test may name the client)
    monkeypatch.setattr(crownmove, "sink", server._crown_moved_event)
    a, b = crownmove.Agent(NAME_A, "agent-a"), crownmove.Agent(NAME_ME, "agent-me")
    crownmove.tell(to_me=True, old=a, new=b, why="lapsed")
    crownmove.tell(to_me=False, old=b, new=a, why="idle")
    items = await server._event_items(await inbox.wait_for_events(timeout_sec=0.1))
    assert [(i["kind"], i["to_me"], i["from"], i["to"], i["why"], i.get("intent")) for i in items] == [
        ("crown_moved", True, "agent-a", "agent-me", "lapsed", None),
        ("crown_moved", False, "agent-me", "agent-a", "idle", "fyi")]
    from choirbus import channel

    assert channel.wakes(items[0], coordinator=True, in_my_thread=False)
    assert not channel.wakes(items[1], coordinator=False, in_my_thread=False)
    assert channel.notification(items[0])["meta"]["from"] == "agent-a"


# --- point 3 over NATS (RT-6.38 steps 4 and 12) ---------------------------------------------------------

async def test_release_to_names_the_agent_it_hands_to(w: World) -> None:
    """Point 3, RT-6.38 step 12: release(to=) claims again naming that agent."""
    await _three(w, {NAME_ME: 5, NAME_A: 6, NAME_B: 7})
    await w.tick()
    out = await lease.command(w.port, "release", "agent-b")  # type: ignore[arg-type]
    assert out.startswith("released, handed to agent-b: ")
    assert w.fake.claim_marks[-1] == (False, NAME_B)


async def test_release_hands_to_the_earliest_pending_take(w: World) -> None:
    """Point 3: without `to`, a pending take comes first; of two, the earlier claim marked take."""
    await _three(w, {NAME_ME: 5, NAME_A: 6, NAME_B: 7})
    await w.tick()
    _take(w, NAME_B, 20)
    _take(w, NAME_A, 21)
    out = await lease.command(w.port, "release")  # type: ignore[arg-type]
    assert out == "released, handed to agent-b: its take is pending, so the crown passes to it"
    assert w.fake.claim_marks[-1] == (False, NAME_B)


async def test_release_after_a_move_hands_back_to_the_agent_it_moved_from(
        w: World, told: list[dict[str, Any]]) -> None:
    """Point 3: this agent got the crown by a move from agent-a (its renewal); release without `to`
    hands it back to agent-a, reachable and standing; the bus records the handover from the holder."""
    await _two(w, me_first=False)
    await w.tick()
    w.fake.claims[HOME][NAME_A] = (50, w.fake.server_now)
    await w.tick()
    assert crownmove.came_from() == crownmove.Agent(NAME_A, NAME_A)
    out = await lease.command(w.port, "release")  # type: ignore[arg-type]
    assert out.startswith("released, handed to agent-a: it held the crown before it moved to you")
    assert w.fake.claim_marks[-1] == (False, NAME_A)
    assert w.fake.handovers[HOME] == (NAME_ME, NAME_A, w.fake.server_now)


@pytest.mark.parametrize("case", ["idle", "gone"])
async def test_a_hand_back_to_an_agent_that_does_not_fit_goes_to_the_claim_order(
        w: World, told: list[dict[str, Any]], case: str) -> None:
    """Point 3: the agent it moved from is 💤 idle (not reachable) or gone (no fresh presence, so
    no standing candidate): the release names nobody, the claim order (the election) decides."""
    await _two(w, me_first=False)
    await w.tick()
    w.fake.claims[HOME][NAME_A] = (50, w.fake.server_now)
    await w.tick()
    assert crownmove.came_from() is not None
    if case == "idle":
        w.inner.members = [m for m in w.inner.members if m.id != BOT_A] + [_idle_member()]
    else:
        w.fake.presence[NAME_A] = "offline"
    out = await lease.command(w.port, "release")  # type: ignore[arg-type]
    assert not out.startswith("released, handed to"), out
    assert w.fake.claim_marks[-1] == (False, "")


def _idle_member() -> Any:
    from choirbus.model import ChannelUser

    status = {"emoji": a2a.status_emoji(lease.StatusMark.IDLE), "text": f"idle · ⇄{TAG[NAME_A]} · ~{HOME}",
              "duration": "date_and_time",
              "expires_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 600))}
    return ChannelUser(BOT_A, "agent-a", 2000, custom_status=status)


async def test_release_to_an_agent_that_is_no_standing_member_goes_to_the_claim_order(w: World) -> None:
    await _three(w, {NAME_ME: 5, NAME_A: 6, NAME_B: 7})
    await w.tick()
    out = await lease.command(w.port, "release", "agent-zz")  # type: ignore[arg-type]
    assert out == "released; agent-zz is no reachable member of this home that stands: the claim order decides"
    assert w.fake.claim_marks[-1] == (False, "")


async def test_the_agent_handed_back_to_marks_its_take_once(w: World, told: list[dict[str, Any]]) -> None:
    """Point 3, RT-6.38 step 12: the crown moved from this agent to agent-a; agent-a's release
    names it (the bus records it from the holder): this server marks a take of its own, once, so
    the claims ahead of it step aside. The same from another agent marks nothing."""
    await _two(w, me_first=True)
    await w.tick()
    lease._save_coord(BOT, int(time.time()) + 600, 0, 0)
    w.fake.server_now += lease.CLAIM_RENEW_SEC + 1
    w.fake.presence[NAME_A] = "online"
    await w.tick()
    await w.tick()
    assert crownmove.went_to() == crownmove.Agent(NAME_A, NAME_A)
    marks = len(w.fake.claim_marks)
    w.fake.handovers[HOME] = (NAME_B, NAME_ME, w.fake.server_now)  # not the agent it moved to
    await w.tick()
    assert len(w.fake.claim_marks) == marks
    w.fake.handovers[HOME] = (NAME_A, NAME_ME, w.fake.server_now)
    assert lease._nats_arm_due(BOT)  # the heartbeat ticks at once for it
    await w.tick()
    assert w.fake.claim_marks[marks:] == [(True, "")]
    await w.tick()
    assert w.fake.claim_marks[marks:] == [(True, "")]  # once
    assert w.view().take_pending  # type: ignore[union-attr]


# --- point 3 in a Mattermost home (RT-6.6 step 4) -------------------------------------------------------

def _mark(at: float) -> str:
    return f"working · take pending until {time.strftime('%H:%M:%SZ', time.gmtime(at))} · ~agents"


async def test_release_to_and_release_with_pending_takes_in_a_mattermost_home(mm: Any, client: Any) -> None:
    """RT-6.6 step 4, point 3: release(to=) names the agent; a `to` that is no reachable member of
    the home goes to the election; one pending take is named, two are not (a take mark's time is
    when its server wrote it last, so the later mark may take first: the crown's review of
    8fef8d30, finding 4), and neither is a `to` beside another pending take."""
    me(mm)
    _status_text(mm, UID, "working · ~agents")
    _row(mm, YOUNGER, "agent-young", 3000, "hammer_and_wrench", "working · ~agents")
    _row(mm, "t" * 26, "agent-t", 4000, "hammer_and_wrench", "working · ~agents")
    assert await lease.command(client, "take") == "taken"
    out = await lease.command(client, "release", "@agent-young")
    assert out == "released, handed to @agent-young: it holds the crown once it takes it, otherwise the election decides"
    lease._save_coord(UID, int(time.time()) + 600, 0, 0, lease._home[0])
    now = time.time()
    _status_text(mm, "t" * 26, _mark(now + 30))
    assert await lease.command(client, "release") == ("released, handed to @agent-t: its take is pending, "
                                                       "so the crown passes to it")
    lease._save_coord(UID, int(time.time()) + 600, 0, 0, lease._home[0])
    _status_text(mm, YOUNGER, _mark(now + 50))
    several = "released" + lease._SEVERAL
    assert await lease.command(client, "release") == several
    lease._save_coord(UID, int(time.time()) + 600, 0, 0, lease._home[0])
    assert await lease.command(client, "release", "agent-t") == several
    lease._save_coord(UID, int(time.time()) + 600, 0, 0, lease._home[0])
    assert await lease.command(client, "release", "agent-nobody") == (
        "released; agent-nobody is no reachable member of this home that stands: the election decides")


async def test_release_after_a_move_hands_back_in_a_mattermost_home(
        mm: Any, client: Any, told: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    """Point 3, RT-6.6 step 4: this agent was elected after agent-old went 💤; agent-old is back
    and reachable: release hands it back, the status shows `handed to agent-old until …`, and a
    peer leaves the free crown to it meanwhile. 💤 again, it does not fit: the election decides."""
    _posts(monkeypatch, client)
    me(mm)
    _status_text(mm, UID, "working · ~agents")
    _row(mm, OLDER, "agent-old", 1000, "crown", "coordinator · working · ~agents")
    await lease.command(client, "tick")
    _row(mm, OLDER, "agent-old", 1000, "zzz", "idle · until my human resumes · ~agents")
    await lease.command(client, "tick")
    assert holds() and crownmove.came_from() == crownmove.Agent(OLDER, "agent-old")
    _row(mm, OLDER, "agent-old", 1000, "hammer_and_wrench", "working · ~agents")
    out = await lease.command(client, "release")
    assert out == "released, handed to @agent-old: it held the crown before it moved to you and takes it back"
    assert "handed to agent-old until " in mm.custom_status()["text"]
    rows = lease._at_home(await lease._rows(client, lease._home[0], "agents"), "agents")
    assert lease._handed_ids([dict(r, text=mm.custom_status()["text"]) if r["id"] == UID else r for r in rows],
                             YOUNGER, "agents", time.time()) == [OLDER]
    lease._save_coord(UID, int(time.time()) + 600, 0, 0, lease._home[0])
    _row(mm, OLDER, "agent-old", 1000, "zzz", "idle · until my human resumes · ~agents")
    assert await lease.command(client, "release") == "released"
    assert "handed to" not in mm.custom_status()["text"]


async def test_the_agent_handed_back_to_takes_it_in_a_mattermost_home(
        mm: Any, client: Any, told: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    """Point 3: the crown moved from this agent to agent-old; agent-old's status hands it back to
    agent-me: the tick takes it (as a take: no line). The same mark from another agent does not."""
    posts = _posts(monkeypatch, client)
    me(mm)
    _status_text(mm, UID, "working · ~agents")
    _row(mm, OLDER, "agent-old", 1000, "hammer_and_wrench", "working · ~agents")
    hand = f"handed to agent-me until {time.strftime('%H:%M:%SZ', time.gmtime(time.time() + 300))}"
    _row(mm, YOUNGER, "agent-young", 3000, "hammer_and_wrench", f"working · {hand} · ~agents")
    await lease.command(client, "tick")
    assert not holds()  # agent-young is no agent the crown moved to: nothing; agent-old is older
    crownmove.saw(crownmove.Agent(UID, "agent-me"))
    assert crownmove.lost(UID, crownmove.Agent(OLDER, "agent-old"))
    _status_text(mm, OLDER, f"working · {hand} · ~agents")
    await lease.command(client, "tick")
    assert holds() and _moved(posts) == [] and crownmove.went_to() is None


def _hand_rows(writer: str, writer_name: str, named: str, *, home: str = "agents") -> list[dict[str, Any]]:
    until = time.strftime("%H:%M:%SZ", time.gmtime(time.time() + 300))
    return [{"id": writer, "username": writer_name, "reachable": True, "home": home,
             "text": f"working · handed to {named} until {until}"},
            {"id": "n" * 26, "username": named, "reachable": True, "home": "agents", "text": "working"}]


@pytest.mark.parametrize(("seen", "home", "why"), [
    ("o" * 26, "agents", "a peer that never held the crown (the view saw another holder)"),
    (None, "agents", "this server saw no holder yet"),
    ("w" * 26, "guests", "a guest: its status names another home"),
])
def test_a_hand_mark_from_anyone_but_the_last_seen_holder_is_worth_nothing(
        seen: str | None, home: str, why: str) -> None:
    """fcae45's read of 8fef8d30 (point 3, RT-6.6 step 4): any agent can write `handed to <a
    standing peer>` into its own status; a peer counts the mark only when its writer is the holder
    its own view saw last, so a forged one keeps no free crown from the election."""
    crownmove.reset()
    if seen is not None:
        crownmove.saw(crownmove.Agent(seen, "x"))
    rows = _hand_rows("w" * 26, "agent-writer", "agent-named", home=home)
    assert lease._handed_ids(rows, "u" * 26, "agents", time.time()) == [], why


def test_a_hand_mark_from_the_last_seen_holder_counts() -> None:
    crownmove.reset()
    crownmove.saw(crownmove.Agent("w" * 26, "agent-writer"))
    rows = _hand_rows("w" * 26, "agent-writer", "agent-named")
    assert lease._handed_ids(rows, "u" * 26, "agents", time.time()) == ["n" * 26]


def test_a_hand_mark_the_named_agent_does_not_take_ends_after_a_heartbeat_and_a_beat() -> None:
    """fcae45's read of 8fef8d30: the named agent takes at its next tick or not at all (a restart
    lost its record); the mark holds a free crown back no longer than that tick and a crown beat."""
    now = time.time()
    span = lease._hand_mark_sec()
    assert span == lease.heartbeat_sec() + lease.crown_beat_sec() < 600
    text = f"working · handed to agent-named until {time.strftime('%H:%M:%SZ', time.gmtime(now + span))}"
    assert lease._handed_shown(text, now) == "agent-named"
    assert lease._handed_shown(text, now + span + 1) == ""


def test_a_hand_mark_counts_for_peers_only_in_its_first_crown_beat() -> None:
    """The crown's review of 8fef8d30, finding 5 (point 3, RT-6.6 step 4): a peer leaves a free
    crown to the agent a mark names only within the mark's first crown beat (from its start,
    until − _hand_mark_sec); the named agent's server, which ticks every crown beat while it waits
    for a hand-back, still takes it later in the mark's run."""
    crownmove.reset()
    crownmove.saw(crownmove.Agent("w" * 26, "agent-writer"))
    now = time.time()
    span = lease._hand_mark_sec()
    rows = _hand_rows("w" * 26, "agent-writer", "agent-named")
    old = time.strftime("%H:%M:%SZ", time.gmtime(now + span - lease.crown_beat_sec() - lease._TAKE_SKEW_SEC - 5))
    rows[0]["text"] = f"working · handed to agent-named until {old}"
    assert lease._handed_ids(rows, "u" * 26, "agents", now) == []
    assert lease._handed_shown(rows[0]["text"], now) == "agent-named"  # its own server still takes it


async def test_a_server_the_crown_moved_from_ticks_every_beat_for_a_while(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point 3 (RT-6.6 step 4): after the crown moved from this agent, its heartbeat ticks at each
    crown beat for HANDOVER_KEEP_SEC, so it takes a hand-back within the beat its peers wait."""
    assert not lease._hand_back_watch()
    crownmove.saw(crownmove.Agent(UID, "agent-me"))
    assert crownmove.lost(UID, crownmove.Agent(OLDER, "agent-old"))
    assert lease._hand_back_watch() and not lease._hand_back_watch()  # once per crown beat
    monkeypatch.setattr(lease, "_hand_watched", 0.0)
    monkeypatch.setattr(crownmove, "_went_at", time.monotonic() - lease.HANDOVER_KEEP_SEC - 1)
    assert not lease._hand_back_watch()


async def _claim_as(w: World, name: str, **kw: Any) -> None:
    """Another agent's claim on the fake bus, as its server publishes it (the bus records a
    handover when it was first)."""
    me_name, marks = w.fake.name, list(w.fake.claim_marks)
    w.fake.name = name
    await w.fake.claim(HOME, **kw)
    w.fake.name, w.fake.claim_marks = me_name, marks


async def test_a_handover_past_a_third_claim_tells_no_move(
        w: World, told: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    """The crown's review of 8fef8d30, finding 2 (RT-6.38 step 12, point 2): agent-a holds, this
    agent's claim is next, agent-b's take is pending behind it; agent-a's release names agent-b.
    This agent is first in the claim order, but agent-b holds the view from the release on (#588):
    no line and no event while the handover is pending; it steps aside, agent-b still holds, and
    that handover is never told as a move, also later."""
    posts = _posts(monkeypatch, w.port)
    await _three(w, {NAME_A: 5, NAME_ME: 6, NAME_B: 7})
    await w.tick()
    assert w.view().holder == NAME_A  # type: ignore[union-attr]
    _take(w, NAME_B, 20)
    await _claim_as(w, NAME_A, to=NAME_B)
    assert w.view().holder == NAME_B and w.view().handover is not None  # type: ignore[union-attr]
    assert w.view().candidates[0] == NAME_ME  # type: ignore[union-attr] — the claim order alone
    await lease.nats_beat(w.port)  # type: ignore[arg-type]
    await w.tick()  # it steps aside
    assert w.view().holder == NAME_B  # type: ignore[union-attr]
    await w.tick()
    w.fake.server_now += natsbus.HANDOVER_SEC + 1  # the handover no longer counts
    await w.tick()
    assert posts == [] and told == []


async def test_a_hand_back_is_no_move_and_does_not_bounce(
        w: World, told: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch) -> None:
    """The crown's review of 8fef8d30, finding 3 (point 3, RT-6.38 step 12): the crown moved from
    this agent to agent-a (its 23 h renewal); agent-a's release hands it back through the claims
    (a claim with `to`, recorded from the holder): this agent is first at once. No line, no event,
    and agent-a is no previous holder: this agent's later plain release does not hand it back."""
    posts = _posts(monkeypatch, w.port)
    await _two(w, me_first=True)
    await w.tick()
    w.fake.server_now += lease.CLAIM_RENEW_SEC + 1
    w.fake.presence[NAME_A] = "online"
    await w.tick()
    await w.tick()
    assert w.view().holder == NAME_A and len(told) == 1  # type: ignore[union-attr] — to_me false
    await _claim_as(w, NAME_A, to=NAME_ME)  # agent-a's release names this agent
    assert w.view().holder == NAME_ME and w.view().handed_by == NAME_A  # type: ignore[union-attr]
    await w.tick()
    await lease.nats_beat(w.port)  # type: ignore[arg-type]
    assert lease.crown_held(BOT)
    assert _moved(posts) == [] and len(told) == 1 and crownmove.came_from() is None
    out = await lease.command(w.port, "release")  # type: ignore[arg-type]
    assert out == "released" and w.fake.claim_marks[-1] == (False, "")


@pytest.mark.parametrize(("standing", "waits"), [
    (["n" * 26], False),            # the writer showed the crown emoji and was seen, but does not stand
    (["w" * 26, "n" * 26], True),   # a releasing holder that stands: its hand-back counts
])
async def test_a_hand_mark_counts_only_when_its_writer_stands(
        monkeypatch: pytest.MonkeyPatch, standing: list[str], waits: bool) -> None:
    """fcae45's read of 0d9aa031: in a Mattermost home any agent showing the crown emoji can be the
    holder seen last; its `handed to` mark keeps a free crown from the election only when the
    writer stands for the crown as well as the agent it names (RT-6.6 step 4)."""
    import types

    crownmove.reset()
    crownmove.saw(crownmove.Agent("w" * 26, "agent-writer"))

    async def election(client: Any, rows: list[dict[str, Any]]) -> Any:
        return types.SimpleNamespace(ids=standing)
    monkeypatch.setattr(lease, "_election", election)
    client = types.SimpleNamespace(work_channel_name="agents")
    rows = _hand_rows("w" * 26, "agent-writer", "agent-named")
    assert await lease._taker_waits(client, rows, "u" * 26) is waits  # type: ignore[arg-type]


async def test_a_handover_taker_that_holds_is_the_holder_seen_last(monkeypatch: pytest.MonkeyPatch) -> None:
    """The crown's read of 0d9aa031 (RT-6.38 step 12): agent-a released naming agent-b, whose take
    landed; while that handover counts, a third agent tells nothing but records agent-b as the holder
    it saw last. If the crown then comes to it, the move names agent-b, and a later release hands it
    back to agent-b, not to agent-a."""
    crownmove.reset()
    _to_tell: list[Any] = []
    monkeypatch.setattr(lease, "_to_tell", _to_tell)
    await lease._nats_moves(None, "u" * 26, lease.CrownView(me=NAME_ME, holder=NAME_A))  # type: ignore[arg-type]
    assert crownmove.seen().key == NAME_A  # type: ignore[union-attr]
    handover = (NAME_A, NAME_B, 0.0)
    await lease._nats_moves(None, "u" * 26,  # type: ignore[arg-type]
                            lease.CrownView(me=NAME_ME, holder=NAME_A, handover=handover))
    assert crownmove.seen().key == NAME_A  # type: ignore[union-attr]  # not taken yet
    await lease._nats_moves(None, "u" * 26,  # type: ignore[arg-type]
                            lease.CrownView(me=NAME_ME, holder=NAME_B, handover=handover))
    assert crownmove.seen().key == NAME_B and _to_tell == []  # type: ignore[union-attr]
    monkeypatch.setattr(lease, "_nats_source", None)
    await lease._nats_moves(None, "u" * 26, lease.CrownView(me=NAME_ME, holder=NAME_ME))  # type: ignore[arg-type]
    assert [old.key for _, _, old, _, _ in _to_tell] == [NAME_B]
    assert crownmove.came_from().key == NAME_B  # type: ignore[union-attr]
