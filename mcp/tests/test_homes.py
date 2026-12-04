"""A home per agent and a crown per home (ADR-002, WP1 of #63): the status
names the home (RT-6.6 step 1), the roster and the election count only the
home's agents (RT-6.6 steps 2-5, 7), the 👑 shows only in the home, and the
coordinator routes and is never gated only where it coordinates (RT-6.12
step 3, RT-6.16 step 2). Parity: one channel, and a status without a home,
behave as before."""

import time

import pytest
from fakes import BOT, WORK, FakeChat

from mattermost_ai_agent_bus import channel, gate, lease, owners, server, tasks
from mattermost_ai_agent_bus.model import ChannelUser, RosterEntry

OLDER = "o" * 26
YOUNGER = "y" * 26
OTHER = "x" * 26   # another team channel: someone else's home
DM = "d" * 26
LOBBY = "l" * 26


def _until(sec: int = 600) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + sec))


class Home(FakeChat):
    """FakeChat whose roster is its members' custom statuses."""

    def __init__(self, home: str = "agents", **kw):
        super().__init__(**kw)
        self.work_channel_name = home  # type: ignore[misc]

    def agent(self, uid: str, name: str, created: int, emoji: str = "hammer_and_wrench",
              text: str = "working · x") -> None:
        status = {"emoji": emoji, "text": text, "duration": "date_and_time",
                  "expires_at": _until()} if emoji else {}
        self.members = [m for m in self.members if m.id != uid] + [
            ChannelUser(uid, name, created, custom_status=status)]
        self.presence[uid] = "online"


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("CB_MM_BOT_USER_ID", BOT)
    monkeypatch.setenv("CORRAL_WORKDIR", "/work/proj")
    for var in ("MM_AGENT_PREFIX", "CB_MM_BOT_USERNAME", "MM_REG_BOT_NAME", "CB_LEASE_SEC"):
        monkeypatch.delenv(var, raising=False)
    lease._TYPES.clear()
    c = Home(username="agent-me")
    c.agent(BOT, "agent-me", 2000)
    return c


def _crown(home: Home) -> None:
    lease._save_coord(BOT, int(time.time()) + 600, 0, 0)


# --- the status names the home (RT-6.6 step 1) ----------------------------------------

async def test_the_status_names_the_home(home):
    await lease.set_status(home, "working")
    assert home.status and home.status["text"] == "working · proj · ~agents"
    _crown(home)
    await lease.set_status(home, "working")
    # RT-6.6 step 10: a holder's text carries the receipt marker after its state.
    assert home.status["text"] == f"coordinator · working · {lease.RECEIPT_MARK} · proj · ~agents"


async def test_a_long_label_is_cut_never_the_home(home):
    await lease.set_status(home, "working", "l" * 200)
    text = home.status["text"] if home.status else ""
    assert len(text) == lease.STATUS_MAX and text.endswith(" · ~agents")
    assert lease.home_of(text) == "agents"


def test_a_status_without_a_home_names_none():
    """An older plugin's status, or one set by hand: it counts everywhere."""
    assert lease.home_of("coordinator · working · proj · ~team-b") == "team-b"
    assert lease.home_of("coordinator · working · proj") is None
    assert lease.home_of("working · ~a · b") is None
    assert lease.home_of("") is None


# --- a crown per home (RT-6.6 steps 2-5) ---------------------------------------------------

async def test_one_channel_elects_as_before(home):
    """Parity: everyone's home is this channel; the older agent keeps the crown."""
    home.agent(OLDER, "agent-old", 1000, "crown", "coordinator · working · y · ~agents")
    assert await lease.command(home, "take") == (
        "pending: @agent-old still holds the crown; it passes to you once released or expired")
    await lease.command(home, "tick")
    assert not lease.crown_held(BOT)
    assert [r.username for r in await lease.roster(home)] == ["agent-old", "agent-me"]


async def test_an_old_format_status_counts_everywhere(home):
    """Parity (RISK-04): a status that names no home counts in this home's
    election: its crown blocks a claim, and two crowns still yield to the older."""
    home.agent(OLDER, "agent-old", 1000, "crown", "coordinator · working · y")
    await lease.command(home, "tick")
    assert not lease.crown_held(BOT)
    _crown(home)
    await lease.command(home, "tick")
    assert not lease.crown_held(BOT)
    assert (await lease.roster(home))[0] == RosterEntry("agent-old", "working",
                                                        coordinator=True, crown=True)


async def test_two_homes_keep_two_crowns(home):
    """The older agent here holds the crown of its own home: no conflict, the
    younger takes this home's crown and puts the bus part into its header
    (RT-6.6 step 7)."""
    home.agent(OLDER, "agent-b", 1000, "crown", "coordinator · working · y · ~team-b")
    await lease.command(home, "tick")
    assert lease.crown_held(BOT)
    assert await lease.command(home, "who") == "agent-me"
    assert home.header == lease.bus_line(custom=False)


async def test_a_member_whose_home_is_elsewhere_never_claims_the_crown(home):
    """The oldest reachable member lives in another home: it counts neither
    for this home's election nor as its coordinator; the oldest of this home
    takes the free crown."""
    home.agent(OLDER, "agent-b", 1000, "hammer_and_wrench", "working · y · ~team-b")
    await lease.set_status(home, "working")
    await lease.command(home, "tick")
    assert lease.crown_held(BOT)
    rows = await lease.roster(home)
    assert [(r.username, r.coordinator) for r in rows] == [("agent-me", True)]


async def test_an_ambassador_is_listed_with_its_homes_crown(home):
    """ADR-002: a guest holding its own home's crown is listed as "👑 of ~B",
    never as this home's crown."""
    home.agent(OLDER, "agent-b", 1000, "crown", "coordinator · working · y · ~team-b")
    home.agent(YOUNGER, "agent-c", 3000, "hammer_and_wrench", "working · z · ~team-b")
    rows = await lease.roster(home)
    assert rows == [RosterEntry("agent-me", "working", coordinator=True),
                    RosterEntry("agent-b", "working", crown_of="team-b")]
    assert [r for r in tasks.roster(rows, [], {}) if r.get("crown")] == [
        {"agent": "agent-b", "status": "working", "crown": "\U0001F451 of ~team-b"}]
    gate._coord = None
    assert await gate.coordinator_name(home) == ""


# --- the 👑 shows only in the home (RT-6.6 step 5) ----------------------------------------

async def test_the_crown_shows_only_in_the_home(home):
    _crown(home)
    home.dms = {DM}
    assert await lease.crown_here(home, BOT)                      # the home, by default
    assert await lease.crown_here(home, BOT, WORK)
    assert await lease.crown_here(home, BOT, DM)                  # a DM: no channel's crown
    assert not await lease.crown_here(home, BOT, OTHER)           # a guest there
    home.posts = [{"id": "r" * 26, "channel_id": OTHER}]
    assert not await lease.crown_here(home, BOT, root_id="r" * 26)


async def test_a_post_outside_the_home_carries_no_crown(home):
    _crown(home)
    await server.post_as_bot(home, "STATUS · building", channel_id=OTHER)
    await server.post_as_bot(home, "STATUS · building")
    out, here = home.posted
    assert not out["message"].startswith("\U0001F451") and not (out["props"] or {}).get("a2a", {}).get("crown")
    assert here["message"].startswith("\U0001F451 ") and here["props"]["a2a"]["crown"]


# --- the coordinator coordinates only where it routes (RT-6.12 step 3, RT-6.16 step 2) ------

async def test_the_coordinator_routes_in_its_home_only(home):
    """ADR-002: in its home, a DM or a group message a plain post wakes the
    crown holder and the gate passes it; in another team channel it is a guest."""
    _crown(home)
    home.dms = {DM}
    assert await lease.routes(home) == {WORK}
    for cid, expected in ((WORK, True), (DM, True), ("", True), (OTHER, False)):
        assert await lease.coordinates_in(home, BOT, cid) is expected, cid
    plain = {"kind": "watched_channel", "post": {"message": "deploy?"}}
    for cid, expected in ((WORK, True), (OTHER, False)):
        item = plain | {channel.CHANNEL_ID: cid}
        assert channel.wakes(item, coordinator=True, in_my_thread=False,
                             routes={WORK}) is expected, cid
    # A mention wakes it anywhere; without routes, as before.
    assert channel.wakes({"kind": "mention", channel.CHANNEL_ID: OTHER}, coordinator=False,
                         in_my_thread=False, routes={WORK})
    assert channel.wakes(plain | {channel.CHANNEL_ID: OTHER}, coordinator=True, in_my_thread=False)


class Lobby(Home):
    """An agent whose home is the lobby: its home's id is LOBBY."""

    async def work_channel_id(self) -> str:
        return LOBBY


async def test_a_plain_lobby_post_wakes_the_lobbys_crown_not_a_project_coordinator(home):
    """RT-6.6 step 5, ADR-002 (owner, strategy Q8): a project channel's
    coordinator is a guest in the lobby: a plain post there neither wakes it
    nor passes its gate. The lobby's own crown holder, whose home it is,
    routes it."""
    _crown(home)
    post = {"kind": "watched_channel", "post": {"message": "who can help?"},
            channel.CHANNEL_ID: LOBBY}
    project = await lease.routes(home)
    assert not channel.wakes(post, coordinator=True, in_my_thread=False, routes=project)
    assert not await lease.coordinates_in(home, BOT, LOBBY)
    lobby = Lobby(username="agent-me")
    lobby_routes = await lease.routes(lobby)
    assert lobby_routes == {LOBBY}
    assert channel.wakes(post, coordinator=True, in_my_thread=False, routes=lobby_routes)
    assert await lease.coordinates_in(lobby, BOT, LOBBY)


async def test_one_channel_routes_as_before(home):
    """Parity: no project channel, the home is the lobby; the crown routes there."""
    _crown(home)
    assert await lease.routes(home) == {WORK}
    assert await lease.coordinates_in(home, BOT, WORK)


# --- the crown only for peers (RT-6.6 step 2, ADR-007 amendment step 4) -----------------

MINE = "for @dembaca · trusts @dembaca · via agent-registrar"
CAROL = "for @carol · trusts @carol · via agent-registrar"
UNBOUND = "Registered via agent-registrar"
FAR = "f" * 26


@pytest.fixture
def owned(home):
    """The session trusts dembaca and its own bot is bound to dembaca."""
    home.trusted = {"h" * 26: "dembaca"}
    home.descriptions = {BOT: MINE}
    return home


async def _ticks(home) -> bool:
    await lease.command(home, "tick")
    return lease.crown_held(BOT)


async def test_a_foreign_circle_in_the_home_blocks_every_automatic_claim(owned):
    """RT-6.6 step 2: a reachable agent of another owner's circle: nobody is
    crowned on its own, until it is gone."""
    owned.agent(FAR, "agent-far", 500)
    owned.descriptions[FAR] = CAROL
    assert not await _ticks(owned)
    owned.agent(FAR, "agent-far", 500, "zzz")  # idle: not reachable
    assert await _ticks(owned)


@pytest.mark.parametrize("why", ["unreadable", "no-account"])
async def test_trusted_humans_not_resolved_keep_a_foreign_older_agent_from_standing(
        owned, monkeypatch, why):
    """RT-6.6 step 2, ADR-016: MM_TRUSTED_HUMANS names dembaca, but the lookup
    resolves nobody (a 503, or a typo's 404): the split stays on with the
    configured names, so an older reachable agent of another owner does not
    stand, and neither does anyone beside it."""
    monkeypatch.setenv("CB_TRUSTED_HUMANS", "dembaca")
    owned.trusted = {}
    if why == "unreadable":
        async def down():
            raise RuntimeError("503")
        monkeypatch.setattr(owned, "trusted_humans", down)
    owned.descriptions[FAR] = CAROL
    rows = [{"id": FAR, "reachable": True}, {"id": BOT, "reachable": True}]
    assert (await lease._election(owned, rows)).ids == []


@pytest.mark.parametrize("far", [CAROL, "for @\x00unresolved · trusts @\x00unresolved · via agent-registrar"],
                         ids=["another-owner", "a-name-no-username-has"])
async def test_trusted_humans_configured_by_id_alone_keep_a_foreign_agent_from_standing(
        owned, monkeypatch, far):
    """RT-6.6 step 2, ADR-016: only MM_TRUSTED_HUMAN_USER_IDS is set and the
    names behind the ids cannot be read: still in doubt, never "none
    configured", so an older agent of another owner does not stand. Nor does
    one whose description names an owner no username can be (a NUL): "nobody
    is a peer" is a value, not a name a description could match."""
    monkeypatch.delenv("CB_TRUSTED_HUMANS", raising=False)
    monkeypatch.setenv("CB_MM_TRUSTED_HUMAN_USER_IDS", "h" * 26)
    owned.trusted = {}
    owned.descriptions[FAR] = far
    rows = [{"id": FAR, "reachable": True}, {"id": BOT, "reachable": True}]
    ids = (await lease._election(owned, rows)).ids
    assert FAR not in ids
    if far == CAROL:
        assert ids == []  # a foreign owner circle: nobody stands
    names, _ = await owners.mine(owned)
    assert names, "the owner split turned off"
    assert FAR in await owners.foreign(owned, {FAR})
    assert not await owners.peer(owned, FAR)


async def test_a_short_outage_keeps_a_peer_standing(owned, monkeypatch):
    """RT-6.6 step 2, ADR-016: an owner read a moment ago stands while its
    description cannot be read, for OWNER_GRACE_SEC; then nobody stands."""
    clock = [1000.0]
    monkeypatch.setattr(owners, "monotonic", lambda: clock[0])
    owned.descriptions[YOUNGER] = MINE
    rows = [{"id": BOT, "reachable": True}, {"id": YOUNGER, "reachable": True}]
    assert (await lease._election(owned, rows)).ids == [BOT, YOUNGER]
    del owned.descriptions[YOUNGER]  # Mattermost fails for it
    clock[0] += owners.OWNER_GRACE_SEC - 1
    assert (await lease._election(owned, rows)).ids == [BOT, YOUNGER]
    clock[0] += 1
    assert (await lease._election(owned, rows)).ids == []


async def test_an_unbound_agent_is_skipped_for_a_bound_server(owned):
    """RT-6.6 step 2: the unbound oldest agent (case 3 of ADR-007) is foreign;
    the bound younger one claims."""
    owned.agent(OLDER, "agent-unbound", 1000)
    owned.descriptions[OLDER] = UNBOUND
    assert await _ticks(owned)


async def test_an_unbound_server_does_not_claim_beside_a_bound_agent(home):
    """RT-6.6 step 2: an unbound bot never claims while an agent with an owner is reachable."""
    home.trusted = {"h" * 26: "dembaca"}
    home.descriptions = {BOT: UNBOUND, YOUNGER: MINE}
    home.agent(YOUNGER, "agent-young", 3000)
    assert not await _ticks(home)


async def test_an_unbound_server_claims_where_no_agent_has_an_owner(home):
    """RT-6.6 step 2, parity: no reachable agent has an owner: everyone is a
    peer, the oldest reachable claims as before, a younger one does not."""
    home.trusted = {"h" * 26: "dembaca"}
    home.descriptions = {BOT: UNBOUND, YOUNGER: UNBOUND}
    home.agent(YOUNGER, "agent-young", 3000)
    assert await _ticks(home)
    lease._save_coord(BOT, 0, 0, 0)
    home.agent(FAR, "agent-first", 100)
    home.descriptions[FAR] = UNBOUND
    assert not await _ticks(home)


async def test_without_trusted_humans_the_oldest_claims_as_before(home):
    """RT-6.6 step 2, parity (non-corral): no trusted humans, no owner split:
    no peer can be told, so the election is unchanged, bound agents or not."""
    home.descriptions = {BOT: MINE, OLDER: CAROL}
    home.agent(YOUNGER, "agent-young", 3000)
    assert await _ticks(home)
    lease._save_coord(BOT, 0, 0, 0)
    home.agent(OLDER, "agent-old", 1000)
    assert not await _ticks(home)  # the oldest reachable claims, not this one


async def test_a_bound_agent_alone_in_its_home_claims(owned):
    assert await _ticks(owned)


async def test_a_description_that_cannot_be_read_blocks_the_election(home):
    """RT-6.6 step 2: an unreadable description is not "no owner": an unbound
    oldest server does not slip into the parity branch beside a bound agent
    it cannot read (case 3 again)."""
    home.trusted = {"h" * 26: "dembaca"}
    home.descriptions = {BOT: UNBOUND}  # YOUNGER's description is missing: not readable
    home.agent(YOUNGER, "agent-young", 3000)
    assert not await _ticks(home)


async def test_an_own_description_that_cannot_be_read_blocks_like_any_other(home):
    """RT-6.6 step 2: with trusted humans the server's own description
    unreadable (a rate limit for one tick) is no "unbound": an unbound oldest
    bot must not claim beside a bound agent then (case 3); one tick missed is
    all it costs. Without trusted humans: as before."""
    home.trusted = {"h" * 26: "dembaca"}
    home.descriptions = {YOUNGER: MINE}  # my own is missing: not readable
    home.agent(YOUNGER, "agent-young", 3000)
    assert not await _ticks(home)
    home.descriptions[BOT] = UNBOUND  # readable again, and unbound: still no claim
    assert not await _ticks(home)
    home.trusted = {}  # none resolved now: in doubt the names last read hold (ADR-016)
    assert not await _ticks(home)
    owners.reset()  # none configured from the start (a session's list does not vanish)
    assert await _ticks(home)


async def test_a_bound_server_that_is_no_peer_of_a_reachable_bound_agent_does_not_claim(owned):
    """RT-6.6 step 2: circles foreign to each other: nobody is crowned on its own."""
    owned.agent(YOUNGER, "agent-young", 3000)
    owned.descriptions[YOUNGER] = CAROL
    assert not await _ticks(owned)


async def test_a_live_foreign_crown_alone_keeps_anyone_from_claiming_a_second(home):
    """RT-6.6 step 2: one crown per home, whoever wears it; here the foreign
    agent is the only other one, wearing the crown, and nothing else blocks."""
    home.trusted = {"h" * 26: "dembaca"}
    home.descriptions = {BOT: UNBOUND, FAR: UNBOUND}
    home.agent(FAR, "agent-far", 3000, "crown", "coordinator · working · x · ~agents")
    assert not await _ticks(home)


async def test_an_explicit_take_is_allowed_beside_a_foreign_agent(owned):
    """RT-6.6 step 4: `take` stays."""
    owned.agent(FAR, "agent-far", 500)
    owned.descriptions[FAR] = CAROL
    assert await lease.command(owned, "take") == "taken"
    assert lease.crown_held(BOT)


async def test_two_crowns_an_unbound_holder_yields_to_a_bound_one(home):
    """RT-6.6 step 2: the older keeps it only among peers; an unbound holder,
    older or not, gives way to a bound holder."""
    home.trusted = {"h" * 26: "dembaca"}
    home.descriptions = {BOT: UNBOUND, OLDER: MINE}
    home.agent(BOT, "agent-me", 500)  # older than the bound holder
    home.agent(OLDER, "agent-bound", 1000, "crown", "coordinator · working · x · ~agents")
    _crown(home)
    await lease.command(home, "tick")
    assert not lease.crown_held(BOT)


async def test_two_crowns_a_bound_holder_keeps_it_against_an_unbound_one(home):
    home.trusted = {"h" * 26: "dembaca"}
    home.descriptions = {BOT: MINE, OLDER: UNBOUND}
    home.agent(OLDER, "agent-unbound", 1000, "crown", "coordinator · working · x · ~agents")
    _crown(home)
    await lease.command(home, "tick")
    assert lease.crown_held(BOT)  # younger, but the other does not stand


async def test_the_roster_names_no_unbound_or_foreign_coordinator(owned):
    """RT-6.6 steps 2-3: without a live crown the roster marks the oldest agent
    that stands, never an unbound or foreign one."""
    owned.agent(OLDER, "agent-unbound", 1000)
    owned.descriptions[OLDER] = UNBOUND
    assert [(r.username, r.coordinator) for r in await lease.roster(owned)] == [
        ("agent-me", True), ("agent-unbound", False)]
    owned.descriptions[OLDER] = CAROL
    assert [(r.username, r.coordinator) for r in await lease.roster(owned)] == [
        ("agent-unbound", False), ("agent-me", False)]
