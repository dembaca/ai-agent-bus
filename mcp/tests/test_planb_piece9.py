"""RT-6.6 steps 1 and 7, RT-6.37 step 6, RT-6.38 step 3 (ADR-014 phase 5, plan B piece 9): in a
home over NATS with piece 9 on, and piece 2 (the roster from NATS) which it needs, the session
writes no status, no presence and no header to Mattermost. Its presence states the status
(`shown`) for the bridge to show under the agent's bridge bot (RT-6.44), the crown apart, which
the bridge sets by the claims; the bus line of the header goes to the bridge on
`<req>.header.<agent>`.

The switch is planb.on(9, channel), CB_PLANB_TEST="2,9" in a test. Unit tests on the fake bus of
test_nats_port.py; with CB_TEST_NATS=1 and CB_NATS_SERVER, tests against a real nats-server (the
rig of test_natsbus.py) for the presence and the header request.
"""

import asyncio
import json
import logging
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fakes import BOT, WORK, FakeBus, FakeRegistrar
from test_crown_nats import CROWN, HOME, NAME_A, NAME_ME, TAG, World, claimant
from test_natsbus import FakeLogin, Rig
from test_natsbus import until as wait_until

from choirbus import a2a, lease, natsbus, served
from choirbus.model import StatusMark
from choirbus.nats_port import NatsPort
from choirbus.natsbus import NatsBus, NatsSettings
from choirbus.requests import RequestError

WORKING = a2a.status_emoji(StatusMark.WORKING)
# the bus line over the bridge (#541): the custom emoji's mark, no link, direct, no delegation
NEW = lease.bus_line()
IDLE = a2a.status_emoji(StatusMark.IDLE)
BUS = a2a.status_emoji(StatusMark.BUS)


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> World:
    """test_crown_nats's world, with what piece 2's roster reads of the bus (piece 9 needs it):
    the home's member names, each name's card and the bridge's bot records."""
    wd = World()
    f = wd.fake
    monkeypatch.setattr(f, "member_names", lambda ch: sorted(n for c, n in f.members if c == ch), raising=False)
    monkeypatch.setattr(f, "card_of", lambda n: natsbus.PresenceCard(), raising=False)
    monkeypatch.setattr(f, "bot_record", lambda n: None, raising=False)
    await wd.prime()
    claimant(wd.fake, NAME_ME, 5, bot_id=BOT)
    return wd


def _no_mattermost_status(inner: FakeBus) -> list[str]:
    """Every status, presence and header call to Mattermost fails the test; returns the log."""
    calls: list[str] = []

    def forbid(name: str) -> Any:
        async def call(*_a: Any, **_kw: Any) -> Any:
            calls.append(name)
            raise AssertionError(f"plan B piece 9: Mattermost was called: {name}")
        return call

    for name in ("set_presence", "set_custom_status", "clear_custom_status", "channel_header",
                 "set_channel_header"):
        setattr(inner, name, forbid(name))
    return calls


class Header:
    """The port's request to the bridge for the header line (NatsPort.header_line)."""

    def __init__(self, answer: bool | BaseException = True,
                 refuse: Callable[[str], str | None] | None = None) -> None:
        self.answer = answer
        self.refuse = refuse  # the bridge's refusal of a line, as its error text
        self.sent: list[tuple[str, str]] = []

    async def __call__(self, home: str, line: str) -> bool:
        self.sent.append((home, line))
        why = self.refuse(line) if self.refuse else None
        if why:
            raise RequestError(why)
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


# --- the status ------------------------------------------------------------------------------------

async def test_with_the_switch_off_the_status_goes_to_mattermost_as_before(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CB_PLANB_TEST", raising=False)
    await lease.set_status(world.port, "working", "proj")  # type: ignore[arg-type]
    status = world.inner.status
    assert status is not None and status["emoji"] == WORKING
    assert status["text"] == f"working · proj · ⇄{TAG[NAME_ME]} · ~{HOME}"
    assert world.inner.presence[BOT] == "online"
    assert lease.presence_shown() is None  # the presence states nothing of it


async def test_with_pieces_2_and_9_on_nothing_of_the_status_goes_to_mattermost(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.6 step 1: the presence states the status the registrar's bot would have shown,
    without the link tag (the bridge marks its own bot) and without the crown."""
    monkeypatch.setenv("CB_PLANB_TEST", "2,9")
    calls = _no_mattermost_status(world.inner)
    before = world.inner.status
    await lease.set_status(world.port, "working", "proj")  # type: ignore[arg-type]
    shown = lease.presence_shown()
    assert shown is not None
    assert shown["home"] == HOME and shown["emoji"] == WORKING and shown["text"] == f"working · proj · ~{HOME}"
    assert "⇄" not in shown["text"] and shown["crown"] is False
    assert abs(shown["until"] - (time.time() + lease.lease_sec())) < 5
    await lease.set_status(world.port, "idle")  # type: ignore[arg-type]
    assert (lease.presence_shown() or {})["emoji"] == IDLE
    await lease.set_status(world.port, "offline")  # type: ignore[arg-type]
    assert lease.presence_shown() is None  # the bye says it
    assert calls == [] and world.inner.status is before


async def test_piece_9_without_piece_2_keeps_the_status_on_the_registrar_bot(
        world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """The registrar bot's status carries the link (RT-6.37) until piece 2 moves it: the old
    path, said once."""
    monkeypatch.setenv("CB_PLANB_TEST", "9")
    with caplog.at_level(logging.WARNING, logger="choirbus.lease"):
        await lease.set_status(world.port, "working", "proj")  # type: ignore[arg-type]
        await lease.set_status(world.port, "working", "proj")  # type: ignore[arg-type]
    assert world.inner.status is not None and f"⇄{TAG[NAME_ME]}" in world.inner.status["text"]
    assert lease.presence_shown() is None
    assert sum("piece 9 is on" in r.getMessage() for r in caplog.records) == 1


async def test_a_home_not_over_nats_keeps_its_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CB_PLANB_TEST", "2,9")
    inner = FakeBus(FakeRegistrar())
    inner.registrar.session = inner.registrar.info
    await lease.set_status(inner, "working", "proj")  # type: ignore[arg-type]
    assert inner.status is not None and inner.presence[BOT] == "online"
    assert not lease.status_mirrored(inner.work_channel_name) and lease.presence_shown() is None


async def test_the_crown_is_stated_apart_and_the_bridge_decides_it(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.38 step 3: the mirror's 👑 is `crown`, never the emoji or a `coordinator` head; the
    header line of the crown that passed goes to the bridge."""
    monkeypatch.setenv("CB_PLANB_TEST", "2,9")
    calls = _no_mattermost_status(world.inner)
    header = Header()
    world.port.header_line = header  # type: ignore[method-assign]
    world.fake.members.add((HOME, NAME_ME))
    await world.tick()
    # the roster is NATS's (piece 2): the own row by the NATS name, reachable without any
    # Mattermost status, so the mirror is armed with nothing written to Mattermost
    assert lease.nats_roster_on(HOME) and lease.roster_self(world.port, BOT) == NAME_ME  # type: ignore[arg-type]
    assert world.view().holder == NAME_ME and lease.crown_held(BOT)  # type: ignore[union-attr]
    shown = lease.presence_shown()
    assert shown is not None and shown["crown"] is True
    assert shown["emoji"] in natsbus.SHOWN_EMOJIS and shown["emoji"] != CROWN
    assert not shown["text"].startswith("coordinator") and shown["text"].endswith(f"~{HOME}")
    assert abs(shown["until"] - (time.time() + lease.crown_lease_sec())) < 5
    claims = len(world.fake.claimed_homes)
    await lease.nats_beat(world.port)  # type: ignore[arg-type]
    assert len(world.fake.claimed_homes) == claims and lease.crown_held(BOT)  # reachable: it keeps it
    await lease.set_status(world.port, "renew")  # type: ignore[arg-type]
    assert (lease.presence_shown() or {}).get("crown") is True
    assert header.sent and header.sent[0][0] == HOME
    assert header.sent[0][1] == lease.bus_line()
    claimant(world.fake, NAME_A, 1)  # another claim is lower: the view says not mine
    await lease.set_status(world.port, "renew")  # type: ignore[arg-type]
    assert (lease.presence_shown() or {}).get("crown") is False
    assert calls == []


async def test_a_change_sends_the_presence_at_once_and_a_renewal_waits(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CB_PLANB_TEST", "2,9")
    _no_mattermost_status(world.inner)
    early: list[int] = []
    world.fake.presence_soon = lambda: early.append(1)  # type: ignore[attr-defined]
    await lease.set_status(world.port, "working", "proj")  # type: ignore[arg-type]
    assert early == [1]
    await lease.set_status(world.port, "renew")  # type: ignore[arg-type]
    assert early == [1]  # only the expiry moved: the next heartbeat carries it
    await lease.set_status(world.port, "idle")  # type: ignore[arg-type]
    assert early == [1, 1]


async def test_a_switch_that_turns_off_states_nothing_at_the_next_presence(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CB_PLANB_TEST", "2,9")
    _no_mattermost_status(world.inner)
    await lease.set_status(world.port, "working", "proj")  # type: ignore[arg-type]
    assert lease.presence_shown() is not None
    monkeypatch.setenv("CB_PLANB_TEST", "2")
    assert lease.presence_shown() is None  # the way back: the registrar's bot shows it again


# --- the header line (RT-6.6 step 7) ---------------------------------------------------------------

async def test_the_header_line_goes_to_the_bridge_and_mattermost_is_not_read(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CB_PLANB_TEST", "2,9")
    calls = _no_mattermost_status(world.inner)
    header = Header()
    world.port.header_line = header  # type: ignore[method-assign]
    monkeypatch.setenv("CB_SETTINGS_URL", "https://console.example.com")
    await lease._header(world.port, WORK, BOT)  # type: ignore[arg-type]
    # the custom emoji's mark and no link: the bridge sets both from its own settings (#541)
    assert header.sent == [(HOME, NEW)] and lease._header_line[WORK] == NEW
    assert calls == [] and world.inner.emoji_asked == []


NOT_A_BUS_LINE = "not a bus line of the header (RT-6.6 step 7)"  # a bridge before #541


async def test_a_bridge_before_541_gets_the_old_form_once_per_change(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.6 step 7, one release: a bridge that refuses the new line as no bus line
    gets the old form for the same facts, once per change of the line."""
    monkeypatch.setenv("CB_PLANB_TEST", "2,9")
    _no_mattermost_status(world.inner)
    header = Header(refuse=lambda line: None if line.startswith(lease.OLD_BUS_HEADER) else NOT_A_BUS_LINE)
    world.port.header_line = header  # type: ignore[method-assign]
    monkeypatch.setattr(lease, "crown_held", lambda uid: True)
    await lease.header_tick(world.port, BOT)  # type: ignore[arg-type]
    await lease.header_tick(world.port, BOT)  # type: ignore[arg-type]
    assert header.sent == [(HOME, NEW), (HOME, lease.OLD_BUS_HEADER)] and lease._header_line[WORK] == NEW
    coord = lease.bus_line(True)
    await lease._header(world.port, WORK, BOT, coord)  # type: ignore[arg-type]
    assert header.sent[2:] == [(HOME, coord), (HOME, lease.old_bus_line(True))]
    assert lease._header_line[WORK] == coord


async def test_an_unchanged_line_goes_to_the_bridge_again_at_most_hourly(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.6 step 7: over the bridge the line is the same whatever the emoji, so the
    holder's server sends it again at most hourly though unchanged; the bridge puts in
    its own mark and link and writes only when the header changes. Not to a bridge
    before #541 (it took only the old form)."""
    monkeypatch.setenv("CB_PLANB_TEST", "2,9")
    _no_mattermost_status(world.inner)
    header = Header()
    world.port.header_line = header  # type: ignore[method-assign]
    monkeypatch.setattr(lease, "crown_held", lambda uid: True)
    t = 1_800_000_000.0
    for at in (t, t + 600, t + 3599):
        await lease.header_tick(world.port, BOT, now=at)  # type: ignore[arg-type]
    assert header.sent == [(HOME, NEW)]
    await lease.header_tick(world.port, BOT, now=t + 3600)  # type: ignore[arg-type]
    await lease.header_tick(world.port, BOT, now=t + 4000)  # type: ignore[arg-type]
    assert header.sent == [(HOME, NEW)] * 2
    header.refuse = lambda line: None if line.startswith(lease.OLD_BUS_HEADER) else NOT_A_BUS_LINE
    await lease.header_tick(world.port, BOT, now=t + 7200)  # type: ignore[arg-type]
    assert header.sent[2:] == [(HOME, NEW), (HOME, lease.OLD_BUS_HEADER)]
    for at in (t + 10_800, t + 20_000):
        await lease.header_tick(world.port, BOT, now=at)  # type: ignore[arg-type]
    assert len(header.sent) == 4  # an old bridge: no hourly resend


async def test_a_bridge_that_refuses_both_forms_is_logged_once_and_left(
        world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """RT-6.6 step 7: both forms refused as no bus line: logged once, nothing more is
    sent until the line changes."""
    monkeypatch.setenv("CB_PLANB_TEST", "2,9")
    _no_mattermost_status(world.inner)
    header = Header(refuse=lambda line: NOT_A_BUS_LINE)
    world.port.header_line = header  # type: ignore[method-assign]
    monkeypatch.setattr(lease, "crown_held", lambda uid: True)
    with caplog.at_level("WARNING", logger="choirbus.lease"):
        for _ in range(3):
            await lease.header_tick(world.port, BOT)  # type: ignore[arg-type]
        await lease._header(world.port, WORK, BOT, lease.bus_line(True))  # type: ignore[arg-type]
    assert len(header.sent) == 4 and lease._header_line[WORK] == lease.bus_line(True)
    assert len([r for r in caplog.records if "both forms" in r.getMessage()]) == 1


async def test_a_refused_header_line_is_tried_again(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The bridge refuses a line from an agent the claims do not crown, or does not answer:
    nothing is recorded, the next heartbeat tries again."""
    monkeypatch.setenv("CB_PLANB_TEST", "2,9")
    _no_mattermost_status(world.inner)
    header = Header(RequestError("not the crown holder of ~home by the claims"))
    world.port.header_line = header  # type: ignore[method-assign]
    await lease._header(world.port, WORK, BOT)  # type: ignore[arg-type]
    assert WORK not in lease._header_line and len(header.sent) == 1  # no old form for this refusal
    header.answer = False  # the header had the line already
    await lease._header(world.port, WORK, BOT)  # type: ignore[arg-type]
    assert len(header.sent) == 2 and lease._header_line[WORK] == NEW


async def test_with_the_switch_off_the_header_is_written_to_mattermost(
        world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CB_PLANB_TEST", raising=False)
    header = Header()
    world.port.header_line = header  # type: ignore[method-assign]
    world.inner.header = "what people wrote"
    await lease._header(world.port, WORK, BOT)  # type: ignore[arg-type]
    assert world.inner.header == f"what people wrote\n\n{lease.bus_line(custom=False)}" and header.sent == []


# The lines and headers the bridge's header writer is checked against too (its Go test reads
# the same file): the two sides of the bus line cannot drift apart.
BUS_LINES = (Path(__file__).resolve().parents[2] / "services" / "bridge" / "internal" / "header"
             / "testdata" / "bus_lines.json")


def test_the_bus_lines_the_bridge_checks_are_the_ones_this_server_writes() -> None:
    vector = json.loads(BUS_LINES.read_text(encoding="utf-8"))
    assert vector["bus_header"] == lease.OLD_BUS_HEADER
    assert lease.OLD_BUS_HEADER == ("\U0001f68c agent bus · plain post → \U0001f451 routes it · @agent → that agent"
                                " · \U0001f64b = a question for you")
    for case in vector["lines"]:
        mandate = tuple(case["mandate"]) if case["mandate"] else None
        assert lease.old_bus_line(case["asks_first"], mandate) == case["line"]
    for case in vector["headers"]:
        assert lease.with_bus_header(case["header"], case["bus"]) == case["want"]


CHOIRBUS_LINES = BUS_LINES.with_name("choirbus_lines.json")
CONSOLE_URLS = BUS_LINES.with_name("console_urls.json")


def _mandate_of(case: dict[str, Any]) -> tuple[str, int] | None:
    return (case["mandate"][0], case["mandate"][1]) if case["mandate"] else None


def test_the_lines_since_541_are_the_ones_the_bridge_writes() -> None:
    """RT-6.6 step 7 (#541): the bridge's Go test reads the same file. The lines this
    server sends without a link, the lines with a link the bridge writes for the same
    facts from its own console address (and this server on the direct path), and the
    headers, alike on both sides."""
    vector = json.loads(CHOIRBUS_LINES.read_text(encoding="utf-8"))
    assert vector["lines"] and len(vector["linked"]) == len(vector["lines"]) and vector["headers"]
    for case in vector["lines"]:
        assert lease.bus_line(case["coordinator"], _mandate_of(case), custom=case["custom"]) == case["line"]
    for case in vector["linked"]:
        origin = served.console_origin(case["console"])
        assert origin is not None
        link = served.console_link(origin, case["home"])
        assert lease.bus_line(case["coordinator"], _mandate_of(case), custom=case["custom"], link=link) == case["line"]
    for case in vector["headers"]:
        assert lease.with_bus_header(case["header"], case["bus"]) == case["want"]


def test_the_console_address_rule_is_the_bridges() -> None:
    """RT-6.6 step 7 (#541): served.console_origin and the bridge's netloc.ConsoleOrigin
    give the same origin, or refuse, for every address of the shared file."""
    cases = json.loads(CONSOLE_URLS.read_text(encoding="utf-8"))["cases"]
    assert len(cases) >= 40
    for case in cases:
        assert served.console_origin(case["in"]) == case["want"], case["why"]


# --- the writers of 0.108.0 and 0.109.0 beside the line since #541 (RT-6.6 step 7) ----------------

# Their bus part as they find it, the same in both tags (lease.py's HEADER_MARK, HEADER_RULE and
# _BUS_PART): pinned here, and checked against the tags where the checkout has them.
OLDER_SOURCE = (
    'HEADER_MARK = f"{a2a.symbol(Mark.HEADER)} agent bus"\n'
    'HEADER_RULE = (f"plain post → {a2a.symbol(Mark.CROWN)} routes it · @agent → that agent · "\n'
    '_BUS_PART = re.compile(rf"\\n*{re.escape(HEADER_MARK)}[^\\n]*(?:\\n{re.escape(HEADER_RULE[:12])}[^\\n]*)?")\n'
)
OLDER_PART = re.compile(rf"\n*{re.escape(lease.OLD_HEADER_MARK)}[^\n]*(?:\n{re.escape(lease.OLD_HEADER_RULE[:12])}[^\n]*)?")


def _older_with_bus_header(header: str, bus: str) -> str:
    """lease.with_bus_header of 0.108.0 and 0.109.0, with their _BUS_PART."""
    m = OLDER_PART.search(header)
    before, after = (header[:m.start()], header[m.end():]) if m else (header, "")
    before = before.rstrip()
    before = lease._cut(before, lease.HEADER_MAX - len(bus) - len(after) - 2)
    sep = "\n\n" if before else ""
    after = lease._cut(after, lease.HEADER_MAX - len(before) - len(sep) - len(bus))
    return (before + sep + bus + after)[:lease.HEADER_MAX]


@pytest.mark.parametrize("tag", ["v0.108.0", "v0.109.0"])
def test_the_pinned_older_bus_part_is_the_tags(tag: str) -> None:
    root = Path(__file__).resolve().parents[2]
    # The tags are from before the rename to Choirbus (#356): the package's old path.
    got = subprocess.run(["git", "-C", str(root), "show", f"{tag}:mcp/src/mattermost_ai_agent_bus/lease.py"],  # the old name, on purpose
                         capture_output=True, text=True, check=False)
    if got.returncode != 0:
        pytest.skip(f"{tag} is not in this checkout: the pinned copy stands")
    lines = [ln + "\n" for ln in got.stdout.splitlines()
             if ln.startswith(("HEADER_MARK = ", "HEADER_RULE = ", "_BUS_PART = "))]
    assert "".join(lines) == OLDER_SOURCE
    assert re.escape(lease.OLD_HEADER_MARK) in OLDER_PART.pattern


def test_an_older_holder_adds_its_line_and_the_next_new_one_removes_both() -> None:
    """RT-6.6 step 7, the mixed versions: a holder of 0.108.0 or 0.109.0 does not find the
    new line (its _BUS_PART knows only the old mark), so it adds its old line beside it;
    the next holder of this version removes both and writes one."""
    for new in (lease.bus_line(), lease.bus_line(custom=False),
                lease.bus_line(True, ("hub", 0), link="https://console.example.com/?group=home&open=home")):
        header = f"Notes\n\n{new}"
        older = _older_with_bus_header(header, lease.old_bus_line(True))
        assert older == f"Notes\n\n{new}\n\n{lease.old_bus_line(True)}"
        assert _older_with_bus_header(older, lease.OLD_BUS_HEADER) == f"Notes\n\n{new}\n\n{lease.OLD_BUS_HEADER}"
        assert lease.with_bus_header(older, lease.bus_line()) == f"Notes\n\n{lease.bus_line()}"


# --- the presence body (RT-6.37 step 6) ------------------------------------------------------------

def test_shown_is_bounded_as_the_bridge_reads_it() -> None:
    until = int(time.time()) + 600
    ok = {"home": "home", "emoji": WORKING, "text": "working · proj · ~home", "until": until}
    assert natsbus.clean_shown(ok) == ok
    assert natsbus.clean_shown(ok | {"crown": True}) == ok | {"crown": True}
    assert natsbus.clean_shown(ok | {"crown": "yes"}) == ok  # only True states the crown
    assert natsbus.clean_shown(ok | {"emoji": CROWN}) is None  # the crown is the bridge's
    assert natsbus.clean_shown(ok | {"emoji": "smile"}) is None
    assert natsbus.clean_shown({k: v for k, v in ok.items() if k != "home"}) is None  # shown for no home
    assert natsbus.clean_shown(ok | {"home": "Home"}) is None
    assert natsbus.clean_shown(ok | {"home": "a.b"}) is None
    assert natsbus.clean_shown(ok | {"until": True}) is None
    assert natsbus.clean_shown(ok | {"until": float(until)}) is None
    assert natsbus.clean_shown(ok | {"until": 1}) is None
    assert natsbus.clean_shown(ok | {"text": ""}) is None
    assert natsbus.clean_shown(ok | {"text": 5}) is None
    assert natsbus.clean_shown(ok | {"text": "a\nb\x00c"}) == ok | {"text": "a b c"}
    assert len((natsbus.clean_shown(ok | {"text": "x" * 300}) or {})["text"]) == natsbus.SHOWN_TEXT_MAX
    # the states' emoji are the status's own (lease writes them)
    assert natsbus.SHOWN_EMOJIS == {WORKING, IDLE, BUS, a2a.status_emoji(StatusMark.LISTENING)}


def test_the_presence_states_shown_only_when_given() -> None:
    plain = natsbus.encode_presence("online", BOT, "agent-me")
    assert "shown" not in json.loads(plain)
    assert natsbus.encode_presence("online", BOT, "agent-me", shown=None) == plain
    until = int(time.time()) + 600
    body = json.loads(natsbus.encode_presence("online", BOT, "agent-me",
                                              shown={"home": "home", "emoji": IDLE, "text": "idle", "until": until}))
    assert body["shown"] == {"home": "home", "emoji": IDLE, "text": "idle", "until": until}
    bad = json.loads(natsbus.encode_presence("online", shown={"home": "home", "emoji": CROWN, "text": "x",
                                                              "until": until}))
    assert "shown" not in bad and bad["status"] == "online"


def test_a_failing_shown_source_states_none_and_the_presence_still_goes() -> None:
    bus = NatsBus(NatsSettings(servers=("nats://127.0.0.1:1",), home="home"), FakeLogin(), "alice",
                  lambda _e: None)
    assert "shown" not in json.loads(bus._presence_body("online"))

    def broken() -> dict[str, Any]:
        raise RuntimeError("no")

    bus.shown_source = broken
    assert json.loads(bus._presence_body("online"))["status"] == "online"
    until = int(time.time()) + 60
    bus.shown_source = lambda: {"home": "home", "emoji": BUS, "text": "on the bus", "until": until, "crown": True}
    assert json.loads(bus._presence_body("online"))["shown"]["crown"] is True


# --- against a real nats-server ----------------------------------------------------------------------

async def test_an_early_presence_carries_the_shown_status(rig: Rig) -> None:
    """presence_soon sends the presence now, not after the heartbeat (120 s here)."""
    bus, _ = await rig.agent("alice", bus_kw={"heartbeat_sec": 120})
    got: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def seen(msg: Any) -> None:
        got.put_nowait(json.loads(msg.data))

    sub = await rig.admin.subscribe(f"presence.*.{bus.name}", cb=seen)
    await rig.admin.flush()
    # Ready first: connected and the presence replay read (its own echo came back), so the
    # start-up is over before the early presence is asked for; a deadline, never a sleep.
    await wait_until(lambda: bus.connected and bus.synced, 10, "the bus connected and synced")
    try:
        until = int(time.time()) + 600
        bus.shown_source = lambda: {"home": "home", "emoji": WORKING, "text": "working · ~home", "until": until}
        want = {"home": "home", "emoji": WORKING, "text": "working · ~home", "until": until}
        # Far below the 120 s heartbeat: what comes is the early presence, not the next beat.
        # #649: a start-up presence still in flight is skipped by its content, and the ask is
        # repeated each PRESENCE_SOON_SEC + 1 s, since one that lands while a slow runner
        # reconnects is consumed without a send (_heartbeat publishes only while connected).
        end = time.monotonic() + 15
        body: dict[str, Any] = {}
        while body.get("shown") != want:
            left = end - time.monotonic()
            assert left > 0, f"no early presence with the shown status within 15 s: {body}"
            bus.presence_soon()
            try:
                body = await asyncio.wait_for(got.get(), min(left, natsbus.PRESENCE_SOON_SEC + 1))
            except asyncio.TimeoutError:
                continue
        assert body["status"] == "online" and body["shown"] == want
    finally:
        await sub.unsubscribe()


async def test_an_early_presence_kept_across_an_outage_goes_out_once_on_the_reconnect(rig: Rig) -> None:
    """#699 (7jy3's review): a status change asked for while the bus is not connected is kept, and
    the reconnect's own presence states it: one presence comes, not that one and the kept one."""
    bus, _ = await rig.agent("alice", bus_kw={"heartbeat_sec": 120})
    got: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def seen(msg: Any) -> None:
        got.put_nowait(json.loads(msg.data))

    sub = await rig.admin.subscribe(f"presence.*.{bus.name}", cb=seen)
    await rig.admin.flush()
    await wait_until(lambda: bus.connected and bus.synced, 10, "the bus connected and synced")
    try:
        old = bus._nc
        bus._connected = False  # the outage, as the connection's lost callback marks it
        until = int(time.time()) + 600
        bus.shown_source = lambda: {"home": "home", "emoji": WORKING, "text": "working · ~home", "until": until}
        bus.presence_soon()
        await asyncio.sleep(3 * natsbus.PRESENCE_RETRY_SEC)  # kept: nothing goes out meanwhile
        while not got.empty():
            got.get_nowait()
        await bus._open()  # the reconnect: its own presence states the changed status
        if old is not None:
            await old.close()
        await asyncio.sleep(2 * natsbus.PRESENCE_RETRY_SEC + 0.5)
        bodies = []
        while not got.empty():
            bodies.append(got.get_nowait())
        shown = [b for b in bodies if b.get("shown", {}).get("until") == until]
        assert len(shown) == 1, bodies
    finally:
        await sub.unsubscribe()


async def test_the_header_line_is_a_request_to_the_bridge(rig: Rig) -> None:
    """`<req>.header.<agent>`, answered on deliver.<agent>.req.<request id>; an error answer
    raises, so the line is tried again."""
    bus, _ = await rig.agent("alice")
    port = NatsPort(FakeBus(FakeRegistrar()), NatsSettings(servers=(rig.url,), home="home"),  # type: ignore[arg-type]
                    ("home",))
    port.use_bus(bus)
    asked: list[tuple[str, dict[str, Any]]] = []
    refuse = [False]

    async def bridge(msg: Any) -> None:
        body = json.loads(msg.data)
        asked.append((msg.subject, body))
        answer: dict[str, Any] = {"v": 1, "request": body["request"], "kind": body["kind"]}
        if refuse[0]:
            answer["error"] = "not the crown holder of ~home by the claims"
        else:
            answer["result"] = {"v": 1, "changed": True}
        await rig.admin.publish(f"deliver.{bus.name}.req.{body['request']}", json.dumps(answer).encode())

    sub = await rig.admin.subscribe("req.>", cb=bridge)
    await rig.admin.flush()
    try:
        assert await port.header_line("home", NEW) is True
        refuse[0] = True
        with pytest.raises(RequestError, match="crown holder"):
            await port.header_line("home", NEW)
    finally:
        await sub.unsubscribe()
    subject, body = asked[0]
    assert subject == f"req.header.{bus.name}" and body["kind"] == "header"
    assert body["payload"] == {"channel": "home", "line": NEW}
