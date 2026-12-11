"""Every person logs in to the console (the owner's decision, ask n1:ai-agent-bus-dev:12489):
the pages for their own homes are open under the bus's own login rule, which the login
service checks on each call (RT-6.50 step 1); today's views, their reads of the bus and
the person's NATS reader stay with the operators group (RT-6.43). The join URL's page
(ADR-028, RT-6.51) and the Homes page's calls to the login service as the person
(``homes``), with one refresh chain per login (``auth.Keys``).
"""
from __future__ import annotations

import asyncio
import base64
import dataclasses
import json
import time
import unittest.mock as mock
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from choirbus import joinfile
from console_server import auth, homes, join, served
from console_server.app import Console
from console_server.nats_read import PersonReader
from test_http import get
from test_person import SETTINGS, Dialer, logged_in

SITE = "http://127.0.0.1:8747"
HTTPS = dataclasses.replace(SETTINGS, public_url="https://console.example/bus",
                            directory_api="https://authd.example:8443")


def access(exp_in: float = 300.0, sub: str = "sub-pat") -> str:
    def part(doc: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(doc).encode()).rstrip(b"=").decode()
    return f"{part({'alg': 'RS256'})}.{part({'exp': time.time() + exp_in, 'sub': sub})}.sig"


PAT = auth.Operator(username="pat", display="Pat", groups=("staff",), sub="sub-pat")


async def person_login(c: Console, who: auth.Operator = PAT,
                       first: str | None = None) -> str:
    """A login of a person outside the operators group; returns the session cookie."""
    async def fake_exchange(*a: Any, **k: Any) -> auth.Tokens:
        return auth.Tokens(first or access(), "pat-refresh")

    async def fake_verify(*a: Any, **k: Any) -> auth.Operator:
        return who
    status, headers, _b = await get(c, "/login")
    state = parse_qs(urlsplit(headers["location"]).query)["state"][0]  # type: ignore[arg-type]
    flow = next(v for v in headers["__set-cookie__"]  # type: ignore[attr-defined]
                if v.startswith("choirbus_flow_")).split(";")[0]
    dialed: list[Any] = []
    with mock.patch.object(auth, "exchange", fake_exchange), \
            mock.patch.object(auth, "verify", fake_verify), \
            mock.patch.object(PersonReader, "dial", lambda self, *a: dialed.append(a)):
        status, headers, _b = await get(c, f"/callback?code=x&state={state}", cookie=flow)
    assert status == 303
    assert dialed == []                 # no NATS reader is even tried
    return next(v for v in headers["__set-cookie__"]  # type: ignore[attr-defined]
                if v.startswith("choirbus_session=")).split(";")[0]


async def started(settings: Any) -> Console:
    c = Console(settings)
    c.endpoints = auth.Endpoints(issuer=settings.issuer,
                                 authorization="http://127.0.0.1:8747/kc/auth",
                                 token="http://127.0.0.1:8747/kc/token",
                                 jwks="http://127.0.0.1:8747/kc/certs")

    async def discover(issuer: str) -> auth.Endpoints:
        return c.endpoints  # type: ignore[return-value]
    await c.start(discover=discover)
    return c


@pytest.fixture
async def console():
    c = await started(SETTINGS)
    try:
        yield c
    finally:
        await c.stop()


@pytest.fixture
async def secure():
    c = await started(HTTPS)
    try:
        yield c
    finally:
        await c.stop()


async def post(c: Console, path: str, body: Any, cookie: str = "",
               origin: str = SITE, ctype: str = "application/json") -> tuple[int, Any]:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    reader, writer = await asyncio.open_connection("127.0.0.1", c._http.bound_port)  # type: ignore[union-attr]
    head = (f"POST {path} HTTP/1.1\r\nHost: x\r\nContent-Type: {ctype}\r\n"
            f"Content-Length: {len(raw)}\r\nOrigin: {origin}\r\nSec-Fetch-Site: same-origin\r\n")
    if cookie:
        head += f"Cookie: {cookie}\r\n"
    writer.write(head.encode() + b"\r\n" + raw)
    data = await asyncio.wait_for(reader.read(), 10)
    writer.close()
    top, _sep, rest = data.partition(b"\r\n\r\n")
    return int(top.split()[1]), (json.loads(rest) if rest else None)


# --- the login: everyone in, the operators group for today's views ------------------------

async def test_a_person_outside_the_group_logs_in_without_a_reader(console: Console) -> None:
    cookie = await person_login(console)
    view = console.sessions.views()[0]
    assert view.reader is None and view.keys is not None
    status, _h, body = await get(console, "/v1/me", cookie=cookie)
    me = json.loads(body)
    assert status == 200 and me["operator"] is False and me["username"] == "pat"
    assert me["homes"] is False        # no CB_CONSOLE_DIRECTORY_API in these settings
    # today's views and every read or write of the bus stay the operators'
    for path in ("/v1/fleet", "/v1/asks", "/v1/notices", "/v1/stats", "/v1/agent-stats",
                 "/v1/groups", "/v1/goals", "/v1/graph", "/metrics", "/v1/threads/x"):
        status, _h, body = await get(console, path, cookie=cookie)
        assert status == 403, path
        assert json.loads(body) == {"error": "the operators group's view"}, path
    for path in ("/v1/asks/answer", "/v1/notices/confirm?id=x"):
        status, _doc = await post(console, path, {}, cookie)
        assert status == 403, path
    # the logout drops the session's tokens
    await get(console, "/logout", cookie=cookie, method="POST", origin=SITE)
    assert view.keys is None


async def test_an_operator_keeps_the_views_and_one_refresh_chain(console: Console) -> None:
    dialer = Dialer()
    cookie = await logged_in(console, dialer)
    view = console.sessions.views()[0]
    assert view.reader is not None and view.keys is not None
    status, _h, body = await get(console, "/v1/me", cookie=cookie)
    assert json.loads(body)["operator"] is True
    status, _h, _b = await get(console, "/v1/groups?by=none", cookie=cookie)
    assert status == 200
    # the reader's renewal goes through the session's one holder of the tokens
    seen: list[str] = []

    async def renew(sub: str, refresh: str, in_group: bool = True) -> auth.Tokens:
        seen.append(refresh)
        assert in_group
        return auth.Tokens(access(), f"r{len(seen)}")
    console._renew = renew  # type: ignore[method-assign]
    await view.keys.refresh()                     # e.g. the proxy, first
    tokens = await view.reader._renew("login-refresh")   # the reader with its stale one
    assert seen == ["login-refresh", "r1"] and tokens.refresh == "r2"


async def test_a_renewal_outside_the_group_ends_an_operators_session(console: Console) -> None:
    calls: list[bool] = []

    async def refresh(*a: Any, **k: Any) -> auth.Tokens:
        return auth.Tokens(access(), "r")

    async def verify(*a: Any, **k: Any) -> auth.Operator:
        return PAT
    console.endpoints = console.endpoints  # discovered in the fixture
    with mock.patch.object(auth, "refresh", refresh), mock.patch.object(auth, "verify", verify):
        with pytest.raises(auth.Refused, match="no longer in the operators group"):
            await console._renew("sub-pat", "x", True)
        calls.append(True)
        tokens = await console._renew("sub-pat", "x", False)   # a person's session: fine
    assert tokens.refresh == "r" and calls


# --- auth.Keys: one holder, renewed before a call, gone at the end -------------------------

async def test_keys_renew_near_the_expiry_and_end_on_a_refusal() -> None:
    renewals: list[str] = []

    async def renew(refresh: str) -> auth.Tokens:
        renewals.append(refresh)
        if refresh == "refused":
            raise auth.Refused("token endpoint refused the refresh")
        return auth.Tokens(access(), "refused" if len(renewals) == 2 else "next")
    fresh = access()
    keys = auth.Keys(auth.Tokens(fresh, "first"), renew)
    assert await keys.access() == fresh and renewals == []
    keys = auth.Keys(auth.Tokens(access(exp_in=10), "first"), renew)   # within the margin
    assert await keys.access() != fresh and renewals == ["first"]
    await keys.refresh()
    with pytest.raises(auth.Refused):
        await keys.refresh()                     # the realm refuses: the tokens go
    with pytest.raises(auth.Refused):
        await keys.access()
    keys = auth.Keys(auth.Tokens("not.a.jwt", "x"), renew)
    keys.drop()
    with pytest.raises(auth.Refused, match="session ended"):
        await keys.access()


# --- the join URL's page (ADR-028, RT-6.51) ------------------------------------------------

async def test_the_join_page_is_public_plain_and_names_no_fingerprint(secure: Console) -> None:
    status, headers, body = await get(secure, "/join/payments-dev?owner=alice")
    assert status == 200 and str(headers["content-type"]).startswith("text/html")
    assert b"<script" not in body
    text = body.decode()
    url = "https://console.example/bus/join/payments-dev?owner=alice"
    assert url in text and "choirbus join &#x27;" + url in text
    assert "_choirbus.console.example" in text and "fingerprint" in text
    assert "v=cb1" not in text and "fp=" not in text
    # the URL it shows is one the host's parser takes, as made
    got = joinfile.parse_url(url)
    assert (got.console, got.home, got.owner) == ("https://console.example/bus",
                                                   "payments-dev", "alice")
    status, _h, body = await get(secure, "/join")
    assert status == 200 and b"default home" in body


async def test_the_join_page_refuses_what_the_host_would(secure: Console) -> None:
    for path in ("/join/Bad_Home", "/join/a%2Fb", "/join/x?owner=-bad", "/join/" + "a" * 65):
        status, _h, body = await get(secure, path)
        assert status == 400, path
        assert b"not a join URL" in body and b"Bad_Home" not in body
    status, _h, _b = await get(secure, "/join/")
    assert status == 404


async def test_the_join_page_shares_the_served_settings_rate_bound(secure: Console) -> None:
    secure.bound = served.Bound(global_per_min=2)
    statuses = [(await get(secure, "/join"))[0], (await get(secure, "/settings/v1"))[0],
                (await get(secure, "/join/dev"))[0]]
    assert statuses == [200, 200, 429]


def test_join_urls_are_the_hosts_and_the_pinned_command() -> None:
    made = join.make("https://console.example/bus/", "dev", "alice")
    assert made.url == "https://console.example/bus/join/dev?owner=alice"
    assert made.record == "_choirbus.console.example"
    cmds = join.command(made, "v0.114.0", "dembaca/choirbus")
    assert cmds[0] == ("uvx --from 'git+https://github.com/dembaca/choirbus@v0.114.0"
                       "#subdirectory=mcp' choirbus join '" + made.url + "'")
    assert cmds[1] == "choirbus join '" + made.url + "'"
    assert len(join.command(made, "v0.113.0", "dembaca/choirbus")) == 1   # no join there yet
    assert join.make("https://10.0.0.1").record == ""                     # an IP: no record
    with pytest.raises(joinfile.Refused):
        join.make("http://127.0.0.1:8747")                                # https only


# --- the Homes page's calls: as the person, a fixed table ----------------------------------

class Authd:
    """The login service's person routes as a mock transport."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, str, bytes]] = []
        self.answers: dict[tuple[str, str], tuple[int, Any, dict[str, str]]] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path,
                           request.headers.get("authorization", ""),
                           request.headers.get("if-match", ""), request.content))
        status, doc, headers = self.answers.get((request.method, request.url.path),
                                                (200, {}, {}))
        return httpx.Response(status, json=doc, headers=headers)


async def homes_login(c: Console) -> tuple[str, Authd]:
    authd = Authd()
    c.directory = homes.Directory(c.settings, transport=httpx.MockTransport(authd))
    return await person_login(c), authd


async def test_the_homes_list_is_the_persons_own_with_add_agents(secure: Console) -> None:
    cookie, authd = await homes_login(secure)
    authd.answers[("GET", "/v1/homes")] = (200, {
        "owned": [{"name": "dev", "owner": "sub-pat", "members": ["sub-pat"]},
                  {"name": "old", "owner": "sub-pat", "retired": {"by": "sub-pat"}}],
        "offered": [], "names": {"sub-pat": "pat"}}, {})
    status, _h, body = await get(secure, "/v1/homes", cookie=cookie)
    doc = json.loads(body)
    assert status == 200 and doc["names"] == {"sub-pat": "pat"}
    assert doc["join"]["dev"]["url"] == "https://console.example/bus/join/dev?owner=pat"
    assert doc["join"]["dev"]["record"] == "_choirbus.console.example"
    assert "old" not in doc["join"]                       # a retired home adds no agents
    method, path, bearer, _m, _b = authd.calls[0]
    assert (method, path) == ("GET", "/v1/homes") and bearer.startswith("Bearer ")
    status, _h, body = await get(secure, "/v1/me", cookie=cookie)
    me = json.loads(body)
    assert me["homes"] is True and me["join"]["owner"] == "pat"
    # #799: the release and the marketplace, null where the console pins none or serves none
    assert "release" in me["join"] and "marketplace" in me["join"]
    assert me["join"]["marketplace"] is None or me["join"]["marketplace"].endswith("/marketplace.json")
    assert "fingerprint" not in json.dumps(me)


async def test_each_act_goes_to_its_one_route(secure: Console) -> None:
    cookie, authd = await homes_login(secure)
    site = "https://console.example"
    cases = [({"act": "create", "name": "dev", "bridges": ["mattermost"]},
              ("POST", "/v1/homes"), {"name": "dev", "bridges": ["mattermost"]}),
             ({"act": "bridges", "home": "dev", "bridges": []},
              ("PUT", "/v1/homes/dev/bridges"), {"bridges": []}),
             ({"act": "halt", "home": "dev", "why": "spam"}, ("POST", "/v1/homes/dev/halt"),
              {"why": "spam"}),
             ({"act": "lift", "home": "dev"}, ("DELETE", "/v1/homes/dev/halt"), None),
             ({"act": "retire", "home": "dev"}, ("POST", "/v1/homes/dev/retire"), None),
             ({"act": "handover", "home": "dev", "to": "bob"},
              ("POST", "/v1/homes/dev/handover"), {"to": "bob"}),
             ({"act": "withdraw", "home": "dev"}, ("DELETE", "/v1/homes/dev/handover"), None),
             ({"act": "accept", "home": "dev"}, ("POST", "/v1/homes/dev/accept"), None),
             ({"act": "decline", "home": "dev"}, ("DELETE", "/v1/homes/dev/offer"), None),
             ({"act": "agents", "home": "dev", "ask_mode": "coordinator"},
              ("PUT", "/v1/homes/dev/agents"), {"ask_mode": "coordinator"}),
             ({"act": "agents", "home": "dev", "ask_mode": "", "mandate": None, "debug": None},
              ("PUT", "/v1/homes/dev/agents"), {"ask_mode": "", "mandate": None, "debug": None}),
             ({"act": "agents", "home": "dev", "mandate": {"home": "ops", "until": "2027-02-28",
                                                          "note": "n" * 200}},
              ("PUT", "/v1/homes/dev/agents"),
              {"mandate": {"home": "ops", "until": "2027-02-28", "note": "n" * 200}}),
             ({"act": "agents", "home": "dev",
               "debug": {"categories": ["crown", "wake"], "for_sec": 60}},
              ("PUT", "/v1/homes/dev/agents"),
              {"debug": {"categories": ["crown", "wake"], "for_sec": 60}}),
             # a home's purpose (#771): at the create, and set or cleared on its own route
             ({"act": "create", "name": "dev", "purpose": "the lab's notes"},
              ("POST", "/v1/homes"), {"name": "dev", "purpose": "the lab's notes"}),
             ({"act": "purpose", "home": "dev", "purpose": "p" * 200},
              ("PUT", "/v1/homes/dev/purpose"), {"purpose": "p" * 200}),
             ({"act": "purpose", "home": "dev", "purpose": ""},
              ("PUT", "/v1/homes/dev/purpose"), {"purpose": ""}),
             # the login service's rule: only control characters are refused, not a
             # no-break space or a joiner, which isprintable() would refuse
             ({"act": "purpose", "home": "dev", "purpose": "a\u00a0b\u200dc"},
              ("PUT", "/v1/homes/dev/purpose"), {"purpose": "a\u00a0b\u200dc"})]
    for body, route, sent in cases:
        authd.calls.clear()
        status, _doc = await post(secure, "/v1/homes/act", body, cookie, origin=site)
        assert status == 200, body
        assert [(m, p) for m, p, *_r in authd.calls] == [route], body
        content = authd.calls[0][4]
        assert (json.loads(content) if content else None) == sent, body
        secure._act_rate.clear()
    # members: the revision first, the change over it
    authd.calls.clear()
    authd.answers[("GET", "/v1/directory/channels/dev")] = (200, {"name": "dev"}, {"ETag": '"7"'})
    status, _doc = await post(secure, "/v1/homes/act",
                              {"act": "members", "home": "dev", "add_names": ["bob"]},
                              cookie, origin=site)
    assert status == 200
    assert [(m, p, im) for m, p, _a, im, _b in authd.calls] == [
        ("GET", "/v1/directory/channels/dev", ""),
        ("PATCH", "/v1/directory/channels/dev/members", '"7"')]


async def test_an_act_is_checked_before_it_leaves(secure: Console) -> None:
    cookie, authd = await homes_login(secure)
    site = "https://console.example"
    for body in ({"act": "offer", "home": "dev", "to": "bob"},         # an administrator's
                 {"act": "halt", "home": "../admin/homes/dev"},
                 {"act": "halt", "home": "dev", "owner": "sub-mal"},     # no owner from a body
                 {"act": "create", "home": "dev", "name": "dev"},
                 {"act": "handover", "home": "dev"},
                 {"act": "handover", "home": "dev", "to": "a b"},
                 {"act": "members", "home": "dev"},
                 {"act": "halt", "home": "dev", "why": "x" * 201},
                 {"act": "purpose", "home": "dev"},
                 {"act": "purpose", "home": "dev", "purpose": None},
                 {"act": "purpose", "home": "dev", "purpose": "x" * 201},
                 {"act": "purpose", "home": "dev", "purpose": "two\nlines"},
                 {"act": "create", "name": "dev", "purpose": "\tx"},
                 {"act": "agents", "home": "dev"},
                 {"act": "agents", "home": "dev", "ask_mode": "none"},
                 {"act": "agents", "home": "dev", "ask_mode": None},
                 {"act": "agents", "home": "dev", "owner": "x", "ask_mode": "direct"},
                 {"act": "agents", "home": "dev", "mandate": {}},
                 {"act": "agents", "home": "dev", "mandate": {"home": "Bad"}},
                 {"act": "agents", "home": "dev", "mandate": {"home": "ops", "by": "x"}},
                 {"act": "agents", "home": "dev", "mandate": {"home": "ops", "until": "2027-02-30"}},
                 {"act": "agents", "home": "dev", "mandate": {"home": "ops", "until": "tomorrow"}},
                 {"act": "agents", "home": "dev", "mandate": {"home": "ops", "note": "n" * 201}},
                 {"act": "agents", "home": "dev", "mandate": {"home": "ops", "note": "a\nb"}},
                 {"act": "agents", "home": "dev", "debug": {}},
                 {"act": "agents", "home": "dev", "debug": {"categories": []}},
                 {"act": "agents", "home": "dev", "debug": {"categories": ["wake", "wake"]}},
                 {"act": "agents", "home": "dev", "debug": {"categories": ["x"]}},
                 {"act": "agents", "home": "dev", "debug": {"categories": ["wake"], "for_sec": 59}},
                 {"act": "agents", "home": "dev", "debug": {"categories": ["wake"], "for_sec": 86401}},
                 {"act": "agents", "home": "dev", "debug": {"categories": ["wake"], "for_sec": True}},
                 {"act": "agents", "home": "dev", "debug": {"categories": ["wake"], "for_sec": "60"}},
                 [1, 2], "act"):
        status, doc = await post(secure, "/v1/homes/act", body, cookie, origin=site)
        assert status == 400, body
    assert authd.calls == []
    status, _doc = await post(secure, "/v1/homes/act", {"act": "retire", "home": "dev"},
                              cookie, origin="https://evil.example")
    assert status == 403
    status, _doc = await post(secure, "/v1/homes/act", b"x" * 5000, cookie, origin=site)
    assert status == 413
    status, _doc = await post(secure, "/v1/homes/act", {"act": "retire", "home": "dev"},
                              "", origin=site)
    assert status == 401
    status, _h, _b = await get(secure, "/v1/homes/act", cookie=cookie)
    assert status == 405
    assert authd.calls == []


async def test_the_login_services_word_passes_through(secure: Console) -> None:
    cookie, authd = await homes_login(secure)
    site = "https://console.example"
    authd.answers[("POST", "/v1/homes")] = (403, {"error": "not under the bus's login rule:"
                                                   " the directory does not know you yet"}, {})
    status, doc = await post(secure, "/v1/homes/act", {"act": "create", "name": "dev"},
                             cookie, origin=site)
    assert status == 403 and "login rule" in doc["error"]
    authd.answers[("POST", "/v1/homes")] = (503, {"error": "x"}, {})
    status, doc = await post(secure, "/v1/homes/act", {"act": "create", "name": "dev"},
                             cookie, origin=site)
    assert status == 502 and doc == {"error": "the login service did not answer"}


async def test_acts_are_bounded_per_person(secure: Console) -> None:
    cookie, _authd = await homes_login(secure)
    site = "https://console.example"
    got = [(await post(secure, "/v1/homes/act", {"act": "lift", "home": "dev"}, cookie,
                       origin=site))[0] for _ in range(12)]
    assert got[:10] == [200] * 10 and got[10:] == [429, 429]


async def test_a_refused_renewal_ends_the_session(secure: Console) -> None:
    cookie, authd = await homes_login(secure)

    async def refused(sub: str, refresh: str, in_group: bool = True) -> auth.Tokens:
        raise auth.Refused("token endpoint refused the refresh")
    secure._renew = refused  # type: ignore[method-assign]
    view = secure.sessions.views()[0]
    view.keys._tokens = auth.Tokens(access(exp_in=5), "r")   # due for a renewal
    status, _h, _b = await get(secure, "/v1/homes", cookie=cookie)
    assert status == 401 and authd.calls == []
    assert secure.sessions.views() == []


async def test_the_homes_page_is_off_without_the_login_services_address(console: Console) -> None:
    cookie = await person_login(console)
    status, _h, body = await get(console, "/v1/homes", cookie=cookie)
    assert status == 501 and b"CB_CONSOLE_DIRECTORY_API" in body


# --- the review's points: config, the login service's 401, one renewal at a time ------------

def test_the_directory_address_is_checked_at_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    from console_server import config
    monkeypatch.setenv("CB_CONSOLE_PUBLIC_URL", "http://127.0.0.1:9999")
    monkeypatch.setenv("CB_CONSOLE_LOGIN_OFF", "1")
    monkeypatch.setenv("CB_CONSOLE_NATS_URL", "nats://127.0.0.1:4222")
    for good in ("https://authd.example:8443", "https://authd.example/", "http://127.0.0.1:8443"):
        monkeypatch.setenv("CB_CONSOLE_DIRECTORY_API", good)
        assert config.find().directory_api == good.rstrip("/")
    for bad in ("http://authd.example:8443", "https://authd.example/v1", "https://u@authd.example",
                "https://authd.example?x=1", "https://authd.example#f", "ftp://authd.example"):
        monkeypatch.setenv("CB_CONSOLE_DIRECTORY_API", bad)
        with pytest.raises(config.ConfigError, match="CB_CONSOLE_DIRECTORY_API"):
            config.find()
    monkeypatch.delenv("CB_CONSOLE_DIRECTORY_API")
    monkeypatch.setenv("CB_CONSOLE_DIRECTORY_CA_FILE", "/ca.pem")
    with pytest.raises(config.ConfigError, match="CB_CONSOLE_DIRECTORY_CA_FILE without"):
        config.find()


async def test_the_login_services_401_is_no_logout(secure: Console) -> None:
    """Its 401 refuses the console's token there (its client not configured, a clock skew):
    the browser gets 502, never a 401 that would send it round the login in a loop."""
    cookie, authd = await homes_login(secure)
    authd.answers[("GET", "/v1/homes")] = (401, {"error": "token refused: token for another client"}, {})
    status, _h, body = await get(secure, "/v1/homes", cookie=cookie)
    assert status == 502 and json.loads(body) == {"error": "the login service did not answer"}
    assert secure.sessions.views() != []                     # the session stays


async def test_keys_renew_once_for_two_calls_at_the_expiry() -> None:
    renewals: list[str] = []
    gate = asyncio.Event()

    async def renew(refresh: str) -> auth.Tokens:
        renewals.append(refresh)
        await gate.wait()
        return auth.Tokens(access(), "next")
    keys = auth.Keys(auth.Tokens(access(exp_in=5), "first"), renew)
    calls = [asyncio.create_task(keys.access()) for _ in range(2)]
    await asyncio.sleep(0.01)
    gate.set()
    first, second = await asyncio.gather(*calls)
    assert first == second and renewals == ["first"]
