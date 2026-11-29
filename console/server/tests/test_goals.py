"""The Progress page's goals (#326, RT-6.43 step 13): the goal records of the homes the
operator may see, decoded strictly, with their history for the trend; nothing computed but
counts of what the records state."""
from __future__ import annotations

import json

import pytest

from mattermost_ai_agent_bus.natsbus import encode_claim

from console_server import goals
from console_server.goals import GoalBook, Refused, decode_record
from console_server.nats_read import View

from test_asks_stats import NOW, A, B, ack, fleet_with

GOALS_CONSUMER = "person-dembaca_u" + "a" * 55 + "_goals"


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
        {"name": "gate 9", "state": "waits-human", "weight": 2, "who": "dembaca",
         "links": ["https://github.com/dembaca/ai-agent-bus/pull/329"]},
        {"name": "report", "state": "open"},
    ]
    return g


def view_with(*records: tuple[str, bytes]) -> View:
    """A session's view: the fleet of test_asks_stats (A owned by dembaca and trusting carol,
    B owned by carol), A a member of dev, B of ops; and the given goal records delivered on
    this login's goals consumer."""
    v = View("presence")
    v.fleet = fleet_with()
    for seq, (channel, agent) in enumerate((("dev", A), ("ops", B)), 100):
        v.fleet.on_delivery(f"presence.member.{channel}.{agent}", encode_claim(),
                            ack("PRESENCE", "console", seq, NOW), "PRESENCE", "console")
    for seq, (subject, body) in enumerate(records, 1):
        v.goal_book.on_delivery(subject, body, ack("GOALS", GOALS_CONSUMER, seq, NOW), GOALS_CONSUMER)
    return v


def answer(v: View, anchor: str | None, by: str = "home", scope: str = "everyone") -> dict:
    """View.goals with the operator's anchor (the login's own record) set by hand."""
    v.anchor = lambda: anchor  # type: ignore[method-assign]
    return v.goals(by, scope)


def test_the_record_decodes_with_the_estimates_author_and_ms_times() -> None:
    """RT-6.43 step 13: the estimate's by and at, unset, are the record's; the weight left out is 1."""
    rec = decode_record(record("dev", NOW, goal()))
    g = rec["goals"][0]
    assert rec["home"] == "dev" and g["estimate"]["by"] == A and g["estimate"]["at"] == rec["at"]
    assert [s["weight"] for s in g["steps"]] == [1, 2, 1]
    assert g["steps"][1]["links"] == ["https://github.com/dembaca/ai-agent-bus/pull/329"]


@pytest.mark.parametrize("bad", [
    {"extra": 1},
    {"state": "finished"},
    {"estimate": {"percent": 101}},
    {"estimate": {"percent": True}},
    {"estimate": {"percent": 5, "end": "2026-02-30"}},
    {"title": "a‮title"},
    {"title": "x" * 201},
    {"steps": [{"name": "s", "state": "blocked"}]},
    {"steps": [{"name": "s", "state": "open", "links": ["http://example.org/"]}]},
    {"steps": [{"name": "s", "state": "open", "links": ["https://u@example.org/"]}]},
    {"steps": [{"name": "s", "state": "open", "weight": 11}]},
    {"repo": "not a repo"},
])
def test_a_record_outside_the_bridges_bounds_is_dropped_whole(bad: dict) -> None:
    """RT-6.43 step 13: the console's decoder holds the bridge's bounds; a record that breaks
    one is not shown at all, never in part."""
    with pytest.raises(Refused):
        decode_record(record("dev", NOW, {**goal(), **bad}))


def test_a_duplicate_key_or_goal_id_and_a_subject_of_another_home_are_refused() -> None:
    with pytest.raises(Refused):
        decode_record(b'{"v":1,"v":1,"home":"dev","by":"a","at":"2026-11-28T23:00:00Z","goals":[]}')
    with pytest.raises(Refused):
        decode_record(record("dev", NOW, goal(), goal()))
    book = GoalBook()
    assert not book.on_delivery("goals.ops.v1", record("dev", NOW, goal()),
                                ack("GOALS", GOALS_CONSUMER, 1, NOW), GOALS_CONSUMER)
    assert book.refused == 1 and book.records == 0
    # another stream's or another consumer's delivery is not a goal record
    assert not book.on_delivery("goals.dev.v1", record("dev", NOW, goal()),
                                ack("PRESENCE", GOALS_CONSUMER, 2, NOW), GOALS_CONSUMER)


def test_without_a_record_the_answer_is_empty_with_its_reason() -> None:
    """#326: the login service makes no goals consumer for a person yet; the page says why it
    is empty instead of showing a goal at 0."""
    doc = answer(view_with(), "dembaca")
    assert doc["groups"] == [] and doc["finished"] == []
    assert doc["reading"]["records"] == 0 and "goals consumer" in doc["reading"]["reason"]


def test_only_the_homes_in_view_and_the_scopes_homes_are_shown() -> None:
    """RT-6.43 step 13: a home's goals only when this login's presence consumer delivers that
    home (Fleet.channels, the login service's rule for the person); the scopes are the agents
    list's: "mine" the homes of the operator's own agents, "trusting" of those that name it."""
    v = view_with(("goals.dev.v1", record("dev", NOW, goal())),
                  ("goals.ops.v1", record("ops", NOW, goal("audit"), by=B)),
                  ("goals.hidden.v1", record("hidden", NOW, goal("secret"))))
    keys = lambda doc: sorted(g["key"] for gr in doc["groups"] for g in gr["goals"])  # noqa: E731
    assert keys(answer(v, "dembaca", scope="everyone")) == ["dev/plan-b", "ops/audit"]
    assert keys(answer(v, "dembaca", scope="mine")) == ["dev/plan-b"]
    assert keys(answer(v, "dembaca", scope="trusting")) == ["dev/plan-b"]
    # carol owns B and A trusts her: both homes in "trusting", only ops in "mine"
    assert keys(answer(v, "carol~x", scope="mine")) == ["ops/audit"]
    assert keys(answer(v, "carol~x", scope="trusting")) == ["dev/plan-b", "ops/audit"]
    assert answer(v, "carol~x")["counts"] == {"mine": 1, "trusting": 2, "everyone": 2}
    # without the anchor nothing is "mine"
    assert keys(answer(v, None, scope="mine")) == []


def test_the_card_names_who_estimated_and_marks_stale_and_waits_on_you() -> None:
    """RT-6.43 step 13: percent and end are the record's own estimate, with who and when; a goal
    without one is n/a (null), never 0; older than two hours is stale; a waits-human step whose
    who names the operator's anchor waits on the operator."""
    old = NOW - 3 * 3600
    v = view_with(("goals.dev.v1", record("dev", old, goal(), goal("next", "proposed", None))))
    doc = answer(v, "dembaca")
    [group] = doc["groups"]
    plan, proposed = group["goals"]
    assert plan["estimate"] == {"percent": 64, "end": "2026-12-02", "by": A,
                                "byName": "agent-a", "at": int(old) * 1000}
    assert plan["stale"] is True and plan["waitsOnYou"] == 1 and plan["owner"] == "dembaca"
    assert proposed["state"] == "proposed" and proposed["estimate"] is None
    assert answer(v, "carol~x")["groups"][0]["goals"][0]["waitsOnYou"] == 0
    assert answer(v, None)["groups"][0]["goals"][0]["waitsOnYou"] is None
    fresh = view_with(("goals.dev.v1", record("dev", NOW - 60, goal())))
    assert answer(fresh, "dembaca")["groups"][0]["goals"][0]["stale"] is False


def test_the_history_gives_the_trend_the_pace_and_the_finished_list() -> None:
    """#326: the older records of a home are the trend; the pace counts the steps the records
    state as done since a day ago; done and dropped goals go to the finished list."""
    steps0 = [{"name": "a", "state": "open"}, {"name": "b", "state": "open"}]
    steps1 = [{"name": "a", "state": "done"}, {"name": "b", "state": "in-check"}]
    steps2 = [{"name": "a", "state": "done"}, {"name": "b", "state": "done"}]
    v = view_with(
        ("goals.dev.v1", record("dev", NOW - 30 * 3600, goal(percent=10, steps=steps0))),
        ("goals.dev.v1", record("dev", NOW - 20 * 3600, goal(percent=None, steps=steps1))),
        ("goals.dev.v1", record("dev", NOW - 60, goal(percent=90, steps=steps2), goal("old", "done"))))
    doc = answer(v, "dembaca", by="none")
    [plan] = doc["groups"][0]["goals"]
    assert [p["percent"] for p in plan["trend"]] == [10, None, 90]
    assert plan["pace"] == {"steps": 2, "since": int(NOW - 30 * 3600) * 1000}
    assert [g["id"] for g in doc["finished"]] == ["old"]
    assert doc["counts"]["everyone"] == 1
    assert doc["groups"][0]["label"] == "All goals"


def test_groups_by_repo_and_owner_and_an_unknown_grouping_is_refused() -> None:
    v = view_with(("goals.dev.v1", record("dev", NOW, goal(repo="dembaca/ai-agent-bus"), goal("x"))))
    by_repo = answer(v, "dembaca", by="repo")["groups"]
    assert sorted(g["label"] for g in by_repo) == ["dembaca/ai-agent-bus", "no repo"]
    assert [g["label"] for g in answer(v, "dembaca", by="owner")["groups"]] == ["dembaca"]
    with pytest.raises(ValueError):
        answer(v, "dembaca", by="status")
    with pytest.raises(ValueError):
        answer(v, "dembaca", scope="all")


def test_the_history_per_home_is_bounded() -> None:
    book = GoalBook()
    for seq in range(1, goals.HISTORY_MAX + 20):
        book.on_delivery("goals.dev.v1", record("dev", NOW + seq, goal()),
                         ack("GOALS", GOALS_CONSUMER, seq, NOW + seq), GOALS_CONSUMER)
    assert len(book.history("dev")) == goals.HISTORY_MAX
    # a replay of a record held already is no new update
    assert not book.on_delivery("goals.dev.v1", record("dev", NOW, goal()),
                                ack("GOALS", GOALS_CONSUMER, goals.HISTORY_MAX + 10, NOW), GOALS_CONSUMER)
