"""#588: the taker of a handover holds the crown from the release on (RT-6.6, RT-6.38 step 12).

Three sessions over a real nats-server (MM_TEST_NATS=1, CB_NATS_SERVER), each with its own
NatsPort and bus, peers by their login records (plan B piece 4, as test_planb_piece4.py's real
server test): H holds the crown, C claimed after H, B claimed last (C is older in the claim
order than B). H releases to B: release(to=B), a plain release after a HANDOVER naming B, or a
plain release with B's take pending. Each session's view comes from its own bus; the lease
decisions run through lease.command per session (one process: lease's module state is shared,
so the sessions take turns, which is enough for the claims, the only state that crosses servers).

While the handover counts (young, H and B stand, B's take pending) every view names B, from the
moment the release claim arrived, before any tick; C's tick still steps aside, so the claim order
names B too once the handover is old. A taker that is gone falls back to the claim order at once.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import Any

import pytest
from test_natsbus import Rig, _api, _consumer_specs, until  # the rig fixture comes from conftest.py
from test_planb_piece4 import _agent4, _publish

from mattermost_ai_agent_bus import identity, lease, natsbus, planb
from mattermost_ai_agent_bus.nats_port import NatsPort

HOME = "home"
WHO = {"H": "alice", "C": "bob", "B": "dave"}


def _b(p: NatsPort) -> natsbus.NatsBus:
    assert isinstance(p._bus, natsbus.NatsBus)
    return p._bus


def _nm(p: NatsPort) -> str:
    return _b(p).name


def _view(p: NatsPort) -> lease.CrownView:
    v = p.crown_view(HOME)
    assert v is not None
    return v


async def _ready(rig: Rig, port: NatsPort) -> NatsPort:
    """`port`, once its bus is synced and has every member and record."""
    names = [rig.names[w] for w in WHO.values()]
    bus = _b(port)
    await until(lambda: bus.synced and all(bus.is_member(HOME, n) for n in names)
                and all(bus.attestation_of(n) is not None for n in names), timeout=10, what="members, records")
    await port.prime()
    return port


async def _world(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> dict[str, NatsPort]:
    """H (alice), C (bob), B (dave): fresh members, peers by their records (one circle of three
    owners); claims in the order H, C, B, so H holds and C is older than B."""
    monkeypatch.setenv(planb.TEST_ENV, "4")
    _ASIDE.clear()
    now = int(time.time())
    circle = [{"anchor": w, "name": w} for w in WHO.values()]
    for w in WHO.values():
        await _publish(rig, f"presence.attest.{rig.names[w]}.v1", {
            "v": 1, "agent": rig.names[w], "owner": {"anchor": w, "name": w},
            "trusted": circle, "cut": False, "iat": now, "exp": now + 3600})
    ports = {k: (await _agent4(rig, w))[0] for k, w in WHO.items()}
    for p in ports.values():
        await _ready(rig, p)
    for k in ("H", "C", "B"):
        await ports[k].claim(HOME)
        def claimed(bus: natsbus.NatsBus, name: str = _nm(ports[k])) -> bool:
            return name in bus.claim_info(HOME)
        await _seen_everywhere(ports, claimed)
    h = _nm(ports["H"])
    for p in ports.values():
        def h_holds(p: NatsPort = p) -> bool:
            v = p.crown_view(HOME)
            return v is not None and v.holder == h
        await until(h_holds, what="H holds")
    return ports


async def _stop(ports: dict[str, NatsPort]) -> None:
    lease._handover_to = None
    lease.use_nats("", None)
    for p in ports.values():
        await p.stop()


async def _seen_everywhere(ports: dict[str, NatsPort], pred: Callable[[natsbus.NatsBus], bool]) -> None:
    for p in ports.values():
        bus = _b(p)

        def seen(bus: natsbus.NatsBus = bus) -> bool:
            return pred(bus)
        await until(seen, what="seen on every server")


def _holders(ports: dict[str, NatsPort]) -> dict[str, str]:
    """Each server's holder, as the role letter."""
    by_name = {_nm(p): k for k, p in ports.items()}
    out = {}
    for k, p in ports.items():
        v = p.crown_view(HOME)
        out[k] = "?" if v is None else by_name.get(v.holder, v.holder or "-")
    return out


async def _crowned(port: NatsPort) -> bool:
    """`port`'s server armed its 👑 mirror (lease's record under the session's own key)."""
    client: Any = port  # a NatsPort serves lease as its ChatPort
    return bool(lease.crown_until(str(await identity.self_key(client))) > 0)


def _all(ports: dict[str, NatsPort], letter: str) -> dict[str, str]:
    return dict.fromkeys(ports, letter)


_ASIDE: dict[str, set[tuple[str, str, float]]] = {}


async def _as(ports: dict[str, NatsPort], who: str, action: str, to: str = "") -> str:
    """lease.command as `who`'s server runs it: its NATS side, its own step-aside record."""
    lease.use_nats(HOME, ports[who])
    lease._stepped_aside = _ASIDE.setdefault(who, set())
    client: Any = ports[who]  # a NatsPort serves lease as its ChatPort
    return str(await lease.command(client, action, to))


def _claim_moved(ports: dict[str, NatsPort], who: str, before: tuple[int, float]) -> Callable[[natsbus.NatsBus], bool]:
    return lambda b: b.claim_info(HOME).get(_nm(ports[who])) != before


async def _take_b(ports: dict[str, NatsPort]) -> None:
    """B's take: marked, H still holds on every server."""
    b = _nm(ports["B"])
    out = await _as(ports, "B", "take")
    assert out.startswith("pending: ") and "your take is marked" in out, out
    await _seen_everywhere(ports, lambda bus: bus.claim_flags(HOME).get(b) == (True, ""))
    assert _holders(ports) == _all(ports, "H")


async def _release(ports: dict[str, NatsPort], how: str) -> str:
    """H's release (`how`: release_to, handover_post, pending_take, plain), seen on every server."""
    h, b = _nm(ports["H"]), _nm(ports["B"])
    if how == "handover_post":
        lease._handover_to = (b, "dave-agent", time.time())  # what note_handover keeps of the HANDOVER
    before = _b(ports["H"]).claim_info(HOME)[h]
    out = await _as(ports, "H", "release", b if how == "release_to" else "")
    await _seen_everywhere(ports, _claim_moved(ports, "H", before))
    return out


async def _step_aside(ports: dict[str, NatsPort], who: str) -> None:
    """`who`'s next tick steps aside for the handover: its claim moves behind, no take of its own."""
    me = _nm(ports[who])
    before = _b(ports[who]).claim_info(HOME)[me]
    lease.use_nats(HOME, ports[who])
    lease._stepped_aside = _ASIDE.setdefault(who, set())
    assert lease._step_aside_due(_view(ports[who]))
    assert await _as(ports, who, "tick") == ""
    await _seen_everywhere(ports, _claim_moved(ports, who, before))
    assert _b(ports[who]).claim_flags(HOME)[me] == (False, "")


@pytest.mark.parametrize("how", ["release_to", "handover_post", "pending_take"])
async def test_the_taker_holds_on_every_server_from_the_release(
        rig: Rig, monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    """RT-6.6, RT-6.38 step 12 (#588), row (a): B's take is marked before H's release; once the
    release claim arrived, every view names B, before any tick (the claim order alone would name
    C); C's tick still steps aside, B stays the holder, and B's next take answers taken."""
    ports = await _world(rig, monkeypatch)
    try:
        h, c, b = (_nm(ports[k]) for k in "HCB")
        await _take_b(ports)
        assert _view(ports["B"]).candidates == (h, c, b)  # C is ahead of B
        out = await _release(ports, how)
        assert out.startswith("released, handed to "), out
        assert _holders(ports) == _all(ports, "B")  # at once, before any tick
        for p in ports.values():
            v = _view(p)
            assert v.handover is not None and v.handover[:2] == (h, b) and v.candidates[0] == c, v
        await _step_aside(ports, "C")
        assert _holders(ports) == _all(ports, "B")
        for p in ports.values():
            assert _view(p).candidates[0] == b  # the claim order names B too now
        assert not await _crowned(ports["B"])  # B's server has not armed its 👑 yet
        assert await _as(ports, "B", "take") == "taken"
        assert await _crowned(ports["B"])
    finally:
        await _stop(ports)


async def test_a_take_of_another_agent_in_the_window_is_pending_and_names_the_taker(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.6 (#588), row (b): C, first in the claim order, calls take while the handover to B
    counts: pending, naming B as the agent the crown is being handed to; C's take is marked (behind
    B), no 👑 is set, every view still names B, and C's tick has nothing to step aside for."""
    ports = await _world(rig, monkeypatch)
    try:
        c, b = _nm(ports["C"]), _nm(ports["B"])
        await _take_b(ports)
        await _release(ports, "release_to")
        assert _holders(ports) == _all(ports, "B")
        out = await _as(ports, "C", "take")
        assert out.startswith(f"pending: the crown is being handed to {b} over NATS; your take is marked"), out
        assert not await _crowned(ports["C"])
        await _seen_everywhere(ports, lambda bus: bus.claim_flags(HOME).get(c) == (True, ""))
        assert _holders(ports) == _all(ports, "B")
        v = _view(ports["C"])
        assert v.candidates.index(c) > v.candidates.index(b) and not lease._step_aside_due(v)
        lease._stepped_aside = _ASIDE.setdefault("C", set())
        assert await _as(ports, "C", "tick") == ""
        assert not await _crowned(ports["C"]) and _holders(ports) == _all(ports, "B")
    finally:
        await _stop(ports)


async def test_a_release_naming_the_taker_before_its_take_never_flips_back_to_the_releaser(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.6 (#588), row (c): release(to=B) before B's take is marked: the handover is recorded but
    does not count, the claim order names C; B's take makes it count, B's take answers taken and
    every view names B at once; C and H (both ahead of B's take claim) step aside at their ticks,
    and no view ever names H again."""
    ports = await _world(rig, monkeypatch)
    try:
        h, c, b = (_nm(ports[k]) for k in "HCB")
        out = await _release(ports, "release_to")
        assert out.startswith("released"), out
        assert _holders(ports) == _all(ports, "C")
        for p in ports.values():
            assert _view(p).handover is None  # B's take is not pending: nothing counts
            got = _b(p).handover(HOME)
            assert got is not None and got[:2] == (h, b)  # recorded on every server all the same
        assert await _as(ports, "B", "take") == "taken"
        assert await _crowned(ports["B"])
        await _seen_everywhere(ports, lambda bus: bus.claim_flags(HOME).get(b) == (True, ""))
        assert _holders(ports) == _all(ports, "B")
        assert _view(ports["H"]).candidates == (c, h, b)
        await _step_aside(ports, "C")
        assert _holders(ports) == _all(ports, "B")
        await _step_aside(ports, "H")
        assert _holders(ports) == _all(ports, "B")
        assert _view(ports["B"]).candidates[0] == b
    finally:
        await _stop(ports)


@pytest.mark.parametrize("gone", ["bye", "stale"])
async def test_a_taker_gone_after_the_release_falls_back_to_the_claim_order_at_once(
        rig: Rig, monkeypatch: pytest.MonkeyPatch, gone: str) -> None:
    """RT-6.6 (#588), row (d): B holds every view from the release; then B's session ends (its
    presence says bye) or its last presence turns PRESENCE_FRESH_SEC old by the server's clock (the
    claim order's own rule for a holder). The first view after that names the claim order's first
    (C), not after HANDOVER_SEC; C's tick then has nothing to step aside for."""
    ports = await _world(rig, monkeypatch)
    try:
        c, b = _nm(ports["C"]), _nm(ports["B"])
        await _take_b(ports)
        await _release(ports, "release_to")
        assert _holders(ports) == _all(ports, "B")
        rest = {k: ports[k] for k in "HC"}
        if gone == "bye":
            await ports.pop("B").stop()
            await _seen_everywhere(rest, lambda bus: bus.presence_snapshot().get(b, (0.0, ""))[1] == "bye")
        else:
            bus_b = _b(ports["B"])
            bus_b._heartbeat_sec = 3600.0  # B sends no presence any more, once its current wait ends
            last: list[float] = []
            for _ in range(20):  # until H and C see no newer presence of B for half a second
                seen = [_b(p)._presence[b][0] for p in rest.values()]
                if seen == last:
                    break
                last = seen
                await asyncio.sleep(0.5)
            for p in rest.values():
                bus = _b(p)
                status = bus._presence[b][1]
                bus._presence[b] = (bus.server_now - natsbus.PRESENCE_FRESH_SEC + 1, status)
                assert _view(p).holder == b  # one second younger: still fresh, still B
                bus._presence[b] = (bus.server_now - natsbus.PRESENCE_FRESH_SEC, status)
        assert _holders(rest) == _all(rest, "C")
        for p in rest.values():
            v = _view(p)
            assert v.handover is None and b not in v.candidates
        before = _b(ports["C"]).claim_info(HOME)[c]
        lease._stepped_aside = _ASIDE.setdefault("C", set())
        assert await _as(ports, "C", "tick") == ""
        assert _b(ports["C"]).claim_info(HOME)[c] == before  # no step aside
        assert _holders(rest) == _all(rest, "C")
    finally:
        await _stop(ports)


async def test_a_plain_release_without_a_take_is_the_claim_order(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.6, row (e): a plain release with no take pending names nobody: the claim order gives
    the crown to C on every server, as before #588; B's later take waits behind it."""
    ports = await _world(rig, monkeypatch)
    try:
        c, b = _nm(ports["C"]), _nm(ports["B"])
        out = await _release(ports, "plain")
        assert out == "released", out
        assert _holders(ports) == _all(ports, "C")
        for p in ports.values():
            assert _view(p).handover is None and _b(p).handover(HOME) is None
        out = await _as(ports, "B", "take")
        assert out.startswith("pending: ") and "your take is marked" in out, out
        await _seen_everywhere(ports, lambda bus: bus.claim_flags(HOME).get(b) == (True, ""))
        before = _b(ports["C"]).claim_info(HOME)[c]
        lease._stepped_aside = _ASIDE.setdefault("C", set())
        assert await _as(ports, "C", "tick") == ""
        assert _b(ports["C"]).claim_info(HOME)[c] == before  # no step aside
        assert _holders(ports) == _all(ports, "C")
    finally:
        await _stop(ports)


async def test_a_server_that_missed_the_release_claim_sees_the_claim_order(
        rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.6 (#588), row (f), a known gap: C's session is away while H releases to B (B's take
    pending), and comes back with its claim kept and its presence consumer made anew: its new bus
    reads the release claim in the replay, before it is synced, so it records no handover (natsbus records one only from a live claim of
    the agent first in its own claim order). H's and B's views name B; C's view names C (its old
    claim is ahead of B's take), C's tick has no handover to step aside for, and the views stay
    apart until the handover is HANDOVER_SEC old: B's and C's servers each read the crown as their
    own (a reachable holder arms its 👑 mirror at its tick; this rig has no reachable bot row, so
    neither arms here). Then every view is the claim order, C, and B's take waits behind it. This
    test pins that state; a fix makes C's view name B and flips its asserts."""
    ports = await _world(rig, monkeypatch)
    try:
        h, c, b = (_nm(ports[k]) for k in "HCB")
        await _take_b(ports)
        await ports.pop("C").stop()
        await _seen_everywhere(ports, lambda bus: bus.presence_snapshot().get(c, (0.0, ""))[1] == "bye")
        await _release(ports, "release_to")
        assert _holders(ports) == _all(ports, "B")
        for stream, cname, _ in _consumer_specs(c, [HOME], {}):  # made anew, as the login service
            if cname.endswith("_presence"):                    # does at a new credential
                await _api(rig.admin, f"$JS.API.CONSUMER.DELETE.{stream}.{cname}", {})
        ports["C"] = await _ready(rig, (await _agent4(rig, WHO["C"]))[0])
        bus_c = _b(ports["C"])
        await until(lambda: bus_c.claim_flags(HOME).get(h) == (False, b), what="C read the release claim")
        await _seen_everywhere(ports, lambda bus: c in bus.candidates(HOME))
        assert bus_c.handover(HOME) is None
        v = _view(ports["C"])
        assert v.handover is None and v.candidates == (c, b, h) and v.holder == c
        assert _holders(ports) == {"H": "B", "B": "B", "C": "C"}  # apart
        before = bus_c.claim_info(HOME)[c]
        lease._stepped_aside = _ASIDE.setdefault("C", set())
        assert await _as(ports, "C", "tick") == ""
        assert bus_c.claim_info(HOME)[c] == before  # no step aside: nothing tells C's server
        assert _holders(ports) == {"H": "B", "B": "B", "C": "C"}
        lease._stepped_aside = _ASIDE.setdefault("B", set())
        assert await _as(ports, "B", "tick") == ""  # B's server holds by its view: two servers say mine
        assert _holders(ports) == {"H": "B", "B": "B", "C": "C"}
        for k in "HB":  # what H's and B's views fall back to once the handover is old: C
            assert _view(ports[k]).candidates[0] == c
    finally:
        await _stop(ports)
