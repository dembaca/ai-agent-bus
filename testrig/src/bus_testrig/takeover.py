"""The take-over run: two servers, one crown, a hard stop.

`takeover_p95` is the 95th percentile from a hard stop of the coordinator to the
crown being held again (ADR-014 phase 4, the coordinator row: 50 stops, target
30 s). This measures it **in the rig**, with two real `mattermost_ai_agent_bus`
servers in front of the stub — not over NATS, and that is named in the result
rather than left for a reader to assume.

Two things make that possible and both are deliberate:

* the stub keeps statuses since #60, so a crown is visible at all;
* the leases are shortened for the run (`MM_CROWN_LEASE_SEC`, `MM_LEASE_SEC`,
  `MM_CROWN_BEAT_SEC`), because a real crown lives 150 s and a run that waited it
  out would measure the lease, not a take-over. What is set is in `why`.

A holder is stopped with `SIGKILL` through `BusProcess.hard_stop`, not `stop()`:
closing stdin lets the server write a BYE and drop its status, which is a release
— a different event from a death.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

from .bus import RECEIVER_TOKEN, SENDER_TOKEN, BusProcess, Run

#: How the run shortens the leases. A real home uses 150 s for the crown and a
#: 60 s beat; here the crown must lapse soon after a hard stop.
#:
#: **Floors, not choices** — measured, then found in the code:
#:
#: * `lease.crown_beat_sec` refuses a beat below 15 s (`max(15, ...)`, so a beat
#:   cannot hammer Mattermost), and `crown_lease_sec` is `max(2 * beat, ...)`, so
#:   the shortest crown is 30 s (measured: an expiry 22-29 s out with a beat of 1);
#: * `lease.heartbeat_sec` refuses a tick below 30 s (`max(30.0, ...)`), and a
#:   non-holder looks for a free crown only on its tick — so a take-over cannot
#:   complete sooner than one tick after the crown lapses, whatever the poll does.
#:
#: Anything shorter cannot be produced without changing the bus, which is not the
#: rig's to decide.
FAST_LEASES = {"MM_CROWN_BEAT_SEC": "15", "MM_CROWN_LEASE_SEC": "30",
               "MM_LEASE_SEC": "30", "MM_HEARTBEAT_SEC": "30"}

#: How long B may take to hold the crown before the run calls it a failure and
#: says so. Derived: the crown lease (3 s) plus two beats (2 s) plus the poll
#: granularity of one `coordinator("who")` call, times a margin for a slow
#: runner. Not guessed — a run that waits longer hides a broken take-over as a
#: slow one, and a shorter one fails a working bus on a loaded machine.
POLL_SEC = 0.25


def deadline_sec(leases: dict[str, str]) -> float:
    """How long to wait for the crown to pass, from the leases the run set."""
    lease = max(float(leases.get("MM_CROWN_LEASE_SEC", "30")),
                2 * max(15.0, float(leases.get("MM_CROWN_BEAT_SEC", "15"))))
    tick = max(30.0, float(leases.get("MM_HEARTBEAT_SEC", "30")))
    # The crown lapses one lease after the last beat, and the taker looks for it
    # on its next tick: both are needed, plus a margin for a slow runner.
    return lease + tick + 20.0  # 80 s with FAST_LEASES


@dataclass
class TakeOver:
    """One take-over: who held it, who won it, and how long it took."""

    holder: str = ""
    taker: str = ""
    seconds: float | None = None
    failed: str = ""
    #: every `who` answer with its time, so a reader sees the passage
    seen: list[tuple[float, str]] = field(default_factory=list)
    run: Run | None = None


async def takeover_run(*, leases: dict[str, str] | None = None,
                       poll_sec: float = POLL_SEC,
                       deadline: float | None = None) -> TakeOver:
    """A holds the crown, A is killed, B polls until it holds it.

    The stub is shared: both servers must see the same statuses, or B can never
    see A's crown lapse.
    """
    from .stub import MattermostStub

    leases = dict(FAST_LEASES if leases is None else leases)
    # An explicit deadline overrides the derived one: a test of the failure path
    # needs a *short* one (the run must fail fast with a sentence), and deriving
    # it from long leases would wait those leases out - 1820 s for a 600 s beat.
    end = deadline if deadline is not None else deadline_sec(leases)
    out = TakeOver()
    run = Run(name="takeover", count=0, target="takeover", fault="sigkill")
    out.run = run
    async with MattermostStub() as stub:
        a_name, b_name = SENDER_TOKEN, RECEIVER_TOKEN
        a_id, b_id = "a" * 26, "b" * 26
        stub.identify(a_name, a_id, "agent-a")
        stub.identify(b_name, b_id, "agent-b")
        async with BusProcess(stub.url, token=a_name, env=leases) as holder, \
                BusProcess(stub.url, token=b_name, env=leases) as taker:
            await holder.call("get_me")
            await taker.call("get_me")
            # A takes the crown and must hold it before the stop means anything.
            await holder.call("coordinator", action="take")
            held = await _wait_for_crown(holder, "agent-a", end, poll_sec)
            if not held:
                out.failed = "the holder never took the crown, so there was nothing to take over"
                return out
            out.holder = "agent-a"
            started = time.monotonic()
            holder.hard_stop()
            while time.monotonic() - started < end:
                who = await _who(taker)
                out.seen.append((time.monotonic() - started, who))
                if who == "agent-b":
                    out.taker = "agent-b"
                    out.seconds = time.monotonic() - started
                    return out
                await asyncio.sleep(poll_sec)
            out.failed = (f"the crown did not pass within {end:.1f} s; "
                          f"last seen: {out.seen[-1][1]!r}" if out.seen else
                          "the taker never answered `who`")
    return out


async def _who(bus: BusProcess) -> str:
    answer = await bus.call("coordinator", action="who")
    return str(answer.get("result") or "")


async def _wait_for_crown(bus: BusProcess, name: str, timeout: float,
                          poll: float) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if await _who(bus) == name:
            return True
        await asyncio.sleep(poll)
    return False
