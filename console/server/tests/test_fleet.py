"""The fleet reader: subject shapes, ordering by the server's clock,
freshness, the crown rule (RT-6.38) and the wire cards — each fed with
synthetic JetStream ack metadata, exactly the deliveries a live consumer
would make, so no server is needed (the live ones are test_nats_live).
"""
from __future__ import annotations

import json

import pytest

from choirbus.natsbus import (
    MAX_AGE_SEC, NAME_HASH_LEN, PRESENCE_FRESH_SEC, PresenceCard, encode_presence,
)
from console_server.fleet import LAST_POST_SKEW_SEC, Fleet, last_post_at, short_name


@pytest.fixture(autouse=True)
def _demo_prefix(monkeypatch):
    """The made-up bot prefix these tests' names carry, as CB_CONSOLE_NAME_PREFIXES would set it."""
    from console_server import fleet

    monkeypatch.setattr(fleet, "_name_prefixes", ("agent-demo-",))


def ack(stream: str, consumer: str, sseq: int, cseq: int, ts: float,
        pending: int = 0) -> str:
    return f"$JS.ACK.{stream}.{consumer}.{sseq}.{sseq}.{cseq}.{int(ts * 1e9)}.{pending}"


def presence(agent: str, owner: str = "dion", status: str = "online",
             bot: str = "") -> tuple[str, bytes]:
    return f"presence.{owner}.{agent}", encode_presence(status, bot)


def presence_with(agent: str, card: PresenceCard, owner: str = "dion") -> tuple[str, bytes]:
    """The presence an MCP server with the card's data sends (RT-6.37)."""
    return f"presence.{owner}.{agent}", encode_presence("online", "", "", card)


def atestation(agent: str, owner: str, trusted: list[tuple[str, str]],
               exp: float) -> tuple[str, bytes]:
    body = {"v": 1, "agent": agent,
            "owner": {"anchor": owner, "name": owner},
            "trusted": [{"anchor": a, "name": n} for a, n in trusted],
            "cut": False, "iat": 1, "exp": int(exp)}
    return f"presence.attest.{agent}.v1", json.dumps(body).encode()


def feed(f: Fleet, *rows: tuple[str, bytes, str]) -> None:
    for subject, data, reply in rows:
        f.on_delivery(subject, data, reply, "PRESENCE", "console")


def test_presence_and_freshness_by_the_servers_clock() -> None:
    f = Fleet()
    subject, data = presence("agent-a", "dion", "online")
    assert f.on_delivery(subject, data, ack("PRESENCE", "console", 1, 1, 1000.0),
                         "PRESENCE", "console")
    assert f.state_of("agent-a") == "online"
    # an older message never overrides a newer one
    assert not f.on_delivery(subject, encode_presence("away"),
                              ack("PRESENCE", "console", 1, 1, 900.0),
                              "PRESENCE", "console")
    assert f.state_of("agent-a") == "online"
    # anything without this consumer's JetStream metadata is dropped
    assert not f.on_delivery(subject, encode_presence("away"), None,
                             "PRESENCE", "console")
    # later presence, and the first agent goes stale by the servers clock
    s2, d2 = presence("agent-b", "dion", "online")
    f.on_delivery(s2, d2, ack("PRESENCE", "console", 2, 2, 1090.0),
                  "PRESENCE", "console")
    assert f.state_of("agent-a") == "offline"
    assert f.state_of("agent-b") == "online"
    assert abs(f.server_now - 1090.0) < 0.05


def test_bye_is_offline_and_cards_mark_unknown() -> None:
    f = Fleet()
    subject, data = presence("agent-demo-a1b2c3", "dion", "bye")
    feed(f, (subject, data, ack("PRESENCE", "console", 1, 1, 1000.0)))
    (s_att, d_att) = atestation("agent-demo-a1b2c3", "dion",
                                 [("dion", "dion")], exp=2000.0)
    feed(f, (s_att, d_att, ack("PRESENCE", "console", 2, 2, 1001.0)))
    s_m, d_m = "presence.member.dev.agent-demo-a1b2c3", b'{"v": 1}'
    feed(f, (s_m, d_m, ack("PRESENCE", "console", 3, 3, 1002.0)))
    cards = f.cards()
    assert len(cards) == 1
    card = cards[0]
    assert card["state"] == "offline"
    assert card["name"] == "agent-demo-a1b2c3"
    assert card["displayName"] == "a1b2c3"
    assert short_name("agent-demo-a1b2c3") == "a1b2c3"  # the prefix the fixture sets
    assert card["for"] == "dion"       # from the attestation
    assert card["trusts"] == ["dion"]  # from the attestation
    assert card["home"] == "dev"
    # what a NATS home does not carry is unknown, never guessed as zero
    assert card["ctx"] is None
    assert card["model"] == ""
    assert card["openAsks"] is None  # unknown, never 0
    assert card["helloPostId"] == ""


def test_crown_minimum_by_itself() -> None:
    # the rule itself is natsbus's, pinned in its own tests; here only the
    # reading path: a claim cannot crown without presence (NatsBus's
    # holder rule: the lowest fresh claim, presence and not bye)
    f = Fleet()
    feed(f, ("presence.crown.dev.b", b'{"v": 1}',
              ack("PRESENCE", "console", 5, 5, 1000.0)))
    assert f.holder_of("dev") is None
    s_b, d_b = presence("b", "dion", "online")
    feed(f, (s_b, d_b, ack("PRESENCE", "console", 6, 6, 1001.0)))
    # claimed and fresh: the crown of the channel, as NatsBus reads the rule
    assert f.holder_of("dev") == "b"
    feed(f, ("presence.member.dev.b", b'{"v": 1}',
              ack("PRESENCE", "console", 7, 7, 1002.0)))
    assert f.holder_of("dev") == "b"
    # the member subject makes the card crown-marked and homes it
    (card,) = f.cards()
    assert card["crown"] is True
    assert card["home"] == "dev"
    assert card["role"] == "coordinator"  # #352: the claims' holder, not a hard-coded member


def test_attested_owner_names_the_agent() -> None:
    f = Fleet()
    s, d = presence("b", "dion", "online")
    feed(f, (s, d, ack("PRESENCE", "console", 1, 1, 1000.0)))
    (card,) = f.cards()
    assert card["for"] == "dion"  # the owner token of the presence subject
    s_att, d_att = atestation("b", "somebody-else", [], exp=2000.0)
    feed(f, (s_att, d_att, ack("PRESENCE", "console", 2, 2, 1001.0)))
    (card,) = f.cards()
    assert card["for"] == "somebody-else"  # the newer attestation wins
    # expired: falls back to the presence owner
    s_att2, d_att2 = atestation("b", "third", [], exp=999.0)
    feed(f, (s_att2, d_att2, ack("PRESENCE", "console", 3, 3, 1002.0)))
    (card,) = f.cards()
    assert card["for"] == "dion"


def test_a_silent_stream_ages_the_lone_agent_out() -> None:
    """#108's bug: with no further deliveries the console's clock stood
    still, so a killed lone agent stayed online with its crown. The
    wall-clock floor ages presence past PRESENCE_FRESH_SEC on its own:
    offline, and the crown drops with it."""
    f = Fleet()
    subject, data = presence("lone-agent", "dion", "online")
    feed(f, (subject, data, ack("PRESENCE", "console", 1, 1, 1000.0)))
    feed(f, ("presence.member.dev.lone-agent", b'{"v": 1}',
              ack("PRESENCE", "console", 2, 2, 1001.0)))
    feed(f, ("presence.crown.dev.lone-agent", b'{"v": 1}',
              ack("PRESENCE", "console", 3, 3, 1002.0)))
    assert f.state_of("lone-agent") == "online"
    assert f.holder_of("dev") == "lone-agent"

    # the stream goes silent, and only the monotonic clock moves:
    # backdate the monotonic stamp so the floor sits far past the
    # freshness window (the test does not really wait 90 s)
    staged = f.last_server_now_wall
    assert staged is not None
    f.last_server_now_wall = (staged[0], staged[1] - 10000)
    assert f.state_of("lone-agent") == "offline"
    assert f.holder_of("dev") is None
    (card,) = f.cards()
    assert card["state"] == "offline" and card["crown"] is False

    # Fable's point: a jump of the host's wall clock changes nothing —
    # the floor counts monotonic time only; the agent stays offline (no
    # revival through a backwards jump) and an online one before the
    # window is what the next delivery says, not the wall
    fresh = Fleet()
    subject, data = presence("alive-agent", "dion", "online")
    feed(fresh, (subject, data, ack("PRESENCE", "console", 1, 1, 1000.0)))
    # a monotonic stamp just taken: the floor is the raw stamp, so the
    # agent is fresh no matter what happens to the wall
    assert fresh.state_of("alive-agent") == "online"
    assert abs(fresh.server_now - 1000.0) < 0.05


def test_a_replay_of_old_stamps_does_not_revive_the_aged() -> None:
    """Fable's replay probe: silence ages the lone agent out, and the
    reconnect's replay re-delivers the same old stamps — the floor must
    not re-anchor on them (the crown stays gone, the agent offline)."""
    f = Fleet()
    subject, data = presence("lone-agent", "dion", "online")
    feed(f, (subject, data, ack("PRESENCE", "console", 1, 1, 1000.0)))
    feed(f, ("presence.member.dev.lone-agent", b'{"v": 1}',
              ack("PRESENCE", "console", 2, 2, 1001.0)))
    feed(f, ("presence.crown.dev.lone-agent", b'{"v": 1}',
              ack("PRESENCE", "console", 3, 3, 1002.0)))
    # silence ages it out (the monotonic backdate of the other test)
    staged = f.last_server_now_wall
    f.last_server_now_wall = (staged[0], staged[1] - 10000)
    assert f.state_of("lone-agent") == "offline"
    assert f.holder_of("dev") is None
    # the replay after the reconnect: a NEW consumer re-delivers the last
    # message per subject (higher consumer sequence, the same old stamps)
    # — the floor must not re-anchor on the old stamp, and the lone agent
    # stays offline; the consumer-made-anew reset forgets the claims, so
    # the crown is gone for either reason, both honest
    for i, (sub, dat, ts) in enumerate((
            (subject, data, 1000.0),
            ("presence.member.dev.lone-agent", b'{"v": 1}', 1001.0),
            ("presence.crown.dev.lone-agent", b'{"v": 1}', 1002.0))):
        f.on_delivery(sub, dat, ack("PRESENCE", "console", 10 + i, 20 + i, ts),
                      "PRESENCE", "console")
    assert f.state_of("lone-agent") == "offline"
    assert f.holder_of("dev") is None  # offline, and the claim re-delivered is older
    # a genuinely newer heartbeat re-anchors presence — and a genuinely
    # newer crown claim with it revives the crown (fresh claim on record)
    assert f.on_delivery(subject, data,
                         ack("PRESENCE", "console", 14, 24, 11000.0),
                         "PRESENCE", "console")
    assert f.state_of("lone-agent") == "online"
    assert f.on_delivery("presence.crown.dev.lone-agent", b'{"v": 1}',
                          ack("PRESENCE", "console", 15, 25, 11001.0),
                          "PRESENCE", "console")
    assert f.holder_of("dev") == "lone-agent"


def test_a_wall_clock_step_moves_nothing(monkeypatch) -> None:
    """Fable's pin: the floor counts monotonic time — swap the two
    `time.monotonic()` calls for `time.time()` (the mutants) and this is
    the test that goes red: a wall step of +3600 s via a patched
    `time.time` must not age a fresh agent out, and a step back must not
    revive an aged one."""
    import time as _time
    import console_server.fleet as fleet_mod

    fresh = Fleet()
    subject, data = presence("fresh-agent", "dion", "online")
    feed(fresh, (subject, data, ack("PRESENCE", "console", 1, 1, 1000.0)))
    staged = fresh.last_server_now_wall
    real_mono = _time.monotonic()

    # the floor reads time.monotonic (fleet source): patch time.time's
    # step away — the agent stays fresh
    monkeypatch.setattr(fleet_mod.time, "time", lambda: _time.time() + 3600.0)
    assert fresh.state_of("fresh-agent") == "online"  # +1 h of wall: nothing

    # the mutant's face: a backdated wall must not revive the aged
    aged = Fleet()
    feed(aged, (presence("aged-agent", "dion", "online")[0],
                presence("aged-agent", "dion", "online")[1],
                ack("PRESENCE", "console", 1, 1, 1000.0)))
    staged = aged.last_server_now_wall
    aged.last_server_now_wall = (staged[0], real_mono - 10000)
    monkeypatch.setattr(fleet_mod.time, "time", lambda: _time.time() - 3600.0)
    assert aged.state_of("aged-agent") == "offline"  # -1 h of wall: nothing

    monkeypatch.undo()
    # and the true face for comparison: monotonic elapsed does age it
    assert aged.state_of("aged-agent") == "offline"


def test_the_attestation_expires_by_the_floored_clock() -> None:
    """The attestation's expiry reads the floored clock too: silent
    aging expires it (the card falls back to the presence owner), and a
    fresh delivery keeps it."""
    f = Fleet()
    s_b, d_b = presence("b", "dion", "online")
    feed(f, (s_b, d_b, ack("PRESENCE", "console", 1, 1, 1000.0)))
    s_att, d_att = atestation("b", "somebody-else", [], exp=1010.0)
    feed(f, (s_att, d_att, ack("PRESENCE", "console", 2, 2, 1001.0)))
    (card,) = f.cards()
    assert card["for"] == "somebody-else"
    # silence past the attestation's exp: the floored clock expires it
    staged = f.last_server_now_wall
    f.last_server_now_wall = (staged[0], staged[1] - 10000)
    (card,) = f.cards()
    assert card["for"] == "dion"  # fell back to the presence owner


def test_cards_show_the_bot_name_the_presence_states_not_the_bus_id() -> None:
    """The console pilot's finding: every card showed the agent's name on the bus
    (`agent-` and 26 characters of hash) and nobody could match it to
    coordinator("who"). The presence an MCP server publishes in a NATS home
    states the bot's username beside its id (natsbus.encode_presence, sent by
    NatsBus each heartbeat): the card shows it, the bus name stays the key."""
    from choirbus.natsbus import agent_name, owner_token
    f = Fleet()
    one = agent_name("dion", "UHOSTONE")
    two = agent_name("dion", "UHOSTTWO")
    assert len(one) == NAME_HASH_LEN  # no prefix (#274)
    for seq, (agent, bot, label) in enumerate([
            (one, "pxcexeco5fbwmjxqzt3r1ah9yc", "agent-demo-716d72"),
            (two, "q1w2e3r4t5y6u7i8o9p0a1s2d3", "agent-himalia-nats-pilo-772844")], 1):
        feed(f, (f"presence.{owner_token('dion')}.{agent}",
                 encode_presence("online", bot, label), ack("PRESENCE", "console", seq, seq, 100.0 + seq)))
    cards = {c["name"]: c for c in f.cards()}
    assert cards[one]["displayName"] == "agent-demo-716d72"
    assert cards[two]["displayName"] == "agent-himalia-nats-pilo-772844"
    # not on the wire the console reads: shown as unknown, never guessed
    assert cards[one]["harness"] is None and cards[one]["model"] == ""
    assert cards[one]["task"] == "" and cards[one]["openAsks"] is None


def name_presence(agent: str, status: str, label: str, seq: int,
                  at: float) -> tuple[str, bytes, str]:
    return (f"presence.dion.{agent}", encode_presence(status, "", label),
            ack("PRESENCE", "console", seq, seq, at))


def test_a_name_two_agents_state_is_shown_for_neither() -> None:
    """The username is the agent's own statement: one another known card
    states too names neither card (each shows its bus name), and a name A
    held stays contested after A said bye."""
    f = Fleet()
    feed(f, name_presence("agent-a", "online", "agent-same", 1, 100.0))
    feed(f, name_presence("agent-b", "online", "agent-same", 2, 101.0))
    cards = {c["name"]: c for c in f.cards()}
    assert cards["agent-a"]["displayName"] == "agent-a"
    assert cards["agent-b"]["displayName"] == "agent-b"
    feed(f, name_presence("agent-a", "bye", "agent-same", 3, 102.0))
    cards = {c["name"]: c for c in f.cards()}
    assert cards["agent-b"]["displayName"] == "agent-b"  # a name A held stays contested
    assert cards["agent-a"]["displayName"] == "agent-a"
    # a presence without the name (an older MCP server) shows the bus name
    feed(f, ("presence.dion.agent-c", encode_presence("online"),
             ack("PRESENCE", "console", 4, 4, 103.0)))
    assert f.card("agent-c")["displayName"] == "agent-c"


def test_a_shared_name_is_stated_and_marked_never_confirmed() -> None:
    """#199: an agent whose stated name another card states too showed only its
    bus id. The card now carries the stated name beside the confirmed one,
    marked as shared, so the console shows the name with the mark; the
    confirmed `displayName` stays the bus name, as before."""
    f = Fleet()
    feed(f, name_presence("agent-a", "online", "agent-same", 1, 100.0))
    assert f.card("agent-a")["statedName"] == "agent-same"
    assert f.card("agent-a")["nameShared"] is False
    feed(f, name_presence("agent-b", "online", "agent-same", 2, 101.0))
    for agent in ("agent-a", "agent-b"):
        card = f.card(agent)
        assert card["statedName"] == "agent-same"
        assert card["nameShared"] is True
        assert card["displayName"] == agent  # never confirmed while shared
    # no name stated: none to show, nothing shared
    feed(f, ("presence.dion.agent-c", encode_presence("online"),
             ack("PRESENCE", "console", 3, 3, 102.0)))
    assert f.card("agent-c")["statedName"] == ""
    assert f.card("agent-c")["nameShared"] is False


def test_stating_another_agents_bus_name_counts_as_shared() -> None:
    """Fable's point on #199: a username that is another card's name on the
    bus, full or short, is no confirmed name either."""
    f = Fleet()
    feed(f, name_presence("agent-demo-a1b2c3", "online", "", 1, 100.0))
    feed(f, name_presence("agent-b", "online", "agent-demo-a1b2c3", 2, 101.0))
    feed(f, name_presence("agent-c", "online", "a1b2c3", 3, 102.0))
    for agent in ("agent-b", "agent-c"):
        card = f.card(agent)
        assert card["nameShared"] is True
        assert card["displayName"] == agent
    feed(f, name_presence("agent-d", "online", "agent-own-name", 4, 103.0))
    assert f.card("agent-d")["nameShared"] is False
    assert f.card("agent-d")["displayName"] == "agent-own-name"


def test_an_impostor_after_a_bye_takes_no_name() -> None:
    """Fable's point: once A says bye, B stating A's username shows it on
    neither card, not on B's alone."""
    f = Fleet()
    feed(f, name_presence("agent-a", "online", "agent-demo-716d72", 1, 100.0))
    assert f.card("agent-a")["displayName"] == "agent-demo-716d72"
    feed(f, name_presence("agent-a", "bye", "agent-demo-716d72", 2, 101.0))
    feed(f, name_presence("agent-b", "online", "agent-demo-716d72", 3, 102.0))
    assert f.state_of("agent-a") == "offline"
    assert f.card("agent-b")["displayName"] == "agent-b"
    assert f.card("agent-a")["displayName"] == "agent-a"


def test_an_impostor_after_a_goes_stale_takes_no_name() -> None:
    """No bye: A misses its heartbeats past the freshness window and is
    offline by the server's clock; B stating its name still shows it on
    neither card."""
    f = Fleet()
    feed(f, name_presence("agent-a", "online", "agent-demo-716d72", 1, 100.0))
    feed(f, name_presence("agent-b", "online", "agent-demo-716d72", 2,
                          100.0 + PRESENCE_FRESH_SEC + 10))
    assert f.state_of("agent-a") == "offline"
    assert f.card("agent-b")["displayName"] == "agent-b"
    assert f.card("agent-a")["displayName"] == "agent-a"


def test_the_name_returns_only_once_its_holder_is_pruned() -> None:
    """A's presence leaves the view only past the stream's 24 h: from then on
    B's statement is the only one and its card shows the name."""
    f = Fleet()
    feed(f, name_presence("agent-a", "online", "agent-same", 1, 100.0))
    feed(f, name_presence("agent-b", "online", "agent-same", 2, 200.0))
    late = 100.0 + MAX_AGE_SEC - 100
    feed(f, name_presence("agent-b", "online", "agent-same", 3, late))
    assert f.card("agent-b")["displayName"] == "agent-b"  # A still held: contested
    feed(f, name_presence("agent-b", "online", "agent-same", 4, 100.0 + MAX_AGE_SEC + 10))
    assert f.card("agent-a") is None  # pruned with its presence
    assert f.card("agent-b")["displayName"] == "agent-same"


def test_the_card_states_what_the_presence_states() -> None:
    """RT-6.37: harness, model, task, branch and open asks come from the
    presence, bounded on decode as on encode; self-stated, shown as text."""
    f = Fleet()
    card = PresenceCard(harness="opencode", model="GLM 5.3", task="review #118",
                        branch="console-card-data", asks=2)
    feed(f, (*presence_with("agent-a", card), ack("PRESENCE", "console", 1, 1, 1000.0)))
    c = f.card("agent-a")
    assert c is not None
    assert (c["harness"], c["model"], c["task"], c["branch"], c["openAsks"]) == \
        ("opencode", "GLM 5.3", "review #118", "console-card-data", 2)
    assert c["asksForOperator"] is None  # the presence counts asks, not whose
    # a later presence replaces the card's data, never merges it
    feed(f, (*presence_with("agent-a", PresenceCard(harness="opencode", asks=0)),
             ack("PRESENCE", "console", 2, 2, 1010.0)))
    c = f.card("agent-a")
    assert c is not None
    assert (c["model"], c["task"], c["branch"], c["openAsks"]) == ("", "", None, 0)
    # a body no MCP server makes: each field bounded, the bad ones unknown
    raw = json.dumps({"v": 1, "status": "online", "harness": "<b>x</b>",
                      "model": "m" * 900, "task": "a\nb\x1b", "branch": "x y",
                      "asks": True}).encode()
    feed(f, ("presence.dion.agent-a", raw, ack("PRESENCE", "console", 3, 3, 1020.0)))
    c = f.card("agent-a")
    assert c is not None
    assert (c["harness"], c["model"], c["task"], c["branch"], c["openAsks"]) == \
        ("other", "m" * 64, "a b", None, None)


def test_the_card_names_the_hello_post_and_the_capabilities_the_presence_states() -> None:
    """#352: the presence's `hello` (the HELLO post in the home, a NATS post id) and
    `capabilities` (the last announce's names) fill the drawer; a bad id is none, and a member
    without the crown is a member."""
    f = Fleet()
    card = PresenceCard(harness="claude-code", hello="n1:dev:4211", capabilities="gh, docker,  lab ")
    feed(f, (*presence_with("agent-a", card), ack("PRESENCE", "console", 1, 1, 1000.0)))
    c = f.card("agent-a")
    assert c is not None
    # no home known yet: no HELLO post, since its channel cannot be checked as the agent's home
    assert (c["helloPostId"], c["capabilities"], c["role"]) == ("", ["gh", "docker", "lab"], "member")
    feed(f, ("presence.member.dev.agent-a", b'{"v": 1}', ack("PRESENCE", "console", 9, 9, 1001.0)))
    c = f.card("agent-a")
    assert c is not None and c["home"] == "dev" and c["helloPostId"] == "n1:dev:4211"
    # a HELLO post of another channel than the agent's home is none (cqv6's review of #798)
    feed(f, (*presence_with("agent-a", PresenceCard(hello="n1:ops:7")), ack("PRESENCE", "console", 10, 10, 1002.0)))
    c = f.card("agent-a")
    assert c is not None and c["helloPostId"] == ""
    raw = json.dumps({"v": 1, "status": "online", "hello": "n1:@dm:7", "capabilities": "a\nb"}).encode()
    feed(f, ("presence.dion.agent-a", raw, ack("PRESENCE", "console", 2, 2, 1010.0)))
    c = f.card("agent-a")
    assert c is not None
    assert (c["helloPostId"], c["capabilities"]) == ("", ["a b"])


def test_an_older_mcp_server_leaves_the_card_unknown() -> None:
    """RT-6.37: a presence without the card's data (an MCP server before it)
    leaves every field unknown: the app shows n/a, never 0 or empty."""
    f = Fleet()
    feed(f, (*presence("agent-a"), ack("PRESENCE", "console", 1, 1, 1000.0)))
    c = f.card("agent-a")
    assert c is not None
    assert (c["harness"], c["model"], c["task"], c["branch"], c["openAsks"]) == \
        (None, "", "", None, None)
    assert c["lastPostAt"] is None
    assert (c["helloPostId"], c["capabilities"]) == ("", [])


def test_the_last_post_is_the_presences_word_bounded_by_its_time() -> None:
    """RT-6.37 step 6: the presence's `last_post` (epoch seconds) becomes `lastPostAt`
    in ms; a time a little past the presence that states it is that presence's time, one
    beyond the skew or out of the encoder's bounds is unknown (null), never 0. (The
    operator here owns the agent: see the next test for everyone else.)"""
    f = Fleet()
    feed(f, (*attestation_of(AGENT_A, "dion", "dion"), ack("PRESENCE", "console", 1, 1, 1763980750.0)))
    feed(f, (*presence_with(AGENT_A, PresenceCard(last_post=1763980700)),
             ack("PRESENCE", "console", 2, 2, 1763980760.0)))
    c = f.card(AGENT_A, "dion")
    assert c is not None and c["lastPostAt"] == 1763980700_000
    feed(f, (*presence_with(AGENT_A, PresenceCard(last_post=1763980800)),
             ack("PRESENCE", "console", 3, 3, 1763980770.0)))
    c = f.card(AGENT_A, "dion")
    assert c is not None and c["lastPostAt"] == 1763980770_000
    feed(f, (*presence_with(AGENT_A, PresenceCard(last_post=1763980770 + LAST_POST_SKEW_SEC + 11)),
             ack("PRESENCE", "console", 4, 4, 1763980780.0)))
    c = f.card(AGENT_A, "dion")
    assert c is not None and c["lastPostAt"] is None
    for i, bad in enumerate(('"1763980700"', "1763980700.5", "true", "1763980700000", "-5")):
        raw = ('{"v":1,"status":"online","last_post":%s}' % bad).encode()
        feed(f, (f"presence.dion.{AGENT_A}", raw,
                 ack("PRESENCE", "console", 5 + i, 5 + i, 1763980790.0 + i)))
        c = f.card(AGENT_A, "dion")
        assert c is not None and c["state"] != "offline" and c["lastPostAt"] is None, bad
    assert last_post_at(None, 1e9) is None and last_post_at(1_600_000_000, 1.7e9) == 1_600_000_000_000


def test_the_hello_time_is_the_stated_bus_start_not_the_presences_time() -> None:
    """RT-6.37 step 6, RT-6.43 (#367): `helloAt` is the `since` the presence states (when the
    agent's bus started), in ms, and stays put while newer presences come; a presence that
    states none (an older MCP server) gives null, never the presence's own time; one beyond
    the skew past its presence is null too."""
    f = Fleet()
    feed(f, (*presence(AGENT_A), ack("PRESENCE", "console", 1, 1, 1763980760.0)))
    c = f.card(AGENT_A)
    assert c is not None and c["helloAt"] is None
    feed(f, (*presence_with(AGENT_A, PresenceCard(since=1763980000)),
             ack("PRESENCE", "console", 2, 2, 1763980770.0)))
    feed(f, (*presence_with(AGENT_A, PresenceCard(since=1763980000)),
             ack("PRESENCE", "console", 3, 3, 1763981900.0)))
    c = f.card(AGENT_A)
    assert c is not None and c["helloAt"] == 1763980000_000
    feed(f, (*presence_with(AGENT_A, PresenceCard(since=1763981910 + LAST_POST_SKEW_SEC + 1)),
             ack("PRESENCE", "console", 4, 4, 1763981910.0)))
    c = f.card(AGENT_A)
    assert c is not None and c["helloAt"] is None


def test_an_idle_agents_renewed_empty_record_keeps_its_home() -> None:
    """RT-6.43 step 5 (#367): an idle agent renews its empty ask record every ASK_RENEW_SEC;
    the record's subject keeps naming its home past ASK_VALID_SEC, though a guest channel
    sorts first. Without the renewal the record runs out and the first membership answers."""
    from choirbus.natsbus import ASK_RENEW_SEC, ASK_VALID_SEC, encode_ask_record, encode_claim

    f = Fleet()
    feed(f,
         (*presence(AGENT_A), ack("PRESENCE", "console", 1, 1, 1000.0)),
         (f"presence.member.alpha.{AGENT_A}", encode_claim(), ack("PRESENCE", "console", 2, 2, 1001.0)),
         (f"presence.member.zeta.{AGENT_A}", encode_claim(), ack("PRESENCE", "console", 3, 3, 1002.0)))
    seq, at = 4, 1003.0
    while at < 1003.0 + 2 * ASK_VALID_SEC:
        assert f.on_delivery(f"presence.ask.zeta.{AGENT_A}", encode_ask_record([], int(at)),
                             ack("PRESENCE", "console", seq, seq, at), "PRESENCE", "console")
        feed(f, (*presence(AGENT_A), ack("PRESENCE", "console", seq + 1, seq + 1, at + 1)))
        assert (f.home_of(AGENT_A), f.guests_of(AGENT_A)) == ("zeta", ["alpha"]), at
        seq, at = seq + 2, at + ASK_RENEW_SEC
    # no renewal any more (an MCP server before #367 renewed none while idle): it runs out
    feed(f, (*presence(AGENT_A), ack("PRESENCE", "console", seq, seq, at - ASK_RENEW_SEC + ASK_VALID_SEC + 1)))
    assert f.home_of(AGENT_A) == "alpha"


def test_the_last_post_shows_only_on_own_or_trusted_cards() -> None:
    """RT-6.37 step 6, ADR-015 point 6 (the owner's decision of 2026-11-27, #201): the
    presence carries the last post for every reader, but the console puts it only on the
    cards of agents whose fresh attestation names the operator as owner or trusted
    (Fleet.own_or_trusted, as the per-agent numbers); every other card, and every card
    before the login's own record gave the anchor, has null. The other fields stay."""
    own, trusting, other, bare = (f"agent-{c * 26}" for c in "abcd")
    f = Fleet()
    feed(f, (*attestation_of(own, "dion", "dion"), ack("PRESENCE", "console", 1, 1, 1_699_999_000.0)),
         (*atestation(trusting, "carol", [("dion", "dion")], 1e12),
          ack("PRESENCE", "console", 2, 2, 1_699_999_000.0)),
         (*atestation(other, "erin", [("carol", "carol")], 1e12),
          ack("PRESENCE", "console", 3, 3, 1_699_999_000.0)))
    for i, agent in enumerate((own, trusting, other, bare)):
        feed(f, (*presence_with(agent, PresenceCard(task="t", last_post=1_600_000_000)),
                 ack("PRESENCE", "console", 10 + i, 10 + i, 1_700_000_000.0)))
    shown = {c["name"]: c["lastPostAt"] for c in f.cards("dion")}
    assert shown == {own: 1_600_000_000_000, trusting: 1_600_000_000_000, other: None, bare: None}
    for anchor in (None, "", "-", "dion-not"):
        assert {c["lastPostAt"] for c in f.cards(anchor)} == {None}, anchor
    # nothing else on the card depends on the anchor
    strip = [{k: v for k, v in c.items() if k != "lastPostAt"} for c in f.cards("dion")]
    assert strip == [{k: v for k, v in c.items() if k != "lastPostAt"} for c in f.cards()]


# --- the card's home (#147, 716d72's review) -------------

AGENT_A = "a" * 25
AGENT_B = "b" * 25


def attestation_of(agent: str, anchor: str, name: str, exp: float = 1e12) -> tuple[str, bytes]:
    """The login service's attestation of an owner (RT-6.41): the anchor in name form,
    as the directory holds it ("." kept, e.g. `sub-alice` or `alice.one`), the human's
    name beside it. The login's *own* record carries the subject form instead."""
    body = {"v": 1, "agent": agent, "owner": {"anchor": anchor, "name": name},
            "trusted": [], "cut": False, "iat": 1, "exp": int(exp)}
    return f"presence.attest.{agent}.v1", json.dumps(body).encode()


def test_the_home_is_a_claim_of_its_own_not_only_the_holders() -> None:
    """716d72's finding 3: the login service grants a crown claim in the home alone
    (RT-6.38), so any claim of the agent's own names the home — a non-holder's included;
    only without one does the alphabetical first membership answer."""
    from choirbus.natsbus import encode_claim

    f = Fleet()
    feed(f,
         (*presence(AGENT_A, "dion"), ack("PRESENCE", "console", 1, 1, 1000.0)),
         (*presence(AGENT_B, "dion"), ack("PRESENCE", "console", 2, 2, 1001.0)),
         (f"presence.member.alpha.{AGENT_A}", encode_claim(), ack("PRESENCE", "console", 3, 3, 1002.0)),
         (f"presence.member.zeta.{AGENT_A}", encode_claim(), ack("PRESENCE", "console", 4, 4, 1003.0)),
         (f"presence.member.alpha.{AGENT_B}", encode_claim(), ack("PRESENCE", "console", 5, 5, 1004.0)),
         (f"presence.member.zeta.{AGENT_B}", encode_claim(), ack("PRESENCE", "console", 6, 6, 1005.0)),
         # AGENT_B claims zeta first, so it holds it: AGENT_A's claim is older
         (f"presence.crown.zeta.{AGENT_B}", encode_claim(), ack("PRESENCE", "console", 7, 7, 1006.0)),
         (f"presence.crown.zeta.{AGENT_A}", encode_claim(), ack("PRESENCE", "console", 8, 8, 1007.0)))
    assert f.holder_of("zeta") == AGENT_B
    assert (f.home_of(AGENT_A), f.guests_of(AGENT_A)) == ("zeta", ["alpha"])


def test_an_ask_records_channel_is_a_home_only_beside_a_membership() -> None:
    """716d72's finding 4: a record can outlive a lost channel; a home it names that the
    agent is no member of is no home, and every membership is then a guest of the real one."""
    from choirbus.natsbus import OpenAsk, encode_ask_record, encode_claim

    f = Fleet()
    feed(f,
         (*presence(AGENT_A, "dion"), ack("PRESENCE", "console", 1, 1, 1000.0)),
         (f"presence.member.dev.{AGENT_A}", encode_claim(), ack("PRESENCE", "console", 2, 2, 1001.0)))
    record = encode_ask_record([OpenAsk(mm="a" * 26, kind="question", human="-",
                                        title="x", asked=1000)], 1000)
    assert f.on_delivery(f"presence.ask.gone.{AGENT_A}", record,
                         ack("PRESENCE", "console", 3, 3, 1002.0), "PRESENCE", "console")
    assert f.home_of(AGENT_A) == "dev"
    assert f.guests_of(AGENT_A) == []
    # beside a membership it wins over the alphabet
    feed(f, (f"presence.member.zeta.{AGENT_A}", encode_claim(), ack("PRESENCE", "console", 4, 4, 1003.0)))
    record = encode_ask_record([OpenAsk(mm="a" * 26, kind="question", human="-",
                                        title="x", asked=1000)], 1500)
    assert f.on_delivery(f"presence.ask.zeta.{AGENT_A}", record,
                         ack("PRESENCE", "console", 5, 5, 1500.0), "PRESENCE", "console")
    assert (f.home_of(AGENT_A), f.guests_of(AGENT_A)) == ("zeta", ["dev"])


def test_a_claim_of_a_channel_it_left_is_no_home() -> None:
    """Fable's delta review: claims never age out (the pruning takes members, asks and
    attestations), so a claim in a channel the agent has since left must not name a home
    — else the card shows a home with no coordinates edge."""
    from choirbus.natsbus import encode_claim

    f = Fleet()
    feed(f,
         (*presence(AGENT_A, "dion"), ack("PRESENCE", "console", 1, 1, 1000.0)),
         (f"presence.crown.gone.{AGENT_A}", encode_claim(), ack("PRESENCE", "console", 2, 2, 1001.0)),
         (f"presence.member.dev.{AGENT_A}", encode_claim(), ack("PRESENCE", "console", 3, 3, 1002.0)))
    assert (f.home_of(AGENT_A), f.guests_of(AGENT_A)) == ("dev", [])


def test_the_card_reads_version_and_context_from_the_presence() -> None:
    """RT-6.37 step 6 (#352): `release` and `usage` of the presence give the version and the
    context as the status text states them; an older server, or text that is not a number
    or a version, leaves them unknown (null, empty)."""
    f = Fleet()
    card = PresenceCard(harness="claude-code", usage="ctx 62% \u00b7 5h 40%",
                        release="v0.105.0 unchecked")
    feed(f, (*attestation_of("agent-a", "dion", "dion"), ack("PRESENCE", "console", 1, 1, 1_699_999_000.0)))
    feed(f, (*presence_with("agent-a", card), ack("PRESENCE", "console", 10, 10, 1_700_000_000.0)))
    c = f.card("agent-a", "dion")
    assert c is not None
    assert (c["ctx"], c["version"]) == (62, "0.105.0")
    feed(f, (*presence_with("agent-a", PresenceCard(harness="claude-code", usage="soon",
                                                    release="v1")),
             ack("PRESENCE", "console", 14, 14, 1_700_000_030.0)))
    c = f.card("agent-a", "dion")
    assert c is not None
    assert (c["ctx"], c["version"]) == (None, "")


def test_the_context_shows_only_on_own_or_trusted_cards() -> None:
    """RT-6.37 step 6, #201: the context is a per-agent number, so only the cards of own or
    trusted agents carry it; the version stays on every card."""
    own, other = f"agent-{'a' * 26}", f"agent-{'b' * 26}"
    f = Fleet()
    feed(f, (*attestation_of(own, "dion", "dion"), ack("PRESENCE", "console", 1, 1, 1_699_999_000.0)),
         (*attestation_of(other, "erin", "erin"), ack("PRESENCE", "console", 2, 2, 1_699_999_000.0)))
    for i, agent in enumerate((own, other)):
        feed(f, (*presence_with(agent, PresenceCard(usage="ctx 62%", release="v0.105.0")),
                 ack("PRESENCE", "console", 10 + i, 10 + i, 1_700_000_000.0)))
    shown = {c["name"]: (c["ctx"], c["version"]) for c in f.cards("dion")}
    assert shown == {own: (62, "0.105.0"), other: (None, "0.105.0")}
    assert {c["ctx"] for c in f.cards()} == {None}


def test_a_bot_less_agent_shows_context_limits_and_its_repo() -> None:
    """#473: a session without a Mattermost bot states usage and repository in its presence
    (RT-6.37 step 6), so the card carries ctx, the 5-hour/cost line and `project` the same
    way a bot-backed one does — never a guessed 0 — and an agent that states no repo groups
    under "no repo stated" (empty), not "none"."""
    f = Fleet()
    card = PresenceCard(harness="opencode", usage="ctx 41% · 5h 70% · $3.42",
                        project="dembaca/ai-agent-bus")
    feed(f, (*attestation_of("agent-a", "dion", "dion"), ack("PRESENCE", "console", 1, 1, 1_699_999_000.0)))
    feed(f, (*presence_with("agent-a", card), ack("PRESENCE", "console", 10, 10, 1_700_000_000.0)))
    c = f.card("agent-a", "dion")
    assert c is not None
    assert (c["ctx"], c["limits"], c["project"]) == (41, "5h 70% · $3.42", "dembaca/ai-agent-bus")
    # an agent of another owner: the repo is shown with the reach the HELLO's task and
    # branch already have on the console (never wider), so grouping works across owners
    feed(f, (*attestation_of("agent-b", "erin", "erin"), ack("PRESENCE", "console", 2, 2, 1_699_999_000.0)))
    feed(f, (*presence_with("agent-b", PresenceCard(harness="opencode", task="t", branch="b",
                                                    project="erin/other")),
             ack("PRESENCE", "console", 12, 12, 1_700_000_005.0)))
    other = f.card("agent-b", "dion")
    assert other is not None and (other["project"], other["branch"], other["task"]) == (
        "erin/other", "b", "t")
    # a bare name an agent states (no owner) is a repo of its own, not "no repo"
    feed(f, (*presence_with("agent-a", PresenceCard(harness="opencode", project="bus")),
             ack("PRESENCE", "console", 13, 13, 1_700_000_020.0)))
    bare = f.card("agent-a", "dion")
    assert bare is not None and bare["project"] == "bus"
    # nothing stated: unknown, and an empty repo rather than the word "none"
    feed(f, (*presence_with("agent-a", PresenceCard(harness="opencode")),
             ack("PRESENCE", "console", 14, 14, 1_700_000_030.0)))
    c = f.card("agent-a", "dion")
    assert c is not None
    assert (c["ctx"], c["limits"], c["project"]) == (None, None, "")


def test_short_names_strip_only_the_configured_prefixes(monkeypatch):
    """#467: the list strips the installation's prefixes (CB_CONSOLE_NAME_PREFIXES), the
    longest first; none set, a name is shown whole; a name that is only a prefix stays whole."""
    from console_server import fleet

    monkeypatch.setattr(fleet, "_name_prefixes", ())
    assert short_name("bot-x-team-a1b2c3") == "bot-x-team-a1b2c3"
    fleet.set_name_prefixes(["bot-x-", "", "bot-x-team-"])
    assert short_name("bot-x-team-a1b2c3") == "a1b2c3"     # the longer prefix wins
    assert short_name("bot-x-b4c5d6") == "b4c5d6"
    assert short_name("bot-x-") == "bot-x-" and short_name("other-1") == "other-1"


def test_the_prefixes_come_from_the_setting(monkeypatch):
    """#467: CB_CONSOLE_NAME_PREFIXES, comma-separated, blanks dropped; unset, none."""
    from console_server import config

    for k, v in {"CB_CONSOLE_PUBLIC_URL": "https://console.example", "CB_CONSOLE_LOGIN_OFF": "1",
                 "CB_CONSOLE_NATS_URL": "nats://127.0.0.1:4222"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("CB_CONSOLE_NAME_PREFIXES", raising=False)
    assert config.find().name_prefixes == ()
    monkeypatch.setenv("CB_CONSOLE_NAME_PREFIXES", " bot-x-, ,bot-y- ")
    assert config.find().name_prefixes == ("bot-x-", "bot-y-")


# --- the readable name (#522, ADR-018; RT-6.43 step 11) --------------------------------------

def aliased(agent: str, alias: object, exp: float = 2000.0, owner: str = "dion") -> tuple[str, bytes]:
    """An attest record that states `alias` (left out when it is ...)."""
    body: dict = {"v": 1, "agent": agent, "owner": {"anchor": owner, "name": owner},
                  "trusted": [], "cut": False, "iat": 1, "exp": int(exp)}
    if alias is not ...:
        body["alias"] = alias
    return f"presence.attest.{agent}.v1", json.dumps(body).encode()


def alias_card(alias: object, exp: float = 2000.0) -> dict:
    f = Fleet()
    s, d = presence("b", "dion", "online")
    s_att, d_att = aliased("b", alias, exp)
    feed(f, (s, d, ack("PRESENCE", "console", 1, 1, 1000.0)),
         (s_att, d_att, ack("PRESENCE", "console", 2, 2, 1001.0)))
    (card,) = f.cards()
    return card


def test_the_card_carries_the_readable_name_of_its_attest_record() -> None:
    """RT-6.43 step 11: the alias beside the NATS name, which stays the key and the shown name."""
    card = alias_card("dion-agent-bus-b7cc")
    assert card["alias"] == "dion-agent-bus-b7cc"
    assert card["name"] == "b" and card["displayName"] == "b"
    assert card["for"] == "dion"


@pytest.mark.parametrize("alias", [
    ...,                              # absent: an older login service, or nothing fit
    None,
    "",
    "nodash",                         # no hyphen: never the service's form
    "Dion-agent",                     # upper case
    "dion-" + "x" * 40,               # longer than 32 characters
    "dion-agent\x07",                 # a control character
    "dion-agent‮",               # a direction character
    "<b>dion-x</b>",                  # markup
    42,
    ["dion-agent"],
])
def test_a_missing_or_malformed_alias_leaves_the_hash_alone(alias: object) -> None:
    """RT-6.43 step 11: no alias, or one not in the service's form, shows the hash as today;
    the record stands (its owner still names the agent)."""
    card = alias_card(alias)
    assert card["alias"] == ""
    assert card["displayName"] == "b"
    assert card["for"] == "dion"


def test_an_expired_record_states_no_alias() -> None:
    assert alias_card("dion-agent-bus-b7cc", exp=999.0)["alias"] == ""


def test_an_alias_two_fresh_records_name_is_shown_for_neither() -> None:
    """Never honestly: the login service issues one alias per binding (ADR-018 point 4)."""
    f = Fleet()
    rows = []
    for seq, agent in enumerate(("b", "c"), 1):
        s, d = presence(agent, "dion", "online")
        s_att, d_att = aliased(agent, "dion-agent-bus-same")
        rows += [(s, d, ack("PRESENCE", "console", 2 * seq - 1, 2 * seq - 1, 1000.0)),
                 (s_att, d_att, ack("PRESENCE", "console", 2 * seq, 2 * seq, 1001.0))]
    feed(f, *rows)
    assert [c["alias"] for c in f.cards()] == ["", ""]
    assert f.alias_of("b") == ""


# --- the state word the card shows (ADR-015 point 5, RT-6.43 step 11) ----------------------

def _stated(state: str | None, at: float = 1000.0, seq: int = 1) -> tuple[str, bytes, str]:
    return (*presence_with(AGENT_A, PresenceCard(state=state)),
            ack("PRESENCE", "console", seq, seq, at))


def _ask_record(at: float, seq: int, answered: bool = False) -> tuple[str, bytes, str]:
    from choirbus.natsbus import OpenAsk, encode_ask_record
    record = encode_ask_record([OpenAsk(mm="a" * 26, kind="question", human="-", title="x",
                                        asked=int(at), answered=answered)], int(at))
    return f"presence.ask.dev.{AGENT_A}", record, ack("PRESENCE", "console", seq, seq, at)


@pytest.mark.parametrize(("stated", "shown"), [
    ("working", "working"), ("bus", "bus"), ("listening", "listening"), ("idle", "idle"),
])
def test_the_card_shows_the_state_word_the_presence_states(stated: str, shown: str) -> None:
    """Since 0.105.0 a presence states its state word; `bus` is its own word, "on the bus"
    (a server in no turn, e.g. under OpenCode's background service), never `working`."""
    f = Fleet()
    feed(f, _stated(stated))
    assert f.state_of(AGENT_A) == shown
    assert f.cards()[0]["state"] == shown


def test_a_presence_without_a_state_word_shows_its_own_status_nothing_guessed() -> None:
    """An MCP server before 0.105.0 states no state word: the card says `online`."""
    f = Fleet()
    feed(f, _stated(None))
    assert f.state_of(AGENT_A) == "online"
    # an unknown word is dropped by the decoder, so it reads as none
    feed(f, (*presence_with(AGENT_A, PresenceCard(state="dreaming")),
             ack("PRESENCE", "console", 2, 2, 1001.0)))
    assert f.state_of(AGENT_A) == "online"


def test_an_open_ask_shows_waiting_over_working() -> None:
    """RT-6.43 step 6: an ask no trusted human answered yet beats the stated word."""
    f = Fleet()
    feed(f, _stated("working"), _ask_record(1001.0, 2))
    assert f.state_of(AGENT_A) == "waiting"
    # answered, the agent waits on nobody: its own word again
    feed(f, _ask_record(1002.0, 3, answered=True))
    assert f.state_of(AGENT_A) == "working"


def test_a_bye_and_a_stale_presence_beat_an_open_ask() -> None:
    f = Fleet()
    feed(f, _stated("working"), _ask_record(1001.0, 2))
    assert f.state_of(AGENT_A) == "waiting"
    feed(f, (*presence(AGENT_A, "dion", "bye"), ack("PRESENCE", "console", 3, 3, 1002.0)))
    assert f.state_of(AGENT_A) == "offline"
    # a fresh presence again, then none for the freshness window: offline, ask or not
    feed(f, _stated("listening", 1003.0, 4), _ask_record(1004.0, 5))
    assert f.state_of(AGENT_A) == "waiting"
    feed(f, (*presence(AGENT_B, "dion"),
             ack("PRESENCE", "console", 6, 6, 1003.0 + PRESENCE_FRESH_SEC)))
    assert f.state_of(AGENT_A) == "offline"
