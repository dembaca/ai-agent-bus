"""The theft notice in the console (RT-6.34, RT-6.43 step 3, the ADR-015 addition "the theft
notice in the console"): the login service's record about the operator's own anchor, read
strictly as natsbus reads it, shown only to the login whose own record gives that anchor, kept
while it lives and as expired for as long again; one of another anchor is dropped, counted."""
from __future__ import annotations

import json
from typing import Any

from console_server.fleet import NOTICE_KEPT_SEC, Fleet

NOW = 1764061800.0
SID = "a1b2c3d4-0000-4000-8000-000000000000"


def ack(seq: int, ts: float) -> str:
    return f"$JS.ACK.PRESENCE.console.{seq}.{seq}.{seq}.{int(ts * 1e9)}.0"


def notice(**over: Any) -> bytes:
    rec: dict[str, Any] = {"v": 1, "kind": "session", "verdict": "copied", "sid": SID,
                           "network": "203.0.113.0/24", "agent": "agent-b",
                           "iat": int(NOW), "exp": int(NOW + 24 * 3600)}
    rec.update(over)
    return json.dumps(rec).encode()


def deliver(f: Fleet, seq: int, subject: str, body: bytes, at: float = NOW) -> bool:
    return f.on_delivery(subject, body, ack(seq, at), "PRESENCE", "console")


def test_the_own_anchors_notice_is_shown_without_the_session_or_the_network() -> None:
    f = Fleet()
    assert deliver(f, 1, "presence.notice.alice~example.copied.v1", notice())
    assert deliver(f, 2, "presence.notice.alice~example.moved.v1",
                   notice(verdict="moved", kind="host_key", sid="UA-1", iat=int(NOW) + 5))
    assert f.notices(None) == []  # no own record yet: nothing is "for you"
    rows = f.notices("alice~example")
    assert [(r["verdict"], r["kind"]) for r in rows] == [("moved", "host_key"), ("copied", "session")]
    assert rows[1]["agent"] == "agent-b" and rows[1]["end"] == "live"
    assert rows[1]["at"] == int(NOW) * 1000 and rows[1]["exp"] == int(NOW + 24 * 3600) * 1000
    text = json.dumps(rows)
    assert SID not in text and "203.0.113" not in text and "UA-1" not in text
    assert len({r["id"] for r in rows}) == 2


def test_a_notice_is_read_strictly() -> None:
    """Strict as natsbus.decode_notice; a verdict that is not the subject's is dropped, counted."""
    counted: list[int] = []
    f = Fleet(count=lambda: counted.append(1))
    for i, (subject, body) in enumerate([
            ("presence.notice.alice.copied.v1", notice(v=2)),
            ("presence.notice.alice.copied.v1", notice(sid="a b")),
            ("presence.notice.alice.copied.v1", notice(verdict="moved")),
            ("presence.notice.alice.copied.v1", b"not json"),
            ("presence.notice.alice.copied.v1", notice(exp=int(NOW) - 1))], 1):
        assert not deliver(f, i, subject, body)
    assert len(counted) == 5 and f.notices("alice") == []
    # not a notice subject: not read as one
    assert not deliver(f, 9, "presence.notice.alice.stolen.v1", notice())
    assert f.notices("alice") == []


def test_another_owners_notice_is_dropped_counted() -> None:
    counted: list[int] = []
    f = Fleet(count=lambda: counted.append(1))
    deliver(f, 1, "presence.notice.bob.copied.v1", notice())
    deliver(f, 2, "presence.notice.alice.copied.v1", notice(sid="b1b2c3d4-0000-4000-8000-000000000000"))
    assert [r["agent"] for r in f.notices("alice")] == ["agent-b"]
    assert len(counted) == 1
    assert f.notices("bob") == []  # dropped, not kept for someone else


def test_a_notice_expires_unconfirmed_and_goes_a_day_later() -> None:
    f = Fleet()
    deliver(f, 1, "presence.notice.alice.copied.v1", notice(exp=int(NOW + 60)))
    assert f.notices("alice")[0]["end"] == "live"
    deliver(f, 2, "presence.alice.agent-x", b'{"v":1,"status":"online"}', NOW + 120)
    assert f.notices("alice")[0]["end"] == "expired"
    deliver(f, 3, "presence.alice.agent-x", b'{"v":1,"status":"online"}', NOW + 60 + NOTICE_KEPT_SEC + 1)
    assert f.notices("alice") == []


def test_a_replayed_notice_is_one_row() -> None:
    f = Fleet()
    assert deliver(f, 1, "presence.notice.alice.copied.v1", notice())
    assert not deliver(f, 2, "presence.notice.alice.copied.v1", notice())
    assert len(f.notices("alice")) == 1
