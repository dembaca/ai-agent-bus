"""Auto mode's refusals of the turn (#650, RT-6.13 step 8): the in-memory record, its bounds,
and the hook API routes the PermissionDenied and Stop hooks use."""
from __future__ import annotations

import asyncio
import time

import pytest

from choirbus import asks, denials, hookapi

BOT = "b" * 26


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    denials.turn_started()
    yield
    denials.turn_started()


def test_a_refusal_is_kept_bounded_and_without_control_characters():
    denials.add("Bash", "a\x00b\x1b[31m" + "x " * 200, 7, 1000)
    (d,) = denials.pending()
    assert d["tool"] == "Bash" and d["reason"] == "" and d["at_ms"] == 1000
    assert "\x00" not in d["preview"] and "\x1b" not in d["preview"] and len(d["preview"]) == 300


def test_at_most_ten_the_oldest_dropped():
    for i in range(13):
        denials.add("Bash", f"cmd {i}", "no", i)
    kept = denials.pending()
    assert len(kept) == 10 and kept[0]["preview"] == "cmd 3" and kept[-1]["preview"] == "cmd 12"


def test_a_new_turn_clears_and_reminded_hides():
    denials.add("Write", "/x", "no", 1)
    denials.reminded()
    assert denials.pending() == []
    denials.turn_started()
    denials.add("Write", "/y", "no", 2)
    assert [d["preview"] for d in denials.pending()] == ["/y"]  # the mark went with the turn


def _call(route, body=None):
    return asyncio.run(route(None, {}, body or {}))  # type: ignore[arg-type]


def test_the_routes_refuse_a_bad_body_and_keep_a_good_one(monkeypatch):
    with pytest.raises(hookapi.BadRequest):
        _call(hookapi.denied_post, {"tool": "Bash", "preview": 3, "reason": ""})
    assert _call(hookapi.denied_post, {"tool": "Bash", "preview": "rm x", "reason": "no"}) == (200, {})
    monkeypatch.setattr(hookapi, "_uid", _uid)
    status, body = _call(hookapi.denied_get)
    assert status == 200 and body["asked_after"] is False
    assert [d["tool"] for d in body["denied"]] == ["Bash"]
    assert _call(hookapi.denied_reminded) == (200, {})
    assert _call(hookapi.denied_get)[1] == {"denied": [], "asked_after": False}


async def _uid(client):
    return BOT


def test_asked_after_follows_the_sessions_asks(monkeypatch):
    monkeypatch.setattr(hookapi, "_uid", _uid)
    asks.add(BOT, "a" * 26, "dembaca", at=time.time() - 60)  # an ask before the refusal
    _call(hookapi.denied_post, {"tool": "Bash", "preview": "rm x", "reason": "no"})
    assert _call(hookapi.denied_get)[1]["asked_after"] is False
    asks.add(BOT, "c" * 26, "dembaca")  # after it
    assert _call(hookapi.denied_get)[1]["asked_after"] is True


def test_a_queued_ask_counts_too(monkeypatch):
    monkeypatch.setattr(hookapi, "_uid", _uid)
    _call(hookapi.denied_post, {"tool": "Bash", "preview": "rm x", "reason": "no"})
    asks.enqueue(BOT, "dembaca", {"question": "may I?"})
    assert _call(hookapi.denied_get)[1]["asked_after"] is True


def test_the_routes_are_in_the_table():
    for method, path in (("POST", "/v1/denied"), ("GET", "/v1/denied"), ("POST", "/v1/denied/reminded")):
        assert (method, path) in hookapi._ROUTES


def test_a_preview_that_may_carry_a_secret_is_hidden_or_redacted():
    """#650, cqv6's review: the Stop hook tells the agent to name the refused action on the bus,
    so the preview and the reason pass the tool error lines' secret rule first, and a URL loses
    its query and fragment."""
    denials.turn_started()
    denials.add("Bash", "curl -H 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456' https://x.test/", "r", 1)
    denials.add("Bash", "mysql --password=hunter2 db", "auto mode: credentials", 2)
    denials.add("WebFetch", "https://api.test/v1?token=SECRET#frag", "exfil", 3)
    denials.add("Bash", "git push --force origin main", "force push", 4)
    got = denials.pending()
    assert "abcdefghijklmnopqrstuvwxyz123456" not in got[0]["preview"]
    assert got[1]["preview"] == denials.HIDDEN
    assert "SECRET" not in got[2]["preview"] and "frag" not in got[2]["preview"]
    assert got[3]["preview"] == "git push --force origin main" and got[3]["reason"] == "force push"


def test_a_urls_userinfo_is_redacted_too():
    """#650, cqv6's nit: a token in a URL's userinfo survives the query strip, and the secret
    rule (a URL's `user:pw@`) redacts it."""
    denials.turn_started()
    denials.add("Bash", "git clone https://bob:ghp_tok3nV4lue@git.example/x.git", "r", 1)
    denials.add("WebFetch", "https://alice:s3cr3tpw@api.example/v1/x", "r", 2)
    for got in denials.pending():
        assert "ghp_tok3nV4lue" not in got["preview"] and "s3cr3tpw" not in got["preview"], got
