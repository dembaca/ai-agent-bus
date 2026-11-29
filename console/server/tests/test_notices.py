"""The theft notice in the console (RT-6.34, RT-6.43 step 3, the ADR-015 addition of
2026-11-29 "a theft notice stays until its owner confirms it"): the login service's records of
the operator's own anchor in the notices bucket, read strictly, shown only to the login whose
own record gives that anchor; an open copied one stays past the old 24 h + 24 h until its owner
says "Seen" (the record comes back confirmed, in every view of that owner) or its 30 days; one
of another anchor is dropped, counted."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from console_server import notices
from console_server.fleet import Fleet
from console_server.nats_read import View

NOW = 1764061800.0
KEY = "k3x9q2m4n5p6r7s8"
MOVED = "m000000000000001"
LOGIN = "u" + "a" * 55
ALICE = notices.anchor_key("alice~example") or ""


def ack(seq: int, ts: float) -> str:
    return f"$JS.ACK.{notices.STREAM}.console.{seq}.{seq}.{seq}.{int(ts * 1e9)}.0"


def presence_ack(seq: int, ts: float) -> str:
    return f"$JS.ACK.PRESENCE.console.{seq}.{seq}.{seq}.{int(ts * 1e9)}.0"


def record(key: str = KEY, **over: Any) -> bytes:
    rec: dict[str, Any] = {"v": 1, "key": key, "kind": "session", "verdict": "copied",
                           "agent": "agent-b", "iat": int(NOW), "exp": int(NOW + 30 * 86400),
                           "state": "open"}
    rec.update(over)
    return json.dumps(rec).encode()


def moved(**over: Any) -> bytes:
    return record(MOVED, kind="host_key", verdict="moved", iat=int(NOW) + 5,
                  exp=int(NOW) + 5 + 86400, **over)


def subject(owner: str = ALICE, key: str = KEY) -> str:
    return f"$KV.{notices.BUCKET}.{owner}.{key}"


def deliver(f: Fleet, seq: int, body: bytes, owner: str = ALICE, key: str = KEY,
            at: float = NOW, headers: dict[str, str] | None = None) -> bool:
    return f.on_notice(subject(owner, key), body, headers, ack(seq, at), "console")


def tick(f: Fleet, seq: int, at: float) -> None:
    """A presence delivery: the server's clock moves on."""
    f.on_delivery("presence.alice.agent-x", b'{"v":1,"status":"online"}', presence_ack(seq, at),
                  "PRESENCE", "console")


def test_the_own_anchors_notice_is_shown_without_the_session_or_the_network() -> None:
    f = Fleet()
    assert deliver(f, 1, record())
    assert deliver(f, 2, moved(), key=MOVED)
    assert f.notices(None) == []  # no own record yet: nothing is "for you"
    rows = f.notices("alice~example")
    assert [(r["verdict"], r["kind"]) for r in rows] == [("moved", "host_key"), ("copied", "session")]
    assert rows[1] == {"id": KEY, "agent": "agent-b", "kind": "session", "verdict": "copied",
                       "at": int(NOW) * 1000, "exp": int(NOW + 30 * 86400) * 1000,
                       "state": "unconfirmed"}
    assert "sid" not in json.dumps(rows) and "network" not in json.dumps(rows)


def test_a_record_is_read_strictly() -> None:
    """Strict: v1, the subject's key, the kind and verdict words, a life within its verdict's,
    a state; a record outside the rules is dropped, counted."""
    counted: list[int] = []
    f = Fleet(count=lambda: counted.append(1))
    bad = [record(v=2), record(key="zzzzzzzzzzzzzzzz"), record(verdict="stolen"), record(kind="token"),
           record(agent="a b"), record(exp=int(NOW) - 1), record(exp=int(NOW + 31 * 86400)),
           record(verdict="moved"), record(state="seen"), record(confirmed_at=int(NOW)),
           record(state="confirmed"), record(state="confirmed", confirmed_at=int(NOW), confirmed_by="bob"),
           record(sid="x"), b"not json", record(iat=True), record(v=1.0)]
    for i, body in enumerate(bad, 1):
        assert not deliver(f, i, body), body
    n = len(bad)
    # not a notice's subject: another bucket, no hex, no key, an unknown operation
    assert not f.on_notice(f"$KV.BUS_DIRECTORY.{ALICE}.{KEY}", record(), None, ack(n + 1, NOW), "console")
    assert not f.on_notice(f"$KV.{notices.BUCKET}.alice.{KEY}", record(), None, ack(n + 2, NOW), "console")
    assert not f.on_notice(f"$KV.{notices.BUCKET}.{ALICE}.short", record(), None, ack(n + 3, NOW), "console")
    assert not deliver(f, n + 4, record(), headers={"KV-Operation": "ROLLUP"})
    # another stream's ack: not this consumer's delivery, not counted
    assert not f.on_notice(subject(), record(), None, presence_ack(n + 5, NOW), "console")
    assert len(counted) == n + 4 and f.notices("alice~example") == []


def test_another_owners_notice_is_dropped_counted() -> None:
    counted: list[int] = []
    f = Fleet(count=lambda: counted.append(1))
    deliver(f, 1, record(), owner=notices.anchor_key("bob") or "")
    deliver(f, 2, record("b000000000000002"), key="b000000000000002")
    assert [r["id"] for r in f.notices("alice~example")] == ["b000000000000002"]
    assert len(counted) == 1
    assert f.notices("bob") == []  # dropped, not kept for someone else
    assert not f.notice_open("alice~example", KEY)


def test_an_unconfirmed_notice_survives_the_old_expiry() -> None:
    """The old console showed a notice 24 h and then 24 h as expired; an unconfirmed copied
    one now stays until its 30 days, a moved one keeps its day."""
    f = Fleet()
    deliver(f, 1, record())
    deliver(f, 2, moved(), key=MOVED)
    tick(f, 3, NOW + 49 * 3600)
    rows = f.notices("alice~example")
    assert [r["id"] for r in rows] == [KEY] and rows[0]["state"] == "unconfirmed"
    tick(f, 4, NOW + 29 * 86400)
    assert f.notice_open("alice~example", KEY)
    tick(f, 5, NOW + 30 * 86400)
    assert f.notices("alice~example") == []


def test_a_confirmed_notice_is_gone_in_every_view() -> None:
    """Two browsers of one owner: each login's own consumer delivers the confirmed record,
    and the notice is gone in both."""
    views = [Fleet(), Fleet()]
    for f in views:
        assert deliver(f, 1, record())
        assert f.notice_open("alice~example", KEY)
    confirmed = record(state="confirmed", confirmed_at=int(NOW) + 60, confirmed_by=LOGIN)
    for f in views:
        assert deliver(f, 2, confirmed, at=NOW + 60)
        assert f.notices("alice~example") == []
    # a third, later: the consumer replays the confirmed record, nothing shows
    later = Fleet()
    assert not deliver(later, 1, confirmed, at=NOW + 60)
    assert later.notices("alice~example") == []


def test_a_delete_and_a_replay_are_read() -> None:
    f = Fleet()
    assert deliver(f, 1, record())
    assert len(f.notices("alice~example")) == 1
    assert deliver(f, 2, b"", headers={"KV-Operation": "DEL"})  # dropped at the cap
    assert f.notices("alice~example") == []
    # a consumer made anew replays: what it does not deliver again is gone
    deliver(f, 3, record("c000000000000004"), key="c000000000000004")
    deliver(f, 1, record("c000000000000005"), key="c000000000000005")
    assert [r["id"] for r in f.notices("alice~example")] == ["c000000000000005"]


def test_seen_waits_for_the_confirmed_record() -> None:
    """View.confirm_notice: an unknown key sends nothing; an own open one is published and
    answered `confirmed` once the record came back confirmed, else `sent`."""

    class Reader:
        def __init__(self) -> None:
            self.sent: list[str] = []
            self.anchor = "alice~example"

        async def confirm(self, key: str) -> bool:
            self.sent.append(key)
            return True

    async def run() -> None:
        view = View("presence")
        reader = Reader()
        view.reader = reader  # type: ignore[assignment]
        assert await view.confirm_notice(KEY, wait=0.05) == "unknown"
        assert reader.sent == []
        deliver(view.fleet, 1, record())
        assert await view.confirm_notice(KEY, wait=0.05) == "sent"

        async def back() -> None:
            await asyncio.sleep(0.02)
            if deliver(view.fleet, 2, record(state="confirmed", confirmed_at=int(NOW) + 1,
                                             confirmed_by=LOGIN), at=NOW + 1):
                view.fire()

        task = asyncio.create_task(back())
        assert await view.confirm_notice(KEY, wait=2) == "confirmed"
        await task
        assert reader.sent == [KEY, KEY]
        assert await view.confirm_notice(KEY, wait=0.05) == "unknown"

    asyncio.run(run())
