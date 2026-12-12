"""The channel header's bus line (RT-6.6 step 7) with the home's ask mode
(RT-6.25) and its mandate (RT-6.26): only the crown holder's server writes it,
only when it changes (every change posts a system message), and nothing is
ever decided from it."""

import time

import pytest

from choirbus import askroute, lease, mandate, stall
from choirbus.client import post_of
from choirbus.model import Refused

from fakes import BOT, WORK, FakeChat

HUMAN = "h" * 26
SWITCH = "s" * 26
CROWN = "\U0001F451"
TODAY = "\U0001F68C agent bus · plain post → \U0001F451 routes it · @agent → that agent · " \
        "\U0001F64B = a question for you"
BUS_MARK = "\U0001F68C"  # the custom emoji's stand-in while it is missing
HUB_UNTIL = f"{CROWN} of ~hub until 2026-12-01 00:00Z"
DAY_MS = mandate.DAY_MS
END = 1_796_083_200_000  # 2026-12-01T00:00Z


def _line(mode: str = "direct", delegation: str = "none", mark: str = BUS_MARK, link: str = "") -> str:
    """The bus line since #541 (RT-6.6 step 7)."""
    words = f"[Choirbus enabled Channel]({link})" if link else "Choirbus enabled Channel"
    return f"{mark} {words}. Ask mode: {mode}, Delegation: {delegation}"


DIRECT = _line()
COORD = _line("coordinator")


def _old_bus(name: str = "agent-old", at: str = "22:40") -> str:
    """The bus part before 0.65.4: it named the holder and the time."""
    return (f"\U0001F68C agent bus · {CROWN} @{name} since {at}\n"
            "plain post → \U0001F451 routes it · @agent → that agent · \U0001F64B = a question for you")


class _Chat(FakeChat):
    """FakeChat that counts header reads and writes."""

    def __init__(self) -> None:
        super().__init__(trusted={HUMAN: "dembaca"}, names={HUMAN: "dembaca", BOT: "agent-me"},
                         agents={BOT})
        self.reads = 0
        self.writes: list[str] = []

    async def channel_header(self, channel_id: str) -> str:
        self.reads += 1
        return self.header

    async def set_channel_header(self, channel_id: str, header: str) -> None:
        self.writes.append(header)
        self.header = header


@pytest.fixture
def holder(monkeypatch):
    """This agent holds its home's crown (lease.crown_held)."""
    held = {"now": True}
    monkeypatch.setattr(lease, "crown_held", lambda uid: held["now"])
    return held


def _mandate(home: str = "hub", end_ms: int = END) -> None:
    """A mandate read for the home (RT-6.26 step 1), as mandate.refresh keeps it: the registrar's
    signed record, the only source with every plan B piece on (ADR-032)."""
    m = mandate.Mandate(post=f"registrar-{end_ms - 7 * DAY_MS}", home=home, home_id="g" * 26, by="dembaca",
                        by_id=HUMAN, at_ms=end_ms - 7 * DAY_MS, until_ms=end_ms, source=mandate.SIGNED)
    read = min(time.time(), end_ms / 1000 - 60)  # read just now, or a minute before an end that passed
    mandate._reads[WORK] = mandate._Read(m, "", at=read)
    mandate._fetched[WORK] = read


def _no_mandate() -> None:
    mandate._reads[WORK] = mandate._Read(None, "none pinned")
    mandate._fetched[WORK] = time.time()


def test_the_line_per_mode_and_mandate():
    """RT-6.6 step 7, RT-6.25, RT-6.26: both facts always shown, the mandate with
    its end (RT-6.26 step 3) or without one; the custom emoji or its stand-in;
    the words a link only when one is given."""
    assert lease.bus_line(custom=False) == DIRECT
    assert lease.bus_line() == _line(mark=":choirbus:")
    assert lease.bus_line(True, custom=False) == COORD
    assert lease.bus_line(mandate=("hub", END), custom=False) == _line(delegation=HUB_UNTIL)
    assert lease.bus_line(mandate=("hub", 0), custom=False) == _line(delegation=f"{CROWN} of ~hub")
    assert lease.bus_line(True, ("hub", END)) == _line("coordinator", HUB_UNTIL, ":choirbus:")
    link = "https://console.example.com/?group=home&open=work"
    assert lease.bus_line(link=link) == _line(mark=":choirbus:", link=link)


@pytest.mark.parametrize("old", [TODAY, _old_bus(), f"{TODAY} · asks → {CROWN} first",
                                 f"{TODAY} · tasks here from {CROWN} of ~hub ends 2026-11-20 00:00Z",
                                 f"{TODAY} · asks → {CROWN} first · tasks here from {CROWN} of ~x ends 2026-01-01 00:00Z",
                                 DIRECT, COORD, _line(mark=":choirbus:"),
                                 _line(link="https://console.example.com/?group=home&open=work"),
                                 f"{DIRECT}\n{TODAY}", f"{TODAY}\n\n{_line(mark=':choirbus:')}"])
def test_every_older_form_is_replaced_and_peoples_text_stays(old):
    """RT-6.6 step 7: the line before #541, the pre-0.65.4 form, a line with any
    suffix and the new line with either mark, with or without its link, are
    replaced where they stand; an old and a new line together become one; what
    people wrote before and after stays."""
    new = lease.bus_line(True, ("hub", END))
    assert lease.with_bus_header(f"Release on Fridays\n\n{old}\nmore notes", new) == (
        f"Release on Fridays\n\n{new}\nmore notes")
    assert lease.with_bus_header(f"Notes\n\n{new}", DIRECT) == f"Notes\n\n{DIRECT}"


def test_an_old_and_a_new_line_apart_become_one():
    """RT-6.6 step 7: an older holder added its line beside the new one (it does
    not know the new form); the next new writer removes both and writes one,
    where the first stood."""
    header = f"Notes\n\n{DIRECT}\n\nmiddle\n\n{TODAY} · asks → {CROWN} first\nend"
    assert lease.with_bus_header(header, COORD) == f"Notes\n\n{COORD}\n\nmiddle\nend"


def test_the_old_form_of_a_line_has_the_same_facts():
    """RT-6.6 step 7, one release: the line a bridge before #541 accepts, for the
    same facts; none for a line with a link or of another form."""
    assert lease.old_line_of(DIRECT) == TODAY
    assert lease.old_line_of(_line(mark=":choirbus:")) == TODAY
    assert lease.old_line_of(COORD) == f"{TODAY} · asks → {CROWN} first"
    assert lease.old_line_of(_line("coordinator", HUB_UNTIL)) == (
        f"{TODAY} · asks → {CROWN} first · tasks here from {CROWN} of ~hub ends 2026-12-01 00:00Z")
    assert lease.old_line_of(_line(delegation=f"{CROWN} of ~hub")) == f"{TODAY} · tasks here from {CROWN} of ~hub"
    assert lease.old_line_of(_line(link="https://console.example.com/")) is None
    assert lease.old_line_of(TODAY) is None
    for facts in [(False, None), (True, None), (False, ("hub", END)), (True, ("team-a_2", 0))]:
        assert lease.old_line_of(lease.bus_line(*facts)) == lease.old_bus_line(*facts)


def test_the_longest_line_stays_within_the_limit():
    """RT-6.6 step 7: past HEADER_MAX people's text is cut, never the bus part."""
    line = lease.bus_line(True, ("h" * 64, END), link="https://" + "c" * 60 + ".example.com/?group=home&open="
                          + "w" * 64)
    out = lease.with_bus_header("x" * 2000, line)
    assert len(out) == lease.HEADER_MAX and out.endswith(line) and "…\n\n" in out


async def test_an_upgrade_replaces_the_old_line_once(holder):
    """RT-6.6 step 7: a header with the line before #541 is replaced once by the
    new one; then nothing is read or written until the line changes."""
    c = _Chat()
    c.header = f"Notes\n\n{TODAY}"
    _no_mandate()
    await lease.header_tick(c, BOT)
    await lease.header_tick(c, BOT)
    assert c.writes == [f"Notes\n\n{DIRECT}"] and c.reads == 1


async def test_the_default_writes_nothing_when_the_header_has_it(holder):
    """RT-6.6 step 7: a header that has the line gets no write."""
    c = _Chat()
    c.header = f"Notes\n\n{DIRECT}"
    _no_mandate()
    await lease.header_tick(c, BOT)
    await lease.header_tick(c, BOT)
    assert c.writes == [] and c.reads == 1  # read once to compare, then not again


async def test_the_custom_emoji_is_looked_up_and_again_hourly(holder):
    """RT-6.6 step 7: the writer asks whether `:choirbus:` exists, once, then at most
    hourly, missing or found; meanwhile the bus symbol stands in. Found, it shows and
    the line is written; removed later, the next hourly look falls back to the bus
    symbol, never the literal shortcode."""
    c = _Chat()
    c.header = DIRECT
    _no_mandate()
    t = 1_800_000_000.0
    await lease.header_tick(c, BOT, now=t)
    await lease.header_tick(c, BOT, now=t + 600)
    assert c.emoji_asked == ["choirbus"] and c.writes == []
    c.emojis.add("choirbus")  # the operator uploads it
    await lease.header_tick(c, BOT, now=t + 3599)
    assert c.emoji_asked == ["choirbus"] and c.writes == []
    await lease.header_tick(c, BOT, now=t + 3600)
    assert c.emoji_asked == ["choirbus"] * 2 and c.writes == [_line(mark=":choirbus:")]
    await lease.header_tick(c, BOT, now=t + 7199)
    assert len(c.emoji_asked) == 2 and len(c.writes) == 1
    c.emojis.clear()  # someone removes it
    await lease.header_tick(c, BOT, now=t + 7200)
    assert len(c.emoji_asked) == 3 and c.writes[-1] == DIRECT and c.header == DIRECT


async def test_an_emoji_lookup_that_fails_counts_as_missing(holder, monkeypatch):
    """RT-6.6 step 7: a refusal, a 5xx or a failure of the lookup is a missing emoji."""
    c = _Chat()

    async def broken(name: str) -> bool:
        raise ConnectionError("reset")

    monkeypatch.setattr(c, "custom_emoji", broken)
    _no_mandate()
    await lease.header_tick(c, BOT)
    assert c.header == DIRECT


async def test_the_link_comes_from_the_console_address_of_this_server(holder, monkeypatch, caplog):
    """RT-6.6 step 7: on the direct path the words link to the console's Agents page
    with this home unfolded, from CB_SETTINGS_URL's origin; an address the rule
    refuses gives no link, logged once."""
    c = _Chat()
    _no_mandate()
    monkeypatch.setenv("CB_SETTINGS_URL", "https://Console.example.com/")
    await lease.header_tick(c, BOT)
    home = c.work_channel_name.lower()
    assert c.header == _line(link=f"https://console.example.com/?group=home&open={home}")
    monkeypatch.setenv("CB_SETTINGS_URL", "https://console.example.com/x)[evil](https://evil.example")
    with caplog.at_level("WARNING", logger="choirbus.lease"):
        await lease.header_tick(c, BOT)
        await lease.header_tick(c, BOT)
    assert c.header == DIRECT
    assert len([r for r in caplog.records if "CB_SETTINGS_URL" in r.getMessage()]) == 1


async def test_a_mode_change_on_the_heartbeat_writes_once(holder, monkeypatch):
    """RT-6.25 step 8 and RT-6.6 step 7: a changed mode (here MM_ASK_ROUTE, as
    a record read on the heartbeat would) makes the holder write the header
    once; an unchanged one reads nothing more."""
    c = _Chat()
    c.header = DIRECT
    _no_mandate()
    await lease.header_tick(c, BOT)
    monkeypatch.setenv("CB_ASK_ROUTE", "coordinator")
    for _ in range(3):
        await lease.header_tick(c, BOT)
    assert c.writes == [COORD] and c.reads == 2


async def test_a_non_holder_never_writes(holder, monkeypatch):
    """RT-6.6 step 7: only the home's crown holder writes the header."""
    holder["now"] = False
    c = _Chat()
    monkeypatch.setenv("CB_ASK_ROUTE", "coordinator")
    _mandate()
    await lease.header_tick(c, BOT)
    assert c.writes == [] and c.reads == 0


async def test_a_kept_switch_shows_at_once(holder):
    """RT-6.25 step 2 and RT-6.6 step 7: the holder's server that keeps a
    trusted human's switch writes the header right away; the header itself
    is never read for the mode."""
    c = _Chat()
    c.header = COORD  # says coordinator: decides nothing
    _no_mandate()
    assert (await askroute.mode(c, BOT))[0] == askroute.DIRECT
    await lease.header_tick(c, BOT)
    assert c.header == DIRECT
    switch = post_of({"id": SWITCH, "message": "ask-mode coordinator", "user_id": HUMAN,
                      "channel_id": WORK, "create_at": 1000})
    assert await askroute.observe(c, switch, BOT) is True
    assert c.writes == [DIRECT, COORD]


async def test_a_kept_switch_on_a_non_holder_writes_nothing(holder):
    """RT-6.6 step 7: a server without the crown keeps the switch, the header stays."""
    holder["now"] = False
    c = _Chat()
    switch = post_of({"id": SWITCH, "message": "ask-mode coordinator", "user_id": HUMAN,
                      "channel_id": WORK, "create_at": 1000})
    assert await askroute.observe(c, switch, BOT) is True
    assert c.writes == [] and c.reads == 0


async def test_a_mandate_shows_and_its_expiry_rewrites(holder):
    """RT-6.26 steps 1 and 3, RT-6.6 step 7: a mandate read for the home is
    shown with its end; once it expires the holder writes the line without it,
    once."""
    c = _Chat()
    c.header = f"Notes\n\n{DIRECT}"
    _mandate(end_ms=END)
    await lease.header_tick(c, BOT, now=END / 1000 - 60)
    assert c.header == f"Notes\n\n{_line(delegation=HUB_UNTIL)}"
    await lease.header_tick(c, BOT, now=END / 1000 - 30)
    assert len(c.writes) == 1
    await lease.header_tick(c, BOT, now=END / 1000 + 1)   # expired
    await lease.header_tick(c, BOT, now=END / 1000 + 60)
    assert c.header == f"Notes\n\n{DIRECT}" and len(c.writes) == 2


async def test_the_heartbeat_runs_the_check(holder, monkeypatch):
    """RT-6.6 step 7: stall.watch, the heartbeat's watch, re-checks the header."""
    c = _Chat()
    c.header = DIRECT
    _mandate(end_ms=int(time.time() * 1000) + DAY_MS)
    monkeypatch.setattr(lease, "_user_id", lambda client: _uid())
    await stall.watch(c)
    assert len(c.writes) == 1 and f"Delegation: {CROWN} of ~hub until " in c.header


async def _uid() -> str:
    return BOT


async def test_a_refused_header_is_tried_again_only_on_a_change(holder, monkeypatch):
    """RT-6.6 step 7: without permission (403) the write fails open, and the
    next heartbeats read nothing until the line changes."""
    c = _Chat()

    async def refused(channel_id: str, header: str) -> None:
        raise Refused("Mattermost refused the header change (403)", status=403)

    monkeypatch.setattr(c, "set_channel_header", refused)
    _no_mandate()
    await lease.header_tick(c, BOT)
    await lease.header_tick(c, BOT)
    assert c.reads == 1
    monkeypatch.setenv("CB_ASK_ROUTE", "coordinator")
    await lease.header_tick(c, BOT)
    assert c.reads == 2


@pytest.mark.parametrize("failure", [Refused("Mattermost refused the header change (502)", status=502),
                                     ConnectionError("reset")])
async def test_a_transient_failure_is_tried_again_at_the_next_heartbeat(holder, monkeypatch, failure):
    """RT-6.6 step 7: a 5xx or a network error is not remembered as done: the
    next heartbeat writes the line."""
    c = _Chat()
    real = c.set_channel_header
    fails = [failure]

    async def flaky(channel_id: str, header: str) -> None:
        if fails:
            raise fails.pop()
        await real(channel_id, header)

    monkeypatch.setattr(c, "set_channel_header", flaky)
    monkeypatch.setenv("CB_ASK_ROUTE", "coordinator")
    _no_mandate()
    await lease.header_tick(c, BOT)
    assert c.writes == []
    await lease.header_tick(c, BOT)
    assert c.writes == [COORD]
    await lease.header_tick(c, BOT)
    assert len(c.writes) == 1 and c.reads == 2  # done: no read again


async def test_a_change_without_the_crown_is_written_when_it_is_regained(holder, monkeypatch):
    """RT-6.6 step 7: the line changes while this server holds no crown; when
    the crown passes to it again, it writes the new line (_header)."""
    c = _Chat()
    c.header = DIRECT
    _no_mandate()
    await lease.header_tick(c, BOT)
    holder["now"] = False
    monkeypatch.setenv("CB_ASK_ROUTE", "coordinator")
    await lease.header_tick(c, BOT)
    assert c.writes == [] and c.reads == 1
    holder["now"] = True
    await lease._header(c, WORK, BOT)  # the crown passes to it (take_now)
    assert c.writes == [COORD]
