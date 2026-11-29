"""RT-6.46: the goal record — the bus decodes one, an agent reads its home's, and the
`goal` tool writes through the bridge."""

import json

import pytest

from mattermost_ai_agent_bus import natsbus, server


def _record(home="home", percent=40):
    return {"v": 1, "home": home, "by": "agent-a", "at": "2026-11-28T23:00:00Z",
            "goals": [{"id": "plan-b", "title": "Plan B", "state": "active",
                       "estimate": {"percent": percent, "by": "agent-a", "at": "2026-11-28T22:00:00Z"},
                       "steps": [{"name": "gate 3", "state": "in-progress",
                                  "links": ["https://github.com/dembaca/ai-agent-bus/pull/329"]}]}]}


def test_decode_goal():
    """A record the bus stored reads; anything else is no record, never half of one."""
    assert natsbus.decode_goal(json.dumps(_record()).encode())["home"] == "home"
    for bad in (b"no json", b"[]", b'{"v":2}', json.dumps({**_record(), "home": "Bad Home"}).encode(),
                json.dumps({"v": 1, "home": "home", "goals": []}).encode(),
                json.dumps({"v": 1, "home": "home", "by": "a", "at": "t", "goals": [{"id": 1}]}).encode()):
        with pytest.raises(natsbus.MessageError):
            natsbus.decode_goal(bad)


class _Msg:
    def __init__(self, data, reply):
        self.data, self.reply = data, reply


def _bus():
    bus = object.__new__(natsbus.NatsBus)
    bus._name = "agenta"
    bus._goal = {}
    return bus


def _ack(seq, consumer="agenta_goals"):
    return f"$JS.ACK.GOALS.{consumer}.1.{seq}.1.1700000000000000000.0"


@pytest.mark.asyncio
async def test_the_newest_goal_record_wins_per_home():
    """Last per subject on the bus: the newer record of a home replaces the older, another
    home's stays, and a consumer's replay (a lower sequence) replaces nothing."""
    bus = _bus()
    await bus._on_goal_msg(_Msg(json.dumps(_record(percent=40)).encode(), _ack(5)))
    assert bus.goal_record("home")["goals"][0]["estimate"]["percent"] == 40
    await bus._on_goal_msg(_Msg(json.dumps(_record(percent=70)).encode(), _ack(6)))
    assert bus.goal_record("home")["goals"][0]["estimate"]["percent"] == 70
    await bus._on_goal_msg(_Msg(json.dumps(_record(percent=1)).encode(), _ack(4)))
    assert bus.goal_record("home")["goals"][0]["estimate"]["percent"] == 70
    await bus._on_goal_msg(_Msg(json.dumps(_record(home="other")).encode(), _ack(1)))
    assert bus.goal_record("other")["home"] == "other"
    assert bus.goal_record("home")["home"] == "home"
    assert bus.goal_record("nowhere") is None
    # A record without this consumer's metadata, or one that does not decode, changes nothing.
    await bus._on_goal_msg(_Msg(json.dumps(_record(percent=2)).encode(), "$JS.ACK.PRESENCE.agenta_presence.1.9.1.1.0"))
    await bus._on_goal_msg(_Msg(b"{", _ack(9)))
    assert bus.goal_record("home")["goals"][0]["estimate"]["percent"] == 70


class _Port:
    """A NATS home's port, as the tool sees it: the home's name, its record, the bridge."""

    def __init__(self, record=None, answer=None, exc=None):
        self.record, self.answer, self.exc = record, answer, exc
        self.written = None

    def nats_home(self):
        return "home"

    def goal_record(self, home):
        return self.record if home == "home" else None

    async def goal_write(self, home, goals):
        self.written = (home, goals)
        if self.exc is not None:
            raise self.exc
        return self.answer or {"v": 1, "stored": True}


@pytest.fixture
def port(monkeypatch):
    # The crown check reads the session's own key and its crown lease; a real one
    # needs a bot (or a NATS name) and a lease file, neither of which this test has.
    async def key(_client):
        return "k" * 26
    monkeypatch.setattr(server.identity, "self_key", key)
    monkeypatch.setattr(server.lease, "crown_held", lambda uid: True)

    def use(p):
        monkeypatch.setattr(server, "_get_client", lambda: p)
        return p
    return use


@pytest.mark.asyncio
async def test_read_gives_the_record_of_the_session_home(port):
    p = port(_Port(record=_record()))
    out = json.loads(await server.goal(action="read"))
    assert out["home"] == "home" and out["record"]["goals"][0]["id"] == "plan-b"
    # A home that is not this port's, or one without a record: no record, never 0 %.
    out = json.loads(await server.goal(action="read", home="elsewhere"))
    assert out["record"] is None
    assert p.written is None


@pytest.mark.asyncio
async def test_write_goes_through_the_bridge(port):
    p = port(_Port())
    goals = [{"id": "plan-b", "title": "Plan B", "state": "active"}]
    out = json.loads(await server.goal(action="write", goals=goals))
    assert out["stored"] is True and p.written == ("home", goals)


@pytest.mark.asyncio
async def test_a_write_needs_the_crown(port, monkeypatch):
    """The tool refuses before it asks the bridge when this session holds no crown of that
    home; the bridge stays the authority for the rest (RT-6.46 step 2)."""
    p = port(_Port())
    monkeypatch.setattr(server.lease, "crown_held", lambda uid: False)
    out = json.loads(await server.goal(action="write", goals=[{"id": "x", "title": "x", "state": "active"}]))
    assert "only the crown holder" in out["refused"] and p.written is None


@pytest.mark.asyncio
async def test_refusals(port):
    """No goals, another action, a refused write, no NATS home: each says so, and nothing
    is written that the bridge did not answer for."""
    p = port(_Port())
    for call in ({"action": "write", "goals": []}, {"action": "delete"}, {"action": "write"}):
        out = json.loads(await server.goal(**call))
        assert out.get("refused") and p.written is None
    p = port(_Port(exc=RuntimeError("not the crown holder of ~home by the claims")))
    out = json.loads(await server.goal(action="write", goals=[{"id": "x", "title": "x", "state": "active"}]))
    assert "not the crown holder" in out["refused"]
    # A session on Mattermost: no record somewhere else, and the bus is not asked.
    class Plain:
        def work_channel_name(self):
            return "chat"
    port(Plain())
    out = json.loads(await server.goal(action="read"))
    assert "needs a home over NATS" in out["refused"]
