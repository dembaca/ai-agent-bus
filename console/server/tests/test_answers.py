"""A person's answer to an agent's ask from the console (RT-6.43 step 14, RT-6.11 step 8,
#285): the request's decoder, the ask it may name, the published body, and the route
`POST /v1/asks/answer` with its checks, its bounds and its log. The asks come from the
records an MCP server really publishes (`natsbus.encode_ask_record`), the body is checked
with the MCP server's own decoder (`natsbus.decode_console_answer`)."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

import pytest

from choirbus.natsbus import (OpenAsk, PresenceCard, agent_name, ask_card_sha256,
                              decode_console_answer, encode_ask_record, encode_presence)

from console_server import answers, auth, config
from console_server.app import Console
from console_server.answers import BadRequest, Request, decode_request
from console_server.fleet import ASK_EXPIRED_SEC, Fleet
from console_server.nats_read import View

NOW = time.time()
NKEY = "UDXU4RCSJNZOIQHZNWXHXORDPRTGNJAHAHFRGZNEEJCPQTT2M7NFCNF4"
A = agent_name("dion", NKEY)     # owner dion, trusts carol; home dev
B = agent_name("erin", NKEY)     # owner erin, trusts nobody; home ops
C = agent_name("mallory", NKEY)  # owner mallory, trusts nobody; home dev (a shadow)
GO_ASK = "n1:dev:2105"
ABC_ASK = "n1:dev:2106"
B_ASK = "n1:ops:7"
SITE = "http://127.0.0.1:8747"


def ack(seq: int, ts: float) -> str:
    return f"$JS.ACK.PRESENCE.console.{seq}.{seq}.{seq}.{int(ts * 1e9)}.0"


def attestation(agent: str, owner: str, trusted: list[str]) -> bytes:
    return json.dumps({"v": 1, "agent": agent, "owner": {"anchor": owner, "name": owner},
                       "trusted": [{"anchor": a, "name": a} for a in trusted],
                       "cut": False, "iat": 1, "exp": int(NOW + 900)}).encode()


def go_ask(**over: Any) -> OpenAsk:
    fields: dict[str, Any] = dict(mm=GO_ASK, kind="approval", human="dion", title="Merge #118?",
                                  asked=int(NOW) - 60, decision="Merge PR 118 into main",
                                  answers=("go", "no-go"))
    fields.update(over)
    return OpenAsk(**fields)


def abc_ask(**over: Any) -> OpenAsk:
    fields: dict[str, Any] = dict(mm=ABC_ASK, kind="question", human="dion", title="When?",
                                  asked=int(NOW) - 30, answers=("Today", "Tomorrow", "Later"))
    fields.update(over)
    return OpenAsk(**fields)


class Feed:
    """One login's presence consumer, as the fleet reads it: every delivery gets the next
    stream sequence and the server's time."""

    def __init__(self, fleet: Fleet) -> None:
        self.fleet, self.seq = fleet, 0

    def __call__(self, subject: str, data: bytes, at: float = NOW) -> bool:
        self.seq += 1
        return self.fleet.on_delivery(subject, data, ack(self.seq, at), "PRESENCE", "console")


def fleet_of(asks_a: list[OpenAsk] | None = None, release: str = "v0.111.0",
             state: str = "online", shadow: OpenAsk | None = None) -> tuple[Fleet, Feed]:
    f = Fleet()
    feed = Feed(f)
    feed(f"presence.dion.{A}", encode_presence(state, "", "agent-a",
                                               PresenceCard(release=release)))
    feed(f"presence.erin.{B}", encode_presence("online", "", "agent-b",
                                               PresenceCard(release="v0.111.0")))
    feed(f"presence.attest.{A}.v1", attestation(A, "dion", ["carol"]))
    feed(f"presence.attest.{B}.v1", attestation(B, "erin", []))
    feed(f"presence.ask.dev.{A}", encode_ask_record(
        asks_a if asks_a is not None else [go_ask(), abc_ask()], int(NOW), home="dev"))
    feed(f"presence.ask.ops.{B}", encode_ask_record(
        [OpenAsk(B_ASK, "approval", "erin", "Deploy?", int(NOW) - 10)], int(NOW), home="ops"))
    if shadow is not None:   # another agent of the home lists the same ask id
        feed(f"presence.mallory.{C}", encode_presence("online", "", "agent-c",
                                                      PresenceCard(release="v0.111.0")))
        feed(f"presence.attest.{C}.v1", attestation(C, "mallory", []))
        feed(f"presence.ask.dev.{C}", encode_ask_record([shadow], int(NOW), home="dev"))
    return f, feed


def req(ask: str = GO_ASK, choice: str = "go", card: str | None = None,
        of: OpenAsk | None = None) -> Request:
    body = {"ask": ask, "choice": choice,
            "card": card if card is not None else ask_card_sha256(of or go_ask())}
    return decode_request(json.dumps(body).encode())


class Reader:
    """The reader's seam: what was published, and the agent's record it brings back."""

    def __init__(self, view: View, anchor: str = "dion") -> None:
        self.view, self.anchor = view, anchor
        self.sent: list[tuple[Request, str]] = []
        self.ok = True
        self.refused = False         # NATS refuses the publish (#628)
        self.answer_until: int | None = None
        self.on_send: Any = None

    async def answer(self, r: Request, name: str) -> str:
        if not self.ok:
            return "unavailable"
        if self.refused:
            return "refused"
        self.sent.append((r, name))
        if self.on_send is not None:
            self.on_send()
        return "sent"


def view_of(fleet: Fleet, anchor: str = "dion") -> tuple[View, Reader]:
    view = View("presence")
    view.fleet = fleet
    reader = Reader(view, anchor)
    view.reader = reader  # type: ignore[assignment]
    return view, reader


# --- the request ----------------------------------------------------------------------------

def test_a_request_is_decoded_strictly() -> None:
    card = "a" * 64
    good = decode_request(json.dumps({"ask": "n1:dev:5", "choice": "B", "card": card}).encode())
    assert good == Request(ask="n1:dev:5", home="dev", seq=5, choice="B", card=card)
    for bad in (b"", b"[]", b"not json", b"\xff",
                json.dumps({"ask": "n1:dev:5", "choice": "go"}).encode(),                 # no card
                json.dumps({"ask": "n1:dev:5", "choice": "go", "card": card,
                            "anchor": "mallory"}).encode(),                               # unknown key
                b'{"ask":"n1:dev:5","choice":"go","card":"' + card.encode()
                + b'","choice":"no"}',                                                    # duplicate
                json.dumps({"ask": "m" * 26, "choice": "go", "card": card}).encode(),     # a Mattermost ask
                json.dumps({"ask": "n1:@dm:5", "choice": "go", "card": card}).encode(),   # a DM
                json.dumps({"ask": "n1:dev:0", "choice": "go", "card": card}).encode(),
                json.dumps({"ask": "n1:dev:5", "choice": "yes", "card": card}).encode(),
                json.dumps({"ask": "n1:dev:5", "choice": "go", "card": "A" * 64}).encode(),
                json.dumps({"ask": "n1:dev:5", "choice": "go", "card": card[:63]}).encode(),
                json.dumps({"ask": 5, "choice": "go", "card": card}).encode(),
                json.dumps({"ask": "n1:dev:5", "choice": "go", "card": card, "x": "y" * 500}).encode()):
        with pytest.raises(BadRequest):
            decode_request(bad)


def test_the_choices_are_the_protocols() -> None:
    """docs/protocol.md: go and no for no answers or two, A to D by position for three or
    four; the answer a choice stands for is what the record's `chosen` names once taken."""
    assert answers.choices(()) == ("go", "no")
    assert answers.choices(("go", "no-go")) == ("go", "no")
    assert answers.choices(("a", "b", "c")) == ("A", "B", "C")
    assert answers.choices(("a", "b", "c", "d")) == ("A", "B", "C", "D")
    assert answers.chosen_text(("Yes", "No"), "no") == "No"
    assert answers.chosen_text(("a", "b", "c"), "C") == "c"
    assert answers.chosen_text((), "go") == ""


def test_only_a_release_that_reads_answers_gets_one() -> None:
    assert answers.release_answers("0.111.0") and answers.release_answers("1.0.0")
    for older in ("0.110.9", "0.11.0", "", "v0.111.0", "0.111", "x"):
        assert not answers.release_answers(older), older


def test_the_body_is_the_mcp_servers_and_its_name_display_only() -> None:
    """The body the asking MCP server decodes: exactly its six keys, the anchor in none of
    them; a name it would refuse falls back to the username, then to "operator"."""
    r = req()
    raw = answers.body(r, answers.display_name("Dion Example", "dion"))
    assert json.loads(raw) == {"v": 1, "kind": "answer", "ask": 2105, "choice": "go",
                               "card": r.card, "name": "Dion Example"}
    assert decode_console_answer(raw).ask == 2105
    assert answers.display_name("‮\x07", "dion") == "dion"
    assert answers.display_name("", "") == "operator"
    assert answers.display_name("x" * 200, "dion") == "x" * 64
    assert answers.display_name("bad \ud800", "dion") == "bad"   # the lone surrogate goes


def test_a_login_is_fresh_for_ten_minutes() -> None:
    assert answers.login_fresh(NOW - 599, NOW) and answers.login_fresh(NOW + 30, NOW)
    assert not answers.login_fresh(NOW - 601, NOW)
    assert not answers.login_fresh(0, NOW)              # a token without auth_time
    assert not answers.login_fresh(NOW + 3600, NOW)     # a clock far ahead


def test_the_page_learns_how_long_the_login_stays_fresh() -> None:
    """RT-6.43 step 14: /v1/me's hint, so the page shows "log in again" in place of the
    buttons once the window ends; 0 wherever login_fresh says no."""
    assert answers.login_fresh_sec(NOW, NOW) == 600
    assert answers.login_fresh_sec(NOW - 590.5, NOW) == 9
    assert answers.login_fresh_sec(NOW + 30, NOW) == 600   # a clock a little ahead: never above the window
    assert answers.login_fresh_sec(NOW - 601, NOW) == 0
    assert answers.login_fresh_sec(0, NOW) == 0
    assert answers.login_fresh_sec(NOW + 3600, NOW) == 0


def test_the_token_names_its_auth_time() -> None:
    """auth._check_claims keeps the verified token's auth_time; a missing or odd one is 0,
    and 0 is never fresh."""
    s = config.Settings(public_url=SITE, issuer="https://kc", client_id="console", operator_group="ops")
    e = auth.Endpoints(issuer="https://kc", authorization="", token="", jwks="")
    base = {"iss": "https://kc", "aud": "console", "azp": "console", "exp": NOW + 60,
            "preferred_username": "dion", "groups": ["ops"], "sub": "s-1"}
    assert auth._check_claims(s, e, base | {"auth_time": 1764061800}).auth_time == 1764061800
    for odd in ({}, {"auth_time": "1764061800"}, {"auth_time": True}):
        assert auth._check_claims(s, e, base | odd).auth_time == 0.0


def test_a_fresh_login_asks_for_the_password_again() -> None:
    e = auth.Endpoints(issuer="https://kc", authorization="https://kc/auth", token="", jwks="")
    plain, _s, _v = auth.login_url(e, "console", "https://c/callback")
    fresh, _s, _v = auth.login_url(e, "console", "https://c/callback", fresh=True)
    assert "prompt=" not in plain and fresh.endswith("&prompt=login&max_age=0")


# --- the ask it names -----------------------------------------------------------------------

def test_only_an_open_nats_ask_of_an_own_or_trusting_agent_is_a_target() -> None:
    """The "may answer" of /v1/asks: the agent's attestation names the operator's anchor.
    A stranger, the asked human of another owner's agent, a Mattermost ask, an ask filed
    in another home, a record run out: no target, so the refusal tells nothing more."""
    f, _feed = fleet_of()
    assert f.answer_target("dion", GO_ASK) == (A, go_ask())
    assert f.answer_target("carol", GO_ASK) == (A, go_ask())
    for anchor, ask in (("mallory", GO_ASK), (None, GO_ASK), ("-", GO_ASK), ("dion", B_ASK),
                        ("dion", "n1:ops:2105"), ("dion", "n1:dev:9")):
        assert f.answer_target(anchor, ask) is None, (anchor, ask)
    mm_fleet, _ = fleet_of([go_ask(mm="m" * 26)])
    assert mm_fleet.answer_target("dion", "m" * 26) is None
    gone, feed = fleet_of()
    feed("presence.tick", b"", at=NOW + 3 * 3600)      # the record's life is over
    assert gone.answer_target("dion", GO_ASK) is None


def test_the_rows_say_whether_the_console_may_answer() -> None:
    f, _feed = fleet_of([go_ask(), abc_ask(decision="d" * 401)])
    rows = {r["id"]: r for r in f.asks("dion")}
    assert rows[GO_ASK]["card"]["sha256"] == ask_card_sha256(go_ask())
    assert rows[GO_ASK]["card"]["console_answer"] is True
    assert rows[ABC_ASK]["card"]["cut"] is True and rows[ABC_ASK]["card"]["console_answer"] is False
    old, _ = fleet_of(release="v0.110.0")
    assert {r["id"]: r for r in old.asks("dion")}[GO_ASK]["card"]["console_answer"] is False


@pytest.mark.parametrize("case, expect", [
    ("ok", "ok"),
    ("stranger", "unknown"),
    ("expired", "expired"),
    ("cut", "cut"),
    ("gone", "agent_gone"),
    ("old release", "agent_release"),
    ("choice", "choice"),
    ("card", "card"),
    ("other wording", "card"),
])
def test_answer_check_names_its_refusal(case: str, expect: str) -> None:
    asks_a = [go_ask(asked=int(NOW) - ASK_EXPIRED_SEC)] if case == "expired" else \
        [go_ask(decision="d" * 401)] if case == "cut" else None
    f, _feed = fleet_of(asks_a, release="v0.110.0" if case == "old release" else "v0.111.0",
                        state="bye" if case == "gone" else "online")
    view, _r = view_of(f, "mallory" if case == "stranger" else "dion")
    r = req(choice="A" if case == "choice" else "go",
            card="0" * 64 if case == "card" else None,
            of=go_ask(decision="Merge PR 119 into main") if case == "other wording" else None)
    state, target = view.answer_check(r)
    assert state == expect and (target is not None) == (expect == "ok")
    if target is not None:
        assert target == (A, go_ask())


def test_an_ask_id_two_records_list_is_answered_from_nowhere() -> None:
    """The coordinator's read of #600: an agent whose record lists another agent's ask id
    (in the same home, so the decoder takes it) could shadow it with its own wording. Such
    an id takes no console answer (409 `ambiguous`), and no row offers the buttons, also
    not for a reader the shadowing agent does not name."""
    f, _feed = fleet_of(shadow=go_ask(decision="Delete the main branch"))
    assert f.holders(GO_ASK) == sorted([A, C])
    view, _r = view_of(f)
    assert view.answer_check(req())[0] == "ambiguous"
    rows = {r["id"]: r for r in f.asks("dion") if r["by"] == A}
    assert rows[GO_ASK]["card"]["console_answer"] is False
    assert rows[ABC_ASK]["card"]["console_answer"] is True


def test_a_record_of_another_home_does_not_count_as_a_holder() -> None:
    """The Fable read of #600: `holders` counts only records filed in the ask's own home. The
    decoder already keeps a record to its home's ids; a row of another home that listed the
    id anyway (put in by hand here) switches nothing off."""
    f, _feed = fleet_of()
    seq, at, _home, record = f._asks[A]
    f._asks[C] = (seq, at, "ops", record)
    assert f.holders(GO_ASK) == [A]
    view, _r = view_of(f)
    assert view.answer_check(req())[0] == "ok"


async def test_answer_ask_waits_for_the_record_to_show_it() -> None:
    """`confirmed` once the agent's record shows the ask answered with the chosen answer,
    `sent` without a sign in time, `unavailable` with nothing sent."""
    f, feed = fleet_of()
    view, reader = view_of(f)
    r = req(choice="no")
    target = (A, go_ask())
    assert await view.answer_ask(r, target, "dion", wait=0.05) == "sent"
    # the record shows another answer (a 👍 in the chat): not this one
    reader.on_send = lambda: (feed(f"presence.ask.dev.{A}", encode_ask_record(
        [go_ask(answered=True, chosen="go"), abc_ask()], int(NOW), home="dev")), view.fire())
    assert await view.answer_ask(r, target, "dion", wait=0.1) == "sent"
    reader.on_send = lambda: (feed(f"presence.ask.dev.{A}", encode_ask_record(
        [go_ask(answered=True, chosen="no-go"), abc_ask()], int(NOW), home="dev")), view.fire())
    assert await view.answer_ask(r, target, "dion", wait=2) == "confirmed"
    # the record already shows that answer (a 👎 in the chat): nothing to tell apart
    reader.on_send = None
    assert await view.answer_ask(r, target, "dion", wait=2) == "sent"
    reader.ok = False
    assert await view.answer_ask(r, target, "dion", wait=0.05) == "unavailable"


async def test_an_ask_without_answers_is_never_confirmed() -> None:
    """The coordinator's read of #600: an ask without answers of its own records no
    `chosen`, so `answered` alone cannot tell a go from a no: such an answer is `sent`,
    never a false `confirmed`."""
    bare = go_ask(answers=())
    f, feed = fleet_of([bare])
    view, reader = view_of(f)
    reader.on_send = lambda: (feed(f"presence.ask.dev.{A}", encode_ask_record(
        [go_ask(answers=(), answered=True)], int(NOW), home="dev")), view.fire())
    r = req(choice="go", of=bare)
    assert view.answer_check(r)[0] == "ok"
    assert await view.answer_ask(r, (A, bare), "dion", wait=2) == "sent"
    assert len(reader.sent) == 1


# --- the route ------------------------------------------------------------------------------

SETTINGS = config.Settings(public_url=SITE, login_off=True, nats_url="")


@pytest.fixture
async def console() -> Console:
    c = Console(SETTINGS)
    await c.start()
    try:
        yield c
    finally:
        await c.stop()


async def post(console: Console, body: bytes | dict[str, Any], *, origin: str | None = SITE,
               site: str | None = "same-origin", ctype: str = "application/json",
               method: str = "POST", path: str = "/v1/asks/answer") -> tuple[int, dict[str, Any]]:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    reader, writer = await asyncio.open_connection("127.0.0.1", console._http.bound_port)
    head = f"{method} {path} HTTP/1.1\r\nHost: x\r\nContent-Type: {ctype}\r\n"
    head += f"Content-Length: {len(raw)}\r\n" if method == "POST" else ""
    head += f"Origin: {origin}\r\n" if origin else ""
    head += f"Sec-Fetch-Site: {site}\r\n" if site else ""
    writer.write(head.encode() + b"\r\n" + (raw if method == "POST" else b""))
    data = await asyncio.wait_for(reader.read(), 10)
    writer.close()
    top, _sep, rest = data.partition(b"\r\n\r\n")
    status = int(top.split()[1])
    try:
        doc = json.loads(rest) if rest else {}
    except ValueError:
        doc = {"text": rest.decode()}
    return status, doc


def body_of(ask: str = GO_ASK, choice: str = "go", of: OpenAsk | None = None) -> dict[str, Any]:
    return {"ask": ask, "choice": choice, "card": ask_card_sha256(of or go_ask())}


async def test_the_route_refuses_before_it_publishes(console, monkeypatch, caplog) -> None:
    """GET 405; no or another Origin, or Fetch Metadata cross-site 403; not JSON 415; more
    than 512 bytes 413; a body off the rules 400; a login older than 10 minutes 403
    `login_stale` with the fresh login's path; another owner's ask 404, an expired one 410,
    a choice the ask does not offer or a changed card 409. Nothing is published, and each
    refusal is counted by its reason on /metrics."""
    f, _feed = fleet_of([go_ask(), abc_ask(), go_ask(mm="n1:dev:1", asked=int(NOW) - ASK_EXPIRED_SEC)])
    view, reader = view_of(f)
    monkeypatch.setattr(console, "_view", lambda token: view)

    assert (await post(console, body_of(), method="GET"))[0] == 405
    assert (await post(console, body_of(), origin=None))[0] == 403
    assert (await post(console, body_of(), origin="https://evil.example"))[0] == 403
    assert (await post(console, body_of(), site="cross-site"))[0] == 403
    assert (await post(console, body_of(), site="same-site"))[0] == 403
    assert (await post(console, body_of(), ctype="text/plain"))[0] == 415
    assert (await post(console, b"{" + b" " * 600 + b"}"))[0] == 413
    status, doc = await post(console, {"ask": GO_ASK, "choice": "go"})
    assert status == 400 and doc["state"] == "body"
    assert (await post(console, body_of(ask=B_ASK)))[0] == 404
    assert (await post(console, body_of(ask="n1:dev:1", of=go_ask(mm="n1:dev:1",
                                       asked=int(NOW) - ASK_EXPIRED_SEC))))[0] == 410
    assert (await post(console, body_of(choice="A")))[0] == 409
    status, doc = await post(console, {**body_of(), "card": "0" * 64})
    assert status == 409 and doc == {"state": "card"}

    stale = auth.Operator(operator=True, username="dion", display="Dion", groups=(), sub="s-1",
                          auth_time=time.time() - 601)
    monkeypatch.setattr(console, "_operator", lambda headers: stale)
    status, doc = await post(console, body_of())
    assert status == 403 and doc == {"state": "login_stale", "login": "/login?fresh=1"}
    assert reader.sent == []
    page = console.telemetry.render()
    for reason, n in (("cross_site", 4), ("media_type", 1), ("body", 2), ("unknown", 1),
                      ("expired", 1), ("choice", 1), ("card", 1), ("login_stale", 1)):
        assert f'choirbus_console_answers_refused_total{{reason="{reason}"}} {n}' in page, reason


async def test_an_answer_goes_out_once_and_is_bounded(console, monkeypatch, caplog) -> None:
    """The own open ask is published and answered 202 `sent` (or 200 `confirmed` once the
    record shows it); the same answer again within a minute returns the first result and
    publishes nothing; another answer to that ask within 10 s 429; past six a minute per
    person 429. The log line names home, ask, choice and anchor, never the card."""
    from console_server import nats_read  # noqa: F401 - the wait's module
    monkeypatch.setattr(answers, "CONFIRM_WAIT_SEC", 0.05)
    many = [go_ask()] + [go_ask(mm=f"n1:dev:{i}", title=f"Ask {i}") for i in range(3000, 3008)]
    f, _feed = fleet_of(many)
    view, reader = view_of(f)
    monkeypatch.setattr(console, "_view", lambda token: view)
    caplog.set_level(logging.INFO, logger="console")

    status, doc = await post(console, body_of())
    assert (status, doc) == (202, {"state": "sent"}) and len(reader.sent) == 1
    sent, name = reader.sent[0]
    assert sent.ask == GO_ASK and sent.choice == "go" and name == "nobody (login off)"
    assert (await post(console, body_of()))[0] == 202 and len(reader.sent) == 1   # the first result
    assert (await post(console, body_of(choice="no")))[0] == 429                  # 10 s per ask
    line = [r.getMessage() for r in caplog.records if "console answer" in r.getMessage()]
    assert line == ["console answer: home dev ask n1:dev:2105 choice go by dion: sent"]
    assert ask_card_sha256(go_ask()) not in caplog.text
    # five more asks in the minute make six; the seventh is over the bound
    for i in range(3000, 3005):
        assert (await post(console, body_of(ask=f"n1:dev:{i}",
                                            of=go_ask(mm=f"n1:dev:{i}", title=f"Ask {i}"))))[0] == 202
    assert (await post(console, body_of(ask="n1:dev:3005",
                                        of=go_ask(mm="n1:dev:3005", title="Ask 3005"))))[0] == 429
    assert len(reader.sent) == 6


async def test_nothing_sent_is_no_repeat(console, monkeypatch) -> None:
    """Without a live connection the answer is 503 and the next try is no repeat of it."""
    f, _feed = fleet_of()
    view, reader = view_of(f)
    monkeypatch.setattr(console, "_view", lambda token: view)
    monkeypatch.setattr(answers, "CONFIRM_WAIT_SEC", 0.05)
    monkeypatch.setattr(answers, "PER_ASK_SEC", 0.0)
    reader.ok = False
    assert (await post(console, body_of()))[0] == 503
    reader.ok = True
    assert (await post(console, body_of()))[0] == 202 and len(reader.sent) == 1


async def test_a_credential_without_the_right_is_refused_before_the_publish(console,
                                                                          monkeypatch) -> None:
    """#628, RT-6.43 step 14: a fresh login by the console's own check, but its credential's
    record says the answer right ended (`answer_until` passed) or never came (0): 403
    `login_stale` with the fresh login's path, nothing published. Still in it, or a record
    that names none (a login service before 0.111.0): the answer goes out."""
    f, _feed = fleet_of()
    view, reader = view_of(f)
    monkeypatch.setattr(console, "_view", lambda token: view)
    monkeypatch.setattr(answers, "CONFIRM_WAIT_SEC", 0.05)
    monkeypatch.setattr(answers, "PER_ASK_SEC", 0.0)
    for until in (int(time.time()) - 1, 0):
        reader.answer_until = until
        status, doc = await post(console, body_of())
        assert (status, doc) == (403, {"state": "login_stale", "login": "/login?fresh=1"}), until
    assert reader.sent == []
    assert view.answer_right(now=100.0) is False and view.answer_right(now=99.0) is False
    reader.answer_until = int(time.time()) + 60
    assert (await post(console, body_of()))[0] == 202 and len(reader.sent) == 1
    reader.answer_until = None
    assert (await post(console, body_of(choice="no")))[0] == 202 and len(reader.sent) == 2


async def test_a_publish_nats_refuses_is_never_sent(console, monkeypatch) -> None:
    """#628: the publish went out, but NATS refused it (the credential has no right in that
    home): 403 `login_stale`, never 202 `sent`, and the next try, after a fresh login, is
    no repeat of it."""
    f, _feed = fleet_of()
    view, reader = view_of(f)
    monkeypatch.setattr(console, "_view", lambda token: view)
    monkeypatch.setattr(answers, "CONFIRM_WAIT_SEC", 0.05)
    monkeypatch.setattr(answers, "PER_ASK_SEC", 0.0)
    reader.refused = True
    assert await view.answer_ask(req(), (A, go_ask()), "dion", wait=0.05) == "refused"
    status, doc = await post(console, body_of())
    assert (status, doc) == (403, {"state": "login_stale", "login": "/login?fresh=1"})
    reader.refused = False
    assert (await post(console, body_of()))[0] == 202 and len(reader.sent) == 1
    assert 'choirbus_console_answers_refused_total{reason="login_stale"} 1' in console.telemetry.render()


def test_the_window_is_the_login_services() -> None:
    """#628: the console's LOGIN_FRESH_SEC and LOGIN_SKEW_SEC are the login service's
    AnswerLoginWindow and AnswerLoginSkew (services/auth/internal/callout/person.go), which
    gate the answer right in the credential; its answer_test.go reads ours back."""
    go = (Path(__file__).resolve().parents[3]
          / "services/auth/internal/callout/person.go").read_text()
    window = re.search(r"\n\tAnswerLoginWindow\s*=\s*(\d+) \* time\.Second\n", go)
    skew = re.search(r"\n\tAnswerLoginSkew\s*=\s*(\d+) \* time\.Second\n", go)
    assert window and skew, "person.go: AnswerLoginWindow or AnswerLoginSkew not found"
    assert float(window.group(1)) == answers.LOGIN_FRESH_SEC
    assert float(skew.group(1)) == answers.LOGIN_SKEW_SEC


async def test_a_repeat_of_a_failed_first_try_goes_on_as_a_new_one(console, monkeypatch) -> None:
    """The Fable read of #600: a second request waiting on a first try that ends without a
    result (its publish raised, so its slot is cancelled) is no repeat of it: it is answered
    as a try of its own, not left without a response."""
    f, _feed = fleet_of()
    view, reader = view_of(f)
    monkeypatch.setattr(console, "_view", lambda token: view)
    monkeypatch.setattr(answers, "CONFIRM_WAIT_SEC", 0.05)
    monkeypatch.setattr(answers, "PER_ASK_SEC", 0.0)
    hold = asyncio.Event()
    calls = 0
    real = view.answer_ask

    async def failing_first(*args: Any, **kwargs: Any) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            await hold.wait()
            raise RuntimeError("the connection broke mid-way")
        return await real(*args, **kwargs)

    monkeypatch.setattr(view, "answer_ask", failing_first)
    first = asyncio.create_task(post(console, body_of()))
    await asyncio.sleep(0.05)
    second = asyncio.create_task(post(console, body_of()))
    await asyncio.sleep(0.05)
    hold.set()
    status, doc = await asyncio.wait_for(second, 5)
    assert (status, doc) == (202, {"state": "sent"}) and len(reader.sent) == 1 and calls == 2
    with pytest.raises(IndexError):   # the failed first try's own connection ends without an answer
        await asyncio.wait_for(first, 5)


async def test_a_login_without_auth_time_is_named_in_the_log(console, monkeypatch, caplog) -> None:
    """The Fable read of #600: a realm whose access token carries no `auth_time` makes every
    answer 403 `login_stale`; the login's own log line says why, so nobody loops through the
    password prompt without a cause named."""
    async def no_auth_time(*_a: Any, **_k: Any) -> auth.Operator:
        return auth.Operator(operator=True, username="dion", display="Dion", groups=(), sub="s-1", auth_time=0.0)
    caplog.set_level(logging.WARNING, logger="console")
    monkeypatch.setattr(auth, "verify", no_auth_time)
    monkeypatch.setattr(auth, "exchange", lambda *a, **k: _tokens())
    console.endpoints = object()  # type: ignore[assignment]
    monkeypatch.setattr(console, "_open_session", lambda operator, tokens: "t" * 32)
    await console._finish("code", "verifier", {}, ())
    assert "carries no auth_time" in caplog.text and "dion" in caplog.text


async def _tokens() -> auth.Tokens:
    return auth.Tokens(access="a")


def test_the_bounds_count_per_person_over_their_logins() -> None:
    """The bounds key the person (the token's sub), not the session: four logins of one
    person share the six a minute."""
    async def run() -> None:
        b = answers.Bounds()
        for i in range(6):
            assert b.take("s-1", req(ask=f"n1:dev:{i + 1}"), now=100.0 + i) is not None
        assert b.take("s-1", req(ask="n1:dev:99"), now=106.0) is None
        assert b.take("s-2", req(ask="n1:dev:99"), now=106.0) is not None
        assert b.take("s-1", req(ask="n1:dev:99"), now=161.0) is not None   # the minute passed
        assert b.repeat("s-1", req(ask="n1:dev:1"), now=150.0) is not None
        assert b.repeat("s-1", req(ask="n1:dev:1"), now=170.0) is None      # past REPEAT_SEC
    asyncio.run(run())
