"""The Progress page's goals (#326, RT-6.43 step 13): the goal records of the homes the
operator may see, decoded strictly, with their history for the trend; the only numbers made
here are counts of what the records state."""
from __future__ import annotations

import json

import pytest

from choirbus.natsbus import encode_claim

from console_server import goals
from console_server.goals import GoalBook, Refused, decode_record
from console_server.nats_read import View

from test_asks_stats import NOW, A, B, ack, fleet_with

GOALS_CONSUMER = "person-dion_u" + "a" * 55 + "_goals"


def iso(sec: float) -> str:
    from datetime import UTC, datetime
    return datetime.fromtimestamp(sec, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def record(home: str, at: float, *goal_list: dict, by: str = A) -> bytes:
    return json.dumps({"v": 1, "home": home, "by": by, "at": iso(at), "goals": list(goal_list)}).encode()


def goal(gid: str = "plan-b", state: str = "active", percent: int | None = 64,
         steps: list[dict] | None = None, **more) -> dict:
    g: dict = {"id": gid, "title": "Plan B in the lab", "state": state, **more}
    if percent is not None:
        g["estimate"] = {"percent": percent, "end": "2026-12-02"}
    g["steps"] = steps if steps is not None else [
        {"name": "gate 3", "state": "done"},
        {"name": "gate 9", "state": "waits-human", "weight": 2, "who": "dion",
         "links": ["https://github.com/acme/agent-bus/pull/329"]},
        {"name": "report", "state": "open"},
    ]
    return g


def goals_ack(seq: int, at: float = NOW) -> str:
    return ack("GOALS", GOALS_CONSUMER, seq, at)


def view_with(*records: tuple[str, bytes]) -> View:
    """A session's view: the fleet of test_asks_stats (A owned by dion and trusting carol,
    B owned by carol), A a member of dev, B of ops; and the given goal records delivered on
    this login's goals consumer. Its reader reads (View.bus)."""
    v = View("presence")
    v.fleet = fleet_with()
    for seq, (channel, agent) in enumerate((("dev", A), ("ops", B)), 100):
        v.fleet.on_delivery(f"presence.member.{channel}.{agent}", encode_claim(),
                            ack("PRESENCE", "console", seq, NOW), "PRESENCE", "console")
    for seq, (subject, body) in enumerate(records, 1):
        v.goal_book.on_delivery(subject, body, goals_ack(seq), GOALS_CONSUMER)
    v.bus = lambda: {"state": "reading"}  # type: ignore[method-assign]
    return v


def answer(v: View, anchor: str | None, by: str = "home", scope: str = "everyone") -> dict:
    """View.goals with the operator's anchor (the login's own record) set by hand."""
    v.anchor = lambda: anchor  # type: ignore[method-assign]
    return v.goals(by, scope)


def keys(doc: dict) -> list[str]:
    return sorted(g["key"] for gr in doc["groups"] for g in gr["goals"])


def test_the_record_decodes_with_the_estimates_author_and_ms_times() -> None:
    """RT-6.43 step 13: the estimate's by and at, unset, are the record's; the weight left out is 1."""
    rec = decode_record(record("dev", NOW, goal()))
    g = rec["goals"][0]
    assert rec["home"] == "dev" and g["estimate"]["by"] == A and g["estimate"]["at"] == rec["at"]
    assert [s["weight"] for s in g["steps"]] == [1, 2, 1]
    assert g["steps"][1]["links"] == ["https://github.com/acme/agent-bus/pull/329"]
    # Go's omitempty and nil slices: empty strings and null lists are "none"
    loose = decode_record(record("dev", NOW, goal(repo="", start="", steps=None) | {"steps": None}))
    assert loose["goals"][0]["repo"] is None and loose["goals"][0]["steps"] == []


@pytest.mark.parametrize("bad", [
    {"extra": 1},
    {"state": "finished"},
    {"state": "paused"},                       # #785: a paused goal says why
    {"state": "paused", "why": "  "},
    {"state": "paused", "why": "x" * 201},
    {"state": "paused", "why": "two\nlines"},
    {"state": "active", "why": "only paused has one"},
    {"estimate": {"percent": 101}},
    {"estimate": {"percent": True}},
    {"estimate": {"percent": 5, "end": "2026-02-30"}},
    {"estimate": {"percent": 5, "at": "2026-11-28 23:00:00Z"}},
    {"estimate": {"percent": 5, "end": 0}},
    {"title": "a‮title"},
    {"title": "x" * 201},
    {"title": "   "},
    {"repo": 0},
    {"repo": "not a repo"},
    {"start": False},
    {"steps": {}},
    {"steps": [{"name": "s", "state": "blocked"}]},
    {"steps": [{"name": "s", "state": "open", "links": ["http://example.org/"]}]},
    {"steps": [{"name": "s", "state": "open", "links": ["https://u@example.org/"]}]},
    {"steps": [{"name": "s", "state": "open", "links": [" https://example.org/"]}]},
    {"steps": [{"name": "s", "state": "open", "links": ["https://[abc"]}]},
    {"steps": [{"name": "s", "state": "open", "weight": 11}]},
    {"steps": [{"name": "s", "state": "open", "who": 0}]},
])
def test_a_record_outside_the_bridges_bounds_is_dropped_whole(bad: dict) -> None:
    """RT-6.43 step 13: the console's decoder holds the bridge's bounds; a record that breaks
    one is not shown at all, never in part."""
    with pytest.raises(Refused):
        decode_record(record("dev", NOW, {**goal(), **bad}))


@pytest.mark.parametrize("body", [
    b"[" * 30000,                                         # too deep for the parser
    b'{"v":1' + b"1" * 5000 + b"}",                       # a number past Python's digit limit
    b'{"v":1,"home":"d\xff"}',                            # not UTF-8
    b'{"v":true,"home":"dev","by":"a","at":"2026-11-28T23:00:00Z","goals":[{"id":"a","title":"t","state":"active"}]}',
    b'{"v":1.0,"home":"dev","by":"a","at":"2026-11-28T23:00:00Z","goals":[{"id":"a","title":"t","state":"active"}]}',
    b'{"v":1,"home":"dev","by":"","at":"2026-11-28T23:00:00Z","goals":[{"id":"a","title":"t","state":"active"}]}',
    b'{"v":1,"home":"dev","by":"  ","at":"2026-11-28T23:00:00Z","goals":[{"id":"a","title":"t","state":"active"}]}',
    b'{"v":1,"v":1,"home":"dev","by":"a","at":"2026-11-28T23:00:00Z","goals":[]}',
    # a home with a direction override or a control character (the OpenCode review)
    '{"v":1,"home":"de\u202ev","by":"a","at":"2026-11-28T23:00:00Z","goals":[{"id":"a","title":"t","state":"active"}]}'.encode(),
    '{"v":1,"home":"de\u0007v","by":"a","at":"2026-11-28T23:00:00Z","goals":[{"id":"a","title":"t","state":"active"}]}'.encode(),
])
def test_unreadable_bodies_are_refused_never_raised(body: bytes) -> None:
    """Fable's review: no input escapes the decoder as anything but Refused."""
    with pytest.raises(Refused):
        decode_record(body)


def test_a_duplicate_goal_id_another_homes_subject_and_another_consumer_are_refused() -> None:
    with pytest.raises(Refused):
        decode_record(record("dev", NOW, goal(), goal()))
    book = GoalBook()
    assert not book.on_delivery("goals.ops.v1", record("dev", NOW, goal()), goals_ack(1), GOALS_CONSUMER)
    assert not book.on_delivery("other.dev.v1", record("dev", NOW, goal()), goals_ack(2), GOALS_CONSUMER)
    assert book.refused == 2 and book.homes() == []
    # another stream's or another consumer's delivery is not a goal record
    assert not book.on_delivery("goals.dev.v1", record("dev", NOW, goal()),
                                ack("PRESENCE", GOALS_CONSUMER, 3, NOW), GOALS_CONSUMER)
    assert not book.on_delivery("goals.dev.v1", record("dev", NOW, goal()),
                                ack("GOALS", "another", 4, NOW), GOALS_CONSUMER)


def test_a_repeated_or_late_sequence_keeps_the_newest_as_the_state() -> None:
    """A replay of a sequence held already is no new update; one that arrives late goes into
    the trend in its place and leaves the newest record the home's state."""
    book = GoalBook()
    assert book.on_delivery("goals.dev.v1", record("dev", NOW, goal(percent=50)), goals_ack(5), GOALS_CONSUMER)
    assert not book.on_delivery("goals.dev.v1", record("dev", NOW, goal(percent=99)), goals_ack(5), GOALS_CONSUMER)
    assert book.on_delivery("goals.dev.v1", record("dev", NOW - 60, goal(percent=40)), goals_ack(3), GOALS_CONSUMER)
    assert book.newest("dev")["goals"][0]["estimate"]["percent"] == 50
    assert [p.goals["plan-b"][0] for p in book.points("dev")] == [40, 50]


def test_the_homes_are_capped() -> None:
    book = GoalBook()
    for i in range(goals.HOMES_MAX + 3):
        book.on_delivery(f"goals.h{i}.v1", record(f"h{i}", NOW, goal()), goals_ack(i + 1), GOALS_CONSUMER)
    assert len(book.homes()) == goals.HOMES_MAX


def test_without_a_record_the_answer_is_empty_with_its_reason() -> None:
    """#326, Fable's L1: three reasons — not reading, all refused, none arrived (the login
    service has the goal records off, or no home keeps one); never a goal at 0."""
    v = view_with()
    doc = answer(v, "dion")
    assert doc["groups"] == [] and "finished" not in doc
    assert doc["reading"]["records"] == 0 and "goal records off" in doc["reading"]["reason"] and "no channel" in doc["reading"]["reason"]
    v.goal_book.on_delivery("goals.dev.v1", b"{}", goals_ack(9), GOALS_CONSUMER)
    assert "all were refused" in answer(v, "dion")["reading"]["reason"]
    v.bus = lambda: {"state": "waiting: for the login's record"}  # type: ignore[method-assign]
    assert "not reading the bus" in answer(v, "dion")["reading"]["reason"]


def test_only_the_homes_in_view_and_the_scopes_homes_are_shown() -> None:
    """RT-6.43 step 13: a home's goals only when this login's presence consumer delivers that
    home (Fleet.channels, the login service's rule for the person, the owner's decision of
    2026-11-29); the scopes are the agents list's. A home out of view counts no record."""
    v = view_with(("goals.dev.v1", record("dev", NOW, goal())),
                  ("goals.ops.v1", record("ops", NOW, goal("audit"), by=B)),
                  ("goals.hidden.v1", record("hidden", NOW, goal("secret"))))
    doc = answer(v, "dion", scope="everyone")
    assert keys(doc) == ["dev/plan-b", "ops/audit"] and doc["reading"]["records"] == 2
    assert keys(answer(v, "dion", scope="mine")) == ["dev/plan-b"]
    assert keys(answer(v, "dion", scope="trusting")) == ["dev/plan-b"]
    # carol owns B and A trusts her: both homes in "trusting", only ops in "mine"
    assert keys(answer(v, "carol~x", scope="mine")) == ["ops/audit"]
    assert keys(answer(v, "carol~x", scope="trusting")) == ["dev/plan-b", "ops/audit"]
    assert answer(v, "carol~x")["counts"] == {"mine": 1, "trusting": 2, "everyone": 2}
    # without the anchor nothing is "mine"
    assert keys(answer(v, None, scope="mine")) == []


def test_a_home_that_drops_out_of_view_drops_off_the_page() -> None:
    """RT-6.43 step 13: shown while the presence consumer delivers the home; once its
    memberships are older than 24 h it is no home in view and its goals go."""
    from choirbus import natsbus
    v = view_with(("goals.ops.v1", record("ops", NOW, goal("audit"), by=B)))
    assert keys(answer(v, "dion")) == ["ops/audit"]
    later = NOW + natsbus.MAX_AGE_SEC + 60
    v.fleet.on_delivery(f"presence.member.dev.{A}", encode_claim(),
                        ack("PRESENCE", "console", 500, later), "PRESENCE", "console")
    assert "ops" not in v.fleet.channels()
    assert keys(answer(v, "dion")) == []


def test_the_card_names_who_estimated_and_marks_stale_and_waits_on_you() -> None:
    """RT-6.43 step 13: percent and end are the record's own estimate, with who and when; a goal
    without one is n/a (null), never 0; older than two hours is stale; a waits-human step whose
    who is the operator's anchor waits on the operator."""
    old = NOW - 3 * 3600
    v = view_with(("goals.dev.v1", record("dev", old, goal(), goal("next", "proposed", None))))
    doc = answer(v, "dion")
    [group] = doc["groups"]
    plan, proposed = group["goals"]
    assert plan["estimate"] == {"percent": 64, "end": "2026-12-02", "by": A,
                                "byName": "agent-a", "byAlias": "", "at": int(old) * 1000}
    # #522: no readable name in the writer's attest record: none beside the hash
    assert plan["writtenByAlias"] == ""
    assert plan["stale"] is True and plan["waitsOnYou"] == 1
    assert (plan["owner"], plan["ownerKey"]) == ("dion", "dion")
    assert proposed["state"] == "proposed" and proposed["estimate"] is None
    assert answer(v, "carol~x")["groups"][0]["goals"][0]["waitsOnYou"] == 0
    assert answer(v, None)["groups"][0]["goals"][0]["waitsOnYou"] is None
    # RT-6.43 step 13: a record an agent of another owner wrote is data for the operator, never
    # a step that waits on them, and the card says whose agent wrote it
    assert plan["foreign"] is False
    other = answer(v, "carol~x")["groups"][0]["goals"][0]
    assert other["foreign"] is True and other["owner"] == "dion"
    assert answer(v, None)["groups"][0]["goals"][0]["foreign"] is None
    # a waits-human step that names the operator, in a record of an agent of another owner: still
    # no step that waits on the operator (the branch is the guard, not who's value)
    mine = answer(v, "dion")["groups"][0]["goals"][0]
    assert mine["foreign"] is False and mine["waitsOnYou"] == 1
    carols = view_with(("goals.dev.v1", record("dev", NOW, goal(), by=B)))   # B is carol's agent
    theirs = answer(carols, "dion")["groups"][0]["goals"][0]
    assert theirs["foreign"] is True and theirs["waitsOnYou"] == 0
    fresh = view_with(("goals.dev.v1", record("dev", NOW - 60, goal())))
    assert answer(fresh, "dion")["groups"][0]["goals"][0]["stale"] is False


def test_the_history_gives_the_trend_the_pace_and_the_finished_goals_in_their_group() -> None:
    """#326: the older records of a home are the trend; the pace counts the steps the records
    state as done since a day ago; #785: done and dropped goals stay in their group, after the
    unfinished ones."""
    steps0 = [{"name": "a", "state": "open"}, {"name": "b", "state": "open"}]
    steps1 = [{"name": "a", "state": "done"}, {"name": "b", "state": "in-check"}]
    steps2 = [{"name": "a", "state": "done"}, {"name": "b", "state": "done"}]
    v = view_with(
        ("goals.dev.v1", record("dev", NOW - 30 * 3600, goal(percent=10, steps=steps0))),
        ("goals.dev.v1", record("dev", NOW - 20 * 3600, goal(percent=None, steps=steps1))),
        ("goals.dev.v1", record("dev", NOW - 60, goal(percent=90, steps=steps2), goal("old", "done"))))
    doc = answer(v, "dion", by="none")
    plan, old = doc["groups"][0]["goals"]
    assert [p["percent"] for p in plan["trend"]] == [10, None, 90]
    assert plan["pace"] == {"steps": 2, "since": int(NOW - 30 * 3600) * 1000}
    assert old["id"] == "old" and old["state"] == "done"
    assert doc["counts"]["everyone"] == 1 and doc["reading"]["records"] == 3
    assert doc["groups"][0]["label"] == "All goals"


def test_groups_by_repo_and_owner_and_an_unknown_grouping_is_refused() -> None:
    """Fable's L5: the Owner group is keyed by the owner's anchor, labelled by the name."""
    v = view_with(("goals.dev.v1", record("dev", NOW, goal(repo="acme/agent-bus"), goal("x"))),
                  ("goals.ops.v1", record("ops", NOW, goal("audit"), by=B)))
    by_repo = answer(v, "dion", by="repo")["groups"]
    assert sorted(g["label"] for g in by_repo) == ["acme/agent-bus", "no repo"]
    by_owner = answer(v, "dion", by="owner")["groups"]
    assert sorted((g["key"], g["label"]) for g in by_owner) == [("carol~x", "carol"), ("dion", "dion")]
    with pytest.raises(ValueError):
        answer(v, "dion", by="status")
    with pytest.raises(ValueError):
        answer(v, "dion", scope="all")


def test_the_history_per_home_is_bounded_and_reduced() -> None:
    """Fable's M3: the newest record in full, every update as a reduced point."""
    book = GoalBook()
    for seq in range(1, goals.HISTORY_MAX + 20):
        book.on_delivery("goals.dev.v1", record("dev", NOW + seq, goal()), goals_ack(seq, NOW + seq),
                         GOALS_CONSUMER)
    assert book.updates("dev") == goals.HISTORY_MAX
    point = book.points("dev")[-1]
    assert point.goals == {"plan-b": (64, "2026-12-02", frozenset({"gate 3"}))}
    # older than every update kept: not taken
    assert not book.on_delivery("goals.dev.v1", record("dev", NOW, goal()), goals_ack(1), GOALS_CONSUMER)


def test_a_paused_goal_keeps_its_why_and_sorts_after_the_active_ones() -> None:
    """#785: a paused goal carries its reason to the page and counts as unfinished; within a
    group the goals come active, proposed, paused, done, dropped, the finished newest first;
    a group with only finished goals comes after those with unfinished ones."""
    v = view_with(
        ("goals.dev.v1", record("dev", NOW - 60,
                                goal("d-old", "done"), goal("paused", "paused") | {"why": "waits for 0.116.0"},
                                goal("prop", "proposed"), goal("act", "active"), goal("drop", "dropped"))),
        ("goals.ops.v1", record("ops", NOW - 60, goal("gone", "done", steps=[]), by=B)))
    doc = answer(v, "dion", scope="everyone")
    assert [gr["key"] for gr in doc["groups"]] == ["dev", "ops"]
    goals = doc["groups"][0]["goals"]
    assert [g["id"] for g in goals] == ["act", "prop", "paused", "d-old", "drop"]
    assert goals[2]["why"] == "waits for 0.116.0" and goals[0]["why"] is None
    assert doc["counts"]["everyone"] == 3
