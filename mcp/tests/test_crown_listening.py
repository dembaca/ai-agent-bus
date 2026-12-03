"""A listening holder keeps the crown over NATS (ADR-007 amendment 2, #539; RT-6.6 step 6, RT-6.38).

A coordinator started as a channel whose confirmation stands (channel-<key>.env) is idle
between its turns and shows 👂: it stays reachable and keeps the crown while its server runs
and reaches the bus. These tests run the real heartbeat (lease.heartbeat) on the fake NATS
side of test_crown_nats.py with a fake clock: ticks every CB_HEARTBEAT_SEC (300 s), crown
beats every CB_CROWN_BEAT_SEC (60 s), the crown lease 150 s, and read the crown log
(RT-6.6 step 11).

Amendment 2 point 1, its Tests, and the reads of the build (n1:ai-agent-bus-dev:7622, 7623): an
unknown NATS view (a reconnect, an old own echo, a claimant without its login record) keeps a
listening holder's crown for at most one crown lease after the last known view that said mine,
and only while its channel is confirmed; past that the mirror lapses as before, so a holder cut
off from NATS never keeps a crown another agent took meanwhile. A late wake whose view is known
re-arms silently (no repeated `gained`). Kept: the loss by `silent`, by the missing receipt, by a
failed push (the confirmation ends), for a holder without a channel (💤 after one crown lease),
and the claim renewal after 23 h, which still rotates the crown (RT-6.38 step 1).
"""

import asyncio
import time
from collections.abc import Callable
from typing import Any

import pytest
from fakes import BOT, WORK
from test_crown_nats import BOT_A, HOME, HUMAN, NAME_A, NAME_ME, TAG, World, _two, bot, claimant

from mattermost_ai_agent_bus import a2a, channel, crownlog, lease, life, natsbus, receipt
from mattermost_ai_agent_bus.model import StatusMark

LEASE = 150  # lease.crown_lease_sec() by default
BEAT = 60  # lease.crown_beat_sec() by default
IDLE = a2a.status_emoji(StatusMark.IDLE)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """One clock for lease, life, receipt and the crown log (they all read time.time())."""
    now = [time.time()]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.delenv("CB_ACK_WAIT_SEC", raising=False)
    life.reset()
    crownlog.reset()
    receipt.reset()
    return now


def _log() -> list[tuple[str, str]]:
    import json
    f = crownlog.log_path()
    return [(e["event"], e["way"]) for e in map(json.loads, f.read_text().splitlines())] if f and f.exists() else []


async def _holder(monkeypatch: pytest.MonkeyPatch, *, confirmed: bool = True, peer: bool = True,
                  nats_roster: bool = False) -> World:
    """This agent holds the crown of a NATS home (claim 5), agent-a (claim 9) stands behind it
    (peer); the turn ended, so the state is idle, with (confirmed) or without a channel."""
    if nats_roster:  # plan B piece 2: the roster from NATS, the own row by the NATS name
        monkeypatch.setenv("CB_PLANB_TEST", "2")
    w = World()
    await w.prime()
    if nats_roster:
        f = w.fake
        monkeypatch.setattr(f, "member_names", lambda ch: sorted(n for c, n in f.members if c == ch), raising=False)
        monkeypatch.setattr(f, "card_of", lambda n: natsbus.PresenceCard(), raising=False)
        monkeypatch.setattr(f, "bot_record", lambda n: None, raising=False)
    if peer:
        await _two(w, me_first=True)
        bot(w.inner, BOT_A, "agent-a", 2000, tag=TAG[NAME_A], expires=48 * 3600)  # stays live
    else:
        w.fake.members.add((HOME, NAME_ME))
        claimant(w.fake, NAME_ME, 5, bot_id=BOT)
    monkeypatch.setenv("CB_MM_BOT_USER_ID", BOT)  # the crown log is crown-<key>.log
    await w.port.get_me()
    if confirmed:
        ok = channel.confirmed_file(BOT)
        ok.parent.mkdir(parents=True, exist_ok=True)
        ok.write_text("CODE=x\n")
    await lease.set_status(w.port, "working")  # type: ignore[arg-type]
    await w.tick()
    assert lease.crown_held(BOT) and crownlog.log_path() is not None
    life.turn(False)
    await lease.set_status(w.port, "idle")  # type: ignore[arg-type] — the Stop hook's idle
    assert lease._judged(BOT)[0] is confirmed  # 👂 with the channel, 💤 without
    return w


async def _run(w: World, clock: list[float], monkeypatch: pytest.MonkeyPatch, seconds: float,
               at: Callable[[float], None] | None = None,
               late: Callable[[float], float] | None = None) -> list[tuple[float, bool]]:
    """The real heartbeat for `seconds` of the fake clock; `at(t)` runs before each wake at
    t seconds from the start; `late(sec)` is how long a pause of `sec` really takes (a timer
    that fires late). Returns (t, crown_held) after each wake."""
    start = clock[0]
    seen: list[tuple[float, bool]] = []

    async def pause(sec: float) -> None:
        seen.append((clock[0] - start, lease.crown_held(BOT)))
        if clock[0] - start >= seconds:
            raise asyncio.CancelledError
        clock[0] += late(max(sec, 1.0)) if late is not None else max(sec, 1.0)
        if at is not None:
            at(clock[0] - start)
        await asyncio.sleep(0)

    async def get_client() -> Any:
        return w.port

    monkeypatch.setattr(lease, "_pause", pause)
    with pytest.raises(asyncio.CancelledError):
        await lease.heartbeat(get_client)
    return seen


def _unknown_at_claim(monkeypatch: pytest.MonkeyPatch, switch: Callable[[bool], None]) -> None:
    """The view turns unknown the moment this agent claims again (the claim's own reconnect), so
    no known view clears the last \"mine\" before the next read (fcae45's read of 6bf1cb90)."""
    source = lease._nats_source
    assert source is not None
    claim = source.claim

    async def claim_then_unknown(name: str, **kw: Any) -> Any:
        out = await claim(name, **kw)
        switch(True)
        return out
    monkeypatch.setattr(source, "claim", claim_then_unknown)


def _unknown(w: World, monkeypatch: pytest.MonkeyPatch, how: str) -> Callable[[bool], None]:
    """A switch that makes the NATS view unknown (None) the way `how` names (nats_port.crown_view)."""
    records = [False]
    monkeypatch.setattr(w.port, "_records_on", lambda: records[0])

    def switch(on: bool) -> None:
        if how == "disconnected":  # a reconnect, also the planned one at each credential (14 min)
            w.fake.connected = not on
        elif how == "unsynced":  # the replay after a reconnect, a consumer made anew
            w.fake.synced = not on
        elif how == "echo":  # the own presence has not come back for more than 75 s
            w.fake.echo_age = natsbus.OWN_ECHO_SEC + 5 if on else 1.0
        else:  # "record": records on, a claimant's login record missing or expired (#397)
            records[0] = on
    return switch


# --- point 1: the listening holder keeps it -------------------------------------------------------------

@pytest.mark.parametrize("nats_roster", [False, True], ids=["mattermost_roster", "nats_roster"])
async def test_a_listening_holder_keeps_the_crown_for_30_minutes_while_the_view_stays_known(
        clock: list[float], monkeypatch: pytest.MonkeyPatch, nats_roster: bool) -> None:
    """The plain case: idle, channel confirmed, the view known throughout; the own roster row
    (Mattermost status, or the NATS presence `online` the bus publishes in every state) stays
    reachable, so no lapse, no re-arm, no self-yield."""
    w = await _holder(monkeypatch, nats_roster=nats_roster)
    claims = len(w.fake.claimed_homes)
    seen = await _run(w, clock, monkeypatch, 30 * 60)
    assert all(held for _, held in seen)
    assert _log() == [("gained", "nats")]
    assert len(w.fake.claimed_homes) == claims and w.view().holder == NAME_ME  # type: ignore[union-attr]


@pytest.mark.parametrize("how", ["disconnected", "unsynced", "echo", "record"])
async def test_a_listening_holder_keeps_the_crown_while_the_view_is_unknown_for_less_than_a_crown_lease(
        clock: list[float], monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    """A view unknown for 100 s (less than the crown lease of 150 s) neither lapses nor re-arms a
    listening holder's crown, and the holder does not yield (before #539: `lapsed`, then
    `gained nats` once the view was back)."""
    w = await _holder(monkeypatch)
    switch = _unknown(w, monkeypatch, how)
    claims = len(w.fake.claimed_homes)
    seen = await _run(w, clock, monkeypatch, 20 * 60, at=lambda t: switch(600 <= t < 700))
    assert _log() == [("gained", "nats")]  # no ("lost", "lapsed"), no second ("gained", "nats")
    assert all(held for _, held in seen) and lease.crown_held(BOT)
    assert len(w.fake.claimed_homes) == claims  # no self-yield


@pytest.mark.parametrize("how", ["disconnected", "unsynced", "echo", "record"])
async def test_an_unknown_view_longer_than_a_crown_lease_ends_with_one_holder_when_another_agent_took_it(
        clock: list[float], monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    """The bound (n1:ai-agent-bus-dev:7622): a view unknown for 300 s lets the mirror lapse after
    one crown lease, as before; meanwhile agent-a claims ahead (the claims gave it the crown), and
    once the view is back this agent does not hold it: one holder."""
    w = await _holder(monkeypatch)
    switch = _unknown(w, monkeypatch, how)

    def at(t: float) -> None:
        switch(600 <= t < 900)
        if t >= 650:
            claimant(w.fake, NAME_A, 1, bot_id=BOT_A, owner="alice")  # ahead of this agent's 5
    seen = await _run(w, clock, monkeypatch, 20 * 60, at=at)
    unknown_held = [held for t, held in seen if 600 + LEASE + BEAT < t < 900]
    assert unknown_held and not any(unknown_held)  # lapsed within one lease and a beat
    assert ("lost", "lapsed") in _log()
    assert w.view().holder == NAME_A and not lease.crown_held(BOT)  # type: ignore[union-attr]


async def test_a_listening_holder_logs_no_lapse_when_each_credential_renewal_hides_the_view_for_one_beat(
        clock: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """natsbus.RENEW_SEC (14 min): the planned reconnect before the credential expires closes the
    connection and replays the presence stream (not connected, then not synced) for a moment.
    A beat that falls into it must not log `lapsed`. Today it does: crown_held is false for that
    beat, the mirror still runs, so the next beat renews it without a `gained`; the crown log
    then shows one `lapsed` and stays quiet on the later ones (crownlog.lapsed writes only after
    a `gained`), so the flaps hide behind a single line."""
    w = await _holder(monkeypatch)
    switch = _unknown(w, monkeypatch, "unsynced")
    renew = natsbus.RENEW_SEC
    await _run(w, clock, monkeypatch, 30 * 60,
               at=lambda t: switch(any(k * renew <= t < k * renew + BEAT - 1 for k in (1, 2))))
    assert ("lost", "lapsed") not in _log()
    assert _log() == [("gained", "nats")]
    assert lease.crown_held(BOT)


async def test_a_listening_holder_whose_heartbeat_wakes_late_does_not_rearm_its_crown_at_each_wake(
        clock: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """The heartbeat's 60 s pause fires 6 min late (a throttled or coalesced timer on an idle
    host; the server runs and reaches the bus). Today the mirror (150 s) runs out between two
    wakes; the wake ticks (_nats_arm_due) and arm() logs `gained nats` in the same pass that
    finds the crown gone, so no `lapsed` comes between: `gained nats` every 6 min and no loss,
    the 2026-12-02 rhythm. Desired: the crown is kept, one `gained` only."""
    w = await _holder(monkeypatch)
    claims = len(w.fake.claimed_homes)
    await _run(w, clock, monkeypatch, 30 * 60, late=lambda sec: 360.0)
    assert _log() == [("gained", "nats")]
    assert ("lost", "lapsed") not in _log()
    assert len(w.fake.claimed_homes) == claims


async def test_a_late_wake_whose_own_echo_is_old_is_an_unknown_view_and_lapses_after_a_crown_lease(
        clock: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """Every half hour a 6-min late wake finds the bus's own presence late too (the own echo older
    than 75 s, the view unknown) more than one crown lease after the last known view: the bound
    applies, the crown lapses as before and comes back with the view (`gained nats` a beat
    later), the other 2026-12-02 pattern, kept on purpose (n1:ai-agent-bus-dev:7623). No yield."""
    w = await _holder(monkeypatch)
    switch = _unknown(w, monkeypatch, "echo")
    claims = len(w.fake.claimed_homes)
    gaps = [0]

    def late(sec: float) -> float:
        gaps[0] += 1
        return 360.0 if gaps[0] % 30 == 0 else sec  # one late timer per ~30 wakes

    def echo(t: float) -> None:
        switch(gaps[0] % 30 == 0)  # the wake right after the late timer
    seen = await _run(w, clock, monkeypatch, 65 * 60, at=echo, late=late)
    log = _log()
    assert log[0] == ("gained", "nats") and ("lost", "lapsed") in log
    assert all(a != b for a, b in zip(log, log[1:], strict=False))  # gains and losses alternate: no gain re-logged
    first_loss = next(i for i, (_, held) in enumerate(seen) if not held)
    assert any(held for _, held in seen[first_loss:])  # back with the view, a beat later
    assert len(w.fake.claimed_homes) == claims


# --- kept: the 23-h rotation, the missing receipt, silent, no channel ------------------------------------

async def test_a_listening_holders_claim_renewal_after_23_hours_still_rotates_the_crown(
        clock: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.38 step 1, kept by amendment 2: at the first tick after its claim is older than
    CLAIM_RENEW_SEC (server time) the holder claims again and moves behind agent-a: a real move,
    logged `lost nats` with no turn running (one candidate for the line of 2026-12-03)."""
    w = await _holder(monkeypatch)
    claims = len(w.fake.claimed_homes)

    def age(t: float) -> None:
        if t >= 600:
            w.fake.server_now = 1_000_000.0 + lease.CLAIM_RENEW_SEC + 1
    await _run(w, clock, monkeypatch, 15 * 60, at=age)
    assert len(w.fake.claimed_homes) == claims + 1
    assert w.view().holder == NAME_A and not lease.crown_held(BOT)  # type: ignore[union-attr]
    assert _log() == [("gained", "nats"), ("lost", "nats")]


async def test_a_listening_holder_that_takes_up_no_post_still_yields_by_the_missing_receipt(
        clock: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.38 step 5, RT-6.6 step 10, kept by amendment 2: a post that needs the holder gets
    no 👀/⏳ for CB_ACK_WAIT_SEC (45 s): the holder's own server claims again, once."""
    from mattermost_ai_agent_bus.client import post_of
    w = await _holder(monkeypatch)
    await receipt.arrived(w.port, post_of({"id": "p" * 26, "message": "please look", "user_id": HUMAN,  # type: ignore[arg-type]
                                           "channel_id": WORK, "create_at": 1}), BOT, False)
    claims = len(w.fake.claimed_homes)
    seen = await _run(w, clock, monkeypatch, 5 * 60)
    lost = next(t for t, held in seen if not held)
    assert life.ack_wait_sec() <= lost <= life.ack_wait_sec() + BEAT + 1
    assert len(w.fake.claimed_homes) == claims + 1 and w.view().holder == NAME_A  # type: ignore[union-attr]


async def test_a_yield_by_the_missing_receipt_followed_by_an_unknown_view_keeps_nothing(
        clock: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """fcae45's read of 6bf1cb90: after this holder's own yield (it claimed again and moved
    behind), an unknown view that comes before the next known one keeps no crown for it."""
    from mattermost_ai_agent_bus.client import post_of
    w = await _holder(monkeypatch)
    switch = _unknown(w, monkeypatch, "unsynced")
    await receipt.arrived(w.port, post_of({"id": "p" * 26, "message": "please look", "user_id": HUMAN,  # type: ignore[arg-type]
                                           "channel_id": WORK, "create_at": 1}), BOT, False)
    _unknown_at_claim(monkeypatch, switch)
    seen = await _run(w, clock, monkeypatch, 3 * 60)
    lost = next(t for t, held in seen if not held)
    assert lost <= life.ack_wait_sec() + BEAT + 1  # within the lease the stamp would still cover
    assert not any(held for t, held in seen if t >= lost) and not lease.crown_held(BOT)


async def test_a_release_followed_by_an_unknown_view_keeps_nothing(
        clock: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """fcae45's read of 6bf1cb90: `release` claims again; an unknown view right after keeps no
    crown for the releasing agent (no 👑, no for_crown taken up)."""
    w = await _holder(monkeypatch)
    switch = _unknown(w, monkeypatch, "unsynced")
    _unknown_at_claim(monkeypatch, switch)
    await lease.command(w.port, "release")  # type: ignore[arg-type]
    assert lease.nats_state().view is None  # unknown from the claim on
    assert not lease.crown_held(BOT)
    await lease.set_status(w.port, "renew")  # type: ignore[arg-type]
    assert not lease.crown_held(BOT)


async def test_a_holder_in_a_turn_keeps_the_rule_of_rt_6_38_through_an_unknown_view(
        clock: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """fcae45's read of 6bf1cb90, answered: the exception is the decided one, for a holder idle as a
    confirmed channel only. A holder in a turn behaves as before (RT-6.38 step 2: unknown is
    neither free nor mine): its crown is not held while the view is unknown."""
    w = await _holder(monkeypatch)
    life.turn(True)
    await lease.set_status(w.port, "working")  # type: ignore[arg-type]
    assert lease.crown_held(BOT)
    _unknown(w, monkeypatch, "unsynced")(True)
    assert not lease.crown_held(BOT)


async def test_a_clock_set_back_during_an_unknown_view_keeps_nothing(
        clock: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """The crown's read of 6bf1cb90: the bound runs on the wall clock (it must count a sleep); a
    clock set back makes the age negative, which counts as expired, not as young."""
    w = await _holder(monkeypatch)
    assert lease.crown_held(BOT)
    _unknown(w, monkeypatch, "unsynced")(True)
    assert lease.crown_held(BOT)  # within the lease, kept
    clock[0] -= 3600
    assert not lease.crown_held(BOT)


async def test_a_half_open_connection_believes_at_most_one_lease_after_its_own_last_echo(
        clock: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """The crown's read of 6bf1cb90 (two believers): on a half-open connection the view still says
    mine until the own echo is OWN_ECHO_SEC old; the bound counts from that echo, the last proof
    the connection carried, so the holder believes at most one crown lease after it, as the
    others drop it after PRESENCE_FRESH_SEC."""
    w = await _holder(monkeypatch)
    w.fake.echo_age = 70.0  # the view still known and mine, the echo 70 s old
    assert lease.crown_held(BOT)
    w.fake.echo_age = natsbus.OWN_ECHO_SEC + 5  # now unknown
    clock[0] += 70  # 140 s after the last echo
    assert lease.crown_held(BOT)
    clock[0] += 20  # 160 s after it: past one lease
    assert not lease.crown_held(BOT)


async def test_the_mirror_kept_through_an_unknown_view_never_runs_past_the_bound(
        clock: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """The crown's read of d7343f03: while an unknown view keeps the crown, the beat's renewal is
    capped at the bound, so the status and the hooks' coordinator flag (crown_until) end with it."""
    w = await _holder(monkeypatch)
    w.fake.echo_age = 70.0  # half-open: the view still known and mine, the echo 70 s old
    assert lease.crown_held(BOT)
    bound = clock[0] - 70 + LEASE
    w.fake.echo_age = natsbus.OWN_ECHO_SEC + 5  # unknown from here
    for _ in range(4):
        clock[0] += 20
        await lease.set_status(w.port, "renew")  # type: ignore[arg-type]
        assert lease.crown_until(BOT) <= bound + 1
    clock[0] = bound + 2
    await lease.set_status(w.port, "renew")  # type: ignore[arg-type]
    assert not lease.crown_held(BOT) and lease.crown_until(BOT) <= bound + 1


async def test_a_wall_clock_set_back_less_than_the_age_does_not_stretch_the_bound(
        clock: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """The crown's low note on d7343f03: the bound's age is the larger of the wall and the monotonic
    age, so a wall clock set back by less than the current age does not lengthen the keep."""
    mono = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: mono[0])
    w = await _holder(monkeypatch)
    assert lease.crown_held(BOT)  # stamped now (echo age 0)
    _unknown(w, monkeypatch, "unsynced")(True)
    clock[0] += 140
    mono[0] += 140
    clock[0] -= 60  # set back 60 s: the wall age reads 80, the monotonic one 140
    assert lease.crown_held(BOT)
    clock[0] += 20
    mono[0] += 20  # monotonic 160 s: past the lease, whatever the wall clock says
    assert not lease.crown_held(BOT)


async def test_an_echo_age_that_cannot_be_read_keeps_nothing(
        clock: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """fcae45's read of d7343f03: the control fails closed; an error reading the own echo's age
    counts as an age past the lease, so an unknown view right after keeps no crown."""
    w = await _holder(monkeypatch)

    def broken() -> float:
        raise RuntimeError("no bus")
    monkeypatch.setattr(w.fake, "own_echo_proof_age", broken)
    assert lease.crown_held(BOT)  # the view, known, still says mine
    _unknown(w, monkeypatch, "unsynced")(True)
    assert not lease.crown_held(BOT)


@pytest.mark.parametrize(("wall", "why"), [(3600.0, "an hour asleep"), (-5.0, "the wall clock set back")])
async def test_a_sleep_or_a_clock_set_back_at_the_echo_keeps_nothing(
        clock: list[float], monkeypatch: pytest.MonkeyPatch, wall: float, why: str) -> None:
    """The crown's call on fcae45's (2): the monotonic clock stands still in a sleep, so the echo's
    age is the larger of its monotonic and its wall-clock age (stamped when it came); after an
    hour asleep the echo reads 10 s old by the monotonic clock and 3600 s by the wall clock: the
    holder is not kept. A negative wall age (the clock set back) counts as expired."""
    w = await _holder(monkeypatch)
    w.fake.echo_age = 10.0  # monotonic: the view is known and mine
    w.fake.echo_wall_age = wall
    assert lease.crown_held(BOT), why
    _unknown(w, monkeypatch, "unsynced")(True)
    assert not lease.crown_held(BOT), why


async def test_a_peer_holding_the_crown_between_two_wakes_is_logged_as_a_loss_and_a_gain(
        clock: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """The crown's read of 6bf1cb90: a quiet re-arm is only for a crown nobody else held between;
    when a known view named agent-a meanwhile, the late re-arm writes the loss and the gain."""
    w = await _holder(monkeypatch)
    clock[0] += LEASE + 10  # a late wake: the mirror ran out
    claimant(w.fake, NAME_A, 1, bot_id=BOT_A, owner="alice")  # agent-a ahead for a while
    await w.tick()  # the tick reads the view, known, naming agent-a
    assert not lease.crown_held(BOT) and w.view().holder == NAME_A  # type: ignore[union-attr]
    del w.fake.claims[HOME][NAME_A]  # agent-a's claim gone: this agent first again
    await w.tick()
    assert lease.crown_held(BOT)
    assert _log() == [("gained", "nats"), ("lost", "nats"), ("gained", "nats")]


async def test_a_listening_holder_that_takes_up_no_push_still_drops_the_crown_as_silent(
        clock: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """ADR-007 amendment step 1, #64, kept by amendment 2: a push untaken for 45 s makes the
    listening holder silent; it keeps the crown one crown lease from then, then drops it
    (`lost silent`) and yields."""
    w = await _holder(monkeypatch)

    def push(t: float) -> None:
        if 300 <= t < 301 + BEAT:
            life.pushed()  # a channel tag the model does not take up
    seen = await _run(w, clock, monkeypatch, 15 * 60, at=push)
    lost = next(t for t, held in seen if not held)
    assert 300 + life.ack_wait_sec() + LEASE - 1 <= lost <= 300 + BEAT + life.ack_wait_sec() + LEASE + BEAT
    assert ("lost", "silent") in _log()
    assert not lease.crown_held(BOT) and w.view().holder == NAME_A  # type: ignore[union-attr]


async def test_a_listening_holder_whose_push_fails_loses_the_confirmation_and_the_crown_after_a_lease(
        clock: list[float], monkeypatch: pytest.MonkeyPatch) -> None:
    """Amendment 2 point 1: a failed push ends the channel's confirmation (server._channel_lost
    removes channel-<key>.env), so the holder shows 💤 and loses the crown after one crown lease."""
    from mattermost_ai_agent_bus import server

    w = await _holder(monkeypatch)
    monkeypatch.setattr(server, "_confirmed", channel.confirmed_file(BOT))
    pusher = channel.Pusher(digest_sec=60)
    pusher.on_lost = server._channel_lost
    pusher.confirmed.set()

    class Broken:
        async def notify(self, method: str, params: dict[str, Any]) -> None:
            raise ConnectionError("gone")
    pusher.connection = Broken()  # type: ignore[assignment]

    def at(t: float) -> None:
        if 600 <= t < 600 + BEAT:
            asyncio.get_event_loop().create_task(pusher.send({"content": "x"}))
    seen = await _run(w, clock, monkeypatch, 20 * 60, at=at)
    assert not channel.confirmed_file(BOT).exists() and not pusher.confirmed.is_set()
    assert not lease.crown_held(BOT)
    assert any(t >= 600 and not held for t, held in seen if t <= 600 + LEASE + 2 * BEAT)


@pytest.mark.parametrize("peer", [True, False], ids=["peer_stands", "alone"])
async def test_a_holder_without_a_channel_shows_idle_and_loses_the_crown_after_one_crown_lease(
        clock: list[float], monkeypatch: pytest.MonkeyPatch, peer: bool) -> None:
    """Amendment 2 point 1 (not proposed: a live server alone): idle without a channel
    confirmation is 💤, not reachable; the beat no longer renews the mirror, so the crown ends
    within one crown lease (a standing peer gets it by the self-yield at the next beat), and
    the mirror is not armed again."""
    w = await _holder(monkeypatch, confirmed=False, peer=peer)
    seen = await _run(w, clock, monkeypatch, 15 * 60)
    lost = next(t for t, held in seen if not held)
    assert lost <= LEASE + BEAT
    assert not any(held for t, held in seen if t > lost)  # never re-armed
    assert (w.last_status() or {}).get("emoji") == IDLE
    assert [x for x in _log() if x[0] == "gained"] == [("gained", "nats")]
    if peer:
        assert w.view().holder == NAME_A  # type: ignore[union-attr]
