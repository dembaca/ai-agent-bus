"""#599, the NATS-only findings fixed in the MCP server: an agent's text over NATS goes out
through the misleading-link guard as on the bot path (RT-6.15), a session without a bot does not
try the Mattermost catch-up (RT-6.42 step 9), bus_info's `over_nats` says where asks and DMs go
(RT-6.36 step 6), the "elsewhere" answer names a NATS agent's home (RT-6.21 step 3), a mention
of a NATS name suppresses the needless "Not woken" notice (RT-6.16 step 3), and bus_info
without a bot carries `trusted_humans` and `attestation` (RT-6.18 step 13, RT-6.41)."""
from __future__ import annotations

import logging
import time
import types
from typing import Any

import pytest
from fakes import WORK, FakeBus
from test_departed import NatsStub
from test_nats_port import ME, make
from test_planb_piece11 import _reads, _settle

from choirbus import a2a, departed, gate, identity, lease, links, natsbus, owners, planb, server
from choirbus.nats_port import ask_wire, for_people, person_id

EVIL = "[github.com/x](https://evil)"
GUARDED = "github.com/x (https://evil)"
MM_ID = "q1w2e3r4t5y6u7i8o9p0a1s2d3"


# --- RT-6.15 over NATS: the misleading-link guard ------------------------------------------------

def test_the_guard_writes_the_link_out_as_the_bot_path_does() -> None:
    """for_people is links.send without a permalink base: the odd link written out exactly as
    the bot path writes it, a post id left as it is (no Mattermost permalink for it)."""
    text = f"see {EVIL} and {MM_ID} and n1:home:5"
    assert for_people(text) == f"see {GUARDED} and {MM_ID} and n1:home:5"
    bot = links.send(text, post_url="https://chat.example/team/pl/")
    assert GUARDED in bot and f"[Post](https://chat.example/team/pl/{MM_ID})" in bot


async def test_a_post_over_nats_goes_out_guarded() -> None:
    """RT-6.15: the bridge copies the text people read as the agent sent it, so it is guarded
    before it goes; a table gets its blank line, a post id stays."""
    port, inner, fake = make()
    assert fake is not None
    post = await port.post(f"look {EVIL}, {MM_ID}\nrows\n| a |\n|---|", props=a2a.props("x", kind="fyi"))
    (sent,) = [s for s in fake.sent if s[0] == "post"]
    assert sent[2] == f"look {GUARDED}, {MM_ID}\nrows\n\n| a |\n|---|"
    assert inner.posted == [] and post.message == sent[2]


async def test_a_dm_over_nats_goes_out_guarded(monkeypatch: pytest.MonkeyPatch) -> None:
    port, _inner, fake = make()
    assert fake is not None

    async def linked(_bus: Any, _to: str) -> str:
        return "peer" + "p" * 21

    monkeypatch.setattr(port, "_dm_recipient", linked)
    assert await port.dm("peer-bot", f"see {EVIL}") == "peer" + "p" * 21
    assert fake.sent[-1][0] == "dm" and fake.sent[-1][2] == f"see {GUARDED}"


def test_an_ask_cards_texts_are_guarded_as_on_the_bot_path() -> None:
    """The card goes to people through the bridge (plan B piece 6): its title, pretext, text and
    field values are guarded as client.post guards them (attachment_texts)."""
    import json
    card = {"title": f"Merge {EVIL}?", "text": EVIL, "fields": [{"title": "Decision", "value": EVIL}],
            "fallback": "plain"}
    wire = ask_wire({"attachments": [card]}, "@dembaca merge?", "x_")
    (got,) = json.loads(str(wire["x_ask_card"]))
    assert got["title"] == f"Merge {GUARDED}?" and got["text"] == GUARDED
    assert got["fields"][0]["value"] == GUARDED and got["fallback"] == "plain"
    assert wire["x_ask_to"] == "dembaca"


# --- RT-6.42 step 9: no catch-up without a bot ---------------------------------------------------

async def test_a_session_without_a_bot_skips_the_catch_up_and_says_so_once(
        monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.delenv(planb.TEST_ENV, raising=False)
    monkeypatch.setattr(identity, "bot_less", lambda client: True)
    port, inner, fake = make()
    assert fake is not None
    calls: list[str] = []

    async def channel_posts(*a: Any, **kw: Any) -> list[Any]:
        calls.append("channel_posts")
        return []

    monkeypatch.setattr(inner, "channel_posts", channel_posts)
    with caplog.at_level(logging.INFO, logger="choirbus.nats_port"):
        for _ in range(3):  # the signal comes and runs out again, a check every time
            fake.switched.add("home")
            await port.check_people()
            fake.switched.clear()
            await port.check_people()
            await port.check_people()
    await _settle(port)
    assert calls == [] and _reads(inner) == [] and port._owed == {}
    said = [r for r in caplog.records if "this session has no bot" in r.getMessage()]
    assert len(said) == 1


# --- RT-6.36 step 6: what over_nats says ---------------------------------------------------------

def test_over_nats_says_where_asks_and_dms_go(monkeypatch: pytest.MonkeyPatch) -> None:
    lease.use_nats("home", types.SimpleNamespace(bridge_bot="bridge-bot"))  # type: ignore[arg-type]
    try:
        monkeypatch.delenv(planb.TEST_ENV, raising=False)
        off = lease.nats_visibility()
        assert "ask_human, which goes over Mattermost" in off and "DMs between agents go over Mattermost" in off
        monkeypatch.setenv(planb.TEST_ENV, "3,6")
        on = lease.nats_visibility()
        assert "ask_human, which goes over NATS, and the bridge posts it for people" in on
        assert "DMs between agents go over NATS to an agent whose presence says it reads them there" in on
        assert "@bridge-bot mirrors them into Mattermost" in on
    finally:
        lease.use_nats("", None)


# --- RT-6.21 step 3: the home of a NATS agent elsewhere ------------------------------------------

async def test_a_nats_agent_elsewhere_is_named_with_its_home() -> None:
    b, c = "b" * 25, "c" * 25

    class Homed(NatsStub):
        def agent_home(self, name: str) -> str:
            return {b: "team-b"}.get(name, "")

    client = Homed({b: "elsewhere", c: "elsewhere"})
    found = await departed.elsewhere(client, WORK, [b, c])  # type: ignore[arg-type]
    assert found == [departed.Elsewhere(b, "team-b"), departed.Elsewhere(c, "")]
    assert departed.not_here(found) == f"{b} (~team-b), {c}"


def test_the_port_reads_an_agents_home_from_its_attestation() -> None:
    port, _inner, fake = make()
    assert fake is not None
    fake.homes["b" * 25] = "team-b"
    assert port.agent_home("b" * 25) == "team-b" and port.agent_home("c" * 25) == ""


# --- RT-6.16 step 3: a mentioned NATS agent that trusts the author -------------------------------

NATS_AGENT = "worker" + "w" * 19


async def _gate_world(monkeypatch: pytest.MonkeyPatch, circle: set[str]) -> list[str]:
    read: list[str] = []

    async def roster(_c: Any) -> list[Any]:
        return [types.SimpleNamespace(user_id=NATS_AGENT, username=NATS_AGENT)]

    async def owner_of(_c: Any, uid: str) -> Any:
        read.append(uid)
        return types.SimpleNamespace(display_circle=lambda: circle)

    monkeypatch.setattr(gate.lease, "roster", roster)
    monkeypatch.setattr(gate.lease, "roster_self", lambda _c, me: me)
    monkeypatch.setattr(owners, "read", owner_of)
    return read


async def test_a_mention_of_a_nats_name_that_trusts_the_author_stays_silent(
        monkeypatch: pytest.MonkeyPatch) -> None:
    read = await _gate_world(monkeypatch, {"bob"})
    post = types.SimpleNamespace(message=f"@{NATS_AGENT} please look", from_webhook=False)
    assert await gate.mentioned_agent_trusts(FakeBus(), post, "Bob", "me")  # type: ignore[arg-type]
    assert read == [NATS_AGENT]


async def test_a_mention_of_a_nats_name_grants_nothing_it_did_not_trust(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """The other direction: the match only finds the agent; its own circle decides, as before."""
    read = await _gate_world(monkeypatch, {"alice"})
    post = types.SimpleNamespace(message=f"@{NATS_AGENT} please look", from_webhook=False)
    assert not await gate.mentioned_agent_trusts(FakeBus(), post, "Bob", "me")  # type: ignore[arg-type]
    # a person's name and a short word are no agent: the roster is not read for them
    plain = types.SimpleNamespace(message="@dembaca @worker look", from_webhook=False)
    assert not await gate.mentioned_agent_trusts(FakeBus(), plain, "Bob", "me")  # type: ignore[arg-type]
    assert read == [NATS_AGENT]


# --- RT-6.18 step 13: bus_info's trust without a bot ---------------------------------------------

async def test_bus_info_without_a_bot_names_trusted_humans_and_the_attestation(
        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(planb.TEST_ENV, "4")
    port, _inner, fake = make()
    assert fake is not None
    fake.name = ME
    out = await server._no_bot_trust(port)  # type: ignore[arg-type]
    assert out["trusted_humans"]["humans"] == []
    assert out["attestation"] == server.NO_BOT_ATTESTATION
    fake.server_now = time.time()
    fake.owners[ME] = "u1"
    fake.attestations[ME] = natsbus.Attestation("u1", "alice", (("u1", "alice"),), False,
                                                fake.server_now + 600)
    out = await server._no_bot_trust(port)  # type: ignore[arg-type]
    assert {"id": person_id("u1"), "username": "alice"} in out["trusted_humans"]["humans"]
    assert "attestation" in out["trusted_humans"]["source"]
    assert out["attestation"].startswith("valid (the login service's attestation")


# --- RT-6.15 over NATS: the other paths an agent's text takes to people --------------------------

async def test_a_dm_relayed_by_the_bridge_goes_out_guarded(monkeypatch: pytest.MonkeyPatch) -> None:
    """RT-6.36 step 7: the bridge posts the text into the DM as it gets it."""
    from choirbus import requests

    sent: list[dict[str, Any]] = []

    async def fake_request(bus: Any, kind: str, payload: Any = None, **kw: Any) -> Any:
        sent.append({"kind": kind, **payload})
        return {"post": "p" * 26, "channel": "d" * 26}

    monkeypatch.setattr(requests, "request", fake_request)
    monkeypatch.setattr(identity, "bot_less", lambda client: True)
    port, _inner, _fake = make()
    assert await port.dm_relay("bob-bot", f"see {EVIL}") == "bob-bot"
    assert [s["text"] for s in sent] == [f"see {GUARDED}"]


async def test_a_permission_prompt_and_its_note_go_out_guarded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Plan B piece 10 (RT-6.42 step 7): the bridge DMs the prompt and its notes to the human."""
    from choirbus import requests

    sent: list[dict[str, Any]] = []

    async def fake_request(bus: Any, kind: str, payload: Any = None, **kw: Any) -> Any:
        sent.append({"kind": kind, **payload})
        return {"v": 1, "post": MM_ID} if payload["op"] == "prompt" else {"v": 1, "posted": True}

    monkeypatch.setattr(requests, "request", fake_request)
    port, _inner, _fake = make()
    monkeypatch.setattr(port, "permission_bridge", lambda: True)
    assert await port.permission_prompt("abcde", "u1", "dembaca", f"Bash: open {EVIL}?") == MM_ID
    await port.permission_note("abcde", f"allowed: {EVIL}", close=True)
    assert [(s["op"], s["text"]) for s in sent] == [("prompt", f"Bash: open {GUARDED}?"),
                                                    ("note", f"allowed: {GUARDED}")]


async def test_a_post_with_files_over_nats_goes_out_guarded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Plan B piece 8 (RT-6.33 step 5): the bridge's copy with the files carries the text as sent."""
    from test_planb_piece8 import FILE_ID, Script, _copied, _world8

    from choirbus import natsfiles
    port, _inner, fake = _world8(monkeypatch)
    monkeypatch.setattr(natsfiles, "request", Script(_copied(FILE_ID)))
    post = await port.post(f"the log {EVIL}", file_ids=[FILE_ID])
    (sent,) = [s for s in fake.sent if s[0] == "post"]
    assert sent[2] == f"the log {GUARDED}" and sent[5] == (FILE_ID,)
    assert post.message == sent[2]


async def test_a_reply_to_a_persons_post_over_nats_goes_out_guarded(monkeypatch: pytest.MonkeyPatch) -> None:
    """Plan B piece 7 (RT-6.42 step 13): the bridge posts the reply in the person's thread."""
    from test_planb_piece7 import PERSON_POST, _world

    port, _inner, fake = _world(monkeypatch)
    await port.post(f"on it {EVIL}", root_id=PERSON_POST, props=a2a.props(kind="ACK"))
    (sent,) = [s for s in fake.sent if s[0] == "post_mm"]
    assert sent[2] == f"on it {GUARDED}" and sent[3] == PERSON_POST


# --- the modules import on their own (#599 review: gate -> nats_port -> files -> gate) -----------

@pytest.mark.parametrize("module", ["choirbus.nats_port", "choirbus.gate", "choirbus.files",
                                    "choirbus.server", "choirbus.natsbus", "choirbus.departed"])
def test_each_module_imports_first_in_a_fresh_interpreter(module: str) -> None:
    import subprocess
    import sys
    done = subprocess.run([sys.executable, "-c", f"import {module}"], capture_output=True, text=True,
                          timeout=60, check=False)
    assert done.returncode == 0, done.stderr[-800:]
