"""RT-6.50 step 8: a session whose home is halted or retired says so instead of failing silently.
The login service's `<presence>.homestate.<agent>.v1` record is decoded strictly, kept newest
first, hidden by a newer channel record or by its expiry, and named by the sends (`_sendable`),
`bot_needed`, `lease.closed_home_note` and bus_info's `closed_homes`."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from test_natsbus import FakeMsg, _presence_reply, _unit_bus
from test_planb_piece14 import Bus, _port  # noqa: F401 — _clean is autouse there; imported below

from choirbus import lease
from choirbus.natsbus import (
    MAX_CHANNEL_RECORD,
    ClosedHome,
    MessageError,
    NatsBusError,
    closed_text,
    decode_home_state,
)
from test_planb_piece14 import _clean  # noqa: F401

HOME = {"channel": "dev", "state": "halted", "by": "owner", "why": "maintenance", "at": 1765300000}


def _rec(homes: list[dict[str, Any]] | None = None, **kw: Any) -> bytes:
    body: dict[str, Any] = {"v": 1, "agent": "alice", "homes": [HOME] if homes is None else homes,
                            "iat": 1765300000, "exp": 1765300900}
    body.update(kw)
    return json.dumps(body).encode()


def _home(**kw: Any) -> dict[str, Any]:
    return {**HOME, **kw}


def test_the_example_decodes() -> None:
    homes, exp = decode_home_state(_rec(), "alice")
    assert homes == (ClosedHome("dev", "halted", "owner", "maintenance", 1765300000),) and exp == 1765300900.0
    assert decode_home_state(_rec([]), "alice")[0] == ()


def _many() -> list[dict[str, Any]]:
    return [_home(channel=f"c{i}") for i in range(MAX_CHANNEL_RECORD + 1)]


@pytest.mark.parametrize("data", [
    _rec(v=2), _rec(agent="bob"), _rec(extra=1), _rec([_home(extra=1)]),
    json.dumps({"v": 1, "agent": "alice", "homes": [], "iat": 1}).encode(),
    _rec([{k: v for k, v in HOME.items() if k != "at"}]),
    _rec([_home(channel="Not A Channel")]), _rec([HOME, HOME]),
    _rec([_home(state="gone")]), _rec([_home(by="stranger")]),
    _rec([_home(why="x" * 201)]), _rec([_home(state="retired")]),
    _rec([_home(at=-1)]), _rec([_home(at=True)]), _rec(_many()), _rec("nope"),  # type: ignore[arg-type]
    _rec(["dev"]), _rec([_home(why=5)]), _rec(iat="x"), _rec(exp=True),
])
def test_a_bad_record_is_refused(data: bytes) -> None:
    with pytest.raises(MessageError):
        decode_home_state(data, "alice")


def test_a_retired_home_with_no_why_decodes() -> None:
    homes, _ = decode_home_state(_rec([_home(state="retired", why="", by="admin", at=0)]), "alice")
    assert homes[0].state == "retired"
    assert closed_text(homes[0]) == "~dev is retired by an administrator"


def test_closed_text() -> None:
    assert closed_text(ClosedHome("dev", "halted", "owner", "maintenance", 1765300000)) == (
        "~dev is halted by its owner since 2025-12-09 17:06 UTC: maintenance")
    assert closed_text(ClosedHome("dev", "halted", "admin", "", 0)) == "~dev is halted by an administrator"
    h = ClosedHome("dev", "halted", "owner", "a\x00b\n\n  c‮d\x1b[1m \t", 0)
    assert closed_text(h) == "~dev is halted by its owner: a b c d [1m"
    assert closed_text(ClosedHome("dev", "halted", "owner", "\n \x07", 0)) == "~dev is halted by its owner"


def _bus_with(*recs: tuple[int, float, bytes], now: float = 1765300100.0) -> Any:
    bus, _ = _unit_bus(home="dev", guests=("other",))
    bus._name = "alice"
    bus._server_now = now
    for seq, t, data in recs:
        _feed(bus, seq, t, data)
    return bus


def _feed(bus: Any, seq: int, t: float, data: bytes) -> None:
    asyncio.run(bus._on_presence_msg(FakeMsg("presence.homestate.alice.v1", _presence_reply(bus, seq, seq, t), data)))


def test_the_record_is_kept_and_the_newest_wins() -> None:
    bus = _bus_with((5, 1765300000.0, _rec()))
    assert [h.channel for h in bus.closed_homes()] == ["dev"]
    _feed(bus, 4, 1765299000.0, _rec([_home(channel="old")]))
    assert [h.channel for h in bus.closed_homes()] == ["dev"]  # an older one changes nothing
    _feed(bus, 9, 1765300050.0, _rec([_home(channel="new")]))
    assert [h.channel for h in bus.closed_homes()] == ["new"]


def test_a_malformed_record_is_dropped() -> None:
    bus = _bus_with((5, 1765300000.0, _rec()), (6, 1765300010.0, _rec(v=2)))
    assert [h.channel for h in bus.closed_homes()] == ["dev"]


def test_an_expired_record_is_ignored() -> None:
    assert _bus_with((5, 1765300000.0, _rec()), now=1765300900.0).closed_homes() == ()
    assert _bus_with().closed_homes() == ()


def test_a_newer_channel_record_hides_it() -> None:
    bus = _bus_with((5, 1765300000.0, _rec()))
    bus._chan_record = (4, 1765300000.0, {"home": ""})  # older: its credential's record came first
    assert len(bus.closed_homes()) == 1
    bus._chan_record = (6, 1765300001.0, {"home": ""})
    assert bus.closed_homes() == ()


def test_a_send_names_the_closed_home_and_the_membership_goes_on() -> None:
    bus = _bus_with((5, 1765300000.0, _rec()))
    with pytest.raises(NatsBusError, match=r"~dev is halted by its owner since .*: maintenance; .*RT-6.50 step 8"):
        bus._sendable("dev")
    with pytest.raises(NatsBusError, match=r"~dev is halted .*nothing sent"):
        asyncio.run(bus.post("dev", "hello"))
    assert bus._sendable("other") == "other"
    # The membership and the crown claim are no sends of the agent's words: a closed home
    # stops neither, so the channels after it are still announced.
    assert bus._asked("dev") == "dev"
    asyncio.run(bus.member("dev"))
    assert "dev" in bus._memberships


def test_bot_needed_names_the_halt_not_the_membership() -> None:
    bus = Bus()
    bus.granted = {"guest": "g" * 26, "lobby": "l" * 26}
    bus.closed_homes = lambda: (ClosedHome("home", "halted", "admin", "", 0),)  # type: ignore[attr-defined]
    port, _, _ = _port(bus)
    assert port.bot_needed() == "~home is halted by an administrator"
    assert port.closed_homes() == [{"channel": "~home", "state": "halted", "by": "admin", "why": "",
                                    "since": None}]


def test_the_port_lists_the_closed_homes_with_since() -> None:
    bus = Bus()
    bus.closed_homes = lambda: (ClosedHome("home", "halted", "owner", "a\nb", 1765300000),)  # type: ignore[attr-defined]
    port, _, _ = _port(bus)
    assert port.closed_homes() == [{"channel": "~home", "state": "halted", "by": "owner", "why": "a b",
                                    "since": "2025-12-09T17:06:40Z"}]
    assert _port(Bus())[0].closed_homes() == []  # a bus without the method


class _Source:
    def __init__(self, rows: list[dict[str, Any]] | Exception) -> None:
        self.rows = rows

    def closed_homes(self) -> list[dict[str, Any]]:
        if isinstance(self.rows, Exception):
            raise self.rows
        return self.rows


def test_the_leases_note_for_the_home(monkeypatch: pytest.MonkeyPatch) -> None:
    row = {"channel": "~dev", "state": "halted", "by": "owner", "why": "maintenance", "since": None}
    monkeypatch.setattr(lease, "_nats_home", "dev")
    monkeypatch.setattr(lease, "_nats_source", _Source([row]))
    note = lease.closed_home_note()
    assert note.startswith("your home ~dev is halted by its owner: maintenance: the login service grants it "
                           "to no one, so nothing reaches you") and "RT-6.50 step 8" in note
    monkeypatch.setattr(lease, "_nats_source", _Source([{**row, "state": "retired", "why": ""}]))
    assert lease.closed_home_note() == ("your home ~dev is retired by its owner: the login service grants it "
                                        "to no one for good (RT-6.50 step 8)")
    monkeypatch.setattr(lease, "_nats_source", _Source([{**row, "channel": "~guest"}]))
    assert lease.closed_home_note() == ""
    monkeypatch.setattr(lease, "_nats_source", _Source(RuntimeError("boom")))
    assert lease.closed_homes() == [] and lease.closed_home_note() == ""
    monkeypatch.setattr(lease, "_nats_source", None)
    assert lease.closed_homes() == []
