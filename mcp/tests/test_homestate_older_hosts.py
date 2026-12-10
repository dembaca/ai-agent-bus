"""The agent's home state record across host versions (RT-6.50 step 8): what the login service
writes on `<presence>.homestate.<agent>.v1`, read by today's host and dropped by the hosts of
0.108.0, 0.109.0, 0.111.0 and 0.112.0 with their own code.

The fixture `testdata/login_records/home_state.json` is what the Go writer emits (its test in
`services/auth/internal/callout` compares it, `-update-login-records` rewrites it). An older
host gets the record too, since the login service makes every host's presence consumer and adds
the subject to its filters; its own `_on_presence_msg`, loaded from the release tag
(older_hosts.py), must drop it as a subject it does not know, with nothing else changed. Without
the tags PROVEN (the fixture's digest) stands in: the older hosts' code never changes, so the
proof holds while the fixture does, and CI fails once it changed until the rows run again with
the tags.
"""

from __future__ import annotations

import asyncio
import json
import logging
from types import ModuleType

import pytest
from older_hosts import OLDER_HOSTS, RENAMED_HOSTS, TESTDATA, check_proven, file_digest, older
from test_natsbus import FakeLogin, FakeMsg

from choirbus import natsbus

TEST = "mcp/tests/test_homestate_older_hosts.py"
FIXTURE = TESTDATA / "login_records" / "home_state.json"
AGENT = "q7k2m9x4p3r5t6v2w3y4z5a6b"  # the fixture's agent, the Go test's
NOW = 1_800_000_000  # 2027-01-15T08:00:00Z, the fixture's iat
PROVEN = {"login_records/home_state.json": "9b152bb9052e8d8005f7d866ede20d065e3c625dd61a11dcbdbe6b74263aead7"}


def _digests() -> dict[str, str]:
    return {"login_records/home_state.json": file_digest(FIXTURE)}


def _body(name: str) -> bytes:
    """The fixture's record, its agent the bus's own name (the reader checks it)."""
    rec = json.loads(FIXTURE.read_text(encoding="utf-8"))
    rec["agent"] = name
    return json.dumps(rec, separators=(",", ":")).encode()


def test_today_reads_the_fixture() -> None:
    homes, exp = natsbus.decode_home_state(FIXTURE.read_bytes(), AGENT)
    assert exp == NOW + 900
    assert [(h.channel, h.state, h.by, h.why) for h in homes] == [
        ("home", "halted", "owner", "maintenance until noon"), ("old", "retired", "admin", "")]


@pytest.mark.parametrize("host", (*OLDER_HOSTS, *RENAMED_HOSTS))
def test_an_older_host_drops_the_record(host: str, monkeypatch: pytest.MonkeyPatch,
                                        caplog: pytest.LogCaptureFixture) -> None:
    mods, from_tag = older(host, {"natsbus": natsbus}, PROVEN, _digests, monkeypatch, TEST)
    if not from_tag:  # proven with the tags while the fixture is as it was
        return
    old: ModuleType = mods["natsbus"]
    bus = old.NatsBus(old.NatsSettings(servers=("nats://127.0.0.1:1",), home="home"), FakeLogin(), "alice",
                      lambda e: None)
    before = {k: v for k, v in vars(bus).items() if k.startswith("_chan") or k.startswith("_members")}
    reply = f"$JS.ACK.PRESENCE.{bus.name}_presence.1.5.5.{NOW * 10**9}.0"
    with caplog.at_level(logging.WARNING):
        asyncio.run(bus._on_presence_msg(FakeMsg(f"presence.homestate.{bus.name}.v1", reply, _body(bus.name))))
    assert any("unexpected subject" in r.getMessage() for r in caplog.records), caplog.text
    assert {k: v for k, v in vars(bus).items() if k in before} == before
    check_proven(from_tag, _digests, PROVEN)
