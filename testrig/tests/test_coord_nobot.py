"""`coord-run --no-bot` and `--mixed` (plan B piece 14c-2c, the flip's third part; gate 16 of
docs/plan-b-piece-14.md, the coordinator row of phase 4 again): whole MCP server processes
without a Mattermost bot, against a real nats-server. RT-6.18 step 13 (no bot when every
channel and piece runs over NATS: the stand-in's records decide it), RT-6.38 (the crown over
NATS: one holder, and the hand-over at a hard stop).

The live tests need a nats-server and the bus synced, as test_natsrig.py's; each takes two to
three minutes (a hard-stopped holder's presence stays fresh for PRESENCE_FRESH_SEC).
"""

from __future__ import annotations

import asyncio

import pytest

from bus_testrig import coord, natsrig
from test_natsrig import _live

#: the sessions' CB_HEARTBEAT_SEC in coord_run (the bus's minimum)
BEAT = 30.0


def _takeover_bounds(run: coord.CoordRun) -> tuple[float, float]:
    """A hard-stopped holder's presence is fresh for PRESENCE_FRESH_SEC after its last beat
    (at most one beat before the kill), and the survivor's mirror and crown log follow at its
    next tick (one beat more); the crown log writes whole seconds."""
    fresh = coord.presence_fresh_sec()
    return fresh - BEAT - 1, fresh + 2 * run.heartbeat_sec + 1


def test_the_stand_in_writes_every_piece_a_channel_record_and_an_attestation():
    """What `play_planb` writes is what `nobot.decide` reads (RT-6.39 steps 5 and 6) and what
    the crown's claimants need with piece 4 on (RT-6.41); the consumers carry it."""
    assert natsrig.ALL_PIECES == list(range(1, 14))
    pres = {name: cfg for _, name, cfg in natsrig.consumer_specs("a", ["agents"])}["a_presence"]
    for subject in ("presence.planb.agents.v1", "presence.directory.a.v1", "presence.attest.*.v1"):
        assert subject in pres["filter_subjects"]
    assert natsrig.PLANB_REFRESH_SEC * 2 < 7200  # natsbus.PLANB_STALE_SEC


def test_bots_takes_only_its_three_values_and_needs_nats():
    for bad in ({"bots": "some"}, {"bots": "none", "transport": "mattermost"}):
        with pytest.raises(ValueError):
            asyncio.run(coord.coord_run(stops=1, sessions=2, **bad))


@pytest.mark.bus
async def test_sessions_without_a_bot_hold_one_crown_and_hand_it_over_at_a_hard_stop():
    """`--no-bot`: two sessions without a token decide no bot (session_start's `no_bot`),
    reach Mattermost not once, hold one crown between them, and the survivor takes it over
    after the holder's SIGKILL within its freshness and a beat."""
    _live()
    run = await coord.coord_run(stops=1, sessions=2, bots="none")
    report = run.report()
    assert not run.closed and not run.unknown, report
    assert report["mattermost_calls"] == 0, report
    assert report["two_crowns"] == 0, report
    (stop,) = report["stops"]
    assert stop["killed_bot"] is False and stop["successor_bot"] is False, stop
    low, high = _takeover_bounds(run)
    assert stop["takeover_s"] is not None and low <= stop["takeover_s"] <= high, stop
    assert stop["way"] == "nats"


@pytest.mark.bus
async def test_a_mixed_home_holds_one_crown_and_hands_it_over():
    """`--mixed`: one session with its bot, one without, in one home: one crown, and the
    hand-over at the holder's SIGKILL, whichever of the two it was."""
    _live()
    run = await coord.coord_run(stops=1, sessions=2, bots="mixed")
    report = run.report()
    assert not run.closed and not run.unknown, report
    assert report["two_crowns"] == 0, report
    (stop,) = report["stops"]
    assert {stop["killed_bot"], stop["successor_bot"]} == {True, False}, stop
    low, high = _takeover_bounds(run)
    assert stop["takeover_s"] is not None and low <= stop["takeover_s"] <= high, stop
