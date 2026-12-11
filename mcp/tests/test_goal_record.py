"""RT-6.46: the goal record — the bus decodes one, an agent reads its home's, and the
`goal` tool writes through the bridge."""

import json

import pytest

from choirbus import nats_port, natsbus, server
from choirbus import requests as bridge_requests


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


class _GoalBus:
    """The port's bus as goal_write sees it: its name and the record its goals consumer holds."""

    def __init__(self, record=None):
        self.name, self.record = "agenta", record

    def goal_record(self, home):
        return self.record if home == "home" else None


def _nats_port(bus):
    p = object.__new__(nats_port.NatsPort)
    p._fatal, p._bus, p._homes = None, bus, ("home",)
    return p


def _bridge(monkeypatch, bus, *, deliver=True):
    """The bridge as it answers and stores (goal.go): the estimate's by/at its own, the empty
    optional fields gone, and the record's at in its answer."""
    at = "2026-11-29T10:00:00Z"

    def stored(g):
        # goal.go's tags: repo, start, steps omitempty; estimate a pointer (dropped only when
        # absent or null, an object kept with its percent, 0 when not sent); end omitempty.
        g = {k: v for k, v in g.items()
             if not (k in ("repo", "why", "start", "steps") and v in ("", [], None)) and not (k == "estimate" and v is None)}
        if "estimate" in g:
            est = {k: v for k, v in g["estimate"].items() if not (k == "end" and v == "")}
            g["estimate"] = {"percent": 0, **est, "by": bus.name, "at": at}
        if "steps" in g:
            g["steps"] = [{k: v for k, v in s.items() if not (k in ("weight", "who", "links") and v in ("", [], None, 0))}
                          for s in g["steps"]]
        return g

    async def request(_bus, kind, payload):
        assert kind == "goal"
        if deliver:
            bus.record = {"v": 1, "home": "home", "by": bus.name, "at": at,
                          "goals": [stored(g) for g in payload["goals"]]}
        return {"v": 1, "published": True, "at": at}
    monkeypatch.setattr(bridge_requests, "request", request)


_ESTIMATED = [{"id": "plan-b", "title": "Plan B", "repo": "", "state": "active",
               "estimate": {"percent": 40, "end": "", "by": "someone", "at": "2020-01-01T00:00:00Z"},
               "steps": [{"name": "gate 3", "state": "open", "weight": 0, "who": "", "links": []}]}]


@pytest.mark.asyncio
async def test_a_write_with_an_estimate_confirms(monkeypatch):
    """The bridge writes the estimate's by/at itself and drops empty fields: the read-back
    compares what it keeps, so the write confirms (RT-6.46 step 2)."""
    bus = _GoalBus()
    _bridge(monkeypatch, bus)
    out = await _nats_port(bus).goal_write("home", _ESTIMATED, confirm_sec=0.5)
    assert out == {"v": 1, "stored": True, "confirmed": True}


@pytest.mark.asyncio
async def test_an_empty_or_partial_estimate_confirms(monkeypatch):
    """Fable's delta read of cefd92d9: an estimate `{}` or one without `percent` is stored by the
    bridge with `percent: 0` (a pointer, no omitempty on percent); the read-back expects that."""
    for est in ({}, {"end": "2026-12-01"}):
        bus = _GoalBus()
        _bridge(monkeypatch, bus)
        goals = [{"id": "plan-b", "title": "Plan B", "state": "active", "estimate": est}]
        out = await _nats_port(bus).goal_write("home", goals, confirm_sec=0.5)
        assert out == {"v": 1, "stored": True, "confirmed": True}, est


@pytest.mark.asyncio
async def test_a_paused_goal_and_a_cleared_why_confirm(monkeypatch):
    """#785, cqv6's review of #790: a paused goal's why is stored as sent; setting it active again
    with the why cleared ("" or null) is stored without one (omitempty), and the read-back
    compares what the bridge keeps, so neither is reported as not arrived."""
    for goal in ({"state": "paused", "why": "waits for 0.116.0"}, {"state": "active", "why": ""},
                 {"state": "active", "why": None}):
        bus = _GoalBus()
        _bridge(monkeypatch, bus)
        goals = [{"id": "plan-b", "title": "Plan B", **goal}]
        out = await _nats_port(bus).goal_write("home", goals, confirm_sec=0.5)
        assert out == {"v": 1, "stored": True, "confirmed": True}, goal


@pytest.mark.asyncio
async def test_a_write_confirms_only_by_a_new_record(monkeypatch):
    """The session's own earlier record with the same goals is no proof: nothing new arrived."""
    bus = _GoalBus()
    _bridge(monkeypatch, bus)
    await _nats_port(bus).goal_write("home", _ESTIMATED, confirm_sec=0.5)
    _bridge(monkeypatch, bus, deliver=False)
    with pytest.raises(bridge_requests.RequestError, match="did not arrive"):
        await _nats_port(bus).goal_write("home", _ESTIMATED, confirm_sec=0.2)


@pytest.mark.asyncio
async def test_a_record_by_a_foreign_agent_is_marked_and_a_peer_is_not(port, monkeypatch):
    """RT-6.46 step 8: a record whose `by` is foreign gives a reader no task; the crown reads
    the mark to leave it unrepublished (step 7)."""
    port(_Port(record=_record()))

    async def foreign(_client, ids):
        return {"agent-a": "acme"} if "agent-a" in ids else {}
    monkeypatch.setattr(server.owners, "foreign", foreign)
    out = json.loads(await server.goal(action="read"))
    assert out["written_by_foreign"] == "acme" and "no task" in out["note"]
    assert out["record"]["by"] == "agent-a"

    async def peers(_client, ids):
        return {}
    monkeypatch.setattr(server.owners, "foreign", peers)
    out = json.loads(await server.goal(action="read"))
    assert "written_by_foreign" not in out
